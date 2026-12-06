"""Recognising that a coding agent stopped because its plan's usage limit was reached, and when it resets.

The agent profile's ``usage_limit`` regexes are matched against the job's ``result`` events and the last 4 KB of its
stdout and stderr. A match may carry a named group ``epoch`` (Unix seconds) or ``time`` (free text such as ``3pm`` or
``3:40pm (Europe/Berlin)``); without either the limit is known but its reset time is not.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import AgentProfile
from .events import read_events
from .package import Package
from .schemas.jobs import Job

TAIL_BYTES = 4096
_CLOCK = re.compile(r"^\s*(\d{1,2})(?::(\d{2}))?\s*([ap]m)?\s*(?:\(([^)]+)\))?\s*$", re.I)


@dataclass(frozen=True)
class UsageLimit:
    reset_at: datetime | None
    message: str


def _tail(pkg: Package, rel: str) -> str:
    try:
        with pkg.path(rel).open("rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - TAIL_BYTES))
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _clock_time(text: str, now: datetime) -> datetime | None:
    """The next occurrence of a clock time like '3pm' or '3:40pm (Europe/Berlin)' (local time without a zone)."""
    m = _CLOCK.match(text)
    if not m:
        return None
    hour, minute, ampm, zone = int(m[1]), int(m[2] or 0), (m[3] or "").lower(), m[4]
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    try:
        tz = ZoneInfo(zone.strip()) if zone else now.astimezone().tzinfo
    except (ZoneInfoNotFoundError, ValueError):
        return None
    local = now.astimezone(tz)
    at = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if at <= local:
        at = (local.replace(tzinfo=None) + timedelta(days=1)).replace(hour=hour, minute=minute, second=0, microsecond=0).replace(tzinfo=tz)
    return at


def _reset_at(match: re.Match, now: datetime) -> datetime | None:
    groups = match.groupdict()
    if groups.get("epoch"):
        try:
            return datetime.fromtimestamp(int(groups["epoch"]), timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    if groups.get("time"):
        return _clock_time(groups["time"], now)
    return None


def detect(pkg: Package, job: Job, profile: AgentProfile) -> UsageLimit | None:
    if not profile.usage_limit:
        return None
    if job.status not in ("failed", "timeout") and job.exit_code in (0, None):
        return None  # the agent finished (or was stopped by us): mentions of limits in its output are just text
    if job.events_format == "claude-stream-json":  # the raw stdout holds assistant text and tool results: only the final result counts
        results = [e.text for e in read_events(pkg.path(job.stdout), job.events_format) if e.kind == "result"]
        texts = results[-1:]
    else:
        texts = [_tail(pkg, job.stdout)]
    texts.append(_tail(pkg, job.stderr))
    now = datetime.now().astimezone()
    found: UsageLimit | None = None
    for pattern in profile.usage_limit:
        rx = re.compile(pattern, re.M)
        for text in texts:
            m = rx.search(text)
            if not m:
                continue
            reset = _reset_at(m, now)
            if reset:
                return UsageLimit(reset, m.group(0).strip())
            found = found or UsageLimit(None, m.group(0).strip())
    return found
