"""Locks that hold across processes.

The desktop app's service, ``rc``, and scripts using the library may all touch one package at once, so a package lock
must stop other processes as well as other threads. Each lock is an OS lock on a file (``fcntl.flock`` on Linux and
macOS, ``msvcrt.locking`` on Windows), taken by the outermost holder in this process; an ``RLock`` in front of it keeps
the lock reentrant for the thread holding it and keeps this process's other threads out.

A package's lock file is kept outside the package, in this user's ``lock_dir()``, named after the package folder's identity
on disk (device and inode): nothing is added to the package (whose folders are listed, staged, committed and checked
for changes an agent made), a package folder can be renamed or deleted while it is locked (Windows refuses both while a
file inside is open), and every spelling of the folder's path (links, letter case) names the same lock.
"""
from __future__ import annotations

import errno
import hashlib
import logging
import os
import threading
import time
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

log = logging.getLogger("reprocrowd.locks")

#: Beside the default registry, on every system; not from the configuration, which other processes may not share.
#: ``$REPROCROWD_LOCK_DIR`` overrides it (tests do): every process touching the same packages must use the same one.
DEFAULT_LOCK_DIR = "~/.local/share/reprocrowd/locks"


def lock_dir() -> Path:
    # Absolute: a relative override would name another folder in a process started elsewhere (the service, rc, a script).
    return Path(os.path.abspath(Path(os.environ.get("REPROCROWD_LOCK_DIR") or DEFAULT_LOCK_DIR).expanduser()))


#: OS locks are per open file, so one process must not lock the same file twice: one FileLock per path.
_locks: dict[str, FileLock] = {}
_locks_guard = threading.Lock()


def file_lock(path: Path) -> FileLock:
    """The lock on ``path`` (created when first taken), shared by everything in this process that names the same path."""
    with _locks_guard:
        return _locks.setdefault(str(path), FileLock(path))


def _package_name(root: Path) -> str:
    """The package folder's name among the lock files. A folder that doesn't exist (yet, or any more) is named by its path."""
    try:
        st = root.stat()
        return f"package-{st.st_dev:x}-{st.st_ino:x}"
    except OSError:
        return f"path-{hashlib.sha256(os.path.normcase(os.path.abspath(root)).encode()).hexdigest()[:32]}"


def package_lock(root: Path) -> FileLock:
    """The lock of the package folder ``root``."""
    return file_lock(lock_dir() / f"{_package_name(root)}.lock")


def history_lock(root: Path) -> FileLock:
    """Serialize local history independently of package edits and running jobs."""
    return file_lock(lock_dir() / f"{_package_name(root)}.history.lock")


def provenance_lock(root: Path) -> FileLock:
    """Serialize changes to the local workflow baseline and edit record."""
    return file_lock(lock_dir() / f"{_package_name(root)}.provenance.lock")


def job_slot(root: Path) -> Path:
    """The lock file held by the process running a job in the package folder ``root``, for as long as the job runs. Its
    holder is never in doubt: the system releases the lock when the process ends, however it ends."""
    return lock_dir() / f"{_package_name(root)}.job.lock"


def automation_slot(root: Path) -> Path:
    """Likewise, the lock file held by the process running an automated workflow in the package folder ``root``: also
    between its jobs, when nobody holds the job slot."""
    return lock_dir() / f"{_package_name(root)}.automation.lock"


_held_here: set[str] = set()  # the paths of the Held locks this process has
_held_guard = threading.Lock()  # a Held's mark changes with its OS lock; probes in this process take turns


class Held:
    """A lock this process holds on a file, released by any of its threads (a job is started by one and ended by another)."""

    def __init__(self, path: Path, fd: int | None):
        self._path, self._fd = path, fd

    def release(self) -> None:
        with _held_guard:
            fd, self._fd = self._fd, None
            try:
                if fd is not None:
                    _release(fd)
            finally:
                _held_here.discard(str(self._path))  # after the OS lock: never "not ours" while it is still held


def hold(path: Path, tries: int = 5) -> Held | None:
    """Take the lock on ``path`` without waiting, or None while already held. A few quick retries ride out a
    probe of the same file. Where it can't be locked at all (see FileLock), a Held that excludes only threads in this process."""
    for attempt in range(tries):
        with _held_guard:
            if str(path) in _held_here:
                return None
            fd = _acquire(path, blocking=False)
            if fd is not _BUSY:
                _held_here.add(str(path))
                return Held(path, fd)
        if attempt < tries - 1:
            time.sleep(0.01)
    return None


def held_elsewhere(path: Path, tries: int = 5) -> bool:
    """Whether another process holds the lock on ``path`` (never when this process holds it through ``hold``)."""
    for attempt in range(tries):
        with _held_guard:
            if str(path) in _held_here:
                return False
            busy = _probe_once(path)
        if not busy:  # free, or can't be told
            return False
        if attempt < tries - 1:
            time.sleep(0.01)  # it may be another process's probe, which lets go at once
    return True


def probe(path: Path, tries: int = 5) -> bool | None:
    """Whether another process (or another open file in this one) holds the lock on ``path``; None when it can't be told.
    Busy only if it stays busy over a few quick retries, so another probe isn't taken for a holder."""
    for attempt in range(tries):
        with _held_guard:
            busy = _probe_once(path)
        if not busy:
            return busy
        if attempt < tries - 1:
            time.sleep(0.01)
    return True


def _probe_once(path: Path) -> bool | None:
    fd = _acquire(path, blocking=False)
    if fd is _BUSY:
        return True
    if fd is None:
        return None
    _release(fd)
    return False


class FileLock:
    """Reentrant for the thread that holds it, exclusive across threads and processes.

    Where the lock file can't be made or locked (a lock folder that can't be written, a file system without locks), it
    keeps out only this process's threads, as package locks did before, and logs why once, rather than make the package
    unusable.
    """

    def __init__(self, path: Path):
        self.path = path
        self._rlock = threading.RLock()
        self._depth = 0  # changed only by the thread holding _rlock
        self._owner: int | None = None  # that thread
        self._fd: int | None = None

    def held_by_current_thread(self) -> bool:
        """Whether leaving a nested acquisition would still leave this thread holding the lock."""
        return self._owner == threading.get_ident()

    def acquire(self, blocking: bool = True) -> bool:
        """Like ``threading.RLock.acquire``; without ``blocking``, False while another thread or process holds it."""
        if not self._rlock.acquire(blocking):
            return False
        try:
            if self._depth == 0:
                fd = _acquire(self.path, blocking)
                if fd is _BUSY:
                    self._rlock.release()
                    return False
                self._fd = fd
                self._owner = threading.get_ident()
            self._depth += 1
        except BaseException:
            self._rlock.release()
            raise
        return True

    def release(self) -> None:
        # Checked first: a release from another thread must not drop the file lock its holder still relies on.
        if self._owner != threading.get_ident():
            raise RuntimeError("cannot release un-acquired lock")
        try:
            self._depth -= 1
            if self._depth == 0:
                self._owner = None
                if self._fd is not None:
                    fd, self._fd = self._fd, None
                    _release(fd)
        finally:
            self._rlock.release()

    def __enter__(self) -> FileLock:
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


_warned: set[str] = set()


def _unlocked(path: Path, why: OSError) -> None:
    if str(path) not in _warned:
        _warned.add(str(path))
        log.warning("%s can't be locked against other processes (%s); only this process's threads are kept out", path, why)


_BUSY = -1  # held elsewhere, from a lock that was not to wait


def _acquire(path: Path, blocking: bool = True) -> int | None:
    """The locked file's descriptor; None when it can't be locked at all (see FileLock), _BUSY when held and not blocking."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        _unlocked(path, e)
        return None
    try:
        if os.name == "nt":
            # LK_LOCK gives up after ten seconds; a package can be held longer (an archive being written), so wait.
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # the first byte; the file is at offset 0
                    break
                except OSError as e:
                    if e.errno not in (errno.EACCES, errno.EDEADLK):
                        raise
                    if not blocking:
                        os.close(fd)
                        return _BUSY
                    time.sleep(0.02)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return _BUSY
    except OSError as e:
        os.close(fd)
        if e.errno in (errno.ENOLCK, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EINVAL):  # no locks on this file system
            _unlocked(path, e)
            return None
        raise
    except BaseException:
        os.close(fd)
        raise
    return fd


def _release(fd: int) -> None:
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)  # releases it in any case
