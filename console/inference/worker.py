"""CPU-only inference subprocess for an immutable model package."""
import hashlib
import json
from pathlib import Path
import sys

from console.models.model_package import validate_model_package


def _worker(path):
    def output(value):
        print(json.dumps(value, ensure_ascii=False, allow_nan=False), flush=True)
    try:
        manifest = validate_model_package(path)
        content = Path(manifest["_model_path"]).read_bytes()
        if hashlib.sha256(content).hexdigest() != manifest["model_sha256"]:
            raise ValueError("模型文件在加载期间已变化")
        import numpy as np
        import tensorflow as tf
        interpreter = tf.lite.Interpreter(model_content=content, num_threads=1)
        interpreter.allocate_tensors()
        inputs, outputs = interpreter.get_input_details(), interpreter.get_output_details()
        if len(inputs) != 1 or len(outputs) != 1:
            raise ValueError("模型输入输出数量不匹配")
        for name, detail in (("input", inputs[0]), ("output", outputs[0])):
            contract = manifest[name]
            if list(map(int, detail["shape"])) != contract["shape"] or detail["dtype"] != np.int8:
                raise ValueError("模型真实张量与清单不匹配")
            if tuple(detail["quantization"]) != (contract["scale"], contract["zero_point"]):
                raise ValueError("模型真实量化参数与清单不匹配")
        mean, std = np.asarray(manifest["mean"], dtype=np.float32), np.asarray(manifest["std"], dtype=np.float32)
        bundle = manifest["model_bundle_sha256"]
        output({"type": "ready", "bundle_hash": bundle})
        for line in sys.stdin:
            request = json.loads(line)
            features = np.asarray(request["features"], dtype=np.float32)
            if features.shape != (100, 2) or not np.isfinite(features).all():
                raise ValueError("模型输入格式无效")
            normalized = (features - mean) / std
            quantized = np.clip(np.rint(normalized / inputs[0]["quantization"][0] + inputs[0]["quantization"][1]), -128, 127).astype(np.int8)
            interpreter.set_tensor(inputs[0]["index"], quantized[None, ...])
            interpreter.invoke()
            scores = (interpreter.get_tensor(outputs[0]["index"])[0].astype(np.float32) - outputs[0]["quantization"][1]) * outputs[0]["quantization"][0]
            order = sorted(range(13), key=lambda index: (-float(scores[index]), index))
            predicted, confidence = order[0], float(scores[order[0]])
            result = {"predicted": predicted, "confidence": confidence,
                      "threshold": manifest["trigger_threshold"], "would_trigger": confidence >= manifest["trigger_threshold"],
                      "scores": [float(x) for x in scores],
                      "top2": [{"class": index, "score": float(scores[index])} for index in order[:2]],
                      "bundle_hash": bundle}
            result.update(prediction=predicted, score=confidence, accepted=result["would_trigger"])
            output({"type": "result", "id": request["id"], "bundle_hash": bundle, "result": result})
    except Exception as error:
        output({"type": "error", "error": str(error)})
        return 1
    return 0


def main():
    if len(sys.argv) != 3 or sys.argv[1] != "--worker":
        raise SystemExit("此入口由 GUI 的 InferenceClient 启动")
    return _worker(sys.argv[2])


if __name__ == "__main__":
    raise SystemExit(main())
