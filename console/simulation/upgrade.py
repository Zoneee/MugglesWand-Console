"""Local rehearsal of firmware selection, transfer, reboot and readback."""

import hashlib
from pathlib import Path
from threading import Event
import time

from console.capture.smooth_preprocessing import validate_seconds
from console.firmware import upgrade_flow as flow
from console.storage.io import atomic_json, json_document


def _attach(job, target, route, version):
    caps = target["caps"]
    expected = job["expected"]
    for key, fallback in (("bundle", caps["model_bundle_sha256"]), ("pov", caps["pov_library_sha256"]),
                          ("elf", job["digest"])):
        expected[key] = expected.get(key) or fallback
    seconds = validate_seconds(expected.get("seconds") or caps["inference_max_motion_ms"] / 1000)
    expected.update(management=1, seconds=seconds, capture=seconds)
    return dict(job, target=target, simulation_route=route, simulation_version=version)


def prepare_demo_upgrade(access, client, identity, storage, seconds):
    target, route = access.upgrade_target(client, identity)
    version = "5.0-alpha-demo-upgrade"
    image = dict(kind="muggleswand-simulation", version=version, seconds=validate_seconds(seconds))
    digest = hashlib.sha256(json_document(image)).hexdigest()
    path = storage / "demo-upgrades" / f"{digest}.json"
    atomic_json(path, image)
    job = dict(file=str(path), digest=digest, action="file", stage="prepared",
               expected=dict(seconds=image["seconds"]), simulation_image=True)
    return _attach(job, target, route, version)


def prepare_file_upgrade(access, client, identity, storage, path, known):
    target, route = access.upgrade_target(client, identity)
    job = flow.file_job(path, target, storage, known)
    return _attach(job, target, route, "5.0-alpha-local-image")


def verify_image(job):
    path = Path(job["file"])
    if not job.get("simulation_image"):
        flow.preflight(job)
        return
    if hashlib.sha256(path.read_bytes()).hexdigest() != job["digest"]:
        raise flow.Error("模拟升级清单已改变，请重新选择。")
    image = flow.read(path)
    if (image.get("kind") != "muggleswand-simulation" or image.get("seconds") != job["expected"]["seconds"]
            or image.get("version") != job["simulation_version"]):
        raise flow.Error("模拟升级清单内容不一致。")


def install(access, job, client, host, journal, cancel, emit, *, resume, lifetime):
    lifetime.check()
    if resume or job["stage"] != "prepared" or not job["target"]:
        raise flow.Error("请通过模拟设备回读核验当前升级任务。")
    if journal.is_file() and flow.read(journal)["stage"] != "verified":
        raise flow.Error("上次模拟升级尚待核对，请核验或归档后再安装。")
    expected_target = (job["target"], job["simulation_route"])
    if cancel.is_set():
        raise flow.Error("模拟安装在写入前已取消。")
    emit("phase", message=f"正在复查模拟镜像与目标 · {job['simulation_route']}")
    emit("progress", value=10)
    verify_image(job)
    if access.upgrade_target(client, job["target"]["id"]) != expected_target:
        raise flow.Error("模拟设备、网络、开关或绑定已变化，请重新核对。")
    if cancel.wait(0.12):
        raise flow.Error("模拟安装在写入前已取消。")
    with lifetime.write():
        verify_image(job)
        if access.upgrade_target(client, job["target"]["id"]) != expected_target:
            raise flow.Error("模拟升级目标已变化，请重新核对。")
        if cancel.is_set():
            raise flow.Error("模拟安装在写入前已取消。")
        record = dict(job, stage="uncertain", timestamp=time.time())
        atomic_json(journal, record)
        emit("critical", active=True)
        try:
            emit("phase", message=f"正在模拟上传固件 · {job['simulation_route']}")
            emit("progress", value=35)
            Event().wait(0.18)
            access.transfer_upgrade(host, *expected_target)
            emit("progress", value=70)
            emit("phase", message="模拟固件已写入，设备正在重启")
            Event().wait(0.22)
            updated = access.apply_upgrade(host, *expected_target, job["expected"], job["simulation_version"])
            if access.fault_active("receipt_lost"):
                raise flow.Error("模拟升级回执丢失 · 请重新查找原设备并回读，不要重复上传。")
            atomic_json(journal, dict(record, stage="received"))
            emit("progress", value=90)
        finally:
            emit("critical", active=False)
    return dict(reconnected=True, simulation_address=updated, simulation_id=job["target"]["id"])


def verify(job, client):
    result = flow.verification_report(job, client)
    result["checks"]["模拟固件版本"] = result["firmware"] == job["simulation_version"]
    return result
