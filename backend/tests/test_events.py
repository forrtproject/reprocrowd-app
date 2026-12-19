"""The OpenCode ``run --format json`` event parser."""
from reprocrowd.events import parse_codex, parse_opencode


def test_opencode_text_event():
    out = list(parse_opencode('{"type":"text","part":{"type":"text","text":"Hi!"}}'))
    assert out == [("text", "Hi!", None, None)]


def test_opencode_tool_use_with_result():
    line = ('{"type":"tool_use","part":{"type":"tool","tool":"read","state":'
            '{"status":"completed","input":{"filePath":"a.txt"},"output":"file contents"}}}')
    out = list(parse_opencode(line))
    assert out[0] == ("tool_use", "read a.txt", "read", None)
    assert out[1] == ("tool_result", "file contents", None, False)


def test_opencode_tool_error():
    line = ('{"type":"tool_use","part":{"type":"tool","tool":"bash","state":'
            '{"status":"error","input":{"command":"false"},"output":"boom"}}}')
    out = list(parse_opencode(line))
    assert out[0] == ("tool_use", "bash false", "bash", None)
    assert out[1] == ("tool_result", "boom", None, True)


def test_opencode_step_start_and_reasoning_ignored():
    out = list(parse_opencode('{"type":"step_start","part":{"type":"step-start"}}'))
    assert out == [("start", "step started", None, None)]
    assert list(parse_opencode('{"type":"reasoning","part":{"type":"reasoning","text":"thinking"}}')) == []
    assert list(parse_opencode('{"type":"step_finish","part":{"type":"step-finish"}}')) == []


def test_opencode_non_json_becomes_log():
    out = list(parse_opencode("some plain line"))
    assert out == [("log", "some plain line", None, None)]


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


def test_agy_readers_do_not_share_text(tmp_path):
    from reprocrowd.events import read_events
    log = tmp_path / "out.jsonl"
    log.write_text('{"event":"step_update","step_update":{"step_index":1,"state":"ACTIVE","step_type":"agent_response","text_delta":"half"}}\n')
    assert read_events(log, "agy-stream-json") == []  # the step isn't done yet; this reader keeps "half"
    with log.open("a") as f:
        f.write('{"event":"step_update","step_update":{"step_index":1,"state":"DONE","step_type":"agent_response"}}\n')
    # A second reader starts empty: with the first reader's text it would show "halfhalf".
    assert [e.text for e in read_events(log, "agy-stream-json")] == ["half"]


def test_agy_malformed_event_names_are_log_lines(tmp_path):
    from reprocrowd.events import read_events
    log = tmp_path / "out.jsonl"
    log.write_text('{"event":["result"],"result":{}}\n{"event":{"x":1}}\n')
    assert [e.kind for e in read_events(log, "agy-stream-json")] == ["log", "log"]
