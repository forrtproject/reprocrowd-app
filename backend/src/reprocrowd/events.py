"""Reading a job's stdout as a stream of events (what the agent says, which tools it uses, their results).

One parser per output format, selected by the agent profile's ``events`` setting:
- claude-stream-json: Claude Code's ``--output-format stream-json`` (one JSON object per line);
- opencode-json: OpenCode's ``run --format json``;
- codex-json: Codex's ``exec --json`` (thread/turn/item events);
- agy-stream-json: Antigravity's ``--output-format stream-json`` (init, step_update, result events);
- text: every line is a "log" event (pipeline runs, other agents).
"""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import threading
from typing import Callable, Iterable

from .schemas.jobs import JobEvent

Raw = tuple[str, str, str | None, bool | None]  # kind, text, tool, is_error
TOOL_RESULT_MAX = 2000


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _objects(value: object) -> Iterable[dict]:
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def _tool_summary(name: str, inp: object) -> str:
    if not isinstance(inp, dict):
        return name
    for key in ("file_path", "filePath", "command", "pattern", "path", "url", "description"):
        if isinstance(inp.get(key), str):
            return f"{name} {inp[key]}"
    return name


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c["text"] for c in _objects(content) if c.get("type") == "text" and isinstance(c.get("text"), str))
    return ""


def parse_claude(line: str) -> Iterable[Raw]:
    try:
        ev = json.loads(line)
    except (ValueError, RecursionError):
        yield ("log", line, None, None)
        return
    if not isinstance(ev, dict):
        yield ("log", line, None, None)
        return
    t = ev.get("type")
    if t == "system" and ev.get("subtype") == "init":
        yield ("start", f"session started (model {ev.get('model') or 'default'})", None, None)
    elif t == "assistant":
        for c in _objects(_object(ev.get("message")).get("content")):
            if c.get("type") == "text" and isinstance(c.get("text"), str) and c["text"].strip():
                yield ("text", c["text"].strip(), None, None)
            elif c.get("type") == "tool_use":
                name = c.get("name") if isinstance(c.get("name"), str) else None
                yield ("tool_use", _tool_summary(name or "?", c.get("input")), name, None)
    elif t == "user":
        for c in _objects(_object(ev.get("message")).get("content")):
            if c.get("type") == "tool_result":
                text = _content_text(c.get("content"))
                yield ("tool_result", text[:TOOL_RESULT_MAX], None, bool(c.get("is_error")))
    elif t == "result":
        yield ("result", str(ev.get("result") or ev.get("subtype") or ""), None, bool(ev.get("is_error")))


def parse_text(line: str) -> Iterable[Raw]:
    yield ("log", line, None, None)


def parse_opencode(line: str) -> Iterable[Raw]:
    """OpenCode's ``run --format json``: one JSON object per line; a tool call carries its result in ``state``."""
    try:
        ev = json.loads(line)
    except (ValueError, RecursionError):
        yield ("log", line, None, None)
        return
    if not isinstance(ev, dict):
        yield ("log", line, None, None)
        return
    t = ev.get("type")
    part = _object(ev.get("part"))
    if t == "step_start":
        yield ("start", "step started", None, None)
    elif t == "text":
        txt = part["text"].strip() if isinstance(part.get("text"), str) else ""
        if txt:
            yield ("text", txt, None, None)
    elif t == "tool_use":
        tool = part["tool"] if isinstance(part.get("tool"), str) else "?"
        state = _object(part.get("state"))
        yield ("tool_use", _tool_summary(tool, state.get("input")), tool, None)
        status = state.get("status")
        output = state.get("output")
        if status == "error":
            yield ("tool_result", str(output or "")[:TOOL_RESULT_MAX], None, True)
        elif output:
            yield ("tool_result", str(output)[:TOOL_RESULT_MAX], None, False)
    elif t == "reasoning":
        return
    elif t == "error":
        yield ("log", str(part.get("message") or part.get("text") or "error"), None, True)
    elif t == "session_error":
        yield ("log", str(part.get("error") or "error"), None, True)
    elif t == "step_finish":
        return


def parse_codex(line: str) -> Iterable[Raw]:
    """Codex's ``exec --json``. Items arrive as item.started/item.completed; only completed ones are shown, except a
    command, shown when it starts (so a long run is visible) and again with its output when it finishes."""
    try:
        ev = json.loads(line)
    except (ValueError, RecursionError):
        yield ("log", line, None, None)
        return
    if not isinstance(ev, dict):
        yield ("log", line, None, None)
        return
    t = ev.get("type")
    item = _object(ev.get("item"))
    kind = item.get("type")
    if t == "thread.started":
        yield ("start", "session started", None, None)
    elif t == "item.started" and kind == "command_execution":
        yield ("tool_use", f"shell {item.get('command', '')}"[:TOOL_RESULT_MAX], "shell", None)
    elif t == "item.completed":
        if kind == "agent_message" and isinstance(item.get("text"), str) and item["text"].strip():
            yield ("text", item["text"].strip(), None, None)
        elif kind == "command_execution":
            code = item.get("exit_code")
            yield ("tool_result", str(item.get("aggregated_output") or f"exit {code}")[:TOOL_RESULT_MAX], None, code not in (0, None))
        elif kind == "file_change":
            paths = ", ".join(f"{c.get('kind', 'edit')} {Path(str(c.get('path', '?'))).name}" for c in _objects(item.get("changes")))
            yield ("tool_use", f"edit {paths}", "edit", None)
        elif kind in ("mcp_tool_call", "web_search"):
            yield ("tool_use", f"{kind} {item.get('tool') or item.get('query') or ''}".strip(), kind, None)
        elif kind == "error":  # a warning; the turn goes on
            yield ("log", str(item.get("message", "")), None, None)
    elif t == "turn.completed":
        u = _object(ev.get("usage"))
        yield ("result", f"turn completed ({u.get('input_tokens', '?')} input, {u.get('output_tokens', '?')} output tokens)", None, False)
    elif t == "turn.failed":
        yield ("result", str(_object(ev.get("error")).get("message") or "turn failed"), None, True)
    elif t == "error":  # often recoverable ("Reconnecting... 2/5"); a terminal failure arrives as turn.failed
        yield ("log", str(ev.get("message") or "error"), None, None)


class AgyEvents:
    """Antigravity's stream-json. The agent's text arrives in pieces (``text_delta``) over a step's updates, so this
    parser keeps them per step and shows the text once the step is done: one per reader (see EventReader)."""

    _ARGS = ("CommandLine", "Path", "AbsolutePath", "DirectoryPath", "SearchPath", "Query", "query", "Url", "url", "ToolName")

    def __init__(self):
        self.text: dict[object, str] = {}
        self.shown: set[object] = set()

    def _summary(self, name: str, info: dict) -> str:
        args = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
        for key in self._ARGS:
            if isinstance(args.get(key), str):
                return f"{name} {args[key]}"[:TOOL_RESULT_MAX]
        return name

    def __call__(self, line: str) -> Iterable[Raw]:
        try:
            ev = json.loads(line)
        except ValueError:
            yield ("log", line, None, None)
            return
        if not isinstance(ev, dict):
            yield ("log", line, None, None)
            return
        kind = ev.get("event")
        if not isinstance(kind, str):
            yield ("log", line, None, None)
            return
        body = ev.get(kind) if isinstance(ev.get(kind), dict) else {}
        if kind == "init":
            yield ("start", f"session started ({body.get('model') or 'default model'})", None, None)
        elif kind == "step_update":
            step, state, what = body.get("step_index"), body.get("state"), body.get("step_type")
            if not isinstance(step, (int, str, type(None))):  # used as a key below; a list would raise
                yield ("log", line, None, None)
                return
            if what == "agent_response":
                if isinstance(body.get("text_delta"), str):
                    self.text[step] = self.text.get(step, "") + body["text_delta"]
                if state != "ACTIVE" and self.text.get(step, "").strip():
                    yield ("text", self.text.pop(step).strip(), None, None)
            elif what == "tool":
                name = str(body.get("tool_name") or "tool")
                info = body.get("tool_info") if isinstance(body.get("tool_info"), dict) else {}
                if step not in self.shown:  # shown when it starts, so a long command is visible
                    self.shown.add(step)
                    yield ("tool_use", self._summary(name, info), name, None)
                if state == "ERROR":  # recoverable: the agent goes on (a denied command, a missing file)
                    err = info.get("error") if isinstance(info.get("error"), dict) else {}
                    yield ("tool_result", str(err.get("message") or "tool error")[:TOOL_RESULT_MAX], None, True)
                elif state == "DONE" and info.get("output") is not None:
                    yield ("tool_result", str(info["output"])[:TOOL_RESULT_MAX], None, False)
        elif kind == "result":
            u = body.get("usage") if isinstance(body.get("usage"), dict) else {}
            if body.get("status") == "SUCCESS":
                yield ("result", f"finished ({u.get('input_tokens', '?')} input, {u.get('output_tokens', '?')} output tokens)", None, False)
            else:
                err = body.get("error") or body.get("finished_reason")  # a string or {"message": …}, as providers.terminal_error reads it
                if isinstance(err, dict):
                    err = err.get("message") or err.get("text") or err.get("error")
                yield ("result", str(err or body.get("status") or "failed")[:TOOL_RESULT_MAX], None, True)


PARSERS: dict[str, Callable[[str], Iterable[Raw]]] = {"claude-stream-json": parse_claude, "opencode-json": parse_opencode, "codex-json": parse_codex,
                                                     "text": parse_text}
# Parsers that keep state between lines: a new one for each reader.
STATEFUL: dict[str, Callable[[], Callable[[str], Iterable[Raw]]]] = {"agy-stream-json": AgyEvents}


class EventReader:
    """Incremental reader: each poll() returns the events of lines completed since the last poll."""

    def __init__(self, path: Path, fmt: str):
        self.path, self.parse = path, (STATEFUL[fmt]() if fmt in STATEFUL else PARSERS[fmt])
        self.pos, self.seq, self.partial = 0, 0, b""
        self._tail = b""

    def poll(self, final: bool = False, *, after: int = 0) -> list[JobEvent]:
        # Publish the cursor, sequence and stateful parser together. On failure the
        # caller received no events, so the entire batch must still be replayable.
        parse = deepcopy(self.parse) if isinstance(self.parse, AgyEvents) else self.parse
        pos, seq, tail = self.pos, self.seq, self._tail
        partial = bytearray(self.partial)
        out: list[JobEvent] = []

        def emit(raw: bytes | bytearray) -> None:
            nonlocal seq
            line = raw.decode("utf-8", errors="replace").rstrip("\r")
            if line.strip():
                for kind, text, tool, is_error in parse(line):
                    seq += 1
                    if seq > after:
                        out.append(JobEvent(seq=seq, kind=kind, text=text, tool=tool, is_error=is_error))

        if self.path.exists():
            with self.path.open("rb") as f:
                f.seek(pos)
                end = os.fstat(f.fileno()).st_size  # don't chase a writer indefinitely
                while pos < end and (data := f.read(min(_CHUNK_BYTES, end - pos))):
                    pos += len(data)
                    tail = (tail + data)[-_TAIL_SAMPLE_BYTES:]
                    lines = data.split(b"\n")
                    partial.extend(lines[0])
                    if len(lines) > 1:
                        emit(partial)
                        for raw in lines[1:-1]:
                            emit(raw)
                        partial = bytearray(lines[-1])
        if final and partial:
            emit(partial)
            partial.clear()
        self.pos, self.seq, self.partial = pos, seq, bytes(partial)
        self.parse, self._tail = parse, tail
        return out


_CHUNK_BYTES = 64 * 1024
_MAX_CACHE_EVENTS = 2048
_MAX_CACHE_BYTES = 1024 * 1024
_MAX_CACHE_ENTRIES = 64
_TAIL_SAMPLE_BYTES = 64
_CACHE_LOCK = threading.Lock()


@dataclass
class _CachedStream:
    lock: threading.Lock = field(default_factory=threading.Lock)
    reader: EventReader | None = None
    events: list[JobEvent] = field(default_factory=list)
    ino: int = -1
    size: int = -1
    mtime_ns: int = -1
    finalized: bool = False
    flushed_partial: bool = False


_READER_CACHE: OrderedDict[tuple[str, str], _CachedStream] = OrderedDict()


def _tail_matches(path: Path, pos: int, expected: bytes) -> bool:
    if pos == 0:
        return expected == b""
    start = max(0, pos - _TAIL_SAMPLE_BYTES)
    length = pos - start
    try:
        with path.open("rb") as f:
            f.seek(start)
            return f.read(length) == expected
    except OSError:
        return False


def clear_event_cache() -> None:
    with _CACHE_LOCK:
        _READER_CACHE.clear()


def read_events(path: Path, fmt: str, after: int = 0, final: bool = True) -> list[JobEvent]:
    resolved = str(path.resolve())
    key = (resolved, fmt)
    with _CACHE_LOCK:
        entry = _READER_CACHE.get(key)
        if entry is None:
            entry = _CachedStream()
            _READER_CACHE[key] = entry
            if len(_READER_CACHE) > _MAX_CACHE_ENTRIES:
                _READER_CACHE.popitem(last=False)
        else:
            _READER_CACHE.move_to_end(key)

    with entry.lock:
        try:
            st = path.stat()
        except OSError:
            entry.reader = None
            entry.events.clear()
            return []

        reader = entry.reader
        # Retain only a suffix. An older cursor replays from disk, with the same sequence numbers.
        base = reader.seq - len(entry.events) if reader else 0
        if reader is not None and after >= base and entry.ino == st.st_ino:
            unchanged = entry.size == st.st_size and entry.mtime_ns == st.st_mtime_ns
            if unchanged and (not final or entry.finalized):
                return entry.events[after - base:]
            if not unchanged and not (st.st_size > entry.size and not entry.flushed_partial
                                      and _tail_matches(path, reader.pos, reader._tail)):
                reader = None
        else:
            reader = None

        if reader is None:
            reader = EventReader(path, fmt)
            previous = []
        else:
            previous = entry.events[after - base:]
        new = reader.poll(final=final, after=after)
        result = previous + new
        entry.reader = reader
        entry.ino, entry.size, entry.mtime_ns = st.st_ino, reader.pos, st.st_mtime_ns
        entry.finalized = final
        entry.flushed_partial = final and bool(reader._tail) and not reader._tail.endswith(b"\n")

        # Keep a bounded replay window, including the unfinished line and parser state.
        if len(reader.partial) > _MAX_CACHE_BYTES or (fmt in STATEFUL and reader.pos > _MAX_CACHE_BYTES):
            entry.reader = None
            entry.events = []
        else:
            budget = _MAX_CACHE_BYTES - len(reader.partial)
            retained = []
            for event in reversed(result[-_MAX_CACHE_EVENTS:]):
                budget -= len(event.text.encode()) + len((event.tool or "").encode())
                if budget < 0:
                    break
                retained.append(event)
            entry.events = retained[::-1]
        return result
