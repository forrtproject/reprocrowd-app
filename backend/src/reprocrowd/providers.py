"""Small process-transport contract shared by extraction, jobs and their previews.

Profiles select a command and a supported wire format. Research workflows never depend on the model vendor: they
call ``answer`` (the model's final text, or a structured object) and ``terminal_error`` (a vendor-declared failure,
even at exit 0) for the profile's protocol. Adding a CLI with a new wire format means one entry in each of these two
functions plus an event parser in events.py and a fake in tests/conformance. Availability is not a live conformance
certification.
"""
from __future__ import annotations

import io
import json
import shutil
from typing import Any, Iterable, Iterator

from .config import AgentProfile, LlmProfile

PROTOCOLS = {"llm": ("text", "claude-json", "opencode-json", "codex-json", "agy-stream-json"),
             "agent": ("claude-stream-json", "opencode-json", "codex-json", "agy-stream-json", "text")}


def stdin(prompt: str, protocol: str) -> str:
    """What the CLI is sent on stdin. Most take the prompt as it is; Antigravity's agy reads stdin only as stream-json
    messages (--input-format stream-json), so the prompt becomes one user message."""
    if protocol == "agy-stream-json":
        return json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
    return prompt


def _agy_result(out: "str | Iterable[str]") -> dict | None:
    """Antigravity's final ``result`` event (the last one, if there are several)."""
    found = None
    for ev in _events(out):
        if ev.get("event") == "result" and isinstance(ev.get("result"), dict):
            found = ev["result"]
    return found


def exec_restriction(profile: AgentProfile, tools: list[str] | None = None) -> str:
    """How a profile honours allow_exec=false. None of these is an OS sandbox.
    cli_settings: the profile declares flags/environment that remove the CLI's command tools (Claude Code:
      --disallowedTools Bash; OpenCode: OPENCODE_PERMISSION); declared, so the live smoke check tests it: no command
      may run, not even ls, and an environment nonce must stay unreadable.
    tool_allowlist: derived from argv ({tools} with editing tools; execution tools added only when allowed). Weaker:
      the CLI denies commands outside the list but may still run commands it classes as read-only (Claude Code runs
      ls/cat); profiles saved before no_exec settings existed get this.
    Neither: unsupported, and no-analysis requests are refused before launch."""
    if profile.no_exec_argv or profile.no_exec_env:
        return "cli_settings"
    supports = any("{tools}" in arg for arg in profile.argv) and bool(profile.exec_tools) and bool(profile.tools) and bool(profile.tools if tools is None else tools)
    return "tool_allowlist" if supports else "unsupported"


def available(argv: list[str]) -> bool:
    return bool(argv and shutil.which(argv[0]))


def preview(profile: LlmProfile | AgentProfile, argv: list[str]) -> dict:
    return {"available": available(argv), "output_protocol": profile.events if isinstance(profile, AgentProfile) else profile.output,
            "exec_restriction": exec_restriction(profile) if isinstance(profile, AgentProfile) else "not_applicable",
            "timeout_s": profile.timeout_s, "structured_output": bool(getattr(profile, "json_schema_argv", []))}


def _events(out: "str | Iterable[str]") -> Iterator[dict]:
    """The JSON objects among stdout's lines; other lines (logs, banners) are skipped. Accepts the text or an open file."""
    for line in (io.StringIO(out) if isinstance(out, str) else out):  # newline-only splitting, as for files (not U+2028)
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict):
            yield ev


def envelope(out: str) -> dict | None:
    """Claude's --output-format json: one JSON object (the last line, if there are several)."""
    stripped = out.strip()
    if stripped:
        try:
            v = json.loads(stripped)
            if isinstance(v, dict):
                return v
        except ValueError:
            pass
    for line in reversed([x for x in stripped.split("\n") if x.strip()] or [""]):  # not splitlines(): raw U+2028 is valid inside JSON
        try:
            v = json.loads(line)
            return v if isinstance(v, dict) else None
        except ValueError:
            continue
    return None


def answer(out: str, protocol: str) -> str | dict | list:
    """The model's final answer: text to search for JSON in, or an already structured object."""
    if protocol == "claude-json":
        env = envelope(out) or {}
        if isinstance(env.get("structured_output"), (dict, list)):
            return env["structured_output"]
        return str(env.get("result") or "")
    if protocol == "opencode-json":
        # The answer is the text of the ``text`` events, in order (reasoning and tool calls are ignored).
        return "\n".join(p["text"] for ev in _events(out) if ev.get("type") == "text"
                         and isinstance(p := ev.get("part"), dict) and isinstance(p.get("text"), str))
    if protocol == "codex-json":
        # The last agent message: earlier ones are progress notes ("I'll read the file first").
        messages = [it["text"] for ev in _events(out) if ev.get("type") == "item.completed"
                    and isinstance(it := ev.get("item"), dict) and it.get("type") == "agent_message" and isinstance(it.get("text"), str)]
        return messages[-1] if messages else ""
    if protocol == "agy-stream-json":
        # The result event: the schema-checked object when --json-schema was given, else the response text.
        res = _agy_result(out) or {}
        if isinstance(res.get("structured_output"), (dict, list)):
            return res["structured_output"]
        return str(res.get("response") or "")
    return out


# Event types kept in records that leave the machine (targets.json/actions.json go into archives and deposits):
# answers and turn status, never tool calls or their outputs, which can hold any file the agent read.
_KEPT = {"opencode-json": lambda ev: ev.get("type") in ("text", "step_finish", "error", "session_error"),
         "codex-json": lambda ev: ev.get("type") in ("turn.completed", "turn.failed")
         or (ev.get("type") == "item.completed" and isinstance(ev.get("item"), dict) and ev["item"].get("type") == "agent_message"),
         "agy-stream-json": lambda ev: ev.get("event") == "result"}


def recorded_output(out: str, protocol: str) -> str:
    """The stdout kept in a package's run records: for event streams only the lines ``answer`` and
    ``terminal_error`` read, so the record parses the same. The full stdout stays in llm-calls/<id>/stdout.txt."""
    keep = _KEPT.get(protocol)
    if keep is None:
        return out
    return "\n".join(json.dumps(ev, separators=(",", ":")) for ev in _events(out) if keep(ev))


def _message(part: Any, fallback: str) -> str:
    if isinstance(part, dict):
        return str(part.get("message") or part.get("text") or part.get("error") or fallback)[:1000]
    return str(part or fallback)[:1000]


def model_used(out: str | Iterable[str], protocol: str, requested: str = "") -> str | None:
    """Identify the Claude session or primary response model. Never substitute the request for missing output."""
    if protocol == "agy-stream-json":
        for ev in _events(out):
            if ev.get("event") == "init" and isinstance(ev.get("init"), dict):
                name = ev["init"].get("model")
                return (name.strip() or None) if isinstance(name, str) else None
        return None
    if protocol == "claude-stream-json":
        for ev in _events(out):
            if ev.get("type") == "system" and ev.get("subtype") == "init":
                name = ev.get("model")
                return (name.strip() or None) if isinstance(name, str) else None
        return None
    if protocol != "claude-json":
        return None
    usage = (envelope(out if isinstance(out, str) else "".join(out)) or {}).get("modelUsage")
    if not isinstance(usage, dict):
        return None
    names = [n for n, counts in usage.items() if n.strip() and isinstance(counts, dict)]
    if len(names) == 1:
        return names[0]
    # A second model may handle housekeeping. Match the requested version or tier (including e.g. sonnet[1m]).
    req = requested.strip().split("[", 1)[0]
    if req in names:
        return req
    if req in ("sonnet", "opus", "haiku"):
        matches = [n for n in names if req in n.split("-")]
        if len(matches) == 1:
            return matches[0]
    # For the CLI default, use a unique output-token leader only when the counters are comparable.
    counts = {n: usage[n].get("outputTokens") for n in names}
    if not counts or any(type(v) is not int or v < 0 for v in counts.values()):
        return None
    largest = max(counts.values())
    leaders = [n for n, v in counts.items() if v == largest]
    return leaders[0] if len(leaders) == 1 else None


def model_label(requested: str | None, used: str | None) -> str:
    """Distinguish a provider-reported model from the request alone."""
    asked = requested or "CLI default"
    if not used:
        return f"requested {asked}" if requested else "CLI default (model unknown)"
    return used if used == requested else f"{used} (requested {asked})"


def terminal_error(out: "str | Iterable[str]", protocol: str) -> str | None:
    """A failure the CLI declared in its output, which can happen at exit 0. Recoverable events don't count: failed
    tool results (the agent retries), Codex's ``error`` items (warnings) and its ``error`` events followed by a
    completed turn ("Reconnecting... 2/5"). ``out`` may be an open log file: it is read line by line."""
    if protocol == "claude-json":
        env = envelope(out if isinstance(out, str) else "".join(out))
        if env is None:
            return "no result envelope in the output"
        if env.get("is_error") or env.get("subtype") not in (None, "success"):
            return str(env.get("result") or env.get("subtype"))[:1000]
        return None
    if protocol == "agy-stream-json":
        # A failed tool step is recoverable (the agent goes on); the run fails when the result event says so. Output
        # without a result event is opaque, as for the other streams: extraction then finds no answer.
        res = _agy_result(out)
        if res is not None and res.get("status") != "SUCCESS":
            return _message(res.get("error") or res.get("finished_reason"), str(res.get("status") or "error"))
        return None
    events = _events(out)
    if protocol == "claude-stream-json":
        for ev in events:
            if ev.get("type") == "result" and (ev.get("is_error") or ev.get("subtype", "success") != "success"):
                return str(ev.get("result") or ev.get("subtype"))[:1000]
    if protocol == "opencode-json":
        for ev in events:
            if ev.get("type") in ("error", "session_error"):
                return _message(ev.get("part") or ev.get("error"), ev["type"])
    if protocol == "codex-json":
        failed = late = None  # the last turn.failed; the last error event not followed by a completed turn
        for ev in events:
            t = ev.get("type")
            if t == "turn.failed":
                failed = ev
            elif t == "turn.completed":
                late = None
            elif t == "error":
                late = ev
        if failed:
            return _message(failed.get("error"), "turn.failed")
        if late:
            return _message(late, "error")
    return None
