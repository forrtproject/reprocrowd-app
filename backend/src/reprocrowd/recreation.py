"""Track B input boundary, shared by model calls, coding agents and analysis runs.

Keep the original package intact. The OS grants children read access only to selected
study inputs. Neither the role picker nor allowing an agent to execute commands
can grant access to scripts or the containers from which they were unpacked.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import gitrepo, sandbox
from .errors import conflict
from .inputs import DATA_EXT, guess_role
from .package import Package, Registry, sha256_file
from .schemas.manifest import Resource

# Unknown file types, including archive containers, stay outside the grant.
# A ZIP's extracted data members have their own registered paths.
_DOCUMENTS = {"xlsx", "docx", "ods", "odt", "pptx", "npz"}
_ALLOWED = DATA_EXT | _DOCUMENTS | {"pdf", "md", "rtf", "png", "jpg", "jpeg", "tif", "tiff", "wav", "mp3", "mp4"}
_PRIVATE = (".git", "archive", "jobs", "llm-calls")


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
    if ext not in _DOCUMENTS:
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

    def wrap(self, argv: list[str], *, scratch: Path | None = None, libraries: tuple[Path, ...] = (),
             logs: tuple[Path, ...] = ()) -> list[str]:
        """``logs``: the files under jobs/ the child inherits as stdout and stderr. They stay unreadable; the child may only
        stat them, which an older Python needs to keep its standard streams."""
        if self.backend not in ("macos_sandbox_exec", "linux_bwrap"):
            return argv
        root = self.hidden[0].parent
        home = Path.home().resolve()
        runtime = [Path(sys.prefix), Path(sys.base_prefix), *libraries]
        program = shutil.which(argv[0])
        if program:
            runtime.extend([Path(program), Path(program).resolve()])
        # An analysis gets a disposable home and no provider credentials. Model
        # CLIs need their own login, caches and network to deliver the request.
        adapter_dir = None
        state = []
        if scratch is None:
            cli = Path(argv[0]).stem.lower()
            locations = {
                "codex": [".codex"],
                "claude": [".claude", ".claude.json"],
                "opencode": [".config/opencode", ".local/share/opencode", ".local/state/opencode", ".cache/opencode"],
            }
            state = [home / name for name in locations.get(cli, [])]
            runtime.extend([Path(__file__).resolve().parent, home / ".local/share/uv/python"])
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
            return ["sandbox-exec", "-p", "\n".join(rules), *argv]

        cmd = ["bwrap", "--die-with-parent", "--unshare-pid", "--unshare-ipc", "--proc", "/proc",
               "--dev", "/dev", "--tmpfs", "/tmp", *sandbox.linux_runtime_mounts()]
        if scratch is not None:
            cmd.append("--unshare-net")
        else:
            for name in ("/etc/ssl", "/etc/hosts", "/etc/nsswitch.conf", "/etc/resolv.conf"):
                if Path(name).exists():
                    cmd += ["--ro-bind", name, name]
        for p in dict.fromkeys(runtime):
            cmd += ["--ro-bind", str(p), str(p)]
        for p in [*state, root]:
            if p.exists():
                cmd += ["--bind", str(p), str(p)]
        # bubblewrap resolves bind sources against the original host root,
        # independently of earlier mounts in the new namespace.
        for p in self.hidden:
            if p.is_dir():
                cmd += ["--tmpfs", str(p)]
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


def _holds_more_than_selected_inputs(pkg: Package, folder: Path, visible: set[Path]) -> bool:
    """Without a filesystem mask: could this project hold material Track B must not see? Inputs it wouldn't use, archived
    material, or earlier versions of its inputs in its history. Never inferred from archive member names or manifests."""
    for p in folder.rglob("*"):
        if p.is_symlink() or (p.is_file() and (p.stat().st_nlink != 1 or p not in visible)):
            return True
    if any((pkg.root / "archive").glob("*")):
        return True
    return (pkg.root / ".git").exists() and not gitrepo.only_current_inputs(pkg, visible)


EXAMPLE_MARKER = ".reprocrowd-example"


def _is_link(p: Path, st: os.stat_result) -> bool:
    """A symbolic link, or (Windows) a junction or any other reparse point."""
    return stat.S_ISLNK(st.st_mode) or os.path.isjunction(p) or bool(getattr(st, "st_reparse_tag", 0))


def _tree(root: Path, *, single_links: bool) -> tuple[set[str], dict[str, os.stat_result]] | None:
    """The folders and files under root (relative paths), or None if anything is a link, a reparse point, not a plain
    file or folder, unreadable, or (with single_links) a file with another hard link."""
    try:
        st = root.lstat()
        if _is_link(root, st) or not stat.S_ISDIR(st.st_mode):
            return None
        folders: set[str] = set()
        files: dict[str, os.stat_result] = {}

        def fail(error: OSError) -> None:
            raise error

        for folder, dirs, names in os.walk(root, followlinks=False, onerror=fail):
            base = Path(folder)
            for name in dirs:
                p = base / name
                st = p.lstat()
                if _is_link(p, st) or not stat.S_ISDIR(st.st_mode):
                    return None
                folders.add(p.relative_to(root).as_posix())
            for name in names:
                p = base / name
                st = p.lstat()
                if _is_link(p, st) or not stat.S_ISREG(st.st_mode) or (single_links and st.st_nlink != 1):
                    return None
                files[p.relative_to(root).as_posix()] = st
        return folders, files
    except OSError:
        return None


_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)


def _still(f: Any, expected: os.stat_result) -> bool:
    """The opened file is the plain, single-linked file the walk saw."""
    st = os.fstat(f.fileno())
    return (stat.S_ISREG(st.st_mode) and st.st_nlink == 1
            and (st.st_dev, st.st_ino, st.st_size) == (expected.st_dev, expected.st_ino, expected.st_size))


def _read_small(path: Path, expected: os.stat_result) -> str | None:
    with os.fdopen(os.open(path, _OPEN_FLAGS), "rb") as f:
        if not _still(f, expected):
            return None
        return f.read(257).decode("utf-8", errors="replace").strip()


def _same_file(ours: Path, expected: os.stat_result, theirs: Path) -> bool:
    """ours (opened without following a link, and still the file the walk saw) has theirs's bytes."""
    with os.fdopen(os.open(ours, _OPEN_FLAGS), "rb") as f:
        if not _still(f, expected):
            return False
        digest = hashlib.sha256()
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest() == sha256_file(theirs)


def _unmodified_example(other: Package) -> bool:
    """A bundled example exactly as the app copied it: the same folders, every file byte for byte the shipped one, nothing
    added, no links. The desktop app says where the shipped examples are (REPROCROWD_EXAMPLES); without that nothing counts."""
    shipped = os.environ.get("REPROCROWD_EXAMPLES")
    if not shipped:
        return False
    shipped_root = Path(shipped).resolve()
    ours = _tree(other.root, single_links=True)
    if ours is None or EXAMPLE_MARKER not in ours[1] or ours[1][EXAMPLE_MARKER].st_size > 256:
        return False
    label = _read_small(other.root / EXAMPLE_MARKER, ours[1][EXAMPLE_MARKER])
    if label is None:
        return False
    name, _, revision = label.partition("@")
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", name):  # as the desktop app names examples: no drive, no path
        return False
    source = shipped_root / name
    if source.resolve().parent != shipped_root:
        return False
    theirs = _tree(source, single_links=False)
    if theirs is None or "example.json" not in theirs[1]:
        return False
    if str(json.loads((source / "example.json").read_text(encoding="utf-8")).get("revision") or "") != revision:  # as the app writes it
        return False
    their_files = {k: v for k, v in theirs[1].items() if k != "example.json"}
    our_files = {k: v for k, v in ours[1].items() if k != EXAMPLE_MARKER}
    if ours[0] != theirs[0] or set(our_files) != set(their_files):
        return False
    if any(our_files[k].st_size != their_files[k].st_size for k in their_files):  # cheap before hashing
        return False
    return all(_same_file(other.root / k, our_files[k], source / k) for k in their_files)


def _blocks_unconfined(other: Package, current: Path) -> str | None:
    """Why another registered project keeps an unconfined Track B run from starting: any project could hold the authors'
    code (in its inputs, scripts, logs or history), except a bundled example exactly as shipped."""
    try:
        root = other.root.resolve()
        if root == current or not root.is_dir():
            return None
        if _unmodified_example(other):
            return None
    except Exception:  # unreadable: assume the worst
        return "can't be checked"
    return "could hold the authors' code (only an unmodified bundled example may stay registered)"


def access(pkg: Package) -> Access:
    m = pkg.load()
    if m.reprocrowd.track == "original_code":
        return Access("original_code", [], [])
    root = pkg.root.resolve()
    folder = root / "inputs"
    hidden = [folder, *(root / name for name in _PRIVATE)]
    if any(p.is_symlink() or (p.exists() and not p.is_dir()) for p in hidden):
        raise conflict("package_invalid", "Recreation requires ordinary input and package bookkeeping directories.")
    allowed = []
    for r in m.by_kind("input"):
        p = pkg.path(r.path)
        if not p.is_relative_to(folder) or p.resolve() != p:
            raise conflict("package_invalid", "Recreation inputs must be regular files inside inputs/ without symbolic links.")
        if selected(pkg, r):
            allowed.append(p)
    visible = set(allowed)
    excluded = False
    for p in folder.rglob("*"):
        if p.is_symlink() or (p.is_file() and p.stat().st_nlink != 1):
            raise conflict("package_invalid", "Recreation cannot use linked inputs. Import a regular copy instead.")
        if p.is_file() and p not in visible:
            excluded = True
    # The other folders of a paper folder (Track A's holds the authors' code), registered or not.
    siblings = _paper_siblings(root)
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
            if path.is_relative_to(root) or root.is_relative_to(path):
                raise conflict("package_invalid", "Keep nested packages in separate folders before running Track B.")
            if not any(path.is_relative_to(parent) for parent in hidden):
                hidden.append(path)
        return Access(cap.backend, allowed, hidden)
    # Without a filesystem mask, never infer safe contents from archive member names.
    excluded = excluded or _holds_more_than_selected_inputs(pkg, folder, visible)
    for other in Registry().list():  # as with a sandbox: removing it from the list wouldn't move its files out of reach
        path = other.root.resolve()
        if path != root and (path.is_relative_to(root) or root.is_relative_to(path)):
            raise conflict("package_invalid", "Keep nested packages in separate folders before running Track B.")
    if siblings:
        raise conflict("isolation_unavailable", "Track B in a paper folder needs an OS sandbox, which this system doesn't have: "
                       "the paper folder's other track holds the authors' code. Removing projects from ReproCrowd's list doesn't "
                       "change this. Recreate the paper in a separate Track B project outside the paper folder.")
    # Another registered project is readable too, and could hold the authors' code. Only a bundled example exactly as
    # shipped (public, and checked file by file) may stay registered.
    blocking = [(other, why) for other in Registry().list() if (why := _blocks_unconfined(other, root))]
    if blocking:
        def label(other: Package) -> str:
            try:
                title = other.load().title
            except Exception:
                title = None
            return f"{title} ({other.id})" if title else other.id
        raise conflict(
            "isolation_unavailable",
            "This system has no OS sandbox, so this run could read every other project in ReproCrowd's list, and those could "
            "hold the authors' code. To run it here, remove the projects listed below from the list: in the library choose "
            "Remove on each, or run rc package rm with its id. Removing doesn't move or hide their files: the folders stay on "
            "disk where this run could still read them, so keep the authors' code out of its reach. Add a project back later "
            "with Open a package folder…. Unmodified bundled examples may stay.",
            {"blocking_projects": [f"{label(other)}: {other.root} — {why}" for other, why in blocking],
             "projects": [{"id": other.id, "path": str(other.root), "reason": why} for other, why in blocking]})
    if excluded:
        raise conflict("isolation_unavailable", "Track B cannot isolate excluded files on this system. "
                       "Use a fresh project with only the paper and data, or enable the OS sandbox.")
    return Access("data_only", [], [])
