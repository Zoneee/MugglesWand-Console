"""Select an immutable model package and prepare a read-only trial."""
from pathlib import Path

from console.inference.trial import TrialSession
from console.models.model_package import validate_model_package
from console.training.workflow import current_model_v3, diagnostic_model


def prepare_trial(host, hostname, directory, gesture, selected, seconds, expected_id, cancel, emit,
                  *, read_capabilities, session_factory=TrialSession):
    path = Path(selected).expanduser().resolve() if selected else diagnostic_model(directory)[0]
    if path is None:
        raise ValueError("请先训练模型，或选择完整历史模型进行诊断")
    manifest = validate_model_package(path)
    current, _ = current_model_v3(directory)
    package_note = "当前训练模型" if current == path else "历史／手选模型，仅用于诊断"
    caps = read_capabilities(host)
    if expected_id and caps.get("device_id") != expected_id:
        raise ValueError("魔杖身份已改变，请重新检查后试练。")
    if cancel.is_set():
        raise ValueError("已停止电脑模型试练。")
    model_seconds = 3 if manifest["preprocess_id"] == "resample100-v2" else seconds
    matches = (manifest["model_bundle_sha256"] == caps.get("model_bundle_sha256")
               and manifest["preprocess_id"] == caps.get("model_preprocess")
               and caps.get("inference_max_motion_ms") == round(model_seconds * 1000)
               and caps.get("trigger_threshold") == 0.6)
    context = "与设备模型及策略一致" if matches else "电脑模型试练 · 设备模型或策略未同步"
    emit("trial_context", message=f"{context} · {package_note} · {model_seconds:g} 秒 · 门槛 0.6")
    session = session_factory(hostname, directory, gesture, path, emit,
                              port=caps["capture_port"], max_seconds=seconds)
    session.expected_model_bundle = manifest["model_bundle_sha256"]
    if caps.get("network_version"):
        session.expected_device_id = caps["device_id"]
    return session
