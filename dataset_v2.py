"""Versioned raw attempts and CSV samples committed together under a round lock."""
from __future__ import annotations

from contextlib import contextmanager
from collections import OrderedDict
import csv
from datetime import datetime, timezone
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import uuid

from capture import GestureStatus, _validate_rows
from preprocessing import PROFILE, PROFILE_HASH, PROFILE_ID, preprocess

META_REL = Path(".gesture-trainer/v2/dataset.json")
BASE_REL = META_REL.parent
PENDING_REL = BASE_REL / "pending.json"

# The digest is checked against freshly read bytes before this cache is used.
# Cache only the expensive deterministic preprocessing, never file validation.
# Immutable tuples cannot be changed by a caller holding a returned manifest.
_SEMANTIC_CACHE_LIMIT = 256
_SEMANTIC_CACHE: OrderedDict[tuple[str, str], tuple[tuple[float, float], ...]] = OrderedDict()
_SEMANTIC_CACHE_LOCK = threading.Lock()


def _remember_features(raw_sha256: str, features) -> tuple:
    key = (PROFILE_HASH, raw_sha256)
    immutable = tuple(tuple(pair) for pair in features)
    with _SEMANTIC_CACHE_LOCK:
        _SEMANTIC_CACHE[key] = immutable
        _SEMANTIC_CACHE.move_to_end(key)
        while len(_SEMANTIC_CACHE) > _SEMANTIC_CACHE_LIMIT:
            _SEMANTIC_CACHE.popitem(last=False)
    return immutable


def _verified_features(raw_sha256: str, attempt: dict) -> tuple:
    """Called only after _artifact verifies the current raw bytes and digest."""
    key = (PROFILE_HASH, raw_sha256)
    with _SEMANTIC_CACHE_LOCK:
        features = _SEMANTIC_CACHE.get(key)
        if features is not None:
            _SEMANTIC_CACHE.move_to_end(key)
            return features
    result = preprocess(attempt["frames"], manual=attempt.get("mode") == "manual")
    return _remember_features(raw_sha256, result["features"])


class DatasetError(ValueError):
    pass


def is_v2(directory) -> bool:
    return (Path(directory).expanduser() / META_REL).is_file()


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _encode(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2,
                       allow_nan=False) + "\n").encode("utf-8")


def _atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".commit-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _legacy(directory: Path) -> bool:
    return not is_v2(directory) and any(directory.glob("*.csv"))


@contextmanager
def _lock(directory: Path, exclusive=True):
    folder = directory / BASE_REL
    if exclusive:
        folder.mkdir(parents=True, exist_ok=True)
    with (folder / "round.lock").open("a+b" if exclusive else "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def ensure_dataset(directory) -> dict:
    directory = Path(directory).expanduser().resolve()
    if _legacy(directory):
        raise DatasetError("旧版 CSV 目录只读，请选择新的空目录采集 V2 数据；不会自动转换。")
    with _lock(directory):
        if (directory / PENDING_REL).exists():
            raise DatasetError("发现未完成的数据提交；已阻止续写和训练，请保留目录用于检查。")
        if is_v2(directory):
            return _validate(directory)
        if any(directory.glob("*.csv")):
            raise DatasetError("目录已出现 CSV 文件，无法初始化新的 V2 数据集。")
        metadata = {
            "dataset_version": 2, "capture_protocol": 2,
            "preprocess_id": PROFILE_ID, "preprocess_hash": PROFILE_HASH,
            "preprocess_profile": PROFILE, "entries": [], "csv_sha256": {},
            "revision": uuid.uuid4().hex,
        }
        _atomic(directory / META_REL, _encode(metadata))
        return _validate(directory)


def _read_metadata(directory: Path) -> dict:
    if (directory / PENDING_REL).exists():
        raise DatasetError("发现未完成的数据提交；此轮暂不可续写或训练。")
    if not is_v2(directory):
        if _legacy(directory):
            raise DatasetError("旧版 CSV 目录只读，请选择新的空目录采集 V2 数据。")
        raise DatasetError("尚未创建 V2 数据集，请先采集并保存样本。")
    try:
        value = json.loads((directory / META_REL).read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("dataset_version") != 2 or value.get("capture_protocol") != 2:
            raise DatasetError("数据集版本或采集协议不匹配。")
        if value.get("preprocess_id") != PROFILE_ID or value.get("preprocess_hash") != PROFILE_HASH or value.get("preprocess_profile") != PROFILE:
            raise DatasetError("数据集预处理配置与当前工具不一致；禁止混用。")
        if not isinstance(value.get("entries"), list) or not isinstance(value.get("csv_sha256"), dict):
            raise DatasetError("数据集清单结构损坏。")
        return value
    except (OSError, ValueError, TypeError) as error:
        if isinstance(error, DatasetError):
            raise
        raise DatasetError(f"无法读取 V2 数据集清单：{error}") from error


def _artifact(directory: Path, entry: dict) -> tuple[Path, dict]:
    try:
        relative = Path(entry["path"])
        path = (directory / relative).resolve()
        if relative.is_absolute() or not path.is_relative_to((directory / BASE_REL / "attempts").resolve()):
            raise DatasetError("原始动作记录路径无效。")
        content = path.read_bytes()
        if _digest(content) != entry["sha256"]:
            raise DatasetError(f"原始动作记录已变化：{relative}")
        attempt = json.loads(content)
        if not isinstance(attempt, dict) or attempt.get("id") != entry["id"] or attempt.get("gesture") != entry["gesture"] or attempt.get("status") != entry["status"]:
            raise DatasetError(f"原始动作记录与清单不符：{relative}")
        return path, attempt
    except (OSError, KeyError, TypeError, ValueError) as error:
        if isinstance(error, DatasetError):
            raise
        raise DatasetError(f"原始动作记录无效：{error}") from error


def _validate(directory: Path, require_complete=False) -> dict:
    metadata = _read_metadata(directory)
    saved = {i: [] for i in range(13)}
    snapshot = {}
    identifiers = set()
    for entry in metadata["entries"]:
        if not isinstance(entry, dict) or type(entry.get("gesture")) is not int or entry["gesture"] not in range(13) or not isinstance(entry.get("id"), str) or entry["id"] in identifiers:
            raise DatasetError("动作记录清单存在无效编号或重复记录。")
        identifiers.add(entry["id"])
        if entry.get("status") == "saved":
            path, attempt = _artifact(directory, entry)
            saved[entry["gesture"]].append((attempt, entry["sha256"]))
            snapshot[str(path.relative_to(directory))] = entry["sha256"]
    actual_csv = {p.name for p in directory.glob("*.csv")}
    expected_csv = set(metadata["csv_sha256"])
    if actual_csv != expected_csv:
        raise DatasetError("CSV 文件集合与 V2 清单不一致；检测到外部新增、移除或旧版文件。")
    counts = {}
    for gesture in range(13):
        samples = sorted(saved[gesture], key=lambda item: item[0].get("row", 0))
        counts[str(gesture)] = len(samples)
        filename = f"{gesture}.csv"
        if not samples:
            if filename in expected_csv:
                raise DatasetError(f"{filename} 存在但没有对应的已保存原始动作。")
            continue
        path = directory / filename
        content = path.read_bytes()
        if _digest(content) != metadata["csv_sha256"].get(filename):
            raise DatasetError(f"{filename} 已被外部修改；请保留原始记录并停止混用。")
        _validate_rows(content, gesture, filename)
        rows = list(csv.reader(io.StringIO(content.decode("utf-8"), newline="")))
        if len(rows) != len(samples):
            raise DatasetError(f"{filename} 样本数与原始动作记录不一致。")
        for index, (row, (attempt, raw_sha256)) in enumerate(zip(rows, samples), 1):
            if attempt.get("row") != index:
                raise DatasetError(f"{filename} 的样本行号不连续。")
            try:
                features = _verified_features(raw_sha256, attempt)
                expected = [value for pair in features for value in pair]
                if list(map(float, row[1:])) != expected or tuple(tuple(pair) for pair in attempt.get("features", [])) != features:
                    raise DatasetError(f"{filename} 第 {index} 行与原始数据预处理结果不一致。")
            except (KeyError, TypeError, ValueError) as error:
                raise DatasetError(f"{filename} 第 {index} 行原始动作校验失败：{error}") from error
    if require_complete and any(counts[str(i)] < 3 for i in range(13)):
        raise DatasetError("V2 训练需要 13 类手势，每类至少 3 条已保存样本。")
    return {**metadata, "counts": counts, "raw_snapshot": snapshot,
            "dataset_sha256": dict(metadata["csv_sha256"]), "profile": metadata["preprocess_profile"]}


def validate_dataset(directory, require_complete=False) -> dict:
    directory = Path(directory).expanduser().resolve()
    if not is_v2(directory):
        return _validate(directory, require_complete)
    try:
        with _lock(directory, exclusive=False):
            return _validate(directory, require_complete)
    except OSError as error:
        raise DatasetError(f"无法检查数据集：{error}") from error


def scan_dataset_v2(directory) -> dict[int, GestureStatus]:
    directory = Path(directory).expanduser().resolve()
    if not is_v2(directory) and not any(directory.glob("*.csv")) and not (directory / PENDING_REL).exists():
        if directory.exists() and not directory.is_dir():
            return {i: GestureStatus(0, "手势目录必须是文件夹") for i in range(13)}
        return {i: GestureStatus(0) for i in range(13)}
    try:
        metadata = validate_dataset(directory)
        return {i: GestureStatus(metadata["counts"][str(i)]) for i in range(13)}
    except (OSError, ValueError) as error:
        # Existing legacy counts remain visible, with an explicit read-only error.
        counts = {}
        for i in range(13):
            try:
                path = directory / f"{i}.csv"
                counts[i] = _validate_rows(path.read_bytes(), i, path.name) if path.is_file() and _legacy(directory) else 0
            except (OSError, ValueError):
                counts[i] = 0
        return {i: GestureStatus(counts[i], str(error)) for i in range(13)}


def load_attempts(directory, gesture) -> list[dict]:
    directory = Path(directory).expanduser().resolve()
    if type(gesture) is not int or gesture not in range(13):
        raise DatasetError("手势编号必须是 0～12。")
    if not is_v2(directory):
        return []
    with _lock(directory, exclusive=False):
        metadata = _read_metadata(directory)
        attempts = [_artifact(directory, entry)[1] for entry in metadata["entries"] if entry.get("gesture") == gesture]
    return sorted(attempts, key=lambda attempt: (attempt["created_at"], attempt["id"]))


def save_attempt(directory, gesture, attempt, save_sample=False) -> dict:
    """Persist previews too; only explicit save_sample commits a training row."""
    directory = Path(directory).expanduser().resolve()
    if type(gesture) is not int or gesture not in range(13):
        raise DatasetError("手势编号必须是 0～12。")
    # Existing rounds are fully checked once below while holding the writer
    # lock. Revalidating in ensure_dataset first used to duplicate the work.
    if not is_v2(directory):
        ensure_dataset(directory)
    with _lock(directory):
        checked = _validate(directory)
        metadata = {key: value for key, value in checked.items()
                    if key not in ("counts", "raw_snapshot", "dataset_sha256", "profile")}
        record = dict(attempt)
        record.setdefault("id", uuid.uuid4().hex)
        if not isinstance(record["id"], str) or not record["id"] or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for c in record["id"]):
            raise DatasetError("动作记录 ID 无效。")
        if record.get("mode") not in ("manual", "auto"):
            raise DatasetError("动作采集模式必须是 manual 或 auto。")
        if record.get("gesture", gesture) != gesture:
            raise DatasetError("动作编号与保存目标不一致。")
        record["gesture"] = gesture
        record.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        record.setdefault("reason", "")
        record.setdefault("frames", [])
        record.setdefault("used_start", None)
        record.setdefault("used_end", None)
        frames = record["frames"]
        record["duration_ms"] = (frames[-1]["t_us"] - frames[0]["t_us"]) / 1000 if len(frames) > 1 else 0
        previous_entry = next((entry for entry in metadata["entries"] if entry["id"] == record["id"]), None)
        if previous_entry and previous_entry["status"] == "saved":
            raise DatasetError("此动作已保存，不能重复计数或覆盖。")
        if previous_entry:
            _, previous = _artifact(directory, previous_entry)
            if previous["frames"] != frames or previous["mode"] != record["mode"] or previous["gesture"] != gesture:
                raise DatasetError("待保存预览的原始数据已变化，已停止提交。")
        csv_path = directory / f"{gesture}.csv"
        previous_csv = csv_path.read_bytes() if csv_path.exists() else None
        csv_content = None
        if save_sample:
            if record.get("status") in ("rejected", "interrupted") or record.get("invalid_reasons"):
                raise DatasetError("此段数据有完整性问题，只保留轨迹，不能保存为训练样本。")
            processed = preprocess(frames, manual=record["mode"] == "manual")
            record.update(processed)
            record["status"] = "saved"
            record["row"] = checked["counts"][str(gesture)] + 1
            output = io.StringIO(newline="")
            csv.writer(output, lineterminator="\n").writerow([gesture, *(v for pair in record["features"] for v in pair)])
            csv_content = (previous_csv or b"") + output.getvalue().encode("utf-8")
            metadata["csv_sha256"][csv_path.name] = _digest(csv_content)
        elif record.get("status") not in ("preview", "rejected", "interrupted"):
            raise DatasetError("未保存动作必须标为 preview、rejected 或 interrupted。")
        relative = BASE_REL / "attempts" / str(gesture) / f"{record['id']}.json"
        raw_content = _encode(record)
        if save_sample:
            _remember_features(_digest(raw_content), record["features"])
        entry = {"id": record["id"], "gesture": gesture, "status": record["status"],
                 "path": str(relative), "sha256": _digest(raw_content)}
        metadata["entries"] = [entry if old["id"] == record["id"] else old for old in metadata["entries"]]
        if previous_entry is None:
            metadata["entries"].append(entry)
        metadata["revision"] = uuid.uuid4().hex
        pending = directory / PENDING_REL
        _atomic(pending, _encode({"attempt": record["id"], "gesture": gesture,
                                 "previous_revision": checked["revision"], "next_revision": metadata["revision"]}))
        # Leave pending.json on any failure. An incomplete multi-file commit is
        # never treated as a sample and requires explicit recovery, not guessing.
        _atomic(directory / relative, raw_content)
        if csv_content is not None:
            actual = csv_path.read_bytes() if csv_path.exists() else None
            if actual != previous_csv:
                raise DatasetError("CSV 在提交期间被外部修改，已停止且保留未完成提交标记。")
            _atomic(csv_path, csv_content)
            if csv_path.read_bytes() != csv_content:
                raise DatasetError("CSV 提交后发生外部修改，已停止。")
        _atomic(directory / META_REL, _encode(metadata))
        pending.unlink()
        descriptor = os.open(pending.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return record
