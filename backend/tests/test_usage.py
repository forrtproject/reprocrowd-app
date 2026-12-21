import json

from reprocrowd.package import Registry
from reprocrowd.usage import codex_turns


def test_retained_usage(client, pkg):
    root = Registry().get(pkg).root
    for name, code in (("targets-1", 0), ("targets-2", 1), ("targets-3", None)):
        folder = root / "llm-calls" / name
        folder.mkdir(parents=True)
        (folder / "call.json").write_text(json.dumps(dict(schema_version="1.1", profile="codex", task="targets", model="test",
                                                          output_format="codex-json", exit_code=code)))
        if code is not None:
            turn = dict(type="turn.completed", usage=dict(input_tokens=12, cached_input_tokens=10,
                                                          output_tokens=4, reasoning_output_tokens=2))
            (folder / "stdout.txt").write_text("other\n" + (json.dumps(turn) + "\n") * 2)
    data = client.get(f"/v1/packages/{pkg}/usage").json()
    assert data["unmeasured"] == 1 and len(data["calls"]) == 3
    assert data["totals"] == dict(input_tokens=48, cached_input_tokens=40, output_tokens=16,
                                  reasoning_output_tokens=8, cache_write_input_tokens=None, total_tokens=64)
    assert data["calls"][1]["status"] == "failed"
    assert all(row["model_used"] is None for row in data["calls"])


def test_usage_cli_distinguishes_requested_models(monkeypatch):
    from typer.testing import CliRunner
    from reprocrowd import cli

    row = dict(id="test", stage="targets", profile="fixture", model="sonnet", status="exited_zero", usage=None)
    data = dict(calls=[row, dict(row, model="", model_used="claude-opus-5-5")], totals=None, unmeasured=2)
    monkeypatch.setattr(cli, "call", lambda *args: data)
    result = CliRunner().invoke(cli.app, ["usage", "fixture"])
    assert result.exit_code == 0, result.output
    assert "requested sonnet" in result.output and "claude-opus-5-5 (requested CLI default)" in result.output


def test_usage_does_not_invent_counts():
    assert not codex_turns(['{"type":"turn.completed","usage":{"input_tokens":5}}'])
    assert not codex_turns(['{"type":"turn.completed","usage":{"input_tokens":5,"output_tokens":2,"cached_input_tokens":6}}'])
    assert codex_turns(['{"type":"turn.completed","usage":{"input_tokens":5,"output_tokens":2}}'])[0].cached_input_tokens is None


def test_codegen_invocation_counts_once(client, pkg, monkeypatch):
    import sys

    from reprocrowd.config import AgentProfile, settings
    from test_jobs import ready_package, wait

    ready_package(client, pkg)
    url = f"/v1/packages/{pkg}"
    assert client.put(url + "/script", json={"template": "r"}).is_success
    turn = dict(type="turn.completed", usage=dict(input_tokens=50, cached_input_tokens=15, output_tokens=7))
    command = [sys.executable, "-c", "print(" + repr(json.dumps(turn)) + ")"]
    monkeypatch.setitem(settings().agent_profiles, "fixture", AgentProfile(argv=[*command, "--model", "{model}", "--effort", "{effort}"], model="example", effort="low", events="codex-json"))
    r = client.post(url + "/jobs", json={"type": "codegen", "profile": "fixture", "allow_exec": True})
    wait(client, pkg, r.json()["id"])
    report = client.get(url + "/usage").json()
    assert len(report["calls"]) == 1 and report["calls"][0]["model"] == "example"
    assert report["totals"]["total_tokens"] == 57
    assert report["totals"]["cached_input_tokens"] == 15


def test_registry_concurrent_creation(client, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    def create(i):
        return Registry().create(tmp_path / f"study-{i}", None).id

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = set(pool.map(create, range(8)))
    assert {p.id for p in Registry().list()} == ids


def test_opencode_usage_sums_steps_and_normalizes_token_categories(client, pkg):
    root = Registry().get(pkg).root
    folder = root / "llm-calls" / "actions-1"
    folder.mkdir(parents=True)
    (folder / "call.json").write_text(json.dumps(dict(schema_version="1.1", profile="opencode", model="test", task="actions",
                                                      output_format="opencode-json", exit_code=0)))
    tokens = dict(input=10, output=5, reasoning=3, cache=dict(read=15, write=2), total=35)
    step = json.dumps(dict(type="step_finish", part=dict(tokens=tokens)))
    log = folder / "stdout.txt"
    log.write_text(step + '\n{"type":"text"}\n' + step)
    url = f"/v1/packages/{pkg}/usage"
    report = client.get(url).json()
    assert report["calls"][0]["turns"] == 2
    assert report["totals"] == dict(input_tokens=54, cached_input_tokens=30, cache_write_input_tokens=4,
                                    output_tokens=16, reasoning_output_tokens=6, total_tokens=70)
    # One missing step counter makes the invocation incomplete.
    log.write_text(step + '\n{"type":"step_finish","part":{}}')
    report = client.get(url).json()
    assert report["totals"] is None and report["unmeasured"] == 1


def test_registry_link_keeps_target_and_lock(tmp_path):
    import os
    import pytest

    target = tmp_path / "registry.json"
    target.write_text('{"packages": {}}')
    link = tmp_path / "alias.json"
    try:
        os.symlink(target, link)
    except OSError:
        pytest.skip("no symlinks")
    first = Registry(link)
    first.create(tmp_path / "study", None)
    assert link.is_symlink() and len(Registry(target).list()) == 1
    assert first._lock is Registry(link)._lock is Registry(target)._lock


def test_corrupt_records_do_not_hide_other_usage(client, pkg):
    root = Registry().get(pkg).root
    for name, protocol in (("valid", "codex-json"), ("invalid", []), ("missing", "codex-json")):
        folder = root / "llm-calls" / name
        folder.mkdir(parents=True)
        metadata = {} if name == "missing" else dict(task="targets", profile="codex", model="test")
        (folder / "call.json").write_text(json.dumps(dict(metadata, schema_version="1.1", output_format=protocol, exit_code=0)))
        (folder / "stdout.txt").write_text('{"type":"turn.completed","usage":{"input_tokens":2,"output_tokens":3}}')
    (root / "jobs").mkdir(exist_ok=True)
    (root / "jobs/job-broken.json").write_text("{")
    report = client.get(f"/v1/packages/{pkg}/usage").json()
    assert report["totals"]["total_tokens"] == 5
    assert report["unmeasured"] == 3
    assert {row["id"] for row in report["calls"] if row["usage"] is None} == {"invalid", "missing", "job-broken"}


def test_agy_usage_adds_cache_reads_to_input_once():
    """Antigravity (agy 1.6.0): cache reads are separate from the input (they can exceed it; its total leaves them out),
    thinking tokens are part of the output."""
    from reprocrowd.usage import agy_results
    line = '{"event":"result","result":{"status":"SUCCESS","usage":{"input_tokens":21496,"output_tokens":689,"thinking_tokens":406,"cache_read_tokens":42390,"total_tokens":22185}}}'
    (t,) = agy_results(["not json", '{"event":"step_update","step_update":{"usage":{"input_tokens":1}}}', line])
    assert (t.input_tokens, t.cached_input_tokens, t.output_tokens, t.reasoning_output_tokens, t.total_tokens) == (63886, 42390, 689, 406, 64575)
    assert agy_results(['{"event":"result","result":{"usage":{"input_tokens":5}}}']) == []  # no output count: unmeasured
    assert agy_results(['{"event":"result","result":{"usage":{"input_tokens":5,"output_tokens":2,"thinking_tokens":3}}}']) == []  # inconsistent
