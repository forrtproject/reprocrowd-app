"""R and Python packages a package's scripts need (the authors' code, or a recreation's): where they live, and the job that installs them.

Scope ``isolated`` (the default): a library in the package folder, .reprocrowd/libs/{r,python}. It is bookkeeping, like jobs/:
never a resource, never in a snapshot or backup (snapshot.py), never archived; a run may read it but not write to it. Scope ``global``: the user's own libraries.

Installing needs the network, so it happens outside the sandbox, before any run, and never starts author code: R runs with
--vanilla and pip by itself, in an empty folder, and package names are checked before they become arguments.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Literal, Mapping, NamedTuple

from . import childenv, discovery, jobs, lint, sandbox
from .config import settings
from .errors import conflict, invalid
from .package import Package
from .schemas.jobs import InstallDepsResult, Job, JobStatus, UnavailableDependency

Language = Literal["r", "python"]
Scope = Literal["isolated", "global"]

FOLDER = ".reprocrowd"
LIBS: dict[str, str] = {"r": f"{FOLDER}/libs/r", "python": f"{FOLDER}/libs/python"}
R_REPOSITORY = "https://cloud.r-project.org"
R_FORGE = "https://R-Forge.R-project.org"
R_NAME = re.compile(r"[A-Za-z][A-Za-z0-9.]*[A-Za-z0-9]|[A-Za-z]")
R_VERSION = re.compile(r"[0-9]+(?:[.-][0-9]+)+")
#: owner/repo@commit: a full commit SHA, so what is installed is exactly what was reviewed.
GITHUB_SPEC = re.compile(r"([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100})@([0-9a-f]{40})")
PYTHON_SPEC = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?([<>=!~]=?[A-Za-z0-9.*,+_-]+)?")
_PYTHON_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
#: pip takes such names for local files.
_FILE_SUFFIXES = (".whl", ".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz", ".tar.xz", ".txz", ".tar.lzma", ".tlz", ".egg")
TIMEOUT_S = 3600
#: What an installer prints when it can't reach its index: nothing then follows about whether a package exists.
_NETWORK = re.compile(r"NewConnectionError|Failed to establish a new connection|Temporary failure in name resolution|nodename nor servname|"
                      r"NameResolutionError|ConnectTimeoutError|Could not fetch URL|ProxyError|Network is unreachable|"
                      r"error sending request|dns error")  # the last two: uv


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


def github_source(description: str) -> str | None:
    """owner/repo@commit of an R package installed from GitHub (the Remote* fields that this installer and remotes write), else None:
    also when they don't name a repository and a full commit SHA."""
    if _field(description, "RemoteType") != "github":
        return None
    owner, repo, sha = (_field(description, f) for f in ("RemoteUsername", "RemoteRepo", "RemoteSha"))
    spec = f"{owner}/{repo}@{sha}"
    return spec if owner and repo and sha and GITHUB_SPEC.fullmatch(spec) else None


def library_github_sources(folder: Path) -> dict[str, str]:
    """name → owner/repo@commit of the R packages in a library folder that were installed from GitHub. Starts nothing."""
    out: dict[str, str] = {}
    for p in sorted(folder.glob("*/DESCRIPTION")):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if (name := _field(text, "Package")) and (src := github_source(text)):
            out[name] = src
    return out


def with_libs(env: Mapping[str, str], libs: Mapping[str, Path]) -> dict[str, str]:
    """``env`` with the isolated libraries ahead of the others. R: R_LIBS, which R searches before R_LIBS_USER, so that the user's
    default library stays in place."""
    out = dict(env)
    for lang, name in (("r", "R_LIBS"), ("python", "PYTHONPATH")):
        if lang in libs:
            out[name] = os.pathsep.join(p for p in (str(libs[lang]), out.get(name, "")) if p)
    return out


def run_env(env: Mapping[str, str], libs: Mapping[str, Path]) -> dict[str, str]:
    """A run's environment with the package's isolated libraries. R: after the empty scratch library a script may install into
    (the first entry of R_LIBS) and ahead of the user's and the system's. Python: on PYTHONPATH."""
    out = dict(env)
    if "r" in libs:
        scratch_lib, _, rest = out.get("R_LIBS", "").partition(os.pathsep)
        out["R_LIBS"] = os.pathsep.join(p for p in (scratch_lib, str(libs["r"]), rest) if p)
        out["R_LIBS_USER"] = os.pathsep.join(p for p in (str(libs["r"]), out.get("R_LIBS_USER", "")) if p)
    if "python" in libs:
        out["PYTHONPATH"] = os.pathsep.join(p for p in (str(libs["python"]), out.get("PYTHONPATH", "")) if p)
    return out


# ---------- names ----------


def python_name(spec: str) -> str:
    """The distribution a requirement names, normalized (PEP 503)."""
    match = _PYTHON_NAME.match(spec)
    if match is None:
        return re.sub(r"[-_.]+", "-", spec).lower()
    return re.sub(r"[-_.]+", "-", match[0]).lower()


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


def check_r_specs(cran: list[str], forge: list[str]) -> tuple[list[str], list[str]]:
    """Validate CRAN names and Archive pins together with R-Forge names, one source per package."""
    forge = check_names("r", forge)
    seen = set(forge)
    cran = list(dict.fromkeys(cran))
    for spec in cran:
        name, at, version = spec.partition("@")
        check_names("r", [name])
        if at and not R_VERSION.fullmatch(version):
            raise ValueError(f"not an R package version pin (name@version): {spec!r}")
        if name in seen:
            raise ValueError(f"conflicting sources or versions for R package {name!r}")
        seen.add(name)
    return cran, forge


def check_github_specs(specs: list[str]) -> list[str]:
    """GitHub R package specs (owner/repo@<full commit SHA>) without repetitions; ValueError for anything else, or for two commits of one repository."""
    first: dict[str, str] = {}
    for s in specs:
        m = GITHUB_SPEC.fullmatch(s)
        if not m or m[2] in (".", ".."):
            raise ValueError(f"not a GitHub R package pinned to a commit (owner/repo@<40-character commit SHA>): {s!r}")
        repo = f"{m[1]}/{m[2]}".lower()
        if first.setdefault(repo, s).rsplit("@", 1)[1] != m[3]:
            raise ValueError(f"two commits of {m[1]}/{m[2]}: {first[repo]!r} and {s!r}")
    return list(first.values())


# ---------- the installers ----------

#: run(argv, env) → (exit code, output); every command of an install job goes through it.
Runner = Callable[[list[str], dict[str, str]], tuple[int, str]]

_R_STATE = """
for (p in commandArgs(TRUE)) {
  d <- suppressWarnings(utils::packageDescription(p))
  if (is.list(d)) cat("\\nRC-VERSION", p, d$Version, dirname(find.package(p)), sep = "\\t")
}
cat("\\n")
"""
_R_SETUP = r"""
options(repos = c(CRAN = repos), install.packages.compile.from.source = "never", timeout = 600, Ncpus = max(1L, parallel::detectCores(logical = FALSE), na.rm = TRUE))
if (!nzchar(lib)) {
  lib <- .libPaths()[[1]]
  if (file.access(lib, 2) != 0) {
    lib <- path.expand(strsplit(Sys.getenv("R_LIBS_USER"), .Platform$path.sep, fixed = TRUE)[[1]][[1]])
    dir.create(lib, recursive = TRUE, showWarnings = FALSE)
  }
}
cat("\nRC-LIB\t", lib, "\n", sep = "")
.libPaths(c(lib, .libPaths()))
protect_packages <- function(names) {
  if (length(names)) options(available_packages_filters = list(add = TRUE, function(db) db[!rownames(db) %in% names, , drop = FALSE]))
}
"""
_R_INSTALL = r"""
args <- commandArgs(TRUE)
repos <- args[[1]]
lib <- args[[2]]
reserved <- strsplit(args[[3]], ",", fixed = TRUE)[[1]]
wanted <- args[-(1:3)]
""" + _R_SETUP + r"""
index <- rownames(available.packages(repos = repos))
if (!length(index)) { cat("\nRC-NOINDEX\n"); quit(status = 3) }
for (p in setdiff(wanted, index)) cat("RC-MISSING\t", p, "\n", sep = "")
found <- intersect(wanted, index)
protect_packages(reserved)
if (length(found)) install.packages(found, lib = lib, repos = repos, Ncpus = getOption("Ncpus", 1L))
"""
# Download and inspect all explicit sources so dependency order and source conflicts are known before installing;
# deps_of() maps package -> minimum version ("" if none) of Depends, Imports and LinkingTo (invalid minimum is an error);
# GitHub packages stamp Remote* fields matching remotes::install_github so runs can record the commit.
_R_INSTALL_SOURCES = r"""
args <- commandArgs(TRUE)
repos <- args[[1]]
lib <- args[[2]]
forge <- args[[3]]
cran <- strsplit(args[[4]], ",", fixed = TRUE)[[1]]
specs <- args[-(1:4)]
""" + _R_SETUP + r"""
record <- function(tag, ...) cat("\n", paste(tag, ..., sep = "\t"), "\n", sep = "")
fail <- function(spec, why) record("RC-SOURCE-FAIL", spec, gsub("[\t\r\n]+", " ", why))
base_pkgs <- rownames(installed.packages(priority = "base"))
deps_of <- function(dcf) {
  out <- character(0)
  for (field in intersect(c("Depends", "Imports", "LinkingTo"), colnames(dcf))) {
    if (is.na(dcf[1, field])) next
    for (x in trimws(strsplit(dcf[1, field], ",", fixed = TRUE)[[1]])) {
      name <- trimws(sub("[[:space:]]*[(].*$", "", x))
      if (!nzchar(name) || name == "R") next
      min <- if (grepl(">=", x, fixed = TRUE)) trimws(sub("[)].*$", "", sub("^.*>=", "", x))) else ""
      if (nzchar(min)) package_version(min)
      out[[name]] <- min
    }
  }
  out
}
version_in <- function(name, where = .libPaths()) tryCatch(utils::packageVersion(name, lib.loc = where), error = function(e) NULL)
has <- function(name, min) { v <- version_in(name); !is.null(v) && (!nzchar(min) || v >= package_version(min)) }
forge_contrib <- utils::contrib.url(forge, type = "source")
forge_index <- NULL
declared <- sub("@.*$", "", sub("^[^:]+:", "", specs[!startsWith(specs, "github:")]))
reserved <- declared
src <- list()
for (spec in specs) tryCatch({
  source <- sub(":.*$", "", spec)
  parts <- strsplit(sub("^[^:]+:", "", spec), "@", fixed = TRUE)[[1]]
  name <- parts[[1]]
  if (source == "github") {
    url <- paste0("https://api.github.com/repos/", name, "/tarball/", parts[[2]])
  } else if (source == "archive") {
    version <- parts[[2]]
    url <- paste0(repos, "/src/contrib/Archive/", name, "/", name, "_", version, ".tar.gz")
  } else {
    if (is.null(forge_index)) forge_index <- available.packages(contriburl = forge_contrib, type = "source")
    if (!nrow(forge_index)) stop("the R-Forge source index can't be read")
    if (!name %in% rownames(forge_index)) stop("no package of this name on R-Forge for this version of R")
    version <- forge_index[name, "Version"]
    package_version(version)
    url <- paste0(forge_contrib, "/", name, "_", version, ".tar.gz")
  }
  tf <- tempfile(fileext = ".tar.gz")
  td <- tempfile("rpkg-")
  dir.create(td)
  if (utils::download.file(url, tf, mode = "wb", quiet = TRUE) != 0) stop("the download failed: ", url)
  if (utils::untar(tf, exdir = td) != 0) stop("the archive can't be unpacked: ", url)
  dirs <- list.dirs(td, full.names = TRUE, recursive = FALSE)
  if (length(dirs) != 1 || !file.exists(file.path(dirs[[1]], "DESCRIPTION")))
    stop("the archive has no R package at its root (no DESCRIPTION file)")
  dcf <- read.dcf(file.path(dirs[[1]], "DESCRIPTION"))
  if (!all(c("Package", "Version") %in% colnames(dcf))) stop("the DESCRIPTION file names no Package or Version")
  pkg <- dcf[1, "Package"]
  if (!grepl("^[A-Za-z]([A-Za-z0-9.]*[A-Za-z0-9])?$", pkg)) stop("invalid Package in DESCRIPTION")
  if (source == "github") {
    reserved <- union(reserved, pkg)
    record("RC-GITHUB-PACKAGE", spec, pkg)
    repo <- strsplit(name, "/", fixed = TRUE)[[1]]
    dcf <- dcf[, !(colnames(dcf) %in% c("RemoteType", "RemoteHost", "RemoteUsername", "RemoteRepo", "RemoteRef", "RemoteSha", "RemoteSubdir")), drop = FALSE]
    dcf <- cbind(dcf, RemoteType = "github", RemoteHost = "api.github.com", RemoteUsername = repo[[1]], RemoteRepo = repo[[2]],
                 RemoteRef = parts[[2]], RemoteSha = parts[[2]])
    write.dcf(dcf, file.path(dirs[[1]], "DESCRIPTION"))
  } else if (pkg != name || dcf[1, "Version"] != version) {
    stop("the archive does not contain ", name, " version ", version)
  }
  package_version(dcf[1, "Version"])
  src[[spec]] <- list(dir = dirs[[1]], pkg = pkg, version = unname(dcf[1, "Version"]), deps = deps_of(dcf),
                      sha = if (source == "github") parts[[2]])
}, error = function(e) fail(spec, paste("can't be read:", conditionMessage(e))))
pkg_names <- vapply(src, function(s) s$pkg, "")
for (sp in names(src)) {
  pkg <- src[[sp]]$pkg
  if (pkg %in% cran) {
    fail(sp, paste("the R package", pkg, "is also requested from CRAN in this job"))
  } else if (sum(pkg_names == pkg) > 1L || (startsWith(sp, "github:") && pkg %in% declared)) {
    fail(sp, paste("another requested source is also the R package", pkg))
  } else next
  src[[sp]] <- NULL
}
reserved <- setdiff(reserved, cran)
protect_packages(reserved)
Sys.setenv(R_LIBS = paste(.libPaths(), collapse = .Platform$path.sep))
r_bin <- file.path(R.home("bin"), "R")
done <- character(0)
todo <- names(src)
repeat {
  ready <- Filter(function(sp) all(intersect(names(src[[sp]]$deps), reserved) %in% done), todo)
  if (!length(ready)) break
  for (sp in ready) {
    todo <- setdiff(todo, sp)
    s <- src[[sp]]
    tryCatch({
      lacks <- function(n) !(n %in% base_pkgs) && !has(n, s$deps[[n]])
      needed <- setdiff(Filter(lacks, names(s$deps)), reserved)
      if (length(needed)) utils::install.packages(needed, lib = lib, repos = repos, Ncpus = getOption("Ncpus", 1L))
      lacking <- Filter(lacks, names(s$deps))
      if (length(lacking)) stop(paste0("needs ", paste(sprintf("%s%s", lacking, ifelse(nzchar(s$deps[lacking]), paste0(" (>= ", s$deps[lacking], ")"), "")), collapse = ", "),
                                       ", which can't be installed"))
      old <- suppressWarnings(utils::packageDescription(s$pkg, lib.loc = lib))
      had <- is.list(old) && identical(old$Version, s$version) && identical(old$RemoteSha, s$sha)
      out <- suppressWarnings(system2(r_bin, c("CMD", "INSTALL", "-l", shQuote(lib), shQuote(s$dir)), stdout = TRUE, stderr = TRUE))
      cat(paste0("  | ", out), sep = "\n")
      status <- if (is.null(attr(out, "status"))) 0L else attr(out, "status")
      if (status != 0) stop(paste("R CMD INSTALL ended with status", status))
      v <- suppressWarnings(utils::packageDescription(s$pkg, lib.loc = lib, fields = "Version"))
      if (!identical(v, s$version)) stop(paste("after the installation,", lib, "doesn't have", s$pkg, s$version))
      if (had) record("RC-SOURCE-HAD", sp)
      record("RC-SOURCE-OK", sp, s$pkg, v)
      done <- c(done, s$pkg)
    }, error = function(e) fail(sp, conditionMessage(e)))
  }
}
for (sp in todo) fail(sp, paste("requested dependencies weren't installed:", paste(setdiff(intersect(names(src[[sp]]$deps), reserved), done), collapse = ", ")))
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
    github: dict[str, str] = field(default_factory=dict)

    def missing(self, language: Language, package: str, reason: str) -> None:
        self.unavailable.append(UnavailableDependency(language=language, package=package, reason=reason))

    @property
    def nothing_installed(self) -> bool:
        """Packages were needed, and this job added none of them."""
        return bool(self.unavailable) and not any(self.installed.values())

    def result(self) -> InstallDepsResult:
        return InstallDepsResult(scope=self.scope, r_lib_path=self.libs["r"], python_lib_path=self.libs["python"], installed=self.installed,
                                 already_installed=self.already, unavailable=self.unavailable, r_github=self.github)


def install_r(program: list[str], names: list[str], lib: Path | None, env: dict[str, str], run: Runner, report: Report,
              reserved: set[str]) -> None:
    found: dict[str, str] = {}  # package → the library it is in

    def state() -> dict[str, str]:
        code, out = run([*program, "--vanilla", "-e", _R_STATE, *names], env)
        if code:
            raise InstallerFailed("R can't be started")
        rows = [x for x in _lines(out, "RC-VERSION") if len(x) in (2, 3)]
        found.update({x[0]: x[2] for x in rows if len(x) == 3})
        return {x[0]: x[1] for x in rows}

    if lib:
        report.libs["r"] = str(lib)
    before = state()
    report.already["r"] += [n for n in names if n in before]
    wanted = [n for n in names if n not in before]
    if not wanted:
        # Nothing to install: the library is where the packages already are (the first one's, if they are spread out).
        report.libs["r"] = report.libs["r"] or next((found[n] for n in names if n in found), None)
        return
    code, out = run([*program, "--vanilla", "-e", _R_INSTALL, R_REPOSITORY, str(lib or ""), ",".join(sorted(reserved)), *wanted], env)
    report.libs["r"] = next((x[0] for x in _lines(out, "RC-LIB") if x), report.libs["r"])
    after = state()
    report.installed["r"].update({n: after[n] for n in wanted if n in after})
    if _lines(out, "RC-NOINDEX"):
        raise InstallerFailed(f"the package index of {R_REPOSITORY} can't be read")
    if not _lines(out, "RC-LIB"):
        raise InstallerFailed(f"R ended with status {code} before installing anything")
    absent = {x[0] for x in _lines(out, "RC-MISSING") if x}
    for n in wanted:
        if n not in after:
            report.missing("r", n, f"no package of this name on CRAN ({R_REPOSITORY}) for this version of R" if n in absent
                           else "the installation failed; see the job's log")


def install_r_sources(program: list[str], specs: list[str], lib: Path | None, env: dict[str, str], run: Runner, report: Report,
                      cran: list[str]) -> tuple[set[str], bool]:
    """Return the reserved package names and whether any GitHub package name is unknown."""
    code, out = run([*program, "--vanilla", "-e", _R_INSTALL_SOURCES, R_REPOSITORY, str(lib or ""), R_FORGE, ",".join(cran), *specs], env)
    report.libs["r"] = next((x[0] for x in _lines(out, "RC-LIB") if x), report.libs["r"])
    if not _lines(out, "RC-LIB"):
        raise InstallerFailed(f"R ended with status {code} before installing R packages from source")
    ok = {x[0]: (x[1], x[2]) for x in _lines(out, "RC-SOURCE-OK") if len(x) == 3}
    had = {x[0] for x in _lines(out, "RC-SOURCE-HAD") if x}  # built again, but the library had this version (and commit) before
    failed = {x[0]: x[1] for x in _lines(out, "RC-SOURCE-FAIL") if len(x) >= 2}
    github_names = {x[0]: x[1] for x in _lines(out, "RC-GITHUB-PACKAGE") if len(x) == 2}
    reserved = set(github_names.values()) - set(cran)
    unidentified_github = any(spec.startswith("github:") and spec not in github_names for spec in specs)
    for spec in specs:
        source, request = spec.split(":", 1)
        if source != "github":
            reserved.add(request.partition("@")[0])  # also when R exited before reporting the reserved names
        if spec in failed or spec not in ok:
            report.missing("r", request, failed.get(spec) or f"the installer ended (status {code}) before this package; see the job's log")
        else:
            name, version = ok[spec]
            if spec in had:
                report.already["r"].append(name)
            else:
                report.installed["r"][name] = version
            if source == "github":
                report.github[name] = request
    return reserved, unidentified_github


def drop_replaced(lib: Path) -> None:
    """pip --target replaces a package's code but keeps the description of the version it replaced: only the newest one stands."""
    try:
        from packaging.version import InvalidVersion, Version
    except ImportError:
        InvalidVersion = ValueError
        Version = None

    def _key(p: Path) -> tuple[int, object, int]:
        ver_str = p.name.removesuffix(".dist-info").rsplit("-", 1)[-1]
        if Version is not None:
            try:
                return (1, Version(ver_str), p.stat().st_mtime_ns)
            except InvalidVersion:
                pass
        return (0, (), p.stat().st_mtime_ns)

    found: dict[str, list[Path]] = {}
    for p in lib.glob("*.dist-info"):
        if not p.is_symlink():
            stem = p.name.removesuffix(".dist-info").rsplit("-", 1)[0]
            if not _PYTHON_NAME.match(stem):
                continue
            found.setdefault(python_name(stem), []).append(p)
    for paths in found.values():
        for p in sorted(paths, key=_key)[:-1]:
            shutil.rmtree(p)


def python_installer(program: list[str], lib: Path | None, env: dict[str, str], run: Runner) -> list[str]:
    """The command, up to its package arguments, that installs packages for ``program``: its own pip. A Python without one (such
    as a Linux distribution's, whose pip is a separate package) gets one lent: ReproCrowd's own Python's pip, which installs for
    another interpreter (``pip --python``), or else, for the isolated library, uv's. Either picks the packages for ``program``."""
    if not run([*program, "-m", "pip", "--version"], env)[0]:
        return [*program, "-m", "pip", "install", "--no-input", "--disable-pip-version-check"]
    code, out = run([*program, "-c", "print('\\nRC-EXE\\t' + __import__('sys').executable)"], env)
    exe = next((x[0] for x in _lines(out, "RC-EXE") if x and x[0]), None)
    if code or not exe:
        raise InstallerFailed("Python can't be started")
    lent = [sys.executable, "-m", "pip"]
    if not run([*lent, "--version"], env)[0]:
        return [*lent, "--python", exe, "install", "--no-input", "--disable-pip-version-check"]
    uv = shutil.which("uv")
    if lib and uv:
        return [uv, "pip", "install", "--python", exe]
    # uv can lend one only to the isolated library (it has no --user); without uv, no scope helps
    raise InstallerFailed("this Python has no pip, and ReproCrowd has none to lend it" + ("; use the isolated scope" if uv else ""))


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
    installer = python_installer(program, lib, env, run)

    def pip(todo: dict[str, str]) -> tuple[int, str]:
        upgrade = ["--upgrade"] if lib and pinned & set(todo) else []  # --target keeps an older version otherwise
        code, out = run([*installer, *where, *upgrade, "--", *todo.values()], env)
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
        elif before.get(n) == after[n]:
            report.already["python"].append(s)  # the pin was met before
        else:
            report.installed["python"][n] = after[n]


# ---------- the job ----------


def _installer_env(cwd: str, libs: Mapping[str, Path]) -> dict[str, str]:
    """The environment of the installers and of their checks: the user's own R start-up files left out, the isolated R library first."""
    none = Path(cwd) / "none"
    env = jobs.job_env(base={k: v for k, v in childenv.for_script().items() if k != "PYTHONPATH"})
    env |= {"R_PROFILE_USER": str(none), "R_ENVIRON_USER": str(none), "PYTHONUNBUFFERED": "1"}  # also of the R processes R starts
    return with_libs(env, {"r": libs["r"]} if "r" in libs else {})


def _installed(pkg: Package, names: Mapping[str, list[str]], programs: Mapping[str, list[str]]) -> dict[str, set[str] | None]:
    """Which of ``names`` are installed where a run looks (the isolated library first), asked as the installers ask it, so a check
    and the job that follows can't disagree. None for a language whose program couldn't say."""
    libs = isolated_libs(pkg)
    out: dict[str, set[str] | None] = {}
    todo = [(lang, program) for lang, program in programs.items() if names.get(lang)]
    if not todo:
        return out
    with tempfile.TemporaryDirectory(prefix="reprocrowd-deps-") as cwd:
        env = _installer_env(cwd, libs)

        def check_one(lang: str, program: list[str]) -> tuple[str, set[str] | None]:
            argv = ([*program, "--vanilla", "-e", _R_STATE, *names[lang]] if lang == "r" else
                    [*program, "-c", _PY_STATE, json.dumps([names[lang], str(libs.get("python", ""))])])
            code, text = _check(argv, cwd, env)
            if code:
                return lang, None
            if lang == "r":
                return lang, {x[0] for x in _lines(text, "RC-VERSION") if x}
            found = _lines(text, "RC-STATE")
            return lang, set(json.loads(found[0][0])[0]) if found else None

        if len(todo) == 1:
            lang, found = check_one(*todo[0])
            out[lang] = found
        else:
            with ThreadPoolExecutor(max_workers=len(todo)) as pool:
                futs = [pool.submit(check_one, lang, program) for lang, program in todo]
                for fut in futs:
                    lang, found = fut.result()
                    out[lang] = found
    return out


def _check(argv: list[str], cwd: str, env: dict[str, str]) -> tuple[int, str]:
    """Run an installer's state check (no job, no network): its exit code and output."""
    try:
        r = sandbox.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, env=env, cwd=cwd, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return r.returncode, r.stdout


def _recreation_scan(pkg: Package) -> tuple[dict[str, list[str]], dict[str, list[str]], set[str]]:
    """A recreation's packages: those its scripts load and those its install.R / requirements.txt declare (Python as distributions),
    the ones of them not installed, and the programs found. Only names are read from those files: they are never run."""
    from .run import find_program

    rep = lint.check_package(pkg)
    dist = lambda n: python_name(lint._PY_IMPORT_TO_DIST.get(n, lint._PY_IMPORT_TO_DIST.get(n.lower(), n)))  # noqa: E731
    detected = {"r": sorted({*rep.detected_libraries.get("r", []), *rep.declared_libraries.get("r", [])}),
                "python": sorted({*map(dist, rep.detected_libraries.get("python", [])), *map(python_name, rep.declared_libraries.get("python", []))})}
    programs = {lang: program for lang, name in (("r", "Rscript"), ("python", "python3")) if (program := find_program(name)) is not None}
    valid = {}
    for lang, names in detected.items():
        valid[lang] = []
        for n in names:
            try:
                valid[lang] += check_names(lang, [n])
            except ValueError:
                pass  # listed as invalid by _discovered
    have = _installed(pkg, valid, programs)
    missing = {lang: [n for n in detected[lang] if have.get(lang) is None or n not in (have[lang] or set())] for lang in detected}
    return detected, missing, {name for lang, name in (("r", "Rscript"), ("python", "python3")) if lang in programs}


def _discovered(pkg: Package, report: Report) -> dict[str, list[str]]:
    """The missing packages the scripts need: in original code, those a scan of the inputs names; in a recreation, those its scripts
    load or its install.R / requirements.txt declare. Their names come from code, so they are checked as well. Without the
    language's runtime nothing can say which are missing: each is listed as unavailable, with the reason."""
    if pkg.load().reprocrowd.track == "original_code":
        found = discovery.discover(pkg)
        detected, missing, available = found.detected_libraries, found.missing_libraries, {r.name for r in found.runtimes if r.available}
        from .original_code import load_spec

        if spec := load_spec(pkg):
            for lang, names in discovery.missing_for_run(pkg, spec).items():
                missing[lang] = sorted(set(missing[lang]) | set(names))
    else:
        detected, missing, available = _recreation_scan(pkg)
    out: dict[str, list[str]] = {"r": [], "python": []}
    for lang, program in (("r", "Rscript"), ("python", "python3")):
        absent = program not in available
        for n in detected.get(lang, []) if absent else missing.get(lang, []):
            n = lint._PY_IMPORT_TO_DIST.get(n, lint._PY_IMPORT_TO_DIST.get(n.lower(), n)) if lang == "python" else n
            try:
                names = check_names(lang, [n])
            except ValueError:
                report.missing(lang, n, "not a valid package name")
                continue
            if absent:
                name = python_name(names[0]) if lang == "python" else names[0]
                if name not in out[lang]:  # two imports of one distribution are listed once
                    report.missing(lang, name, f"{program} isn't installed, or ReproCrowd can't find it")
                    out[lang].append(name)
            else:
                out[lang] += [x for x in names if x not in out[lang]]
        if absent:
            out[lang] = []  # nothing to install without the runtime
    return out


class Missing(NamedTuple):
    install: dict[str, list[str]]  # language → names: what an install job with ``from_discovery`` would install now
    unavailable: list[UnavailableDependency]  # what it couldn't, and why (no runtime, not a valid name)


def missing(pkg: Package) -> Missing:
    """The packages the scripts need that aren't installed where runs look. Starts no job and needs no network."""
    report = Report(settings().run_dependency_install_scope)
    return Missing(_discovered(pkg, report), report.unavailable)


def start(pkg: Package, *, r: list[str], python: list[str], r_forge: list[str] | None = None,
          r_github: list[str] | None = None, allow_github: bool = False,
          scope: Scope | None = None, from_discovery: bool = False) -> Job:
    from .run import INSTALL_HINTS, find_program

    jobs.ensure_idle(pkg)
    report = Report(scope or settings().run_dependency_install_scope)
    found = _discovered(pkg, report) if from_discovery else {"r": [], "python": []}
    gh_specs = r_github or []
    if gh_specs and not allow_github:
        raise invalid("schema_invalid", "r_github requires allow_github=true (review each GitHub repository for untrusted code before opting in)")
    try:
        checked_r, checked_forge = check_r_specs(r, r_forge or [])
        wanted_python = check_names("python", [*python, *found["python"]])
        checked_gh = check_github_specs(gh_specs)
    except ValueError as e:
        raise invalid("schema_invalid", str(e))
    cran = [spec for spec in checked_r if "@" not in spec]
    pins = [spec for spec in checked_r if "@" in spec]
    requested_r = {spec.partition("@")[0] for spec in checked_r} | set(checked_forge)
    discovered_r = [name for name in dict.fromkeys(found["r"]) if name not in requested_r]
    sources = [*(f"archive:{spec}" for spec in pins), *(f"forge:{name}" for name in checked_forge), *(f"github:{spec}" for spec in checked_gh)]
    wanted = {"r": [*checked_r, *discovered_r], "python": wanted_python}
    programs: dict[str, list[str]] = {}
    for lang, name in (("r", "Rscript"), ("python", "python3")):
        if wanted[lang] or (lang == "r" and sources):
            program = find_program(name)
            if program is None:
                raise conflict("program_not_found", INSTALL_HINTS.get(name, f"{name} isn't installed, or ReproCrowd can't find it. Install it, then try again."),
                               {"program": name})
            programs[lang] = program
    libs = {lang: make_isolated_lib(pkg, lang) for lang in programs} if report.scope == "isolated" else {}

    jid = jobs.new_id(pkg)

    def worker(ctx: jobs.JobContext) -> tuple[JobStatus, int | None]:
        with tempfile.TemporaryDirectory(prefix="reprocrowd-deps-") as cwd:
            env = _installer_env(cwd, libs)

            def make_runner(sub_ctx: jobs.JobContext, sub_cwd: str) -> Runner:
                def run(argv: list[str], run_env_map: dict[str, str]) -> tuple[int, str]:
                    if status := sub_ctx.stop_status():
                        raise jobs.JobStopped(status)
                    if sub_ctx.aborted():
                        raise jobs.JobAborted()
                    return _run(sub_ctx, argv, sub_cwd, run_env_map)
                return run

            def run_r(sub_ctx: jobs.JobContext, sub_cwd: str, target: Report) -> None:
                run = make_runner(sub_ctx, sub_cwd)
                reserved, unidentified_github = set(), False
                if sources:
                    reserved, unidentified_github = install_r_sources(programs["r"], sources, libs.get("r"), env, run, target, cran)
                discovered = [name for name in discovered_r if name not in reserved]
                if unidentified_github:
                    for name in discovered:
                        target.missing("r", name, "discovery install deferred because a requested GitHub package name could not be read")
                    discovered = []
                names = [*cran, *discovered]
                if names:
                    install_r(programs["r"], names, libs.get("r"), env, run, target, reserved)

            def run_python(sub_ctx: jobs.JobContext, sub_cwd: str, target: Report) -> None:
                install_python(programs["python"], wanted["python"], libs.get("python"), env, make_runner(sub_ctx, sub_cwd), target)

            if "r" in programs and "python" in programs:
                r_dir, py_dir = Path(cwd) / "r", Path(cwd) / "python"
                r_dir.mkdir()
                py_dir.mkdir()
                locked_out = _LockedWriter(ctx.stdout)
                abort = threading.Event()
                ctx_r = ctx.sub(stdout=locked_out, abort=abort)
                ctx_py = ctx.sub(stdout=locked_out, abort=abort)
                r_report = Report(report.scope)
                py_report = Report(report.scope)

                def guarded_branch(fn, sub_ctx: jobs.JobContext, sibling_ctx: jobs.JobContext, sub_cwd: str, target: Report) -> None:
                    try:
                        fn(sub_ctx, sub_cwd, target)
                    except jobs.JobAborted:
                        return
                    except BaseException:
                        abort.set()
                        sibling_ctx.cancel_processes()
                        raise

                err_r = err_py = None
                try:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        fut_r = pool.submit(guarded_branch, run_r, ctx_r, ctx_py, str(r_dir), r_report)
                        fut_py = pool.submit(guarded_branch, run_python, ctx_py, ctx_r, str(py_dir), py_report)
                        try:
                            fut_r.result()
                        except BaseException as e:
                            err_r = e
                        try:
                            fut_py.result()
                        except BaseException as e:
                            err_py = e
                finally:
                    _merge_report(report, r_report, "r")
                    _merge_report(report, py_report, "python")
                if err_r is not None:
                    raise err_r
                if err_py is not None:
                    raise err_py
            elif "r" in programs:
                run_r(ctx, cwd, report)
            elif "python" in programs:
                run_python(ctx, cwd, report)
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
        elif job.status == "succeeded" and report.nothing_installed:
            job.status = "failed"  # the exit code stays 0: the installer did its work (see installer_worked)
            job.error = f"no package was installed; could not install {', '.join(u.package for u in report.unavailable)}"
        return report.result()

    req_meta: dict[str, object] = {**wanted, "scope": report.scope, "from_discovery": from_discovery}
    if checked_forge:
        req_meta["r_forge"] = checked_forge
    if checked_gh:
        req_meta |= {"r_github": checked_gh, "allow_github": True}
    return jobs.start_custom(pkg, jid=jid, type="install_deps", argv=[], stdin="", timeout_s=TIMEOUT_S, events_format="text", profile=None,
                             request=req_meta, worker=guarded, finish=finish)


def installer_worked(job: Job) -> bool:
    """Whether an ended install job tried every package, even if it could install none of them (a failed job with exit code 0).
    False when it was stopped or the installer itself couldn't work: then nothing follows about the packages."""
    return job.status == "succeeded" or (job.status == "failed" and job.exit_code == 0 and isinstance(job.result, InstallDepsResult))


class _LockedWriter:
    """Thread-safe write proxy around a job's log stream for concurrent R/Python installation."""

    def __init__(self, stream):
        self._stream = stream
        self._lock = threading.Lock()
        self.name = getattr(stream, "name", None)

    def write(self, data: bytes) -> int:
        with self._lock:
            return self._stream.write(data)

    def flush(self) -> None:
        with self._lock:
            if hasattr(self._stream, "flush"):
                self._stream.flush()


def _merge_report(dest: Report, src: Report, lang: Language) -> None:
    if src.libs[lang] is not None:
        dest.libs[lang] = src.libs[lang]
    dest.installed[lang].update(src.installed[lang])
    dest.already[lang].extend(src.already[lang])
    dest.unavailable.extend(src.unavailable)
    if lang == "r":
        dest.github.update(src.github)


def _run(ctx: jobs.JobContext, argv: list[str], cwd: str, env: dict[str, str]) -> tuple[int, str]:
    """Run an installer's command, streaming its output to the job's log while capturing only its own output."""
    chunks: list[bytes] = []

    def drain(pipe) -> None:
        read = getattr(pipe, "read1", pipe.read)
        try:
            for chunk in iter(lambda: read(4096), b""):
                chunks.append(chunk)
                ctx.stdout.write(chunk)
        finally:
            pipe.close()

    with ctx.process(argv, cwd=cwd, env=env | {"PWD": cwd}, stdin=subprocess.DEVNULL,
                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
        reader = threading.Thread(target=drain, args=(proc.stdout,), daemon=True)
        reader.start()
        while proc.poll() is None and not ctx.stop_status() and not ctx.aborted():
            try:
                proc.wait(timeout=min(0.2, max(0.01, ctx.remaining())))
            except subprocess.TimeoutExpired:
                pass
    reader.join(timeout=5)
    if status := ctx.stop_status():
        raise jobs.JobStopped(status)
    if ctx.aborted():
        raise jobs.JobAborted()
    return proc.returncode, b"".join(chunks).decode("utf-8", errors="replace")
