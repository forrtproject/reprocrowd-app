"""Which versions of its stored files a package holds, read before any file is validated (issue #245).

A package is a reproducibility record: it is never rewritten to fit a newer format. Each stored file's version (its
``schema_version``; ``datapackage.json``: ``reprocrowd.version``; no field: the first version) decides what this backend may do
with the package:

- ``writable``: every file is at the version this backend writes. The workflow works as usual.
- ``read_only``: some file is at an older version that an in-memory reader in READERS shows without losing anything. The
  package can be looked at, never changed.
- ``unsupported``: some file is at an older version without a reader (or its version can't be read). The backend refuses to
  work with the package, in one problem (``package_version_unsupported``) that names the file and the versions it reads.
- ``newer``: some file is at a version newer than this backend knows. Update ReproCrowd (``package_version_newer``).

Every version bump counts: there are no compatible bumps. A PR that bumps a stored file's version adds the old version's
reader here, with a sample file a test opens read-only (see the issue, point 5). The exception is the bump of targets.json,
actions.json, call.json, results_schema.json and analysis_plan.json from 1.0 to 1.1 (#269, #288), which no release had written
in their last 1.0 shape: their 1.0 has no reader, so a package with such a file is unsupported.

The pre-#36 shape of ``targets.json`` and ``actions.json`` says ``1.0`` like the shape that followed it; it is recognised by its ``quote``
field and has no reader (#266).

Some readers leave something out. Job records up to 1.3 named the git commits ReproCrowd made in the package
(``commit_before``, ``commit_after``, ``git_note``). ReproCrowd no longer keeps a git history, so the job 1.4 model has no
such fields; the stored file keeps them. A code-generation job that ran without git (``git_note``) compared nothing, so its
``changed_files`` is shown as unknown (null) rather than as the empty list it stored. ``actions.json`` up to 1.3 and
``analysis_plan.json`` 1.1 named the steps each action or step ran after (``depends_on``). Which step uses which is now the
workflow code's (``_targets.R``, ``Snakefile``), so these are shown without it; the stored file keeps it.
"""
from __future__ import annotations

import json
import os
import stat
import threading
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field, RootModel, computed_field

from .errors import conflict
from .schemas import SCHEMAS, schema_path
from .schemas.manifest import Manifest, unsafe_parts
from .schemas.paper_folder import PaperFile
from .schemas.tolerance_comparison import ToleranceComparison

MANIFEST = "datapackage.json"

Reader = Callable[[Any], BaseModel]


def _datapackage_1_0(data: Any) -> Manifest:
    """1.1 added written_by, front_end and related, which a 1.0 package doesn't have."""
    key = "reprocrowd" if "reprocrowd" in data else "metareader"
    return Manifest.model_validate({**data, key: {**data[key], "version": "1.1"}}, context={"stored": True})


def _read_vetting(name: str, *, legacy: bool) -> Reader:
    """Read the stored snapshot unchanged. Only the earliest versions exclude benchmark decisions."""
    schema = SCHEMAS[name]
    return lambda data: schema.model.model_validate({**data, "schema_version": schema.version},
                                                    context={"stored": True, "before_benchmark": legacy})


#: Fields of a job's result up to job 1.3 that no longer exist: the package's git commits.
GIT_FIELDS = ("commit_before", "commit_after", "git_note")


def _read_job(*, legacy: bool) -> Reader:
    read = _read_vetting("job", legacy=legacy)

    def reader(data: Any) -> BaseModel:
        result = data.get("result") if isinstance(data, dict) else None
        if isinstance(result, dict):
            shown = {k: v for k, v in result.items() if k not in GIT_FIELDS}
            # A code-generation job that found no git compared nothing: its empty list means unknown, not "nothing changed".
            # An original-code assistant's changed_files came from snapshots, whatever its git_note says.
            if result.get("type") == "codegen" and result.get("git_note"):
                shown["changed_files"] = None
            data = {**data, "result": shown}
        return read(data)
    return reader


def _without_depends_on(item: Any) -> Any:
    return {k: v for k, v in item.items() if k != "depends_on"} if isinstance(item, dict) else item


def _read_actions(*, legacy: bool) -> Reader:
    """Up to 1.3, an action named the actions that ran before it (depends_on). The wiring of the steps is now the workflow code's,
    so it is left out of what is shown; the stored file keeps it. Rejected items are the model's raw output and stay as they were."""
    read = _read_vetting("actions", legacy=legacy)

    def reader(data: Any) -> BaseModel:
        if not isinstance(data, dict):
            return read(data)
        out = dict(data)
        if isinstance(manual := data.get("manual"), list):
            out["manual"] = [_without_depends_on(i) for i in manual]
        if isinstance(runs := data.get("llm_runs"), list):
            out["llm_runs"] = [{**run, "entries": [{**e, **{k: _without_depends_on(e[k]) for k in ("base", "edit") if e.get(k) is not None}}
                                                   if isinstance(e, dict) else e for e in run["entries"]]}
                               if isinstance(run, dict) and isinstance(run.get("entries"), list) else run for run in runs]
        return read(out)
    return reader


def _read_analysis_plan_1_1(data: Any) -> BaseModel:
    """1.1 listed the steps each step depended on (depends_on); the wiring of the steps is now the workflow code's, so it is
    left out of what is shown. The stored file keeps it."""
    model = SCHEMAS["analysis-plan"].model
    if not isinstance(data, dict):
        return model.model_validate(data, context={"stored": True})
    steps = data.get("steps")
    shown = {**data, "schema_version": SCHEMAS["analysis-plan"].version,
             **({"steps": [_without_depends_on(s) for s in steps]} if isinstance(steps, list) else {})}
    return model.model_validate(shown, context={"stored": True})


def _read_paper_1(data: Any) -> PaperFile:
    """Version 1 linked only the tracks. Leave their manifests and paper.json untouched."""
    if isinstance(data, dict) and "extraction" in data:
        raise ValueError("paper.json version 1 cannot contain 'extraction'")
    return PaperFile.model_validate({**data, "schema_version": "2", "extraction": None})


# schema name → older version → reader that shows a file of that version as the current model, in memory only
READERS: dict[str, dict[str, Reader]] = {
    "paper": {"1": _read_paper_1},
    "datapackage": {"1.0": _datapackage_1_0},
    # Up to 1.3, a number was judged by its relative error. Shown as recorded, never judged again under the current policy.
    "comparison": {v: ToleranceComparison.model_validate for v in ("1.0", "1.1", "1.2", "1.3")},
    "original-code": {v: lambda data: SCHEMAS["original-code"].model.model_validate(
        {**data, "schema_version": "1.7"}, context={"stored": True}) for v in ("1.0", "1.1", "1.2", "1.3", "1.4", "1.5", "1.6")},
    "attestations": {"1.0": lambda data: SCHEMAS["attestations"].model.model_validate({**data, "schema_version": "1.1"})},
    # Historical report artifacts are shown verbatim with their archived HTML. Validation uses
    # their bundled JSON Schemas. Never reinterpret an old grade under the current policy.
    "verdict": {v: RootModel[dict[str, Any]].model_validate for v in ("1.0", "2.0", "2.1")},
    "other-track": {"1": RootModel[dict[str, Any]].model_validate},
    **{name: {"1.1": _read_vetting(name, legacy=True), "1.2": _read_vetting(name, legacy=False)}
       for name in ("llm-call", "targets")},
    "actions": {v: _read_actions(legacy=v == "1.1") for v in ("1.1", "1.2", "1.3")},
    "analysis-plan": {"1.1": _read_analysis_plan_1_1},
    "interpretation": {v: _read_vetting("interpretation", legacy=v == "1.0") for v in ("1.0", "1.1", "1.2")},
    # Up to 1.3, results named the git commits ReproCrowd made in the package (commit_before, commit_after) and why it couldn't
    # (git_note). ReproCrowd no longer keeps a git history, so these are left out of what is shown.
    "job": {v: _read_job(legacy=v == "1.0") for v in ("1.0", "1.1", "1.2", "1.3")},
    # Before 1.5, differences were recorded only on individual analyses; before 1.6, sub_call_ids was absent;
    # before 1.7, findings that a shared difference accounts for were removed or stayed among the analysis's own.
    "descriptive": {v: _read_vetting("descriptive", legacy=v == "1.0") for v in ("1.0", "1.1", "1.2", "1.3", "1.4", "1.5", "1.6")},
}

Access = Literal["writable", "read_only", "unsupported", "newer"]
FileState = Literal["readable", "unsupported", "newer"]

PRE_SENTENCE_IDS = "1.0, before sentence ids"  # the pre-#36 shape of targets.json / actions.json


class StoredFileVersion(BaseModel):
    path: str = Field(description="package-relative path")
    schema_name: str = Field(description="the file's schema in GET /v1/schemas")
    version: str | None = Field(description="the version the file is at; null when it can't be read")
    current: str = Field(description="the version this backend writes")
    readable: list[str] = Field(description="versions this backend reads: the current one, and older ones it shows read-only")
    state: FileState = Field(description="readable: an older version shown read-only; unsupported: an older version this backend "
                                         "can't read; newer: a version newer than this backend")


class Producer(BaseModel):
    name: str
    version: str


class PackageVersion(BaseModel):
    """Whether this backend can work with the package, as far as the versions of its stored files go."""

    access: Access = Field(description="writable: every file is at the current version; read_only: some file is older, and shown "
                                       "without changes; unsupported: some file is at an older version this backend can't read; "
                                       "newer: some file is newer than this backend")
    files: list[StoredFileVersion] = Field(default_factory=list, description="the files that aren't at the current version")
    written_by: Producer | None = Field(default=None, description="the backend that last wrote the package, if it recorded itself")

    @computed_field(description="for people: what is wrong and what to do")  # type: ignore[prop-decorator]
    @property
    def message(self) -> str:
        if self.access == "writable":
            return "every file is at the current version"
        worst = [f for f in self.files if f.state == {"read_only": "readable"}.get(self.access, self.access)]
        f = worst[0]
        names = ", ".join(g.path for g in worst[:3]) + (f" and {len(worst) - 3} more files" if len(worst) > 3 else "")
        names = names if len(worst) != 2 else " and ".join(g.path for g in worst)
        are = "are" if len(worst) > 1 else "is"
        by = f" It was last written by {self.written_by.name} {self.written_by.version}." if self.written_by else ""
        if len({g.version for g in worst}) > 1 and all(g.version not in (None, PRE_SENTENCE_IDS) for g in worst):
            # files at different versions: each is named with its own
            listed = [f"{g.path} (version {g.version})" for g in worst[:3]]
            names = (" and ".join(listed) if len(listed) == 2 else ", ".join(listed)) + (f" and {len(worst) - 3} more files" if len(worst) > 3 else "")
            currents = " and ".join(dict.fromkeys(g.current for g in worst))
            what = {"newer": f"{names} are at versions newer than this backend reads.",
                    "read_only": f"{names} are at older versions (this backend writes {currents}).",
                    }.get(self.access, f"{names} are at older versions this backend can't read.")
        elif f.version == PRE_SENTENCE_IDS:
            what = f"{names} {are} in the format of ReproCrowd 0.1.1 and earlier, from before sentence ids, which this backend can't read."
        elif f.version is None:
            what = f"{names} {'have versions' if len(worst) > 1 else 'has a version'} this backend can't read."
        elif self.access == "newer":
            what = f"{names} {are} at version {f.version}, newer than this backend reads ({', '.join(f.readable)})."
        elif self.access == "read_only":
            what = f"{names} {are} at version {f.version}, an older version (this backend writes {f.current})."
        else:
            what = f"{names} {are} at version {f.version}, an older version this backend can't read (it reads {', '.join(f.readable)})."
        if self.access == "newer":
            return f"{what}{by} Update ReproCrowd to open the package."
        if self.access == "read_only":
            return f"{what}{by} The package opens read-only; to keep working on the paper, start a new reproduction of it."
        return f"{what}{by} The package is left as it is; to work on the paper, start a new reproduction of it."


def readable(name: str) -> list[str]:
    """Versions of a schema this backend reads, oldest first."""
    return sorted({SCHEMAS[name].version, *READERS.get(name, {})}, key=lambda v: _key(v) or ())


def _first(name: str) -> str:
    """The first version of a schema, as its files write it ("1" or "1.0")."""
    return next((v for v in readable(name) if _key(v) == (1,)), "1.0")


def _key(v: Any) -> tuple[int, ...] | None:
    """1.0 → (1,), 2.1 → (2, 1): trailing zeros don't count, so 1 and 1.0 are the same version."""
    if not isinstance(v, str):
        return None
    try:
        parts = [int(p) for p in v.split(".")]
    except ValueError:
        return None
    if not parts or any(p < 0 for p in parts):
        return None
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def manifest_meta(data: Any) -> Any:
    """A manifest's metadata block: ``reprocrowd``, or the legacy ``metareader`` alias. None: it has neither, so it is damaged
    rather than old."""
    if not isinstance(data, dict):
        return None
    return data["reprocrowd"] if "reprocrowd" in data else data.get("metareader")


def _stored(name: str, data: Any) -> tuple[str | None, bool] | None:
    """(the version a file says it is at, whether the field was there); None for a file that isn't a JSON object at all, which is
    damaged rather than at some version (validation says so)."""
    holder = manifest_meta(data) if name == "datapackage" else data
    if not isinstance(holder, dict):
        return None
    key = "version" if name == "datapackage" else "schema_version"
    if key not in holder:
        return _first(name), False
    v = holder[key]
    return (v if isinstance(v, str) else None), True


def pre_sentence_ids(data: Any) -> bool:
    """targets.json / actions.json in the shape from before #36: items quote the paper (``quote``) instead of citing sentence ids
    only. Rejected items are left out: they are the model's raw output, which may carry any key."""
    if not isinstance(data, dict):
        return False
    manual = data.get("manual")
    items = list(manual) if isinstance(manual, list) else []
    runs = data.get("llm_runs")
    for run in runs if isinstance(runs, list) else []:
        entries = run.get("entries") if isinstance(run, dict) else None
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict):
                items += [entry.get("base"), entry.get("edit")]
    return any(isinstance(i, dict) and "quote" in i for i in items)


def file_version(name: str, rel: str, data: Any) -> StoredFileVersion | None:
    """None when the file is at the current version."""
    current, reads = SCHEMAS[name].version, readable(name)
    if (stored := _stored(name, data)) is None:
        return None
    v, _ = stored
    if name in ("targets", "actions") and pre_sentence_ids(data):
        return StoredFileVersion(path=rel, schema_name=name, version=PRE_SENTENCE_IDS, current=current, readable=reads, state="unsupported")
    k = _key(v)
    if k is not None and k == _key(current):
        return None
    if k is not None and k > (_key(current) or ()):
        state: FileState = "newer"
    elif k is not None and any(k == _key(r) for r in READERS.get(name, {})):
        state = "readable"
    else:
        state = "unsupported"
    return StoredFileVersion(path=rel, schema_name=name, version=v, current=current, readable=reads, state=state)


def read(name: str, data: Any) -> BaseModel:
    """A stored file as this backend's model, in memory: at the current version as it is, at an older one through its reader.
    Raises pydantic's ValidationError when the file doesn't fit, and ValueError when no reader reads its version."""
    model, stored = SCHEMAS[name].model, _stored(name, data)
    k = _key(stored[0]) if stored else _key(SCHEMAS[name].version)  # not an object: the model says what is wrong
    v = stored[0] if stored else None
    if k is not None and k == _key(SCHEMAS[name].version) and not (name in ("targets", "actions") and pre_sentence_ids(data)):
        return model.model_validate(data, context={"stored": True})  # as saved: checks that apply only to new saves are skipped
    reader = next((r for ver, r in READERS.get(name, {}).items() if k is not None and _key(ver) == k), None)
    if reader is None:
        raise ValueError(f"no reader for {name} version {v}")
    return reader(data)


def parse_manifest(raw: bytes) -> Manifest:
    """datapackage.json as this backend's model: of a package, or inside a ZIP made by an earlier version. One at an older
    version comes through its reader, for showing only: ``Package.edit()`` refuses to save it."""
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    f = file_version("datapackage", MANIFEST, data)
    if f is not None and f.state == "readable":
        m = read("datapackage", data)
        assert isinstance(m, Manifest)
        return m
    return Manifest.model_validate_json(raw)


# ---------- the files of a package ----------

_cache: dict[tuple[str, str, tuple[str, ...]], tuple[tuple[int, int, int, int], StoredFileVersion | None]] = {}  # (file, schema, readers) → stamp → version
_cache_lock = threading.Lock()


def regular_stat(root_resolved: Path, path: Path) -> os.stat_result | None:
    """lstat of a regular file contained in root_resolved; None for symlinks, FIFOs, dirs, escapes, or missing files."""
    try:
        st = path.lstat()
    except OSError:
        return None
    from .staging import _is_link

    if not stat.S_ISREG(st.st_mode) or _is_link(path, st):
        return None
    try:
        if not path.resolve().is_relative_to(root_resolved):
            return None
    except OSError:
        return None
    return st


def _plain_directory(path: Path) -> bool:
    from .staging import _is_link

    try:
        st = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not _is_link(path, st)


def _check_file(name: str, root: Path, rel: str, root_resolved: Path | None = None) -> StoredFileVersion | None:
    """Missing, non-regular, escaping, or unparseable files are left to validation, which says what is wrong with them."""
    root_resolved = root_resolved or root.resolve()
    # Version checks run before restore can remove links blocking a product.
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts or unsafe_parts(parts):
        return None
    p = root
    for part in parts[:-1]:
        p /= part
        if not _plain_directory(p):
            return None
    p /= parts[-1]
    st = regular_stat(root_resolved, p)
    if st is None:
        return None
    stamp = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
    key = (str(p), name, tuple(sorted(READERS.get(name, ()))))
    with _cache_lock:
        hit = _cache.get(key)
    if hit and hit[0] == stamp:
        return hit[1]
    try:
        data = json.loads(p.read_bytes())
    except (OSError, ValueError):
        return None
    out = file_version(name, rel, data)
    with _cache_lock:
        if len(_cache) > 4096:
            _cache.clear()
        _cache[key] = (stamp, out)
    return out


def _stored_files(root: Path, manifest: Any) -> list[tuple[str, str]]:
    """(schema name, path) of every stored file with a version: the resources the manifest gives a schema, and the local-only
    records it doesn't list (repairs.json, same_results.json, main_claims.json, step_settings.json, job records, model call records)."""
    by_schema = {schema_path(n): n for n, e in SCHEMAS.items() if e.kind == "package"}
    out: dict[str, str] = {}
    for r in manifest.get("resources") or [] if isinstance(manifest, dict) else []:
        if isinstance(r, dict) and isinstance(r.get("path"), str) and (name := by_schema.get(r.get("jsonSchema"))):
            out[r["path"]] = name
    out.setdefault("repairs.json", "repairs")
    out.setdefault("same_results.json", "same-results")
    out.setdefault("main_claims.json", "main-claims")
    out.setdefault("step_settings.json", "step-settings")
    out.setdefault("extraction_snapshot.json", "extraction-snapshot-ref")
    snapshots = root / "snapshots"
    if _plain_directory(snapshots):
        for f in snapshots.glob("*.json"):
            out.setdefault(f"snapshots/{f.name}", "extraction-snapshot")
    jobs = root / "jobs"
    if _plain_directory(jobs):
        for f in jobs.glob("*.json"):
            if f.name != "automation.json":  # the workflow's own state: replaced when unreadable, never a reason to refuse
                out.setdefault(f"jobs/{f.name}", "job")
    calls = root / "llm-calls"
    if _plain_directory(calls):
        for folder in calls.iterdir():
            if _plain_directory(folder):
                out.setdefault(f"llm-calls/{folder.name}/call.json", "llm-call")
    return [(n, rel) for rel, n in sorted(out.items())]


def check(root: Path) -> PackageVersion:
    """The versions of a package's stored files. A missing or unreadable datapackage.json is left to whoever loads it."""
    root_resolved = root.resolve()
    manifest_path = root / MANIFEST
    if regular_stat(root_resolved, manifest_path) is None:
        return PackageVersion(access="writable")
    try:
        manifest = json.loads(manifest_path.read_bytes())
    except (OSError, ValueError):
        return PackageVersion(access="writable")
    files = [f for f in [file_version("datapackage", MANIFEST, manifest)] if f]
    if not any(f.state == "newer" for f in files):  # a newer manifest may list its files differently: don't guess
        files += [f for n, rel in _stored_files(root, manifest) if (f := _check_file(n, root, rel, root_resolved))]
    states = {f.state for f in files}
    access: Access = ("newer" if "newer" in states else "unsupported" if "unsupported" in states
                      else "read_only" if "readable" in states else "writable")
    meta = manifest_meta(manifest)
    by = meta.get("written_by") if isinstance(meta, dict) else None
    try:
        producer = Producer.model_validate(by) if by is not None else None
    except ValueError:
        producer = None
    return PackageVersion(access=access, files=files, written_by=producer)


# ---------- refusing ----------

PROBLEMS = {
    "read_only": ("package_read_only", "The package is at an older version and opens read-only; start a new reproduction to change it"),
    "unsupported": ("package_version_unsupported", "The package's format version is unsupported or can't be read by this backend"),
    "newer": ("package_version_newer", "The package is at a version newer than this backend; update ReproCrowd"),
}


def refusal(v: PackageVersion):
    code, _ = PROBLEMS[v.access]
    return conflict(code, v.message, {"version": v.model_dump(mode="json")})


def ensure_readable(root: Path) -> PackageVersion:
    """The package's version, if this backend can show it (writable or read-only)."""
    v = check(root)
    if v.access in ("unsupported", "newer"):
        raise refusal(v)
    return v


def ensure_writable(root: Path) -> None:
    v = check(root)
    if v.access != "writable":
        raise refusal(v)


def ensure_access(root: Path, *, write: bool) -> None:
    """What every use of a package needs first (issue 245): a version this backend can work with. An older version without a
    reader, or a newer one, is refused altogether; a read-only package (an older version with a reader) when it would change."""
    if write:
        ensure_writable(root)
    else:
        ensure_readable(root)


def ensure_paper_readable(path: Path) -> None:
    """paper.json at a version this backend can't read gets the same problem as a package; any other fault is the caller's."""
    if regular_stat(path.parent.resolve(), path) is None:
        return
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return
    f = file_version("paper", path.name, data)
    if f is not None and f.state != "readable":
        raise refusal(PackageVersion(access=f.state, files=[f]))
