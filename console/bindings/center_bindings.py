"""Two visible versions of each gesture: installed and draft."""

from copy import deepcopy
from pathlib import Path
from console.app.tasks import start_worker
import tkinter as tk
from tkinter import ttk, messagebox

from console.storage.paths import BUNDLE, DATA_ROOT
from console.bindings import binding_drafts as bd
from console.bindings.effects import FUNCTIONS, LIGHTS, brightness_percent, brightness_wire, color_bindings
from console.ui.components.gesture_reference import GUIDE_REGIONS
from console.device.device_client import DeviceError


from console.bindings.effects import (
    DIRECTIONS, THEME_IDS, default_params, effect_directions, editable_params, validate_params,
)
from console.capture.gestures import GESTURES
from console.ui.components.pov_preview import PovPreview
from console.ui.components.theme_preview import ThemePreview


class BindingEditor:
    def _initialize_bindings(self, root):
        self._binding_id = ""
        self._binding_blocked = False
        self._saved_rows = []
        self._bindings = self._effects_catalog = None
        self._device_pov_assets = []
        self._binding_pixel_cache = {}
        self._binding_preview_generation = 0
        self._binding_preview_timer = None
        self.effects_status = tk.StringVar(root)
        self.binding_save_hint = tk.StringVar(root)
        self.binding_gesture = tk.StringVar(root, value="0")
        self.binding_enabled = tk.BooleanVar(root, value=True)
        self.binding_function = tk.StringVar(root, value=FUNCTIONS["none"])
        self.binding_parameter = tk.StringVar(root)
        self.binding_light = tk.StringVar(root, value=LIGHTS["none"])
        self.effect_values = {key: tk.StringVar(root) for key in
            ("colors", "brightness", "duration_ms", "period_ms", "start_led", "end_led", "tail", "direction", "asset_id")}
        self.effect_reverse = tk.BooleanVar(root, value=False)
        self.binding_preset = tk.StringVar(root)

    def _layout_bindings(self, parent):
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(2, weight=1)
        head = ttk.Frame(parent,padding=(12,8),style="Card.TFrame")
        head.grid(row=0,column=0,sticky="ew",padx=16,pady=8)
        row = ttk.Frame(head, style="Card.TFrame"); row.pack(fill="x", pady=(6, 0))
        self.bindings_read_button = ttk.Button(row, text="重新读取绑定", command=self._read_bindings)
        self.bindings_save_button = ttk.Button(row, text="保存绑定到魔杖", style="Primary.TButton",
                                               command=self._save_bindings)
        self.bindings_reset_button = ttk.Button(row, text="恢复损坏配置", command=self._restore_bindings)
        self.color_bindings_button = ttk.Button(row, text="载入 13 款纯灯效", command=self._load_color_bindings)
        ttk.Label(head, textvariable=self.effects_status, style="CardMuted.TLabel", wraplength=1100).pack(anchor="w", pady=(8, 0))
        body = ttk.Panedwindow(parent, orient="horizontal")
        body.grid(row=2, column=0, sticky="nsew", padx=16, pady=(0, 16))
        listing = ttk.Frame(body, padding=12, style="Card.TFrame")
        editor = ttk.Frame(body, padding=16, style="Card.TFrame")
        body.add(listing, weight=1); body.add(editor, weight=2)
        ttk.Style().configure("Binding.Treeview",rowheight=21)
        self.binding_tree = ttk.Treeview(listing,style="Binding.Treeview", columns=("enabled", "function", "light", "trigger"), show="tree headings", height=13, selectmode="browse")
        self.binding_tree.heading("#0", text="手势"); self.binding_tree.column("#0", width=133)
        for key, label, width in (("enabled", "启用", 45), ("function", "功能", 94), ("light", "灯效", 94), ("trigger","试播已保存",104)):
            self.binding_tree.heading(key, text=label); self.binding_tree.column(key, width=width)
        listing.columnconfigure(0, weight=1); listing.rowconfigure(0, weight=1)
        self.binding_tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(listing, command=self.binding_tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.trigger_buttons = []
        for n in range(13):
            button = tk.Button(self.binding_tree,text="▶ 播放已保存",command=lambda i=n:self._perform("trigger", i, origin="row"),
                               bd=0,highlightthickness=0,relief="flat",fg="#1558ac",bg="#e4efff",
                               activebackground="#c3dbff",cursor="hand2",pady=0,padx=0)
            self.trigger_buttons.append(button)
        self.binding_tree.configure(yscrollcommand=lambda *args:(scroll.set(*args),self._position_triggers()))
        self.binding_tree.bind("<Configure>",lambda _:self._position_triggers())
        self.binding_tree.bind("<ButtonRelease-1>",lambda _:self._position_triggers(),add="+")
        self.binding_tree.bind("<<TreeviewSelect>>", self._binding_selected)
        preview = ttk.LabelFrame(listing, text="电脑预览 · 仅在电脑显示", padding=8)
        preview.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.binding_preview_status = tk.StringVar(self.root, value="选择灯效即可预览；选择“无灯效”不会亮灯。")
        ttk.Label(preview, textvariable=self.binding_preview_status, wraplength=480).pack(anchor="w", pady=(0, 5))
        self.binding_theme = ThemePreview(preview, compact=True)
        self.binding_theme.pack(fill="x")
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
        self.binding_guide = ttk.Label(params, text="紫灯常亮后先停稳，10 秒内沿箭头直线平扫。播放一次后退出。",
                                       justify="left", wraplength=440)
        self.binding_guide.grid(row=len(labels)+1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        preset_box = ttk.Frame(editor, style="Card.TFrame")
        preset_box.grid(row=7, column=0, columnspan=2, sticky="ew", pady=5)
        ttk.Label(preset_box, text="复制灯效预设", style="Card.TLabel").pack(side="left", padx=(0, 8))
        self.binding_preset_combo = ttk.Combobox(preset_box, textvariable=self.binding_preset, state="readonly", width=24)
        self.binding_preset_combo.pack(side="left", fill="x", expand=True)
        self.binding_preset_combo.bind("<<ComboboxSelected>>", self._binding_preset_changed)
        self.draft = None
        self.loading = False
        self.persist_timer = None
        self.form = dict(
            enabled=self.binding_enabled,
            function=self.binding_function,
            parameter=self.binding_parameter,
            light=self.binding_light,
            reverse=self.effect_reverse,
            **self.effect_values,
        )
        for var in self.form.values():
            var.trace_add("write", self._changed)
        bar = self.bindings_read_button.master
        self.bindings_read_button.pack(side="left")
        self.diff_button = ttk.Button(bar, text="查看修改", command=self._diff)
        self.diff_button.pack(side="left", padx=5)
        self.discard_all = ttk.Button(bar, text="放弃全部修改", command=lambda: self._undo(True))
        self.discard_all.pack(side="left")
        self.color_bindings_button.pack(side="left", padx=5)
        self.bindings_save_button.pack(side="right")
        self.bind_label = tk.StringVar(value="请先查找魔杖或重新读取绑定")
        status_row = ttk.Frame(bar.master, style="Card.TFrame")
        status_row.pack(fill="x")
        ttk.Label(status_row, textvariable=self.binding_save_hint, style="CardMuted.TLabel").pack(side="right")
        ttk.Label(status_row, textvariable=self.bind_label, style="Card.TLabel").pack(side="left")
        self.effects_status.set("仅更新手势功能与灯光。立即生效，关机保留，无需训练、编译或 OTA。")
        editor = self.binding_params.master
        editor.configure(padding=10)
        self.binding_guide.configure(
            wraplength=385, text="紫灯常亮后先停稳，10 秒内沿箭头直线平扫。播放一次后退出。"
        )
        self.binding_pov_preview.final_canvas.configure(height=84)
        self.binding_pov_preview.motion_canvas.configure(height=84)
        bar.master.grid_configure(pady=(3, 4), padx=9)
        bar.master.configure(padding=(9, 4))
        self.binding_tree.master.master.grid_configure(pady=0)
        for w in editor.grid_slaves():
            w.grid_configure(pady=2)
        for w in self.binding_params.grid_slaves():
            w.grid_configure(pady=1)
        for w in bar.master.pack_slaves():
            if isinstance(w, ttk.Label):
                w.configure(wraplength=882)
                w.pack_configure(pady=1)
        self.binding_tree.column("#0", width=126)
        self.binding_tree.column("enabled", width=46)
        self.binding_tree.column("function", width=83)
        self.binding_tree.column("light", width=93)
        self.binding_tree.column("trigger", width=94)
        self.binding_tree.heading("enabled", text="状态")
        self.binding_tree.heading("trigger", text="试播已保存")
        self.binding_tree.tag_configure("dirty", foreground="#a05212")
        self.binding_tree.tag_configure("invalid", foreground="#b91c1c")
        self.binding_tree.master.configure(padding=7)
        self.binding_tree.master.master.pane(0, weight=1)
        self.binding_tree.master.master.pane(1, weight=2)
        self.binding_tree.master.master.grid_configure(padx=8, pady=0)
        self.field_hint = ttk.Label(editor, style="CardMuted.TLabel", wraplength=395)
        self.field_hint.grid(row=5, column=0, columnspan=2, sticky="w", pady=2)
        self.binding_params.configure(padding=5)
        self.binding_params.grid_configure(pady=4)
        self.parameter_entry.grid_configure(padx=(0, 60))
        self.key_pick = ttk.Button(editor, text="选键", width=4, command=self._keys)
        self.key_pick.grid(row=4, column=1, sticky="e")
        self.key_pick.grid_remove()
        self.binding_controls[0].bind("<<ComboboxSelected>>", self._function_changed)
        self.param_labels["asset_id"].configure(text="光绘图案")
        self.ref = tk.Label(editor, bg="white")
        self.ref.grid(row=0, column=1, sticky="w", padx=(58, 0))
        self.comparison = tk.StringVar()
        self.validation = tk.StringVar()
        box = ttk.Frame(editor, style="Card.TFrame")
        box.grid(row=8, column=0, columnspan=2, sticky="ew")
        ttk.Label(box, textvariable=self.comparison, style="Card.TLabel", wraplength=390).pack(anchor="w")
        self.validation_label = ttk.Label(
            box, textvariable=self.validation, style="Warning.TLabel", wraplength=390
        )
        actions = ttk.Frame(editor, style="Card.TFrame")
        actions.grid(row=9, column=0, columnspan=2, sticky="ew", pady=5)
        self.discard_row = ttk.Button(actions, text="恢复本行", command=self._undo)
        self.discard_row.pack(side="left")
        self.resolve_button = ttk.Button(actions, text="解决冲突", command=self._resolve)
        self.install_asset = ttk.Button(actions, text="前往安装光绘", command=self._upload_pov)
        foot = ttk.Frame(parent)
        foot.grid(row=3, column=0, padx=10, pady=5, sticky="ew")
        self.play_saved = ttk.Button(
            foot,
            text="试播已保存绑定",
            command=lambda: self._perform("trigger", int(self.binding_gesture.get()), origin="bottom"),
        )
        self.play_saved.pack(side="left", padx=4)
        self.preview_device = ttk.Button(
            foot, text="试播当前草稿", style="Primary.TButton",
            command=lambda: self._perform("preview", origin="bottom")
        )
        self.preview_device.pack(side="left", padx=4)
        ttk.Button(foot, text="查看本次执行日志", command=self.open_trigger).pack(side="right")
        ttk.Button(foot, text="打开本地草稿", command=self._offline_draft).pack(side="right", padx=5)
        self.binding_play_hint = ttk.Label(foot, style="Muted.TLabel")
        self.binding_play_hint.pack(side="left", fill="x", expand=True, padx=4)

        def position_trial_controls(event=None):
            if event is not None and event.widget is not self.root:
                return
            # A short desktop can have less room than the Console's minimum window height.
            available = min(self.root.winfo_screenheight(), self.root.maxsize()[1])
            required = max(self.root.winfo_height(), self.root.minsize()[1])
            row = 1 if available < required else 3
            if int(foot.grid_info()["row"]) != row:
                foot.grid_configure(row=row)
                # Tk follows sibling stacking order when traversing focus.
                if row == 1:
                    foot.lower(body)
                else:
                    foot.lift(body)

        position_trial_controls()
        self.root.bind("<Configure>", position_trial_controls, add="+")

    def _offline_draft(self):
        ids = [p.stem for p in self.drafts.glob("*.json")]
        if not ids:
            self.effects_status.set("本机还没有保存过设备绑定快照")
            return

        def show(identity):
            if self._wand_id and identity != self._wand_id:
                self.effects_status.set("请先切换设备，不混用不同魔杖的草稿")
                return
            self._persist()
            d = bd.Draft(self.drafts, identity)
            self.draft = d
            self._binding_id = identity
            self._binding_blocked = True
            self._device_pov_assets = d.assets
            self._saved_rows = deepcopy(d.base["bindings"])
            self._bindings = deepcopy(d.base)
            self._load_forms(0)
            self.effects_status.set("离线快照 · 重新读取并核对设备后可保存或试播")

        self.choose("选择本地设备快照", [(i, i) for i in ids], show)

    def _clear_bindings(self):
        self._persist()
        self.draft = None
        self.loading = True
        try:
            self._bindings = self._effects_catalog = None
            self._binding_blocked = False
            self._binding_id = ""
            self._saved_rows = []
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
            self.comparison.set("")
            self.validation.set("")
        finally:
            self.loading = False

    def _persist(self):
        self._cancel_after("persist_timer")
        if self.draft:
            try:
                self.draft.persist()
            except OSError as exc:
                self.effects_status.set(f"草稿保存失败，修改仍在窗口中 · {exc}")
                return False
        return True

    def _read_bindings(self):
        if self._runtime_blocked():
            return
        expected = self._wand_id
        self.effects_status.set("正在核对魔杖、绑定和可用素材…")
        self._device_job("读取设备绑定", lambda c: bd.read_table(c, expected), self._apply_bindings_read)

    def _apply_bindings_read(self, value):
        ident = value["identity"]
        if self._wand_id and self._wand_id != ident:
            raise DeviceError("设备已切换，请重新读取")
        if not self._persist():
            return
        old = self.draft
        same = old and old.identity == ident
        d = old if same else bd.Draft(self.drafts, ident)
        d.reconcile(value["bindings"], value["pov"]["assets"])
        self.draft = d
        self._binding_id = self._wand_id = ident
        self._binding_blocked = False
        self.current_caps = value.get("caps", self.current_caps)
        self._saved_rows = deepcopy(d.base["bindings"])
        self._bindings = deepcopy(d.base)
        self._device_pov_assets = d.assets
        self.runtime.info = {}
        self._effects_catalog = value["catalog"]
        self._binding_pixel_cache.clear()
        self._runtime_supported = value.get("runtime", False)
        self._apply_device(value)
        self._binding_blocked = False
        self.want_bindings = False
        self._render_themes()
        selected = int(self.binding_gesture.get()) if same else 0
        if self.restore_selection and self.restore_selection[0] == ident:
            selected = self.restore_selection[1]
            self.restore_selection = None
        self._load_forms(selected)
        if self._runtime_supported:
            self.runtime.request()
        self.asset_badge()
        self.effects_status.set(
            "已合并独立修改，请处理标出的冲突"
            if d.conflicts
            else "已核对设备绑定。仅更新功能和灯光，保存后立即生效，关机保留，无需编译或 OTA。"
        )
        if d.base.get("config_error"):
            self.effects_status.set("杖上配置损坏，已锁定试播。请核对整表后明确恢复。")
        self.update_home()

    def _assets(self):
        assets = list(self._device_pov_assets)
        hashes = bd.asset_map(assets)
        for item in (self._pov_library or {}).get("assets", []):
            if hashes.get(item["id"]) != bd.asset_hash(item):
                assets.append(dict(item, local_only=True))
        return assets

    @staticmethod
    def _asset_label(a):
        return ("本地 · " if a.get("local_only") else "") + a["name"] + " · " + a["id"]

    def _picked_asset(self):
        value = self.effect_values["asset_id"].get()
        return next((x for x in self._assets() if value in (self._asset_label(x), x["id"])), None)

    def _editor_params(self, kind):
        if kind != "pov":
            if kind in THEME_IDS:
                params = self._theme_params(kind, self.effect_values)
            else:
                row = self._bindings["bindings"][int(self.binding_gesture.get())]
                params = row["light"]["params"] if row["light"]["type"] == kind else next((item.get("defaults", {}) for item in (self._effects_catalog or {}).get("effects", []) if item.get("type") == kind), {})
            return validate_params(kind, params)
        item = self._picked_asset()
        if not item:
            raise ValueError("光绘图案需要重新选择")
        return dict(
            asset_id=item["id"],
            brightness=brightness_wire(self.effect_values["brightness"].get()),
            reverse=self.effect_reverse.get(),
        )

    def _refresh_binding_preview(self):
        if self.binding_light.get() == LIGHTS["pov"]:
            item = self._picked_asset()
            if item and not item.get("local_only"):
                key = item["id"], bd.asset_hash(item)
                for local in (self._pov_library or {}).get("assets", []):
                    if (local["id"], bd.asset_hash(local)) == key:
                        self._binding_pixel_cache[key] = local
                        break
            if item and item.get("local_only"):
                self._cancel_after("_binding_preview_timer")
                self.binding_theme.pack_forget()
                self.binding_pov_preview.pack(fill="both", expand=True)
                try:
                    self.binding_pov_preview.set_asset(
                        item,
                        brightness=self._editor_params("pov")["brightness"],
                        reverse=self.effect_reverse.get(),
                    )
                    self.binding_preview_status.set("电脑本地图案 · 安装到魔杖后才可试播")
                except ValueError as exc:
                    self.binding_preview_status.set(str(exc))
                return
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
            roots = [self.session_path(self.directory.get()).resolve() / ".gesture-trainer"]
            if not self.simulated:
                roots.append(DATA_ROOT)
            def resolve():
                try:
                    asset = self._find_preview_asset(api, library, roots, *key)
                except (OSError, ValueError, TypeError, KeyError):
                    asset = None
                self._queue_device_event("binding_pixels", generation=device_generation,
                             preview_generation=generation, key=key, asset=asset, params=params)
            start_worker("wand-preview-backup", resolve)
        except (ValueError, TypeError, StopIteration) as exc:
            self.binding_preview_status.set(str(exc))
            self.binding_pov_preview.set_asset(None, caption=str(exc))

    def _pov_binding_changed(self, _=None):
        a = self._picked_asset()
        if a:
            self.effect_values["brightness"].set(
                brightness_percent(a.get("default_brightness", a["brightness"]))
            )
        self._changed()
        self._refresh_binding_preview()

    def _load_forms(self, n):
        self.loading = True
        try:
            for idx in range(13):
                self._bindings["bindings"][idx] = deepcopy(self.draft.row(idx))
            self.param_entries["asset_id"].configure(values=[self._asset_label(x) for x in self._assets()])
            self._render_bindings()
            self.binding_tree.selection_set(str(n))
        finally:
            self.loading = False
        self._show_row(n)
        self._sync_table()

    def _binding_selected(self, _=None):
        if self.loading or not self.draft:
            return
        selection = self.binding_tree.selection()
        if selection and selection[0] != self.binding_gesture.get():
            self._show_row(int(selection[0]))

    def _show_row(self, n):
        self.loading = True
        try:
            entry = self.draft.edits.get(n, {})
            self._load_selected_binding(n)
            raw = entry.get("raw")
            if raw:
                if raw["light"] != self.binding_light.get():
                    self.binding_light.set(raw["light"])
                    self._effect_changed()
                for k, v in raw.items():
                    self.form[k].set(v)
            if self.binding_light.get() == LIGHTS["pov"] and entry.get("digest"):
                row = entry.get("row")
                key = row and row["light"]["params"]["asset_id"]
                asset = next(
                    (a for a in self._assets() if a["id"] == key and bd.asset_hash(a) == entry["digest"]),
                    None,
                )
                if asset:
                    self.effect_values["asset_id"].set(self._asset_label(asset))
            if self.source_image:
                x, y, u, v = GUIDE_REGIONS[n]
                crop = tk.PhotoImage(width=u - x, height=v - y)
                crop.tk.call(crop, "copy", self.source_image, "-from", x, y, u, v, "-to", 0, 0)
                self._mini = crop.subsample(6)
                self.ref.configure(image=self._mini)
            self._show_function()
            self._refresh_binding_preview()
            self._row_state(n)
        finally:
            self.loading = False

    def _keys(self):
        keys = [
            "[ctrl+c]",
            "[ctrl+v]",
            "[ctrl+z]",
            "[alt+tab]",
            "[cmd+c]",
            "[cmd+v]",
            "left",
            "right",
            "up",
            "down",
            "enter",
            "esc",
            "space",
            "playpause",
            "next",
            "prev",
        ]
        self.choose("选择按键或快捷键", [(k, k) for k in keys], self.binding_parameter.set)

    def _function_changed(self, _=None):
        self.binding_parameter.set("")
        self._show_function()

    def _show_function(self):
        key = self._choice_id(FUNCTIONS, self.binding_function.get())
        needed = key in ("ha", "espnow", "ble_keyboard")
        for w in self.parameter_entry.master.grid_slaves(row=4):
            if isinstance(w, ttk.Label):
                self.arg_label = w
        self._show_field(self.parameter_entry, needed)
        self._show_field(self.key_pick, key == "ble_keyboard")
        if hasattr(self, "arg_label"):
            self._show_field(self.arg_label, needed)
        self._show_field(self.field_hint, key != "none")
        self.field_hint.configure(
            text={
                "ble_keyboard": "快捷键示例 [ctrl+c]，序列示例 h,i,enter。会向蓝牙主机发送。",
                "espnow": "信号 0～255，ESP-NOW 需要无线信道 1。",
                "ha": "事件名仅用小写字母、数字、下划线。需要 MQTT 在线。",
                "ble_mouse": "挥动控制鼠标，单击底部退出。",
                "ble_knob": "旋转调节音量，单击底部退出。",
            }.get(key, "")
        )

    def _changed(self, *_):
        if self.loading or not self.draft or not self._controls_ready:
            return
        n = int(self.binding_gesture.get())
        raw = {k: v.get() for k, v in self.form.items()}
        error = ""
        row = digest = None
        try:
            kind = self._choice_id(LIGHTS, raw["light"])
            params = self._editor_params(kind)
            if kind == "pov":
                digest = bd.asset_hash(self._picked_asset())
            fn = self._choice_id(FUNCTIONS, raw["function"])
            arg = raw["parameter"].strip() if fn in ("ha", "espnow", "ble_keyboard") else ""
            row = bd.validate_row(
                dict(
                    id=n,
                    enabled=raw["enabled"],
                    function=dict(type=fn, parameter=arg),
                    light=dict(type=kind, params=params),
                )
            )
            self._bindings["bindings"][n] = deepcopy(row)
        except (ValueError, TypeError, KeyError) as exc:
            error = str(exc)
            row = None
        self.draft.edit(n, row, raw, error, digest)
        self._sync_table()
        self._cancel_after("persist_timer")
        self.persist_timer = self.root.after(250, self._persist)

    def _sync_table(self):
        d = self.draft
        for n in range(13):
            if not self.binding_tree.exists(str(n)):
                continue
            row = d.row(n)
            msg = d.problem(n)
            status = (
                "冲突"
                if n in d.conflicts
                else "检查"
                if msg
                else "● 改"
                if n in d.edits
                else "✓"
                if row["enabled"]
                else "关闭"
            )
            light = row["light"]
            name = LIGHTS[light["type"]]
            if light["type"] == "pov":
                name = next(
                    (a["name"] for a in self._assets() if a["id"] == light["params"]["asset_id"]), "未安装"
                )
            tag = "invalid" if msg else "dirty" if n in d.edits else "clean"
            self.binding_tree.item(
                str(n), values=(status, FUNCTIONS[row["function"]["type"]], name, ""), tags=(tag,)
            )
        self._row_state(int(self.binding_gesture.get()))
        self._refresh_device_controls()

    def _row_state(self, n):
        d = self.draft
        if not d:
            return
        enabled = sum(d.row(i)["enabled"] for i in range(13))
        self.bind_label.set(
            f"{d.identity}   ·   绑定 v{d.base['revision']}    已启用 {enabled}/13    未保存 {len(d.edits)} 项"
            + ("    结果待核对，请重新读取" if d.uncertain else "")
        )
        self.comparison.set(
            "杖上已保存    "
            + bd.row_text(self._saved_rows[n], d.assets)
            + "\n草稿    "
            + (d.edits.get(n, {}).get("error") or bd.row_text(d.row(n), self._assets()))
        )
        self.validation.set(d.problem(n) or ("至少启用一个手势" if not enabled else ""))
        if self.validation.get():
            self.validation_label.pack(anchor="w")
        else:
            self.validation_label.pack_forget()
        self.install_asset.pack_forget()
        self.resolve_button.pack_forget()
        if n in d.conflicts:
            self.resolve_button.pack(side="left", padx=4)
        elif d.missing(n) and not BUNDLE:
            self.install_asset.pack(side="left", padx=4)

    def _undo(self, all_rows=False):
        if not self.draft:
            return
        n = int(self.binding_gesture.get())
        if all_rows and not messagebox.askyesno(
            "放弃全部修改", "恢复杖上快照，放弃所有未保存修改？", parent=self.root
        ):
            return
        for i in range(13) if all_rows else [n]:
            self.draft.drop(i)
        self._persist()
        self._load_forms(n)

    def _resolve(self):
        n = int(self.binding_gesture.get())
        d = self.draft
        text = (
            "杖上  "
            + bd.row_text(self._saved_rows[n], d.assets)
            + "\n本地  "
            + (d.edits[n].get("error") or bd.row_text(d.row(n), self._assets()))
        )
        choice = messagebox.askyesnocancel(
            "解决同一手势的修改冲突", text + "\n\n是 · 保留我的修改\n否 · 使用杖上配置", parent=self.root
        )
        if choice is None:
            return
        d.conflicts.discard(n)
        if not choice:
            d.drop(n)
        self._persist()
        self._load_forms(n)

    def _diff(self):
        if self.draft:
            self.report("尚未保存的修改", self._summary())

    def _summary(self):
        d = self.draft
        text = bd.changes(self._saved_rows, [d.row(n) for n in range(13)], self._assets())
        notes = [f"{n} · {d.problem(n)}" for n in d.edits if d.problem(n)]
        return "\n".join([text, *notes]).strip() or "没有修改"

    def _load_color_bindings(self):
        if not self.draft or not messagebox.askyesno(
            "载入纯灯效草稿", "这将替换 13 行草稿并清空外部功能，尚不会写入设备。", parent=self.root
        ):
            return
        try:
            rows = color_bindings(self._bindings, self._effects_catalog, self._device_pov_assets)["bindings"]
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.effects_status.set(f"无法核对图案，原草稿已保留 · {error}")
            return
        for n, row in enumerate(rows):
            self.draft.edit(
                n, row, digest=bd.asset_map(self.draft.assets).get(row["light"]["params"].get("asset_id"))
            )
        self._persist()
        self._load_forms(int(self.binding_gesture.get()))

    def _edited_table(self):
        # Preview only the selected row. Incomplete edits on other rows are irrelevant.
        n = int(self.binding_gesture.get())
        if self.draft.problem(n):
            raise ValueError(self.draft.problem(n))
        table = deepcopy(self.draft.base)
        table["bindings"][n] = deepcopy(self.draft.row(n))
        return table

    def _binding_save_problem(self, reset=False):
        d = self.draft
        if not self.linked:
            if self.checked_session is not None and not self.checked_session.features.control:
                return "当前连接未核实绑定管理能力，请重新检查或连接支持绑定的魔杖。"
            return "魔杖未连接。草稿保留，请先查找或重新连接魔杖。"
        if self.confirming:
            return "请先完成当前确认。"
        if self._device_job_active and getattr(self, "device_job", "") == "保存绑定到魔杖":
            return "正在保存和核对绑定，请等待结果。"
        if problem := self._mode_problem():
            return problem
        if self._runtime_blocked():
            return "设备正忙，请等待当前任务结束。"
        if not d or d.identity != self._wand_id or self._binding_blocked:
            return "绑定尚未核实，请点击「重新读取绑定」。"
        if d.uncertain:
            return "上次写入结果未知。草稿保留，请点击「重新读取绑定」。"
        if d.base.get("config_error") and not reset:
            return "杖上配置损坏，请核对后使用「恢复损坏配置」。"
        if not reset and not d.edits:
            return "没有待保存的修改。"
        if d.conflicts:
            return "绑定存在冲突，请在对应手势选择保留哪一份。"
        for n in range(13):
            if problem := d.problem(n):
                return f"手势 {n} · {problem}"
        if not any(d.row(n)["enabled"] for n in range(13)):
            return "至少保留一个启用的手势。"
        return ""

    def _save_bindings(self, reset=False):
        if problem := self._binding_save_problem(reset):
            self.effects_status.set(problem)
            return
        d = self.draft
        baseline = d.base
        boot = self.boot()
        generation = self._device_generation
        try:
            payload = d.payload()
            title = "确认恢复损坏配置" if reset else f"确认保存 {len(d.edits)} 项绑定"
            detail = self._summary() + "\n\n仅写入绑定，模型、采集数据、固件与图案内容保持不变。"
            self.confirming = True
            try:
                self._refresh_device_controls()
                accepted = self.report(title, detail, confirm=True)
            finally:
                self.confirming = False
                self._refresh_device_controls()
            if not accepted:
                return
            if problem := self._binding_save_problem(reset):
                self.effects_status.set(problem)
                return
            if (generation != self._device_generation or boot != self.boot()
                    or d is not self.draft or baseline is not d.base or d.payload() != payload):
                self.effects_status.set("设备或草稿已变化，请重新核对后确认保存。")
                return
        except ValueError as exc:
            self.effects_status.set(str(exc))
            return
        if reset:
            payload["reset"] = True
        identity = d.identity
        library = self.current_caps.get("pov_library_sha256")
        if not self._persist():
            return
        self.effects_status.set("正在核对设备、版本及全部绑定…")

        def work(c):
            return bd.commit(c, identity, payload, library, baseline=baseline, expected_boot=boot)

        def apply(result):
            status, live = result
            if status == "unknown":
                d.uncertain = True
                self._persist()
                self.effects_status.set("保存结果未知，草稿保留。请重新读取核对，不会自动重发。")
            else:
                d.reconcile(live, d.assets)
                self._saved_rows = deepcopy(live["bindings"])
                self._bindings = deepcopy(live)
                self._load_forms(int(self.binding_gesture.get()))
                self.effects_status.set(
                    f"已同步 · 版本 {live['revision']} · 立即生效，关机保留"
                    if status == "saved"
                    else "杖上内容有变化。已保留待确认草稿，请查看修改或解决冲突。"
                )
                self.runtime.request()
                self.asset_badge()
                self.update_home()
            self._row_state(int(self.binding_gesture.get()))

        self._device_job("保存绑定到魔杖", work, apply, verify_id=identity)

    def _restore_bindings(self):
        self._save_bindings(reset=True)

    def _load_selected_binding(self, number):
        row = self._bindings["bindings"][number]
        self.binding_gesture.set(str(row["id"]))
        self.binding_enabled.set(row["enabled"])
        self.binding_function.set(FUNCTIONS[row["function"]["type"]])
        self.binding_parameter.set(row["function"]["parameter"])
        self.binding_light.set(LIGHTS[row["light"]["type"]])
        self._show_effect_params(row["light"]["params"])
        self._refresh_binding_preview()

    def _cancel_after(self, attribute):
        identifier = getattr(self, attribute, None)
        if identifier is not None:
            self.root.after_cancel(identifier)
            setattr(self, attribute, None)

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

    def _schedule_binding_preview(self, *_):
        self._binding_preview_generation += 1
        self._cancel_after("_binding_preview_timer")
        self._binding_preview_timer = self.root.after(250, self._refresh_binding_preview)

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

    def _position_triggers(self):
        for i, button in enumerate(self.trigger_buttons):
            box=self.binding_tree.bbox(str(i),"trigger") if self.binding_tree.exists(str(i)) else ()
            if box:
                x,y,w,h=box
                button.place(x=x+1,y=y+1,width=w-2,height=h-2)
            else:
                button.place_forget()

    def _binding_preset_changed(self, _event=None):
        try:
            index = int(self.binding_preset.get().split(".", 1)[0])-1
            item = self._theme_rows[index]
            self.binding_light.set(LIGHTS[item["type"]])
            self._show_effect_params(deepcopy(item["params"]))
            self._refresh_binding_preview()
            self.effects_status.set("已将预设参数复制到编辑区；确认后可保存到魔杖。")
        except (ValueError, IndexError, TypeError):
            self.effects_status.set("请选择有效的灯效预设。")
