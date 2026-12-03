"""Does a patch to author code change nothing but file paths? Used to allow a ``path_portability`` patch to be recorded as not
changing the outputs.

Fails closed: code it can't parse, and anything it doesn't recognise, is not accepted. The two versions must be the same token for
token, comments included, except for string literals that are the path argument of a recognised reading call. Whether the new path
is the same file as the old one is decided in repairs.py, which knows the inputs.
"""
from __future__ import annotations

import ast
import io
import re
import tokenize
from dataclasses import dataclass, field
from typing import Literal

#: Reading calls whose first argument (or one of these named arguments) is a path.
R_READS = frozenset({"read.csv", "read.csv2", "read.table", "read.delim", "read.delim2", "read_csv", "read_csv2", "read_tsv", "read_delim",
                     "read_table", "read_rds", "readRDS", "read_excel", "read_xlsx", "read_xls", "read_dta", "read_stata", "read_sav",
                     "read_spss", "read_sas", "read_parquet", "read_feather", "fread", "load", "source"})
R_PATH_ARGS = frozenset({"file", "path", "input"})
PY_MODULES = frozenset({"pandas", "polars", "pyreadstat", "pyreadr", "geopandas", "numpy"})
PY_READS = frozenset({"read_csv", "read_table", "read_excel", "read_stata", "read_spss", "read_sas", "read_sas7bdat", "read_dta", "read_sav",
                      "read_parquet", "read_feather", "read_json", "read_pickle", "read_file", "read_r", "loadtxt", "genfromtxt", "load"})
PY_PATH_ARGS = frozenset({"filepath_or_buffer", "path_or_buf", "path", "io", "file", "fname", "source", "filename_path"})

Kind = Literal["file", "here", "dir"]


class NotPathOnly(ValueError):
    """The patch changes something other than the paths of recognised reading calls, or that can't be established."""


@dataclass(frozen=True)
class PathChange:
    old: str
    new: str
    kind: Kind  # file: relative to the working directory · here: relative to the project root · dir: a working directory


@dataclass(frozen=True)
class Changes:
    paths: list[PathChange]
    dir_changes: int = 0  # how often the code sets its working directory; relative paths then can't be resolved from the outside


def path_changes(old: str, new: str, suffix: str) -> Changes:
    """The paths that differ between two versions of a script, or NotPathOnly."""
    suffix = suffix.lower()
    if suffix == ".r":
        found = _r_changes(old, new)
    elif suffix == ".py":
        found = _py_changes(old, new)
    elif suffix == ".do":
        found = _stata_changes(old, new)
    elif suffix in (".rmd", ".qmd"):
        found = _chunk_changes(old, new)
    else:
        raise NotPathOnly(f"path changes in {suffix or 'such'} files can't be verified")
    if not found.paths:
        raise NotPathOnly("no path changes")
    return found


# ---------- R ----------


@dataclass
class Token:
    kind: Literal["id", "str", "op", "nl", "comment"]
    text: str  # a string's value


_R_RAW = re.compile(r"""[rR](["'])(-*)([\[({])""")
_R_ID = re.compile(r"(?:[^\W\d_]|\.)[\w.]*")
_R_NUM = re.compile(r"(?:0[xX][0-9a-fA-F]+|(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)[Li]?")
_R_OPS = re.compile(r"<<-|->>|\|>|<-|->|<=|>=|==|!=|&&|\|\||:::|::|:=|\\|[-+*/^<>=!&|~?:$@,;(){}\[\]]")
_CLOSE = {"(": ")", "[": "]", "{": "}"}


def r_tokens(code: str) -> list[Token]:
    out: list[Token] = []
    i, n = 0, len(code)
    while i < n:
        c = code[i]
        if c in "\r\n":
            i += 2 if code.startswith("\r\n", i) else 1
            out.append(Token("nl", "\n"))
        elif c in " \t\f\xa0﻿":
            i += 1
        elif c == "#":
            j = i
            while j < n and code[j] not in "\r\n":
                j += 1
            out.append(Token("comment", code[i:j]))
            i = j
        elif m := _R_RAW.match(code, i):
            end = _CLOSE[m[3]] + m[2] + m[1]
            j = code.find(end, m.end())
            if j < 0:
                raise NotPathOnly("unterminated string")
            out.append(Token("str", code[m.end():j]))
            i = j + len(end)
        elif c in "\"'":
            j, value = i + 1, []
            while j < n and code[j] != c:
                if code[j] == "\\" and j + 1 < n:
                    value.append("\\" if code[j + 1] == "\\" else code[j:j + 2])  # other escapes stay as written
                    j += 2
                else:
                    value.append(code[j])
                    j += 1
            if j >= n:
                raise NotPathOnly("unterminated string")
            out.append(Token("str", "".join(value)))
            i = j + 1
        elif c == "`":
            j = code.find("`", i + 1)
            if j < 0:
                raise NotPathOnly("unterminated name")
            out.append(Token("id", code[i + 1:j]))
            i = j + 1
        elif c == "%":
            j = code.find("%", i + 1)
            if j < 0 or "\n" in code[i:j]:
                raise NotPathOnly("unterminated operator")
            out.append(Token("op", code[i:j + 1]))
            i = j + 1
        elif m := (_R_NUM.match(code, i) or _R_ID.match(code, i)):
            out.append(Token("id", m[0]))
            i = m.end()
        elif m := _R_OPS.match(code, i):
            out.append(Token("op", m[0]))
            i = m.end()
        else:
            raise NotPathOnly(f"unexpected character {c!r}")
    return out


@dataclass
class _Arg:
    name: str | None = None
    tokens: list[int] = field(default_factory=list)  # indexes of the argument's own tokens (without its name)


@dataclass
class _Call:
    name: str | None
    args: list[_Arg] = field(default_factory=lambda: [_Arg()])


def r_calls(tokens: list[Token]) -> tuple[list[_Call], set[str]]:
    """Every call with its arguments, and the names the code defines itself."""
    calls: list[_Call] = []
    defined: set[str] = set()
    sig = [i for i, t in enumerate(tokens) if t.kind not in ("nl", "comment")]
    stack: list[tuple[str, _Call | None]] = []
    for k, i in enumerate(sig):
        t = tokens[i]
        prev = tokens[sig[k - 1]] if k else None
        if t.kind == "op" and t.text in ("<-", "<<-", "=") and prev and prev.kind in ("id", "str") and not (t.text == "=" and stack and stack[-1][1]):
            defined.add(prev.text)
        if t.kind == "op" and t.text in ("->", "->>") and k + 1 < len(sig):
            defined.add(tokens[sig[k + 1]].text)
        if t.kind == "op" and t.text in ")]}":
            if not stack or _CLOSE[stack[-1][0]] != t.text:
                raise NotPathOnly("unbalanced brackets")
            stack.pop()
        for _, call in stack:  # an argument holds everything nested in it
            if call is not None and not (t.kind == "op" and t.text == "," and call is stack[-1][1]):
                call.args[-1].tokens.append(i)
        if t.kind != "op":
            continue
        if t.text in _CLOSE:
            call = None
            if t.text == "(":
                before = tokens[sig[k - 2]] if k > 1 else None
                plain = prev is not None and prev.kind == "id" and not (before and before.kind == "op" and before.text in ("$", "@"))
                call = _Call(prev.text if plain else None)
                calls.append(call)
            stack.append((t.text, call))
        elif t.text == "," and stack and stack[-1][1]:
            stack[-1][1].args.append(_Arg())
    if stack:
        raise NotPathOnly("unbalanced brackets")
    for call in calls:
        for a in call.args:
            if len(a.tokens) > 2 and tokens[a.tokens[0]].kind in ("id", "str") and tokens[a.tokens[1]].text == "=" and tokens[a.tokens[1]].kind == "op":
                a.name, a.tokens = tokens[a.tokens[0]].text, a.tokens[2:]
    return calls, defined


def _r_changes(old: str, new: str) -> Changes:
    a, b = r_tokens(old), r_tokens(new)
    if len(a) != len(b) or any(x.kind != y.kind or (x.kind != "str" and x.text != y.text) for x, y in zip(a, b)):
        raise NotPathOnly("more than string literals changed")
    calls, defined = r_calls(a)
    changed = {i for i, (x, y) in enumerate(zip(a, b)) if x.text != y.text}
    paths: list[PathChange] = []
    explained: set[int] = set()
    for call in calls:
        if call.name is None or call.name in defined:
            continue
        if call.name == "here":
            own = [arg.tokens[0] for arg in call.args if arg.name is None and len(arg.tokens) == 1 and a[arg.tokens[0]].kind == "str"]
            if len(own) == len(call.args) and changed & set(own):
                paths.append(PathChange("/".join(a[i].text for i in own), "/".join(b[i].text for i in own), "here"))
                explained |= changed & set(own)
            continue
        if call.name != "setwd" and call.name not in R_READS:
            continue
        named = {"dir"} if call.name == "setwd" else R_PATH_ARGS
        for pos, arg in enumerate(call.args):
            is_path = arg.name in named if arg.name else pos == 0
            if is_path and len(arg.tokens) == 1 and arg.tokens[0] in changed:
                i = arg.tokens[0]
                paths.append(PathChange(a[i].text, b[i].text, "dir" if call.name == "setwd" else "file"))
                explained.add(i)
    if changed - explained:
        raise NotPathOnly("a string changed that is not the path of a recognised reading call")
    return Changes(paths, sum(t.kind == "id" and t.text == "setwd" for t in a))


# ---------- Python ----------


def _py_masked(code: str) -> list[tuple[int, str]]:
    try:
        return [(t.type, "" if t.type == tokenize.STRING else t.string) for t in tokenize.generate_tokens(io.StringIO(code).readline)]
    except (tokenize.TokenError, SyntaxError, ValueError) as e:
        raise NotPathOnly(f"can't be parsed: {e}")


def _py_changes(old: str, new: str) -> Changes:
    if _py_masked(old) != _py_masked(new):
        raise NotPathOnly("more than string literals changed")
    try:
        trees = ast.parse(old), ast.parse(new)
    except (SyntaxError, ValueError, RecursionError) as e:
        raise NotPathOnly(f"can't be parsed: {e}")
    nodes = [list(ast.walk(t)) for t in trees]
    if [type(x) for x in nodes[0]] != [type(x) for x in nodes[1]]:
        raise NotPathOnly("more than string literals changed")
    modules: dict[str, str] = {}
    functions: dict[str, str] = {}
    bound: list[str] = []
    for x in nodes[0]:
        if isinstance(x, ast.Import):
            for al in x.names:
                modules[al.asname or al.name] = al.name
                bound.append(al.asname or al.name)
        elif isinstance(x, ast.ImportFrom):
            for al in x.names:
                if x.level == 0 and x.module in PY_MODULES:
                    functions[al.asname or al.name] = al.name
                bound.append(al.asname or al.name)
        elif isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.append(x.name)
        elif isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store):
            bound.append(x.id)
        elif isinstance(x, ast.arg):
            bound.append(x.arg)

    def reads(call: ast.Call) -> bool:
        f = call.func
        if isinstance(f, ast.Name):
            if f.id == "open" and "open" not in bound:
                mode = call.args[1] if len(call.args) > 1 else next((k.value for k in call.keywords if k.arg == "mode"), None)
                return mode is None or (isinstance(mode, ast.Constant) and isinstance(mode.value, str) and set(mode.value) <= set("rbt"))
            return functions.get(f.id) in PY_READS and bound.count(f.id) == 1
        return (isinstance(f, ast.Attribute) and f.attr in PY_READS and isinstance(f.value, ast.Name)
                and modules.get(f.value.id) in PY_MODULES and bound.count(f.value.id) == 1)

    allowed: set[int] = set()
    for x in nodes[0]:
        if isinstance(x, ast.Call) and not any(isinstance(p, ast.Starred) for p in x.args[:1]) and reads(x):
            allowed |= {id(p) for p in x.args[:1]}
            allowed |= {id(k.value) for k in x.keywords if k.arg in PY_PATH_ARGS and not x.args}
    paths = []
    for x, y in zip(*nodes):
        if isinstance(x, ast.Constant) and (type(x.value) is not type(y.value) or x.value != y.value):
            if id(x) not in allowed or not (isinstance(x.value, str) and isinstance(y.value, str)):
                raise NotPathOnly("a string changed that is not the path of a recognised reading call")
            paths.append(PathChange(x.value, y.value, "file"))
    return Changes(paths, sum((isinstance(x, ast.Attribute) and x.attr == "chdir") or (isinstance(x, ast.alias) and x.name == "chdir") for x in nodes[0]))


# ---------- Stata ----------

# One whole command on one line. The literal is the file, not part of the options; macros (` and $) could be anything.
_STATA_HEAD = r"^\s*(?:(?:cap(?:ture)?|qui(?:etly)?|noi(?:sily)?)\s+)*"
_LIT = r'"(?P<path>[^"`$]*)"'
_STATA = [re.compile(_STATA_HEAD + p + r"(?P<rest>(?:\s.*|,.*)?)$") for p in (
    rf"(?:use|do|run|include)\s+{_LIT}",
    rf"use\s+[\w\s*?~.-]*?\s*using\s+{_LIT}",
    rf"import\s+(?:delimited|excel|spss|sas)\s+(?:[\w\s*?~.-]*?\s*using\s+)?{_LIT}",
)]
_STATA_CD = re.compile(_STATA_HEAD + r"cd\b", re.MULTILINE)


def _lines(text: str) -> list[str]:
    return re.split(r"\r\n|\r|\n", text)


def _stata_changes(old: str, new: str) -> Changes:
    a, b = _lines(old), _lines(new)
    if len(a) != len(b):
        raise NotPathOnly("lines were added or removed")
    if any(re.match(r"\s*#d", line) for line in a):
        raise NotPathOnly("the script changes Stata's command delimiter")
    paths = []
    for i, (x, y) in enumerate(zip(a, b)):
        if x == y:
            continue
        if (i and a[i - 1].rstrip().endswith("///")) or "//" in x.partition('"')[0] or "/*" in x or "/*" in y:
            raise NotPathOnly("a changed line is part of a longer command or a comment")
        hit = next((p for p in _STATA if (p.match(x) and p.match(y))), None)
        if hit is None:
            raise NotPathOnly("a changed line is not a recognised reading command")
        mx, my = hit.match(x), hit.match(y)
        if x[:mx.start("path")] != y[:my.start("path")] or x[mx.end("path"):] != y[my.end("path"):]:
            raise NotPathOnly("more than the path changed")
        paths.append(PathChange(mx["path"], my["path"], "file"))
    return Changes(paths, len(_STATA_CD.findall("\n".join(a))))


# ---------- R Markdown and Quarto ----------

_FENCE = re.compile(r"^\s*(`{3,}|~{3,})\s*\{\s*(\w+)\b[^}]*\}\s*$")


def code_chunks(text: str) -> list[tuple[str, int, int]]:
    """(language, first line, line after the last) of every executable chunk; 0-based, without the fences."""
    out, lines = [], _lines(text)
    i = 0
    while i < len(lines):
        m = _FENCE.match(lines[i])
        if not m:
            i += 1
            continue
        end = next((j for j in range(i + 1, len(lines)) if lines[j].strip().startswith(m[1]) and not lines[j].strip().strip(m[1][0])), len(lines))
        out.append((m[2].lower(), i + 1, end))
        i = end + 1
    return out


def _chunk_changes(old: str, new: str) -> Changes:
    a, b = _lines(old), _lines(new)
    chunks = code_chunks(old)
    if len(a) != len(b) or code_chunks(new) != chunks:
        raise NotPathOnly("lines or code chunks were added or removed")
    inside = {i for _, start, end in chunks for i in range(start, end)}
    if any(a[i] != b[i] for i in range(len(a)) if i not in inside):
        raise NotPathOnly("text outside the code chunks changed")
    paths: list[PathChange] = []
    dir_changes = 0
    defined_elsewhere: set[str] = set()
    for lang, start, end in chunks:
        x, y = "\n".join(a[start:end]), "\n".join(b[start:end])
        if x == y:
            dir_changes += len(re.findall(r"\bsetwd\b|\bchdir\b|root\.dir", x))
            if lang == "r":
                defined_elsewhere |= set(re.findall(r"([\w.]+)\s*(?:<<?-|=)\s*function\b", x))
            continue
        if lang != "r":  # names a Python chunk uses are bound in other chunks
            raise NotPathOnly(f"path changes in {lang} chunks can't be verified")
        found = _r_changes(x, y)
        paths += found.paths
        dir_changes += found.dir_changes + len(re.findall(r"root\.dir", x))
    if defined_elsewhere & (R_READS | {"here", "setwd"}):
        raise NotPathOnly("the document defines its own version of a reading function")
    return Changes(paths, dir_changes)
