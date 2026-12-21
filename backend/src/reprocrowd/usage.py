"""Package-local model accounting. Read each invocation's original log exactly once."""
from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path

from pydantic import BaseModel

from . import versions
from .package import Package
from .schemas.common import Vetting


class Tokens(BaseModel):
    input_tokens: int
    cached_input_tokens: int | None
    output_tokens: int
    reasoning_output_tokens: int | None
    cache_write_input_tokens: int | None
    total_tokens: int


class Invocation(BaseModel):
    id: str
    stage: str
    profile: str
    model: str
    model_used: str | None = None
    vetting: Vetting | None = None
    status: str
    turns: int = 0
    usage: Tokens | None = None


class UsageReport(BaseModel):
    calls: list[Invocation]
    unmeasured: int
    totals: Tokens | None


def total(items: list[Tokens]) -> Tokens | None:
    if not items:
        return None

    def optional(key: str) -> int | None:
        values = [getattr(row, key) for row in items]
        return None if None in values else sum(values)

    return Tokens(input_tokens=sum(row.input_tokens for row in items),
                  cache_write_input_tokens=optional("cache_write_input_tokens"),
                  cached_input_tokens=optional("cached_input_tokens"),
                  output_tokens=sum(row.output_tokens for row in items),
                  reasoning_output_tokens=optional("reasoning_output_tokens"),
                  total_tokens=sum(row.total_tokens for row in items))


def _events(lines: Iterable[str], kind: str) -> Iterable[dict]:
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == kind:
            yield event


def codex_turns(lines: Iterable[str]) -> list[Tokens]:
    measured = []
    for event in _events(lines, "turn.completed"):
        u = event.get("usage")
        if not isinstance(u, dict):
            return []
        i, o = u.get("input_tokens"), u.get("output_tokens")
        c, r = u.get("cached_input_tokens"), u.get("reasoning_output_tokens")
        w = u.get("cache_write_input_tokens")
        if any(type(v) is not int or v < 0 for v in (i, o)):
            return []
        if any(v is not None and (type(v) is not int or not 0 <= v <= limit) for v, limit in ((c, i), (r, o), (w, i))):
            return []
        measured.append(Tokens(input_tokens=i, cache_write_input_tokens=w, cached_input_tokens=c, output_tokens=o,
                               reasoning_output_tokens=r, total_tokens=i + o))
    return measured


def opencode_steps(lines: Iterable[str]) -> list[Tokens]:
    """OpenCode separates cache tokens from input and reasoning from output."""
    measured = []
    for event in _events(lines, "step_finish"):
        part = event.get("part")
        u = part.get("tokens") if isinstance(part, dict) else None
        if not isinstance(u, dict) or not isinstance(u.get("cache"), dict):
            return []
        i, o, r = u.get("input"), u.get("output"), u.get("reasoning")
        c, w = u["cache"].get("read"), u["cache"].get("write")
        if any(type(v) is not int or v < 0 for v in (i, o, r, c, w)):
            return []
        measured.append(Tokens(input_tokens=i + c + w, cached_input_tokens=c, cache_write_input_tokens=w,
                               output_tokens=o + r, reasoning_output_tokens=r, total_tokens=i + c + w + o + r))
    return measured


def agy_results(lines: Iterable[str]) -> list[Tokens]:
    """Antigravity reports each run's totals in its result event. Cache reads are separate from the input (they can
    exceed it, and its total leaves them out), so they are added to the input once, as for OpenCode; thinking tokens
    are part of the output (seen with agy 1.6.0)."""
    measured = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not (isinstance(event, dict) and event.get("event") == "result" and isinstance(event.get("result"), dict)):
            continue
        u = event["result"].get("usage")
        if not isinstance(u, dict):
            return []
        i, o, r, c = u.get("input_tokens"), u.get("output_tokens"), u.get("thinking_tokens", 0), u.get("cache_read_tokens", 0)
        if any(type(v) is not int or v < 0 for v in (i, o, r, c)) or r > o:
            return []
        measured.append(Tokens(input_tokens=i + c, cached_input_tokens=c, cache_write_input_tokens=None, output_tokens=o,
                               reasoning_output_tokens=r, total_tokens=i + c + o))
    return measured


def _nonneg_int(value: object) -> bool:
    return type(value) is int and value >= 0


def _aggregate_claude_usage(event: dict) -> Tokens | None:
    """Parse complete aggregate ``usage`` counters from a Claude Code ``result`` envelope."""
    u = event.get("usage")
    if not isinstance(u, dict):
        return None
    i, o = u.get("input_tokens"), u.get("output_tokens")
    c, w = u.get("cache_read_input_tokens"), u.get("cache_creation_input_tokens")
    if not all(_nonneg_int(v) for v in (i, o, c, w)):
        return None
    thinking: int | None = None
    details = u.get("output_tokens_details")
    if details is not None:
        if not isinstance(details, dict):
            return None
        if "thinking_tokens" in details and details["thinking_tokens"] is not None:
            t = details["thinking_tokens"]
            if not _nonneg_int(t) or t > o:
                return None
            thinking = t
    total_in = i + c + w
    return Tokens(input_tokens=total_in, cached_input_tokens=c, cache_write_input_tokens=w,
                  output_tokens=o, reasoning_output_tokens=thinking, total_tokens=total_in + o)


def _claude_result_tokens(event: dict) -> Tokens | None:
    """Parse token totals from a Claude Code ``result`` envelope (``claude-json`` or ``claude-stream-json``).
    Anthropic reports input, cache read, and cache creation separately (disjoint), while thinking tokens (when
    reported) are counted inside output_tokens. Incomplete cache counters fall back to complete aggregate ``usage``
    or stay unmeasured."""
    agg = _aggregate_claude_usage(event)
    model_usage = event.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage:
        inp = out = cr = cw = 0
        complete_cache = True
        thinking: int | None = 0
        for counts in model_usage.values():
            if not isinstance(counts, dict):
                return None
            i = counts.get("inputTokens")
            o = counts.get("outputTokens")
            c = counts.get("cacheReadInputTokens")
            w = counts.get("cacheCreationInputTokens")
            r = counts.get("thinkingTokens")
            if not (_nonneg_int(i) and _nonneg_int(o)):
                return None
            if c is None or w is None:
                complete_cache = False
            if c is not None and not _nonneg_int(c):
                return None
            if w is not None and not _nonneg_int(w):
                return None
            if r is not None and (not _nonneg_int(r) or r > o):
                return None
            inp += i
            out += o
            if complete_cache:
                cr += c
                cw += w
            if r is None:
                thinking = None
            elif thinking is not None:
                thinking += r
        if not complete_cache:
            return agg
        if thinking is None and agg is not None and agg.reasoning_output_tokens is not None and agg.reasoning_output_tokens <= out:
            thinking = agg.reasoning_output_tokens
        total_in = inp + cr + cw
        return Tokens(input_tokens=total_in, cached_input_tokens=cr, cache_write_input_tokens=cw,
                      output_tokens=out, reasoning_output_tokens=thinking, total_tokens=total_in + out)
    return agg


def claude_results(lines: Iterable[str]) -> list[Tokens]:
    """Claude Code ``claude-json`` and ``claude-stream-json`` result envelopes."""
    measured = []
    for event in _events(lines, "result"):
        toks = _claude_result_tokens(event)
        if toks is None:
            return []
        measured.append(toks)
    return measured


def _measure(row: Invocation, protocol: object, path: Path) -> Invocation:
    if not isinstance(protocol, str):
        return row
    parser = {
        "codex-json": codex_turns,
        "opencode-json": opencode_steps,
        "agy-stream-json": agy_results,
        "claude-json": claude_results,
        "claude-stream-json": claude_results,
    }.get(protocol)
    if parser and path.is_file() and path.resolve() == path:
        try:
            with path.open(encoding="utf-8", errors="replace") as log:
                turns = parser(log)
        except OSError:
            return row
        row.turns = len(turns)
        row.usage = total(turns)
    return row


def report(pkg: Package) -> UsageReport:
    calls = []
    for path in sorted(pkg.path("llm-calls").glob("*/call.json")):
        try:
            call = json.loads(path.read_bytes()) if path.is_file() and path.resolve() == path else None
        except (ValueError, OSError):
            call = None
        if not isinstance(call, dict) or not all(isinstance(call.get(k), str) for k in ("task", "profile", "model")):
            calls.append(Invocation(id=path.parent.name, stage="unknown", profile="", model="", status="unreadable"))
            continue
        row = Invocation(id=path.parent.name, stage=call["task"], model=call["model"],
                         model_used=call.get("model_used") if isinstance(call.get("model_used"), str) else None,
                         profile=call["profile"], status="exited_zero" if call.get("exit_code") == 0 else "failed")
        if call.get("vetting") is not None:
            try:
                row.vetting = versions.read("llm-call", call).vetting
            except ValueError:
                pass  # keep token accounting even for a damaged snapshot
        calls.append(_measure(row, call.get("output_format", ""), path.with_name("stdout.txt")))
    # Read records independently. Usage reporting must not modify interrupted jobs
    # or lose the rest of the ledger when a record disappears or is malformed.
    for path in sorted(pkg.path("jobs").glob("job-*.json")):
        try:
            if path.resolve() != path or not path.is_file():
                raise ValueError("not a job file")
            job = versions.read("job", json.loads(path.read_bytes()))
            model = job.request.get("model")
            if job.id != path.stem or (model is not None and not isinstance(model, str)):
                raise ValueError("invalid job metadata")
        except (ValueError, OSError):
            calls.append(Invocation(id=path.stem, stage="unknown", profile="", model="", status="unreadable"))
            continue
        if job.type not in ("codegen", "original_code_assist"):
            continue
        row = Invocation(id=job.id, stage=job.type, model=model or "", model_used=job.model_used, vetting=job.vetting,
                         profile=job.profile or "", status=job.status)
        calls.append(_measure(row, job.events_format, pkg.path(f"jobs/{job.id}/stdout.log")))
    measured = [row.usage for row in calls if row.usage is not None]
    return UsageReport(calls=calls, unmeasured=len(calls) - len(measured), totals=total(measured))
