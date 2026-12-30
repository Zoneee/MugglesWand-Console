"""Shared local library, separate from the selected training directory."""

from copy import deepcopy
from console.app.tasks import start_worker
import uuid
from tkinter import colorchooser, simpledialog
import json
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from console.storage.paths import BUNDLE
from console.bindings.binding_drafts import asset_hash, asset_map
from console.ui.components.controls import btn, line
from console.capture.gestures import GESTURES
from console.storage.io import atomic_json
from console.bindings.effects import save_presets, load_presets, validate_params
import os
from pathlib import Path


from console.bindings.effects import DIRECTIONS, LIGHTS, THEME_IDS, brightness_percent, brightness_wire, default_params, effect_directions, editable_params
from console.ui.components.pov_preview import PovPreview
from console.ui.components.theme_preview import ThemePreview


class Library:
    def _initialize_library(self, root, pov_api):
        self.pov_api = pov_api
        self._pov_library = None
        self._personal_presets = []
        self._theme_rows = []
        self._theme_refresh_timer = None
        self.draft_asset = None
        self._draft_source = None
        self._draft_generation = 0
        self._draft_timer = None
        self._draft_pending = False
        self._loading_pov_form = False
        self.pov_status = tk.StringVar(root, value="本地预览；上传光绘需要制作并 OTA 固件。")
        self.pov_text = tk.StringVar(root, value="Nox")
        self.pov_color = tk.StringVar(root, value="#ffffff")
        self.pov_font = tk.StringVar(root)
        self.pov_direction = tk.StringVar(root, value="杖竖直，向右挥")
        self.pov_rows = tk.StringVar(root, value="128")
        self.pov_mirror = tk.BooleanVar(root, value=False)
        self.pov_reverse = tk.BooleanVar(root, value=False)
        self.theme_name = tk.StringVar(root)
        self.theme_kind = "lumos"
        self.theme_values = {key: tk.StringVar(root) for key in
            ("colors", "brightness", "duration_ms", "period_ms", "start_led", "end_led", "tail", "direction")}
        self.theme_status = tk.StringVar(root, value="个人灯效预设保存在本机素材库。")

    def _bind_library(self):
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

    def _presets_path(self):
        return self.library_dir / "effect-presets.json"

    def _pov_path(self):
        return self.library_dir / "pov-library.json"

    def _layout_pov(self, parent):
        self.light_tabs = ttk.Notebook(parent)
        self.light_tabs.pack(fill="both", expand=True)
        themes = ttk.Frame(self.light_tabs); assets = ttk.Frame(self.light_tabs)
        self.light_tabs.add(themes, text="主题灯效与我的灯效")
        self.light_tabs.add(assets, text="光绘文字与图片")
        self._layout_themes(themes)
        self._layout_pov_assets(assets)
        self.light_tabs.bind("<<NotebookTabChanged>>", self._page_changed)
        self.pov_add_button.configure(text="保存到素材库")
        self.pov_preview.final_canvas.configure(height=121)
        self.pov_preview.motion_canvas.configure(height=146)
        self.pov_preview.guide_label.configure(
            text="先做绑定手势，紫灯常亮后停稳，再沿箭头直线平扫。\n不用描字。10 秒未挥或播完即退出，单击可取消。",
            wraplength=380,
        )
        if BUNDLE:
            self.pov_upload_button.pack_forget()
        else:
            self.pov_upload_button.configure(text="安装光绘…")
        bar = line(parent, pad=4)
        bar.pack_configure(before=self.light_tabs)
        btn(bar, "用于某个手势", self.use_effect, "Primary.TButton")
        btn(bar, "导入素材库", self.import_assets)
        btn(bar, "备份 / 导出", self.export_assets)
        self.asset_state = tk.StringVar(value="电脑预览 · 仅在试播手势时操作魔杖")
        ttk.Label(bar, textvariable=self.asset_state, wraplength=550).pack(side="left", padx=5)
        self.light_tabs.bind("<<NotebookTabChanged>>", lambda _: self.asset_badge(), add="+")
        self.theme_save_button.configure(text="保存到素材库…")

    def _load_local_pov(self):
        self._cancel_pov_draft()
        self._binding_pixel_cache.clear()
        try:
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
            self._render_pov()
            self.pov_status.set("已预览彩色版。保存本地修改时会备份旧库，杖上版本请到手势效果查看。" if legacy else
                                "这里显示本地素材，杖上实际版本请到「手势效果」核对。")
        except (OSError, ValueError, ImportError) as exc:
            self._pov_library = None
            self.pov_list.delete(0, "end")
            self.pov_meta.set("")
            self.pov_status.set(str(exc))
            self.pov_preview.set_asset(None, caption=str(exc))
        if self._controls_ready:
            if self.binding_light.get() == LIGHTS["pov"]:
                self._schedule_binding_preview()
            self._refresh_device_controls()
        self.asset_badge()

    def _schedule_pov_draft(self, source=None, *, immediate=False):
        if not self._controls_ready or self._loading_pov_form:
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
        self._refresh_device_controls()
        if self._draft_source:
            self.asset_badge()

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
        self._refresh_device_controls()
        self.asset_badge()

    def asset_badge(self):
        if not hasattr(self, "asset_state"):
            return
        if self.light_tabs.index("current") == 0:
            self.asset_state.set("主题参数可直接保存到手势绑定，无需 OTA。")
            return
        a = self._selected_asset()
        if self._draft_source:
            self.asset_state.set("电脑草稿，尚未保存到素材库")
        elif a:
            installed = asset_map(self._device_pov_assets)
            ident = a["id"]
            state = (
                "本地已保存 · 杖上待核对"
                if not self.linked or not installed
                else (
                    "杖上已安装"
                    if installed.get(ident) == asset_hash(a)
                    else "版本不一致"
                    if ident in installed
                    else "仅本地 · 尚未安装"
                )
            )
            refs = [str(r["id"]) for r in self._saved_rows if r["light"]["params"].get("asset_id") == ident]
            self.asset_state.set(
                f"{state}   ·   杖上引用 {', '.join(refs) or '无'}   ·   自定义 {len(self._pov_library['assets']) - 5}/8"
            )
        if self.draft:
            self.param_entries["asset_id"].configure(values=[self._asset_label(a) for a in self._assets()])

    def _save_local_library(self, library, selected_id=None):
        if self._pov_library is None:
            raise ValueError("素材库读取失败，请先重新读取本地库。")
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
        self._refresh_device_controls()
        self.asset_badge()

    def _delete_pov(self):
        a = self._selected_asset()
        if a and any(r["light"]["params"].get("asset_id") == a["id"] for r in self._saved_rows):
            self.pov_status.set("设备仍引用这个图案，请先保存改绑。")
            return
        asset = self._selected_asset()
        if not asset or asset.get("builtin"):
            return
        try:
            bound = [row["light"]["params"].get("asset_id") for row in (self._bindings or {}).get("bindings", []) if row["light"]["type"] == "pov"]
            library = self._pov_api().remove_asset(self._pov_library, asset["id"], bound_ids=bound)
            self._save_local_library(library)
        except (ValueError, OSError) as exc:
            self.pov_status.set(str(exc))

    def export_assets(self):
        path = filedialog.asksaveasfilename(
            parent=self.root, defaultextension=".json", initialfile="wand-assets.json"
        )
        if not path:
            return
        try:
            atomic_json(
                self.session_path(path), dict(version=1, library=self._pov_library, presets=self._personal_presets), newline=os.linesep
            )
            self.notice("已导出本地灯效和光绘素材")
        except (OSError, ValueError) as exc:
            self.notice(exc)

    def import_assets(self):
        path = filedialog.askopenfilename(
            parent=self.root, title="导入素材包或旧版素材库", filetypes=[("JSON", "*.json")]
        )
        if not path:
            return
        try:
            from console.bindings import effects

            api = self._pov_api()
            src = self.session_path(path)
            if src.stat().st_size > 3_000_000:
                raise ValueError("素材文件过大")
            raw = json.loads(src.read_text(encoding="utf8"))
            if "library" in raw:
                library = api.validate_library(raw["library"])
                presets = effects._validate_presets(raw["presets"])
            elif "presets" in raw:
                library = self._pov_library
                presets = load_presets(src)
            else:
                library = api.load_library(src)
                presets = self._personal_presets
            if not messagebox.askyesno(
                "导入到电脑", "本地素材库将先备份再替换。杖上图案与绑定不会变化。继续吗？", parent=self.root
            ):
                return
            from console.training.workflow import make_run_dir

            previous = make_run_dir(self.library_dir, "backups")
            api.save_library(previous / "pov-library.json", self._pov_library)
            save_presets(previous / "effect-presets.json", self._personal_presets)
            self._save_local_library(api.color_library(library))
            self._personal_presets = save_presets(self._presets_path(), presets)
            self._render_themes()
            self.notice(f"已导入素材，旧版本保存在 {previous}")
        except (ValueError, OSError, TypeError, KeyError) as exc:
            self.notice(str(exc))

    def use_effect(self):
        if not self.draft:
            self.notice("请先在手势与效果中读取绑定或打开离线草稿")
            return
        try:
            if self.light_tabs.index("current") == 0:
                kind = self.theme_kind
                params = validate_params(kind, self._theme_params(kind, self.theme_values))
                digest = None
            else:
                a = self._selected_asset()
                if self._draft_source or not a:
                    raise ValueError("请先把草稿保存到素材库，再选择图案")
                kind = "pov"
                params = dict(asset_id=a["id"], brightness=a["brightness"], reverse=False)
                digest = asset_hash(a)
        except ValueError as exc:
            self.notice(exc)
            return

        def selected(n):
            d = self.draft
            row = deepcopy(d.row(n))
            if d.edits.get(n, {}).get("error"):
                raise ValueError("该行存在未完成的编辑，请先核对或恢复本行。")
            if kind == "pov" and row["function"]["type"] in ("ble_mouse", "ble_knob"):
                raise ValueError("请先取消鼠标或旋钮功能")
            row["light"] = dict(type=kind, params=params)
            d.edit(n, row, digest=digest)
            self._persist()
            self.go("手势与效果")
            self._load_forms(n)
            self.effects_status.set("已带入手势草稿。确认后保存绑定到魔杖。")

        self.choose(
            "选择要使用此效果的手势", [(f"{i} · {name}", i) for i, name in enumerate(GESTURES)], selected
        )


    @staticmethod
    def _section(parent, title, text=""):
        box = ttk.Frame(parent, padding=16, style="Card.TFrame")
        ttk.Label(box, text=title, style="Section.TLabel").pack(anchor="w")
        if text:
            ttk.Label(box, text=text, style="CardMuted.TLabel", wraplength=1000).pack(anchor="w", pady=(5, 10))
        return box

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
        self.pov_meta = tk.StringVar(self.root, value="选择左侧素材，或生成新的文字/图片。")
        ttk.Label(right, textvariable=self.pov_meta, style="CardMuted.TLabel", wraplength=540).pack(anchor="w")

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


    def _theme_params(self, kind, values):
        try:
            result = {key: int(values[key].get()) for key in ("duration_ms", "period_ms", "start_led", "end_led", "tail")}
        except ValueError as exc:
            raise ValueError("请用整数填写时长、周期、灯珠范围和拖尾长度。") from exc
        result.update(brightness=brightness_wire(values["brightness"].get()),
                      colors=[v.strip() for v in values["colors"].get().split(",")],
                      direction=self._choice_id(effect_directions(kind), values["direction"].get()))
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

    def _pov_api(self):
        if self.pov_api is None:
            from console.bindings import pov_library
            self.pov_api = pov_library
        return self.pov_api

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
            self._refresh_device_controls()
        except (ValueError, OSError) as exc:
            self.pov_status.set(str(exc))

    def _calibrate(self, _event=None):
        try:
            if self._pov_library is None:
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

    def _generate_pov_draft(self):
        self._draft_timer = None
        generation, directory = self._draft_generation, self.directory.get()
        device_generation = self._device_generation
        try:
            options = self._pov_options()
            source = self._draft_source
            text, font = self.pov_text.get(), self.pov_font.get().strip() or None
            if self.simulated:
                if source[0] == "image":
                    source = ("image", self.session_path(source[1]))
                if font:
                    font = self.session_path(font)
            api = self._pov_api()
        except (ValueError, OSError) as exc:
            self._draft_pending = False
            self.pov_meta.set("")
            self.pov_status.set(str(exc)); self.pov_preview.set_asset(None, caption=str(exc))
            self._refresh_device_controls(); return
        def generate():
            try:
                asset = api.make_image_asset(source[1], **options) if source[0] == "image" else api.make_text_asset(text, font_path=font, **options)
                self._queue_device_event("pov_draft", generation=device_generation, draft_generation=generation, directory=directory, asset=asset)
            except Exception as exc:
                self._queue_device_event("pov_draft", generation=device_generation, draft_generation=generation, directory=directory, error=str(exc))
        start_worker("wand-pov-draft", generate)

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
        self._refresh_device_controls()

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


    @staticmethod
    def _edition(asset):
        if not asset.get("builtin"):
            return "自定义"
        if asset["id"] == "builtin.star" or asset.get("source", {}).get("kind") == "text":
            return "彩色版" if asset.get("gradient") else "原白色版"
        return "原彩色图案"
