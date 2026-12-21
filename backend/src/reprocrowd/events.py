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
from dataclasses import dataclass, field
import json
from pathlib import Path
import threading
from typing import Callable, Iterable

from .schemas.jobs import JobEvent

Raw = tuple[str, str, str | None, bool | None]  # kind, text, tool, is_error
TOOL_RESULT_MAX = 2000


def _tool_summary(name: str, inp: dict) -> str:
    for key in ("file_path", "filePath", "command", "pattern", "path", "url", "description"):
        if isinstance(inp.get(key), str):
            return f"{name} {inp[key]}"
    return name


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def parse_claude(line: str) -> Iterable[Raw]:
    try:
        ev = json.loads(line)
    except ValueError:
        yield ("log", line, None, None)
        return
    if not isinstance(ev, dict):
        yield ("log", line, None, None)
        return
    t = ev.get("type")
    if t == "system" and ev.get("subtype") == "init":
        yield ("start", f"session started (model {ev.get('model') or 'default'})", None, None)
    elif t == "assistant":
        for c in (ev.get("message") or {}).get("content") or []:
            if c.get("type") == "text" and c.get("text", "").strip():
                yield ("text", c["text"].strip(), None, None)
            elif c.get("type") == "tool_use":
                yield ("tool_use", _tool_summary(c.get("name", "?"), c.get("input") or {}), c.get("name"), None)
    elif t == "user":
        for c in (ev.get("message") or {}).get("content") or []:
            if isinstance(c, dict) and c.get("type") == "tool_result":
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
    except ValueError:
        yield ("log", line, None, None)
        return
    if not isinstance(ev, dict):
        yield ("log", line, None, None)
        return
    t = ev.get("type")
    part = ev.get("part") or {}
    if t == "step_start":
        yield ("start", "step started", None, None)
    elif t == "text":
        txt = (part.get("text") or "").strip()
        if txt:
            yield ("text", txt, None, None)
    elif t == "tool_use":
        tool = part.get("tool", "?")
        state = part.get("state") or {}
        yield ("tool_use", _tool_summary(tool, state.get("input") or {}), tool, None)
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
    except ValueError:
        yield ("log", line, None, None)
        return
    if not isinstance(ev, dict):
        yield ("log", line, None, None)
        return
    t = ev.get("type")
    item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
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
            paths = ", ".join(f"{c.get('kind', 'edit')} {Path(str(c.get('path', '?'))).name}" for c in item.get("changes") or [] if isinstance(c, dict))
            yield ("tool_use", f"edit {paths}", "edit", None)
        elif kind in ("mcp_tool_call", "web_search"):
            yield ("tool_use", f"{kind} {item.get('tool') or item.get('query') or ''}".strip(), kind, None)
        elif kind == "error":  # a warning; the turn goes on
            yield ("log", str(item.get("message", "")), None, None)
    elif t == "turn.completed":
        u = ev.get("usage") or {}
        yield ("result", f"turn completed ({u.get('input_tokens', '?')} input, {u.get('output_tokens', '?')} output tokens)", None, False)
    elif t == "turn.failed":
        yield ("result", str((ev.get("error") or {}).get("message") or "turn failed"), None, True)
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

    def poll(self, final: bool = False) -> list[JobEvent]:
        out: list[JobEvent] = []
        if self.path.exists():
            with self.path.open("rb") as f:
                f.seek(self.pos)
                data = f.read()
            self.pos += len(data)
            if data:
                self._tail = (self._tail + data)[-_TAIL_SAMPLE_BYTES:]
            self.partial += data
        lines = self.partial.split(b"\n")
        self.partial = b"" if final else lines.pop()
        for raw in lines:
            line = raw.decode("utf-8", errors="replace").rstrip("\r")
            if not line.strip():
                continue
            for kind, text, tool, is_error in self.parse(line):
                self.seq += 1
                out.append(JobEvent(seq=self.seq, kind=kind, text=text, tool=tool, is_error=is_error))
        return out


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
    tail_sample: bytes = b""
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


def _read_tail_sample(path: Path, pos: int) -> bytes:
    if pos <= 0:
        return b""
    start = max(0, pos - _TAIL_SAMPLE_BYTES)
    try:
        with path.open("rb") as f:
            f.seek(start)
            return f.read(pos - start)
    except OSError:
        return b""


def clear_event_cache() -> None:
    with _CACHE_LOCK:
        _READER_CACHE.clear()


def read_events(path: Path, fmt: str, after: int = 0, final: bool = True) -> list[JobEvent]:
    resolved = str(path.resolve())
    key = (resolved, fmt)
    try:
        st = path.stat()
    except OSError:
        with _CACHE_LOCK:
            _READER_CACHE.pop(key, None)
        return []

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
        if (entry.reader is not None and entry.ino == st.st_ino and entry.size == st.st_size
                and entry.mtime_ns == st.st_mtime_ns and (not final or entry.finalized)):
            return list(entry.events[after:])

        can_resume = (
            entry.reader is not None
            and entry.ino == st.st_ino
            and (
                (st.st_size == entry.size and st.st_mtime_ns == entry.mtime_ns)
                or (
                    st.st_size > entry.size
                    and not entry.flushed_partial
                    and _tail_matches(path, entry.reader.pos, entry.tail_sample)
                )
            )
        )
        if not can_resume:
            entry.reader = EventReader(path, fmt)
            entry.events = []
            entry.finalized = False
            entry.flushed_partial = False

        assert entry.reader is not None
        had_partial_before = bool(entry.reader.partial)
        new_events = entry.reader.poll(final=final)
        if new_events:
            entry.events.extend(new_events)
        entry.ino = st.st_ino
        entry.size = entry.reader.pos
        entry.mtime_ns = st.st_mtime_ns
        entry.tail_sample = entry.reader._tail
        if final:
            entry.finalized = True
            # If final=True flushed an unterminated trailing line, a subsequent append must re-read cleanly.
            if entry.tail_sample and not entry.tail_sample.endswith(b"\n"):
                entry.flushed_partial = True
            elif had_partial_before:
                entry.flushed_partial = True
        else:
            entry.finalized = False
        return list(entry.events[after:])
