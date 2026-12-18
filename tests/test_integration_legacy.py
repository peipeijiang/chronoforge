"""Exercise the v4 jobs and SQLite wire format, not the current request builder."""
import base64
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import unittest

if __package__:
    from . import test_integration_entry as entry
else:
    import test_integration_entry as entry
from scripts import remake


def sha(data):
    return hashlib.sha256(data).hexdigest()


def historical_digest(payload):
    return sha(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode())


class V4(unittest.TestCase):
    setUp = entry.Entry.setUp
    call = entry.Entry.call
    write = entry.Entry.write
    video = entry.Entry.video

    def fixture(self, image=False):
        self.old = self.root / 'old'
        self.old.mkdir()
        self.db = self.old / '.tasks.sqlite'
        self.legacy = self.old / 'plan.json'
        self.out = self.root / 'new' / 'checked.json'
        entry.ff('-f', 'lavfi', '-i', 'color=red:s=64x64', '-frames:v', 1, self.old / 'cup.png')
        cup = (self.old / 'cup.png').read_bytes()
        ref = 'data:image/png;base64,' + base64.b64encode(cup).decode()
        jobs, rows = [], []
        if image:
            jobs.append(dict(id='i1', kind='image', refs={'cup': 'cup.png'}, action='turn'))
            (self.old / 'i1.img').write_bytes(cup)
            payload = {'model': 'tt-image-2.6', 'params': {'images': [ref], 'aspect_ratio': '9:16', 'resolution': '2K'},
                       'prompt': '图1仅用于cup。turn。单幅实拍感，无拼贴、字幕、水印。'}
            rows.append(('i1', historical_digest(payload), 'old-image-id', sha(cup), 1))
        jobs.append(dict(id='v1', kind='video', range=[0, 4], refs={'cup': 'i1.img' if image else 'cup.png'},
                         keep='keep cup', action='turn cup'))
        plan = dict(audio=False, ratio='9:16', duration=4, jobs=jobs)
        self.write(self.legacy, plan)
        take = (self.root / 'take.mp4').read_bytes()
        (self.old / 'v1.mp4').write_bytes(take)
        prompt = ('原片区间 0–4 秒，本段动作从0秒起。替换与身份来源：图1仅用于cup。保留：keep cup。'
                  '画面与表演：turn cup。声音：无口播。全程锁定指定主体、商品结构和颜色，禁止回退至原商品或原人物。'
                  '多视图仅描述同一件商品，禁止分屏、复现参考图版式、额外字幕、水印和叠加标志。')
        payload = dict(model='MiniMax-H3', resolution='768P', duration=4, generate_audio=False, ratio='9:16',
                       content=[dict(type='text', text=prompt), dict(type='image_url', image_url={'url': ref},
                                                                    role='reference_image')])
        rows.append(('v1', historical_digest(payload), 'old-video-id', sha(take), 1))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('CREATE TABLE tasks (id TEXT PRIMARY KEY, fingerprint TEXT UNIQUE, '
                       'task TEXT, checksum TEXT, accepted INTEGER DEFAULT 0)')
            db.executemany('INSERT INTO tasks VALUES (?,?,?,?,?)', rows)
        return plan

    def migrate(self):
        return self.call('--import-jobs', self.legacy, '--source', self.root / 'original.mp4', '--out', self.out)

    def snapshot(self):
        return {f.name: (f.stat().st_mtime_ns, sha(f.read_bytes())) for f in self.old.iterdir()}

    def test_v4_minimal_and_sqlite_are_read_only(self):
        self.fixture()
        before = self.snapshot()
        report = self.call(self.legacy, '--report', self.root / 'inventory.json')
        self.assertEqual(report['jobs'][0]['state'], 'verified')
        self.assertEqual(report['jobs'][0]['task'], 'old-video-id')
        with self.assertRaisesRegex(ValueError, 'never resubmit'):
            self.call(self.legacy, '--run', '--approve', 'not-an-approval')
        self.assertTrue(self.migrate()['offline_only'])
        draft = remake.read(self.out)
        draft.update(source_has_music=False, source_has_subtitles=False)
        self.write(self.out, draft)
        self.call('--recut', self.out)
        self.assertTrue(self.out.with_suffix('.mp4').is_file())
        draft['shots'][0]['trim'] = [0, 3.5]
        self.write(self.out, draft)
        self.call('--recut', self.out)
        self.assertIn('offline', ' '.join(self.call(self.out, status=1)['errors']))
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.provider.posts)

    def test_v4_image_dependency_and_tampered_media(self):
        self.fixture(image=True)
        self.assertEqual([j['state'] for j in self.call(self.legacy)['jobs']], ['verified', 'verified'])
        self.migrate()
        imported = self.out.parent / '.chronoforge/v4/v1.mp4'
        self.assertNotEqual(imported.stat().st_ino, (self.old / 'v1.mp4').stat().st_ino)
        imported.write_bytes((self.root / 'original.mp4').read_bytes())
        self.write(self.out, dict(remake.read(self.out), source_has_music=False, source_has_subtitles=False))
        with self.assertRaisesRegex(ValueError, 'take changed'):
            self.call('--recut', self.out)
        with self.assertRaisesRegex(ValueError, 'new project'):
            self.migrate()
        self.assertFalse(self.provider.posts)

    def test_v4_missing_ambiguous_uncollected_unaccepted_and_changed(self):
        self.fixture()
        for assignment, state in [('accepted=0', 'unaccepted'), ('checksum=NULL', 'known_uncollected'),
                                  ('task=NULL', 'uncertain')]:
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute('UPDATE tasks SET ' + assignment)
            before = self.snapshot()
            self.assertEqual(self.call(self.legacy)['jobs'][0]['state'], state)
            with self.assertRaisesRegex(ValueError, state):
                self.migrate()
            self.assertEqual(before, self.snapshot())
        self.db.rename(self.old / 'held.sqlite')
        self.assertEqual(self.call(self.legacy)['jobs'][0]['state'], 'missing_record')
        self.assertFalse(self.db.exists())
        self.assertFalse(self.out.exists())
        self.assertFalse(self.provider.posts)

    def test_v4_changed_reference_and_active_wal_are_rejected(self):
        self.fixture()
        entry.ff('-f', 'lavfi', '-i', 'color=gray:s=64x64', '-frames:v', 1, self.old / 'new.png')
        (self.old / 'cup.png').write_bytes((self.old / 'new.png').read_bytes())
        self.assertIn('fingerprint changed', self.call(self.legacy)['jobs'][0]['issue'])
        with self.assertRaisesRegex(ValueError, 'invalid'):
            self.migrate()
        (self.old / '.tasks.sqlite-wal').touch()
        with self.assertRaisesRegex(ValueError, 'clean SQLite snapshot'):
            self.migrate()
        self.assertFalse(self.out.parent.exists())
        self.assertFalse(self.provider.posts)
