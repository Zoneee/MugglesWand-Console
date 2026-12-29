"""Two visible versions of each gesture: installed and draft."""

from copy import deepcopy
import tkinter as tk
from tkinter import ttk, messagebox

from console.storage.paths import BUNDLE
from console.bindings import binding_drafts as bd
from console.bindings.effects import FUNCTIONS, LIGHTS, brightness_percent, brightness_wire, color_bindings
from console.ui.components.gesture_reference import GUIDE_REGIONS
from console.device.device_client import DeviceError


class BindingEditor:
    def _layout_bindings(self, parent):
        super()._layout_bindings(parent)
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
        for w in bar.winfo_children():
            w.pack_forget()
        self.bindings_read_button.configure(text="重新读取绑定")
        self.bindings_read_button.pack(side="left")
        self.diff_button = ttk.Button(bar, text="查看修改", command=self._diff)
        self.diff_button.pack(side="left", padx=5)
        self.discard_all = ttk.Button(bar, text="放弃全部修改", command=lambda: self._undo(True))
        self.discard_all.pack(side="left")
        self.color_bindings_button.pack(side="left", padx=5)
        self.bindings_save_button.pack(side="right")
        self.bindings_reset_button.configure(text="恢复损坏配置")
        self.bind_label = tk.StringVar(value="请先查找魔杖或重新读取绑定")
        ttk.Label(bar.master, textvariable=self.bind_label, style="Card.TLabel").pack(anchor="w", pady=2)
        for w in bar.master.pack_slaves():
            if isinstance(w, ttk.Label) and str(w.cget("textvariable")) == str(self.runtime.summary):
                w.pack_forget()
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
        self.binding_tree.heading("trigger", text="杖上手势")
        self.binding_tree.tag_configure("dirty", foreground="#a05212")
        self.binding_tree.tag_configure("invalid", foreground="#b91c1c")
        self.binding_tree.master.configure(padding=7)
        self.binding_tree.master.master.pane(0, weight=1)
        self.binding_tree.master.master.pane(1, weight=2)
        self.binding_tree.master.master.grid_configure(padx=8, pady=0)
        self.binding_apply_button.grid_forget()
        self.binding_apply_button.destroy()
        for w in editor.grid_slaves(row=5):
            w.grid_remove()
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
        foot.grid(row=2, column=0, padx=10, pady=5, sticky="ew")
        self.stop_effect.pack_forget()
        self.play_saved = ttk.Button(
            foot,
            text="试播杖上手势",
            command=lambda: self._perform("trigger", int(self.binding_gesture.get())),
        )
        self.play_saved.pack(side="left", padx=4)
        self.preview_device.grid_forget()
        self.preview_device.destroy()
        self.preview_device = ttk.Button(
            foot, text="试播当前编辑", style="Primary.TButton", command=lambda: self._perform("preview")
        )
        self.preview_device.pack(side="left", padx=4)
        ttk.Button(foot, text="查看本次执行日志", command=self.open_trigger).pack(side="right")
        ttk.Button(foot, text="打开本地草稿", command=self._offline_draft).pack(side="right", padx=5)
        ttk.Label(foot, text="试播包含外部功能，保存不会触发。", style="Muted.TLabel").pack(side="left")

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
            super()._clear_bindings()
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
            return super()._editor_params(kind)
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
        super()._refresh_binding_preview()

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
            super()._binding_selected()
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
        if self.loading or not self.draft or not self._v4_ready:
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
        self._binding_dirty = bool(d.edits)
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
        self._refresh_v4()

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
            "杖上    "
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

    def _save_bindings(self, reset=False):
        d = self.draft
        if not d or self._binding_blocked or self._runtime_blocked() or d.uncertain:
            return
        try:
            payload = d.payload()
            if reset:
                payload["reset"] = True
        except ValueError as exc:
            self.effects_status.set(str(exc))
            return
        if self._mode_problem():
            self.effects_status.set(self._mode_problem())
            return
        title = "确认恢复损坏配置" if reset else f"确认保存 {len(d.edits)} 项绑定"
        detail = self._summary() + "\n\n仅写入绑定，模型、采集数据、固件与图案内容保持不变。"
        if not self.report(title, detail, confirm=True):
            return
        if self._runtime_blocked() or d is not self.draft or self._mode_problem():
            self.effects_status.set("设备状态变化，请重新核对")
            return
        identity = d.identity
        library = self.current_caps.get("pov_library_sha256")
        if not self._persist():
            return
        self.effects_status.set("正在核对设备、版本及全部绑定…")

        def work(c):
            return bd.commit(c, identity, payload, library)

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
                    else "配置版本已变化。独立行已合并，检查冲突后再保存。"
                )
                self.runtime.request()
                self.asset_badge()
                self.update_home()
            self._row_state(int(self.binding_gesture.get()))

        self._device_job("保存绑定到魔杖", work, apply, verify_id=identity)

    def _restore_bindings(self):
        self._save_bindings(reset=True)

    def _has_binding_draft(self):
        return bool(self.draft and self.draft.edits)
