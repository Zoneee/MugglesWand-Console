"""Shared local library, separate from the selected training directory."""

from copy import deepcopy
import json
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from console.storage.paths import BUNDLE
from console.bindings.binding_drafts import asset_hash, asset_map
from console.device.center_panels import btn, line
from console.capture.capture import GESTURES
from console.training.workflow import atomic_json
from console.bindings.effects import save_presets, load_presets, validate_params
from pathlib import Path


class Library:
    def _presets_path(self):
        return self.library_dir / "effect-presets.json"

    def _pov_path(self):
        return self.library_dir / "pov-library.json"

    def _layout_pov(self, parent):
        super()._layout_pov(parent)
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
        super()._load_local_pov()
        self.asset_badge()

    def _schedule_pov_draft(self, source=None, *, immediate=False):
        super()._schedule_pov_draft(source, immediate=immediate)
        if self._draft_source:
            self.asset_badge()

    def _pov_selected(self, _event=None):
        super()._pov_selected(_event)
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
        self._pov_directory = self.directory.get()
        super()._save_local_library(library, selected_id)
        self.asset_badge()

    def _delete_pov(self):
        a = self._selected_asset()
        if a and any(r["light"]["params"].get("asset_id") == a["id"] for r in self._saved_rows):
            self.pov_status.set("设备仍引用这个图案，请先保存改绑。")
            return
        super()._delete_pov()

    def export_assets(self):
        path = filedialog.asksaveasfilename(
            parent=self.root, defaultextension=".json", initialfile="wand-assets.json"
        )
        if not path:
            return
        try:
            atomic_json(
                Path(path), dict(version=1, library=self._pov_library, presets=self._personal_presets)
            )
            self.notice("已导出本地灯效和光绘素材")
        except OSError as exc:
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
            src = Path(path)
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
