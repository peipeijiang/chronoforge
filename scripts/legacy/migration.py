"""ChronoForge v4 jobs: read-only inventory and offline import. No provider client."""
import base64
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import sqlite3

from scripts.gate.media import file_hash, inspect_media, require


DB = '.tasks.sqlite'
LOCKS = 'jobs-v4.json'


def _unique(pairs):
    require(len(pairs) == len(dict(pairs)), 'Duplicate legacy JSON key')
    return dict(pairs)


def _load(path):
    return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique)


def _digest(obj):
    payload = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def _local(root, name):
    require(isinstance(name, str) and name and not Path(name).is_absolute(), 'Use project-local legacy assets')
    path = root / name
    require('..' not in Path(name).parts and path.resolve() == path and path.is_file(),
            f'Missing or redirected legacy asset: {name}')
    return path


def _image(path):
    # v4 uses MIME from the actual image, including for generated .img files.
    require(path.stat().st_size <= 30 * 1024**2, 'Legacy reference exceeds 30 MiB')
    inspect_media(path, 'image')
    data = path.read_bytes()
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        kind = 'png'
    elif data.startswith(b'\xff\xd8\xff'):
        kind = 'jpeg'
    elif data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        kind = 'webp'
    else:
        raise ValueError('Unsupported v4 reference image')
    return 'data:image/' + kind + ';base64,' + base64.b64encode(data).decode('ascii')


def _fingerprint(root, plan, job):
    """Reconstruct only the historical wire bytes required to identify local hits."""
    refs = job['refs']
    require(isinstance(refs, dict) and refs and isinstance(job['action'], str) and job['action'].strip(),
            'Missing legacy references or action')
    mapping = '；'.join(f'图{i}仅用于{role}' for i, role in enumerate(refs, 1))
    images = [_image(_local(root, name)) for name in refs.values()]
    if job['kind'] == 'image':
        return _digest({'model': 'tt-image-2.6', 'prompt': f"{mapping}。{job['action']}。单幅实拍感，无拼贴、字幕、水印。",
                        'params': {'images': images, 'aspect_ratio': plan['ratio'], 'resolution': '2K'}})
    start, end = job['range']
    words = job.get('speech') or '无口播'
    require(not job.get('speech') or plan['audio'], 'Unverified external voice track in legacy plan')
    prompt = (f"原片区间 {start}–{end} 秒，本段动作从0秒起。替换与身份来源：{mapping}。"
              f"保留：{job['keep']}。画面与表演：{job['action']}。声音：{words}。"
              '全程锁定指定主体、商品结构和颜色，禁止回退至原商品或原人物。'
              '多视图仅描述同一件商品，禁止分屏、复现参考图版式、额外字幕、水印和叠加标志。')
    require(len(prompt) <= 7000, 'Invalid v4 prompt length')
    content = [{'type': 'text', 'text': prompt}]
    content.extend({'type': 'image_url', 'image_url': {'url': uri}, 'role': 'reference_image'} for uri in images)
    return _digest({'model': 'MiniMax-H3', 'content': content, 'resolution': '768P',
                    'duration': max(4, math.ceil(round(end - start, 6))),
                    'ratio': plan['ratio'], 'generate_audio': plan['audio']})


def _validate(plan):
    require(type(plan.get('audio')) is bool and plan.get('ratio') in ('9:16', '16:9', '1:1')
            and isinstance(plan.get('jobs'), list) and plan['jobs'] and 'shots' not in plan, 'Invalid v4 plan')
    ids, cursor = set(), 0
    for job in plan['jobs']:
        name = job['id']
        require(re.fullmatch(r'[a-zA-Z0-9_-]+', name) and name.casefold() not in ids, 'Invalid or duplicate job ID')
        ids.add(name.casefold())
        if job['kind'] == 'image':
            continue
        a, b = job['range']
        require(job['kind'] == 'video' and all(type(v) in (float, int) and math.isfinite(v) for v in (a, b))
                and a == cursor and 0 < b-a <= 15 and (b-a <= 10 or job.get('reason')), f'Invalid v4 range: {name}')
        cursor = b
    require(type(plan['duration']) in (float, int) and cursor == plan['duration'] and cursor > 0,
            'Legacy timeline does not cover duration')


def _db_hash(path):
    for suffix in ('-wal', '-journal', '-shm'):
        sidecar = path.with_name(path.name + suffix)
        require(not sidecar.exists() and not sidecar.is_symlink(), 'Close legacy writer and supply a clean SQLite snapshot')
    require(not path.is_symlink() and path.is_file(), 'Expected a local .tasks.sqlite file')
    return file_hash(path)


def _rows(path, jobs):
    if not path.exists() and not path.is_symlink():
        return {}, None
    before = _db_hash(path)
    # immutable avoids writing journal/SHM files. Refuse active snapshots rather
    # than silently reading an older main DB while changes live in WAL.
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('PRAGMA trusted_schema=OFF')
            table = db.execute("SELECT type,sql FROM sqlite_master WHERE name='tasks'").fetchone()
            require(table and table[0] == 'table' and table[1].upper().startswith('CREATE TABLE '), 'Invalid tasks table')
            rows = {}
            for job in jobs:
                records = db.execute('SELECT fingerprint,task,checksum,accepted FROM tasks WHERE id=? LIMIT 2',
                                     (job['id'],)).fetchall()
                require(len(records) <= 1, 'Ambiguous legacy task identity')
                if records:
                    rows[job['id']] = records[0]
    except sqlite3.Error as exc:
        raise ValueError('Cannot safely read legacy tasks; reconcile offline') from exc
    require(before == _db_hash(path), 'Legacy tasks changed during inspection')
    return rows, before


def inspect(path):
    path = Path(path).resolve(strict=True)
    root, plan = path.parent, _load(path)
    _validate(plan)
    rows, db_hash = _rows(root / DB, plan['jobs'])
    report = dict(schema='chronoforge.jobs/4', file=str(path), duration=plan['duration'], ratio=plan['ratio'],
                  audio=plan['audio'], database_sha256=db_hash, jobs=[], blockers=[], errors=[], fingerprint=None)
    for job in plan['jobs']:
        name, kind = job['id'], job['kind']
        filename = name + ('.img' if kind == 'image' else '.mp4')
        row = rows.get(name)
        record = dict(id=name, kind=kind, file=filename, state='missing_record')
        report['jobs'].append(record)
        if row:
            fingerprint, task, checksum, accepted = row
            record.update(task=task if isinstance(task, str) else None, fingerprint=fingerprint, checksum=checksum)
            if not isinstance(task, str) or not re.fullmatch('[a-zA-Z0-9_-]+', task):
                record['state'] = 'uncertain'
            elif not checksum:
                record['state'] = 'known_uncollected'
            elif accepted != 1:
                record['state'] = 'unaccepted'
            else:
                try:
                    asset = _local(root, filename)
                    require(checksum == file_hash(asset), 'Legacy asset checksum changed')
                    require(fingerprint == _fingerprint(root, plan, job), 'Legacy request fingerprint changed')
                    inspect_media(asset, kind, job['range'][1] - job['range'][0] if kind == 'video' else 0)
                    record['state'] = 'verified'
                except (ValueError, OSError, KeyError, TypeError) as exc:
                    record.update(state='invalid', issue=str(exc))
        if record['state'] != 'verified':
            report['blockers'].append(f"{name}: {record['state']}; reconcile in original project, never resubmit")
    return report


def import_jobs(path, source, out):
    """Copy verified takes to a new offline-only project. Never edit a v4 project."""
    path, source = path.resolve(strict=True), source.resolve(strict=True)
    parent = out.parent.parent.resolve(strict=True)
    target = parent / out.parent.name
    require(out.suffix == '.json' and not target.exists() and not target.is_symlink()
            and target.resolve() == target and not target.is_relative_to(path.parent) and parent.is_dir(),
            'Choose a new project directory outside the legacy project; its parent must exist')
    out = target / out.name
    require(out.stem not in ('source', '.chronoforge'), 'Choose a distinct output stem')
    before = file_hash(path)
    plan, inventory = _load(path), inspect(path)
    require(not inventory['blockers'], '; '.join(inventory['blockers']))
    require(abs(inspect_media(source, 'video') - plan['duration']) <= .05, 'Source duration mismatch')
    source_hash = file_hash(source)
    target.mkdir(mode=0o700)
    cache = target / '.chronoforge'
    cache.mkdir(mode=0o700)
    clips = cache / 'v4'
    clips.mkdir(mode=0o700)
    # Make interrupted imports explicitly unusable. No files are replaced on retry.
    marker = cache / LOCKS
    marker.touch(exist_ok=False)
    source_copy = clips / 'original-source.media'
    shutil.copyfile(source, source_copy)
    require(file_hash(source_copy) == source_hash, 'Source changed during import')
    shots = []
    for job, record in zip(plan['jobs'], inventory['jobs']):
        asset = _local(path.parent, record['file'])
        copied = clips / record['file']
        shutil.copyfile(asset, copied)
        require(file_hash(copied) == record['checksum'], 'Legacy media changed during import')
        if job['kind'] == 'video':
            shot = dict(end=job['range'][1], prompt=job['action'], legacy_id=job['id'],
                        legacy_speech=job.get('speech', ''), keep=job['keep'])
            if job.get('reason'):
                shot['reason'] = job['reason']
            shots.append(shot)
    require(before == file_hash(path) and inventory == inspect(path), 'Legacy project changed during import')
    inventory.update(source_sha256=source_hash, original_plan_sha256=before, shots=shots)
    converted = dict(legacy_v4=_digest(inventory), source='.chronoforge/v4/original-source.media',
                     ratio=plan['ratio'], shots=shots,
                     speech={'mode': 'unknown' if any(s['legacy_speech'] for s in shots) else 'none'})
    # The operator must inspect the supplied original; v4 audio is not a music flag.
    marker.write_text(json.dumps(inventory, ensure_ascii=False, indent=2), encoding='utf-8')
    with out.open('x', encoding='utf-8') as f:
        json.dump(converted, f, ensure_ascii=False, indent=2)
    return dict(file=str(out), imported=len(shots), offline_only=True,
                next='Confirm source_has_music, source_has_subtitles and speech; run --recut')


def offline_only(path, raw):
    return ('jobs' in raw or 'legacy_v4' in raw or (path.parent / '.chronoforge' / LOCKS).exists()
            or (path.parent / DB).exists())


def imported_clips(path, raw):
    locked = _load(_local(path.parent, '.chronoforge/' + LOCKS))
    require(raw.get('legacy_v4') == _digest(locked) and raw.get('ratio') == locked['ratio']
            and raw.get('source') == '.chronoforge/v4/original-source.media', 'Invalid imported project locks')
    require(file_hash(_local(path.parent, raw['source'])) == locked['source_sha256'], 'Imported source changed')
    require(isinstance(raw.get('source_has_music'), bool) and isinstance(raw.get('source_has_subtitles'), bool),
            'Confirm source_has_music and source_has_subtitles before importing')
    require(not raw.get('music') and not raw.get('images'), 'Imported takes are offline only; use local music_file')
    shots = [{k: v for k, v in s.items() if k not in ('trim', 'actions', 'protected_regions')} for s in raw['shots']]
    require(shots == locked['shots'], 'Cannot change imported production inputs')
    if any(s['legacy_speech'] for s in shots):
        require(raw.get('speech', {}).get('mode') == 'dialogue', 'Bind original v4 speech to timed dialogue lines')
    files = []
    for record in locked['jobs']:
        media = _local(path.parent, '.chronoforge/v4/' + record['file'])
        require(record['state'] == 'verified' and file_hash(media) == record['checksum'], 'Legacy take changed')
        if record['kind'] == 'video':
            files.append(media)
    return files
