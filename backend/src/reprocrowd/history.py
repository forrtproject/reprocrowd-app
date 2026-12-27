"""Append-only local package history. Never used to decide a reproduction result."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import uuid
import zlib
from weakref import WeakValueDictionary
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Sequence, get_args

from . import snapshot, staging
from .locks import history_lock
from .package import Package
from .schemas.common import now
from .schemas.history import FileChange, HistoryActor, HistoryComponent, HistoryEvent, HistoryList
from .schemas.manifest import unsafe_parts

MAX_BLOB_BYTES = 10 * 1024 * 1024
FOLDER = ".reprocrowd/history"
LOG = f"{FOLDER}/events.jsonl"
STATE = f"{FOLDER}/tracked_state.json"
_PRIVATE = {"inputs", "fulltext", "fulltexts", "extractions", "figures"}
_CURATION = {"targets.json", "actions.json", "same_results.json", "main_claims.json", "step_settings.json"}


@dataclass(frozen=True)
class _Context:
    actor: HistoryActor = "person"
    job_id: str | None = None
    llm_call_id: str | None = None
    automation_id: str | None = None


_context = ContextVar("history", default=_Context())


@contextmanager
def actor_context(actor: HistoryActor | None = None, *, job_id: str | None = None,
                  llm_call_id: str | None = None, automation_id: str | None = None):
    old = _context.get()
    token = _context.set(_Context(actor or old.actor, job_id or old.job_id, llm_call_id or old.llm_call_id,
                                  automation_id or old.automation_id))
    try:
        yield
    finally:
        _context.reset(token)


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _tracked(rel: str) -> bool:
    parts = rel.casefold().split("/")
    if unsafe_parts(parts) or any(not p or p.startswith(".") or p == "node_modules" for p in parts):
        return False
    if parts[0] in _PRIVATE | {"schemas", "archive", "jobs", "llm-calls", "metadata", "evidence"}:
        return False
    if parts[0] == "outputs":
        return parts == ["outputs", "results.json"]
    return not rel.lower().endswith(".pdf") and not snapshot.is_ignored(rel)


def _component(rel: str) -> HistoryComponent:
    rel = rel.casefold()
    if rel.split("/")[0] in _PRIVATE or rel == "inputs.json":
        return "inputs"
    if rel.startswith(("outputs/", "evidence/")):
        return "run"
    if rel in {"interpretation.json", "descriptive.json"}:
        return "assessment"
    if rel.startswith("metadata/"):
        return "package"
    if rel in _CURATION:
        return "extraction"
    if rel in {"outputs/results.json", "comparison.json", "verdict.json"}:
        return "run"
    if rel == "report.html":
        return "report"
    if rel == "datapackage.json":
        return "package"
    return "code"


def _pin_windows(path: Path, handles: ExitStack) -> None:
    """Open the entry itself and deny deletion/rename until the path operation finishes."""
    import _winapi

    share_read_write = 0x1 | 0x2  # omit FILE_SHARE_DELETE
    backup_semantics = 0x02000000  # allow directories
    open_reparse_point = 0x00200000
    handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, share_read_write, _winapi.NULL,
                                _winapi.OPEN_EXISTING, backup_semantics | open_reparse_point, _winapi.NULL)
    handles.callback(_winapi.CloseHandle, handle)


@contextmanager
def _pinned_parent(pkg: Package, rel: str, create: bool = False):
    """Pin each parent with O_NOFOLLOW on POSIX. On Windows check every component for reparse points."""
    parts = rel.split("/")
    if unsafe_parts(parts) or any(p in ("", ".") for p in parts):
        raise ValueError("invalid history path")
    path = pkg.root
    fd = None
    handles = ExitStack()
    try:
        for i, part in enumerate([pkg.root, *parts[:-1]]):
            if i:
                path /= part
                if create:
                    try:
                        os.mkdir(part if fd is not None else path, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
            if os.name == "nt":
                _pin_windows(path, handles)
                st = path.lstat()
                if staging._is_link(path, st) or not stat.S_ISDIR(st.st_mode):
                    raise OSError(f"unsafe history directory: {path}")
            else:
                child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                if fd is not None:
                    os.close(fd)
                fd = child
        name = parts[-1] if fd is not None else path / parts[-1]
        yield name, fd
    finally:
        handles.close()
        if fd is not None:
            os.close(fd)


def _check_file(pkg: Package, rel: str, name: str | Path, fd: int | None) -> None:
    try:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or staging._is_link(pkg.root / rel, st):
            raise OSError(f"unsafe history file: {rel}")


def _open(pkg: Package, rel: str, append: bool = False):
    with ExitStack() as handles:
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND if append else os.O_RDONLY
        name, parent = handles.enter_context(_pinned_parent(pkg, rel, append))
        if os.name == "nt":
            try:
                _pin_windows(name, handles)
            except FileNotFoundError:
                if not append:
                    raise
                flags |= os.O_EXCL  # refuse an entry that appears before creation
        _check_file(pkg, rel, name, parent)
        fd = os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600, dir_fd=parent)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or staging._is_link(pkg.root / rel, st):
            os.close(fd)
            raise OSError(f"unsafe history file: {rel}")
        return os.fdopen(fd, "ab" if append else "rb")


def _replace(pkg: Package, rel: str, data: bytes):
    with _pinned_parent(pkg, rel, True) as (name, parent):
        _check_file(pkg, rel, name, parent)
        tmp = f".{uuid.uuid4().hex}.tmp"
        if parent is None:
            tmp = Path(name).with_name(tmp)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, name, src_dir_fd=parent, dst_dir_fd=parent)
            if guard := _guards.get(pkg.root):
                guard.expected[rel] = _digest(data)
        except BaseException:
            os.unlink(tmp, dir_fd=parent)
            raise


def _blob(digest: str) -> str:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("invalid SHA-256")
    return f"{FOLDER}/blobs/{digest[7:9]}/{digest[7:]}.z"


def store_blob(pkg: Package, data: bytes) -> str:
    if len(data) > MAX_BLOB_BYTES:
        raise ValueError("history blob too large")
    digest = _digest(data)
    with history_lock(pkg.root):
        if read_blob(pkg, digest) is None:
            _replace(pkg, _blob(digest), zlib.compress(data))
    return digest


def read_blob(pkg: Package, digest: str) -> bytes | None:
    try:
        with _open(pkg, _blob(digest)) as stream:
            decoder = zlib.decompressobj()
            data = decoder.decompress(stream.read(MAX_BLOB_BYTES + 65536), MAX_BLOB_BYTES + 1)
            if decoder.eof and not decoder.unused_data and len(data) <= MAX_BLOB_BYTES and _digest(data) == digest:
                return data
    except (OSError, ValueError, zlib.error):
        pass
    return None


def file_change(pkg: Package, rel: str, *, before_bytes: bytes | None = None, after_bytes: bytes | None = None,
                store_blobs: bool = True) -> FileChange:
    def blob(data):
        if store_blobs and data is not None and len(data) <= MAX_BLOB_BYTES and _tracked(rel):
            return store_blob(pkg, data)
        return None

    return FileChange(path=rel, before_sha256=_digest(before_bytes) if before_bytes is not None else None,
                      after_sha256=_digest(after_bytes) if after_bytes is not None else None,
                      before_blob=blob(before_bytes), after_blob=blob(after_bytes))


def _state(pkg: Package) -> dict[str, str] | None:
    try:
        with _open(pkg, STATE) as stream:
            return json.load(stream)
    except FileNotFoundError:
        return None


def _events(pkg: Package):
    try:
        with _open(pkg, LOG) as stream:
            for line in stream:
                if line.strip():
                    yield HistoryEvent.model_validate_json(line)
    except FileNotFoundError:
        return


def record_event(pkg: Package, *, action: str, component: HistoryComponent, actor: HistoryActor | None = None,
                 files: Sequence[FileChange] = (), job_id: str | None = None, llm_call_id: str | None = None,
                 automation_id: str | None = None, detail: str | None = None, update_tracked: bool = True) -> HistoryEvent:
    with history_lock(pkg.root):
        ctx = _context.get()
        seq = _next_seq(pkg)
        event = HistoryEvent(seq=seq, id=uuid.uuid4().hex, at=now(), actor=actor or ctx.actor, action=action,
                             component=component, job_id=job_id or ctx.job_id, llm_call_id=llm_call_id or ctx.llm_call_id,
                             automation_id=automation_id or ctx.automation_id, files=list(files), detail=detail)
        with _open(pkg, LOG, append=True) as stream:
            line = (event.model_dump_json(exclude_none=True) + "\n").encode()
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
        if guard := _guards.get(pkg.root):
            guard.log.update(line)
            guard.expected[LOG] = "sha256:" + guard.log.hexdigest()
        if update_tracked:
            state = _state(pkg) or {}
            for change in files:
                if _tracked(change.path):
                    if change.after_sha256:
                        state[change.path] = change.after_sha256
                    else:
                        state.pop(change.path, None)
            _replace(pkg, STATE, json.dumps(state, sort_keys=True).encode())
        return event


def read_events(pkg: Package, *, component: HistoryComponent | None = None, limit: int | None = None,
                since_seq: int | None = None) -> HistoryList:
    if component is not None and component not in get_args(HistoryComponent):
        raise ValueError("invalid history component")
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("limit must be a positive integer")
    if since_seq is not None and (type(since_seq) is not int or since_seq < 0):
        raise ValueError("since_seq must be a non-negative integer")
    with history_lock(pkg.root):
        page = HistoryList()
        for event in _events(pkg):
            if component is not None and event.component != component:
                continue
            if since_seq is not None and event.seq <= since_seq:
                continue
            page.total += 1
            if limit is None or len(page.events) < limit:
                page.events.append(event)
        return page


def _disk_change(pkg: Package, rel: str, before: str | None) -> FileChange | None:
    after = data = None
    try:
        with _open(pkg, rel) as stream:
            data = stream.read(MAX_BLOB_BYTES + 1)
            h = hashlib.sha256(data)
            if len(data) > MAX_BLOB_BYTES:
                data = None
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    h.update(chunk)
            after = "sha256:" + h.hexdigest()
    except FileNotFoundError:
        pass
    if before == after:
        return None
    return FileChange(path=rel, before_sha256=before, after_sha256=after,
                      before_blob=before if before and read_blob(pkg, before) is not None else None,
                      after_blob=store_blob(pkg, data) if data is not None and _tracked(rel) else None)


def detect_external_edits(pkg: Package) -> HistoryEvent | None:
    with pkg.locked(), history_lock(pkg.root):
        state = _state(pkg)
        if state is None:
            return None
        paths = {p for p in state if _tracked(p)}
        for base, dirs, names in pkg.root.walk():
            dirs[:] = [d for d in dirs if not (base / d).is_junction() and
                       (_tracked((base / d / "file").relative_to(pkg.root).as_posix()) or (base == pkg.root and d.casefold() == "outputs"))]
            for name in names:
                path = base / name
                rel = path.relative_to(pkg.root).as_posix()
                if _tracked(rel) and not path.is_symlink() and path.is_file():
                    paths.add(rel)
        changes = [c for rel in sorted(paths) if (c := _disk_change(pkg, rel, state.get(rel)))]
        if not changes:
            return None
        components = {_component(c.path) for c in changes}
        return record_event(pkg, action="changed_outside_app", actor="external", files=changes,
                            component=components.pop() if len(components) == 1 else "package")


# One active job per package. A cancelled job releases its watch with the job's other guard data.
_guards: WeakValueDictionary[Path, Guard] = WeakValueDictionary()


class Guard:
    """Check local history separately from libraries. Only app writes advance the expected content."""
    def __init__(self, pkg: Package):
        with history_lock(pkg.root):
            self.expected = self._snapshot(pkg)
            self.log = hashlib.sha256()
            if self.expected.get(LOG, "").startswith("sha256:"):
                with _open(pkg, LOG) as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        self.log.update(chunk)
            _guards[pkg.root] = self

    @staticmethod
    def _snapshot(pkg: Package) -> dict[str, str]:
        root = pkg.root / FOLDER
        for path in (root.parent, root):
            try:
                st = path.lstat()
            except FileNotFoundError:
                return {}
            if staging._is_link(path, st):
                return {path.relative_to(pkg.root).as_posix(): "link"}
            if not stat.S_ISDIR(st.st_mode):
                return {path.relative_to(pkg.root).as_posix(): snapshot.entry(path) or "special"}
        return {f"{FOLDER}/{k}": v for k, v in snapshot.snapshot_tree(root, ignore=()).items()}

    def changed(self, pkg: Package) -> bool:
        with history_lock(pkg.root):
            return self.expected != self._snapshot(pkg)

    def quarantine_if_changed(self, pkg: Package, jid: str) -> bool:
        """Keep untrusted bytes for inspection, away from subsequent reads and appends."""
        with history_lock(pkg.root):
            current = self._snapshot(pkg)
            if current == self.expected:
                return False
            # A replaced parent must itself move, never traverse it to reach history.
            rel = ".reprocrowd" if ".reprocrowd" in current else FOLDER
            if current:
                # A unique destination also keeps simultaneous library rejections separate.
                dest = f"jobs/{jid}/rejected/history-{uuid.uuid4().hex}"
                with _pinned_parent(pkg, rel) as (name, src), _pinned_parent(pkg, dest, True) as (target, dst):
                    os.rename(name, target, src_dir_fd=src, dst_dir_fd=dst)
            self.expected.clear()
            self.log = hashlib.sha256()
            return True


def library_paths(pkg: Package) -> list[str]:
    """Quarantine the libraries without moving the history along with them."""
    root = pkg.root / ".reprocrowd"
    if root.is_symlink() or root.is_junction() or not root.is_dir():
        return [".reprocrowd"]
    names = [p.name for p in root.iterdir()]
    if "history" not in names:
        return [".reprocrowd"]
    return [f".reprocrowd/{name}" for name in names if name != "history"]


def _next_seq(pkg: Package) -> int:
    """Only parse the tail, even for long-lived packages."""
    try:
        with _open(pkg, LOG) as stream:
            end = stream.seek(0, os.SEEK_END)
            size = 4096
            while end:
                stream.seek(max(0, end - size))
                tail = stream.read()
                if not tail.endswith(b"\n"):
                    raise ValueError("incomplete history event")
                if size >= end or b"\n" in tail[:-1]:
                    return HistoryEvent.model_validate_json(tail.splitlines()[-1]).seq + 1
                size *= 2
    except FileNotFoundError:
        pass
    return 1


def _best_effort(func):
    """History is ancillary. A broken or read-only log must not undo a successful operation."""
    @wraps(func)
    def attempt(pkg, *args, **kwargs):
        try:
            return func(pkg, *args, **kwargs)
        except Exception:
            logging.getLogger(__name__).warning("Could not update local history of %s", pkg.id, exc_info=True)
    return attempt


@_best_effort
def note(pkg: Package, action: str, component: HistoryComponent, **kwargs):
    record_event(pkg, action=action, component=component, update_tracked=False, **kwargs)


@_best_effort
def local_saved(pkg: Package, rel: str):
    """Working files that are deliberately absent from the manifest."""
    with history_lock(pkg.root):
        change = _disk_change(pkg, rel, (_state(pkg) or {}).get(rel))
        if change:
            record_event(pkg, action=Path(rel).stem + "_updated", component=_component(rel), files=[change])


def _registered_change(pkg, rel, old, new):
    # Reuse the manifest hashes, including for large inputs and files that have just been deleted.
    before, after = getattr(old, "hash", None), getattr(new, "hash", None)
    change = FileChange(path=rel, before_sha256=before, after_sha256=after)
    if _tracked(rel):
        if before and read_blob(pkg, before) is not None:
            change.before_blob = before
        if new and new.bytes <= MAX_BLOB_BYTES:
            with _open(pkg, rel) as stream:
                data = stream.read(MAX_BLOB_BYTES + 1)
            if len(data) <= MAX_BLOB_BYTES and _digest(data) == after:
                change.after_blob = store_blob(pkg, data)
    return change


@_best_effort
def manifest_saved(pkg: Package, previous: dict | None, manifest):
    """One event per committed package edit. Avoid scanning unrelated files during concurrent work."""
    old = previous or {}
    new = {r.path: r for r in manifest.resources}
    changed = [p for p in sorted(old.keys() | new.keys()) if not p.startswith("schemas/") and old.get(p) != new.get(p)]
    with history_lock(pkg.root):
        state = _state(pkg) or {}
        dp = _disk_change(pkg, "datapackage.json", state.get("datapackage.json"))
        if not changed and not dp:
            return
        files = [_registered_change(pkg, p, old.get(p), new.get(p)) for p in changed]
        if dp:
            files.append(dp)
        if previous is None:
            return record_event(pkg, action="package_created", component="package", files=files, actor="app")
        # Prefer the actual product over incidental files saved in the same edit.
        primary = next((p for p in ("report.html", "verdict.json", "comparison.json", "outputs/results.json")
                        if p in changed), changed[0] if changed else "datapackage.json")
        component = _component(primary)
        action = {"report.html": "report_generated", "verdict.json": "verdict_generated",
                  "comparison.json": "comparison_generated", "outputs/results.json": "results_updated",
                  "original_code.json": "original_code_updated", "attempts.json": "attempts_updated"}.get(primary)
        if component == "inputs":
            verb = "removed" if primary not in new else "added" if primary not in old else "updated"
            action = primary.split("/")[0].removesuffix(".json") + "_" + verb
        elif component == "extraction":
            action = Path(primary).stem + ("_generated" if _context.get().llm_call_id else "_edited")
        record_event(pkg, action=action or component + "_updated", component=component, files=files)
