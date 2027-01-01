"""Observe input and save Console feedback without driving the current task."""
import base64
import platform
import re
import time
import tkinter as tk
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from queue import Empty, Queue
from tkinter import filedialog, messagebox, ttk

from PIL import Image

from console.app.tasks import submit_result
from console.device import center_device
from console.device.session import FIRMWARE_LABELS
from console.diagnostics import runtime_log
from console.diagnostics.feedback import (
    SCREENSHOT_MISSING,
    UNKNOWN,
    FeedbackStore,
    PrivateText,
    build,
    format_record,
    timestamp,
    version,
)
from console.storage.paths import BUNDLE
from console.training.training_runtime import selected_asset
from console.ui.components.feedback_capture import WindowCapture, prepare_capture, screenshot
from console.ui.dialogs import feedback_modal

try:
    from console.simulation.scenarios import SCENARIOS
except ModuleNotFoundError as error:
    if error.name not in {"console.simulation", "console.simulation.scenarios"}:
        raise
    SCENARIOS = {}

_SCENARIO_KEYS = frozenset(SCENARIOS)
_DEVICE_MODES = frozenset({"real", "simulation"})
_BINDTAG = "ConsoleFeedback"
_CONTROL = (
    tk.Button, tk.Checkbutton, tk.Entry, tk.Listbox, tk.Radiobutton, tk.Scale, tk.Text,
    ttk.Button, ttk.Checkbutton, ttk.Combobox, ttk.Entry, ttk.Notebook, ttk.Radiobutton,
    ttk.Scale, ttk.Spinbox, ttk.Treeview,
)
_PIXEL_CONTROL = (tk.Button, tk.Label, ttk.Button, ttk.Checkbutton, ttk.Label, ttk.Radiobutton)
# Copy pixels and label text only for exact application captions. Device data,
# table contents, paths, textvariables, terminal lines and user graphics are private.
_CAPTIONS = frozenset("""
检查|查找魔杖|读取绑定|重新读取绑定|取消任务|停止效果 / 退出模式|使用帮助|网页控制台  ↗
记个问题|问题记录|查看连接要求|魔杖总览|手势与效果|运行日志|灯光与光绘|手势训练|模型与固件|魔杖设置
设备与网络|设备与电源|无线网络|蓝牙与智能家居|查找|重新查找|取消|关闭|确定|是|否|中止|重试|忽略
错误|警告|提示|请确认|返回编辑|确认保存|选择|保存|删除|导出所选 ZIP|补充说明|保存说明|删除所选|全选
手势采集|模型训练|识别试练|开始训练|开始录制|结束录制|保存样本|放弃本次|停止|开始本次|结束本次|保存本次样本|停止任务|开始电脑试练
重采|采集|试练|开始试练|电脑试练|▶ 试播|试播当前编辑|试播杖上手势|查看修改|恢复本行
▶ 播放已保存|试播已保存绑定|试播当前草稿
显示|隐藏|刷新设备设置|保存设备设置|放弃本页修改|查看运动数据|连接终端
清空|全部事件|触发时间线|交互终端|网络诊断|灯光配方|光绘素材|光绘文字与图片|主题灯效与我的灯效|电脑预览|加入素材库|保存到素材库|保存到素材库…
确认并加入训练|我确认所选范围是一个已经完成的手势|连接所选魔杖|重新搜索|在主界面手动输入|检查手填 IP
安装固件|核验上次安装|选择固件文件…|查看核验详情|仅编译固件|继续上次升级|训练日志|停止查看
""".replace("\n", "|").split("|")) - {""}
_CONDITIONS = frozenset("""
采集|试练|升级中|设备任务未结束|当前操作暂不可用|请先查找并核对魔杖|模式切换中，请等待设备确认
异常暂停，请在总览恢复识别偏好|请先退出查看运动数据|请先退出手势采集|请先退出识别试练
请先退出鼠标模式|请先退出音量旋钮|请先退出光绘模式|请先退出固件更新|仅异常暂停时需要恢复
需要 4.4 固件及空闲设备|请先刷新设备设置并结束占用任务|请先读取支持该字段的设备设置
需要已核实且已设置的密码|请先读取设备状态并结束占用任务|先读取绑定和 4.3 以上固件的状态
请重新读取绑定|请核实绑定|没有修改或存在待核对的行|没有待处理修改|本行没有修改
需要已有设备快照|写入期间不可用|请先保存素材并结束当前任务|先完成有效预览|写入期间不可中断，或当前无任务
固件准备中，完成后再更改设备设置|正在编译固件，请稍后保存绑定|升级期间禁止更改输入
""".replace("\n", "|").split("|")) - {""}
_SECTIONS = _CAPTIONS | {"触发记录", "设备日志", "灯效预设", "光绘制作", "运动数据", "无线与网络", "终端"}
_CAPTURE = {"connecting", "ready", "recording", "preview", "saving", "done"}
_MODES = set(runtime_log.MODES) | {"stopped", "view", "capture", "trial", "ota", "sleep"}
_OPERATIONS = {"采集", "试练", "编译", "训练", "备份", "恢复", "回退", "导出", "数据转换", "补采保存"}
_ERROR_TYPES = {"DeviceError", "DeviceChanged", "TimeoutError", "ConnectionError", "OSError",
                "PermissionError", "FileNotFoundError", "ValueError", "UnsupportedDevice"}
_WINDOWS = {"查找魔杖", "选择魔杖", "问题记录", "采集质量", "按键选择", "选择按键",
            "安装固件", "查看核验详情", "查看修改"}
_TK_PATH = re.compile(r"(?:\.!?[a-z][a-z0-9_]{0,48}){1,24}$")


def _fixed(value, allowed):
    return value if isinstance(value, str) and value in allowed else UNKNOWN


def _caption(value, pages):
    if value in _CAPTIONS or value in center_device.ESPNOW_LABELS.values() or any(value == f"{i + 1:02}    {page}" for i, page in enumerate(pages)):
        return value
    if re.fullmatch(r"保存绑定到魔杖 · (?:[0-9]|1[0-3]) 项", value):
        return value
    return ""


def _walk(parent):
    for child in parent.winfo_children():
        if isinstance(child, tk.Toplevel):
            continue
        yield child
        yield from _walk(child)


def _box(widget, origin):
    x, y = widget.winfo_rootx() - origin[0], widget.winfo_rooty() - origin[1]
    return x, y, x + widget.winfo_width(), y + widget.winfo_height()


def _overlap(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _within_viewports(widget, window, origin, box):
    parent = widget.master
    while parent is not window and parent is not None:
        if getattr(parent, "feedback_viewport", False):
            left, top, right, bottom = _box(parent, origin)
            if not (left <= box[0] < box[2] <= right and top <= box[1] < box[3] <= bottom):
                return False
        parent = parent.master
    return True


def _public_regions(window, pages):
    origin = window.winfo_rootx(), window.winfo_rooty()
    width, height = window.winfo_width(), window.winfo_height()
    public, blocked = [], []
    for widget in _walk(window):
        if not widget.winfo_viewable():
            continue
        if (widget.winfo_class() in ("Frame", "TFrame", "TPanedwindow", "Panedwindow", "TNotebook")
                or getattr(widget, "feedback_viewport", False)):
            continue
        box = _box(widget, origin)
        if (isinstance(widget, _PIXEL_CONTROL)
                and _caption(str(widget.cget("text")), pages)
                and not any(str(widget.cget(key)) for key in ("textvariable", "image", "bitmap", "selectimage")
                            if key in widget.keys())
                and 0 <= box[0] < box[2] <= width and 0 <= box[1] < box[3] <= height
                and _within_viewports(widget, window, origin, box)):
            public.append(box)
        else:
            blocked.append(box)
    return [box for box in public if not any(_overlap(box, private) for private in blocked)]


def _console_build():
    try:
        from console.build_info import get_build_info
    except ModuleNotFoundError as error:
        if error.name != "console.build_info":
            raise
        return None
    try:
        identity = get_build_info().as_dict()
        return {key: identity[key] for key in
                ("version", "build_date", "commit", "short_commit", "build_id", "prerelease")}
    except (OSError, KeyError, TypeError, ValueError):
        return None


@dataclass
class PendingRecord:
    window: tk.Misc
    snapshot: dict
    trace: object
    plan: WindowCapture | None = None
    layout_version: int = 0
    deadline: float = 0
    image: Queue | None = None


class Feedback:
    def __init__(self, app, parent, pages, *, status_parent=None, legacy_version=None):
        self.app, self.root, self.pages = app, app.root, pages
        self.legacy_version = legacy_version
        self.store = FeedbackStore(app.storage / "feedback")
        self.private_text = PrivateText()
        self.history = deque(maxlen=24)
        self.errors = deque(maxlen=12)
        self._last_attempt = None
        self._button_context = None
        self._dialog = None
        self._status = tk.StringVar(self.root)
        self._layout_version = 0
        self._jobs = deque()
        self._capture_worker = None
        self._capture_pending = False
        self._capture_geometry = {}
        self._capture_regions = ()
        self._private_label_origins = {}
        self._saving = None
        self._working = False
        self._saved_count = 0
        self._capture_timeout = 0.65
        self.acceptance_probe = None
        self.record_button = ttk.Button(parent, text="记个问题", command=self._record_button)
        self.record_button.pack(side="left", padx=(0, 3))
        self.records_button = ttk.Button(parent, text="问题记录", command=self.show)
        self.records_button.pack(side="left", padx=(0, 8))
        self._status_label = ttk.Label(status_parent if status_parent is not None else parent,
                                       textvariable=self._status)
        self._status_label.bind("<Configure>", lambda event: self._status_label.configure(wraplength=event.width))
        self.root.bind_class(_BINDTAG, "<KeyPress-F8>", self._hotkey)
        self.root.bind_class(_BINDTAG, "<ButtonPress-1>", self._pointer)
        for key in ("space", "Return"):
            self.root.bind_class(_BINDTAG, f"<KeyPress-{key}>", self._activation)
        self.root.bind_all("<Map>", self._mapped, add="+")
        for event in ("<Unmap>", "<Configure>", "<Destroy>"):
            self.root.bind_all(event, self._layout_changed, add="+")
        self.root.bind_all("<KeyPress-F8>", self._hotkey, add="+")
        self.root.bind_all("<<NotebookTabChanged>>", self._navigation, add="+")
        feedback_modal.install(self.root, self._modal_open)

    def _layout_changed(self, event):
        if event.type == tk.EventType.Configure:
            before = self._capture_geometry.get(str(event.widget))
            if before == (event.x, event.y, event.width, event.height):
                return  # Tk may still have a Configure notification for the sampled bounds.
            origin = self._private_label_origins.get(str(event.widget))
            if origin is not None:
                x, y = origin[0] + event.x, origin[1] + event.y
                updated = (x, y, x + event.width, y + event.height)
                # A private text label can change its requested width as the
                # clock/status updates. It cannot affect any retained pixel
                # while its old and new bounds both miss the captured regions.
                if not any(_overlap(updated, region) for region in self._capture_regions):
                    return
        self._layout_version += 1

    def _mapped(self, event):
        self._layout_changed(event)
        widget = event.widget
        if isinstance(widget, tk.Misc):
            tags = widget.bindtags()
            if _BINDTAG not in tags:
                widget.bindtags((_BINDTAG, *tags))

    def _window(self, widget):
        if not isinstance(widget, tk.Misc):
            widget = self.root
        grabbed = self._widget(self.root.tk.call("grab", "current", str(self.root)))
        return grabbed.winfo_toplevel() if grabbed else widget.winfo_toplevel()

    def _widget(self, path):
        try:
            return self.root.nametowidget(str(path)) if path else None
        except KeyError:
            return None

    def _focus(self):
        return self._widget(self.root.tk.call("focus"))

    def _page(self):
        return self.pages[self.app.notebook.index("current")]

    def _section(self, page):
        name = {"运行日志": "log_tabs", "灯光与光绘": "light_tabs", "魔杖设置": "device_tabs"}.get(page)
        if page == "手势训练":
            return _fixed(self.app.train_section.get(), _SECTIONS)
        book = getattr(self.app, name, None) if name else None
        return _fixed(book.tab(book.select(), "text"), _SECTIONS) if book and book.select() else ""

    def _control(self, widget):
        if not isinstance(widget, tk.Misc):
            return None
        path = str(widget)
        kind = widget.winfo_class()
        if not isinstance(widget, (*_CONTROL, tk.Toplevel, tk.Tk)):
            return None
        label = _caption(str(widget.cget("text")), self.pages) if "text" in widget.keys() else ""
        state = UNKNOWN
        if isinstance(widget, ttk.Widget):
            state = "disabled" if widget.instate(["disabled"]) else "readonly" if widget.instate(["readonly"]) else "normal"
        elif "state" in widget.keys():
            state = _fixed(str(widget.cget("state")), {"disabled", "normal", "readonly"})
        reason = getattr(widget, "disabled_reason", "")
        direct = getattr(widget, "feedback_condition", "")
        if direct in center_device.ESPNOW_HINTS.values():
            condition = direct
        elif state != "disabled":
            condition = ""
        elif reason in _CONDITIONS:
            condition = reason
        elif widget is self.app.begin_button:
            condition = "需进入准备完成的手动采集或试练"
        elif widget is self.app.end_button:
            condition = "需正在录制的手动采集或试练"
        else:
            condition = "当前条件待核对"
        return {"id": path if path == "." or _TK_PATH.fullmatch(path) else kind,
                "class": kind, "label": label, "state": state, "condition": condition}

    def _pointer(self, event):
        widget = event.widget
        window = self._window(widget)
        page = self._page()
        if widget is self.record_button:
            self._button_context = (window, self._focus(), page)
            return
        control = self._control(widget)
        if control and widget is not self.records_button and window is not self._dialog:
            entry = self._add("点击", control, page)
            self._last_attempt = (window, page, entry)

    def _activation(self, event):
        widget = event.widget
        if isinstance(widget, (tk.Button, ttk.Button, tk.Checkbutton, ttk.Checkbutton)) or (
            event.keysym == "space" and self.app.busy in ("采集", "试练")
        ):
            self._add("按空格" if event.keysym == "space" else "按回车", self._control(widget), self._page())

    def _navigation(self, event):
        self._layout_changed(event)
        if isinstance(event.widget, tk.Misc) and event.widget.winfo_toplevel() is not self._dialog:
            self._add("切换页面" if event.widget is self.app.notebook else "切换区段", None, self._page())

    def _add(self, action, control, page):
        entry = dict(at=timestamp(), page=page, section=self._section(page), action=action, control=control)
        self.history.append(entry)
        return entry

    def _modal_open(self, window, icon):
        window.feedback_kind = feedback_modal.HEADERS[icon] + "弹窗"
        if icon in ("error", "warning"):
            self.errors.append({"at": timestamp(), "source": "dialog", "type": icon})

    def error(self, source, exc=None):
        code = getattr(exc, "status", None)
        self.errors.append({
            "at": timestamp(), "source": source, "type": _fixed(type(exc).__name__, _ERROR_TYPES) if exc is not None else "error",
            "http_status": code if type(code) is int and 400 <= code <= 599 else None,
        })

    def _context(self, page):
        app = self.app
        state = (app._device_state or {}) if app.linked else {}
        checked = app.checked_session if app.linked else None
        info = app.runtime.info if app.linked else {}
        telemetry = app.telemetry if app.linked else {}
        # The selected access supplies context even while disconnected.
        # Copy only these checked scalar values into the snapshot.
        access = getattr(app, "device_access", None)
        mode = getattr(access, "mode", None)
        device_mode = mode if type(mode) is str and mode in _DEVICE_MODES else UNKNOWN
        scenario = getattr(access, "scenario", None) if device_mode == "simulation" else None
        firmware = next((found for candidate in (telemetry.get("firmware"),
                                                  info.get("firmware"), app.current_caps.get("firmware") if checked else None)
                         if (found := version(candidate)) != UNKNOWN), UNKNOWN)
        espnow = telemetry.get("espnow")
        radio_channel = app.radio_channel if app.linked else None
        return {
            "espnow": espnow if type(espnow) is bool else None,
            "radio_channel": radio_channel if type(radio_channel) is int and 1 <= radio_channel <= 14 else None,
            "page": page, "section": self._section(page), "firmware": firmware,
            "connection": "已核实连接" if app.linked else "未连接",
            "device_mode": device_mode,
            "scenario": scenario if type(scenario) is str and scenario in _SCENARIO_KEYS else UNKNOWN,
            "actual_mode": _fixed(state.get("actual_mode", info.get("mode")), _MODES),
            "network_mode": _fixed(state.get("network", {}).get("mode"), {"ap", "sta", "ota"}),
            "firmware_capability": _fixed(getattr(checked, "firmware", None), FIRMWARE_LABELS),
            "operation": _fixed(app.busy, _OPERATIONS) if app.busy else "空闲",
            "background": _fixed(app.background, _OPERATIONS) if app.background else "空闲",
            "capture_phase": _fixed(app.manual_state, _CAPTURE) if app.busy in ("采集", "试练") else "空闲",
            "capture_mode": _fixed(app.mode.get(), {"手动", "自动"}) if app.busy == "采集" else UNKNOWN,
            "gesture_slot": app.selected if page == "手势训练" and type(app.selected) is int
                            and app.selected in range(13) else None,
            "critical": bool(app.critical),
            "device_busy": bool(app._device_job_active or app.wizard_running),
        }

    def _environment(self, identity):
        package = None
        if identity is None and BUNDLE:
            try:
                package = selected_asset()
            except RuntimeError:
                pass
        return {
            "console_version": identity["version"] if identity else version(self.legacy_version),
            "build": (identity["commit"] or UNKNOWN) if identity else build(package.console_commit if package else None),
            "os": _fixed(platform.system(), {"Windows", "Linux", "Darwin"}),
            "os_release": version((platform.version() if BUNDLE else platform.release()).split("-", 1)[0]),
            "python": platform.python_version(),
            "tk": version(str(self.root.tk.call("info", "patchlevel"))),
        }

    def _logs(self):
        device = []
        if self.app.linked and self.app.runtime.feed.cursor[0] == self.app._wand_id:
            for row in list(self.app.runtime.feed.rows)[-25:]:
                event = {key: _fixed(row.get(key), allowed) for key, allowed in (
                    ("source", runtime_log.SOURCES), ("category", runtime_log.CATEGORIES),
                    ("code", runtime_log.CODES), ("level", runtime_log.LEVELS),
                )}
                event.update({key: row[key] for key in ("seq", "ms", "gesture", "trigger_id")
                              if type(row.get(key)) is int and -1 <= row[key] < 2**32})
                device.append(event)
        return {
            "device_events": device, "console_errors": list(self.errors),
            "training_error_visible": self.app.feedback_label.cget("style") == "Error.TLabel",
            "raw_logs": "已省略终端原文、异常正文及训练数据",
        }

    def _record_button(self):
        context, self._button_context = self._button_context, None
        if not context:
            context = (self.root, self._focus(), self._page())
        self.record(*context, trigger="记个问题")

    def _hotkey(self, event):
        widget = self._focus() or event.widget
        self.record(self._window(widget), widget, self._page(), trigger="F8")
        return "break"

    def record(self, window, focus, page, *, trigger):
        if len(self._jobs) >= 8:
            self._notice(window, "还有问题记录正在保存，请稍后再试。")
            return
        created = timestamp()
        hang = getattr(self.app, "hang", None)
        trace = hang.f8() if hang is not None else None
        if self.acceptance_probe is not None:
            trace = self.acceptance_probe.f8(trace)
            self.acceptance_probe.mark("f8.key")
        context = self._context(page)
        self._remember_inputs()
        focused = self._control(focus)
        last = self._last_attempt
        attempted = last[2]["control"] if last and last[0] is window and last[1] == page else None
        hovered = None
        if trigger == "F8":
            x, y = window.winfo_pointerxy()
            path = window.tk.call("winfo", "containing", "-displayof", str(window), x, y)
            found = self._widget(path)
            if isinstance(found, tk.Misc) and found.winfo_toplevel() is window:
                hovered = self._control(found)
        target = attempted if attempted and attempted["state"] == "disabled" else hovered or attempted or focused
        if window is self.root:
            title = "主窗口"
        else:
            title = getattr(window, "feedback_kind", None) or _fixed(window.title(), _WINDOWS)
            if title == UNKNOWN:
                title = "应用弹窗"
        identity = _console_build()
        snapshot = dict(created=created, trigger=trigger, context=context, window=title, target=target,
                        focus=focused, attempted=attempted, environment=self._environment(identity),
                        console_build=identity,
                        recent=list(self.history), logs=self._logs())
        job = PendingRecord(window, snapshot, trace)
        try:
            plan = prepare_capture(window, _public_regions(window, self.pages))
        except tk.TclError:
            plan = None
        if plan is not None and not self._capture_pending and (
                self._capture_worker is None or not self._capture_worker.is_alive()):
            job.plan = plan
            job.layout_version = self._layout_version
            visible = [w for w in (window, *_walk(window)) if w.winfo_viewable()]
            self._capture_geometry = {
                str(w): (w.winfo_x(), w.winfo_y(), w.winfo_width(), w.winfo_height()) for w in visible
            }
            self._capture_regions = plan.regions
            origin = window.winfo_rootx(), window.winfo_rooty()
            self._private_label_origins = {
                str(w): (w.winfo_rootx() - w.winfo_x() - origin[0], w.winfo_rooty() - w.winfo_y() - origin[1])
                for w in visible if isinstance(w, (tk.Label, ttk.Label)) and w.cget("textvariable")
                and not any(_overlap(_box(w, origin), region) for region in plan.regions)
            }
            job.deadline = time.monotonic() + self._capture_timeout
            job.image = Queue(maxsize=1)
            self._capture_pending = True
            self.root.after_idle(self._start_capture, job)
        self._jobs.append(job)
        if not self._working:
            # A receipt can wrap into more lines. Keep the existing text
            # and bounds until the screenshot has been checked and saved.
            self._working = True
            self.root.after(15, self._poll_records)

    def _start_capture(self, job):
        self._capture_pending = False
        plan, trace, image_result = job.plan, job.trace, job.image
        if time.monotonic() >= job.deadline or not self._matching_capture(job):
            if self.acceptance_probe is not None:
                self.acceptance_probe.mark("f8.image.skipped")
            image_result.put_nowait((None, None))
            return
        self._capture_worker = submit_result(
            "feedback-image", lambda: screenshot(plan, trace=trace),
            self._feedback_result(image_result, "f8.image.result"),
        )

    def _feedback_result(self, mailbox, node):
        probe = self.acceptance_probe

        def deliver(value, error):
            if probe is not None:
                probe.mark(node)
            mailbox.put_nowait((value, error))

        return deliver

    def _matching_capture(self, job):
        try:
            return (job.layout_version == self._layout_version
                    and self._page() == job.snapshot["context"]["page"]
                    and self._window(self._focus()) is job.window
                    and job.plan == prepare_capture(job.window, _public_regions(job.window, self.pages)))
        except tk.TclError:
            return False

    def _poll_records(self):
        if self._saving is not None:
            try:
                record, error = self._saving.get_nowait()
            except Empty:
                self.root.after(15, self._poll_records)
                return
            self._saving = None
            job = self._jobs.popleft()
            self._receipt(job, record, error)
        if not self._jobs:
            self._working = False
            return
        job = self._jobs[0]
        png = None
        if job.image is not None and time.monotonic() < job.deadline:
            try:
                image, error = job.image.get_nowait()
            except Empty:
                self.root.after(15, self._poll_records)
                return
            if error is None and image and self._matching_capture(job):
                png = image
        snapshot, trace, store = job.snapshot, job.trace, self.store
        self._saving = saved = Queue(maxsize=1)
        submit_result("feedback-record", lambda: store.save(snapshot, png, trace=trace),
                      self._feedback_result(saved, "f8.store.result"))
        self.root.after(15, self._poll_records)

    def _receipt(self, job, record, error):
        if error is not None:
            message = "写入问题记录失败，请检查本机存储后重试。"
        else:
            self._saved_count += 1
            result = "现场已保存。" if record["png"] else SCREENSHOT_MISSING
            message = f"已新增第 {self._saved_count} 条记录。{result}可在「问题记录」查看。"
            self._add("保存问题现场", job.snapshot["target"], job.snapshot["context"]["page"])
        try:
            window = job.window if job.window.winfo_exists() else self.root
        except tk.TclError:
            window = self.root
        self._notice(window, message)
        if job.trace is not None:
            job.trace.mark("f8.receipt")
        if error is None and self._dialog is not None:
            self._dialog.refresh()

    def _notice(self, window, message):
        self._status.set(message)
        if not self._status_label.winfo_manager():
            self._status_label.pack(fill="x")
        if window is self.root or window.grid_slaves() or window.place_slaves():
            return
        if not hasattr(window, "feedback_notice"):
            controls = window.pack_slaves()
            window.feedback_notice = ttk.Label(window, style="Card.TLabel")
            options = {"before": controls[0]} if controls else {}
            window.feedback_notice.pack(side="bottom", fill="x", padx=6, **options)
        window.feedback_notice.configure(text=message, wraplength=max(1, window.winfo_width() - 12))

    def track_private_inputs(self):
        # A page change, reconnect or password timeout can clear a revealed
        # password between F8 and an edit. Keep only session-keyed fingerprints.
        for variable in self.app.password_values.values():
            name = str(variable)
            variable.trace_add("write", lambda *_, name=name: self.private_text.remember(str(self.root.getvar(name))))

    def _remember_inputs(self):
        app = self.app
        self.private_text.remember(app.host.get())
        for key in center_device.PASSWORD_FLAGS:
            if key in app.field_values:
                self.private_text.remember(app.field_values[key].get())

    def redact_description(self, text):
        self._remember_inputs()
        return self.private_text.redact(text)

    def show(self):
        if self._dialog is not None:
            self._dialog.lift()
            return
        self._dialog = FeedbackDialog(self.root, self.store, self.redact_description,
                                      lambda: setattr(self, "_dialog", None))


class FeedbackDialog(tk.Toplevel):
    def __init__(self, root, store, redact_description, on_close):
        super().__init__(root)
        self.title("问题记录")
        self.transient(root)
        self.geometry(f"{min(850, self.winfo_screenwidth() - 32)}x{min(630, self.winfo_screenheight() - 80)}")
        self.minsize(530, 400)
        self.store, self.redact_description, self.on_close = store, redact_description, on_close
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.status = tk.StringVar(self)
        self.current = None
        self.rows = {}
        self.photo = None
        bottom = ttk.Frame(self)
        bottom.pack(side="bottom", fill="x")
        ttk.Label(bottom, text="补充说明 · 请勿填写凭据或个人资料").pack(anchor="w", padx=10)
        self.description = tk.Text(bottom, height=3, wrap="word")
        self.description.pack(fill="x", padx=10)
        actions = ttk.Frame(bottom)
        actions.pack(fill="x", padx=10, pady=6)
        self.save_button = ttk.Button(actions, text="保存说明", command=self.save)
        self.save_button.pack(side="left", padx=(0, 5))
        ttk.Button(actions, text="删除所选", command=self.delete).pack(side="left")
        ttk.Button(actions, text="全选", command=lambda: self.table.selection_set(self.table.get_children())).pack(side="right")
        ttk.Button(actions, text="导出所选 ZIP", command=self.export).pack(side="right", padx=5)
        ttk.Label(bottom, textvariable=self.status).pack(anchor="w", padx=10, pady=(0, 6))
        ttk.Label(self, text="记录保存在本机。选中记录可查看，多选后可一起导出。").pack(anchor="w", padx=10, pady=6)
        self.table = ttk.Treeview(self, columns=("time", "place", "screenshot"), show="headings",
                                  height=5, selectmode="extended")
        self.table.pack(fill="x", padx=10)
        for key, caption, width in (("time", "记录时间（本地）", 200), ("place", "现场", 340),
                                    ("screenshot", "截图", 120)):
            self.table.heading(key, text=caption)
            self.table.column(key, width=width)
        self.table.bind("<<TreeviewSelect>>", self.select)
        view = ttk.Panedwindow(self, orient="horizontal")
        view.pack(fill="both", expand=True, padx=10, pady=8)
        details = ttk.Frame(view)
        view.add(details, weight=2)
        scroll = ttk.Scrollbar(details)
        scroll.pack(side="right", fill="y")
        self.details = tk.Text(details, width=36, height=8, wrap="word", state="disabled", yscrollcommand=scroll.set)
        self.details.pack(fill="both", expand=True)
        scroll.configure(command=self.details.yview)
        self.preview = ttk.Label(view, anchor="center", text="请选择一条记录")
        view.add(self.preview, weight=1)
        self.refresh()

    def refresh(self):
        try:
            self.rows = {row["id"]: row for row in self.store.records()}
        except (OSError, ValueError):
            self.status.set("无法读取本机问题记录。")
            return
        for item in self.table.get_children():
            if item not in self.rows:
                self.table.delete(item)
        for key, row in self.rows.items():
            t = datetime.fromisoformat(row["created"]).astimezone().strftime("%Y-%m-%d %H:%M:%S")
            where = f"{row['context']['page']} · {row['window']}"
            if not self.table.exists(key):
                self.table.insert("", "end", iid=key, values=(t, where, "已遮挡" if row["png"] else "未截取"))
        if not self.table.selection() and self.rows:
            self.table.selection_set(list(self.rows)[-1])
        self.select()

    def select(self, _=None):
        selected = self.table.selection()
        record_id = selected[0] if len(selected) == 1 else None
        self.save_button.state(["!disabled" if record_id else "disabled"])
        if self.current == record_id:
            return
        self.current = record_id
        row = self.rows.get(record_id)
        self.description.delete("1.0", "end")
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", format_record(row, row["logs"]) if row else "")
        self.details.configure(state="disabled")
        self.photo = None
        if row:
            self.description.insert("1.0", row["description"])
            if row["png"]:
                try:
                    with Image.open(BytesIO(base64.b64decode(row["png"], validate=True))) as image:
                        image.thumbnail((385, 288))
                        output = BytesIO()
                        image.save(output, format="PNG")
                        self.photo = tk.PhotoImage(master=self, data=base64.b64encode(output.getvalue()))
                except (OSError, ValueError, tk.TclError):
                    pass
        self.preview.configure(image=self.photo or "",
                               text="" if self.photo else "当前记录无截图" if row else "请选择一条记录")

    def save(self):
        if not self.current:
            return
        text = self.description.get("1.0", "end-1c")
        if len(text) > 2000:
            self.status.set("补充说明不能超过 2000 字。")
            return
        try:
            self.store.describe(self.current, text, self.redact_description)
        except (OSError, ValueError):
            self.status.set("保存说明失败，原有记录仍保留。")
            return
        self.current = None
        self.refresh()
        self.status.set("说明已保存，敏感内容已遮挡。")

    def delete(self):
        ids = self.table.selection()
        if not ids:
            self.status.set("请先选择要删除的记录。")
            return
        if not messagebox.askyesno("删除问题记录", f"删除所选 {len(ids)} 条问题记录及其截图？",
                                   parent=self, icon="warning", default="no"):
            return
        try:
            self.store.delete(ids)
        except (OSError, ValueError):
            self.status.set("部分记录可能未删除，请核对列表。")
        else:
            self.status.set("所选记录已删除。")
        self.refresh()

    def export(self):
        ids = self.table.selection()
        if not ids:
            self.status.set("请先选择要导出的记录。")
            return
        path = filedialog.asksaveasfilename(parent=self, title="导出问题记录",
                                            defaultextension=".zip", filetypes=[("ZIP 文件", "*.zip")])
        if path:
            try:
                self.store.export(Path(path), ids)
            except (OSError, ValueError):
                self.status.set("导出失败，请核对记录和目标位置。")
            else:
                self.status.set("已导出 ZIP 文件，内含报告、索引与脱敏证据。")

    def close(self):
        self.on_close()
        self.destroy()
