"""Track B input boundary, shared by model calls, coding agents and analysis runs.

Keep the original package intact. The OS grants children read access only to selected
study inputs. Neither the role picker nor allowing an agent to execute commands
can grant access to scripts or the containers from which they were unpacked.
"""
from __future__ import annotations

import json
import sys
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path

from . import files, gitrepo, sandbox
from .errors import conflict
from .inputs import DATA_EXT, guess_role
from .package import Package, Registry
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


def _blocks_unconfined(other: Package, current: Path) -> str | None:
    """Why another registered project keeps an unconfined Track B run from starting, or None if it holds nothing more than
    the selected data a Track B run of its own could use (the same test this project passes)."""
    try:
        root = other.root.resolve()
        if root.is_relative_to(current) or current.is_relative_to(root):
            return "is nested with this project"
        m = other.load()
        if m.reprocrowd.track == "original_code":
            return "holds authors' code (Track A)"
        if _paper_siblings(root):
            return "is part of a paper folder"
        folder = root / "inputs"
        visible = {other.path(r.path) for r in m.by_kind("input") if selected(other, r)}
        if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
            return "has an unusual inputs folder"
        if _holds_more_than_selected_inputs(other, folder, visible):
            return "holds inputs Track B wouldn't use, archived material or earlier input versions"
        if files.untracked(other, m):  # an author script dropped beside the inputs, say
            return "holds files ReproCrowd doesn't track"
    except Exception:  # unreadable: assume the worst
        return "can't be checked"
    return None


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
    if siblings:
        raise conflict("isolation_unavailable", "The other track of this paper folder cannot be isolated. Enable the OS sandbox.")
    # Another registered project is readable too. One holding only the selected data of its own Track B (an example, say)
    # exposes nothing a Track B run may not see; any other one stops the run.
    blocking = [(other, why) for other in Registry().list()
                if other.root.resolve() != root and other.root.is_dir() and (why := _blocks_unconfined(other, root))]
    if blocking:
        names = "; ".join(f"{other.root} {why}" for other, why in blocking[:5])
        raise conflict("isolation_unavailable", f"Other registered projects cannot be isolated without an OS sandbox: {names}. "
                       "Enable the OS sandbox, or unregister those projects (rc package rm; their files stay).",
                       {"projects": [{"path": str(other.root), "reason": why} for other, why in blocking]})
    if excluded:
        raise conflict("isolation_unavailable", "Track B cannot isolate excluded files on this system. "
                       "Use a fresh project with only the paper and data, or enable the OS sandbox.")
    return Access("data_only", [], [])
