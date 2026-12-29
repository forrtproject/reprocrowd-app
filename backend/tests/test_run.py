import json
from pathlib import Path

import pytest

from fake_snakemake import snakefile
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
    assert client.put(P + "/script", json={"template": "snakemake"}).status_code == 201
    return Path(client.get(P).json()["path"])


def test_run_and_compare(client, pkg):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    problem(client.get(P + "/comparison"), 409, "results_missing")
    (root / "Snakefile").write_text(snakefile(SCRIPT))
    r = client.post(P + "/jobs", json={"type": "run"})
    from reprocrowd import run
    # no shell (Windows has none): the snakemake found for the run (here the offline stand-in), then its arguments
    assert r.status_code == 202 and r.json()["argv"] == [*run.find_program("snakemake"), "--cores", "1"], r.json()["argv"]
    job = wait(client, pkg, r.json()["id"])
    assert job["status"] == "succeeded", job
    res = job["result"]
    assert res["type"] == "run" and res["results_file"] and res["output_errors"] == []
    assert res["output_warnings"] == ["T004: missing from the output"]
    log = [e["text"] for e in client.get(f"{P}/jobs/{job['id']}/events").json()]
    assert log[log.index("computing"):][:2] == ["computing", "a warning"]  # stderr is merged into the log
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
    (root / "Snakefile").write_text(snakefile("raise SystemExit('boom')\n"))
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])
    assert job["status"] == "failed" and job["exit_code"] == 1 and not job["result"]["results_file"]
    assert "boom" in client.get(f"{P}/jobs/{job['id']}/stdout").text
    problem(client.get(P + "/comparison"), 409, "results_missing")

    (root / "Snakefile").write_text(snakefile("import json,os\nos.makedirs('outputs',exist_ok=True)\njson.dump({'results':[{'id':'T001','value':'n/a'}]},open('outputs/results.json','w'))\n"))
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])
    assert job["result"]["output_errors"] == ["results[0] (T001): number target needs a numeric value"]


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


def test_programs_are_found_where_windows_and_r_put_them(monkeypatch, real_snakemake):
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
    # elsewhere, the program on the PATH as it is, or a clear error that says how to install it
    with pytest.raises(ApiError) as e:
        run.run_argv("snakemake --cores 1")
    assert e.value.code == "program_not_found" and "snakemake.readthedocs.io" in e.value.message
    on_path["snakemake"] = "/usr/bin/snakemake"
    assert run.run_argv("snakemake --cores 1") == ["/usr/bin/snakemake", "--cores", "1"]


def test_a_program_python_runs_brings_its_interpreter_and_script(tmp_path, monkeypatch):
    """Snakemake as pip, pipx, uv or conda install it: a script whose first line names Python. An OS sandbox needs the
    interpreter's own folders and the script itself, which may lie in the hidden home folder."""
    import sys

    from reprocrowd import run

    venv_python = tmp_path / "venv" / "bin" / "python3"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("")
    tool = tmp_path / "bin" / "snakemake"
    tool.parent.mkdir()
    tool.write_text(f"#!{venv_python}\nimport snakemake\n")
    assert run.python_program([str(tool), "--cores", "1"]) == ([str(venv_python)], [tool])
    # through env, along the run's PATH
    monkeypatch.setattr(run.shutil, "which", lambda name, path=None: str(venv_python) if name == "python3" else str(tool) if name == str(tool) else None)
    tool.write_text("#!/usr/bin/env -S python3 -u\n")
    assert run.python_program([str(tool), "--cores", "1"]) == ([str(venv_python)], [tool])
    tool.write_text("#!/bin/sh\nexec real-snakemake \"$@\"\n")  # not Python: nothing to add
    assert run.python_program([str(tool)]) is None
    # Python itself, and a script it starts by absolute path (the offline stand-in); a relative one is in the package
    script = tmp_path / "fake.py"
    script.write_text("")
    assert run.python_program([sys.executable, str(script), "--cores", "1"]) == ([sys.executable], [script])
    assert run.python_program(["python3", "analysis.py"]) == (["python3"], [])
    assert run.python_program([r"C:\Windows\py.exe", "-3", "x.py"]) == ([r"C:\Windows\py.exe", "-3"], [])
    assert run.python_program(["/usr/bin/Rscript", "-e", "targets::tar_make()"]) is None


def test_a_windows_console_script_launcher_brings_its_interpreter(tmp_path):
    """On Windows pip, pipx, uv and conda install Snakemake as an .exe launcher, which has no text first line. Its Python is
    read from the launcher without running it: pip's (distlib's) #! line before the zip at its end, conda's -script.py
    beside it, or the python.exe of the environment whose Scripts folder holds it."""
    import zipfile
    from io import BytesIO

    from reprocrowd import run

    def launcher(path, shebang: bytes | None) -> Path:
        """A synthetic launcher: an executable stub (with a #! that isn't the launcher's in it), then for pip's the #! line
        and the zip with __main__.py; a generic launcher (conda's, a venv's) has neither."""
        archive = BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("__main__.py", "from snakemake.cli import main\nmain()\n")
        path.parent.mkdir(parents=True, exist_ok=True)
        stub = b"MZ\x90\x00" + b"\x00" * 1024 + b"#!C:\\decoy\\python.exe\n" + b"\x00" * 1024
        path.write_bytes(stub + (shebang + b"\r\n" + archive.getvalue() if shebang is not None else b""))
        return path

    tool = launcher(tmp_path / "pip" / "snakemake.exe", rb"#!C:\Users\me\AppData\Local\Programs\Python\Python313\python.exe")
    assert run.python_program([str(tool), "--cores", "1"]) == ([r"C:\Users\me\AppData\Local\Programs\Python\Python313\python.exe"], [tool])
    quoted = launcher(tmp_path / "spaces" / "snakemake.exe", rb'#!"C:\Program Files\Python313\python.exe"')
    assert run.python_program([str(quoted)]) == ([r"C:\Program Files\Python313\python.exe"], [quoted])
    # a launcher whose #! names another program, or a relative one: not known to be Python
    assert run.python_program([str(launcher(tmp_path / "other" / "tool.exe", rb"#!C:\tools\node.exe"))]) is None
    assert run.python_program([str(launcher(tmp_path / "rel" / "tool.exe", b"#!python.exe"))]) is None
    # conda: a generic launcher and the script beside it
    conda = launcher(tmp_path / "conda" / "Scripts" / "snakemake.exe", None)
    conda_py = str(Path(tmp_path.anchor) / "conda" / "python.exe")  # guaranteed space-free; _shebang splits on whitespace
    (conda.parent / "snakemake-script.py").write_text(f"#!{conda_py}\nimport snakemake\n")
    assert run.python_program([str(conda)]) == ([conda_py], [conda, conda.parent / "snakemake-script.py"])
    # a POSIX text-shebang script that happens to end in .exe still falls back to _shebang
    text_exe = tmp_path / "posix" / "tool.exe"
    text_exe.parent.mkdir(parents=True)
    text_py = str(Path(tmp_path.anchor) / "python3")  # platform-neutral absolute path
    text_exe.write_text(f"#!{text_py}\nprint('hi')\n")
    assert run.python_program([str(text_exe)]) == ([text_py], [text_exe])
    # a virtual environment's launcher with nothing readable in it: the python.exe of its Scripts folder
    venv = launcher(tmp_path / "venv" / "Scripts" / "snakemake.exe", None)
    assert run.python_program([str(venv)]) is None
    (venv.parent / "python.exe").write_bytes(b"MZ")
    assert run.python_program([str(venv)]) == ([str(venv.parent / "python.exe")], [venv])
    # an .exe outside a Scripts folder with no #! line: nothing known, and nothing run to find out
    assert run.python_program([str(launcher(tmp_path / "bin" / "snakemake.exe", None))]) is None


def _results_script(t001: str) -> str:
    return SCRIPT.replace('{"id": "T001", "value": 2.3149, "step": "A01"}', t001)


def test_an_error_instead_of_a_value_fails_the_run_after_run_1(client, pkg):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    # the noma case: the script catches each step's exception, writes null with the reason, and exits 0
    (root / "Snakefile").write_text(snakefile(_results_script('{"id": "T001", "value": None, "step": "A01", '
                                                      '"note": "not computed: step A01 failed (KeyError: \'d\')"}')))
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert (job["status"], job["exit_code"]) == ("failed", 0), job
    assert job["error"] == "1 result has an error instead of a value (not marked DATA_UNAVAILABLE): T001"
    det = job["result"]["determinism"]
    assert det["status"] == "failed" and det["summary"] == "Run 1 gave errors instead of values, so the runs were not compared."
    assert json.loads((root / "jobs" / job["id"] / "problems.json").read_text()) == [{"missing": ["T001"], "table": ["T003"], "omitted": ["T004"]}]
    assert client.get(P + "/attempts").json()["record"]["attempts"][0]["runs"][0]["status"] == "run_failed"


@pytest.mark.parametrize("t001,status", [
    ('{"id": "T001", "value": 2.3, "note": "STEP_ERROR: A01 fell back to a default"}', "failed"),
    ('{"id": "T001", "value": None, "note": "DATA_UNAVAILABLE: the item-level scores are not in the shared data"}', "succeeded"),
], ids=["step-error", "data-unavailable"])
def test_only_confirmed_absence_may_stand_in_for_a_value(client, pkg, t001, status):
    root = package_with_targets(client, pkg)
    (root / "Snakefile").write_text(snakefile(_results_script(t001)))
    job = wait(client, pkg, client.post(f"/v1/packages/{pkg}/jobs", json={"type": "run"}).json()["id"])
    assert job["status"] == status, job
    # a target left out (T004) or a table in another layout (T003, no header row) is coverage, not an error
    assert job.get("error") == ("1 result has an error instead of a value (not marked DATA_UNAVAILABLE): T001" if status == "failed" else None)


def test_two_run_determinism_check(client, pkg):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"

    # 1. Identical deterministic script -> status == "identical", recorded in evidence & report
    (root / "Snakefile").write_text(snakefile(SCRIPT))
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
    (root / "Snakefile").write_text(snakefile("""import json, os
n = 2 if 'reprocrowd-run-2-' in os.environ.get('HOME', '') else 1
os.makedirs('outputs', exist_ok=True)
json.dump({'results': [{'id': 'T001', 'value': 2.31 + n * 0.5, 'step': 'A01'}]}, open('outputs/results.json', 'w'))
"""))
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "succeeded"
    det = job["result"]["determinism"]
    assert det["status"] == "different" and len(det["differences"]) == 1
    assert det["differences"][0]["target"] == "T001" and det["differences"][0]["kind"] == "value_changed"
    assert not det["differences"][0]["looks_like_clock"]

    # 3. Tiny numeric drift (< 5e-5) -> status == "numerically_close"
    (root / "Snakefile").write_text(snakefile("""import json, os
n = 2 if 'reprocrowd-run-2-' in os.environ.get('HOME', '') else 1
os.makedirs('outputs', exist_ok=True)
json.dump({'results': [{'id': 'T001', 'value': 2.31 + n * 1e-6, 'step': 'A01'}]}, open('outputs/results.json', 'w'))
"""))
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "succeeded"
    assert job["result"]["determinism"]["status"] == "numerically_close"

    # 4. Wall-clock timestamp output -> looks_like_clock == True and status == "different"
    (root / "Snakefile").write_text(snakefile("""import json, os, time
os.makedirs('outputs', exist_ok=True)
time.sleep(0.02)
json.dump({'results': [{'id': 'T001', 'value': time.time(), 'step': 'A01'}]}, open('outputs/results.json', 'w'))
"""))
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "succeeded"
    det = job["result"]["determinism"]
    assert det["status"] == "different" and det["differences"][0]["looks_like_clock"]

    # 5. Run 2 fails -> job fails and determinism.status == "failed"
    (root / "Snakefile").write_text(snakefile("""import json, os
n = 2 if 'reprocrowd-run-2-' in os.environ.get('HOME', '') else 1
if n >= 2:
    raise SystemExit('run2 boom')
os.makedirs('outputs', exist_ok=True)
json.dump({'results': [{'id': 'T001', 'value': 2.31, 'step': 'A01'}]}, open('outputs/results.json', 'w'))
"""))
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "failed" and job["result"]["determinism"]["status"] == "failed"

    # 6. Run 1 fails -> run 2 does not start, determinism.status == "failed"
    (root / "Snakefile").write_text(snakefile("raise SystemExit('run1 boom')\n"))
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "failed" and job["result"]["determinism"]["status"] == "failed"
    assert "Determinism check: run 2 of 2" not in client.get(f"{P}/jobs/{job['id']}/stdout").text

    # 7. Metadata-only change (e.g. note) between runs must NOT report identical
    (root / "Snakefile").write_text(snakefile("""import json, os
n = 2 if 'reprocrowd-run-2-' in os.environ.get('HOME', '') else 1
os.makedirs('outputs', exist_ok=True)
json.dump({'results': [{'id': 'T001', 'value': 2.31, 'step': 'A01', 'note': f'run {n}'}]}, open('outputs/results.json', 'w'))
"""))
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "succeeded" and job["result"]["determinism"]["status"] == "different"
    assert any("metadata" in d["detail"] for d in job["result"]["determinism"]["differences"])

    # 8. Pre-existing output file must not mask a conditional writer that skips writing on run 2
    (root / "outputs" / "fig.png").write_bytes(b"stale-before-run")
    (root / "Snakefile").write_text(snakefile("""import json, os, pathlib
n = 2 if 'reprocrowd-run-2-' in os.environ.get('HOME', '') else 1
os.makedirs('outputs', exist_ok=True)
if n == 1:
    pathlib.Path('outputs/fig.png').write_bytes(b'run1-only')
json.dump({'results': [{'id': 'T001', 'value': 2.31, 'step': 'A01'}]}, open('outputs/results.json', 'w'))
"""))
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job["status"] == "succeeded" and job["result"]["determinism"]["status"] == "different"
    assert any(d["path"] == "outputs/fig.png" and d["kind"] == "missing_in_run" for d in job["result"]["determinism"]["differences"])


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
    (root / "Snakefile").write_text(snakefile("""import json, os, pathlib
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
"""))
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
    (root / "Snakefile").write_text(snakefile("import definitely_not_an_installed_pkg_xyz\n"))
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])
    assert job["status"] == "failed"
    hints = job["result"]["failure_hints"]
    assert any(h["kind"] == "missing_package" and "definitely_not_an_installed_pkg_xyz" in h["detail"] for h in hints), hints

    # Live missing file -> path hint
    (root / "Snakefile").write_text(snakefile('open("inputs/no_such_file.csv").read()\n'))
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
    (root / "Snakefile").write_text(snakefile("""import json, os, time
t0 = time.monotonic()
print(f"RUN_WINDOW {t0} start", flush=True)
time.sleep(1.5)
t1 = time.monotonic()
print(f"RUN_WINDOW {t1} end", flush=True)
os.makedirs('outputs', exist_ok=True)
json.dump({'results': [{'id': 'T001', 'value': 2.31, 'step': 'A01'}]}, open('outputs/results.json', 'w'))
"""))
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
    (root / "Snakefile").write_text(snakefile("""import os, time
if 'reprocrowd-run-2-' in os.environ.get('HOME', ''):
    raise SystemExit('fast fail on run 2')
time.sleep(30)
"""))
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
    (root / "Snakefile").write_text(snakefile(f"""import json, os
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
"""))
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
    (root / "Snakefile").write_text(snakefile(f"""import os
from pathlib import Path
if 'reprocrowd-run-2-' not in os.environ.get('HOME', ''):
    Path('outputs').mkdir(exist_ok=True)
    Path('outputs/results.json').write_text({payload!r})
"""))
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
    (root / "Snakefile").write_text(snakefile(f"""from pathlib import Path
Path('outputs').mkdir(exist_ok=True)
Path('outputs/results.json').write_text({payload!r})
"""))

    def inject_extra_file(stage, target_pkg, *args, **kwargs):
        res = real_copy_back(stage, target_pkg, *args, **kwargs)
        (target_pkg.root / "outputs/stale.txt").write_text("leftover")
        return res

    monkeypatch.setattr(staging, "copy_back", inject_extra_file)
    job2 = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert job2["status"] == "failed", job2
    assert job2["result"]["determinism"]["status"] == "failed"
    assert "outputs/stale.txt" in (job2["error"] or "")


def test_parallel_run1_error_summary_does_not_claim_run2_never_started(client, pkg):
    """When parallel runs both execute and run 1 writes an error instead of a value, the summary must not say run 2 did not start."""
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    script = (
        "print('REPEAT_STARTED', flush=True)\n"
        + _results_script('{"id": "T001", "value": None, "step": "A01", "note": "not computed: step A01 failed (ValueError: bad)"}')
    )
    (root / "Snakefile").write_text(snakefile(script))
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    out = client.get(f"{P}/jobs/{job['id']}/stdout").text
    part1, part2 = out.split("=== Determinism check: run 2 of 2 ===", 1)
    assert "REPEAT_STARTED" in part1 and "REPEAT_STARTED" in part2
    det = job["result"]["determinism"]
    assert det["status"] == "failed"
    assert "did not start" not in det["summary"]
    assert det["summary"] == "Run 1 gave errors instead of values, so the runs were not compared."


def test_rerun_replaces_output_directory_with_file(client, pkg):
    root = package_with_targets(client, pkg)

    def run(script):
        (root / "Snakefile").write_text(snakefile(SCRIPT + script))
        response = client.post(f"/v1/packages/{pkg}/jobs", json={"type": "run"})
        job = wait(client, pkg, response.json()["id"])
        assert job["status"] == "succeeded", job

    run("os.makedirs('outputs/plot')\nopen('outputs/plot/a.csv', 'w').write('first')\n")
    plot = root / "outputs/plot"
    assert (plot / "a.csv").read_text() == "first"
    run("open('outputs/plot', 'w').write('second')\n")
    assert plot.read_text() == "second"


def test_output_cleanup_preserves_root_and_does_not_follow_links(pkg, tmp_path):
    from reprocrowd.package import Registry
    from reprocrowd.run import _clear_live_outputs

    package = Registry().get(pkg)
    root = package.path("outputs")
    (root / "empty/subdir").mkdir(parents=True)
    _clear_live_outputs(package, "first")
    assert root.is_dir() and not (root / "empty").exists()
    outside = tmp_path / "outside"
    (outside / "empty").mkdir(parents=True)
    (root / "keep").mkdir()
    link = root / "keep/link"
    link.symlink_to(outside, target_is_directory=True)
    _clear_live_outputs(package, "second")
    assert link.is_symlink() and (outside / "empty").is_dir()


def test_rejected_rerun_leaves_live_outputs_and_manifest_untouched(client, pkg, monkeypatch):
    """A rerun rejected during staging or job admission must not delete prior outputs, figures, or change manifest/history."""
    from reprocrowd import jobs, run, staging
    from reprocrowd.errors import ApiError, conflict
    from reprocrowd.package import Registry

    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    (root / "Snakefile").write_text(snakefile(SCRIPT + "\nopen('outputs/fig.png', 'wb').write(b'PNG-DATA')\n"))
    initial = wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])
    assert initial["status"] == "succeeded", initial

    results_path = root / "outputs/results.json"
    fig_path = root / "outputs/fig.png"
    manifest_path = root / "datapackage.json"
    results_bytes = results_path.read_bytes()
    fig_bytes = fig_path.read_bytes()
    manifest_bytes = manifest_path.read_bytes()
    jobs_before = [j["id"] for j in client.get(P + "/jobs").json()]
    package = Registry().get(pkg)

    def assert_unchanged() -> None:
        assert results_path.read_bytes() == results_bytes
        assert fig_path.read_bytes() == fig_bytes
        assert manifest_path.read_bytes() == manifest_bytes
        assert [j["id"] for j in client.get(P + "/jobs").json()] == jobs_before

    def boom(*args, **kwargs):
        raise RuntimeError("injected staging failure")

    def busy(*args, **kwargs):
        raise conflict("job_running", "busy")

    for runs in (1, 2):
        with monkeypatch.context() as m:
            m.setattr(staging, "prepare", boom)
            with pytest.raises(RuntimeError, match="injected staging failure"):
                run.start(package, runs=runs)
        assert_unchanged()

    with monkeypatch.context() as m:
        m.setattr(staging, "clone", boom)
        with pytest.raises(RuntimeError, match="injected staging failure"):
            run.start(package, runs=2)
    assert_unchanged()

    for runs in (1, 2):
        with monkeypatch.context() as m:
            m.setattr(jobs, "_claim", busy)
            with pytest.raises(ApiError, match="busy"):
                run.start(package, runs=runs)
        assert_unchanged()


def test_rel_diff_avoids_overflow_and_check_results_rejects_overflow_json(tmp_path):
    from reprocrowd import run
    from reprocrowd.package import Package, dump_json, init_package
    from reprocrowd.schemas.curation import Target

    assert run._rel_diff(1e308, -1e308) == 2.0
    assert run._rel_diff(0.0, 0.0) == 0.0
    with pytest.raises(ValueError):
        dump_json({"diff": float("inf")})
    with pytest.raises(ValueError):
        dump_json({"diff": float("nan")})

    pkg_root = tmp_path / "pkg"
    init_package(pkg_root, "pkg", None)
    pkg = Package("pkg", pkg_root)
    (pkg_root / "outputs").mkdir(exist_ok=True)
    (pkg_root / "outputs" / "results.json").write_text('{"schema_version":"1.0","results":[{"id":"T001","value":1e309}]}')
    t = Target(id="T001", type="categorical", description="x", expected="inf", unreferenced=True, note="n")
    errors, _ = run.check_results_at(pkg_root, pkg, [t])
    assert errors
