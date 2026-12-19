"""Package and registry locks hold across processes, not only threads (issue 253)."""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from reprocrowd import locks
from reprocrowd.package import Package

HOLD = """
import sys
from pathlib import Path
from reprocrowd.package import Package
with Package("-", Path(sys.argv[1])).locked():
    print("held", flush=True)
    sys.stdin.readline()
"""


def _holder(root: Path) -> subprocess.Popen:
    p = subprocess.Popen([sys.executable, "-c", HOLD, str(root)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                         env=os.environ.copy())
    assert p.stdout.readline().strip() == "held"
    return p


def test_a_package_locked_by_another_process_waits(tmp_path):
    root = tmp_path / "pkg"
    root.mkdir()
    other = _holder(root)
    got = threading.Event()

    def take():
        with Package("-", root).locked():
            got.set()

    t = threading.Thread(target=take, daemon=True)
    try:
        assert not Package("-", root)._lock.acquire(blocking=False)
        t.start()
        assert not got.wait(0.5), "took a lock another process holds"
    finally:
        other.communicate("\n", timeout=10)
    assert got.wait(10)
    t.join(10)


def test_the_lock_is_reentrant_in_its_thread_and_excludes_other_threads(tmp_path):
    root = tmp_path / "pkg"
    root.mkdir()
    pkg = Package("-", root)
    order = []

    def other():
        with Package("-", root).locked():
            order.append("other")

    with pkg.locked():
        with pkg.locked():  # nested, as edit() inside locked() does
            t = threading.Thread(target=other)
            t.start()
            time.sleep(0.2)
            order.append("self")
    t.join(10)
    assert order == ["self", "other"]


def test_every_spelling_of_a_folder_names_one_lock(tmp_path):
    root = tmp_path / "pkg"
    root.mkdir()
    (tmp_path / "x").mkdir()
    assert locks.package_lock(root) is locks.package_lock(tmp_path / "x" / ".." / "pkg")
    try:
        (tmp_path / "link").symlink_to(root, target_is_directory=True)
    except OSError:
        pytest.skip("no symlinks here")
    assert locks.package_lock(root) is locks.package_lock(tmp_path / "link")


def test_a_lock_folder_that_cant_be_written_keeps_out_only_threads(tmp_path, monkeypatch, caplog):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv("REPROCROWD_LOCK_DIR", str(blocker / "locks"))  # below a file: can't be made
    root = tmp_path / "pkg"
    root.mkdir()
    with Package("-", root).locked():
        pass
    assert "can't be locked against other processes" in caplog.text


def test_a_relative_lock_folder_is_made_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REPROCROWD_LOCK_DIR", "locks")
    assert locks.lock_dir() == tmp_path / "locks"


def test_only_the_holding_thread_can_release(tmp_path):
    root = tmp_path / "pkg"
    root.mkdir()
    lock = Package("-", root)._lock
    errors = []

    def other():
        try:
            lock.release()
        except RuntimeError as e:
            errors.append(e)

    with lock:
        t = threading.Thread(target=other)
        t.start()
        t.join(10)
        assert errors and lock.acquire(blocking=False)  # still held here, so reentrant
        lock.release()
        assert _holder_waits(root)  # and still held against other processes


HOLD_NB = """
import sys
from pathlib import Path
from reprocrowd.package import Package
print("free" if Package("-", Path(sys.argv[1]))._lock.acquire(blocking=False) else "held")
"""


def _holder_waits(root: Path) -> bool:
    out = subprocess.run([sys.executable, "-c", HOLD_NB, str(root)], capture_output=True, text=True, timeout=30, env=os.environ.copy())
    return out.stdout.strip() == "held"
