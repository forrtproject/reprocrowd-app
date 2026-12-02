import json

from reprocrowd.events import TOOL_RESULT_MAX, parse_claude
from test_jobs import ready_package, wait


def _line(content, role="assistant"):
    return json.dumps({"type": role, "message": {"content": content}})


def test_tool_use_carries_id_and_input():
    (kind, text, tool, _err, tool_use_id, inp), = parse_claude(
        _line([{"type": "tool_use", "id": "t9", "name": "Bash", "input": {"command": "python3 x.py", "timeout": 5}}]))
    assert (kind, tool, tool_use_id, inp, text) == ("tool_use", "Bash", "t9", {"command": "python3 x.py"}, "Bash python3 x.py")


def test_tool_result_carries_its_tool_use_id():
    (ev,) = parse_claude(_line([{"type": "tool_result", "tool_use_id": "t9", "content": "ok"}], role="user"))
    assert ev[0] == "tool_result" and ev[4] == "t9" and ev[5] is None


def test_long_tool_result_kept_up_to_cap():
    def result(n):
        (ev,) = parse_claude(_line([{"type": "tool_result", "tool_use_id": "t", "content": "x" * n}], role="user"))
        return ev[1]
    assert result(10_000) == "x" * 10_000
    cut = result(70_000)
    assert cut == "x" * TOOL_RESULT_MAX + "\n… [4464 more characters]" and TOOL_RESULT_MAX == 65536


def test_events_endpoint_exposes_new_fields(client, pkg):
    ready_package(client, pkg)
    P = f"/v1/packages/{pkg}"
    job = client.post(P + "/jobs", json={"type": "codegen"}).json()
    wait(client, pkg, job["id"])
    events = client.get(f"{P}/jobs/{job['id']}/events").json()
    edit = next(e for e in events if e["kind"] == "tool_use" and e["tool"] == "Edit")
    assert edit["input"]["file_path"] and edit["tool_use_id"]
    assert any(e["kind"] == "tool_result" and e["tool_use_id"] == edit["tool_use_id"] for e in events)
