"""V4 build policy: model and POV assets are independently identified and retained."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import threading

from console.firmware.deployment import (DeploymentError, LegacyFirmwareError, _get, _root_mode, get_capabilities, prepare_firmware,
                        preservation_model, source_model_identity, upload_firmware, verify_built_identity)
from console.models.model_package import validate_model_package, validate_recipe_current
from console.bindings.pov_library import (MONO_HASH, builtin_library, mono_library, color_library, private_releases,
                         load_library, validate_library)
from console.storage.paths import DATA_ROOT
from console.training.workflow import FIRMWARE_DIR, make_run_dir, current_model_v3
from console.capture.smooth_preprocessing import validate_seconds


def preservation_pov_library(capabilities, search_roots):
    builtin = builtin_library()
    expected = (capabilities or {}).get('pov_library_sha256')
    if not expected:
        if (capabilities or {}).get('device_control_version', 0) >= 4:
            raise DeploymentError('第四版设备缺少光绘库身份，已停止更新')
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
    raise DeploymentError('未找到设备已安装光绘库的完整本地备份；为避免丢失图案，已停止更新')


def referenced_assets(bindings):
    rows = bindings.get('bindings', []) if isinstance(bindings, dict) else bindings
    if not isinstance(rows, list):
        raise DeploymentError('无法读取设备手势绑定，不能确认光绘是否仍被引用')
    result = set()
    for row in rows:
        light = row.get('light', {})
        if light.get('type') == 'pov':
            params = light.get('params', {})
            ident = params.get('asset_id', params.get('pattern_id', params.get('pattern')))
            if not isinstance(ident, str):
                raise DeploymentError('设备光绘绑定缺少稳定标识')
            result.add(ident)
    return result


def verify_pov_build(build, library):
    value = validate_library(library)
    if build.get('pov_library_sha256') != value['pov_library_sha256']:
        raise DeploymentError('构建固件的光绘库与所选内容不一致，已停止')


def deploy_v4(host, data_dir, seconds, cancel, emit, *, action='model', result_path=None, pov_library=None,
              selected_id=None):
    if action not in ('model', 'support', 'pov', 'network', 'color'):
        raise ValueError('未知固件更新任务')
    install_model = action in ('model','color')
    directory = Path(data_dir).expanduser().resolve()
    seconds = validate_seconds(seconds)
    try:
        caps = get_capabilities(host)
    except LegacyFirmwareError:
        mode = _root_mode(host)
        if mode == 'ota':
            raise DeploymentError('设备已在 OTA 热点中，请重启返回正常控制台并重新检查。请勿使用旧版迁移。')
        if mode != 'normal':
            raise DeploymentError('尚未识别正常控制台，不能判断为旧固件。')
        caps = None
    if selected_id and (caps or {}).get('device_id') != selected_id:
        raise DeploymentError('当前地址不再对应所选魔杖，请重新查找设备。')
    if caps and caps.get('device_control_version', 0) >= 4 and not re.fullmatch(r'[0-9a-fA-F]{12}', str(caps.get('device_id', ''))):
        raise DeploymentError('第四版设备没有稳定身份，停止更新')
    if action in ('network','color'):
        if not caps or caps.get('device_control_version',0) < 4 or not caps.get('pov_library_sha256'):
            raise DeploymentError('无法核对当前设备、模型和光绘库，已停止 4.3 保留升级。旧固件请先使用旧版升级入口。')
        if type(caps.get('capture_max_motion_ms')) is not int:
            raise DeploymentError('无法确认设备当前手势秒数，未开始升级。')
    if action in ('network','pov') and caps is not None:
        # Neither change may apply an unrelated pending duration from the UI.
        seconds = validate_seconds(caps.get('capture_max_motion_ms', caps.get('max_motion_ms', 3000))/1000)
    roots = [directory, DATA_ROOT]
    installed_library = preservation_pov_library(caps, roots)
    library = validate_library(pov_library) if action == 'pov' and pov_library is not None else installed_library
    if action == 'color':
        # Replace the exact, authorized built-ins only. Preserve any installed
        # custom pixels, including ones absent from the current working library.
        library = color_library(installed_library)
    if action == 'pov' and pov_library is None:
        raise ValueError('请先选择本地光绘库')
    if not (caps or {}).get('pov_library_sha256'):
        emit('log', message='首次迁移：旧固件不报告光绘库，本次安装五款工程内置图案（含 Lumos、Nox）。')
    expected_model = (caps or {}).get('model_bundle_sha256')
    expected_pov = (caps or {}).get('pov_library_sha256')
    bindings_revision = None

    def read_references():
        nonlocal bindings_revision
        if not expected_pov:
            return
        status, body = _get(host, '/api/gesture-bindings')
        if status != 200:
            raise DeploymentError('无法读取手势绑定，已停止更新光绘')
        document = json.loads(body)
        if document.get('config_error'):
            raise DeploymentError('设备手势绑定记录损坏，先在设备上恢复配置后再更新固件')
        revision = document.get('revision')
        if type(revision) is not int or revision < 0:
            raise DeploymentError('设备未提供有效绑定版本，停止光绘更新')
        required = referenced_assets(document)
        missing = required - {a['id'] for a in library['assets']}
        if missing:
            raise DeploymentError('以下图案仍被手势引用，请先解除或改绑：'+'、'.join(sorted(missing)))
        if bindings_revision is not None and revision != bindings_revision:
            raise DeploymentError('设备绑定已改变，停止升级，请重新读取绑定。')
        bindings_revision = revision

    read_references()
    if install_model:
        if result_path is None:
            raise ValueError('尚未选择完整训练模型')
        path = Path(result_path).resolve()
        selected, reason = current_model_v3(directory)
        if selected != path:
            raise DeploymentError('当前训练轮次已变化或不可上传：'+reason)
        package = validate_model_package(path)
        validate_recipe_current(path, directory)
    else:
        path = None if caps is None else preservation_model(caps, roots, FIRMWARE_DIR)
        package = validate_model_package(path) if path else source_model_identity(FIRMWARE_DIR)
    if action == 'network' and (caps.get('model_preprocess') != package['preprocess_id']
            or caps.get('model_sha256') != package['model_sha256']
            or caps.get('inference_max_motion_ms') != (round(seconds*1000) if path else 1000)):
        raise DeploymentError('模型处理版本、权重或识别时长与备份不一致，已停止升级。')
    package_digest = hashlib.sha256(path.read_bytes()).hexdigest() if path else None

    def check_device():
        try:
            current = get_capabilities(host)
        except LegacyFirmwareError:
            if caps is None:
                return
            raise DeploymentError('设备能力发生变化，停止更新')
        if caps is None or (current.get('model_bundle_sha256'), current.get('pov_library_sha256'), current.get('device_id')) != (expected_model, expected_pov, caps.get('device_id')):
            raise DeploymentError('设备模型或光绘库身份发生变化，停止更新')
        if action == 'network' and any(current.get(k)!=caps.get(k) for k in
                ('model_sha256','model_preprocess','capture_max_motion_ms','inference_max_motion_ms')):
            raise DeploymentError('设备模型或手势时长已变化，已停止升级。')
        read_references()

    def check_package():
        if path:
            if install_model:
                selected, reason = current_model_v3(directory)
                if selected != path:
                    raise DeploymentError('构建期间训练轮次已变化，停止上传：'+reason)
            if hashlib.sha256(path.read_bytes()).hexdigest() != package_digest:
                raise DeploymentError('本地模型记录发生变化，停止写入')
            latest = validate_model_package(path)
            if latest['model_bundle_sha256'] != package['model_bundle_sha256']:
                raise DeploymentError('本地模型身份发生变化，停止写入')
            if install_model:
                validate_recipe_current(path, directory)
        elif source_model_identity(FIRMWARE_DIR)['model_bundle_sha256'] != package['model_bundle_sha256']:
            raise DeploymentError('工程内置模型发生变化，停止写入')

    check_device()
    run = make_run_dir(directory, {'model':'deployments', 'support':'capture-support', 'pov':'pov-deployments',
                                    'network':'network-deployments','color':'color-deployments'}[action])
    firmware = prepare_firmware(FIRMWARE_DIR, path, run/'firmware', cancel, emit,
                                max_seconds=seconds, preserve_model=not install_model, pov_library=library)
    build_file = firmware.parent/'firmware.json'
    built = json.loads(build_file.read_text())
    verify_built_identity(built, package, seconds)
    verify_pov_build(built, library)
    check_device()
    if caps is None and not install_model:
        decision, reply = threading.Event(), {}
        emit('confirm_builtin', decision=decision, reply=reply,
             message='旧固件无法报告模型身份，本次将安装工程内置模型、第四版控制与五款内置光绘。\n'
                     +'无法保证保留未知的旧自训练模型。\n已生成固件：'+str(firmware)+'\n确认安装这份固件？')
        while not decision.wait(.1):
            if cancel.is_set():
                raise DeploymentError('更新已取消，构建产物保留')
        if not reply.get('accepted'):
            raise DeploymentError('更新已取消，未上传')
        check_device()

    def preflight():
        check_package()
        now = json.loads(build_file.read_text())
        verify_built_identity(now, package, seconds)
        verify_pov_build(now, library)
        saved = load_library(firmware.parent/'pov-library.json')
        verify_pov_build(now, saved)
    preflight()
    result = upload_firmware(host, firmware, cancel, emit, preflight=preflight,
                             expected_firmware_sha256=built['firmware_sha256'],
                             expected_device_id=(caps or {}).get('device_id'),
                             expected_model_bundle=expected_model if (caps or {}).get('device_id') else None,
                             expected_pov_library=expected_pov if (caps or {}).get('device_id') else None,
                             expected_bindings_revision=bindings_revision if (caps or {}).get('device_id') else None)
    result.update(expected_runtime_version=1, expected_bundle=package['model_bundle_sha256'], expected_seconds=seconds,
                  expected_device_id=(caps or {}).get('device_id'), expected_network_version=1 if action in ('network','color') else None,
                  expected_inference_seconds=seconds if path else 1,
                  expected_pov_library=library['pov_library_sha256'], firmware_path=str(firmware))
    # The immutable deployment copy is already retained even if networking is uncertain.
    emit('log', message='本次固件与光绘备份：'+str(firmware.parent))
    return result
