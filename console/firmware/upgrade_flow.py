"""Content-addressed inventory and resumable, single-write OTA jobs."""

from pathlib import Path
import json
import os
import re
import time

from console.firmware import deployment as dep
from console.models.model_package import validate_model_package, validate_recipe_current
from console.storage.paths import DATA_ROOT, FIRMWARE_DIR, PROJECT_ROOT
from console.storage.io import atomic_json
from console.training.workflow import current_model_v3, make_run_dir
from console.bindings.pov_library import (MONO_HASH, builtin_library, load_library, mono_library, private_releases, validate_library)
from console.device.identity import inspect_device, state_boot, verify_boot
from console.device.center_device import managed_read
from console.bindings.effects import validate_bindings

Error = dep.DeploymentError
ACTIONS = {
    "network": "更新系统 · 保留模型与图案",
    "model": "安装本轮个人模型",
    "seconds": "调整时长 · 保留模型",
    "pov": "安装本地光绘 · 保留模型",
    "combo": "本轮模型 + 本地光绘",
    "history": "指定历史模型回退",
    "builtin": "使用原厂识别模型",
    "file": "安装已有固件 / 回退",
}


def preservation_pov_library(capabilities, search_roots):
    builtin = builtin_library()
    expected = (capabilities or {}).get('pov_library_sha256')
    if not expected:
        if (capabilities or {}).get('device_control_version', 0) >= 4:
            raise Error('第四版设备缺少光绘库身份，已停止更新')
        return builtin  # First V4 migration installs the explicitly documented five presets.
    if expected == builtin['pov_library_sha256']:
        return builtin
    if expected == MONO_HASH:
        return mono_library()
    for library in private_releases().values():
        if expected == library['pov_library_sha256']:
            return library
    candidates = set()
    for root in search_roots:
        root = Path(root)
        if root.is_dir():
            for directory, children, files in os.walk(root):
                children[:] = [n for n in children if n not in ('.pio', '.venv', '.git', 'source', '__pycache__')]
                if '.gesture-trainer' in Path(directory).parts:
                    for name in ('pov-library.json', f'pov-library-mono-{expected}.json'):
                        if name in files:
                            candidates.add(Path(directory)/name)
    for path in sorted(candidates):
        try:
            library = load_library(path)
            if library['pov_library_sha256'] == expected:
                return library
        except (OSError, ValueError, TypeError, KeyError):
            continue
    raise Error('未找到设备已安装光绘库的完整本地备份；为避免丢失图案，已停止更新')


def referenced_assets(bindings):
    rows = bindings.get('bindings', []) if isinstance(bindings, dict) else bindings
    if not isinstance(rows, list):
        raise Error('无法读取设备手势绑定，不能确认光绘是否仍被引用')
    result = set()
    for row in rows:
        light = row.get('light', {})
        if light.get('type') == 'pov':
            params = light.get('params', {})
            ident = params.get('asset_id', params.get('pattern_id', params.get('pattern')))
            if not isinstance(ident, str):
                raise Error('设备光绘绑定缺少稳定标识')
            result.add(ident)
    return result


def verify_pov_build(build, library):
    value = validate_library(library)
    if build.get('pov_library_sha256') != value['pov_library_sha256']:
        raise Error('构建固件的光绘库与所选内容不一致，已停止')


def read(path):
    return json.loads(Path(path).read_text(encoding="utf8"))


def model_record(path):
    m = validate_model_package(path)
    sources = m.get("training_recipe", {}).get("class_sources", {})
    own = [k for k, v in sources.items() if v["source"] == "personal"]
    try:
        validate_recipe_current(path, m["data_dir"])
        fresh = "来源一致"
    except (ValueError, KeyError, OSError, RuntimeError):
        fresh = "历史 · 数据有变化"
    ev = m.get("evaluation", {}).get("int8", {})
    return dict(
        kind="模型",
        path=str(path),
        title=path.parent.name,
        bundle=m["model_bundle_sha256"],
        seconds=m.get("runtime_policy", m.get("training_recipe", {}).get("runtime_policy", {})).get("max_seconds", 3),
        profile=m["preprocess_id"],
        note=f"{fresh} · 个人 {len(own)} 类 · 测试 {ev.get('correct_trigger', '—')}/{ev.get('tested', '—')}",
        source=own,
        counts=m.get("counts", {label: entry["count"] for label, entry in sources.items()}),
    )


def image_metadata(path, digest=None):
    path = Path(path)
    dep._validate_firmware(path)
    digest = digest or dep._sha256(path)
    for f in (path.with_suffix(".json"), path.parent / "firmware.json"):
        if not f.is_file():
            continue
        m = read(f)
        if m.get("firmware_sha256") == digest:
            if m.get("model_bundle_sha256") and m["model_bundle_sha256"].encode() not in path.read_bytes():
                raise Error("镜像内没有对应模型身份")
            return m
    return {"firmware_sha256": digest}


def inventory(directory, storage, *, include_history=True):
    # Optional durations of known historic images without a build manifest.
    # An exact image digest is required and build metadata takes precedence.
    try:
        hints = read(Path(storage) / "private-assets" / "firmware-seconds.json")
        if not isinstance(hints, dict):
            hints = {}
    except (OSError, ValueError):
        hints = {}
    files = set()
    history = DATA_ROOT if os.name == "nt" else PROJECT_ROOT / "my-gesture-data"
    storage = Path(storage)
    roots = {Path(directory), storage / "builds", storage / ".gesture-trainer/builds"}
    if include_history:
        roots.add(history)
    for start in roots:
        if not start.is_dir():
            continue
        for base, children, names in os.walk(start):
            children[:] = [
                n
                for n in children
                if n
                not in (
                    ".pio",
                    ".git",
                    "source",
                    ".venv",
                    "attempts",
                    "logs",
                    "trials",
                    "archives",
                    "__pycache__",
                )
            ]
            for n in names:
                if n == "training-result.json" or n.endswith(".bin"):
                    files.add(Path(base) / n)
    models = []
    for path in sorted(files, reverse=True):
        if path.name != "training-result.json":
            continue
        try:
            models.append(model_record(path))
        except (OSError, ValueError, TypeError, KeyError):
            continue
    known = {r["bundle"]: r for r in models}
    if (FIRMWARE_DIR / "src/Model/gesture_model.h").is_file():
        builtin = dep.source_model_identity(FIRMWARE_DIR)
        known[builtin["model_bundle_sha256"]] = dict(title="原厂识别", profile="legacy100-v1", seconds=1)
    images = []
    for path in sorted(files):
        if path.suffix != ".bin":
            continue
        try:
            meta = image_metadata(path)
            data = path.read_bytes()
            k = next((x for x in known if x.encode() in data), meta.get("model_bundle_sha256", ""))
            m = known.get(k, {})
            profile = meta.get("preprocess_id", m.get("profile", ""))
            secs = 1 if profile == "legacy100-v1" else meta.get("max_motion_ms", 0) / 1000 or "—"
            hint = hints.get(meta["firmware_sha256"])
            if b"5.2.1+runtime4.3-default3s" in data:
                secs = 3
            elif secs == "—" and type(hint) in (int, float) and 1 <= hint <= 5:
                secs = hint
            images.append(
                dict(
                    kind="固件",
                    title=path.parent.name if path.name != "firmware.bin" else path.parent.parent.name,
                    bundle=k,
                    seconds=secs,
                    profile=profile,
                    path=str(path),
                    sha=meta["firmware_sha256"],
                    note=f"{m.get('title', '型号待核对')} · {len(data):,} B",
                )
            )
        except (ValueError, KeyError, TypeError, OSError, Error):
            continue
    return models + images


def capture_device(client, ident, *, verification=False):
    caps = inspect_device(client, ident)
    state = client.state()
    if not verification and (
        state.get("session_id")
        or state.get("transitioning")
        or state["actual_mode"] in ("pov", "knob", "mouse", "view", "capture", "trial", "ota")
    ):
        raise Error("请先结束当前模式，确保设备空闲")
    bindings = validate_bindings(client.bindings())
    if bindings.get("config_error"):
        raise Error("请先恢复损坏的绑定")
    settings = client.settings()
    boot = state_boot(state)
    if boot is None:
        raise Error("未取得设备启动标识，请重新检查魔杖。")
    verify_boot(client, boot)
    if inspect_device(client, ident) != caps:
        raise Error("核对期间设备身份或模型发生变化")
    return dict(
        id=caps["device_id"],
        boot=boot,
        caps=caps,
        bindings=bindings,
        settings=settings,
    )


def build(target, action, directory, seconds, storage, library, model_path, cancel, emit):
    """Freeze selected inputs. Never request OTA, even on a successful compile."""
    directory = Path(directory)
    roots = [directory, DATA_ROOT, Path(storage)]
    caps = target["caps"] if target else None
    if not caps and action not in ("builtin", "combo", "history"):
        raise Error("此构建需要先连接设备，以保留杖上模型或光绘")
    if action in ("network", "pov"):
        seconds = caps["capture_max_motion_ms"] / 1000
    if action in ("model", "combo"):
        path, note = current_model_v3(directory)
        if not path:
            raise Error(note)
        if model_path and Path(model_path).resolve() != path:
            raise Error("训练轮次已变化")
        validate_recipe_current(path, directory)
    elif action == "history":
        if not model_path:
            raise Error("请在模型库选择历史模型")
        path = Path(model_path)
    elif action == "builtin":
        path = None
    else:
        path = dep.preservation_model(caps, roots, FIRMWARE_DIR)
    package = validate_model_package(path) if path else dep.source_model_identity(FIRMWARE_DIR)
    if path and package["preprocess_id"] != "smooth100-v3":
        raise Error("当前构建只支持完整第三版模型")
    if action == "seconds" and not path:
        raise Error("原厂识别固定约 1 秒，调整日常识别时长需新版模型")
    if action in ("pov", "combo"):
        assets = validate_library(library)
    else:
        assets = preservation_pov_library(caps, roots)
    if target and referenced_assets(target["bindings"]) - {a["id"] for a in assets["assets"]}:
        raise Error("准备安装的素材缺少已绑定图案，请先改绑")
    dest = make_run_dir(Path(storage), "builds") / "firmware"
    file = dep.prepare_firmware(
        FIRMWARE_DIR,
        path,
        dest,
        cancel,
        emit,
        max_seconds=seconds,
        preserve_model=action not in ("model", "combo"),
        pov_library=assets,
        build_jobs=4,
    )
    m = read(dest / "firmware.json")
    dep.verify_built_identity(m, package, seconds)
    verify_pov_build(m, assets)
    if m["firmware_sha256"] != dep._sha256(file):
        raise Error("构建结果被修改")
    return dict(
        file=str(file),
        digest=m["firmware_sha256"],
        target=target,
        action=action,
        expected=dict(
            bundle=m["model_bundle_sha256"],
            pov=m["pov_library_sha256"],
            seconds=seconds if path else 1,
            capture=seconds,
            management=1,
            elf=file.read_bytes()[176:208].hex(),
        ),
        model_path=str(path) if path else "",
        directory=str(directory),
        stage="prepared",
    )


def file_job(path, target, storage, known=None):
    path = Path(path).resolve()
    meta = image_metadata(path)
    raw = path.read_bytes()
    digest = dep._sha256(path)
    if known and digest != known.get("sha"):
        raise Error("已选固件发生变化，请重新扫描")
    if meta.get("firmware_sha256") != digest:
        raise Error("镜像已变化")
    expected = dict(
        bundle=meta.get("model_bundle_sha256") or (known or {}).get("bundle"),
        pov=meta.get("pov_library_sha256"),
        capture=meta.get("max_motion_ms", 0) / 1000 or None,
    )
    if b"5.2.1+runtime4.4" in raw:
        expected.update(management=1, elf=raw[176:208].hex())
    if meta.get("preprocess_id") == "legacy100-v1":
        expected["seconds"] = 1
    elif meta.get("max_motion_ms"):
        expected["seconds"] = meta["max_motion_ms"] / 1000
    elif known and isinstance(known["seconds"], (int, float)):
        expected["seconds"] = known["seconds"]
    if target:
        caps = target["caps"]
        if (
            not expected["pov"]
            and caps.get("pov_library_sha256")
            and caps["pov_library_sha256"].encode() in raw
        ):
            expected["pov"] = caps["pov_library_sha256"]
        if (
            not expected["bundle"]
            and caps.get("model_bundle_sha256")
            and caps["model_bundle_sha256"].encode() in raw
        ):
            expected["bundle"] = caps["model_bundle_sha256"]
        if expected["pov"] != caps.get("pov_library_sha256") and referenced_assets(target["bindings"]):
            backup = path.parent / "pov-library.json"
            if not backup.exists() or not expected["pov"]:
                raise Error("无法核对杖上引用的光绘，已阻止覆盖。请使用保留模型升级或带光绘清单的固件。")
            assets = load_library(backup)
            verify_pov_build(meta, assets)
            if referenced_assets(target["bindings"]) - {a["id"] for a in assets["assets"]}:
                raise Error("固件缺少已绑定图案")
    return dict(
        file=str(path), digest=digest, target=target, action="file", stage="prepared", expected=expected
    )


def preflight(job):
    path = Path(job["file"])
    dep._validate_firmware(path)
    if dep._sha256(path) != job["digest"]:
        raise Error("已准备的固件内容变化，请重新选择")
    if job["action"] in ("model", "combo"):
        path, note = current_model_v3(Path(job["directory"]))
        if str(path) != job["model_path"]:
            raise Error("训练来源发生变化，须重新准备固件。" + note)
        if (
            validate_recipe_current(path, job["directory"])["model_bundle_sha256"]
            != job["expected"]["bundle"]
        ):
            raise Error("模型包变化，已停止")
    if job["action"] != "file":
        info = read(Path(job["file"]).parent / "firmware.json")
        if (
            info["firmware_sha256"] != job["digest"]
            or info["model_bundle_sha256"] != job["expected"]["bundle"]
        ):
            raise Error("构建记录不一致")
        verify_pov_build(info, load_library(Path(job["file"]).parent / "pov-library.json"))


def install(job, client, host, path, cancel, emit, *, resume=False, write_guard=None):
    """Once the write boundary has been crossed, this job becomes verify-only."""
    target = job["target"]
    if not target or job["stage"] not in ("prepared", "waiting"):
        raise Error("只能回读核验，请勿重新写入")
    if resume and job["stage"] != "waiting":
        raise Error("没有可继续的热点等待任务")
    if path.is_file():
        prior = read(path)
        if prior["stage"] in ("uncertain", "received"):
            raise Error("上次写入结果尚待核对，不自动重刷")
    preflight(job)
    if not resume:
        if capture_device(client, target["id"]) != target:
            raise Error("设备状态、开关或绑定已变化，请重新准备并核对")
    job = dict(job, stage="waiting", timestamp=time.time())
    atomic_json(path, job, newline=os.linesep)

    def relay(kind, **kw):
        if kind == "phase" and "正在写入固件" in kw["message"]:
            job["stage"] = "uncertain"
            atomic_json(path, job, newline=os.linesep)
        elif kind == "progress" and kw["value"] == 100:
            job["stage"] = "received"
            atomic_json(path, job, newline=os.linesep)
        emit(kind, **kw)

    old = target["caps"]
    result = dep.upload_firmware(
        "192.168.4.1" if resume else host,
        Path(job["file"]),
        cancel,
        relay,
        preflight=lambda: preflight(job),
        expected_device_id=target["id"],
        expected_firmware_sha256=job["digest"],
        expected_model_bundle=old["model_bundle_sha256"],
        expected_pov_library=old["pov_library_sha256"],
        expected_bindings_revision=target["bindings"]["revision"],
        resume_ota_only=resume,
        **({"write_guard": write_guard} if write_guard is not None else {}),
    )
    return result


def firmware_identity(expected, telemetry):
    """4.4's SDK returns 16 hex characters. Never accept arbitrary prefixes."""
    actual = telemetry.get("elf_sha256")
    if not isinstance(expected, str) or not re.fullmatch("[0-9a-fA-F]{64}", expected):
        return None, "unknown", "本次安装记录缺少完整标识"
    if not isinstance(actual, str) or not re.fullmatch("[0-9a-fA-F]{16}|[0-9a-fA-F]{64}", actual):
        return None, "unknown", "设备标识缺失或格式异常，请重新回读"
    short = len(actual) == 16
    if short and telemetry.get("firmware") not in ("5.2.1+runtime4.4", "4.4"):
        return None, "unknown", "当前固件的短标识格式尚未确认"
    match = actual.lower() == expected[: len(actual)].lower()
    kind = "短标识" if short else "完整标识"
    result = "一致" if match else "不一致"
    return (
        match,
        "short" if short else "full",
        (f"设备提供的{kind}与本次安装记录{result} · {actual} · {len(actual)} / 64"),
    )


def verification_report(job, client):
    before = job["target"]
    now = capture_device(client, before["id"], verification=True)
    expected = job["expected"]
    caps = now["caps"]
    checks = {
        "启动周期已变化": now["boot"] != before["boot"],
        "13 行绑定及版本": now["bindings"] == before["bindings"],
        "识别及调试开关": now["settings"] == before["settings"],
    }
    for label, key, field in [
        ("模型包", "bundle", "model_bundle_sha256"),
        ("光绘库", "pov", "pov_library_sha256"),
        ("设备接口", "management", "management_version"),
        ("识别上限", "seconds", "inference_max_motion_ms"),
        ("采集上限", "capture", "capture_max_motion_ms"),
    ]:
        value = expected.get(key)
        if value is not None and value != "":
            checks[label] = caps.get(field) == (
                round(value * 1000) if key in ("seconds", "capture") else value
            )
    method, detail, telemetry = "legacy", "", {}
    if "elf" in expected or expected.get("management") == 1:
        if caps.get("management_version") == 1:
            telemetry = managed_read(client, before["id"], "telemetry", now["boot"])
        checks["已安装固件核对"], method, detail = firmware_identity(expected.get("elf"), telemetry)
    if not expected.get("bundle") or not expected.get("pov"):
        checks["手动镜像身份待核对"] = None
    return {
        "checks": checks,
        "method": method,
        "detail": detail,
        "checked_at": time.time(),
        "device_id": now["id"],
        "boot_id": now["boot"],
        "firmware": telemetry.get("firmware"),
        "firmware_build_id": telemetry.get("elf_sha256"),
        "model_bundle_sha256": caps.get("model_bundle_sha256"),
        "model": caps.get("model_kind"),
        "seconds": caps.get("inference_max_motion_ms"),
    }


def verify(job, client):
    return verification_report(job, client)["checks"]
