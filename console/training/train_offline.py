"""Train a V3 recipe with the Windows ZIP's CPU interpreter.

The source-checkout trainer remains the entry point for the original workflow.
This worker consumes the frozen Console recipe and publishes its existing model package format.
"""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import os
import tempfile

from console.models.model_package import compute_bundle_hash
from console.storage.io import atomic_write
from console.training.training_recipe import assert_recipe_current, recipe_summary, validate_recipe


def counts_for(labels, scores, sources, np):
    predictions = scores.argmax(axis=1)
    correct = predictions == labels
    triggered = scores.max(axis=1) >= 0.6

    def counts(selected):
        tested = int(selected.sum())
        matches = int((selected & correct).sum())
        return {"tested": tested, "argmax_correct": matches,
                "accuracy": matches / tested if tested else None,
                "correct_trigger": int((selected & correct & triggered).sum()),
                "wrong_trigger": int((selected & ~correct & triggered).sum()),
                "rejected": int((selected & ~triggered).sum())}

    report = counts(np.ones(len(labels), dtype=bool))
    report["per_class"] = {str(label): counts(labels == label) for label in range(13)}
    report["by_source"] = {kind: counts(sources == kind) for kind in ("personal", "default")}
    measured = [value["accuracy"] for value in report["per_class"].values() if value["tested"]]
    report["macro_accuracy"] = sum(measured) / len(measured)
    report["classes_tested"] = len(measured)
    return report


def training_statistics(features, labels, indices, np):
    """Use the main V3 trainer's float32 weights and float64 accumulation."""
    training = features[indices].astype(np.float64)
    selected = labels[indices]
    counts = np.bincount(selected, minlength=13)
    if len(counts) != 13 or (counts == 0).any():
        raise ValueError("训练分区缺少手势类别或包含无效类别")
    weights = (len(selected) / (13 * counts[selected])).astype(np.float32)
    mass = weights.astype(np.float64)[:, None, None]
    divisor = float(np.sum(mass)) * training.shape[1]
    center = np.sum(training * mass, axis=(0, 1)) / divisor
    variance = np.sum((training - center) ** 2 * mass, axis=(0, 1)) / divisor
    mean = center.astype(np.float32)
    std = (np.sqrt(variance) + 1e-6).astype(np.float32)
    if not np.isfinite(mean).all() or not np.isfinite(std).all() or not (std > 0).all():
        raise ValueError("无法从训练样本计算有效的归一化参数")
    return mean, std, weights


def fit_model(x_train, y_train, x_val, y_val, epochs, seed, np, tf, *, weights):
    layers = tf.keras.layers
    tf.keras.utils.set_random_seed(seed)
    model = tf.keras.Sequential([
        layers.Input(shape=(100, 2)),
        layers.Conv1D(8, 5, activation="relu"), layers.BatchNormalization(), layers.MaxPooling1D(2),
        layers.Conv1D(16, 3, activation="relu"), layers.BatchNormalization(), layers.MaxPooling1D(2),
        layers.Flatten(), layers.Dense(16, activation="relu"), layers.Dense(13, activation="softmax"),
    ])
    loss = tf.keras.losses.SparseCategoricalCrossentropy()
    model.compile(optimizer="adam", loss=loss)
    rng = np.random.default_rng(seed)
    best_loss, best_weights, stale = float("inf"), None, 0
    for epoch in range(epochs):
        batches = rng.permutation(len(y_train))
        for start in range(0, len(batches), 8):
            selected = batches[start:start + 8]
            model.train_on_batch(x_train[selected], y_train[selected], sample_weight=weights[selected])
        val_loss = float(loss(y_val, model(x_val, training=False)))
        if not np.isfinite(val_loss):
            raise ValueError("模型训练出现无效数值")
        print(f"Epoch {epoch + 1}/{epochs} · 验证损失 {val_loss:.4f}", flush=True)
        if val_loss < best_loss:
            best_loss, best_weights, stale = val_loss, model.get_weights(), 0
        else:
            stale += 1
            if stale == 8:
                break
    model.set_weights(best_weights)
    return model


def quantize(model, training, directory, np, tf):
    with tempfile.TemporaryDirectory(prefix="convert-", dir=directory) as folder:
        # The Windows parent provides an ASCII conversion directory.
        export = str(Path(folder) / "saved-model")
        model.export(export, verbose=False)
        converter = tf.lite.TFLiteConverter.from_saved_model(export)
        converter.optimizations = [tf.lite.Optimize.DEFAULT]
        selected = np.linspace(0, len(training) - 1, min(500, len(training)), dtype=int)
        converter.representative_dataset = lambda: ([training[index:index + 1]] for index in selected)
        converter.target_spec.supported_ops = [tf.lite.OpsSet.TFLITE_BUILTINS_INT8]
        converter.inference_input_type = tf.int8
        converter.inference_output_type = tf.int8
        return converter.convert()


def evaluate_int8(content, features, np, tf):
    model = tf.lite.Interpreter(model_content=content, num_threads=1)
    model.allocate_tensors()
    inputs, outputs = model.get_input_details(), model.get_output_details()
    if len(inputs) != 1 or len(outputs) != 1:
        raise ValueError("量化模型张量数量与固件不兼容")

    def contract(detail, shape):
        scale, zero = detail["quantization"]
        if tuple(detail["shape"]) != shape or detail["dtype"] != np.int8 or not scale > 0:
            raise ValueError("量化张量与固件不兼容")
        return {"shape": list(shape), "dtype": "int8", "scale": float(scale), "zero_point": int(zero)}

    input_spec = contract(inputs[0], (1, 100, 2))
    output_spec = contract(outputs[0], (1, 13))
    scores = []
    for feature in features:
        raw = np.clip(np.rint(feature / input_spec["scale"] + input_spec["zero_point"]), -128, 127)
        model.set_tensor(inputs[0]["index"], raw.astype(np.int8)[None, ...])
        model.invoke()
        out = model.get_tensor(outputs[0]["index"])[0].astype(np.float32)
        scores.append((out - output_spec["zero_point"]) * output_spec["scale"])
    return np.asarray(scores), input_spec, output_spec


def train(args):
    if not 1 <= args.epochs <= 60 or args.classes != 13:
        raise ValueError("训练要求 13 类手势及 1～60 个训练轮次")
    content = args.recipe.read_bytes()
    recipe_sha = sha256(content).hexdigest()
    recipe = validate_recipe(json.loads(content))
    if Path(recipe["data_dir"]).resolve() != args.data_dir.resolve() or recipe["seed"] != args.seed:
        raise ValueError("训练目录或随机种子与配方不一致")
    if args.snapshot_sha256 is not None:
        if recipe_sha != args.snapshot_sha256:
            raise ValueError("冻结训练配方已变化")
    else:
        assert_recipe_current(recipe, args.data_dir)

    print("[1/5] 加载 CPU 训练依赖和固定样本", flush=True)
    try:
        import numpy as np
        import tensorflow as tf
    except (ImportError, OSError) as error:
        raise RuntimeError(f"无法加载离线 CPU 训练依赖。请检查本机训练组件和微软 x64 Visual C++ 运行库。{error}") from error

    if os.name == "nt":
        from console.training.training_runtime import system_crt_modules
        print("System Visual C++ runtime: " + json.dumps(system_crt_modules()), flush=True)

    samples = recipe["samples"]
    features = np.asarray([sample["features"] for sample in samples], dtype=np.float32)
    labels = np.asarray([sample["label"] for sample in samples], dtype=np.int32)
    sources = np.asarray([recipe["class_sources"][str(label)]["source"] for label in labels])
    partitions = recipe["partitions"]
    train_indices, validation, test = (partitions[name] for name in ("train", "validation", "test"))
    if not train_indices or not validation or not test:
        raise ValueError("训练、验证和测试分区都必须有有效样本")
    mean, std, weights = training_statistics(features, labels, train_indices, np)
    features = (features - mean) / std
    if not np.isfinite(features).all():
        raise ValueError("标准化后的配方含非有限数值")

    print("[2/5] 在 CPU 上训练 13 类个人模型", flush=True)
    model = fit_model(features[train_indices], labels[train_indices], features[validation],
                      labels[validation], args.epochs, args.seed, np, tf, weights=weights)
    print("[3/5] 转换为固件所需的 INT8 TensorFlow Lite 模型", flush=True)
    compressed = quantize(model, features[train_indices], args.conversion_dir or args.output_dir, np, tf)
    print("[4/5] 使用留出的样本检查量化模型", flush=True)
    scores, inputs, outputs = evaluate_int8(compressed, features[test], np, tf)
    report = counts_for(labels[test], scores, sources[test], np)
    if args.snapshot_sha256 is None:
        assert_recipe_current(recipe, args.data_dir)
    if sha256(args.recipe.read_bytes()).hexdigest() != recipe_sha:
        raise ValueError("训练期间配方文件已变化，结果未发布")
    result = {
        "schema_version": 1, "status": "complete", "classes": 13, "dataset_version": 3,
        "data_dir": str(args.data_dir.resolve()), "recipe_file": args.recipe.name,
        "recipe_file_sha256": recipe_sha, "training_recipe": recipe_summary(recipe),
        "model_file": "gesture_model.tflite", "model_sha256": sha256(compressed).hexdigest(),
        "mean": mean.tolist(), "std": std.tolist(), "input": inputs, "output": outputs,
        "trigger_threshold": 0.6, "evaluation": {"int8": report},
    }
    for key in ("preprocess_id", "preprocess_hash", "preprocess_profile"):
        result[key] = recipe[key]
    result["model_bundle_sha256"] = compute_bundle_hash(result)
    print("[5/5] 保存模型和独立测试结果", flush=True)
    atomic_write(args.output_dir / result["model_file"], compressed)
    atomic_write(args.output_dir / "training-result.json",
                 (json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--recipe", type=Path, required=True)
    parser.add_argument("--classes", type=int, default=13)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--epochs", type=int, default=60)
    parser.add_argument("--snapshot-sha256")
    parser.add_argument("--conversion-dir", type=Path)
    train(parser.parse_args())


if __name__ == "__main__":
    main()
