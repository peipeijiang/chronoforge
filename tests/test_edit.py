"""Offline FFmpeg fixtures. No production credentials, providers or user media."""
import array
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import scripts.edit.assembly as edit
from scripts.gate.media import file_hash


def ff(*args):
    subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', *map(str, args)], check=True)


def clip(dest, length=2, color='red', tone='440'):
    args = ['-f', 'lavfi', '-i', f'color={color}:s=180x320:r=25:d={length}']
    if tone:
        audio = f'sine=frequency={tone}:sample_rate=48000:duration={length}' if tone != 'silent' else f'anullsrc=d={length}'
        args += ['-f', 'lavfi', '-i', audio, '-c:a', 'aac']
    ff(*args, '-c:v', 'libx264', '-pix_fmt', 'yuv420p', dest)


def amplitude(path, hz):
    result = subprocess.check_output(['ffmpeg', '-v', 'error', '-i', str(path), '-t', '1',
                                      '-map', '0:a:0', '-ac', '1', '-ar', '8000', '-f', 's16le', '-'])
    samples = array.array('h', result)
    return abs(sum(x * math.sin(2*math.pi*hz*i/8000) for i, x in enumerate(samples)))/len(samples)


class TemplateTests(unittest.TestCase):
    def test_legacy_48s_and_privacy(self):
        old = json.loads((Path(__file__).parent.parent/'examples/48s.json').read_text())
        template = edit.make_template(old)
        self.assertEqual(edit.apply_template(template, old), old)
        private = dict(source='client-id.mp4', style='client-id', market='client-id',
                       refs={'client-id': 'client-id.png'}, voice='client-id.wav',
                       shots=[dict(prompt='client-id', end=5, actions=[dict(at=.6, type='cut', label='client-id')])],
                       overlays=[dict(line_id='client-id', text='client-id')],
                       speech=dict(roles={'client-id': {'voice': 'client-id.wav'}},
                                   lines=[dict(id='client-id', role='client-id', start=.2, end=2.2,
                                               mode='onscreen', target='client-id', original='client-id')]))
        skeleton = edit.make_template(private)
        self.assertNotIn('client-id', json.dumps(skeleton))
        skeleton['shots'][0]['voice'] = 'client-id.wav'
        skeleton['lines'][0]['original'] = 'client-id'
        markets = []
        for market, target in [('MX', 'Hola'), ('JP', 'おはよう')]:
            bindings = dict(source='new.mp4', market=market, refs={'product': market+'.jpg'},
                            shots=[dict(prompt='turn '+market)], overlays=[{}],
                            speech=dict(lines=[dict(target=target, original='new', evidence='approved')]))
            bound = edit.apply_template(skeleton, bindings)
            self.assertEqual(bound['shots'][0]['end'], 5)
            self.assertEqual(bound['shots'][0]['actions'], [{'at': .6, 'type': 'cut'}])
            self.assertEqual(bound['speech']['lines'][0]['role'], 'role1')
            self.assertEqual(bound['overlays'][0]['line_id'], 'L1')
            self.assertNotIn('client-id', json.dumps(bound))
            self.assertNotIn('end', bindings['shots'][0])
            markets.append(bound)
        self.assertNotEqual(markets[0]['refs'], markets[1]['refs'])


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'needs local FFmpeg')
class EditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.library = Path(cls.tmp.name)
        clip(cls.library/'source.mp4', 4, 'green')
        clip(cls.library/'a.mp4', 2.4)
        clip(cls.library/'b.mp4', 2.4, 'blue', '550')
        clip(cls.library/'silent.mp4', tone='silent')
        clip(cls.library/'absent.mp4', tone=None)
        ff('-f', 'lavfi', '-i', 'sine=frequency=880:duration=0.75', cls.library/'music.wav')

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        root = tempfile.TemporaryDirectory(prefix='edit-含 空格-')
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        for asset in self.library.iterdir():
            shutil.copy(asset, self.root)
        self.path = self.root/'plan.json'
        self.a, self.b = self.root/'a.mp4', self.root/'b.mp4'
        self.clips = [(self.a, 2), (self.b, 2)]
        self.plan = dict(source='source.mp4', shots=[dict(end=2, prompt='open'), dict(end=4, prompt='close')])
        self.write()

    def write(self):
        self.path.write_text(json.dumps(self.plan, ensure_ascii=False))

    def manifest(self):
        return json.loads(edit.manifest_path(self.path).read_text())

    def test_old_plan_recut_unplugged_and_missing(self):
        self.plan.update(music='instrumental', overlays=[dict(start=.3, end=1, text='¿Ya viste esto?',
                         pop=True, style={'top': '18%', 'color': '#ffda32'})])
        self.plan['shots'][0]['actions'] = [{'at': .8, 'type': 'cut', 'label': 'lid'}]
        self.write()
        edit.validate(self.path, self.plan)
        result = edit.finish(self.path, self.clips, self.root/'music.wav')
        sha = file_hash(result)
        self.assertGreater(amplitude(result, 440), 400)
        self.assertGreater(amplitude(result, 880), 10)
        self.assertEqual(self.manifest()['segments'][0]['actions'][0]['timeline_time'], .8)
        report = edit.compare(self.path)
        self.assertEqual(report['source_status'], 'measured')
        self.assertEqual(report['fps_delta'], 5)
        self.assertEqual(report['duration_delta'], 0)
        self.assertEqual(len(report['cuts']), 2)
        for cut in report['cuts']:
            self.assertGreater((edit.report_path(self.path).parent/cut['image']).stat().st_size, 0)
        self.assertIn('voice_identity_accent_and_timbre', report['manual'])
        (self.root/'source.mp4').unlink()
        with patch.dict(os.environ, {'PATH': os.environ['PATH']}, clear=True), \
             patch('socket.socket.connect', side_effect=AssertionError('attempted network connection')):
            self.assertEqual(file_hash(edit.recut(self.path)), sha)
            self.plan['overlays'][0]['text'] = '改字幕'
            self.plan['music_volume'] = .1
            self.plan['shots'][1]['trim'] = [.1, 2.2]
            self.write()
            self.assertNotEqual(file_hash(edit.recut(self.path)), sha)
            report = edit.compare(self.path)
            self.assertEqual(report['source_status'], 'missing')
            self.assertIsNone(report['fps_delta'])
            self.assertIn('source_frames', report['unmeasured'])
            self.assertAlmostEqual(report['output']['duration'], 4.1, places=2)
            self.assertTrue(report['output']['audio'])
            self.assertEqual(self.manifest()['revision'], 3)
            old_hash = file_hash(result)
            self.b.unlink()
            with self.assertRaisesRegex(ValueError, 'Missing'):
                edit.recut(self.path)
            self.b.write_bytes(b'corrupt')
            with self.assertRaisesRegex(ValueError, 'hash mismatch'):
                edit.recut(self.path)
            self.assertEqual(file_hash(result), old_hash)

    def test_measured_subtitles_and_cut_guard(self):
        self.plan['shots'][0]['trim'] = [.1, 2.1]
        self.plan.update(source_has_subtitles=True, speech=dict(mode='dialogue',
                         lines=[dict(id='L1', start=.1, end=1.1, target='Click')]), overlays=[dict(line_id='L1')])
        self.write()
        speech = [dict(status='pass', sha256=file_hash(self.a), lines=[dict(id='L1', text='Click',
                      actual_start=.4, actual_end=1.4)]), {}]
        def verify(path, rows):
            self.assertEqual((rows[0]['start'], rows[0]['end']), (.3, 1.3))
            self.assertTrue(rows[0]['bbox'])
            return dict(status='pass', sha256=file_hash(path), asr='measured',
                        lines=[dict(id='L1', text='Click', actual_start=.32, actual_end=1.3)])
        edit.validate(self.path, self.plan)
        result = edit.finish(self.path, self.clips, speech=speech, verify=verify)
        self.assertEqual(edit.compare(self.path)['overlays'][0]['final_sync_delta'], [-.02, 0])
        sha = file_hash(result)
        self.plan['shots'][0]['trim'] = [0, 1.25]
        self.write()
        with self.assertRaisesRegex(ValueError, 'cuts speech'):
            edit.recut(self.path)
        self.assertEqual(file_hash(result), sha)
        self.plan['shots'][0]['trim'] = [0, 2]
        self.write()
        for bad, error in [('silent.mp4', 'Silent dialogue'), ('absent.mp4', 'Missing original audio')]:
            media = self.root/bad
            speech[0]['sha256'] = file_hash(media)
            with self.assertRaisesRegex(ValueError, error):
                edit.finish(self.path, [(media, 2), self.clips[1]], speech=speech)
        self.assertEqual(file_hash(result), sha)

    def test_local_music_and_rollback(self):
        self.plan.update(music_file='music.wav', source_has_music=True)
        self.write()
        with self.assertRaisesRegex(ValueError, 'Final verification'):
            edit.finish(self.path, self.clips, verify=lambda p, rows: {'status': 'fail'})
        self.assertFalse(self.path.with_suffix('.mp4').exists())
        self.assertEqual(edit.locked(self.path)[1], self.root/'music.wav')
        output = edit.recut(self.path)
        sha, old = file_hash(output), self.manifest()
        self.plan.pop('music_file')
        self.plan['music'] = None
        self.write()
        def reject(path, overlays):
            raise ValueError('Needs review')
        with self.assertRaisesRegex(ValueError, 'Needs review'):
            edit.recut(self.path, verify=reject)
        self.assertEqual(self.manifest(), old)
        self.assertEqual(sha, file_hash(output))
        edit.recut(self.path)
        self.assertGreater(amplitude(output, 440), 400)
        self.assertLess(amplitude(output, 880), 5)
        self.plan['shots'][0]['prompt'] = 'another product'
        self.write()
        with self.assertRaisesRegex(ValueError, 'Production inputs'):
            edit.recut(self.path)

    def test_verified_silent_source_and_tampered_output(self):
        self.plan.update(source='absent.mp4', speech={'mode': 'none'},
                         shots=[dict(end=2, prompt='silent closeup')])
        self.write()
        with self.assertRaisesRegex(ValueError, 'Invalid clip'):
            edit.finish(self.path, [(self.root/'music.wav', 2)])
        silent = self.root/'local silent.mp4'
        shutil.copy(self.root/'absent.mp4', silent)
        output = edit.finish(self.path, [(silent, 2)])
        self.assertFalse(edit.compare(self.path)['output']['audio'])
        (self.root/'absent.mp4').unlink()
        edit.recut(self.path)
        shutil.copy(self.a, output)
        with self.assertRaisesRegex(ValueError, 'changed outside'):
            edit.compare(self.path)
        with self.assertRaisesRegex(ValueError, 'changed outside'):
            edit.recut(self.path)

    def test_protected_output_and_caption_preflight(self):
        output = self.path.with_suffix('.mp4')
        output.write_bytes(b'not ours')
        with self.assertRaisesRegex(ValueError, 'trusted edit manifest|Protected output'):
            edit.finish(self.path, self.clips)
        row = dict(start=0, end=1, text='Test')
        self.plan['overlays'] = [row]
        self.plan['protected_regions'] = [[.3, .6, .5, .2]]
        with self.assertRaisesRegex(ValueError, 'covers protected'):
            edit.validate(self.path, self.plan)
        row['style'] = {'top': '3%'}
        with self.assertRaisesRegex(ValueError, 'safe area'):
            edit.validate(self.path, self.plan)
        row['style'] = {'top': '20%'}
        self.plan['source_has_subtitles'] = False
        with self.assertRaisesRegex(ValueError, 'no subtitles'):
            edit.validate(self.path, self.plan)
        row['kind'] = 'sticker'
        edit.validate(self.path, self.plan)
        self.plan.update(music='song', source_has_music=False)
        with self.assertRaisesRegex(ValueError, 'no music'):
            edit.validate(self.path, self.plan)


if __name__ == '__main__':
    unittest.main()
