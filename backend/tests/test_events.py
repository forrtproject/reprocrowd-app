"""The OpenCode ``run --format json`` event parser."""
from reprocrowd.events import parse_codex, parse_opencode


def test_opencode_events():
    assert list(parse_opencode('{"type":"text","part":{"type":"text","text":"Hi!"}}')) == [("text", "Hi!", None, None)]
    line = ('{"type":"tool_use","part":{"type":"tool","tool":"read","state":'
            '{"status":"completed","input":{"filePath":"a.txt"},"output":"file contents"}}}')
    out = list(parse_opencode(line))
    assert out[0] == ("tool_use", "read a.txt", "read", None)
    assert out[1] == ("tool_result", "file contents", None, False)
    err_line = ('{"type":"tool_use","part":{"type":"tool","tool":"bash","state":'
                '{"status":"error","input":{"command":"false"},"output":"boom"}}}')
    err_out = list(parse_opencode(err_line))
    assert err_out[0] == ("tool_use", "bash false", "bash", None)
    assert err_out[1] == ("tool_result", "boom", None, True)
    assert list(parse_opencode('{"type":"step_start","part":{"type":"step-start"}}')) == [("start", "step started", None, None)]
    assert list(parse_opencode('{"type":"reasoning","part":{"type":"reasoning","text":"thinking"}}')) == []
    assert list(parse_opencode('{"type":"step_finish","part":{"type":"step-finish"}}')) == []
    assert list(parse_opencode("some plain line")) == [("log", "some plain line", None, None)]


def test_codex_events():
    started = '{"type":"item.started","item":{"type":"command_execution","command":"python3 analysis.py","exit_code":null}}'
    done = '{"type":"item.completed","item":{"type":"command_execution","command":"python3 analysis.py","aggregated_output":"boom","exit_code":1}}'
    change = '{"type":"item.completed","item":{"type":"file_change","changes":[{"path":"/x/analysis.py","kind":"update"}]}}'
    assert list(parse_codex(started)) == [("tool_use", "shell python3 analysis.py", "shell", None)]
    assert list(parse_codex(done)) == [("tool_result", "boom", None, True)]
    ok = '{"type":"item.completed","item":{"type":"command_execution","command":"ls","aggregated_output":"a.txt","exit_code":0}}'
    assert list(parse_codex(ok)) == [("tool_result", "a.txt", None, False)]
    assert list(parse_codex('{"type":"error","message":"Reconnecting... 1/5"}')) == [("log", "Reconnecting... 1/5", None, None)]
    assert list(parse_codex('{"type":"item.completed","item":{"type":"agent_message","text":null}}')) == []
    assert list(parse_codex(change)) == [("tool_use", "edit update analysis.py", "edit", None)]
    assert list(parse_codex('{"type":"item.completed","item":{"type":"reasoning","text":"hm"}}')) == []
    assert list(parse_codex('{"type":"turn.failed","error":{"message":"no access"}}')) == [("result", "no access", None, True)]
    assert list(parse_codex("plain log")) == [("log", "plain log", None, None)]


def test_agy_events_join_text_pieces_per_step():
    """Antigravity (agy 1.6.0) streams the agent's text in pieces; a reader shows it once the step is done."""
    from reprocrowd.events import AgyEvents
    parse = AgyEvents()
    step = lambda **kw: '{"event":"step_update","step_update":' + __import__("json").dumps(kw) + "}"
    lines = [
        '{"event":"init","init":{"model":"gemini-4-neon-low"}}',
        step(step_index=0, state="DONE", step_type="user_input"),
        step(step_index=1, state="ACTIVE", step_type="agent_response", text_delta="I will "),
        step(step_index=1, state="ACTIVE", step_type="agent_response", text_delta="read it."),
        step(step_index=1, state="DONE", step_type="agent_response", text_delta="\n"),
        step(step_index=2, state="ACTIVE", step_type="tool", tool_name="run_command", tool_info={"parameters": {"CommandLine": "python3 a.py"}}),
        step(step_index=2, state="DONE", step_type="tool", tool_name="run_command", tool_info={"parameters": {"CommandLine": "python3 a.py"}, "output": "ok"}),
        step(step_index=3, state="ERROR", step_type="tool", tool_name="run_command", tool_info={"error": {"message": "Permission denied"}}),
        '{"event":"result","result":{"status":"SUCCESS","usage":{"input_tokens":10,"output_tokens":5}}}',
        "plain log",
    ]
    out = [e for line in lines for e in parse(line)]
    assert out == [
        ("start", "session started (gemini-4-neon-low)", None, None),
        ("text", "I will read it.", None, None),
        ("tool_use", "run_command python3 a.py", "run_command", None),
        ("tool_result", "ok", None, False),
        ("tool_use", "run_command", "run_command", None),
        ("tool_result", "Permission denied", None, True),
        ("result", "finished (10 input, 5 output tokens)", None, False),
        ("log", "plain log", None, None),
    ]
    failed = '{"event":"result","result":{"status":"ERROR","error":"quota exhausted"}}'
    assert list(AgyEvents()(failed)) == [("result", "quota exhausted", None, True)]
    nested = '{"event":"result","result":{"status":"ERROR","error":{"code":429,"message":"quota exhausted"}}}'
    assert list(AgyEvents()(nested)) == [("result", "quota exhausted", None, True)]
    odd = '{"event":"step_update","step_update":{"step_index":[1],"state":"DONE","step_type":"tool","tool_name":"x"}}'
    assert list(AgyEvents()(odd)) == [("log", odd, None, None)]  # an unusable step index, not a TypeError


def test_read_events_incremental_cache_seeks_and_resets_on_overwrite(tmp_path, monkeypatch):
    from pathlib import Path
    from reprocrowd import events

    events.clear_event_cache()
    log = tmp_path / "stdout.log"
    log.write_text("line 1\nline 2\n")

    ev1 = events.read_events(log, "text", after=0, final=False)
    assert [(e.seq, e.text) for e in ev1] == [(1, "line 1"), (2, "line 2")]

    # Unchanged file hits memory cache without opening the file.
    opens = 0
    real_open = Path.open

    def counting_open(self, *a, **kw):
        nonlocal opens
        if self == log:
            opens += 1
        return real_open(self, *a, **kw)

    monkeypatch.setattr(Path, "open", counting_open)
    assert events.read_events(log, "text", after=2, final=False) == []
    assert opens == 0

    # Appending lines resumes from cached byte offset without re-parsing line 1 / line 2.
    parsed: list[str] = []
    real_parse_text = events.PARSERS["text"]

    def spy_parse(line: str):
        parsed.append(line)
        return real_parse_text(line)

    # Clear cache first so the cached EventReader picks up spy_parse, then verify line 1..2 parsed once.
    events.clear_event_cache()
    monkeypatch.setitem(events.PARSERS, "text", spy_parse)
    assert [(e.seq, e.text) for e in events.read_events(log, "text", after=0, final=False)] == [(1, "line 1"), (2, "line 2")]
    assert parsed == ["line 1", "line 2"]
    parsed.clear()

    with real_open(log, "a") as f:
        f.write("line 3\nline 4\n")
    ev2 = events.read_events(log, "text", after=2, final=False)
    assert [(e.seq, e.text) for e in ev2] == [(3, "line 3"), (4, "line 4")]
    assert parsed == ["line 3", "line 4"]

    # In-place overwrite with different content (larger size, changed tail) invalidates cache and re-reads cleanly.
    parsed.clear()
    log.write_text("replaced A\nreplaced B\nreplaced C\n")
    ev3 = events.read_events(log, "text", after=0, final=True)
    assert [(e.seq, e.text) for e in ev3] == [(1, "replaced A"), (2, "replaced B"), (3, "replaced C")]

    # Final flush of an unterminated trailing line followed by an append re-reads cleanly.
    log.write_text("part1")
    assert [(e.seq, e.text) for e in events.read_events(log, "text", after=0, final=True)] == [(1, "part1")]
    with real_open(log, "a") as f:
        f.write("-continued\nline2\n")
    assert [(e.seq, e.text) for e in events.read_events(log, "text", after=0, final=True)] == [(1, "part1-continued"), (2, "line2")]


def test_read_events_invalidates_on_same_size_overwrite_preserving_tail(tmp_path):
    """P2 #11: same-size in-place rewrite preserving the last 64 bytes with a changed mtime returns fresh events."""
    import os
    from reprocrowd import events

    events.clear_event_cache()
    log = tmp_path / "stdout.log"
    shared_tail = "tail-" + ("x" * 70) + "\n"
    assert len(shared_tail.encode()) > 64
    old_content = "HEAD_OLD_1\n" + shared_tail
    new_content = "HEAD_NEW_2\n" + shared_tail
    assert len(old_content.encode()) == len(new_content.encode())

    log.write_text(old_content)
    ev1 = events.read_events(log, "text", after=0, final=False)
    assert [(e.seq, e.text) for e in ev1] == [(1, "HEAD_OLD_1"), (2, shared_tail.strip())]

    # Rewrite in place keeping the same inode, exact same byte size, and identical final 64+ bytes, with a new mtime.
    st_before = log.stat()
    with log.open("r+b") as f:
        f.seek(0)
        f.write(new_content.encode())
    os.utime(log, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 1_000_000_000))
    assert log.stat().st_ino == st_before.st_ino and log.stat().st_size == st_before.st_size

    ev2 = events.read_events(log, "text", after=0, final=False)
    assert [(e.seq, e.text) for e in ev2] == [(1, "HEAD_NEW_2"), (2, shared_tail.strip())]



def test_malformed_nested_stdout_fields_do_not_hide_later_events(tmp_path):
    import json
    from reprocrowd.events import EventReader

    log = tmp_path / "stdout"
    for fmt, records in {
        "claude-stream-json": [
            {"type": "user", "message": 1},
            {"type": "assistant", "message": {"content": 7}},
            {"type": "assistant", "message": {"content": [None, {"type": "text", "text": []},
                                                          {"type": "tool_use", "name": {}, "input": 1}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": [{"type": "text", "text": 1}]}]}},
        ],
        "opencode-json": [
            {"type": "text", "part": "bad"}, {"type": "text", "part": {"text": True}},
            {"type": "tool_use", "part": {"tool": 4, "state": ["bad"]}},
            {"type": "tool_use", "part": {"state": {"input": "bad"}}},
        ],
        "codex-json": [
            {"type": "item.completed", "item": "bad"}, {"type": "item.completed", "item": {"type": "file_change", "changes": 1}},
            {"type": "turn.completed", "usage": "bad"}, {"type": "turn.failed", "error": ["bad"]},
        ],
    }.items():
        log.write_text("".join(json.dumps(r) + "\n" for r in records) + "last line\n")
        assert EventReader(log, fmt).poll()[-1].text == "last line"


def test_reader_retries_entire_batch_after_parse_error(tmp_path, monkeypatch):
    import pytest
    from reprocrowd import events

    monkeypatch.setattr(events, "_CHUNK_BYTES", 3)
    path = tmp_path / "log"
    path.write_bytes(b"one\ntw")
    reader = events.EventReader(path, "text")
    assert [e.text for e in reader.poll()] == ["one"]
    with path.open("ab") as f:
        f.write("o\nthree\nfour 😀".encode())

    def fail(line):
        if line == "three":
            raise ValueError("broken parser")
        return events.parse_text(line)

    reader.parse = fail
    with pytest.raises(ValueError, match="broken parser"):
        reader.poll(final=True)
    assert (reader.pos, reader.seq, reader.partial) == (6, 1, b"tw")
    reader.parse = events.parse_text
    assert [(e.seq, e.text) for e in reader.poll(final=True)] == [(2, "two"), (3, "three"), (4, "four 😀")]


def test_cache_limits_preserve_replay_and_resume(tmp_path, monkeypatch):
    from reprocrowd import events

    monkeypatch.setattr(events, "_MAX_CACHE_EVENTS", 2)
    monkeypatch.setattr(events, "_MAX_CACHE_BYTES", 16)
    path = tmp_path / "log"
    path.write_bytes(b"one\ntwo\nthree\nfour\n")
    all_events = events.read_events(path, "text")
    entry = events._READER_CACHE[str(path.resolve()), "text"]
    assert len(all_events) == 4 and len(entry.events) == 2
    assert events.read_events(path, "text", after=2) == all_events[2:]
    assert events.read_events(path, "text") == all_events
    with path.open("ab") as f:
        f.write(b"x" * 100 + b"\nfive\n")
    assert [e.seq for e in events.read_events(path, "text", after=4)] == [5, 6]
    assert [e.text for e in entry.events] == ["five"]
    assert events.read_events(path, "text", after=1)[0].text == "two"
    path.write_bytes(b"x" * 200)
    assert not events.read_events(path, "text", final=False)
    assert entry.reader is None
