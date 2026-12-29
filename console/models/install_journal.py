"""Recover one personal-model install per verified wand from the local journal."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import uuid

from console.capture.smooth_preprocessing import validate_seconds
from console.models import model_install as protocol
from console.device.device_client import DeviceError
from console.storage.io import atomic_write, file_lock, sync_directory


@dataclass(frozen=True)
class Target:
    device_id: str
    digest: str
    model_sha256: str
    bundle_sha256: str
    result: str
    seconds: float
    phase: str

    def matches(self, payload):
        return (payload.digest, payload.model_sha256, payload.bundle_sha256) == (
            self.digest, self.model_sha256, self.bundle_sha256
        )


@dataclass(frozen=True)
class Inspection:
    target: Target | None
    status: dict
    action: str
    message: str
    record_sha256: str = ""


def _valid_digest(value):
    return isinstance(value, str) and protocol.DIGEST.fullmatch(value)


class InstallJournal:
    def __init__(self, storage, identity):
        if not isinstance(identity, str) or not protocol.IDENTITY.fullmatch(identity):
            raise DeviceError("请先重新核对设备身份。")
        self.identity = identity
        self.path = Path(storage) / "model-installs" / (identity + ".json")

    def _lock(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return file_lock(self.path.with_suffix(".lock"), exclusive=True)

    def _read(self, record):
        value = json.loads(record)
        if not isinstance(value, dict) or not _valid_digest(value.get("digest")):
            raise ValueError("模型安装记录的负载摘要异常")
        if value.keys() == {"digest", "result", "seconds"}:
            if not isinstance(value["result"], str) or not value["result"]:
                raise ValueError("旧版模型安装记录的来源异常")
            # The old per-device filename is its device binding. The firmware's
            # active install digest covers the entire payload and its model bytes.
            return Target(self.identity, value["digest"], "", "", value["result"],
                          validate_seconds(value["seconds"]), "legacy")
        if value.get("device_id") not in (None, self.identity):
            raise DeviceError("安装记录属于另一支魔杖。请核对设备身份。")
        if (type(value.get("version")) is not int or value["version"] != 1
                or value.get("device_id") != self.identity
                or not _valid_digest(value.get("model_sha256"))
                or not _valid_digest(value.get("bundle_sha256"))
                or value.get("phase") not in ("prepared", "upload-sent", "reboot-sent")
                or not isinstance(value.get("result"), str) or not value["result"]):
            raise ValueError("模型安装记录的来源、摘要或阶段异常")
        return Target(self.identity, value["digest"], value["model_sha256"], value["bundle_sha256"],
                      value["result"], validate_seconds(value["seconds"]), value["phase"])

    def _save(self, target, phase=None):
        value = asdict(target) | {"version": 1}
        if phase is not None:
            value["phase"] = phase
        atomic_write(self.path, (json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8"))

    def _archive(self):
        folder = self.path.parent / "archive"
        folder.mkdir(exist_ok=True)
        destination = folder / f"{self.identity}-{uuid.uuid4().hex}.json"
        os.replace(self.path, destination)
        sync_directory(folder)
        sync_directory(self.path.parent)
        return destination

    def _inspect(self, client):
        status = protocol.checked_status(client, self.identity)
        pending = status["pending_model_install_sha256"]
        record = self.path.read_bytes()
        record_hash = sha256(record).hexdigest()
        try:
            target = self._read(record)
        except (ValueError, KeyError, TypeError):
            action = "archive" if status["storage_available"] and not pending else "blocked"
            return Inspection(None, status, action, "上次安装记录异常。"
                              + ("已核对该魔杖没有待激活模型，可归档异常记录。"
                                 if action == "archive" else "尚不能确认无待激活模型，请保留记录。"),
                              record_hash)
        try:
            if protocol.active(status, target):
                return Inspection(target, status, "verified", "已回读个人模型激活")
        except DeviceError as error:
            action = "archive" if status["storage_available"] and not pending else "blocked"
            return Inspection(target, status, action, str(error), record_hash)
        if pending:
            if pending != target.digest:
                return Inspection(target, status, "blocked", "这支魔杖有另一份待激活模型，请保留记录。")
            if target.phase in ("reboot-sent", "legacy"):
                return Inspection(target, status, "wait", "该目标仍待激活，先前重启状态待确认。"
                                  "请先等待魔杖恢复；若仍未激活，可手动重启同一支魔杖后再次回读。")
            return Inspection(target, status, "activate", "目标模型已保存在魔杖，可确认重启激活。")
        if not status["storage_available"]:
            return Inspection(target, status, "blocked", "魔杖模型存储不可用，暂无法确认恢复方式，请保留记录。")
        if target.phase == "prepared":
            return Inspection(target, status, "upload", "魔杖没有待激活模型。继续上传需要同一份模型文件。")
        return Inspection(target, status, "archive", "已核对目标未激活且这支魔杖没有待激活模型。"
                          "可以归档上次记录，再主动发起一次新的上传。", record_hash)

    def verify(self, client, *, settle=False):
        """Read the wand. Settling an independently verified result only moves local metadata."""
        with self._lock():
            result = self._inspect(client)
            if settle and result.action == "verified":
                self._archive()
            return result

    def archive_abnormal(self, client, *, expected=None):
        with self._lock():
            check = self._inspect(client)
            if check.action != "archive":
                raise DeviceError(check.message)
            if expected is not None and expected.record_sha256 != check.record_sha256:
                raise DeviceError("本机安装记录已变化，请重新核验。")
            return self._archive()

    def start(self, client, payload, result, seconds, cancel, emit, *, reconnect):
        target = Target(self.identity, payload.digest, payload.model_sha256, payload.bundle_sha256,
                        str(Path(result).resolve()), validate_seconds(seconds), "prepared")
        with self._lock():
            if self.path.exists():
                raise DeviceError("这支魔杖已有本机安装记录，请先核验上次安装。")
            self._save(target)
            return self._install(client, target, cancel, emit, reconnect, payload=payload)

    def continue_install(self, client, expected, cancel, emit, *, reconnect, source=None):
        if expected.action not in ("activate", "upload"):
            raise ValueError("请先核验上次安装。")
        with self._lock():
            check = self._inspect(client)
            if check.target != expected.target:
                raise DeviceError("本机安装记录已变化，请重新核验。")
            if check.action == "verified":
                self._archive()
                return check.status
            if check.action != expected.action:
                raise DeviceError(check.message)
            return self._install(client, check.target, cancel, emit, reconnect,
                                 allow_upload=check.action == "upload", source=source)

    def _install(self, client, target, cancel, emit, reconnect, *,
                 payload=None, allow_upload=True, source=None):
        def load():
            if not allow_upload:
                raise DeviceError("待激活模型已变化，请重新核验；未上传模型。")
            try:
                chosen = payload if payload is not None else protocol.encode(source or target.result, target.seconds)
            except (ValueError, OSError) as error:
                raise ValueError("需要选择原训练结果或其完整备份。请找到原模型后继续上传。") from error
            if not target.matches(chosen):
                raise ValueError("所选模型与上次记录的负载、模型或模型包摘要不一致。")
            return chosen

        status = protocol.install(
            client, self.identity, target, cancel, emit, reconnect=reconnect, load_payload=load,
            before_upload=lambda: self._save(target, "upload-sent"),
            before_reboot=lambda: self._save(target, "reboot-sent"),
        )
        self._archive()
        return status
