import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from reprocrowd import limits
from reprocrowd.config import settings
from reprocrowd.schemas.jobs import Job

CLAUDE = settings().agent_profiles["claude"]


def job_with(tmp_path, stdout: str = "", stderr: str = "", fmt: str = "claude-stream-json", result: str | None = None):
    lines = [json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": result})] if result is not None else []
    (tmp_path / "out.log").write_text("\n".join(lines) + stdout)
    (tmp_path / "err.log").write_text(stderr)
    pkg = SimpleNamespace(path=lambda rel: tmp_path / rel)
    job = Job(id="job-1", type="codegen", status="failed", argv=["x"], created_at=datetime.now(timezone.utc),
              stdout="out.log", stderr="err.log", events_format=fmt, exit_code=1)
    return pkg, job


def detect(tmp_path, profile=CLAUDE, **kw):
    pkg, job = job_with(tmp_path, **kw)
    return limits.detect(pkg, job, profile)


def test_epoch_form(tmp_path):
    got = detect(tmp_path, result="Claude AI usage limit reached|1796550000")
    assert got.reset_at == datetime.fromtimestamp(1796550000, timezone.utc)
    assert "usage limit reached" in got.message


def local_clock(hour, minute):
    now = datetime.now().astimezone()
    at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return at + timedelta(days=1) if at <= now else at


def test_time_form(tmp_path):
    assert detect(tmp_path, result="5-hour limit reached ∙ resets 3:40pm").reset_at == local_clock(15, 40)


def test_hit_your_session_limit_with_time(tmp_path):
    got = detect(tmp_path, result="You've hit your session limit · resets 3:40pm")
    assert got.reset_at == local_clock(15, 40)


def test_time_with_zone(tmp_path):
    from zoneinfo import ZoneInfo
    got = detect(tmp_path, result="You've hit your session limit · resets 3pm (Europe/Berlin)")
    assert got.reset_at.tzinfo is not None and got.reset_at.astimezone(ZoneInfo("Europe/Berlin")).strftime("%H:%M") == "15:00"
    assert got.reset_at > datetime.now(timezone.utc) and got.reset_at - datetime.now(timezone.utc) <= timedelta(days=1, minutes=1)


def test_hit_your_limit_without_time(tmp_path):
    assert detect(tmp_path, result="You've hit your limit") == limits.UsageLimit(None, "hit your limit")


def test_continues_automatically_form(tmp_path):
    got = detect(tmp_path, result="Goal paused · usage limit reached · continues automatically when it resets")
    assert got.reset_at is None and got.message == "usage limit reached"


def test_no_time(tmp_path):
    got = detect(tmp_path, result="Claude AI usage limit reached")
    assert got == limits.UsageLimit(reset_at=None, message="usage limit reached")


def test_found_in_stdout_tail_and_stderr(tmp_path):
    got = detect(tmp_path, stdout="x" * 9000 + "\nClaude AI usage limit reached|1796550000\n")
    assert got.reset_at == datetime.fromtimestamp(1796550000, timezone.utc)
    got = detect(tmp_path, stderr="API Error: You've hit your session limit · resets 3pm\n")
    assert got.reset_at is not None


def test_text_beyond_the_tail_is_ignored(tmp_path):
    assert detect(tmp_path, stdout="usage limit reached\n" + "x" * 9000, fmt="text") is None


def test_ordinary_failure_is_not_a_limit(tmp_path):
    tb = "Traceback (most recent call last):\n  File \"a.py\", line 1\nValueError: boom\n"
    assert detect(tmp_path, stderr=tb, result="Error: the build failed") is None


def test_profile_without_patterns(tmp_path):
    profile = CLAUDE.model_copy(update={"usage_limit": []})
    assert detect(tmp_path, profile=profile, result="Claude AI usage limit reached|1796550000") is None
