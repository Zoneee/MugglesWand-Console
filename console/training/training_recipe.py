"""Read-only composition of personal V3 samples and explicit legacy defaults."""
from __future__ import annotations

from collections import defaultdict, OrderedDict
import csv
import functools
import hashlib
import io
import json
import math
from pathlib import Path
import random
import threading
import struct

from console.capture.smooth_preprocessing import PROFILE, PROFILE_HASH, PROFILE_ID, preprocess, preprocess_legacy_window, validate_seconds, policy

from console.storage.io import sorted_json_bytes
from console.storage.paths import BUNDLE, DEFAULT_ORIGINAL_DIR
RECIPE_VERSION = 1
_RECIPE_CACHE = OrderedDict()
_CACHE_LOCK = threading.Lock()


def digest(value):
    return hashlib.sha256(sorted_json_bytes(value)).hexdigest()


def recipe_digest(recipe):
    # Duration is an acceptance policy, not part of the numerical model inputs.
    return digest({key: value for key, value in recipe.items() if key not in ("recipe_hash", "runtime_policy")})


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _row_identity(values):
    # Model inputs are float32; canonical binary values avoid text-format aliases.
    return hashlib.sha256(struct.pack("<200f", *(0.0 if x == 0 else x for x in values))).hexdigest()


def _personal(directory):
    marker = directory / ".gesture-trainer/v3/dataset.json"
    if marker.exists():
        from console.storage.gesture_dataset import validate_dataset
        # Every exposed feature has already been replayed from verified raw data.
        return validate_dataset(directory, require_complete=False)
    if (directory / ".gesture-trainer/v3/pending.json").exists():
        raise ValueError("个人目录存在未完成的 V3 提交，请先检查数据")
    if (directory / ".gesture-trainer/v2/dataset.json").exists() or any(directory.glob("*.csv")):
        raise ValueError("此目录是旧数据；请先显式迁移到 V3 新目录，或选择空目录使用默认数据")
    if directory.exists() and not directory.is_dir():
        raise ValueError("手势目录必须是文件夹")
    return {"dataset_version": 3, "counts": {str(i): 0 for i in range(13)},
            "samples": [], "raw_snapshot": {}, "dataset_sha256": {}, "recollect_required": []}


@functools.lru_cache(maxsize=32)
def _default_inventory(path_text, sha256):
    path = Path(path_text)
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise ValueError("默认来源在读取期间变化")
    output, seen = [], set()
    label = int(path.stem)
    for number, row in enumerate(csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline="")), 1):
        try:
            if len(row) != 201 or int(row[0]) != label:
                raise ValueError("列数或标签错误")
            values = [float(x) for x in row[1:]]
            if any(not math.isfinite(x) or abs(x) > 3.4028234663852886e38 for x in values):
                raise ValueError("数值错误")
        except ValueError as error:
            raise ValueError(f"默认 {path.name} 第 {number} 行无效：{error}") from error
        identity = _row_identity(values)
        if identity not in seen:
            output.append({"label": label, "group_id": "original:" + identity, "training_only": False})
            seen.add(identity)
    if len(output) < 3:
        raise ValueError(f"手势 {label} 的原版数据只有 {len(output)} 条独立样本，需要 3 条。"
                         "请恢复原版数据，或为该手势采足个人样本。")
    return output


@functools.lru_cache(maxsize=256)
def _personal_policy(path_text, raw_sha256, max_seconds):
    raw_bytes = Path(path_text).read_bytes()
    if hashlib.sha256(raw_bytes).hexdigest() != raw_sha256:
        raise ValueError("个人原始轨迹已变化")
    raw = json.loads(raw_bytes)
    result = preprocess(raw["frames"], manual=raw["mode"] == "manual",
                        initial_state=raw["initial_state"], max_seconds=max_seconds)
    return result["features"]


def source_overview(directory, target=5, max_seconds=3, default_dir=None):
    """Fast readiness/labels for GUI; never transform 1,560 legacy windows here."""
    if type(target) is not int or target < 1:
        raise ValueError("采集目标必须为正整数")
    max_seconds = validate_seconds(max_seconds)
    directory = Path(directory).expanduser().resolve()
    original = Path(default_dir or DEFAULT_ORIGINAL_DIR).expanduser().resolve()
    personal = _personal(directory)
    needed = max(3, target)
    counts = personal["counts"]
    short = [
        f"手势 {label} 已采纳 {counts[str(label)]}/{needed} 条"
        for label in range(13)
        if counts[str(label)] < needed and (counts[str(label)] or label in personal.get("recollect_required", []))
    ]
    if short:
        next_step = "请先把采集目标设为至少 3，再补采。" if target < 3 else "请回到「手势采集」补足并采纳样本。"
        raise ValueError("、".join(short) + "。" + next_step)
    descriptors, classes = [], {}
    for label in range(13):
        count = counts[str(label)]
        if count:
            selected = [sample for sample in personal["samples"] if sample["gesture"] == label]
            for sample in selected:
                _personal_policy(sample["raw_path"], sample["raw_sha256"], max_seconds)
                identity = sample.get("sample_id", sample["id"])
                descriptors.append({"label": label, "group_id": "personal:" + sample.get("group_id", identity),
                                    "training_only": bool(sample.get("training_only"))})
            classes[str(label)] = {"source": "personal", "count": count}
        else:
            path = original / f"{label}.csv"
            try:
                defaults = _default_inventory(str(path), file_hash(path))
            except FileNotFoundError as error:
                raise ValueError(f"缺少手势 {label} 的原版数据，无法覆盖 13 类。"
                                 "请恢复项目原版数据，或为该手势采足个人样本。") from error
            descriptors.extend(defaults)
            classes[str(label)] = {"source": "default", "count": len(defaults)}
    _splits(descriptors, 42)
    return {"class_sources": classes, "counts": personal["counts"], "runtime_policy": policy(max_seconds)}


@functools.lru_cache(maxsize=32)
def _default_file(path_text, sha256, max_seconds, profile_hash):
    path = Path(path_text)
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise ValueError(f"默认文件在读取期间变化：{path.name}")
    label = int(path.stem)
    output = []
    seen = set()
    for line, row in enumerate(csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline="")), 1):
        if len(row) != 201:
            raise ValueError(f"默认 {path.name} 第 {line} 行必须为 201 列")
        try:
            if int(row[0]) != label:
                raise ValueError("标签不符")
            values = [float(x) for x in row[1:]]
            if not all(math.isfinite(x) for x in values):
                raise ValueError("数值非有限")
        except ValueError as error:
            raise ValueError(f"默认 {path.name} 第 {line} 行无效：{error}") from error
        identity = _row_identity(values)
        if identity in seen:
            continue  # A repeated original window never adds independent evidence.
        seen.add(identity)
        pairs = [values[i:i + 2] for i in range(0, 200, 2)]
        processed = preprocess_legacy_window(pairs, max_seconds=max_seconds)
        output.append({"label": label, "features": processed["features"], "source": "default",
                       "source_id": f"{path.name}:{line}:{identity}", "group_id": "original:" + identity,
                       "training_only": False, "original_row": line, "row_sha256": identity})
    if len(output) < 3:
        raise ValueError(f"默认手势 {label} 不足 3 条独立有效样本")
    return output


def _splits(samples, seed):
    by_class = defaultdict(lambda: defaultdict(list))
    group_labels = {}
    for index, sample in enumerate(samples):
        group = sample["group_id"]
        label = sample["label"]
        if group in group_labels and group_labels[group] != label:
            raise ValueError("同一原始动作被分配给多个标签，请检查标注")
        group_labels[group] = label
        by_class[label][group].append(index)
    result = {"train": [], "validation": [], "test": []}
    rng = random.Random(seed)
    for label in range(13):
        groups = by_class[label]
        forced, eligible = [], []
        for key in sorted(groups):
            target = forced if any(samples[i]["training_only"] for i in groups[key]) else eligible
            target.append(key)
        rng.shuffle(eligible)
        if len(eligible) < 2:
            raise ValueError(f"手势 {label} 已有 {len(eligible)} 条独立的普通采集样本，"
                             "至少需要 2 条用于验证和测试。请重新独立录制同一手势并采纳样本。")
        for key in forced:
            result["train"].extend(groups[key])
        if len(eligible) >= 3:
            held = max(1, len(eligible) // 5)
            assignments = {"test": eligible[:held], "validation": eligible[held:held * 2],
                           "train": eligible[held * 2:]}
        elif forced:
            assignments = {"test": eligible[:1], "validation": eligible[1:2], "train": []}
        else:
            raise ValueError(f"手势 {label} 只有 {len(eligible)} 个独立动作，需要至少 3 个。"
                             "请重新独立录制同一手势并采纳样本。")
        for partition, keys in assignments.items():
            for key in keys:
                result[partition].extend(groups[key])
        if not any(samples[i]["label"] == label for i in result["train"]):
            raise ValueError(f"手势 {label} 没有可用于训练的样本")
    for indices in result.values():
        rng.shuffle(indices)
    return result


def build_recipe(directory, target=5, max_seconds=3, recollect=None, default_dir=None, seed=42):
    """Zero personal rows use defaults; partial personal classes always block."""
    if type(target) is not int or target < 1:
        raise ValueError("采集目标必须为正整数")
    max_seconds = validate_seconds(max_seconds)
    directory = Path(directory).expanduser().resolve()
    original = Path(default_dir or DEFAULT_ORIGINAL_DIR).expanduser().resolve()
    personal = _personal(directory)
    counts = personal["counts"]
    recollect_required = set(personal.get("recollect_required", [])) | set(recollect or [])
    if any(type(value) is not int or value not in range(13) for value in recollect_required):
        raise ValueError("重采手势编号无效")
    blocked = [i for i in range(13) if (0 < counts[str(i)] < max(3, target)) or
               (counts[str(i)] == 0 and i in recollect_required)]
    if blocked:
        raise ValueError("已开始或标记重采的手势必须采足目标，不能退回默认数据：" +
                         "、".join(f"{i}（{counts[str(i)]}/{max(3, target)}）" for i in blocked))
    source_files = {f"{label}.csv": file_hash(original / f"{label}.csv")
                    for label in range(13) if not counts[str(label)]}
    cache_key = digest({"directory": str(directory), "original": str(original), "target": target,
                        "seconds": max_seconds, "seed": seed, "profile": PROFILE_HASH,
                        "counts": counts, "raw": personal.get("raw_snapshot", {}),
                        "csv": personal.get("dataset_sha256", {}), "recollect": sorted(recollect_required),
                        "defaults": source_files})
    with _CACHE_LOCK:
        cached = _RECIPE_CACHE.get(cache_key)
        if cached is not None:
            _RECIPE_CACHE.move_to_end(cache_key)
            return json.loads(cached)
    samples, classes = [], {}
    for label in range(13):
        count = counts[str(label)]
        if count:
            selected = [s for s in personal["samples"] if s["gesture"] == label]
            if len(selected) != count:
                raise ValueError(f"手势 {label} 的个人数据数量与清单不符")
            for sample in selected:
                try:
                    checked_features = _personal_policy(sample["raw_path"], sample["raw_sha256"], max_seconds)
                except ValueError as error:
                    raise ValueError(f"个人手势 {label} 不适合当前时长：{error}") from error
                if checked_features != sample["features"]:
                    raise ValueError("运行时长变化不应改变数值预处理；请检查数据版本")
                identity = sample.get("sample_id", sample["id"])
                samples.append({"label": label, "features": sample["features"], "source": "personal",
                                "source_id": identity, "group_id": "personal:" + sample.get("group_id", identity),
                                "training_only": bool(sample.get("training_only", False)),
                                "raw_sha256": sample["raw_sha256"]})
            classes[str(label)] = {"source": "personal", "count": count,
                                   "training_only": sum(s["training_only"] for s in samples if s["label"] == label)}
        else:
            path = original / f"{label}.csv"
            sha = source_files[path.name]
            selected = _default_file(str(path), sha, max_seconds, PROFILE_HASH)
            # Cached transformed data are never returned by reference to callers.
            samples.extend(json.loads(json.dumps(selected)))
            classes[str(label)] = {"source": "default", "count": len(selected), "training_only": 0}
    splits = _splits(samples, seed)
    recipe = {
        "recipe_version": RECIPE_VERSION, "data_dir": str(directory), "target_count": target,
        "runtime_policy": policy(max_seconds), "seed": seed, "classes": 13,
        "preprocess_id": PROFILE_ID, "preprocess_hash": PROFILE_HASH, "preprocess_profile": PROFILE,
        "class_sources": classes, "samples": samples, "partitions": splits,
        "sources": {
            "personal": {"path": str(directory), "dataset_version": 3,
                         "raw_snapshot": personal.get("raw_snapshot", {}),
                         "dataset_sha256": personal.get("dataset_sha256", {}),
                         "recollect_required": sorted(recollect_required)},
            "default": {"path": str(original), "format": "legacy100-v1",
                        "files": source_files, "timing_assumed": True, "assumed_sample_hz": 100,
                        "adapter": "legacy100-first-point-ema6-v3", "real_raw_available": False},
        },
    }
    recipe["recipe_hash"] = recipe_digest(recipe)
    with _CACHE_LOCK:
        _RECIPE_CACHE[cache_key] = json.dumps(recipe, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        _RECIPE_CACHE.move_to_end(cache_key)
        while len(_RECIPE_CACHE) > 4:
            _RECIPE_CACHE.popitem(last=False)
    return recipe


def validate_recipe(recipe):
    if not isinstance(recipe, dict) or recipe.get("recipe_version") != RECIPE_VERSION:
        raise ValueError("训练配方版本无效")
    if recipe_digest(recipe) != recipe.get("recipe_hash"):
        raise ValueError("训练配方摘要不匹配")
    if recipe.get("preprocess_id") != PROFILE_ID or recipe.get("preprocess_hash") != PROFILE_HASH or recipe.get("preprocess_profile") != PROFILE:
        raise ValueError("训练配方预处理版本不匹配")
    samples = recipe["samples"]
    if recipe.get("classes") != 13 or {s["label"] for s in samples} != set(range(13)):
        raise ValueError("训练配方必须覆盖原 13 类")
    flattened = [index for indices in recipe["partitions"].values() for index in indices]
    if sorted(flattened) != list(range(len(samples))):
        raise ValueError("训练配方拆分存在缺失或重复")
    group_split = {}
    for name, indices in recipe["partitions"].items():
        if name not in ("train", "validation", "test"):
            raise ValueError("训练分区无效")
        for index in indices:
            sample = samples[index]
            if sample["training_only"] and name != "train":
                raise ValueError("纠错样本不能进入验证或测试集")
            group = sample["group_id"]
            if group in group_split and group_split[group] != name:
                raise ValueError("同一动作泄漏到不同分区")
            group_split[group] = name
    for sample in samples:
        values = sample["features"]
        if len(values) != 100 or any(len(row) != 2 or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in row) for row in values):
            raise ValueError("配方样本必须为 100×2 有限数值")
    return recipe


def assert_recipe_current(recipe, directory=None, target=None, max_seconds=None):
    validate_recipe(recipe)
    directory = Path(directory or recipe["data_dir"]).expanduser().resolve()
    if directory != Path(recipe["data_dir"]).resolve():
        raise ValueError("训练配方不属于当前目录")
    fresh = build_recipe(directory, recipe["target_count"] if target is None else target,
                         recipe["runtime_policy"]["max_seconds"] if max_seconds is None else max_seconds,
                         default_dir=recipe["sources"]["default"]["path"], seed=recipe["seed"])
    if fresh["recipe_hash"] != recipe["recipe_hash"]:
        raise ValueError("个人样本、默认来源、采集目标或运行时长已变化，请重新训练")
    return fresh


def recipe_summary(recipe):
    return {key: recipe[key] for key in ("recipe_version", "recipe_hash", "data_dir", "target_count",
            "runtime_policy", "seed", "classes", "preprocess_id", "preprocess_hash", "preprocess_profile",
            "class_sources", "sources")}


def validate_source_snapshot(summary, directory, target=None, max_seconds=None):
    """Check current source bytes without materializing transformed features."""
    directory = Path(directory).expanduser().resolve()
    if directory != Path(summary["data_dir"]).resolve():
        raise ValueError("模型来源不属于当前目录")
    personal = _personal(directory)
    recorded = summary["sources"]["personal"]
    if (personal.get("raw_snapshot", {}) != recorded["raw_snapshot"] or
            personal.get("dataset_sha256", {}) != recorded["dataset_sha256"] or
            sorted(personal.get("recollect_required", [])) != recorded.get("recollect_required", [])):
        raise ValueError("本轮个人样本或重采选择已变化，请重新训练")
    defaults = summary["sources"]["default"]
    original = DEFAULT_ORIGINAL_DIR if BUNDLE else Path(defaults["path"])
    for filename, expected in defaults["files"].items():
        if file_hash(original / filename) != expected:
            raise ValueError("实际采用的默认数据已变化，请重新训练")
    if target is not None or max_seconds is not None:
        source_overview(directory, summary["target_count"] if target is None else target,
                        summary["runtime_policy"]["max_seconds"] if max_seconds is None else max_seconds,
                        original)
    return personal
