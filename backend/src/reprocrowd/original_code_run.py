"""Copy-first execution and declarative extraction for original-code packages."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping

from . import childenv, deps, discovery, drivers, evidence, extractor, files, gitrepo, jobs, lint, original_code, repairs, sandbox, staging
from .compare import check_output
from .config import private_folders, settings
from .curation import canonical_sha256
from .errors import conflict
from .extractions import Passages
from .package import Package, atomic_write, dump_json, sha256_file
from .run import RESULTS, _prepare_clean_env, interpreter_first, _RUNTIME_CACHE_NAMES, _RUNTIME_CACHE_DIRS, classify_failure, find_program, frozen_targets
from .table_layout import shape
from .schemas.curation import Target
from .schemas.exports import OutputResult, ReproducedOutput
from .schemas.jobs import EntrypointRunRecord, Job, JobStatus, RunIsolation, RunResult
from .schemas.original_code import (EntrypointSpec, ExtractionMapping, LogRegexSelector, OriginalCodeSpec, RepairPatch,
                                    compound_selector, console_artifacts, console_selections, safe_relative)

_COMMAND = "Original code"
_MAX_ARTIFACTS = 1000
_MAX_ARTIFACT_BYTES_PER_STEP = 128 * 1024 * 1024
_CHUNK = 64 * 1024


@dataclass
class Repeat:
    number: int
    isolation: RunIsolation | None = None
    entrypoints: dict[str, EntrypointRunRecord] = field(default_factory=dict)
    extractions: list[dict[str, Any]] = field(default_factory=list)
    figures: dict[str, tuple[Path, str]] = field(default_factory=dict)

    def records(self) -> list[dict]:
        return [e.model_dump(mode="json", exclude_none=True) for e in self.entrypoints.values()]

    def extraction(self) -> dict[str, Any]:
        return {"run": self.number, "entries": self.extractions, "entrypoints_sha256": canonical_sha256(self.records())}


@dataclass
class Attempt:
    snapshot: dict[str, str] | None = None
    staged_sha256: dict[str, str] = field(default_factory=dict)  # what the first repeat staged, by workspace path
    commit_before: str | None = None
    environment: dict[str, Any] | None = None
    preserved: dict[str, dict[str, str]] = field(default_factory=dict)
    python_paths: list[Path] = field(default_factory=list)
    python_prefix: Path | None = None
    libs: dict[str, Path] = field(default_factory=dict)  # the package's isolated libraries, by language
    repeats: list[Repeat] = field(default_factory=list)
    resolved_paths: list[dict[str, str]] = field(default_factory=list)


def _entrypoints(spec: OriginalCodeSpec, staged: dict[str, str]) -> list[tuple[EntrypointSpec, str]]:
    result = []
    for ep in original_code.execution_order(spec):
        source = original_code.resolve_script(staged, ep)
        if source is None or source not in staged:
            raise conflict("original_code_blocked", f"{ep.id}: {ep.path} is not a staged script.")
        result.append((ep, source))
    return result


def _link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _regular(path: Path) -> bool:
    try:
        return not _link(path) and stat.S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def _within(root: Path, path: Path) -> bool:
    """Check all components below the trusted root, including the final one."""
    return path.is_relative_to(root) and all(not _link(p) for p in (path, *path.parents) if p.is_relative_to(root))


def _digest(path: Path) -> str:
    return f"sha256:{sha256_file(path)}"


class _Baseline(dict[str, str]):
    """Workspace path -> sha256 digest, carrying stat signatures for unchanged baseline files."""

    def __init__(self) -> None:
        super().__init__()
        self.stats: dict[str, tuple[int, int, int]] = {}


def _copy_hashed(source: Path, destination: Path) -> str:
    """Copy a regular file and compute its sha256 in a single read/write pass."""
    h = hashlib.sha256()
    with source.open("rb") as src, destination.open("wb") as dst:
        for chunk in iter(lambda: src.read(1 << 20), b""):
            h.update(chunk)
            dst.write(chunk)
    return f"sha256:{h.hexdigest()}"


def _safe_stat_sig(path: Path) -> tuple[int, int, int]:
    """Ensure a freshly staged file's mtime precedes any immediate write, preventing coarse-clock collisions."""
    st = path.lstat()
    if abs(time.time_ns() - st.st_mtime_ns) < 2_000_000_000:
        try:
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns - 2_000_000_000))
            st = path.lstat()
        except OSError:
            pass
    return (st.st_size, st.st_mtime_ns, st.st_ino)


def _stage(pkg: Package, workspace: Path, staged: dict[str, str], expected: dict[str, str],
           patched: dict[str, bytes], ctx: jobs.JobContext) -> _Baseline:
    hashes = _Baseline()
    for src, name in staged.items():
        if status := ctx.stop_status():
            raise jobs.JobStopped(status)
        if ctx.aborted():
            raise jobs.JobAborted()
        source = pkg.path(src)
        if not _within(pkg.root, source) or not _regular(source):
            raise ValueError(f"{src} is missing or is not a regular input file.")
        destination = workspace / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        if src in patched:
            actual = _digest(source)
            if actual != expected[src]:
                raise ValueError(f"{src} differs from its manifest hash.")
            body = patched[src]
            destination.write_bytes(body)
            actual = f"sha256:{hashlib.sha256(body).hexdigest()}"
        else:
            actual = _copy_hashed(source, destination)
            if actual != expected[src]:
                raise ValueError(f"{src} differs from its manifest hash.")
        hashes[name] = actual
        hashes.stats[name] = _safe_stat_sig(destination)
    return hashes


def _workspace_files(workspace: Path) -> Iterator[tuple[str, Path]]:
    if _link(workspace):
        raise ValueError("The staged workspace was replaced with a link.")
    for current, dirs, names in workspace.walk():
        dirs[:] = sorted(d for d in dirs if d not in _RUNTIME_CACHE_DIRS and not _link(current / d))
        for name in sorted(names):
            if name in _RUNTIME_CACHE_NAMES or name.endswith(".pyc") or name.startswith(".reprocrowd-stata-"):
                continue
            path = current / name
            if _regular(path):
                yield path.relative_to(workspace).as_posix(), path


def _safe_artifact(rel: str) -> bool:
    # Preserve the exact workspace-relative name used by selectors. Ignore names
    # that cannot be recorded portably, including alternate data streams.
    try:
        rel.encode("utf-8")
        return safe_relative(rel) == rel and not re.search(r'[<>:"|?*]', rel)
    except ValueError:
        return False


def _collect(workspace: Path, baseline: dict[str, str], staged_hashes: set[str], folder: Path,
             log_path: Path, step: EntrypointRunRecord) -> dict[str, str]:
    folder.mkdir(parents=True, exist_ok=True)
    total = 0

    def copy(rel: str, source: Path) -> None:
        nonlocal total
        limit = min(extractor.MAX_ARTIFACT_BYTES, _MAX_ARTIFACT_BYTES_PER_STEP - total)
        if source.stat().st_size > limit or len(step.artifacts) >= _MAX_ARTIFACTS:
            return
        with source.open("rb") as src:
            data = src.read(limit + 1)
        if len(data) > limit:
            return
        dest = folder / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("xb") as out:
            out.write(data)
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        step.artifacts[rel] = digest
        if digest in staged_hashes:
            step.copied_from_workspace.append(rel)
        total += len(data)

    copy("stdout.log", log_path)
    prev_stats: dict[str, tuple[int, int, int]] = getattr(baseline, "stats", {})
    now_ns = time.time_ns()
    current = _Baseline()
    for rel, path in _workspace_files(workspace):
        st = path.lstat()
        sig = (st.st_size, st.st_mtime_ns, st.st_ino)
        if rel in baseline and prev_stats.get(rel) == sig:
            digest = baseline[rel]
            current.stats[rel] = sig
        else:
            digest = _digest(path)
            if abs(now_ns - st.st_mtime_ns) >= 2_000_000_000:
                current.stats[rel] = sig
        current[rel] = digest
        # stdout.log is reserved for the backend's per-step stream.
        if digest != baseline.get(rel) and rel.split("/", 1)[0].casefold() != "stdout.log" and _safe_artifact(rel):
            copy(rel, path)
    return current


def _runtime_info() -> dict[str, list[str] | None]:
    runtime = {name: find_program(name) for name in ("Rscript", "python3", "quarto", "jupyter")}
    runtime["stata"] = drivers.find_stata_cli()
    return runtime


def _probe(ctx: jobs.JobContext, argv: list[str], cwd: Path, env: dict[str, str]) -> str | None:
    try:
        proc = ctx.run(argv, cwd=cwd, env=env, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.decode("utf-8", errors="replace").strip() if proc.returncode == 0 else None


def _installed_libraries(pkg: Package, staged: dict[str, str], patched: dict[str, bytes]) -> dict[str, list[str]]:
    r: set[str] = set()
    python: set[str] = set()
    for src, dest in staged.items():
        suffix = Path(dest).suffix.lower()
        if suffix not in {".r", ".py", ".rmd", ".qmd", ".ipynb"}:
            continue
        text = repairs.decode(patched[src])[0] if src in patched else discovery._read(pkg.path(src))
        if text is None:
            continue
        for script in discovery._scripts(dest, text):
            if script.language == "r":
                lint._check_r_file(dest, script.code, pkg.root, [], r, [])
            elif script.language == "python":
                lint._check_python_file(dest, script.code, pkg.root, [], python, [])
    return {"r": sorted(r), "python": sorted(python - set(sys.stdlib_module_names))}


def _prepare_environment(
    pkg: Package, ctx: jobs.JobContext, runtime: dict[str, list[str] | None],
    staged: dict[str, str], patched: dict[str, bytes], base: dict[str, str], attempt: Attempt,
) -> bool:
    """Probe pandoc, preserved user libraries, and runtime versions in one parallel wave before repeats start."""
    names = _installed_libraries(pkg, staged, patched)
    probe_env = {k: v for k, v in base.items() if k.upper() != "PYTHONPATH"}

    with tempfile.TemporaryDirectory(prefix="reprocrowd-env-") as env_dir:
        scratch = Path(env_dir)

        def probe_python() -> tuple[dict[str, str], str | None, dict[str, str]]:
            python = runtime["python3"]
            if not python:
                return {}, None, {}
            raw = _probe(ctx, [*python, "-I", "-S", "-c",
                               "import json, site, sys; print(json.dumps([sys.version.split()[0], site.getusersitepackages(), sys.base_prefix, site.getuserbase()]))"],
                         scratch, probe_env)
            if not raw:
                return {}, None, {}
            py_ver, user_site, prefix, user_base = json.loads(raw)
            preserved = {"PYTHONUSERBASE": user_base} if user_base and "PYTHONUSERBASE" not in probe_env else {}
            attempt.python_paths = [Path(p) for p in [user_site, *base.get("PYTHONPATH", "").split(os.pathsep)]
                                    if Path(p).is_absolute() and Path(p).is_dir()]
            attempt.python_prefix = Path(prefix)
            if not names["python"]:
                return preserved, py_ver, {}
            # Discover distributions via metadata. Importing the named modules would
            # execute code outside the author script's sandbox.
            code = """
import importlib.metadata as m, json, site, sys
names, paths, libs, aliases = json.loads(sys.argv[1])
sys.path[:0] = libs
sys.path.extend([*site.getsitepackages(), *paths])
# Python 3.10+; before, the import names ReproCrowd knows to differ from their distribution's (sklearn: scikit-learn)
owners = m.packages_distributions() if hasattr(m, "packages_distributions") else {k: [v] for k, v in aliases.items()}
result = {}
for name in names:
    for distribution in owners.get(name, [name]):
        try:
            result[distribution] = m.version(distribution)
        except m.PackageNotFoundError:
            pass
print(json.dumps(result))
"""
            clean_py = _prepare_clean_env(python, scratch, preserved=preserved, means="proxy")[0]
            installed = _probe(ctx, [*python, "-I", "-S", "-c", code, json.dumps([
                names["python"], list(map(str, attempt.python_paths)), [str(attempt.libs["python"])] if "python" in attempt.libs else [],
                {n: d for n in names["python"] if (d := lint._PY_IMPORT_TO_DIST.get(n) or lint._PY_IMPORT_TO_DIST.get(n.lower()))}])],
                               scratch, base | clean_py)
            return preserved, py_ver, json.loads(installed) if installed else {}

        def probe_r() -> tuple[dict[str, str], str | None, dict[str, str], dict[str, str]]:
            r = runtime["Rscript"]
            if not r:
                return {}, None, {}, {}
            code = (
                'user_libs <- .libPaths(); '
                'cat("RC-LIBS\\t", paste(user_libs, collapse = .Platform$path.sep), "\\n", sep = ""); '
                'args <- commandArgs(TRUE); '
                'if (length(args) >= 1L && nzchar(args[[1L]])) .libPaths(c(args[[1L]], user_libs)); '
                'cat("RC-VER\\t", R.version.string, "\\n", sep = ""); '
                'for (p in args[-1L]) { d <- suppressWarnings(packageDescription(p)); '
                'if (!is.na(d[1L])) cat("RC-PKG\\t", p, "\\t", d$Version, "\\t", '
                'if (identical(d$RemoteType, "github")) paste0(d$RemoteUsername, "/", d$RemoteRepo, "@", d$RemoteSha) else "", "\\n", sep = "") }'
            )
            iso_r = str(attempt.libs["r"]) if "r" in attempt.libs else ""
            raw = _probe(ctx, [*r, "--vanilla", "-e", code, iso_r, *names["r"]], scratch, probe_env)
            if not raw:
                return {}, None, {}, {}
            preserved: dict[str, str] = {}
            r_ver: str | None = None
            vers: dict[str, str] = {}
            gh: dict[str, str] = {}
            for line in raw.splitlines():
                tag, sep, rest = line.partition("\t")
                if not sep:
                    continue
                if tag == "RC-LIBS" and rest.strip():
                    preserved["R_LIBS"] = rest.strip()
                elif tag == "RC-VER":
                    r_ver = rest.strip()
                elif tag == "RC-PKG":
                    row = rest.split("\t")
                    if len(row) >= 2:
                        vers[row[0]] = row[1]
                        if len(row) >= 3 and deps.GITHUB_SPEC.fullmatch(row[2]):
                            gh[row[0]] = row[2]
            return preserved, r_ver, vers, gh

        with ThreadPoolExecutor(max_workers=3) as pool:
            pandoc_fut = pool.submit(drivers.check_pandoc, base)
            py_fut = pool.submit(probe_python)
            r_fut = pool.submit(probe_r)
            pandoc = pandoc_fut.result()
            py_preserved, python_version, py_versions = py_fut.result()
            r_preserved, r_version, r_versions, r_github = r_fut.result()

    attempt.preserved = {"Rscript": r_preserved, "python3": py_preserved}
    attempt.environment = {
        "os": platform.system(), "platform": platform.platform(),
        "python_version": python_version, "r_version": r_version,
        "pandoc_available": pandoc, "stata_cli_available": bool(runtime["stata"]),
        "renv_lock_detected": any(Path(dest).name == "renv.lock" for dest in staged.values()),
        "renv_note": "R starts with --vanilla, which skips automatic renv activation.",
        "installed_libraries": {"r": r_versions, "python": py_versions},
        "dependency_install_scope": settings().run_dependency_install_scope,
        "isolated_libraries": {lang: deps.library_versions(lang, p) for lang, p in attempt.libs.items()},
        # R packages installed from GitHub: name → owner/repo@commit (a version number alone doesn't tell two commits apart)
        "r_github_packages": r_github | (deps.library_github_sources(attempt.libs["r"]) if "r" in attempt.libs else {}),
    }
    return pandoc


def _with_r_lib(env: dict[str, str], libs: dict[str, Path]) -> dict[str, str]:
    """The isolated R library ahead of the user's and the system's, after the empty scratch library a script may install into."""
    return deps.run_env(env, {"r": libs["r"]} if "r" in libs else {})


def _isolation(meta: dict[str, Any], clean: RunIsolation) -> RunIsolation:
    means = {"macos_sandbox_exec": "sandbox", "linux_bwrap": "namespace", "none": "proxy"}[meta["backend"]]
    return RunIsolation(**(clean.model_dump() | meta | {"network_denied_by": means}))


def _read_allow(paths: list[Path], denied: list[Path], libs: Mapping[str, Path] | None = None) -> list[Path]:
    """The existing paths a step may read. Nothing inside the denied folders (the package among them), except exactly the
    package's isolated libraries (deps.isolated_lib: real folders, reached without links); those too are never writable."""
    exempt = set((libs or {}).values())
    roots = [p.resolve() for p in denied]
    home = Path.home().resolve()
    allowed = []
    for path in paths:
        if not path.is_absolute() or not path.exists():
            continue
        real = path.resolve()
        if real in exempt:
            allowed.append(real)
        elif not home.is_relative_to(real) and not any(real.is_relative_to(root) or root.is_relative_to(real) for root in roots):
            allowed.append(real)
    return list(dict.fromkeys(allowed))


def _run_step(ctx: jobs.JobContext, cmd: drivers.DriverCommand, argv: list[str],
              env: dict[str, str], log_path: Path, scratch: Path) -> tuple[int, JobStatus | None]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("wb", buffering=0) as writer, log_path.open("rb", buffering=0) as reader:
        def drain() -> None:
            while chunk := reader.read(_CHUNK):
                ctx.stdout.write(chunk)
                if ctx.stop_status():
                    break

        terminal = None
        try:
            with ctx.process(argv, cwd=cmd.cwd, env=env, stdin=subprocess.DEVNULL,
                             stdout=writer, stderr=subprocess.STDOUT) as proc:
                while True:
                    drain()
                    if terminal := ctx.stop_status():
                        break
                    if ctx.aborted():
                        raise jobs.JobAborted()
                    try:
                        proc.wait(timeout=min(0.1, ctx.remaining()))
                    except subprocess.TimeoutExpired:
                        continue
                    break
        finally:
            while chunk := reader.read(_CHUNK):
                ctx.stdout.write(chunk)
        if cmd.log_path and _within(scratch, cmd.log_path) and _regular(cmd.log_path):
            with cmd.log_path.open("rb") as batch:
                while chunk := batch.read(_CHUNK):
                    writer.write(chunk)
                    ctx.stdout.write(chunk)
    return proc.returncode, terminal or ctx.stop_status()


def _provenance(record: EntrypointRunRecord, ep: EntrypointSpec, prior: dict[str, EntrypointRunRecord],
                patches: dict[str, RepairPatch], shared_patches: set[str]) -> None:
    ids = shared_patches | {p.id for p in patches.values() if p.target_file == record.path}
    deps = [prior[d] for d in ep.depends_on if d in prior] if ep.depends_on else list(prior.values())
    for dependency in deps:
        ids.update(dependency.applied_patch_ids)
    record.applied_patch_ids = sorted(ids)
    translated = ep.ported_from is not None or any(d.provenance in ("translated", "translated_with_approved_change") for d in deps)
    changed = any(patches[p].output_changing for p in ids)
    if translated:  # both facts are kept: a translation that also rests on an approved change says so
        record.provenance = "translated_with_approved_change" if changed else "translated"
    elif changed:
        record.provenance = "approved_change"
    else:
        record.provenance = "technical_adaptation" if ids else "unmodified_author_code"


def _resolve_paths(pkg: Package, spec: OriginalCodeSpec, attempt: Attempt, targets: dict[str, Target]) -> OriginalCodeSpec:
    """Choose one path for both repeats, based only on fresh filenames from the mapped entrypoint."""
    outputs = {e.id: set() for e in spec.entrypoints}
    workdirs = {e.id: e.working_dir for e in spec.entrypoints}
    for repeat in attempt.repeats:
        for step in repeat.entrypoints.values():
            if step.status == "succeeded":
                outputs[step.id].update(step.artifacts)
    mappings = []
    changes = []
    for m in spec.mappings:
        paths = outputs[m.entrypoint]
        layout = compound_selector(m.kind, m.selector)
        sources = layout.sources() if layout else []
        names = [m.artifact_relpath, *(s.artifact_relpath for s in sources if s.artifact_relpath)]
        corrections = {}
        for name in dict.fromkeys(names):
            if m.target_id not in targets or name in paths:
                continue
            relative = f"{workdirs[m.entrypoint]}/{name}"
            candidates = [p for p in paths if p.endswith("/" + name)]
            resolved = relative if relative in paths else candidates[0] if len(candidates) == 1 else None
            # Use the union to detect ambiguity, but require every repeat to support the same correction.
            if resolved and all((step := r.entrypoints.get(m.entrypoint)) is not None and step.status == "succeeded"
                                and resolved in step.artifacts for r in attempt.repeats):
                corrections[name] = resolved
        if corrections:
            for source in sources:
                if source.artifact_relpath in corrections:
                    source.artifact_relpath = corrections[source.artifact_relpath]
            updated = m.model_copy(update={"artifact_relpath": corrections.get(m.artifact_relpath, m.artifact_relpath),
                                           "selector": layout.model_dump(exclude_unset=True) if layout else m.selector,
                                           "outputs_seen": True, "confirmed_by": None, "confirmed_at": None})
            try:
                m = ExtractionMapping.model_validate(updated.model_dump())
            except ValueError:
                pass  # two parts resolved to the same address. Keep the original paths for correction.
            else:
                for name, resolved in corrections.items():
                    changes.append({"target_id": m.target_id, "entrypoint": m.entrypoint, "from": name, "to": resolved,
                                    "reason": "working_dir" if resolved == f"{workdirs[m.entrypoint]}/{name}" else "unique_suffix"})
        mappings.append(m)
    if not changes:
        return spec
    with pkg.locked():
        if attempt.snapshot != evidence.snapshot(pkg) or original_code.get_spec(pkg) != spec:
            raise RuntimeError("The configuration changed before the mapped paths could be resolved.")
        saved = original_code.save_spec(pkg, spec.model_copy(update={"mappings": mappings}), within_job=True)
        attempt.snapshot[original_code.FILE] = evidence.launch_digest(pkg, original_code.FILE)
        attempt.resolved_paths = changes
        return saved


def _reuse_outputs(pkg: Package, job: Job, run_dir: Path, attempt: Attempt, records: dict, ctx: jobs.JobContext) -> None:
    """Keep the original job intact. A new extraction has its own verified evidence and mapping fingerprints."""
    attempt.environment = job.result.environment_snapshot
    attempt.staged_sha256 = job.result.staged_sha256
    ctx.stdout.write(f"Extracting again from {job.id}. No author scripts were run.\n".encode())
    for record in records["runs"]:
        repeat = Repeat(record["run"], RunIsolation.model_validate(record["isolation"]))
        for raw in record["entrypoints"]:
            step = EntrypointRunRecord.model_validate(raw)
            rel = f"artifacts/run{repeat.number}/{step.id}"
            for name, digest in step.artifacts.items():
                if status := ctx.stop_status():
                    raise jobs.JobStopped(status)
                source = pkg.path(f"jobs/{job.id}/{rel}/{name}")
                if (not _safe_artifact(name) or not _within(pkg.root, source) or not _regular(source)
                        or source.stat().st_size > extractor.MAX_ARTIFACT_BYTES or _digest(source) != digest):
                    raise ValueError(f"{job.id}: the recorded artifact {name} is missing or changed.")
                dest = run_dir / rel / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, dest)
                if _digest(dest) != digest:
                    raise ValueError(f"{job.id}: the artifact {name} changed during copying.")
            step.log_path = None
            if "stdout.log" in step.artifacts:
                log = run_dir / "logs" / f"run{repeat.number}_{step.id}.log"
                log.parent.mkdir(exist_ok=True)
                shutil.copyfile(run_dir / rel / "stdout.log", log)
                step.log_path = log.relative_to(pkg.root).as_posix()
            repeat.entrypoints[step.id] = step
        attempt.repeats.append(repeat)


def _extract(folder: Path, repeat: Repeat, spec: OriginalCodeSpec, targets: dict[str, Target], passages: Passages,
             ctx: jobs.JobContext, read_deny: list[Path]) -> None:
    cache = extractor.ExtractionCache()
    confined = repeat.isolation is not None and repeat.isolation.confined is True

    # Pre-batch all regex/console specs per (entrypoint, log_file) and all rds_path mappings per (entrypoint, rds_file)
    # into ONE subprocess call per artifact per repeat.
    regex_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    rds_groups: dict[tuple[str, str], list[list[Any]]] = {}
    for mapping in spec.mappings:
        if mapping.target_id not in targets:
            continue
        entry = repeat.entrypoints.get(mapping.entrypoint)
        if entry is None or entry.status != "succeeded":
            continue
        if original_code.option_errors(mapping, targets[mapping.target_id].options):
            continue
        digest = entry.artifacts.get(mapping.artifact_relpath)
        if mapping.kind == "log_regex":
            if digest is None:
                continue
            try:
                validated = LogRegexSelector.model_validate(dict(mapping.selector))
            except Exception:
                continue
            regex_groups.setdefault((entry.id, mapping.artifact_relpath), []).append(
                validated.model_dump(mode="json", exclude_none=True)
            )
        elif mapping.kind in {"table_cells", "categorical_predicate", "derived_value"}:
            if digest is None:
                continue
            try:
                selections = console_selections(mapping.kind, dict(mapping.selector))
            except Exception:
                continue
            for sel in selections:
                if sel.artifact_relpath in entry.artifacts:
                    regex_groups.setdefault((entry.id, sel.artifact_relpath), []).append(
                        sel.model_dump(mode="json", exclude={"artifact_relpath"}, exclude_none=True)
                    )
        elif mapping.kind == "rds_path" and confined and digest is not None:
            steps = mapping.selector.get("path", mapping.selector.get("steps"))
            if isinstance(steps, list):
                rds_groups.setdefault((entry.id, mapping.artifact_relpath), []).append(steps)

    for (ep_id, rel), specs in regex_groups.items():
        if ctx.stop_status():
            break
        entry = repeat.entrypoints[ep_id]
        expected_hash = (entry.artifacts.get(rel) or "").removeprefix("sha256:") or None
        try:
            cache.prefetch_regexes(folder / ep_id, rel, specs, expected_sha256=expected_hash, run_process=ctx.run)
        except jobs.JobStopped:
            break

    for (ep_id, rel), steps_list in rds_groups.items():
        if ctx.stop_status():
            break
        entry = repeat.entrypoints[ep_id]
        expected_hash = (entry.artifacts.get(rel) or "").removeprefix("sha256:") or None
        try:
            cache.prefetch_rds(folder / ep_id, rel, steps_list, expected_sha256=expected_hash,
                               run_process=ctx.run, read_deny=read_deny)
        except jobs.JobStopped:
            break

    for mapping in spec.mappings:
        if mapping.target_id not in targets:  # disabled targets keep their mappings but do not participate
            continue
        entry = repeat.entrypoints.get(mapping.entrypoint)
        relative = mapping.artifact_relpath
        row = dict(target_id=mapping.target_id, entrypoint=mapping.entrypoint, artifact_relpath=relative,
                   artifact_sha256=None, copied_from_workspace=False, ok=False, value=None, table=None, raw_token=None, interval=None,
                   unit=mapping.unit, figure_sha256=None, figure_source_relpath=None, error_code=None, error_detail=None,
                   mapping_fingerprint=original_code.mapping_fingerprint(mapping), provenance=entry.provenance if entry else None)
        repeat.extractions.append(row)
        if entry is None or entry.status != "succeeded":
            row.update(error_code=(entry.blocker_code if entry else None) or "entrypoint_failed",
                       error_detail=entry.error if entry else "The mapped entrypoint did not run.")
            continue
        digest = entry.artifacts.get(relative)
        row.update(artifact_sha256=digest, copied_from_workspace=relative in entry.copied_from_workspace)
        status = ctx.stop_status()
        # Bounded in-process selectors can report a completed step after a
        # later step times out. External selectors still share the job deadline.
        console = console_artifacts(mapping)
        if status in {"cancelled", "interrupted"} or (status == "timeout" and (mapping.kind in {"rds_path", "log_regex"} or console)):
            row.update(error_code="extraction_interrupted", error_detail=f"The job {status}.")
            continue
        if digest is None and (mapping.kind != "rds_path" or confined):
            row.update(error_code="artifact_missing", error_detail="No fresh artifact was copied for this mapping.")
            continue
        if problems := original_code.option_errors(mapping, targets[mapping.target_id].options):
            # a stored predicate that can give an answer its output doesn't establish: package validation reports it, and its
            # label is never published as a result
            row.update(error_code="invalid_selector", error_detail="; ".join(problems))
            continue
        try:
            outcome = extractor.extract(mapping, folder / entry.id, expected_sha256=digest.removeprefix("sha256:") if digest else None,
                                        artifact_hashes={k: v.removeprefix("sha256:") for k, v in entry.artifacts.items()},
                                        confined=confined, run_process=ctx.run, read_deny=read_deny, cache=cache)
        except jobs.JobStopped as e:
            row.update(error_code="extraction_interrupted", error_detail=f"The job {e.status}.")
            continue
        row.update(ok=outcome.ok, value=outcome.value, table=outcome.table, raw_token=outcome.raw_token, interval=outcome.interval,
                   error_code=outcome.error_code, error_detail=outcome.error_detail)
        if outcome.operand_values is not None:
            row["operand_values"] = outcome.operand_values
        if outcome.operand_artifacts:
            # Additional tables and console logs count as evidence just like the mapped file.
            row["operand_artifacts"] = {k: entry.artifacts[k] for k in sorted(outcome.operand_artifacts)}
            row["copied_from_workspace"] = row["copied_from_workspace"] or any(k in entry.copied_from_workspace for k in outcome.operand_artifacts)
        if not outcome.ok:
            continue
        target = targets[mapping.target_id]
        if problem := _extraction_problem(target, outcome, mapping, passages):
            row.update(ok=False, error_code="invalid_extracted_value", error_detail=problem)
        elif target.type == "categorical" and outcome.raw_token is not None:
            row["value"] = outcome.raw_token  # e.g. a category code "01" is distinct from "1"
        elif outcome.figure_path is not None and outcome.figure_suffix is not None:
            row.update(figure_sha256=digest, figure_source_relpath=relative)
            repeat.figures[mapping.target_id] = (outcome.figure_path, outcome.figure_suffix)


def _extraction_problem(target: Target, outcome: extractor.ExtractionOutcome, mapping: ExtractionMapping,
                        passages: Passages | None = None) -> str | None:
    if problem := extractor.mapping_problem(target, mapping, passages):
        return problem
    if outcome.table is not None:
        actual = f"a table with {shape(outcome.table)}"
        if target.type == "table":
            return None
    elif outcome.figure_path is not None:
        actual = "a figure"
        if target.type == "figure":
            return None
    elif isinstance(outcome.value, (str, int, float)) and not isinstance(outcome.value, bool):
        actual = "a scalar"
        if target.type in ("number", "categorical"):
            return None
    else:
        actual = "no usable value"
    expected = f"a table with {shape(target.expected)}" if target.type == "table" else f"a {target.type} target"
    return f"Expected {expected}. {mapping.kind} extracted {actual}."


def _publish(pkg: Package, entries: list[dict], repeats: list[Repeat]) -> None:
    outputs = []
    for row in entries:
        if not row["ok"]:
            continue
        target_id = row["target_id"]
        figure = None
        figures = repeats[row.get("source_run", len(repeats)) - 1].figures
        if target_id in figures:
            source, suffix = figures[target_id]
            data = source.read_bytes()
            if "sha256:" + hashlib.sha256(data).hexdigest() != row["figure_sha256"]:
                raise ValueError(f"Copied figure for {target_id} changed after extraction.")
            figure = f"outputs/figures/{target_id}{suffix}"
            path = pkg.path(figure)
            if not _within(pkg.root, path.parent):
                raise ValueError("The figure output directory traverses a link.")
            atomic_write(path, data)
        outputs.append(OutputResult(id=target_id, value=row["value"], table=row["table"], interval=row.get("interval"),
                                    file=figure, unit=row["unit"], step=row["entrypoint"]))
    if outputs:
        atomic_write(pkg.path(RESULTS), dump_json(ReproducedOutput(results=outputs)))


def _run_repeat(
    pkg: Package, repeat: Repeat, run_dir: Path, ctx: jobs.JobContext, scratch: Path,
    spec: OriginalCodeSpec, staged: dict[str, str], expected: dict[str, str],
    patched: dict[str, bytes], patches: dict[str, RepairPatch], ordered: list[tuple[EntrypointSpec, str]],
    runtime: dict[str, list[str] | None], pandoc: bool, base: dict[str, str],
    attempt: Attempt, read_deny: list[Path], enforce: bool, allow_unconfined: bool,
) -> dict[str, str]:
    workspace = scratch / "workspace"
    workspace.mkdir()
    sentinels = scratch / "sentinels"
    sentinels.mkdir()
    initial = _stage(pkg, workspace, staged, expected, patched, ctx)
    staged_hashes = set(initial.values())
    baseline = initial

    default_env, clean = _prepare_clean_env([], scratch, preserved={}, means="proxy")
    clean_envs = {name: _prepare_clean_env(runtime[name] or [], scratch, preserved=libs, means="proxy")[0]
                  for name, libs in attempt.preserved.items()}
    if os.name == "nt":
        default_env.update(R_USER=str(scratch / "home"), APPDATA=str(scratch / "config"), LOCALAPPDATA=str(scratch / "cache"))

    def wrap(argv: list[str], allow: list[Path], log: Path | None = None) -> tuple[list[str], RunIsolation]:
        wrapped, meta = sandbox.wrap_command(argv, scratch=scratch, read_allow=_read_allow(allow, read_deny, attempt.libs),
                                            read_deny=read_deny, allow_localhost=spec.allow_localhost,
                                            enforce_sandbox=enforce, allow_unconfined=allow_unconfined,
                                            stream_files=[sandbox._real(log)] if log else [])
        return wrapped, _isolation(meta, clean)

    script_paths = {path for _, path in ordered}
    # Scripts can source shared helpers from the workspace without declaring a
    # separate entrypoint. Treat approved edits to those files as upstream.
    shared_patches = {p.id for p in patches.values() if p.target_file not in script_paths}
    _, repeat.isolation = wrap([], [])
    art_dir = run_dir / "artifacts" / f"run{repeat.number}"
    for ep, source in ordered:
        dest = staged[source]
        record = EntrypointRunRecord(id=ep.id, path=source, staged_path=dest, runner=ep.runner, status="skipped")
        # A supplied file breaks the link to the failed producer, including its patches.
        prior = {k: v for k, v in repeat.entrypoints.items() if k not in spec.preparation or not spec.preparation[k].supplied_to}
        _provenance(record, ep, prior, patches, shared_patches)
        repeat.entrypoints[ep.id] = record
        if status := ctx.stop_status():
            record.status = "timeout" if status == "timeout" else "cancelled"
            record.blocker_code, record.error = "entrypoint_failed", f"The job {status} before this entrypoint started."
            continue
        step = spec.preparation.get(ep.id)
        if step and step.supplied_to:
            record.status = "blocked"
            record.blocker_code = "entrypoint_failed" if step.failed_run else "missing_input"
            record.error = (f"Preparation failed in {step.failed_run}. Using the supplied data." if step.failed_run else
                            "A preparation input is missing. Using the supplied data.")
            continue
        if any((d not in repeat.entrypoints or repeat.entrypoints[d].status != "succeeded")
               and not (d in spec.preparation and ep.id in spec.preparation[d].supplied_to) for d in ep.depends_on):
            record.blocker_code, record.error = "entrypoint_failed", "An upstream entrypoint did not succeed."
            continue
        name = {"r_script": "Rscript", "r_markdown": "Rscript", "python_script": "python3", "stata_do": "stata"}.get(ep.runner, ep.runner)
        program = runtime[name]
        missing = name if program is None else None
        if ep.runner == "r_markdown" and not pandoc:
            missing = missing or "Pandoc"
        if ep.runner in {"quarto", "jupyter"} and runtime["python3"] is None:
            missing = missing or "python3"
        if missing:
            record.status, record.blocker_code, record.error = "blocked", "missing_runtime", f"{missing} is unavailable."
            continue

        started = time.monotonic()
        try:
            script, cwd = workspace / dest, workspace / ep.working_dir
            if (not all(_within(scratch, p) for p in (script, cwd, sentinels)) or not _regular(script) or
                    not cwd.is_dir() or not sentinels.is_dir()):
                record.status, record.blocker_code = "blocked", "missing_input"
                record.error = "The staged script, working directory, or driver directory is missing or unsafe."
                continue

            python_paths = _read_allow(attempt.python_paths, read_deny)
            py_lib = [attempt.libs["python"]] if "python" in attempt.libs else []
            cmd = drivers.build_driver(ep.runner, script, working_dir=cwd, nonce=secrets.token_hex(16),
                                       sentinel_path=sentinels / f"{ep.id}.nonce", python_paths=python_paths, python_libs=py_lib, runtime=program,
                                       script_args=ep.args)
            env = _with_r_lib(base | default_env | clean_envs.get(name, {}), attempt.libs) | cmd.env | {"PWD": str(cwd)}
            if runtime["python3"]:
                env["PATH"] = interpreter_first(env.get("PATH"), runtime["python3"][0])
            if py_lib:  # for the processes it starts (kernels of notebooks); the Python driver gets it as an argument
                env["PYTHONPATH"] = os.pathsep.join(p for p in (str(py_lib[0]), env.get("PYTHONPATH", "")) if p)
            if not spec.allow_localhost:
                env["NO_PROXY"] = env["no_proxy"] = ""
            r_libs = [Path(p) for p in env["R_LIBS"].split(os.pathsep) if p]
            runtime_paths = [Path(program[0]).resolve(), Path(cmd.argv[0]).resolve()]
            if name in {"Rscript", "stata", "quarto"}:
                runtime_paths.append(runtime_paths[0].parent.parent)
            if attempt.python_prefix and ep.runner in {"python_script", "jupyter", "quarto"}:
                runtime_paths.append(attempt.python_prefix)
            log_path = run_dir / "logs" / f"run{repeat.number}_{ep.id}.log"
            argv, isolation = wrap(cmd.argv, [*cmd.read_allow, *runtime_paths, *r_libs, *py_lib, *python_paths], log_path)
            if repeat.isolation.confined or not isolation.confined:
                repeat.isolation = isolation

            record.log_path = log_path.relative_to(pkg.root).as_posix()
            ctx.stdout.write(f"\n=== Run {repeat.number} {ep.id}: {dest} ===\n".encode())
            record.exit_code, terminal = _run_step(ctx, cmd, argv, env, log_path, scratch)
            record.sentinel_ok = (_within(scratch, cmd.sentinel_path) and
                                  drivers.sentinel_matches(cmd.sentinel_path, cmd.nonce))
            if terminal:
                record.status = "timeout" if terminal == "timeout" else "cancelled"
                record.blocker_code, record.error = "entrypoint_failed", f"The job {terminal} while this entrypoint was running."
            else:
                completion = drivers.check_completion(cmd, record.exit_code)
                record.status = "succeeded" if completion.ok and record.sentinel_ok else "failed"
                record.blocker_code = completion.error_code
                record.error = completion.detail
                if record.status == "failed" and record.blocker_code is None:
                    record.blocker_code, record.error = "missing_sentinel", "The driver's sentinel path is unsafe."
                if record.blocker_code == "entrypoint_failed":
                    with log_path.open("rb") as log:
                        log.seek(max(0, log_path.stat().st_size - 32768))
                        hints = [h for h in classify_failure(log.read().decode("utf-8", errors="replace"))
                                 if h.kind == "missing_package"]
                    if hints:
                        record.blocker_code, record.error = "missing_dependency", hints[0].detail
            try:
                baseline = _collect(workspace, baseline, staged_hashes, art_dir / ep.id, log_path, record)
            except (OSError, ValueError) as e:
                record.status, record.blocker_code, record.error = "failed", "inaccessible_output", str(e)
                raise RuntimeError(f"Could not record fresh artifacts for {ep.id}: {e}") from e
        except jobs.JobStopped as e:
            record.status = "timeout" if e.status == "timeout" else "cancelled"
            record.blocker_code, record.error = "entrypoint_failed", f"The job {e.status}."
        except sandbox.IsolationUnavailableError as e:
            record.status, record.blocker_code, record.error = "blocked", "isolation_unavailable", str(e)
        except (OSError, ValueError, sandbox.ProcessTreeTerminationError) as e:
            record.status, record.blocker_code, record.error = "failed", "entrypoint_failed", str(e)
            if isinstance(e, sandbox.ProcessTreeTerminationError):
                raise
        finally:
            record.duration_ms = int((time.monotonic() - started) * 1000)
    return initial


def start(pkg: Package, *, runs: int, allow_unconfined: bool = False, automated: bool = False, reuse: Job | None = None) -> Job:
    if runs not in (1, 2):
        raise ValueError("Original-code runs support one run or two independent repeats.")
    with pkg.locked():
        jobs.ensure_idle(pkg)
        if (spec := original_code.load_spec(pkg)) is None:
            raise conflict("original_code_blocked", "Configure the authors' code first (PUT …/original-code).")
        if not any(ep.enabled for ep in spec.entrypoints):
            raise conflict("original_code_blocked", "No original-code entrypoints are enabled.",
                           {"blockers": [b.model_dump(mode="json") for b in spec.blockers]})
        if not pkg.path("results_schema.json").is_file():
            raise conflict("script_missing", "Freeze the original-code targets first (POST …/targets:freeze).")
        targets = {target.id: target for target in frozen_targets(pkg)}
        original_code.require_ports(pkg, spec)
        ports = {e.path: e.port_sha256 for e in spec.entrypoints if e.enabled and e.ported_from}
        staged = original_code.staging_map(pkg, spec) | {p: p for p in ports}
        ordered = _entrypoints(spec, staged)
        patched = repairs.apply_approved(pkg)
        approved = {p.id: p for p in repairs.load(pkg).patches if p.status == "approved" and p.target_file in staged}
        expected = {resource.path: resource.hash for resource in original_code.used_inputs(pkg.load())} | ports
        quarantined = {path: h for path in spec.quarantine_preexisting if (h := evidence.digest(pkg, path)) is not None}
        cfg = settings()
        cap = sandbox.probe_sandbox()
        enforce = automated or cfg.run_enforce_sandbox
        if automated:
            # Never opt out of an available sandbox. A missing backend gets a staged workspace.
            allow_unconfined = not cap.available
        context = cap.backend if enforce and cap.available else "staged"
        if enforce and cap.platform != "windows" and not cap.available and not allow_unconfined:
            raise conflict("isolation_unavailable", cap.detail)
        if not all(_within(pkg.root, pkg.path(rel)) for rel in ("jobs", "outputs")):
            raise conflict("original_code_blocked", "The jobs and outputs directories must stay inside the package.")
        read_deny = [pkg.root, *private_folders()]
        use_git = gitrepo.available()
        jid = jobs.new_id(pkg)
        run_dir = pkg.path(f"jobs/{jid}")
        attempt = Attempt(libs=deps.isolated_libs(pkg))
        applied = [p.model_dump(mode="json", exclude={"edits"}, exclude_none=True) for p in approved.values()]
        execution = canonical_sha256(spec.model_dump(mode="json", exclude={"mappings", "blockers", "suggested_blockers"}))
        command = _COMMAND
        if reuse:
            from .verdict import checked_attempt

            snapshot = evidence.snapshot(pkg)
            if (not automated or reuse.status != "succeeded" or not isinstance(reuse.result, RunResult)
                    or reuse.result.runs != runs or reuse.request.get("execution_sha256") != execution
                    or reuse.result.snapshot is None or reuse.result.snapshot | {original_code.FILE: snapshot[original_code.FILE]} != snapshot
                    or reuse.result.results_sha256 != evidence.digest(pkg, RESULTS) or reuse.result.applied_patches != applied):
                raise conflict("mapping_stale", "The code, inputs or outputs changed before extraction. Run the scripts again.")
            try:
                prior, _, _ = checked_attempt(pkg, reuse)
            except (OSError, ValueError, KeyError, TypeError) as err:
                raise conflict("mapping_stale", "The earlier run's evidence could not be verified. Run the scripts again.") from err
            enabled = {e.id for e, _ in ordered}
            if any({e["id"] for e in r["entrypoints"]} != enabled for r in prior["runs"]):
                raise conflict("mapping_stale", "The recorded entrypoints changed before extraction.")
            context = reuse.request["code_context"]
            command = f"Re-extract from {reuse.id}"

        def basis() -> tuple[dict[str, str | None], dict[str, str]]:
            """What the checks above read: the run must use the configuration they approved."""
            return ({name: evidence.digest(pkg, name) for name in (original_code.FILE, "results_schema.json", repairs.FILE)},
                    {resource.path: resource.hash for resource in original_code.used_inputs(pkg.load())})

        checked = basis()

        def prepare() -> None:
            # The lock was released between the request and this thread: an edit that landed meanwhile would make the
            # snapshot describe a configuration this run doesn't use.
            if basis() != checked:
                raise RuntimeError("the configuration, targets, repairs or inputs changed after the run was requested; start it again")
            files.sync(pkg)
            attempt.snapshot = evidence.snapshot(pkg)
            if use_git:
                attempt.commit_before = gitrepo.commit(pkg, f"Before original-code run ({jid})") or gitrepo.head(pkg)

        def worker(ctx: jobs.JobContext) -> tuple[JobStatus, int | None]:
            nonlocal spec
            if reuse:
                _reuse_outputs(pkg, reuse, run_dir, attempt, prior, ctx)
            # Only once the run goes ahead (finish then syncs the manifest): a run cancelled while preparing keeps the last outputs.
            with pkg.locked():
                pkg.path(RESULTS).unlink(missing_ok=True)
                figs = pkg.path("outputs/figures")
                if figs.is_dir() and _within(pkg.root, figs):
                    for fig in figs.iterdir():
                        if _regular(fig):
                            fig.unlink(missing_ok=True)
            if not reuse:
                runtime = _runtime_info()
                base = jobs.job_env(base=childenv.for_script())
                pandoc = _prepare_environment(pkg, ctx, runtime, staged, patched, base, attempt)
                if not ctx.stop_status():
                    repeats = [Repeat(k) for k in range(1, runs + 1)]
                    attempt.repeats.extend(repeats)
                    if runs == 1:
                        stage = staging.empty(pkg)
                        try:
                            scratch = stage.root / "reprocrowd-run1-scratch"
                            scratch.mkdir()
                            attempt.staged_sha256 = dict(_run_repeat(
                                pkg, repeats[0], run_dir, ctx, scratch, spec, staged, expected, patched, approved, ordered,
                                runtime, pandoc, base, attempt, read_deny, enforce, allow_unconfined,
                            ))
                        finally:
                            staging.cleanup(stage)
                    else:
                        fatal_abort = threading.Event()
                        buf2 = tempfile.SpooledTemporaryFile(max_size=1_048_576)
                        ctx1 = ctx.sub(stdout=ctx.stdout, abort=fatal_abort)
                        ctx2 = ctx.sub(stdout=buf2, abort=fatal_abort)

                        def run_one(repeat: Repeat, repeat_ctx: jobs.JobContext, sibling_ctx: jobs.JobContext) -> dict[str, str] | None:
                            stage = staging.empty(pkg)
                            try:
                                scratch = stage.root / f"reprocrowd-run{repeat.number}-scratch"
                                scratch.mkdir()
                                return _run_repeat(
                                    pkg, repeat, run_dir, repeat_ctx, scratch, spec, staged, expected, patched, approved, ordered,
                                    runtime, pandoc, base, attempt, read_deny, enforce, allow_unconfined,
                                )
                            except jobs.JobAborted:
                                return None
                            except BaseException:
                                fatal_abort.set()
                                sibling_ctx.cancel_processes()
                                raise
                            finally:
                                staging.cleanup(stage)

                        try:
                            with ThreadPoolExecutor(max_workers=2) as pool:
                                fut1 = pool.submit(run_one, repeats[0], ctx1, ctx2)
                                fut2 = pool.submit(run_one, repeats[1], ctx2, ctx1)
                                err1 = err2 = None
                                staged1 = staged2 = None
                                try:
                                    staged1 = fut1.result()
                                except BaseException as e:
                                    err1 = e
                                try:
                                    staged2 = fut2.result()
                                except BaseException as e:
                                    err2 = e
                            buf2.seek(0)
                            while chunk := buf2.read(_CHUNK):
                                ctx.stdout.write(chunk)
                            if err1 is not None:
                                raise err1
                            if err2 is not None:
                                raise err2
                            if staged1 is not None:
                                attempt.staged_sha256 = dict(staged1)
                            elif staged2 is not None:
                                attempt.staged_sha256 = dict(staged2)
                        finally:
                            buf2.close()
            if automated and not ctx.stop_status():
                spec = _resolve_paths(pkg, spec, attempt, targets)
            passages = Passages(pkg)
            for repeat in attempt.repeats:
                try:
                    _extract(run_dir / "artifacts" / f"run{repeat.number}", repeat, spec, targets, passages, ctx, read_deny)
                finally:
                    atomic_write(run_dir / f"extraction_run{repeat.number}.json", dump_json(repeat.extraction()))
            required = {ep.id for ep, _ in ordered if ep.required}
            records = [r for repeat in attempt.repeats for r in repeat.entrypoints.values()]
            success = any(r.status == "succeeded" for r in records)
            failure = next((r for r in records if r.id in required and r.status in {"failed", "timeout"}), None)
            stop = ctx.stop_status()
            if failure and stop not in {"cancelled", "interrupted"}:
                return "failed", failure.exit_code or 1
            if stop:
                return stop, next((r.exit_code for r in reversed(records) if r.exit_code is not None), None)
            if success:
                return "succeeded", 0
            return "failed", next((r.exit_code for r in records if r.exit_code), 1)

        def finish(job: Job) -> RunResult:
            repeats = attempt.repeats
            latest = repeats[-1] if repeats else Repeat(0)
            det = original_code.claim_determinism([r.extractions for r in repeats], runs, run_dir / "artifacts")
            isolations = [r.isolation for r in repeats if r.isolation is not None]
            isolation = next((i for i in isolations if not i.confined), isolations[-1] if isolations else None)
            extraction_file, attempt_file = f"jobs/{jid}/extraction.json", f"jobs/{jid}/attempt.json"
            entries = original_code.comparison_entries([r.extractions for r in repeats], list(latest.entrypoints.values()))
            atomic_write(pkg.path(extraction_file), dump_json({"run": latest.number, "entries": entries}))
            output_errors, output_warnings = [], []
            try:
                if job.status not in {"cancelled", "interrupted", "timeout"}:
                    _publish(pkg, entries, repeats)
                if pkg.path(RESULTS).is_file():
                    output_errors, output_warnings, _ = check_output(pkg.read_json(RESULTS), list(targets.values()), root=pkg.root,
                                                                     table_layouts=original_code.table_layouts(spec), trusted_intervals=True)
                files.sync(pkg)
                after = gitrepo.commit(pkg, f"Original-code run ({jid}, {job.status}, exit {job.exit_code})") if use_git else None
            except Exception:
                job.status = "failed"
                raise
            finally:
                results_sha256 = evidence.digest(pkg, RESULTS)
                atomic_write(pkg.path(attempt_file), dump_json({
                    "resolved_paths": attempt.resolved_paths, "reextracted_from": reuse.id if reuse else None,
                    "job_id": jid, "status": job.status, "exit_code": job.exit_code, "snapshot": attempt.snapshot,
                    "isolation": isolation.model_dump(mode="json", exclude_none=True) if isolation else None,
                    "environment_snapshot": attempt.environment, "quarantined_preexisting": quarantined, "applied_patches": applied,
                    "staged_sha256": attempt.staged_sha256,
                    "runs": [{"run": r.number, "entrypoints": r.records(),
                              "extractions": r.extractions, "extraction_file": f"jobs/{jid}/extraction_run{r.number}.json",
                              "isolation": r.isolation.model_dump(mode="json", exclude_none=True) if r.isolation else None} for r in repeats],
                    "claim_determinism": det.model_dump(mode="json", exclude_none=True) if det else None,
                    "results_sha256": results_sha256,
                }))
            return RunResult(commit_before=attempt.commit_before, commit_after=after, snapshot=attempt.snapshot,
                             results_file=results_sha256 is not None, results_sha256=results_sha256, command=command,
                             log=job.stdout, log_sha256=evidence.digest(pkg, job.stdout), runs=runs, isolation=isolation,
                             attempt_file=attempt_file, extraction_file=extraction_file, claim_determinism=det,
                             entrypoints=list(latest.entrypoints.values()), quarantined_preexisting=quarantined,
                             applied_patches=applied, staged_sha256=attempt.staged_sha256, environment_snapshot=attempt.environment,
                             output_errors=output_errors, output_warnings=output_warnings)

        return jobs.start_custom(pkg, jid=jid, type="run", argv=[], stdin="", timeout_s=cfg.run_timeout_s, events_format="text",
                                 profile=None, request={"track": "original_code", "command": command, "runs": runs,
                                                        "ignore_pdf_dates": True,
                                                        "execution_sha256": execution, "reextracted_from": reuse.id if reuse else None,
                                                        "allow_unconfined": allow_unconfined, "code_context": context},
                                 prepare=prepare, worker=worker, finish=finish)
