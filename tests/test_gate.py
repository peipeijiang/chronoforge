"""Offline safety tests: synthetic media and a recording provider double only."""
import copy
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.gate.preflight import GateError, preflight
from scripts.gate.runtime import _reserve, _transaction, load_ledger

POLICY = dict(prices={'MiniMax-H3': dict(currency='CNY', unit='second', unit_price='0.25'),
                      'tt-image-2.6': dict(currency='USD', unit_price='0.40'),
                      'suno-v6': dict(currency='USD', unit_price='1.10')},
              budgets={'metaso:CNY': '20', 'updrama:USD': '20'}, limits={'metaso': 2, 'updrama': 1})


def fixture(folder, name, *args):
    path = folder / name
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', *args, str(path)], check=True)
    return path


class Fake:
    def __init__(self, media):
        self.media, self.posts, self.gets = media, [], []
        self.lock = threading.Lock()
        self.max_active = self.active = 0
        self.active_by, self.peaks = {}, {}
        self.next_status = 200
        self.download_error = self.timeout = False
        self.pause = None
        self.registered = {}

    def post(self, url, *, headers, data, **kwargs):
        assert kwargs['allow_redirects'] is False
        service = 'metaso' if 'metaso.cn' in url else 'updrama'
        model = json.loads(data)['model']
        with self.lock:
            task = 't' + str(len(self.posts) + 1)
            self.posts.append((task, model, data, headers['Idempotency-Key']))
            self.registered[task] = model
            self.active += 1
            self.active_by[service] = self.active_by.get(service, 0) + 1
            self.max_active = max(self.max_active, self.active)
            self.peaks[service] = max(self.peaks.get(service, 0), self.active_by[service])
        if self.pause:
            self.pause[0].set()
            assert self.pause[1].wait(timeout=10)
        time.sleep(.03)
        with self.lock:
            self.active -= 1
            self.active_by[service] -= 1
        if self.timeout:
            raise TimeoutError('simulated secret URL')
        return SimpleNamespace(status_code=self.next_status, headers={'Retry-After': '120'},
                               json=lambda: {'data': {'task_id': task}})

    def get(self, url, **kwargs):
        self.gets.append(url)
        task = url.split('/')[-1].split('=')[-1]
        if 'media.invalid' in url:
            assert 'headers' not in kwargs
            if self.download_error:
                raise TimeoutError('simulated secret URL')
            return SimpleNamespace(status_code=200, content=self.media[self.registered[task]])
        link = 'https://media.invalid/' + task
        return SimpleNamespace(status_code=200, json=lambda: dict(task=dict(
            status='succeeded', content=dict(url=link)), state='success', result_url=link))


class GateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(work.cleanup)
        root = Path(work.name)
        cls.video = fixture(root, 'ref.mp4', '-f', 'lavfi', '-i', 'color=c=blue:size=96x128:d=8',
                            '-f', 'lavfi', '-i', 'sine=duration=8', '-c:v', 'libx264', '-c:a', 'aac')
        cls.image = fixture(root, 'pic.png', '-i', cls.video, '-frames:v', '1')
        cls.audio = fixture(root, 'sample.mp3', '-i', cls.video, '-t', '3', '-vn')
        cls.media = {'MiniMax-H3': cls.video.read_bytes(), 'tt-image-2.6': cls.image.read_bytes(),
                     'suno-v6': cls.audio.read_bytes()}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.fake = Fake(self.media)
        self.plan = {'source': str(self.video), 'shots': [{'end': 4, 'prompt': 'one'},
                                                          {'end': 8, 'prompt': 'two'}]}
        env = patch.dict(os.environ, {'METASO_API_KEY': 'only-a-test', 'UPDRAMA_API_KEY': 'mock-key'})
        env.start()
        self.addCleanup(env.stop)
        for name in ('requests.post', 'requests.get'):
            stub = patch(name, side_effect=AssertionError('Real HTTP prohibited'))
            stub.start()
            self.addCleanup(stub.stop)

    def save(self, name='film', plan=None):
        p = self.root / (name + '.json')
        p.write_text(json.dumps(self.plan if plan is None else plan))
        return p

    def review(self, *paths, policy=POLICY, **kwargs):
        b = preflight(paths or [self.save()], clean_frame='clean', policy=policy, **kwargs)
        self.addCleanup(b.close)
        return b

    def authorize(self, b, workers=4):
        self.assertFalse(b.report['errors'] + b.report['blockers'], b.report)
        return b.authorize(b.report['fingerprint'], workers=workers, transport=self.fake)

    def test_batch_invalid_last_and_budget_fail_closed(self):
        good = self.save()
        for bad in (dict(self.plan, shots=[{'end': 4, 'prompt': 'x'}]),
                    dict(self.plan, shots=[{'end': 8, 'prompt': ' '}]),
                    dict(self.plan, refs={'p': 'missing.png'}),
                    dict(self.plan, images={'a': {'inputs': ['b']}, 'b': {'inputs': ['a']}}),
                    dict(self.plan, model='nonexistent'), dict(self.plan, resolution='4k'),
                    dict(self.plan, music_file='missing.mp3'),
                    dict(self.plan, overlays=[dict(start=3, end=2, text='bad')])):
            b = self.review(good, self.save('bad', bad))
            self.assertTrue(b.report['errors'])
            with self.assertRaises(GateError):
                b.authorize(b.report['fingerprint'], transport=self.fake)
        for policy in (None, dict(POLICY, budgets={'metaso:CNY': '1.99'}), dict(POLICY, max_creates=1)):
            b = self.review(good, policy=policy)
            self.assertTrue(b.report['blockers'])
            if policy is None:
                self.assertIsNone(b.report['totals']['metaso:UNKNOWN']['estimate'])
            with self.assertRaises(GateError):
                b.authorize(b.report['fingerprint'], transport=self.fake)
        self.assertFalse(self.fake.posts or self.fake.gets)
        self.assertFalse((self.root / '.chronoforge').exists())

    def test_batch_collision_and_policy_seal(self):
        one = self.save()
        self.assertTrue(self.review(one, one).report['errors'])
        out = one.with_suffix('.mp4')
        out.write_bytes(self.video.read_bytes())
        cache = self.root / '.chronoforge'
        cache.mkdir()
        (cache / out.name).symlink_to('../' + out.name)
        two = self.save('other', dict(self.plan, source=out.name))
        self.assertTrue(self.review(one, two).report['errors'])
        b = self.review(one)
        for invalid in (None, '', 'wrong'):
            with self.assertRaises(GateError):
                b.authorize(invalid, transport=self.fake)
        self.assertNotIn('only-a-test', json.dumps(b.report))
        b.report['totals'].clear()
        with self.assertRaises(GateError):
            b.authorize(b.approval, transport=self.fake)
        self.assertFalse(self.fake.posts or self.fake.gets)

    def test_content_changes_and_single_segment_diff(self):
        b = self.review()
        self.plan['shots'][1]['prompt'] = 'new prompt'
        with self.assertRaises(GateError):
            self.save()
            b.authorize(b.approval, transport=self.fake)
        c = self.review(previous=b.report)
        self.assertEqual(len(c.report['diff']['changed']), 1)
        self.assertNotEqual(c.approval, b.approval)
        self.assertNotEqual(c.approval, self.review(policy=dict(POLICY, max_creates=5)).approval)
        p = self.root / 'asset.png'
        p.write_bytes(self.image.read_bytes())
        self.plan['refs'] = {'product': p.name}
        b = self.review()
        p.write_bytes(b'corrupt')
        with self.assertRaises(GateError):
            b.authorize(b.approval, transport=self.fake)
        self.assertFalse(self.fake.posts)

    def test_create_cache_replay_and_preapproval_window(self):
        b = self.review()
        g = self.authorize(b)
        for i in range(2):
            out = g.generate(b.films[0], 'video', i)
            _, _, body, token = self.fake.posts[-1]
            self.assertEqual(hashlib.sha256(b'0' + body).hexdigest(), out.stem)
            self.assertEqual(token, out.stem + '0')
        c = self.review()
        self.assertEqual(c.approval, b.approval)
        self.assertTrue(all(row['state'] == 'hit' for row in c.report['requests']))
        with patch.dict(os.environ, {'METASO_API_KEY': ''}):
            cached = self.review(policy=None)
            self.assertFalse(cached.report['blockers'])
            self.assertEqual(self.authorize(cached).generate(cached.films[0], 'video', 1), out)
        fresh = self.review(policy=dict(POLICY, max_creates=3))
        out.unlink()
        out.with_suffix('').unlink()
        out.with_suffix('.sha256').unlink()
        after = self.review(policy=dict(POLICY, max_creates=3))
        self.assertNotEqual(after.approval, fresh.approval)
        with self.assertRaises(GateError):
            fresh.authorize(fresh.approval, transport=self.fake)
        # The original authorization retains its task ID even if all legacy cache files disappear.
        recover = self.review()
        self.assertEqual(recover.requests[1].state, 'resume')
        self.authorize(recover).generate(recover.films[0], 'video', 1)
        self.assertEqual(len(self.fake.posts), 2)
        self.assertTrue(self.fake.gets[-2].endswith('/t2'))

    def test_concurrent_four_films_dependencies_limits_and_currency(self):
        paths = []
        for i in range(4):
            plan = copy.deepcopy(self.plan)
            plan.update(images={'b': dict(prompt=f'b{i}', inputs=['a']), 'a': dict(prompt=f'a{i}')},
                        refs={'product': 'b'}, music=f'music{i}')
            for shot in plan['shots']:
                shot['prompt'] += str(i)
            paths.append(self.save(str(i), plan))
        b = self.review(*paths)
        g = self.authorize(b, workers=2)
        self.assertEqual(b.report['totals']['updrama:USD']['estimate'], '7.60')
        self.assertEqual(len([r for r in b.report['requests'] if r['state'] == 'dependency']), 12)
        with ThreadPoolExecutor(8) as pool, ThreadPoolExecutor(4) as films:
            def run(film):
                for name in film.images:
                    g.generate(film, 'image', name)
                jobs = [pool.submit(g.generate, film, 'video', i) for i in range(2)]
                jobs.append(pool.submit(g.generate, film, 'music'))
                return [job.result() for job in jobs]
            outputs = list(films.map(run, b.films))
        self.assertEqual(len(outputs), 4)
        self.assertEqual(len(self.fake.posts), 20)
        self.assertLessEqual(self.fake.max_active, 2)
        self.assertEqual(self.fake.peaks['updrama'], 1)
        self.assertLessEqual(self.fake.peaks['metaso'], 2)
        summary = g.summary()['accounts']
        self.assertEqual(summary['updrama:USD']['charged'], '7.60')
        self.assertEqual(summary['metaso:CNY']['charged'], '8.00')
        later = self.review(*paths)
        self.assertEqual(later.approval, b.approval)
        self.assertTrue(all(r['state'] == 'hit' for r in later.report['requests']))

    def test_in_flight_budget_is_reserved_and_duplicate_is_serialized(self):
        b = self.review()
        g = self.authorize(b)
        started, release = self.fake.pause = (threading.Event(), threading.Event())
        with ThreadPoolExecutor(2) as pool:
            first, second = [pool.submit(g.generate, b.films[0], 'video', 0) for _ in range(2)]
            try:
                self.assertTrue(started.wait(timeout=5))
                self.assertEqual(g.summary()['accounts']['metaso:CNY']['reserved'], '1.00')
                with self.assertRaisesRegex(GateError, 'ceiling'):
                    with _transaction(b) as state:
                        _reserve(state, b.requests[1], b.requests[1].key, max_creates=2,
                                 budgets={'metaso:CNY': '1.99'})
            finally:
                release.set()
            self.assertEqual(first.result(), second.result())
        self.assertEqual(len(self.fake.posts), 1)
        self.assertEqual(load_ledger(b.ledger)['jobs'][b.requests[0].id]['billing'], 'charged')

    def test_timeout_reconcile_and_resume_original_id(self):
        self.fake.timeout = True
        b = self.review()
        g = self.authorize(b)
        with self.assertRaises(GateError) as err:
            g.generate(b.films[0], 'video', 0)
        self.assertEqual(err.exception.code, 'uncertain')
        self.assertNotIn('secret', str(err.exception))
        self.assertEqual(g.summary()['accounts']['metaso:CNY']['uncertain'], '1.00')
        c = self.review()
        self.assertEqual(c.approval, b.approval)
        with self.assertRaises(GateError):
            self.authorize(c).generate(c.films[0], 'video', 0)
        c.reconcile(c.approval, c.requests[0].id, state='known', task_id='t1')
        d = self.review()
        self.assertEqual(d.report['requests'][0]['state'], 'resume')
        self.authorize(d).generate(d.films[0], 'video', 0)
        self.assertEqual(len(self.fake.posts), 1)
        self.assertTrue(self.fake.gets[0].endswith('/t1'))

    def test_download_failure_and_corrupt_cache_only_query(self):
        b = self.review()
        self.fake.download_error = True
        g = self.authorize(b)
        with self.assertRaises(GateError) as err:
            g.generate(b.films[0], 'video', 1)
        self.assertEqual(err.exception.code, 'resume')
        self.fake.download_error = False
        out = g.generate(b.films[0], 'video', 1)
        out.write_bytes(b'not a playable file')
        c = self.review()
        self.assertEqual(c.requests[1].state, 'resume')
        self.authorize(c).generate(c.films[0], 'video', 1)
        self.assertEqual(out.read_bytes(), self.media['MiniMax-H3'])
        self.assertEqual(len(self.fake.posts), 1)

    def test_rejected_rate_limited_and_refund(self):
        for code in (400, 422, 429):
            with self.subTest(code=code):
                self.fake.next_status = code
                plan = copy.deepcopy(self.plan)
                plan['shots'][0]['revision'] = code
                b = self.review(self.save(str(code), plan))
                g = self.authorize(b)
                count = len(self.fake.posts)
                for _ in range(2):
                    with self.assertRaises(GateError) as err:
                        g.generate(b.films[0], 'video', 0)
                    self.assertEqual(err.exception.code, 'rate_limited' if code == 429 else 'rejected')
                if code == 429:
                    self.assertGreater(g.summary()['retry_at']['metaso'], time.time() + 100)
                    with self.assertRaisesRegex(GateError, 'paused'):
                        g.generate(b.films[0], 'video', 1)
                self.assertEqual(len(self.fake.posts), count + 1)
                summary = b.reconcile(b.approval, b.requests[0].id, state='refunded')
                self.assertEqual(summary['accounts']['metaso:CNY']['refunded'], '1.00')

    def test_interrupted_create_is_not_a_live_reservation_or_a_retry(self):
        b = self.review()
        g = self.authorize(b)
        with patch.object(self.fake, 'post', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                g.generate(b.films[0], 'video', 0)
        self.assertEqual(g.summary()['accounts']['metaso:CNY']['reserved'], '1.00')
        restarted = self.review()
        gate = self.authorize(restarted)
        self.assertEqual(gate.summary()['accounts']['metaso:CNY']['uncertain'], '1.00')
        with self.assertRaises(GateError):
            gate.generate(restarted.films[0], 'video', 0)
        self.assertFalse(self.fake.posts or self.fake.gets)

    def test_silent_anchor_stays_reviewable_but_cannot_generate_dependents(self):
        self.plan['shots'][1]['voice_anchor'] = 0
        silent = fixture(self.root, 'silent.mp4', '-i', self.video, '-an', '-c:v', 'copy')
        self.fake.media = {**self.media, 'MiniMax-H3': silent.read_bytes()}
        b = self.review()
        self.authorize(b).generate(b.films[0], 'video', 0)
        c = self.review()
        self.assertEqual(c.approval, b.approval)
        self.assertEqual(c.requests[1].state, 'dependency')
        self.assertTrue(c.report['warnings'])
        g = self.authorize(c)
        g.generate(c.films[0], 'video', 0)
        with self.assertRaises(GateError):
            g.generate(c.films[0], 'video', 1)
        self.assertEqual(len(self.fake.posts), 1)

    def test_legacy_body_and_credentialless_cache(self):
        import base64
        self.plan['shots'] = [dict(end=8, prompt='exact')]
        clip = fixture(self.root, 'clip.mp4', '-ss', '0', '-i', self.video, '-t', '8', '-vf',
                       'scale=720:-2,fps=30', '-an', '-c:v', 'libx264', '-pix_fmt', 'yuv420p')
        url = 'data:video/mp4;base64,' + base64.b64encode(clip.read_bytes()).decode()
        prompt = 'clean原片0–8秒。替换来源：。exact锁定替换身份与商品，禁止还原旧主体、拼图、字幕、贴纸、水印和配乐。'
        content = [dict(type='text', text=prompt), dict(type='video_url', video_url={'url': url}, role='reference_video')]
        payload = dict(model='MiniMax-H3', content=content, ratio='9:16', duration=8, resolution='768P')
        key = hashlib.sha256(b'0' + json.dumps(payload, ensure_ascii=False).encode()).hexdigest()
        cache = self.root / '.chronoforge'
        cache.mkdir()
        (cache / key).write_text('pending\\nlegacy_id\\n')
        legacy = cache / (key + '.mp4')
        legacy.write_bytes(self.video.read_bytes())
        with patch.dict(os.environ, {'METASO_API_KEY': ''}):
            b = self.review(policy=None)
            self.assertEqual(b.requests[0].state, 'hit')
            self.assertEqual(self.authorize(b).generate(b.films[0], 'video', 0), legacy)
        self.assertFalse(self.fake.posts or self.fake.gets)
        self.assertEqual((cache / key).read_text(), 'pending\\nlegacy_id\\n')

    def test_reject_local_playlists_and_out_of_trim_captions(self):
        playlist = self.root / 'unsafe.m3u8'
        playlist.write_text('#EXTM3U\\n#EXT-X-TARGETDURATION:4\\n#EXTINF:4,\\nhttps://invalid.invalid/example.ts\\n')
        self.assertTrue(self.review(self.save('bad', dict(self.plan, source=playlist.name))).report['errors'])
        self.plan['shots'][0]['trim'] = [0, 2]
        self.plan['overlays'] = [dict(start=5.5, end=7, text='outside')]
        self.assertTrue(self.review().report['errors'])
        self.plan['overlays'] = [dict(line_id='abc')]
        self.plan['speech'] = dict(lines=[dict(id='abc', target='sample')])
        self.assertFalse(self.review().report['errors'])
        self.assertFalse(self.fake.posts or self.fake.gets)

    def test_revised_batch_reports_lost_legacy_hit_and_extra_price(self):
        before = self.review()
        key = before.requests[1].key
        cache = self.root / '.chronoforge'
        cache.mkdir()
        old = cache / (key + '.mp4')
        old.write_bytes(self.video.read_bytes())
        first = self.review()
        self.assertEqual(first.requests[1].state, 'hit')
        self.authorize(first).generate(first.films[0], 'video', 0)
        old.rename(self.root / 'moved.mp4')
        self.assertTrue(self.review().report['blockers'])
        self.plan['shots'][0]['revision'] = 1
        revised = self.review(previous=first.report)
        self.assertFalse(revised.report['diff']['unchanged'])
        lost = revised.report['diff']['details'][first.requests[1].id]
        self.assertIn('cache_lost', lost['changes'])
        self.assertEqual((lost['impact'], lost['amount'], lost['currency']), ('create', '1.00', 'CNY'))
        self.assertEqual(revised.report['totals']['metaso:CNY']['estimate'], '2.00')
        with self.assertRaises(GateError):
            revised.authorize(first.approval, transport=self.fake)
        self.assertEqual(len(self.fake.posts), 1)

    def test_revised_batch_resumes_paid_id_from_previous_ledger(self):
        b = self.review()
        g = self.authorize(b)
        for i in range(2):
            output = g.generate(b.films[0], 'video', i)
        paid = self.review()
        for suffix in ('.mp4', '', '.sha256'):
            output.with_suffix(suffix).rename(self.root / ('moved' + suffix))
        self.plan['shots'][0]['revision'] = 1
        revised = self.review(previous=paid.report)
        self.assertEqual(revised.requests[1].state, 'resume')
        self.assertEqual(revised.report['totals']['metaso:CNY']['count'], 1)
        self.assertEqual(revised.report['diff']['details'][b.requests[1].id]['impact'], 'query/download')
        gate = self.authorize(revised)
        for i in range(2):
            gate.generate(revised.films[0], 'video', i)
        self.assertEqual(len(self.fake.posts), 3)
        self.assertEqual(len({p[-1] for p in self.fake.posts}), 3)
        self.assertTrue(self.fake.gets[-2].endswith('/t2'))

    def test_nonleading_film_keeps_local_recovery_evidence_when_split(self):
        one = self.save()
        directory = self.root / 'second'
        directory.mkdir()
        two = directory / 'other.json'
        two.write_text(one.read_text())
        b = self.review(one, two)
        out = self.authorize(b).generate(b.films[1], 'video', 1)
        for suffix in ('.mp4', '', '.sha256'):
            out.with_suffix(suffix).rename(self.root / ('copy' + suffix))
        split = self.review(two)
        self.assertEqual(split.requests[1].state, 'resume')
        self.authorize(split).generate(split.films[0], 'video', 1)
        self.assertEqual(len(self.fake.posts), 1)
        self.assertTrue(self.fake.gets[-2].endswith('/t1'))

    def test_editor_changes_and_redacted_image_prompt_show_impact(self):
        self.plan.update(images={'room': {'prompt': 'old room'}}, refs={'room': 'room'})
        b = self.review()
        self.plan['images']['room']['prompt'] = 'new room token=do-not-leak https://private.invalid/secret'
        self.plan['shots'][0]['actions'] = [dict(at=1.25, type='cut')]
        self.plan['protected_regions'] = [[.2, .3, .1, .3]]
        c = self.review(previous=b.report)
        self.assertNotIn('do-not-leak', json.dumps(c.report))
        self.assertNotIn('private.invalid', json.dumps(c.report))
        details = c.report['diff']['details']
        self.assertIn('new room', details[b.requests[0].id]['prompt_preview'])
        self.assertIn('image_prompt', details[b.requests[0].id]['changes'])
        self.assertIn('actions', details[b.requests[1].id]['changes'])
        self.assertIn('protected_regions', details[b.requests[2].id]['changes'])
        self.assertIn('dependency', details[b.requests[2].id]['changes'])
        self.plan['shots'][0]['actions'][0]['at'] = 2
        d = self.review(previous=c.report)
        self.assertEqual(d.report['diff']['changed'], [b.requests[1].id])
        self.assertTrue(d.report['diff']['details'][b.requests[1].id]['edit_only'])

    def test_refund_is_terminal_even_with_a_stale_task_log(self):
        b = self.review()
        g = self.authorize(b)
        with patch.object(self.fake, 'get', side_effect=TimeoutError):
            with self.assertRaises(GateError):
                g.generate(b.films[0], 'video', 0)
        req = b.requests[0]
        log = req.film.cache / req.key
        stale = log.read_bytes()
        b.reconcile(b.approval, req.id, state='refunded')
        log.write_bytes(stale)  # restoring an older cache must not reopen a closed job
        c = self.review()
        self.assertEqual(c.requests[0].state, 'refunded')
        with self.assertRaises(GateError):
            self.authorize(c).generate(c.films[0], 'video', 0)
        self.assertEqual(g.summary()['accounts']['metaso:CNY']['refunded'], '1.00')
        self.assertEqual(g.summary()['accounts']['metaso:CNY']['charged'], '0')
        self.plan['shots'][1]['revision'] = 1
        d = self.review()
        self.assertEqual(d.requests[0].state, 'refunded')
        self.assertTrue(d.report['blockers'])
        self.assertEqual((len(self.fake.posts), len(self.fake.gets)), (1, 0))

    def test_abandoned_reservation_before_pending_is_reconcilable(self):
        b = self.review()
        gate = self.authorize(b)
        with patch('scripts.gate.runtime._record', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                gate.generate(b.films[0], 'video', 0)
        # Simulate hard process death before the exception handler for the other job.
        with _transaction(b) as state:
            _reserve(state, b.requests[1], b.requests[1].key, max_creates=2, budgets=POLICY['budgets'])
        before = b.ledger.read_bytes()
        c = self.review()
        self.assertEqual(before, b.ledger.read_bytes(), 'preflight is read-only')
        self.assertEqual([r.state for r in c.requests], ['uncertain', 'uncertain'])
        self.assertFalse(c.report['services']['metaso']['outbound'])
        self.assertFalse(c.report['totals'])
        self.assertEqual(c.report['usage']['accounts']['metaso:CNY']['uncertain'], '2.00')
        g = self.authorize(c)
        self.assertEqual(g.summary()['accounts']['metaso:CNY']['reserved'], '0')
        for i in range(2):
            with self.assertRaises(GateError):
                g.generate(c.films[0], 'video', i)
        self.assertFalse(self.fake.posts or self.fake.gets)
        c.reconcile(c.approval, c.requests[0].id, state='refunded')
        c.reconcile(c.approval, c.requests[1].id, state='known', task_id='existing')
        self.fake.registered['existing'] = 'MiniMax-H3'
        d = self.review()
        self.authorize(d).generate(d.films[0], 'video', 1)
        self.assertFalse(self.fake.posts)
        self.assertTrue(self.fake.gets[0].endswith('/existing'))

    def test_in_run_mutation_before_post(self):
        b = self.review()
        g = self.authorize(b)
        g.generate(b.films[0], 'video', 0)
        self.plan['shots'][1]['revision'] = 1
        self.save()
        with self.assertRaises(GateError):
            g.generate(b.films[0], 'video', 1)
        self.assertEqual(len(self.fake.posts), 1)

    def _published(self):
        # Use the real production and editing code to create all ownership evidence.
        from scripts import remake
        import scripts.edit.assembly as cf_edit
        from contextlib import closing
        original = fixture(self.root, 'source.mp4', '-f', 'lavfi', '-i', 'color=blue:s=180x320:d=4:r=10',
                           '-c:v', 'libx264', '-pix_fmt', 'yuv420p')
        generated = fixture(self.root, 'generated.mp4', '-f', 'lavfi', '-i', 'color=red:s=180x320:d=4:r=10',
                            '-c:v', 'libx264', '-pix_fmt', 'yuv420p')
        self.fake.media = {**self.media, 'MiniMax-H3': generated.read_bytes()}
        self.plan = dict(source=original.name, speech=dict(mode='none'), source_has_music=False,
                         source_has_subtitles=False, shots=[dict(end=4, prompt='cup on table')])
        path = self.save()
        with patch('scripts.speech.transcribe.asr_ready', return_value=True), patch('scripts.speech.transcribe._recognize',
                return_value={'language': 'en', 'segments': []}), closing(remake.preflight([path], POLICY)) as b:
            result = remake.execute(b, b.approval, transport=self.fake)
            self.assertEqual(result['films'][str(path)]['status'], 'pass', result)
            self.assertEqual(remake.recut(path)['status'], 'pass')
        output = path.with_suffix('.mp4')
        self.assertTrue((self.root / '.chronoforge' / output.name).is_symlink())
        self.assertEqual(len(self.fake.posts), 1)
        manifest = cf_edit.manifest_path(path)
        self.assertEqual(json.loads(manifest.read_text())['output_sha256'], hashlib.sha256(output.read_bytes()).hexdigest())
        self.plan['shots'][0]['revision'] = 1
        self.save()
        return path, manifest, output

    def test_missing_manifest_replaced_by_valid_external_mp4_blocks_all_stages(self):
        from scripts import remake
        from contextlib import closing
        path, manifest, output = self._published()
        with closing(remake.preflight([path], POLICY)) as approved:
            g = self.authorize(approved)
            aside = self.root / 'aside.json'
            manifest.rename(aside)
            output.write_bytes(self.video.read_bytes())
            expected = hashlib.sha256(output.read_bytes()).hexdigest()
            with closing(remake.preflight([path], POLICY)) as blocked:
                self.assertTrue(blocked.report['errors'], 'A marker alone is not ownership evidence')
                self.assertIsNone(blocked.approval)
                self.assertRegex(str(blocked.report['errors']), r'(?i)restore|move .*aside|choose another')
                with self.assertRaises(GateError):
                    blocked.authorize(approved.approval, transport=self.fake)
            with self.assertRaisesRegex(GateError, r'(?i)restore|move .*aside|choose another'):
                approved.authorize(approved.approval, transport=self.fake)
            with self.assertRaisesRegex(GateError, r'(?i)restore|move .*aside|choose another'):
                g.generate(approved.films[0], 'video', 0)
            self.assertFalse(manifest.exists())
            self.assertTrue(aside.is_file())
            self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(), expected)
            self.assertEqual(len(self.fake.posts), 1)
            self.assertFalse(g.summary()['jobs'])

    def test_corrupt_or_mismatched_manifest_never_claims_existing_output(self):
        path, manifest, output = self._published()
        raw = manifest.read_bytes()
        published = output.read_bytes()
        duplicate = b'{"output_sha256":"wrong",' + raw.lstrip()[1:]
        for broken in (b'{', b'{}', b'null', b'[]', duplicate,
                       json.dumps({**json.loads(raw), 'segments': []}).encode(),
                       json.dumps({**json.loads(raw), 'output_sha256': '0'*64}).encode()):
            with self.subTest(broken=broken[:12]):
                manifest.write_bytes(broken)
                b = self.review(path)
                self.assertTrue(b.report['errors'])
                self.assertRegex(str(b.report['errors']), r'(?i)restore|move .*aside|choose another')
                self.assertEqual(manifest.read_bytes(), broken)
                self.assertEqual(output.read_bytes(), published)
        manifest.write_bytes(raw)
        output.write_bytes(self.video.read_bytes())
        mismatch = self.review(path)
        self.assertTrue(mismatch.report['errors'])
        self.assertEqual(output.read_bytes(), self.video.read_bytes())
        self.assertEqual(len(self.fake.posts), 1)
        # The user can restore the matching pair; no re-adoption or cache deletion required.
        output.write_bytes(published)
        self.assertFalse(self.review(path).report['errors'])

    def test_retry_after_holds_across_newly_approved_revisions(self):
        self.fake.next_status = 429
        b = self.review()
        with self.assertRaises(GateError):
            self.authorize(b).generate(b.films[0], 'video', 0)
        self.plan['shots'][0]['revision'] = 1
        c = self.review()
        self.assertTrue(any('Retry-After' in msg for msg in c.report['blockers']))
        with self.assertRaises(GateError):
            c.authorize(c.approval, transport=self.fake)
        self.assertEqual(len(self.fake.posts), 1)

    def test_voice_anchor_is_pinned_and_foreign_override_refused(self):
        self.plan['shots'][1]['voice_anchor'] = 0
        b = self.review()
        g = self.authorize(b)
        with self.assertRaises(GateError):
            g.generate(b.films[0], 'video', 1)
        g.generate(b.films[0], 'video', 0)
        with self.assertRaises(GateError):
            g.generate(b.films[0], 'video', 1, voice=self.audio)
        g.generate(b.films[0], 'video', 1)
        self.assertEqual(len(self.fake.posts), 2)
        payload = json.loads(self.fake.posts[-1][2])
        self.assertEqual(payload['content'][-1]['role'], 'reference_audio')
        c = self.review()
        self.assertEqual(b.approval, c.approval)
        self.assertEqual(c.requests[1].state, 'hit')


if __name__ == '__main__':
    unittest.main()
