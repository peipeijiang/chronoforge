"""Run with python3 -B -m unittest discover -s tests -p 'test_integration*'.
Everything (including media) is local and temporary. No real API client or ASR.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import scripts.speech.transcribe as cf_speech
from scripts import remake


POLICY = {
    'prices': {name: dict(currency='USD', unit_price='1')
               for name in ('MiniMax-H3', 'tt-image-2.6', 'suno-v6')},
    'budgets': {'metaso:USD': '8', 'updrama:USD': '2'},
    'limits': {'metaso': 2, 'updrama': 1}, 'max_creates': 10,
}


class Response:
    status_code = 200

    def __init__(self, value=None, content=None):
        self.value = value
        self.content = content

    def json(self):
        return self.value


class Provider:
    def __init__(self, root):
        self.root = root
        self.posts = []
        self.lock = threading.Lock()
        self.uncertain = False
        self.failed = False
        self.media = 'take.mp4'

    def post(self, url, data, headers, **kw):
        with self.lock:
            assert headers.get('Idempotency-Key')
            self.posts.append(json.loads(data))
            number = len(self.posts)
        if self.uncertain:
            raise TimeoutError('simulated lost receipt')
        return Response({'data': {'task_id': 'id' + str(number)}})

    def get(self, url, **kw):
        if url.startswith('https://fixture.invalid/'):
            assert 'headers' not in kw
            return Response(content=(self.root / url.rsplit('/', 1)[-1]).read_bytes())
        index = int(url.rsplit('id', 1)[1]) - 1
        model = self.posts[index]['model']
        base = 'https://fixture.invalid/'
        if model == 'MiniMax-H3':
            return Response({'task': {'status': 'failed' if self.failed else 'succeeded',
                                      'content': {'url': base + self.media}}})
        return Response({'state': 'success', 'result_url': base + ('room.png' if model == 'tt-image-2.6' else 'score.mp3')})


def ff(*args):
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', *map(str, args)], check=True)


def asr(path, language=None):
    return {'language': 'en', 'segments': []}


class Entry(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.provider = Provider(self.root)
        stack.enter_context(patch.dict(sys.modules, requests=self.provider))
        stack.enter_context(patch.object(socket.socket, 'connect', side_effect=AssertionError('network forbidden')))
        stack.enter_context(patch.dict(os.environ, METASO_API_KEY='fake-test', UPDRAMA_API_KEY='fake-test'))
        stack.enter_context(patch.object(cf_speech, 'asr_ready', return_value=True))
        stack.enter_context(patch.object(cf_speech, '_recognize', side_effect=asr))
        self.policy = self.write('policy.json', POLICY)
        self.raw = {'source': 'original.mp4', 'speech': {'mode': 'none'}, 'source_has_music': False,
                    'source_has_subtitles': False, 'shots': [{'end': 4, 'prompt': 'cup on table'}]}
        self.path = self.write('take-plan.json', self.raw)
        self.output = self.path.with_suffix('.mp4')
        self.video('original.mp4', 'blue', 4)
        self.video('take.mp4', 'red', 4)

    def video(self, name, color, duration, sound=None):
        audio = ['-f', 'lavfi', '-i', sound, '-c:a', 'aac'] if sound else []
        ff('-f', 'lavfi', '-i', f'color=c={color}:s=180x320:d={duration}:r=10', *audio,
           '-t', duration, '-c:v', 'libx264', '-pix_fmt', 'yuv420p', self.root / name)

    def write(self, name, data):
        path = self.root / name
        path.write_text(json.dumps(data), encoding='utf-8')
        return path

    def call(self, *args, status=0):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = remake.main(list(map(str, args)))
        self.assertEqual(status, code, stream.getvalue())
        return json.loads(stream.getvalue())

    def pre(self, *extra):
        return self.call(self.path, '--policy', self.policy, *extra)

    def run_batch(self, report, *extra, status=0):
        return self.call(self.path, '--policy', self.policy, '--run', '--approve', report['fingerprint'],
                         *extra, status=status)

    def test_legacy_unknown_and_bare_run_fail_closed(self):
        self.raw.pop('speech')
        self.raw.pop('source_has_music')
        self.write(self.path.name, self.raw)
        report = self.pre()
        self.assertTrue(report['blockers'])
        self.assertNotIn('fake-test', json.dumps(report))
        with self.assertRaisesRegex(ValueError, 'Blocked preflight'):
            self.run_batch(report)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.call(self.path, '--run')
        self.assertFalse(self.provider.posts)
        self.assertFalse((self.root / '.chronoforge').exists())

    def test_offline_migrate_legacy_complete_hits_only(self):
        old = self.write('legacy.json', {k: v for k, v in self.raw.items() if k not in (
            'speech', 'source_has_music', 'source_has_subtitles')})
        with self.assertRaisesRegex(ValueError, 'requires every exact'):
            self.call('--adopt-cache', old, self.path)
        req = self.call(old)['requests'][0]
        cache = self.root / '.chronoforge'
        (cache / (req['cache'] + '.mp4')).write_bytes((self.root / 'take.mp4').read_bytes())
        self.call('--adopt-cache', old, self.path)
        self.call('--recut', self.path)
        self.assertTrue(self.output.exists())
        self.raw['shots'][0]['revision'] = 1
        self.write(self.path.name, self.raw)
        with self.assertRaisesRegex(ValueError, 'cannot change production inputs'):
            self.call('--adopt-cache', old, self.path)
        self.assertFalse(self.provider.posts)

    def test_batch_reprice_diff_cache_local_recut_and_template(self):
        second = self.write('second.json', {**self.raw, 'shots': [{'end': 4, 'prompt': 'raise cup'}]})
        first = self.root / 'first.json'
        report = self.call(self.path, second, '--policy', self.policy, '--report', first)
        self.assertFalse(report['blockers'])
        self.assertEqual([], self.provider.posts)
        changed = self.write('more.json', {**POLICY, 'prices': {**POLICY['prices'],
                             'MiniMax-H3': dict(currency='USD', unit_price='2')}})
        with self.assertRaises(ValueError):
            self.call(self.path, second, '--run', '--approve', report['fingerprint'], '--policy', changed)
        self.assertEqual([], self.provider.posts)
        args = [self.path, second, '--policy', self.policy, '--run', '--approve', report['fingerprint']]
        self.call(*args)
        self.assertEqual(len(self.provider.posts), 2)
        self.call(*args)
        self.assertEqual(len(self.provider.posts), 2)
        self.assertTrue(self.output.exists())
        self.raw['shots'][0]['revision'] = 1
        self.write(self.path.name, self.raw)
        revised = self.call(self.path, second, '--policy', self.policy, '--previous', first)
        self.assertEqual(len(revised['diff']['changed']), 1)
        self.assertEqual(len(revised['diff']['unchanged']), 1)
        with self.assertRaises(ValueError):
            self.call(*args)
        self.call(self.path, second, '--policy', self.policy, '--run', '--approve', revised['fingerprint'])
        self.assertEqual(len(self.provider.posts), 3)
        template = self.root / 'shape.json'
        self.call('--template', self.path, '--out', template)
        self.assertNotIn('original.mp4', template.read_text())
        self.call('--apply', template, self.path, '--out', self.root / 'bound.json')
        self.raw['shots'][0]['trim'] = [0, 3]
        self.write(self.path.name, self.raw)
        (self.root / 'original.mp4').rename(self.root / 'moved.mp4')
        with patch.dict(os.environ, METASO_API_KEY='', UPDRAMA_API_KEY='', LK888_API_KEY=''):
            self.call('--recut', self.path)
            self.call('--compare', self.path)
        self.assertEqual(len(self.provider.posts), 3)
        duration = subprocess.check_output(['ffprobe', '-v', 'error', '-of', 'csv=p=0',
                                            '-show_entries', 'format=duration', self.output])
        self.assertAlmostEqual(float(duration), 3, delta=.06)

    def test_images_and_music_cannot_skip_budget_or_qc(self):
        ff('-f', 'lavfi', '-i', 'color=green:s=90x160', '-frames:v', '1', self.root / 'room.png')
        ff('-f', 'lavfi', '-i', 'sine=f=333:d=4', self.root / 'score.mp3')
        self.raw.update(images={'room': {'prompt': 'empty room'}}, refs={'room': 'room'},
                        source_has_music=True, music='instrumental')
        self.write(self.path.name, self.raw)
        denied = self.write('low.json', {**POLICY, 'budgets': {'metaso:USD': '8', 'updrama:USD': '1'}})
        report = self.call(self.path, '--policy', denied)
        self.assertTrue(report['blockers'])
        with self.assertRaises(ValueError):
            self.call(self.path, '--policy', denied, '--run', '--approve', report['fingerprint'])
        self.assertFalse(self.provider.posts)
        report = self.pre()
        self.run_batch(report)
        self.assertCountEqual([x['model'] for x in self.provider.posts], list(POLICY['prices']))
        self.run_batch(report)
        self.assertEqual(len(self.provider.posts), 3)

    def test_uncertain_submission_local_reconciliation_never_reposts(self):
        report = self.pre()
        self.provider.uncertain = True
        result = self.run_batch(report, status=1)
        self.assertIn('uncertain', json.dumps(result))
        self.assertEqual(len(self.provider.posts), 1)
        self.call(self.path, '--policy', self.policy, '--reconcile', report['requests'][0]['id'],
                  '--state', 'known', '--task-id', 'id1', '--approve', report['fingerprint'])
        self.run_batch(report)
        self.assertEqual(len(self.provider.posts), 1)

    def test_refund_is_final_and_external_edit_blocks_retake(self):
        report = self.pre()
        with patch.object(self.provider, 'get', side_effect=TimeoutError):
            self.run_batch(report, status=1)
        self.call(self.path, '--policy', self.policy, '--reconcile', report['requests'][0]['id'],
                  '--state', 'refunded', '--approve', report['fingerprint'])
        self.raw['shots'][0]['actions'] = [{'at': 2, 'type': 'cut'}]
        self.write(self.path.name, self.raw)
        old = self.write('prior.json', report)
        revised = self.pre('--previous', old)
        self.assertEqual(revised['requests'][0]['state'], 'refunded')
        self.assertIn('actions', revised['diff']['details'][report['requests'][0]['id']]['changes'])
        with patch.object(self.provider, 'get', side_effect=AssertionError('refund must not query')) as get:
            with self.assertRaises(ValueError):
                self.run_batch(revised)
            get.assert_not_called()
        self.assertEqual(len(self.provider.posts), 1)
        self.raw['shots'][0]['revision'] = 1
        self.write(self.path.name, self.raw)
        self.run_batch(self.pre())
        self.output.write_bytes(b'external edit to synthetic fixture')
        self.raw['shots'][0]['revision'] = 2
        self.write(self.path.name, self.raw)
        blocked = self.call(self.path, '--policy', self.policy, status=1)
        self.assertIn('outside the editor', ' '.join(blocked['errors']))
        self.assertEqual(len(self.provider.posts), 2)

    def test_mutation_during_submission_cannot_relabel_published_takes(self):
        report = self.pre()
        post = self.provider.post

        def change(*args, **kwargs):
            self.write(self.path.name, {**self.raw, 'style': 'changed in flight'})
            return post(*args, **kwargs)

        with patch.object(self.provider, 'post', side_effect=change):
            result = self.run_batch(report, status=1)
        self.assertIn('changed after review', json.dumps(result))
        self.assertFalse(self.output.exists())
        self.assertEqual(len(self.provider.posts), 1)

    def test_provider_failure_is_not_a_paid_retry(self):
        report = self.pre()
        self.provider.failed = True
        self.run_batch(report, status=1)
        try:
            self.run_batch(report, status=1)
        except ValueError as exc:
            self.assertRegex(str(exc), 'reconcile|[Bb]locked|[Uu]nresolved')
        self.assertEqual(len(self.provider.posts), 1)
        self.assertFalse(self.output.exists())

    def dialogue(self):
        self.video('long.mp4', 'gray', 8, 'sine=d=8')
        self.raw.update(source='long.mp4', shots=[{'end': 4, 'prompt': 'open'}, {'end': 8, 'prompt': 'close'}],
                        speech={'mode': 'dialogue', 'lines': [dict(id=str(i), role='host', mode='onscreen',
                            start=.5+i*4, end=1.5+i*4, original='hello', target='hello', evidence='greeting')
                            for i in range(2)]})
        self.write(self.path.name, self.raw)

    def test_silent_anchor_blocks_dependants_no_paid_retry(self):
        self.dialogue()
        self.raw['shots'][1]['voice'] = None
        self.raw['speech']['lines'][1]['mode'] = 'offscreen'
        self.write(self.path.name, self.raw)
        report = self.pre()
        self.assertEqual(report['timelines'][0]['segments'][1]['anchor'], 0)
        self.run_batch(report, status=1)
        self.run_batch(report, status=1)
        self.assertEqual(len(self.provider.posts), 1)
        self.assertFalse(self.output.exists())
        issue = remake.read(self.root / '.chronoforge/take-plan.qc/1.json')
        self.assertEqual(issue['report']['status'], 'fail')
        with self.assertRaises(ValueError):
            self.call('--review', '1', self.path, '--decision', 'pass', '--reviewer', 'test', '--notes', 'no override')

    def test_review_rejection_remains_blocked_and_no_resubmission(self):
        self.dialogue()
        self.video('missing.mp4', 'red', 4, 'sine=d=4')
        self.provider.media = 'missing.mp4'
        report = self.pre()
        self.run_batch(report, status=1)
        self.call('--review', '1', self.path, '--decision', 'fail', '--reviewer', 'synthetic', '--notes', 'missing line')
        self.run_batch(report, status=1)
        self.assertEqual(len(self.provider.posts), 1)
        self.assertEqual(remake.read(self.root / '.chronoforge/take-plan.qc/1.json')['report']['status'], 'fail')
        self.assertFalse(self.output.exists())

    def test_dialogue_example_and_draft_are_local(self):
        sample = Path(__file__).parent.parent / 'examples' / 'dialogue.json'
        raw = remake.read(sample)
        self.video('ref12.mp4', 'gray', 12, 'sine=d=12')
        raw['source'] = 'ref12.mp4'
        for name in ('window.jpg', 'cup.jpg'):
            ff('-f', 'lavfi', '-i', 'color=green:s=90x160', '-frames:v', '1', self.root / name)
        self.write(self.path.name, raw)
        review = self.pre()
        self.assertFalse(review['blockers'])
        self.assertEqual(len(review['requests']), 4)
        self.call('--transcribe', self.root / raw['source'], '--out', self.root / 'draft.json')
        self.assertEqual(remake.read(self.root / 'draft.json')['mode'], 'unknown')
        self.call('--sample', self.root / raw['source'], '--end', 3, '--out', self.root / 'voice.wav')
        self.assertTrue((self.root / 'voice.wav').is_file())
        self.assertFalse(self.provider.posts)

    def test_real_background_cannot_be_replaced_by_digital_silence(self):
        self.video('room.mp4', 'gray', 4, 'sine=d=4')
        self.video('silent.mp4', 'gray', 4, 'anullsrc')
        self.raw.update(source='room.mp4')
        self.write(self.path.name, self.raw)
        self.provider.media = 'silent.mp4'
        report = self.pre()
        self.run_batch(report, status=1)
        self.assertEqual(remake.read(self.root / '.chronoforge/take-plan.qc/1.json')['report']['status'], 'fail')
        self.assertFalse(self.output.exists())
        self.assertEqual(len(self.provider.posts), 1)

    def test_fresh_timing_invalidates_clip_and_final_even_when_issues_match(self):
        self.video('tone.mp4', 'gray', 4, 'sine=d=4')
        self.raw.update(source='tone.mp4', speech={'mode': 'dialogue', 'lines': [
            dict(id='A', role='host', mode='offscreen', start=.5, end=1.5, original='hello',
                 target='hello', evidence='greeting')]})
        self.write(self.path.name, self.raw)
        self.provider.media = 'tone.mp4'
        report = self.pre()
        starts = {'1': .50, 'final': .50}
        folder = self.root / '.chronoforge/take-plan.qc'

        def hear(path):
            start = starts['1' if len(path.stem) == 64 else 'final']
            return {'language': 'en', 'segments': [dict(text='hello', start=start, end=1.5,
                    words=[dict(word='hello', start=start, end=1.5, probability=.98)])]}

        def accept(label):
            self.call('--review', label, self.path, '--decision', 'pass', '--reviewer', 'synthetic', '--notes', 'mock')

        with patch.object(cf_speech, '_recognize', side_effect=hear):
            for label in ('1', 'final'):
                self.run_batch(report, status=1)
                accept(label)
            self.run_batch(report)
            prior = self.output.read_bytes()
            preview = Path(remake.read(folder / 'final.json')['report']['path'])
            self.assertTrue(preview.is_file())
            self.assertFalse(self.output.samefile(preview))
            # A previous-version receipt or an incomplete record cannot sign a new review.
            stale = remake.read(folder / '1.json')
            stale['report'].pop('words')
            self.write(folder / '1.json', stale)
            with self.assertRaises(remake.ReviewBlocked):
                self.call('--recut', self.path)
            self.assertEqual(remake.read(folder / '1.json')['report']['status'], 'review')
            accept('1')
            with self.assertRaises(remake.ReviewBlocked):
                self.call('--recut', self.path)
            accept('final')
            # The audio, transcript, score and diagnostic list are all unchanged.
            for label in ('final', '1'):
                before = remake.read(folder / (label + '.json'))
                starts[label] = .84
                with self.assertRaises(remake.ReviewBlocked):
                    self.call('--recut', self.path)
                after = remake.read(folder / (label + '.json'))
                self.assertEqual(after['report']['issues'], before['report']['issues'])
                self.assertEqual(after['report']['sha256'], before['report']['sha256'])
                self.assertEqual(after['report']['lines'][0]['actual_start'], .84)
                self.assertNotEqual(after['identity'], before['identity'])
                self.assertEqual(after['report']['status'], 'review')
                self.assertNotIn('manual', after['report'])
                self.assertEqual(self.output.read_bytes(), prior)
                accept(label)
            with self.assertRaises(remake.ReviewBlocked):
                self.call('--recut', self.path)  # final binds the fresh segment evidence too
            accept('final')
            self.call('--recut', self.path)
            self.assertEqual(len(self.provider.posts), 1)

    def test_manual_review_anchor_then_final_and_changed_trim(self):
        self.dialogue()
        self.raw.update(source_has_subtitles=True, overlays=[{'line_id': '0'}])
        self.write(self.path.name, self.raw)
        self.video('speech.mp4', 'red', 4, 'sine=d=4')
        self.provider.media = 'speech.mp4'
        report = self.pre()

        def words(path):
            count = 2 if not str(path).startswith(str(self.root / '.chronoforge') + '/') or len(path.stem) != 64 else 1
            return {'language': 'en', 'segments': [dict(start=i*4+.5, end=i*4+1.5, text='hello',
                    words=[dict(word='hello', start=i*4+.5, end=i*4+1.5, probability=.99)]) for i in range(count)]}

        with patch.object(cf_speech, '_recognize', side_effect=words):
            for label, expected in [('1', 1), ('2', 2), ('final', 2)]:
                self.run_batch(report, status=1)
                self.assertEqual(len(self.provider.posts), expected)
                self.assertFalse(self.output.exists())
                self.call('--review', label, self.path, '--decision', 'pass', '--reviewer', 'synthetic', '--notes', 'mock only')
            self.assertIn('reference_audio', json.dumps(self.provider.posts[1]))
            self.run_batch(report)
            prior = self.output.read_bytes()
            self.raw['shots'][0]['trim'] = [2, 4]
            self.write(self.path.name, self.raw)
            with self.assertRaises(remake.ReviewBlocked):
                self.call('--recut', self.path)
            self.assertEqual(prior, self.output.read_bytes())
            self.assertEqual(len(self.provider.posts), 2)
