"""Immutable V3 raw evidence, transactional samples and recoverable class retakes."""
from __future__ import annotations
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import base64
import copy
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import threading
import uuid

from console.storage.sample_csv import validate_rows
from console.capture.smooth_preprocessing import Filter, PROFILE, PROFILE_HASH, PROFILE_ID, preprocess, validate_seconds
from console.storage.io import atomic_write as _atomic, file_lock, json_document, sync_directory

BASE_REL = Path('.gesture-trainer/v3')
META_REL = BASE_REL / 'dataset.json'
PENDING_REL = BASE_REL / 'pending.json'
_CACHE = OrderedDict()
_CACHE_LOCK = threading.Lock()


class DatasetError(ValueError):
    pass


@dataclass(frozen=True)
class GestureStatus:
    count: int
    error: str | None = None
    recollect: bool = False


def _hash(content):
    return hashlib.sha256(content).hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat()


def _group(record):
    if record.get('source_trial'):
        return 'trial:' + str(record['source_trial'])
    return 'raw:' + _hash(json_document({'frames': record.get('frames', []), 'initial_state': record.get('initial_state')}, sort_keys=True))


def is_v3(directory):
    return (Path(directory).expanduser() / META_REL).is_file()


def _read(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _safe(directory, relative):
    relative = Path(relative)
    path = (directory / relative).resolve()
    if relative.is_absolute() or not path.is_relative_to(directory.resolve()):
        raise DatasetError('数据记录路径越过本轮目录')
    return path


@contextmanager
def _lock(directory, write=False):
    base = directory / BASE_REL
    if write:
        base.mkdir(parents=True, exist_ok=True)
    with file_lock(base / 'round.lock', exclusive=write):
        yield


def _metadata(directory):
    if (directory / PENDING_REL).exists():
        raise DatasetError('存在未完成的 V3 数据事务，请先恢复；不能训练或继续写入')
    try:
        metadata = json.loads((directory / META_REL).read_bytes())
        if not isinstance(metadata, dict) or metadata.get('dataset_version') != 3 or metadata.get('capture_protocol') != 2:
            raise ValueError('版本不符')
        if (metadata.get('preprocess_id'), metadata.get('preprocess_hash'), metadata.get('preprocess_profile')) != (PROFILE_ID, PROFILE_HASH, PROFILE):
            raise ValueError('预处理版本不符')
        if not isinstance(metadata.get('entries'), list) or not isinstance(metadata.get('csv_sha256'), dict):
            raise ValueError('记录清单无效')
        return metadata
    except (OSError, ValueError, TypeError) as error:
        raise DatasetError(f'无法读取 V3 数据集：{error}') from error


def ensure_dataset(directory):
    directory = Path(directory).expanduser().resolve()
    if not is_v3(directory) and (any(directory.glob('*.csv')) or (directory / '.gesture-trainer/v2/dataset.json').exists()):
        raise DatasetError('旧数据目录只读；请迁移到独立 V3 目录，不会覆盖原数据')
    with _lock(directory, True):
        if not is_v3(directory):
            if (directory / PENDING_REL).exists() or any(directory.glob('*.csv')):
                raise DatasetError('目录已有数据或未完成事务，不能初始化')
            _atomic(directory / META_REL, json_document({
                'dataset_version': 3, 'capture_protocol': 2,
                'preprocess_id': PROFILE_ID, 'preprocess_hash': PROFILE_HASH,
                'preprocess_profile': PROFILE, 'entries': [], 'csv_sha256': {},
                'recollect_required': [], 'archives': [], 'revision': uuid.uuid4().hex,
            }, sort_keys=True))
        return _validate(directory)


def _artifact(directory, entry):
    try:
        path = _safe(directory, entry['path'])
        if not path.is_relative_to((directory / BASE_REL / 'attempts').resolve()):
            raise ValueError('原始数据路径无效')
        content = path.read_bytes()
        if _hash(content) != entry['sha256']:
            raise ValueError('原始数据哈希已变化')
        attempt = json.loads(content)
        if any(attempt.get(k) != entry.get(k) for k in ('id', 'gesture', 'status')):
            raise ValueError('动作清单与原始记录不一致')
        return attempt
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise DatasetError(f'无法验证原始动作：{error}') from error


def _features(digest, attempt):
    key = (PROFILE_HASH, digest)
    with _CACHE_LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key]
    if 'initial_state' not in attempt:
        raise DatasetError('缺少连续滤波初始状态，不能虚构前文')
    result = preprocess(attempt['frames'], manual=attempt['mode'] == 'manual',
                        initial_state=attempt['initial_state'], max_seconds=attempt['max_seconds'])
    immutable = tuple(tuple(row) for row in result['features'])
    if attempt.get('features') != result['features'] or attempt.get('used_start') != result['used_start'] or attempt.get('used_end') != result['used_end']:
        raise DatasetError('保存特征或裁剪范围与原始动作重放不一致')
    with _CACHE_LOCK:
        _CACHE[key] = immutable
        _CACHE.move_to_end(key)
        while len(_CACHE) > 256:
            _CACHE.popitem(last=False)
    return immutable


def _validate(directory, require_complete=False):
    metadata = _metadata(directory)
    per_class = {i: [] for i in range(13)}
    ids, sample_ids, raw_snapshot, samples = set(), set(), {}, []
    for entry in metadata['entries']:
        if not isinstance(entry, dict) or type(entry.get('gesture')) is not int or entry['gesture'] not in per_class or entry.get('id') in ids:
            raise DatasetError('动作清单包含无效编号或重复 ID')
        ids.add(entry['id'])
        if entry.get('status') != 'saved':
            continue
        attempt = _artifact(directory, entry)
        sid = attempt.get('sample_id', attempt['id'])
        if sid in sample_ids:
            raise DatasetError('训练样本 ID 重复')
        sample_ids.add(sid)
        per_class[entry['gesture']].append((attempt, entry))
        raw_snapshot[entry['path']] = entry['sha256']
    actual = {p.name for p in directory.glob('*.csv')}
    if actual != set(metadata['csv_sha256']):
        raise DatasetError('CSV 文件集合与 V3 清单不一致')
    counts = {}
    for gesture, records in per_class.items():
        records.sort(key=lambda pair: pair[0].get('row', 0))
        counts[str(gesture)] = len(records)
        filename = f'{gesture}.csv'
        if not records:
            if filename in actual:
                raise DatasetError(f'{filename} 没有对应原始样本')
            continue
        content = (directory / filename).read_bytes()
        if _hash(content) != metadata['csv_sha256'].get(filename):
            raise DatasetError(f'{filename} 已被外部修改')
        validate_rows(content, gesture, filename)
        rows = list(csv.reader(io.StringIO(content.decode(), newline='')))
        if len(rows) != len(records):
            raise DatasetError(f'{filename} 样本数量与原始记录不一致')
        for index, (row, (attempt, entry)) in enumerate(zip(rows, records), 1):
            if attempt.get('row') != index:
                raise DatasetError(f'{filename} 行号不连续')
            features = _features(entry['sha256'], attempt)
            if list(map(float, row[1:])) != [v for pair in features for v in pair]:
                raise DatasetError(f'{filename} 第 {index} 行与原始重放不符')
            samples.append({'gesture': gesture, 'id': attempt['id'], 'sample_id': attempt.get('sample_id', attempt['id']),
                            'features': [list(pair) for pair in features], 'training_only': bool(attempt.get('training_only', False)),
                            'raw_sha256': entry['sha256'], 'group_id': _group(attempt),
                            'max_seconds': attempt['max_seconds'], 'duration_ms': attempt['duration_ms'],
                            'raw_path': str(_safe(directory, entry['path'])), 'mode': attempt['mode'],
                            'initial_state': copy.deepcopy(attempt['initial_state']),
                            'used_duration_ms': (attempt['frames'][attempt['used_end']]['t_us'] - attempt['frames'][attempt['used_start']]['t_us']) / 1000})
    recollect = metadata.get('recollect_required', [])
    if not isinstance(recollect, list) or any(type(i) is not int or i not in range(13) for i in recollect):
        raise DatasetError('重采标记无效')
    if require_complete and any(counts[str(i)] < 3 for i in range(13)):
        raise DatasetError('完整个人数据集需要每类至少 3 条；重采待补的类别不能回退到旧数据')
    return {**metadata, 'counts': counts, 'dataset_sha256': dict(metadata['csv_sha256']),
            'raw_snapshot': raw_snapshot, 'samples': samples, 'profile': metadata['preprocess_profile']}


def validate_dataset(directory, require_complete=False):
    directory = Path(directory).expanduser().resolve()
    if not is_v3(directory):
        raise DatasetError('不是 V3 目录，请先建立新轮次或派生迁移')
    try:
        with _lock(directory):
            return _validate(directory, require_complete)
    except (OSError, KeyError, TypeError) as error:
        raise DatasetError(f'数据集校验失败：{error}') from error


def scan_dataset_v3(directory):
    directory = Path(directory).expanduser().resolve()
    if not is_v3(directory):
        old = any(directory.glob('*.csv')) or (directory / '.gesture-trainer/v2/dataset.json').exists()
        error = '旧目录只读，请派生迁移到独立 V3 目录' if old else None
        return {i: GestureStatus(0, error) for i in range(13)}
    try:
        result = validate_dataset(directory)
        return {i: GestureStatus(result['counts'][str(i)], recollect=i in result['recollect_required']) for i in range(13)}
    except (OSError, ValueError) as error:
        return {i: GestureStatus(0, str(error)) for i in range(13)}


def _base_metadata(validated):
    return {k: copy.deepcopy(v) for k, v in validated.items()
            if k not in ('counts', 'dataset_sha256', 'raw_snapshot', 'samples', 'profile')}


def _pack(value):
    return base64.b64encode(value).decode('ascii') if value is not None else None


def _unpack(value):
    return base64.b64decode(value, validate=True) if value is not None else None


def _transaction(directory, changes, operation):
    """Journal exact before/after bytes. Readers block until commit or rollback."""
    journal = {'version': 1, 'operation': operation, 'files': {}}
    for relative, after in changes.items():
        path = _safe(directory, relative)
        journal['files'][relative.as_posix()] = {'before': _pack(_read(path)), 'after': _pack(after)}
    _atomic(directory / PENDING_REL, json_document(journal, sort_keys=True))
    for relative, values in journal['files'].items():
        path = _safe(directory, relative)
        if _read(path) != _unpack(values['before']):
            raise DatasetError('事务期间检测到外部修改；已保留恢复日志')
        after = _unpack(values['after'])
        if after is None:
            path.unlink(missing_ok=True)
        else:
            _atomic(path, after)
    for relative, values in journal['files'].items():
        if _read(_safe(directory, relative)) != _unpack(values['after']):
            raise DatasetError('事务提交后检测到外部修改，未确认提交')
    (directory / PENDING_REL).unlink()
    sync_directory(directory / BASE_REL)


def recover_dataset(directory):
    directory = Path(directory).expanduser().resolve()
    with _lock(directory, True):
        pending = directory / PENDING_REL
        if not pending.exists():
            return _validate(directory)
        journal = json.loads(pending.read_bytes())
        if journal.get('version') != 1 or not isinstance(journal.get('files'), dict):
            raise DatasetError('恢复日志无效，未改动数据')
        for relative, values in journal['files'].items():
            current = _read(_safe(directory, relative))
            if current not in (_unpack(values['before']), _unpack(values['after'])):
                raise DatasetError('检测到事务外的文件修改，不能自动覆盖恢复')
        for relative, values in reversed(list(journal['files'].items())):
            path, before = _safe(directory, relative), _unpack(values['before'])
            if before is None:
                path.unlink(missing_ok=True)
            else:
                _atomic(path, before)
        pending.unlink()
        sync_directory(pending.parent)
        return _validate(directory)


def load_attempts(directory, gesture, include_archived=False):
    directory = Path(directory).expanduser().resolve()
    if not is_v3(directory):
        return []
    with _lock(directory):
        metadata = _metadata(directory)
        results = [_artifact(directory, e) for e in metadata['entries'] if e['gesture'] == gesture]
        if include_archived:
            for archive in metadata.get('archives', []):
                if archive['gesture'] == gesture:
                    for record in _load_archive(directory, archive)['records']:
                        results.append({**record, 'archived': True, 'archive_id': archive['id']})
    return sorted(results, key=lambda record: (record['created_at'], record['id']))


def load_archived_attempts(directory, gesture):
    directory = Path(directory).expanduser().resolve()
    if not is_v3(directory):
        return []
    with _lock(directory):
        metadata = _metadata(directory)
        results = []
        for reference in metadata.get('archives', []):
            if reference['gesture'] == gesture:
                archive = _load_archive(directory, reference)
                results.extend({**record, 'archived': True, 'archive_id': archive['id'],
                                'archive_created_at': archive['created_at']} for record in archive['records'])
    return results


def save_attempt(directory, gesture, attempt, save_sample=False):
    directory = Path(directory).expanduser().resolve()
    if type(gesture) is not int or gesture not in range(13):
        raise DatasetError('手势编号必须是 0～12')
    if not is_v3(directory):
        ensure_dataset(directory)
    with _lock(directory, True):
        validated = _validate(directory)
        metadata = _base_metadata(validated)
        record = copy.deepcopy(attempt)
        record.pop('filtered', None)  # Public preprocessing alias; do not duplicate every frame on disk.
        record.setdefault('id', uuid.uuid4().hex)
        if not isinstance(record['id'], str) or not record['id'] or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_' for c in record['id']):
            raise DatasetError('动作 ID 无效')
        record.setdefault('sample_id', record['id'])
        if record.get('gesture', gesture) != gesture or record.get('mode') not in ('manual', 'auto'):
            raise DatasetError('动作编号或模式不一致')
        record['gesture'] = gesture
        record.setdefault('created_at', _now())
        record.setdefault('reason', '')
        record.setdefault('frames', [])
        record.setdefault('training_only', False)
        record.setdefault('group_id', record['sample_id'])
        record['max_seconds'] = validate_seconds(record.get('max_seconds', 3))
        record.setdefault('initial_state', None)
        record['group_id'] = _group(record)
        if save_sample and record['initial_state'] is None:
            raise DatasetError('完整样本必须记录实际滤波初始状态，不能猜测')
        frames = record['frames']
        record['duration_ms'] = (frames[-1]['t_us']-frames[0]['t_us'])/1000 if len(frames)>1 else 0
        existing = next((e for e in metadata['entries'] if e['id'] == record['id']), None)
        for entry in metadata['entries']:
            if entry['status'] == 'saved':
                old = _artifact(directory, entry)
                if old.get('sample_id', old['id']) == record['sample_id']:
                    if old['gesture'] != gesture or old['frames'] != frames:
                        raise DatasetError('同一样本已保存或标签冲突，不能重复追加')
                    return old
        if existing:
            old = _artifact(directory, existing)
            if any(old.get(k) != record.get(k) for k in ('frames', 'initial_state', 'mode', 'gesture')):
                raise DatasetError('待保存预览的不可变原始记录发生变化')
        changes = {}
        if save_sample:
            if record.get('status') in ('rejected', 'interrupted', 'cancelled') or record.get('invalid_reasons'):
                raise DatasetError('片段不完整，不能作为训练样本')
            result = preprocess(frames, manual=record['mode']=='manual', initial_state=record['initial_state'], max_seconds=record['max_seconds'])
            record.update(result)
            record.pop('filtered', None)
            record['status'], record['row'] = 'saved', validated['counts'][str(gesture)]+1
            output = io.StringIO(newline='')
            csv.writer(output, lineterminator='\n').writerow([gesture, *(v for row in record['features'] for v in row)])
            filename = f'{gesture}.csv'
            content = (_read(directory / filename) or b'') + output.getvalue().encode()
            changes[Path(filename)] = content
            metadata['csv_sha256'][filename] = _hash(content)
            metadata['recollect_required'] = [i for i in metadata['recollect_required'] if i != gesture]
        elif record.get('status') not in ('preview', 'rejected', 'interrupted', 'cancelled'):
            raise DatasetError('未保存动作状态无效')
        relative = BASE_REL / 'attempts' / str(gesture) / f"{record['id']}.json"
        content = json_document(record, sort_keys=True)
        entry = {'id': record['id'], 'gesture': gesture, 'status': record['status'], 'path': relative.as_posix(), 'sha256': _hash(content)}
        metadata['entries'] = [entry if e['id']==record['id'] else e for e in metadata['entries']]
        if not existing:
            metadata['entries'].append(entry)
        metadata['revision'] = uuid.uuid4().hex
        changes = {relative: content, **changes, META_REL: json_document(metadata, sort_keys=True)}
        _transaction(directory, changes, 'save_sample' if save_sample else 'retain_attempt')
        return record


def _make_archive(directory, metadata, gesture, operation='retake'):
    records = [_artifact(directory, e) for e in metadata['entries'] if e['gesture']==gesture]
    content = _read(directory / f'{gesture}.csv')
    archive = {'id': uuid.uuid4().hex, 'gesture': gesture, 'created_at': _now(),
               'profile': PROFILE, 'profile_hash': PROFILE_HASH, 'source_revision': metadata['revision'],
               'records': records, 'csv': _pack(content), 'csv_sha256': _hash(content) if content is not None else None,
               'recollect': gesture in metadata['recollect_required']}
    relative = BASE_REL / 'archives' / str(gesture) / f"{archive['id']}.json"
    encoded = json_document(archive, sort_keys=True)
    _atomic(directory / relative, encoded)
    if (directory / relative).read_bytes() != encoded:
        raise DatasetError('归档验证失败，活动数据未清空')
    reference = {'id': archive['id'], 'gesture': gesture, 'path': relative.as_posix(), 'sha256': _hash(encoded),
                 'created_at': archive['created_at'], 'operation': operation}
    return archive, reference


def _load_archive(directory, reference):
    content = _safe(directory, reference['path']).read_bytes()
    if _hash(content) != reference['sha256']:
        raise DatasetError('归档哈希不符，不能恢复')
    archive = json.loads(content)
    if archive.get('profile_hash') != PROFILE_HASH or archive.get('profile') != PROFILE:
        raise DatasetError('归档预处理配置不一致，不能混入当前轮次')
    return archive


def archive_gesture(directory, gesture):
    directory = Path(directory).expanduser().resolve()
    if type(gesture) is not int or gesture not in range(13):
        raise DatasetError('手势编号无效')
    with _lock(directory, True):
        metadata = _base_metadata(_validate(directory))
        if gesture in metadata['recollect_required'] and not any(e['gesture'] == gesture for e in metadata['entries']):
            previous = [a for a in metadata['archives'] if a['gesture'] == gesture and a.get('operation', 'retake') == 'retake']
            if previous:
                return _load_archive(directory, previous[-1])
        archive, reference = _make_archive(directory, metadata, gesture)
        metadata['archives'].append(reference)
        metadata['entries'] = [e for e in metadata['entries'] if e['gesture'] != gesture]
        metadata['csv_sha256'].pop(f'{gesture}.csv', None)
        metadata['recollect_required'] = sorted(set(metadata['recollect_required']) | {gesture})
        metadata['revision'] = uuid.uuid4().hex
        _transaction(directory, {Path(f'{gesture}.csv'): None, META_REL: json_document(metadata, sort_keys=True)}, 'archive_gesture')
        return archive


def restore_gesture(directory, gesture, archive_id=None):
    directory = Path(directory).expanduser().resolve()
    with _lock(directory, True):
        metadata = _base_metadata(_validate(directory))
        candidates = [a for a in metadata['archives'] if a['gesture']==gesture and
                      ((archive_id is None and a.get('operation', 'retake') == 'retake') or a['id']==archive_id)]
        if not candidates:
            raise DatasetError('没有可恢复的该类归档')
        archive = _load_archive(directory, candidates[-1])
        _, current = _make_archive(directory, metadata, gesture, operation='restore_backup')
        metadata['archives'].append(current)
        metadata['entries'] = [e for e in metadata['entries'] if e['gesture'] != gesture]
        changes = {}
        for record in archive['records']:
            relative = BASE_REL / 'attempts' / str(gesture) / f"{record['id']}.json"
            content = json_document(record, sort_keys=True)
            changes[relative] = content
            metadata['entries'].append({'id': record['id'], 'gesture': gesture, 'status': record['status'], 'path': relative.as_posix(), 'sha256': _hash(content)})
        csv_content = _unpack(archive['csv'])
        changes[Path(f'{gesture}.csv')] = csv_content
        if csv_content is None:
            metadata['csv_sha256'].pop(f'{gesture}.csv', None)
        else:
            if _hash(csv_content) != archive['csv_sha256']:
                raise DatasetError('归档 CSV 损坏')
            metadata['csv_sha256'][f'{gesture}.csv'] = _hash(csv_content)
        required = set(metadata['recollect_required'])
        required.add(gesture) if archive.get('recollect') else required.discard(gesture)
        metadata['recollect_required'] = sorted(required)
        metadata['revision'] = uuid.uuid4().hex
        changes[META_REL] = json_document(metadata, sort_keys=True)
        _transaction(directory, changes, 'restore_gesture')
        return archive


def migrate_v2(source, destination, max_seconds=3, *, cancel=None, emit=None):
    from console.storage.legacy_dataset import validate_dataset as validate_v2
    def checkpoint(message=None):
        if cancel is not None and cancel.is_set():
            raise DatasetError('迁移已停止，原始目录未改变，新目录未发布')
        if message and emit is not None:
            emit('phase', message=message)

    source, destination = Path(source).expanduser().resolve(), Path(destination).expanduser().resolve()
    checkpoint(f'正在核验原始 V2 数据：{source}\n迁移目标：{destination}')
    seconds = validate_seconds(max_seconds)
    if source == destination or source in destination.parents or destination.exists():
        raise DatasetError('迁移必须使用独立且尚不存在的新目录')
    original = validate_v2(source)
    records = [_artifact_v2(source, e) for e in original['entries'] if e['status']=='saved']
    if not records:
        raise DatasetError('源目录没有可派生的已保存动作')
    needed = {(a['frames'][0]['stream_id'], a['frames'][0]['seq']) for a in records}
    expected = {}
    for a in records:
        for f in a['frames']:
            key = (f['stream_id'], f['seq'])
            if key in expected and expected[key] != f:
                raise DatasetError('源记录在同一采样序号上冲突')
            expected[key] = f
    seeds, matched, filters, known_context = {}, set(), {}, {}
    keys = ('stream_id','seq','t_us','gx','gz','flags','dropped')
    log_folder = source / '.gesture-trainer/logs'
    log_hashes = {}
    for log in sorted(log_folder.glob('capture-v2-*.log')):
        checkpoint('正在回放完整流以恢复连续滤波初态：' + log.name)
        content = log.read_bytes()
        log_hashes[log] = _hash(content)
        for line_number, line in enumerate(content.splitlines()):
            if line_number % 256 == 0:
                checkpoint()
            packet = json.loads(line)
            if packet.get('type') != 'sample':
                continue
            raw = {key: packet[key] for key in keys}
            key = (raw['stream_id'], raw['seq'])
            known_context.setdefault(raw['stream_id'], raw['seq'] == 0 and raw['t_us'] == 0)
            filt = filters.setdefault(raw['stream_id'], Filter())
            seed = filt.state
            try:
                filt.feed(raw)
            except ValueError:
                known_context[raw['stream_id']] = True  # A quality break resets continuous EMA deterministically.
                continue
            if key in needed and known_context[raw['stream_id']]:
                seeds[key] = seed
            if key in expected:
                if raw != {name: expected[key][name] for name in keys}:
                    raise DatasetError('完整流日志与样本原始帧不匹配，不能猜测滤波初态')
                matched.add(key)
    if matched != set(expected) or not needed <= seeds.keys():
        raise DatasetError('缺少可精确匹配的完整流前文，不能迁移；请保留源目录重新采集')
    derived = []
    for old in records:
        checkpoint()
        first = old['frames'][0]
        seed = seeds[(first['stream_id'], first['seq'])]
        preprocess(old['frames'], manual=old['mode']=='manual', initial_state=seed, max_seconds=seconds)
        derived.append({'id': old['id'], 'sample_id': old.get('sample_id', old['id']), 'gesture': old['gesture'],
                        'mode': old['mode'], 'status': 'preview', 'frames': old['frames'], 'initial_state': seed,
                        'max_seconds': seconds, 'created_at': old['created_at'], 'source_v2': str(source),
                        'source_raw_id': old['id'], 'training_only': bool(old.get('training_only', False))})
    staging = destination.parent / f'.{destination.name}-migration-{uuid.uuid4().hex}'
    try:
        for index, record in enumerate(derived, 1):
            checkpoint(f'正在派生新样本 {index} / {len(derived)}')
            save_attempt(staging, record['gesture'], record, save_sample=True)
            if emit is not None:
                emit('progress', value=30 + 65 * index / len(derived))
        migrated = validate_dataset(staging)
        expected_samples = {(record['gesture'], record['id']) for record in derived}
        if {(sample['gesture'], sample['id']) for sample in migrated['samples']} != expected_samples:
            raise DatasetError('迁移后样本编号或标签不一致，新目录未发布')
        checkpoint('正在完成迁移前的一致性复核')
        current_source = validate_v2(source)
        if current_source['raw_snapshot'] != original['raw_snapshot'] or current_source['dataset_sha256'] != original['dataset_sha256']:
            raise DatasetError('迁移期间源数据发生变化，已停止发布新目录')
        if set(log_folder.glob('capture-v2-*.log')) != log_hashes.keys():
            raise DatasetError('迁移期间源日志集合发生变化，新目录未发布')
        for log, expected in log_hashes.items():
            checkpoint()
            if _hash(log.read_bytes()) != expected:
                raise DatasetError('迁移期间源日志内容发生变化，新目录未发布')
        if destination.exists():
            raise DatasetError('迁移目标在处理期间已被创建，停止覆盖')
        checkpoint()
        os.rename(staging, destination)
    except Exception:
        if staging.exists():
            shutil.rmtree(staging)
        raise
    return validate_dataset(destination)


def _artifact_v2(source, entry):
    content = (source / entry['path']).read_bytes()
    if _hash(content) != entry['sha256']:
        raise DatasetError('V2 原始记录哈希不一致')
    return json.loads(content)


def promote_trial(directory, trial, gesture, source='manual', max_seconds=3, confirmed_single=True):
    if not confirmed_single:
        raise DatasetError('请先确认该段只有一个目标手势及正确标签')
    if not isinstance(trial, dict) or not trial.get('id'):
        raise DatasetError('试练记录无效')
    if source == 'manual':
        chosen = trial.get('intent', {})
        if not chosen.get('complete') or trial.get('status') in ('cancelled','invalid'):
            raise DatasetError('意图窗口不完整，不能补采')
    else:
        chosen = next((a for a in trial.get('candidates', []) if a['id']==source), None)
        if chosen is None or chosen.get('status', 'complete') != 'complete':
            raise DatasetError('请选择一个完整自动片段')
    frames = chosen.get('frames', [])
    if chosen.get('invalid_reasons') or not frames:
        raise DatasetError('此片段存在质量问题，不能补采')
    source_key = f"{frames[0]['stream_id']}:{frames[0]['seq']}:{frames[-1]['seq']}:{_hash(json_document(frames, sort_keys=True))}"
    sid = _hash(source_key.encode())
    record = {'id': sid, 'sample_id': 'trial:' + sid, 'gesture': gesture,
              'mode': 'manual', 'status': 'preview', 'frames': frames,
              'initial_state': chosen.get('initial_state'), 'max_seconds': validate_seconds(max_seconds),
              'training_only': True, 'group_id': trial['id'], 'source_trial': trial['id'], 'source_kind': source,
              'confirmed_expected': gesture}
    return save_attempt(directory, gesture, record, save_sample=True)
