"""Five-page desktop workspace. V3 capture/data paths remain unchanged."""
from __future__ import annotations

from collections import deque
from copy import deepcopy
import json
import hashlib
from pathlib import Path
import queue
import threading
import time
import tkinter as tk
from tkinter import colorchooser, filedialog, messagebox, simpledialog, ttk
import uuid

from console.diagnostics.runtime_panel import RuntimePanel
from console.diagnostics import runtime_log as runtime_log
from console.app.tasks import ConnectionEpoch, pending
from console.ui.pages.training import GestureApp as V3App
from console.capture.capture import GESTURES
from console.device.device_client import DeviceClient, DeviceError, UnsupportedDevice, address, observe_logs, observe_motion
from console.bindings.effects import (FUNCTIONS, LIGHTS, THEME_IDS, combination, edit_binding, color_bindings,
                     validate_bindings, validate_params, load_presets, save_presets,
                     DIRECTIONS, effect_directions, brightness_percent, brightness_wire, default_params, editable_params)
from console.ui.components.trace_v3 import StableTraceView
from console.capture.smooth_preprocessing import Filter
from console.ui.components.pov_preview import PovPreview, GUIDANCE
from console.ui.components.theme_preview import ThemePreview
from console.diagnostics.network_panel import NetworkPanel, run_network_check
from console.diagnostics.network_diagnostics import select_fields, STATUS_FIELDS, stamp
from console.device import wand_discovery as discovery
from console.device.discovery_dialog import FindWand
from console.storage.paths import DATA_ROOT
from console.training.workflow import current_model_v3
from console.ui.dialogs.common import choose_directory


MODE_NAMES = {"stopped": "已停止", "recognition": "日常识别", "view": "查看运动数据",
              "capture": "手势采集", "trial": "识别试练", "mouse": "鼠标模式", "knob": "音量旋钮",
              "pov": "光绘模式", "ota": "固件更新", "sleep": "休眠"}


class GestureApp(V3App):
    def __init__(self, root, *, client_factory=DeviceClient, pov_api=None, deploy_callback=None, history_path=None):
        self.client_factory, self.pov_api, self.deploy_callback = client_factory, pov_api, deploy_callback
        self._history_path = history_path
        self._finder = None
        self._wand_id = self._binding_id = ""
        self._binding_blocked = False
        self._editor_baseline = None
        self._retain_edit = None
        self.device_identity = tk.StringVar(root, value="点击「查找魔杖」即可获取当前地址")
        self._runtime_supported = False
        self._saved_rows = []
        self._trigger_pending = None
        self._last_buttons_allowed = None
        self._recent_action = (None,"",0.)
        self._v4_ready = False
        self._v4_busy = False
        self._v4_queue = queue.Queue(maxsize=256)
        self.connection_epoch = ConnectionEpoch()
        self._device_state = self._device_settings = None
        self._v4_supported = False
        self._bindings = self._effects_catalog = None
        self._device_pov_assets = []
        self._binding_pixel_cache = {}
        self._binding_preview_generation = 0
        self._binding_preview_timer = None
        self._binding_dirty = False
        self._check_state_pending = False
        self._state_poll_until = self._state_poll_next = 0.
        self._view_cancel, self._log_cancel = threading.Event(), threading.Event()
        self._view_thread = self._log_thread = None
        self._motion_frames = deque(maxlen=600)
        self._motion_filtered = deque(maxlen=600)
        self._motion_filter, self._motion_key = Filter(), None
        self._pov_library = None
        self._pov_directory = None
        self._personal_presets = []
        self._theme_rows = []
        self._theme_refresh_timer = None
        self.draft_asset = None
        self._draft_source = None
        self._draft_generation = 0
        self._draft_timer = None
        self._draft_pending = False
        self._loading_pov_form = False
        self.device_status = tk.StringVar(root, value="尚未读取设备；第四版设置不会由界面默认值自动写入。")
        self.device_revision = tk.StringVar(root, value="")
        self.recognition_enabled = tk.BooleanVar(root, value=False)
        self.debug_enabled = tk.BooleanVar(root, value=False)
        self.view_enabled = tk.BooleanVar(root, value=False)
        self.logs_enabled = tk.BooleanVar(root, value=False)
        self.effects_status = tk.StringVar(root, value="先读取设备绑定；本地编辑完成后点击保存。")
        self.pov_status = tk.StringVar(root, value="本地预览；上传光绘需要制作并 OTA 固件。")
        self.binding_gesture = tk.StringVar(root, value="0")
        self.binding_enabled = tk.BooleanVar(root, value=True)
        self.binding_function = tk.StringVar(root, value="无功能")
        self.binding_parameter = tk.StringVar(root)
        self.binding_light = tk.StringVar(root, value="无灯效")
        self.effect_values = {key: tk.StringVar(root) for key in
            ("colors", "brightness", "duration_ms", "period_ms", "start_led", "end_led", "tail", "direction", "asset_id")}
        self.effect_reverse = tk.BooleanVar(root, value=False)
        self.pov_text = tk.StringVar(root, value="Nox")
        self.pov_color = tk.StringVar(root, value="#ffffff")
        self.pov_font = tk.StringVar(root)
        self.pov_direction = tk.StringVar(root, value="杖竖直，向右挥")
        self.pov_rows = tk.StringVar(root, value="128")
        self.pov_mirror = tk.BooleanVar(root, value=False)
        self.pov_reverse = tk.BooleanVar(root, value=False)
        self.binding_preset = tk.StringVar(root)
        self.theme_name = tk.StringVar(root)
        self.theme_kind = "lumos"
        self.theme_values = {key: tk.StringVar(root) for key in
            ("colors", "brightness", "duration_ms", "period_ms", "start_led", "end_led", "tail", "direction")}
        self.theme_status = tk.StringVar(root, value="先读取魔杖灯效；个人预设保存于当前手势目录。")
        super().__init__(root)
        self.root.title("魔杖工具 · 4.3")
        self.heading_label.configure(text=self.root.title())
        self.heading_hint.configure(text="采集 → 训练 → 试练 → 上传  ·  在「手势效果」绑定功能与灯光")
        self.phase.set("点击「查找魔杖」，或输入地址后点击「魔杖检查」")
        self.root.geometry("1440x980")
        self.root.minsize(1150, 850)
        self._v4_ready = True
        self.refresh()
        self._load_local_pov()
        self._load_personal_presets()
        for variable in self.theme_values.values():
            variable.trace_add("write", self._schedule_theme_preview)
        for variable in [self.binding_light, self.effect_reverse, *self.effect_values.values()]:
            variable.trace_add("write", self._schedule_binding_preview)
        for variable in (self.pov_text, self.pov_font):
            variable.trace_add("write", lambda *_: self._schedule_pov_draft("text"))
        for variable in (self.pov_color, self.pov_rows, self.pov_direction, self.pov_mirror):
            variable.trace_add("write", lambda *_: self._schedule_pov_draft())
        self.root.bind("<F12>", self._calibrate)
        self.root.after(50, self._poll_v4)

    def _layout(self):
        actual_root = self.root
        self.notebook = ttk.Notebook(actual_root)
        self.notebook.pack(fill="both", expand=True)
        self.pages = {}
        for name in ("采集训练", "手势效果", "灯光光绘", "魔杖配置", "运行日志"):
            page = ttk.Frame(self.notebook)
            self.notebook.add(page, text=name)
            self.pages[name] = page
        self.root = self.pages["采集训练"]
        try:
            super()._layout()
        finally:
            self.root = actual_root
        self.bootstrap_button.grid_remove()
        self.find_button = ttk.Button(self.check_actions, text="查找魔杖", style="Primary.TButton",
                                      command=self._find_wand)
        self.find_button.pack(side="left", before=self.check_button, padx=(0,6))
        self.connection_label.configure(width=24,wraplength=235)
        ttk.Label(self.host_entry.master, textvariable=self.device_identity,
                  style="Muted.TLabel").grid(row=3,column=1,columnspan=7,sticky="w",pady=(3,0))
        self.runtime = RuntimePanel(self, self.pages["运行日志"])
        self._layout_bindings(self.pages["手势效果"])
        self._layout_pov(self.pages["灯光光绘"])
        self._layout_device(self.pages["魔杖配置"])
        self.notebook.bind("<<NotebookTabChanged>>", self._page_changed)

    @staticmethod
    def _section(parent, title, text=""):
        box = ttk.Frame(parent, padding=16, style="Card.TFrame")
        ttk.Label(box, text=title, style="Section.TLabel").pack(anchor="w")
        if text:
            ttk.Label(box, text=text, style="CardMuted.TLabel", wraplength=1000).pack(anchor="w", pady=(5, 10))
        return box

    def _layout_bindings(self, parent):
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(1, weight=1)
        head = ttk.Frame(parent,padding=(12,8),style="Card.TFrame")
        head.grid(row=0,column=0,sticky="ew",padx=16,pady=8)
        row = ttk.Frame(head, style="Card.TFrame"); row.pack(fill="x", pady=(6, 0))
        self.bindings_read_button = ttk.Button(row, text="读取设备绑定", command=self._read_bindings)
        self.bindings_read_button.pack(side="left")
        self.bindings_save_button = ttk.Button(row, text="保存全部绑定", style="Primary.TButton", command=self._save_bindings)
        self.bindings_save_button.pack(side="left", padx=8)
        self.bindings_reset_button = ttk.Button(row, text="按当前表恢复损坏配置…", command=self._restore_bindings)
        self.bindings_reset_button.pack(side="left", padx=8)
        self.color_bindings_button = ttk.Button(row, text="载入 13 款纯灯效", command=self._load_color_bindings)
        self.color_bindings_button.pack(side="left", padx=8)
        self.stop_effect = ttk.Button(row,text="停止效果 / 退出模式",command=lambda:self._perform("stop"))
        self.stop_effect.pack(side="left",padx=6)
        ttk.Button(row,text="查看触发记录",command=lambda:self.notebook.select(self.pages["运行日志"])).pack(side="right")
        ttk.Label(head,textvariable=self.runtime.summary,style="Card.TLabel",wraplength=1070).pack(anchor="w",pady=(5,0))
        ttk.Label(head, textvariable=self.effects_status, style="CardMuted.TLabel", wraplength=1100).pack(anchor="w", pady=(8, 0))
        body = ttk.Panedwindow(parent, orient="horizontal")
        body.grid(row=1, column=0, sticky="nsew", padx=16, pady=(0, 16))
        listing = ttk.Frame(body, padding=12, style="Card.TFrame")
        editor = ttk.Frame(body, padding=16, style="Card.TFrame")
        body.add(listing, weight=1); body.add(editor, weight=2)
        ttk.Style().configure("Binding.Treeview",rowheight=21)
        self.binding_tree = ttk.Treeview(listing,style="Binding.Treeview", columns=("enabled", "function", "light", "trigger"), show="tree headings", height=13, selectmode="browse")
        self.binding_tree.heading("#0", text="手势"); self.binding_tree.column("#0", width=133)
        for key, label, width in (("enabled", "启用", 45), ("function", "功能", 94), ("light", "灯效", 94), ("trigger","杖上绑定",88)):
            self.binding_tree.heading(key, text=label); self.binding_tree.column(key, width=width)
        listing.columnconfigure(0, weight=1); listing.rowconfigure(0, weight=1)
        self.binding_tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(listing, command=self.binding_tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.trigger_buttons = []
        for n in range(13):
            button = tk.Button(self.binding_tree,text="▶ 触发",command=lambda i=n:self._perform("trigger",i),
                               bd=0,highlightthickness=0,relief="flat",fg="#1558ac",bg="#e4efff",
                               activebackground="#c3dbff",cursor="hand2",pady=0,padx=0)
            self.trigger_buttons.append(button)
        self.binding_tree.configure(yscrollcommand=lambda *args:(scroll.set(*args),self._position_triggers()))
        self.binding_tree.bind("<Configure>",lambda _:self._position_triggers())
        self.binding_tree.bind("<ButtonRelease-1>",lambda _:self._position_triggers(),add="+")
        self.binding_tree.bind("<<TreeviewSelect>>", self._binding_selected)
        preview = ttk.LabelFrame(listing, text="电脑预览 · 不点亮魔杖", padding=8)
        preview.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.binding_preview_status = tk.StringVar(self.root, value="选择灯效即可预览；选择“无灯效”不会亮灯。")
        ttk.Label(preview, textvariable=self.binding_preview_status, wraplength=480).pack(anchor="w", pady=(0, 5))
        self.binding_theme = ThemePreview(preview, compact=True)
        self.binding_theme.pack(fill="x")
        self.binding_theme_canvas = self.binding_theme.canvas
        self.binding_pov_preview = PovPreview(preview, compact=True, autoplay=True)
        editor.columnconfigure(1, weight=1)
        ttk.Label(editor, text="当前手势", style="Section.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 12))
        ttk.Label(editor, textvariable=self.binding_gesture, style="Section.TLabel").grid(row=0, column=1, sticky="w", padx=8, pady=(0, 12))
        self.binding_enabled_switch = ttk.Checkbutton(editor, text="启用此手势（禁用保留配置）", variable=self.binding_enabled)
        self.binding_enabled_switch.grid(row=0, column=1, sticky="e")
        self.binding_controls = []
        for i, (label, variable, choices) in enumerate((("功能", self.binding_function, tuple(FUNCTIONS.values())),
                ("灯效", self.binding_light, tuple(LIGHTS.values()))), 1):
            ttk.Label(editor, text=label, style="Card.TLabel").grid(row=i, column=0, sticky="w", pady=5)
            combo = ttk.Combobox(editor, textvariable=variable, values=choices, state="readonly", width=22)
            combo.grid(row=i, column=1, sticky="ew", pady=5)
            self.binding_controls.append(combo)
            if variable is self.binding_light:
                combo.bind("<<ComboboxSelected>>", self._effect_changed)
        ttk.Label(editor, text="功能参数", style="Card.TLabel").grid(row=4, column=0, sticky="w", pady=5)
        self.parameter_entry = ttk.Entry(editor, textvariable=self.binding_parameter)
        self.parameter_entry.grid(row=4, column=1, sticky="ew", pady=5)
        ttk.Label(editor, text="蓝牙按键用原有按键语法；HA 为事件名；ESP-NOW 为整数。鼠标/旋钮不填参数。", style="CardMuted.TLabel", wraplength=570).grid(row=5, column=0, columnspan=2, sticky="w", pady=5)
        self.binding_params = params = ttk.LabelFrame(editor, text="灯效参数", padding=10)
        params.grid(row=6, column=0, columnspan=2, sticky="ew", pady=10)
        params.columnconfigure(1, weight=1)
        labels = (("colors", "颜色（逗号分隔）"), ("brightness", "亮度 0～100%"), ("duration_ms", "持续毫秒"),
                  ("period_ms", "周期毫秒"), ("start_led", "起始灯珠"), ("end_led", "结束灯珠"),
                  ("tail", "拖尾长度"), ("direction", "方向"), ("asset_id", "设备光绘图案"))
        self.param_entries, self.param_labels = {}, {}
        for i, (key, label) in enumerate(labels):
            self.param_labels[key] = ttk.Label(params, text=label)
            self.param_labels[key].grid(row=i, column=0, sticky="w", padx=(0, 12), pady=2)
            entry = ttk.Combobox(params, textvariable=self.effect_values[key], values=tuple(DIRECTIONS.values()) if key == "direction" else (), state="readonly") if key in ("direction", "asset_id") else ttk.Entry(params, textvariable=self.effect_values[key])
            entry.grid(row=i, column=1, sticky="ew", pady=2)
            self.param_entries[key] = entry
            if key == "asset_id":
                entry.bind("<<ComboboxSelected>>", self._pov_binding_changed)
        self.reverse_button = ttk.Checkbutton(params, text="光绘反向播放", variable=self.effect_reverse)
        self.reverse_button.grid(row=len(labels), column=1, sticky="w")
        self.binding_guide = ttk.Label(params, text="观看者视角  ·  实物挥动方法\n" + GUIDANCE,
                                       justify="left", wraplength=440)
        self.binding_guide.grid(row=len(labels)+1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.binding_apply_button = ttk.Button(editor, text="应用到本地编辑", style="Primary.TButton", command=self._apply_binding)
        self.binding_apply_button.grid(row=8, column=0, columnspan=2, sticky="w", pady=6)
        self.preview_device = ttk.Button(editor,text="▶ 试播当前编辑（含功能）",command=lambda:self._perform("preview"))
        self.preview_device.grid(row=8,column=1,sticky="e",pady=6)
        preset_box = ttk.Frame(editor, style="Card.TFrame")
        preset_box.grid(row=7, column=0, columnspan=2, sticky="ew", pady=5)
        ttk.Label(preset_box, text="复制灯效预设", style="Card.TLabel").pack(side="left", padx=(0, 8))
        self.binding_preset_combo = ttk.Combobox(preset_box, textvariable=self.binding_preset, state="readonly", width=24)
        self.binding_preset_combo.pack(side="left", fill="x", expand=True)
        self.binding_preset_combo.bind("<<ComboboxSelected>>", self._binding_preset_changed)
        self._show_effect_params({})

    def _layout_pov(self, parent):
        self.light_tabs = ttk.Notebook(parent)
        self.light_tabs.pack(fill="both", expand=True)
        themes = ttk.Frame(self.light_tabs); assets = ttk.Frame(self.light_tabs)
        self.light_tabs.add(themes, text="主题灯效与我的灯效")
        self.light_tabs.add(assets, text="光绘文字与图片")
        self._layout_themes(themes)
        self._layout_pov_assets(assets)
        self.light_tabs.bind("<<NotebookTabChanged>>", self._page_changed)

    def _layout_themes(self, parent):
        parent.columnconfigure(1, weight=1); parent.rowconfigure(0, weight=1)
        left = self._section(parent, "八款主题灯效", "选中即播放，可离线预览。")
        left.grid(row=0, column=0, sticky="nsew", padx=16, pady=12)
        ttk.Button(left, text="读取设备预设", command=self._read_bindings).pack(anchor="w", pady=8)
        self.theme_list = tk.Listbox(left, width=30, height=20, exportselection=False, background="#f8fafc", relief="flat", selectbackground="#2563eb", selectforeground="white")
        self.theme_list.pack(fill="both", expand=True, pady=8)
        self.theme_list.bind("<<ListboxSelect>>", self._theme_selected)
        right = self._section(parent, "灯带预览", "新主题默认亮度 25%。另存只写入本地，不会改变已保存的手势绑定。")
        right.grid(row=0, column=1, sticky="nsew", padx=(0, 16), pady=12)
        ttk.Label(right, textvariable=self.theme_name, style="Section.TLabel").pack(anchor="w", pady=10)
        self.theme_preview = ThemePreview(right)
        self.theme_preview.pack(fill="x", pady=(0, 10))
        self.theme_canvas = self.theme_preview.canvas
        form = ttk.Frame(right, style="Card.TFrame"); form.pack(fill="x")
        form.columnconfigure(1, weight=1)
        self.theme_entries, self.theme_labels = {}, {}
        for i, (key, label) in enumerate((("colors", "颜色（#RRGGBB，逗号分隔）"), ("brightness", "亮度 0～100%"), ("duration_ms", "持续时间（毫秒）"), ("period_ms", "变化周期（毫秒）"), ("start_led", "起始灯珠 1～40"), ("end_led", "结束灯珠 1～40"), ("tail", "拖尾长度"), ("direction", "方向"))):
            self.theme_labels[key] = ttk.Label(form, text=label, style="Card.TLabel")
            self.theme_labels[key].grid(row=i, column=0, sticky="w", pady=4, padx=(0, 18))
            widget = ttk.Combobox(form, textvariable=self.theme_values[key], values=tuple(DIRECTIONS.values()), state="readonly") if key == "direction" else ttk.Entry(form, textvariable=self.theme_values[key])
            widget.grid(row=i, column=1, sticky="ew", pady=4)
            self.theme_entries[key] = widget
        self.theme_save_button = ttk.Button(right, text="另存为我的灯效…", style="Primary.TButton", command=self._save_theme)
        self.theme_save_button.pack(anchor="w", pady=10)
        ttk.Label(right, textvariable=self.theme_status, style="CardMuted.TLabel", wraplength=750).pack(anchor="w", pady=6)

    def _layout_pov_assets(self, parent):
        parent.columnconfigure(1, weight=1); parent.rowconfigure(0, weight=1)
        left = self._section(parent, "本地光绘库", "选择图案查看点阵和挥动演示。新素材需上传固件才能上杖。")
        left.grid(row=0, column=0, sticky="nsew", padx=16, pady=12)
        library = ttk.Frame(left)
        library.pack(fill="both", expand=True, pady=(0, 6))
        self.pov_list = tk.Listbox(library, height=5, width=32, exportselection=False, background="#f8fafc",
                                   selectbackground="#2563eb", selectforeground="white", relief="flat")
        scroll = ttk.Scrollbar(library, command=self.pov_list.yview)
        scroll.pack(side="right", fill="y")
        self.pov_list.configure(yscrollcommand=scroll.set)
        self.pov_list.pack(fill="both", expand=True)
        self.pov_list.bind("<<ListboxSelect>>", self._pov_selected)
        actions = ttk.Frame(left, style="Card.TFrame"); actions.pack(fill="x")
        ttk.Button(actions, text="重新读取本地库", command=self._load_local_pov).pack(side="left")
        self.pov_delete_button = ttk.Button(actions, text="删除自定义", command=self._delete_pov)
        self.pov_delete_button.pack(side="left", padx=6)
        ttk.Button(actions, text="复制到草稿", command=self._copy_pov).pack(side="left")
        form = ttk.LabelFrame(left, text="文字与图片草稿", padding=8); form.pack(fill="x", pady=8)
        form.columnconfigure(1, weight=1)
        for i, (label, variable) in enumerate((("文字", self.pov_text), ("颜色", self.pov_color), ("字体文件", self.pov_font), ("播放帧数", self.pov_rows))):
            ttk.Label(form, text=label).grid(row=i, column=0, sticky="w", pady=3)
            ttk.Entry(form, textvariable=variable, width=23).grid(row=i, column=1, sticky="ew", padx=6, pady=3)
        ttk.Button(form, text="选色", command=self._pick_color).grid(row=1, column=2)
        ttk.Button(form, text="浏览", command=self._pick_font).grid(row=2, column=2)
        ttk.Label(form, text="正向挥动").grid(row=4, column=0)
        ttk.Combobox(form, textvariable=self.pov_direction, values=("杖竖直，向右挥", "杖水平，向下挥"), state="readonly", width=23).grid(row=4, column=1, columnspan=2, sticky="ew", pady=5)
        ttk.Checkbutton(form, text="左右镜像", variable=self.pov_mirror).grid(row=5, column=1, sticky="w")
        self.text_asset_button = ttk.Button(form, text="立即预览文字", command=self._make_text)
        self.text_asset_button.grid(row=6, column=0, columnspan=2, sticky="w", pady=10)
        self.image_asset_button = ttk.Button(form, text="选择图片并预览…", command=self._make_image)
        self.image_asset_button.grid(row=6, column=1, columnspan=2, sticky="e", pady=10)
        draft_actions = ttk.Frame(left, style="Card.TFrame"); draft_actions.pack(fill="x", pady=4)
        self.pov_add_button = ttk.Button(draft_actions, text="加入素材库", style="Save.TButton", command=self._save_pov_draft)
        self.pov_add_button.pack(side="left")
        ttk.Button(draft_actions, text="放弃草稿", command=self._discard_pov_draft).pack(side="left", padx=6)
        self.pov_upload_button = ttk.Button(draft_actions, text="制作并上传光绘固件", style="Primary.TButton", command=self._upload_pov)
        self.pov_upload_button.pack(side="right")
        ttk.Label(left, textvariable=self.pov_status, style="CardMuted.TLabel", wraplength=380).pack(anchor="w", pady=8)
        right = self._section(parent, "光绘预览  ·  观看者视角")
        right.grid(row=0, column=1, sticky="nsew", padx=(0, 16), pady=12)
        toolbar = ttk.Frame(right, style="Card.TFrame")
        toolbar.pack(fill="x")
        self.pov_reverse_button = ttk.Checkbutton(toolbar, text="反向演示（仅预览）", variable=self.pov_reverse,
                                                command=self._reverse_pov_demo)
        self.pov_reverse_button.pack(side="left")
        ttk.Button(toolbar, text="F12 方向校准", command=self._calibrate).pack(side="right")
        self.pov_preview = PovPreview(right, autoplay=True)
        self.pov_preview.pack(fill="both", expand=True, pady=8)
        self.pov_canvas = self.pov_preview.final_canvas
        self.pov_meta = tk.StringVar(self.root, value="选择左侧素材，或生成新的文字/图片。")
        ttk.Label(right, textvariable=self.pov_meta, style="CardMuted.TLabel", wraplength=540).pack(anchor="w")

    def _layout_device(self, parent):
        parent.columnconfigure(0, weight=1); parent.rowconfigure(1, weight=1)
        settings = self._section(parent, "魔杖配置", "识别与调试偏好写入设备，断电后保留。查看运动数据是临时会话，不改变识别偏好。")
        settings.grid(row=0, column=0, sticky="ew", padx=16, pady=12)
        bar = ttk.Frame(settings, style="Card.TFrame"); bar.pack(fill="x", pady=6)
        ttk.Label(bar, text="魔杖地址", style="Card.TLabel").pack(side="left")
        self.config_host_entry = ttk.Entry(bar, textvariable=self.host, width=26); self.config_host_entry.pack(side="left", padx=8)
        self.config_find_button = ttk.Button(bar,text="查找魔杖",style="Primary.TButton",command=self._find_wand)
        self.config_find_button.pack(side="left")
        self.state_read_button = ttk.Button(bar, text="读取设备状态", command=self._read_device); self.state_read_button.pack(side="left", padx=5)
        ttk.Label(settings,textvariable=self.device_identity,style="CardMuted.TLabel",wraplength=1000).pack(anchor="w")
        bar = ttk.Frame(settings,style="Card.TFrame")
        bar.pack(fill="x",pady=(8,0))
        self.v4_upgrade_button = ttk.Button(bar, text="保留模型升级 4.3", command=lambda:self._deploy("network"))
        self.v4_upgrade_button.pack(side="left", padx=5)
        self.legacy_upgrade_button = ttk.Button(bar,text="旧版升级 / 调整时长",command=self._bootstrap)
        self.legacy_upgrade_button.pack(side="left",padx=5)
        self.color_upgrade_button = ttk.Button(bar,text="个人模型 + 彩色光绘",command=lambda:self._deploy("color"))
        self.color_upgrade_button.pack(side="left",padx=5)
        self.raw_upload_button = ttk.Button(bar, text="选择固件 OTA…", command=self._raw_upload); self.raw_upload_button.pack(side="left", padx=5)
        switches = ttk.Frame(settings, style="Card.TFrame"); switches.pack(fill="x", pady=10)
        self.recognition_switch = ttk.Checkbutton(switches, text="日常手势识别（重启保留）", variable=self.recognition_enabled, command=self._settings_changed)
        self.recognition_switch.pack(side="left", padx=(0, 22))
        self.view_switch = ttk.Checkbutton(switches, text="查看运动数据（临时）", variable=self.view_enabled, command=self._view_changed)
        self.view_switch.pack(side="left", padx=(0, 22))
        self.debug_switch = ttk.Checkbutton(switches, text="调试模式（保持唤醒，输出详细日志）", variable=self.debug_enabled, command=self._settings_changed)
        self.debug_switch.pack(side="left")
        ttk.Label(settings, textvariable=self.device_status, style="CardMuted.TLabel", wraplength=1200).pack(anchor="w", pady=4)
        ttk.Label(settings, textvariable=self.device_revision, style="CardMuted.TLabel").pack(anchor="w")
        self.resume_button = ttk.Button(settings, text="恢复识别偏好", command=self._resume)
        self.resume_button.pack(anchor="w", pady=(7, 0))
        self.device_tabs = ttk.Notebook(parent)
        self.device_tabs.grid(row=1,column=0,sticky="nsew",padx=16,pady=(0,12))
        self.network_panel = NetworkPanel(self.device_tabs, self._network_check)
        self.device_tabs.add(self.network_panel, text="网络诊断")
        monitor = ttk.Frame(self.device_tabs)
        self.device_tabs.add(monitor,text="运动数据与日志")
        monitor.columnconfigure(0,weight=1)
        monitor.rowconfigure(1,weight=1)
        tools = ttk.Frame(monitor); tools.grid(row=0, column=0, sticky="ew", padx=8, pady=6)
        self.log_switch = ttk.Checkbutton(tools, text="查看设备日志（只读）", variable=self.logs_enabled, command=self._logs_changed)
        self.log_switch.pack(side="left")
        ttk.Button(tools, text="清空显示", command=self._clear_device_log).pack(side="left", padx=6)
        ttk.Button(tools, text="保存日志…", command=self._save_device_log).pack(side="left", padx=6)
        views = ttk.Panedwindow(monitor, orient="vertical")
        views.grid(row=1, column=0, sticky="nsew", padx=8, pady=6)
        motion = ttk.Frame(views, padding=8, style="Card.TFrame"); logs = ttk.Frame(views)
        views.add(motion, weight=3); views.add(logs, weight=1)
        self.motion_trace = StableTraceView(motion)
        self.motion_trace.pack(fill="both", expand=True)
        self.device_log = tk.Text(logs, height=8, wrap="word", state="disabled", background="#111827", foreground="#dbeafe", relief="flat")
        scroll = ttk.Scrollbar(logs, command=self.device_log.yview); self.device_log.configure(yscrollcommand=scroll.set)
        self.device_log.pack(side="left", fill="both", expand=True); scroll.pack(side="right", fill="y")

    def _page_changed(self, _event=None):
        if not self._v4_ready:
            return
        if self.notebook.select() == str(self.pages["运行日志"]):
            self.runtime.request()
        if self.notebook.select() in (str(self.pages["灯光光绘"]), str(self.pages["手势效果"])):
            if self._pov_directory != self.directory.get():
                self._load_local_pov()
                self._load_personal_presets()

    def _cancel_after(self, attribute):
        identifier = getattr(self, attribute, None)
        if identifier is not None:
            self.root.after_cancel(identifier)
            setattr(self, attribute, None)

    def _browse(self):
        choose_directory(self.root, self.directory, "选择本轮手势目录")

    def refresh(self):
        super().refresh()
        if self._v4_ready:
            self._refresh_v4()

    def _refresh_v4(self):
        blocked = bool(self.busy or self._v4_busy or self._finder or self.critical)
        viewing = self._view_thread is not None
        for button in (self.find_button, self.config_find_button):
            button.configure(state="disabled" if blocked or viewing or self.closing or self.network_panel.running else "normal")
        self.host_entry.configure(state="disabled" if blocked or viewing else "normal")
        self.network_panel.controls(blocked or viewing)
        online = self._v4_supported and self._device_state is not None
        for control in (self.recognition_switch, self.debug_switch):
            control.configure(state="normal" if online and self._device_settings and not blocked and not viewing else "disabled")
        self.view_switch.configure(state="normal" if online and not blocked else "disabled")
        self.resume_button.configure(state="normal" if online and not blocked and not viewing and self._device_state.get("resume_required") else "disabled")
        for control in (self.state_read_button, self.bindings_read_button, self.raw_upload_button, self.config_host_entry):
            control.configure(state="disabled" if blocked or viewing else "normal")
        for button in (self.v4_upgrade_button,self.legacy_upgrade_button,self.color_upgrade_button):
            button.configure(state="disabled" if blocked or viewing or self.connection_mode=="ota" else "normal")
        self.color_bindings_button.configure(state="normal" if self._bindings and not self._bindings.get("config_error") and not blocked else "disabled")
        faulty = bool(self._bindings and self._bindings.get("config_error"))
        can_write = online and not blocked and not viewing and not self._binding_blocked
        self.bindings_save_button.configure(state="normal" if can_write and self._bindings and self._binding_dirty and not faulty else "disabled")
        self.bindings_reset_button.configure(state="normal" if can_write and faulty else "disabled")
        allow = self._can_perform()
        for i,button in enumerate(self.trigger_buttons):
            recent, caption, expiry = self._recent_action
            text = caption if recent == i and expiry > time.monotonic() else "▶ 触发"
            if self._trigger_pending==i:
                text="请求中…"
            if self.runtime.follow and self.runtime.info.get("current"):
                current=self.runtime.info["current"]
                if current.get("gesture")==i and current.get("trigger_id")==self.runtime.follow[1]:
                    text="执行中"
            if button.cget("text")!=text:
                button.configure(text=text)
            if allow != self._last_buttons_allowed:
                button.configure(state="normal" if allow else "disabled")
        self._last_buttons_allowed = allow
        self.preview_device.configure(state="normal" if allow else "disabled")
        self.stop_effect.configure(state="normal" if allow else "disabled")
        self.binding_apply_button.configure(state="normal" if self._bindings and not blocked else "disabled")
        library_ready = bool(self._pov_library and self._pov_directory == self.directory.get() and not blocked)
        self.pov_upload_button.configure(state="normal" if library_ready and not viewing and self._draft_source is None and self.draft_asset is None else "disabled")
        self.pov_add_button.configure(state="normal" if library_ready and self.draft_asset is not None and not self._draft_pending else "disabled")
        self.log_switch.configure(state="disabled" if self.critical else "normal")
        if blocked or viewing:
            for button in (self.check_button, self.train_button, self.upload_button, self.trial_button,
                           self.bootstrap_button, *self.capture_buttons, *self.recollect_buttons):
                button.configure(state="disabled")

    def _start(self, name, work):
        if self._finder or self._v4_busy or self._view_thread is not None:
            self._error("请先完成设备操作或关闭“查看运动数据”。")
            return
        super()._start(name, work)
        if self._v4_ready:
            self._refresh_v4()

    def _editor_values(self):
        return (self.binding_enabled.get(), self.binding_function.get(), self.binding_parameter.get(),
                self.binding_light.get(), self.effect_reverse.get(), *(v.get() for v in self.effect_values.values()))

    def _has_binding_draft(self):
        return self._binding_dirty or (self._bindings is not None and self._editor_baseline is not None
                                       and self._editor_baseline != self._editor_values())

    def _clear_bindings(self):
        self._bindings = self._effects_catalog = None
        self._binding_dirty = self._binding_blocked = False
        self._binding_id = ""
        self._saved_rows = []
        self._editor_baseline = None
        self._device_pov_assets = []
        self._binding_pixel_cache.clear()
        self._binding_preview_generation += 1
        self.param_entries["asset_id"].configure(values=())
        self.binding_tree.delete(*self.binding_tree.get_children())
        self._position_triggers()
        self.binding_gesture.set("0")
        self.binding_enabled.set(True)
        self.binding_function.set(FUNCTIONS["none"])
        self.binding_parameter.set("")
        self.binding_light.set(LIGHTS["none"])
        self.binding_preset.set("")
        self._show_effect_params({})
        self.binding_pov_preview.set_asset(None, caption="请先读取设备绑定。")
        self.effects_status.set("地址已变更，请重新读取设备绑定。")

    @property
    def _device_generation(self) -> int:
        return self.connection_epoch.generation

    def _host_changed(self, *_):
        self.connection_epoch.change_host()
        self._device_state = self._device_settings = None
        self._v4_supported = self._check_state_pending = False
        self._state_poll_until = 0.
        self._wand_id = ""
        self.device_identity.set("地址未核对 · 可查找魔杖或检查手动填写的地址")
        self.device_revision.set("")
        self.recognition_enabled.set(False)
        self.debug_enabled.set(False)
        if self._v4_ready:
            self.runtime.reset()
            self._runtime_supported=False
            self._recent_action=(None,"",0.)
            self.network_panel.reset()
            # Manual edits are ambiguous until identity is verified. Do not
            # destroy a draft on the first keystroke or permit an unsafe save.
            keep = self._has_binding_draft() if self._retain_edit is None else self._retain_edit
            if keep:
                self._binding_blocked = True
                self.effects_status.set("草稿已保留，待核对设备和绑定版本。")
            else:
                self._clear_bindings()
        self._view_cancel.set()
        self._log_cancel.set()
        self.device_status.set("地址已改变，请重新读取设备状态。")
        super()._host_changed()
        if self._v4_ready:
            self._refresh_v4()

    def _find_wand(self):
        if (self._finder or self.busy or self._v4_busy or self._view_thread is not None or
                self.critical or self.closing or self.network_panel.running):
            return
        self._finder = FindWand(self.root, self._accept_wand, self._close_finder,
                                check_revision=self._bindings is not None, cache_path=self._history_path)
        self._refresh_v4()

    def _close_finder(self, manual):
        self._finder = None
        self.refresh()
        if manual:
            entry = self.config_host_entry if self.notebook.select() == str(self.pages["魔杖配置"]) else self.host_entry
            entry.focus_set()
            entry.selection_range(0, "end")

    def _accept_wand(self, checked, note):
        wand = checked.wand
        same = bool(wand.device_id and self._binding_id == wand.device_id)
        changed = self.host.get().strip()!=wand.ip or self._wand_id!=wand.device_id
        if not same and self._has_binding_draft():
            if not messagebox.askyesno("确认切换魔杖",
                    "所选设备与草稿所属设备不同，或身份无法核实。\n切换会放弃未保存的手势绑定。确认放弃并切换？",
                    parent=self._finder, default="no"):
                return
        if changed:
            self._retain_edit = same
            try:
                self.host.set(wand.ip)
            finally:
                self._retain_edit = None
        elif not same and self._bindings:
            self._clear_bindings()
        if same and self._bindings:
            self._binding_blocked = checked.revision != self._bindings["revision"]
            if self._binding_blocked:
                self.effects_status.set("设备绑定版本已变更或未能核对。保留本地编辑，已禁止写入，请核对后重新读取。")
            else:
                self.effects_status.set(f"同一支魔杖 · 绑定版本 {checked.revision} 已核对，编辑内容已保留。")
        self._device_state = self._device_settings = None
        self._v4_supported = self._check_state_pending = False
        self._state_poll_until = 0.
        self._apply_check_result(checked.report, wand, note)
        if checked.state is not None:
            self._apply_device(checked.state)
        elif wand.mode!="ota":
            self.device_status.set("已找到魔杖，设备设置尚未读取。可点击「读取设备状态」。")

    def _apply_check_result(self, value, wand=None, note=""):
        super()._apply_check_result(value)
        caps = value.get("capabilities") or {}
        network = value.get("network") or {}
        if wand is None and caps:
            host, _ = address(self.host.get())
            hostname = host if discovery.WAND_NAME.fullmatch(host) else ""
            ms = caps.get("inference_max_motion_ms")
            wand = discovery.Wand(network.get("ip") or host, hostname, caps.get("device_id") or "",
                                  network.get("mode","unknown"), caps.get("model_kind",""),
                                  seconds=ms/1000 if type(ms) is int else None)
        if network:
            self.network_panel.accept(dict(time=stamp(), status=select_fields(network, STATUS_FIELDS),
                                           events=[]),caps)
        self._wand_id = wand.device_id if wand else ""
        if self._binding_id and self._binding_id==self._wand_id:
            self._runtime_supported = caps.get("runtime_version")==1
        if self._bindings and self._binding_id and self._binding_id != self._wand_id:
            self._binding_blocked = True
            self.effects_status.set("当前设备身份与绑定草稿不一致，请重新查找或读取绑定。")
        if value["mode"]=="ota":
            self.connection.set("OTA · 普通服务已暂停")
            self.phase.set("已找到魔杖 · 当前处于 OTA 模式")
            self.device_status.set(value["details"])
            self._check_state_pending = False
            self._device_state = self._device_settings = None
            self._v4_supported = False
        else:
            session = value.get("session")
            channels = (("web", "网页"), ("control", "控制"), ("capture", "采集"), ("model_install", "模型 v1"))
            self.connection.set(" · ".join(label + (" ✓" if (getattr(session.features, key) if session else
                                value.get(key)) else " ×") for key, label in channels))
            if value.get("capture"):
                self.feedback.set("可以开始采集。完整的通道检查结果见详细日志。")
            else:
                self.feedback.set("请查看详细日志了解通道状态，或点击「查找魔杖」重新定位。")
        if wand:
            labels = ["已找到 " + wand.title, wand.device_id or "旧版 · 身份未核实", wand.mode_label]
            if wand.mode!="ota":
                labels.append(wand.model_label)
                if wand.seconds:
                    labels.append(f"{wand.seconds:g} 秒")
            try:
                discovery.remember(wand,self._history_path)
            except OSError:
                note = "未能保存上次连接的地址。"
        elif value["mode"]=="ota":
            labels = ["OTA 模式 · 请等待升级完成或重启后再查找"]
        elif value["web"]:
            labels = ["旧版控制台 · 设备身份未核实"]
        else:
            labels = ["未确认设备身份 · 地址可能已变化，请点击「查找魔杖」"]
        if session := value.get("session"):
            labels.append(session.firmware_label)
        if note:
            labels.append(note)
        self.device_identity.set("  ·  ".join(labels))

    def _put_v4(self, kind, **payload):
        try:
            self._v4_queue.put_nowait((kind, payload))
        except queue.Full:
            if kind in ("log_line", "motion"):
                return
            self._v4_queue.put((kind, payload), timeout=5)

    def _device_job(self, name, work, apply=None, *, verify_id=""):
        if self._finder or self.busy or self._v4_busy or self._view_thread is not None:
            self.device_status.set("请先完成当前任务或关闭查看运动数据。")
            return
        try:
            client = self.client_factory(self.host.get())
        except (ValueError, DeviceError) as exc:
            self.device_status.set(str(exc)); return
        generation = self._device_generation
        self._v4_busy = True
        if name != "网络诊断":
            self.device_status.set(name + "……")
        self._refresh_v4()
        def work_thread():
            try:
                if verify_id and client.request("GET", "/api/capabilities").get("device_id") != verify_id:
                    raise DeviceError("当前地址已指向其他设备，操作已停止。请重新查找魔杖。")
                value = work(client)
                self._put_v4("device_done", generation=generation, result=value, apply=apply, name=name)
            except Exception as exc:
                self._put_v4("device_done", generation=generation, error=exc, name=name)
        threading.Thread(target=work_thread, daemon=True, name="wand-v4-http").start()

    def _network_check(self, operation):
        if self.busy or self._v4_busy or self._view_thread is not None:
            return
        generation = self._device_generation
        caps = self.capabilities
        cancel, cursors = self.network_panel.begin(operation)
        def emit(action, data):
            self._put_v4("network", generation=generation, action=action, data=data)
        session = getattr(self, "checked_session", None)
        self._device_job("网络诊断", lambda c: run_network_check(c, operation, cancel, cursors, caps, emit,
                                                               session=session),
                         self.network_panel.done)
        if not self._v4_busy:
            self.network_panel.done(self.device_status.get())

    def _read_device(self):
        self._device_job("正在读取魔杖", lambda c: {"settings": c.settings(), "state": c.state()}, self._apply_device)

    def _apply_device(self, value):
        if "settings" in value:
            self._device_settings = value["settings"]
        if "state" in value:
            self._device_state = value["state"]
        elif value.get("api_version") == 4 and "actual_mode" in value:
            self._device_state = value
        if self._device_state is None:
            return
        self._v4_supported = True
        state = self._device_state
        self.recognition_enabled.set(state["recognition_enabled"])
        self.debug_enabled.set(state["debug_enabled"])
        mode = MODE_NAMES.get(state["actual_mode"], state["actual_mode"])
        text = f"当前：{mode} · 识别偏好：{'开' if state['recognition_enabled'] else '关'} · 防自动休眠：{'开' if state['debug_enabled'] else '关'}"
        if state.get("transitioning"):
            text += " · 正在切换，尚未生效"
        if state.get("resume_required"):
            text += " · 上次会话中断，请确认后点击恢复识别偏好"
        if state.get("reason"):
            text += "\n" + str(state["reason"])
        network, model = state.get("network", {}), state.get("model", {})
        if network:
            link = "AP 热点 · 家庭 Wi-Fi 已停用" if network.get("mode")=="ap" else (
                "家庭 Wi-Fi 已连接" if network.get("wifi_connected") else "家庭 Wi-Fi 未连接")
            text += f"\n网络：{network.get('ip') or '等待地址'} · {link}"
            if network.get("rssi") is not None:
                text += f" · 信号 {network['rssi']} dBm"
        if model:
            text += f"\n模型：{model.get('kind', '未知')} · {model.get('preprocess', '未知处理方式')} · 上限 {model.get('max_motion_ms', 0)/1000:g} 秒"
            if model.get("bundle_hash"):
                text += " · 身份 " + model["bundle_hash"][:16] + "…"
        self.device_status.set(text)
        self.device_revision.set(f"设置版本 {state['settings_revision']} · 状态版本 {state['revision']}" + (f" · 当前会话 {state.get('purpose')}" if state.get("purpose") else ""))
        if state.get("transitioning") and not self._state_poll_until:
            self._state_poll_until, self._state_poll_next = time.monotonic()+4, time.monotonic()+.3
        elif not state.get("transitioning"):
            self._state_poll_until = 0.

    def _settings_changed(self):
        if not self._device_settings:
            return
        recognition, debug = self.recognition_enabled.get(), self.debug_enabled.get()
        revision = self._device_settings["revision"]
        self._device_job("正在保存并核对偏好", lambda c: c.set_settings(recognition, debug, revision), self._apply_device,
                         verify_id=self._wand_id)

    def _resume(self):
        revision = self._device_state["revision"] if self._device_state else None
        self._device_job("正在恢复识别偏好", lambda c: c.control("resume", revision), self._apply_device,
                         verify_id=self._wand_id)

    def _check(self):
        self._check_state_pending = True
        super()._check()

    def _emit(self, event, **payload):
        if event == "device_session_released":
            self._put_v4("session_released", generation=self._device_generation, **payload)
        else:
            if event == "critical" and payload.get("active"):
                self._put_v4("device_restarting", generation=self._device_generation)
            super()._emit(event, **payload)

    def _read_bindings(self):
        if self._has_binding_draft() and not messagebox.askyesno("重新读取绑定", "重新读取会放弃尚未保存的本地绑定编辑。", parent=self.root):
            return
        expected = self._wand_id
        def read(client):
            caps = client.request("GET", "/api/capabilities")
            identity = caps.get("device_id") or ""
            if expected and identity != expected:
                raise DeviceError("当前地址已指向其他设备，请重新查找魔杖。")
            return dict(identity=identity,runtime=caps.get("runtime_version")==1,bindings=client.bindings(),catalog=client.effects(),
                        pov=client.pov_catalog(),state=client.state(),settings=client.settings())
        self._device_job("正在读取绑定和灯效", read, self._apply_bindings_read)

    def _apply_bindings_read(self, value):
        self._bindings = validate_bindings(value["bindings"])
        self._binding_id = self._wand_id = value["identity"]
        self._saved_rows = deepcopy(self._bindings["bindings"])
        self._runtime_supported = bool(value.get("runtime"))
        if self._runtime_supported:
            self.runtime.request()
        else:
            self.runtime.summary.set(runtime_log.UPGRADE)
        self._binding_blocked = False
        self._effects_catalog = value["catalog"]
        self._binding_pixel_cache.clear()
        self._device_pov_assets = value["pov"]["assets"]
        self.param_entries["asset_id"].configure(values=[self._asset_label(asset) for asset in self._device_pov_assets])
        self._binding_dirty = False
        self._apply_device(value)
        self._render_bindings()
        self.binding_tree.selection_set("0")
        self.effects_status.set(f"已读取设备绑定 · 版本 {self._bindings['revision']} · 触发和试播都会执行外部功能。修改后请保存全部绑定。")
        if self._bindings.get("config_error"):
            self.effects_status.set("设备绑定配置损坏，执行已锁住："+str(self._bindings["config_error"])+"。核对下方全部配置后，可明确选择恢复。")
        self._render_themes()

    def _render_bindings(self):
        selected = self.binding_tree.selection()
        self.binding_tree.delete(*self.binding_tree.get_children())
        if not self._bindings:
            return
        for row in self._bindings["bindings"]:
            number = row["id"]
            light = row["light"]
            name = LIGHTS[light["type"]]
            if light["type"] == "pov":
                name = next((a["name"] for a in self._device_pov_assets if a["id"] == light["params"]["asset_id"]), name)
            self.binding_tree.insert("", "end", iid=str(number), text=f"{number} {GESTURES[number]}", values=(
                "✓" if row["enabled"] else "关闭", FUNCTIONS.get(row["function"]["type"], row["function"]["type"]), name, ""))
        self._position_triggers()
        if selected:
            self.binding_tree.selection_set(selected)

    @staticmethod
    def _choice_id(mapping, value):
        return next((key for key, label in mapping.items() if label == value), value)

    def _binding_selected(self, _event=None):
        selected = self.binding_tree.selection()
        if not selected or not self._bindings:
            return
        row = self._bindings["bindings"][int(selected[0])]
        self.binding_gesture.set(str(row["id"]))
        self.binding_enabled.set(row["enabled"])
        self.binding_function.set(FUNCTIONS[row["function"]["type"]])
        self.binding_parameter.set(row["function"]["parameter"])
        self.binding_light.set(LIGHTS[row["light"]["type"]])
        self._show_effect_params(row["light"]["params"])
        self._editor_baseline = self._editor_values()
        self._refresh_binding_preview()

    def _show_effect_params(self, params):
        kind = self._choice_id(LIGHTS, self.binding_light.get())
        for key, variable in self.effect_values.items():
            value = params.get(key, "")
            variable.set(", ".join(value) if key == "colors" and isinstance(value, list) else str(value))
            if key == "brightness" and type(value) is int:
                variable.set(brightness_percent(value))
            elif key == "direction":
                variable.set(effect_directions(kind).get(value, value))
            if key == "asset_id":
                asset = next((asset for asset in self._device_pov_assets if asset["id"] == value), None)
                if asset:
                    variable.set(self._asset_label(asset))
        self.effect_reverse.set(bool(params.get("reverse", False)))
        item = next((item for item in (self._effects_catalog or {}).get("effects", []) if item.get("type") == kind), {})
        editable = item.get("editable_params", editable_params(kind)) if kind in THEME_IDS else ()
        if kind == "pov":
            editable = ("asset_id", "brightness")
        self._show_field(self.binding_params, bool(editable))
        for key, entry in self.param_entries.items():
            for widget in (self.param_labels[key], entry):
                self._show_field(widget, key in editable)
        self._show_field(self.reverse_button, kind == "pov")
        self._show_field(self.binding_guide, kind == "pov")

    @staticmethod
    def _show_field(widget, visible):
        if visible:
            widget.grid()
        else:
            widget.grid_remove()

    def _effect_changed(self, _event=None):
        kind = self._choice_id(LIGHTS, self.binding_light.get())
        catalog = (self._effects_catalog or {}).get("effects", [])
        item = next((row for row in catalog if row.get("type") == kind), None)
        defaults = item.get("defaults", {}) if item else {}
        if item is None and kind in THEME_IDS:
            defaults = default_params(kind)
        self._show_effect_params(defaults)
        if not self._bindings:
            self.effects_status.set("本地预览中。请先读取设备绑定，再为手势选择功能和灯效。")
        self._refresh_binding_preview()

    def _pov_binding_changed(self, _event=None):
        selected = self.effect_values["asset_id"].get()
        asset = next((asset for asset in self._device_pov_assets if self._asset_label(asset) == selected), None)
        if asset is not None:
            self.effect_values["brightness"].set(brightness_percent(asset.get("default_brightness", asset.get("brightness", 64))))
        self._refresh_binding_preview()

    def _schedule_binding_preview(self, *_):
        self._binding_preview_generation += 1
        self._cancel_after("_binding_preview_timer")
        self._binding_preview_timer = self.root.after(250, self._refresh_binding_preview)

    def _refresh_binding_preview(self):
        self._cancel_after("_binding_preview_timer")
        self._binding_preview_generation += 1
        generation = self._binding_preview_generation
        kind = self._choice_id(LIGHTS, self.binding_light.get())
        if kind != "pov":
            self.binding_pov_preview.pack_forget()
            self.binding_theme.pack(fill="x")
            if kind in THEME_IDS:
                try:
                    self.binding_theme.show(kind, self._editor_params(kind))
                    self.binding_preview_status.set("预览采用当前编辑区的参数。")
                except (ValueError, TypeError) as exc:
                    self.binding_preview_status.set(str(exc))
                    self.binding_theme.clear("参数尚未填好，暂时无法预览")
            else:
                message = {"none": "此手势不播放灯光", "illumination_toggle": "每次触发切换照明开关",
                           "lights_off": "触发时熄灭自定义灯光"}.get(kind, "此旧版灯效暂无电脑动画")
                self.binding_theme.clear(message)
                self.binding_preview_status.set("选择主题灯效或光绘可查看演示。")
            return
        self.binding_theme.pack_forget()
        self.binding_pov_preview.pack(fill="both", expand=True)
        try:
            params = self._editor_params(kind)
            metadata = next(asset for asset in self._device_pov_assets if asset["id"] == params["asset_id"])
            expected_hash = metadata.get("sha256", metadata.get("hash"))
            if not isinstance(expected_hash, str) or len(expected_hash) != 64:
                raise ValueError("设备目录缺少此图案的内容摘要；绑定可保留，暂不能核验预览。")
            key = (metadata["id"], expected_hash)
            if key in self._binding_pixel_cache:
                self._show_binding_pov(self._binding_pixel_cache[key], params)
                return
            self.binding_pov_preview.set_asset(None, caption="正在查找与魔杖内容一致的本地图案……")
            self.binding_preview_status.set("按图案 ID 和内容摘要核对，不使用同名草稿代替。")
            api = self._pov_api()
            library = self._pov_library
            device_generation = self._device_generation
            roots = [Path(self.directory.get()).expanduser().resolve()/".gesture-trainer", DATA_ROOT]
            def resolve():
                try:
                    asset = self._find_preview_asset(api, library, roots, *key)
                except (OSError, ValueError, TypeError, KeyError):
                    asset = None
                self._put_v4("binding_pixels", generation=device_generation,
                             preview_generation=generation, key=key, asset=asset, params=params)
            threading.Thread(target=resolve, daemon=True, name="wand-preview-backup").start()
        except (ValueError, TypeError, StopIteration) as exc:
            self.binding_preview_status.set(str(exc))
            self.binding_pov_preview.set_asset(None, caption=str(exc))

    @staticmethod
    def _find_preview_asset(api, local_library, roots, ident, expected_hash):
        def match(checked):
            return next((asset for asset in checked["assets"] if asset["id"] == ident and asset["sha256"] == expected_hash), None)

        # Check in-memory pixels too. The file loaders already recalculate hashes.
        try:
            found = match(api.validate_library(local_library))
        except (ValueError, OSError, TypeError, KeyError):
            found = None
        if found is not None:
            return found
        if ident.startswith("builtin."):
            found = match(api.builtin_library()) or match(api.mono_library())
            if found:
                return found
            for release in api.private_releases().values():
                found = match(release)
                if found:
                    return found
            return None
        import os
        seen = set()
        for root in roots:
            if not root.is_dir():
                continue
            for directory, children, files in os.walk(root):
                children[:] = [name for name in children if name not in (".pio", ".venv", ".git", "source", "__pycache__")]
                if "pov-library.json" not in files or ".gesture-trainer" not in Path(directory).parts:
                    continue
                path = Path(directory)/"pov-library.json"
                if path in seen:
                    continue
                seen.add(path)
                try:
                    found = match(api.load_library(path))
                    if found is not None:
                        return found
                except (ValueError, OSError, TypeError, KeyError):
                    continue
        return None

    def _show_binding_pov(self, asset, params):
        if asset is None:
            message = "这张图已安装在魔杖，但本机没有匹配的图案备份，暂时无法预览；绑定仍可保存。"
            self.binding_preview_status.set(message)
            self.binding_pov_preview.set_asset(None, caption=message)
        else:
            edition = self._edition(asset)
            self.binding_preview_status.set(f"已核对杖上图案 · {edition} · 采用编辑区亮度和方向")
            self.binding_pov_preview.set_asset(asset, brightness=params["brightness"], reverse=params["reverse"])

    @staticmethod
    def _edition(asset):
        if not asset.get("builtin"):
            return "自定义"
        if asset["id"] == "builtin.star" or asset.get("source", {}).get("kind") == "text":
            return "彩色版" if asset.get("gradient") else "原白色版"
        return "原彩色图案"

    def _load_color_bindings(self):
        try:
            updated = color_bindings(self._bindings, self._effects_catalog, self._device_pov_assets)
        except (ValueError, KeyError, TypeError) as exc:
            self.effects_status.set(str(exc))
            return
        self._bindings = updated
        self._binding_dirty = True
        self._render_bindings()
        self._binding_selected()
        self.effects_status.set("本地草稿 · 13 个手势均启用，只保留灯效和光绘。保存全部绑定后会清空外部功能。")
        self._refresh_v4()

    def _editor_params(self, kind):
        if kind == "pov":
            selected = self.effect_values["asset_id"].get().strip()
            asset = next((asset for asset in self._device_pov_assets if selected in (asset["id"], self._asset_label(asset))), None)
            if not asset:
                raise ValueError("请从魔杖已经安装的光绘图案中选择；新素材需先 OTA。")
            params = {"asset_id": asset["id"], "brightness": brightness_wire(self.effect_values["brightness"].get()), "reverse": self.effect_reverse.get()}
        elif kind in THEME_IDS:
            params = self._theme_params(kind, self.effect_values)
        else:
            row = self._bindings["bindings"][int(self.binding_gesture.get())]
            params = row["light"]["params"] if row["light"]["type"] == kind else next((item.get("defaults", {}) for item in (self._effects_catalog or {}).get("effects", []) if item.get("type") == kind), {})
        return validate_params(kind, params)

    @staticmethod
    def _asset_label(asset):
        return f"{asset['name']} · {asset['id']}"

    def _position_triggers(self):
        for i, button in enumerate(self.trigger_buttons):
            box=self.binding_tree.bbox(str(i),"trigger") if self.binding_tree.exists(str(i)) else ()
            if box:
                x,y,w,h=box
                button.place(x=x+1,y=y+1,width=w-2,height=h-2)
            else:
                button.place_forget()

    def _can_perform(self):
        return bool(self._runtime_supported and self._bindings and self._binding_id
                    and self._binding_id==self._wand_id and not self._binding_blocked
                    and not self._bindings.get("config_error") and not self._runtime_blocked())

    def _runtime_read_blocked(self):
        return self._runtime_blocked()

    def _runtime_blocked(self):
        return bool(self.busy or self._v4_busy or self._finder or self.critical or self.closing
                    or self._view_thread is not None or self.network_panel.running or self.connection_mode=="ota")

    def _perform(self, operation, number=None):
        if self._runtime_blocked():
            return
        info=self.runtime.info
        if operation=="stop" and info and info["device_id"]==self._wand_id:
            revision=info["bindings_revision"]
        elif self._can_perform():
            revision=self._bindings["revision"]
        else:
            self.effects_status.set(runtime_log.UPGRADE if not self._runtime_supported else "请重新读取设备绑定。")
            return
        device=self._wand_id
        draft=None
        try:
            if operation=="preview":
                number=int(self.binding_gesture.get())
                draft=self._edited_table()["bindings"][number]
            if operation=="trigger" and self._bindings["bindings"][number]!=self._saved_rows[number]:
                row=self._saved_rows[number]
                title=FUNCTIONS[row["function"]["type"]]+" · "+LIGHTS[row["light"]["type"]]
                if not messagebox.askyesno("执行杖上绑定",f"此行有尚未保存的修改。触发将执行杖上已保存的 {title}，继续吗？",parent=self.root):
                    return
        except (ValueError,TypeError) as exc:
            self.effects_status.set(str(exc))
            return
        self._trigger_pending=number
        self.effects_status.set("正在核对设备、绑定版本并请求执行…")
        def work(client):
            return runtime_log.execute(client,device,revision,operation,number,draft)
        def apply(reply):
            trigger=reply["trigger_id"]
            outcome=reply["outcome"]
            message=runtime_log.CODES.get(outcome,outcome)
            if operation!="stop" and outcome in ("executed","light_failed","function_failed"):
                row=draft or self._saved_rows[number]
                function="无功能" if row["function"]["type"]=="none" else ("功能已受理" if reply["function_ok"] else "功能失败")
                light="无灯效" if row["light"]["type"]=="none" else ("灯效已受理" if reply["light_ok"] else "灯效失败")
                message=f"实机 #{trigger} · {function} · {light} · 最终结果见运行日志"
            badge={"executed":"已受理", "disabled":"已禁用", "no_action":"未绑定",
                   "function_failed":"功能失败", "light_failed":"灯效失败"}.get(outcome,"")
            self._recent_action=(number,badge,time.monotonic()+1.8)
            self.effects_status.set(message)
            self.runtime.note.set(message)
            self.runtime.follow=(reply["boot_id"],trigger) if trigger else None
            self.runtime.until=time.monotonic()+2.5
            self.runtime.request()
        self._device_job("实机操作",work,apply)

    def _edited_table(self):
        kind = self._choice_id(LIGHTS,self.binding_light.get())
        params = self._editor_params(kind) if kind != "none" else {}
        return edit_binding(self._bindings,int(self.binding_gesture.get()),
            self._choice_id(FUNCTIONS,self.binding_function.get()),self.binding_parameter.get().strip(),
            kind,params,enabled=self.binding_enabled.get())

    def _apply_binding(self):
        try:
            self._bindings = self._edited_table()
            self._binding_dirty = True
            self._render_bindings()
            self.effects_status.set("已应用到本地编辑，尚未写入魔杖。点击“保存全部绑定”后核对设备回读。")
        except (TypeError, ValueError) as exc:
            self.effects_status.set(str(exc))
        self._refresh_v4()

    def _commit_bindings(self, name, payload, apply):
        self._device_job(name, lambda client:client.save_binding(payload), apply, verify_id=self._binding_id)

    def _save_bindings(self):
        if not self._bindings or self._binding_blocked:
            return
        payload = {"expected_revision": self._bindings["revision"], "bindings": deepcopy(self._bindings["bindings"])}
        def apply(value):
            self._bindings = validate_bindings(value)
            self._saved_rows = deepcopy(self._bindings["bindings"])
            self._binding_dirty = False
            self._render_bindings()
            self.effects_status.set(f"设备已保存并回读全部绑定 · 版本 {value['revision']}")
        self._commit_bindings("正在保存绑定", payload, apply)

    def _restore_bindings(self):
        if self._binding_blocked or not self._bindings or not self._bindings.get("config_error"):
            return
        if not messagebox.askyesno("恢复损坏的绑定配置", "将使用当前表中显示的全部 13 个手势设置，重写魔杖报告损坏的绑定配置。\n请先核对启用、功能与灯效。确认恢复？", parent=self.root):
            return
        payload = {"expected_revision": self._bindings["revision"], "bindings": deepcopy(self._bindings["bindings"]), "reset": True}
        def apply(value):
            self._bindings = validate_bindings(value)
            self._saved_rows = deepcopy(self._bindings["bindings"])
            self._binding_dirty = False
            self._render_bindings()
            self.effects_status.set("设备已恢复并回读绑定配置。")
        self._commit_bindings("正在恢复绑定配置", payload, apply)

    def _presets_path(self):
        return Path(self.directory.get()).expanduser().resolve()/".gesture-trainer/effect-presets.json"

    def _load_personal_presets(self):
        try:
            self._personal_presets = load_presets(self._presets_path())
        except (ValueError, OSError) as exc:
            self._personal_presets = []
            self.theme_status.set(str(exc))
        self._render_themes()

    def _render_themes(self):
        catalog = (self._effects_catalog or {}).get("effects", [])
        self._theme_rows = []
        for kind in THEME_IDS:
            item = next((item for item in catalog if item.get("type") == kind), None)
            self._theme_rows.append({"type": kind, "name": LIGHTS[kind], "params": deepcopy(item["defaults"]) if item else default_params(kind), "builtin": True})
        self._theme_rows.extend(deepcopy(self._personal_presets))
        self.theme_list.delete(0, "end")
        for item in self._theme_rows:
            self.theme_list.insert("end", ("预设 · " if item.get("builtin") else "我的 · ")+item["name"])
        self.binding_preset_combo.configure(values=[f"{i+1}. {item['name']}" for i, item in enumerate(self._theme_rows) if item.get("params") is not None])
        if self._theme_rows:
            self.theme_list.selection_set(0); self._theme_selected()

    def _theme_selected(self, _event=None):
        selected = self.theme_list.curselection()
        if not selected:
            return
        row = self._theme_rows[selected[0]]
        self.theme_kind = row["type"]
        self.theme_name.set(row["name"])
        params = row.get("params")
        if params is None:
            self.theme_save_button.configure(state="disabled")
            for widget in self.theme_entries.values():
                widget.configure(state="disabled")
            self.theme_status.set("请先读取魔杖预设，确保参数与安装的固件一致。")
            return
        item = next((item for item in (self._effects_catalog or {}).get("effects", []) if item.get("type") == self.theme_kind), {})
        editable = item.get("editable_params", editable_params(self.theme_kind))
        for key, variable in self.theme_values.items():
            value = params.get(key, "")
            variable.set(", ".join(value) if isinstance(value, list) else str(value))
            if key == "brightness":
                variable.set(brightness_percent(value))
            elif key == "direction":
                variable.set(effect_directions(self.theme_kind).get(value, value))
            for widget in (self.theme_labels[key], self.theme_entries[key]):
                self._show_field(widget, key in editable)
        self.theme_save_button.configure(state="normal")
        self._refresh_theme_preview()

    @staticmethod
    def _theme_params(kind, values):
        try:
            result = {key: int(values[key].get()) for key in ("duration_ms", "period_ms", "start_led", "end_led", "tail")}
        except ValueError as exc:
            raise ValueError("请用整数填写时长、周期、灯珠范围和拖尾长度。") from exc
        result.update(brightness=brightness_wire(values["brightness"].get()),
                      colors=[v.strip() for v in values["colors"].get().split(",")],
                      direction=GestureApp._choice_id(effect_directions(kind), values["direction"].get()))
        return result

    def _save_theme(self):
        try:
            params = self._theme_params(self.theme_kind, self.theme_values)
            params = validate_params(self.theme_kind, params)
            name = simpledialog.askstring("另存为我的灯效", "给这款灯效起个名字：", initialvalue=self.theme_name.get()+" · 我的", parent=self.root)
            if name is None:
                return
            rows = self._personal_presets + [{"id": uuid.uuid4().hex, "name": name.strip(), "type": self.theme_kind, "params": params}]
            self._personal_presets = save_presets(self._presets_path(), rows)
            self._render_themes()
            self.theme_list.selection_clear(0, "end"); self.theme_list.selection_set(len(self._theme_rows)-1); self._theme_selected()
            self.theme_status.set("已保存个人灯效。现有手势绑定保持原参数。")
        except (ValueError, OSError) as exc:
            self.theme_status.set(str(exc))

    def _schedule_theme_preview(self, *_):
        self._cancel_after("_theme_refresh_timer")
        self._theme_refresh_timer = self.root.after(250, self._refresh_theme_preview)

    def _refresh_theme_preview(self):
        self._cancel_after("_theme_refresh_timer")
        try:
            params = self._theme_params(self.theme_kind, self.theme_values)
            self.theme_preview.show(self.theme_kind, params)
            self.theme_status.set("另存后，可在「手势效果」中复制这款灯效。")
        except (ValueError, TypeError) as exc:
            self.theme_status.set(str(exc))
            self.theme_preview.clear("参数尚未填好，暂时无法预览")

    def _binding_preset_changed(self, _event=None):
        try:
            index = int(self.binding_preset.get().split(".", 1)[0])-1
            item = self._theme_rows[index]
            self.binding_light.set(LIGHTS[item["type"]])
            self._show_effect_params(deepcopy(item["params"]))
            self._refresh_binding_preview()
            self.effects_status.set("已将预设参数复制到编辑区；请应用到本地，再保存全部绑定。")
        except (ValueError, IndexError, TypeError):
            self.effects_status.set("请选择有效的灯效预设。")

    def _pov_api(self):
        if self.pov_api is None:
            from console.bindings import pov_library
            self.pov_api = pov_library
        return self.pov_api

    def _pov_path(self):
        return Path(self.directory.get()).expanduser().resolve()/".gesture-trainer/pov-library.json"

    def _load_local_pov(self):
        self._cancel_pov_draft()
        self._binding_pixel_cache.clear()
        try:
            folder = Path(self.directory.get()).expanduser().resolve()
            path = self._pov_path()
            api = self._pov_api()
            if path.is_file():
                self._pov_library = api.load_library(path)
            elif getattr(self, "storage", None) == api.private_root().parent:
                self._pov_library = api.private_releases().get("color") or api.builtin_library()
            else:
                self._pov_library = api.builtin_library()
            legacy = api.is_mono_library(self._pov_library)
            if legacy:
                self._pov_library = api.color_library(self._pov_library)
            self._pov_directory = self.directory.get()
            self._render_pov()
            self.pov_status.set("已预览彩色版。保存本地修改时会备份旧库，杖上版本请到手势效果查看。" if legacy else
                                "这里显示本地素材，杖上实际版本请到「手势效果」核对。")
        except (OSError, ValueError, ImportError) as exc:
            self._pov_library = None
            self.pov_list.delete(0, "end")
            self.pov_meta.set("")
            self.pov_status.set(str(exc))
            self.pov_preview.set_asset(None, caption=str(exc))
        if self._v4_ready:
            if self.binding_light.get() == LIGHTS["pov"]:
                self._schedule_binding_preview()
            self._refresh_v4()

    def _render_pov(self, selected_id=None):
        self.pov_list.delete(0, "end")
        for asset in self._pov_library["assets"]:
            self.pov_list.insert("end", self._edition(asset) + " · " + asset["name"])
        selected_id = selected_id or self._pov_library["assets"][4]["id"]
        index = next((i for i, asset in enumerate(self._pov_library["assets"]) if asset["id"] == selected_id), 0)
        if self._pov_library["assets"]:
            self.pov_list.selection_set(index)
            self.pov_list.see(index)
        self._pov_selected()

    def _selected_asset(self):
        selected = self.pov_list.curselection()
        return self._pov_library["assets"][selected[0]] if selected and self._pov_library else None

    def _pov_selected(self, _event=None):
        asset = self._selected_asset()
        if asset is None:
            return
        self._cancel_pov_draft()
        self._loading_pov_form = True
        try:
            source = asset.get("source", {})
            self.pov_text.set(source.get("text", ""))
            self.pov_color.set(source.get("color", "#ffffff"))
            if asset.get("builtin") or Path(self.pov_font.get()).name != source.get("font"):
                self.pov_font.set("")
            self.pov_rows.set(str(asset["rows"]))
            self.pov_direction.set("杖竖直，向右挥" if asset["direction"] == "v_left_right" else "杖水平，向下挥")
            self.pov_mirror.set(asset.get("mirror", False))
        finally:
            self._loading_pov_form = False
        self.pov_status.set("正在预览本地素材。镜像只改变内容，反向演示只改变挥动方向。")
        self._show_pov_asset(asset, draft=False)
        self._refresh_v4()

    def _reverse_pov_demo(self):
        if self.pov_preview.asset is not None:
            self.pov_preview.set_asset(self.pov_preview.asset, reverse=self.pov_reverse.get())

    def _show_pov_asset(self, asset, *, draft):
        self.pov_preview.set_asset(asset, reverse=self.pov_reverse.get())
        source = asset.get("source", {})
        source_text = "原始文字："+source["text"] if source.get("kind") == "text" else "原始图片："+source.get("file", "")+"（仅保留点阵与来源摘要）" if source.get("kind") == "image" else "工程内置图案"
        if asset.get("gradient"):
            source_text = "渐变 " + " → ".join(asset["gradient"]["colors"])
        version = "未保存草稿" if draft else "本地 · " + self._edition(asset)
        self.pov_meta.set(f"{version} · {asset['name']} · {asset['rows']} 帧 × 41 灯 · {asset['rows']*.01:.2f} 秒 · 默认亮度 {brightness_percent(asset.get('brightness',255))}%\n{source_text}")
        self.pov_delete_button.configure(state="disabled" if draft or asset.get("builtin") else "normal")

    def _copy_pov(self):
        asset = self._selected_asset()
        if asset is None:
            return
        try:
            if not asset.get("builtin"):
                self.pov_status.set("当前已经是自定义图案；可调整输入后生成新的图案。")
                return
            self._cancel_pov_draft()
            self.draft_asset = self._pov_api().add_asset(self._pov_library, asset)["assets"][-1]
            self.pov_list.selection_clear(0, "end")
            self._show_pov_asset(self.draft_asset, draft=True)
            self.pov_status.set("已复制为草稿，点击「加入素材库」才保存。")
            self._refresh_v4()
        except (ValueError, OSError) as exc:
            self.pov_status.set(str(exc))

    def _calibrate(self, _event=None):
        try:
            if self._pov_directory != self.directory.get():
                self._load_local_pov()
            folder = self.directory.get()
            asset = self._pov_api().make_text_asset("F12", name="F12 方向校准", font_path=self.pov_font.get().strip() or None, **self._pov_options())
            dialog = tk.Toplevel(self.root)
            dialog.title("F12 方向校准 · 电脑演示")
            dialog.transient(self.root)
            preview = PovPreview(dialog, autoplay=True)
            preview.pack(fill="both", expand=True, padx=15, pady=12)
            preview.set_asset(asset, reverse=self.pov_reverse.get())
            def save():
                try:
                    if folder != self.directory.get():
                        raise ValueError("目录已改变，请重新打开方向校准。")
                    library = self._pov_api().add_asset(self._pov_library, asset)
                    self._save_local_library(library, asset["id"])
                    self.notebook.select(self.pages["灯光光绘"]); self.light_tabs.select(1)
                    dialog.destroy()
                except (ValueError, OSError) as exc:
                    self.pov_status.set(str(exc))
            ttk.Button(dialog, text="加入素材库", command=save).pack(pady=10)
            return "break"
        except (ValueError, OSError) as exc:
            self.pov_status.set(str(exc))

    def _pov_options(self):
        try:
            rows = int(self.pov_rows.get())
        except ValueError as exc:
            raise ValueError("播放帧数须为 2～128 的整数") from exc
        if not 2 <= rows <= 128:
            raise ValueError("播放帧数须为 2～128")
        return {"color": self.pov_color.get(), "rows": rows,
                "direction": "v_left_right" if self.pov_direction.get() == "杖竖直，向右挥" else "h_top_down",
                "mirror": self.pov_mirror.get()}

    def _save_local_library(self, library, selected_id=None):
        if self._pov_directory != self.directory.get() or self._pov_library is None:
            raise ValueError("目录已改变或素材库读取失败，请先重新读取本地库。")
        api = self._pov_api()
        path = self._pov_path()
        if path.is_file():
            previous = api.load_library(path)
            if api.color_library(previous) != self._pov_library:
                raise ValueError("本地素材库已变化，请重新读取后再保存。")
            if api.is_mono_library(previous):
                api.migrate_working_library(path)
        api.save_library(path, library)
        self._pov_library = library
        self._binding_pixel_cache.clear()
        self._render_pov(selected_id)
        self.pov_status.set("已保存本地素材库。魔杖未改变；确认预览后再上传光绘固件。")
        self._refresh_v4()

    def _make_text(self):
        self._schedule_pov_draft("text", immediate=True)

    def _make_image(self):
        path = filedialog.askopenfilename(parent=self.root, title="选择光绘图片", filetypes=(("图片", "*.png *.jpg *.jpeg *.bmp *.webp *.gif"), ("所有文件", "*")))
        if not path:
            return
        self._draft_source = ("image", path)
        self._schedule_pov_draft(immediate=True)

    def _cancel_pov_draft(self):
        self._draft_generation += 1
        self._cancel_after("_draft_timer")
        self.draft_asset = self._draft_source = None
        self._draft_pending = False

    def _schedule_pov_draft(self, source=None, *, immediate=False):
        if not self._v4_ready or self._loading_pov_form:
            return
        if source == "text" or self._draft_source is None:
            self._draft_source = ("text", None)
        self._draft_generation += 1
        self._draft_pending = True
        self.draft_asset = None
        self.pov_list.selection_clear(0, "end")
        self.pov_delete_button.configure(state="disabled")
        self.pov_meta.set("正在生成草稿…")
        self._cancel_after("_draft_timer")
        self._draft_timer = self.root.after(0 if immediate else 250, self._generate_pov_draft)
        self.pov_status.set("正在准备内存草稿；尚未加入素材库。")
        self._refresh_v4()

    def _generate_pov_draft(self):
        self._draft_timer = None
        generation, directory = self._draft_generation, self.directory.get()
        try:
            options = self._pov_options()
            source = self._draft_source
            text, font = self.pov_text.get(), self.pov_font.get().strip() or None
            api = self._pov_api()
        except (ValueError, OSError) as exc:
            self._draft_pending = False
            self.pov_meta.set("")
            self.pov_status.set(str(exc)); self.pov_preview.set_asset(None, caption=str(exc))
            self._refresh_v4(); return
        def generate():
            try:
                asset = api.make_image_asset(source[1], **options) if source[0] == "image" else api.make_text_asset(text, font_path=font, **options)
                self._put_v4("pov_draft", draft_generation=generation, directory=directory, asset=asset)
            except Exception as exc:
                self._put_v4("pov_draft", draft_generation=generation, directory=directory, error=str(exc))
        threading.Thread(target=generate, daemon=True, name="wand-pov-draft").start()

    def _save_pov_draft(self):
        if self.draft_asset is None or self._draft_pending:
            return
        try:
            asset = self.draft_asset
            self._save_local_library(self._pov_api().add_asset(self._pov_library, asset), asset["id"])
        except (ValueError, OSError) as exc:
            self.pov_status.set(str(exc))

    def _discard_pov_draft(self):
        self._cancel_pov_draft()
        if not self._pov_library:
            self._load_local_pov()
            return
        self._render_pov()
        self.pov_status.set("已放弃内存草稿；素材库没有变化。")
        self._refresh_v4()

    def _delete_pov(self):
        asset = self._selected_asset()
        if not asset or asset.get("builtin"):
            return
        try:
            bound = [row["light"]["params"].get("asset_id") for row in (self._bindings or {}).get("bindings", []) if row["light"]["type"] == "pov"]
            library = self._pov_api().remove_asset(self._pov_library, asset["id"], bound_ids=bound)
            self._save_local_library(library)
        except (ValueError, OSError) as exc:
            self.pov_status.set(str(exc))

    def _pick_color(self):
        color = self.pov_color.get()
        try:
            self.root.winfo_rgb(color)
        except tk.TclError:
            color = "#ffffff"
        chosen = colorchooser.askcolor(color, parent=self.root)[1]
        if chosen:
            self.pov_color.set(chosen)

    def _pick_font(self):
        path = filedialog.askopenfilename(parent=self.root, title="选择包含所需文字的字体", filetypes=(("字体", "*.ttf *.otf *.ttc"), ("所有文件", "*")))
        if path:
            self.pov_font.set(path)

    def _deploy(self, action):
        try:
            directory, _, host, _ = self._settings()
            seconds = self._duration()
            library = deepcopy(self._pov_library) if action == "pov" else None
            if action == "pov" and library is None:
                raise ValueError("请先读取或生成本地光绘素材库")
            if action == "pov" and self._pov_directory != self.directory.get():
                raise ValueError("手势目录已改变，请先重新读取本地光绘库并确认预览。")
            result_path = None
            if action in ("model","color"):
                result_path, problem = current_model_v3(directory)
                if result_path is None:
                    raise ValueError(problem)
            callback = self.deploy_callback
            if callback is None:
                from console.firmware.deployment_v4 import deploy_v4
                callback = deploy_v4
        except (ValueError, OSError, ImportError) as exc:
            self._error(str(exc)); return
        self._log_cancel.set()
        name = {"model": "上传", "color": "上传", "support": "更新采集支持", "network":"升级网络", "pov": "光绘上传"}[action]
        expected = self._wand_id
        self._start(name, lambda: callback(host, directory, seconds, self.cancel, self._emit,
            action=action, result_path=result_path, pov_library=library, selected_id=expected))
        self.notebook.select(self.pages["采集训练"])

    def _upload(self):
        self._deploy("model")

    def _bootstrap(self):
        self._deploy("support")

    def _upload_pov(self):
        self._deploy("pov")

    def _raw_upload(self):
        path = filedialog.askopenfilename(parent=self.root, title="选择应用固件 firmware.bin", filetypes=(("应用固件", "*.bin"),))
        if not path:
            return
        from console.firmware.deployment import (upload_firmware, _validate_firmware, DeploymentError,
                                LegacyFirmwareError, _root_mode, get_capabilities)
        try:
            _validate_firmware(Path(path))
            digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except (OSError, DeploymentError) as exc:
            self._error(str(exc)); return
        if not messagebox.askyesno("确认安装所选固件", f"所选文件：{path}\n\n手动固件会替换应用与其中的模型/光绘库。旧固件不保证第四版设置兼容。\n确认这是你要安装的魔杖应用固件？", parent=self.root):
            return
        host = self.host.get()
        selected_id = self._wand_id
        self._log_cancel.set()
        def work():
            identity = {"expected_device_id":selected_id} if selected_id else {}
            # Resolve the selected device before requesting its switch to the
            # OTA access point. A direct OTA address intentionally stays manual.
            if _root_mode(host) == "normal":
                try:
                    capabilities = get_capabilities(host)
                except LegacyFirmwareError:
                    capabilities = {}
                if selected_id and capabilities.get("device_id") != selected_id:
                    raise DeploymentError("当前地址对应的设备身份已变化，未进入 OTA。请重新查找魔杖。")
                version = capabilities.get("device_control_version", 0)
                if type(version) is int and version >= 4 and capabilities.get("device_id"):
                    identity = {"expected_device_id": capabilities["device_id"],
                                "expected_model_bundle": capabilities.get("model_bundle_sha256"),
                                "expected_pov_library": capabilities.get("pov_library_sha256")}
                else:
                    self._emit("log", message="设备没有可核验的第四版身份，继续按所选固件的手动上传方式处理。")
            return upload_firmware(host, Path(path), self.cancel, self._emit,
                                   expected_firmware_sha256=digest, **identity)
        self._start("上传", work)
        self.notebook.select(self.pages["采集训练"])

    def _view_changed(self):
        if not self.view_enabled.get():
            self._view_cancel.set()
            self.device_status.set("正在结束查看，等待设备确认恢复偏好……")
            return
        if self.busy or self._v4_busy or not self._v4_supported:
            self.view_enabled.set(False); return
        self.device_tabs.select(1)
        host, generation = self.host.get(), self._device_generation
        port = (self.capabilities or {}).get("capture_port", 8081)
        self._view_cancel = threading.Event()
        cancel = self._view_cancel
        self._motion_frames.clear(); self._motion_filtered.clear()
        self._motion_filter, self._motion_key = Filter(), None
        self.motion_trace.reset_view()
        def emit(kind, **value):
            self._put_v4("motion" if kind == "frames" else "view_status", generation=generation, **value)
        expected_id = self._wand_id
        def work():
            error = None
            try:
                observe_motion(host, cancel, emit, port=port, **({"expected_id":expected_id} if expected_id else {}))
            except Exception as exc:
                error = exc
            self._put_v4("view_done", generation=generation, error=error)
        self._view_thread = threading.Thread(target=work, daemon=True, name="wand-view")
        self._view_thread.start(); self._refresh_v4()

    def _logs_changed(self):
        if not self.logs_enabled.get():
            self._log_cancel.set(); return
        if self._log_thread is not None:
            self.logs_enabled.set(False)
            self._log_cancel.set()
            return
        host, generation = self.host.get(), self._device_generation
        self._log_cancel = threading.Event(); cancel = self._log_cancel
        def emit(kind, **value):
            self._put_v4("log_line", generation=generation, message=value.get("message", ""))
        def work():
            error = None
            try:
                observe_logs(host, cancel, emit)
            except Exception as exc:
                error = exc
            self._put_v4("log_done", generation=generation, error=error)
        self._log_thread = threading.Thread(target=work, daemon=True, name="wand-device-log")
        self._log_thread.start()

    def _append_device_log(self, message):
        self.device_log.configure(state="normal")
        self.device_log.insert("end", str(message)+"\n")
        if int(self.device_log.index("end-1c").split(".")[0]) > 1800:
            self.device_log.delete("1.0", "300.0")
        self.device_log.see("end"); self.device_log.configure(state="disabled")

    def _clear_device_log(self):
        self.device_log.configure(state="normal"); self.device_log.delete("1.0", "end"); self.device_log.configure(state="disabled")

    def _save_device_log(self):
        path = filedialog.asksaveasfilename(parent=self.root, title="保存当前设备日志", defaultextension=".log", filetypes=(("日志", "*.log"),))
        if path:
            try:
                Path(path).write_text(self.device_log.get("1.0", "end-1c"), encoding="utf-8")
            except OSError as exc:
                self.device_status.set(str(exc))

    def _draw_motion(self, frames):
        for frame in frames:
            key = frame["stream_id"], frame["seq"], frame["t_us"]
            if self._motion_key and key[0] == self._motion_key[0] and key[2] <= self._motion_key[2]:
                continue
            self._motion_frames.append(frame)
            self._motion_filtered.append(self._motion_filter.feed(frame))
            self._motion_key = key
        self.motion_trace.set_data(list(self._motion_frames), filtered_frames=list(self._motion_filtered), live=True)

    def _display_trial(self, record):
        super()._display_trial(record)
        if not self._bindings:
            return
        candidates = record.get("candidates", [])
        classifications = [candidate.get("classification", {}) for candidate in candidates]
        accepted = [item for item in classifications if item.get("accepted") and type(item.get("prediction")) is int and item["prediction"] in range(13)]
        descriptions = []
        for item in accepted:
            row = self._bindings["bindings"][item["prediction"]]
            response = "已禁用" if not row["enabled"] else combination(row)
            descriptions.append(f"手势 {row['id']}：{response}")
        if descriptions:
            self.trial_info.set("设备响应预期（已读取的绑定快照）："+"；".join(descriptions)+"。试练不会执行绑定。")

    def _poll_v4(self):
        latest = None
        for kind, payload in pending(self._v4_queue, 100):
            if payload.get("generation", self._device_generation) != self._device_generation:
                if kind == "device_done":
                    self._v4_busy = False
                elif kind == "view_done":
                    self._view_thread = None; self.view_enabled.set(False)
                elif kind == "log_done":
                    self._log_thread = None; self.logs_enabled.set(False)
                self.refresh()
                continue
            if kind == "runtime":
                self.runtime.accept(payload["token"],payload["value"])
            elif kind == "network":
                if payload["action"]=="progress":
                    self.network_panel.progress(payload["data"])
                elif payload["action"]=="measured":
                    self.network_panel.measured(payload["data"], self.capabilities)
                else:
                    self.network_panel.accept(payload["data"], payload.get("caps",self.capabilities))
            elif kind == "device_done":
                self._v4_busy = False
                if payload.get("name")=="实机操作":
                    self._trigger_pending=None
                    if payload.get("error"):
                        msg=str(payload["error"])
                        self.effects_status.set(msg)
                        self.runtime.note.set(msg)
                        self.runtime.request()
                        self.refresh()
                        continue
                if payload.get("error"):
                    error = payload["error"]
                    self._v4_supported = False
                    self.device_status.set(str(error))
                    self.effects_status.set(str(error))
                    self._append_device_log(str(error))
                    if self._device_state:
                        self.recognition_enabled.set(self._device_state["recognition_enabled"])
                        self.debug_enabled.set(self._device_state["debug_enabled"])
                    # An uncertain write must be explicitly read back, never replayed.
                    self._device_settings = None
                elif payload.get("apply"):
                    try:
                        payload["apply"](payload["result"])
                    except (ValueError, DeviceError) as exc:
                        self.device_status.set(str(exc)); self.effects_status.set(str(exc))
                self.refresh()
            elif kind == "motion":
                latest = payload["frames"]
            elif kind == "session_released":
                self._check_state_pending = True
            elif kind == "device_restarting":
                self.runtime.reset()
                self._runtime_supported=False
                self.device_identity.set("固件正在更新，重新联网后请点击「查找魔杖」核对地址。")
                self._device_state = self._device_settings = None
                self._v4_supported = False
                self.device_status.set("固件正在更新；重启后的识别、调试与运行状态尚未读取。")
            elif kind == "binding_pixels":
                if payload["preview_generation"] == self._binding_preview_generation:
                    self._binding_pixel_cache[payload["key"]] = payload["asset"]
                    self._show_binding_pov(payload["asset"], payload["params"])
            elif kind == "pov_draft":
                if payload["draft_generation"] != self._draft_generation or payload["directory"] != self.directory.get():
                    continue
                self._draft_pending = False
                self.draft_asset = payload.get("asset")
                self.pov_list.selection_clear(0, "end")
                if self.draft_asset is None:
                    self.pov_meta.set("")
                    self.pov_preview.set_asset(None, caption=payload["error"])
                    self.pov_status.set(payload["error"])
                else:
                    self._show_pov_asset(self.draft_asset, draft=True)
                    self.pov_status.set("未保存草稿 · 仅在电脑预览。点击“加入素材库”才保存；不会自动上传。")
                self._refresh_v4()
            elif kind == "view_status":
                self.device_status.set(payload.get("message", ""))
            elif kind == "view_done":
                self._view_thread = None; self.view_enabled.set(False)
                if payload.get("error"):
                    self.device_status.set(str(payload["error"])); self._append_device_log(str(payload["error"]))
                self.refresh()
                if not self.closing:
                    self._read_device()
            elif kind == "log_line":
                self._append_device_log(payload["message"])
            elif kind == "log_done":
                self._log_thread = None; self.logs_enabled.set(False)
                if payload.get("error"):
                    self._append_device_log(str(payload["error"]))
        if latest:
            self._draw_motion(latest)
        if self._check_state_pending and not self._finder and not self.busy and not self._v4_busy and self._view_thread is None:
            self._check_state_pending = False
            self._read_device()
        now = time.monotonic()
        if self._state_poll_until > 0 and now >= self._state_poll_until:
            self._state_poll_until = -1.
        elif not self._finder and self._state_poll_until > 0 and now >= self._state_poll_next and not self.busy and not self._v4_busy and self._view_thread is None:
            self._state_poll_next = now+.3
            self._device_job("正在核对模式切换", lambda c: {"state": c.state()}, self._apply_device)
        if self.closing and not self.busy and not self._v4_busy and self._view_thread is None and self._log_thread is None:
            self._destroy(); return
        self.runtime.tick(self._runtime_read_blocked())
        self._refresh_v4()
        self.root.after(50, self._poll_v4)

    def _close(self):
        if self._finder:
            self._finder.cancel()
        if self.critical:
            super()._close(); return
        self._view_cancel.set(); self._log_cancel.set()
        self.network_panel.stop()
        if self._v4_busy or self._view_thread or self._log_thread:
            self.closing = True
            if self.busy:
                self._stop()
            return
        super()._close()

    def _destroy(self):
        if self._finder:
            self._finder.cancel()
        self.network_panel.stop()
        self._view_cancel.set(); self._log_cancel.set()
        self._draft_generation += 1
        self._binding_preview_generation += 1
        super()._destroy()
