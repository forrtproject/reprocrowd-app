"""Which step of a recreation uses which, read from its workflow code (``_targets.R`` or ``Snakefile``) without running it.

The plan (``analysis_plan.json``) is a flat list: what each step does, its passages, inputs and targets. Which step uses which
is the workflow code's alone, so the provenance graph reads it from there. This module only scans the text: it never runs R,
Python or Snakemake, and never imports anything from the package.

- ``_targets.R``: every ``tar_target(<name>, <command>, ...)`` whose name is a step id in lower case (``a07`` is ``A07``). A
  step uses each other target its arguments name (``needs = list(A07 = a07)``, ``a07$fit``, ``pattern = map(a07)``), as
  targets itself finds them. Comments, strings, names after ``$``, ``@`` or ``::``, function names and argument names don't
  count, and neither does a name the argument binds itself (``a07 <- ...``, ``function(a07)``, ``for (a07 in ...)``): as
  codetools does, which targets follows, the scan treats such a name as local throughout the function scope that binds it
  (the argument, or a ``function`` in it) and the functions inside that scope, but not outside it.
- ``Snakefile``: every ``rule <name>:`` whose name is a step id in lower case. A rule uses the rule that makes a file its
  ``input:`` names (``touch()``, ``temp()``, ``unpack()`` and the like included), or the rule its ``rules.<name>.output``
  names. A path may be a literal, a string constant of the Snakefile (``INTER = "outputs/x"``), ``+`` of them or an f-string
  of them; a step with an ``input:`` value it can't work out without running the code (an input function, ``config[...]``)
  is left out of the edges, and so is one using a file that a rule with such an ``output:`` may make. An output with wildcards (``results/{sample}.csv``) makes every file that fits it; an input with wildcards (or from
  an ``expand()`` whose values aren't literal) is made by the rule whose output fits every file it stands for. When that
  can't be settled (two rules could make a file, an output makes only some of a wildcard input's files, or wildcard
  constraints, ``{s,[0-9]+}`` or ``wildcard_constraints:``, may keep an output from making a file), the wiring is unknown.

A target or rule that is not a step (an intermediate file, a helper target) passes on what it uses: a step that uses it uses
those steps. Nothing uses the results step (``OUT``). Code that can't be read or scanned (an unclosed string, mismatched
brackets, an ``input:`` or ``output:`` that isn't Python) gives no edges, never an error: the report then says that the
steps' wiring is unknown. Code that names only some of the plan's steps gives edges for those alone; ``unmatched`` lists the
others, and the report names them.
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
from functools import lru_cache

from .package import Package
from .schemas.exports import AnalysisPlan

log = logging.getLogger(__name__)

TARGETS, SNAKEFILE = "_targets.R", "Snakefile"
RESULTS_STEP = "OUT"  # nothing depends on the results step


class _Unreadable(ValueError):
    """Source that R or Snakemake couldn't parse either (an unclosed string or bracket, mismatched brackets), or a Snakefile
    whose wiring can't be settled without running it (two rules that could make the same file)."""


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


def unmatched(plan: AnalysisPlan, edges: dict[str, list[str]]) -> list[str]:
    """The plan's steps, in plan order, whose wiring the workflow code ``read`` doesn't settle: it has no target or rule for
    them, or (in a ``Snakefile``) names files they use in a way the scan can't read without running it (``edges`` has a key
    for every other step, with [] when it uses none)."""
    return [s.id for s in plan.steps if s.id not in edges]


def _canonical(step_ids: Iterable[str]) -> dict[str, str]:
    """Lower-case name → step id, without names that two step ids share."""
    by: dict[str, list[str]] = {}
    for s in step_ids:
        by.setdefault(s.lower(), []).append(s)
    return {k: v[0] for k, v in by.items() if len(v) == 1}


def _resolve(uses: dict[str, set[str]], step_of: dict[str, str], unsettled: Iterable[str] = ()) -> dict[str, list[str]]:
    """``uses``: by node (a target or rule name), the nodes it uses. By step id, the steps it uses, through nodes that are no
    step. Cycles end where they close; a step never uses itself or the results step. ``unsettled``: nodes whose uses aren't
    all known; a step that is one, or reaches one through nodes that are no step, is left out (``unmatched`` names it), though
    other steps may still use it."""
    out: dict[str, set[str]] = {}
    partial = set(unsettled)
    left_out: set[str] = set()
    for node, sid in step_of.items():
        deps = out.setdefault(sid, set())
        if node in partial:
            left_out.add(sid)
        seen, stack = {node}, list(uses.get(node, ()))
        while stack:
            n = stack.pop()
            if n in seen:
                continue
            seen.add(n)
            if n in step_of:
                deps.add(step_of[n])
            else:
                if n in partial:
                    left_out.add(sid)
                stack.extend(uses.get(n, ()))
        deps.discard(sid)
        deps.discard(RESULTS_STEP)
    return {sid: sorted(deps) for sid, deps in out.items() if sid not in left_out}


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


class _Tok(tuple):
    """An R token, (kind, text), that also knows whether a line break comes before it (``nl``): where a function's body
    without braces ends. It compares equal to the plain (kind, text) tuple."""
    nl: bool

    def __new__(cls, kind: str, text: str, nl: bool = False) -> _Tok:
        tok = super().__new__(cls, (kind, text))
        tok.nl = nl
        return tok


def _r_tokens(source: str) -> list[tuple[str, str]]:
    """(kind, text) of R code without blanks and comments: id (backticked names without their backticks), str, num, op."""
    out: list[tuple[str, str]] = []
    pos, nl = 0, False
    while pos < len(source):
        m = _R_TOKEN.match(source, pos)
        if m is None:  # an unclosed string or backtick, or a stray character
            raise _Unreadable(f"can't read the R code at offset {pos}")
        if m.group("raw"):
            end = _CLOSE[m.group("open")] + m.group("dash") + m.group("q")
            stop = source.find(end, m.end())
            if stop < 0:
                raise _Unreadable("unclosed raw string")
            out.append(_Tok("str", source[m.start():stop + len(end)], nl))
            pos, nl = stop + len(end), False
            continue
        kind, text = m.lastgroup, m.group()
        if kind == "bt":
            out.append(_Tok("id", text[1:-1], nl))
        elif kind == "ws":
            nl = nl or "\n" in text
        elif kind != "comment":  # a comment runs to the line break, which the blank after it holds
            out.append(_Tok(kind, text, nl))
        if kind not in ("ws", "comment"):
            nl = False
        pos = m.end()
    return out


def _closing(tokens: list[tuple[str, str]], start: int) -> int:
    """Index of the bracket that closes the one at ``start``; _Unreadable at a closing bracket of another type, or none."""
    stack: list[str] = []
    for i in range(start, len(tokens)):
        kind, text = tokens[i]
        if kind != "op":
            continue
        if text in _CLOSE:
            stack.append(_CLOSE[text])
        elif text in (")", "]", "}"):
            if not stack or stack.pop() != text:
                raise _Unreadable(f"mismatched {text!r}")
            if not stack:
                return i
    raise _Unreadable("unclosed bracket")


def _check_brackets(tokens: list[tuple[str, str]]) -> None:
    """_Unreadable unless every bracket in the code is closed by one of its own type, in order, as R requires."""
    i = 0
    while i < len(tokens):
        kind, text = tokens[i]
        if kind == "op" and text in (")", "]", "}"):
            raise _Unreadable(f"stray {text!r}")
        i = _closing(tokens, i) + 1 if kind == "op" and text in _CLOSE else i + 1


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


#: Operators after which an R expression goes on to the next line (``%...%`` ones too).
_R_BINARY = {"+", "-", "*", "/", "^", "~", "!", "&", "|", "&&", "||", "|>", "<", ">", "==", "!=", "<=", ">=", "=", "<-", "<<-",
             "->", "->>", "$", "@", ":", "::", ":::", "?", "\\"}


def _continues(tok: tuple[str, str]) -> bool:
    """Whether an expression that has reached ``tok`` at the end of a line goes on to the next one."""
    return tok[0] == "op" and (tok[1] in _R_BINARY or tok[1].startswith("%"))


def _body_end(tokens: list[tuple[str, str]], body: int, line_ends: bool) -> int:
    """Index of the last token of a function body that starts at ``body``: its closing brace, or for a body without braces
    the token before a , ; or closing bracket around it, or before a line break that completes it (where line breaks end
    expressions: not inside ( or [)."""
    if tokens[body] == ("op", "{"):
        return _closing(tokens, body)
    depth = 0
    for j in range(body, len(tokens)):
        kind, text = tokens[j]
        if depth == 0 and j > body and ((kind == "op" and text in (",", ";", ")", "]", "}"))
                                        or (line_ends and getattr(tokens[j], "nl", False) and not _continues(tokens[j - 1]))):
            return j - 1
        if kind == "op" and text in _CLOSE:
            depth += 1
        elif kind == "op" and text in (")", "]", "}"):
            depth -= 1
    return len(tokens) - 1


def _r_scopes(tokens: list[tuple[str, str]]) -> tuple[list[int], list[int]]:
    """(parent, scope): by token, the R function scope it is in, 0 for the expression itself and then one per
    ``function(...)``/``\\(...)``, from its formals to the end of its body; ``parent[k]`` is the scope around scope k.
    ``tokens`` are a call's argument, so outside any bracket of their own they are inside the call's parentheses."""
    scope, parent = [0] * len(tokens), [0]
    opened: list[str] = ["("]  # the brackets open before each token, starting with the call's
    for i, tok in enumerate(tokens):
        if tok in (("id", "function"), ("op", "\\")) and i + 1 < len(tokens) and tokens[i + 1] == ("op", "("):
            try:
                body = _closing(tokens, i + 1) + 1
                stop = _body_end(tokens, body, opened[-1] == "{") if body < len(tokens) else len(tokens) - 1
            except _Unreadable:  # brackets that don't close: leave the tokens in the scope around them
                stop = i
            k = len(parent)
            parent.append(scope[i])
            for j in range(i + 1, stop + 1):
                if scope[j] == scope[i]:  # not already in a function inside this one
                    scope[j] = k
        if tok[0] == "op" and tok[1] in _CLOSE:
            opened.append(tok[1])
        elif tok[0] == "op" and tok[1] in (")", "]", "}") and len(opened) > 1:
            opened.pop()
    return parent, scope


def _r_names(tokens: list[tuple[str, str]]) -> set[str]:
    """The names an R expression reads as values: not after ``$``, ``@`` or ``::``, not called, not an argument name, and not
    a name bound in its own function scope or one around it (an assignment target, a function's formal, a ``for``
    variable), as codetools counts locals. ``needs = list(A01 = a01)`` reads ``a01``; ``a01 <- 1``, ``a01 = 1``,
    ``function(a01) a01`` and ``for (a01 in x)`` don't, and a helper ``function() { a01 <- 1 }`` doesn't hide a read of
    ``a01`` outside it."""
    parent, scope = _r_scopes(tokens)
    reads: list[tuple[str, int]] = []
    local: dict[int, set[str]] = {}
    stack: list[str] = []  # the open brackets, "f(" for the one around a function's formals
    for i, (kind, text) in enumerate(tokens):
        before = tokens[i - 1] if i else None
        if kind == "op":
            if text in _CLOSE:
                stack.append("f(" if text == "(" and before in (("id", "function"), ("op", "\\")) else text)
            elif text in (")", "]", "}") and stack:
                stack.pop()
            continue
        if kind != "id":
            continue
        after = tokens[i + 1] if i + 1 < len(tokens) else None
        inside = stack[-1] if stack else None
        binds = local.setdefault(scope[i], set())
        if before in (("op", "$"), ("op", "@"), ("op", "::"), ("op", ":::")):
            continue
        if inside == "f(" and before in (("op", "("), ("op", ",")):  # function(a01, b = 2): a formal
            binds.add(text)
        elif after in (("op", "<-"), ("op", "<<-")) or before in (("op", "->"), ("op", "->>")):
            binds.add(text)
        elif after == ("op", "="):  # an argument's name inside a call or index; an assignment anywhere else
            if inside not in ("(", "["):
                binds.add(text)
        elif before == ("op", "(") and i >= 2 and tokens[i - 2] == ("id", "for"):
            binds.add(text)
        elif after != ("op", "("):  # a called name is a function's
            reads.append((text, scope[i]))

    def bound(name: str, k: int) -> bool:
        while True:
            if name in local.get(k, ()):
                return True
            if k == 0:
                return False
            k = parent[k]

    return {name for name, k in reads if not bound(name, k)}


def extract_targets_dag(source: str, step_ids: set[str]) -> dict[str, list[str]]:
    """By step id, the steps it uses, from the ``tar_target()`` calls of a ``_targets.R``: every step found, with [] when it
    uses none. {} when the code can't be scanned (an unclosed string or bracket, which R couldn't parse either)."""
    try:
        tokens = _r_tokens(source)
        _check_brackets(tokens)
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
        used = uses.setdefault(target, set())
        for k, (_, value) in enumerate(args):  # each argument on its own: what one binds is no local of another
            if k != at:
                used.update(_r_names(value))
    uses = {target: {n for n in names if n in uses and n != target} for target, names in uses.items()}
    step_of = {t: canonical[t.lower()] for t in uses if t.lower() in canonical}
    return _resolve(uses, step_of)


# ---------- Snakefile ----------

#: Snakemake's helpers whose first argument holds the file (for ``unpack``, the dict of files) that a rule names.
_WRAPPERS = {"touch", "temp", "temporary", "protected", "directory", "ancient", "pipe", "ensure", "report", "local", "service",
             "update", "before_update", "storage", "unpack"}
#: ``collect`` is Snakemake's other name for ``expand``.
_EXPANDS = {"expand", "collect"}
#: A wildcard with an optional constraint, in Snakemake's syntax: ``{sample}``, ``{sample,[a-z]+}``, ``{n,\d{2}}``.
_WILDCARD = re.compile(r"\{\s*(\w+)\s*(?:,\s*((?:[^{}]|\{\d+(?:,\d*)?\})*))?\s*\}")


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
                        # Consume deeper-indented continuation lines belonging to this directive
                        # (e.g. `input: "a.csv",\n       "b.csv"`).
                        if i + 1 < len(toks) and toks[i].type == tokenize.NEWLINE and toks[i + 1].type == tokenize.INDENT:
                            i += 2
                            depth = 1
                            while i < len(toks) and depth:
                                depth += {tokenize.INDENT: 1, tokenize.DEDENT: -1}.get(toks[i].type, 0)
                                if depth and toks[i].type not in (tokenize.INDENT, tokenize.DEDENT, tokenize.NEWLINE):
                                    value.append(toks[i])
                                i += 1
                            line_start = True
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


def _constants(source: str) -> dict[str, str]:
    """The Snakefile's string constants: names assigned once, at its top level, a string the scan can work out (``INTER =
    "outputs/intermediate"``, ``OUT = INTER + "/x"``). A name assigned anywhere else too isn't one."""
    from .lint import snakefile_python

    try:
        tree = ast.parse(snakefile_python(source))
    except (SyntaxError, ValueError, RecursionError):
        return {}
    stores: dict[str, int] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            stores[n.id] = stores.get(n.id, 0) + 1
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            for name in n.names:
                stores[name] = stores.get(name, 0) + 2
    consts: dict[str, str] = {}
    for stmt in tree.body:
        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
                and stores.get(stmt.targets[0].id) == 1 and (value := _fold(stmt.value, consts)) is not None):
            consts[stmt.targets[0].id] = value
    return consts


def _fold(node: ast.expr, consts: dict[str, str]) -> str | None:
    """The string an expression is without running anything: a literal, a constant, ``+`` of them, or an f-string of them."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _fold(node.left, consts), _fold(node.right, consts)
        return left + right if left is not None and right is not None else None
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.FormattedValue):
                if v.conversion != -1 or v.format_spec is not None:
                    return None
                v = v.value
            part = _fold(v, consts)
            if part is None:
                return None
            parts.append(part)
        return "".join(parts)
    return None


def _snake_values(node: ast.expr, paths: list[str], rules: list[str], consts: dict[str, str]) -> bool:
    """The paths and the ``rules.<name>.output`` references in a directive's value: whether all of it could be read. A value
    the scan can't work out without running the code (a variable, an input function, ``config[...]``) is left out."""
    if (text := _fold(node, consts)) is not None:
        paths.append(text)
        return True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all([_snake_values(e, paths, rules, consts) for e in node.elts])
    if isinstance(node, ast.Dict):
        return all([_snake_values(e, paths, rules, consts) for e in node.values])
    if isinstance(node, ast.Call):
        name = _call_name(node.func)
        if name in _WRAPPERS and node.args:
            return _snake_values(node.args[0], paths, rules, consts)
        if name == "multiext" and node.args:
            parts = [_fold(a, consts) for a in node.args]
            if any(p is None for p in parts):
                return False
            prefix, *exts = parts
            paths.extend(prefix + e for e in exts)  # type: ignore[operator]
            return True
        if name in _EXPANDS and node.args:
            first = node.args[0]
            patterns = ([p] if (p := _fold(first, consts)) is not None else
                        [q for e in first.elts if (q := _fold(e, consts)) is not None]
                        if isinstance(first, (ast.List, ast.Tuple)) else None)
            if patterns is None or isinstance(first, (ast.List, ast.Tuple)) and len(patterns) != len(first.elts):
                return False
            values = {k.arg: _strings(k.value) for k in node.keywords if k.arg and k.arg != "allow_missing"}
            known = {k: v for k, v in values.items() if v is not None}
            zipped = len(node.args) > 1 and isinstance(node.args[1], ast.Name) and node.args[1].id == "zip"
            combos = (list(zip(*known.values())) if zipped else list(itertools.product(*known.values()))) if known else [()]
            for p in patterns:
                try:  # a name without a literal value stays a wildcard, as {{sample}} does
                    paths.extend(p.format_map(_KeepWildcards(zip(known, c))) for c in combos)
                except (KeyError, IndexError, ValueError, TypeError, AttributeError):
                    paths.append(p)  # one format can't fill (a constraint, a format spec): every wildcard stays
            return True
        return False
    if isinstance(node, (ast.Attribute, ast.Subscript)):
        chain, cur = [], node
        while isinstance(cur, (ast.Attribute, ast.Subscript)):
            if isinstance(cur, ast.Attribute):
                chain.append(cur.attr)
            cur = cur.value
        chain.reverse()
        if isinstance(cur, ast.Name) and cur.id == "rules" and len(chain) >= 2 and chain[1] == "output":
            rules.append(chain[0])
            return True
    return False


class _KeepWildcards(dict):
    """``str.format_map`` values that leave a name without a value as the wildcard it was."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _directive(texts: list[str], consts: dict[str, str] | None = None) -> tuple[list[str], list[str], bool]:
    """Paths and referenced rules of an ``input:`` or ``output:``, and whether all of it could be read; _Unreadable for a
    value that isn't Python, which Snakemake couldn't parse either. Values the scan can't work out (a variable that is no
    string constant, an input function, ``config[...]``) are left out, and make it incomplete."""
    paths: list[str] = []
    rules: list[str] = []
    complete = True
    for text in texts:
        try:
            call = ast.parse(f"f(\n{text}\n)", mode="eval").body
        except SyntaxError as e:
            raise _Unreadable("an input: or output: that isn't Python") from e
        assert isinstance(call, ast.Call)
        values = [a.value if isinstance(a, ast.Starred) else a for a in call.args]
        values += [k.value for k in call.keywords if k.arg is not None]
        complete &= all([_snake_values(v, paths, rules, consts or {}) for v in values])
        complete &= all(k.arg is not None for k in call.keywords)  # **spread: names unknown
    return paths, rules, complete


def _norm(path: str) -> str:
    p = posixpath.normpath(path.replace("\\", "/"))
    return p.removeprefix("./")


def _wild(path: str) -> bool:
    return _WILDCARD.search(path) is not None


@lru_cache(maxsize=1024)
def _matcher(path: str, strict: bool) -> re.Pattern[str]:
    """A regex for the files a path with wildcards stands for: each wildcard is ``.+``, as in Snakemake, or with ``strict``
    its constraint where it has one."""
    parts, pos = [], 0
    for m in _WILDCARD.finditer(path):
        parts += [re.escape(path[pos:m.start()]), f"(?:{m.group(2)})" if strict and m.group(2) else ".+"]
        pos = m.end()
    parts.append(re.escape(path[pos:]))
    try:
        return re.compile("".join(parts), re.S)
    except re.error as e:  # a constraint that isn't a regex: Snakemake couldn't use it either
        raise _Unreadable(f"a wildcard constraint in {path!r}") from e


def _constrained(path: str) -> bool:
    return any(m.group(2) for m in _WILDCARD.finditer(path))


def _shape(path: str) -> str:
    """A path with each wildcard reduced to its constraint: two paths of one shape stand for the same files."""
    return _WILDCARD.sub(lambda m: "{" + (m.group(2) or "").strip() + "}", path)


def _producers(path: str, outputs: dict[str, set[str]], constrained: Iterable[str] = ()) -> set[str]:
    """The rule that makes ``path``, by output (none: a file of the package). A path with wildcards stands for every file
    that fits it, and is made by the rule whose output fits them all (``results/{s}.csv`` fits ``results/{sample}.csv`` and
    ``results/{s}_x.csv``). _Unreadable when that can't be settled without running Snakemake: two rules could make it
    (Snakemake would then need a ``ruleorder``, which this scan doesn't read), an output fits only some of the files, or
    wildcard constraints may keep an output from fitting them all: one written into it (``{s,[0-9]+}``) unless the path
    has the same ones in the same places, or one of ``constrained``, the rules a ``wildcard_constraints:`` applies to."""
    found: set[str] = set()
    elsewhere = set(constrained)
    if not _wild(path):
        for out, rules in outputs.items():
            if out == path:
                found |= rules
            elif _wild(out) and _matcher(out, True).fullmatch(path):
                if rules & elsewhere:
                    raise _Unreadable(f"wildcard_constraints may keep {out!r} from making {path!r}")
                found |= rules
    else:
        hole = "\0"  # stands in for a wildcard's value: no path has it
        probe = _WILDCARD.sub(hole, path)
        for out, rules in outputs.items():
            if _wild(out) and _matcher(out, False).fullmatch(probe):  # out fits every file path stands for, constraints aside
                if rules & elsewhere or (_constrained(out) and _shape(out) != _shape(path)):
                    raise _Unreadable(f"the wildcard constraints of {out!r} may keep it from making all of {path!r}")
                found |= rules
            elif (_matcher(path, False).fullmatch(_WILDCARD.sub(hole, out)) if _wild(out)
                  else _matcher(path, True).fullmatch(out)):  # out makes some of them
                raise _Unreadable(f"the output {out!r} makes only some of {path!r}")
    if len(found) > 1:
        raise _Unreadable(f"{sorted(found)} could all make {path!r}")
    return found


#: A ``wildcard_constraints:`` at the start of a line, in a rule or for the whole workflow.
_CONSTRAINTS = re.compile(r"^[ \t]*wildcard_constraints[ \t]*:", re.M)


def snakefile_io(source: str) -> tuple[set[str], set[str]]:
    """(reads, writes): the literal paths that the rules' ``input:`` and ``output:`` name, normalized, without paths with
    wildcards, which stand for files rather than name one. Whatever a rule does with them (``run:``, ``shell:``,
    ``script:``) this doesn't read, and an ``input:`` or ``output:`` that isn't Python is left out; nothing when the
    Snakefile can't be tokenized."""
    try:
        blocks = _snake_blocks(source)
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return set(), set()
    reads: set[str] = set()
    writes: set[str] = set()
    consts = _constants(source)
    for _, directives in blocks:
        for key, into in (("input", reads), ("output", writes)):
            try:
                paths, _, _ = _directive(directives.get(key, []), consts)
            except _Unreadable:
                continue
            into.update(_norm(p) for p in paths if not _wild(p))
    return reads, writes


def extract_snakemake_dag(source: str, step_ids: set[str]) -> dict[str, list[str]]:
    """By step id, the steps it uses, from the rules of a ``Snakefile``: every step found, with [] when it uses none, except
    those whose ``input:`` the scan can't read in full (a value that is neither a literal, a string constant of the
    Snakefile, ``+`` of them nor an f-string of them) or that use a file the rule with such an ``output:`` may make. {} when
    the code can't be scanned (an unclosed string or bracket, inconsistent indentation, an ``input:`` or ``output:`` that isn't
    Python) or the rule that makes a file can't be settled (see ``_producers``)."""
    try:
        blocks = _snake_blocks(source)
        consts = _constants(source)
        producers: dict[str, set[str]] = {}
        wanted: dict[str, tuple[list[str], list[str]]] = {}
        unread_inputs: set[str] = set()  # rules with an input: the scan can't read in full
        unread_outputs = False  # some rule's output: can't be read in full: it may make any file no rule is known to make
        for name, directives in blocks:
            outputs, _, complete = _directive(directives.get("output", []), consts)
            unread_outputs |= not complete
            for p in outputs:
                producers.setdefault(_norm(p), set()).add(name)
            inputs, refs, complete = _directive(directives.get("input", []), consts)
            if not complete:
                unread_inputs.add(name)
            prev = wanted.get(name, ([], []))
            wanted[name] = (prev[0] + inputs, prev[1] + refs)
        # The rules whose wildcards a wildcard_constraints: narrows: its own, or every rule when one is outside the rules
        constrained = {name for name, directives in blocks if "wildcard_constraints" in directives}
        if len(_CONSTRAINTS.findall(source)) > sum("wildcard_constraints" in d for _, d in blocks):
            constrained = {name for name, _ in blocks}
        uses: dict[str, set[str]] = {}
        unsettled = set(unread_inputs)
        for name, (inputs, refs) in wanted.items():
            used = {r for r in refs if r in wanted}
            for p in inputs:
                made_by = _producers(_norm(p), producers, constrained)
                if not made_by and unread_outputs:
                    unsettled.add(name)  # a file of the package, or one the rule with the unread output: makes
                used |= made_by
            uses[name] = used
    except (tokenize.TokenError, SyntaxError, IndentationError, _Unreadable):
        return {}
    for name, used in uses.items():
        used.discard(name)
    canonical = _canonical(step_ids)
    step_of = {n: canonical[n.lower()] for n in uses if n.lower() in canonical}
    return _resolve(uses, step_of, unsettled)
