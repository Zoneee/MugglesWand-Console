"""Offline template rehearsal, with a separate optional Alpha matcher."""
from hashlib import sha256
from importlib import import_module
import math
import re

from console.capture.raw_preprocessing import validate_frames
from console.capture.smooth_preprocessing import validate_seconds
from console.firmware import upgrade_flow
from console.storage.gesture_dataset import load_attempts
from console.storage.io import json_document

FORMAT = "simulation-template-1"


def digest(payload):
    return sha256(json_document(payload, sort_keys=True)).hexdigest()


def prepare(directory, device_id, seconds):
    """Package only adopted recordings, one recent sample per gesture slot."""
    payload = dict(format=FORMAT, device_id=device_id, seconds=validate_seconds(seconds), templates=[])
    for slot in range(13):
        adopted = [record for record in load_attempts(directory, slot) if record["status"] == "saved"]
        if adopted:
            record = adopted[-1]
            payload["templates"].append(dict(slot=slot, id=record["id"],
                                             frames=record["frames"][record["used_start"]:record["used_end"] + 1]))
    package = dict(payload=payload, sha256=digest(payload))
    validate(package, device_id)
    return package


def validate(package, device_id):
    try:
        payload = package["payload"]
        if (payload["format"] != FORMAT or payload["device_id"] != device_id
                or package["sha256"] != digest(payload)):
            raise ValueError("格式、设备身份或摘要不匹配")
        seconds = validate_seconds(payload["seconds"])
        entries = payload["templates"]
        if not isinstance(entries, list) or not 1 <= len(entries) <= 13:
            raise ValueError("请先录制并采纳至少一条模拟样本")
        slots = set()
        for entry in entries:
            slot, identity, frames = entry["slot"], entry["id"], entry["frames"]
            if (type(slot) is not int or slot not in range(13) or slot in slots
                    or not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identity)
                    or not isinstance(frames, list) or not 2 <= len(frames) <= 501):
                raise ValueError("手势槽位、样本标识或帧数无效")
            validate_frames(frames)
            if frames[-1]["t_us"] - frames[0]["t_us"] > seconds * 1_000_000:
                raise ValueError(f"手势 {slot} 超过 {seconds:g} 秒上限")
            slots.add(slot)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as error:
        raise ValueError(f"模拟模板包无效 · {error}") from error
    return dict(sha256=package["sha256"], count=len(entries), seconds=seconds, slots=sorted(slots))


def prepare_sync(client, identity, directory, seconds):
    target = upgrade_flow.capture_device(client, identity)
    package = prepare(directory, identity, seconds)
    return target, package


def install_sync(access, client, target, package, lifetime):
    identity = target["id"]
    with lifetime.write():
        expected = validate(package, identity)
        if upgrade_flow.capture_device(client, identity) != target:
            raise ValueError("模拟模板目标已变化，请重新准备。")
        host = access.install_template(
            client.host, target["bindings"]["bindings"], expected_id=identity, expected_boot=target["boot"],
            expected_revision=target["bindings"]["revision"], package=package,
        )
        now = upgrade_flow.capture_device(access.client(host, lifetime=lifetime), identity, verification=True)
        if (now["boot"] == target["boot"] or now["caps"].get("simulation_template") != expected
                or now["bindings"] != target["bindings"]
                or now["caps"].get("inference_max_motion_ms") != round(expected["seconds"] * 1000)
                or now["caps"].get("capture_max_motion_ms") != round(expected["seconds"] * 1000)):
            raise ValueError("模拟模板回读不一致，请检查当前活动模板。")
    return host



def _reference_frames(count, peak, *, reverse=False):
    # Three-axis body rates from a deterministic synthetic sweep. Enrollment
    # and query use different lengths, amplitudes and stream identities.
    sign = -1 if reverse else 1
    return [dict(stream_id=f"synthetic-{count}-{sign}", seq=i, t_us=i * 10000,
                 flags=0, dropped=0, gx=0.0, gy=0.0,
                 gz=sign * peak * math.sin(math.pi * i / (count - 1)))
            for i in range(count)]


def match_example(slot, seconds):
    """Run the actual optional #25 implementation on independent samples."""
    module = "console.inference.alpha_trajectory"
    try:
        engine = import_module(module)
    except ModuleNotFoundError as error:
        if error.name != module:
            raise
        raise ValueError("实际模板匹配未接入本构建（#25）；没有识别结果。") from error
    options = dict(gyro_frame=engine.GYRO_FRAME, units="rad/s", complete=True,
                   max_seconds=validate_seconds(seconds))
    matcher = engine.TemplateMatcher([
        engine.Template(slot, "顺向样本", engine.project_window(_reference_frames(41, 1.2), **options)),
        engine.Template((slot + 1) % 13, "反向样本",
                        engine.project_window(_reference_frames(41, 1.2, reverse=True), **options)),
    ])
    return matcher.match_window(_reference_frames(57, 0.95), **options)
