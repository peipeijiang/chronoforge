"""Offline whole-batch review. Only an explicitly authorized Batch can create jobs."""
import copy
import json
import math
import os
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.gate.media import (AnchorUnavailable, Asset, H3, MODELS, RATIOS, body_for, digest, ff, file_hash,
                           inspect_media, require, text)
from scripts.gate.runtime import (Gate, GateError, History, cache_state, credential, fingerprint,
                             load_ledger, reconcile, recover_reservations, scope_for, usage)


@dataclass
class Film:
    path: Path
    plan: dict
    source: Path
    output: Path
    cache: Path
    segments: list = field(default_factory=list)
    images: list = field(default_factory=list)
    inputs: dict = field(default_factory=dict)


def _preview(value):
    """Short local review excerpt; never include URL queries, paths or credential literals."""
    value = re.sub(r'(?i)(?:https?://|data:|file:|(?:^|\s)(?:/|~/|[a-z]:\\))\S+', ' [redacted]', value)
    value = re.sub(r'''(?ix)(?:bearer\s+|(?:api[_-]?key|token|password|secret|authorization)
                    ["']?\s*[:=]\s*["']?(?:bearer\s+)?)\S+|\bsk-[\w-]+|[\w.+-]+@[\w.-]+
                    |[A-Za-z0-9_+/=-]{32,}''', '[redacted]', value)
    value = ' '.join(value.split())
    return value if len(value) <= 120 else value[:80] + ' … ' + value[-36:]


def _edit_summary(req):
    shot = req.film.plan['shots'][req.index]
    actions = []
    for item in shot.get('actions', []):
        if isinstance(item, dict):
            item = {key: _preview(v) if isinstance(v, str) else v for key, v in item.items()
                    if key in ('at', 'start', 'end', 'type', 'action', 'label') and type(v) in (int, float, str)}
        actions.append(item)
    return dict(actions=actions, trim=shot.get('trim'),
                protected_regions=req.film.plan.get('protected_regions', []) + shot.get('protected_regions', []))


@dataclass
class Request:
    film: Film
    kind: str
    index: object
    payload: dict
    assets: list
    revision: int = 0
    seconds: float = 0
    account: str = None
    amount: str = None
    key: str = None
    semantic: str = None
    state: str = None
    media_hash: str = None
    task: str = None

    @property
    def id(self):
        return f'{self.film.path}#{self.kind}:{self.index}'

    @property
    def suffix(self):
        return {'image': '.png', 'video': '.mp4', 'music': '.mp3'}[self.kind]

    @property
    def service(self):
        return 'metaso' if self.kind == 'video' else 'updrama'

    @property
    def dependencies(self):
        return [a.dependency for a in self.assets if a.dependency]

    def describe(self):
        return dict(id=self.id, kind=self.kind, index=self.index, service=self.service,
                    model=self.payload['model'], cache=self.key, state=self.state,
                    digest=self.semantic, assets=[a.describe() for a in self.assets],
                    dependencies=self.dependencies, amount=self.amount,
                    currency=self.account.split(':')[1] if self.account else None,
                    duration=self.payload.get('duration'), prompt_sha256=digest(self.payload['prompt'].encode()),
                    prompt_preview=_preview(self.payload['prompt']) if self.kind == 'image' else None,
                    edit=_edit_summary(self) if self.kind == 'video' else {}, revision=self.revision,
                    ratio=self.payload.get('ratio'), resolution=self.payload.get('resolution'))


def _decimal(value):
    try:
        n = Decimal(str(value))
        require(n.is_finite() and n >= 0 and n.adjusted() < 13 and n.as_tuple().exponent >= -10,
                'Invalid price/budget')
        return n
    except InvalidOperation as exc:
        raise ValueError('Invalid price/budget') from exc


def _policy(config):
    require(isinstance(config, dict) and set(config) <= {'prices', 'budgets', 'limits', 'max_creates'},
            'Expected policy: prices, budgets, limits, max_creates')
    for name in ['prices', 'budgets', 'limits']:
        require(isinstance(config.get(name, {}), dict), f'Invalid {name}')
    for model, price in config.get('prices', {}).items():
        require(model in (*MODELS, 'tt-image-2.6', 'suno-v6') and isinstance(price, dict)
                and set(price) <= {'unit', 'currency', 'unit_price'}
                and re.fullmatch('[A-Z]{3,12}', price.get('currency', ''))
                and price.get('unit', 'request') in (('request', 'second') if model in MODELS else ('request',)),
                f'Invalid price for {model}')
        price['unit_price'] = str(_decimal(price.get('unit_price')))
    for account, amount in config.get('budgets', {}).items():
        require(re.fullmatch('(metaso|updrama):[A-Z]{3,12}', account), 'Invalid service:currency')
        config['budgets'][account] = str(_decimal(amount))
    for service, n in config.get('limits', {}).items():
        require(service in ('metaso', 'updrama') and type(n) is int and n >= 1, 'Invalid concurrency')
    n = config.get('max_creates', 0)
    require(type(n) is int and n >= 0, 'Invalid max_creates')
    return config


def _number(n):
    return type(n) in (int, float) and math.isfinite(n)


def _read_plan(path):
    def unique(pairs):
        require(len(pairs) == len(dict(pairs)), 'Duplicate JSON key')
        return dict(pairs)
    return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique)


def _output_ok(film):
    out = film.output
    marker = film.cache / out.name
    from scripts.edit.assembly import check_output
    try:
        require(not film.cache.is_symlink() and (not film.cache.exists() or film.cache.is_dir()), 'Invalid cache')
        # The editor owns publication evidence. Use its read-only check before
        # spending too; neither a dangling marker nor a pending edit is a grant.
        state = check_output(film.path)
        require(state['output'] == out, 'Output path changed')
        require(not state['exists'] or state['trusted'], 'Invalid publication evidence')
        require(not marker.is_symlink() or marker.resolve() == out, 'Wrong output marker')
        require(not marker.exists() or marker.is_symlink(), 'Output marker collision')
    except (ValueError, OSError, RuntimeError, AttributeError, TypeError, KeyError) as exc:
        raise GateError('invalid', f'Protected output: {out}; changed outside the editor or ownership unverified. '
                        'Restore the matching .edit.json, marker and MP4 from backup or move the existing '
                        'output aside before re-export') from exc
    require(os.access(out.parent, os.W_OK) and (not film.cache.exists() or os.access(film.cache, os.W_OK)),
            'Output/cache not writable')


def _film(path, prepare, clean_frame, folder):
    raw = _read_plan(path)
    for shot in raw['shots']:
        text(shot.get('prompt'), 'shot prompt')  # preparation may append its own instructions
    plan = copy.deepcopy(raw)
    if prepare:
        updated = prepare(path, plan)
        if updated is not None:
            plan = updated
    root = path.parent
    source = (root / text(plan['source'], 'source')).resolve()
    film = Film(path, plan, source, path.with_suffix('.mp4'), root / '.chronoforge')
    require(source != film.output, 'Name the prompt separately from the source video')
    _output_ok(film)
    length = inspect_media(source, 'video', 2, decode=False)
    require(length >= 2, 'Source shorter than two seconds')
    film.inputs[source] = file_hash(source)
    model, ratio = plan.get('model', H3), plan.get('ratio', '9:16')
    require(model in MODELS and ratio in RATIOS, 'Unsupported video model/ratio')
    resolution = plan.get('resolution', '768P' if model == H3 else '720p')
    allowed = ('768P', '1080P') if model == H3 else ('480p', '720p', '1080p')
    require(resolution in allowed, f'Unsupported resolution for {model}')
    images = plan.get('images', {})
    require(isinstance(images, dict), 'Invalid images')
    if images:
        target = root / 'assets'
        require(not target.is_symlink() and (not target.exists() or
                (target.is_dir() and os.access(target, os.W_OK))), 'Invalid assets directory')
    requests, generated, visiting, samples = [], {}, set(), {}

    def local(name, kind):
        p = (root / text(name, kind)).resolve()
        if (p, kind) not in samples:
            seconds = inspect_media(p, kind)
            film.inputs[p] = file_hash(p)
            samples[p, kind] = Asset(kind, name, p, film.inputs[p], seconds=seconds)
        return samples[p, kind]

    def image(name):
        text(name, 'image')
        if name not in images:
            return local(name, 'image')
        if name in generated:
            return generated[name]
        require(name not in visiting, f'Cyclic image dependency: {name}')
        visiting.add(name)
        config = images[name]
        inputs = config.get('inputs', [])
        aspect = config.get('ratio', ratio)
        require(isinstance(inputs, list) and aspect in RATIOS, f'Invalid image parameters: {name}')
        data = dict(model='tt-image-2.6', prompt=text(config['prompt'], 'image prompt'),
                    params=dict(aspect_ratio=aspect, resolution='2K'))
        req = Request(film, 'image', name, data, [image(item) for item in inputs])
        visiting.remove(name)
        generated[name] = Asset('image', name, dependency=req.id)
        film.images.append(name)
        requests.append(req)
        return generated[name]

    for name in images:
        image(name)
    overlays = plan.get('overlays', [])
    require(isinstance(overlays, list), 'Invalid overlays')
    timeline, start = 0, 0
    for shot in plan['shots']:
        seconds = round(shot['end'] - start, 6)
        a, b = shot.get('trim', [0, seconds])
        require(_number(a) and _number(b) and 0 <= a < b <= max(4, math.ceil(seconds))
                and b-a >= 1/30, 'Invalid trim')
        timeline = round(timeline + b - a, 6)
        start = shot['end']
    for item in overlays:
        if 'line_id' in item:
            text(item['line_id'], 'overlay line id')
            require(any(line.get('id') == item['line_id'] for line in plan.get('speech', {}).get('lines', [])),
                    'Unknown overlay line_id')
        else:
            a, b = item['start'], item['end']
            require(_number(a) and _number(b) and 0 <= a < b <= timeline, 'Invalid overlay time')
        if 'line_id' not in item or 'text' in item:
            text(item['text'], 'overlay text')
        require(isinstance(item.get('style', {}), dict), 'Invalid overlay style')
    if plan.get('music_file') is not None:
        require(plan.get('music') is None, 'Choose music or music_file, not both')
        local(plan['music_file'], 'music')
    if 'music' in plan and plan['music'] is not None:
        music = dict(model='suno-v6', prompt=text(plan['music'], 'music prompt'),
                     params=dict(mv='v6', make_instrumental='instrumental'))
        requests.append(Request(film, 'music', None, music, []))
    start, videos = 0, []
    require(isinstance(plan['shots'], list) and plan['shots'], 'Missing shots')
    for i, shot in enumerate(plan['shots']):
        end = shot['end']
        require(_number(end) and shot.get('start', start) == start, f'Invalid time for shot {i}')
        seconds = round(end - start, 6)
        require(min(4, length) - .001 <= seconds <= 15, f'Review cut {start}–{end}')
        if seconds > 10:
            text(shot.get('reason'), 'reason for hold over 10s')
        refs = shot.get('refs', plan.get('refs', {}))
        require(isinstance(refs, dict) and len(refs) <= MODELS[model], 'Invalid/too many reference images')
        labels = [f'图片{j}用于{text(role, "image role")}' for j, role in enumerate(refs, 1)]
        prompt = clean_frame + f'原片{start}–{end}秒。替换来源：{"，".join(labels)}。'
        prompt += plan.get('style', '') + text(shot['prompt'], f'shot {i} prompt')
        prompt += '锁定替换身份与商品，禁止还原旧主体、拼图、字幕、贴纸、水印和配乐。'
        assets = [image(p) for p in refs.values()]
        clip = folder / f'ref{i}.mp4'
        ff(source, '-t', seconds, '-vf', 'scale=720:-2,fps=30', '-an', '-c:v', 'libx264',
           '-pix_fmt', 'yuv420p', clip, seek=start)
        inspect_media(clip, 'video', seconds, decode=False)
        assets.append(Asset('video', f'{source.name}@{start}–{end}', clip, file_hash(clip), seconds=seconds))
        anchor = shot.get('voice_anchor')
        single = shot.get('voice', plan.get('voice'))
        voices = shot.get('voices', [])
        require(isinstance(voices, list) and len(voices) <= 3 and sum((bool(voices), single is not None,
                anchor is not None)) <= 1, f'Conflicting/excess voice inputs for shot {i}')
        if single is not None:
            voices = [single]
        sounds = [local(p, 'voice') for p in voices]
        if anchor is not None:
            require(type(anchor) is int and 0 <= anchor < i, f'Invalid voice anchor for shot {i}')
            sounds = [Asset('voice', f'anchor:{anchor}', dependency=videos[anchor].id,
                            seconds=videos[anchor].seconds)]
        require(sum(a.seconds for a in sounds) <= 15, 'Total voice duration exceeds 15 seconds')
        assets.extend(sounds)
        if sounds:
            prompt += '音频1只参考说话音色，按新台词表演。' if len(sounds) == 1 else '按前文编号参考各音频的说话音色，按新台词表演。'
        revision = shot.get('revision', 0)
        require(type(revision) is int and revision >= 0, 'Invalid revision')
        data = dict(model=model, prompt=prompt, ratio=ratio, duration=max(4, math.ceil(seconds)),
                    resolution=resolution)
        req = Request(film, 'video', i, data, assets, revision, seconds)
        requests.append(req)
        videos.append(req)
        film.segments.append((start, seconds, shot, refs))
        start = end
    require(abs(length - start) <= .05, 'Cover source exactly once')
    return film, requests, fingerprint(raw)


def _diff(previous, requests):
    old = {row['id']: row for row in (previous or {}).get('requests', [])}
    new = {r.id: r.describe() for r in requests}
    details = {}
    for rid in sorted(old.keys() & new.keys()):
        before, after = old[rid], new[rid]
        state, prior = after['state'], before.get('state')
        changes = []
        if before['digest'] != after['digest']:
            changes += [key for key in ('model', 'revision', 'duration', 'ratio', 'resolution', 'assets')
                        if before.get(key) != after.get(key)]
            if before.get('prompt_sha256') != after['prompt_sha256']:
                changes.append('image_prompt' if after['kind'] == 'image' else 'prompt')
            if not changes:
                changes.append('dependency' if after['dependencies'] else 'request')
        for key in ('actions', 'protected_regions', 'trim'):
            if before.get('edit', {}).get(key) != after['edit'].get(key):
                changes.append(key)
        if prior != state and (prior == 'hit' or state not in ('hit', 'resume')):
            changes.append('cache_lost' if prior == 'hit' else 'availability')
        if before.get('amount') != after['amount'] or before.get('currency') != after['currency']:
            changes.append('price')
        if not changes:
            continue
        needs_create = state in ('miss', 'dependency')
        impact = ('create' if needs_create else 'reuse' if state == 'hit' else
                  'query/download' if state == 'resume' else 'stopped')
        detail = dict(changes=changes, prior=prior, state=state, impact=impact,
                      amount=after['amount'] if needs_create else None, currency=after['currency'])
        if 'image_prompt' in changes:
            detail['prompt_preview'] = after['prompt_preview']
        if set(changes) & {'actions', 'protected_regions', 'trim'}:
            detail['edit'] = after['edit']
            detail['edit_only'] = before['digest'] == after['digest']
        details[rid] = detail
    return dict(added=sorted(new.keys() - old.keys()), removed=sorted(old.keys() - new.keys()),
                changed=list(details), unchanged=sorted((old.keys() & new.keys()) - details.keys()),
                details=details)


def _costs(batch, blockers):
    policy, totals, seen = batch.policy, {}, set()
    for req in batch.requests:
        if req.state not in ('miss', 'dependency'):
            continue
        key = (req.film.cache, req.key or req.semantic)
        if key in seen:
            continue
        seen.add(key)
        name = req.account or req.service + ':UNKNOWN'
        line = totals.setdefault(name, dict(estimate='0', ceiling=policy.get('budgets', {}).get(name), count=0))
        line['count'] += 1
        if req.amount is None:
            line['estimate'] = None
            blockers.append(f'Unknown price: {req.payload["model"]}')
        else:
            line['estimate'] = str(Decimal(line['estimate']) + Decimal(req.amount))
    for name, line in totals.items():
        if line['estimate'] is not None and (line['ceiling'] is None or
                Decimal(line['estimate']) > Decimal(line['ceiling'])):
            blockers.append(f'Missing/exceeded budget: {name}')
    if len(seen) > policy.get('max_creates', len(seen)):
        blockers.append('Exceeded max_creates')
    return totals


class Batch:
    def __init__(self):
        self.films, self.requests, self.policy, self.scope = [], [], {}, {}
        self._tmp = TemporaryDirectory(prefix='cf-review-')
        self.root = Path(self._tmp.name)
        self.report = dict(fingerprint=None, errors=[], blockers=[], requests=[], totals={}, diff={})
        self.approval = self.ledger = None

    def close(self):
        self._tmp.cleanup()

    def authorize(self, fingerprint, *, workers=4, transport=None):
        if (not fingerprint or fingerprint != self.approval or self.report['errors']
                or self.report['blockers'] or not self.ledger):
            raise GateError('invalid', 'Invalid, blocked or unapproved batch')
        if type(workers) is not int or workers < 1:
            raise GateError('invalid', 'Invalid worker count')
        try:
            self.check()
            return Gate(self, workers, transport, approval=fingerprint)
        except (OSError, ValueError, KeyError) as exc:
            if isinstance(exc, GateError):
                raise
            raise GateError('invalid', str(exc)) from exc

    def check(self):
        require(self.seal == self._seal(), 'Review changed since preflight')
        for film in self.films:
            require(self.raw[film.path] == fingerprint(_read_plan(film.path)), 'Plan changed after review')
            _output_ok(film)
            for path, sha in film.inputs.items():
                require(file_hash(path) == sha, f'Input changed after review: {path}')

    def _seal(self):
        return fingerprint([self.policy, self.scope, self.report, [f.plan for f in self.films],
                            [[r.describe(), r.payload, r.revision, str(r.film.cache)] for r in self.requests]])

    def reconcile(self, fingerprint, request_id, *, state, task_id=None):
        if not fingerprint or self.approval != fingerprint or not self.ledger:
            raise GateError('invalid', 'Incorrect authorization for reconciliation')
        return reconcile(self, request_id, state, task_id)


def _review(batch, previous):
    report, config = batch.report, batch.policy
    blockers = report['blockers']
    resolved, semantics = {}, {}
    history = History(batch)
    for req in batch.requests:
        model = req.payload['model']
        price = config.get('prices', {}).get(model)
        if price:
            req.account = req.service + ':' + price['currency']
            units = req.payload['duration'] if price.get('unit') == 'second' else 1
            req.amount = str(Decimal(price['unit_price']) * units)
        req.semantic = fingerprint([req.payload, req.revision, [a.describe() for a in req.assets],
                                    [semantics[d] for d in req.dependencies]])
        semantics[req.id] = req.semantic
        with TemporaryDirectory(dir=batch.root) as folder:
            try:
                _, req.key, _ = body_for(req, resolved, Path(folder))
            except AnchorUnavailable as exc:
                # Keep the same approval so the failed anchor can undergo local QC again.
                # The dependent request stays unresolved; execution still requires valid audio.
                report.setdefault('warnings', []).append(f'{req.id}: {exc}')
        if req.key:
            req.state, req.media_hash, req.task = cache_state(req, req.key)
            req.state, req.task = history.resolve(req, req.key, req.state, req.task, req.media_hash)
            if req.state == 'hit':
                resolved[req.id] = (req.film.cache / (req.key + req.suffix), req.media_hash)
        else:
            req.state = 'dependency'
        if req.state in ('miss', 'dependency', 'resume'):
            if not credential(req.service, check=True):
                blockers.append(f'Missing credential: {req.service}')
            until = history.retry_at.get(req.service, 0)
            if until > time.time():
                blockers.append(f'{req.service} paused until {until} (Retry-After)')
    report['policy'] = copy.deepcopy(config)
    report['files'] = [dict(path=str(f.path), source=str(f.source), output=str(f.output),
                            assets={str(p): sha for p, sha in f.inputs.items()}) for f in batch.films]
    # The semantic key deliberately excludes transient status and not-yet-generated bytes.
    semantic = fingerprint(['chronoforge/1', config, report['files'], semantics,
                            [[batch.raw[f.path], f.plan] for f in batch.films]])
    batch.ledger = batch.films[0].cache / ('authorization-' + semantic + '.json')
    saved = load_ledger(batch.ledger)
    if saved:
        recover_reservations(batch, saved)
        report['usage'] = usage(saved)
    report['requests'] = [r.describe() for r in batch.requests]
    report['services'] = {}
    for r in batch.requests:
        service = report['services'].setdefault(r.service, dict(credential_available=credential(r.service, check=True),
                                                                 states={}, outbound=[]))
        counts = service['states']
        counts[r.state] = counts.get(r.state, 0) + 1
        if r.state in ('miss', 'dependency', 'resume'):
            service['outbound'].append(dict(id=r.id, operation='query/download' if r.state == 'resume' else 'create',
                                            assets=[] if r.state == 'resume' else [a.name for a in r.assets]))
    report['diff'] = _diff(previous, batch.requests)
    report['totals'] = _costs(batch, blockers)
    current = scope_for(batch.requests)
    batch.scope = saved['scope'] if saved else current
    require(set(current) == set(batch.scope), 'Invalid stored authorization scope')
    for rid, row in current.items():
        original = batch.scope[rid]
        if original['action'] == 'hit' and row != original:
            blockers.append(f'Approved cache disappeared or changed: {rid}')
        if original['action'] == 'resume' and row['action'] not in ('hit', 'resume'):
            blockers.append(f'Approved task disappeared: {rid}')
        if row['action'] == 'stop' and not saved:
            blockers.append(f'Reconcile {rid}: {row["state"]}')
    report['blockers'] = list(dict.fromkeys(blockers))
    report['scope'] = copy.deepcopy(batch.scope)
    batch.approval = report['fingerprint'] = fingerprint([semantic, batch.scope])
    require(not saved or saved['fingerprint'] == batch.approval, 'Invalid stored authorization')
    batch.seal = batch._seal()


def preflight(paths, *, clean_frame, policy=None, previous=None, prepare=None):
    """Review every plan without networks, credentials in reports, or project writes."""
    batch = Batch()
    errors, batch.raw = batch.report['errors'], {}
    try:
        batch.policy = _policy(copy.deepcopy(policy if policy is not None else {}))
    except (ValueError, TypeError, AttributeError) as exc:
        errors.append(str(exc))
    for i, path in enumerate(paths):
        try:
            folder = batch.root / str(i)
            folder.mkdir()
            film, requests, raw = _film(Path(path).resolve(), prepare, clean_frame, folder)
            batch.films.append(film)
            batch.requests.extend(requests)
            batch.raw[film.path] = raw
        except Exception as exc:
            errors.append(f'{path}: {exc}')
    if not batch.films:
        errors.append('No valid plans')
    outputs = [f.output for f in batch.films]
    inputs = set(batch.raw).union(*(f.inputs for f in batch.films))
    if len(set(outputs)) != len(outputs) or set(outputs) & inputs:
        errors.append('Batch output collision with another output or input')
    if not errors:
        try:
            _review(batch, previous)
        except Exception as exc:
            errors.append(str(exc))
            batch.report['fingerprint'] = batch.approval = None
    return batch
