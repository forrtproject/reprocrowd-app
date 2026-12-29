"""Running the master script (a job) and comparing its results with the targets.

The command is the template's own (template.toml), run in a staged copy of the package (inside the OS sandbox where
there is one), from which only outputs/ comes back; callers can't supply one. It is a
program and its arguments, started directly rather than through a shell, so Windows needs no bash; the program is
looked up where Python and R are usually installed (run_argv). outputs/results.json is removed first, so a failed run never leaves stale results behind
(the run's record keeps the hashes of what was there). After the run, new outputs are registered and results.json is checked.
"""
from __future__ import annotations

import contextvars
import errno
import functools
import glob
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PureWindowsPath
from typing import Any, Literal, Mapping

from . import attempts, blinding, childenv, correction, deps, files, jobs, evidence, lint, original_code, paper_export, recreation, sandbox, staging, versions
from .compare import check_output, compare
from .config import settings
from .errors import conflict
from .llm import resolve_argv
from . import history as local_history
from .package import Package, atomic_write, dump_json
from .schemas.comparison import CURRENT_POLICY, Comparison, CompareSettings, ComparisonBasis
from .schemas.common import now
from .schemas.exports import AnalysisPlan
from .schemas.curation import Target
from .schemas.exports import ResultsSchema
from .schemas.jobs import DeterminismCheck, DeterminismDiff, FailureHint, Job, RunIsolation, RunResult
from .scripts import current_template

RESULTS = "outputs/results.json"
_CLOSE_ENOUGH = 5e-5  # four significant figures (consistent with ReproAI / Certify T1)
_DEAD_PROXY = "http://127.0.0.1:9"
_SANDBOX_PROFILE = '(version 1)(allow default)(deny network*)(allow network* (local ip "localhost:*"))'
_RUNTIME_CACHE_NAMES = frozenset({".RData", ".Rhistory", ".DS_Store", "Thumbs.db"})
_RUNTIME_CACHE_DIRS = frozenset({"__pycache__", ".Rproj.user", ".ipynb_checkpoints"})
_SKIP_WALK_DIRS = frozenset({".git", ".reprocrowd", "jobs", "llm-calls", "archive"})
_TIME_OF_DAY = re.compile(r"\b\d{1,2}:\d{2}:\d{2}\b|\b\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}")
_PDF_STAMPS = re.compile(rb"/(?:CreationDate|ModDate)\s*\([^)]*\)|/ID\s*\[[^\]]*\]")
_PDF_STREAM = re.compile(rb"<<(.*?)>>\s*stream\r?\n(.*?)endstream", re.DOTALL)
_PDF_LAYOUT = re.compile(rb"/Length\s+\d+(?:\s+\d+\s+R)?|\bxref\b.*?(?=\btrailer\b)|startxref\s+\d+", re.DOTALL)
_PDF_LENGTH_REF = re.compile(rb"/Length\s+(\d+)\s+\d+\s+R")
_PDF_NUMBER_OBJ = re.compile(rb"\b(\d+)\s+\d+\s+obj\s*\d+\s*endobj")

_PY_MISSING_PKG = re.compile(r"""(?:ModuleNotFoundError|ImportError):\s+No module named ['"]([^'"]+)['"]""")
_R_MISSING_PKG = re.compile(r"""there is no package called [\u2018\u2019'"`]([^\u2018\u2019'"`]+)[\u2018\u2019'"`]""")
_R_MISSING_FN = re.compile(r"""could not find function [\u2018\u2019'"`]([^\u2018\u2019'"`]+)[\u2018\u2019'"`]""")
_PY_NAME_ERR = re.compile(r"""NameError:\s+name ['"]([^'"]+)['"] is not defined""")
_R_OBJ_ERR = re.compile(r"""object [\u2018\u2019'"`]([^\u2018\u2019'"`]+)[\u2018\u2019'"`] not found""")
_HINT_PATTERNS: tuple[tuple[re.Pattern[str], Literal["path", "network", "encoding", "permission", "syntax", "memory"], str, str], ...] = (
    (re.compile(r"FileNotFoundError|No such file or directory|cannot open (?:the )?(?:file|connection)|does not exist|cannot change working directory", re.I),
     "path", "A file or directory path could not be opened.",
     "Check that paths are relative to the package root (e.g. `inputs/...`) and create output folders before writing."),
    (re.compile(r"Could not resolve host|Temporary failure in name resolution|Network is unreachable|Connection refused|ProxyError|cannot open URL|Failed to connect|nodename nor servname provided", re.I),
     "network", "The script attempted to access the network, which is blocked during runs.",
     "Download any required file into `inputs/` beforehand and read it from a package-relative path."),
    (re.compile(r"UnicodeDecodeError|invalid multibyte string|multibyte string|invalid input found on input connection", re.I),
     "encoding", "A text or CSV file could not be decoded as UTF-8.",
     "Pass an explicit encoding when reading the file (e.g. `encoding='latin-1'` in Python or `fileEncoding='latin1'` in R)."),
    (re.compile(r"PermissionError|Permission denied", re.I),
     "permission", "The script lacked permission to read or write a path.",
     "Keep all reads and writes inside the package folder (e.g. `inputs/` and `outputs/`)."),
    (re.compile(r"\bSyntaxError:|\bIndentationError:|Error:\s+unexpected\b"),
     "syntax", "The script failed with a syntax error.",
     "Inspect the line cited in the run log and fix the syntax error."),
    (re.compile(r"\bMemoryError\b|cannot allocate vector of size", re.I),
     "memory", "The script ran out of memory.",
     "Reduce memory usage (e.g. drop unused columns or process data in chunks)."),
)


@functools.lru_cache(maxsize=1)
def network_means() -> Literal["namespace", "sandbox", "proxy"]:
    """Best-effort network denial available on this machine: Linux namespace, macOS sandbox, or dead-proxy env vars."""
    sys_name = platform.system()
    if sys_name == "Linux" and shutil.which("unshare"):
        try:
            if subprocess.run(["unshare", "-rn", "true"], capture_output=True, timeout=10).returncode == 0:
                return "namespace"
        except (OSError, subprocess.SubprocessError):
            pass
    if sys_name == "Darwin" and shutil.which("sandbox-exec"):
        try:
            if subprocess.run(["sandbox-exec", "-p", _SANDBOX_PROFILE, "/usr/bin/true"], capture_output=True, timeout=10).returncode == 0:
                return "sandbox"
        except (OSError, subprocess.SubprocessError):
            pass
    return "proxy"


def _wrap_network(argv: list[str], means: Literal["namespace", "sandbox", "proxy"]) -> list[str]:
    if means == "namespace":
        return ["unshare", "-rn", *argv]
    if means == "sandbox":
        return ["sandbox-exec", "-p", _SANDBOX_PROFILE, *argv]
    return list(argv)


@functools.lru_cache(maxsize=1)
def _clean_locale() -> str:
    if os.name == "nt":
        return "C.UTF-8"
    try:
        r = subprocess.run(["locale", "-a"], capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            available = {line.strip() for line in r.stdout.splitlines() if line.strip()}
            for candidate in ("C.UTF-8", "C.utf8", "en_US.UTF-8", "UTF-8", "C"):
                if candidate in available:
                    return candidate
    except (OSError, subprocess.SubprocessError):
        pass
    return "C.UTF-8"


def _preserve_user_libs(argv: list[str], base_env: dict[str, str]) -> dict[str, str]:
    """Read the user's installed R/Python library locations under their real HOME before HOME is replaced."""
    preserved: dict[str, str] = {}
    if not argv:
        return preserved
    exe_name = Path(argv[0].replace("\\", "/")).name.lower()
    py = python_program(argv)
    if "rscript" in exe_name:
        try:
            r = sandbox.run([argv[0], "--vanilla", "-e", "cat(.libPaths(), sep='\\n')"],
                            capture_output=True, text=True, timeout=15, env=base_env)
            if r.returncode == 0 and r.stdout.strip():
                preserved["R_LIBS"] = os.pathsep.join(line.strip() for line in r.stdout.splitlines() if line.strip())
        except (OSError, subprocess.SubprocessError):
            pass
    elif py is not None:
        if "PYTHONUSERBASE" not in base_env:
            try:
                r = sandbox.run([*py[0], "-c", "import site; print(site.getuserbase())"],
                                capture_output=True, text=True, timeout=15, env=base_env)
                if r.returncode == 0 and r.stdout.strip():
                    preserved["PYTHONUSERBASE"] = r.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
    return preserved


def _prepare_clean_env(argv: list[str], scratch: Path, *,
                       preserved: dict[str, str] | None = None,
                       means: Literal["namespace", "sandbox", "proxy"] | None = None) -> tuple[dict[str, str], RunIsolation]:
    """Build deterministic clean-room env vars while keeping already-installed user R/Python libraries readable."""
    base = jobs.job_env(base=childenv.for_script())
    if preserved is None:
        preserved = _preserve_user_libs(argv, base)
    home = scratch / "home"
    tmp = scratch / "tmp"
    cache = scratch / "cache"
    config = scratch / "config"
    mpl = scratch / "mpl"
    r_lib = scratch / "R-library"
    for d in (home, tmp, cache, config, mpl, r_lib):
        d.mkdir(parents=True, exist_ok=True)
    (mpl / "matplotlibrc").write_text("backend: Agg\nsvg.hashsalt: reprocrowd\n", encoding="utf-8")

    loc = _clean_locale()
    if means is None:
        means = network_means()
    env: dict[str, str] = {
        "TZ": "UTC",
        "LC_ALL": loc,
        "LANG": loc,
        "PYTHONUTF8": "1",
        "PYTHONHASHSEED": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "MPLBACKEND": "Agg",
        "MPLCONFIGDIR": str(mpl),
        "SOURCE_DATE_EPOCH": "1717200000",
        "TMPDIR": str(tmp),
        "TMP": str(tmp),
        "TEMP": str(tmp),
        "R_PROFILE": str(scratch / ".Rprofile-site-none"),
        "R_ENVIRON": str(scratch / ".Renviron-site-none"),
        "R_PROFILE_USER": str(scratch / ".Rprofile-none"),
        "R_ENVIRON_USER": str(scratch / ".Renviron-none"),
        "R_LIBS_USER": str(r_lib),
    }
    if os.name != "nt":
        env["HOME"] = str(home)
        env["XDG_CACHE_HOME"] = str(cache)
        env["XDG_CONFIG_HOME"] = str(config)
    else:
        env["HOME"] = env["USERPROFILE"] = str(home)
    if "PYTHONUSERBASE" in preserved:
        env["PYTHONUSERBASE"] = preserved["PYTHONUSERBASE"]
    existing_r_libs = preserved.get("R_LIBS") or base.get("R_LIBS", "")
    env["R_LIBS"] = os.pathsep.join(p for p in (str(r_lib), existing_r_libs) if p)
    for var in ("http_proxy", "https_proxy", "ftp_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "ALL_PROXY"):
        env[var] = _DEAD_PROXY
    env["no_proxy"] = env["NO_PROXY"] = "localhost,127.0.0.1,::1"
    return env, RunIsolation(network_denied_by=means, clean_home=True, tz="UTC", locale=loc)


def _runtime_caches(root: Path) -> list[str]:
    """Find runtime cache files/folders inside the package tree (excluding .git, jobs, llm-calls, archive)."""
    found: list[str] = []
    for current, dirs, names in os.walk(root):
        rel_cur = Path(current).relative_to(root)
        if rel_cur.parts and rel_cur.parts[0] in _SKIP_WALK_DIRS:
            dirs[:] = []
            continue
        for d in list(dirs):
            if d in _SKIP_WALK_DIRS:
                dirs.remove(d)
            elif d in _RUNTIME_CACHE_DIRS:
                found.append((rel_cur / d).as_posix() + "/")
                dirs.remove(d)
        for name in sorted(names):
            if name in _RUNTIME_CACHE_NAMES or name.endswith(".pyc"):
                found.append((rel_cur / name).as_posix())
    return sorted(found)


def _result_caches(pkg: Package) -> list[Path]:
    """Where R's targets and Snakemake keep the results and state of steps already run. A run never starts from them, or it
    would report (and the repeat would confirm) results its own code didn't compute."""
    return [pkg.root / "_targets", pkg.root / ".snakemake"]


def classify_failure(log_text: str, network_denied_by: str | None = None, declared: Mapping[str, set[str]] | None = None) -> list[FailureHint]:
    """Extract deduplicated, actionable hints from a failed run's log. ``declared``: a recreation's packages its install.R and
    requirements.txt list (lint.declared_libraries); None for the authors' code, which has no such files of ours."""
    hints: list[FailureHint] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: Any, detail: str, suggestion: str) -> None:
        key = (kind, detail)
        if key not in seen:
            seen.add(key)
            hints.append(FailureHint(kind=kind, detail=detail, suggestion=suggestion))

    def install(lang: str, name: str, file: str) -> str:
        if declared is None:  # the authors' code
            return "Install the missing packages (Install missing packages… in the Original code step, or rc install-deps), then run again."
        listed = name in declared.get(lang, set()) or (lang == "python" and deps.python_name(lint._PY_IMPORT_TO_DIST.get(name, name)) in declared.get(lang, set()))
        return (f"`{file}` lists it, but nothing has installed it yet. " if listed else f"Add it to `{file}`. ") + \
            "Full AI installs what the scripts need before it runs them; by hand: Install missing packages… in the Run step, or rc install-deps."

    for m in _PY_MISSING_PKG.finditer(log_text):
        mod = m.group(1).split(".")[0]
        add("missing_package", f"Python module `{mod}` is not installed.", install("python", mod, "requirements.txt"))
    for m in _R_MISSING_PKG.finditer(log_text):
        pkg_name = m.group(1)
        add("missing_package", f"R package `{pkg_name}` is not installed.", install("r", pkg_name, "install.R"))
    for m in _R_MISSING_FN.finditer(log_text):
        fn = m.group(1)
        add("missing_package", f"R function `{fn}` was not found.",
            "Load the package that defines it (`library(...)`) and make sure it is installed" + ("." if declared is None else " and listed in `install.R`."))
    for m in _PY_NAME_ERR.finditer(log_text):
        add("session_state", f"Python name `{m.group(1)}` is not defined.",
            "Define or import the variable before using it in the script.")
    for m in _R_OBJ_ERR.finditer(log_text):
        add("session_state", f"R object `{m.group(1)}` was not found.",
            "Define or load the object inside the script instead of relying on interactive session state.")

    for pat, kind, detail, suggestion in _HINT_PATTERNS:
        if pat.search(log_text):
            if kind == "network" and network_denied_by:
                detail = f"The script attempted to access the network, which is blocked during runs ({network_denied_by})."
            add(kind, detail, suggestion)
    return hints


def frozen_targets(pkg: Package) -> list[Target]:
    """The targets the code was written against (results_schema.json from the script step)."""
    if not pkg.path("results_schema.json").exists():
        track_a = pkg.load().reprocrowd.track == "original_code"
        raise conflict("script_missing", "freeze the targets first (POST …/targets:freeze)" if track_a else "create the master script first (PUT …/script)")
    return ResultsSchema.model_validate(pkg.read_json("results_schema.json")).results


def _normalize_pdf(data: bytes) -> bytes:
    """Strip benign creation/modification timestamps and object offsets from PDFs before hashing."""
    parts: list[bytes] = []
    for m in _PDF_STREAM.finditer(data):
        head, body = m.group(1), m.group(2)
        if re.search(rb"/Type\s*/XRef\b", head):
            continue
        try:
            body = zlib.decompressobj().decompress(body)
        except zlib.error:
            pass
        parts.append(_PDF_LAYOUT.sub(b"", head) + b"\n" + body)
    length_objects = set(_PDF_LENGTH_REF.findall(data))
    skeleton = _PDF_NUMBER_OBJ.sub(lambda m: b"" if m.group(1) in length_objects else m.group(0),
                                   _PDF_STREAM.sub(b"", data))
    parts.append(_PDF_LAYOUT.sub(b"", skeleton))
    return _PDF_STAMPS.sub(b"", b"\n".join(parts))


def _output_fingerprint(path: Path) -> str:
    data = path.read_bytes()
    if path.suffix.lower() == ".pdf":
        data = _normalize_pdf(data)
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _snapshot_outputs(root: Path) -> dict[str, str]:
    """Map package-relative paths under ``outputs/`` (excluding results.json) to normalized hashes."""
    out_dir = root / "outputs"
    if out_dir.is_symlink() or out_dir.is_junction() or not out_dir.is_dir():
        return {}
    snap: dict[str, str] = {}
    for current, dirs, names in os.walk(out_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not Path(current, d).is_junction())
        for name in sorted(names):
            p = Path(current) / name
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            if rel == RESULTS:
                continue
            try:
                snap[rel] = _output_fingerprint(p)
            except OSError:
                continue
    return snap


def _is_num(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _looks_like_clock_num(a: float, b: float, elapsed: float) -> bool:
    for unit in (1.0, 1000.0):
        if 1.0e9 * unit <= abs(a) <= 4.0e9 * unit and 1.0e9 * unit <= abs(b) <= 4.0e9 * unit:
            if abs(a - b) <= (elapsed * 1.5 + 5.0) * unit:
                return True
    return False


def _rel_diff(a: float, b: float) -> float:
    scale = max(abs(a), abs(b))
    if scale == 0:
        return 0.0
    if scale < 1e-300:
        return abs(a - b) / 1e-300
    return abs(a / scale - b / scale)


def _strict(x: Any) -> Any:
    """Parsed JSON in a form whose equality keeps booleans apart from numbers (but 1 equal to 1.0), and list order and duplicates."""
    if isinstance(x, bool):
        return ("bool", x)
    if isinstance(x, (int, float)):
        return float(x)  # 1 and 1.0 are the same number, as in the per-target comparison
    if isinstance(x, dict):
        return ("dict", tuple(sorted((k, _strict(v)) for k, v in x.items())))
    if isinstance(x, list):
        return ("list", tuple(_strict(v) for v in x))
    return x


def _strict_results(j: Any) -> Any:
    """_strict, with the results in any order (as the per-target comparison treats them); duplicates still count."""
    if isinstance(j, dict) and isinstance(j.get("results"), list):
        return _strict({**j, "results": None}), sorted(repr(_strict(r)) for r in j["results"])
    return _strict(j)


def _sha(raw: bytes | None) -> str | None:
    return "sha256:" + hashlib.sha256(raw).hexdigest() if raw is not None else None


def _invalid_runs(invalid: list[int], run1_errors: list[str], run1_bytes: bytes | None, run2_bytes: bytes | None) -> DeterminismCheck:
    """Runs that wrote no valid outputs/results.json are not compared: identical or different would mislead."""
    missing = {1: run1_bytes is None, 2: run2_bytes is None}
    parts = [f"{' and '.join(f'run {n}' for n in runs)} {verb} {RESULTS}" for verb, runs in
             (("did not write", [n for n in invalid if missing[n]]), ("wrote an invalid", [n for n in invalid if not missing[n]])) if runs]
    summary = "; ".join(parts) + ", so the runs were not compared."
    return DeterminismCheck(runs=2, status="failed", run1_results_sha256=_sha(run1_bytes), run2_results_sha256=_sha(run2_bytes),
                            invalid_runs=invalid, run1_output_errors=run1_errors, summary=summary[0].upper() + summary[1:])


def _compare_runs(run1_bytes: bytes | None, run1_outputs: dict[str, str],
                  run2_bytes: bytes | None, run2_outputs: dict[str, str],
                  elapsed_s: float, run2_succeeded: bool) -> DeterminismCheck:
    h1, h2 = _sha(run1_bytes), _sha(run2_bytes)
    if not run2_succeeded:
        return DeterminismCheck(runs=2, status="failed", run1_results_sha256=h1, run2_results_sha256=h2,
                                summary="Run 2 failed before determinism could be verified.")
    if run1_bytes is None or run2_bytes is None:
        return DeterminismCheck(runs=2, status="failed", run1_results_sha256=h1, run2_results_sha256=h2,
                                summary="outputs/results.json was missing in one of the runs.")

    diffs: list[DeterminismDiff] = []
    if run1_bytes != run2_bytes:
        try:
            j1 = json.loads(run1_bytes.decode("utf-8"))
            j2 = json.loads(run2_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            diffs.append(DeterminismDiff(path=RESULTS, kind="parse_error", detail=f"could not parse results.json: {e}"))
        else:
            r1 = {r["id"]: r for r in j1.get("results", []) if isinstance(r, dict) and isinstance(r.get("id"), str)} if isinstance(j1, dict) else {}
            r2 = {r["id"]: r for r in j2.get("results", []) if isinstance(r, dict) and isinstance(r.get("id"), str)} if isinstance(j2, dict) else {}
            for tid in sorted(set(r1) | set(r2)):
                if tid not in r1 or tid not in r2:
                    which = "run 2" if tid not in r2 else "run 1"
                    diffs.append(DeterminismDiff(target=tid, path=RESULTS, kind="missing_in_run", detail=f"target {tid} missing in {which}"))
                    continue
                a, b = r1[tid], r2[tid]
                if a == b:
                    continue
                # Numeric or string scalar value
                if "value" in a or "value" in b:
                    va, vb = a.get("value"), b.get("value")
                    if va != vb:
                        if _is_num(va) and _is_num(vb):
                            rel = _rel_diff(float(va), float(vb))
                            clock = _looks_like_clock_num(float(va), float(vb), elapsed_s)
                            diffs.append(DeterminismDiff(
                                target=tid, path=RESULTS, kind="value_changed",
                                detail=f"{va} vs {vb} (rel diff {rel:.2e})",
                                max_rel_diff=rel, looks_like_clock=clock,
                            ))
                        else:
                            clock = bool(_TIME_OF_DAY.search(str(va)) or _TIME_OF_DAY.search(str(vb)))
                            diffs.append(DeterminismDiff(
                                target=tid, path=RESULTS, kind="value_changed",
                                detail=f"{va!r} vs {vb!r}", looks_like_clock=clock,
                            ))
                # Table comparison
                if "table" in a or "table" in b:
                    ta, tb = a.get("table"), b.get("table")
                    if ta != tb:
                        if isinstance(ta, list) and isinstance(tb, list) and len(ta) == len(tb) and all(
                            isinstance(ra, list) and isinstance(rb, list) and len(ra) == len(rb) for ra, rb in zip(ta, tb)
                        ):
                            worst = 0.0
                            only_numeric = True
                            clock = False
                            changed_cells = 0
                            for ra, rb in zip(ta, tb):
                                for ca, cb in zip(ra, rb):
                                    if ca == cb:
                                        continue
                                    changed_cells += 1
                                    if _is_num(ca) and _is_num(cb):
                                        worst = max(worst, _rel_diff(float(ca), float(cb)))
                                        clock = clock or _looks_like_clock_num(float(ca), float(cb), elapsed_s)
                                    else:
                                        only_numeric = False
                                        clock = clock or bool(_TIME_OF_DAY.search(str(ca)) or _TIME_OF_DAY.search(str(cb)))
                            diffs.append(DeterminismDiff(
                                target=tid, path=RESULTS, kind="table_changed",
                                detail=f"{changed_cells} {'cell' if changed_cells == 1 else 'cells'} changed" + (f" (max rel diff {worst:.2e})" if only_numeric else ""),
                                max_rel_diff=worst if only_numeric else None, looks_like_clock=clock,
                            ))
                        else:
                            diffs.append(DeterminismDiff(target=tid, path=RESULTS, kind="table_changed", detail="table shape or type changed between runs"))
                # Figure / file path reference
                if a.get("file") != b.get("file"):
                    diffs.append(DeterminismDiff(target=tid, path=RESULTS, kind="file_changed",
                                                 detail=f"file reference changed: {a.get('file')!r} vs {b.get('file')!r}"))
                # Any other metadata fields (e.g. step, note, custom keys)
                meta_a = {k: v for k, v in a.items() if k not in ("value", "table", "file")}
                meta_b = {k: v for k, v in b.items() if k not in ("value", "table", "file")}
                if meta_a != meta_b:
                    changed_keys = sorted(k for k in set(meta_a) | set(meta_b) if meta_a.get(k) != meta_b.get(k))
                    clock = any(_TIME_OF_DAY.search(str(meta_a.get(k))) or _TIME_OF_DAY.search(str(meta_b.get(k))) for k in changed_keys)
                    diffs.append(DeterminismDiff(
                        target=tid, path=RESULTS, kind="value_changed",
                        detail=f"metadata {'field' if len(changed_keys) == 1 else 'fields'} changed ({', '.join(changed_keys)})",
                        looks_like_clock=clock,
                    ))
            # Top-level JSON fields outside "results"
            if isinstance(j1, dict) and isinstance(j2, dict):
                top1 = {k: v for k, v in j1.items() if k != "results"}
                top2 = {k: v for k, v in j2.items() if k != "results"}
                if top1 != top2:
                    changed_top = sorted(k for k in set(top1) | set(top2) if top1.get(k) != top2.get(k))
                    clock = any(_TIME_OF_DAY.search(str(top1.get(k))) or _TIME_OF_DAY.search(str(top2.get(k))) for k in changed_top)
                    diffs.append(DeterminismDiff(
                        path=RESULTS, kind="value_changed",
                        detail=f"top-level {'field' if len(changed_top) == 1 else 'fields'} changed ({', '.join(changed_top)})",
                        looks_like_clock=clock,
                    ))
            elif j1 != j2 and not diffs:
                diffs.append(DeterminismDiff(path=RESULTS, kind="value_changed", detail="results.json content differed between runs"))

    # Compare all other files produced under outputs/ (e.g. figures)
    for rel in sorted(set(run1_outputs) | set(run2_outputs)):
        if rel not in run1_outputs or rel not in run2_outputs:
            which = "run 2" if rel not in run2_outputs else "run 1"
            diffs.append(DeterminismDiff(path=rel, kind="missing_in_run", detail=f"{rel} not written in {which}"))
        elif run1_outputs[rel] != run2_outputs[rel]:
            diffs.append(DeterminismDiff(path=rel, kind="file_changed", detail=f"{rel} bytes differed between runs"))

    if not diffs and run1_bytes != run2_bytes and _strict_results(j1) != _strict_results(j2):
        # The per-target comparison collapses duplicate ids and equates true with 1; differing content is never identical.
        diffs.append(DeterminismDiff(path=RESULTS, kind="value_changed", detail="results.json content differed between runs"))
    if not diffs:
        return DeterminismCheck(runs=2, status="identical", run1_results_sha256=h1, run2_results_sha256=h2,
                                differences=[], summary="Two runs produced identical results and output files.")
    if all(d.kind in ("value_changed", "table_changed") and d.max_rel_diff is not None and d.max_rel_diff < _CLOSE_ENOUGH and not d.looks_like_clock
           for d in diffs):
        return DeterminismCheck(runs=2, status="numerically_close", run1_results_sha256=h1, run2_results_sha256=h2,
                                differences=diffs,
                                summary=f"Two runs differed only beyond 4 significant figures ({len(diffs)} {'item' if len(diffs) == 1 else 'items'}).")
    return DeterminismCheck(runs=2, status="different", run1_results_sha256=h1, run2_results_sha256=h2,
                            differences=diffs,
                            summary=f"Two runs produced different outputs ({len(diffs)} {'difference' if len(diffs) == 1 else 'differences'}). Check for unseeded randomness or timestamps.")


#: correction.problems codes for a result the script wrote with an error instead of its value (exception names in a note count
#: too). A target left out of the output, or a table in another layout, is coverage (output_warnings, the comparison's
#: missing rows), and format problems (unknown ids, bounds …) are output_errors already.
NO_VALUE = {"missing", "empty_table", "blank_cells", "figure", "step"}


def no_value(problems: list[dict[str, list[str]]]) -> list[str]:
    """Target ids that some repeat left without a proper value. A note starting DATA_UNAVAILABLE (confirmed absence) is a
    proper outcome and is not listed by correction.problems."""
    return sorted({t for issues in problems for code, ids in issues.items() if code in NO_VALUE or code in correction.EXCEPTIONS for t in ids})


def start(pkg: Package, runs: int = 1, allow_unconfined: bool = False, *, revision_jobs: list[str] | None = None) -> Job:
    if pkg.load().reprocrowd.track == "original_code":
        return start_original_code(pkg, runs=runs, allow_unconfined=allow_unconfined)
    with pkg.locked():
        return _start_recreation(pkg, runs, revision_jobs)


def _remove_outputs(pkg: Package, outputs: dict[str, str]) -> None:
    root = pkg.path("outputs")
    if root.is_symlink() or root.is_junction():
        return
    pkg.path(RESULTS).unlink(missing_ok=True)
    for rel in outputs:
        pkg.path(rel).unlink(missing_ok=True)
    # A previous output directory may be a file in the next run. Leave links and non-empty folders alone.
    folders = []
    for parent, dirs, _ in root.walk(follow_symlinks=False):
        dirs[:] = [d for d in dirs if d != ".git" and not (parent / d).is_junction()]
        if parent != root:
            folders.append(parent)
    for folder in reversed(folders):
        try:
            folder.rmdir()
        except OSError as e:
            if e.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                raise


def _clear_live_outputs(pkg: Package, jid: str, stages: tuple[staging.Stage, ...] = ()) -> tuple[dict[str, str], set[str]]:
    """Clear prior outputs/, rebase staged output bases, sync manifest, and capture the pre-run snapshot and runtime caches.
    Called only after staging and job admission succeed so a rejected rerun leaves prior outputs intact."""
    with pkg.locked():
        # Every run starts from a clean outputs/ directory. Its staged copy holds none of the old outputs and nothing it doesn't
        # write comes back, so a figure an earlier run made would otherwise stay as if this run had made it.
        _remove_outputs(pkg, _snapshot_outputs(pkg.root))
        for st in stages:
            staging.rebase(st, pkg, "outputs")
        # Runtime caches are reported only when they reach the package (under outputs/); the rest go with the staged copy.
        pre_caches = set(_runtime_caches(pkg.root))
        with local_history.actor_context(job_id=jid):
            files.sync(pkg)
        before_snapshot = evidence.snapshot(pkg)
    return before_snapshot, pre_caches


def _start_recreation(pkg: Package, runs: int, revision_jobs: list[str] | None) -> Job:
    tpl = current_template(pkg)
    if tpl is None:
        raise conflict("script_missing", "create the master script first (PUT …/script)")
    jobs.ensure_idle(pkg)
    targets = frozen_targets(pkg)
    paper_export.require_frozen_workflow_text(pkg)
    layouts = {}
    if any(t.type == "table" for t in targets):
        blinded = blinding.BlindView(pkg).blind_targets()["results"]
        layouts = {t["id"]: t["table_layout"] for t in blinded if "table_layout" in t}
    # An analysis never reads the expected values: the targets, the article, the comparison and the report are hidden too.
    boundary = blinding.masked(recreation.access(pkg), pkg)
    argv = run_argv(tpl.command)  # before anything is cleaned up: a missing program changes nothing
    jid = jobs.new_id(pkg)

    request = {"template": tpl.id, "command": tpl.command, "runs": runs, "code_context": boundary.backend}
    if revision_jobs:
        # Keep the pass history with this run even after the local automation state is discarded.
        request["revision_jobs"] = revision_jobs.copy()
    if runs >= 2:
        return _start_parallel_runs(
            pkg, tpl=tpl, argv=argv, jid=jid, runs=runs, boundary=boundary, targets=targets,
            layouts=layouts, request=request,
        )

    # The analysis runs in a staged copy outside the project, inside the OS sandbox where there is one; only outputs/ comes back.
    # What else it writes (Rplots.pdf, caches, scratch files, changes to its own scripts) is discarded with the copy.
    stage = staging.prepare(pkg, [*boundary.hidden, *_result_caches(pkg)], boundary.allowed, skip=["outputs"])
    scratch: Path | None = None
    try:
        scratch = Path(tempfile.mkdtemp(prefix="reprocrowd-run-"))
        clean_env, isolation = _prepare_clean_env(argv, scratch)
        libs = deps.isolated_libs(pkg)  # what an install job put in the package's own libraries: readable, never writable
        clean_env = deps.run_env(clean_env, libs)
        py = python_program(argv)
        if py is not None:
            clean_env["PATH"] = interpreter_first(jobs.job_env(base=childenv.for_script()).get("PATH"), py[0][0])
        if boundary.backend in ("macos_sandbox_exec", "linux_bwrap"):
            libraries = tuple(Path(p) for key in ("R_LIBS", "PYTHONUSERBASE")
                              for p in clean_env.get(key, "").split(os.pathsep) if p)
            if py is not None:  # the interpreter's own standard library and packages, and the program's script
                libraries += (*python_runtime(py[0][:1])[1], *py[1])
            # Mount only libs, keeping history private. With just libs/r read-only, the run could rename its writable
            # parent away and leave a libs/r of its own for later runs. A mount point itself can't be renamed.
            exec_argv = _staged_boundary(boundary, pkg).wrap(
                argv, scratch=scratch, libraries=libraries, readonly=(pkg.root / deps.FOLDER / "libs",) if libs else (),
                logs=tuple(pkg.path(f"jobs/{jid}/{name}.log") for name in ("stdout", "stderr")), root=stage.root)
            isolation.network_denied_by = "namespace" if boundary.backend == "linux_bwrap" else "sandbox"
        else:
            exec_argv = _wrap_network(argv, isolation.network_denied_by)

        run_state: dict[str, Any] = {"before_snapshot": {}, "pre_caches": set()}

        def on_started() -> None:
            run_state["before_snapshot"], run_state["pre_caches"] = _clear_live_outputs(pkg, jid, (stage,) if stage else ())

        run1_state: dict[str, Any] = {"captured": False, "results_bytes": None, "outputs": {}, "t_end": 0.0}
        refused: list[str] = []
        problems: list[dict[str, list[str]]] = []  # per repeat: what stood in for a value, as codes and target ids only
        stopped = {"after_run1": False}

        def check_repeat() -> None:
            if not refused:
                problems.append(correction.problems(pkg, {t.id: t.type for t in targets}, layouts))

        def bring_outputs() -> None:
            """Staged: copy this run's outputs/ into the project (checked first; nothing on a violation). Anything else the
            script wrote in its staged folder (Rplots.pdf, caches, scratch files) is discarded with the folder."""
            if stage is None or refused:
                return
            try:
                staging.copy_back(stage, pkg, lambda rel: True, only="outputs")
            except staging.StagingRefused as e:
                refused.extend(e.problems)

        def between_runs() -> bool:
            bring_outputs()
            if refused:  # nothing came back from run 1: run 2 would prove nothing
                return False
            res_path = pkg.path(RESULTS)
            run1_state["results_bytes"] = res_path.read_bytes() if res_path.is_file() else None
            check_repeat()
            if no_value(problems):  # an error instead of a value: run 2 would only repeat it
                stopped["after_run1"] = True
                return False
            # Validate run 1 now, while its figures and other outputs still exist: run 2 replaces them.
            try:
                run1_state["errors"] = check_results(pkg, targets)[0] if res_path.is_file() else [NO_RESULTS]
            except Exception as e:  # noqa: BLE001 - a failed check must not strand the job; it marks run 1 invalid
                run1_state["errors"] = [f"could not be checked: {e}"]
            run1_state["outputs"] = _snapshot_outputs(pkg.root)
            run1_state["t_end"] = time.monotonic()
            run1_state["captured"] = True
            # Clean every run-1 output so run 2 must regenerate all artifacts from scratch.
            _remove_outputs(pkg, run1_state["outputs"])
            if stage is not None:  # run 2 starts from a staged copy without run 1's outputs, as the project does
                if (stage.root / "outputs").exists():
                    staging.remove(stage.root / "outputs")
                staging.rebase(stage, pkg, "outputs")
            return True

        def finish(job: Job) -> RunResult:
            if job.status not in ("cancelled", "interrupted"):
                bring_outputs()
            if refused:
                job.status, job.error = "failed", f"the run's outputs were not copied into the project: {staging.StagingRefused(refused)}"
            files.sync(pkg)
            errors: list[str] = []
            warnings: list[str] = []
            exists = pkg.path(RESULTS).exists()
            if exists:
                errors, warnings = check_results(pkg, targets)
            if job.status in ("succeeded", "failed", "timeout") and not stopped["after_run1"]:  # run 1 was checked already
                check_repeat()
            exited = job.status  # the processes' own outcome, for the determinism check
            if (job.status == "succeeded" or stopped["after_run1"]) and (missing := no_value(problems)):
                job.status = "failed"
                job.error = (f"{len(missing)} {'result has' if len(missing) == 1 else 'results have'} an error instead of a value "
                             f"(not marked DATA_UNAVAILABLE): {', '.join(missing)}")
            new_caches = sorted(set(_runtime_caches(pkg.root)) - run_state["pre_caches"])
            final_isolation = isolation.model_copy(update={"runtime_caches": new_caches})
            if new_caches:
                warnings.append(f"run left runtime cache {'file' if len(new_caches) == 1 else 'files'} behind: {', '.join(new_caches)}")
            hints: list[FailureHint] = []
            if job.status in ("failed", "timeout"):
                log_path = pkg.path(job.stdout)
                if log_path.is_file():
                    try:
                        raw = log_path.read_bytes()[-32768:].decode("utf-8", errors="replace")
                        hints = classify_failure(raw, final_isolation.network_denied_by, declared=lint.declared_libraries(pkg.root))
                    except OSError:
                        pass
            det: DeterminismCheck | None = None
            if runs >= 2:
                if not run1_state["captured"]:
                    det = DeterminismCheck(runs=runs, status="failed",
                                           summary="Run 1's outputs could not be copied into the project, so run 2 did not start." if refused else
                                           "Run 1 gave errors instead of values, so run 2 did not start." if stopped["after_run1"] else
                                           "Run 1 failed before the second run could start.")
                else:
                    r2_bytes = pkg.path(RESULTS).read_bytes() if exists else None
                    r2_outputs = _snapshot_outputs(pkg.root)
                    elapsed = max(0.0, time.monotonic() - run1_state["t_end"])
                    run1_errors = run1_state["errors"]
                    invalid = [n for n, problems in ((1, run1_errors), (2, errors if exists else [NO_RESULTS])) if problems]
                    if exited == "succeeded" and invalid:
                        det = _invalid_runs(invalid, run1_errors, run1_state["results_bytes"], r2_bytes)
                    else:
                        det = _compare_runs(run1_state["results_bytes"], run1_state["outputs"], r2_bytes, r2_outputs,
                                            elapsed, exited == "succeeded").model_copy(update={"invalid_runs": [], "run1_output_errors": run1_errors})
            result = RunResult(snapshot=run_state["before_snapshot"], results_sha256=evidence.digest(pkg, RESULTS),
                               log_sha256=evidence.digest(pkg, job.stdout), command=tpl.command, log=job.stdout, results_file=exists,
                               output_errors=errors, output_warnings=warnings, runs=runs, determinism=det,
                               isolation=final_isolation, failure_hints=hints,
                               environment_snapshot={"dependency_install_scope": settings().run_dependency_install_scope,
                                                     "isolated_libraries": {lang: deps.library_versions(lang, p) for lang, p in libs.items()}})
            if job.status in ("succeeded", "failed", "timeout"):  # a cancelled or interrupted run is no attempt's outcome
                if any(problems):
                    atomic_write(pkg.path(f"jobs/{jid}/problems.json"), dump_json(problems))
                attempts.record_run(pkg, job, result)
            return result

        return jobs.start(pkg, jid=jid, type="run", argv=argv, exec_argv=exec_argv, stdin="", timeout_s=settings().run_timeout_s,
                          events_format="text", profile=None, request=request,
                          finish=finish, merge_stderr=True, env=clean_env,
                          runs=runs, between_runs=between_runs if runs >= 2 else None, cwd=stage.root if stage else None,
                          on_started=on_started,
                          cleanup=lambda: (shutil.rmtree(scratch, ignore_errors=True), stage and staging.cleanup(stage)))
    except BaseException:  # before the job owns them: a staged copy of the project must not be left behind
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
        if stage is not None:
            staging.cleanup(stage)
        raise


def _verify_published_outputs(pkg: Package, expected_results: bytes | None,
                              expected_outputs: dict[str, str]) -> list[str]:
    """Check that ``pkg/outputs/`` on disk matches the selected stage's results.json bytes and output hashes."""
    mismatches: list[str] = []
    res_path = pkg.path(RESULTS)
    if res_path.is_symlink() or (res_path.exists() and not res_path.is_file()):
        mismatches.append(f"{RESULTS} in the project is not a regular file")
    else:
        actual_results = res_path.read_bytes() if res_path.is_file() else None
        if actual_results != expected_results:
            if expected_results is None:
                mismatches.append(f"{RESULTS} exists in the project but was not written by the selected run")
            elif actual_results is None:
                mismatches.append(f"{RESULTS} is missing from the project after copying outputs")
            else:
                mismatches.append(f"{RESULTS} in the project does not match the selected run")
    out_dir = pkg.root / "outputs"
    actual_outputs: dict[str, str] = {}
    if out_dir.is_symlink():
        mismatches.append("outputs/ in the project is a symbolic link")
    elif out_dir.is_dir():
        for current, dirs, names in os.walk(out_dir, followlinks=False):
            kept = []
            for d in sorted(dirs):
                if d.startswith("."):
                    continue
                dp = Path(current) / d
                if dp.is_symlink():
                    mismatches.append(f"{dp.relative_to(pkg.root).as_posix()} in the project is a symbolic link")
                else:
                    kept.append(d)
            dirs[:] = kept
            for name in sorted(names):
                p = Path(current) / name
                rel = p.relative_to(pkg.root).as_posix()
                if rel == RESULTS:
                    continue
                if p.is_symlink():
                    mismatches.append(f"{rel} in the project is a symbolic link")
                elif p.is_file():
                    try:
                        actual_outputs[rel] = _output_fingerprint(p)
                    except OSError:
                        mismatches.append(f"{rel} in the project could not be read")
    for rel in sorted(set(actual_outputs) | set(expected_outputs)):
        if rel not in expected_outputs:
            mismatches.append(f"{rel} exists in the project but was not written by the selected run")
        elif rel not in actual_outputs or actual_outputs[rel] != expected_outputs[rel]:
            mismatches.append(f"{rel} in the project does not match the selected run")
    return mismatches


def _staged_boundary(boundary: recreation.Access, pkg: Package) -> recreation.Access:
    """The OS sandbox around a staged copy, which already leaves out what the mask hides. sandbox-exec lets a run read
    whatever it doesn't deny, so on macOS the project itself is hidden too; bubblewrap shows only what it binds."""
    if boundary.backend == "macos_sandbox_exec":
        return recreation.Access("macos_sandbox_exec", allowed=[], hidden=[pkg.root.resolve(), *boundary.hidden])
    if boundary.backend == "linux_bwrap":
        return recreation.Access("linux_bwrap", allowed=[], hidden=[])
    return boundary


def _start_parallel_runs(
    pkg: Package, *, tpl: Any, argv: list[str], jid: str, runs: int,
    boundary: recreation.Access, targets: list[Target], layouts: dict[str, list[list[str | None]]],
    request: dict[str, Any],
) -> Job:
    """Run Repeat 1 and Repeat 2 concurrently in independent staged workspaces with fast-fail cancellation."""
    base_script = childenv.for_script()
    if boundary.backend in ("macos_sandbox_exec", "linux_bwrap", "staged"):
        base_script.pop("PYTHONPATH", None)
    base_env = jobs.job_env(base=base_script)
    preserved = _preserve_user_libs(argv, base_env)
    libs = deps.isolated_libs(pkg)
    py = python_program(argv)
    py_path = interpreter_first(base_env.get("PATH"), py[0][0]) if py is not None else None
    py_libs = (*python_runtime(py[0][:1])[1], *py[1]) if py is not None else ()
    readonly = (pkg.root / deps.FOLDER / "libs",) if libs else ()

    stage1: staging.Stage | None = None
    stage2: staging.Stage | None = None
    scratch1: Path | None = None
    scratch2: Path | None = None

    def cleanup_all() -> None:
        for sc in (scratch1, scratch2):
            if sc is not None:
                shutil.rmtree(sc, ignore_errors=True)
        for st in (stage1, stage2):
            if st is not None:
                staging.cleanup(st)

    try:
        stage1 = staging.prepare(pkg, [*boundary.hidden, *_result_caches(pkg)], boundary.allowed, skip=["outputs"])
        stage2 = staging.clone(pkg, stage1)
        scratch1 = Path(tempfile.mkdtemp(prefix="reprocrowd-run-1-"))
        scratch2 = Path(tempfile.mkdtemp(prefix="reprocrowd-run-2-"))

        stage_boundary = _staged_boundary(boundary, pkg)

        def setup_repeat(stage: staging.Stage, scratch: Path, log_file: Path | None) -> tuple[list[str], dict[str, str], RunIsolation]:
            clean_env, iso = _prepare_clean_env(argv, scratch, preserved=preserved)
            clean_env = deps.run_env(clean_env, libs)
            if py_path is not None:
                clean_env["PATH"] = py_path
            if boundary.backend in ("macos_sandbox_exec", "linux_bwrap"):
                libraries = tuple(Path(p) for key in ("R_LIBS", "PYTHONUSERBASE")
                                  for p in clean_env.get(key, "").split(os.pathsep) if p) + py_libs
                exec_argv = stage_boundary.wrap(argv, scratch=scratch, libraries=libraries, readonly=readonly,
                                                logs=(log_file,) if log_file is not None else (), root=stage.root)
                iso.network_denied_by = "namespace" if boundary.backend == "linux_bwrap" else "sandbox"
            else:
                exec_argv = _wrap_network(argv, iso.network_denied_by)
            proc_env = jobs.job_env({**clean_env, "PWD": str(stage.root)}, base_script)
            return resolve_argv(exec_argv), proc_env, iso

        resolved1, proc_env1, isolation = setup_repeat(stage1, scratch1, pkg.path(f"jobs/{jid}/stdout.log"))
        resolved2, proc_env2, _ = setup_repeat(stage2, scratch2, None)

        state: dict[str, Any] = {
            "r1": ("failed", None, 0.0, False),
            "r2": ("failed", None, 0.0, False),
            "r2_started": False,
            "start_error": None,
            "before_snapshot": {},
            "pre_caches": set(),
        }

        def prepare_live() -> None:
            state["before_snapshot"], state["pre_caches"] = _clear_live_outputs(pkg, jid, (stage1, stage2))

        def worker(ctx: jobs.JobContext) -> tuple[jobs.JobStatus, int | None]:
            abort = threading.Event()
            ctx1 = ctx.sub(stdout=ctx.stdout, abort=abort)
            ctx2 = ctx.sub(stdout=ctx.stdout, abort=abort)

            def run_one(resolved: list[str], cwd: Path, proc_env: dict[str, str], out_stream: Any,
                        repeat_ctx: jobs.JobContext, sibling_ctx: jobs.JobContext,
                        *, is_run2: bool = False) -> tuple[str, int | None, float, bool]:
                try:
                    with repeat_ctx.process(resolved, cwd=cwd, stdin=subprocess.DEVNULL,
                                            stdout=out_stream, stderr=subprocess.STDOUT, env=proc_env) as proc:
                        if is_run2:
                            state["r2_started"] = True
                        while True:
                            if terminal := repeat_ctx.stop_status():
                                return terminal, proc.poll(), time.monotonic(), False
                            if repeat_ctx.aborted():
                                return "aborted", proc.poll(), time.monotonic(), True
                            try:
                                rc = proc.wait(timeout=min(0.05, repeat_ctx.remaining()))
                            except subprocess.TimeoutExpired:
                                continue
                            t_end = time.monotonic()
                            if terminal := repeat_ctx.stop_status():
                                return terminal, rc, t_end, False
                            if repeat_ctx.aborted():
                                return "aborted", rc, t_end, True
                            if rc == 0:
                                return "succeeded", 0, t_end, False
                            abort.set()
                            sibling_ctx.cancel_processes()
                            return "failed", rc, t_end, False
                except jobs.JobStopped as e:
                    return e.status, None, time.monotonic(), False
                except jobs.JobAborted:
                    return "aborted", None, time.monotonic(), True
                except OSError as e:
                    abort.set()
                    sibling_ctx.cancel_processes()
                    state["start_error"] = state["start_error"] or f"could not start {argv[0]}: {e}"
                    return "failed", -1, time.monotonic(), False

            # Keep repeat 2's log on a backend-owned open temporary FD outside scratch2/stage2; never reopen by path.
            with tempfile.TemporaryFile(mode="w+b", buffering=0) as out2:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut1 = pool.submit(contextvars.copy_context().run, run_one, resolved1, stage1.root, proc_env1, ctx.stdout, ctx1, ctx2)
                    fut2 = pool.submit(contextvars.copy_context().run, run_one, resolved2, stage2.root, proc_env2, out2, ctx2, ctx1, is_run2=True)
                    state["r1"] = fut1.result()
                    state["r2"] = fut2.result()

                r1_status, r1_code, _, r1_aborted = state["r1"]
                r2_status, r2_code, _, _ = state["r2"]
                if r1_status == "succeeded":
                    ctx.stdout.write(f"\n=== Determinism check: run 2 of {runs} ===\n".encode("utf-8"))
                    out2.flush()
                    out2.seek(0)
                    while chunk := out2.read(65536):
                        ctx.stdout.write(chunk)
                elif r1_aborted and r2_status == "failed":
                    out2.flush()
                    out2.seek(0)
                    while chunk := out2.read(65536):
                        ctx.stdout.write(chunk)

            if stop := ctx.stop_status():
                return stop, r1_code if r1_code is not None else r2_code
            if r1_status == "succeeded" and r2_status == "succeeded":
                return "succeeded", 0
            if r1_status == "failed":
                return "failed", r1_code if r1_code is not None else 1
            if r2_status == "failed":
                return "failed", r2_code if r2_code is not None else 1
            return "failed", r1_code if r1_code is not None else (r2_code if r2_code is not None else 1)

        def finish(job: Job) -> RunResult:
            r1_status, _, r1_end, r1_aborted = state["r1"]
            r2_status, _, r2_end, _ = state["r2"]
            if state["start_error"] and not job.error:
                job.error = state["start_error"]

            refused1: list[str] = []
            refused2: list[str] = []
            problems: list[dict[str, list[str]]] = []
            run1_captured = False
            stopped_after_run1 = False
            r1_bytes: bytes | None = None
            r1_outputs: dict[str, str] = {}
            r1_errors: list[str] = []
            r2_bytes: bytes | None = None
            r2_outputs: dict[str, str] = {}
            r2_errors: list[str] = []
            r2_warnings: list[str] = []
            r2_exists = False
            selected_bytes: bytes | None = None
            selected_outputs: dict[str, str] = {}
            selected_errors: list[str] = []
            selected_warnings: list[str] = []
            selected_copied = False

            def copy_stage(st: staging.Stage, bucket: list[str]) -> bool:
                try:
                    staging.copy_back(st, pkg, lambda rel: True, only="outputs")
                    return True
                except staging.StagingRefused as e:
                    bucket.extend(e.problems)
                    return False

            def inspect_stage(
                st: staging.Stage, bucket: list[str],
            ) -> tuple[bool, bytes | None, dict[str, str], list[str], list[str], dict[str, list[str]]]:
                try:
                    staging.check_staged(st, lambda rel: True, only="outputs")
                except staging.StagingRefused as e:
                    bucket.extend(e.problems)
                    return False, None, {}, [], [], {}
                res_path = st.root / RESULTS
                raw_bytes = res_path.read_bytes() if res_path.is_file() else None
                stage_problems = correction.problems(Package(pkg.id, st.root), {t.id: t.type for t in targets}, layouts)
                if raw_bytes is not None:
                    try:
                        errs, warns = check_results_at(st.root, pkg, targets)
                    except Exception as e:  # noqa: BLE001 - a failed check must not strand the job; it marks the run invalid
                        errs, warns = [f"could not be checked: {e}"], []
                else:
                    errs, warns = [], []
                outputs = _snapshot_outputs(st.root)
                return True, raw_bytes, outputs, errs, warns, stage_problems

            if job.status not in ("cancelled", "interrupted"):
                if r1_status == "succeeded":
                    ok1, r1_bytes, r1_outputs, errs1, warns1, prob1 = inspect_stage(stage1, refused1)
                    if ok1:
                        problems.append(prob1)
                        if no_value(problems):  # an error instead of a value: keep run 1's outputs and skip comparing run 2
                            stopped_after_run1 = True
                            selected_bytes, selected_outputs = r1_bytes, r1_outputs
                            selected_errors, selected_warnings = errs1, warns1
                            selected_copied = copy_stage(stage1, refused1)
                        else:
                            r1_errors = errs1 if r1_bytes is not None else [NO_RESULTS]
                            run1_captured = True
                            ok2, r2_bytes, r2_outputs, r2_errors, r2_warnings, prob2 = inspect_stage(stage2, refused2)
                            if ok2:
                                r2_exists = r2_bytes is not None
                                if job.status in ("succeeded", "failed", "timeout"):
                                    problems.append(prob2)
                                selected_bytes, selected_outputs = r2_bytes, r2_outputs
                                selected_errors, selected_warnings = r2_errors, r2_warnings
                                selected_copied = copy_stage(stage2, refused2)
                elif r1_status in ("failed", "timeout"):
                    ok1, s_bytes, s_outputs, s_errs, s_warns, prob1 = inspect_stage(stage1, refused1)
                    if ok1:
                        if job.status in ("succeeded", "failed", "timeout"):
                            problems.append(prob1)
                        selected_bytes, selected_outputs = s_bytes, s_outputs
                        selected_errors, selected_warnings = s_errs, s_warns
                        selected_copied = copy_stage(stage1, refused1)
                elif r1_aborted and r2_status in ("failed", "timeout"):
                    ok2, s_bytes, s_outputs, s_errs, s_warns, prob2 = inspect_stage(stage2, refused2)
                    if ok2:
                        if job.status in ("succeeded", "failed", "timeout"):
                            problems.append(prob2)
                        selected_bytes, selected_outputs = s_bytes, s_outputs
                        selected_errors, selected_warnings = s_errs, s_warns
                        selected_copied = copy_stage(stage2, refused2)

            refused = refused1 or refused2
            publish_mismatches: list[str] = []
            if refused:
                job.status = "failed"
                job.error = f"the run's outputs were not copied into the project: {staging.StagingRefused(refused)}"
            elif selected_copied:
                with pkg.locked():
                    publish_mismatches = _verify_published_outputs(pkg, selected_bytes, selected_outputs)

            files.sync(pkg)
            exited = job.status  # the processes' own outcome, for the determinism check
            if publish_mismatches:
                job.status = "failed"
                job.error = f"published outputs in the project do not match the selected run: {'; '.join(publish_mismatches)}"

            exists = pkg.path(RESULTS).exists()
            if selected_copied and not publish_mismatches:
                errors, warnings = list(selected_errors), list(selected_warnings)
            elif exists:
                errors, warnings = check_results(pkg, targets)
            else:
                errors, warnings = [], []

            if not publish_mismatches and (job.status == "succeeded" or stopped_after_run1) and (missing := no_value(problems)):
                job.status = "failed"
                job.error = (f"{len(missing)} {'result has' if len(missing) == 1 else 'results have'} an error instead of a value "
                             f"(not marked DATA_UNAVAILABLE): {', '.join(missing)}")
            new_caches = sorted(set(_runtime_caches(pkg.root)) - state["pre_caches"])
            final_isolation = isolation.model_copy(update={"runtime_caches": new_caches})
            if new_caches:
                warnings.append(f"run left runtime cache {'file' if len(new_caches) == 1 else 'files'} behind: {', '.join(new_caches)}")
            hints: list[FailureHint] = []
            if job.status in ("failed", "timeout"):
                log_path = pkg.path(job.stdout)
                if log_path.is_file():
                    try:
                        raw = log_path.read_bytes()[-32768:].decode("utf-8", errors="replace")
                        hints = classify_failure(raw, final_isolation.network_denied_by, declared=lint.declared_libraries(pkg.root))
                    except OSError:
                        pass

            if not run1_captured:
                r2_ran = bool(state["r2_started"])
                if refused1:
                    summary = ("Run 1's outputs could not be copied into the project, so the runs were not compared."
                               if r2_ran else "Run 1's outputs could not be copied into the project, so run 2 did not start.")
                elif stopped_after_run1:
                    summary = ("Run 1 gave errors instead of values, so the runs were not compared."
                               if r2_ran else "Run 1 gave errors instead of values, so run 2 did not start.")
                elif r1_aborted and r2_status == "failed":
                    summary = "Run 2 failed before determinism could be verified."
                else:
                    summary = ("Run 1 failed before determinism could be verified."
                               if r2_ran else "Run 1 failed before the second run could start.")
                det = DeterminismCheck(runs=runs, status="failed", summary=summary)
            elif refused2:
                det = DeterminismCheck(runs=runs, status="failed", run1_results_sha256=_sha(r1_bytes),
                                       run2_results_sha256=None, run1_output_errors=r1_errors,
                                       summary="Run 2's outputs could not be copied into the project, so the runs were not compared.")
            else:
                elapsed = abs(r2_end - r1_end)
                invalid = [n for n, errs in ((1, r1_errors), (2, r2_errors if r2_exists else [NO_RESULTS])) if errs]
                if exited == "succeeded" and invalid:
                    det = _invalid_runs(invalid, r1_errors, r1_bytes, r2_bytes)
                else:
                    det = _compare_runs(r1_bytes, r1_outputs, r2_bytes, r2_outputs,
                                        elapsed, exited == "succeeded").model_copy(
                        update={"invalid_runs": [], "run1_output_errors": r1_errors}
                    )
                if publish_mismatches and det.status in ("identical", "numerically_close"):
                    det = DeterminismCheck(
                        runs=runs, status="failed",
                        run1_results_sha256=_sha(r1_bytes), run2_results_sha256=_sha(r2_bytes),
                        run1_output_errors=r1_errors,
                        summary=f"Published outputs in the project did not match the selected run: {'; '.join(publish_mismatches)}.",
                    )

            result = RunResult(
                snapshot=state["before_snapshot"], results_sha256=evidence.digest(pkg, RESULTS),
                log_sha256=evidence.digest(pkg, job.stdout), command=tpl.command, log=job.stdout, results_file=exists,
                output_errors=errors, output_warnings=warnings, runs=runs, determinism=det,
                isolation=final_isolation, failure_hints=hints,
                environment_snapshot={"dependency_install_scope": settings().run_dependency_install_scope,
                                      "isolated_libraries": {lang: deps.library_versions(lang, p) for lang, p in libs.items()}},
            )
            if job.status in ("succeeded", "failed", "timeout"):
                if any(problems):
                    atomic_write(pkg.path(f"jobs/{jid}/problems.json"), dump_json(problems))
                attempts.record_run(pkg, job, result)
            return result

        return jobs.start_custom(
            pkg, jid=jid, type="run", argv=argv, stdin="", timeout_s=settings().run_timeout_s,
            events_format="text", profile=None,
            request=request,
            prepare=prepare_live,
            worker=worker, finish=finish, cleanup=cleanup_all,
        )
    except BaseException:
        cleanup_all()
        raise


def start_original_code(pkg: Package, *, runs: int = 1, allow_unconfined: bool = False) -> Job:
    from .original_code_run import start

    return start(pkg, runs=runs, allow_unconfined=allow_unconfined)


# Other names for a template's program. On Windows, Python is usually `python` or the `py` launcher; `python3` there
# may be only the Microsoft Store's stand-in, which asks to install Python instead of running the script.
ALTERNATIVES: dict[str, list[list[str]]] = {"python3": [["python3"], ["python"], ["py", "-3"]]}
INSTALL_HINTS = {
    "python3": "Python isn't installed, or ReproCrowd can't find it. Install it from https://www.python.org/downloads/ (on a Mac, `xcode-select --install` also provides one), then run again.",
    "Rscript": "R isn't installed, or ReproCrowd can't find it. Install it from https://cloud.r-project.org/, then run again.",
    "snakemake": "Snakemake isn't installed, or ReproCrowd can't find it. Install it with pip, uv, or conda (https://snakemake.readthedocs.io/), then run again.",
}


def _is_python(program: str) -> bool:
    name = Path(program.replace("\\", "/")).name.lower().removesuffix(".exe")
    return name.startswith("python") or name == "py"


def _shebang(path: str) -> list[str]:
    """The interpreter a script's first line names (``#!/usr/bin/env python3`` resolved along the PATH), or []."""
    try:
        with open(path, "rb") as f:
            line = f.readline(512)
    except OSError:
        return []
    if not line.startswith(b"#!"):
        return []
    words = line[2:].decode("utf-8", errors="replace").split()
    if words and Path(words[0]).name == "env":
        words = [w for w in words[1:] if not w.startswith("-") and "=" not in w]  # env -S, env VAR=value
        found = shutil.which(words[0], path=jobs.job_env(base=childenv.for_script()).get("PATH")) if words else None
        words = [found] if found else []
    return words[:1] if words and Path(words[0]).is_absolute() else []


#: How much of the end of a Windows ``.exe`` to read for a console-script launcher's ``#!`` line: pip's launcher (distlib's)
#: puts it right before the zip that holds the entry point's ``__main__.py``, a few hundred bytes in all.
_LAUNCHER_TAIL = 64 * 1024
_LAUNCHER_SHEBANG = re.compile(rb"#!([^\r\n]{1,1024})\r?\n(?=PK\x03\x04)")


def _windows_launcher(program: str) -> tuple[list[str], list[Path]]:
    """The Python behind a Windows console-script launcher (``snakemake.exe``) and the files of it the program reads, or
    ([], []), found without running anything: the ``#!`` line pip and pipx (distlib) write into the launcher before its zip,
    or the ``<name>-script.py`` conda puts beside it, or else the ``python.exe`` of the environment whose ``Scripts`` folder
    it is in (a virtual environment's, uv's included, or a per-machine install's). uv's own launchers outside an environment
    (``uv tool``'s in ``~/.local/bin``) record their Python differently and aren't recognized."""
    path = Path(program)
    try:
        with open(path, "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - _LAUNCHER_TAIL))
            tail = f.read(_LAUNCHER_TAIL)
    except OSError:
        return [], []
    shebangs = _LAUNCHER_SHEBANG.findall(tail)
    if shebangs:
        line = shebangs[-1].decode("utf-8", errors="replace").strip()
        exe = line[1:line.index('"', 1)] if line.startswith('"') and '"' in line[1:] else line.split()[0] if line.split() else ""
        if (PureWindowsPath(exe).is_absolute() or Path(exe).is_absolute()) and _is_python(exe):
            return [exe], []
        return [], []  # a launcher for a program Python doesn't run, or a relative interpreter: nothing known
    script = path.with_name(path.stem + "-script.py")  # conda's: the launcher runs the script beside it
    if script.is_file() and (interpreter := _shebang(str(script))) and _is_python(interpreter[0]):
        return interpreter, [script]
    if path.parent.name.lower() == "scripts":
        for candidate in (path.parent / "python.exe", path.parent.parent / "python.exe"):
            if candidate.is_file():
                return [str(candidate)], []
    return [], []


def python_program(argv: list[str]) -> tuple[list[str], list[Path]] | None:
    """For a program Python runs: the interpreter's command line and the script files outside the package it starts, which an
    OS sandbox must make readable. That is Python itself (``python3 /abs/tool.py``), a script whose first line names Python,
    as pip, pipx, uv and conda install Snakemake, or on Windows the ``.exe`` launcher they install instead (see
    ``_windows_launcher``). None for any other program. Nothing is run to find out."""
    if not argv:
        return None
    if _is_python(argv[0]):
        interpreter = argv[:2] if len(argv) > 1 and argv[1] == "-3" else argv[:1]
        rest = argv[len(interpreter):]
        script = [Path(rest[0])] if rest and Path(rest[0]).is_absolute() and Path(rest[0]).is_file() else []
        return interpreter, script
    program = shutil.which(argv[0]) or (argv[0] if Path(argv[0]).is_file() else None)
    if program is None:
        return None
    extra: list[Path] = []
    if program.lower().endswith(".exe"):
        interpreter, extra = _windows_launcher(program)
        if not interpreter:
            interpreter = _shebang(program)
    else:
        interpreter = _shebang(program)
    if not interpreter or not _is_python(interpreter[0]):
        return None
    return interpreter, list(dict.fromkeys([Path(program), Path(program).resolve(), *extra]))


def _store_stub(path: str) -> bool:
    """An app alias in WindowsApps: the Microsoft Store's stand-in, or a Python installed from the Store."""
    return os.name == "nt" and "\\microsoft\\windowsapps\\" in path.lower()


def _runs(argv: list[str]) -> bool:
    """Does the program start? The Store's stand-in exits with an error (and an offer to install Python)."""
    try:
        # with the run's environment (the scripts' allowlist), not the service's
        return sandbox.run([*argv, "--version"], capture_output=True, timeout=15, env=jobs.job_env(base=childenv.for_script())).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _r_installs() -> list[str]:
    """Rscript where R's installers put it, newest version first: Windows doesn't add R to the PATH."""
    if sys.platform == "darwin":
        return [p for p in ["/Library/Frameworks/R.framework/Resources/bin/Rscript"] if Path(p).is_file()]
    if os.name != "nt":
        return []
    roots = [os.environ.get("ProgramFiles", r"C:\Program Files")]  # per machine, and per user:
    roots += [os.path.join(os.environ["LOCALAPPDATA"], "Programs")] if os.environ.get("LOCALAPPDATA") else []
    found = [p for root in roots for p in glob.glob(os.path.join(root, "R", "R-*", "bin", "Rscript.exe"))]
    version = lambda p: tuple(int(n) for n in re.findall(r"\d+", Path(p).parent.parent.name))
    return sorted(found, key=version, reverse=True)


def _xcrun_shim(path: str) -> bool:
    """macOS's /usr/bin/python3: a stub that asks xcrun for the developer tools' Python. Without the Command Line Tools it
    opens an installer dialog, and in the OS sandbox xcrun cannot load its own library."""
    return sys.platform == "darwin" and Path(path).parent == Path("/usr/bin") and Path(path).name.startswith("python")


def _developer_tools() -> bool:
    try:  # with the run's environment: the service's DEVELOPER_DIR doesn't reach a run
        r = subprocess.run(["xcode-select", "-p"], capture_output=True, text=True, timeout=5, env=jobs.job_env(base=childenv.for_script()))
    except (OSError, subprocess.SubprocessError):
        return False
    out = r.stdout.strip()
    return r.returncode == 0 and bool(out) and Path(out).is_dir()


class _NoAnswer(Exception):
    pass


@functools.lru_cache(maxsize=16)
def _cached_python_info(argv: tuple[str, ...], stamp: tuple[int, int]) -> tuple[str, tuple[str, ...]]:
    code = "import json, sys; print(json.dumps([sys.executable, sys.prefix, sys.base_prefix]))"
    try:
        r = sandbox.run([*argv, "-I", "-S", "-c", code], capture_output=True, text=True, timeout=15,
                           env=jobs.job_env(base=childenv.for_script()))
        data = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        data = None
    if not (isinstance(data, list) and len(data) == 3 and all(isinstance(x, str) and x for x in data)):
        raise _NoAnswer  # not cached: a launcher that fails now (a licence not yet accepted, a busy machine) may work later
    return data[0], tuple(data[1:])


def _python_info(argv: tuple[str, ...], stamp: tuple[int, int]) -> tuple[str, tuple[str, ...]] | None:
    """(sys.executable, (sys.prefix, sys.base_prefix)) of the interpreter a launcher starts, asked outside any sandbox:
    ``stamp`` (the launcher's mtime and the current minute) drops the answer when the interpreter is replaced or retargeted."""
    try:
        info = _cached_python_info(argv, stamp)
        if not Path(info[0]).is_file():  # a shim retargeted, or the tools it pointed at removed: ask again
            _cached_python_info.cache_clear()
            info = _cached_python_info(argv, stamp)
        return info
    except _NoAnswer:
        return None


def python_runtime(argv: list[str]) -> tuple[list[str], list[Path]]:
    """The interpreter a Python launcher starts, and the folders it reads at startup. An OS sandbox grants exactly these, so a
    launcher that only forwards to another interpreter (macOS's xcrun stub, a pyenv shim) can't fail inside it."""
    try:
        stamp = Path(argv[0]).stat().st_mtime_ns
    except OSError:
        return argv, []
    # The minute is part of the key: a launcher that retargets (pyenv global, xcode-select -s) keeps its own mtime.
    info = _python_info(tuple(argv), (stamp, int(time.monotonic() // 60)))
    if info is None:
        return argv, []
    exe, prefixes = info
    # Probed with -S, a virtual environment reports its base: its own site-packages live beside pyvenv.cfg.
    venv = Path(exe).parent.parent
    if Path(exe).is_absolute() and (venv / "pyvenv.cfg").is_file():
        prefixes = [*prefixes, str(venv)]
    home = Path.home().resolve()
    # Never the home folder or a folder holding it: the sandbox's home denial must stay in force.
    paths = list(dict.fromkeys(Path(p) for p in prefixes
                               if Path(p).is_absolute() and Path(p).is_dir() and not home.is_relative_to(Path(p).resolve())))
    # Windows: a Store Python's sys.executable lies in a folder users can't start programs from; keep its alias.
    if os.name != "nt" and Path(exe).is_absolute() and Path(exe).is_file():
        return [exe], paths
    return argv, paths


def interpreter_first(path: str | None, interpreter: str) -> str:
    """The search path with the interpreter's own folder first: a script that starts ``python3`` by name gets the same
    interpreter, not a launcher (macOS's /usr/bin stub) the OS sandbox can't run."""
    if not Path(interpreter).is_absolute():  # never the working folder
        return path or ""
    return os.pathsep.join([str(Path(interpreter).parent), *(path or "").split(os.pathsep)]).rstrip(os.pathsep)


def find_program(name: str) -> list[str] | None:
    """The command line that starts the template's program, or None if it isn't installed."""
    options = ALTERNATIVES.get(name, [[name]])
    path = jobs.job_env(base=childenv.for_script()).get("PATH")  # the run's own PATH, without ReproCrowd's virtualenv
    found = [[exe, *rest] for prog, *rest in options if (exe := shutil.which(prog, path=path))]
    if name == "python3" and found and _xcrun_shim(found[0][0]) and (not _developer_tools() or _xcrun_shim(python_runtime(found[0])[0][0])):
        # Look further along the PATH (a desktop launch puts /usr/bin first) rather than open the installer dialog, or run a
        # stub that can't say which Python it starts (an Xcode licence not yet accepted).
        rest = os.pathsep.join(d for d in (path or "").split(os.pathsep) if d and Path(d) != Path("/usr/bin"))
        found = [[exe, *more] for prog, *more in options if (exe := shutil.which(prog, path=rest))]
    if name == "Rscript":
        found += [[p] for p in _r_installs()]
    # Store aliases last, and only if they really start (a Store-installed Python does; the stand-in doesn't).
    found = [f for f in found if not _store_stub(f[0])] + [f for f in found if _store_stub(f[0]) and _runs(f)]
    if name == "python3" and found:
        return python_runtime(found[0])[0]
    return found[0] if found else None


def run_argv(command: str) -> list[str]:
    """The template's command as the program and its arguments, the program found by find_program."""
    name, *args = shlex.split(command)
    program = find_program(name)
    if program is None:
        raise conflict("program_not_found", INSTALL_HINTS.get(name, f"{name} isn't installed, or ReproCrowd can't find it. Install it, then run again."),
                       {"program": name})
    return [*program, *args]


NO_PLAN = "analysis_plan.json is missing or invalid; output steps were not checked against the plan"
NO_RESULTS = f"did not write {RESULTS}"


def check_results_at(root: Path, pkg: Package, targets: list[Target]) -> tuple[list[str], list[str]]:
    """Errors and warnings of ``root / outputs/results.json``, checked against ``pkg``'s targets and plan."""
    plan = load_plan(pkg)
    try:
        def _reject_nonfinite(token: str) -> None:
            raise ValueError(f"non-finite JSON constant: {token}")

        raw = json.loads((root / RESULTS).read_bytes(), parse_constant=_reject_nonfinite)
    except (OSError, ValueError) as e:
        return [f"not valid JSON: {e}"], []
    try:
        errors, warnings, _ = check_output(raw, targets, plan, root=root)
    except ValueError as e:
        return [f"not valid JSON: {e}"], []
    return errors, warnings + ([] if plan else [NO_PLAN])


def check_results(pkg: Package, targets: list[Target]) -> tuple[list[str], list[str]]:
    """Errors and warnings of the outputs/results.json now in the package, checked against the targets and plan."""
    return check_results_at(pkg.root, pkg, targets)


def load_plan(pkg: Package) -> AnalysisPlan | None:
    """The frozen plan, or None if it is missing or invalid: it only adds step warnings."""
    try:
        return versions.read("analysis-plan", pkg.read_json("analysis_plan.json"))
    except (OSError, ValueError):
        return None


def comparison(pkg: Package, st: CompareSettings, reveal: Literal["comparison_revealed", "report"] = "comparison_revealed") -> Comparison:
    targets = frozen_targets(pkg)
    if reveal == "comparison_revealed":
        paper_export.require_frozen_workflow_text(pkg)
    track_a = pkg.load().reprocrowd.track == "original_code"
    if not pkg.path(RESULTS).exists():
        raise conflict("results_missing", f"{RESULTS} doesn't exist; run the {'authors’ code' if track_a else 'master script'} first")
    try:
        raw: Any = pkg.read_json(RESULTS)
    except ValueError as e:
        raw = {"error": str(e)}
    try:
        spec = original_code.load_spec(pkg) if track_a else None
    except ValueError as e:
        raise conflict("package_invalid", f"{original_code.FILE} can't be read: {e}")
    layouts = original_code.table_layouts(spec) if track_a else {}
    if not track_a:
        attempts.reveal(pkg, reveal)  # freezes the first attempt before anyone sees how it did
    unsupported = original_code.unsupported_predicates(spec, targets)
    if unsupported and isinstance(raw, dict) and isinstance(raw.get("results"), list):
        # results a run published from a predicate that can give an answer its output doesn't establish (run before such
        # predicates were refused): compared as missing, never as the answer they name
        raw = raw | {"results": [r for r in raw["results"] if not (isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"] in unsupported)]}
    plan = None if track_a else load_plan(pkg)
    result = compare(targets, raw, st, root=pkg.root, table_layouts=layouts, plan=plan, trusted_intervals=track_a, directions=original_code.directions(spec))
    result.basis = ComparisonBasis(policy=CURRENT_POLICY, results_sha256=evidence.digest(pkg, RESULTS), results_schema_sha256=evidence.digest(pkg, "results_schema.json"), created_at=now())
    if not plan and not track_a:
        result.output_warnings.append(NO_PLAN)
    return result
