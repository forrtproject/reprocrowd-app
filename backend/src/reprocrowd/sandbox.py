"""OS isolation and child-process cleanup for backend-owned execution."""
from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

log = logging.getLogger(__name__)

Backend = Literal["macos_sandbox_exec", "linux_bwrap", "none"]
WINDOWS_DETAIL = (
    "OS sandbox enforcement is inactive on Windows; copy-first staging, clean "
    "environment, and proxy restrictions apply."
)
_UNCONFINED = "The child can access host files and the network with the user's permissions."
_MACOS_RISKS = [
    "Host files outside the explicit read denials remain readable.",
    "Explicitly allowed libraries are readable and can load native code.",
    "Process-group cleanup cannot attribute a reparented child in a new session.",
]


@dataclass(frozen=True)
class SandboxCapability:
    platform: str
    backend: Backend
    available: bool
    active_on_platform: bool
    detail: str
    probe_verified: bool = False
    residual_risks: list[str] = field(default_factory=list)


class IsolationUnavailableError(RuntimeError):
    """The requested OS enforcement could not be verified."""


class ProcessTreeTerminationError(RuntimeError):
    """A child process survived cleanup."""


def _real(path: Path | str) -> Path:
    return Path(os.path.realpath(path))


def _path_rule(path: Path | str, *, subtree: bool = False) -> str:
    return f'({"subpath" if subtree else "literal"} {json.dumps(str(_real(path)), ensure_ascii=False)})'


def _read_rule(path: Path) -> str:
    return _path_rule(path, subtree=path.is_dir())


def build_macos_profile(
    scratch: Path,
    read_allow: list[Path],
    read_deny: list[Path],
    *,
    allow_localhost: bool = False,
    restrict_reads: bool = False,
    output_file: Path | None = None,
    stream_files: list[Path] | tuple[Path, ...] = (),
) -> str:
    """Seatbelt applies the last matching path rule, so narrow read grants come last. ``stream_files``: the log the child
    inherits as stdout/stderr, which it may stat but not read (Python before 3.10 drops a standard stream it can't fstat)."""
    rules = ["(version 1)", "(allow default)", "(deny network*)"]
    if allow_localhost:
        rules.extend([
            '(allow network-bind network-inbound (local ip "localhost:*"))',
            '(allow network-outbound (remote ip "localhost:*"))',
        ])
    write_rules = [
        _path_rule(scratch, subtree=True),
        *(_path_rule(p) for p in ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty")),
        _path_rule("/dev/fd", subtree=True),
    ]
    if output_file is not None:
        write_rules.append(_path_rule(output_file))
    rules.extend(["(deny file-write*)", f'(allow file-write* {" ".join(write_rules)})'])
    if restrict_reads:
        rules.extend([
            "(deny file-read-data)",
            # dyld opens the root directory for relative lookups of OS files.
            f'(allow file-read-data {_path_rule("/")})',
            "(deny mach-lookup)",
        ])
    denied = [*dict.fromkeys(map(_real, [Path.home(), *read_deny]))]
    rules.extend(f"(deny file-read* {_path_rule(p, subtree=True)})" for p in denied)
    allowed = [scratch, *read_allow]
    if output_file is not None:
        allowed.append(output_file)
    rules.extend(f"(allow file-read* {_read_rule(p)})" for p in allowed)
    if restrict_reads:
        rules.extend(f"(allow file-read-data {_read_rule(p)})" for p in allowed)
    # realpath(3), used by R to load packages, stats the ancestors of a library.
    # These literals permit traversal without exposing their directory contents.
    ancestors = dict.fromkeys(parent for path in allowed for parent in _real(path).parents
                             if any(parent.is_relative_to(p) for p in denied))
    rules.extend(f"(allow file-read-metadata file-test-existence {_path_rule(p)})" for p in ancestors)
    rules.extend(f"(allow file-read-metadata {_path_rule(p)})" for p in stream_files)
    rules.extend([
        "(deny signal)",
        "(allow signal (target same-sandbox))",
        '(deny mach-lookup (global-name "com.apple.pasteboard.1")'
        ' (global-name "com.apple.pboard") (global-name "com.apple.coreservices.launchservicesd")'
        ' (global-name "com.apple.lsd.open"))',
    ])
    return "\n".join(rules)


def linux_runtime_mounts() -> list[str]:
    cmd: list[str] = []
    for name in (
        "/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/opt",
        "/etc/alternatives", "/etc/fonts", "/etc/ld.so.cache", "/etc/ld.so.conf",
        "/etc/ld.so.conf.d", "/etc/localtime", "/etc/R", "/etc/passwd", "/etc/group",
    ):
        if Path(name).exists():
            cmd.extend(["--ro-bind", name, name])
    return cmd


def _linux_command(
    program: str,
    argv: list[str],
    scratch: Path,
    read_allow: list[Path],
    read_deny: list[Path],
    output_file: Path | None,
) -> list[str]:
    # Mount only runtime paths. In particular, host sockets under /run and /tmp,
    # credentials in /etc, and the original /proc and /dev stay outside the sandbox.
    cmd = [
        program, "--die-with-parent", "--unshare-net", "--unshare-pid", "--unshare-ipc",
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/home",
    ]
    cmd.extend(linux_runtime_mounts())
    # Hide explicit denials within the system mounts before restoring narrow grants.
    readonly = {Path("/home"), Path("/proc")}
    denied = sorted(set(map(_real, [Path.home(), *read_deny])), key=lambda p: len(p.parts))
    for path in denied:
        if any(path.is_relative_to(parent) for parent in readonly):
            continue
        if path.is_dir():
            cmd.extend(["--tmpfs", str(path)])
            readonly.add(path)
        elif path.is_file():
            cmd.extend(["--ro-bind", "/dev/null", str(path)])
    for path in dict.fromkeys(map(_real, read_allow)):
        cmd.extend(["--ro-bind", str(path), str(path)])
    cmd.extend(["--bind", str(scratch), str(scratch)])
    if output_file is not None:
        cmd.extend(["--bind", str(output_file), str(output_file)])
    for path in sorted(readonly - {scratch}):
        cmd.extend(["--remount-ro", str(path)])
    cmd.extend(["--remount-ro", "/", "--", *argv])
    return cmd


def _platform() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    return sys.platform


def _backend_command(
    backend: Backend,
    program: str,
    argv: list[str],
    scratch: Path,
    read_allow: list[Path],
    read_deny: list[Path],
    *,
    allow_localhost: bool = False,
    restrict_reads: bool = False,
    output_file: Path | None = None,
    stream_files: list[Path] | tuple[Path, ...] = (),
) -> list[str]:
    if backend == "macos_sandbox_exec":
        profile = build_macos_profile(
            scratch, read_allow, read_deny, allow_localhost=allow_localhost, restrict_reads=restrict_reads,
            output_file=output_file, stream_files=stream_files,
        )
        return [program, "-p", profile, *argv]
    return _linux_command(program, argv, scratch, read_allow, read_deny, output_file)


def _self_test(backend: Backend, program: str) -> None:
    with tempfile.TemporaryDirectory(prefix="reprocrowd-sandbox-probe-") as directory, socket.socket() as listener:
        root = _real(directory)
        scratch = root / "scratch"
        denied = root / "denied"
        scratch.mkdir()
        denied.mkdir()
        secret = denied / "secret"
        secret.write_text("synthetic sandbox probe")
        outside = root / "outside"
        inside = scratch / "inside"
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        shell_test = """
set -eu
printf ok > "$1"
"""
        # macOS has a system Perl. Linux /dev/tcp is a Bash built-in, so this
        # probe needs neither a Python installation path nor external networking.
        if backend == "macos_sandbox_exec":
            shell_test += """
/usr/bin/perl -MErrno=EPERM -MIO::Socket::INET -e '
  exit 31 if open(my $outside, ">", $ARGV[0]) || $! != EPERM;
  exit 32 if open(my $secret, "<", $ARGV[1]) || $! != EPERM;
  exit 33 if IO::Socket::INET->new(PeerAddr => "127.0.0.1", PeerPort => $ARGV[2], Timeout => 2) || $! != EPERM;
' "$2" "$3" "$4"
"""
            shell = "/bin/sh"
        else:
            shell_test += """
if (printf unexpected > "$2") 2>/dev/null; then exit 31; fi
if cat "$3" >/dev/null 2>&1; then exit 32; fi
if (true > "/dev/tcp/127.0.0.1/$4") 2>/dev/null; then exit 33; fi
"""
            shell = "/bin/bash"
        argv = [shell, "-c", shell_test, "sandbox-probe", str(inside), str(outside), str(secret),
                str(listener.getsockname()[1])]
        command = _backend_command(backend, program, argv, scratch, [], [denied])
        check = subprocess.run(
            command, cwd=scratch, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            capture_output=True, text=True, timeout=10,
        )
        if check.returncode or not inside.is_file() or inside.read_text() != "ok" or outside.exists():
            detail = check.stderr.strip()
            raise IsolationUnavailableError(f"Sandbox self-test failed (exit {check.returncode}). {detail}".strip())


@lru_cache(maxsize=1)
def probe_sandbox() -> SandboxCapability:
    """Test actual confinement before advertising the backend as usable."""
    platform = _platform()
    if platform == "windows":
        return SandboxCapability(platform, "none", False, False, WINDOWS_DETAIL, residual_risks=[_UNCONFINED])
    if platform == "darwin":
        backend, executable, risks = "macos_sandbox_exec", "sandbox-exec", _MACOS_RISKS
    elif platform == "linux":
        backend, executable, risks = "linux_bwrap", "bwrap", [
            "Files in system mounts and explicitly allowed runtime paths are readable.",
        ]
    else:
        return SandboxCapability(platform, "none", False, False, "No OS sandbox backend is defined for this platform.",
                                 residual_risks=[_UNCONFINED])
    program = shutil.which(executable)
    if program is None:
        return SandboxCapability(platform, backend, False, True, f"{executable} was not found on PATH.",
                                 residual_risks=[_UNCONFINED])
    try:
        _self_test(backend, program)
    except (IsolationUnavailableError, OSError, subprocess.SubprocessError) as error:
        return SandboxCapability(platform, backend, False, True, str(error), residual_risks=[_UNCONFINED])
    return SandboxCapability(platform, backend, True, True,
                             "Verified: the workspace is writable; host writes, reads of private files, and host networking are denied.",
                             probe_verified=True, residual_risks=list(risks))


def wrap_command(
    argv: list[str],
    *,
    scratch: Path,
    read_allow: list[Path],
    read_deny: list[Path],
    allow_localhost: bool = False,
    enforce_sandbox: bool = True,
    allow_unconfined: bool = False,
    restrict_reads: bool = False,
    output_file: Path | None = None,
    stream_files: list[Path] | tuple[Path, ...] = (),
) -> tuple[list[str], dict[str, Any]]:
    capability = probe_sandbox()
    executable = {"macos_sandbox_exec": "sandbox-exec", "linux_bwrap": "bwrap"}.get(capability.backend)
    program = shutil.which(executable) if enforce_sandbox and capability.available and executable else None
    confined = program is not None
    if enforce_sandbox and capability.platform != "windows" and not confined and not allow_unconfined:
        detail = capability.detail if not capability.available else f"{executable} is no longer on PATH."
        raise IsolationUnavailableError(detail)

    # Bubblewrap's private loopback never routes to host localhost.
    localhost_allowed = confined and capability.backend == "macos_sandbox_exec" and allow_localhost
    risks = list(capability.residual_risks) if confined else [_UNCONFINED]
    if restrict_reads and confined and capability.platform == "darwin":
        risks.remove(_MACOS_RISKS[0])
    if localhost_allowed:
        risks.append("Host localhost services are reachable.")
    meta = {
        "requested_policy": "sandboxed" if enforce_sandbox else "unconfined",
        "platform": capability.platform,
        "backend": capability.backend if confined else "none",
        "confined": confined,
        "fs_write_confined": confined,
        "home_read_denied": confined,
        "network_denied_by": capability.backend if confined else "proxy",
        "localhost_allowed": localhost_allowed,
        "sandbox_inactive_platform": None if capability.active_on_platform else capability.platform,
        "override_unconfined": enforce_sandbox and capability.platform != "windows" and not confined and allow_unconfined,
        "residual_risks": risks,
    }
    if program:
        if output_file is not None:
            output_file = _real(output_file)
        argv = _backend_command(
            capability.backend, program, argv, _real(scratch), read_allow, read_deny,
            allow_localhost=localhost_allowed, restrict_reads=restrict_reads, output_file=output_file,
            stream_files=stream_files,
        )
    return argv, meta


# ---------- Windows process containment ----------
# Windows has no process groups that a signal reaches. A child is created suspended, put into its own Job Object that kills
# every member when its handle closes, and only then resumed, so nothing it starts can run outside the job. The service puts
# itself into such a job too (contain_service), so an abrupt end of the service (the Desktop app's kill) ends every child.
# None of this confines what a child may read, write or reach on the network.

_CREATE_SUSPENDED = 0x00000004
_KILL_ON_JOB_CLOSE = 0x2000
_EXTENDED_LIMITS = 9
_service_job: int | None = None


@lru_cache(maxsize=1)
def _win32() -> Any:
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    nt = ctypes.WinDLL("ntdll")
    H, B, D = wintypes.HANDLE, wintypes.BOOL, wintypes.DWORD
    for name, args, res in (
        ("CreateJobObjectW", [ctypes.c_void_p, wintypes.LPCWSTR], H),
        ("SetInformationJobObject", [H, ctypes.c_int, ctypes.c_void_p, D], B),
        ("AssignProcessToJobObject", [H, H], B),
        ("TerminateJobObject", [H, wintypes.UINT], B),
        ("CloseHandle", [H], B),
        ("GetCurrentProcess", [], H),
        ("OpenProcess", [D, B, D], H),
        ("TerminateProcess", [H, wintypes.UINT], B),
        ("WaitForSingleObject", [H, D], D),
        ("GetProcessTimes", [H, *[ctypes.POINTER(wintypes.FILETIME)] * 4], B),
        ("CreateToolhelp32Snapshot", [D, D], H),
        ("Process32FirstW", [H, ctypes.POINTER(ProcessEntry)], B),
        ("Process32NextW", [H, ctypes.POINTER(ProcessEntry)], B),
    ):
        fn = getattr(k, name)
        fn.argtypes, fn.restype = args, res
    nt.NtResumeProcess.argtypes, nt.NtResumeProcess.restype = [H], ctypes.c_long
    return SimpleNamespace(ctypes=ctypes, wintypes=wintypes, k=k, nt=nt, ExtendedLimits=ExtendedLimits, ProcessEntry=ProcessEntry)


def _new_job() -> int | None:
    w = _win32()
    job = w.k.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = w.ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
    if not w.k.SetInformationJobObject(job, _EXTENDED_LIMITS, w.ctypes.byref(limits), w.ctypes.sizeof(limits)):
        w.k.CloseHandle(job)
        return None
    return job


def assign_to_job_object(proc: subprocess.Popen) -> bool:
    """Put a Windows child into its own kill-on-close Job Object; False if Windows refused (cleanup then walks the tree)."""
    if os.name != "nt":
        return False
    if getattr(proc, "_reprocrowd_job", None):
        return True
    w = _win32()
    job = _new_job()
    if job is None:
        return False
    if not w.k.AssignProcessToJobObject(job, int(proc._handle)):
        w.k.CloseHandle(job)
        return False
    proc._reprocrowd_job = job
    return True


def _created(handle: int) -> int | None:
    w = _win32()
    times = [w.wintypes.FILETIME() for _ in range(4)]
    if not w.k.GetProcessTimes(handle, *map(w.ctypes.byref, times)):
        return None
    return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime


def popen(argv: list[str], **kwargs: Any) -> subprocess.Popen:
    """Start a child that kill_process_tree can end together with everything it starts: in a new session on POSIX; on
    Windows, created suspended and resumed only once it is inside its own kill-on-close Job Object."""
    if os.name != "nt":
        return subprocess.Popen(argv, start_new_session=True, **kwargs)
    flags = kwargs.pop("creationflags", 0) | subprocess.CREATE_NEW_PROCESS_GROUP | _CREATE_SUSPENDED
    proc = subprocess.Popen(argv, creationflags=flags, **kwargs)
    try:
        proc._reprocrowd_created = _created(int(proc._handle))
        if not assign_to_job_object(proc):
            log.warning("pid %s is not in a Job Object; cleanup falls back to ending its process tree", proc.pid)
    finally:
        resumed = _win32().nt.NtResumeProcess(int(proc._handle)) == 0
    if not resumed:
        proc.kill()
        proc.wait()
        raise OSError(f"could not resume {argv[0]}")
    return proc


def contain_service() -> bool:
    """Windows: put this process into a kill-on-close Job Object that it never closes. When the service ends, however it ends,
    Windows closes the handle and ends every process the service started."""
    global _service_job
    if os.name != "nt" or _service_job is not None:
        return _service_job is not None
    w = _win32()
    job = _new_job()
    if job is None or not w.k.AssignProcessToJobObject(job, w.k.GetCurrentProcess()):
        if job is not None:
            w.k.CloseHandle(job)
        log.warning("the service is not in a Job Object; children started by it can outlive an abrupt stop")
        return False
    _service_job = job
    return True


def _windows_descendants(proc: subprocess.Popen) -> list[int]:
    """Process handles of the live descendants of ``proc``, also when it has already exited. A recycled pid is told apart by
    its creation time, which can't precede that of the process that started it."""
    w = _win32()
    snapshot = w.k.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == w.wintypes.HANDLE(-1).value:
        return []
    children: dict[int, list[int]] = {}
    try:
        entry = w.ProcessEntry()
        entry.dwSize = w.ctypes.sizeof(entry)
        ok = w.k.Process32FirstW(snapshot, w.ctypes.byref(entry))
        while ok:
            children.setdefault(entry.th32ParentProcessID, []).append(entry.th32ProcessID)
            ok = w.k.Process32NextW(snapshot, w.ctypes.byref(entry))
    finally:
        w.k.CloseHandle(snapshot)
    handles: list[int] = []
    queue = [(proc.pid, getattr(proc, "_reprocrowd_created", None) or _created(int(proc._handle)) or 0)]
    seen = {proc.pid}
    while queue:
        parent, born = queue.pop()
        for pid in children.get(parent, []):
            if pid in seen:
                continue
            seen.add(pid)
            handle = w.k.OpenProcess(0x0001 | 0x1000 | 0x00100000, False, pid)  # terminate, query, synchronize
            if not handle:
                continue
            created = _created(handle)
            if created is None or created < born:
                w.k.CloseHandle(handle)
                continue
            handles.append(handle)
            queue.append((pid, created))
    return handles


def _end_windows_tree(proc: subprocess.Popen) -> None:
    w = _win32()
    for _ in range(5):  # a descendant may start another while the tree is ended
        if proc.poll() is None:
            proc.kill()
        handles = _windows_descendants(proc)
        if not handles:
            return
        for handle in handles:
            w.k.TerminateProcess(handle, 1)
            w.k.WaitForSingleObject(handle, 2000)
            w.k.CloseHandle(handle)
    if handles := _windows_descendants(proc):
        for handle in handles:
            w.k.CloseHandle(handle)
        raise ProcessTreeTerminationError(f"Descendants of process {proc.pid} survived termination.")


def _processes() -> list[tuple[int, int, int]]:
    """Snapshot live pids, parents and groups, ignoring already terminated zombies."""
    try:
        result = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,pgid=,stat="], capture_output=True, text=True, check=True, timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return [(int(pid), int(parent), int(group)) for pid, parent, group, state in
            (line.split() for line in result.stdout.splitlines()) if not state.startswith("Z")]


def _send(target: int, sig: signal.Signals) -> bool:
    try:
        os.kill(target, sig)
    except ProcessLookupError:
        return False
    return True


def kill_process_tree(proc: subprocess.Popen, grace_s: float = 5.0) -> None:
    """Reap the isolated process group even if its leader already exited."""
    if os.name == "nt":
        job = getattr(proc, "_reprocrowd_job", None)
        if job:
            k = _win32().k
            k.TerminateJobObject(job, 1)
            if not k.CloseHandle(job):
                raise ProcessTreeTerminationError("Could not close the Windows Job Object.")
            proc._reprocrowd_job = None
        else:
            _end_windows_tree(proc)
        proc.wait(timeout=max(1.0, grace_s))
        return

    pid = proc.pid
    group = pid
    if proc.poll() is None:
        try:
            if os.getpgid(pid) != pid:
                # A Popen caller forgot start_new_session. Never signal our own group.
                group = None
        except ProcessLookupError:
            pass
    targets = {pid}
    detached: set[int] = set()
    processes = _processes()
    while True:
        children = {p for p, parent, _ in processes if parent in targets} - targets
        if not children:
            break
        targets.update(children)
    detached.update(p for p, _, g in processes if p in targets and g != group and p != pid)

    def send(sig: signal.Signals) -> None:
        if group is not None:
            try:
                os.killpg(group, sig)
            except ProcessLookupError:
                pass
        elif proc.poll() is None:
            _send(pid, sig)
        for child in detached:
            _send(child, sig)

    def survivors() -> bool:
        proc.poll()
        return any(g == group or p in detached or p == pid for p, _, g in _processes())

    send(signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, grace_s)
    while survivors() and time.monotonic() < deadline:
        time.sleep(0.025)
    if survivors():
        send(signal.SIGKILL)
        deadline = time.monotonic() + 1
        while survivors() and time.monotonic() < deadline:
            time.sleep(0.025)
            send(signal.SIGKILL)
        if survivors():
            raise ProcessTreeTerminationError(f"Process group {pid} survived SIGKILL.")
    proc.wait(timeout=1)
