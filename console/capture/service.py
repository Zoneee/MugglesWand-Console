"""Set up an identity-pinned capture with optional, verified class retake."""
from console.capture.session import CaptureSession
from console.storage.gesture_dataset import archive_gesture


def prepare_capture(host, hostname, directory, gesture, target, mode, seconds, expected_id,
                    cancel, emit, *, read_capabilities, check_capture, recollect=False,
                    session_factory=CaptureSession):
    caps = read_capabilities(host)
    if expected_id and caps.get("device_id") != expected_id:
        raise ValueError("魔杖身份已改变，请重新检查后采集。")
    if recollect:
        checked = check_capture(host)
        if not checked.get("capture") or (expected_id and
                (checked.get("capabilities") or {}).get("device_id") != expected_id):
            raise ValueError("采集通道尚不可用，原数据未归档或清零。" + checked.get("details", ""))
    if cancel.is_set():
        raise ValueError("已停止采集，原数据保留。")
    if recollect:
        archive_gesture(directory, gesture)
        emit("saved", gesture=gesture, count=0, recollect=True)
    session = session_factory(hostname, directory, gesture, target, mode, emit,
                              port=caps["capture_port"], max_seconds=seconds)
    if caps.get("network_version"):
        session.expected_device_id = caps["device_id"]
    return session
