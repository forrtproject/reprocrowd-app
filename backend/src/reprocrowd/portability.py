"""Does a patch to author code do nothing but what its category says? Used to allow a mechanical patch to be recorded as not
changing the outputs.

Fails closed: code it can't parse, and anything it doesn't recognise, is not accepted.

- path_portability: the two versions are the same token for token, comments included, except for string literals that are the
  path argument of a recognised reading call. Whether the new path is the same file as the old one is decided in repairs.py,
  which knows the inputs.
- output_dir_creation, encoding and non_interactive (``verify_mechanical``; R, R Markdown and Quarto R chunks, Python): whole
  statements that create a folder named by a literal are added; a literal encoding is added to a recognised reading or writing
  call; standalone interactive calls, whose value is unused, are removed, commented out or guarded.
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


class NotMechanical(ValueError):
    """The patch does something its category doesn't cover, or what it does can't be established."""


class NotPathOnly(NotMechanical):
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
    raw: str = field(default="", compare=False)  # a string as written, so that "\\n" and "\n" differ

    def same(self, other: Token) -> bool:
        return (self.kind, self.text, self.raw) == (other.kind, other.text, other.raw)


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
            out.append(Token("str", code[m.end():j], code[m.end():j].replace("\\", "\\\\")))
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
            out.append(Token("str", "".join(value), code[i + 1:j]))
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
    changed = {i for i, (x, y) in enumerate(zip(a, b)) if not x.same(y)}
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


# ---------- output_dir_creation, encoding, non_interactive ----------

#: Encodings that only say how bytes are read as text. Others (utf-7, unicode_escape, zlib, …) can rewrite data.
ENCODINGS = frozenset({"utf-8", "utf8", "utf-8-sig", "utf-8-bom", "utf_8", "utf_8_sig", "ascii", "us-ascii", "latin1", "latin-1", "latin_1", "utf-16",
                       "utf-16le", "utf-16be", "macintosh", "macroman", "mac_roman", "cp437", "cp850", "shift_jis", "gbk", "gb2312", "gb18030",
                       "big5", "euc-jp", "euc-kr"} | {f"iso-8859-{i}" for i in range(1, 16)} | {f"{p}125{i}" for p in ("cp", "windows-") for i in range(9)})
R_ENCODED = frozenset({"read.csv", "read.csv2", "read.table", "read.delim", "read.delim2", "read_csv", "read_csv2", "read_tsv", "read_delim",
                       "read_table", "readLines", "read_lines", "fread", "scan", "file", "source", "read_dta", "read_stata", "read_sav", "read_spss",
                       "read_sas", "write.csv", "write.csv2", "write.table"})
R_LOCALE = frozenset({"read_csv", "read_csv2", "read_tsv", "read_delim", "read_table", "read_lines"})
PY_INTERACTIVE = "input"
#: An R statement can't end in these.
_R_OPEN = frozenset({"<-", "<<-", "->", "->>", "=", ":=", "+", "-", "*", "/", "^", "<", ">", "<=", ">=", "==", "!=", "&", "&&", "|", "||", "!", "~", "?",
                     ":", "::", ":::", "$", "@", "|>", ",", "\\"})
#: rstudioapi functions that only show something or ask: others (jobRunScript, sourceFile, …) can be steps of the analysis.
_RSTUDIO = frozenset({"viewer", "navigateToFile", "previewRd", "showDialog", "showPrompt", "showQuestion", "askForPassword", "askForSecret",
                      "selectFile", "selectDirectory", "documentSave", "documentSaveAll", "updateDialog"})
#: No calls, assignments or other operators: evaluating these arguments does nothing.
_R_INERT = frozenset({"$", "@", "[", "]", ",", "=", ":", "-"})


def verify_mechanical(category: str, old: str, new: str, suffix: str) -> None:
    """NotMechanical unless the change is what ``category`` covers."""
    suffix = suffix.lower()
    if suffix == ".r":
        _R_VERIFY[category](old, new)
    elif suffix == ".py":
        _py_mechanical(category, old, new)
    elif suffix in (".rmd", ".qmd"):
        a, b = _chunked(old), _chunked(new)
        if a[0] != b[0] or [lang for lang, _ in a[1]] != [lang for lang, _ in b[1]]:
            raise NotMechanical("text outside the code chunks changed")
        if a == b:
            raise NotMechanical("no code changed")
        for (lang, x), (_, y) in zip(a[1], b[1]):
            if x != y and lang != "r":
                raise NotMechanical(f"changes in {lang} chunks can't be verified")
            if x != y:
                _R_VERIFY[category](x, y)
        _defines(r_tokens("\n".join(x for lang, x in a[1] if lang == "r")), _R_NAMES[category])  # in any chunk
    else:
        raise NotMechanical(f"{category} changes in {suffix or 'such'} files can't be verified")


def _chunked(text: str) -> tuple[list[str], list[tuple[str, str]]]:
    """(everything but the chunks' code, the chunks' code)"""
    lines, chunks = _lines(text), code_chunks(text)
    outside, at = [], 0
    for _, start, end in chunks:
        outside += [*lines[at:start], "\0"]
        at = end
    return outside + lines[at:], [(lang, "\n".join(lines[start:end])) for lang, start, end in chunks]


# R: compared as top-level statements. Anything inside brackets or braces has to stay as it is.


def _r_statements(tokens: list[Token]) -> list[list[Token]]:
    """Physical top-level lines (a line break inside brackets doesn't end one), without empty ones."""
    out: list[list[Token]] = [[]]
    depth = 0
    for t in tokens:
        if t.kind == "op" and t.text in _CLOSE:
            depth += 1
        elif t.kind == "op" and t.text in ")]}":
            depth -= 1
            if depth < 0:
                raise NotMechanical("unbalanced brackets")
        if depth == 0 and t.kind == "nl":
            out.append([])
        else:
            out[-1].append(t)
    if depth:
        raise NotMechanical("unbalanced brackets")
    return [x for x in out if x]


def _same(a: list[Token], b: list[Token]) -> bool:
    return len(a) == len(b) and all(x.same(y) for x, y in zip(a, b))


def _code(line: list[Token]) -> list[Token]:
    return [t for t in line if t.kind not in ("nl", "comment")]


def _r_complete(line: list[Token] | None) -> bool:
    """Whether the next line starts a new statement: the line doesn't end in an operator, a condition or the like."""
    code = _code(line or [])
    if not code:
        return line is None
    last = code[-1]
    if last.kind == "op" and (last.text in _R_OPEN or last.text.startswith("%")):
        return False
    if last.kind == "id" and last.text in ("else", "repeat", "function", "in"):
        return False
    if last.kind == "op" and last.text == ")":
        depth = 0
        for k in range(len(code) - 1, -1, -1):
            if code[k].kind == "op" and code[k].text in ")]}":
                depth += 1
            elif code[k].kind == "op" and code[k].text in _CLOSE:
                depth -= 1
                if depth == 0:
                    return not (k and (code[k - 1].kind, code[k - 1].text) in {("id", "if"), ("id", "for"), ("id", "while"), ("id", "function"), ("op", "\\")})
        return False
    return True


def _before(lines: list[list[Token]], i: int) -> list[Token] | None:
    """The closest line with code before line i."""
    return next((x for x in reversed(lines[:i]) if _code(x)), None)


def _text(line: list[Token]) -> list[tuple[str, str]]:
    return [(t.kind, t.text) for t in line]


def _defines(tokens: list[Token], names: set[str]) -> None:
    """The script must not give these functions another meaning, by assignment or by name (assign, setMethod, …)."""
    _, defined = r_calls(tokens)
    if hit := names & (defined | {t.text for t in tokens if t.kind == "str"}):
        raise NotMechanical(f"the script has its own {sorted(hit)[0]}")


def _safe_folder(path: str, raw: str | None = None) -> bool:
    return bool(path) and "\\" not in (raw if raw is not None else path) and not re.match(r"[/~]|[A-Za-z]:", path) and ".." not in path.split("/") and \
        re.search(r"[\x00-\x1f%$`]", path) is None


def _r_mkdir(line: list[Token]) -> bool:
    """dir.create("a/b", showWarnings = FALSE, recursive = TRUE), also as: if (!dir.exists("a/b")) dir.create(…)"""
    if any(t.kind == "comment" or t.kind == "nl" for t in line):
        return False
    guard = None
    if _text(line[:4]) == [("id", "if"), ("op", "("), ("op", "!"), ("id", "dir.exists")] and len(line) > 8 and \
            _text(line[4:5] + line[6:8]) == [("op", "("), ("op", ")"), ("op", ")")] and line[5].kind == "str":
        guard, line = line[5], line[8:]
    if len(line) < 4 or _text(line[:2]) != [("id", "dir.create"), ("op", "(")] or line[2].kind != "str" or not _safe_folder(line[2].text, line[2].raw):
        return False
    if (guard and not guard.same(line[2])) or _text(line[-1:]) != [("op", ")")]:
        return False
    rest = line[3:-1]
    if len(rest) % 4:
        return False
    options = [_text(rest[k:k + 4]) for k in range(0, len(rest), 4)]
    return all(o[0] == ("op", ",") and o[1] in (("id", "showWarnings"), ("id", "recursive")) and o[2] == ("op", "=") and
               o[3] in (("id", "TRUE"), ("id", "FALSE")) for o in options) and len({o[1] for o in options}) == len(options)


def _r_output_dirs(old: str, new: str) -> None:
    a, b = _r_statements(r_tokens(old)), _r_statements(r_tokens(new))
    _defines(r_tokens(old), _R_NAMES["output_dir_creation"])
    i = added = 0
    for k, line in enumerate(b):
        if i < len(a) and _same(a[i], line):
            i += 1
        elif _r_mkdir(line) and _r_complete(_before(b, k)):
            added += 1
        else:
            raise NotMechanical("something other than a statement that creates a folder was added or changed")
    if i < len(a) or not added:
        raise NotMechanical("lines were removed, or none was added")


def _r_interactive(line: list[Token]) -> bool:
    """A statement that is only an interactive call: View(d), readline("Press enter"), file.choose(), rstudioapi::viewer(x), or
    setwd to the folder of the script open in RStudio."""
    code = _code(line)
    text = [t.text for t in code if t.kind != "str"]
    editor = [["setwd", "(", "dirname", "(", "rstudioapi", "::", f, "(", ")", "$", "path", ")", ")"] for f in ("getActiveDocumentContext", "getSourceEditorContext")]
    if text in editor and len(text) == len(code):
        return True
    if text[:2] in (["utils", "::"], ["base", "::"]) and len(code) > 3 and code[2].text in ("View", "readline", "file.choose"):
        code = code[2:]
    elif text[:2] == ["rstudioapi", "::"] and len(code) > 3 and code[2].text in _RSTUDIO:
        code = [Token("id", "View"), *code[3:]]
    if len(code) < 3 or code[0].kind != "id" or code[0].text not in ("View", "readline", "file.choose"):
        return False
    if _text(code[1:2] + code[-1:]) != [("op", "("), ("op", ")")]:
        return False
    return all(t.kind in ("id", "str") or t.text in _R_INERT for t in code[2:-1])


def _r_guarded(old: list[Token], new: list[Token]) -> bool:
    head = [("id", "if"), ("op", "("), ("id", "interactive"), ("op", "("), ("op", ")"), ("op", ")")]
    if _text(new[:6]) != head:
        return False
    body = new[6:]
    return _same(body, old) or (_text(body[:1] + body[-1:]) == [("op", "{"), ("op", "}")] and _same([t for t in body[1:-1] if t.kind != "nl"], old))


def _r_non_interactive(old: str, new: str) -> None:
    a, b = _r_statements(r_tokens(old)), _r_statements(r_tokens(new))
    _defines(r_tokens(old), _R_NAMES["non_interactive"])
    k = changed = 0
    for i, line in enumerate(a):
        if k < len(b) and _same(line, b[k]):
            k += 1
            continue
        if not (_r_interactive(line) and _r_complete(_before(a, i))):
            raise NotMechanical("something other than a standalone interactive call changed")
        changed += 1
        if k < len(b) and _r_guarded(line, b[k]):
            k += 1
        elif k < len(b) and len(b[k]) == 1 and b[k][0].kind == "comment" and _same(_comment_code(b[k][0].text), line):
            k += 1
    if k < len(b) or not changed:
        raise NotMechanical("something other than standalone interactive calls changed")


def _comment_code(text: str) -> list[Token]:
    try:
        return r_tokens(text.lstrip("#"))
    except NotMechanical:
        return []


def _r_encoding(old: str, new: str) -> None:
    a, b = r_tokens(old), r_tokens(new)
    calls, _ = r_calls(b)
    _defines(a, _R_NAMES["encoding"])
    slices: dict[int, int] = {}  # index of the comma before an added argument → its last token
    for call in calls:
        if call.name not in R_ENCODED:
            continue
        for arg in call.args[1:]:
            own = [b[i] for i in arg.tokens]
            text = _text(own)
            plain = arg.name in ("encoding", "fileEncoding") and len(own) == 1 and own[0].kind == "str" and own[0].text.lower() in ENCODINGS
            if len(text) > 2 and text[:2] == [("id", "readr"), ("op", "::")]:
                text, own = text[2:], own[2:]
            nested = arg.name == "locale" and call.name in R_LOCALE and len(own) == 6 and own[4].kind == "str" and \
                own[4].text.lower() in ENCODINGS and text[:4] + text[5:] == [("id", "locale"), ("op", "("), ("id", "encoding"), ("op", "="), ("op", ")")]
            if plain or nested:
                start = arg.tokens[0] - 1
                while start >= 0 and not (b[start].kind == "op" and b[start].text == ","):
                    start -= 1
                slices[start] = arg.tokens[-1]
    i = k = added = 0
    while k < len(b):
        if i < len(a) and a[i].same(b[k]) and not (k in slices and not _same(a[i:i + slices[k] - k + 1], b[k:slices[k] + 1])):
            i, k = i + 1, k + 1
        elif k in slices:
            k, added = slices[k] + 1, added + 1
        else:
            raise NotMechanical("something other than an encoding of a recognised reading or writing call changed")
    if i < len(a) or not added:
        raise NotMechanical("code was removed, or no encoding was added")


_R_NAMES = {"output_dir_creation": {"dir.create", "dir.exists"}, "non_interactive": {"View", "readline", "file.choose", "interactive", "setwd", "dirname"},
            "encoding": {"locale"} | R_ENCODED}
_R_VERIFY = {"output_dir_creation": _r_output_dirs, "encoding": _r_encoding, "non_interactive": _r_non_interactive}


# Python: compared as syntax trees, after taking out what the category allows.

_COOKIE = re.compile(r"coding[:=]\s*([-\w.]+)")


def _py_mechanical(category: str, old: str, new: str) -> None:
    if [_COOKIE.findall(x) for x in _lines(old)[:2]] != [_COOKIE.findall(x) for x in _lines(new)[:2]]:
        raise NotMechanical("the declared encoding of the script changed")
    try:
        a, b = ast.parse(old), ast.parse(new)
        before = ast.dump(a)
        if before == ast.dump(b):
            raise NotMechanical("no code changed")
        if category == "encoding":
            kept = _py_strip_encoding(b, a)
        elif category == "output_dir_creation":
            one, two = _py_strip_statements(a, _py_mkdir(a)), _py_strip_statements(b, _py_mkdir(b))
            if two[1] <= one[1]:
                raise NotMechanical("no permitted directory creation was added")
            before, kept = one[0], two[0]
        else:  # taking the interactive calls out of both must leave the same program, and none may be added
            one, two = _py_strip_statements(a, _py_input(a)), _py_strip_statements(b, _py_input(b))
            if one[1] <= two[1]:
                raise NotMechanical("no interactive call was removed")
            before, kept = one[0], two[0]
    except (SyntaxError, ValueError, RecursionError) as e:
        raise e if isinstance(e, NotMechanical) else NotMechanical(f"can't be parsed: {e}")
    if before != kept:
        raise NotMechanical(f"something other than what {category} covers changed")


def _py_bound(tree: ast.AST) -> list[str]:
    out: list[str] = []
    for x in ast.walk(tree):
        if isinstance(x, (ast.Import, ast.ImportFrom)):
            out += [(al.asname or al.name).split(".")[0] for al in x.names]
        elif isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.append(x.name)
        elif isinstance(x, ast.Name) and isinstance(x.ctx, (ast.Store, ast.Del)):
            out.append(x.id)
        elif isinstance(x, ast.arg):
            out.append(x.arg)
        elif isinstance(x, (ast.Global, ast.Nonlocal)):
            out += x.names
        elif isinstance(x, ast.ExceptHandler) and x.name:
            out.append(x.name)
    return out


def _py_wild(tree: ast.AST) -> bool:
    """Names can be bound in ways the tree doesn't show."""
    return any(isinstance(x, ast.ImportFrom) and any(al.name == "*" for al in x.names) for x in ast.walk(tree)) or \
        any(isinstance(x, ast.Name) and x.id in ("globals", "locals", "vars", "setattr", "exec", "eval", "__builtins__", "builtins") for x in ast.walk(tree))


def _py_strip_statements(tree: ast.Module, allowed) -> tuple[str, int]:
    """(the tree without the allowed statements, how many there were)"""
    count = 0
    for node in list(ast.walk(tree)):
        for name in ("body", "orelse", "finalbody"):
            block = getattr(node, name, None)
            if not isinstance(block, list):
                continue
            kept = [x for i, x in enumerate(block) if not (allowed(x) and not (i == 0 and len(block) > 1 and _docstring(block[1])))]
            count += len(block) - len(kept)
            if len(kept) < len(block) and not kept and not isinstance(node, ast.Module):
                kept = [ast.Pass()]
            setattr(node, name, kept)
    return ast.dump(tree), count


def _docstring(x: ast.stmt) -> bool:
    return isinstance(x, ast.Expr) and isinstance(x.value, ast.Constant) and isinstance(x.value.value, str)


def _literal(x: ast.AST, kind: type) -> bool:
    return isinstance(x, ast.Constant) and type(x.value) is kind


def _py_mkdir(tree: ast.Module):
    bound, wild = _py_bound(tree), _py_wild(tree)
    imported = {}  # name → what its only binding imports
    for x in tree.body:
        if isinstance(x, ast.Import):
            imported |= {al.name: al.name for al in x.names if al.asname is None and "." not in al.name}
        elif isinstance(x, ast.ImportFrom) and x.level == 0:
            imported |= {al.name: f"{x.module}.{al.name}" for al in x.names if al.asname is None}

    def is_(name: str, what: str) -> bool:
        return not wild and bound.count(name) == 1 and imported.get(name) == what

    def flags(call: ast.Call, names: set[str]) -> bool:
        return all(k.arg in names and _literal(k.value, bool) for k in call.keywords)

    def folder(args: list[ast.expr]) -> bool:
        return len(args) == 1 and _literal(args[0], str) and _safe_folder(args[0].value)

    def allowed(x: ast.stmt) -> bool:
        if not (isinstance(x, ast.Expr) and isinstance(x.value, ast.Call) and isinstance(x.value.func, ast.Attribute)):
            return False
        call, f = x.value, x.value.func
        if isinstance(f.value, ast.Name) and f.value.id == "os" and is_("os", "os"):
            return folder(call.args) and flags(call, {"exist_ok"} if f.attr == "makedirs" else set()) and f.attr in ("makedirs", "mkdir")
        if f.attr != "mkdir" or call.args or not flags(call, {"parents", "exist_ok"}) or not isinstance(f.value, ast.Call):
            return False
        made = f.value
        path = (isinstance(made.func, ast.Name) and made.func.id == "Path" and is_("Path", "pathlib.Path")) or (
            isinstance(made.func, ast.Attribute) and made.func.attr == "Path" and isinstance(made.func.value, ast.Name) and
            made.func.value.id == "pathlib" and is_("pathlib", "pathlib"))
        return path and folder(made.args) and not made.keywords

    return allowed


def _py_input(tree: ast.Module):
    ok = PY_INTERACTIVE not in _py_bound(tree) and not _py_wild(tree)

    def allowed(x: ast.stmt) -> bool:
        return (ok and isinstance(x, ast.Expr) and isinstance(x.value, ast.Call) and isinstance(x.value.func, ast.Name) and
                x.value.func.id == PY_INTERACTIVE and not x.value.keywords and len(x.value.args) <= 1 and all(_literal(p, str) for p in x.value.args))

    return allowed


def _py_strip_encoding(new: ast.Module, old: ast.Module) -> str:
    """The new tree without the encodings it adds. An encoding that was there has to stay."""
    bound, wild = _py_bound(new), _py_wild(new)
    modules, functions = {}, {}
    for x in ast.walk(new):
        if isinstance(x, ast.Import):
            modules |= {al.asname or al.name: al.name for al in x.names}
        elif isinstance(x, ast.ImportFrom) and x.level == 0 and x.module in PY_MODULES:
            functions |= {al.asname or al.name: al.name for al in x.names}

    def open_is_read(call: ast.Call) -> bool:
        mode = call.args[1] if len(call.args) >= 2 else next((k.value for k in call.keywords if k.arg == "mode"), None)
        if mode is None:
            return True
        return _literal(mode, str) and mode.value in {"r", "rt", "tr", "U", "rU"}

    def reads(call: ast.Call) -> bool:
        f = call.func
        if wild:
            return False
        if isinstance(f, ast.Name):
            return (f.id == "open" and "open" not in bound and open_is_read(call)) or (functions.get(f.id) in PY_READS and bound.count(f.id) == 1)
        return (isinstance(f, ast.Attribute) and f.attr in PY_READS and isinstance(f.value, ast.Name) and modules.get(f.value.id) in PY_MODULES
                and bound.count(f.value.id) == 1)

    calls = [[x for x in ast.walk(t) if isinstance(x, ast.Call)] for t in (old, new)]
    if len(calls[0]) != len(calls[1]):
        raise NotMechanical("calls were added or removed")
    for x, y in zip(*calls):
        had = any(k.arg == "encoding" or k.arg is None for k in x.keywords)
        if not had and reads(y):
            y.keywords = [k for k in y.keywords if not (k.arg == "encoding" and _literal(k.value, str) and k.value.value.lower() in ENCODINGS)]
    return ast.dump(new)
