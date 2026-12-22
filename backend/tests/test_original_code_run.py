"""Track A execution through the jobs API, using only synthetic author inputs."""
import json
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from reprocrowd import drivers, jobs, sandbox
from reprocrowd.config import load_settings, settings
from reprocrowd.run import find_program
from test_api import problem
from test_jobs import wait
from test_original_code_stage1 import add_inputs, approval, entry, mapping, pkg_a, propose, spec, target


@pytest.fixture
def portable(client, monkeypatch):
    # The portable cases exercise staging and extraction on CI hosts with or
    # without a sandbox. The RDS positive case requires real confinement.
    monkeypatch.setattr(settings(), "run_enforce_sandbox", False)
    return client


def configure(client, pkg, tmp_path, tree, *, entrypoints=None, mappings=None, targets=None, **options):
    url = f"/v1/packages/{pkg.id}"
    names = add_inputs(client, pkg, tmp_path, tree) if tree else {}
    for result in targets if targets is not None else [target(42)]:
        response = client.post(url + "/targets", json=result)
        assert response.status_code == 201, response.text
    data = spec(entrypoints=entrypoints if entrypoints is not None else [entry(path="a.py", runner="python_script")],
                mappings=mappings if mappings is not None else [mapping(artifact_relpath="res.csv", selector={"row": 1, "column": "n"})],
                **options)
    response = client.put(url + "/original-code", json=data)
    assert response.status_code == 201, response.text
    return url, {p.removeprefix("inputs/proj/"): n for p, n in names.items()}


def start(client, url, **options):
    response = client.post(url + "/jobs", json={"type": "run"} | options)
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "running"
    return response.json()["id"]


def run_job(client, pkg, url, **options):
    return wait(client, pkg.id, start(client, url, **options), timeout=55)


def read(pkg, rel):
    return json.loads(pkg.path(rel).read_bytes())


def require_r(*libraries, pandoc=False):
    if not (r := find_program("Rscript")) or (pandoc and not drivers.check_pandoc()):
        pytest.skip("Rscript or Pandoc is unavailable")
    if libraries:
        code = "quit(status=as.integer(!all(sapply(commandArgs(TRUE), requireNamespace, quietly=TRUE))))"
        if subprocess.run([*r, "--vanilla", "-e", code, *libraries], capture_output=True, timeout=15).returncode:
            pytest.skip(f"R packages required: {', '.join(libraries)}")


def input_bytes(pkg):
    return {p.relative_to(pkg.root): p.read_bytes() for p in (pkg.root / "inputs").rglob("*") if p.is_file()}


PYTHON = "from pathlib import Path\nPath('res.csv').write_text('n\\n42\\n')\n"


def test_original_r_is_confined_and_repeats_in_fresh_projects(client, pkg_a, tmp_path):
    require_r("here", "jsonlite", "ragg")
    if not sandbox.probe_sandbox().available:
        pytest.skip("RDS extraction requires a verified OS sandbox")
    data = """
stopifnot(identical(commandArgs(TRUE), "42"))
stopifnot(!file.exists(here::here("results", "stale.csv")))
stopifnot(!file.exists(here::here("res.csv")))
d <- read.csv(here::here("data.csv"))
stopifnot(d$n == 42)
write.csv(d, here::here("res.csv"), row.names=FALSE)
saveRDS(list(estimate=d$n), here::here("res.rds"))
ragg::agg_png(here::here("figure.png"), width=120, height=120)
par(mar=c(0,0,0,0))
plot(1, axes=FALSE)
invisible(dev.off())
"""
    url, _ = configure(
        client, pkg_a, tmp_path, {"code/a.R": data, "study.Rproj": "Version: 1.0\n", "data.csv": "n\n42\n",
                                "renv.lock": "{}", "results/stale.csv": "n\n99\n"},
        entrypoints=[entry(path="code/a.R", working_dir="code", args=["42"])],
        targets=[target(42), target(42), target(type="figure", expected=None)],
        mappings=[
            mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"}),
            mapping("T002", artifact_relpath="res.rds", kind="rds_path", selector={"path": [{"key": "estimate"}]}),
            mapping("T003", artifact_relpath="figure.png", kind="figure_file", selector={}),
        ],
        quarantine_preexisting=["inputs/proj/results/stale.csv"],
    )
    before = input_bytes(pkg_a)
    job = run_job(client, pkg_a, url, runs=2)
    result = job["result"]
    log = pkg_a.path(job["stdout"]).read_text()
    assert job["status"] == "succeeded", (job, log)
    assert result["isolation"]["confined"] is True
    assert result["claim_determinism"]["status"] == "identical", read(pkg_a, result["attempt_file"])
    assert read(pkg_a, "outputs/results.json") == {"schema_version": "1.0", "results": [
        {"id": "T001", "value": 42, "step": "E01"},
        {"id": "T002", "value": 42, "step": "E01"},
        {"id": "T003", "file": "outputs/figures/T003.png", "step": "E01"},
    ]}
    assert pkg_a.path("outputs/figures/T003.png").is_file()
    assert input_bytes(pkg_a) == before
    assert result["quarantined_preexisting"]["inputs/proj/results/stale.csv"].startswith("sha256:")
    env = result["environment_snapshot"]
    assert env["renv_lock_detected"] and "here" in env["installed_libraries"]["r"]
    attempt = read(pkg_a, result["attempt_file"])
    assert [r["run"] for r in attempt["runs"]] == [1, 2]
    assert all(r["entrypoints"][0]["sentinel_ok"] for r in attempt["runs"])
    assert "attestations.json" not in result["snapshot"]


def test_exact_claim_determinism_ignores_noisy_html_and_reads_step_log(client, pkg_a, tmp_path):
    code = PYTHON + """
from time import time_ns
from sys import argv
assert argv[1:] == ['portable argument']
assert not Path('noise.html').exists()
Path('noise.html').write_text(f'<p>{time_ns()}</p>')
print('Mean: 42')
"""
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": code}, targets=[target(42), target(42)],
                       entrypoints=[entry(path="a.py", runner="python_script", args=["portable argument"])],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"}),
                                 mapping("T002", artifact_relpath="stdout.log", kind="log_regex",
                                         selector={"pattern": r"^Mean: (\d+)$"})])
    available = sandbox.probe_sandbox().available
    job = run_job(client, pkg_a, url, runs=2, allow_unconfined=not available)
    result = job["result"]
    assert job["status"] == "succeeded", job
    assert result["isolation"]["confined"] == available
    assert result["claim_determinism"]["status"] == "identical", read(pkg_a, result["attempt_file"])
    one, two = read(pkg_a, result["attempt_file"])["runs"]
    assert one["entrypoints"][0]["artifacts"]["noise.html"] != two["entrypoints"][0]["artifacts"]["noise.html"]
    assert "Mean: 42" in pkg_a.path(job["stdout"]).read_text()
    assert "Mean: 42" in pkg_a.path(result["entrypoints"][0]["log_path"]).read_text()


def test_unseeded_random_claim_is_different(portable, pkg_a, tmp_path):
    url, _ = configure(portable, pkg_a, tmp_path, {"a.py": r"""
from pathlib import Path
from random import random
Path('res.csv').write_text(f'n\n{random()}\n')
"""})
    result = run_job(portable, pkg_a, url, runs=2)["result"]
    assert result["claim_determinism"]["status"] == "different"
    assert result["claim_determinism"]["differences"][0]["target"] == "T001"


def test_file_copy_and_touch_do_not_count_as_fresh_evidence(portable, pkg_a, tmp_path):
    require_r()
    url, _ = configure(portable, pkg_a, tmp_path, {"a.R": 'file.copy("shipped.csv", "res.csv")\nSys.setFileTime("shipped.csv", Sys.time())\n',
                                                 "shipped.csv": "n\n42\n"},
                       entrypoints=[entry(path="a.R")],
                       targets=[target(42), target(42)],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"}),
                                 mapping("T002", artifact_relpath="shipped.csv", selector={"row": 1, "col": "n"})])
    result = run_job(portable, pkg_a, url)["result"]
    record = result["entrypoints"][0]
    assert record["copied_from_workspace"] == ["res.csv"]
    assert "shipped.csv" not in record["artifacts"]
    one, two = read(pkg_a, result["extraction_file"])["entries"]
    assert one["ok"] and one["copied_from_workspace"]
    assert not two["ok"] and two["error_code"] == "artifact_missing"


def approve(client, url, response):
    assert response.status_code == 201, response.text
    patch = response.json()
    if patch["status"] == "approved":
        return patch["id"]
    applied = client.post(f"{url}/repairs/{patch['id']}:approve", json=approval(patch))
    assert applied.status_code == 200, applied.text
    return patch["id"]


def test_portability_patch_is_staged_and_drift_refuses_before_mutation(portable, pkg_a, tmp_path):
    script = "d = open('/old/data.csv').read()\n" + PYTHON.replace("'n\\n42\\n'", "d")
    url, names = configure(portable, pkg_a, tmp_path, {"a.py": script, "data.csv": "n\n42\n"})
    rep = portable, url + "/repairs", names, pkg_a
    patch = approve(portable, url, propose(rep, "a.py", (1, "d = open('data.csv').read()"), resource="data.csv"))
    before = input_bytes(pkg_a)
    result = run_job(portable, pkg_a, url)["result"]
    record = result["entrypoints"][0]
    assert (record["provenance"], record["applied_patch_ids"]) == ("technical_adaptation", [patch])
    assert read(pkg_a, "outputs/results.json")["results"][0]["value"] == 42
    assert input_bytes(pkg_a) == before
    assert {"repairs.json", "REPRODUCTION-NOTES.txt", "original_code.json", "results_schema.json"} <= result["snapshot"].keys()
    previous = pkg_a.path("outputs/results.json").read_bytes()
    pkg_a.path("inputs/proj/a.py").write_text(script + "# edited after approval\n")
    problem(portable.post(url + "/jobs", json={"type": "run"}), 409, "patch_stale")
    assert pkg_a.path("outputs/results.json").read_bytes() == previous


def test_semantic_patch_propagates_through_workspace_steps(portable, pkg_a, tmp_path):
    url, names = configure(portable, pkg_a, tmp_path, {"a.py": PYTHON.replace("42", "41"),
                                                     "b.py": "from pathlib import Path\nPath('second.csv').write_bytes(Path('res.csv').read_bytes())\n",
                                                     "c.py": "assert True\n"},
                           entrypoints=[entry(id="E02", path="b.py", runner="python_script", depends_on=["E01"]),
                                        entry(path="a.py", runner="python_script"),
                                        entry(id="E03", path="c.py", runner="python_script")],
                           mappings=[mapping(entrypoint="E02", artifact_relpath="second.csv", selector={"row": 1, "col": "n"})])
    rep = portable, url + "/repairs", names, pkg_a
    patch = approve(portable, url, propose(rep, "a.py", (2, "Path('res.csv').write_text('n\\n42\\n')"), category="bugfix"))
    result = run_job(portable, pkg_a, url)["result"]
    assert [r["id"] for r in result["entrypoints"]] == ["E01", "E02", "E03"]
    for record in result["entrypoints"]:
        assert (record["provenance"], record["applied_patch_ids"]) == ("approved_change", [patch])
    assert "res.csv" not in result["entrypoints"][1]["artifacts"]
    assert read(pkg_a, result["extraction_file"])["entries"][0]["provenance"] == "approved_change"


def test_missing_stata_records_blocker_in_partial_attempt(portable, pkg_a, tmp_path, monkeypatch):
    require_r()
    monkeypatch.setattr(drivers, "find_stata_cli", lambda: None)
    url, _ = configure(portable, pkg_a, tmp_path, {"a.R": 'write.csv(data.frame(n=42), "res.csv", row.names=FALSE)\n',
                                                 "model.do": "* Stata\n"},
                       entrypoints=[entry(path="a.R"), entry(id="E02", path="model.do", runner="stata_do")],
                       targets=[target(42), target(42)],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"}),
                                 mapping("T002", entrypoint="E02")])
    job = run_job(portable, pkg_a, url, runs=2)
    assert job["status"] == "succeeded", job
    result = job["result"]
    r, stata = result["entrypoints"]
    assert r["status"] == "succeeded"
    assert (stata["status"], stata["blocker_code"]) == ("blocked", "missing_runtime")
    assert read(pkg_a, result["extraction_file"])["entries"][1]["error_code"] == "missing_runtime"
    assert result["claim_determinism"]["status"] == "identical"


def test_rmd_chunk_error_fails_and_skips_dependent_entrypoint(portable, pkg_a, tmp_path):
    require_r("knitr", "rmarkdown", pandoc=True)
    text = '---\ntitle: "Fixture"\noutput: html_document\n---\n\n```{r}\nknitr::opts_chunk$set(error=TRUE)\n```\n\n```{r}\nstop("boom")\n```\n'
    url, _ = configure(portable, pkg_a, tmp_path, {"a.Rmd": text, "b.py": PYTHON},
                       entrypoints=[entry(path="a.Rmd", runner="r_markdown"),
                                    entry(id="E02", path="b.py", runner="python_script", depends_on=["E01"])])
    job = run_job(portable, pkg_a, url)
    assert job["status"] == "failed"
    record, dependent = job["result"]["entrypoints"]
    assert record["status"] == "failed" and record["sentinel_ok"] is False
    assert (dependent["status"], dependent["blocker_code"]) == ("skipped", "entrypoint_failed")
    assert "boom" in pkg_a.path(record["log_path"]).read_text()
    assert not pkg_a.path("outputs/results.json").exists()


def test_blocked_original_code_leaves_no_job_or_touches_prior_output(client, pkg_a, tmp_path):
    url = f"/v1/packages/{pkg_a.id}"
    problem(client.post(url + "/jobs", json={"type": "run"}), 409, "original_code_blocked")
    configure(client, pkg_a, tmp_path, {}, entrypoints=[], mappings=[], targets=[],
              blockers=[{"code": "no_author_code", "detail": "No files were available"}])
    old = pkg_a.path("outputs/results.json")
    old.parent.mkdir(exist_ok=True)
    old.write_text("original")
    problem(client.post(url + "/jobs", json={"type": "run"}), 409, "original_code_blocked")
    assert not pkg_a.path("jobs").exists() and old.read_text() == "original"


def unavailable(platform, backend, active):
    return sandbox.SandboxCapability(platform, backend, False, active, "Test sandbox unavailable.")


def test_missing_sandbox_requires_override_and_rds_can_never_be_unconfined(client, pkg_a, tmp_path, monkeypatch):
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": PYTHON}, targets=[target(42), target(42)],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"}),
                                 mapping("T002", kind="rds_path", artifact_relpath="fake.rds", selector={"path": []})])
    monkeypatch.setattr(sandbox, "probe_sandbox", lambda: unavailable("linux", "linux_bwrap", True))
    old = pkg_a.path("outputs/results.json")
    old.parent.mkdir(exist_ok=True)
    old.write_text("prior output")
    problem(client.post(url + "/jobs", json={"type": "run"}), 409, "isolation_unavailable")
    assert old.read_text() == "prior output" and not pkg_a.path("jobs").exists()
    job = run_job(client, pkg_a, url, allow_unconfined=True)
    assert job["status"] == "succeeded", job
    result = job["result"]
    assert not result["isolation"]["confined"] and result["isolation"]["override_unconfined"]
    assert read(pkg_a, result["extraction_file"])["entries"][1]["error_code"] == "rds_requires_sandbox"


def test_windows_policy_is_visibly_inactive(client, pkg_a, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "probe_sandbox", lambda: unavailable("windows", "none", False))
    policy = client.get("/v1/run-isolation").json()
    assert policy["platform"] == "windows" and policy["enforce_sandbox"] and not policy["active_on_platform"]
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": PYTHON})
    job = run_job(client, pkg_a, url)
    assert job["status"] == "succeeded", job
    isolation = job["result"]["isolation"]
    assert not isolation["confined"] and isolation["sandbox_inactive_platform"] == "windows"


def test_global_sandbox_setting_reads_toml(tmp_path):
    config = tmp_path / "run.toml"
    assert load_settings(config).run_enforce_sandbox is True
    config.write_text("[run]\nenforce_sandbox = false\n")
    assert load_settings(config).run_enforce_sandbox is False


@pytest.mark.parametrize("custom", [False, True])
def test_finish_hook_failure_sets_failed(tmp_path, custom):
    pkg = SimpleNamespace(root=tmp_path, path=lambda rel: tmp_path / rel)

    def fail(job):
        assert job.status == "succeeded"
        raise ValueError("bookkeeping failed")

    options = dict(jid=jobs.new_id(pkg), type="run", argv=[sys.executable, "-c", "pass"], stdin="",
                   timeout_s=10, events_format="text", profile=None, request={}, finish=fail)
    job = jobs.start_custom(pkg, **options, worker=lambda _: ("succeeded", 0)) if custom else jobs.start(pkg, **options)
    done = jobs.wait(pkg, job.id)
    assert done.status == "failed" and done.exit_code == 0
    assert done.finished_at is not None and "bookkeeping failed" in done.error


def test_cancel_custom_step_records_partial_attempt_and_releases_package(portable, pkg_a, tmp_path):
    url, _ = configure(portable, pkg_a, tmp_path, {"a.py": "import time\nprint('started', flush=True)\ntime.sleep(300)\n"})
    jid = start(portable, url)
    log = pkg_a.path(f"jobs/{jid}/stdout.log")
    deadline = time.monotonic() + 15
    while "started" not in log.read_text() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert "started" in log.read_text()
    problem(portable.post(url + "/jobs", json={"type": "run"}), 409, "job_running")
    assert portable.delete(f"{url}/jobs/{jid}").status_code == 202
    job = wait(portable, pkg_a.id, jid)
    assert job["status"] == "cancelled" and job["result"]["entrypoints"][0]["status"] == "cancelled"
    verdict = portable.get(url + "/verdict").json()
    assert not verdict["run_complete"] and verdict["package_status"] == "inconclusive"
    assert not pkg_a.path("outputs/results.json").exists()
    assert portable.get("/v1/jobs").json() == []
    problem(portable.put(url + "/report", json={}), 409, "results_missing")  # a cancelled run gets no report, although it blocks every target


def test_required_step_timeout_keeps_prior_step_extraction(portable, pkg_a, tmp_path, monkeypatch):
    monkeypatch.setattr(settings(), "run_timeout_s", 3)
    url, _ = configure(portable, pkg_a, tmp_path, {"a.py": PYTHON, "b.py": "import time\ntime.sleep(300)\n"},
                       entrypoints=[entry(path="a.py", runner="python_script"),
                                    entry(id="E02", path="b.py", runner="python_script", depends_on=["E01"])])
    job = run_job(portable, pkg_a, url)
    result = job["result"]
    assert job["status"] == "failed"
    assert [r["status"] for r in result["entrypoints"]] == ["succeeded", "timeout"]
    assert read(pkg_a, result["extraction_file"])["entries"][0]["value"] == 42
    assert read(pkg_a, "outputs/results.json")["results"] == [{"id": "T001", "value": 42, "step": "E01"}]


def test_input_hash_is_checked_at_staging(portable, pkg_a, tmp_path):
    url, _ = configure(portable, pkg_a, tmp_path, {"a.py": PYTHON})
    changed = PYTHON.replace("42", "99")
    pkg_a.path("inputs/proj/a.py").write_text(changed)
    job = run_job(portable, pkg_a, url)
    assert job["status"] == "failed" and "differs from its manifest hash" in job["error"]
    assert job["result"]["entrypoints"] == [] and not pkg_a.path("outputs/results.json").exists()
    assert pkg_a.path("inputs/proj/a.py").read_text() == changed


@pytest.mark.parametrize("edited", ["original_code.json", "results_schema.json", "repairs.json", "inputs"])
def test_an_edit_between_request_and_preparation_stops_the_run(portable, pkg_a, tmp_path, monkeypatch, edited):
    """#130: preparation runs after the request released the lock; a configuration edited in between is never run."""
    from reprocrowd import jobs, original_code

    url, _ = configure(portable, pkg_a, tmp_path, {"a.py": "open('res.csv', 'w').write('n\\n42\\n')\n"})
    real = jobs.start_custom

    def edited_meanwhile(pkg, *, prepare, **kwargs):
        def late():
            if edited == "inputs":  # an input replaced: the manifest names another version
                with pkg.edit() as m:
                    next(r for r in m.resources if r.path in {u.path for u in original_code.used_inputs(m)}).hash = "sha256:" + "0" * 64
            else:
                path = pkg.path(edited)
                path.write_text((path.read_text() if path.exists() else "{}") + "\n")
            prepare()
        return real(pkg, prepare=late, **kwargs)

    monkeypatch.setattr(jobs, "start_custom", edited_meanwhile)
    job = run_job(portable, pkg_a, url)
    assert job["status"] == "failed" and "changed after the run was requested" in job["error"]
    assert not pkg_a.path("outputs/results.json").exists()


def test_a_run_cancelled_while_preparing_keeps_the_last_outputs(portable, pkg_a, tmp_path, monkeypatch):
    """#130: the previous results go only once the new run starts; cancelling during preparation leaves a valid package."""
    import threading

    from reprocrowd.package import Registry
    from reprocrowd.validation import validate_package

    url, _ = configure(portable, pkg_a, tmp_path, {"a.py": "open('res.csv', 'w').write('n\\n42\\n')\n"})
    assert run_job(portable, pkg_a, url)["status"] == "succeeded"
    before = pkg_a.path("outputs/results.json").read_bytes()
    preparing, release, real = threading.Event(), threading.Event(), jobs.start_custom

    def slow(pkg, *, prepare, **kwargs):
        def late():
            prepare()
            preparing.set()
            release.wait(10)
        return real(pkg, prepare=late, **kwargs)

    monkeypatch.setattr(jobs, "start_custom", slow)
    jid = start(portable, url)
    assert preparing.wait(30)
    try:
        assert portable.delete(f"{url}/jobs/{jid}").status_code == 202
    finally:
        release.set()
    assert wait(portable, pkg_a.id, jid)["status"] == "cancelled"
    assert pkg_a.path("outputs/results.json").read_bytes() == before and validate_package(Registry().get(pkg_a.id)).valid


def test_parallel_repeats_overlap_and_preserve_log_order(portable, pkg_a, tmp_path):
    """Repeat 1 and Repeat 2 overlap concurrently in independent scratch workspaces and write ordered, non-interleaved sections to stdout.log."""
    code = """
import time
from pathlib import Path
t0 = time.monotonic()
print('STEP_START', t0, flush=True)
time.sleep(0.5)
t1 = time.monotonic()
print('STEP_END', t1, flush=True)
Path('res.csv').write_text('n\\n42\\n')
"""
    url, _ = configure(portable, pkg_a, tmp_path, {"a.py": code})
    job = run_job(portable, pkg_a, url, runs=2)
    assert job["status"] == "succeeded", job
    attempt = read(pkg_a, job["result"]["attempt_file"])
    assert [r["run"] for r in attempt["runs"]] == [1, 2]
    assert job["result"]["claim_determinism"]["status"] == "identical"
    times = []
    for k in (1, 2):
        text = pkg_a.path(f"jobs/{job['id']}/logs/run{k}_E01.log").read_text()
        s = float(next(ln.split()[1] for ln in text.splitlines() if ln.startswith("STEP_START ")))
        e = float(next(ln.split()[1] for ln in text.splitlines() if ln.startswith("STEP_END ")))
        times.append((s, e))
    # True concurrent overlap: both repeats were running at the same instant.
    assert max(times[0][0], times[1][0]) < min(times[0][1], times[1][1]), times
    combined = pkg_a.path(job["stdout"]).read_text()
    assert combined.index("=== Run 1 E01:") < combined.index("=== Run 2 E01:")


def test_cancel_parallel_repeats_stops_both_children(portable, pkg_a, tmp_path):
    """Cancelling a 2-repeat Track A run kills both concurrent child processes cleanly."""
    url, _ = configure(portable, pkg_a, tmp_path, {"a.py": "import time\nprint('started', flush=True)\ntime.sleep(300)\n"})
    jid = start(portable, url, runs=2)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        with jobs._guard:
            active = sum(len(v) for v in jobs._active_procs.values())
        if active >= 2:
            break
        time.sleep(0.05)
    assert active >= 2
    assert portable.delete(f"{url}/jobs/{jid}").status_code == 202
    job = wait(portable, pkg_a.id, jid)
    assert job["status"] == "cancelled"
    assert portable.get("/v1/jobs").json() == []
    with jobs._guard:
        assert not jobs._active_procs


def test_collect_detects_same_size_preserved_mtime_overwrite(tmp_path):
    """P1 #6: Track A artifact collection always hashes workspace files, catching same-size preserved-mtime overwrites."""
    import os
    from reprocrowd import original_code_run
    from reprocrowd.schemas.jobs import EntrypointRunRecord

    workspace = tmp_path / "ws"
    workspace.mkdir()
    unchanged = workspace / "big.csv"
    unchanged.write_text("a,b\n1,2\n")
    modified = workspace / "out.txt"
    modified.write_text("aaaa")
    log_path = tmp_path / "step.log"
    log_path.write_text("ok\n")

    baseline = {
        "big.csv": original_code_run._digest(unchanged),
        "out.txt": original_code_run._digest(modified),
    }

    # Overwrite out.txt with the exact same byte length AND restore its original mtime_ns.
    st = modified.lstat()
    modified.write_text("bbbb")
    os.utime(modified, ns=(st.st_atime_ns, st.st_mtime_ns))

    step = EntrypointRunRecord(id="E01", path="inputs/a.py", staged_path="a.py", runner="python_script", status="succeeded")
    nxt = original_code_run._collect(workspace, baseline, set(baseline.values()), tmp_path / "art", log_path, step)
    assert "big.csv" not in step.artifacts
    assert "out.txt" in step.artifacts
    assert (tmp_path / "art/out.txt").read_text() == "bbbb"
    assert nxt["big.csv"] == baseline["big.csv"] and nxt["out.txt"] != baseline["out.txt"]


def test_parallel_track_a_repeats_propagate_contextvars(portable, pkg_a, tmp_path, monkeypatch):
    """P2 #10: Track A parallel repeat workers receive copied ContextVars (including config.using settings)."""
    import contextvars
    from reprocrowd import config, original_code_run, staging

    url, _ = configure(portable, pkg_a, tmp_path, {"a.py": "from pathlib import Path\nPath('res.csv').write_text('n\\n42\\n')\n"})
    custom_cfg = config.settings().model_copy(deep=True)
    marker: contextvars.ContextVar[str] = contextvars.ContextVar("test_track_a_marker", default="unset")
    seen: list[tuple[str, bool]] = []
    real_empty = staging.empty

    def spy_empty(pkg):
        seen.append((marker.get(), config.settings() is custom_cfg))
        return real_empty(pkg)

    monkeypatch.setattr(staging, "empty", spy_empty)
    with config.using(custom_cfg):
        token = marker.set("custom-track-a-context")
        try:
            started = original_code_run.start(pkg_a, runs=2, allow_unconfined=True)
        finally:
            marker.reset(token)
    job = jobs.wait(pkg_a, started.id, timeout=60)
    assert job.status == "succeeded", job
    assert seen == [("custom-track-a-context", True), ("custom-track-a-context", True)]
