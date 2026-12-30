"""Local feedback records and their portable, privacy-limited attachment format."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import tempfile
from collections import deque
from contextlib import ExitStack, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from console.storage.io import atomic_json, file_lock, json_document

UNKNOWN = "未知"
SCREENSHOT_MISSING = "当前窗口无法安全截图，已保留其余现场。"
_RECORD = re.compile(r"[a-f0-9]{32}")
_VERSION = re.compile(r"v?[0-9]{1,3}(?:\.[0-9]{1,4}){1,3}(?:-(?:alpha|beta|rc|dev|preview)(?:[.-][0-9]{1,6})?)?")
_COMMIT = re.compile(r"[a-f0-9]{40}")
_SENSITIVE_LINE = re.compile(
    r"密码|口令|密钥|令牌|凭据|私钥|访问码|pass(?:word|phrase|wd)?\b|psk\b|secret|token|"
    r"api[ _-]?key|private[ _-]?key|authori[sz]ation|bearer|credential|access[ _-]?key|"
    r"cookie|ssid|用户名|user(?:name)?\s*[:=]|config\s+(?:set|list)|-----BEGIN",
    re.IGNORECASE,
)
_PRIVATE_VALUE = re.compile(
    r"(?:https?|mqtts?|file)://\S+|(?:[a-z]:[\\/]|\\\\|~/|(?<!\w)/(?=\w))[^\r\n，。；！？]*|"
    r"\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b|"
    r"\b(?:[a-f0-9]{2}[:-]){5}[a-f0-9]{2}\b|\b[a-z0-9_-]{24,}\b",
    re.IGNORECASE,
)


def version(value):
    return value if isinstance(value, str) and _VERSION.fullmatch(value) else UNKNOWN


def build(value):
    return value if isinstance(value, str) and _COMMIT.fullmatch(value) else UNKNOWN


class PrivateText:
    """Recognize already-shown secrets during this run without keeping copies."""

    def __init__(self):
        self._key = secrets.token_bytes(32)
        self._values = deque(maxlen=64)

    def _digest(self, value):
        return hashlib.blake2s(value.casefold().encode("utf-8"), key=self._key).digest()

    def remember(self, value):
        if value:
            fingerprint = len(value), self._digest(value)
            if fingerprint in self._values:
                self._values.remove(fingerprint)
            self._values.append(fingerprint)

    def redact(self, text):
        values = set(self._values)
        lengths = sorted({length for length, _ in values}, reverse=True)
        if not lengths:
            return text
        result = []
        offset = 0
        while offset < len(text):
            matched = next((length for length in lengths if offset + length <= len(text)
                            and (length, self._digest(text[offset:offset + length])) in values), 0)
            if matched:
                result.append("〔已遮挡〕")
                offset += matched
            else:
                result.append(text[offset])
                offset += 1
        return "".join(result)


def clean_description(text: str, redact_known=None) -> str:
    """Only user-entered narrative takes this path. Diagnostics use fixed vocabularies."""
    if len(text) > 2000:
        raise ValueError("补充说明不能超过 2000 字。")
    if redact_known:
        text = redact_known(text)
    text = re.sub(r"-----BEGIN [^\r\n]+-----.*?(?:-----END [^\r\n]+-----|\Z)",
                  "〔已遮挡敏感内容〕", text, flags=re.DOTALL)
    text = re.sub(r"(?m)^\s*[-+0-9.eE]+(?:\s*[,;]\s*[-+0-9.eE]+){4,}\s*$",
                  "〔已遮挡训练数据〕", text)
    return "\n".join(
        "〔已遮挡敏感内容〕" if _SENSITIVE_LINE.search(line) else _PRIVATE_VALUE.sub("〔已遮挡〕", line)
        for line in text.splitlines()
    ).strip()


class FeedbackStore:
    def __init__(self, directory: Path):
        self.directory = directory

    def _path(self, record_id):
        if not _RECORD.fullmatch(record_id):
            raise ValueError("问题记录编号无效")
        return self.directory / f"{record_id}.json"

    def _lock(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        return file_lock(self.directory / "records.lock", exclusive=True)

    def _read(self, record_id):
        return json.loads(self._path(record_id).read_bytes())

    def save(self, snapshot, png, *, trace=None):
        record_id = uuid4().hex
        record = {
            "schema": 1, "id": record_id, "description": "",
            **snapshot,
            "screenshot": "saved" if png else "unavailable",
            "png": base64.b64encode(png).decode("ascii") if png else None,
        }
        with ExitStack() as stack:
            with trace.span("f8.lock") if trace else nullcontext():
                stack.enter_context(self._lock())
            with trace.span("f8.write") if trace else nullcontext():
                atomic_json(self._path(record_id), record)
        return record

    def records(self):
        if not self.directory.is_dir():
            return []
        with self._lock():
            records = [self._read(path.stem) for path in self.directory.glob("*.json")
                       if _RECORD.fullmatch(path.stem)]
        return sorted(records, key=lambda row: (row["created"], row["id"]))

    def describe(self, record_id, description, redact_known=None):
        safe = clean_description(description, redact_known)
        with self._lock():
            record = self._read(record_id)
            record["description"] = safe
            atomic_json(self._path(record_id), record)
        return record["description"]

    def delete(self, record_ids):
        with self._lock():
            for record_id in record_ids:
                self._path(record_id).unlink(missing_ok=True)

    def export(self, destination: Path, record_ids):
        if destination.resolve().is_relative_to(self.directory.resolve()):
            raise ValueError("请选择问题记录目录之外的位置")
        with self._lock():
            rows = [self._read(record_id) for record_id in dict.fromkeys(record_ids)]
            if not rows:
                raise ValueError("请先选择问题记录")
            rows.sort(key=lambda row: (row["created"], row["id"]))
            with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".zip", delete=False) as output:
                temporary = Path(output.name)
            try:
                with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
                    index, report = [], []
                    for row in rows:
                        png, logs = row.pop("png"), row.pop("logs")
                        prefix = f"records/{row['id']}"
                        row["log_file"] = prefix + "/events.json"
                        row["screenshot_file"] = prefix + "/window.png" if png else None
                        archive.writestr(row["log_file"], json_document(logs))
                        if png:
                            archive.writestr(row["screenshot_file"], base64.b64decode(png, validate=True))
                        index.append(row)
                        report.append(format_record(row, logs))
                    archive.writestr("index.json", json_document({"schema": 1, "records": index}))
                    archive.writestr("report.txt",
                                     ("魔杖控制中心 · 问题现场\n\n" + "\n\n".join(report) + "\n").encode("utf-8"))
                os.replace(temporary, destination)
            finally:
                temporary.unlink(missing_ok=True)


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _control_label(control):
    if not control:
        return UNKNOWN
    label = control["label"] or control["class"]
    state = {"disabled": "禁用", "normal": "可用", "readonly": "只读"}.get(control["state"], UNKNOWN)
    value = f"{label} [{state}] ({control['id']})"
    if control["condition"]:
        value += f" · {control['condition']}"
    return value


def format_record(row, logs=None):
    if row.get("kind") == "hang":
        return _format_hang(row, logs)
    context = row["context"]
    where = " → ".join(filter(None, (context["page"], context["section"], row["window"])))
    env = row["environment"]
    identity = row.get("console_build") or {}
    build_label = env["build"]
    if identity.get("build_id"):
        build_label = f"{identity['build_id']} · 构建日期（UTC） {identity['build_date']} · 提交 {identity['commit']}"
    recent = "\n".join(
        f"  {item['at']} · {' / '.join(filter(None, (item['page'], item['section'])))}"
        f" · {item['action']} · {_control_label(item['control'])}"
        for item in row["recent"]
    ) or "  暂无"
    screenshot = (row.get("screenshot_file") or "已保存"
                  if row["screenshot"] == "saved" else SCREENSHOT_MISSING)
    lines = [
        f"记录 {row['id']} · {row['created']} ({row['trigger']})",
        f"位置 {where}",
        f"控制台 {env['console_version']} · 构建 {build_label} · 固件 {context['firmware']}",
        f"环境 {env['os']} {env['os_release']} · Python {env['python']} · Tk {env['tk']}",
        f"设备 {context['device_mode']} · 场景 {context['scenario']} · 连接 {context['connection']}"
        f" · 模式 {context['actual_mode']} · 网络 {context['network_mode']}",
        f"前台 {context['operation']} · 后台 {context['background']} · 采集 {context['capture_mode']} / {context['capture_phase']}"
        f" · 设备任务 {'进行中' if context['device_busy'] else '空闲'} · 写入 {'是' if context['critical'] else '否'}",
        f"目标 {_control_label(row['target'])}",
        f"按键前焦点 {_control_label(row['focus'])}",
        f"最近点击 {_control_label(row['attempted'])}",
        "最近操作（先后顺序，点击记录表示尝试）", recent,
        f"截图 {screenshot}",
    ]
    if logs:
        errors = ", ".join(f"{item['source']}/{item['type']}"
                           for item in logs["console_errors"]) or "暂无"
        lines.append(f"控制台错误 {errors} · 设备事件 {len(logs['device_events'])} 条")
        if logs["training_error_visible"]:
            lines.append("训练页面正在显示错误。")
    if "log_file" in row:
        lines.append(f"脱敏日志 {row['log_file']}")
    lines.append(f"补充说明 {row['description'] or '未填写'}")
    return "\n".join(lines)


def _format_hang(row, report):
    if not report:
        return "诊断内容不可用，请查看导出的事件文件。"
    build_info = report["build"] or {}
    build = build_info.get("build_id") or build_info.get("version") or "未知"

    def step(event):
        elapsed = f" · {event['duration_ms']} ms" if "duration_ms" in event else ""
        operation = event["operation"][:8]
        return f"+{event['elapsed_ms']} ms · {operation} · {event['node']} · {event['phase']}{elapsed}"

    lines = [
        f"自动卡顿诊断 · {report['created']}",
        f"控制台 {build} · {report['platform']} · {report['device_mode']} · {report['page']}",
        f"最后界面心跳 {report['last_heartbeat']}",
        f"取证时心跳已中断 {report['heartbeat_age_ms']} ms · 阈值 {report['threshold_ms']} ms",
        "最后返回的节点",
        step(report["last_completed"]) if report["last_completed"] else "无可用节点",
        "尚未返回的节点",
        *([step(event) for event in report["pending"]] or ["无可用节点"]),
        "时间线",
        *([step(event) for event in report["events"]] or ["无可用节点"]),
        "各线程调用位置" + ("（线程数超出上限）" if report["threads_truncated"] else ""),
    ]
    for thread in report["threads"]:
        lines.append(f"  线程 {thread['thread']} · {thread['role']}")
        for frame in thread["frames"]:
            if frame["module"] == "external":
                lines.append("    外部位置（已省略）")
            else:
                lines.append(f"    {frame['module']}.{frame['function']} · 第 {frame['line']} 行")
    if not report["threads"]:
        lines.append("无可用线程快照")
    lines.extend(["未执行自动截图。", f"补充说明 {row['description'] or '未填写'}"])
    return "\n".join(lines)
