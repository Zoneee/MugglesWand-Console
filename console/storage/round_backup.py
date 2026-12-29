"""Verify an intact copy of the round without rewriting its model provenance."""
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile

from console.storage.sample_csv import scan_dataset
from console.storage import legacy_dataset as dataset_v2, gesture_dataset as dataset_v3
from console.storage.io import atomic_write, json_document, sync_directory


RECEIPT = ".muggleswand-backup.json"
LOCKS = {dataset_v2.BASE_REL / "round.lock", dataset_v3.BASE_REL / "round.lock"}


def _checkpoint(cancel):
    if cancel.is_set():
        raise dataset_v3.DatasetError("已取消本次文件操作，原目录保留。")


def _is_link(path):
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _managed_files(directory):
    managed = directory / ".gesture-trainer"
    if _is_link(managed):
        raise ValueError(f"轮次包含链接，请检查文件位置：{managed}")
    paths = list(directory.glob("*.csv"))
    for folder, subdirectories, files in os.walk(managed, followlinks=False, onerror=_raise):
        base = Path(folder)
        for name in subdirectories:
            if _is_link(base / name):
                raise ValueError(f"轮次包含链接，请检查文件位置：{base / name}")
        paths.extend(base / name for name in files)
    for path in sorted(paths):
        relative = path.relative_to(directory)
        if _is_link(path) or not path.is_file():
            raise ValueError(f"轮次包含链接或非常规文件，请检查文件位置：{path}")
        if relative not in LOCKS:
            yield relative


def _raise(error):
    if not isinstance(error, FileNotFoundError):
        raise error


def _inventory(directory, cancel):
    result = {}
    for relative in _managed_files(directory):
        _checkpoint(cancel)
        digest = sha256()
        with (directory / relative).open("rb") as content:
            while block := content.read(1024 * 1024):
                _checkpoint(cancel)
                digest.update(block)
        result[relative.as_posix()] = digest.hexdigest()
    return result


def _validate_round(directory):
    if dataset_v3.is_v3(directory):
        with dataset_v3._lock(directory):
            data = dataset_v3._validate(directory)
            for entry in data["entries"]:
                dataset_v3._artifact(directory, entry)
            for entry in data["archives"]:
                dataset_v3._load_archive(directory, entry)
        return 3
    if dataset_v2.is_v2(directory):
        dataset_v2.validate_dataset(directory)
        return 2
    state = scan_dataset(directory)
    if error := next((item.error for item in state.values() if item.error), ""):
        raise ValueError(error)
    if any((directory / path).exists() for path in (dataset_v2.PENDING_REL, dataset_v3.PENDING_REL)):
        raise ValueError("手势目录还有中断的数据事务，请先恢复。")
    if any(item.count for item in state.values()):
        return 1
    if (directory / ".gesture-trainer/runs").is_dir():
        # An all-default V3 run can generate a model before creating a personal data manifest.
        return 0
    raise ValueError("轮次没有可备份的样本或模型。")


def _paths(source, destination):
    source = Path(source).expanduser().resolve()
    destination = Path(destination).expanduser().resolve()
    if not source.is_dir():
        raise ValueError(f"源目录不存在：{source}")
    if destination.exists() or source == destination or source in destination.parents:
        raise ValueError("请使用全新且独立于源目录的目标文件夹。")
    return source, destination


def _publish_copy(source, destination, manifest, cancel, emit, *, keep_receipt):
    inventory = manifest["files"]
    version = manifest["dataset_version"]
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".round-copy-", dir=destination.parent) as temporary:
        stage = Path(temporary) / "round"
        stage.mkdir()
        for index, relative in enumerate(inventory, 1):
            _checkpoint(cancel)
            path = stage / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            with (source / relative).open("rb") as reader, path.open("xb") as writer:
                while block := reader.read(1024 * 1024):
                    _checkpoint(cancel)
                    writer.write(block)
                writer.flush()
                os.fsync(writer.fileno())
            emit("progress", value=80 * index / len(inventory))
        for lock in LOCKS:
            if (stage / lock.parent / "dataset.json").is_file():
                (stage / lock).touch()
        if _inventory(stage, cancel) != inventory or _validate_round(stage) != version:
            raise ValueError("副本摘要或样本核验失败，目标目录未发布。")
        if _inventory(source, cancel) != inventory:
            raise ValueError("源目录在处理期间发生变化，请结束正在使用该轮次的任务后重试。")
        if keep_receipt:
            atomic_write(stage / RECEIPT, json_document(manifest, sort_keys=True))
        _checkpoint(cancel)
        if destination.exists():
            raise ValueError("目标目录已被占用，文件操作已停止。")
        stage.rename(destination)
        sync_directory(destination.parent)
    emit("progress", value=100)
    return destination


def backup_round(source, destination, cancel, emit):
    """Copy managed round files to a new verified backup folder."""
    source, destination = _paths(source, destination)
    emit("phase", message=f"正在核验并备份手势目录：{source}\n目标：{destination}")
    _checkpoint(cancel)
    for _ in _managed_files(source):
        _checkpoint(cancel)
    with ExitStack() as stack:
        version = _validate_round(source)
        if version == 3:
            stack.enter_context(dataset_v3._lock(source))
        elif version == 2:
            stack.enter_context(dataset_v2._lock(source, exclusive=False))
        inventory = _inventory(source, cancel)
        if not inventory:
            raise ValueError("轮次没有可备份的文件。")
        receipt = {"version": 1, "dataset_version": version, "original_directory": str(source), "files": inventory}
        result = _publish_copy(source, destination, receipt, cancel, emit, keep_receipt=True)
    emit("phase", message=f"已核验备份：{result}")
    return result


def restore_round(backup, destination, cancel, emit):
    """Check the backup receipt and publish only to a fresh round directory."""
    backup, destination = _paths(backup, destination)
    receipt = backup / RECEIPT
    if not receipt.is_file() or _is_link(receipt):
        raise ValueError(f"请选择包含核验清单 {RECEIPT} 的备份文件夹。")
    manifest = json.loads(receipt.read_bytes())
    if (not isinstance(manifest, dict) or type(manifest.get("version")) is not int or manifest["version"] != 1
            or type(manifest.get("dataset_version")) is not int or manifest["dataset_version"] not in (0, 1, 2, 3)
            or not isinstance(manifest.get("files"), dict) or not manifest["files"]):
        raise ValueError("备份核验清单无效。")
    emit("phase", message=f"正在核验备份：{backup}\n恢复至：{destination}")
    if _inventory(backup, cancel) != manifest["files"]:
        raise ValueError("备份文件集合或摘要不符，目标目录未发布。")
    result = _publish_copy(backup, destination, manifest, cancel, emit, keep_receipt=False)
    emit("phase", message=f"已核验恢复：{result}。历史模型保留来源，请重新训练后安装。")
    return result
