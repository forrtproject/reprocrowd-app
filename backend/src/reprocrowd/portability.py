"""R/chunk scanner (used by discovery) and strict line-level verifier for auto-approved technical adaptations.

Fails closed: any edit that does not match one of the four narrow syntactic rules requires explicit human approval
as an approved change that may affect results (``output_changing = True``).

- ``path_portability``: single-line edit where everything outside the changed quoted path literal (or ``here(...)``
  arguments) is byte-for-byte identical, on a recognised file-reading or working-directory call (R, Python, Stata, Rmd/Qmd).
- ``output_dir_creation``: pure insertion of standalone relative-path directory creation (R ``dir.create``, Python
  ``os.makedirs``/``os.mkdir``/``Path.mkdir``, Stata ``mkdir``).
- ``non_interactive``: pure removal or commenting-out of standalone unused interactive calls (R ``View``/``readline``/
  ``browseURL``/etc., Python ``input``/``plt.show``, Stata ``pause``/``more``).
- ``encoding``: single-line edit adding one standard ``encoding=``/``fileEncoding=`` keyword argument to a recognised
  read call (R/Python), leaving the rest of the line byte-for-byte identical.
"""
from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field
from typing import Literal

from .schemas.original_code import LineEdit

#: Reading calls whose first argument (or named path argument) is a file path (also used by discovery.py).
R_READS = frozenset({"read.csv", "read.csv2", "read.table", "read.delim", "read.delim2", "read_csv", "read_csv2", "read_tsv", "read_delim",
                     "read_table", "read_rds", "readRDS", "read_excel", "read_xlsx", "read_xls", "read_dta", "read_stata", "read_sav",
                     "read_spss", "read_sas", "read_parquet", "read_feather", "fread", "load", "source"})
PY_READS = frozenset({"read_csv", "read_table", "read_excel", "read_stata", "read_spss", "read_sas", "read_sas7bdat", "read_dta", "read_sav",
                      "read_parquet", "read_feather", "read_json", "read_pickle", "read_file", "read_r", "loadtxt", "genfromtxt", "load", "open"})
ENCODINGS = frozenset({"utf-8", "utf8", "utf-8-sig", "utf-8-bom", "utf_8", "utf_8_sig", "ascii", "us-ascii", "latin1", "latin-1", "latin_1", "utf-16",
                       "utf-16le", "utf-16be", "macintosh", "macroman", "mac_roman", "cp437", "cp850", "shift_jis", "gbk", "gb2312", "gb18030",
                       "big5", "euc-jp", "euc-kr"} | {f"iso-8859-{i}" for i in range(1, 16)} | {f"{p}125{i}" for p in ("cp", "windows-") for i in range(9)})

Kind = Literal["file", "here", "dir"]


class NotMechanical(ValueError):
    """The patch does not match the strict syntactic rule for an auto-approved technical adaptation."""


class NotPathOnly(NotMechanical):
    """The patch changes more than a single path literal on a recognised reading/directory call."""


@dataclass(frozen=True)
class PathChange:
    old: str
    new: str
    kind: Kind  # file: relative to working_dir · here: relative to project root · dir: working directory


@dataclass(frozen=True)
class Changes:
    paths: list[PathChange]
    dir_changes: int = 0  # count of setwd/chdir/cd calls in the script


# ---------- R tokenizer & chunk scanner (shared with discovery.py) ----------


@dataclass
class Token:
    kind: Literal["id", "str", "op", "nl", "comment"]
    text: str
    raw: str = field(default="", compare=False)


_R_RAW = re.compile(r"""[rR](["'])(-*)([\[({])""")
_R_ID = re.compile(r"(?:[^\W\d_]|\.)[\w.]*")
_R_NUM = re.compile(r"(?:0[xX][0-9a-fA-F]+|(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)[Li]?")
_R_OPS = re.compile(r"<<-|->>|\|>|<-|->|<=|>=|==|!=|&&|\|\||:::|::|:=|\\|[-+*/^<>=!&|~?:$@,;(){}\[\]]")
_CLOSE = {"(": ")", "[": "]", "{": "}"}
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})\s*\{\s*(\w+)\b[^}]*\}\s*$")


def _lines(text: str) -> list[str]:
    return re.split(r"\r\n|\r|\n", text)


def r_tokens(code: str) -> list[Token]:
    out: list[Token] = []
    i, n = 0, len(code)
    while i < n:
        c = code[i]
        if c in "\r\n":
            i += 2 if code.startswith("\r\n", i) else 1
            out.append(Token("nl", "\n"))
        elif c in " \t\f\xa0\ufeff":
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
                    value.append("\\" if code[j + 1] == "\\" else code[j:j + 2])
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
    tokens: list[int] = field(default_factory=list)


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
        for _, call in stack:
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


# ---------- Strict line-level verifier for auto-approved technical adaptations ----------

_STR_LIT = re.compile(r"""(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*')""")
_HERE_CALL = re.compile(r"""\b(?:here::)?here\s*\(\s*((?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*')(?:\s*,\s*(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'))*)\s*\)""")
_READ_CALLS = {
    "r": re.compile(r"""\b(?:""" + "|".join(re.escape(n) for n in sorted(R_READS)) + r""")\s*\("""),
    "python": re.compile(r"""\b(?:""" + "|".join(re.escape(n) for n in sorted(PY_READS)) + r""")\s*\("""),
    "stata": re.compile(r"""^\s*(?:(?:quietly|qui|capture|cap)\s+)*(?:use|import\s+(?:excel|delimited|spss|sasxport\d*)|insheet\s+using|infile\b|do|run|include)\b"""),
}
# Stata permits stacked command prefixes, each abbreviated down to three letters.
_STATA_PREFIX = "|".join(word[:n] for word in ("quietly", "capture", "noisily") for n in range(3, len(word) + 1))
_STATA_CD = rf"^\s*(?:(?:{_STATA_PREFIX})(?:\s*:\s*|\s+))*cd\s+"
_DIR_CALLS = {
    "r": re.compile(r"""\bsetwd\s*\("""),
    "python": re.compile(r"""\bchdir\s*\("""),
    "stata": re.compile(_STATA_CD, re.IGNORECASE),
}
_ANY_DIR_CALL = re.compile(rf"\b(?:setwd|chdir|with_dir|local_dir)\s*\(|{_STATA_CD}", re.IGNORECASE)
_SAFE_REL = re.compile(r"""^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$""")
_BOOL_R = r"(?:TRUE|FALSE|T|F)"
_BOOL_PY = r"(?:True|False)"
_QREL = r"""["']([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*)["']"""
_MKDIR_PATTERNS = {
    "r": (
        re.compile(rf"""^\s*(?:base::)?dir\.create\(\s*{_QREL}(?:\s*,\s*(?:recursive|showWarnings)\s*=\s*{_BOOL_R})*\s*\)\s*(?:#.*)?$"""),
        re.compile(rf"""^\s*fs::dir_create\(\s*{_QREL}(?:\s*,\s*recurse\s*=\s*{_BOOL_R})*\s*\)\s*(?:#.*)?$"""),
    ),
    "python": (
        re.compile(rf"""^\s*os\.makedirs\(\s*{_QREL}(?:\s*,\s*exist_ok\s*=\s*{_BOOL_PY})?\s*\)\s*(?:#.*)?$"""),
        re.compile(rf"""^\s*os\.mkdir\(\s*{_QREL}\s*\)\s*(?:#.*)?$"""),
        re.compile(rf"""^\s*(?:pathlib\.)?Path\(\s*{_QREL}\s*\)\.mkdir\(\s*(?:(?:parents|exist_ok)\s*=\s*{_BOOL_PY}(?:\s*,\s*(?:parents|exist_ok)\s*=\s*{_BOOL_PY})?)?\s*\)\s*(?:#.*)?$"""),
    ),
    "stata": (
        re.compile(r"""^\s*(?:cap(?:ture)?\s+)?mkdir\s+(?:"([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*)"|([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*))\s*(?://.*)?$"""),
    ),
}
_INTERACTIVE_PATTERNS = {
    "r": (
        re.compile(r"""^\s*(?:(?:utils|grDevices|tcltk)::)?(?:View|browseURL|readline|menu|askYesNo|select\.list|fix|edit|file\.choose|choose\.files|choose\.dir|windows|quartz|X11|x11|dev\.new|win\.graph)\s*\([^;=(\n]*\)\s*(?:#.*)?$"""),
    ),
    "python": (
        re.compile(r"""^\s*(?:input|(?:plt|pyplot|fig)\.show)\s*\([^;=(\n]*\)\s*(?:#.*)?$"""),
    ),
    "stata": (
        re.compile(r"""^\s*(?:pause(?:\s+(?:on|off))?|more|set\s+more\s+on)\s*(?://.*)?$"""),
    ),
}
_ENCODING_ARGS = {
    "r": re.compile(r"""(?:,\s*(?:fileEncoding|encoding)\s*=\s*["']([^"']+)["']|\b(?:fileEncoding|encoding)\s*=\s*["']([^"']+)["']\s*,\s*)"""),
    "python": re.compile(r"""(?:,\s*encoding\s*=\s*["']([^"']+)["']|\bencoding\s*=\s*["']([^"']+)["']\s*,\s*)"""),
}
_OPEN_WRITE = re.compile(r"""\bopen\s*\([^)]*(?:mode\s*=\s*|,\s*)["'][^"']*[wax+]""", re.IGNORECASE)
_OPEN_NON_TEXT_READ = re.compile(r"""\bopen\s*\([^)]*(?:mode\s*=\s*|,\s*)["'][^"']*[waxb+]""", re.IGNORECASE)
_SUFFIX_LANG = {".r": "r", ".py": "python", ".do": "stata"}
_CHUNK_LANGS = frozenset({"r", "python", "stata"})
_SUPPORTED_SUFFIXES = frozenset({".r", ".py", ".do", ".rmd", ".qmd"})


def _unquote(lit: str) -> str:
    body = lit[1:-1]
    return body.replace("\\\\", "\\") if "\\" in body else body


def _safe_folder(path: str, working_dir: str) -> bool:
    resolved = posixpath.normpath(posixpath.join(working_dir, path))
    return bool(_SAFE_REL.fullmatch(path)) and resolved != ".." and not resolved.startswith("../")


def _edit_languages(old_text: str, edits: list[LineEdit], suffix: str, exc_cls: type[NotMechanical] = NotMechanical) -> list[str]:
    if suffix in _SUFFIX_LANG:
        return [_SUFFIX_LANG[suffix]] * len(edits)
    line_lang = {i + 1: lang for lang, start, end in code_chunks(old_text) for i in range(start, end)}
    out: list[str] = []
    for e in edits:
        langs = {line_lang.get(line) for line in range(e.start_line, e.end_line + 1)}
        if None in langs:
            raise exc_cls("edits outside executable code chunks cannot be auto-verified")
        if len(langs) != 1:
            raise exc_cls("edit spans multiple code chunks with different languages")
        lang = next(iter(langs))
        if lang not in _CHUNK_LANGS:
            raise exc_cls(f"code chunk language {lang!r} cannot be auto-verified")
        out.append(lang)
    return out


def _split_lits(line: str) -> tuple[list[str], list[str]]:
    """Return (non-literal segments, unquoted string literals) for a single line."""
    segs, lits, pos = [], [], 0
    for m in _STR_LIT.finditer(line):
        segs.append(line[pos:m.start()])
        lits.append(_unquote(m.group(0)))
        pos = m.end()
    segs.append(line[pos:])
    return segs, lits


def _path_change_on_line(old_line: str, new_line: str, lang: str) -> PathChange:
    if old_line.lstrip().startswith(("#", "*", "//")):
        raise NotPathOnly("comment lines are not reading calls")
    read_re, dir_re = _READ_CALLS[lang], _DIR_CALLS[lang]
    # Support swapping between a string literal and here::here("a", "b") or editing inside here(...) in R
    if lang == "r":
        old_here, new_here = _HERE_CALL.findall(old_line), _HERE_CALL.findall(new_line)
        if new_here and len(new_here) == 1:
            old_norm = _HERE_CALL.sub("__PATH__", old_line) if old_here else _STR_LIT.sub("__PATH__", old_line, count=1)
            new_norm = _HERE_CALL.sub("__PATH__", new_line)
            if old_norm == new_norm and read_re.search(old_line):
                old_val = "/".join(_unquote(s) for s in _STR_LIT.findall(old_here[0])) if old_here else _unquote(_STR_LIT.search(old_line).group(0))  # type: ignore[union-attr]
                new_val = "/".join(_unquote(s) for s in _STR_LIT.findall(new_here[0]))
                return PathChange(old_val, new_val, "here")

    segs_a, lits_a = _split_lits(old_line)
    segs_b, lits_b = _split_lits(new_line)
    if segs_a != segs_b or len(lits_a) != len(lits_b):
        raise NotPathOnly("more than a quoted path literal changed on the line")
    diffs = [i for i, (a, b) in enumerate(zip(lits_a, lits_b)) if a != b]
    if len(diffs) != 1:
        raise NotPathOnly("expected exactly one path literal to change per edited line")
    idx = diffs[0]
    if dir_re.search(old_line):
        kind: Kind = "dir"
    elif read_re.search(old_line):
        if lang == "python" and _OPEN_WRITE.search(old_line):
            raise NotPathOnly("write/append open() calls cannot be auto-verified")
        kind = "file"
    else:
        raise NotPathOnly("line does not contain a recognised file-reading or working-directory call")
    return PathChange(lits_a[idx], lits_b[idx], kind)


def path_changes(old_text: str, edits: list[LineEdit], suffix: str) -> Changes:
    """Extract verified single-literal path changes from ``edits``, or raise NotPathOnly."""
    suffix = suffix.lower()
    if suffix not in _SUPPORTED_SUFFIXES:
        raise NotPathOnly(f"path changes in {suffix or 'such'} files can't be auto-verified")
    langs = _edit_languages(old_text, edits, suffix, NotPathOnly)
    paths: list[PathChange] = []
    for e, lang in zip(edits, langs):
        if len(e.expected_lines) != len(e.replacement_lines):
            raise NotPathOnly("path_portability edits must replace lines 1-to-1")
        for old_line, new_line in zip(e.expected_lines, e.replacement_lines):
            if old_line != new_line:
                paths.append(_path_change_on_line(old_line, new_line, lang))
    if not paths:
        raise NotPathOnly("no path changes")
    dir_changes = sum(1 for line in _lines(old_text) if _ANY_DIR_CALL.search(line) and not line.lstrip().startswith(("#", "*", "//")))
    return Changes(paths, dir_changes)


def _is_comment(line: str, lang: str) -> bool:
    s = line.lstrip()
    if not s:
        return True
    return s.startswith(("*", "//")) if lang == "stata" else s.startswith("#")


def verify_mechanical(category: str, old_text: str, edits: list[LineEdit], suffix: str, working_dir: str = ".",
                      *, multiple_working_dirs: bool = False) -> None:
    """Verify ``output_dir_creation``, ``non_interactive``, or ``encoding`` edits using strict line-level rules."""
    suffix = suffix.lower()
    if suffix not in _SUPPORTED_SUFFIXES:
        raise NotMechanical(f"{category} in {suffix or 'such'} files can't be auto-verified")
    langs = _edit_languages(old_text, edits, suffix)

    if category == "output_dir_creation":
        added_any = False
        for e, lang in zip(edits, langs):
            # All original lines must stay intact in order; only safe mkdir lines may be inserted around them.
            it = iter(e.replacement_lines)
            kept: list[str] = []
            added: list[str] = []
            idx = 0
            for line in it:
                if idx < len(e.expected_lines) and line == e.expected_lines[idx]:
                    kept.append(line)
                    idx += 1
                else:
                    added.append(line)
            if idx != len(e.expected_lines):
                raise NotMechanical("output_dir_creation may only insert directory-creation lines without modifying existing lines")
            patterns = _MKDIR_PATTERNS[lang]
            for line in added:
                if not line.strip():
                    continue
                m = next((p.fullmatch(line) for p in patterns if p.fullmatch(line)), None)
                if m is None:
                    raise NotMechanical(f"line is not a recognised safe directory-creation call: {line.strip()!r}")
                folder = next(g for g in m.groups() if g)
                if ".." in folder.split("/"):
                    if multiple_working_dirs:
                        raise NotMechanical("cannot verify a parent folder across multiple working directories")
                    if any(_ANY_DIR_CALL.search(x) and not _is_comment(x, lang) for x in _lines(old_text)):
                        raise NotMechanical("cannot verify a parent folder when the script changes the working directory")
                if not _safe_folder(folder, working_dir):
                    raise NotMechanical(f"directory path is not a safe relative folder: {folder!r}")
                added_any = True
        if not added_any:
            raise NotMechanical("no directory-creation line was added")
        return

    if category == "non_interactive":
        removed_any = False
        for e, lang in zip(edits, langs):
            if len(e.replacement_lines) > len(e.expected_lines):
                raise NotMechanical("non_interactive may only remove or comment out standalone interactive calls")
            patterns = _INTERACTIVE_PATTERNS[lang]
            for k, old_line in enumerate(e.expected_lines):
                new_line = e.replacement_lines[k] if k < len(e.replacement_lines) else ""
                if new_line == old_line:
                    continue
                if new_line and not _is_comment(new_line, lang):
                    raise NotMechanical("non_interactive replacement must be empty or a comment")
                if not any(p.fullmatch(old_line) for p in patterns):
                    raise NotMechanical(f"line is not a recognised standalone interactive call: {old_line.strip()!r}")
                removed_any = True
        if not removed_any:
            raise NotMechanical("no interactive call was removed")
        return

    if category == "encoding":
        changed_any = False
        for e, lang in zip(edits, langs):
            enc_re = _ENCODING_ARGS.get(lang)
            if enc_re is None:
                raise NotMechanical(f"encoding in {lang} files can't be auto-verified")
            read_re = _READ_CALLS[lang]
            if len(e.expected_lines) != len(e.replacement_lines):
                raise NotMechanical("encoding edits must replace lines 1-to-1")
            for old_line, new_line in zip(e.expected_lines, e.replacement_lines):
                if old_line == new_line:
                    continue
                if not read_re.search(old_line) or (lang == "python" and _OPEN_NON_TEXT_READ.search(old_line)):
                    raise NotMechanical("encoding may only be added to a recognised file-reading call")
                matches = list(enc_re.finditer(new_line))
                if len(matches) != 1:
                    raise NotMechanical("expected a single added encoding/fileEncoding argument")
                enc = (matches[0].group(1) or matches[0].group(2) or "").lower()
                if enc not in ENCODINGS:
                    raise NotMechanical(f"unsupported encoding {enc!r}")
                stripped = new_line[:matches[0].start()] + new_line[matches[0].end():]
                if stripped != old_line:
                    raise NotMechanical("something other than adding a single encoding argument changed on the line")
                changed_any = True
        if not changed_any:
            raise NotMechanical("no encoding argument was added")
        return

    raise NotMechanical(f"unknown technical adaptation category: {category!r}")
