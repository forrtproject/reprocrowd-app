"""Which step of a recreation uses which, read from its workflow code (``_targets.R`` or ``Snakefile``) without running it.

The plan (``analysis_plan.json``) is a flat list: what each step does, its passages, inputs and targets. Which step uses which
is the workflow code's alone, so the provenance graph reads it from there. This module only scans the text: it never runs R,
Python or Snakemake, and never imports anything from the package.

- ``_targets.R``: every ``tar_target(<name>, <command>, ...)`` whose name is a step id in lower case (``a07`` is ``A07``). A
  step uses each other target its arguments name (``needs = list(A07 = a07)``, ``a07$fit``, ``pattern = map(a07)``), as
  targets itself finds them. Comments, strings, names after ``$``, ``@`` or ``::``, function names and argument names don't
  count.
- ``Snakefile``: every ``rule <name>:`` whose name is a step id in lower case. A rule uses the rule that makes a file its
  ``input:`` names (``touch()``, ``temp()`` and the like included), or the rule its ``rules.<name>.output`` names.

A target or rule that is not a step (an intermediate file, a helper target) passes on what it uses: a step that uses it uses
those steps. Nothing uses the results step (``OUT``). Code that can't be read or scanned gives no edges, never an error: the
report then says that the steps' wiring is unknown.
"""
from __future__ import annotations

import ast
import io
import itertools
import logging
import posixpath
import re
import tokenize
from collections.abc import Iterable

from .package import Package
from .schemas.exports import AnalysisPlan

log = logging.getLogger(__name__)

TARGETS, SNAKEFILE = "_targets.R", "Snakefile"
RESULTS_STEP = "OUT"  # nothing depends on the results step


class _Unreadable(ValueError):
    """Source that R or Snakemake couldn't parse either (an unclosed string or bracket)."""


def extract(pkg: Package, plan: AnalysisPlan) -> dict[str, list[str]]:
    """By step id, the steps it uses, as the package's workflow code wires them; {} when there is none that can be read."""
    return read(pkg, plan)[0]


def read(pkg: Package, plan: AnalysisPlan) -> tuple[dict[str, list[str]], str | None]:
    """``extract`` and the workflow file it read: None when no file named a step of the plan (a package from before the
    workflow templates, a missing, unreadable or unparseable file, or one whose targets or rules have other names)."""
    step_ids = {s.id for s in plan.steps}
    if not step_ids:
        return {}, None
    names = [TARGETS, SNAKEFILE]
    try:
        from .scripts import current_template

        tpl = current_template(pkg)
        if tpl is not None and tpl.master in names:
            names.remove(tpl.master)
            names.insert(0, tpl.master)
    except Exception:  # an unreadable manifest: look at both files
        log.debug("%s: the template is unknown", pkg.id, exc_info=True)
    for name in names:
        try:
            path = pkg.path(name)
            if not path.is_file():
                continue
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError, ValueError):
            log.warning("%s: %s can't be read for the provenance graph", pkg.id, name, exc_info=True)
            continue
        parse = extract_targets_dag if name == TARGETS else extract_snakemake_dag
        try:
            edges = parse(source, step_ids)
        except Exception:  # a scanner bug must never stop a report
            log.warning("%s: %s can't be scanned for the provenance graph", pkg.id, name, exc_info=True)
            continue
        if edges:
            return edges, name
    return {}, None


def _canonical(step_ids: Iterable[str]) -> dict[str, str]:
    """Lower-case name → step id, without names that two step ids share."""
    by: dict[str, list[str]] = {}
    for s in step_ids:
        by.setdefault(s.lower(), []).append(s)
    return {k: v[0] for k, v in by.items() if len(v) == 1}


def _resolve(uses: dict[str, set[str]], step_of: dict[str, str]) -> dict[str, list[str]]:
    """``uses``: by node (a target or rule name), the nodes it uses. By step id, the steps it uses, through nodes that are no
    step. Cycles end where they close; a step never uses itself or the results step."""
    out: dict[str, set[str]] = {}
    for node, sid in step_of.items():
        deps = out.setdefault(sid, set())
        seen, stack = {node}, list(uses.get(node, ()))
        while stack:
            n = stack.pop()
            if n in seen:
                continue
            seen.add(n)
            if n in step_of:
                deps.add(step_of[n])
            else:
                stack.extend(uses.get(n, ()))
        deps.discard(sid)
        deps.discard(RESULTS_STEP)
    return {sid: sorted(deps) for sid, deps in out.items()}


# ---------- _targets.R ----------

_R_TOKEN = re.compile(r"""
    (?P<ws>\s+)
  | (?P<comment>\#[^\n]*)
  | (?P<raw>[rR](?P<q>["'])(?P<dash>-*)(?P<open>[(\[{]))
  | (?P<str>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
  | (?P<bt>`(?:[^`\\]|\\.)*`)
  | (?P<num>(?:0[xX][0-9a-fA-F]+|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)[Li]?)
  | (?P<id>(?:[^\W\d_]|\.(?!\d))[\w.]*)
  | (?P<op>%[^%\n]*%|:::|::|<<-|->>|<-|->|==|!=|<=|>=|&&|\|\||\|>|[-+*/^~!&|<>=$@:?,;(){}\[\]\\])
""", re.X)
_CLOSE = {"(": ")", "[": "]", "{": "}"}


def _r_tokens(source: str) -> list[tuple[str, str]]:
    """(kind, text) of R code without blanks and comments: id (backticked names without their backticks), str, num, op."""
    out, pos = [], 0
    while pos < len(source):
        m = _R_TOKEN.match(source, pos)
        if m is None:  # an unclosed string or backtick, or a stray character
            raise _Unreadable(f"can't read the R code at offset {pos}")
        if m.group("raw"):
            end = _CLOSE[m.group("open")] + m.group("dash") + m.group("q")
            stop = source.find(end, m.end())
            if stop < 0:
                raise _Unreadable("unclosed raw string")
            out.append(("str", source[m.start():stop + len(end)]))
            pos = stop + len(end)
            continue
        kind, text = m.lastgroup, m.group()
        if kind == "bt":
            out.append(("id", text[1:-1]))
        elif kind not in ("ws", "comment"):
            out.append((kind, text))
        pos = m.end()
    return out


def _closing(tokens: list[tuple[str, str]], start: int) -> int:
    """Index of the bracket that closes the one at ``start``."""
    depth = 0
    for i in range(start, len(tokens)):
        kind, text = tokens[i]
        if kind == "op" and text in ("(", "[", "{"):
            depth += 1
        elif kind == "op" and text in (")", "]", "}"):
            depth -= 1
            if depth == 0:
                return i
    raise _Unreadable("unclosed bracket")


def _split_args(tokens: list[tuple[str, str]]) -> list[tuple[str | None, list[tuple[str, str]]]]:
    """A call's arguments (the tokens between its brackets) as (name or None, value tokens)."""
    args, cur, depth = [], [], 0
    for tok in tokens:
        kind, text = tok
        if kind == "op" and text in ("(", "[", "{"):
            depth += 1
        elif kind == "op" and text in (")", "]", "}"):
            depth -= 1
        if depth == 0 and tok == ("op", ","):
            args.append(cur)
            cur = []
        else:
            cur.append(tok)
    args.append(cur)
    out = []
    for a in args:
        if len(a) >= 2 and a[0][0] in ("id", "str") and a[1] == ("op", "="):
            out.append((a[0][1].strip("\"'"), a[2:]))
        else:
            out.append((None, a))
    return out


def _r_names(tokens: list[tuple[str, str]]) -> set[str]:
    """The names an R expression uses as values: not after ``$``, ``@`` or ``::``, not called, not an argument name."""
    out = set()
    for i, (kind, text) in enumerate(tokens):
        if kind != "id":
            continue
        before = tokens[i - 1] if i else None
        after = tokens[i + 1] if i + 1 < len(tokens) else None
        if before in (("op", "$"), ("op", "@"), ("op", "::"), ("op", ":::")):
            continue
        if after in (("op", "("), ("op", "=")):
            continue
        out.add(text)
    return out


def extract_targets_dag(source: str, step_ids: set[str]) -> dict[str, list[str]]:
    """By step id, the steps it uses, from the ``tar_target()`` calls of a ``_targets.R``: every step found, with [] when it
    uses none. {} when the code can't be scanned (an unclosed string or bracket, which R couldn't parse either)."""
    try:
        tokens = _r_tokens(source)
        calls = []
        i = 0
        while i < len(tokens):
            if (tokens[i] == ("id", "tar_target") and i + 1 < len(tokens) and tokens[i + 1] == ("op", "(")
                    and (i == 0 or tokens[i - 1] not in (("op", "$"), ("op", "@")))):
                end = _closing(tokens, i + 1)
                calls.append(_split_args(tokens[i + 2:end]))
                i = end + 1
            else:
                i += 1
    except _Unreadable:
        return {}
    canonical = _canonical(step_ids)
    uses: dict[str, set[str]] = {}
    for args in calls:
        at = next((k for k, (name, _) in enumerate(args) if name == "name"), None)
        if at is None:
            at = next((k for k, (name, _) in enumerate(args) if name is None), None)
        name_tokens = args[at][1] if at is not None else []
        if len(name_tokens) != 1 or name_tokens[0][0] not in ("id", "str"):
            continue  # tar_target() without a plain name: not something this scan can follow
        target = name_tokens[0][1].strip("\"'")
        body = [tok for k, (_, value) in enumerate(args) if k != at for tok in value]
        uses.setdefault(target, set()).update(_r_names(body))
    uses = {target: {n for n in names if n in uses and n != target} for target, names in uses.items()}
    step_of = {t: canonical[t.lower()] for t in uses if t.lower() in canonical}
    return _resolve(uses, step_of)


# ---------- Snakefile ----------

_WRAPPERS = {"touch", "temp", "temporary", "protected", "directory", "ancient", "pipe", "ensure", "report", "local", "service",
             "update", "before_update", "storage"}


def _snake_blocks(source: str) -> list[tuple[str, dict[str, list[str]]]]:
    """(rule name, {directive: source text of its value}) of every named ``rule``/``checkpoint``, at any indentation."""
    toks = [t for t in tokenize.generate_tokens(io.StringIO(source).readline)
            if t.type not in (tokenize.NL, tokenize.COMMENT, tokenize.ENCODING)]
    starts = [0]
    for line in io.StringIO(source).readlines():  # the lines tokenize counts (str.splitlines also splits at \f and more)
        starts.append(starts[-1] + len(line))

    def offset(pos: tuple[int, int]) -> int:
        return starts[pos[0] - 1] + pos[1]

    rules: list[tuple[str, dict[str, list[str]]]] = []
    i, level, line_start = 0, 0, True
    while i < len(toks):
        t = toks[i]
        if t.type == tokenize.INDENT:
            level += 1
        elif t.type == tokenize.DEDENT:
            level -= 1
        if t.type in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
            line_start = True
            i += 1
            continue
        if (line_start and t.type == tokenize.NAME and t.string in ("rule", "checkpoint") and i + 3 < len(toks)
                and toks[i + 1].type == tokenize.NAME and toks[i + 2].string == ":" and toks[i + 3].type == tokenize.NEWLINE):
            name, directives = toks[i + 1].string, {}
            rules.append((name, directives))
            i += 4
            if i >= len(toks) or toks[i].type != tokenize.INDENT:
                continue
            body = level + 1
            level += 1
            i += 1
            line_start = True
            while i < len(toks) and level >= body:
                t = toks[i]
                if t.type in (tokenize.INDENT, tokenize.DEDENT, tokenize.NEWLINE):
                    level += {tokenize.INDENT: 1, tokenize.DEDENT: -1}.get(t.type, 0)
                    line_start = True
                    i += 1
                    continue
                if line_start and level == body and t.type == tokenize.NAME and i + 1 < len(toks) and toks[i + 1].string == ":":
                    i += 2
                    value = []
                    if i < len(toks) and toks[i].type == tokenize.NEWLINE:  # the value on the lines below, indented
                        if i + 1 < len(toks) and toks[i + 1].type == tokenize.INDENT:
                            i += 2
                            depth = 1
                            while i < len(toks) and depth:
                                depth += {tokenize.INDENT: 1, tokenize.DEDENT: -1}.get(toks[i].type, 0)
                                if depth and toks[i].type not in (tokenize.INDENT, tokenize.DEDENT, tokenize.NEWLINE):
                                    value.append(toks[i])
                                i += 1
                            line_start = True
                    else:
                        while i < len(toks) and toks[i].type != tokenize.NEWLINE:
                            value.append(toks[i])
                            i += 1
                    if value:
                        directives.setdefault(t.string, []).append(source[offset(value[0].start):offset(value[-1].end)])
                    continue
                line_start = False
                i += 1
            continue
        line_start = False
        i += 1
    return rules


def _call_name(node: ast.expr) -> str | None:
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None


def _strings(node: ast.expr) -> list[str] | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.List, ast.Tuple)) and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts):
        return [e.value for e in node.elts]
    return None


def _snake_values(node: ast.expr, paths: list[str], rules: list[str]) -> None:
    """The literal paths and the ``rules.<name>.output`` references in a directive's value; anything else is left out."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        paths.append(node.value)
    elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        for e in node.elts:
            _snake_values(e, paths, rules)
    elif isinstance(node, ast.Dict):
        for e in node.values:
            _snake_values(e, paths, rules)
    elif isinstance(node, ast.Call):
        name = _call_name(node.func)
        if name in _WRAPPERS and node.args:
            _snake_values(node.args[0], paths, rules)
        elif name == "multiext" and node.args:
            parts = [_strings(a) for a in node.args]
            if all(isinstance(a, ast.Constant) for a in node.args) and all(parts):
                prefix, *exts = [p[0] for p in parts if p]
                paths.extend(prefix + e for e in exts)
        elif name == "expand" and node.args:
            patterns = _strings(node.args[0])
            values = {k.arg: _strings(k.value) for k in node.keywords if k.arg}
            if patterns is not None and all(v is not None for v in values.values()):
                keys = list(values)
                try:
                    paths.extend(p.format(**dict(zip(keys, c))) for c in itertools.product(*values.values()) for p in patterns)
                except (KeyError, IndexError, ValueError):
                    pass  # wildcards left for Snakemake to fill
    elif isinstance(node, (ast.Attribute, ast.Subscript)):
        chain, cur = [], node
        while isinstance(cur, (ast.Attribute, ast.Subscript)):
            if isinstance(cur, ast.Attribute):
                chain.append(cur.attr)
            cur = cur.value
        chain.reverse()
        if isinstance(cur, ast.Name) and cur.id == "rules" and len(chain) >= 2 and chain[1] == "output":
            rules.append(chain[0])


def _directive(texts: list[str]) -> tuple[list[str], list[str]]:
    """Paths and referenced rules of an ``input:`` or ``output:``; a value that isn't Python is left out."""
    paths: list[str] = []
    rules: list[str] = []
    for text in texts:
        try:
            call = ast.parse(f"f(\n{text}\n)", mode="eval").body
        except SyntaxError:
            continue
        assert isinstance(call, ast.Call)
        for a in call.args:
            _snake_values(a.value if isinstance(a, ast.Starred) else a, paths, rules)
        for k in call.keywords:
            if k.arg is not None:
                _snake_values(k.value, paths, rules)
    return paths, rules


def _norm(path: str) -> str:
    p = posixpath.normpath(path.replace("\\", "/"))
    return p.removeprefix("./")


def extract_snakemake_dag(source: str, step_ids: set[str]) -> dict[str, list[str]]:
    """By step id, the steps it uses, from the rules of a ``Snakefile``: every step found, with [] when it uses none. {} when
    the code can't be scanned (an unclosed string or bracket, inconsistent indentation)."""
    try:
        blocks = _snake_blocks(source)
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return {}
    producers: dict[str, set[str]] = {}
    wanted: dict[str, tuple[list[str], list[str]]] = {}
    for name, directives in blocks:
        outputs, _ = _directive(directives.get("output", []))
        for p in outputs:
            producers.setdefault(_norm(p), set()).add(name)
        inputs, refs = _directive(directives.get("input", []))
        prev = wanted.get(name, ([], []))
        wanted[name] = (prev[0] + inputs, prev[1] + refs)
    uses = {name: {r for p in inputs for r in producers.get(_norm(p), ())} | {r for r in refs if r in wanted}
            for name, (inputs, refs) in wanted.items()}
    for name, used in uses.items():
        used.discard(name)
    canonical = _canonical(step_ids)
    step_of = {n: canonical[n.lower()] for n in uses if n.lower() in canonical}
    return _resolve(uses, step_of)
