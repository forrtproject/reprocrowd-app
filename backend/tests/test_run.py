import json
from pathlib import Path

import pytest

from conftest import FIXTURES
from test_api import problem
from test_jobs import wait

from reprocrowd.compare import compare_target, decimals_of, parse_num
from reprocrowd.schemas.comparison import CompareSettings
from reprocrowd.schemas.curation import Target
from reprocrowd.schemas.exports import OutputResult

REF = [{"extraction": "ex-paper-tei", "id": "sec3.p1.s1"}]
SCRIPT = """import json, os, sys
print("computing")
print("a warning", file=sys.stderr)
os.makedirs("outputs", exist_ok=True)
json.dump({"results": [
    {"id": "T001", "value": 2.3149, "step": "A01"},
    {"id": "T002", "value": "Yes"},
    {"id": "T003", "table": [["A", 512.38]]},
]}, open("outputs/results.json", "w"))
"""


def package_with_targets(client, pkg) -> Path:
    P = f"/v1/packages/{pkg}"
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.tei.xml")})
    client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"})
    for t in ({"type": "number", "description": "t", "expected": 2.31, "decimals": 2},
              {"type": "categorical", "description": "significant?", "expected": "yes"},
              {"type": "table", "description": "descriptives", "expected": [["Group", "M"], ["A", "512.4"]]},
              {"type": "figure", "description": "RT plot"}):
        assert client.post(P + "/targets", json=t | {"refs": REF}).status_code == 201
    client.post(P + "/actions", json={"kind": "analysis", "summary": "everything", "refs": REF, "produces": ["T001", "T002", "T003", "T004"]})
    assert client.put(P + "/script", json={"template": "python"}).status_code == 201
    return Path(client.get(P).json()["path"])


def test_run_and_compare(client, pkg):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    problem(client.get(P + "/comparison"), 409, "results_missing")
    (root / "analysis.py").write_text(SCRIPT)
    r = client.post(P + "/jobs", json={"type": "run"})
    from reprocrowd import run
    # no shell (Windows has none): the Python found for the run, then the script
    assert r.status_code == 202 and r.json()["argv"] == [*run.find_program("python3"), "analysis.py"], r.json()["argv"]
    assert Path(r.json()["argv"][0]).name.startswith("py")
    job = wait(client, pkg, r.json()["id"])
    assert job["status"] == "succeeded", job
    res = job["result"]
    assert res["type"] == "run" and res["results_file"] and res["output_errors"] == []
    assert res["output_warnings"] == ["T004: missing from the output"] and res["commit_after"]
    log = [e["text"] for e in client.get(f"{P}/jobs/{job['id']}/events").json()]
    assert log == ["computing", "a warning"]  # stderr is merged into the log
    files = {f["path"]: f["kind"] for f in client.get(P + "/files").json()}
    assert files["outputs/results.json"] == "output"

    c = client.get(P + "/comparison").json()
    rows = {r["target"]: r for r in c["rows"]}
    assert [rows[t]["status"] for t in ("T001", "T002", "T003", "T004")] == ["match", "match", "match", "missing"]
    assert rows["T001"]["reproduced_text"].startswith("2.31") and rows["T003"]["matched"] == 1
    assert c["summary"] == {"match": 3, "missing": 1}
    c = client.get(P + "/comparison", params={"rounding": 3}).json()
    assert c["rows"][0]["status"] == "partial" and c["rows"][0]["units_off"] == 5 and 0.2 < c["rows"][0]["relative_error"] < 0.3
    assert client.get(P + "/comparison", params={"rounding": 3, "partial_units": 4}).json()["rows"][0]["status"] == "deviation"
    problem(client.get(P + "/comparison", params={"rounding": "lots"}), 422, "request_invalid")
    assert client.get(P + "/validation").json()["valid"]

    # At this precision T001 is 5 units off (partial) and the table's 512.38 is 20 units off. Only T002 matches.
    result = client.put(P + "/report", json={"rounding": 3}).json()
    assert result["partial"] == 1 and result["matched"] == 1
    assert client.get(P + "/report").text.count('who-machine">Compared automatically</span>') == result["matched"]

    # a failing run leaves no stale results behind
    (root / "analysis.py").write_text("raise SystemExit('boom')\n")
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])
    assert job["status"] == "failed" and job["exit_code"] == 1 and not job["result"]["results_file"]
    assert "boom" in client.get(f"{P}/jobs/{job['id']}/stdout").text
    problem(client.get(P + "/comparison"), 409, "results_missing")

    (root / "analysis.py").write_text("import json,os\nos.makedirs('outputs',exist_ok=True)\njson.dump({'results':[{'id':'T001','value':'n/a'}]},open('outputs/results.json','w'))\n")
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])
    assert job["result"]["output_errors"] == ["results[0] (T001): number target needs a numeric value"]


def test_run_needs_script(client, pkg):
    problem(client.post(f"/v1/packages/{pkg}/jobs", json={"type": "run"}), 409, "script_missing")


def test_compare_rules():
    st = CompareSettings()
    assert parse_num("−1,234.5%") == -1234.5 and parse_num("< .001") == 0.001 and parse_num("n.s.") is None
    assert decimals_of("0.026") == 3 and decimals_of(12) == 0

    def row(t, **out):
        return compare_target(Target(id="T001", refs=[{"extraction": "x", "id": "tab1"}], description="d", **t), OutputResult(id="T001", **out), st)

    assert row({"type": "number", "expected": 0.001, "comparator": "<"}, value=0.0004).status == "match"
    assert row({"type": "number", "expected": 0.001, "comparator": "<"}, value=0.002).status == "deviation"
    assert row({"type": "number", "expected": 12.0}, value=12.4).status == "partial"  # printed as 12.0: 4 tenths off
    assert row({"type": "number", "expected": 12}, value=12.4).relative_error > 3
    r = row({"type": "table", "expected": [["", "M"], ["A", "1.00"], ["B", "<0.05"]]}, table=[["M"], [1.04], [0.01]])
    assert (r.status, r.matched, r.total) == ("partial", 1, 2)
    assert row({"type": "categorical", "expected": "Positive"}, value=" positive ").status == "match"


def test_jobs_do_not_inherit_the_service_virtualenv(monkeypatch):
    import os
    import sys

    from reprocrowd.jobs import job_env

    venv_bin = Path(sys.prefix) / ("Scripts" if os.name == "nt" else "bin")
    rest = os.pathsep.join(["/usr/local/bin", "/usr/bin"])
    monkeypatch.setenv("PATH", f"{venv_bin}{os.pathsep}{rest}")
    monkeypatch.setenv("VIRTUAL_ENV", sys.prefix)
    env = job_env({"X": "1"})
    assert env["PATH"] == rest and "VIRTUAL_ENV" not in env and env["X"] == "1"


def test_child_environments_are_allowlisted():
    """Issue #91: scripts and agents don't get the app's credentials or the path of the backend's token file."""
    from reprocrowd import childenv

    env = {"PATH": "/usr/bin", "HOME": "/home/u", "LC_ALL": "C", "https_proxy": "http://proxy:3128", "R_LIBS_USER": "/r",
           "AWS_SECRET_ACCESS_KEY": "aws", "GITHUB_TOKEN": "gh", "ANTHROPIC_API_KEY": "ant", "OPENAI_API_KEY": "oai",
           "REPROCROWD_CONFIG": "/cfg.toml", "REPROCROWD_TOKEN": "t", "MY_GATEWAY_URL": "g"}
    assert set(childenv.for_script(env)) == {"PATH", "HOME", "LC_ALL", "https_proxy", "R_LIBS_USER"}
    claude = childenv.for_cli(["/usr/local/bin/claude", "-p"], env=env)
    assert {"ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY", "PATH"} <= set(claude) and not {"GITHUB_TOKEN", "OPENAI_API_KEY", "R_LIBS_USER"} & set(claude)
    codex = childenv.for_cli([r"C:\npm\codex.cmd", "exec"], env=env)
    assert "OPENAI_API_KEY" in codex and "ANTHROPIC_API_KEY" not in codex
    assert "MY_GATEWAY_URL" in childenv.for_cli(["mycli"], ["MY_GATEWAY_*"], env=env)
    assert not any(k.startswith("REPROCROWD_") for k in childenv.for_cli(["mycli"], ["REPROCROWD_*", "*"], env=env))


def test_template_commands_need_no_shell():
    """Commands are started without a shell (Windows has no bash): a program and its arguments only."""
    import shlex
    import tomllib
    from importlib import resources
    for t in resources.files("reprocrowd.templates").iterdir():
        if t.is_dir() and t.joinpath("template.toml").is_file():
            command = tomllib.loads(t.joinpath("template.toml").read_text(encoding="utf-8"))["command"]
            argv = shlex.split(command)
            assert not any(a in {"&&", "||", "|", ";", ">", "<", "&"} for a in argv), command
    assert shlex.split("Rscript -e 'targets::tar_make()'") == ["Rscript", "-e", "targets::tar_make()"]


def test_programs_are_found_where_windows_and_r_put_them(monkeypatch):
    from reprocrowd import run
    from reprocrowd.errors import ApiError
    on_path: dict[str, str] = {}
    monkeypatch.setattr(run.shutil, "which", lambda name, path=None: on_path.get(name))
    monkeypatch.setattr(run, "_store_stub", lambda p: "WindowsApps" in p)
    stub_runs = False
    monkeypatch.setattr(run, "_runs", lambda argv: stub_runs)
    monkeypatch.setattr(run, "_r_installs", lambda: [])
    # nothing installed: a clear error that says where to get it
    with pytest.raises(ApiError) as e:
        run.run_argv("python3 analysis.py")
    assert e.value.code == "program_not_found" and "python.org" in e.value.message
    # only the Store's stand-in: not a Python, so the same clear error
    on_path["python3"] = r"C:\Users\a\AppData\Local\Microsoft\WindowsApps\python3.exe"
    with pytest.raises(ApiError) as e:
        run.run_argv("python3 analysis.py")
    assert e.value.code == "program_not_found"
    # but a Python installed from the Store is used
    stub_runs = True
    assert run.run_argv("python3 analysis.py")[0].endswith("WindowsApps\\python3.exe")
    stub_runs = False
    del on_path["python3"]
    # Windows: no python3, but python, or only the py launcher
    on_path["py"] = r"C:\Windows\py.exe"
    assert run.run_argv("python3 analysis.py") == [r"C:\Windows\py.exe", "-3", "analysis.py"]
    on_path["python"] = r"C:\Python313\python.exe"
    assert run.run_argv("python3 analysis.py") == [r"C:\Python313\python.exe", "analysis.py"]
    # the Microsoft Store's python3 stand-in is passed over for a real Python
    on_path["python3"] = r"C:\Users\a\AppData\Local\Microsoft\WindowsApps\python3.exe"
    assert run.run_argv("python3 analysis.py")[0] == r"C:\Python313\python.exe"
    # R: not on the PATH, but where its installer put it
    with pytest.raises(ApiError) as e:
        run.run_argv("Rscript analysis.R")
    assert "r-project.org" in e.value.message
    monkeypatch.setattr(run, "_r_installs", lambda: [r"C:\Program Files\R\R-4.5.1\bin\Rscript.exe"])
    assert run.run_argv("Rscript -e 'targets::tar_make()'") == [r"C:\Program Files\R\R-4.5.1\bin\Rscript.exe", "-e", "targets::tar_make()"]
    # elsewhere, the program on the PATH as it is
    on_path["snakemake"] = "/usr/bin/snakemake"
    assert run.run_argv("snakemake --cores 1") == ["/usr/bin/snakemake", "--cores", "1"]


def test_a_missing_program_changes_nothing(client, pkg, monkeypatch):
    """Without Python, the run is refused before the old results are removed or anything is committed."""
    from reprocrowd import gitrepo, run
    root = package_with_targets(client, pkg)
    (root / "outputs").mkdir(exist_ok=True)
    (root / "outputs" / "results.json").write_text("{}")
    head = gitrepo.head(run.Package(pkg, root)) if gitrepo.available() else None
    monkeypatch.setattr(run, "find_program", lambda name: None)
    problem(client.post(f"/v1/packages/{pkg}/jobs", json={"type": "run"}), 409, "program_not_found")
    assert (root / "outputs" / "results.json").read_text() == "{}"
    # No job record (jobs/blind/ holds the blinded copies written with the master script).
    assert not (root / "jobs").exists() or not [p for p in (root / "jobs").iterdir() if p.name != "blind"]
    if gitrepo.available():
        assert gitrepo.head(run.Package(pkg, root)) == head


def _results_script(t001: str) -> str:
    return SCRIPT.replace('{"id": "T001", "value": 2.3149, "step": "A01"}', t001)


def test_an_error_instead_of_a_value_fails_the_run_after_run_1(client, pkg):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    # the noma case: the script catches each step's exception, writes null with the reason, and exits 0
    (root / "analysis.py").write_text(_results_script('{"id": "T001", "value": None, "step": "A01", '
                                                      '"note": "not computed: step A01 failed (KeyError: \'d\')"}'))
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert (job["status"], job["exit_code"]) == ("failed", 0), job
    assert job["error"] == "1 result has an error instead of a value (not marked DATA_UNAVAILABLE): T001"
    det = job["result"]["determinism"]
    assert det["status"] == "failed" and det["summary"] == "Run 1 gave errors instead of values, so run 2 did not start."
    assert json.loads((root / "jobs" / job["id"] / "problems.json").read_text()) == [{"missing": ["T001"], "table": ["T003"], "omitted": ["T004"]}]
    assert client.get(P + "/attempts").json()["record"]["attempts"][0]["runs"][0]["status"] == "run_failed"


@pytest.mark.parametrize("t001,status", [
    ('{"id": "T001", "value": None, "note": "value could not be computed from the data"}', "failed"),
    ('{"id": "T001", "value": 2.3, "note": "STEP_ERROR: A01 fell back to a default"}', "failed"),
    ('{"id": "T001", "value": 2.3, "note": "ValueError: could not convert"}', "failed"),
    ('{"id": "T001", "value": None, "note": "DATA_UNAVAILABLE: the item-level scores are not in the shared data"}', "succeeded"),
], ids=["null", "step-error", "exception", "data-unavailable"])
def test_only_confirmed_absence_may_stand_in_for_a_value(client, pkg, t001, status):
    root = package_with_targets(client, pkg)
    (root / "analysis.py").write_text(_results_script(t001))
    job = wait(client, pkg, client.post(f"/v1/packages/{pkg}/jobs", json={"type": "run"}).json()["id"])
    assert job["status"] == status, job
    # a target left out (T004) or a table in another layout (T003, no header row) is coverage, not an error
    assert job.get("error") == ("1 result has an error instead of a value (not marked DATA_UNAVAILABLE): T001" if status == "failed" else None)


def test_a_second_run_without_a_value_keeps_its_determinism_detail(client, pkg):
    root = package_with_targets(client, pkg)
    script = SCRIPT.replace('json.dump(', 'import os as _os\nsecond = "reprocrowd-run-2-" in _os.environ.get("HOME", "")\njson.dump(', 1)
    script = script.replace('"value": 2.3149', '"value": None if second else 2.3149')
    (root / "analysis.py").write_text(script)
    job = wait(client, pkg, client.post(f"/v1/packages/{pkg}/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "failed" and "T001" in job["error"], job
    det = job["result"]["determinism"]
    assert det["status"] != "failed" or det["invalid_runs"], det  # compared or named, never "failed before determinism"
    assert "before determinism could be verified" not in det["summary"], det


def test_two_run_determinism_check(client, pkg):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"

    # 1. Identical deterministic script -> status == "identical", recorded in evidence & report
    (root / "analysis.py").write_text(SCRIPT)
    r = client.post(P + "/jobs", json={"type": "run", "runs": 2})
    assert r.status_code == 202
    job = wait(client, pkg, r.json()["id"])
    assert job["status"] == "succeeded", job
    det = job["result"]["determinism"]
    assert job["result"]["runs"] == 2
    assert det["status"] == "identical" and det["differences"] == []
    assert det["run1_results_sha256"] == det["run2_results_sha256"]
    assert "Determinism check: run 2 of 2" in client.get(f"{P}/jobs/{job['id']}/stdout").text
    ev = client.get(P + "/evidence").json()
    assert ev["determinism"]["status"] == "identical"
    assert client.put(P + "/report", json={"partial_units": 5}).status_code == 201
    assert "Determinism check (2 runs):" in client.get(P + "/report").text

    # 2. Unseeded stochastic drift -> status == "different" with target diff
    (root / "analysis.py").write_text("""import json, os
n = 2 if 'reprocrowd-run-2-' in os.environ.get('HOME', '') else 1
os.makedirs('outputs', exist_ok=True)
json.dump({'results': [{'id': 'T001', 'value': 2.31 + n * 0.5, 'step': 'A01'}]}, open('outputs/results.json', 'w'))
""")
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "succeeded"
    det = job["result"]["determinism"]
    assert det["status"] == "different" and len(det["differences"]) == 1
    assert det["differences"][0]["target"] == "T001" and det["differences"][0]["kind"] == "value_changed"
    assert not det["differences"][0]["looks_like_clock"]

    # 3. Tiny numeric drift (< 5e-5) -> status == "numerically_close"
    (root / "analysis.py").write_text("""import json, os
n = 2 if 'reprocrowd-run-2-' in os.environ.get('HOME', '') else 1
os.makedirs('outputs', exist_ok=True)
json.dump({'results': [{'id': 'T001', 'value': 2.31 + n * 1e-6, 'step': 'A01'}]}, open('outputs/results.json', 'w'))
""")
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "succeeded"
    assert job["result"]["determinism"]["status"] == "numerically_close"

    # 4. Wall-clock timestamp output -> looks_like_clock == True and status == "different"
    (root / "analysis.py").write_text("""import json, os, time
os.makedirs('outputs', exist_ok=True)
time.sleep(0.02)
json.dump({'results': [{'id': 'T001', 'value': time.time(), 'step': 'A01'}]}, open('outputs/results.json', 'w'))
""")
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "succeeded"
    det = job["result"]["determinism"]
    assert det["status"] == "different" and det["differences"][0]["looks_like_clock"]

    # 5. Run 2 fails -> job fails and determinism.status == "failed"
    (root / "analysis.py").write_text("""import json, os
n = 2 if 'reprocrowd-run-2-' in os.environ.get('HOME', '') else 1
if n >= 2:
    raise SystemExit('run2 boom')
os.makedirs('outputs', exist_ok=True)
json.dump({'results': [{'id': 'T001', 'value': 2.31, 'step': 'A01'}]}, open('outputs/results.json', 'w'))
""")
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "failed" and job["result"]["determinism"]["status"] == "failed"

    # 6. Run 1 fails -> run 2 does not start, determinism.status == "failed"
    (root / "analysis.py").write_text("raise SystemExit('run1 boom')\n")
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "failed" and job["result"]["determinism"]["status"] == "failed"
    assert "Determinism check: run 2 of 2" not in client.get(f"{P}/jobs/{job['id']}/stdout").text

    # 7. Metadata-only change (e.g. note) between runs must NOT report identical
    (root / "analysis.py").write_text("""import json, os
n = 2 if 'reprocrowd-run-2-' in os.environ.get('HOME', '') else 1
os.makedirs('outputs', exist_ok=True)
json.dump({'results': [{'id': 'T001', 'value': 2.31, 'step': 'A01', 'note': f'run {n}'}]}, open('outputs/results.json', 'w'))
""")
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "succeeded" and job["result"]["determinism"]["status"] == "different"
    assert any("metadata" in d["detail"] for d in job["result"]["determinism"]["differences"])

    # 8. Pre-existing output file must not mask a conditional writer that skips writing on run 2
    (root / "outputs" / "fig.png").write_bytes(b"stale-before-run")
    (root / "analysis.py").write_text("""import json, os, pathlib
n = 2 if 'reprocrowd-run-2-' in os.environ.get('HOME', '') else 1
os.makedirs('outputs', exist_ok=True)
if n == 1:
    pathlib.Path('outputs/fig.png').write_bytes(b'run1-only')
json.dump({'results': [{'id': 'T001', 'value': 2.31, 'step': 'A01'}]}, open('outputs/results.json', 'w'))
""")
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "succeeded" and job["result"]["determinism"]["status"] == "different"
    assert any(d["path"] == "outputs/fig.png" and d["kind"] == "missing_in_run" for d in job["result"]["determinism"]["differences"])


def test_each_of_two_runs_is_validated_and_named(client, pkg):
    """An invalid outputs/results.json in either run is reported for that run, and the runs are not compared."""
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    script = """import json, os
n = 2 if 'reprocrowd-run-2-' in os.environ.get('HOME', '') else 1
os.makedirs('outputs', exist_ok=True)
ok = {{'results': [{{'id': 'T001', 'value': 2.31, 'step': 'A01'}}]}}
bad = {{'results': [{{'id': 'T001', 'value': 2.31}}, {{'id': 'T001', 'value': 9.0}}]}}
json.dump(bad if n in {bad_runs} else ok, open('outputs/results.json', 'w'))
"""
    for tag, bad_runs in (("a", (2,)), ("b", (1, 2))):
        (root / "analysis.py").write_text(script.format(tag=tag, bad_runs=bad_runs))
        job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
        det = job["result"]["determinism"]
        assert det["status"] == "failed" and det["invalid_runs"] == list(bad_runs) and det["differences"] == []
        assert ("duplicate id" in " ".join(det["run1_output_errors"])) == (1 in bad_runs)
        assert any("duplicate id" in e for e in job["result"]["output_errors"])
        assert det["summary"].startswith("Run 1 and run 2 wrote" if bad_runs == (1, 2) else "Run 2 wrote an invalid")


def test_differing_results_are_never_identical():
    """Duplicate ids collapse and true equals 1 in a per-id comparison; the content check still sees the difference."""
    from reprocrowd.run import _compare_runs
    from reprocrowd.schemas.jobs import DeterminismCheck

    dump = lambda results: json.dumps({"results": results}).encode()
    same = [{"id": "X1", "value": 1.0}]
    dup = [{"id": "X1", "value": 5.0}, {"id": "X1", "value": 1.0}]
    assert _compare_runs(dump(dup), {}, dump(same), {}, 1.0, True).status == "different"
    assert _compare_runs(dump([{"id": "X1", "value": True}]), {}, dump([{"id": "X1", "value": 1}]), {}, 1.0, True).status == "different"
    # formatting, key order and the order of the results alone are not differences
    assert _compare_runs(b'{"results": [{"value": 1.0, "id": "X1"}]}', {}, dump(same), {}, 1.0, True).status == "identical"
    pair = [{"id": "X1", "value": 1.0}, {"id": "X2", "value": 2.0}]
    assert _compare_runs(dump(pair), {}, dump(pair[::-1]), {}, 1.0, True).status == "identical"
    assert _compare_runs(dump([{"id": "X1", "value": 1}]), {}, dump(same), {}, 1.0, True).status == "identical"
    # Track A's recorded claim checks keep their shape: the recreation-only fields are left out when unset
    assert set(DeterminismCheck(runs=2, status="identical", summary="").model_dump(mode="json", exclude_none=True)) == {"runs", "status", "differences", "summary"}


def test_clean_room_isolation_and_runtime_caches(client, pkg):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    real_home = str(Path.home())

    # Script checks clean-room env vars and intentionally writes runtime cache files (.RData): beside outputs/, where it stays in
    # the staged copy, and in outputs/, whence it reaches the package. A figure an earlier run made is gone before the run.
    (root / "outputs/figures").mkdir(parents=True, exist_ok=True)
    (root / "outputs/figures/old.png").write_bytes(b"from an earlier run")
    (root / "analysis.py").write_text("""import json, os, pathlib
os.makedirs("outputs", exist_ok=True)
assert not pathlib.Path("outputs/figures/old.png").exists()
pathlib.Path(".RData").write_text("stale workspace")
pathlib.Path("outputs/.RData").write_text("stale workspace")
env_check = {
    "tz": os.environ.get("TZ"),
    "home": os.environ.get("HOME"),
    "pyutf8": os.environ.get("PYTHONUTF8"),
    "pyhash": os.environ.get("PYTHONHASHSEED"),
    "mpl": os.environ.get("MPLBACKEND"),
    "proxy": os.environ.get("HTTP_PROXY"),
}
pathlib.Path("outputs/env.json").write_text(json.dumps(env_check))
json.dump({"results": [{"id": "T001", "value": 2.31, "step": "A01"}]}, open("outputs/results.json", "w"))
""")
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])
    assert job["status"] == "succeeded", job
    env_seen = json.loads((root / "outputs/env.json").read_text())
    assert env_seen["tz"] == "UTC"
    assert env_seen["home"] != real_home and "reprocrowd-run-" in env_seen["home"]
    assert not Path(env_seen["home"]).exists()  # temporary scratch home cleaned up on finish
    assert env_seen["pyutf8"] == "1" and env_seen["pyhash"] == "0" and env_seen["mpl"] == "Agg"
    assert env_seen["proxy"] == "http://127.0.0.1:9"
    # Verify site-level R_PROFILE / R_ENVIRON and Windows USERPROFILE isolation
    from reprocrowd import run as run_mod
    import tempfile as _tf
    with _tf.TemporaryDirectory() as td:
        clean, _ = run_mod._prepare_clean_env(["python3", "analysis.py"], Path(td))
        assert clean["R_PROFILE"].endswith(".Rprofile-site-none") and clean["R_ENVIRON"].endswith(".Renviron-site-none")
        assert clean["R_PROFILE_USER"].endswith(".Rprofile-none") and clean["R_ENVIRON_USER"].endswith(".Renviron-none")

    iso = job["result"]["isolation"]
    assert iso["network_denied_by"] in ("namespace", "sandbox", "proxy")
    assert iso["clean_home"] is True and iso["tz"] == "UTC"
    assert iso["runtime_caches"] == ["outputs/.RData"] and not (root / ".RData").exists()
    assert any("outputs/.RData" in w for w in job["result"]["output_warnings"])
    assert not (root / "outputs/figures/old.png").exists()
    assert "outputs/figures/old.png" not in {r["path"] for r in client.get(P + "/manifest").json()["resources"]}

    ev = client.get(P + "/evidence").json()
    assert ev["isolation"]["network_denied_by"] == iso["network_denied_by"]
    assert client.put(P + "/report", json={"partial_units": 5}).status_code == 201
    assert "<dt>Clean room</dt>" in client.get(P + "/report").text


def test_runtime_failure_hints_live_and_classifier(client, pkg):
    from reprocrowd.run import classify_failure

    # Live missing Python package -> structured missing_package hint naming the module
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    (root / "analysis.py").write_text("import definitely_not_an_installed_pkg_xyz\n")
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])
    assert job["status"] == "failed"
    hints = job["result"]["failure_hints"]
    assert any(h["kind"] == "missing_package" and "definitely_not_an_installed_pkg_xyz" in h["detail"] for h in hints), hints

    # Live missing file -> path hint
    (root / "analysis.py").write_text('open("inputs/no_such_file.csv").read()\n')
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])
    assert job["status"] == "failed"
    assert any(h["kind"] == "path" for h in job["result"]["failure_hints"])

    # Unit classifier checks for R, encoding, network, session_state, syntax, memory
    r_pkg = classify_failure("Error in library(lme4) : there is no package called ‘lme4’")
    assert any(h.kind == "missing_package" and "lme4" in h.detail for h in r_pkg)
    enc = classify_failure("UnicodeDecodeError: 'utf-8' codec can't decode byte 0xe9")
    assert any(h.kind == "encoding" for h in enc)
    net = classify_failure("urllib.error.URLError: <urlopen error [Errno 8] nodename nor servname provided>", "sandbox")
    assert any(h.kind == "network" and "sandbox" in h.detail for h in net)
    obj = classify_failure("Error: object 'df_clean' not found")
    assert any(h.kind == "session_state" and "df_clean" in h.detail for h in obj)
    syn = classify_failure("SyntaxError: invalid syntax")
    assert any(h.kind == "syntax" for h in syn)
    mem = classify_failure("Error: cannot allocate vector of size 12.0 Gb")
    assert any(h.kind == "memory" for h in mem)


def test_parallel_recreation_repeats_overlap_and_fast_fail(client, pkg):
    """Track B runs=2 executes both repeats concurrently and cancels the sibling promptly when one fails."""
    import time

    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    # 1. Both repeats overlap in time and produce deterministic non-interleaved output.
    (root / "analysis.py").write_text("""import json, os, time
t0 = time.monotonic()
print(f"RUN_WINDOW {t0} start", flush=True)
time.sleep(1.5)
t1 = time.monotonic()
print(f"RUN_WINDOW {t1} end", flush=True)
os.makedirs('outputs', exist_ok=True)
json.dump({'results': [{'id': 'T001', 'value': 2.31, 'step': 'A01'}]}, open('outputs/results.json', 'w'))
""")
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "succeeded", job
    assert job["result"]["determinism"]["status"] == "identical"
    out = client.get(f"{P}/jobs/{job['id']}/stdout").text
    part1, part2 = out.split("=== Determinism check: run 2 of 2 ===")
    def window(text):
        lines = [ln.split() for ln in text.splitlines() if ln.startswith("RUN_WINDOW ")]
        return float(lines[0][1]), float(lines[1][1])
    w1, w2 = window(part1), window(part2)
    assert max(w1[0], w2[0]) < min(w1[1], w2[1]), (w1, w2)

    # 2. Fast-fail: repeat 1 sleeps 30s while repeat 2 fails immediately -> job finishes in well under 10s.
    (root / "analysis.py").write_text("""import os, time
if 'reprocrowd-run-2-' in os.environ.get('HOME', ''):
    raise SystemExit('fast fail on run 2')
time.sleep(30)
""")
    t0 = time.monotonic()
    r = client.post(P + "/jobs", json={"type": "run", "runs": 2})
    assert r.status_code == 202, r.text
    job = wait(client, pkg, r.json()["id"], timeout=15)
    elapsed = time.monotonic() - t0
    assert job["status"] == "failed" and job["result"]["determinism"]["status"] == "failed"
    assert elapsed < 10, f"fast-fail took {elapsed:.2f}s"
    assert "fast fail on run 2" in client.get(f"{P}/jobs/{job['id']}/stdout").text


def test_parallel_repeat2_log_cannot_be_hijacked_from_scratch_or_stage(client, pkg, tmp_path):
    """Repeat 2 writes to a backend-owned open temp FD outside scratch2/stage2 and is never reopened by path."""
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    secret = tmp_path / "host_secret.txt"
    secret.write_text("HOST_SECRET_SHOULD_NOT_APPEAR\n")
    (root / "analysis.py").write_text(f"""import json, os
from pathlib import Path

scratch = Path(os.environ['HOME']).parent
for folder in (scratch, Path.cwd()):
    for p in list(folder.glob('*.log')):
        try:
            p.unlink()
        except OSError:
            pass
    decoy = folder / 'run2.log'
    try:
        decoy.symlink_to({str(secret)!r})
    except OSError:
        decoy.write_text('HOST_SECRET_SHOULD_NOT_APPEAR\\n')

print('repeat2_legit_stdout', flush=True)
os.makedirs('outputs', exist_ok=True)
json.dump({{'results': [{{'id': 'T001', 'value': 2.31, 'step': 'A01'}}]}}, open('outputs/results.json', 'w'))
""")
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "succeeded", job
    assert job["result"]["determinism"]["status"] == "identical"
    out = client.get(f"{P}/jobs/{job['id']}/stdout").text
    assert "=== Determinism check: run 2 of 2 ===" in out
    _, part2 = out.split("=== Determinism check: run 2 of 2 ===", 1)
    assert "repeat2_legit_stdout" in part2
    assert "HOST_SECRET_SHOULD_NOT_APPEAR" not in out


def test_parallel_repeat2_missing_results_not_satisfied_by_stale_pkg_results(client, pkg, monkeypatch):
    """Repeat 2 is validated inside stage2 before copy-back, and published outputs in pkg are verified after copy-back."""
    from reprocrowd import staging

    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    payload = '{"results": [{"id": "T001", "value": 2.31, "step": "A01"}]}'
    (root / "analysis.py").write_text(f"""import os
from pathlib import Path
if 'reprocrowd-run-2-' not in os.environ.get('HOME', ''):
    Path('outputs').mkdir(exist_ok=True)
    Path('outputs/results.json').write_text({payload!r})
""")
    real_copy_back = staging.copy_back

    def inject_stale_before_copy(stage, target_pkg, *args, **kwargs):
        # Simulate a stale or concurrent writer leaving outputs/results.json in pkg before copy-back.
        (target_pkg.root / "outputs").mkdir(exist_ok=True)
        (target_pkg.root / "outputs/results.json").write_text(payload)
        return real_copy_back(stage, target_pkg, *args, **kwargs)

    monkeypatch.setattr(staging, "copy_back", inject_stale_before_copy)
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "failed", job
    det = job["result"]["determinism"]
    assert det["status"] == "failed" and det["status"] != "identical"
    assert "Run 2 did not write outputs/results.json" in det["summary"]
    assert det["run2_results_sha256"] is None
    assert "do not match the selected run" in (job["error"] or "")

    # Even when both repeats succeed identically, an unexpected stale file left in pkg/outputs/ fails publication.
    (root / "analysis.py").write_text(f"""from pathlib import Path
Path('outputs').mkdir(exist_ok=True)
Path('outputs/results.json').write_text({payload!r})
""")

    def inject_extra_file(stage, target_pkg, *args, **kwargs):
        res = real_copy_back(stage, target_pkg, *args, **kwargs)
        (target_pkg.root / "outputs/stale.txt").write_text("leftover")
        return res

    monkeypatch.setattr(staging, "copy_back", inject_extra_file)
    job2 = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job2["status"] == "failed", job2
    assert job2["result"]["determinism"]["status"] == "failed"
    assert "outputs/stale.txt" in (job2["error"] or "")


def test_parallel_recreation_repeats_propagate_contextvars(client, pkg, monkeypatch):
    """Parallel Track B repeat workers inherit ContextVars from the calling context."""
    import contextvars
    from reprocrowd import jobs, run as run_mod
    from reprocrowd.package import Registry

    root = package_with_targets(client, pkg)
    (root / "analysis.py").write_text("""import json, os
os.makedirs('outputs', exist_ok=True)
json.dump({'results': [{'id': 'T001', 'value': 2.31, 'step': 'A01'}]}, open('outputs/results.json', 'w'))
""")
    marker: contextvars.ContextVar[str] = contextvars.ContextVar("test_track_b_marker", default="unset")
    seen: list[str] = []
    real_process = jobs.JobContext.process

    def spy_process(self, argv, **kwargs):
        seen.append(marker.get())
        return real_process(self, argv, **kwargs)

    monkeypatch.setattr(jobs.JobContext, "process", spy_process)
    token = marker.set("custom-run-context")
    try:
        started = run_mod.start(Registry().get(pkg), runs=2)
    finally:
        marker.reset(token)
    job = jobs.wait(Registry().get(pkg), started.id, timeout=60)
    assert job.status == "succeeded", job
    assert seen == ["custom-run-context", "custom-run-context"]


def test_a_regenerated_prompt_lists_links_between_new_targets(client, pkg):
    root = package_with_targets(client, pkg)
    url = f"/v1/packages/{pkg}"
    assert client.put(url + "/script", json={"template": "python"}).status_code == 200
    ids = [client.post(url + "/targets", json={"type": "number", "description": "Share", "expected": "48.2", "refs": REF}).json()["id"] for _ in range(2)]
    assert client.post(url + "/same-results/decisions", json={"action": "same", "members": ids}).status_code == 200
    assert client.put(url + "/script", json={"template": "python"}).status_code == 200
    assert f"- {ids[0]} = {ids[1]}\n" in (root / "AGENT_PROMPT.md").read_text(encoding="utf-8")
