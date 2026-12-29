"""Validate immutable executable model packages separately from dataset freshness."""
from __future__ import annotations

import hashlib
import functools
import json
import math
from pathlib import Path


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def compute_bundle_hash(manifest):
    execution = {
        "bundle_version": 1, "model_sha256": manifest["model_sha256"],
        "mean": [float(x) for x in manifest["mean"]], "std": [float(x) for x in manifest["std"]],
        "preprocess_id": manifest.get("preprocess_id", "legacy100-v1"),
        "preprocess_hash": manifest.get("preprocess_hash", "legacy100-v1"),
        "preprocess_profile": manifest.get("preprocess_profile", {}),
        "input": manifest["input"], "output": manifest["output"],
        "trigger_threshold": float(manifest.get("trigger_threshold", 0.6)),
    }
    return hashlib.sha256(_canonical(execution)).hexdigest()


def validate_model_package(result_path):
    """Check the model and executable metadata, without consulting current CSVs."""
    path = Path(result_path).expanduser().resolve()
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or manifest.get("schema_version") != 1 or manifest.get("status") != "complete":
            raise ValueError("模型结果未完整生成")
        if manifest.get("classes") != 13:
            raise ValueError("模型必须包含原有 13 类")
        for name in ("mean", "std"):
            values = manifest.get(name)
            if not isinstance(values, list) or len(values) != 2 or not all(_finite(x) for x in values):
                raise ValueError(f"{name} 必须有两个有限数值")
        if any(x <= 0 for x in manifest["std"]):
            raise ValueError("归一化标准差必须大于零")
        threshold = manifest.get("trigger_threshold", 0.6)
        if not _finite(threshold) or threshold != 0.6:
            raise ValueError("当前固件触发门槛固定为 0.6，模型配置不匹配")
        manifest["trigger_threshold"] = float(threshold)
        for name, shape in (("input", [1, 100, 2]), ("output", [1, 13])):
            spec = manifest.get(name)
            if not isinstance(spec, dict) or spec.get("shape") != shape or spec.get("dtype") != "int8":
                raise ValueError(f"模型 {name} 张量不匹配")
            if not _finite(spec.get("scale")) or spec["scale"] <= 0 or type(spec.get("zero_point")) is not int or not -128 <= spec["zero_point"] <= 127:
                raise ValueError(f"模型 {name} 量化参数无效")
        version = manifest.get("preprocess_id", "legacy100-v1")
        expected_dataset_version = {"legacy100-v1": None, "resample100-v2": 2, "smooth100-v3": 3}.get(version)
        if version != "legacy100-v1" and manifest.get("dataset_version") != expected_dataset_version:
            raise ValueError("数据集版本与模型输入处理版本不一致")
        if version == "legacy100-v1" and manifest.get("dataset_version") not in (None, 1):
            raise ValueError("数据集版本与旧模型输入处理版本不一致")
        if version == "smooth100-v3":
            from console.capture.smooth_preprocessing import PROFILE, PROFILE_HASH
        elif version == "resample100-v2":
            from console.capture.raw_preprocessing import PROFILE, PROFILE_HASH
        elif version == "legacy100-v1":
            PROFILE, PROFILE_HASH = {}, "legacy100-v1"
        else:
            raise ValueError("当前工具不认识这个模型的预处理版本")
        if version != "legacy100-v1" and (manifest.get("preprocess_hash") != PROFILE_HASH or manifest.get("preprocess_profile") != PROFILE):
            raise ValueError("模型预处理配置或摘要不匹配")
        manifest.setdefault("preprocess_id", version)
        manifest.setdefault("preprocess_hash", PROFILE_HASH)
        manifest.setdefault("preprocess_profile", PROFILE)
        name = manifest.get("model_file")
        if not isinstance(name, str) or not name or Path(name).name != name:
            raise ValueError("模型文件须位于结果目录内")
        model = (path.parent / name).resolve()
        if model.parent != path.parent or not model.is_file():
            raise ValueError("模型文件位置无效")
        content = model.read_bytes()
        if len(content) < 8 or content[4:8] != b"TFL3" or hashlib.sha256(content).hexdigest() != manifest.get("model_sha256"):
            raise ValueError("模型文件无效或已经变化")
        bundle = compute_bundle_hash(manifest)
        for key in ("model_bundle_sha256", "bundle_hash"):
            if manifest.get(key) is not None and manifest[key] != bundle:
                raise ValueError("模型、归一化、预处理或量化信息已变化")
        manifest["model_bundle_sha256"] = manifest["bundle_hash"] = bundle
        manifest["_result_path"], manifest["_model_path"] = str(path), str(model)
        return manifest
    except (OSError, KeyError, TypeError, AttributeError, ValueError) as error:
        raise ValueError(f"模型包不可用：{error}") from error


@functools.lru_cache(maxsize=16)
def _checked_recipe(path_text, expected_hash):
    from console.training.training_recipe import validate_recipe, recipe_summary
    content = Path(path_text).read_bytes()
    if hashlib.sha256(content).hexdigest() != expected_hash:
        raise ValueError("冻结训练配方已变化")
    return recipe_summary(validate_recipe(json.loads(content)))


def validate_recipe_current(result_path, directory, target=None, max_seconds=None):
    """Freshness is required for uploading a newly trained recipe, not diagnosis."""
    manifest = validate_model_package(result_path)
    if manifest.get("dataset_version") != 3:
        raise ValueError("这不是 V3 训练配方模型")
    from console.training.training_recipe import validate_source_snapshot
    selected = manifest.get("training_recipe")
    if not isinstance(selected, dict):
        raise ValueError("训练结果缺少来源配方")
    directory = Path(directory).expanduser().resolve()
    if directory != Path(selected["data_dir"]).resolve():
        raise ValueError("模型训练配方不属于当前目录")
    filename = manifest.get("recipe_file")
    if not isinstance(filename, str) or Path(filename).name != filename:
        raise ValueError("缺少冻结训练配方")
    recipe_path = Path(result_path).resolve().parent / filename
    actual_hash = hashlib.sha256(recipe_path.read_bytes()).hexdigest()
    if actual_hash != manifest.get("recipe_file_sha256"):
        raise ValueError("冻结训练配方已变化")
    if _checked_recipe(str(recipe_path), actual_hash) != selected:
        raise ValueError("模型来源说明与冻结训练配方不一致")
    validate_source_snapshot(selected, directory, target, max_seconds)
    return manifest
