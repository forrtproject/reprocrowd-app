"""Track B input boundary, shared by model calls, coding agents and analysis runs.

Keep the original package intact. The OS grants children read access only to selected
study inputs. Neither the role picker nor allowing an agent to execute commands
can grant access to scripts or the containers from which they were unpacked.
"""
from __future__ import annotations

import json
import os
import sys
import shutil
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import childenv, sandbox
from .errors import conflict
from .inputs import DATA_EXT, ZIP_DOCUMENTS, guess_role
from .package import Package, Registry
from .schemas.manifest import Resource

# Unknown file types, including archive containers, stay outside the grant.
# A ZIP's extracted data members have their own registered paths.
_ALLOWED = DATA_EXT | ZIP_DOCUMENTS | {"pdf", "md", "rtf", "png", "jpg", "jpeg", "tif", "tiff", "wav", "mp3", "mp4"}
_PRIVATE = (".git", "archive", "jobs", "llm-calls")
# Antigravity's agy keeps its settings and conversations under ~/.gemini (shared with Google's other CLIs).
AGY_STATE = [".gemini"]
# CLIs whose desktop sign-in lives in the system keyring (Secret Service over
# the session D-Bus on Linux, macOS Keychain), which the sandbox does not expose
# unless explicitly listed in MACOS_KEYCHAIN_LOGIN below. Otherwise they work
# inside the sandbox only with an API key from the environment.
KEYRING_LOGIN = {"agy": ("Antigravity", "GEMINI_API_KEY")}
# Claude Code and Antigravity keep their macOS sign-ins in the login keychain
# (Claude Code's Linux sign-in is under ~/.claude; Antigravity's uses Secret
# Service over D-Bus on Linux). sandbox-exec denies reads of the home folder,
# so the keychain file must be readable for these CLIs to sign in on macOS.
# The keychain API still enforces per-item permissions, but the networked CLI
# and its children can read and copy the encrypted file itself: a residual risk
# to host credentials, outside Track B's package-isolation guarantee.
MACOS_KEYCHAIN_LOGIN = {
    "claude": ["Library/Keychains/login.keychain-db"],
    "agy": ["Library/Keychains/login.keychain-db"],
}


def author_code(r: Resource) -> bool:
    return r.reprocrowd.role == "code" or guess_role(r.path) == "code"


def selected(pkg: Package, r: Resource) -> bool:
    """Keep the plan, prompt, execution permissions and evidence in sync."""
    ext = Path(r.path).suffix.lower()[1:]
    if not r.reprocrowd.used or author_code(r) or ext not in _ALLOWED:
        return False
    p = pkg.path(r.path)
    if not p.is_relative_to(pkg.root / "inputs") or p.resolve() != p or not p.is_file() or p.stat().st_nlink != 1:
        return False
    # A renamed ZIP must not expose the code alongside its data. Some allowed
    # formats really are ZIPs. Check their members before granting access.
    if not zipfile.is_zipfile(p):
        return True
    if ext not in ZIP_DOCUMENTS:
        return False
    try:
        with zipfile.ZipFile(p) as z:
            return not any(guess_role(name) == "code" for name in z.namelist())
    except zipfile.BadZipFile:
        return False


@dataclass(frozen=True)
class Access:
    backend: str
    allowed: list[Path]
    hidden: list[Path]

    def require_login(self, argv: list[str], env: Mapping[str, str] | None = None) -> None:
        """Refuse a model CLI that cannot sign in inside this sandbox, before anything is recorded."""
        if self.backend not in ("macos_sandbox_exec", "linux_bwrap"):
            return
        if self.backend == "macos_sandbox_exec" and childenv.cli_name(argv) in MACOS_KEYCHAIN_LOGIN:
            return
        entry = KEYRING_LOGIN.get(Path(argv[0]).stem.lower()) if argv else None
        if entry and not {**os.environ, **(env or {})}.get(entry[1]):
            name, key = entry
            raise conflict("isolation_unavailable", f"{name} keeps its sign-in in the system keyring, which the OS sandbox does not "
                           f"expose. Set {key} to use it in the sandbox, or choose another profile.")

    def wrap(self, argv: list[str], *, scratch: Path | None = None, libraries: tuple[Path, ...] = (),
             logs: tuple[Path, ...] = (), readonly: tuple[Path, ...] = (), root: Path | None = None) -> list[str]:
        """``logs``: the files under jobs/ the child inherits as stdout and stderr. They stay unreadable; the child may only
        stat them, which an older Python needs to keep its standard streams. ``readonly``: folders in the package the child may
        read but not change (the package's isolated libraries)."""
        if self.backend not in ("macos_sandbox_exec", "linux_bwrap"):
            return argv
        root = root or self.hidden[0].parent
        home = Path.home().resolve()
        runtime = [Path(sys.prefix), Path(sys.base_prefix), *libraries]
        program = shutil.which(argv[0])
        if program:
            runtime.extend([Path(program), Path(program).resolve()])
        # An analysis gets a disposable home and no provider credentials. Model
        # CLIs need their own login, caches and network to deliver the request.
        adapter_dir = None
        pkg_parent = None
        state = []
        keychain = []
        if scratch is None:
            cli = Path(argv[0]).stem.lower()
            locations = {
                "codex": [".codex"],
                "claude": [".claude", ".claude.json"],
                "opencode": [".config/opencode", ".local/share/opencode", ".local/state/opencode", ".cache/opencode"],
                "agy": AGY_STATE,
            }
            state = [home / name for name in locations.get(cli, [])]
            keychain = [home / name for name in MACOS_KEYCHAIN_LOGIN.get(childenv.cli_name(argv), [])]  # not claude.py / agy.py
            pkg_dir = Path(__file__).resolve().parent
            if not home.is_relative_to(pkg_dir.parent):
                pkg_parent = pkg_dir.parent
            runtime.extend([pkg_dir, home / ".local/share/uv/python"])
            # A configured interpreter may launch a provider adapter by absolute
            # path. Only sibling Python modules need their contents exposed.
            if len(argv) > 1 and Path(argv[1]).is_absolute() and argv[1].endswith(".py"):
                adapter = Path(argv[1])
                adapter_dir = adapter.parent.resolve()
                runtime.extend(p for p in adapter.parent.glob("*.py") if p.is_file() and not p.is_symlink())
        else:
            state = [scratch.resolve()]
        runtime = [p.resolve() for p in runtime if p.exists() and not home.is_relative_to(p.resolve())]  # not home, nor above it
        if self.backend == "macos_sandbox_exec":
            rules = ["(version 1)", "(allow default)"]
            if scratch is not None:
                rules.extend(["(deny network*)", '(allow network* (local ip "localhost:*"))',
                              "(deny file-read-data)", '(allow file-read-data (literal "/"))'])
                runtime.extend(Path(p) for p in ("/System", "/Library/Frameworks", "/usr", "/bin", "/sbin",
                                                  "/opt/homebrew", "/private/etc", "/private/var/db/timezone", "/dev"))
            rules.append(f"(deny file-read-data (subpath {json.dumps(str(home), ensure_ascii=False)}))")
            for p in [root, *runtime, *state]:
                rules.append(f"(allow file-read-data (subpath {json.dumps(str(p), ensure_ascii=False)}))")
            for p in keychain:
                rules.append(f"(allow file-read-data (literal {json.dumps(str(p), ensure_ascii=False)}))")
            if pkg_parent is not None:
                # Editable installs import reprocrowd from a source tree under $HOME (e.g. mcp_files under -I).
                # A literal allows listing only that parent folder so Python's importer finds the package directory.
                rules.append(f"(allow file-read-data (literal {json.dumps(str(pkg_parent), ensure_ascii=False)}))")
            if adapter_dir is not None:
                # Python lists this directory to discover imports. A literal allows
                # listing only, and the package masks below still take precedence.
                rules.append(f"(allow file-read-data (literal {json.dumps(str(adapter_dir), ensure_ascii=False)}))")
            for p in self.hidden:
                rules.append(f"(deny file-read* file-read-data file-write* (subpath {json.dumps(str(p), ensure_ascii=False)}))")
            for p in self.allowed:
                rules.append(f"(allow file-read* file-read-data (literal {json.dumps(str(p), ensure_ascii=False)}))")
            for p in logs:
                rules.append(f"(allow file-read-metadata (literal {json.dumps(str(p.resolve()), ensure_ascii=False)}))")
            for p in readonly:
                rp = json.dumps(str(p.resolve()), ensure_ascii=False)
                rules.append(f"(allow file-read* file-read-data (subpath {rp}))")
                rules.append(f"(deny file-write* (subpath {rp}))")
            # realpath(3) stats ancestors of readonly libraries when the package root itself is hidden.
            for p in readonly:
                for parent in p.resolve().parents:
                    if any(parent.is_relative_to(h) for h in self.hidden):
                        rules.append(f"(allow file-read-metadata file-test-existence (literal {json.dumps(str(parent), ensure_ascii=False)}))")
            return ["sandbox-exec", "-p", "\n".join(rules), *argv]

        system = sandbox.linux_runtime_mounts()  # --ro-bind src dst triples
        cmd = ["bwrap", "--die-with-parent", "--unshare-pid", "--unshare-ipc", "--proc", "/proc",
               "--dev", "/dev", "--tmpfs", "/tmp", *system]
        if scratch is not None:
            cmd.append("--unshare-net")
        else:
            for name in ("/etc/ssl", "/etc/hosts", "/etc/nsswitch.conf", "/etc/resolv.conf"):
                if Path(name).exists():
                    cmd += ["--ro-bind", name, name]
        for p in dict.fromkeys(runtime):
            cmd += ["--ro-bind", str(p), str(p)]
        # A CLI installed as a link (Claude Code's ~/.local/bin/claude → its versioned binary): the target is bound above
        # (the bound paths are resolved), so the link the PATH lookup finds is made again, pointing at it, unless a bound
        # folder already holds it (a virtual environment's bin/python, an npm global install's /usr/bin/claude).
        bound = [*runtime, *(Path(d) for d in system[2::3])]
        if (program and Path(program).is_symlink() and Path(program).resolve() in runtime
                and not any(Path(program).is_relative_to(p) for p in bound)):
            cmd += ["--symlink", str(Path(program).resolve()), program]
        for p in [*state, root]:
            if p.exists():
                cmd += ["--bind", str(p), str(p)]
        for p in readonly:  # after the package's own bind, which would cover them
            if p.is_dir():
                cmd += ["--ro-bind", str(p.resolve()), str(p.resolve())]
        # bubblewrap resolves bind sources against the original host root,
        # independently of earlier mounts in the new namespace.
        for p in self.hidden:
            if p.is_dir():
                cmd += ["--tmpfs", str(p)]
            elif p.exists():  # a hidden file (results_schema.json, say) reads as empty
                cmd += ["--ro-bind", "/dev/null", str(p)]
        for p in self.allowed:
            cmd += ["--ro-bind", str(p), str(p)]
        for p in self.hidden:
            if p.is_dir():
                cmd += ["--remount-ro", str(p)]
        return [*cmd, "--chdir", str(root), "--", *argv]


def _paper_siblings(root: Path) -> list[Path]:
    from . import papers  # papers reads reports, which import this module's callers

    paper = papers.read(root.parent)
    if paper is None:
        return []
    folders = (paper.folder(root.parent, track) for track in paper.packages)
    return [f.resolve() for f in folders if f is not None and f.is_dir() and f.resolve() != root]


def access(pkg: Package) -> Access:
    m = pkg.load()
    if m.reprocrowd.track == "original_code":
        return Access("original_code", [], [])
    root = pkg.root.resolve()
    folder = root / "inputs"
    hidden = [folder, *(root / name for name in _PRIVATE)]
    if (root / ".reprocrowd").is_symlink() or (root / ".reprocrowd").is_junction():
        raise conflict("package_invalid", "Recreation requires ordinary package bookkeeping directories.")
    hidden.append(root / ".reprocrowd/history")
    if any(p.is_symlink() or os.path.isjunction(p) or (p.exists() and not p.is_dir()) for p in hidden):
        raise conflict("package_invalid", "Recreation requires ordinary input and package bookkeeping directories.")
    allowed = []
    for r in m.by_kind("input"):
        p = pkg.path(r.path)
        if not p.is_relative_to(folder) or p.resolve() != p:
            raise conflict("package_invalid", "Recreation inputs must be regular files inside inputs/ without symbolic links.")
        if selected(pkg, r):
            allowed.append(p)
    for p in folder.rglob("*"):
        if p.is_symlink() or os.path.isjunction(p) or (p.is_file() and p.stat().st_nlink != 1):
            raise conflict("package_invalid", "Recreation cannot use linked inputs. Import a regular copy instead.")
    # The other folders of a reproduction folder (Track A's holds the authors' code), registered or not.
    siblings = _paper_siblings(root)
    for other in Registry().list():
        path = other.root.resolve()
        if path != root and path.is_dir() and (path.is_relative_to(root) or root.is_relative_to(path)):
            raise conflict("package_invalid", "Keep nested packages in separate folders before running Track B.")
    cap = sandbox.probe_sandbox()
    program = {"macos_sandbox_exec": "sandbox-exec", "linux_bwrap": "bwrap"}.get(cap.backend)
    if cap.available and program and shutil.which(program):
        hidden.extend(p for p in siblings if p not in hidden)
        # A separate registered package (e.g. Track A for the same paper)
        # must not become a back door to the authors' scripts.
        for other in Registry().list():
            path = other.root.resolve()
            if path == root or not path.is_dir():
                continue
            if not any(path.is_relative_to(parent) for parent in hidden):
                hidden.append(path)
        return Access(cap.backend, allowed, hidden)
    # No OS mask: each step runs in a staged copy outside every project (staging.py) holding only what the boundary
    # allows. Other projects, the other track, excluded inputs, archives and history stay out of the copy, so they no
    # longer stop the run; the host's other files stay readable, which the record says.
    return Access("staged", allowed, hidden)
