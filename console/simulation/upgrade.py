"""Prepare and install a demonstration upgrade with the ordinary verification UI."""

import hashlib
from pathlib import Path
import time

from console.firmware import upgrade_flow as flow
from console.storage.io import atomic_json, json_document


def prepare_demo_upgrade(client, identity, storage):
    target = flow.capture_device(client, identity)
    caps = target["caps"]
    expected = dict(bundle=caps["model_bundle_sha256"], pov=caps["pov_library_sha256"],
                    seconds=caps["inference_max_motion_ms"] / 1000,
                    management=1, elf=hashlib.sha256(b"MugglesWand Console simulation").hexdigest())
    image = dict(kind="muggleswand-simulation", version="5.0-alpha-demo-upgrade", expected=expected)
    digest = hashlib.sha256(json_document(image)).hexdigest()
    path = storage / "demo-upgrades" / f"{digest}.json"
    atomic_json(path, image)
    return dict(file=str(path), digest=digest, target=target, action="file", stage="prepared",
                expected=expected, simulation_image=True)


def verify_image(job):
    path = Path(job["file"])
    if not job.get("simulation_image"):
        flow.preflight(job)
        return "5.0-alpha-local-image"
    if hashlib.sha256(path.read_bytes()).hexdigest() != job["digest"]:
        raise flow.Error("模拟升级清单已改变，请重新选择。")
    image = flow.read(path)
    if image.get("kind") != "muggleswand-simulation" or image.get("expected") != job["expected"]:
        raise flow.Error("模拟升级清单内容不一致。")
    return image["version"]


def install(access, job, client, host, journal, cancel, emit, *, resume, lifetime):
    target = job["target"]
    if resume or job["stage"] != "prepared" or not target:
        raise flow.Error("请通过模拟设备回读核验当前升级任务。")
    if journal.is_file() and flow.read(journal)["stage"] in ("uncertain", "received"):
        raise flow.Error("上次模拟升级尚待核对，请核验或归档后再安装。")
    version = verify_image(job)
    if flow.capture_device(client, target["id"]) != target:
        raise flow.Error("模拟设备、开关或绑定已变化，请重新核对。")
    if cancel.is_set():
        raise flow.Error("模拟安装在写入前已取消。")
    with lifetime.write():
        record = dict(job, stage="uncertain", timestamp=time.time())
        atomic_json(journal, record)
        emit("critical", active=True)
        try:
            emit("phase", message="正在写入模拟固件")
            emit("progress", value=35)
            updated = access.apply_upgrade(host, target, job["expected"], version)
            atomic_json(journal, dict(record, stage="received"))
            emit("progress", value=100)
        finally:
            emit("critical", active=False)
    return dict(reconnected=updated == host)
