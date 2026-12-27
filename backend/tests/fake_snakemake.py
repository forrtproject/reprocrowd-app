"""Offline stand-in for ``snakemake --cores 1``: runs the Snakefile in the working folder with the Python standard library alone.

The tests and the offline scenario run the Snakemake template without Snakemake installed (conftest.py and scenario.py make
``run.find_program("snakemake")`` return this file). It covers what the template and the tests write, not Snakemake's whole
language:

- Python code outside rules (imports, helpers, constants), run first in the namespace the rules share.
- ``rule NAME:`` (and ``checkpoint``) with ``input:``, ``output:``, ``params:`` and ``log:`` on one line or several:
  quoted paths, lists, named values, ``[]``, ``touch()``, ``directory()``, ``temp()``, ``protected()``, ``expand()``.
- ``run:`` blocks (any Python, and ``shell()``), ``script:`` with a Python file, and ``shell:``. ``input``, ``output``,
  ``params`` and ``log`` index (``input[0]``), iterate, join into a string (``str(input)``) and name (``input.data``), as
  Snakemake's do. ``shell:`` and ``shell()`` fill in ``{input}`` and the like with ``str.format`` and run the command with
  the system shell; Snakemake's bash strict mode and its ``{input:q}`` quoting are not reproduced.
- The default target is the first rule (by convention ``all``), or the rules or files named on the command line. A rule
  runs after the rules that make its inputs; a cycle or an input nothing makes is an error, as in Snakemake.

Every needed rule runs (as ``--forceall``): staged runs start without outputs anyway. A rule must make each of its outputs,
a ``directory()`` one included (only its parent is created beforehand). A failed rule's outputs are removed, with the
directories it created, and the run stops with exit status 1, as in Snakemake. Wildcards, ``include:`` and the like exit with an error that names
what is missing here, rather than running something else.
"""
from __future__ import annotations

import itertools
import os
import re
import runpy
import shutil
import subprocess
import sys
import textwrap
import traceback
from pathlib import Path
from types import SimpleNamespace

VERSION = "8.0.0+reprocrowd.fake"
RULE = re.compile(r"^(rule|checkpoint)(?:\s+(\w+))?\s*:\s*(#.*)?$")
DIRECTIVE = re.compile(r"^(\s+)(\w+)\s*:(.*)$")
IGNORED_TOP = {"localrules", "ruleorder", "wildcard_constraints", "envvars", "configfile", "container", "conda", "report"}
UNSUPPORTED_TOP = {"include", "workdir", "module", "use", "onstart", "onsuccess", "onerror", "pepfile", "pepschema", "scattergather"}
IGNORED = {"threads", "resources", "priority", "message", "benchmark", "conda", "container", "envmodules", "shadow", "group",
           "localrule", "retries", "cache", "handover", "default_target", "name", "wildcard_constraints"}
ACTIONS = {"run", "shell", "script"}


class Failure(Exception):
    pass


# ---------- files and flags ----------

class _Flagged(str):
    flags: frozenset[str] = frozenset()


def _flag(name: str):
    def mark(value):
        if isinstance(value, (list, tuple)):
            return [mark(v) for v in value]
        out = _Flagged(value)
        out.flags = frozenset({*getattr(value, "flags", ()), name})
        return out
    return mark


touch, directory, temp, protected, ancient = (_flag(n) for n in ("touch", "directory", "temp", "protected", "ancient"))


def expand(pattern, **values):
    patterns = pattern if isinstance(pattern, (list, tuple)) else [pattern]
    keys = list(values)
    combos = itertools.product(*([v] if isinstance(v, str) else list(v) for v in values.values()))
    return [p.format(**dict(zip(keys, c))) for c in combos for p in patterns]


class Files(list):
    """``input``/``output``/``params``/``log`` of a rule: a list that also names its items and joins them with spaces.

    A name shadows a list method of the same name (``output.copy``, ``input.index``, ``output.get``), as in Snakemake.
    The methods here therefore read ``_names`` directly, which no name can shadow."""

    def __init__(self, items=(), names=None):
        super().__init__(items)
        self._names = dict(names or {})

    def __getattribute__(self, name):
        if name != "_names" and not (name.startswith("__") and name.endswith("__")):
            names = object.__getattribute__(self, "__dict__").get("_names")
            if names is not None and name in names:
                return names[name]
        return object.__getattribute__(self, name)

    def __getitem__(self, key):
        return self._names[key] if isinstance(key, str) else super().__getitem__(key)

    def get(self, key, default=None):
        return self._names.get(key, default)

    def keys(self):
        return self._names.keys()

    def __str__(self):
        return " ".join(map(str, self))


def _flatten(values):
    for v in values:
        if isinstance(v, (list, tuple)):
            yield from _flatten(v)
        else:
            yield v


def _files(args, kwargs, *, paths=True) -> Files:
    if not paths:
        return Files(args, kwargs)
    items, names = [], {}
    for v in _flatten(args):
        items.append(v)
    for k, v in kwargs.items():
        names[k] = v
        items.extend(_flatten([v]))
    return Files(items, names)


# ---------- parsing ----------

def _block(lines: list[tuple[int, str]], i: int, indent: int) -> int:
    """Index after the lines that belong to a block indented deeper than ``indent``. Blank and comment lines belong to it
    only if an indented line follows them."""
    end = i
    while i < len(lines):
        text = lines[i][1]
        if not text.strip() or text.lstrip().startswith("#"):
            i += 1
            continue
        if len(text) - len(text.lstrip()) > indent:
            i += 1
            end = i
            continue
        break
    return end


def parse(path: Path) -> tuple[str, list[dict]]:
    """The code outside rules (line numbers kept) and the rules in order, each with its directives' source text."""
    lines = list(enumerate(path.read_text(encoding="utf-8").splitlines(), 1))
    preamble = [""] * len(lines)
    rules: list[dict] = []
    i = 0
    while i < len(lines):
        no, text = lines[i]
        m = RULE.match(text)
        top = re.match(r"^(\w+)\s*:", text)
        if m:
            end = _block(lines, i + 1, 0)
            rules.append({"name": m.group(2) or f"rule_{len(rules) + 1}", "line": no, **_directives(lines[i + 1:end], m.group(2))})
            i = end
        elif top and top.group(1) in UNSUPPORTED_TOP:
            raise Failure(f"line {no}: {top.group(1)}: is not supported by this offline stand-in for Snakemake")
        elif top and top.group(1) in IGNORED_TOP:
            i = _block(lines, i + 1, 0)
        else:
            preamble[no - 1] = text
            i += 1
    return "\n".join(preamble), rules


def _directives(body: list[tuple[int, str]], rule: str | None) -> dict:
    out: dict = {}
    i = 0
    while i < len(body):
        no, text = body[i]
        if not text.strip() or text.lstrip().startswith("#"):
            i += 1
            continue
        m = DIRECTIVE.match(text)
        if not m:
            raise Failure(f"line {no}: expected a directive (input:, output:, run:, ...) in rule {rule}")
        indent, key, inline = len(m.group(1)), m.group(2), m.group(3)
        end = _block(body, i + 1, indent)
        rest = body[i + 1:end]
        if key in out:
            raise Failure(f"line {no}: rule {rule} has {key}: twice")
        if key in ACTIONS and any(k in out for k in ACTIONS):
            raise Failure(f"line {no}: rule {rule} has more than one of run:, shell: and script:")
        if key == "run":
            if inline.strip() and not inline.strip().startswith("#"):
                raise Failure(f"line {no}: run: must be followed by an indented block")
            out["run"] = (rest[0][0] if rest else no + 1, textwrap.dedent("\n".join(t for _, t in rest)) or "pass")
        elif key in IGNORED:
            pass
        elif key in {"input", "output", "params", "log", "shell", "script"}:
            out[key] = (no, "\n".join([inline, *(t for _, t in rest)]))
        else:
            raise Failure(f"line {no}: {key}: is not supported by this offline stand-in for Snakemake")
        i = end
    return out


# ---------- evaluation ----------

def _args(*args, **kwargs):
    return args, kwargs


def _eval(source: tuple[int, str], ns: dict, what: str):
    no, text = source
    try:
        return eval(compile("\n" * (no - 1) + f"__fake_args__(\n{text}\n)", "Snakefile", "eval"), {**ns, "__fake_args__": _args})
    except Exception as e:
        raise Failure(f"line {no}: could not read {what}: {type(e).__name__}: {e}") from None


def _single(source: tuple[int, str], ns: dict, what: str):
    args, kwargs = _eval(source, ns, what)
    if len(args) != 1 or kwargs:
        raise Failure(f"line {source[0]}: {what} takes one value")
    return args[0]


def resolve(rules: list[dict], ns: dict) -> dict[str, dict]:
    by_name: dict[str, dict] = {}
    for r in rules:
        if r["name"] in by_name:
            raise Failure(f"line {r['line']}: there is already a rule named {r['name']}")
        for key in ("input", "output", "log"):
            r[key] = _files(*_eval(r[key], ns, f"{key} of rule {r['name']}")) if key in r else Files()
        r["params"] = _files(*_eval(r["params"], ns, f"params of rule {r['name']}"), paths=False) if "params" in r else Files()
        for f in [*r["input"], *r["output"], *r["log"]]:
            if not isinstance(f, str):
                raise Failure(f"line {r['line']}: rule {r['name']}: {f!r} is not a file path")
            if re.search(r"(?<!\{)\{[^{}]*\}(?!\})", f):
                raise Failure(f"line {r['line']}: rule {r['name']}: wildcards ({f}) are not supported by this offline stand-in for Snakemake")
        by_name[r["name"]] = r
    return by_name


def order(by_name: dict[str, dict], targets: list[str]) -> list[dict]:
    """The rules needed for ``targets``, each after the rules that make its inputs."""
    makers: dict[str, str] = {}
    for r in by_name.values():
        for f in r["output"]:
            key = os.path.normpath(f)
            if key in makers:
                raise Failure(f"{f} is an output of both rule {makers[key]} and rule {r['name']}")
            makers[key] = r["name"]
    done: list[dict] = []
    state: dict[str, str] = {}

    def visit(name: str, chain: list[str]) -> None:
        if state.get(name) == "done":
            return
        if state.get(name) == "visiting":
            raise Failure("cyclic dependency: " + " -> ".join([*chain[chain.index(name):], name]))
        state[name] = "visiting"
        rule = by_name[name]
        for f in rule["input"]:
            maker = makers.get(os.path.normpath(f))
            if maker is not None:
                visit(maker, [*chain, name])
            elif not Path(f).exists():
                raise Failure(f"missing input file for rule {name}: {f} (no rule makes it)")
        state[name] = "done"
        done.append(rule)

    for t in targets:
        if t in by_name:
            visit(t, [])
        elif (maker := makers.get(os.path.normpath(t))) is not None:
            visit(maker, [])
        elif not Path(t).exists():
            raise Failure(f"no rule makes the target {t}")
    return done


def _shell(command: str, rule: str) -> None:
    print(command, file=sys.stderr)
    if (code := subprocess.run(command, shell=True).returncode) != 0:
        raise Failure(f"rule {rule}: the command exited with status {code}")


def shell(command: str) -> None:
    """Snakemake's ``shell()`` in a ``run:`` block: the command with the names it can see (``input``, ``output``, the
    Snakefile's own) filled in, run by the system shell. A nonzero exit status fails the rule."""
    caller = sys._getframe(1)
    names = {**caller.f_globals, **caller.f_locals}
    _shell(command.format(**names), names.get("rule", "?"))


def _is_directory(f) -> bool:
    return "directory" in getattr(f, "flags", ())


def execute(rule: dict, ns: dict, snakefile: Path) -> None:
    name = rule["name"]
    print(f"\nrule {name}:", file=sys.stderr)
    for key in ("input", "output"):
        if rule[key]:
            print(f"    {key}: {', '.join(map(str, rule[key]))}", file=sys.stderr)
    for f in [*rule["output"], *rule["log"]]:
        Path(f).parent.mkdir(parents=True, exist_ok=True)  # a directory() output is the rule's to make
    rule["new_directories"] = [f for f in rule["output"] if _is_directory(f) and not Path(f).exists()]
    values = {"input": rule["input"], "output": rule["output"], "params": rule["params"], "log": rule["log"],
              "wildcards": Files(), "threads": 1, "resources": SimpleNamespace(), "rule": name}
    try:
        if "run" in rule:
            line, body = rule["run"]
            code = "\n" * (line - 2) + "def __fake_rule__(input, output, params, log, wildcards, threads, resources, rule):\n" + textwrap.indent(body, "    ")
            scope = ns  # rules share the Snakefile's namespace, as in Snakemake
            exec(compile(code, str(snakefile), "exec"), scope)
            scope.pop("__fake_rule__")(**values)
        elif "script" in rule:
            script = snakefile.parent / str(_single(rule["script"], ns, f"script of rule {name}"))
            if script.suffix.lower() != ".py":
                raise Failure(f"rule {name}: script: {script.name} is not a Python file; this offline stand-in runs only Python scripts")
            runpy.run_path(str(script), init_globals={"snakemake": SimpleNamespace(**values)}, run_name="__main__")
        elif "shell" in rule:
            _shell(str(_single(rule["shell"], ns, f"shell of rule {name}")).format(**values), name)
    except SystemExit as e:
        if e.code not in (None, 0):
            _remove_outputs(rule)
            raise Failure(f"rule {name} exited with status {e.code}") from None
    except Failure:
        _remove_outputs(rule)
        raise
    except BaseException as e:
        traceback.print_exception(type(e), e, e.__traceback__.tb_next)  # from the rule's own code on
        _remove_outputs(rule)
        raise Failure(f"Error in rule {name} (see the traceback above)") from None
    for f in rule["output"]:
        if "touch" in getattr(f, "flags", ()):
            Path(f).touch()
    missing = [f for f in rule["output"] if not (Path(f).is_dir() if _is_directory(f) else Path(f).exists())]
    if missing:
        _remove_outputs(rule)
        raise Failure(f"rule {name} did not make its output: {', '.join(missing)}")
    print(f"Finished rule {name}.", file=sys.stderr)


def _remove_outputs(rule: dict) -> None:
    for f in rule["output"]:
        p = Path(f)
        if p.is_file() or p.is_symlink():
            print(f"Removing output files of failed job {rule['name']}: {f}", file=sys.stderr)
            p.unlink()
        elif p.is_dir() and f in rule.get("new_directories", ()):  # never one that was there before the rule ran
            print(f"Removing output files of failed job {rule['name']}: {f}", file=sys.stderr)
            shutil.rmtree(p)


def argv() -> list[str]:
    """How ``run.find_program("snakemake")`` starts this stand-in."""
    return [sys.executable, str(Path(__file__).resolve())]


def snakefile(code: str) -> str:
    """A Snakefile whose one rule runs ``code``: for tests about running a workflow rather than about its rules."""
    return "rule all:\n    run:\n" + textwrap.indent(textwrap.dedent(code).strip("\n") or "pass", " " * 8) + "\n"


def after_results(text: str, code: str) -> str:
    """A generated Snakefile whose ``rule all`` also runs ``code``: after every other rule, once outputs/results.json exists."""
    head = 'rule all:\n    input: "outputs/results.json"\n'
    if head not in text:
        raise ValueError("not a generated Snakefile: no rule all that collects outputs/results.json")
    return text.replace(head, head + "    run:\n" + textwrap.indent(textwrap.dedent(code).strip("\n"), " " * 8) + "\n", 1)


def implement(text: str, code: dict[str, str], default: str | None = "pass") -> str:
    """A generated Snakefile with the ``# TODO(LLM): implement <step>`` block of each rule replaced by ``code[step]``, or by
    ``default`` (``None``: the block stays as it is)."""
    def fill(m: re.Match) -> str:
        if m.group(2) not in code and default is None:
            return m.group(0)
        return textwrap.indent(textwrap.dedent(code.get(m.group(2), default)).strip("\n"), m.group(1))
    return re.sub(r"^( +)# TODO\(LLM\): implement (\S+)\n\1pass$", fill, text, flags=re.M)


# ---------- command line ----------

_WITH_VALUE = {"--cores", "-c", "--jobs", "-j", "--snakefile", "-s", "--directory", "-d", "--rerun-triggers", "--latency-wait", "-w"}
_FLAGS = {"--forceall", "-F", "--forcerun", "-R", "--printshellcmds", "-p", "--quiet", "-q", "--nolock", "--keep-going", "-k",
          "--rerun-incomplete", "--ri", "--use-conda", "--show-failed-logs", "--verbose", "--debug-dag"}


def main(argv: list[str]) -> int:
    snakefile, workdir, targets, dry = Path("Snakefile"), None, [], False
    it = iter(argv)
    for arg in it:
        key = arg.split("=", 1)[0]
        if arg == "--version":
            print(VERSION)
            return 0
        if arg in ("-n", "--dry-run", "--dryrun"):
            dry = True
        elif key in _WITH_VALUE:
            value = arg.split("=", 1)[1] if "=" in arg else next(it, None)
            if key in ("--snakefile", "-s"):
                snakefile = Path(value)
            elif key in ("--directory", "-d"):
                workdir = value
        elif arg in _FLAGS or re.fullmatch(r"-[cj]\d+", arg):
            pass
        elif arg.startswith("-"):
            print(f"fake snakemake: unsupported option {arg}", file=sys.stderr)
            return 2
        else:
            targets.append(arg)
    if workdir:
        os.chdir(workdir)
    try:
        if not snakefile.is_file():
            raise Failure(f"no Snakefile in {Path.cwd()}")
        print("Building DAG of jobs...", file=sys.stderr)
        preamble, rules = parse(snakefile)
        if not rules:
            raise Failure("the Snakefile has no rules")
        ns = {"__name__": "snakefile", "__file__": str(snakefile.resolve()), "touch": touch, "directory": directory,
              "temp": temp, "protected": protected, "ancient": ancient, "expand": expand, "shell": shell, "workflow": SimpleNamespace(basedir=str(snakefile.resolve().parent))}
        exec(compile(preamble, str(snakefile), "exec"), ns)
        plan = order(resolve(rules, ns), targets or [rules[0]["name"]])
        print(f"Job stats: {len(plan)} rules", file=sys.stderr)
        for rule in plan:
            if dry:
                print(f"rule {rule['name']}:", file=sys.stderr)
            else:
                execute(rule, ns, snakefile)
    except Failure as e:
        print(f"Error: {e}", file=sys.stderr)
        print("Shutting down, this might take some time.", file=sys.stderr)
        return 1
    except Exception:
        traceback.print_exc()
        return 1
    print(f"{len(plan)} of {len(plan)} steps (100%) done", file=sys.stderr)
    return 0



if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
