import os
import shutil
import signal
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from reprocrowd import sandbox

macos = pytest.mark.skipif(sys.platform != "darwin", reason="requires live macOS Seatbelt")


@pytest.fixture
def scratch(tmp_path):
    folder = tmp_path / "scratch"
    folder.mkdir()
    return folder


def _mac_python(code, scratch, *, args=(), read_allow=(), read_deny=(), allow_localhost=False):
    argv, meta = sandbox.wrap_command(
        ["/usr/bin/python3", "-c", code, *map(str, args)], scratch=scratch,
        read_allow=list(read_allow), read_deny=list(read_deny), allow_localhost=allow_localhost,
    )
    assert meta["confined"] and meta["fs_write_confined"] and meta["home_read_denied"]
    assert meta["network_denied_by"] == "macos_sandbox_exec"
    assert meta["localhost_allowed"] is allow_localhost
    subprocess.run(argv, cwd=scratch, check=True, timeout=10)


@macos
def test_live_probe_and_profile_paths(tmp_path, scratch):
    capability = sandbox.probe_sandbox()
    assert capability.available and capability.probe_verified, capability.detail
    alias = tmp_path / "scratch-alias"
    alias.symlink_to(scratch, target_is_directory=True)
    profile = sandbox.build_macos_profile(alias, [], [])
    assert str(scratch.resolve()) in profile
    assert str(alias) not in profile


@macos
def test_live_writes_reads_and_library_exceptions(tmp_path, scratch):
    denied = tmp_path / "private"
    library = denied / "library"
    library.mkdir(parents=True)
    secret = denied / "synthetic-secret"
    secret.write_text("test-only secret")
    allowed = library / "fake_module.py"
    allowed.write_text("x = 42\n")
    outside = tmp_path / "outside"
    _mac_python("""
import errno, sys
from pathlib import Path
assert Path(sys.argv[1]).read_text() == 'x = 42\\n'
Path('inside').write_text('ok')
for target, mode in [(sys.argv[2], 'r'), (sys.argv[3], 'w')]:
    try:
        open(target, mode).close()
    except PermissionError as error:
        assert error.errno == errno.EPERM, error
    else:
        raise AssertionError((target, mode))
""", scratch, args=[allowed, secret, outside], read_allow=[library], read_deny=[denied])
    assert (scratch / "inside").read_text() == "ok"
    assert not outside.exists()


@macos
def test_live_home_denial_and_r_user_libraries(scratch, monkeypatch, tmp_path):
    rscript = shutil.which("Rscript")
    if not rscript:
        pytest.skip("Rscript is required")
    lookup = subprocess.run(
        [rscript, "--vanilla", "-e",
         'stopifnot(requireNamespace("here", quietly=TRUE), requireNamespace("jsonlite", quietly=TRUE)); '
         'cat(unique(dirname(c(find.package("here"), find.package("jsonlite")))), sep="\\n")'],
        capture_output=True, text=True, timeout=10,
    )
    if lookup.returncode:
        pytest.skip("installed here and jsonlite R packages required")
    libraries = [Path(line) for line in lookup.stdout.splitlines()]
    home = tmp_path / "home"
    home.mkdir()
    secret = home / "secret"
    secret.write_text("test-only synthetic home secret")
    monkeypatch.setenv("HOME", str(home))
    _mac_python("""
import errno, sys
try:
    open(sys.argv[1]).close()
except PermissionError as error:
    assert error.errno == errno.EPERM
else:
    raise AssertionError('read synthetic home secret')
""", scratch, args=[secret])
    argv, meta = sandbox.wrap_command(
        [rscript, "--vanilla", "-e",
         'here::i_am(".anchor"); stopifnot(here::here() == getwd(), jsonlite::toJSON(42) == "[42]")'],
        scratch=scratch, read_allow=libraries, read_deny=[Path.home(), *(p.parent for p in libraries)],
    )
    assert meta["confined"]
    (scratch / ".anchor").touch()
    env = dict(os.environ, HOME=str(scratch), R_LIBS=os.pathsep.join(map(str, libraries)), TMPDIR=str(scratch))
    subprocess.run(argv, cwd=scratch, env=env, check=True, timeout=10)


@macos
def test_live_cannot_signal_unrelated_process(scratch):
    with subprocess.Popen(["/bin/sleep", "30"], start_new_session=True) as host:
        try:
            _mac_python("""
import errno, os, signal, sys
try:
    os.kill(int(sys.argv[1]), signal.SIGTERM)
except PermissionError as error:
    assert error.errno == errno.EPERM
else:
    raise AssertionError('signalled host process')
""", scratch, args=[host.pid])
            assert host.poll() is None
        finally:
            sandbox.kill_process_tree(host, grace_s=0.1)


@macos
def test_strict_profile_isolates_single_input_and_output_file(tmp_path, scratch):
    source = tmp_path / "input.rds"
    source.write_text("test bytes")
    output = tmp_path / "output.json"
    output.touch()
    sibling = tmp_path / "unrelated.txt"
    sibling.write_text("synthetic private data")
    script = """
set -eu
test "$(cat "$1")" = 'test bytes'
printf 'evidence' > "$2"
if cat "$3" >/dev/null 2>&1; then exit 31; fi
if (printf unexpected > "$1") 2>/dev/null; then exit 32; fi
if (printf unexpected > "$4") 2>/dev/null; then exit 33; fi
"""
    read_allow = [source, *(Path(p) for p in ("/bin", "/usr/bin", "/usr/lib", "/System", "/dev"))]
    argv, meta = sandbox.wrap_command(
        ["/bin/sh", "-c", script, "strict-probe", str(source), str(output), str(sibling), str(tmp_path / "new")],
        scratch=scratch, read_allow=read_allow, read_deny=[], restrict_reads=True, output_file=output,
    )
    assert meta["confined"]
    subprocess.run(argv, cwd=scratch, capture_output=True, check=True, timeout=10)
    assert output.read_text() == "evidence"
    assert source.read_text() == "test bytes"


@macos
@pytest.mark.parametrize("localhost", [False, True])
def test_live_network_default_denied_and_opt_in_localhost(scratch, localhost):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        _mac_python("""
import errno, socket, sys
try:
    conn = socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=2)
except PermissionError as error:
    assert sys.argv[2] == 'False' and error.errno == errno.EPERM
else:
    conn.close()
    assert sys.argv[2] == 'True'
""", scratch, args=[listener.getsockname()[1], localhost], allow_localhost=localhost)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
@pytest.mark.parametrize("detached", [False, True])
def test_kill_process_tree_reaps_background_child(detached):
    code = """
import subprocess, sys
child = subprocess.Popen(
    [sys.executable, "-c", "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); print('ready',flush=True); time.sleep(30)"],
    stdout=subprocess.PIPE, text=True, start_new_session=sys.argv[1] == "True",
)
assert child.stdout.readline().strip() == "ready"
print(child.pid, flush=True)
if sys.argv[1] == "True":
    child.wait()
"""
    with subprocess.Popen([sys.executable, "-c", code, str(detached)], stdout=subprocess.PIPE,
                          text=True, start_new_session=True) as parent:
        pid = int(parent.stdout.readline())
        try:
            if not detached:
                parent.wait(timeout=5)
            sandbox.kill_process_tree(parent, grace_s=0.1)
            assert all(child != pid for child, _, _ in sandbox._processes())
        finally:
            if any(child == pid for child, _, _ in sandbox._processes()):
                os.kill(pid, signal.SIGKILL)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_kill_process_tree_skips_ps_for_already_exited_process(monkeypatch):
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    proc.wait(timeout=10)
    monkeypatch.setattr(sandbox, "_processes", lambda: (_ for _ in ()).throw(AssertionError("ps should not be spawned")))
    sandbox.kill_process_tree(proc, grace_s=0.1)


def test_windows_inactive(monkeypatch, scratch):
    sandbox.probe_sandbox.cache_clear()
    monkeypatch.setattr(sandbox, "_platform", lambda: "windows")
    try:
        capability = sandbox.probe_sandbox()
        assert capability.backend == "none"
        assert capability.detail == sandbox.WINDOWS_DETAIL
        assert not capability.active_on_platform and not capability.available
        argv, meta = sandbox.wrap_command(["python"], scratch=scratch, read_allow=[], read_deny=[])
        assert argv == ["python"]
        assert not meta["confined"] and not meta["override_unconfined"]
        assert meta["sandbox_inactive_platform"] == "windows"
    finally:
        sandbox.probe_sandbox.cache_clear()


def test_enforcement_refuses_unavailable_sandbox(monkeypatch, scratch):
    unavailable = sandbox.SandboxCapability("linux", "linux_bwrap", False, True, "test failure")
    monkeypatch.setattr(sandbox, "probe_sandbox", lambda: unavailable)
    with pytest.raises(sandbox.IsolationUnavailableError, match="test failure"):
        sandbox.wrap_command(["python"], scratch=scratch, read_allow=[], read_deny=[])
    argv, meta = sandbox.wrap_command(["python"], scratch=scratch, read_allow=[], read_deny=[], allow_unconfined=True)
    assert argv == ["python"]
    assert not meta["confined"] and meta["override_unconfined"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires Linux bubblewrap")
def test_linux_capability_probe():
    capability = sandbox.probe_sandbox()
    if not capability.available:
        pytest.skip(capability.detail)
    assert capability.backend == "linux_bwrap" and capability.probe_verified
