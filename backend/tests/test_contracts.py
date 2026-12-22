"""Contract regressions shared by reports, command-line clients and benchmarks."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib
import zipfile

import pytest
import respx

from conftest import FIXTURES
from test_api import mock_openalex, problem
from test_jobs import wait, ready_package
from test_run import SCRIPT, package_with_targets
from test_zenodo import ME
from reprocrowd import API_VERSION, sandbox
from reprocrowd.config import CODEX_FILES_ARGS, SHIPPED, AgentProfile, LlmProfile, Settings, settings
from reprocrowd.config import expand_argv, load_settings, _default_agents, _default_profiles
from reprocrowd.providers import answer, exec_restriction, terminal_error


def run(client, pkg):
    p = f"/v1/packages/{pkg}"
    return wait(client, pkg, client.post(p + "/jobs", json={"type": "run"}).json()["id"])


def test_track(client, pkg, tmp_path):
    assert client.get(f"/v1/packages/{pkg}").json()["track"] == "recreation"
    path = tmp_path / "original"
    r = client.post("/v1/packages", json={"path": str(path), "track": "original_code"})
    assert r.status_code == 201 and r.json()["track"] == "original_code" and (path / "datapackage.json").is_file()
    from reprocrowd.package import Registry
    Registry().remove(r.json()["id"])  # adopting keeps the stored track; asking for the other one is refused
    problem(client.post("/v1/packages", json={"path": str(path), "adopt": True, "track": "recreation"}), 409, "track_mismatch")
    again = client.post("/v1/packages", json={"path": str(path), "adopt": True, "track": "original_code"})
    assert again.status_code == 201 and again.json()["track"] == "original_code"
    recreation = Registry().get(pkg).root
    Registry().remove(pkg)
    problem(client.post("/v1/packages", json={"path": str(recreation), "adopt": True, "track": "original_code"}), 409, "track_mismatch")
    assert client.post("/v1/packages", json={"path": str(recreation), "adopt": True}).json()["id"] == pkg
    package = Registry().get(pkg)
    raw = package.read_json("datapackage.json")
    raw["reprocrowd"].pop("track")
    package.path("datapackage.json").write_text(json.dumps(raw))
    with package.edit() as manifest:
        manifest.title = "older package"
    assert client.get(f"/v1/packages/{pkg}").json()["track"] is None


def test_code_context_and_noexec(client, pkg, tmp_path):
    root = ready_package(client, pkg)
    p = f"/v1/packages/{pkg}"
    code = tmp_path / "authors.py"
    code.write_text("# original code\n")
    added = client.post(p + "/inputs", json={"path": str(code), "role": "code"})
    assert added.status_code == 201, added.text
    # Even after regenerating the plan, code paths never enter the supplied context.
    assert client.put(p + "/script", json={"template": "r"}).status_code == 200
    body = {"type": "codegen", "allow_exec": False}
    preview = client.post(p + "/jobs:preview", json=body).json()
    assert "authors.py" not in preview["prompt"] and "reuse their logic" not in preview["prompt"]
    assert "authors.py" not in (root / "analysis_plan.json").read_text()
    assert "run the pipeline once" not in preview["prompt"]
    assert "Do not run the analysis" in preview["prompt"]
    assert preview["exec_restriction"] == "tool_allowlist" and preview["available"]
    response = client.post(p + "/jobs", json=body)
    assert response.status_code == 202, response.text
    job = wait(client, pkg, response.json()["id"])
    assert job["request"]["code_files_on_disk"] == ["inputs/authors.py"]
    cap = sandbox.probe_sandbox()
    assert job["request"]["code_context"] == (cap.backend if cap.available else "staged")
    settings().agent_profiles["unrestricted"] = AgentProfile(argv=["missing-agent", "--auto", "-m", "{model}", "--variant", "{effort}"], model="m-1", effort="low", events="opencode-json")
    body["profile"] = "unrestricted"
    count = len(client.get(p + "/jobs").json())
    problem(client.post(p + "/jobs:preview", json=body), 409, "exec_restriction_unsupported")
    problem(client.post(p + "/jobs", json=body), 409, "exec_restriction_unsupported")
    assert len(client.get(p + "/jobs").json()) == count
    body["allow_exec"] = True
    preview = client.post(p + "/jobs:preview", json=body).json()
    assert preview["available"] is False and preview["exec_restriction"] == "unsupported"


@respx.mock
def test_recorded_comparison_and_archived_evidence(client, pkg):
    mock_openalex()
    root = package_with_targets(client, pkg)
    p = f"/v1/packages/{pkg}"
    # Writes beside outputs/: a scratch file, and a change to the script itself. Both stay in the staged copy, with or without
    # the OS sandbox around it, so the package and the run's evidence look the same on every system.
    (root / "analysis.py").write_text(SCRIPT.replace("2.3149", "2.34") + "open('Rplots.pdf','w').write('fixture')\n"
                                      "open('analysis.py','a').write('# changed by the run\\n')\n")
    script = (root / "analysis.py").read_bytes()
    job = run(client, pkg)
    assert job["status"] == "succeeded"
    ev = client.get(p + "/evidence").json()
    assert ev["stale"] == [] and ev["added_since_run"] == [] and ev["results_match_run"]
    assert not (root / "Rplots.pdf").exists() and (root / "analysis.py").read_bytes() == script
    assert "Rplots.pdf" not in {r["path"] for r in client.get(p + "/manifest").json()["resources"]}
    assert ev["targets"][0]["step_evidence"] == "declared_matches_plan"
    result = client.put(p + "/report", json={"partial_units": 5})
    assert result.status_code == 201, result.text
    assert result.json()["matched"] == 2 and result.json()["partial"] == 1
    assert client.put(p + "/archive").status_code == 201
    # Use a retrieved origin just as existing deposit tests do; no remote publication.
    from reprocrowd.package import Registry
    from reprocrowd.schemas.manifest import UrlOrigin
    with Registry().get(pkg).edit() as manifest:
        for resource in manifest.by_kind("fulltext"):
            resource.reprocrowd.origin = UrlOrigin(url="https://example.org/fixture.xml", candidate="fixture", label="mocked retrieval")
    assert client.put(p + "/archive").status_code == 200
    preview = client.post(p + "/deposits:preview", json={"creators": ME})
    assert preview.status_code == 200, preview.text
    desc = preview.json()["metadata"]["description"]
    assert "2 of 3" in desc and "1 more partial (off by at most 5 in the last printed digit" in desc
    archive = Registry().get(pkg).load().reprocrowd.archive
    with zipfile.ZipFile(root / archive.path) as z:
        archived = json.loads(z.read("evidence/execution.json"))
        assert not archived.get("log_path") and "evidence/run.log" not in z.namelist()
        log = (root / job["stdout"]).read_bytes()
        assert (root / "evidence/run.log").read_bytes() == log
        assert archived["log_sha256"] == "sha256:" + hashlib.sha256(log).hexdigest()
    (root / "analysis.py").write_text(SCRIPT.replace("2.3149", "2.5"))
    assert "analysis.py" in client.get(p + "/evidence").json()["stale"]
    run(client, pkg)
    problem(client.put(p + "/archive"), 409, "report_stale")
    problem(client.post(p + "/deposits:preview", json={"creators": ME}), 409, "report_stale")
    assert client.put(p + "/report", json={"partial_units": 5}).status_code == 200
    assert client.put(p + "/archive").status_code == 200
    (root / "outputs/results.json").write_text('{"results":[]}')
    assert client.get(p + "/evidence").json()["results_match_run"] is False


def test_conflicting_step_is_warning(client, pkg):
    root = package_with_targets(client, pkg)
    (root / "analysis.py").write_text(SCRIPT.replace('"A01"', '"L01"'))
    job = run(client, pkg)
    assert job["result"]["output_errors"] == []
    assert any("does not produce" in warning for warning in job["result"]["output_warnings"])
    ev = client.get(f"/v1/packages/{pkg}/evidence").json()
    assert ev["targets"][0]["step_evidence"] == "declared_conflicts_plan"


def test_terminal_errors_are_not_tool_errors():
    assert exec_restriction(AgentProfile(argv=["cli", "{tools}"], tools=[]), ["Bash"]) == "unsupported"
    assert terminal_error('{"type":"error","error":{"message":"offline"}}', "opencode-json") == "offline"
    assert terminal_error('{"type":"result","is_error":true,"result":"refused"}', "claude-stream-json") == "refused"
    assert terminal_error('{"type":"tool_result","is_error":true}', "claude-stream-json") is None
    assert terminal_error('[]', "opencode-json") is None


def test_codex_errors_and_answer():
    reconnect = '{"type":"error","message":"Reconnecting... 2/5"}'
    done = '{"type":"turn.completed","usage":{}}'
    warning = '{"type":"item.completed","item":{"type":"error","message":"fallback metadata"}}'
    assert terminal_error("\n".join([reconnect, warning, done]), "codex-json") is None
    assert terminal_error("\n".join([done, reconnect]), "codex-json") == "Reconnecting... 2/5"  # no completed turn after it
    assert terminal_error('{"type":"turn.failed","error":{"message":"model not supported"}}', "codex-json") == "model not supported"
    msgs = [f'{{"type":"item.completed","item":{{"type":"agent_message","text":"{t}"}}}}' for t in ("reading", "final")]
    assert answer("\n".join(msgs + [done]), "codex-json") == "final"
    assert answer("not json", "codex-json") == ""
    import io
    stream = io.StringIO("\n".join([reconnect, done, reconnect]) + "\n")  # a log file is read line by line
    assert terminal_error(stream, "codex-json") == "Reconnecting... 2/5"
    sep = '{"type":"item.completed","item":{"type":"agent_message","text":"a\u2028b"}}'.replace("\\u2028", "\u2028")  # a raw U+2028 inside JSON
    assert answer(sep, "codex-json") == "a\u2028b"
    from reprocrowd.providers import envelope
    raw = '{"type":"result","result":"a\u2028b"}'.replace("\\u2028", "\u2028")  # Node's JSON.stringify leaves U+2028 raw
    for out in (raw, "banner\n" + raw, raw + "\nwarning"):
        assert envelope(out) == {"type": "result", "result": "a\u2028b"}


def test_agy_stdin_errors_and_answer():
    """Antigravity (agy 1.6.0): stdin is one stream-json user message; the answer and failures come from the result event."""
    import json as _json
    from reprocrowd.providers import model_used, recorded_output, stdin
    sent = stdin('Read "a.txt"\nthen answer.', "agy-stream-json")
    assert sent.endswith("\n") and sent.count("\n") == 1  # one message line; newlines in the prompt are escaped
    assert _json.loads(sent) == {"event": "user", "message": {"content": 'Read "a.txt"\nthen answer.'}}
    assert stdin("as is", "codex-json") == "as is"
    init = '{"event":"init","conversation_id":"c","init":{"model":"gemini-4-neon-low","cwd":"/home/x/pkg","tools":["run_command"]}}'
    denied = ('{"event":"step_update","step_update":{"step_index":1,"state":"ERROR","step_type":"tool","tool_name":"run_command",'
              '"tool_info":{"name":"run_command","error":{"type":"TOOL_ERROR","message":"Permission denied"}}}}')
    ok = '{"event":"result","result":{"status":"SUCCESS","response":"{\\"a\\": 1}\\n","usage":{}}}'
    out = "\n".join([init, denied, ok])
    assert terminal_error(out, "agy-stream-json") is None  # a denied tool is recoverable
    assert answer(out, "agy-stream-json") == '{"a": 1}\n'
    assert model_used(out, "agy-stream-json") == "gemini-4-neon-low"
    structured = '{"event":"result","result":{"status":"SUCCESS","response":"x","structured_output":{"mean_ms":512.4}}}'
    assert answer(structured, "agy-stream-json") == {"mean_ms": 512.4}
    failed = '{"event":"result","result":{"status":"ERROR","response":"","error":"invalid model selection","finished_reason":"error"}}'
    assert terminal_error("\n".join([init, failed]), "agy-stream-json") == "invalid model selection"
    assert terminal_error("opaque log", "agy-stream-json") is None and answer("opaque log", "agy-stream-json") == ""
    kept = recorded_output(out, "agy-stream-json")  # no init (local path, tool list) and no tool steps in shared records
    assert kept.count("\n") == 0 and '"result"' in kept and "/home/x" not in kept and "Permission" not in kept
    assert answer(kept, "agy-stream-json") == answer(out, "agy-stream-json")


def test_agy_profiles_deny_commands_only_without_analysis():
    """The shipped Antigravity profiles: MCP and URL tools are always denied; no-analysis runs and text parsing also
    deny commands, text parsing writes as well. The no-analysis settings repeat the base ones (a later --settings wins
    or merges with agy 1.6.0, so the superset applies either way)."""
    import json as _json
    from reprocrowd.config import _default_agents, _default_profiles
    agent, llm_ = _default_agents()["antigravity"], _default_profiles()["antigravity"]
    deny = lambda argv: _json.loads(argv[argv.index("--settings") + 1])["permissions"]["deny"]
    base = {"mcp(*)", "read_url(*)", "execute_url(*)"}
    assert set(deny(agent.argv)) == base and "--dangerously-skip-permissions" in agent.argv
    assert set(deny(agent.no_exec_argv)) == base | {"command(*)"}
    assert set(deny(llm_.argv)) == base | {"command(*)", "write_file(*)"} and "--dangerously-skip-permissions" not in llm_.argv
    for p in (agent, llm_):
        assert "--disable-slash-commands" in p.argv and p.argv[p.argv.index("--input-format") + 1] == "stream-json"
    assert exec_restriction(agent) == "cli_settings"


def test_shipped_argv_expansion_unchanged():
    """The empty-placeholder rule drops `-c key={effort}`; shipped profiles expand as before."""
    values = {"model": "m", "effort": "e", "tools": "Read"}
    for p in [*_default_agents().values(), *_default_profiles().values()]:
        assert expand_argv(p.argv, values) == [a.replace("{model}", "m").replace("{effort}", "e").replace("{tools}", "Read") for a in p.argv]
    assert expand_argv(["claude", "--model", "{model}", "--effort", "{effort}"], {"model": "", "effort": ""}) == ["claude"]
    assert expand_argv(["cli", "--verbose", "--model={model}"], {"model": ""}) == ["cli", "--verbose"]  # a flag=value drops only itself
    codex = _default_agents()["codex"].argv
    expanded_empty = expand_argv(codex, {"model": "", "effort": "", "tools": ""})
    assert "model_reasoning_effort=" not in " ".join(expanded_empty) and "-m" not in expanded_empty
    assert expand_argv(codex, {"model": "gpt", "effort": "low"})[-8:] == [
        "-m", "gpt", "-c", "model_reasoning_effort=low", "-s", "workspace-write", "-c", 'approval_policy="never"',
    ]


def test_cli_settings_restriction(client, pkg, monkeypatch):
    """Codex and OpenCode run editing-only through declared CLI settings; a profile without settings is refused."""
    for name in ("codex", "opencode", "claude"):
        monkeypatch.setitem(settings().agent_profiles, name, _default_agents()[name])
    # OpenCode ships without a model and effort (the user's providers decide them); runs need both.
    settings().agent_profiles["opencode"] = settings().agent_profiles["opencode"].model_copy(update={"model": "deepseek/deepseek-v4-pro", "effort": "high"})
    monkeypatch.setitem(settings().agent_profiles, "bare", _default_agents()["opencode"].model_copy(update={"no_exec_env": {}}))
    ready_package(client, pkg)
    p = f"/v1/packages/{pkg}"
    codex = client.post(p + "/jobs:preview", json={"type": "codegen", "profile": "codex", "allow_exec": False}).json()
    assert codex["exec_restriction"] == "cli_settings" and ["--disable", "shell_tool"] == codex["argv"][-14:-12]
    assert codex["argv"][-2:] == ["-c", "project_doc_max_bytes=0"]  # the package's AGENTS.md is not read (#91)
    claude = client.post(p + "/jobs:preview", json={"type": "codegen", "profile": "claude", "allow_exec": True}).json()
    assert claude["argv"][1:4] == ["--setting-sources", "user", "--strict-mcp-config"]  # nor its .claude/, .mcp.json, CLAUDE.md
    import sys as _sys
    assert f"mcp_servers.rc_files.command='{_sys.executable}'" in codex["argv"]  # {python} is the backend's interpreter
    allowed = client.post(p + "/jobs:preview", json={"type": "codegen", "profile": "codex", "allow_exec": True}).json()
    assert ["--disable", "apps"] == allowed["argv"][6:8] and allowed["env"] == {}  # connectors off in every mode
    oc = client.post(p + "/jobs:preview", json={"type": "codegen", "profile": "opencode", "allow_exec": False}).json()
    perm = json.loads(oc["env"]["OPENCODE_PERMISSION"])
    assert perm["*"] == "deny" and perm["edit"] == "allow" and "bash" not in perm
    assert client.post(p + "/jobs:preview", json={"type": "codegen", "profile": "opencode", "allow_exec": True}).json()["env"] == {}
    claude = client.post(p + "/jobs:preview", json={"type": "codegen", "profile": "claude", "allow_exec": False}).json()
    assert claude["exec_restriction"] == "cli_settings" and claude["argv"][-2:] == ["--disallowedTools", "Bash"]
    assert "--disallowedTools" not in client.post(p + "/jobs:preview", json={"type": "codegen", "profile": "claude", "allow_exec": True}).json()["argv"]
    problem(client.post(p + "/jobs:preview", json={"type": "codegen", "profile": "bare", "allow_exec": False}), 409, "exec_restriction_unsupported")
    problem(client.post(p + "/jobs", json={"type": "codegen", "profile": "bare", "allow_exec": False}), 409, "exec_restriction_unsupported")
    views = {v["name"]: v for v in client.get("/v1/agent-profiles").json()}
    assert views["opencode"]["exec_restriction"] == views["codex"]["exec_restriction"] == "cli_settings" and views["bare"]["exec_restriction"] == "unsupported"


def test_config_is_read_only_over_http(client):
    spec = client.get("/openapi.json").json()
    for path, methods in spec["paths"].items():
        if "profiles" in path or "config" in path:
            assert set(methods) <= {"get"}, path


def test_identical_rerun_requires_fresh_report(client, pkg):
    root = package_with_targets(client, pkg)
    (root / "analysis.py").write_text(SCRIPT)
    p = f"/v1/packages/{pkg}"
    run(client, pkg)
    assert client.put(p + "/report", json={}).status_code == 201
    run(client, pkg)
    problem(client.put(p + "/archive"), 409, "report_stale")


def test_timeout_evidence_is_process_status(client, pkg):
    root = package_with_targets(client, pkg)
    (root / "analysis.py").write_text("import time; time.sleep(60)\n")
    settings().run_timeout_s = 1
    job = run(client, pkg)
    assert job["status"] == "timeout"
    evidence = client.get(f"/v1/packages/{pkg}/evidence").json()
    assert evidence["run"]["status"] == "timeout" and evidence["results_match_run"] is False
    assert all(row["level"] == "process" for row in evidence["targets"])


def test_missing_run_log_is_not_an_archive_link(client, pkg):
    root = package_with_targets(client, pkg)
    (root / "analysis.py").write_text(SCRIPT)
    job = run(client, pkg)
    (root / job["stdout"]).unlink()
    p = f"/v1/packages/{pkg}"
    assert client.put(p + "/report", json={}).status_code == 201
    evidence = json.loads((root / "evidence/execution.json").read_text())
    assert evidence.get("log_path") is None
    html = (root / "report.html").read_text()
    assert 'href="evidence/run.log"' not in html and "Run log unavailable" in html
    assert client.put(p + "/archive").status_code == 201


def test_cli_previews_and_evidence_use_shared_api(client, pkg, monkeypatch):
    from typer.testing import CliRunner
    from reprocrowd import cli
    ready_package(client, pkg)
    def through_test_api(method, url, **kwargs):
        return client.request(method, url, json=kwargs.get("json"), params=kwargs.get("params"), headers=kwargs.get("headers"))
    monkeypatch.setattr(cli.httpx, "request", through_test_api)
    runner = CliRunner()
    agent = runner.invoke(cli.app, ["agent", "preview", pkg, "--no-exec"])
    assert agent.exit_code == 0, agent.output
    data = json.loads(agent.stdout)
    assert data["exec_restriction"] == "tool_allowlist" and "Do not run the analysis" in data["prompt"]
    llm = runner.invoke(cli.app, ["llm", "preview", pkg, "ex-paper-tei"])
    assert llm.exit_code == 0, llm.output
    data = json.loads(llm.stdout)
    assert data["available"] and data["output_protocol"] == "text" and data["timeout_s"] == 30
    evidence = runner.invoke(cli.app, ["evidence", pkg, "--json"])
    assert evidence.exit_code == 0, evidence.output
    assert json.loads(evidence.stdout) == client.get(f"/v1/packages/{pkg}/evidence").json()
    human = runner.invoke(cli.app, ["evidence", pkg])
    assert human.exit_code == 0 and "changed since run: unknown (no run)" in human.stdout and "{" not in human.stdout, human.output
    assert client.get(f"/v1/packages/{pkg}/jobs").json() == []


def test_cli_sends_printed_numbers_unchanged(client, pkg, monkeypatch):
    from typer.testing import CliRunner
    from reprocrowd import cli
    def through_test_api(method, url, **kwargs):
        return client.request(method, url, json=kwargs.get("json"), params=kwargs.get("params"), headers=kwargs.get("headers"))
    monkeypatch.setattr(cli.httpx, "request", through_test_api)
    runner = CliRunner()
    added = runner.invoke(cli.app, ["target", "add", pkg, "-f", "type=number", "-f", "description=value",
                                    "-f", "expected=0.1700", "--unreferenced", "--note", "fixture"])
    assert added.exit_code == 0, added.output
    item = json.loads(added.stdout)
    assert (item["printed"], item["decimals"]) == ("0.1700", 4)
    edited = runner.invoke(cli.app, ["target", "edit", pkg, item["id"], "--set", "expected=0.170"])
    assert edited.exit_code == 0, edited.output
    item = json.loads(edited.stdout)["item"]
    assert (item["printed"], item["decimals"]) == ("0.170", 3)


def test_report_without_recorded_basis_must_be_regenerated(client, pkg):
    root = package_with_targets(client, pkg)
    p = f"/v1/packages/{pkg}"
    (root / "analysis.py").write_text(SCRIPT)
    run(client, pkg)
    assert client.put(p + "/report", json={}).status_code == 201
    saved = json.loads((root / "comparison.json").read_text())
    for key in ("basis", "policy", "rounding_mode"):  # as written before comparisons were recorded
        saved.pop(key)
    (root / "comparison.json").write_text(json.dumps(saved))
    from reprocrowd.package import Registry
    package = Registry().get(pkg)
    with package.edit() as manifest:
        package.refresh(manifest, "comparison")
    problem(client.put(p + "/archive"), 409, "report_stale")
    assert client.put(p + "/report", json={}).status_code == 200
    assert client.put(p + "/archive").status_code == 201


def test_archive_refuses_evidence_that_no_longer_describes_scripts(client, pkg):
    root = package_with_targets(client, pkg)
    p = f"/v1/packages/{pkg}"
    (root / "analysis.py").write_text(SCRIPT)
    run(client, pkg)
    assert client.put(p + "/report", json={}).status_code == 201
    # E.g. a later coding-agent job edits the script; its sync keeps the manifest hashes current.
    (root / "analysis.py").write_text(SCRIPT + "# edited after the report\n")
    from reprocrowd import files
    from reprocrowd.package import Registry
    files.sync(Registry().get(pkg))
    problem(client.put(p + "/archive"), 409, "report_stale")
    assert client.put(p + "/report", json={}).status_code == 200
    assert json.loads((root / "evidence/execution.json").read_text())["stale"] == ["analysis.py"]
    assert "<li>Inputs and scripts: analysis.py</li>" in (root / "report.html").read_text()
    archived = client.put(p + "/archive")
    assert archived.status_code == 201, archived.text


def test_run_records_drop_tool_outputs():
    """targets.json/actions.json leave the machine; an agent's file reads must not."""
    from reprocrowd.providers import recorded_output
    secret = '{"type":"item.completed","item":{"type":"command_execution","command":"cat ~/private.md","aggregated_output":"PRIVATE","exit_code":0}}'
    answer_line = '{"type":"item.completed","item":{"type":"agent_message","text":"{\\"targets\\": []}"}}'
    full = "\n".join(['{"type":"thread.started","thread_id":"x"}', secret, answer_line, '{"type":"turn.completed","usage":{}}'])
    kept = recorded_output(full, "codex-json")
    assert "PRIVATE" not in kept and answer(kept, "codex-json") == answer(full, "codex-json") and terminal_error(kept, "codex-json") is None
    tool = '{"type":"tool_use","part":{"tool":"read","state":{"status":"completed","output":"PRIVATE"}}}'
    oc = "\n".join([tool, '{"type":"text","part":{"text":"{}"}}', '{"type":"error","error":{"message":"boom"}}'])
    assert "PRIVATE" not in recorded_output(oc, "opencode-json") and terminal_error(recorded_output(oc, "opencode-json"), "opencode-json") == "boom"
    assert recorded_output("plain answer", "text") == "plain answer"


def test_no_exec_env_reaches_the_agent(client, pkg, monkeypatch):
    import sys
    script = "import os, pathlib, sys; sys.stdin.read(); pathlib.Path('env-probe.txt').write_text(os.environ.get('RC_NO_EXEC', 'missing') + ' ' + ' '.join(sys.argv[1:])); pathlib.Path('pwd.txt').write_text(os.environ['PWD'] + '\\n' + os.getcwd())"
    monkeypatch.setitem(settings().agent_profiles, "probe", AgentProfile(argv=[sys.executable, "-c", script, "--model={model}", "--effort={effort}"], model="m-1", effort="low", events="text", tools=[], exec_tools=[],
                                                                          no_exec_argv=["--no-shell"], no_exec_env={"RC_NO_EXEC": "1"}))
    root = ready_package(client, pkg)
    job = wait(client, pkg, client.post(f"/v1/packages/{pkg}/jobs", json={"type": "codegen", "profile": "probe", "allow_exec": False}).json()["id"])
    assert job["status"] == "succeeded" and job["request"]["env"] == {"RC_NO_EXEC": "1"} and job["request"]["exec_restriction"] == "cli_settings"
    assert (root / "env-probe.txt").read_text() == "1 --model=m-1 --effort=low --no-shell"
    pwd, cwd = (Path(line).resolve() for line in (root / "pwd.txt").read_text().splitlines())
    assert pwd == cwd  # OpenCode resolves relative paths from $PWD
    if job["request"]["code_context"] == "staged":
        assert cwd != root.resolve() and cwd.name.startswith("reprocrowd-stage-")
    else:
        assert cwd == root.resolve()
    job = wait(client, pkg, client.post(f"/v1/packages/{pkg}/jobs", json={"type": "codegen", "profile": "probe", "allow_exec": True}).json()["id"])
    assert (root / "env-probe.txt").read_text() == "missing --model=m-1 --effort=low" and job["request"]["exec_restriction"] == "none"  # nothing restricted this run


def test_the_shipped_configuration_is_the_defaults():
    """default-config.toml is what a new installation of the app starts with. Where it names a setting, it is the setting's
    default; its profiles are the default ones, Claude Code's under another name."""
    shipped, defaults = load_settings(SHIPPED), Settings()
    renamed = {"claude" if n == "claude-opus" else n: p for n, p in shipped.agent_profiles.items()}
    assert renamed == defaults.agent_profiles == _default_agents() and list(renamed) == ["claude", "opencode", "codex", "antigravity"]
    assert {"claude" if n == "claude-opus" else n: p for n, p in shipped.llm_profiles.items()} == defaults.llm_profiles
    assert shipped.llm_default_profile == shipped.agent_default_profile == "claude-opus"
    assert defaults.llm_default_profile == defaults.agent_default_profile == "claude"
    profiles = {"llm_profiles", "agent_profiles", "llm_default_profile", "agent_default_profile"}
    assert shipped.model_dump(exclude=profiles) == defaults.model_dump(exclude=profiles)
    known = {"llm": LlmProfile, "agent": AgentProfile}
    for kind, model in known.items():  # an unknown field would be ignored
        for name, p in tomllib.loads(SHIPPED.read_text(encoding="utf-8"))[kind]["profiles"].items():
            assert set(p) <= set(model.model_fields), name
    _default_agents()["codex"].argv.append("changed")  # each caller gets its own
    assert "changed" not in _default_agents()["codex"].argv
    assert CODEX_FILES_ARGS in _default_agents()["codex"].no_exec_argv  # codegen replaces this argument


def test_the_example_configuration_is_the_other_defaults():
    example = Path(__file__).parents[1] / "config.example.toml"
    assert load_settings(example).model_dump() == Settings().model_dump()
    assert not {"llm", "agent", "run", "downloads", "openalex"} & set(tomllib.loads(example.read_text(encoding="utf-8")))


def test_serve_names_what_is_wrong_in_the_configuration(tmp_path, monkeypatch):
    import uvicorn
    from typer.testing import CliRunner
    from reprocrowd import cli
    from reprocrowd.config import file_settings

    cfg = tmp_path / "config.toml"
    monkeypatch.setenv("REPROCROWD_CONFIG", str(cfg))
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: pytest.fail("started with an invalid configuration"))
    for text, why in (('[agent.profiles.mine]\nargv = ["x"]\nevents = "morse"\n', "agent_profiles.mine.events: Input should be"), ("[llm\n", "line 1"),
                      ("server = 1\n", "server must be a table"), ("[converters]\ngrobid = 1\n", "[converters.grobid]"), ('mailto = "Zo\xeb"\n', "utf-8")):
        cfg.write_text(text, encoding="latin-1")
        file_settings.cache_clear()
        r = CliRunner().invoke(cli.app, ["serve", "--port", "0"])
        assert r.exit_code == 1 and isinstance(r.exception, SystemExit) and str(cfg) in r.stderr and why in r.stderr, r.output
    file_settings.cache_clear()


def test_clients_learn_the_api_version(client, monkeypatch, capsys):
    from reprocrowd import cli

    r = client.get("/v1/health")
    assert r.json()["api_version"] == API_VERSION and r.headers["X-API-Version"] == str(API_VERSION)
    assert client.get("/v1/packages/nope").headers["X-API-Version"] == str(API_VERSION)
    monkeypatch.setitem(cli._state, "url", "http://127.0.0.1:1/v1")
    answer = lambda headers: monkeypatch.setattr(cli.httpx, "request", lambda *a, **k: cli.httpx.Response(200, json=[], headers=headers))  # noqa: E731
    for headers in ({}, {"X-API-Version": str(API_VERSION)}):  # an earlier service says nothing
        answer(headers)
        assert cli.call("GET", "/packages") == []
    answer({"X-API-Version": "99"})
    with pytest.raises(cli.typer.Exit) as e:
        cli.call("GET", "/packages")
    assert e.value.exit_code == 2 and "has API version 99, this rc needs" in capsys.readouterr().err
    stream = lambda *a, **k: contextlib.nullcontext(cli.httpx.Response(200, text="", headers={"X-API-Version": "99"}))  # noqa: E731
    monkeypatch.setattr(cli.httpx, "stream", stream)
    with pytest.raises(cli.typer.Exit):
        cli.follow("pkg", "job-1")


def test_evidence_survives_bad_inputs_and_rejects_edited_logs(client, pkg):
    root = package_with_targets(client, pkg)
    p = f"/v1/packages/{pkg}"
    (root / "analysis.py").write_text(SCRIPT)
    job = run(client, pkg)
    assert client.get(p + "/evidence").json()["log_path"] == job["stdout"]
    # A log changed after the run is no longer offered as that run's log.
    with open(root / job["stdout"], "a") as log:
        log.write("edited later\n")
    assert client.get(p + "/evidence").json()["log_path"] is None
    # Malformed output and a broken plan stay reportable instead of failing with 500.
    (root / "outputs/results.json").write_text('{"results": [{"id": ["T001"], "step": ["A01"]}, {"id": "T001", "step": {"x": 1}, "value": 2.31}]}')
    (root / "analysis_plan.json").write_text("not json")
    ev = client.get(p + "/evidence")
    assert ev.status_code == 200 and ev.json()["targets"][0]["step_evidence"] == "none"
    (root / "outputs/results.json").write_text('{"results": [{"id": "T001", "value": 2.31, "step": "A01"}]}')
    assert client.get(p + "/evidence").json()["targets"][0]["step_evidence"] == "declared_unchecked"
    cmp = client.get(p + "/comparison")
    assert cmp.status_code == 200 and any("analysis_plan.json is missing or invalid" in w for w in cmp.json()["output_warnings"])


def test_numeric_expected_edit_replaces_printed_precision(client, pkg):
    url = f"/v1/packages/{pkg}/targets"
    base = dict(type="number", description="value", unreferenced=True, note="test")
    assert client.post(url, json=base | {"expected": "0.170"}).status_code == 201
    r = client.patch(url + "/T001", json={"expected": 0.18})
    assert r.status_code == 200, r.text
    assert (r.json()["item"]["printed"], r.json()["item"]["decimals"]) == (None, None)


def test_exported_archive_schema_constraints():
    from jsonschema import Draft202012Validator

    def schema(name):
        return json.loads((Path(__file__).parents[1] / "schemas" / f"{name}.schema.json").read_text())

    path = Draft202012Validator(schema("datapackage")["$defs"]["Resource"]["properties"]["path"])
    assert path.is_valid("inputs/data.csv")
    for unsafe in ("/file", "../file", "a/../b", "dir\\file", "D:/data", "https://example.org/data"):
        assert not path.is_valid(unsafe)

    counts = Draft202012Validator(schema("verdict")["properties"]["counts"])
    complete = dict.fromkeys(counts.schema["required"], 0)
    assert counts.is_valid(complete)
    assert not counts.is_valid({"verified": 0})
    assert not counts.is_valid(complete | {"verified": -1})

    paper = Draft202012Validator(schema("paper-evidence"))
    closed = {"access": "closed", "pdf_status": "no_licensed_pdf", "passages": []}
    assert paper.is_valid(closed)
    assert not paper.is_valid(closed | {"access": "open"})
    assert not paper.is_valid(closed | {"pdf_status": "annotated"})
    passage = {"kind": "sentence", "extraction": "ex-test", "id": "sec1.p1.s1", "sha256": "a"*64, "targets": []}
    assert paper.is_valid(closed | {"passages": [passage]})
    assert not paper.is_valid(closed | {"passages": [passage | {"quote": "test"}]})
    assert not paper.is_valid(closed | {"passages": [passage | {"pdf_page": 1}]})

    targets = Draft202012Validator(schema("targets"))
    example = Path(__file__).parents[2] / "desktop/resources/examples/geers-lassiter-2003/targets.json"
    doc = json.loads(example.read_text())
    doc["manual"][0].update(type="categorical", expected="yes", comparator=None, decimals=None, printed=None)
    assert targets.is_valid(doc)
    doc["manual"][0]["printed"] = "1"
    assert not targets.is_valid(doc)
