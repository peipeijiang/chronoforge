"""ChronoForge: offline review by default; only Gate may submit a paid request."""
import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from tempfile import NamedTemporaryFile

# Direct execution needs the skill root, not scripts/ as a top-level module path.
if not __package__:
    script_dir = Path(__file__).resolve().parent
    if sys.path and Path(sys.path[0]).resolve() == script_dir:
        sys.path.pop(0)
    sys.path.insert(0, str(script_dir.parent))

H3 = "MiniMax-H3"
CLEAN_FRAME = (
    "【全段画面要求】生成全屏实拍画面。视频1仅参考动作、表情、构图、运镜、切点和节奏。"
    "忽略参考素材中后期叠加的中文及其他语言的硬字幕、标题、价格标签、贴纸和装饰边框。"
    "在原字幕位置自然延续被遮挡的手部、商品和背景纹理，保持主体比例与完整构图。"
    "对白和旁白只通过声音表达，全程无字幕、无文字叠层。保留商品实物的品牌、型号、按键标记与真实界面。\n"
)


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def dump(value):
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)


def digest(value):
    return hashlib.sha256(dump(value).encode()).hexdigest()


def save(path, data, *, replace=False):
    """Only internal state may be replaced. No clobber for user-named exports."""
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write((dump(data) + "\n").encode())
            tmp.flush()
            os.fsync(tmp.fileno())
            if replace:
                temp.replace(path)
            else:
                os.link(temp, path)
        finally:
            temp.unlink(missing_ok=True)


@contextmanager
def project_lock(path):
    """Serialize publication, QC decisions and offline edits for one output."""
    import fcntl
    folder = path.parent / '.chronoforge'
    lock_path = folder / (path.stem + '.edit.lockfile')
    if folder.is_symlink() or lock_path.is_symlink():
        raise ValueError('Refusing redirected project lock')
    folder.mkdir(mode=0o700, exist_ok=True)
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def review_dir(path):
    folder = path.parent / '.chronoforge' / (path.stem + '.qc')
    if folder.is_symlink() or folder.parent.is_symlink():
        raise ValueError('Refusing redirected review directory')
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


class ReviewBlocked(ValueError):
    code = 'qc'


def check(path, label, media, report, context):
    """Persist diagnostics before halting. Reuse only a matching signed review."""
    import scripts.speech.transcribe as speech
    folder = review_dir(path)
    dest = folder / (label + '.json')
    identity = digest(['qc/2', speech.evidence_digest(report), context])
    current = media
    if report['status'] == 'review':
        if dest.is_file():
            previous = read(dest)
            signed = previous.get('report') or {}
            if (previous.get('identity') == identity and signed.get('manual')
                    and speech.is_current(signed, media)):
                try:
                    # Retain the fresh measurements; carry over only a verified
                    # decision on equivalent evidence, never the old report.
                    report = speech.reuse_review(report, signed, media)
                except ValueError:
                    pass  # incomplete or mismatched old evidence: require listening again
    if label == 'final':
        # Staging disappears on both success and failure. An editor changing the
        # published MP4 in place must not mutate the reviewer's evidence too.
        current = folder / ('preview-' + identity + '.mp4')
        if current.is_symlink():
            raise ReviewBlocked('Refusing redirected review preview')
        if not current.exists():
            with NamedTemporaryFile(dir=folder) as tmp, media.open('rb') as src:
                shutil.copyfileobj(src, tmp)
                tmp.flush()
                os.link(tmp.name, current)
        report = speech.relocate(report, current)
    save(dest, dict(media=str(current), identity=identity, report=report), replace=True)
    if report['status'] != 'pass':
        raise ReviewBlocked(f"{label}: {report['status']} — inspect {dest}")
    if not speech.is_current(report, media):
        raise ReviewBlocked(f"{label}: stale verification — inspect {dest}")
    return report


def manual(path, label, reviewer, notes, *, passed):
    import scripts.speech.transcribe as speech
    if label != 'final':
        if not label.isdecimal() or int(label) < 1:
            raise ValueError('--review requires a 1-based segment number or final')
        label = str(int(label))
    with project_lock(path):
        dest = review_dir(path) / (label + '.json')
        record = read(dest)
        record['report'] = speech.manual_review(record['report'], Path(record['media']),
                                                reviewer=reviewer, notes=notes, passed=passed)
        save(dest, record, replace=True)
        return {'status': record['report']['status'], 'review': str(dest)}


def segment(path, plan, i, media):
    import scripts.speech.transcribe as speech
    shot = plan['shots'][i]
    report = speech.verify_segment(path, plan, i, media)
    return check(path, str(i+1), media, report,
                 [shot['speech'], shot.get('trim'), plan.get('speech', {}).get('roles'),
                  plan.get('speech', {}).get('target_language'), plan.get('source_has_music')])


def publish(path, plan, clips, music, reports, *, recut=False):
    import scripts.speech.transcribe as speech
    import scripts.edit.assembly as edit

    def verify(staged, actual_overlays):
        scored = bool(plan.get('music_file') or plan.get('music'))
        report = speech.verify_final(path, plan, staged, reports, overlays=actual_overlays, music=scored)
        context = [actual_overlays, scored, plan.get('music_volume', .23), plan.get('music_file'),
                   plan.get('music'), plan.get('source_has_music'), [r['evidence_sha256'] for r in reports],
                   [[s['speech'], s.get('trim')] for s in plan['shots']]]
        return check(path, 'final', staged, report, context)

    if recut:
        output = edit.recut(path, plan=plan, speech=reports, verify=verify)
    else:
        output = edit.finish(path, clips, music, plan=plan, speech=reports, verify=verify)
    return dict(status='pass', output=str(output), manifest=str(edit.manifest_path(path)),
                comparison=str(edit.report_path(path)))


def recut(path):
    import scripts.edit.assembly as edit
    with project_lock(path):
        plan = read(path)
        validate_captions(plan)
        if 'legacy_v4' in plan and not edit.manifest_path(path).exists():
            from scripts.legacy.migration import imported_clips
            files = imported_clips(path, plan)
            prepared = prepare(path, plan)
            if not prepared['speech']['ready']:
                raise ValueError('; '.join(prepared['speech']['problems']))
            reports, clips, start = [], [], 0
            for i, media in enumerate(files):
                shot = prepared['shots'][i]
                if shot.get('legacy_speech') and not shot['speech']['lines']:
                    raise ValueError(f'No timed speech for historical take {i+1}')
                reports.append(segment(path, prepared, i, media))
                clips.append((media, shot['end'] - start))
                start = shot['end']
            if plan != read(path) or files != imported_clips(path, plan):
                raise ValueError('Imported project changed during verification')
            return publish(path, prepared, clips, None, reports)
        clips, music, old = edit.locked(path)
        if not old or len(old) != len(plan['shots']) or len(old) != len(clips):
            raise ValueError('Missing locked segment evidence; do not guess a new take')
        # Older locks lack the source-level measurements. Never infer absence
        # of room sound from the first shot or from the old pass decision.
        items = [r.get('prepared_speech') or {} for r in old]
        if any(not item or (not item.get('lines') and not item.get('source_audio')) for item in items):
            from scripts.gate.media import file_hash
            source = path.parent / plan['source']
            manifest = edit.manifest_path(path)
            if not manifest.is_file():
                manifest = manifest.with_name(path.stem + '.pending-edit.json')
            if not source.is_file() or read(manifest)['source'].get('sha256') != file_hash(source):
                raise ReviewBlocked('Old evidence incomplete: restore the verified original to measure source audio')
            plan = prepare(path, plan)
            if not plan['speech']['ready']:
                raise ReviewBlocked('Incomplete historical speech; verify the original before re-editing')
        else:
            for shot, item in zip(plan['shots'], items):
                shot['speech'] = item
        verified = [segment(path, plan, i, clip) for i, (clip, _) in enumerate(clips)]
        return publish(path, plan, clips, music, verified, recut=True)


def validate_captions(plan):
    if plan.get('speech', {}).get('mode') == 'unknown':
        return
    if plan.get('speech', {}).get('lines'):
        for cue in plan.get('overlays', []):
            if cue.get('kind') != 'sticker' and not cue.get('line_id'):
                raise ValueError('Bind spoken captions by line_id, or explicitly mark kind=sticker')


def prepare(path, plan):
    import scripts.speech.transcribe as speech
    import scripts.edit.assembly as edit
    validate_captions(plan)
    edit.validate(path, plan)
    if any(not isinstance(s.get('prompt'), str) or not s['prompt'].strip() for s in plan['shots']):
        raise ValueError('Supply a visual prompt for every segment')
    return speech.prepare(path, plan)


def adopt_cache(legacy, path):
    """Recheck exact legacy hits under new speech annotations. No Gate is authorized."""
    import scripts.gate.preflight as cf_gate
    if legacy == path or legacy.parent != path.parent:
        raise ValueError('Use two distinct plans in the same project directory')
    old, new = read(legacy), read(path)
    if 'speech' in old:
        raise ValueError('Use --recut or normal preflight for speech-aware plans')
    editable = {'speech', 'source_has_music', 'source_has_subtitles', 'overlays', 'music_volume', 'protected_regions'}
    def immutable(value):
        return digest({k: v for k, v in value.items() if k not in editable})
    if immutable(new) != immutable(old):
        raise ValueError('Legacy migration cannot change production inputs')
    plan = prepare(path, new)
    if not plan['speech']['ready'] or not isinstance(plan.get('source_has_music'), bool):
        raise ValueError('Confirm original dialogue and music before rechecking cached media')
    with project_lock(path), closing(cf_gate.preflight([legacy], clean_frame=CLEAN_FRAME)) as batch:
        if batch.report['errors'] or not batch.requests or any(r.state != 'hit' for r in batch.requests):
            raise ValueError('Legacy migration requires every exact original cache hit; no new requests allowed')
        batch.check()
        film = batch.films[0]
        if path.with_suffix('.mp4') in film.inputs:
            raise ValueError('Output would overwrite a reference')
        clips, reports, music = [], [], None
        for request in batch.requests:
            media = film.cache / (request.key + request.suffix)
            if request.kind == 'music':
                music = media
            elif request.kind == 'video':
                clips.append((media, request.seconds))
                reports.append(segment(path, plan, request.index, media))
        if new != read(path):
            raise ValueError('Plan changed during migration')
        return publish(path, plan, clips, music, reports)


def preflight(paths, policy=None, previous=None):
    import scripts.gate.preflight as cf_gate
    from scripts.legacy.migration import offline_only

    def production_plan(path, raw):
        if offline_only(path, raw):
            raise ValueError('v4 project: read-only inventory or offline --recut only; never submit')
        return prepare(path, raw)

    return cf_gate.preflight(paths, clean_frame=CLEAN_FRAME, policy=policy,
                             previous=previous, prepare=production_plan)


def overview(batch, previous=None):
    """Present the actual script and changes without modifying the sealed Gate report."""
    import scripts.speech.transcribe as speech
    report = dict(batch.report, blockers=list(batch.report['blockers']), timelines=[])
    for film in batch.films:
        plan = film.plan
        script = plan['speech']
        if script.get('mode') == 'unknown' or not script.get('ready'):
            issues = '; '.join(script.get('problems', [])) or 'Confirm speech.mode and lines'
            report['blockers'].append(f'{film.path.name}: {issues}')
        if not isinstance(plan.get('source_has_music'), bool):
            report['blockers'].append(f'{film.path.name}: compare source music and set source_has_music')
        report['timelines'].append(dict(
            file=str(film.path), mode=script['mode'], language=script.get('language'),
            source_has_music=plan.get('source_has_music'), music=plan.get('music') or plan.get('music_file'),
            source_has_subtitles=plan.get('source_has_subtitles'), overlays=plan.get('overlays', []),
            segments=[dict(start=start, seconds=seconds, reason=shot.get('reason'),
                           prompt=shot['prompt'], refs=refs, anchor=shot.get('voice_anchor'),
                           trim=shot.get('trim'), lines=[{k: line.get(k) for k in (
                               'id', 'role', 'original', 'target', 'mode', 'evidence', 'source_start', 'source_end')}
                               for line in shot['speech']['lines']])
                      for start, seconds, shot, refs in film.segments]))
    if batch.films and not speech.asr_ready():
        report['blockers'].append('Local Whisper large-v3-turbo unavailable; configure CF_WHISPER_MODEL')
    if previous:
        old = {t['file']: t for t in previous.get('timelines', [])}
        report['diff'] = dict(report['diff'], policy_changed=previous.get('policy') != report.get('policy'),
                              timeline_changed=[t['file'] for t in report['timelines'] if t != old.get(t['file'])])
    return report


def failure(exc):
    # Do not serialize the HTTP request, provider response or signed download URLs.
    message = str(exc) if isinstance(exc, (ValueError, FileNotFoundError, ImportError)) else type(exc).__name__
    return dict(code=getattr(exc, 'code', type(exc).__name__), message=message)


def produce(batch, gate, film, pool):
    path, plan = film.path, film.plan
    clips = [None] * len(film.segments)
    reports = [None] * len(clips)
    music = None
    errors = []

    def render(index):
        media = gate.generate(film, 'video', index)
        reports[index] = segment(path, plan, index, media)
        clips[index] = (media, film.segments[index][1])

    with project_lock(path):
        for name in film.images:
            asset = gate.generate(film, 'image', name)
            alias = path.parent / 'assets' / (Path(name).stem + '-' + asset.stem[:10] + '.png')
            alias.parent.mkdir(exist_ok=True)
            try:
                os.link(asset, alias)
            except FileExistsError:
                if not asset.samefile(alias) and asset.read_bytes() != alias.read_bytes():
                    raise ValueError(f'Existing image alias differs: {alias}')
        # Anchor first. Never use a silent, incomplete or unreviewed take as a
        # speaker reference. Other films do not wait for this film's QC.
        anchors = sorted({s['voice_anchor'] for s in plan['shots'] if s.get('voice_anchor') is not None})
        for index in anchors:
            render(index)
        jobs = {pool.submit(render, i): i+1 for i in range(len(clips)) if i not in anchors}
        if plan.get('music'):
            jobs[pool.submit(gate.generate, film, 'music')] = 'music'
        for job in as_completed(jobs):
            try:
                value = job.result()
                if jobs[job] == 'music':
                    music = value
            except Exception as exc:
                errors.append(dict(part=jobs[job], **failure(exc)))
        if errors:
            return dict(status='blocked', errors=errors)
        # Production can run for a long time. Do not label the approved takes
        # as a different plan if inputs were edited while the jobs were live.
        batch.check()
        return publish(path, plan, clips, music, reports)


def execute(batch, approval, workers=4, *, transport=None):
    report = overview(batch)
    if report['errors'] or report['blockers']:
        raise ValueError('Blocked preflight: ' + '; '.join(report['errors'] + report['blockers']))
    if not approval or approval != report.get('fingerprint'):
        raise ValueError('Explicit --approve FINGERPRINT from the current batch is required')
    gate = batch.authorize(approval, workers=workers, transport=transport)
    results = {}
    with ThreadPoolExecutor(workers) as jobs, ThreadPoolExecutor(workers) as films:
        tasks = {films.submit(produce, batch, gate, film, jobs): film for film in batch.films}
        for task in as_completed(tasks):
            try:
                result = task.result()
            except Exception as exc:
                result = dict(status='blocked', errors=[failure(exc)])
            results[str(tasks[task].path)] = result
    return dict(films=results, usage=gate.summary())


def parser():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument('files', type=Path, nargs='+', help='plan JSON(s); for transcription/sample, source media')
    actions = p.add_mutually_exclusive_group()
    actions.add_argument('--run', action='store_true', help='execute only a confirmed batch')
    actions.add_argument('--reconcile', metavar='REQUEST_ID', help='record verified billing or task ID locally')
    actions.add_argument('--transcribe', action='store_true', help='export source-language speech draft')
    actions.add_argument('--sample', action='store_true', help='extract a local speaker WAV')
    actions.add_argument('--review', metavar='N|final', help='sign off a review after listening; never waive failure')
    actions.add_argument('--template', action='store_true', help='export reusable structure')
    actions.add_argument('--apply', type=Path, metavar='TEMPLATE', help='bind a template to one bindings JSON')
    actions.add_argument('--import-jobs', action='store_true', help='import verified v4 jobs into a new offline project')
    p.add_argument('--source', type=Path, help='original reference video required for v4 --import-jobs')
    actions.add_argument('--adopt-cache', type=Path, metavar='LEGACY', help='verify and lock complete old cache hits offline')
    actions.add_argument('--recut', action='store_true', help='edit locked clips locally, including fresh QC')
    actions.add_argument('--compare', action='store_true', help='rebuild the source/output comparison locally')
    p.add_argument('--policy', type=Path, help='local price, budget and service limits JSON')
    p.add_argument('--previous', type=Path, help='prior preflight report, for differences only')
    p.add_argument('--report', type=Path, help='write a NEW preflight JSON file')
    p.add_argument('--approve', help='explicit fingerprint for --run or --reconcile')
    p.add_argument('--workers', type=int, default=4)
    p.add_argument('--state', choices=('known', 'charged', 'refunded'))
    p.add_argument('--task-id')
    p.add_argument('--out', type=Path, help='NEW file for template, bindings, speech draft or sample')
    p.add_argument('--language', help='source language; default: detect')
    p.add_argument('--subtitles', type=Path, help='local OCR evidence JSON array')
    p.add_argument('--start', type=float, default=0)
    p.add_argument('--end', type=float)
    p.add_argument('--decision', choices=('pass', 'fail'), help='explicit listening verdict for --review')
    p.add_argument('--reviewer')
    p.add_argument('--notes')
    return p


def local(args, paths):
    if args.import_jobs:
        from scripts.legacy.migration import import_jobs
        if len(paths) != 1 or not args.source or not args.out:
            raise ValueError('Specify one v4 JSON, --source and --out NEW_DIRECTORY/film.json')
        return import_jobs(paths[0], args.source, args.out)
    export = args.template or args.apply or args.sample or args.transcribe
    if (export or args.review or args.adopt_cache) and len(paths) != 1:
        raise ValueError('Specify a single input for export or review')
    path = paths[0]
    if export:
        if not args.out or args.out.exists() or args.out.is_symlink():
            raise ValueError('--out must name a new file')
        if args.transcribe or args.sample:
            import scripts.speech.transcribe as speech
            if args.sample:
                return {'sample': str(speech.extract_sample(path, args.out, start=args.start, end=args.end))}
            data = speech.transcribe(path, language=args.language,
                                     subtitles=read(args.subtitles) if args.subtitles else [])
        else:
            import scripts.edit.assembly as edit
            data = edit.make_template(read(path)) if args.template else edit.apply_template(read(args.apply), read(path))
        save(args.out, data)
        return {'file': str(args.out)}
    if args.review:
        if not args.reviewer or not args.notes or not args.decision:
            raise ValueError('--review requires --decision pass|fail, --reviewer and --notes')
        return manual(path, args.review, args.reviewer, args.notes, passed=args.decision == 'pass')
    if args.adopt_cache:
        return adopt_cache(args.adopt_cache.resolve(strict=True), path)
    if args.recut:
        return {str(p): recut(p) for p in paths}
    if args.compare:
        import scripts.edit.assembly as edit
        return {str(p): edit.compare(p) for p in paths}


def main(argv=None):
    p = parser()
    args = p.parse_args(argv)
    paths = [f.resolve(strict=True) for f in args.files]
    if args.workers < 1:
        p.error('--workers must be positive')
    if args.run or args.reconcile:
        if not args.approve:
            p.error('--approve FINGERPRINT is mandatory; first run offline without --run')
    elif args.approve:
        p.error('--approve requires --run or --reconcile')
    if args.reconcile and (not args.state or (args.state == 'known') != bool(args.task_id)):
        p.error('--reconcile requires --state, and --task-id only for known')
    if args.report and (args.run or args.reconcile):
        p.error('--report is only for offline preflight')
    if args.source and not args.import_jobs:
        p.error('--source requires --import-jobs')
    if not (args.transcribe or args.sample or args.import_jobs):
        legacy = []
        for path in paths:
            try:
                raw = read(path)
            except (UnicodeError, json.JSONDecodeError):
                continue  # let preflight aggregate malformed inputs with the other plans
            if isinstance(raw, dict) and 'jobs' in raw:
                legacy.append(path)
        if legacy:
            if (len(paths) != 1 or args.run or args.reconcile or args.adopt_cache or args.apply
                    or args.recut or args.compare or args.review or args.template):
                raise ValueError('Inspect v4 jobs separately or use --import-jobs; never resubmit')
            from scripts.legacy.migration import inspect
            report = inspect(legacy[0])
            if args.report:
                if args.report.resolve().is_relative_to(legacy[0].parent):
                    raise ValueError('Write inventories outside the legacy project')
                save(args.report, report)
            print(dump(report))
            return 0
    result = local(args, paths)
    if result is not None:
        print(dump(result))
        return 0
    previous = read(args.previous) if args.previous else None
    with closing(preflight(paths, read(args.policy) if args.policy else None, previous)) as batch:
        if args.reconcile:
            print(dump(batch.reconcile(args.approve, args.reconcile, state=args.state, task_id=args.task_id)))
            return 0
        if args.run:
            result = execute(batch, args.approve, args.workers)
            print(dump(result))
            return int(any(f['status'] != 'pass' for f in result['films'].values()))
        report = overview(batch, previous)
        if args.report:
            save(args.report, report)
        print(dump(report))
        return int(bool(report['errors']))


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as error:
        print(dump(failure(error)), file=sys.stderr)
        sys.exit(2)
