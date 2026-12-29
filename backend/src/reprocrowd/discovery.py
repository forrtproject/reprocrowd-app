"""What the Computational check finds in the inputs: a static, read-only scan of the used inputs.

No author code is run. The only programs started are the runtimes themselves, to ask which packages are installed: away from
the package folder, and without reading startup files (an author's .Rprofile or sitecustomize.py would be code).
"""
from __future__ import annotations

import ast
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Protocol

from pydantic import ValidationError

from . import childenv, code_dag, jobs, lint, original_code, repairs, sandbox
from .inputs import guess_role
from .original_code import bundle_fingerprint, used_inputs
from .package import Package
from .portability import R_READS, NotPathOnly, Token, r_calls, code_chunks, r_tokens
from .schemas.original_code import Blocker, DiscoveryEdge, DiscoveryHazard, DiscoveryReport, EntrypointSpec, OriginalCodeSpec, RuntimeProbe

RUNNERS = {".r": "r_script", ".rmd": "r_markdown", ".qmd": "quarto", ".py": "python_script", ".ipynb": "jupyter", ".do": "stata_do"}
RUNTIMES = {"r_script": ["Rscript"], "r_markdown": ["Rscript", "pandoc"], "quarto": ["quarto"], "python_script": ["python3"],
            "jupyter": ["jupyter"], "stata_do": ["stata"]}
# Non-native script suffixes also inspected by the Descriptive check.
UNSUPPORTED = {".sas", ".sps", ".m", ".jl"}
UNSUPPORTED_OTHER = {".sh", ".bash", ".pl", ".rb", ".java", ".scala", ".go", ".rs", ".f90"}
METADATA_NAMES = {"description", "namespace", "requirements.txt", "environment.yml", "environment.yaml", "pyproject.toml", "pipfile", "setup.py",
                  "renv.lock", "makefile", "dockerfile", "snakefile", "_quarto.yml", ".here"}
SUPPORT = {".rproj", ".ado", ".stan", ".sql", ".c", ".cpp", ".h", ".mk", ".smk", ".nf", ".wdl"}
VENDORED = {"renv", "packrat", "node_modules", "site-packages"}
OUTPUT_DIRS = re.compile(r"^(?:results?|outputs?|figures?|figs?|plots?|tables?)$|_files$|_cache$", re.IGNORECASE)
FIGURES = {".png", ".jpg", ".jpeg", ".svg", ".eps", ".tif", ".tiff", ".gif"}
RENDERED = {".html", ".htm", ".pdf", ".docx", ".md", ".tex"}
MAX_SCRIPT = 5_000_000
_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


# ---------- local runtimes ----------


class Probe(Protocol):
    def runtimes(self) -> list[RuntimeProbe]: ...
    def installed(self, language: str, names: list[str], program: str) -> set[str] | None:
        """Which of the packages are installed; None if the runtime can't say."""


class LocalProbe:
    """The programs on this machine, found the way a run would find them. ``libs``: the package's isolated libraries
    (language → folder), searched before the others."""

    def __init__(self, libs: Mapping[str, Path] | None = None) -> None:
        self.env = jobs.job_env(base=childenv.for_script())
        self.libs = dict(libs or {})

    def runtimes(self) -> list[RuntimeProbe]:
        from .run import find_program

        out = []
        for name in ("Rscript", "python3"):
            argv = find_program(name)
            out.append(RuntimeProbe(name=name, available=argv is not None, path=argv[0] if argv else None))
        for name in ("pandoc", "quarto", "jupyter"):
            path = shutil.which(name, path=self.env.get("PATH"))
            out.append(RuntimeProbe(name=name, available=path is not None, path=path))
        stata = find_stata(self.env.get("PATH"))
        return [*out, RuntimeProbe(name="stata", available=stata is not None, path=stata)]

    def installed(self, language: str, names: list[str], program: str) -> set[str] | None:
        if language == "r":
            argv = [program, "--vanilla", "-e", r'cat(rownames(installed.packages()), sep = "\n")']
        else:
            # -I ignores PYTHONPATH, so the isolated library is an argument
            code = ("import importlib.util,json,sys\nsys.path[:0]=sys.argv[2:]\n"
                    "print('\\n'.join(n for n in json.loads(sys.argv[1]) if importlib.util.find_spec(n)))")
            argv = [program, "-I", "-c", code, json.dumps([n for n in names if n.isidentifier()]), *([str(self.libs["python"])] if "python" in self.libs else [])]
        with tempfile.TemporaryDirectory(prefix="reprocrowd-probe-") as cwd:
            try:
                from .deps import with_libs  # avoid import cycle

                r = sandbox.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, env=with_libs(self.env, self.libs), cwd=cwd, stdin=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError):
                return None
        return set(r.stdout.split()) & set(names) if r.returncode == 0 else None


STATA_CLI = ("stata-mp", "stata-se", "stata-be", "stata")


def find_stata(path: str | None) -> str | None:
    """Stata's console program. The GUI programs (StataMP, xstata) can't run unattended; on case-insensitive disks ``stata``
    would find the GUI's ``Stata``, so the name on disk must be exactly the console program's."""
    if os.name == "nt":
        from .drivers.stata import find_stata_cli
        found = find_stata_cli(path)
        if found:
            return found[0]
    dirs = [Path(d) for d in (path or "").split(os.pathsep) if d]
    dirs += sorted(Path("/Applications").glob("Stata*/Stata*.app/Contents/MacOS")) + sorted(Path("/Applications").glob("Stata*.app/Contents/MacOS"))
    dirs += sorted(Path("/usr/local").glob("stata*"))
    names = (*STATA_CLI, *(f"{n}.exe" for n in STATA_CLI)) if os.name == "nt" else STATA_CLI
    for name in names:
        for d in dirs:
            try:
                exact = name in os.listdir(d)
            except OSError:
                continue
            if exact and os.access(d / name, os.X_OK) and (d / name).is_file():
                return str(d / name)
    return None


# ---------- reading scripts ----------


@dataclass
class Reference:
    """A file a script names. ``path`` is set when it is a literal; ``from_root`` when it is relative to the project root."""

    kind: str
    expr: str
    path: str | None
    from_root: bool = False
    default_suffix: str = ""
    optional: bool = False  # an imported name may be an attribute, not a module
    cwd: str | None = "."  # relative to the entrypoint's working directory when this call occurs


@dataclass
class Script:
    path: str
    language: str  # r, python or stata
    code: str  # line for line as in the file: prose of notebooks and R Markdown is blank
    references: list[Reference] = field(default_factory=list)
    dirs: list[str] = field(default_factory=list)  # literal working directories it sets
    cwd: str | None = "."

    def cd(self, path: str | None) -> None:
        if path:
            self.dirs.append(path)
        if not path or not self.cwd or re.match(r"^(?:[A-Za-z]:|[/~\\])", path):
            self.cwd = None
        else:
            self.cwd = posixpath.normpath(posixpath.join(self.cwd, path.replace("\\", "/")))


def _read(p: Path) -> str | None:
    if p.is_symlink() or not p.is_file() or p.stat().st_size > MAX_SCRIPT:
        return None
    return p.read_text(encoding="utf-8-sig", errors="replace")


def _only(text: str, language: str) -> str:
    """The code of one language's chunks, on the lines where it is."""
    lines = re.split(r"\r\n|\r|\n", text)
    keep = {i for lang, start, end in code_chunks(text) if lang == language for i in range(start, end)}
    return "\n".join(line if i in keep else "" for i, line in enumerate(lines))


def _notebook(text: str) -> tuple[str | None, str]:
    """(language, code) of a Jupyter notebook; language None if it isn't Python or R."""
    try:
        nb = json.loads(text)
        meta = nb.get("metadata") or {}
        name = str((meta.get("kernelspec") or {}).get("language") or (meta.get("language_info") or {}).get("name") or "python").lower()
        cells = [c["source"] for c in nb.get("cells", []) if c.get("cell_type") == "code"]
    except (ValueError, AttributeError, KeyError, TypeError):
        return None, ""
    code = "\n".join("".join(c) if isinstance(c, list) else str(c) for c in cells)
    if name == "python":  # magics and shell lines aren't Python
        code = "\n".join("" if line.lstrip().startswith(("%", "!")) else line for line in code.split("\n"))
    return (name if name in ("python", "r") else None), code


def _scripts(rel: str, text: str) -> list[Script]:
    suffix = posixpath.splitext(rel)[1].lower()
    if suffix in (".rmd", ".qmd"):
        return [Script(rel, lang, code) for lang in ("r", "python") if (code := _only(text, lang)).strip()]
    if suffix == ".ipynb":
        lang, code = _notebook(text)
        return [Script(rel, lang, code)] if lang else []
    return [Script(rel, {".r": "r", ".py": "python", ".do": "stata"}[suffix], text)]


# ----- R -----

_R_SCRIPT = {"source", "sys.source", "render", "quarto_render", "knit"}
_R_DATA = (R_READS - {"source"}) | {"readLines", "scan", "st_read", "read.dta", "read.spss", "read_json", "fromJSON", "read_ods"}
#: Writing calls: position of the path, if it isn't named.
_R_OUTPUT = {"write.csv": 1, "write.csv2": 1, "write.table": 1, "write_csv": 1, "write_tsv": 1, "write_rds": 1, "saveRDS": 1, "save": None, "fwrite": 1,
             "write_dta": 1, "write_sav": 1, "write_xlsx": 1, "write_json": 1, "ggsave": 0, "png": 0, "pdf": 0, "svg": 0, "jpeg": 0, "tiff": 0, "sink": 0}
_R_FILE_ARGS = {"file", "path", "input", "filename", "con", "x"}


def _r_path(tokens: list[Token]) -> tuple[str | None, bool]:
    """(literal path, relative to the project root) of an argument: a string, or here()/file.path() of strings."""
    if len(tokens) == 1 and tokens[0].kind == "str":
        return tokens[0].text, False
    if len(tokens) > 2 and tokens[1].text == "::":
        tokens = tokens[2:]
    if len(tokens) > 3 and tokens[0].text in ("here", "file.path") and tokens[1].text == "(" and tokens[-1].text == ")":
        inner = tokens[2:-1]
        if all((t.kind == "str") if i % 2 == 0 else t.text == "," for i, t in enumerate(inner)) and len(inner) % 2:
            return "/".join(t.text for t in inner if t.kind == "str"), tokens[0].text == "here"
    return None, False


def _r_expr(tokens: list[Token]) -> str:
    return " ".join(json.dumps(t.text, ensure_ascii=False) if t.kind == "str" else t.text for t in tokens)[:200]


def _scan_r(s: Script) -> bool:
    try:
        tokens = r_tokens(s.code)
        calls, defined = r_calls(tokens)
    except NotPathOnly:
        return False
    for call in calls:
        kind = "script" if call.name in _R_SCRIPT else "data" if call.name in _R_DATA else "output" if call.name in _R_OUTPUT else None
        if call.name == "setwd" or (kind and call.name not in defined):
            position = _R_OUTPUT.get(call.name, 0) if kind == "output" else 0
            named = {"file", "path", "filename", "con"} if kind == "output" else _R_FILE_ARGS | {"dir"}
            arg = next((a for a in call.args if a.name in named and a.tokens), None)
            if arg is None and position is not None and position < len(call.args) and call.args[position].name is None:
                arg = call.args[position]
            if arg is None or not arg.tokens:
                continue
            toks = [tokens[i] for i in arg.tokens]
            path, from_root = _r_path(toks)
            if call.name == "setwd":
                s.cd(path if not from_root else None)
            else:
                s.references.append(Reference(kind, path if path is not None else _r_expr(toks), path, from_root, cwd=s.cwd))
    return True


# ----- Python -----

_PY_DATA = {"read_csv", "read_table", "read_excel", "read_stata", "read_spss", "read_sas", "read_parquet", "read_feather", "read_json", "read_pickle",
            "read_dta", "read_sav", "loadtxt", "genfromtxt", "open"}
_PY_OUTPUT = {"to_csv", "to_excel", "to_parquet", "to_json", "to_stata", "to_pickle", "savefig", "savetxt"}


def _python_bindings(tree: ast.Module) -> Counter[str]:
    """Treat rebinding or shadowing anywhere in the script as ambiguous."""
    counts = Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            counts[node.id] += 1
        elif isinstance(node, ast.arg):
            counts[node.arg] += 1
        elif isinstance(node, ast.alias):
            counts[node.asname or node.name.partition(".")[0]] += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler,
                               ast.MatchAs, ast.MatchStar, ast.TypeVar, ast.TypeVarTuple, ast.ParamSpec)) and node.name:
            counts[node.name] += 1
        elif isinstance(node, ast.MatchMapping) and node.rest:
            counts[node.rest] += 1
    return counts


def _scan_py(s: Script, roots: list[str], modules: set[str], directories: set[str], local: set[str],
             *, tree: ast.Module | None = None) -> bool:
    if tree is None:
        try:
            tree = ast.parse(s.code, filename=s.path)
        except (SyntaxError, ValueError, RecursionError):
            return False

    own = posixpath.dirname(s.path)
    bases = [own, *(r for r in roots if own.startswith(r + "/"))]

    def imported(module: str, level: int = 0, names: list[ast.alias] | None = None) -> None:
        if not level:
            top = module.split(".")[0]
            if not any(f"{b}/{top}" in modules or f"{b}/{top}" in directories for b in bases):
                return
            local.add(top)
        up = "../" * max(level - 1, 0)
        prefix = "." * level
        parts = module.split(".") if module else []
        # Importing pkg.sub.mod executes the package initializers too.
        for i in range(1, len(parts)):
            s.references.append(Reference("script", prefix + ".".join(parts[:i]), up + "/".join(parts[:i]) + "/__init__.py", optional=True))
        base = up + "/".join(parts)
        if module:
            # An implicit namespace has no initializer of its own.
            namespace = any(_norm(b, base) in directories for b in ([own] if level else bases))
            s.references.append(Reference("script", prefix + module, base + ".py", optional=namespace))
        for name in names or []:
            if name.name != "*":
                expr = prefix + (module + "." if module else "") + name.name
                s.references.append(Reference("script", expr, posixpath.join(base, name.name) + ".py", optional=True))

    bindings = _python_bindings(tree)
    paths = {}
    events = (x for x in ast.walk(tree) if isinstance(x, (ast.Import, ast.ImportFrom, ast.Assign, ast.Call)))
    for x in sorted(events, key=lambda x: (x.lineno, x.col_offset)):
        if isinstance(x, ast.Import):
            for alias in x.names:
                imported(alias.name)
        elif isinstance(x, ast.ImportFrom):
            imported(x.module or "", x.level, x.names)
        elif isinstance(x, ast.Assign) and x.col_offset == 0 and isinstance(x.value, ast.Call):
            if ast.unparse(x.value.func) not in ("Path", "pathlib.Path"):
                continue
            for name in x.targets:
                if isinstance(name, ast.Name) and bindings[name.id] == 1:
                    paths[name.id] = x.value
        elif isinstance(x, ast.Call):
            leaf = x.func.attr if isinstance(x.func, ast.Attribute) else x.func.id if isinstance(x.func, ast.Name) else ""
            arg = x.args[0] if x.args else next((k.value for k in x.keywords if k.arg in lint._PY_IO_FUNCS | {"file", "path", "filepath_or_buffer", "io", "fname", "path_or_buf"}), None)
            obj = x.func.value if isinstance(x.func, ast.Attribute) else None
            method = (isinstance(obj, ast.Call) or isinstance(obj, ast.Name) and obj.id in paths) and leaf in {
                "read_text", "read_bytes", "write_text", "write_bytes", "open"}
            if method:
                arg = obj
            if isinstance(arg, ast.Name) and arg.id in paths:
                arg = paths[arg.id]
            if arg is None or (not method and leaf not in _PY_DATA | _PY_OUTPUT | {"chdir"}):
                continue
            if isinstance(arg, ast.Call) and ast.unparse(arg.func) in ("Path", "pathlib.Path") and len(arg.args) == 1:
                arg = arg.args[0]
            path = arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else None
            if leaf == "chdir":
                s.cd(path)
                continue
            kind = "output" if leaf in _PY_OUTPUT or leaf in {"write_text", "write_bytes"} else "data"
            if leaf == "open":
                index = 0 if method else 1
                mode = x.args[index] if len(x.args) > index else next((k.value for k in x.keywords if k.arg == "mode"), None)
                if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and set(mode.value) & set("wax"):
                    kind = "output"
            s.references.append(Reference(kind, path if path is not None else ast.unparse(arg)[:200], path, cwd=s.cwd))
    return True


# ----- Stata -----

_ST_PATH = r"(?:\"([^\"]*)\"|([^\s,\"]+))"
_STATA_RULES = [(re.compile(r"^\s*(?:(?:cap\w*|qui\w*|noi\w*)\s+)*" + p, re.IGNORECASE), kind, suffix) for p, kind, suffix in (
    (rf"(?:do|run|include)\s+{_ST_PATH}", "script", ".do"),
    (rf"(?:use|merge|append|joinby|import\s+\w+|insheet|infile)\b[^\"]*?\busing\s+{_ST_PATH}", "data", ".dta"),
    (rf"use\s+{_ST_PATH}", "data", ".dta"),
    (rf"import\s+(?:delimited|excel|spss|sas)\s+{_ST_PATH}", "data", ""),
    (rf"(?:save|saveold)\s+{_ST_PATH}", "output", ".dta"),
    (rf"export\s+\w+\s+(?:[^\"]*?\busing\s+)?{_ST_PATH}", "output", ""),
    (rf"graph\s+(?:export|save)\s+{_ST_PATH}", "output", ""),
    (rf"(?:esttab|outreg2|log|putexcel|estout|outsheet)\b[^\"]*?\b(?:using|set)\s+{_ST_PATH}", "output", ""),
)]


def _stata_code(code: str) -> list[str]:
    """Lines without comments, with /// continuations joined; blank lines keep the numbering."""
    code = re.sub(r"/\*.*?\*/", lambda m: "\n" * m[0].count("\n"), code, flags=re.DOTALL)
    out: list[str] = []
    held = ""
    for line in re.split(r"\r\n|\r|\n", code):
        if re.match(r"\s*\*", line) and not held:
            out.append("")
            continue
        joined = re.search(r"\s///", line)
        line = re.sub(r"(?:^|\s)//.*$", "", line)
        if joined:
            held += line + " "
            out.append("")
        else:
            out.append(held + line)
            held = ""
    return out + ([held] if held else [])


def _scan_stata(s: Script, hazards: list[DiscoveryHazard]) -> None:
    lines = _stata_code(s.code)
    random: int | None = None
    seed: int | None = None
    for n, line in enumerate(lines, 1):
        if m := re.match(r"\s*cd\s+\"?([^\"`$]+?)\"?\s*$", line):
            s.cd(m[1])
        for pat, kind, suffix in _STATA_RULES:
            if m := pat.match(line):
                path = m[1] if m[1] is not None else m[2]
                literal = path if path and not re.search(r"[`$]", path) else None
                s.references.append(Reference(kind, path, literal, default_suffix=suffix, cwd=s.cwd))
                break
        for lit in re.findall(r"\"([^\"]*)\"", line):
            if lint._ABS_OR_HOME_PATH.match(lit):
                hazards.append(DiscoveryHazard(rule="external_path", file=s.path, line=n, message=f"path points outside the package folder (`{lit}`)"))
        if re.match(r"\s*(?:cap\w*\s+)?(?:ssc\s+install|net\s+install|adoupdate)\b", line):
            hazards.append(DiscoveryHazard(rule="runtime_install", file=s.path, line=n, message="installs a Stata package while running"))
        if re.match(r"\s*(?:pause|browse|edit|more)\b", line):
            hazards.append(DiscoveryHazard(rule="interactive_call", file=s.path, line=n, message="interactive command"))
        if seed is None and re.match(r"\s*set\s+seed\b", line):
            seed = n
        if random is None and re.search(r"\b(?:bootstrap|bsample|permute|simulate|mi\s+impute)\b|\br(?:uniform|normal)\s*\(", line):
            random = n
    if random and (seed is None or seed > random):
        hazards.append(DiscoveryHazard(rule="unseeded_stochastic", file=s.path, line=random, message="random numbers are drawn without a preceding `set seed`"))


# ---------- resolving references ----------


def _norm(base: str, path: str) -> str | None:
    full = posixpath.normpath(posixpath.join(base, path))
    return full if full.startswith("inputs/") else None


def _resolve(s: Script, ref: Reference, paths: set[str], roots: list[str],
             by_basename: Mapping[str, list[str]] | None = None) -> DiscoveryEdge | None:
    edge = DiscoveryEdge(source_file=s.path, target_expr=ref.expr, resolved_path=None, kind=ref.kind, confidence="unresolved")
    if not ref.path or _URL.match(ref.path):
        return edge
    path = ref.path.replace("\\", "/")
    if ref.default_suffix and not posixpath.splitext(path)[1]:
        path += ref.default_suffix
    absolute = path.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", path)
    own = posixpath.dirname(s.path)
    nearest = [r for r in roots if own == r or own.startswith(r + "/")]
    bases = (nearest or roots) if ref.from_root else [own, *nearest]
    if not ref.from_root:
        bases += [b for d in s.dirs if not re.match(r"^(?:[A-Za-z]:|[/~\\])", d) and (b := _norm(own, d.replace("\\", "/")))]
    if s.language == "python" and ref.kind == "script":
        # Relative imports stay inside the enclosing package, regardless of chdir.
        bases = [own] if ref.expr.startswith(".") else [own, *nearest]
        found = set()
        for b in bases:
            init = _norm(b, path.removesuffix(".py") + "/__init__.py")
            candidate = init if init in paths else _norm(b, path)
            if candidate in paths and candidate != s.path:
                found.add(candidate)
        if not found and ref.optional:
            return None
        found = sorted(found)
    else:
        found = [] if absolute else sorted({p for b in bases if (p := _norm(b, path)) in paths})
    if len(found) == 1:
        return edge.model_copy(update={"resolved_path": found[0], "confidence": "resolved"})
    # A file of the same name somewhere else is a lead, not an answer.
    candidates = found or (list(by_basename.get(posixpath.basename(path), ())) if by_basename is not None
                           else sorted(p for p in paths if posixpath.basename(p) == posixpath.basename(path)))
    return edge.model_copy(update={"confidence": "ambiguous", "candidates": candidates}) if candidates else edge


def _roots(paths: list[str]) -> list[str]:
    """Folders that look like the authors' project root: marked ones first (the shallowest first), then the common folder."""
    def folders(test) -> list[str]:
        return sorted({posixpath.dirname(p) for p in paths if test(posixpath.basename(p))}, key=lambda d: (d.count("/"), d))

    marked = folders(lambda n: n == ".here" or n.lower().endswith(".rproj"))
    declared = folders(lambda n: n.lower() in ("renv.lock", "description", "_quarto.yml", "requirements.txt", "environment.yml", "pyproject.toml", "makefile"))
    common = posixpath.commonpath([posixpath.dirname(p) for p in paths]) if paths else "inputs"
    vendored = [d for d in marked + declared if set(d.split("/")) & VENDORED]
    return [d for d in dict.fromkeys([*marked, *declared, common, "inputs"]) if d not in vendored]


# ---------- the report ----------


def _runner_dir(path: str, root: str, runner: str) -> str:
    """Documents run in their own folder; scripts are usually written to be started from the project root."""
    folder = posixpath.dirname(path)
    if runner in ("r_markdown", "quarto", "jupyter") and folder.startswith(root + "/"):
        return folder.removeprefix(root + "/")
    return "."


def discover(pkg: Package, probe: Probe | None = None) -> DiscoveryReport:
    from .deps import isolated_libs  # avoid import cycle

    fingerprint = bundle_fingerprint(pkg)  # bind the report to inputs before scanning or probing runtimes
    probe = probe or LocalProbe(isolated_libs(pkg))
    used = used_inputs(pkg.load())
    containers = {r.reprocrowd.archive for r in used if r.reprocrowd.archive}
    paths = [r.path for r in used if r.name not in containers]
    marked_code = {r.path for r in used if r.reprocrowd.role == "code"}
    known = set(paths)
    roots = _roots(paths)
    hazards: list[DiscoveryHazard] = []
    executable: list[str] = []
    metadata: list[str] = []
    unsupported: list[str] = []
    scripts: list[Script] = []
    for rel in paths:
        name, suffix = posixpath.basename(rel).lower(), posixpath.splitext(rel)[1].lower()
        if name in METADATA_NAMES or suffix in SUPPORT:
            metadata.append(rel)
        elif suffix in RUNNERS:
            if set(rel.split("/")[:-1]) & VENDORED:
                metadata.append(rel)  # package managers' own code
                continue
            p = pkg.path(rel)
            text = _read(p)
            if text is None:
                hazards.append(DiscoveryHazard(rule="unreadable_script", file=rel, message="missing or too large to scan"))
                text = ""
            found = _scripts(rel, text)
            if suffix == ".ipynb" and not found:
                unsupported.append(rel)
                continue
            executable.append(rel)
            scripts += found
        elif guess_role(rel) == "code" or (suffix != ".spv" and rel in marked_code):
            unsupported.append(rel)
        if posixpath.basename(rel) in lint._STARTUP_FILENAMES:
            hazards.append(DiscoveryHazard(rule="runtime_startup_file", file=rel, message="startup file: it would run before the authors' scripts"))

    if not executable:
        # A standalone SQL query or Stan model can itself be the analysis.
        unsupported.extend(p for p in metadata if posixpath.splitext(p)[1].lower() in (".sql", ".stan"))
        metadata = [p for p in metadata if p not in unsupported]
    libraries = _scan(pkg, scripts, hazards, roots)
    if any(p.lower().endswith((".rmd", ".qmd")) for p in executable):
        libraries["r"] = sorted({*libraries["r"], "rmarkdown"})

    edges: list[DiscoveryEdge] = []
    seen_edges: set[tuple[str, str, str | None, str, str, tuple[str, ...]]] = set()
    by_basename: dict[str, list[str]] = {}
    for p in sorted(known):
        by_basename.setdefault(posixpath.basename(p), []).append(p)
    missing_inputs: list[tuple[str, str]] = []
    written = {posixpath.basename(r.path.replace("\\", "/")) for s in scripts for r in s.references if r.kind == "output" and r.path}
    for s in scripts:
        for ref in s.references:
            edge = _resolve(s, ref, known, roots, by_basename=by_basename)
            if edge is None:
                continue
            edge_key = (edge.source_file, edge.target_expr, edge.resolved_path, edge.kind, edge.confidence, tuple(edge.candidates))
            if edge_key in seen_edges:
                continue
            seen_edges.add(edge_key)
            edges.append(edge)
            if ref.kind == "data" and ref.path and edge.confidence == "unresolved" and not _URL.match(ref.path):
                name = posixpath.basename(ref.path.replace("\\", "/"))
                if name not in written and name + ref.default_suffix not in written:  # otherwise an earlier step makes it
                    missing_inputs.append((s.path, ref.path))

    runtimes = probe.runtimes()
    installed, missing = _probe_libraries(probe, runtimes, libraries)

    called = {e.resolved_path for e in edges if e.kind == "script" and e.resolved_path and e.resolved_path != e.source_file}
    entrypoints: list[EntrypointSpec] = []
    for rel in executable:
        runner = RUNNERS[posixpath.splitext(rel)[1].lower()]
        try:
            entrypoints.append(EntrypointSpec(id=f"E{len(entrypoints) + 1:02d}", path=rel, working_dir=_runner_dir(rel, roots[0], runner), runner=runner,
                                              enabled=rel not in called, required=rel not in called))
        except ValidationError:
            hazards.append(DiscoveryHazard(rule="unusable_name", file=rel, message="the script's name can't be used as an entrypoint; rename it"))

    return DiscoveryReport(
        author_root_candidates=roots, executable_entrypoints=entrypoints, metadata_code_files=metadata, unsupported_language_files=unsupported,
        dependency_edges=edges, preexisting_outputs=_preexisting(paths, executable + unsupported, edges), detected_libraries=libraries,
        installed_libraries=installed, missing_libraries=missing, runtimes=runtimes,
        renv_lock_detected=any(posixpath.basename(p) == "renv.lock" for p in paths), hazards=hazards,
        suggested_blockers=_blockers(entrypoints, unsupported, missing, missing_inputs),
        bundle_fingerprint=fingerprint)


def _probe_libraries(probe: Probe, runtimes: list[RuntimeProbe], libraries: dict[str, list[str]]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    available = {r.name: r.path for r in runtimes if r.available}
    installed: dict[str, list[str]] = {"r": [], "python": []}
    missing: dict[str, list[str]] = {"r": [], "python": []}
    for lang, program in (("r", "Rscript"), ("python", "python3")):
        if libraries[lang] and (exe := available.get(program)):
            have = probe.installed(lang, libraries[lang], exe)
            if have is not None:
                installed[lang] = [x for x in libraries[lang] if x in have]
                missing[lang] = [x for x in libraries[lang] if x not in have]
    return installed, missing


def missing_for_run(pkg: Package, spec: OriginalCodeSpec) -> dict[str, list[str]]:
    """Inspect enabled scripts as they will run, including validated translations and in-memory repairs."""
    from .deps import isolated_libs

    patched = repairs.apply_approved(pkg)
    staged = original_code.staging_map(pkg, spec) | {p: p for p in original_code.ported_paths(spec, enabled_only=True)}
    # Pending manual translations must neither trigger installs nor block the consent preview.
    enabled = {original_code.resolve_script(staged, e) for e in spec.entrypoints
               if e.enabled and not (e.ported_from and original_code.port_problem(pkg, e))}
    scripts = []
    for path, dest in staged.items():
        if path not in enabled or posixpath.splitext(path)[1].lower() not in RUNNERS:
            continue
        text = repairs.decode(patched[path])[0] if path in patched else _read(pkg.path(path))
        if text:
            for script in _scripts(path, text):
                script.path = "workspace/" + dest  # resolve imports relative to the staged location
                scripts.append(script)
    # A local import can refer to an author module that is not itself an entrypoint.
    libraries = _scan(pkg, scripts, [], ["workspace"], module_paths=["workspace/" + p for p in staged.values()])
    probe = LocalProbe(isolated_libs(pkg))
    return _probe_libraries(probe, probe.runtimes(), libraries)[1]


def _scan(pkg: Package, scripts: list[Script], hazards: list[DiscoveryHazard], roots: list[str],
          module_paths: list[str] | None = None) -> dict[str, list[str]]:
    """References, hazards (lint's checks, which know nothing of who wrote the code) and packages of every script."""
    r_libs: set[str] = set()
    py_libs: set[str] = set()
    modules = {p.removesuffix(".py") for p in (module_paths or [s.path for s in scripts]) if p.endswith(".py")}
    directories = {parent.as_posix() for p in modules for parent in Path(p).parents}
    root = pkg.root.resolve()
    non_utf8 = lint._non_utf8_text_inputs(pkg) if scripts else []
    for s in scripts:
        findings: list[lint.CodeFinding] = []
        ok = True
        if s.language == "r":
            ok = _scan_r(s)
            lint._check_r_file(s.path, s.code, root, non_utf8, r_libs, findings)
        elif s.language == "python":
            local, imports = set(), set()
            try:
                tree = ast.parse(s.code, filename=s.path)
            except (SyntaxError, ValueError, RecursionError):
                ok = False
            else:
                ok = _scan_py(s, roots, modules, directories, local, tree=tree)
                lint._check_python_file(s.path, s.code, root, non_utf8, imports, findings, tree=tree)
                py_libs.update(imports - local)
        else:
            _scan_stata(s, hazards)
        hazards += [DiscoveryHazard(rule=f.rule, severity=f.severity, file=f.file, line=f.line, message=f.message) for f in findings]
        if not ok:
            hazards.append(DiscoveryHazard(rule="unparsed_script", file=s.path, message="the script can't be parsed; its dependencies are unknown"))
    stdlib = set(sys.stdlib_module_names) | {"__future__"}
    return {"r": sorted(r_libs - lint._R_SHIPPED), "python": sorted(py_libs - stdlib - {""})}


def data_paths(pkg: Package, source: str, working_dir: str, patched: bytes | None = None) -> tuple[set[str], set[str]]:
    """Literal reads and writes in the staged workspace, including files that don't exist until a step runs. A recreation's
    Snakefile is read as the Python it holds (its ``run:`` blocks and the code around the rules) and its rules' literal
    ``input:`` paths as reads and ``output:`` paths as writes, so a ``shell:`` or ``script:`` rule's files count too. The
    scripts a ``script:`` runs and the commands of a ``shell:`` aren't followed: what they read beyond the rule's
    ``input:`` is not seen here."""
    reads, writes = set(), set()
    text = repairs.decode(patched)[0] if patched is not None else _read(pkg.path(source))
    snake = lint.is_snakefile(source)
    if not text or (Path(source).suffix.lower() not in RUNNERS and not snake):
        return reads, writes

    def add(kind: str, path: str, base: str) -> None:
        dest = posixpath.normpath(posixpath.join(base, path))
        if dest != ".." and not dest.startswith("../"):
            (writes if kind == "output" else reads).add(dest)

    for s in [Script(source, "python", lint.snakefile_python(text))] if snake else _scripts(source, text):
        if s.language == "r":
            _scan_r(s)
        elif s.language == "python":
            _scan_py(s, [], set(), set(), set())
        else:
            _scan_stata(s, [])
        for ref in s.references:
            if not ref.path or ref.kind not in ("data", "output") or _URL.match(ref.path):
                continue
            path = ref.path.replace("\\", "/")
            if ref.default_suffix and not posixpath.splitext(path)[1]:
                path += ref.default_suffix
            if (ref.cwd is None and not ref.from_root) or re.match(r"^(?:[/~]|[A-Za-z]:)", path):
                continue  # the effective working directory isn't known
            add(ref.kind, path, "." if ref.from_root else posixpath.join(working_dir, ref.cwd))
    if snake:  # Snakemake resolves a rule's paths against its working directory
        inputs, outputs = code_dag.snakefile_io(text)
        for kind, paths in (("data", inputs), ("output", outputs)):
            for path in paths:
                if not _URL.match(path) and not re.match(r"^(?:[/~]|[A-Za-z]:)", path):
                    add(kind, path, working_dir)
    return reads, writes


def _preexisting(paths: list[str], executable: list[str], edges: list[DiscoveryEdge]) -> list[str]:
    """Outputs the authors shipped: in results folders, rendered documents, logs, figures, and files the scripts write."""
    stems = {posixpath.splitext(posixpath.basename(p))[0]: posixpath.splitext(p)[1].lower() for p in executable}
    written = {}
    for edge in edges:
        if edge.kind == "output" and edge.resolved_path:
            written.setdefault(edge.resolved_path, set()).add(edge.source_file)
    read = {e.resolved_path for e in edges if e.kind == "data" and e.resolved_path}
    intermediates = {path for path in read if len(written.get(path, ())) == 1}
    out = []
    for rel in paths:
        if rel in executable:
            continue
        if rel in intermediates and guess_role(rel) == "data":
            # Setup manages these copies separately. An in-place writer needs its own input.
            continue
        folders, name = rel.split("/")[1:-1], posixpath.basename(rel)
        stem, suffix = posixpath.splitext(name)
        source = stems.get(stem)
        if (rel in written or any(OUTPUT_DIRS.search(f) for f in folders)
                or (source in (".rmd", ".qmd", ".ipynb") and suffix.lower() in RENDERED)
                or (source == ".do" and suffix.lower() in (".log", ".smcl")) or suffix.lower() in (".rout", ".spv")
                or (suffix.lower() in FIGURES and rel not in read)):
            out.append(rel)
    return out


def translation_candidates(report: DiscoveryReport) -> list[str]:
    """Scripts without a usable runner. Only a failed translation can establish a language blocker."""
    available = {r.name for r in report.runtimes if r.available}
    return sorted([*report.unsupported_language_files, *(e.path for e in report.executable_entrypoints
                                                        if any(name not in available for name in RUNTIMES[e.runner]))])


def _blockers(entrypoints: list[EntrypointSpec], unsupported: list[str], missing: dict[str, list[str]],
              missing_inputs: list[tuple[str, str]]) -> list[Blocker]:
    out: list[Blocker] = []

    def add(code: str, detail: str) -> None:
        out.append(Blocker(code=code, detail=detail, origin="backend"))

    def some(items: list[str]) -> str:
        return ", ".join(items[:10]) + (f" and {len(items) - 10} more" if len(items) > 10 else "")

    if not entrypoints and not unsupported:
        add("no_author_code", "the used inputs contain no author script")
    for lang, names in missing.items():
        if names:
            add("missing_dependency", f"{'R' if lang == 'r' else 'Python'} packages not installed: {', '.join(names)}")
    for path in dict.fromkeys(p for _, p in missing_inputs):
        add("missing_input", f"{some([s for s, p in missing_inputs if p == path])} reads {path}, which is not among the inputs")
    return out
