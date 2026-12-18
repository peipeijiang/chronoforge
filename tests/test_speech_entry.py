"""Regression tests for the real entry's QC boundary using the offline provider fixture."""
import unittest
from unittest.mock import patch

import scripts.speech.transcribe as cf_speech
from scripts import remake
if __package__:
    from . import test_integration_entry as fixture
else:
    import test_integration_entry as fixture


class SpeechEntry(unittest.TestCase):
    # Reuse the mocked provider, not the entire integration test suite.
    setUp = fixture.Entry.setUp
    video = fixture.Entry.video
    write = fixture.Entry.write
    call = fixture.Entry.call
    pre = fixture.Entry.pre
    run_batch = fixture.Entry.run_batch
    dialogue = fixture.Entry.dialogue

    def assert_blocked(self, code):
        self.write(self.path.name, self.raw)
        self.run_batch(self.pre(),status=1)
        report = remake.read(self.root/'.chronoforge/take-plan.qc/1.json')['report']
        self.assertEqual(report['status'],'fail')
        self.assertTrue(any(i['severity']=='fail' and i['code']==code for i in report['issues']))
        self.assertFalse(self.output.exists())
        self.assertEqual(len(self.provider.posts),1)
        with self.assertRaises(ValueError):
            self.call('--review','1',self.path,'--decision','pass','--reviewer','fixture','--notes','invalid')

    def test_env_to_silent_cannot_publish(self):
        self.video('env.mp4','gray',4,'sine=d=4')
        self.video('mute.mp4','red',4,'anullsrc')
        self.provider.media = 'mute.mp4'
        self.raw['source'] = 'env.mp4'
        self.assert_blocked('lost_ambient')

    def test_null_offscreen_still_requires_accepted_anchor(self):
        self.dialogue()
        self.raw['speech']['lines'][1]['mode'] = 'offscreen'
        self.raw['shots'][1]['voice'] = None
        self.write(self.path.name,self.raw)
        pre = self.pre()
        self.assertEqual(pre['timelines'][0]['segments'][1]['anchor'],0)
        self.assertIn(pre['requests'][0]['id'],pre['requests'][1]['dependencies'])
        self.assert_blocked('missing_audio')

    def test_skipped_word_with_confirmed_audio_gap_cannot_publish(self):
        self.video('gap.mp4','gray',4,"sine=d=4,volume=enable='between(t,1.0,2.5)':volume=0")
        self.provider.media = 'gap.mp4'
        self.raw.update(source='gap.mp4',speech=dict(mode='dialogue',lines=[dict(
            id='A',role='host',mode='offscreen',start=.5,end=3,target='one two three',
            original='one two three',evidence='count')]))
        words = [dict(word=w,start=s,end=e,probability=.99) for w,s,e in [('one',.5,.9),('three',2.6,3)]]
        raw = dict(segments=[dict(text='one three',start=.5,end=3,avg_logprob=-.01,no_speech_prob=.01,words=words)])
        with patch.object(cf_speech,'_recognize',return_value=raw):
            self.assert_blocked('missing_words')
