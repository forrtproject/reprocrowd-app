"""Track B input boundary, shared by model calls, coding agents and analysis runs.

Keep the original package intact. The OS grants children read access only to selected
study inputs. Neither the role picker nor allowing an agent to execute commands
can grant access to scripts or the containers from which they were unpacked.
"""
from __future__ import annotations

import json
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path

from . import gitrepo, sandbox
from .errors import ApiError, conflict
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

    def wrap(self, argv: list[str], *, mac_profile: str | None = None) -> list[str]:
        if self.backend == "macos_sandbox_exec":
            # A second sandbox-exec cannot be nested. Extend the run's network
            # policy in the same profile, leaving model transports available.
            rules = [mac_profile or "(version 1)(allow default)"]
            for p in self.hidden:
                rules.append(f"(deny file-read* file-write* (subpath {json.dumps(str(p), ensure_ascii=False)}))")
            for p in self.allowed:
                rules.append(f"(allow file-read* (literal {json.dumps(str(p), ensure_ascii=False)}))")
            return ["sandbox-exec", "-p", "\n".join(rules), *argv]
        if self.backend == "linux_bwrap":
            # Leave provider configuration and the editable master script in
            # place. Mount the allowlisted files into an otherwise empty tree.
            cmd = ["bwrap", "--die-with-parent", "--unshare-pid", "--bind", "/", "/", "--proc", "/proc"]
            for p in self.hidden:
                if p.is_dir():
                    cmd += ["--tmpfs", str(p)]
            for p in self.allowed:
                cmd += ["--ro-bind", str(p), str(p)]
            for p in self.hidden:
                if p.is_dir():
                    cmd += ["--remount-ro", str(p)]
            return [*cmd, "--", *argv]
        return argv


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
    cap = sandbox.probe_sandbox()
    program = {"macos_sandbox_exec": "sandbox-exec", "linux_bwrap": "bwrap"}.get(cap.backend)
    if cap.available and program and shutil.which(program):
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
    # A data-only project may have an export of its own recreation. Check the
    # recorded archive and its input paths before accepting it without an OS mask.
    info = m.reprocrowd.archive
    for path in (root / "archive").glob("*.zip"):
        if not info or path != pkg.path(info.path) or sha256_file(path) != info.sha256:
            excluded = True
            break
        with zipfile.ZipFile(path) as z:
            if any(name.startswith("inputs/") and root / name not in visible for name in z.namelist()):
                excluded = True
    if (root / ".git").exists() and not excluded:
        paths = gitrepo.input_history(pkg)
        excluded = paths is None or any(root / name not in visible for name in paths)
    if not excluded:
        for other in Registry().list():
            if other.root.resolve() == root or not other.root.is_dir():
                continue
            try:
                excluded = any(author_code(r) for r in other.load().by_kind("input"))
            except (ApiError, ValueError, OSError):
                excluded = True
            if excluded:
                raise conflict("isolation_unavailable", "Track B cannot isolate other registered packages on this system. "
                               "Enable the OS sandbox or unregister projects containing author code.")
    if excluded:
        raise conflict("isolation_unavailable", "Track B cannot isolate excluded files on this system. "
                       "Use a fresh project with only the paper and data, or enable the OS sandbox.")
    return Access("data_only", [], [])
