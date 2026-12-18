"""Local entry-level publication races. Inject at real file operations, never a no-op.

Only the provider and ASR use a fixture. The filesystem, media, CLI, hashes,
journal, commit and rollback are real. Each test gets an unrelated empty cwd.
"""
import errno
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import scripts.edit.assembly as cf_edit
import scripts.edit.publish as cf_edit_publish
import scripts.speech.transcribe as cf_speech
from scripts import remake
if __package__:
    from . import test_integration_entry as fixture
else:
    import test_integration_entry as fixture


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class PublishTransaction(unittest.TestCase):
    # Import the module, not a TestCase: discovery must not collect Entry twice.
    video = fixture.Entry.video
    write = fixture.Entry.write
    call = fixture.Entry.call
    pre = fixture.Entry.pre
    run_batch = fixture.Entry.run_batch

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.cwd = Path(scratch.name).resolve()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.cwd)
        self.addCleanup(self.assertEqualCwd)
        fixture.Entry.setUp(self)
        self.cache = self.root / '.chronoforge'
        self.manifest = cf_edit.manifest_path(self.path)
        self.report = cf_edit.report_path(self.path)
        self.targets = (self.output, self.manifest, self.report)
        self.real_replace = os.replace
        result = self.run_batch(self.pre())['films'][str(self.path)]
        self.assertEqual(result['status'], 'pass', result)
        self.before = {p: p.read_bytes() for p in self.targets}
        self.check_published(4, 1)
        self.raw['shots'][0]['trim'] = [0, 3]
        self.write(self.path.name, self.raw)
        self.assertFalse(list(self.cache.glob('recovery-*')))
        self.assertEqual(list(self.cwd.iterdir()), [])

    def assertEqualCwd(self):
        self.assertEqual(list(self.cwd.iterdir()), [], 'transaction wrote outside the media project')

    def check_published(self, seconds, revision):
        manifest = remake.read(self.manifest)
        report = remake.read(self.report)
        self.assertEqual(manifest['revision'], revision)
        self.assertTrue(report['output_matches_manifest'])
        self.assertEqual(manifest['output_sha256'], sha(self.output))
        self.assertEqual(report['output_sha256'], sha(self.output))
        self.assertTrue(cf_speech.is_current(manifest['final_speech'], self.output))
        self.assertTrue(cf_edit.check_output(self.path)['trusted'])
        self.assertAlmostEqual(report['output']['duration'], seconds, delta=.05)
        fixture.ff('-xerror', '-i', self.output, '-map', '0', '-f', 'null', '-')

    def restored(self):
        for path, data in self.before.items():
            self.assertTrue(path.is_file(), path)
            self.assertEqual(sha(path), hashlib.sha256(data).hexdigest(), path)
        self.check_published(4, 1)
        self.assertEqual(len(self.provider.posts), 1)

    def external(self, color, *, inplace=False):
        # Consume the only external copy. A source fixture, private symlink or
        # test-owned backup must never make the survival checks pass by accident.
        name = f'outside-{color}.mp4'
        self.video(name, color, 4)
        source = self.root / name
        checksum = sha(source)
        if inplace:
            inode = self.output.stat().st_ino
            self.output.write_bytes(source.read_bytes())
            source.unlink()
            self.assertEqual(self.output.stat().st_ino, inode)
        else:
            self.real_replace(source, self.output)
        self.assertFalse(source.exists())
        self.assertEqual(sha(self.output), checksum)
        return checksum

    def assert_foreign(self, checksum, *, missing_manifest=False):
        self.assertFalse(self.output.is_symlink())
        self.assertEqual(sha(self.output), checksum, 'external version is not at the public path')
        fixture.ff('-xerror', '-i', self.output, '-map', '0', '-f', 'null', '-')
        self.assertEqual(self.report.read_bytes(), self.before[self.report])
        self.assertNotEqual(remake.read(self.report)['output_sha256'], checksum)
        if missing_manifest:
            self.assertFalse(self.manifest.exists(), 'resurrected an externally moved manifest')
        else:
            self.assertEqual(self.manifest.read_bytes(), self.before[self.manifest])
            self.assertFalse(cf_speech.is_current(remake.read(self.manifest)['final_speech'], self.output))
        with self.assertRaises(ValueError):
            cf_edit.check_output(self.path)
        self.assertEqual(len(self.provider.posts), 1)

    def recut_failure(self):
        with patch.object(self.provider, 'post', side_effect=AssertionError('unexpected create')), \
             patch.object(self.provider, 'get', side_effect=AssertionError('unexpected query')), \
             patch.dict(os.environ, METASO_API_KEY='', UPDRAMA_API_KEY='', LK888_API_KEY=''):
            with self.assertRaises((OSError, ValueError)) as caught:
                self.call('--recut', self.path)
        return caught.exception

    def test_normal_update_installs_new_revision(self):
        self.raw['shots'][0]['revision'] = 1
        self.write(self.path.name, self.raw)
        self.video('replacement.mp4', 'cyan', 4)
        self.provider.media = 'replacement.mp4'
        result = self.run_batch(self.pre())['films'][str(self.path)]
        self.assertEqual(result['status'], 'pass')
        self.assertNotEqual(self.output.read_bytes(), self.before[self.output])
        self.assertEqual(len(self.provider.posts), 2)
        self.check_published(3, 2)

    def compare_interleave(self, action):
        link = os.link
        events, foreign = [], []

        def install(src, dst, *args, **kwargs):
            result = link(src, dst, *args, **kwargs)
            if Path(dst) == self.report:
                if events:
                    events.append('restored')
                    self.assertEqual(self.report.read_bytes(), self.before[self.report])
                else:
                    self.assertTrue(self.report.samefile(src))
                    self.assertNotEqual(self.report.read_bytes(), self.before[self.report])
                    self.assertEqual(remake.read(self.report)['revision'], 2)
                    events.append('installed')
                    if action == 'eio':
                        events.append('eio')
                        raise OSError(errno.EIO, 'after successful comparison link')
                    if action == 'marker_only':
                        self.manifest.rename(self.root / 'moved.json')
                    foreign.append(self.external('lime', inplace=action == 'inplace'))
                    events.append(action)
            return result

        with patch.object(os, 'link', install):
            error = self.recut_failure()
        self.assertEqual(events, ['installed', action, 'restored'])
        if action == 'eio':
            self.assertIsInstance(error, OSError)
            self.assertEqual(error.errno, errno.EIO)
            self.assertIn('after successful comparison link', str(error))
            self.restored()
        else:
            self.assert_foreign(foreign[0], missing_manifest=action == 'marker_only')

    def test_exception_rolls_back_output_manifest_and_compare(self):
        self.compare_interleave('eio')

    def test_external_swap_during_compare_install_cannot_claim_output(self):
        self.compare_interleave('marker_only')

    def test_inplace_write_after_compare_link_restores_previous_report(self):
        self.compare_interleave('inplace')

    def test_external_swap_before_publish_is_not_paired_with_new_manifest(self):
        stage = cf_edit._stage_report
        foreign = []

        def after_staging(*args, **kwargs):
            result = stage(*args, **kwargs)
            self.manifest.rename(self.root / 'moved.json')
            foreign.append(self.external('lime'))
            return result

        with patch.object(cf_edit, '_stage_report', after_staging):
            self.recut_failure()
        self.assertEqual(len(foreign), 1)
        self.assert_foreign(foreign[0], missing_manifest=True)

    def transaction(self, action, *, first='lime', second='yellow'):
        """Force an interleaving and prove each real operation occurred in order."""
        link, rename, read_hash = os.link, os.rename, cf_edit._hash_if_file
        events, foreign, candidate, recovery = [], [], [], []

        def move(src, dst, *args, **kwargs):
            if Path(src) != self.output:
                return rename(src, dst, *args, **kwargs)
            dst = Path(dst)
            withdrawing = events == ['prior', 'installed', 'verify_eio']
            if withdrawing:
                self.assertEqual(sha(self.output), candidate[0])
                if action in ('before_move', 'two_writers'):
                    foreign.append(self.external(first))
                    events.append('outside_before')
            else:
                self.assertEqual(events, [])
                self.assertEqual(self.output.read_bytes(), self.before[self.output])
                if action == 'before_prior':
                    foreign.append(self.external(first))
                    events.append('outside_prior')
            actual = sha(self.output)
            result = rename(src, dst, *args, **kwargs)
            self.assertFalse(self.output.exists())
            self.assertEqual(sha(dst), actual)
            self.assertEqual(dst.parent.parent, self.cache)
            if withdrawing:
                self.assertEqual(dst.parent, recovery[0])
                events.append('withdrawn')
                if action in ('after_move', 'two_writers'):
                    foreign.append(self.external(second))
                    events.append('outside_after')
            else:
                recovery.append(dst.parent)
                events.append('prior')
            return result

        def install(src, dst, *args, **kwargs):
            if Path(dst) != self.output:
                return link(src, dst, *args, **kwargs)
            if events == ['prior']:
                self.assertFalse(self.output.exists())
                self.assertEqual(remake.read(self.manifest)['revision'], 2)
                self.assertEqual(remake.read(self.report)['revision'], 2)
                candidate.append(sha(Path(src)))
                self.assertEqual(candidate[0], remake.read(self.manifest)['output_sha256'])
                if action == 'link_eio':
                    events.append('link_eio')
                    raise OSError(errno.EIO, 'injected final install failure')
                result = link(src, dst, *args, **kwargs)
                self.assertTrue(self.output.samefile(src))
                events.append('installed')
                if action in ('atomic', 'inplace'):
                    foreign.append(self.external(first, inplace=action == 'inplace'))
                    events.append(action)
                return result
            # This is the actual no-replace restore, not the old replace(p,p) fence.
            self.assertEqual(Path(src).parent, recovery[0])
            if action == 'before_restore':
                self.assertEqual(events, ['prior', 'installed', 'verify_eio', 'withdrawn'])
                self.assertFalse(self.output.exists())
                foreign.append(self.external(first))
                events.append('outside_restore')
            try:
                result = link(src, dst, *args, **kwargs)
            except FileExistsError:
                events.append('occupied')
                raise
            self.assertTrue(self.output.samefile(src))
            events.append('restored')
            return result

        def verify(path):
            if Path(path) == self.output and events == ['prior', 'installed']:
                self.assertEqual(sha(self.output), candidate[0])
                events.append('verify_eio')
                raise OSError(errno.EIO, 'injected final verification failure')
            return read_hash(path)

        with patch.object(os, 'rename', move), patch.object(os, 'link', install), \
             patch.object(cf_edit, '_hash_if_file', verify):
            error = self.recut_failure()
        prefix = ['prior', 'installed', 'verify_eio']
        expected = {
            'before_prior': ['outside_prior', 'prior', 'restored'],
            'atomic': ['prior', 'installed', 'atomic'],
            'inplace': ['prior', 'installed', 'inplace'],
            'link_eio': ['prior', 'link_eio', 'restored'],
            'verify_eio': prefix + ['withdrawn', 'restored'],
            'before_move': prefix + ['outside_before', 'withdrawn', 'restored'],
            'after_move': prefix + ['withdrawn', 'outside_after', 'occupied'],
            'before_restore': prefix + ['withdrawn', 'outside_restore', 'occupied'],
            'two_writers': prefix + ['outside_before', 'withdrawn', 'outside_after', 'occupied'],
        }
        self.assertEqual(events, expected[action], str(error))
        if 'verify_eio' in events or 'link_eio' in events:
            self.assertIsInstance(error, OSError)
            self.assertEqual(error.errno, errno.EIO)
            self.assertIn('injected final', str(error))
        if not foreign:
            self.restored()
            self.assertFalse(recovery[0].exists(), 'clean rollback leaked its transaction')
        else:
            self.assert_foreign(foreign[-1])
            self.assertIn(str(recovery[0]), str(error))
            journal = remake.read(recovery[0] / 'transaction.json')
            row, = [row for row in journal if row['target'] == str(self.output)]
            self.assertEqual(row['old'][1], hashlib.sha256(self.before[self.output]).hexdigest())
            if action == 'two_writers':
                saved = recovery[0] / row['candidate']
                self.assertEqual(sha(saved), foreign[0])
                self.assertNotEqual(foreign[0], foreign[1])
                self.assertEqual((recovery[0] / row['prior']).read_bytes(), self.before[self.output])
        return recovery[0], candidate, foreign

    def test_external_atomic_swap_before_target_is_moved_is_rejected(self):
        self.transaction('before_prior')

    def test_external_atomic_swap_after_install_is_rejected(self):
        self.transaction('atomic')

    def test_external_in_place_write_after_install_is_rejected(self):
        self.transaction('inplace')

    def test_external_replacement_before_rollback_move_remains_public(self):
        self.transaction('before_move')

    def test_external_replacement_after_rollback_move_remains_public(self):
        self.transaction('after_move')

    def test_external_swap_before_rollback_restore_is_retained(self):
        self.transaction('before_restore')

    def test_clean_cwd_verify_eio_restores_previous_triplet(self):
        self.transaction('verify_eio')

    def test_clean_cwd_link_eio_restores_previous_triplet(self):
        self.transaction('link_eio')

    def readonly(self, action):
        self.cwd.chmod(0o555)
        self.addCleanup(self.cwd.chmod, 0o700)
        self.assertFalse(self.cwd.stat().st_mode & 0o222)
        self.transaction(action)

    def test_readonly_cwd_verify_eio_restores_previous_triplet(self):
        self.readonly('verify_eio')

    def test_readonly_cwd_link_eio_restores_previous_triplet(self):
        self.readonly('link_eio')

    def test_recovery_creation_denied_before_any_install(self):
        attempted = []

        def denied(*args, **kwargs):
            attempted.append(Path(kwargs['dir']))
            raise PermissionError(errno.EACCES, 'injected recovery denied')

        with patch.object(cf_edit_publish, 'mkdtemp', denied), patch.object(os, 'rename', wraps=os.rename) as move:
            error = self.recut_failure()
        self.assertEqual(attempted, [self.cache])
        self.assertIsInstance(error, PermissionError)
        self.assertEqual(error.errno, errno.EACCES)
        move.assert_not_called()
        self.restored()

    def test_recovery_volume_rejects_hardlinks_before_first_move(self):
        attempts = []
        real_link = os.link

        def unsupported(src, dst, *args, **kwargs):
            directory = Path(dst).parent
            if directory.parent == self.cache and directory.name.startswith('recovery-'):
                self.assertEqual(Path(src).parent, directory)
                attempts.append(directory)
                raise OSError(errno.ENOTSUP, 'transaction volume has no hardlinks')
            return real_link(src, dst, *args, **kwargs)

        with patch.object(os, 'link', unsupported), patch.object(os, 'rename', wraps=os.rename) as move:
            error = self.recut_failure()
        self.assertEqual(len(attempts), 1)
        self.assertIsInstance(error, OSError)
        self.assertEqual(error.errno, errno.ENOTSUP)
        move.assert_not_called()
        self.assertFalse(attempts[0].exists())
        self.restored()

    def test_repeat_same_candidate_preserves_each_writer_and_journal(self):
        first, candidate, hashes = self.transaction('two_writers')
        # The public name now holds the second writer. Simulate the owner
        # explicitly archiving it and restoring the matching original for a retry.
        archive = self.root / 'owner-archive.mp4'
        self.output.rename(archive)
        self.output.write_bytes(self.before[self.output])
        self.restored()
        old = {p: sha(p) for p in first.iterdir() if p.is_file() and not p.is_symlink()}
        self.assertIn(hashes[0], old.values(), 'lost the only displaced external copy')
        second, repeated, more = self.transaction('two_writers', first='purple', second='orange')
        self.assertEqual(candidate, repeated)
        self.assertNotEqual(first, second)
        self.assertEqual(old, {p: sha(p) for p in first.iterdir() if p.is_file() and not p.is_symlink()})
        self.assertEqual(sha(archive), hashes[1])
        self.assertEqual(len(set(hashes + more)), 4)
        actual = {sha(p) for p in self.root.rglob('*') if not p.is_symlink() and p.is_file()}
        self.assertTrue(set(hashes + more) <= actual)
