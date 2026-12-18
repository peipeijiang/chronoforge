"""Only locally synthesized media and injected ASR. No weight loading or network."""
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave

import scripts.speech.transcribe as speech


def spoken(text='Hello world', start=.25, end=1.5, role=None):
    tokens = text.split()
    width = (end-start) / len(tokens)
    return dict(text=text, start=start, end=end, role=role, words=[
        dict(word=w, start=start+i*width, end=start+(i+1)*width, probability=.99)
        for i, w in enumerate(tokens)])


def asr(*segments):
    return lambda path: {'language': 'en', 'segments': list(segments)}


def codes(report):
    return {i['code'] for i in report['issues']}


def line(id='a', start=.25, end=1.5, role='host', text='Hello world'):
    return dict(id=id, start=start, end=end, original='你好', target=text, role=role,
                mode='offscreen', evidence='greeting, no claim')


def plan(*lines, ends=(2,), mode='dialogue'):
    return dict(source='source.mp4', speech=dict(mode=mode, lines=list(lines)),
                shots=[dict(end=end, prompt='show product') for end in ends])


class Ledger(unittest.TestCase):
    def test_local_model_only(self):
        with tempfile.TemporaryDirectory() as folder:
            bogus = Path(folder)/'large-v3-turbo.pt'
            with patch.dict(os.environ, CF_WHISPER_MODEL=str(bogus)):
                self.assertFalse(speech.asr_ready())
                bogus.write_bytes(b'not the right weights')
                self.assertFalse(speech.asr_ready())
                with self.assertRaises(ValueError):
                    speech._checkpoint()

    def test_transcript_keeps_original_timing_and_uncertainty(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'input.wav'
            path.write_bytes(b'synthetic media identity')
            word = spoken()
            word['words'][0]['probability'] = .3
            draft = speech.transcribe(path, subtitles=[dict(start=.1,end=1.6,text='Other'),
                dict(start=2,end=3,text='check')], asr=asr(word))
            self.assertEqual(draft['lines'][0]['original'], 'Hello world')
            self.assertEqual(draft['lines'][0]['words'][0]['start'], .25)
            self.assertEqual(set(draft['lines'][0]['uncertain']), {'low_confidence', 'caption_mismatch'})
            self.assertEqual(len(draft['unmatched_subtitles']), 1)
            self.assertIsNone(draft['lines'][0]['target'])
            self.assertEqual(speech.transcribe(path, asr=asr())['mode'], 'unknown')
            p = plan(); p.update(source=path.name, speech=draft)
            self.assertFalse(speech.prepare(path, p)['speech']['ready'])

    def test_sentence_boundaries_and_offline_transcribe_arguments(self):
        raw = spoken('Hello. Again!')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'mock.wav'
            path.write_bytes(b'synthetic media')
            with patch.object(speech, '_checkpoint', return_value=Path('/mock/model.pt')), \
                 patch.object(speech, '_model') as loader, \
                 patch.object(subprocess, 'check_output', return_value=bytes(3200)):
                loader.return_value.transcribe.return_value = asr(raw)(path)
                draft = speech.transcribe(path,language='en')
                opts = loader.return_value.transcribe.call_args.kwargs
                self.assertEqual(opts['task'],'transcribe')
                self.assertTrue(opts['word_timestamps'])
                self.assertEqual(opts['language'],'en')
                self.assertEqual([s['original'] for s in draft['lines']],['Hello.','Again!'])

    def test_cross_cut_offscreen_and_anchor(self):
        p = plan(line(start=1.7,end=2.2), line('b',2.6,3.6), ends=(2,4))
        out = speech.prepare('p.json', p)
        self.assertTrue(out['speech']['ready'])
        self.assertEqual(out['speech']['lines'][0]['segments'], [1,2])
        self.assertEqual([len(s['speech']['lines']) for s in out['shots']], [1,1])
        self.assertEqual(out['shots'][1]['voice_anchor'], 0)
        self.assertIn('画外音', out['shots'][1]['prompt'])
        self.assertIn('音频1', out['shots'][1]['prompt'])
        self.assertEqual(out['shots'][0]['prompt'].count('Hello world'), 1)
        self.assertNotIn('voice', p['shots'][0])
        self.assertEqual(out, json.loads(json.dumps(out)))

    def test_sample_reuse_and_multirole(self):
        p = plan(line(), line('b', 1.5, 1.8, 'guest'), line('c', 2.2,3), ends=(2,4))
        p['speech']['roles'] = {'guest': {'voice':'two.wav'}, 'host': {'voice':'one.wav'}}
        first, second = speech.prepare('p.json', p)['shots']
        self.assertEqual(first['voices'], ['one.wav','two.wav'])
        self.assertIn('音频2', first['prompt'])
        self.assertEqual(second['voice'], 'one.wav')
        self.assertNotIn('voice_anchor', second)
        p['shots'][0].update(voice_anchor=0,voice='unknown.wav')
        with self.assertRaises(ValueError):
            speech.prepare('p.json', p)

    def test_voice_null_cannot_bypass_same_speaker_anchor_or_sample(self):
        p = plan(line(),line('b',2.25,3.5),ends=(2,4))
        p['shots'][1]['voice'] = None
        p['shots'][1]['speech'] = {'voice_disabled': True}
        out = speech.prepare('p.json',p)
        self.assertEqual(out['shots'][1]['voice_anchor'],0)
        self.assertEqual(out['shots'][1]['speech']['audio'],{'host':1})
        self.assertFalse(out['shots'][1]['speech']['voice_disabled'])
        p['speech']['roles'] = {'host':{'voice':'sample.wav'}}
        out = speech.prepare('p.json',p)
        self.assertTrue(all(s['voice']=='sample.wav' for s in out['shots']))

    def test_legacy_not_converted_to_silence(self):
        original = dict(shots=[dict(end=2,prompt='old',voice='old.wav')])
        out = speech.prepare('p.json',original)
        self.assertEqual(out['speech']['mode'], 'unknown')
        self.assertFalse(out['speech']['ready'])
        self.assertEqual(out['shots'][0]['prompt'], 'old')
        self.assertEqual(out['shots'][0]['voice'], 'old.wav')


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'local FFmpeg required')
class Media(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.config = cls.root/'p.json'
        for name, audio, duration in [('clip','sine=frequency=600',2), ('movie','sine=frequency=333',4),
                                      ('mute','anullsrc=r=16000',2), ('missing',None,2),
                                      ('gap',"sine=frequency=440,volume=enable='between(t,0.5,1.1)':volume=0",2),
                                      ('gap4',"sine=d=4,volume=enable='between(t,1.0,2.5)':volume=0",4),
                                      ('half',"sine=d=4,volume=enable='gte(t,1.9)':volume=0",4),
                                      ('short','sine=frequency=400',1.25)]:
            dest = cls.root/(name+'.mp4')
            cmd = ['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','color=size=32x32:rate=20']
            if audio:
                cmd.extend(['-f','lavfi','-i',audio,'-c:a','aac'])
            subprocess.run(cmd+['-c:v','mpeg4','-t',str(duration),str(dest)],check=True)
            setattr(cls, name, dest)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def check_clip(self, p, path, *segments):
        return speech.verify_segment(self.config, p, 0, path, asr=asr(*segments))

    def test_track_silence_and_silent_recut(self):
        p = plan(line())
        for clip, code in [(self.missing,'missing_audio'),(self.mute,'silent_window')]:
            rep = self.check_clip(p, clip, spoken())
            self.assertEqual(rep['status'], 'fail')
            self.assertIn(code, codes(rep))
            with self.assertRaises(ValueError):
                speech.manual_review(rep,clip,reviewer='human',notes='not allowed')
        p = plan(mode='none'); p['source']=self.missing.name
        prepared = speech.prepare(self.config,p)
        del prepared['source']
        for clip in [self.mute, self.missing]:
            rep = self.check_clip(prepared,clip)
            self.assertEqual(rep['status'],'pass')
        self.assertIn('unexpected_speech', codes(self.check_clip(prepared,self.clip,spoken())))
        old = dict(shots=[dict(end=2,prompt='legacy')])
        self.assertEqual(self.check_clip(old,self.clip)['status'],'unknown')

    def test_audible_source_cannot_be_replaced_by_silent_track(self):
        p = plan(mode='none'); p.update(source=self.clip.name, source_has_music=False)
        prepared = speech.prepare(self.config,p)
        self.assertFalse(prepared['speech']['source_silent'])
        del prepared['source']  # recut must still know what the source sounded like
        lost = self.check_clip(prepared,self.mute)
        self.assertEqual(lost['status'],'fail')
        self.assertIn('lost_ambient',codes(lost))
        good = self.check_clip(prepared,self.clip)
        signed = speech.manual_review(good,self.clip,reviewer='fixture',notes='synthetic ambience')
        movie = speech.verify_final(self.config,prepared,self.mute,[signed],asr=asr())
        for report in [lost,movie]:
            self.assertEqual(report['status'],'fail')
            self.assertIn('lost_ambient',codes(report))
            with self.assertRaises(ValueError):
                speech.manual_review(report,self.mute,reviewer='fixture',notes='invalid')
        p['source'] = self.mute.name
        silent = self.check_clip(p,self.mute)
        self.assertEqual(silent['status'],'pass')
        self.assertTrue(silent['prepared_speech']['source_silent'])
        self.assertEqual(speech.verify_final(self.config,p,self.mute,[silent],asr=asr())['status'],'pass')

    def test_ambient_expectations_follow_each_retained_window(self):
        p = plan(ends=(2,4),mode='none'); p.update(source=self.movie.name, source_has_music=False)
        segs = [speech.verify_segment(self.config,p,i,self.clip,asr=asr()) for i in (0,1)]
        movie = speech.verify_final(self.config,p,self.half,segs,asr=asr())
        self.assertEqual(movie['status'],'fail')
        self.assertTrue(any(i['code']=='lost_ambient' and i['segment']==2 for i in movie['issues']))
        p['source'] = self.half.name
        self.assertEqual(speech.verify_segment(self.config,p,1,self.mute,asr=asr())['status'],'pass')
        p = plan(ends=(4,),mode='none'); p.update(source=self.movie.name,source_has_music=False)
        p['shots'][0]['trim']=[2,4]
        self.assertIn('lost_ambient',codes(self.check_clip(p,self.half)))
        p['source'] = self.half.name
        self.assertEqual(self.check_clip(p,self.half)['status'],'pass')

    def test_confirmed_word_gap_requires_independent_acoustic_evidence(self):
        p = plan(line(start=.5,end=3,text='one two three'),ends=(4,))
        words = dict(text='one three',start=.5,end=3,avg_logprob=-.01,no_speech_prob=.01,
                     words=[dict(word='one',start=.5,end=.9,probability=.99),
                            dict(word='three',start=2.6,end=3,probability=.99)])
        gap = self.check_clip(p,self.gap4,words)
        self.assertEqual(gap['status'],'fail')
        problem = next(i for i in gap['issues'] if i['code']=='missing_words')
        self.assertEqual(problem['severity'],'fail')
        self.assertTrue(1 <= problem['start'] < problem['end'] <= 2.5)
        with self.assertRaises(ValueError):
            speech.manual_review(gap,self.gap4,reviewer='fixture',notes='invalid')
        uncertain = self.check_clip(p,self.movie,words)
        self.assertEqual(uncertain['status'],'review')
        self.assertIn('missing_words',codes(uncertain))
        signed = speech.manual_review(uncertain,self.movie,reviewer='fixture',notes='audible result')
        final = speech.verify_final(self.config,p,self.gap4,[signed],asr=asr(words))
        self.assertEqual(final['status'],'fail')
        self.assertIn('missing_words',codes(final))
        words['words'][1]['probability'] = .5
        self.assertEqual(self.check_clip(p,self.gap4,words)['status'],'review')

    def test_decision_reuse_binds_timings_words_confidence_and_levels(self):
        p = plan(line())
        raw = self.check_clip(p,self.clip,spoken())
        moved = self.root/'other-location.mp4'
        shutil.copyfile(self.clip,moved)
        for passed in [True,False]:
            signed = speech.manual_review(raw,self.clip,reviewer='test',notes='fixture',passed=passed)
            self.assertEqual(speech.evidence_digest(raw),speech.evidence_digest(signed))
            new = self.check_clip(p,self.clip,spoken())
            reused = speech.reuse_review(new,signed,self.clip)
            self.assertEqual(signed,reused)
            self.assertEqual(speech.evidence_digest(signed),speech.evidence_digest(speech.relocate(signed,moved)))
            self.assertTrue(speech.is_current(speech.reuse_review(new,signed,moved),moved))
            shifted = self.check_clip(p,self.clip,spoken(start=.59))
            conf = spoken(); conf['words'][0]['probability'] = .97
            changed = self.check_clip(p,self.clip,conf)
            for now in [shifted,changed]:
                self.assertEqual(raw['issues'],now['issues'])
                self.assertNotEqual(speech.evidence_digest(raw),speech.evidence_digest(now))
                with self.assertRaises(ValueError):
                    speech.reuse_review(now,signed,self.clip)
            for key, value in [('kept_dbfs',-25),('words',[])]:
                self.assertNotEqual(speech.evidence_digest(raw),speech.evidence_digest(dict(raw,**{key:value})))
            with self.assertRaises(ValueError):
                speech.relocate(signed,self.mute)

    def test_cropped_tail_cannot_pass_and_missing_asr_is_unknown(self):
        p = plan(line()); p['shots'][0]['trim']=[0,1.25]
        rep = self.check_clip(p,self.clip,spoken())
        self.assertEqual(rep['status'],'fail')
        self.assertIn('cut_speech',codes(rep))
        self.assertEqual(rep['lines'][0]['actual_end'],1.5)
        self.assertTrue(rep['prepared_speech']['ready'])
        bad = speech.verify_segment(self.config,plan(line()),0,self.clip,asr=lambda _: {})
        self.assertEqual(bad['status'],'unknown')
        self.assertIn('asr_unavailable',codes(bad))

    def test_asr_discrepancies_are_listening_items(self):
        for words, issue in [(spoken('Hello Hello world'),'repeated_words'),
                             (spoken('Hello word'),'possible_misread'),
                             (spoken('Hello'),'missing_words'),
                             (spoken(role='guest'),'role_mismatch'),
                             (spoken(start=.82),'timing')]:
            rep = self.check_clip(plan(line()),self.clip,words)
            self.assertIn(issue,codes(rep))
            self.assertEqual(rep['status'],'review')
            self.assertIn('accent',rep['unmeasured'])
        self.assertIn('missing_line',codes(self.check_clip(plan(line()),self.clip)))

    def test_missing_middle_line_and_explicit_rejection(self):
        p = plan(line('a',.1,.4,text='one'),line('b',.7,1,text='two'),line('c',1.2,1.6,text='three'))
        absent = self.check_clip(p,self.clip,spoken('one',.1,.4),spoken('three',1.2,1.6))
        # The synthetic signal is continuous: even matching neighbors cannot prove omission.
        self.assertEqual(absent['status'],'review')
        self.assertTrue(any(i['code']=='missing_line' and i['line_id']=='b' and i['severity']=='review'
                            for i in absent['issues']))
        gap = self.check_clip(p,self.gap,spoken('one',.1,.4),spoken('three',1.2,1.6))
        self.assertEqual(gap['status'],'fail')
        self.assertTrue(any(i['code']=='missing_line' and i['line_id']=='b' and i['severity']=='fail'
                            for i in gap['issues']))
        uncertain = self.check_clip(plan(line()),self.clip)
        rejected = speech.manual_review(uncertain,self.clip,reviewer='test',notes='missing line a',passed=False)
        self.assertEqual(rejected['status'],'fail')
        self.assertFalse(rejected['manual']['passed'])
        self.assertTrue(speech.is_current(rejected,self.clip))
        with self.assertRaises(ValueError):
            speech.manual_review(rejected,self.clip,reviewer='test',notes='override')

    def test_trim_offsets_and_final_recheck(self):
        p = plan(line(start=.5,end=1.5)); p['shots'][0]['trim'] = [.4,1.65]
        seg = self.check_clip(p,self.clip,spoken(start=.5,end=1.5))
        final = speech.verify_final(self.config,p,self.short,[seg],music=True,
            overlays=[dict(line_id='a',text='Hello world',start=.7,end=1.1)],asr=asr(spoken(start=.1,end=1.1)))
        self.assertEqual(final['lines'][0]['start'],.1)
        self.assertEqual(final['lines'][0]['actual_end'],1.1)
        self.assertTrue({'mix_masking','subtitle_sync'} <= codes(final))
        self.assertEqual(final['status'],'review')
        p['shots'][0]['trim']=[.45,1.7]
        changed = speech.verify_final(self.config,p,self.short,[seg],asr=asr())
        self.assertIn('stale_segment',codes(changed))
        self.assertEqual(changed['status'],'fail')

    def test_moved_media_approval_and_segment_hashes(self):
        p = plan(line(),line('b',2.25,3.5),ends=(2,4))
        local = self.root/'copy.mp4'
        shutil.copyfile(self.clip,local)
        segs = [speech.verify_segment(self.config,p,i,local,asr=asr(spoken())) for i in range(2)]
        final = speech.verify_final(self.config,p,self.movie,segs,asr=asr(spoken(),spoken(start=2.25,end=3.5)))
        self.assertEqual(final['lines'][1]['actual_start'],2.25)
        dest = self.root/'saved.mp4'; shutil.copyfile(self.movie,dest)
        signed = speech.manual_review(json.loads(json.dumps(final)),dest,reviewer='test',notes='fixture')
        self.assertTrue(speech.is_current(signed,dest))
        self.assertEqual(signed['status'],'pass')
        self.assertFalse(speech.is_current(signed,self.clip))
        tampered = copy.deepcopy(signed); tampered['lines'][0]['text']='edited'
        self.assertFalse(speech.is_current(tampered,dest))
        local.write_bytes(b'new clip bytes')
        self.assertFalse(speech.is_current(signed,dest))
        with self.assertRaises(ValueError):
            speech.manual_review(final,dest,reviewer='test',notes='stale')

    def test_sample_is_real_wav_and_not_overwritten(self):
        out = self.root/'voice.wav'
        speech.extract_sample(self.clip,out,end=2)
        with wave.open(str(out),'rb') as f:
            self.assertEqual((f.getnframes(), f.getframerate()), (32000,16000))
        with self.assertRaises(FileExistsError):
            speech.extract_sample(self.clip,out,end=2)


if __name__ == '__main__':
    unittest.main()
