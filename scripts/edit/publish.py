"""Same-volume publication with reversible moves and no-replace installs.

A transaction directory is *not* part of the render scratch directory. Only
verified commits and verified, conflict-free rollbacks discard it. An external
writer can win a name at any time; in that case the displaced objects stay in
an exclusive, private recovery directory, never in TemporaryDirectory.
"""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
from tempfile import mkdtemp

from scripts.gate.media import require


def _identity(path):
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    require(stat.S_ISREG(st.st_mode), f'Not a regular publication file: {path}')
    return st.st_dev, st.st_ino


def snapshot(path, hash_file):
    """Freeze both inode and contents. Never refresh this baseline after link."""
    identity = _identity(path)
    if identity is None:
        return None
    checksum = hash_file(path)
    require(checksum and identity == _identity(path), f'Changed while reading {path}')
    return identity, checksum


def _present(path):
    return os.path.lexists(path)


def _restore(source, target):
    # There is deliberately no exists()/rename() sequence here. A competing
    # creation between the evacuation and this link always wins, atomically.
    try:
        os.link(source, target, follow_symlinks=False)
    except FileExistsError:
        raise
    except OSError:
        # A volume may still allow a no-clobber rename when linking fails
        # (quota, link-count limit, I/O on a particular operation). There is
        # no safe portable rename-over-existing fallback. Keep the journal if
        # the platform cannot guarantee exclusivity or the name was taken.
        import ctypes
        import sys
        libc = ctypes.CDLL(None, use_errno=True)
        src, dst = os.fsencode(source), os.fsencode(target)
        if sys.platform == 'darwin' and hasattr(libc, 'renamex_np'):
            rc = libc.renamex_np(src, dst, 4)  # <sys/stdio.h> RENAME_EXCL
        elif sys.platform == 'linux' and hasattr(libc, 'renameat2'):
            rc = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
        else:
            raise
        if rc:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(target))


@dataclass
class Change:
    staged: Path
    target: Path
    prior: Path
    withdrawn: Path
    old: tuple
    new: tuple
    linked: bool = False

    def install(self, snap):
        require(snap(self.target) == self.old, f'Changed before install: {self.target}')
        if self.old is not None:
            # The change is journalled by the caller before the syscall. Even
            # an exception after a successful move leaves the real inode here.
            os.rename(self.target, self.prior)
            require(snap(self.prior) == self.old, f'Changed during move: {self.target}')
        os.link(self.staged, self.target)
        self.linked = True
        require(snap(self.target) == self.new, f'Changed during install: {self.target}')

    def undo(self, snap):
        """Only put back the old file if the actual displaced file was ours."""
        if _present(self.target):
            current = snap(self.target)
            if current == self.old and not _present(self.prior):
                return  # move never took place
            require(current == self.new and not _present(self.withdrawn),
                    f'External file retained at {self.target}')
            os.rename(self.target, self.withdrawn)
        elif self.linked and not _present(self.withdrawn):
            raise ValueError(f'Installed file moved externally: {self.target}')
        if _present(self.withdrawn):
            # The rename (including a retry after I/O failure) may capture a
            # different object. Put that object back first, never our prior.
            try:
                require(snap(self.withdrawn) == self.new, f'External change during rollback: {self.target}')
            except BaseException:
                _restore(self.withdrawn, self.target)
                raise
        if _present(self.prior):
            _restore(self.prior, self.target)
        require(snap(self.target) == self.old, f'Changed prior restored at {self.target}')


def _prepare(cache, targets):
    require(cache.is_dir() and not cache.is_symlink(), f'Invalid edit cache: {cache}')
    volume = cache.stat().st_dev
    for target in targets:
        parent = target.parent
        require(not parent.is_symlink() and parent.stat().st_dev == volume and os.access(parent, os.W_OK | os.X_OK),
                f'Publication needs writable directories on the same volume: {parent}')
    # mkdtemp is exclusive and 0700 even if earlier transactions have identical
    # inputs. Exercise the filesystem before moving the first real target.
    directory = Path(mkdtemp(prefix='recovery-', dir=cache))
    probe = directory/'probe'
    moved = directory/'moved'
    try:
        probe.touch(mode=0o600, exist_ok=False)
        os.link(probe, directory/'linked')
        os.rename(probe, moved)
    except BaseException:
        for name in (probe, moved, directory/'linked'):
            name.unlink(missing_ok=True)
        directory.rmdir()
        raise
    moved.unlink()
    (directory/'linked').unlink()
    return directory


def publish(cache, pairs, *, hash_file, expected, guard, verify):
    """Commit in order; retain a recovery journal on any ambiguous outcome."""
    def snap(path):
        return snapshot(path, hash_file)

    directory = _prepare(cache, [target for _, target in pairs])
    changes, started = [], []
    journal = directory/'transaction.json'
    try:
        for n, (staged, target) in enumerate(pairs):
            old = expected[target] if target in expected else snap(target)
            new = snap(staged)
            require(new is not None, f'Missing staged file: {staged}')
            changes.append(Change(staged, target, directory/f'prior-{n}-{target.name}',
                                  directory/f'candidate-{n}-{target.name}', old, new))
        with journal.open('x', encoding='utf-8') as stream:
            json.dump([dict(target=str(c.target), prior=c.prior.name, candidate=c.withdrawn.name,
                            old=c.old, new=c.new) for c in changes], stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        guard()
        for change in changes:
            started.append(change)
            change.install(snap)
        for change in changes:
            require(snap(change.target) == change.new, f'Changed after install: {change.target}')
            if change.old is not None:
                require(snap(change.prior) == change.old, f'Displaced file changed: {change.target}')
        verify()
    except BaseException as error:
        problems = []
        for change in reversed(started):
            try:
                try:
                    change.undo(snap)
                except FileExistsError:
                    raise  # another writer claimed the name, never displace it
                except OSError:
                    # A transient read/move/restore failure must not abandon
                    # the other files. Re-enter from actual directory state.
                    change.undo(snap)
            except BaseException as failure:
                problems.append(f'{change.target}: {failure}')
        if problems:
            message = f'{error}; recovery: {directory}; ' + '; '.join(problems)
            if isinstance(error, OSError):
                raise OSError(error.errno, message) from error
            raise ValueError(message) from error
        _discard(directory, journal, started, snap)
        raise
    _discard(directory, journal, started, snap)


def _discard(directory, journal, changes, snap):
    # No recursive deletion: unknown items are never swept up with scratch.
    try:
        for change in changes:
            for name, stamp in ((change.prior, change.old), (change.withdrawn, change.new)):
                if _present(name):
                    require(snap(name) == stamp, f'Unrecognized recovery file: {name}')
                    name.unlink()
        journal.unlink(missing_ok=True)
        directory.rmdir()
    except (OSError, ValueError) as exc:
        raise OSError(f'Check publication recovery at {directory}: {exc}') from exc
