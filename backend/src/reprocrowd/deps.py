"""R and Python packages an original-code package's scripts need: where they live, and the job that installs them.

Scope ``isolated`` (the default): a library in the package folder, .reprocrowd/libs/{r,python}. It is bookkeeping, like jobs/:
never a resource, never in git, never archived; a run may read it but not write to it. Scope ``global``: the user's own libraries.

Installing needs the network, so it happens outside the sandbox, before any run, and never starts author code: R runs with
--vanilla and pip by itself, in an empty folder, and package names are checked before they become arguments.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Literal, Mapping

from . import childenv, discovery, jobs, lint
from .config import settings
from .errors import conflict, invalid
from .package import Package
from .schemas.jobs import InstallDepsResult, Job, JobStatus, UnavailableDependency

Language = Literal["r", "python"]
Scope = Literal["isolated", "global"]

FOLDER = ".reprocrowd"
LIBS: dict[str, str] = {"r": f"{FOLDER}/libs/r", "python": f"{FOLDER}/libs/python"}
R_REPOSITORY = "https://cloud.r-project.org"
R_NAME = re.compile(r"[A-Za-z][A-Za-z0-9.]*[A-Za-z0-9]|[A-Za-z]")
PYTHON_SPEC = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?([<>=!~]=?[A-Za-z0-9.*,+_-]+)?")
_PYTHON_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
#: pip takes such names for local files.
_FILE_SUFFIXES = (".whl", ".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz", ".tar.xz", ".txz", ".tar.lzma", ".tlz", ".egg")
TIMEOUT_S = 3600
#: What an installer prints when it can't reach its index: nothing then follows about whether a package exists.
_NETWORK = re.compile(r"NewConnectionError|Failed to establish a new connection|Temporary failure in name resolution|nodename nor servname|"
                      r"NameResolutionError|ConnectTimeoutError|Could not fetch URL|ProxyError|Network is unreachable")


# ---------- the libraries ----------


def isolated_lib(pkg: Package, language: str) -> Path | None:
    """The package's own library, if it exists as a plain folder. Runs are given read access to it, so a link anywhere on the way
    (which could stand for any folder of the user) makes it unusable."""
    path = pkg.root
    for part in LIBS[language].split("/"):
        path = path / part
        if path.is_symlink() or path.is_junction():
            return None
    return path.resolve() if path.is_dir() else None


def isolated_libs(pkg: Package) -> dict[str, Path]:
    return {lang: p for lang in LIBS if (p := isolated_lib(pkg, lang)) is not None}


def make_isolated_lib(pkg: Package, language: str) -> Path:
    path = pkg.root
    for part in LIBS[language].split("/"):
        path = path / part
        if path.is_symlink() or path.is_junction() or (path.exists() and not path.is_dir()):
            raise conflict("library_unusable", f"{path} is not a plain folder; remove it, then install again")
        path.mkdir(exist_ok=True)
    for child in path.iterdir():
        if child.is_symlink() or child.is_junction():
            raise conflict("library_unusable", f"{child} is a link inside the package library; remove it, then install again")
    return path.resolve()


def _field(text: str, name: str) -> str | None:
    return m[1].strip() if (m := re.search(rf"^{name}:(.*)$", text, re.MULTILINE)) else None


def library_versions(language: str, folder: Path) -> dict[str, str]:
    """name → version of everything in a library folder, from the packages' own descriptions. Starts nothing."""
    out: dict[str, str] = {}
    files = folder.glob("*/DESCRIPTION") if language == "r" else folder.glob("*.dist-info/METADATA")
    for p in sorted(files):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        name, version = _field(text, "Package" if language == "r" else "Name"), _field(text, "Version")
        if name and version:
            out[name] = version
    return out


def with_libs(env: Mapping[str, str], libs: Mapping[str, Path]) -> dict[str, str]:
    """``env`` with the isolated libraries ahead of the others. R: R_LIBS, which R searches before R_LIBS_USER, so that the user's
    default library stays in place."""
    out = dict(env)
    for lang, name in (("r", "R_LIBS"), ("python", "PYTHONPATH")):
        if lang in libs:
            out[name] = os.pathsep.join(p for p in (str(libs[lang]), out.get(name, "")) if p)
    return out


# ---------- names ----------


def python_name(spec: str) -> str:
    """The distribution a requirement names, normalized (PEP 503)."""
    return re.sub(r"[-_.]+", "-", _PYTHON_NAME.match(spec)[0]).lower()


def check_names(language: str, names: list[str]) -> list[str]:
    """The names without repetitions (the first one counts); ValueError if one is anything but a package name (Python: with one version condition)."""
    for n in names:
        ok = (R_NAME if language == "r" else PYTHON_SPEC).fullmatch(n)
        if not ok or (language == "python" and n.lower().endswith(_FILE_SUFFIXES)):
            raise ValueError(f"not {'an R' if language == 'r' else 'a Python'} package name: {n!r}")
    first: dict[str, str] = {}
    for n in names:
        first.setdefault(python_name(n) if language == "python" else n, n)
    return list(first.values())


# ---------- the installers ----------

#: run(argv, env) → (exit code, output); every command of an install job goes through it.
Runner = Callable[[list[str], dict[str, str]], tuple[int, str]]

_R_STATE = """
for (p in commandArgs(TRUE)) {
  d <- suppressWarnings(utils::packageDescription(p))
  if (is.list(d)) cat("\\nRC-VERSION", p, d$Version, sep = "\\t")
}
cat("\\n")
"""
_R_INSTALL = """
args <- commandArgs(TRUE)
repos <- args[[1]]
lib <- args[[2]]
wanted <- args[-(1:2)]
options(repos = c(CRAN = repos), install.packages.compile.from.source = "never", timeout = 600)
if (!nzchar(lib)) {
  lib <- .libPaths()[[1]]
  if (file.access(lib, 2) != 0) {
    lib <- path.expand(strsplit(Sys.getenv("R_LIBS_USER"), .Platform$path.sep, fixed = TRUE)[[1]][[1]])
    dir.create(lib, recursive = TRUE, showWarnings = FALSE)
  }
}
cat("\\nRC-LIB", lib, sep = "\\t")
index <- rownames(available.packages(repos = repos))
if (!length(index)) { cat("\\nRC-NOINDEX\\n"); quit(status = 3) }
for (p in setdiff(wanted, index)) cat("\\nRC-MISSING", p, sep = "\\t")
cat("\\n")
found <- intersect(wanted, index)
if (length(found)) install.packages(found, lib = lib, repos = repos)
"""
_PY_STATE = """
import json, sys, site, importlib.metadata as m
names, lib = json.loads(sys.argv[1])
if lib:
    sys.path.insert(0, lib)
out = {}
for n in names:
    try:
        out[n] = m.version(n)
    except m.PackageNotFoundError:
        pass
print("\\nRC-STATE\\t" + json.dumps([out, site.getusersitepackages()]))
"""


class InstallerFailed(Exception):
    """The installer itself couldn't work: nothing follows about the packages."""


def _lines(output: str, tag: str) -> list[list[str]]:
    return [line.split("\t")[1:] for line in output.splitlines() if line.split("\t")[0] == tag]


@dataclass
class Report:
    scope: Scope
    libs: dict[str, str | None] = field(default_factory=lambda: {"r": None, "python": None})
    installed: dict[str, dict[str, str]] = field(default_factory=lambda: {"r": {}, "python": {}})
    already: dict[str, list[str]] = field(default_factory=lambda: {"r": [], "python": []})
    unavailable: list[UnavailableDependency] = field(default_factory=list)

    def missing(self, language: Language, package: str, reason: str) -> None:
        self.unavailable.append(UnavailableDependency(language=language, package=package, reason=reason))

    def result(self) -> InstallDepsResult:
        return InstallDepsResult(scope=self.scope, r_lib_path=self.libs["r"], python_lib_path=self.libs["python"], installed=self.installed,
                                 already_installed=self.already, unavailable=self.unavailable)


def install_r(program: list[str], names: list[str], lib: Path | None, env: dict[str, str], run: Runner, report: Report) -> None:
    def state() -> dict[str, str]:
        code, out = run([*program, "--vanilla", "-e", _R_STATE, *names], env)
        if code:
            raise InstallerFailed("R can't be started")
        return {p: v for p, v in (x for x in _lines(out, "RC-VERSION") if len(x) == 2)}

    report.libs["r"] = str(lib) if lib else None
    before = state()
    report.already["r"] = [n for n in names if n in before]
    wanted = [n for n in names if n not in before]
    if not wanted:
        return
    code, out = run([*program, "--vanilla", "-e", _R_INSTALL, R_REPOSITORY, str(lib or ""), *wanted], env)
    report.libs["r"] = next((x[0] for x in _lines(out, "RC-LIB") if x), report.libs["r"])
    after = state()
    report.installed["r"] = {n: after[n] for n in wanted if n in after}
    if _lines(out, "RC-NOINDEX"):
        raise InstallerFailed(f"the package index of {R_REPOSITORY} can't be read")
    if not _lines(out, "RC-LIB"):
        raise InstallerFailed(f"R ended with status {code} before installing anything")
    absent = {x[0] for x in _lines(out, "RC-MISSING") if x}
    for n in wanted:
        if n not in after:
            report.missing("r", n, f"no package of this name on CRAN ({R_REPOSITORY}) for this version of R" if n in absent
                           else "the installation failed; see the job's log")


def drop_replaced(lib: Path) -> None:
    """pip --target replaces a package's code but keeps the description of the version it replaced: only the newest one stands."""
    found: dict[str, list[Path]] = {}
    for p in lib.glob("*.dist-info"):
        if not p.is_symlink():
            found.setdefault(python_name(p.name.removesuffix(".dist-info").rsplit("-", 1)[0]), []).append(p)
    for paths in found.values():
        for p in sorted(paths, key=lambda p: p.stat().st_mtime_ns)[:-1]:
            shutil.rmtree(p)


def install_python(program: list[str], specs: list[str], lib: Path | None, env: dict[str, str], run: Runner, report: Report) -> None:
    by_name = {python_name(s): s for s in specs}

    def state() -> dict[str, str]:
        code, out = run([*program, "-c", _PY_STATE, json.dumps([list(by_name), str(lib or "")])], env)
        found = _lines(out, "RC-STATE")
        if code or not found:
            raise InstallerFailed("Python can't be started")
        versions, user_site = json.loads(found[0][0])
        report.libs["python"] = str(lib) if lib else user_site
        return versions

    before = state()
    pinned = {n for n, s in by_name.items() if s != _PYTHON_NAME.match(s)[0]}  # pip decides whether an installed version will do
    report.already["python"] = [s for n, s in by_name.items() if n in before and n not in pinned]
    wanted = {n: s for n, s in by_name.items() if n not in before or n in pinned}
    if not wanted:
        return
    where = ["--target", str(lib)] if lib else ["--user"]

    def pip(todo: dict[str, str]) -> tuple[int, str]:
        upgrade = ["--upgrade"] if lib and pinned & set(todo) else []  # --target keeps an older version otherwise
        code, out = run([*program, "-m", "pip", "install", "--no-input", "--disable-pip-version-check", *where, *upgrade, "--", *todo.values()], env)
        if code and "externally-managed-environment" in out:
            raise InstallerFailed("this Python is managed by the system and refuses user installs (PEP 668); use the isolated scope")
        if code and "No module named pip" in out:
            raise InstallerFailed("this Python has no pip")
        if code and _NETWORK.search(out):
            raise InstallerFailed("the Python package index can't be reached")
        return code, out

    # together first, so that their dependencies are chosen together; one by one only if one of them can't be installed
    failed: dict[str, str] = {}
    if pip(wanted)[0]:
        for n, s in wanted.items():
            code, out = pip({n: s}) if len(wanted) > 1 else (1, "")
            if code:
                failed[n] = out
    if lib:
        drop_replaced(lib)
    after = state()
    for n, s in wanted.items():
        if n in failed or n not in after:
            report.missing("python", s, "pip found no package that satisfies this on PyPI, or couldn't install it; see the job's log")
        else:
            report.installed["python"][n] = after[n]


# ---------- the job ----------


def _discovered(pkg: Package, report: Report) -> dict[str, list[str]]:
    """The missing packages a scan of the inputs names. Their names come from the authors' code, so they are checked as well."""
    missing = discovery.discover(pkg).missing_libraries
    out: dict[str, list[str]] = {"r": [], "python": []}
    for lang in out:
        for n in missing.get(lang, []):
            n = lint._PY_IMPORT_TO_DIST.get(n, lint._PY_IMPORT_TO_DIST.get(n.lower(), n)) if lang == "python" else n
            try:
                out[lang] += check_names(lang, [n])
            except ValueError:
                report.missing(lang, n, "not a valid package name")
    return out


def start(pkg: Package, *, r: list[str], python: list[str], scope: Scope | None = None, from_discovery: bool = False) -> Job:
    from . import original_code
    from .run import INSTALL_HINTS, find_program

    original_code.require_track(pkg)
    jobs.ensure_idle(pkg)
    report = Report(scope or settings().run_dependency_install_scope)
    found = _discovered(pkg, report) if from_discovery else {"r": [], "python": []}
    try:
        wanted = {"r": check_names("r", [*r, *found["r"]]), "python": check_names("python", [*python, *found["python"]])}
    except ValueError as e:
        raise invalid("schema_invalid", str(e))
    programs: dict[str, list[str]] = {}
    for lang, name in (("r", "Rscript"), ("python", "python3")):
        if wanted[lang]:
            program = find_program(name)
            if program is None:
                raise conflict("program_not_found", INSTALL_HINTS.get(name, f"{name} isn't installed, or ReproCrowd can't find it. Install it, then try again."),
                               {"program": name})
            programs[lang] = program
    libs = {lang: make_isolated_lib(pkg, lang) for lang in programs} if report.scope == "isolated" else {}

    jid = jobs.new_id(pkg)

    def worker(ctx: jobs.JobContext) -> tuple[JobStatus, int | None]:
        with tempfile.TemporaryDirectory(prefix="reprocrowd-deps-") as cwd:
            none = Path(cwd) / "none"
            env = jobs.job_env(base={k: v for k, v in childenv.for_script().items() if k != "PYTHONPATH"})
            env |= {"R_PROFILE_USER": str(none), "R_ENVIRON_USER": str(none), "PYTHONUNBUFFERED": "1"}  # also of the R processes R starts
            env = with_libs(env, {"r": libs["r"]} if "r" in libs else {})

            def run(argv: list[str], env: dict[str, str]) -> tuple[int, str]:
                if status := ctx.stop_status():
                    raise jobs.JobStopped(status)
                return _run(ctx, argv, cwd, env)

            if "r" in programs:
                install_r(programs["r"], wanted["r"], libs.get("r"), env, run, report)
            if "python" in programs:
                install_python(programs["python"], wanted["python"], libs.get("python"), env, run, report)
        return "succeeded", 0

    def guarded(ctx: jobs.JobContext) -> tuple[JobStatus, int | None]:
        try:
            return worker(ctx)
        except InstallerFailed as e:
            state["error"] = str(e)
            return "failed", 1

    state: dict[str, str] = {}

    def finish(job: Job) -> InstallDepsResult:
        if state.get("error"):
            job.error = state["error"]
        return report.result()

    return jobs.start_custom(pkg, jid=jid, type="install_deps", argv=[], stdin="", timeout_s=TIMEOUT_S, events_format="text", profile=None,
                             request={**wanted, "scope": report.scope, "from_discovery": from_discovery}, worker=guarded, finish=finish)


def _run(ctx: jobs.JobContext, argv: list[str], cwd: str, env: dict[str, str]) -> tuple[int, str]:
    """Run an installer's command, its output going to the job's log as it comes."""
    start = ctx.stdout.tell()
    with ctx.process(argv, cwd=cwd, env=env | {"PWD": cwd}, stdin=subprocess.DEVNULL, stdout=ctx.stdout, stderr=subprocess.STDOUT) as proc:
        while proc.poll() is None and not ctx.stop_status():
            try:
                proc.wait(timeout=min(0.2, max(0.01, ctx.remaining())))
            except subprocess.TimeoutExpired:
                pass
    if status := ctx.stop_status():
        raise jobs.JobStopped(status)
    with open(ctx.stdout.name, "rb") as log:
        log.seek(start)
        return proc.returncode, log.read().decode("utf-8", errors="replace")
