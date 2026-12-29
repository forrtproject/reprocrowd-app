"""A package folder, its Frictionless manifest (datapackage.json), and the registry of packages.

All changes to a package go through ``Package.edit()``: it holds the package lock, loads the manifest,
and saves it (atomically) when the block succeeds. Files are registered as resources with bytes + sha256,
so ``frictionless validate`` can check their integrity.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Literal

from pydantic import BaseModel, ValidationError

from . import versions, writer
from .config import settings
from .errors import ApiError, conflict, not_found
from .locks import FileLock, file_lock, held_elsewhere, job_slot, package_lock
from .schemas import SCHEMAS, json_schema_text, schema_path
from .schemas.common import Identifier, now
from .schemas.curation import ActionsFile, TargetsFile
from .schemas.manifest import CONTROL_CHARS, Manifest, OtherMeta, PackageMeta, RelatedPackage, Resource, unsafe_parts

MANIFEST = "datapackage.json"
CONTROL = re.compile(f"[{CONTROL_CHARS}]")
_saved: dict[str, bytes] = {}  # package folder → its manifest as this service last wrote it
_UNSET: Any = object()


def slug(s: str, max_len: int = 48) -> str:
    out = re.sub(r"[^a-z0-9.]+", "-", s.lower()).strip("-.")
    return out[:max_len].strip("-.") or "x"


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        for attempt in range(50):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                # Windows refuses to replace a file another thread or process has open for reading (a job record
                # being polled, say): wait for the reader rather than fail the write.
                if os.name != "nt" or attempt == 49:
                    raise
                time.sleep(0.02)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def dump_json(data: BaseModel | Any) -> bytes:
    if isinstance(data, BaseModel):
        data = data.model_dump(mode="json", exclude_none=True)
    return (json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()


class Package:
    def __init__(self, pid: str, root: Path):
        self.id, self.root = pid, root
        self.if_match: set[str] | None = None  # only on the fresh handle for a conditional HTTP request
        self.resources_changed = False  # cumulative across edits made through this handle

    @property
    def _lock(self) -> FileLock:
        """A file lock, so a package is changed by one process at a time (the app's service, rc, a script), not only one
        thread. Looked up at each use: it is named after the folder, which may not exist yet when this object is made."""
        return package_lock(self.root)

    # ---------- manifest ----------

    def manifest_bytes(self) -> bytes:
        p = self.root / MANIFEST
        if not p.exists() and not p.is_symlink():
            raise ApiError(410, "package_missing", f"{p} no longer exists")
        if versions.regular_stat(self.root.resolve(), p) is None:
            raise ApiError(400, "not_a_file", f"{p} is not a regular file inside the package")
        try:
            return p.read_bytes()
        except FileNotFoundError:
            raise ApiError(410, "package_missing", f"{p} no longer exists")

    @staticmethod
    def _etag(data: bytes) -> str:
        return '"' + hashlib.sha256(data).hexdigest()[:20] + '"'

    def etag(self) -> str:
        return self._etag(self.manifest_bytes())

    def check_precondition(self) -> None:
        if self.if_match is not None and (current := self.etag()) not in self.if_match:
            raise ApiError(412, "precondition_failed", "the package changed since you read it (ETag mismatch)", {"etag": current})

    def load(self) -> Manifest:
        """datapackage.json, at an older version through its reader (versions.READERS): such a package is only shown, edit()
        refuses it."""
        return versions.parse_manifest(self.manifest_bytes())

    def as_earlier_reproduction(self) -> RelatedPackage:
        """How a new reproduction of the same paper refers to this one: by the DOI of its published Zenodo record, else by its
        folder's name and content. Read from the plain JSON, so it works whatever version the package is at."""
        raw = self.manifest_bytes()
        try:
            meta = versions.manifest_meta(json.loads(raw))
        except ValueError:
            meta = None
        deposits = meta.get("deposits") if isinstance(meta, dict) else None
        published = [(str(d.get("published_at") or ""), d["doi"]) for d in (deposits if isinstance(deposits, list) else [])
                     if isinstance(d, dict) and d.get("status") == "published" and d.get("sandbox") is False  # a sandbox DOI isn't a real one
                     and re.fullmatch(r"10\.\d{4,9}/\S+", str(d.get("doi")))]
        if published:
            return RelatedPackage(doi=max(published)[1])  # the latest; the times are ISO 8601 in UTC
        return RelatedPackage(path=re.sub(r"[/\\]", "_", self.root.name), manifest_sha256=hashlib.sha256(raw).hexdigest())

    def _ensure_no_job_elsewhere(self) -> None:
        """While another process runs a job here, only it changes the manifest: an original-code run's check takes any
        change it didn't make itself for the agent's (and puts it aside)."""
        if held_elsewhere(job_slot(self.root)):
            raise conflict("job_running", "a job is running in this package in another process; until it ends, only that "
                           "process changes the package", {"elsewhere": True})

    def save(self, m: Manifest) -> None:
        self._ensure_no_job_elsewhere()
        m.reprocrowd.written_by, m.reprocrowd.front_end = writer.producer(), writer.front_end()
        data = dump_json(m)
        atomic_write(self.root / MANIFEST, data)
        _saved[str(self.root)] = data
        if self.if_match is not None:  # subsequent edits in this request must see our own write
            self.if_match = {self._etag(data)}

    def restore_manifest(self, data: bytes) -> None:
        """Restore exact prior datapackage.json bytes on rollback while keeping own-write tracking consistent."""
        atomic_write(self.root / MANIFEST, data)
        _saved[str(self.root)] = data

    def last_saved(self) -> bytes | None:
        """The manifest as this service last wrote it: anything else on disk was written by something else (an agent)."""
        return _saved.get(str(self.root))

    @contextmanager
    def edit(self) -> Iterator[Manifest]:
        with self.locked():
            self._ensure_no_job_elsewhere()  # before the block changes anything
            versions.ensure_writable(self.root)
            from . import history

            m = self.load()
            before = {r.path: r.model_copy(deep=True) for r in m.resources}
            yield m
            self.save(Manifest.model_validate(m.model_dump()))  # re-validate before writing
            after = {r.path: r for r in m.resources}
            self.resources_changed |= any(
                not p.startswith("schemas/") and before.get(p) != after.get(p) for p in before.keys() | after.keys()
            )
            history.manifest_saved(self, before, m)

    @contextmanager
    def locked(self) -> Iterator[None]:
        with self._lock:
            self.check_precondition()
            yield

    # ---------- files and resources ----------

    def path(self, rel: str) -> Path:
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        # Also refused: control characters (see CONTROL_CHARS) and Windows drive prefixes ("D:x" joins to D:x, off the package).
        if not parts or unsafe_parts(parts):
            raise ApiError(400, "invalid_path", f"invalid package path {rel!r}")
        return self.root.joinpath(*parts)

    def free_path(self, rel: str) -> str:
        """rel, or rel with -2, -3 … before the extension if taken."""
        if not self.path(rel).exists():
            return rel
        head, _, name = rel.rpartition("/")
        stem, dot, ext = name.partition(".")
        i = 2
        while self.path(f"{head}/{stem}-{i}{dot}{ext}".lstrip("/")).exists():
            i += 1
        return f"{head}/{stem}-{i}{dot}{ext}".lstrip("/")

    @staticmethod
    def free_name(m: Manifest, base: str) -> str:
        base = slug(base)
        names = {r.name for r in m.resources}
        if base not in names:
            return base
        i = 2
        while f"{base}-{i}" in names:
            i += 1
        return f"{base}-{i}"

    def describe(self, name: str, rel: str, *, type: str, format: str, mediatype: str, meta: Any, json_schema: str | None = None) -> Resource:
        p = self.path(rel)
        return Resource(name=name, path=rel, type=type, format=format, mediatype=mediatype, bytes=p.stat().st_size,
                        hash=f"sha256:{sha256_file(p)}", jsonSchema=json_schema, reprocrowd=meta)

    @staticmethod
    def put(m: Manifest, res: Resource) -> Resource:
        """Add a resource, or replace the one with the same name."""
        m.resources = [r for r in m.resources if r.name != res.name] + [res]
        return res

    def refresh(self, m: Manifest, name: str) -> None:
        """Recompute bytes and hash after a file was rewritten."""
        r = m.get(name)
        p = self.path(r.path)
        r.bytes, r.hash = p.stat().st_size, f"sha256:{sha256_file(p)}"

    def write_json(self, m: Manifest, name: str, rel: str, data: BaseModel | Any, *, schema: str | None, meta: Any) -> Resource:
        if schema:
            self.ensure_schema(m, schema)
        atomic_write(self.path(rel), dump_json(data))
        return self.put(m, self.describe(name, rel, type="json", format="json", mediatype="application/json", meta=meta,
                                         json_schema=schema_path(schema) if schema else None))

    def ensure_schema(self, m: Manifest, schema: str) -> None:
        """The package's copy of a schema matches this version of ReproCrowd (packages made by older versions
        may have an outdated copy, or none)."""
        rel, text = schema_path(schema), json_schema_text(schema).encode()
        p = self.path(rel)
        if not p.exists() or p.read_bytes() != text or not m.get(f"schema-{schema}"):
            atomic_write(p, text)
            self.put(m, self.describe(f"schema-{schema}", rel, type="json", format="json", mediatype="application/schema+json",
                                      meta=OtherMeta(kind="schema", added_at=now())))

    def read_json(self, rel: str) -> Any:
        return json.loads(self.path(rel).read_text(encoding="utf-8"))

    def remove(self, m: Manifest, name: str, delete_file: bool = True) -> None:
        r = m.get(name)
        if r is None:
            raise not_found("resource", name)
        if delete_file:
            self.path(r.path).unlink(missing_ok=True)
        m.resources = [x for x in m.resources if x.name != name]

    def summary(self) -> dict[str, Any]:
        v = versions.check(self.root)
        dp = next((f for f in v.files if f.schema_name == "datapackage"), None)
        if dp is not None and dp.state in ("newer", "unsupported"):  # this backend can't read the manifest's shape: only what it can be sure of
            return self._raw_summary(v)
        m = self.load()
        counts: dict[str, int] = {}
        for r in m.resources:
            counts[r.reprocrowd.kind] = counts.get(r.reprocrowd.kind, 0) + 1
        meta = m.reprocrowd
        return {"id": self.id, "path": str(self.root), "title": m.title, "identifier": meta.identifier,
                "identifiers": meta.identifiers, "metadata_fetched_at": meta.metadata_fetched_at, "resources": counts, "track": meta.track,
                "version": v}

    def _raw_summary(self, v: Any) -> dict[str, Any]:
        raw = self.read_json(MANIFEST)
        meta = versions.manifest_meta(raw)
        meta = meta if isinstance(meta, dict) else {}
        title, track = raw.get("title"), meta.get("track")
        try:
            identifier = Identifier.model_validate(meta.get("identifier"))
        except ValidationError:
            identifier = None
        identifiers = meta.get("identifiers")
        doi = identifiers.get("doi") if isinstance(identifiers, dict) else None
        return {"id": self.id, "path": str(self.root), "title": title if isinstance(title, str) else None, "identifier": identifier,
                "identifiers": {"doi": doi} if isinstance(doi, str) else {}, "metadata_fetched_at": None, "resources": {},
                "track": track if track in ("recreation", "original_code") else None, "version": v}


# ---------- creation ----------


Track = Literal["recreation", "original_code"]


def init_package(root: Path, name: str, identifier: Identifier | None, *, track: Track | None = None,
                 related: list[RelatedPackage] | None = None) -> None:
    """Write the minimal package: manifest, schema copies, empty targets/actions."""
    root.mkdir(parents=True, exist_ok=True)
    m = Manifest(name=slug(name), reprocrowd=PackageMeta(created_at=now(), identifier=identifier, track=track, related=related or []))
    pkg = Package("-", root)
    for sname in (n for n, e in SCHEMAS.items() if e.copied):
        rel = schema_path(sname)
        atomic_write(pkg.path(rel), json_schema_text(sname).encode())
        pkg.put(m, pkg.describe(f"schema-{sname}", rel, type="json", format="json", mediatype="application/schema+json",
                                meta=OtherMeta(kind="schema", added_at=now())))
    pkg.write_json(m, "targets", "targets.json", TargetsFile(), schema="targets", meta=OtherMeta(kind="curation", added_at=now()))
    pkg.write_json(m, "actions", "actions.json", ActionsFile(), schema="actions", meta=OtherMeta(kind="curation", added_at=now()))
    pkg.save(m)
    from . import history
    history.manifest_saved(pkg, None, m)


class Registry:
    """id → package folder, stored as JSON in the service's data directory."""

    def __init__(self, path: Path | None = None):
        self.file = (path or settings().registry).expanduser().resolve()
        # API requests construct separate Registry instances for the same file, and other processes share it too.
        # Serialize the whole read-modify-write, not just the atomic rename.
        self._lock = file_lock(self.file.with_name(self.file.name + ".lock"))

    def _read(self) -> dict[str, str]:
        try:
            return json.loads(self.file.read_text())["packages"]
        except FileNotFoundError:
            return {}

    def _write(self, data: dict[str, str]) -> None:
        atomic_write(self.file, dump_json({"packages": data}))

    def list(self) -> list[Package]:
        return [Package(pid, Path(p)) for pid, p in sorted(self._read().items())]

    def get(self, pid: str) -> Package:
        p = self._read().get(pid)
        if p is None:
            raise not_found("package", pid)
        return Package(pid, Path(p))

    def create(self, root: Path, identifier: Identifier | None, adopt: bool = False, track: Track | None = _UNSET,
               pid: str | None = None, starts_over: Package | None = None) -> Package:
        """``track``: for a new package (default recreation). An adopted package keeps its stored track, whatever it is; asking
        for a different one is refused rather than certifying the package for a workflow it was not made with. ``pid``: the
        id to register it under (default: the folder's name), with -2, -3 … if taken. ``starts_over``: an earlier reproduction
        of the same paper, which the new package names in ``related``; nothing is copied from it and it isn't changed."""
        if track is _UNSET:
            track = None if adopt else "recreation"
        root = root.expanduser().resolve()
        related = []
        if starts_over is not None:
            if root.is_relative_to(starts_over.root.resolve()):
                raise ApiError(403, "path_not_allowed", f"{root} is inside the earlier reproduction's folder, which stays as it is; choose another folder")
            related = [starts_over.as_earlier_reproduction()]
        if not settings().path_allowed(root):
            raise ApiError(403, "path_not_allowed", f"{root} is outside the configured allowed_roots")
        with self._lock:
            data = self._read()
            existing = next((pid for pid, p in data.items() if Path(p) == root), None)
            if existing:
                raise conflict("package_exists", f"{root} is already registered as {existing!r}", {"id": existing})
            if (root / MANIFEST).exists() or (root / MANIFEST).is_symlink():
                if not adopt:
                    raise conflict("package_exists", f"{root} already contains a package; pass adopt to register it")
                if versions.regular_stat(root, root / MANIFEST) is None:
                    raise ApiError(400, "not_a_file", f"{root / MANIFEST} is not a regular file inside the package")
                v = versions.check(root)
                dp = next((f for f in v.files if f.schema_name == "datapackage"), None)
                if dp is not None and dp.state in ("newer", "unsupported"):  # registered all the same, so the app can say what to do
                    raw = versions.manifest_meta(Package("-", root).read_json(MANIFEST))
                    stored = raw.get("track") if isinstance(raw, dict) else None
                else:
                    stored = Package("-", root).load().reprocrowd.track  # must be a valid manifest
                if track is not None and track != stored and not (stored is None and track == "recreation"):
                    raise conflict("track_mismatch", f"{root} is a {stored or 'package with an unspecified track'} package, not {track}", {"track": stored})
            elif root.exists() and any(root.iterdir()):
                raise conflict("folder_not_empty", f"{root} exists and is not empty")
            else:
                init_package(root, root.name, identifier, track=track, related=related)
            pid = slug(pid or root.name)
            base, i = pid, 2
            while pid in data:
                pid, i = f"{base}-{i}", i + 1
            data[pid] = str(root)
            self._write(data)
        return Package(pid, root)

    def remove(self, pid: str) -> None:
        with self._lock:
            data = self._read()
            if data.pop(pid, None) is None:
                raise not_found("package", pid)
            self._write(data)
