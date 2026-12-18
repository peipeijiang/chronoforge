"""Journalled, bounded execution of the requests reviewed in cf_gate."""
import fcntl
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from decimal import Decimal
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import quote, urlsplit

from scripts.gate.media import body_for, digest, file_hash, inspect_media

META = 'https://metaso.cn/api/minimax/v2/'
UP = 'https://api.lk888.ai/v1/media/'
KEYS = {'metaso': ('METASO_API_KEY',), 'updrama': ('UPDRAMA_API_KEY', 'LK888_API_KEY')}


class GateError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def credential(service, *, check=False):
    for name in KEYS[service]:
        if os.environ.get(name, '').strip():
            return True if check else os.environ[name].strip()
    if check:
        return False
    raise GateError('invalid', f'Missing credential: {service}')


def fingerprint(value):
    return digest(json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                             separators=(',', ':')).encode())


def _sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic(path, data, validate=None):
    with NamedTemporaryFile(dir=path.parent, suffix=path.suffix, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            if validate:
                validate(tmp)
            tmp.replace(path)
            _sync(path.parent)
        finally:
            tmp.unlink(missing_ok=True)


def _save(path, obj):
    _atomic(path, json.dumps(obj, ensure_ascii=False, allow_nan=False).encode())


@contextmanager
def _locked(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'a+') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield f


def _record(log, event):
    log.write(event + '\n')
    log.flush()
    os.fsync(log.fileno())


def _task(value):
    if (type(value) not in (int, str) or not re.fullmatch(r'[a-zA-Z0-9_:-]{1,256}', str(value))
            or value in ('pending', 'failed', 'rejected', 'refunded', 'rate_limited')):
        raise GateError('uncertain', 'No valid task ID; reconcile submission')
    return str(value)


def cache_state(req, key):
    base = req.film.cache / key
    media = base.with_suffix(req.suffix)
    checksum = base.with_suffix('.sha256')
    if any(p.is_symlink() for p in (base, media, checksum)):
        raise GateError('invalid', 'Symlinked cache files are unsafe')
    events = base.read_text().splitlines() if base.exists() else []
    last = events[-1] if events else None
    if last == 'refunded':
        return 'refunded', None, None
    if media.exists():
        try:
            inspect_media(media, req.kind, req.seconds)
            sha = file_hash(media)
            if not checksum.exists() or checksum.read_text().strip() == sha:
                return 'hit', sha, None
        except ValueError:
            pass
    if not last:
        return ('invalid' if media.exists() or checksum.exists() or events else 'miss'), None, None
    if last in ('pending', 'failed', 'rejected', 'rate_limited'):
        return {'pending': 'uncertain'}.get(last, last), None, None
    return 'resume', None, _task(last)


def scope_for(requests):
    scope = {}
    for r in requests:
        if r.state in ('miss', 'dependency'):
            scope[r.id] = dict(action='create', cache=r.key)
        elif r.state == 'hit':
            scope[r.id] = dict(action='hit', cache=r.key, sha256=r.media_hash)
        elif r.state == 'resume':
            scope[r.id] = dict(action='resume', cache=r.key, task=r.task)
        else:
            scope[r.id] = dict(action='stop', state=r.state, cache=r.key)
    return scope


def load_ledger(path):
    if path.is_symlink():
        raise GateError('invalid', 'Invalid authorization ledger path')
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or data.pop('checksum', None) != fingerprint(data):
        raise GateError('invalid', 'Damaged authorization ledger')
    return data


@contextmanager
def _transaction(batch, *, initialize=False):
    path = batch.ledger
    with _locked(path.with_suffix('.lock')):
        state = load_ledger(path)
        if state is None and initialize:
            state = dict(scope=batch.scope, fingerprint=batch.approval, jobs={}, events=[], retry_at={})
        if not state or state['fingerprint'] != batch.approval or state['scope'] != batch.scope:
            raise GateError('invalid', 'No matching stored authorization')
        yield state
        # A later run may select only a non-leading film. Leave local evidence
        # there as well, without copying the other films' prompts, paths or grants.
        # Write the veto before the authoritative ledger, never after a POST.
        for cache in {film.cache for film in batch.films} - {path.parent}:
            jobs = [row for row in state['jobs'].values() if row['dir'] == str(cache)]
            data = dict(jobs={str(i): row for i, row in enumerate(jobs)}, retry_at=state['retry_at'])
            _save(cache / ('evidence-' + path.name), dict(data, checksum=fingerprint(data)))
        _save(path, dict(state, checksum=fingerprint(state)))


def usage(state):
    accounts = {}
    for row in state['jobs'].values():
        if row['account'] is None:
            continue
        name, key = row['account'], row['billing']
        item = accounts.setdefault(name, {s: '0' for s in ('reserved', 'charged', 'uncertain', 'refunded')})
        item[key] = str(Decimal(item[key]) + Decimal(row['amount']))
    return dict(accounts=accounts, events=state['events'], jobs=state['jobs'], retry_at=state['retry_at'])


def _event(state, req, status, **fields):
    row = state['jobs'][req.id]
    if row.get('billing') == 'refunded' and status != 'refunded':
        raise GateError('refunded', 'Refunded task is closed')
    if status in ('failed', 'rejected', 'rate_limited'):
        row['terminal'] = status
    row.update(status=status, **fields)
    state['events'].append(dict(id=req.id, status=status, time=time.time()))


def _retry_at(response):
    header = getattr(response, 'headers', {}).get('Retry-After', '8')
    try:
        return time.time() + max(1, int(header))
    except (ValueError, TypeError):
        try:
            return max(time.time() + 1, parsedate_to_datetime(header).timestamp())
        except (TypeError, ValueError, OverflowError):
            return time.time() + 8


def _reserve(state, req, key, *, max_creates, budgets):
    if (state['scope'][req.id]['action'] != 'create' or req.id in state['jobs']
            or req.amount is None or req.account not in budgets):
        raise GateError('uncertain', 'Not approved for another creation; reconcile first')
    if any(row['cache'] == key and row['dir'] == str(req.film.cache) for row in state['jobs'].values()):
        raise GateError('uncertain', 'Duplicate submission blocked')
    account = usage(state)['accounts'].get(req.account, {})
    committed = sum(Decimal(account.get(s, '0')) for s in ('reserved', 'charged', 'uncertain'))
    created = sum(row['created'] for row in state['jobs'].values())
    if created >= max_creates or committed + Decimal(req.amount) > Decimal(budgets[req.account]):
        raise GateError('budget', 'Count or account ceiling exceeded')
    state['jobs'][req.id] = dict(cache=key, dir=str(req.film.cache), account=req.account,
                                  amount=req.amount, billing='reserved', created=True)
    _event(state, req, 'reserved')


def _recover_interrupted(req, job, state):
    """A free per-request lock distinguishes a crash from another live producer.

    Never block here: a producer may own the log while waiting for this ledger.
    """
    if not job or job.get('billing') != 'reserved':
        return
    path = req.film.cache / job['cache']
    try:
        log = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'r')
    except FileNotFoundError:
        log = None
    try:
        if log is not None:
            try:
                fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
        status, sha, task = cache_state(req, job['cache'])
        if status == 'hit':
            _event(state, req, 'complete', billing='charged', sha256=sha)
        elif task or job.get('task'):
            _event(state, req, 'resume', task=task or job['task'], billing='uncertain')
        else:
            _event(state, req, 'uncertain', billing='uncertain')
    finally:
        if log is not None:
            log.close()


def recover_reservations(batch, state):
    # During preflight this updates only the in-memory view. Authorization rechecks
    # under the ledger lock before persisting the same transition.
    for req in batch.requests:
        job = state['jobs'].get(req.id)
        if job and job['dir'] == str(req.film.cache):
            _recover_interrupted(req, job, state)


def recover_known(state, task, row):
    """Billing finality supersedes stale logs; an existing job is never a cache miss."""
    if state == 'refunded' or row.get('billing') == 'refunded':
        return 'refunded', None
    if not row or state == 'hit':
        return state, task
    if row.get('terminal') or row.get('status') in ('failed', 'rejected', 'rate_limited'):
        return row.get('terminal', row['status']), None
    if state in ('failed', 'rejected', 'rate_limited'):
        return state, None
    if task and row.get('task', task) != task:
        raise GateError('invalid', 'Conflicting task IDs; reconcile before resuming')
    if task or row.get('task'):
        return 'resume', _task(task or row['task'])
    return 'uncertain', None


class History:
    """Read-only provider evidence, keyed by cache directory and exact wire hash.

    Previous authorizations supply task IDs and vetoes, never permission or credit.
    """
    def __init__(self, batch, current=None):
        self.jobs = {}
        self.retry_at = {}
        caches = {f.cache for f in batch.films}
        ledgers = {p for cache in caches for p in cache.glob('authorization-*.json')}
        originals = {p.name for p in ledgers}
        ledgers.update(p for cache in caches for p in cache.glob('evidence-authorization-*.json')
                       if p.name[len('evidence-'):] not in originals)
        if current is not None:
            ledgers.add(batch.ledger)
        for path in sorted(ledgers):
            data = current if path == batch.ledger and current is not None else load_ledger(path)
            if not data:
                continue
            for service, until in data['retry_at'].items():
                self.retry_at[service] = max(self.retry_at.get(service, 0), until)
            for row in data['jobs'].values():
                self.jobs.setdefault((row['dir'], row['cache']), []).append(row)

    def resolve(self, req, key, state, task, sha=None):
        rows = self.jobs.get((str(req.film.cache), key), [])
        if any(row['billing'] == 'refunded' for row in rows):
            return 'refunded', None
        for row in rows:
            if sha and row.get('sha256', sha) != sha:
                raise GateError('cache', 'Previously verified media changed')
            state, task = recover_known(state, task, row)
        return state, task


def _check_frozen(batch, state):
    recover_reservations(batch, state)
    history = History(batch, current=state)
    for req in batch.requests:
        scope = batch.scope[req.id]
        if not req.key:
            continue
        status, sha, task = cache_state(req, req.key)
        job = state['jobs'].get(req.id, {})
        status, task = history.resolve(req, req.key, status, task, sha)
        if scope['cache'] not in (None, req.key) or job.get('cache', req.key) != req.key:
            raise GateError('invalid', 'Request content differs from authorized bytes')
        if scope['action'] == 'hit' and (status != 'hit' or scope['sha256'] != sha):
            raise GateError('cache', 'Approved cache changed; new creation prohibited')
        if status == 'miss' and (scope['action'] != 'create' or job):
            raise GateError('uncertain', 'Cache history missing; reconcile first')
        if scope['action'] == 'resume' and status in ('resume', 'miss') and scope['task'] != task:
            raise GateError('invalid', 'No matching task to resume')
        if status == 'resume' and (scope.get('task', task) != task or job.get('task', task) != task):
            raise GateError('invalid', 'Task ID changed')
        if status == 'hit' and job.get('sha256', sha) != sha:
            raise GateError('cache', 'Media checksum changed')
        if status not in ('hit', 'miss', 'resume') and not job:
            raise GateError('cache', 'Unresolved or corrupt prior submission')
        if status in ('miss', 'resume') and not credential(req.service, check=True):
            raise GateError('invalid', 'Missing credential')


class Gate:
    def __init__(self, batch, workers, transport, *, approval):
        if (not approval or batch.approval != approval or batch.report['blockers']
                or batch.report['errors'] or batch.seal != batch._seal()):
            raise GateError('invalid', 'Batch authorization required')
        if transport is None:
            import requests as transport
        self._transport = transport
        self._batch = batch
        self._requests = {(id(r.film), r.kind, r.index): r for r in batch.requests}
        self._resolved = {}
        self._lock = threading.Lock()
        self._all = threading.BoundedSemaphore(workers)
        self._limits = {k: threading.BoundedSemaphore(batch.policy.get('limits', {}).get(k, workers))
                        for k in KEYS}
        for film in batch.films:
            film.cache.mkdir(exist_ok=True)
        with _transaction(batch, initialize=True) as state:
            _check_frozen(batch, state)
        for r in batch.requests:
            if r.state == 'hit':
                self._resolved[r.id] = (r.film.cache / (r.key + r.suffix), r.media_hash)

    def summary(self):
        return usage(load_ledger(self._batch.ledger))

    def _throttle(self, req):
        until = History(self._batch).retry_at.get(req.service, 0)
        if until > time.time():
            raise GateError('rate_limited', f'{req.service} paused until {until}')

    def _rate_limit(self, req, response):
        with _transaction(self._batch) as state:
            until = max(_retry_at(response), state['retry_at'].get(req.service, 0))
            state['retry_at'][req.service] = until
        raise GateError('rate_limited', f'{req.service} paused until {until}')

    def _create(self, req, key, log, body, headers):
        batch = self._batch
        # A different segment may have run while this one waited on the shared pool.
        # Recheck disk inputs and editor output ownership before every paid attempt.
        batch.check()
        with _transaction(batch) as state:
            _reserve(state, req, key, max_creates=batch.policy.get('max_creates', len(batch.scope)),
                     budgets=batch.policy.get('budgets', {}))
        try:
            _record(log, 'pending')
            _sync(req.film.cache)
        except BaseException:
            # A process kill can skip this handler. The same conservative transition
            # is reconstructed from the abandoned reservation on the next review.
            with _transaction(batch) as state:
                _event(state, req, 'uncertain', billing='uncertain')
            raise
        url = META + 'video_generation' if req.service == 'metaso' else UP + 'generate'
        try:
            response = self._transport.post(url, headers={**headers, 'Idempotency-Key': key + '0'},
                                            data=body, timeout=120, allow_redirects=False)
            code = response.status_code
            if code in (400, 422, 429):
                status = 'rate_limited' if code == 429 else 'rejected'
                _record(log, status)
                with _transaction(batch) as state:
                    _event(state, req, status, billing='uncertain', http=code)
                if code == 429:
                    self._rate_limit(req, response)
                raise GateError('rejected', f'HTTP {code}: no automatic retry')
            if not 200 <= code < 300:
                raise GateError('uncertain', f'HTTP {code}: reconcile submission')
            result = response.json()
            task = _task((result.get('data') or result).get('task_id'))
        except Exception as exc:
            if isinstance(exc, GateError) and exc.code in ('rejected', 'rate_limited'):
                raise
            with _transaction(batch) as state:
                _event(state, req, 'uncertain', billing='uncertain')
            raise GateError('uncertain', 'Uncertain submission; reconcile before proceeding') from None
        _record(log, task)
        with _transaction(batch) as state:
            _event(state, req, 'submitted', task=task)
        return task

    def _get(self, req, url, **kwargs):
        self._throttle(req)
        response = self._transport.get(url, allow_redirects=False, **kwargs)
        if response.status_code == 429:
            self._rate_limit(req, response)
        if not 200 <= response.status_code < 300:
            raise GateError('resume', f'GET HTTP {response.status_code}; resume existing task')
        return response

    def _poll(self, req, key, log, task, headers, output):
        video = req.service == 'metaso'
        url = (META + 'query/video_generation/' if video else UP + 'status?task_id=') + quote(task, safe='')
        for _ in range(180):
            status = self._get(req, url, headers=headers, timeout=40).json()
            data = status['task'] if video else status
            phase = data['status' if video else 'state']
            if phase == 'failed':
                _record(log, 'failed')
                with _transaction(self._batch) as state:
                    _event(state, req, 'failed', billing='uncertain')
                raise GateError('failed', 'Provider failed task; no paid retry')
            if phase in ('pending', 'queued', 'running', 'processing', 'submitted'):
                time.sleep(8)
                continue
            if phase not in ('succeeded', 'success'):
                raise GateError('resume', 'Unknown status; query existing task again')
            with _transaction(self._batch) as state:
                _event(state, req, 'download', billing='charged')
            link = data['content']['url'] if video else data['result_url']
            parsed = urlsplit(link)
            if parsed.scheme != 'https' or not parsed.hostname or parsed.username:
                raise GateError('resume', 'Invalid download URL')
            # A signed result URL must never receive API credentials.
            content = self._get(req, link, timeout=120).content
            sha = digest(content)
            # Recovery under a different fingerprint must preserve the original media too.
            History(self._batch).resolve(req, key, 'resume', task, sha)
            _atomic(output, content, lambda p: inspect_media(p, req.kind, req.seconds))
            _atomic(output.with_suffix('.sha256'), sha.encode())
            with _transaction(self._batch) as state:
                _event(state, req, 'complete', sha256=sha)
            return output, sha
        raise GateError('resume', 'Polling limit reached; resume existing task')

    def _run(self, req, body, key):
        batch = self._batch
        output = req.film.cache / (key + req.suffix)
        with _locked(req.film.cache / key) as log:
            status, sha, task = cache_state(req, key)
            scope = batch.scope[req.id]
            job = self.summary()['jobs'].get(req.id, {})
            status, task = History(batch).resolve(req, key, status, task, sha)
            if (scope['cache'] not in (None, key) or job.get('cache', key) != key
                    or (req.key is not None and req.key != key)):
                raise GateError('invalid', 'Request bytes differ from approval')
            if status == 'hit':
                if scope.get('sha256', sha) != sha or job.get('sha256', sha) != sha:
                    raise GateError('cache', 'Approved media changed')
                return output, sha
            if scope['action'] == 'hit':
                raise GateError('cache', 'Approved cache disappeared')
            if status not in ('miss', 'resume'):
                raise GateError(status, 'Submission stopped; no automatic paid retry')
            self._throttle(req)
            headers = {'Authorization': 'Bearer ' + credential(req.service), 'Content-Type': 'application/json'}
            if status == 'miss':
                task = self._create(req, key, log, body, headers)
            else:
                if scope.get('task', task) != task or job.get('task', task) != task:
                    raise GateError('invalid', 'Task ID changed')
                with _transaction(batch) as state:
                    # A pre-existing legacy task has no known cost in this authorization.
                    state['jobs'].setdefault(req.id, dict(cache=key, dir=str(req.film.cache), account=None,
                                                         amount=None, created=False, billing='uncertain'))
                    _event(state, req, 'resumed', task=task)
            try:
                return self._poll(req, key, log, task, headers, output)
            except Exception as exc:
                if not isinstance(exc, GateError) or exc.code != 'failed':
                    with _transaction(batch) as state:
                        current = state['jobs'][req.id]['billing']
                        _event(state, req, 'resume', billing='uncertain' if current == 'reserved' else current)
                if isinstance(exc, GateError):
                    raise
                raise GateError('resume', 'Query or download interrupted; resume existing task') from None

    def generate(self, film, kind, index=None, *, voice=None):
        req = self._requests.get((id(film), kind, index))
        if req is None:
            raise GateError('invalid', 'Request not in approved batch')
        try:
            with self._limits[req.service], self._all:
                if self._batch.seal != self._batch._seal():
                    raise GateError('invalid', 'Reviewed request changed')
                with self._lock:
                    resolved = dict(self._resolved)
                if any(d not in resolved for d in req.dependencies):
                    raise GateError('dependency', 'Generate and verify prerequisites first')
                with TemporaryDirectory(dir=self._batch.root) as folder:
                    body, key, _ = body_for(req, resolved, Path(folder), voice)
                path, sha = self._run(req, body, key)
                with self._lock:
                    self._resolved[req.id] = path, sha
                return path
        except GateError:
            raise
        except Exception as exc:
            raise GateError('invalid', f'Local input/cache failure: {type(exc).__name__}') from None


def reconcile(batch, request_id, status, task_id):
    req = next((r for r in batch.requests if r.id == request_id), None)
    if not req or status not in ('known', 'charged', 'refunded'):
        raise GateError('invalid', 'Invalid reconciliation')
    snapshot = load_ledger(batch.ledger)
    if not snapshot or request_id not in snapshot['jobs']:
        raise GateError('invalid', 'No matching authorization entry')
    key = snapshot['jobs'][request_id]['cache']
    with _locked(req.film.cache / key) as log, _transaction(batch) as state:
        row = state['jobs'][request_id]
        if status == 'known':
            task = _task(task_id)
            if row.get('task') or row['status'] not in ('uncertain', 'reserved'):
                raise GateError('invalid', 'Cannot replace a task ID')
            log.seek(0)
            history = log.read().splitlines()
            if history and history[-1] not in ('pending', task):
                raise GateError('invalid', 'Conflicting cache history')
            _record(log, task)
            _event(state, req, 'reconciled', task=task, billing='uncertain')
        else:
            if task_id is not None or row['billing'] == 'refunded':
                raise GateError('invalid', 'Invalid billing transition')
            if status == 'refunded':
                # A different batch may only possess the legacy log. Close that
                # route too, without deleting any prior task ID or media.
                _record(log, 'refunded')
            _event(state, req, status, billing=status)
    return usage(state)
