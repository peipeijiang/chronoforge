"""ChronoForge local edit API. One published MP4, private locks and review evidence.

finish(plan_path, [(clip, source_seconds), ...], music, plan=..., speech=..., verify=...)
recut(plan_path, plan=..., speech=..., verify=...)  # no source, provider or credential
verify(staged_mp4, actual_overlays) can raise before any published file changes.
Paths in the manifest are relative to the plan. A copy of the source is never
needed to recut. No generated take is discovered by globbing a shared cache.
"""
import copy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.edit.captions import align, layout
from scripts.edit.compare import comparison
from scripts.edit.publish import publish, snapshot
from scripts.edit.media import level_db, probe, render
from scripts.edit.template import apply_template, make_template, nodes, number, span
from scripts.gate.media import digest, file_hash, inspect_media, require

__all__ = ['make_template', 'apply_template', 'manifest_path', 'report_path', 'validate',
           'locked', 'finish', 'recut', 'compare']

SCHEMA = 'chronoforge.edit/1'
POST_VERSION = 'ffmpeg-ass/1'


def _private(path, suffix):
    path = Path(path).resolve()
    folder = path.parent/'.chronoforge'
    require(not folder.is_symlink(), 'Refusing redirected edit cache')
    target = folder/(path.stem+suffix)
    require(not target.is_symlink(), f'Refusing redirected edit file: {target.name}')
    return target


def manifest_path(path):
    return _private(path, '.edit.json')


def report_path(path):
    return _private(path, '.compare.json')


def _pending(path):
    return _private(path, '.pending-edit.json')


def _read(path):
    """Read JSON as a trusted local record, failing closed on all shapes."""
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(f'Duplicate JSON key in edit record: {key}')
            result[key] = value
        return result
    try:
        data = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=pairs)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f'Invalid edit record: {path}') from exc
    if not isinstance(data, dict):
        raise ValueError(f'Invalid edit record root: {path}')
    return data


def _dump(path, data):
    with path.open('x', encoding='utf-8') as stream:
        os.chmod(path, 0o600)
        json.dump(data, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.write('\n')


def _identity(raw):
    # Fingerprint only immutable production inputs, not edited captions, ASR
    # post-checks, trim decisions or private prepared prompt extensions.
    post = {'overlays', 'protected_regions', 'music', 'music_file', 'music_volume'}
    immutable = {k: raw[k] for k in raw if k not in post}
    immutable['shots'] = [{k: v for k, v in shot.items() if k not in ('trim', 'actions', 'protected_regions')}
                          for shot in raw['shots']]
    # The generator numbers refs in insertion order. Other object keys may be
    # reordered by JSON editors without changing the requested production.
    for item in [immutable, *immutable['shots']]:
        if 'refs' in item:
            item['refs'] = list(item['refs'].items())
    return digest(json.dumps(immutable, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                             allow_nan=False).encode())


def _record(path, file):
    file = Path(file).resolve()
    require(file.is_file() and file.stat().st_size, f'Missing/empty locked file: {file}')
    require(file != path.with_suffix('.mp4'), 'Cannot use output as an input')
    return dict(file=os.path.relpath(file, path.parent), sha256=file_hash(file))


def _check(path, record):
    file = path.parent/record['file']
    require(_record(path, file)['sha256'] == record['sha256'], f'Locked file hash mismatch: {record["file"]}')
    return file.resolve()


def _manifest(path, pending=True):
    location = manifest_path(path)
    if pending and not location.is_file():
        location = _pending(path)
    require(location.is_file(), f'No local edit manifest for {path.name}; restore verified clip locks')
    data = _read(location)
    require(data.get('schema') == SCHEMA and data.get('segments'), 'Invalid local edit manifest')
    return data


def _load(path, manifest, raw):
    require(manifest['generation_sha256'] == _identity(raw), 'Production inputs changed; recut cannot generate new takes')
    clips = [(_check(path, seg), seg['seconds']) for seg in manifest['segments']]
    music = None
    if raw.get('music'):
        track = manifest.get('generated_music')
        require(track and track['prompt_sha256'] == digest(raw['music'].encode()), 'No locked music for this prompt')
        music = _check(path, track)
    elif raw.get('music_file'):
        music = (path.parent/raw['music_file']).resolve()
        old = manifest.get('local_music')
        if old and music == (path.parent/old['file']).resolve():
            _check(path, old)
    return clips, music, [seg['speech'] for seg in manifest['segments']]


def locked(plan_path):
    path = Path(plan_path).resolve()
    return _load(path, _manifest(path), _read(path))


def _timeline(plan):
    begin = clock = 0
    for i, shot in enumerate(plan['shots'], 1):
        end = span([begin, shot['end']], f'shot {i}')[1]
        seconds = round(end-begin, 6)
        a, b = span(shot.get('trim', [0, seconds]), f'trim {i}', 15)
        require(b-a >= 1/30, 'Trim shorter than a frame')
        actions = nodes(shot, seconds)
        for row in actions:
            row['source_time'] = round(begin+row['at'], 6)
            row['timeline_time'] = round(clock+row['at']-a, 6) if a <= row['at'] < b else None
        stop = round(clock+b-a, 6)
        yield dict(segment=i, source=[begin, end], seconds=seconds, trim=[a, b], timeline=[clock, stop], actions=actions)
        begin, clock = end, stop


def _regions(plan):
    return plan.get('protected_regions', []) + [r for shot in plan['shots'] for r in shot.get('protected_regions', [])]


def _settings(path, plan, segments):
    require(segments, 'Missing edit shots')
    for flag in ('source_has_subtitles', 'source_has_music'):
        require(flag not in plan or type(plan[flag]) is bool, f'{flag} must be boolean')
    require(0 < number(plan.get('music_volume', .23), 'music_volume') <= 1, 'Expected 0 < music_volume <= 1')
    prompt, track = plan.get('music'), plan.get('music_file')
    require(prompt is None or (isinstance(prompt, str) and prompt.strip()), 'Expected non-empty music prompt or null')
    if track is not None:
        require(isinstance(track, str) and track.strip() and not prompt, 'Choose one of music or music_file')
        inspect_media((path.parent/track).resolve(), 'music')
    if plan.get('source_has_music') is False:
        require(not (track or prompt), 'Source has no music; do not add a score')
    if plan.get('source_has_music') is True:
        require(track or 'music' in plan, 'Supply music, music_file, or explicitly disable with music=null')
    require(isinstance(plan.get('overlays', []), list), 'Expected overlays list')
    for item in plan.get('overlays', []):
        require(isinstance(item, dict), 'Expected overlay object')
        if plan.get('source_has_subtitles') is False:
            require(item.get('kind') == 'sticker' and not item.get('line_id'), 'Source has no subtitles')
        require('line_id' not in item or item.get('kind') != 'sticker', 'Stickers cannot bind speech')


def validate(plan_path, plan):
    """Preflight against nominal raster; finish repeats layout on actual pixels."""
    path = Path(plan_path).resolve()
    segments = list(_timeline(plan))
    _settings(path, plan, segments)
    lines = {line['id']: line for line in plan.get('speech', {}).get('lines', [])}
    rows = []
    for item in plan.get('overlays', []):
        cue = dict(item)
        if 'line_id' in cue:
            line = lines.get(cue['line_id'])
            require(line, 'Unknown overlay line_id')
            cue.setdefault('text', line.get('target'))
            cue['start'], cue['end'] = span([line['start'], line['end']], 'speech line', segments[-1]['source'][1])
        else:
            span([cue.get('start'), cue.get('end')], 'overlay', segments[-1]['timeline'][1])
        rows.append(cue)
    if rows or _regions(plan):
        x, y = map(int, plan.get('ratio', '9:16').split(':'))
        short = {'720P': 720, '1080P': 1080, '480P': 480}.get(str(plan.get('resolution')).upper(), 768)
        require(0 < x <= 32 and 0 < y <= 32 and max(x,y) <= 3*min(x,y), 'Invalid aspect ratio')
        with TemporaryDirectory() as folder:
            layout(Path(folder), rows, _regions(plan), round(x/min(x,y)*short), round(y/min(x,y)*short))


def _audit_clip(path, seg, report, plan, silent):
    file = _check(path, seg)
    media = probe(file)
    idx = seg['segment']
    a, b = seg['trim']
    require(media['duration']+.05 >= b, f'Short clip {idx} for trim')
    require(report.get('sha256', seg['sha256']) == seg['sha256'], f'Stale speech evidence for clip {idx}')
    require(report.get('status', 'pass') == 'pass', f'Unapproved speech verification for clip {idx}')
    if 'keep_start' in report or 'keep_end' in report:
        require((report.get('keep_start'), report.get('keep_end')) == (a, b),
                f'Recheck speech after changing trim in clip {idx}')
    shot = plan['shots'][idx-1]
    expected = shot.get('speech', {}).get('lines', [])
    if not expected:
        expected = [line for line in plan.get('speech', {}).get('lines', [])
                    if seg['source'][0] <= line['start'] < seg['source'][1] and 'speech' not in shot]
    lines = report.get('lines', [])
    require(not expected or {l['id'] for l in expected} <= {l['id'] for l in lines},
            f'Missing dialogue evidence for clip {idx}')
    expected_audio = report.get('windows', [{}])[0].get('expected_audio')
    # cf_speech_review measures each source window, including digital silence
    # inside an AAC track. Track presence alone is not evidence of required
    # sound; only an explicitly measured silent window may become trackless.
    source_silent = bool(report.get('prepared_speech', {}).get('source_silent')
                         or report.get('source_silent'))
    measured_silent = expected_audio == 'silent' and source_silent
    # Carry this evidence into the renderer: an AAC container whose measured
    # source interval is digital silence may intentionally publish without an
    # audio stream, rather than manufacturing an inaudible replacement track.
    seg['silent_audio'] = measured_silent and not lines and not expected
    if not media['audio']:
        require((silent or measured_silent) and not lines and not expected,
                f'Missing original audio in clip {idx}')
    else:
        require(abs(media['audio_offset']) <= .05 and media['audio_duration']+.05 >= b,
                f'Short or misaligned audio in clip {idx}')
    for line in lines:
        key = line['id']
        measured = [line.get('actual_start'), line.get('actual_end')]
        if None in measured:
            require(report.get('manual'), f'Missing actual speech timing for {key}')
            measured = [line['start'], line['end']]
        t, u = span(measured, f'line {key}')
        require(a <= t and u <= b and u <= media['audio_duration']+.001,
                f'Trim cuts speech {key} in clip {idx}; adjust trim to a word boundary')
        require(level_db(file, t, u) >= -60, f'Silent dialogue {key} in clip {idx}')
    seg.update(media=media, speech=report)
    return file


def check_output(path):
    """Read-only ownership and integrity check for a public output.

    An existing MP4 is editable only when its same-name manifest exists, the
    private marker resolves to that exact file, and the manifest hash matches
    the bytes. A marker alone never grants ownership: removing or corrupting
    the manifest protects the user's file from a later export.
    """
    path = Path(path).resolve()
    output = path.with_suffix('.mp4')
    marker = manifest_path(path).parent/output.name
    if not output.exists():
        require(not output.is_symlink(), f'Invalid redirected output: {output}')
        return dict(output=output, exists=False, trusted=False)
    require(output.is_file() and not output.is_symlink(), f'Protected output: {output}')
    require(manifest_path(path).is_file(),
            f'Existing output has no trusted edit manifest: {output}')
    require(marker.is_symlink() and marker.resolve() == output,
            f'Existing output has no trusted ownership marker: {output}')
    data = _read(manifest_path(path))
    require(data.get('schema') == SCHEMA and isinstance(data.get('output_sha256'), str)
            and isinstance(data.get('segments'), list) and bool(data['segments']),
            f'Invalid edit manifest for existing output: {output}')
    require(data['output_sha256'] == file_hash(output),
            f'Published output changed outside the editor: {output}')
    return dict(output=output, exists=True, trusted=True, manifest=data, marker=marker)


def _output(path):
    path = Path(path).resolve()
    state = check_output(path)
    output = state['output']
    marker = manifest_path(path).parent/output.name
    if not state['exists']:
        require(not marker.exists(), f'Untrusted output marker without output: {marker}')
    return output, marker


def _stage_report(path, data, output, work, speech=None):
    report = comparison(path, data, output, work, speech)
    _dump(work/'comparison.json', report)
    files = [(work/c['image'], report_path(path).parent/c['image']) for c in report['cuts'] if c['image']]
    return report, files + [(work/'comparison.json', report_path(path))]


def _hash_if_file(path):
    path = Path(path)
    return file_hash(path) if path.is_file() and not path.is_symlink() else None


def finish(plan_path, clips, music=None, *, plan=None, speech=None, verify=None):
    path = Path(plan_path).resolve()
    raw = _read(path)
    return _export(path, raw, plan or raw, list(clips), music, speech, verify, None)


def recut(plan_path, *, plan=None, speech=None, verify=None):
    path = Path(plan_path).resolve()
    raw = _read(path)
    previous = _manifest(path)
    clips, music, saved = _load(path, previous, raw)
    return _export(path, raw, plan or raw, clips, music, saved if speech is None else speech, verify, previous)


def _export(path, raw, plan, clips, music, speech, verify, previous):
    output, marker = _output(path)
    manifest = manifest_path(path)
    original_files = {p: snapshot(p, _hash_if_file) for p in (output, manifest, report_path(path))}
    if marker.is_symlink():
        require(marker.resolve() == output, 'Wrong output marker')
    segments = list(_timeline(plan))
    _settings(path, plan, segments)
    if speech is None:
        speech = [{} for _ in segments]
    require(len(clips) == len(segments) == len(speech), 'Missing clips or segment reports')
    folder = manifest_path(path).parent
    folder.mkdir(mode=0o700, exist_ok=True)
    if previous:
        source = previous['source']
    else:
        original = (path.parent/plan['source']).resolve()
        require(original != output, 'Cannot overwrite source')
        source = dict(file=os.path.relpath(original, path.parent))
        if original.is_file():
            source.update(_record(path, original), media=probe(original))
    silent = (source.get('media', {}).get('audio') is False and
              plan.get('speech', {}).get('mode', 'unknown') == 'none')
    paths = []
    for seg, (file, seconds), report in zip(segments, clips, speech):
        require(abs(number(seconds, 'shot duration')-seg['seconds']) <= .001, 'Clip/source duration mismatch')
        seg.update(_record(path, file))
        if previous:
            old = previous['segments'][seg['segment']-1]
            require(old['sha256'] == seg['sha256'], 'Locked clip changed')
        paths.append(_audit_clip(path, seg, report, plan, silent))
    prompt, track = plan.get('music'), plan.get('music_file')
    generated = previous.get('generated_music') if previous else None
    local = previous.get('local_music') if previous else None
    if track:
        music = (path.parent/track).resolve()
        local = _record(path, music)
    elif prompt:
        require(music, 'Missing locked music; offline edit cannot generate music')
        music = Path(music).resolve()
        inspect_media(music, 'music')
        generated = dict(_record(path, music), prompt_sha256=digest(prompt.encode()))
    else:
        require(not music, 'Unrequested music track')
    overlays = align(plan, segments)
    volume = plan.get('music_volume', .23)
    old_version = _read(manifest_path(path)).get('revision', 0) if manifest_path(path).is_file() else 0
    data = dict(schema=SCHEMA, post_version=POST_VERSION, revision=old_version+1, generation_sha256=_identity(raw),
                segments=segments, source=source, generated_music=generated, local_music=local,
                music_enabled=bool(music), music_volume=volume, protected_regions=_regions(plan), overlays=overlays,
                source_has_music=plan.get('source_has_music'), source_has_subtitles=plan.get('source_has_subtitles'))
    with TemporaryDirectory(dir=folder) as tmp:
        work = Path(tmp)
        if not previous and not manifest_path(path).exists():
            _dump(work/'locks.json', data)
            os.replace(work/'locks.json', _pending(path))
        media = segments[0]['media']
        layout(work, overlays, data['protected_regions'], media['width'], media['height'])
        staged = render(work, paths, segments, music, volume, overlays)
        data['output_sha256'] = file_hash(staged)
        if verify:
            result = verify(staged, copy.deepcopy(overlays))
            require(result is not False and (not result or result.get('status') != 'fail'), 'Final verification failed')
            if result:
                require(result.get('sha256') == data['output_sha256'], 'Stale final verification')
                data['final_speech'] = result
        for seg in segments:
            _check(path, seg)
        if music:
            _check(path, local if track else generated)
        require(_read(path) == raw, 'Plan changed during export')
        _, pairs = _stage_report(path, data, staged, work)
        _dump(work/'manifest.json', data)
        def guard():
            _output(path)
            require(_hash_if_file(staged) == data['output_sha256'], 'Verified candidate changed')

        def verify_published():
            # Create a new ownership marker last, after every replaceable file
            # is verified. Never remove or overwrite an unfamiliar marker.
            if not original_files[output] and not marker.is_symlink():
                marker.symlink_to(Path('..')/output.name)
            state = check_output(path)
            require(state['trusted'] and state['manifest'] == data, 'Published edit manifest changed')

        publish(folder, pairs + [(work/'manifest.json', manifest), (staged, output)],
                hash_file=_hash_if_file, expected=original_files, guard=guard, verify=verify_published)
        _pending(path).unlink(missing_ok=True)
    return output


def compare(plan_path, *, speech=None):
    path = Path(plan_path).resolve()
    data = _manifest(path, pending=False)
    output, _ = _output(path)
    folder = manifest_path(path).parent
    expected = {report_path(path): snapshot(report_path(path), _hash_if_file)}

    def unchanged():
        state = check_output(path)
        require(state['trusted'] and state['manifest'] == data, 'Publication changed during comparison')

    with TemporaryDirectory(dir=folder) as tmp:
        work = Path(tmp)
        report, pairs = _stage_report(path, data, output, work, speech)
        publish(folder, pairs, hash_file=_hash_if_file, expected=expected, guard=unchanged, verify=unchanged)
    return report
