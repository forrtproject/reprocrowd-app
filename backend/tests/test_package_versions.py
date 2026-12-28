"""The version check before validation (issue #245, point 2): a package is never rewritten to fit a newer format. An older
version opens read-only where a reader exists, else gets one clear problem; a newer version says to update ReproCrowd."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import zipfile
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator

from reprocrowd import __version__, cli, versions
from reprocrowd.errors import ApiError
from reprocrowd.package import Package, sha256_file
from reprocrowd.schemas.comparison import CURRENT_POLICY
from reprocrowd.schemas.curation import TargetsFile
from reprocrowd.schemas import SCHEMAS, json_schema_text
from reprocrowd.schemas.export import FROZEN
from reprocrowd.schemas.manifest import RelatedPackage
from reprocrowd.writer import HEADER
from fake_snakemake import snakefile
from test_jobs import wait
from test_run import SCRIPT, package_with_targets

VERSIONS = Path(__file__).parent / "fixtures" / "versions"
PRE_36 = VERSIONS / "pre-sentence-ids.targets.json"
BACKEND = Path(__file__).resolve().parents[1]
EXAMPLES = BACKEND.parent / "desktop" / "resources" / "examples"


def _root(client, pkg) -> Path:
    return Path(client.get(f"/v1/packages/{pkg}").json()["path"])


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _set(path: Path, change) -> None:
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data, indent=2) + "\n")


def _poke(client, pkg) -> list:
    """Requests that would read or change the package, as the app makes them."""
    return [client.get(f"/v1/packages/{pkg}/targets"), *_writes(client, pkg)]


def _writes(client, pkg) -> list:
    return [
        client.post(f"/v1/packages/{pkg}/targets", json={"type": "number", "description": "n", "expected": 1, "unreferenced": True}),
        client.put(f"/v1/packages/{pkg}/report", json={}),
        client.post(f"/v1/packages/{pkg}:sync"),
    ]


# ---------- the pre-#36 format: no reader ----------


def test_a_package_from_before_sentence_ids_gets_one_clear_problem_and_stays_byte_identical(client, pkg):
    root = _root(client, pkg)
    (root / "targets.json").write_bytes(PRE_36.read_bytes())
    before = _snapshot(root)

    summary = client.get(f"/v1/packages/{pkg}").json()
    assert summary["version"]["access"] == "unsupported"
    assert [(f["path"], f["state"]) for f in summary["version"]["files"]] == [("targets.json", "unsupported")]
    listed = next(p for p in client.get("/v1/packages").json() if p["id"] == pkg)
    assert listed["version"]["access"] == "unsupported"

    for r in _poke(client, pkg):
        assert r.status_code == 409, r.text
        body = r.json()
        assert body["code"] == "package_version_unsupported"
        assert "targets.json" in body["detail"] and "before sentence ids" in body["detail"]
        assert "start a new reproduction" in body["detail"]
        assert body["version"]["files"][0]["readable"] == ["1.1", "1.2", "1.3"]

    report = client.get(f"/v1/packages/{pkg}/validation").json()
    assert not report["valid"] and [e["stage"] for e in report["errors"]] == ["version"]

    assert client.get(f"/v1/packages/{pkg}/manifest").status_code == 200
    assert _snapshot(root) == before
    assert client.delete(f"/v1/packages/{pkg}").status_code == 204  # unregistering touches no file
    assert _snapshot(root) == before


def test_quotes_in_rejected_items_are_the_models_raw_output_not_the_old_format():
    data = TargetsFile().model_dump(mode="json")
    data["llm_runs"] = [{"entries": [], "rejected": [{"item": {"quote": "x"}, "errors": ["?"]}]}]
    assert not versions.pre_sentence_ids(data)
    assert versions.pre_sentence_ids(json.loads(PRE_36.read_text()))
    assert versions.pre_sentence_ids({"manual": [{"id": "T001", "quote": "x"}]})
    assert versions.pre_sentence_ids({"llm_runs": [{"entries": [{"base": {}, "edit": {"quote": "x"}}]}]})


# ---------- newer than this backend ----------


def test_a_newer_package_says_to_update_and_is_still_listed(client, pkg):
    root = _root(client, pkg)

    def newer(m):
        m["reprocrowd"]["version"] = "2.0"
        m["reprocrowd"]["written_by"] = {"name": "ReproCrowd", "version": "9.9.9"}
        m["reprocrowd"]["something_new"] = True  # a newer manifest may have fields this backend's model forbids

    _set(root / "datapackage.json", newer)
    before = _snapshot(root)

    summary = client.get(f"/v1/packages/{pkg}").json()
    assert summary["version"]["access"] == "newer" and summary["version"]["written_by"]["version"] == "9.9.9"
    assert summary["track"] == "recreation"
    assert next(p for p in client.get("/v1/packages").json() if p["id"] == pkg)["version"]["access"] == "newer"
    for r in _poke(client, pkg):
        assert r.status_code == 409 and r.json()["code"] == "package_version_newer", r.text
        assert "Update ReproCrowd" in r.json()["detail"] and "9.9.9" in r.json()["detail"]
    assert [e["stage"] for e in client.get(f"/v1/packages/{pkg}/validation").json()["errors"]] == ["version"]

    # Unregistered and adopted again: registered all the same, so the app can say to update.
    assert client.delete(f"/v1/packages/{pkg}").status_code == 204
    r = client.post("/v1/packages", json={"path": str(root), "adopt": True})
    assert r.status_code == 201, r.text
    assert r.json()["version"]["access"] == "newer"
    assert _snapshot(root) == before


def test_a_newer_job_record_is_newer_too(client, pkg):
    root = _root(client, pkg)
    (root / "jobs").mkdir(exist_ok=True)
    (root / "jobs" / "job-x.json").write_text(json.dumps({"schema_version": "1.5"}))
    (root / "jobs" / "automation.json").write_text(json.dumps({"schema_version": "13"}))  # state: replaced, never a refusal
    v = client.get(f"/v1/packages/{pkg}").json()["version"]
    assert v["access"] == "newer" and [f["path"] for f in v["files"]] == ["jobs/job-x.json"]


def test_v1_paper_keeps_both_tracks_writable(client, tmp_path):
    from reprocrowd import Workspace, papers

    root = tmp_path / "legacy"
    ws = Workspace()
    for track in papers.TRACKS:
        ws.create_package(root / track, track=track)
    raw = (VERSIONS / "paper-1.json").read_bytes()
    (root / "paper.json").write_bytes(raw)
    paper = papers.read(root)
    assert paper.schema_version == "2" and paper.extraction_folder(root) is None
    summary = papers.summary(root)
    assert summary.extraction_folder is summary.extraction is None
    assert papers.extraction_package(root) is None
    added = ws.add_paper_fulltext(root, VERSIONS.parent / "scenario.jats.xml")
    assert set(added) == set(papers.TRACKS)
    assert all(versions.check(root / t).access == "writable" for t in papers.TRACKS)
    assert (root / "paper.json").read_bytes() == raw
    assert client.get("/v1/papers/extraction", params={"path": str(root)}).status_code == 404


def test_a_newer_paper_json_says_to_update(client, tmp_path):
    assert client.post("/v1/papers", json={"path": str(tmp_path / "p")}).status_code == 201
    _set(tmp_path / "p" / "paper.json", lambda d: d.update(schema_version="3", more=1))
    r = client.get("/v1/papers", params={"path": str(tmp_path / "p")})
    assert r.status_code == 409 and r.json()["code"] == "package_version_newer", r.text


# ---------- older, with a reader: read-only ----------


@pytest.fixture
def reader_for_0_9(monkeypatch):
    """A stand-in for a reader of another file than the manifest: targets 0.9 is 1.3 under another version."""
    monkeypatch.setitem(versions.READERS, "targets", {"0.9": lambda d: TargetsFile.model_validate({**d, "schema_version": "1.3"})})


def test_an_older_version_with_a_reader_opens_read_only(client, pkg, reader_for_0_9):
    root = _root(client, pkg)
    _set(root / "targets.json", lambda d: d.update(schema_version="0.9"))
    # A package written at 0.9 has the 0.9 schema copy too (the hashes of both are now stale: validation reports that).
    _set(root / "schemas" / "targets.schema.json", lambda d: d["properties"]["schema_version"].update(const="0.9", default="0.9"))
    before = _snapshot(root)

    v = client.get(f"/v1/packages/{pkg}").json()["version"]
    assert v["access"] == "read_only" and v["files"][0]["readable"] == ["0.9", "1.3"]
    for r in _writes(client, pkg):
        assert r.status_code == 409 and r.json()["code"] == "package_read_only", r.text
    report = client.get(f"/v1/packages/{pkg}/validation").json()
    assert [w["stage"] for w in report["warnings"]] == ["version"]
    assert all(e["stage"] == "frictionless" for e in report["errors"]), report["errors"]  # the edited file's hash, nothing from the models
    assert _snapshot(root) == before


# ---------- versions ----------


def test_versions_compare_as_numbers_and_trailing_zeros_dont_count():
    assert versions._key("1") == versions._key("1.0") == (1,)
    assert versions._key("1.10") > versions._key("1.9")
    assert versions._key("x") is None and versions._key(1) is None
    f = versions.file_version("targets", "targets.json", {"schema_version": "one"})
    assert f is not None and f.state == "unsupported" and f.version == "one"


def test_a_file_without_a_version_is_at_the_first_one():
    old = versions.file_version("comparison", "comparison.json", {"rows": []})
    assert old is not None and (old.version, old.state) == ("1.0", "readable")
    old = versions.file_version("datapackage", "datapackage.json", {"reprocrowd": {}})
    assert old is not None and old.version == "1.0" and old.state == "readable"


def test_a_file_that_isnt_an_object_is_damaged_not_old():
    assert versions.file_version("results-output", "outputs/results.json", []) is None
    assert versions.file_version("datapackage", "datapackage.json", {"reprocrowd": "x"}) is None
    assert versions.file_version("datapackage", "datapackage.json", {}) is None


def test_symlinks_escaping_paths_and_fifos_are_ignored_by_version_check(client, pkg, tmp_path):
    root = _root(client, pkg)
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"schema_version": "9.9"}))
    (root / "outputs").mkdir(exist_ok=True)
    os.symlink(outside, root / "outputs" / "link.json")

    def add_resources(m):
        base = dict(next(r for r in m["resources"] if r.get("jsonSchema") == "schemas/targets.schema.json"))
        m["resources"].append({**base, "name": "link-res", "path": "outputs/link.json"})
        m["resources"].append({**base, "name": "escape-res", "path": "../outside.json"})

    _set(root / "datapackage.json", add_resources)
    assert versions.check(root).access == "writable"

    if hasattr(os, "mkfifo"):
        fifo = root / "outputs" / "pipe.json"
        os.mkfifo(fifo)
        _set(root / "datapackage.json", lambda m: m["resources"].append({
            **next(r for r in m["resources"] if r.get("jsonSchema") == "schemas/targets.schema.json"),
            "name": "fifo-res", "path": "outputs/pipe.json",
        }))
        assert versions.check(root).access == "writable"


def test_an_older_unsupported_datapackage_gives_summary_and_adopts_cleanly(client, pkg):
    root = _root(client, pkg)

    def older(m):
        m["reprocrowd"]["version"] = "0.5"
        m["reprocrowd"]["removed_old_field"] = True

    _set(root / "datapackage.json", older)
    before = _snapshot(root)

    summary = client.get(f"/v1/packages/{pkg}").json()
    assert summary["version"]["access"] == "unsupported"
    assert summary["track"] == "recreation"
    assert next(p for p in client.get("/v1/packages").json() if p["id"] == pkg)["version"]["access"] == "unsupported"
    for r in _poke(client, pkg):
        assert r.status_code == 409 and r.json()["code"] == "package_version_unsupported", r.text

    assert client.delete(f"/v1/packages/{pkg}").status_code == 204
    r = client.post("/v1/packages", json={"path": str(root), "adopt": True})
    assert r.status_code == 201, r.text
    assert r.json()["version"]["access"] == "unsupported"
    assert _snapshot(root) == before


def test_read_only_package_refuses_edit_and_skips_get_refreshes(client, pkg, reader_for_0_9):
    root = _root(client, pkg)
    pilot = {
        "id": "pil-0001", "repo": "org/pilots", "reproduction_id": "repro-0123456789",
        "run_key": "0123456789ab", "status": "submitted", "tag": "repro-0123456789-0123456789ab",
        "archive_sha256": "0" * 64, "created_at": "2026-01-01T00:00:00Z",
    }
    submission = {
        "id": "sub-0001", "database": "http://db.test", "upload_id": "u1",
        "finish_url": "http://db.test/finish/u1", "status_url": "http://db.test/api/uploads/u1",
        "expires": "2026-02-01T00:00:00Z", "status": "pending",
        "submitted_at": "2026-01-01T00:00:00Z", "archive_sha256": "0" * 64,
    }
    _set(root / "datapackage.json", lambda m: m["reprocrowd"].update(pilots=[pilot], submissions=[submission]))
    _set(root / "targets.json", lambda d: d.update(schema_version="0.9"))
    _set(root / "schemas" / "targets.schema.json", lambda d: d["properties"]["schema_version"].update(const="0.9", default="0.9"))
    before = _snapshot(root)

    with pytest.raises(ApiError) as exc:
        with Package(pkg, root).edit():
            pytest.fail("edit() must refuse a read-only package")
    assert exc.value.code == "package_read_only"

    r_pilots = client.get(f"/v1/packages/{pkg}/pilots")
    assert r_pilots.status_code == 200 and r_pilots.json()[0]["status"] == "submitted"
    r_sub = client.get(f"/v1/packages/{pkg}/submissions/sub-0001")
    assert r_sub.status_code == 200 and r_sub.json()["status"] == "pending"
    assert _snapshot(root) == before


def test_legacy_metareader_manifest_alias_is_version_checked(client, pkg):
    assert versions.file_version("datapackage", "datapackage.json", {"metareader": {"version": "0.5"}}).state == "unsupported"
    assert versions.file_version("datapackage", "datapackage.json", {"metareader": {"version": "2.0"}}).state == "newer"

    root = _root(client, pkg)

    def to_legacy(m):
        meta = m.pop("reprocrowd")
        meta["version"] = "2.0"
        m["metareader"] = meta

    _set(root / "datapackage.json", to_legacy)
    summary = client.get(f"/v1/packages/{pkg}").json()
    assert summary["version"]["access"] == "newer" and summary["track"] == "recreation"
    for r in _poke(client, pkg):
        assert r.status_code == 409 and r.json()["code"] == "package_version_newer", r.text


def test_malformed_targets_does_not_crash_version_check(client, pkg):
    root = _root(client, pkg)
    (root / "targets.json").write_text(json.dumps({"schema_version": "1.3", "manual": 5, "llm_runs": "bad"}))
    assert versions.check(root).access == "writable"
    assert client.get("/v1/packages").status_code == 200
    r = client.get(f"/v1/packages/{pkg}/validation")
    assert r.status_code == 200 and not r.json()["valid"]


def test_adopting_symlink_or_fifo_manifest_is_refused(client, tmp_path):
    target = tmp_path / "real.json"
    target.write_text(json.dumps({"name": "x", "reprocrowd": {"version": "1.0", "created_at": "2026-01-01T00:00:00Z"}}))

    sym_dir = tmp_path / "sym"
    sym_dir.mkdir()
    os.symlink(target, sym_dir / "datapackage.json")
    r = client.post("/v1/packages", json={"path": str(sym_dir), "adopt": True})
    assert r.status_code == 400 and r.json()["code"] == "not_a_file", r.text

    if hasattr(os, "mkfifo"):
        fifo_dir = tmp_path / "fifo"
        fifo_dir.mkdir()
        os.mkfifo(fifo_dir / "datapackage.json")
        r = client.post("/v1/packages", json={"path": str(fifo_dir), "adopt": True})
        assert r.status_code == 400 and r.json()["code"] == "not_a_file", r.text


def test_registered_non_regular_manifest_is_refused_without_hanging(client, pkg, tmp_path):
    root = _root(client, pkg)
    manifest = root / "datapackage.json"
    real = tmp_path / "real.json"
    real.write_bytes(manifest.read_bytes())

    manifest.unlink()
    os.symlink(real, manifest)
    with pytest.raises(ApiError) as exc:
        Package(pkg, root).load()
    assert exc.value.code == "not_a_file"
    report = client.get(f"/v1/packages/{pkg}/validation").json()
    assert not report["valid"] and [e["stage"] for e in report["errors"]] == ["manifest"]

    if hasattr(os, "mkfifo"):
        manifest.unlink()
        os.mkfifo(manifest)
        with pytest.raises(ApiError) as exc:
            Package(pkg, root).load()
        assert exc.value.code == "not_a_file"
        report = client.get(f"/v1/packages/{pkg}/validation").json()
        assert not report["valid"] and [e["stage"] for e in report["errors"]] == ["manifest"]


# ---------- a read-only package is shown, never written ----------


def _finished(client, pkg) -> None:
    """A run that succeeded, ready for its report and ZIP."""
    root = package_with_targets(client, pkg)
    (root / "Snakefile").write_text(snakefile(SCRIPT))
    job = client.post(f"/v1/packages/{pkg}/jobs", json={"type": "run"}).json()["id"]
    assert wait(client, pkg, job)["status"] == "succeeded"


def _older_manifest(root: Path) -> None:
    _set(root / "datapackage.json", lambda m: m["reprocrowd"].update(version="1.0"))


def test_a_read_only_package_shows_its_report_and_hands_out_its_zip(client, pkg, tmp_path):
    _finished(client, pkg)
    root = _root(client, pkg)
    assert client.put(f"/v1/packages/{pkg}/report", json={}).status_code == 201
    assert client.put(f"/v1/packages/{pkg}/archive").status_code == 201
    report = client.get(f"/v1/packages/{pkg}/report").text
    archive = client.get(f"/v1/packages/{pkg}/archive").content
    _older_manifest(root)
    before = _snapshot(root)

    assert client.get(f"/v1/packages/{pkg}").json()["version"]["access"] == "read_only"
    assert client.get(f"/v1/packages/{pkg}/report").text == report
    assert client.get(f"/v1/packages/{pkg}/archive/status").status_code == 200
    assert client.get(f"/v1/packages/{pkg}/archive").content == archive
    listed = next(p for p in client.get("/v1/packages").json() if p["id"] == pkg)
    assert listed["activity"]["report_at"]
    for method, path in (("PUT", "report"), ("PUT", "archive"), ("POST", "deposits:preview"), ("POST", "deposits"), ("POST", "pilots")):
        r = client.request(method, f"/v1/packages/{pkg}/{path}", json={})
        assert r.status_code == 409 and r.json()["code"] == "package_read_only", r.text
    assert _snapshot(root) == before


def test_a_zip_whose_manifest_is_at_an_older_version_is_read_through_the_reader(client, pkg, tmp_path):
    """The ZIP was made together with the package, so its datapackage.json is at the older version too."""
    _finished(client, pkg)
    root = _root(client, pkg)
    assert client.put(f"/v1/packages/{pkg}/report", json={}).status_code == 201
    info = client.put(f"/v1/packages/{pkg}/archive").json()
    path = root / info["path"]
    with zipfile.ZipFile(path) as z:
        members = {n: z.read(n) for n in z.namelist()}
    inner = json.loads(members["datapackage.json"])
    inner["reprocrowd"]["version"] = "1.0"
    members["datapackage.json"] = json.dumps(inner).encode()
    with zipfile.ZipFile(path, "w") as z:
        for n, data in members.items():
            z.writestr(n, data)

    def older(m):
        m["reprocrowd"]["version"] = "1.0"
        m["reprocrowd"]["archive"].update(bytes=path.stat().st_size, sha256=sha256_file(path),
                                          manifest_sha256=hashlib.sha256(members["datapackage.json"]).hexdigest())

    _set(root / "datapackage.json", older)
    r = client.get(f"/v1/packages/{pkg}/archive")
    assert r.status_code == 200 and r.content == path.read_bytes(), r.text


@pytest.mark.parametrize("log", ["jobs/job-0001/stdout.log", "../outside.log"])
def test_listing_a_read_only_package_leaves_the_record_of_an_interrupted_job_alone(client, pkg, log):
    root = _root(client, pkg)
    jobs_dir = root / "jobs"
    jobs_dir.mkdir(exist_ok=True)
    (jobs_dir / "job-0001.json").write_text(json.dumps({
        "id": "job-0001", "type": "run", "status": "running", "argv": ["x"], "request": {}, "created_at": "2026-01-01T00:00:00Z",
        "stdout": log, "stderr": "jobs/job-0001/stderr.log", "events_format": "text"}))
    _older_manifest(root)
    before = _snapshot(root)
    listed = next(p for p in client.get("/v1/packages").json() if p["id"] == pkg)
    assert listed["activity"]["last_run"]["status"] == "interrupted"
    job = client.get(f"/v1/packages/{pkg}/jobs").json()[0]
    assert job["status"] == "interrupted" and job["finished_at"] == job["created_at"]  # it left no log to date its end by
    events = client.get(f"/v1/packages/{pkg}/jobs/job-0001/events", headers={"Accept": "text/event-stream"}).text
    assert ("event: end" if log.startswith("jobs/") else "invalid_path") in events  # following it ends; a log outside isn't read
    assert _snapshot(root) == before


# ---------- every version bump ships its reader and a sample (point 5) ----------


def _older_versions() -> list[tuple[str, str]]:
    out = []
    for name, entry in SCHEMAS.items():
        if entry.kind in ("package", "paper"):
            found = [f.name.removesuffix(".schema.json") for f in (BACKEND / FROZEN / name).glob("*.schema.json")]
            out += [(name, v) for v in sorted(found) if v != entry.version]
    return out


#: The bump of these from 1.0 to 1.1 has no readers (#269, #288): only development builds had written their last 1.0 shape.
NO_READER = {("targets", "1.0"), ("actions", "1.0"), ("llm-call", "1.0"), ("results-schema", "1.0"), ("analysis-plan", "1.0")}


def _lost(stored, shown, at="") -> list[str]:
    """Where a value of a stored file is missing or different in what its reader shows."""
    if isinstance(stored, dict) and isinstance(shown, dict):
        return [x for k, v in stored.items() if v is not None for x in (_lost(v, shown[k], f"{at}.{k}") if k in shown else [f"{at}.{k}"])]
    if isinstance(stored, list) and isinstance(shown, list) and len(stored) == len(shown):
        return [x for i, pair in enumerate(zip(stored, shown)) for x in _lost(*pair, f"{at}[{i}]")]
    return [] if stored == shown else [at]


@pytest.mark.parametrize("name,version", [x for x in _older_versions() if x not in NO_READER])
def test_every_older_version_has_a_reader_that_shows_its_sample_without_loss(name, version):
    assert version in versions.READERS.get(name, {}), f"no reader for {name} {version} (versions.READERS)"
    path = VERSIONS / f"{name}-{version}"
    if not path.is_dir():
        path = VERSIONS / f"{name}-{version}.json"
    assert path.exists(), f"no sample of {name} {version} in {VERSIONS}"
    if path.is_dir():
        path = path / "datapackage.json" if name == "datapackage" else next(path.glob("*.json"))
    stored = json.loads(path.read_bytes())
    Draft202012Validator(json.loads((BACKEND / FROZEN / name / f"{version}.schema.json").read_bytes())).validate(stored)
    shown = versions.read(name, stored).model_dump(mode="json", exclude_none=True)
    # The losses: a job's result named the package's git commits up to 1.3, and ReproCrowd no longer keeps a git history; actions
    # up to 1.3 and plan steps in 1.1 named the steps they ran after, and which step uses which is now the workflow code's.
    dropped = {".result.commit_before", ".result.commit_after", ".result.git_note"} if name == "job" else set()
    lost = set(_lost(stored, shown))
    if name in ("actions", "analysis-plan"):
        wiring = {x for x in lost if x.endswith(".depends_on") and ".rejected" not in x}
        assert wiring, f"the sample of {name} {version} names no step another one ran after"
        lost -= wiring
    assert lost <= {".schema_version", ".reprocrowd.version", *dropped}


def test_a_recreation_from_before_the_flat_plan_opens_read_only_naming_each_files_version(client, pkg):
    """actions.json up to 1.3 and analysis_plan.json 1.1 named the steps each one ran after; such a package opens read-only, shown
    without that wiring, and the message gives each file its own version."""
    root = package_with_targets(client, pkg)
    assert (root / "analysis_plan.json").is_file()  # the package's plan, from its script
    shutil.copyfile(VERSIONS / "actions-1.3" / "actions.json", root / "actions.json")
    shutil.copyfile(VERSIONS / "analysis-plan-1.1" / "analysis_plan.json", root / "analysis_plan.json")
    v = versions.check(root)
    assert v.access == "read_only" and {(f.path, f.version) for f in v.files} == {("actions.json", "1.3"), ("analysis_plan.json", "1.1")}
    assert v.message.startswith("actions.json (version 1.3) and analysis_plan.json (version 1.1) are at older versions "
                                "(this backend writes 1.4 and 1.2).")
    actions = client.get(f"/v1/packages/{pkg}/actions").json()
    assert actions and not any("depends_on" in a["item"] for a in actions)


def test_a_codegen_job_that_ran_without_git_shows_its_changed_files_as_unknown(client, pkg):
    """Up to job 1.3, a code-generation job that found no git compared nothing: it stored an empty changed_files with its
    git_note. Shown without the note, that list would read as "nothing changed", in the job and in the execution evidence."""
    from reprocrowd import evidence
    from reprocrowd.package import Registry

    stored = json.loads((VERSIONS / "job-1.3" / "job-old-3.json").read_bytes())
    stored["result"] |= {"commit_before": None, "commit_after": None, "changed_files": [], "git_note": "git not found: changes are not committed"}
    assert versions.read("job", stored).result.changed_files is None
    assert versions.read("job", json.loads((VERSIONS / "job-1.3" / "job-old-3.json").read_bytes())).result.changed_files == ["analysis.R"]
    root = _root(client, pkg)
    (root / "jobs").mkdir(exist_ok=True)
    (root / "jobs" / "job-old-3.json").write_text(json.dumps(stored))
    run = {**stored, "id": "job-run", "type": "run", "created_at": "2026-12-21T00:00:00Z", "finished_at": "2026-12-21T00:01:00Z",
           "stdout": "jobs/job-run/stdout.log", "stderr": "jobs/job-run/stderr.log", "result": None}
    (root / "jobs" / "job-run.json").write_text(json.dumps(run))  # the run the code-generation job came before
    codegen = evidence.collect(Registry().get(pkg)).codegen
    assert codegen["id"] == "job-old-3" and codegen["changed_files"] is None


def test_an_original_code_assistant_job_keeps_its_changed_files_whatever_its_git_note():
    """Only a code-generation job left changed_files empty when git was missing: an original-code assistant's came from
    snapshots, so its list is shown as stored even beside a git_note."""
    stored = json.loads((VERSIONS / "job-1.3" / "job-old-3.json").read_bytes())
    stored |= {"type": "original_code_assist", "result": {"type": "original_code_assist", "allow_install": False, "commit_before": "dbd089b",
                                                          "commit_after": None, "changed_files": ["ports/a.R"],
                                                          "git_note": "git not found: changes are not committed"}}
    result = versions.read("job", stored).result
    assert result.type == "original_code_assist" and result.changed_files == ["ports/a.R"]


def test_the_1_0_manifest_reader_adds_nothing():
    stored = json.loads((VERSIONS / "datapackage-1.0" / "datapackage.json").read_text())
    shown = versions.read("datapackage", stored).model_dump(mode="json", exclude_none=True)
    assert shown["reprocrowd"].pop("version") == "1.1" and stored["reprocrowd"].pop("version") == "1.0"
    assert shown["reprocrowd"].pop("related") == []
    assert shown == stored


def test_the_bump_without_readers_leaves_its_old_files_unsupported(client, tmp_path):
    assert NO_READER <= set(_older_versions()) and not any(v in versions.READERS.get(n, {}) for n, v in NO_READER)
    root = shutil.copytree(VERSIONS / "datapackage-1.0", tmp_path / "old")  # its targets.json and actions.json are at 1.0
    before = _snapshot(root)
    v = client.post("/v1/packages", json={"path": str(root), "adopt": True}).json()["version"]
    assert v["access"] == "unsupported"
    assert {(f["path"], f["version"], f["state"]) for f in v["files"]} == {
        ("datapackage.json", "1.0", "readable"), ("targets.json", "1.0", "unsupported"), ("actions.json", "1.0", "unsupported")}
    assert "at version 1.0, an older version this backend can't read (it reads 1.1, 1.2, 1.3, 1.4)" in v["message"] and "start a new reproduction" in v["message"]
    assert _snapshot(root) == before


@pytest.mark.parametrize("name", sorted({n for n, _ in NO_READER}))
def test_a_file_without_a_version_is_not_taken_for_the_current_one(name):
    """No version means the first one, also where that one has no reader."""
    old = versions.file_version(name, "x.json", {})
    assert old is not None and (old.version, old.state) == ("1.0", "unsupported")


def _with_current_curation(root: Path) -> Path:
    """The 1.0 sample with its targets.json and actions.json at the current version, which have no reader: what is left for the
    manifest's own reader to open."""
    for name in ("targets", "actions"):
        _set(root / f"{name}.json", lambda d: d.update(schema_version=SCHEMAS[name].version))
        copy = root / "schemas" / f"{name}.schema.json"
        if copy.exists():
            copy.write_text(json_schema_text(name), encoding="utf-8")

    def rehash(m):
        for r in m["resources"]:
            r.update(bytes=(root / r["path"]).stat().st_size, hash="sha256:" + sha256_file(root / r["path"]))

    _set(root / "datapackage.json", rehash)
    return root


def test_a_1_0_package_opens_read_only_and_stays_byte_identical(client, tmp_path):
    root = _with_current_curation(shutil.copytree(VERSIONS / "datapackage-1.0", tmp_path / "old"))
    before = _snapshot(root)
    r = client.post("/v1/packages", json={"path": str(root), "adopt": True})
    assert r.status_code == 201, r.text
    pid, v = r.json()["id"], r.json()["version"]
    assert v["access"] == "read_only" and [(f["path"], f["version"], f["readable"]) for f in v["files"]] == [("datapackage.json", "1.0", ["1.0", "1.1"])]
    assert "opens read-only" in v["message"] and v["written_by"] is None
    P = f"/v1/packages/{pid}"
    assert [t["item"]["description"] for t in client.get(P + "/targets").json()] == ["Mean improvement"]
    assert [x["name"] for x in client.get(P + "/inputs").json()] == ["in-scores.csv"]
    assert client.get(P + "/deposits").json()[0]["doi"] == "10.5281/zenodo.1"
    assert client.get(P + "/extractions").status_code == client.get(P + "/pilots").status_code == 200
    report = client.get(P + "/validation").json()
    assert report["valid"] and [w["stage"] for w in report["warnings"]] == ["version"]
    for r in _writes(client, pid):
        assert r.status_code == 409 and r.json()["code"] == "package_read_only", r.text
    assert _snapshot(root) == before


@pytest.mark.parametrize("example", sorted(d.name for d in EXAMPLES.iterdir() if d.is_dir()))
def test_the_bundled_examples_are_at_the_current_versions(example):
    """An example at an older version would open read-only. A bump updates it, with a new revision in example.json, so that
    someone who opened the old one gets the new one next to it."""
    v = versions.check(EXAMPLES / example)
    assert v.access == "writable", v.message
    assert json.loads((EXAMPLES / example / "example.json").read_text())["revision"] >= 2


# ---------- who wrote the package (point 4) ----------


def test_every_write_records_the_backend_and_the_front_end_that_asked(client, pkg):
    P, stamp = f"/v1/packages/{pkg}", lambda: {k: client.get(P + "/manifest").json()["reprocrowd"].get(k) for k in ("written_by", "front_end")}
    ours = {"name": "ReproCrowd", "version": __version__}
    assert stamp() == {"written_by": ours, "front_end": None}
    target = {"type": "number", "description": "n", "expected": "1", "unreferenced": True, "note": "n"}
    assert client.post(P + "/targets", json=target, headers={HEADER: "my-script/2.1"}).status_code == 201
    assert stamp() == {"written_by": ours, "front_end": {"name": "my-script", "version": "2.1"}}
    assert client.get(P).json()["version"]["written_by"] == ours
    assert client.post(P + "/targets", json=target, headers={HEADER: "notebook"}).status_code == 201
    assert stamp()["front_end"] == {"name": "notebook"}
    assert client.post(P + "/targets", json=target).status_code == 201  # only the last writer is kept
    assert stamp()["front_end"] is None
    before = _snapshot(_root(client, pkg))
    r = client.post(P + "/targets", json=target, headers={HEADER: "not a name/1/2"})
    assert r.status_code == 422 and HEADER in r.json()["detail"], r.text
    assert _snapshot(_root(client, pkg)) == before


def test_a_job_and_the_zip_name_who_made_them(client, pkg):
    root = package_with_targets(client, pkg)
    (root / "Snakefile").write_text(snakefile(SCRIPT))
    P = f"/v1/packages/{pkg}"
    job = client.post(P + "/jobs", json={"type": "run"}, headers={HEADER: "desktop/9.9.9"}).json()["id"]
    assert wait(client, pkg, job)["status"] == "succeeded"
    assert client.get(P + "/manifest").json()["reprocrowd"]["front_end"] == {"name": "desktop", "version": "9.9.9"}
    assert client.put(P + "/report", json={}).status_code == 201
    info = client.put(P + "/archive", headers={HEADER: "rc/0.1.0"}).json()
    with zipfile.ZipFile(_root(client, pkg) / info["path"]) as z:
        meta = json.loads(z.read("datapackage.json"))["reprocrowd"]
    assert meta["written_by"]["version"] == __version__ and meta["front_end"] == {"name": "rc", "version": "0.1.0"}


def test_rc_names_itself(monkeypatch):
    sent = {}
    monkeypatch.setitem(cli._state, "url", "http://backend.test/v1")

    def request(method, url, **kw):
        sent.update(kw["headers"])
        return httpx.Response(200, json=[], request=httpx.Request(method, url))

    monkeypatch.setattr(cli.httpx, "request", request)
    cli.call("GET", "/packages")
    assert sent[HEADER] == f"rc/{__version__}"


def test_a_related_package_is_named_by_its_doi_or_its_folder_and_content():
    """The published schema says the same as the model, and neither takes more of a path than the folder's name."""
    meta = json.loads(json_schema_text("datapackage"))
    schema = Draft202012Validator({**meta["$defs"]["RelatedPackage"], "$defs": meta["$defs"]})
    doi, digest = {"doi": "10.5281/zenodo.1"}, {"manifest_sha256": "0" * 64}
    for right in (doi, {"path": "old", **digest}, {"path": "..old", **digest}):
        stored = RelatedPackage(**right).model_dump(mode="json")
        assert schema.is_valid(right) and schema.is_valid(stored) and stored["relation"] == "earlier_reproduction"
    paths = ("/home/jo/old", "C:\\Users\\jo\\old", "a/b", "/", "", ".", "..")
    for wrong in ({}, {"path": "old"}, digest, {**doi, "path": "old"}, {**doi, **digest}, {**doi, "path": "old", **digest},
                  *({"path": p, **digest} for p in paths)):
        assert not schema.is_valid(wrong), wrong
        with pytest.raises(ValueError):
            RelatedPackage(**wrong)


# ---------- starting over (point 3) ----------


def _start_over(client, tmp_path, earlier: str, name="new", **more):
    return client.post("/v1/packages", json={"path": str(tmp_path / name), "starts_over": earlier, **more})


def test_a_new_reproduction_names_the_earlier_one_and_carries_nothing_over(client, tmp_path):
    root = shutil.copytree(VERSIONS / "datapackage-1.0", tmp_path / "old")
    _set(root / "datapackage.json", lambda m: m["reprocrowd"].update(deposits=[]))
    before = _snapshot(root)
    old = client.post("/v1/packages", json={"path": str(root), "adopt": True}).json()["id"]
    r = _start_over(client, tmp_path, old, identifier="10.1234/example", track="original_code")
    assert r.status_code == 201 and r.json()["version"]["access"] == "writable" and r.json()["track"] == "original_code", r.text
    P = f"/v1/packages/{r.json()['id']}"
    digest = hashlib.sha256(before["datapackage.json"]).hexdigest()
    assert client.get(P + "/manifest").json()["reprocrowd"]["related"] == [
        {"relation": "earlier_reproduction", "path": "old", "manifest_sha256": digest}]
    assert all(client.get(P + sub).json() == [] for sub in ("/targets", "/actions", "/inputs", "/fulltexts", "/extractions"))
    assert _snapshot(root) == before


def test_a_published_original_is_named_by_its_doi(client, tmp_path):
    """The latest published record on zenodo.org; never a draft's reserved DOI nor one from the sandbox."""
    root = shutil.copytree(VERSIONS / "datapackage-1.0", tmp_path / "old")
    old = client.post("/v1/packages", json={"path": str(root), "adopt": True}).json()["id"]
    related = lambda pid: client.get(f"/v1/packages/{pid}/manifest").json()["reprocrowd"]["related"]  # noqa: E731
    assert related(_start_over(client, tmp_path, old).json()["id"]) == [{"relation": "earlier_reproduction", "doi": "10.5281/zenodo.1"}]
    published = json.loads((root / "datapackage.json").read_text())["reprocrowd"]["deposits"][0]
    _set(root / "datapackage.json", lambda m: m["reprocrowd"].update(deposits=[  # the first draft was published last
        {**published, "id": "zen-0004", "doi": "10.5281/zenodo.4", "published_at": "2026-03-01T00:00:00Z"},
        {**published, "id": "zen-0005", "doi": "10.5281/zenodo.5", "published_at": "2026-02-01T00:00:00Z"}]))
    assert related(_start_over(client, tmp_path, old, "new3").json()["id"])[0]["doi"] == "10.5281/zenodo.4"
    _set(root / "datapackage.json", lambda m: m["reprocrowd"].update(deposits=[
        {**published, "id": "zen-0002", "status": "draft"}, {**published, "id": "zen-0003", "sandbox": True}]))
    assert "doi" not in related(_start_over(client, tmp_path, old, "new2").json()["id"])[0]


def test_starting_over_from_a_package_this_backend_cannot_read(client, pkg, tmp_path):
    root = _root(client, pkg)
    (root / "targets.json").write_bytes(PRE_36.read_bytes())
    assert client.get(f"/v1/packages/{pkg}").json()["version"]["access"] == "unsupported"
    r = _start_over(client, tmp_path, pkg)
    assert r.status_code == 201, r.text
    _set(root / "datapackage.json", lambda m: m["reprocrowd"].update(version="0.5", deposits="another shape",
                                                                     identifier={"scheme": "doi", "value": "10.1234/example"}, identifiers=["another shape"]))
    shown = client.get(f"/v1/packages/{pkg}").json()  # the app starts over from its DOI
    assert shown["identifier"]["value"] == "10.1234/example" and shown["identifiers"] == {}
    assert _start_over(client, tmp_path, pkg, "new2").status_code == 201


def test_starting_over_is_refused_inside_the_earlier_package_or_without_one(client, pkg, tmp_path):
    before = _snapshot(_root(client, pkg))
    r = _start_over(client, tmp_path, pkg, "pkg/new")
    assert r.status_code == 403 and r.json()["code"] == "path_not_allowed", r.text
    assert _start_over(client, tmp_path, "nope").status_code == 404 and not (tmp_path / "new").exists()
    assert _start_over(client, tmp_path, pkg, adopt=True).status_code == 422
    assert _snapshot(_root(client, pkg)) == before


@pytest.mark.parametrize("descriptive_version", ["1.0", "1.1", "1.2", "1.3", "1.4", "1.5", "1.6"])
def test_historical_snapshots_open_read_only(client, tmp_path, descriptive_version):
    legacy = descriptive_version == "1.0"
    root = tmp_path / "historical"
    pkg = client.post("/v1/packages", json={"path": str(root), "track": "original_code"}).json()["id"]
    for name in ("job", "llm-call", "actions", "targets", "interpretation", "descriptive"):
        if name == "descriptive":
            version = descriptive_version
        elif name == "interpretation" and descriptive_version == "1.6":
            version = "1.2"
        elif name in ("job", "interpretation"):
            version = "1.0" if legacy else "1.1"
        else:
            version = "1.1" if legacy else "1.2"
        sample, = (VERSIONS / f"{name}-{version}").glob("*.json")
        data = json.loads(sample.read_bytes())
        frozen = json.loads((BACKEND / FROZEN / name / f"{version}.schema.json").read_bytes())
        Draft202012Validator(frozen).validate(data)
        shown = versions.read(name, data).model_dump(mode="json", exclude_none=True)
        assert shown.pop("schema_version") == SCHEMAS[name].version
        assert data["schema_version"] == version
        if name == "descriptive":
            assert shown["provenance"].pop("sub_call_ids") == data["provenance"].pop("sub_call_ids", [])
            assert shown.pop("shared_differences") == data.pop("shared_differences", [])
            assert shown.pop("data_corrections") == []
            given = {row["id"]: row for row in data["reported_analyses"]}
            for row in shown["reported_analyses"]:
                assert row.pop("shared_dimensions") == []
                assert row.pop("shared_difference_ids") == given[row["id"]].pop("shared_difference_ids", [])
                assert row.pop("evidence_unverified") is False
            assert shown["coverage"].pop("omitted_citations") == 0
            assert shown["coverage"].pop("dropped") == []
            assert shown["coverage"].pop("dropped_questions") == shown["coverage"].pop("repaired_citations") == 0
        expected = {k: v for k, v in data.items() if k != "schema_version"}
        if name == "actions":  # which step uses which is now the workflow code's: shown without depends_on
            expected = json.loads(json.dumps(expected))
            for item in [*expected["manual"], *(e[k] for r in expected["llm_runs"] for e in r["entries"] for k in ("base", "edit") if e.get(k))]:
                item.pop("depends_on", None)
            assert expected != {k: v for k, v in data.items() if k != "schema_version"}, "the sample names no step another one ran after"
        assert shown == expected
        if legacy:
            # A newer snapshot in an old file must fail even for local-only jobs
            # and call logs that have no manifest resource to validate separately.
            holder = data.get("provenance", data)
            if "llm_runs" in data:
                holder = data["llm_runs"][0]["call"]
            holder["vetting"] = {"requested": "fixture-1", "status": "unknown"}
            with pytest.raises(ValueError, match="predates benchmark decisions"):
                versions.read(name, data)
        folder = {"job": "jobs", "llm-call": "llm-calls/sample"}.get(name, "")
        (root / folder).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(sample, root / folder / sample.name)
    before = _snapshot(root)
    url = f"/v1/packages/{pkg}"
    assert client.get(url).json()["version"]["access"] == "read_only"
    job = client.get(url + "/jobs/job-old-3").json()["vetting"]
    assert job["entry"] == "opus" if legacy else job["status"] == "unknown"
    key, expected = ("list_version", "2026-12-19") if legacy else ("status", "unknown")
    assert client.get(url + "/targets").status_code == 200
    assert client.get(url + "/actions").status_code == 200
    for name in ("interpretation", "descriptive"):
        view = client.get(f"{url}/{name}")
        assert view.status_code == 200, view.text
        assert view.json()[name]["provenance"]["vetting"][key] == expected
    assert client.get(url + "/interpretation/prompt").json()["code"] == "interpretation_prompt_unavailable"
    calls = client.get(url + "/usage").json()["calls"]
    assert len(calls) == 2 and all(c["vetting"][key] == expected for c in calls)
    assert _snapshot(root) == before


@pytest.mark.parametrize("name,version", [("attestations", "1.0"), ("verdict", "2.1")])
def test_historical_report_artifacts_open_unchanged(client, tmp_path, name, version):
    root = tmp_path / "historical"
    pkg = client.post("/v1/packages", json={"path": str(root), "track": "original_code"}).json()["id"]
    sample, = (VERSIONS / f"{name}-{version}").glob("*.json")
    data = json.loads(sample.read_bytes())
    frozen = BACKEND / FROZEN / name / f"{version}.schema.json"
    Draft202012Validator(json.loads(frozen.read_bytes())).validate(data)
    shown = versions.read(name, data)
    if name == "attestations":
        assert shown.review is None and shown.model_dump(mode="json", exclude_none=True)["figures"] == data["figures"]
    else:
        assert shown.model_dump(mode="json") == data
    (root / sample.name).write_bytes(sample.read_bytes())
    schema = root / "schemas" / f"{name}.schema.json"
    shutil.copyfile(frozen, schema)
    manifest = root / "datapackage.json"

    def register(m):
        stored = next(r for r in m["resources"] if r["path"] == f"schemas/{name}.schema.json")
        stored.update(bytes=schema.stat().st_size, hash=f"sha256:{sha256_file(schema)}")
        m["resources"].append({"name": name, "path": sample.name, "jsonSchema": f"schemas/{name}.schema.json",
                               "type": "json", "format": "json", "mediatype": "application/json",
                               "bytes": sample.stat().st_size, "hash": f"sha256:{sha256_file(sample)}",
                               "reprocrowd": {"kind": "curation" if name == "attestations" else "report", "added_at": "2026-01-01T00:00:00Z"}})

    _set(manifest, register)
    before = _snapshot(root)
    assert client.get(f"/v1/packages/{pkg}").json()["version"]["access"] == "read_only"
    validation = client.get(f"/v1/packages/{pkg}/validation").json()
    assert validation["valid"], validation
    if name == "verdict":
        live = client.get(f"/v1/packages/{pkg}/verdict")
        assert live.status_code == 409 and live.json()["code"] == "package_read_only"
    assert before == _snapshot(root)


@pytest.mark.parametrize("version", ["1.0", "1.3"])
def test_old_comparisons_open_read_only_and_keep_the_recorded_result(tmp_path, version):
    root = _with_current_curation(shutil.copytree(VERSIONS / "datapackage-1.0", tmp_path / "old"))
    _set(root / "datapackage.json", lambda d: d["reprocrowd"].update(version="1.1"))
    sample = VERSIONS / f"comparison-{version}" / "comparison.json"
    frozen = BACKEND / FROZEN / "comparison" / f"{version}.schema.json"
    Draft202012Validator(json.loads(frozen.read_bytes())).validate(json.loads(sample.read_bytes()))
    shutil.copyfile(sample, root / sample.name)
    _set(root / "datapackage.json", lambda m: m["resources"].append({
        "name": "comparison", "path": sample.name, "jsonSchema": "schemas/comparison.schema.json",
        "type": "json", "format": "json", "mediatype": "application/json",
        "bytes": sample.stat().st_size, "hash": f"sha256:{sha256_file(sample)}",
        "reprocrowd": {"kind": "report", "added_at": "2026-01-01T00:00:00Z"}}))
    before = _snapshot(root)
    assert versions.check(root).access == "read_only"
    shown = versions.read("comparison", json.loads((root / sample.name).read_bytes()))
    assert shown.schema_version == version and shown.policy == json.loads(sample.read_bytes()).get("policy") != CURRENT_POLICY
    recorded, = json.loads(sample.read_bytes())["rows"]
    row, = shown.rows
    assert row.model_dump(mode="json", include=set(recorded)) == recorded
    assert _snapshot(root) == before


@pytest.mark.parametrize("version", ["1.0", "1.6"])
def test_historical_mappings_open_without_a_direction_change(client, tmp_path, version):
    root = tmp_path / "historical"
    pid = client.post("/v1/packages", json={"path": str(root), "track": "original_code"}).json()["id"]
    sample = VERSIONS / f"original-code-{version}" / "original_code.json"
    frozen = BACKEND / FROZEN / "original-code" / f"{version}.schema.json"
    Draft202012Validator(json.loads(frozen.read_bytes())).validate(json.loads(sample.read_bytes()))
    shutil.copyfile(sample, root / sample.name)
    _set(root / "datapackage.json", lambda m: m["resources"].append({
        "name": "original-code", "path": sample.name, "jsonSchema": "schemas/original-code.schema.json",
        "type": "json", "format": "json", "mediatype": "application/json",
        "bytes": sample.stat().st_size, "hash": f"sha256:{sha256_file(sample)}",
        "reprocrowd": {"kind": "curation", "added_at": "2026-01-01T00:00:00Z"}}))
    before = _snapshot(root)
    assert client.get(f"/v1/packages/{pid}").json()["version"]["access"] == "read_only"
    spec = client.get(f"/v1/packages/{pid}/original-code").json()
    stored = json.loads(sample.read_bytes())["mappings"][0]
    assert spec["mappings"][0].get("reversed_contrast") == stored.get("reversed_contrast")
    assert spec["mappings"][0]["selector"] == stored["selector"]
    live = client.get(f"/v1/packages/{pid}/verdict")
    assert live.status_code == 409 and live.json()["code"] == "package_read_only"
    assert _snapshot(root) == before
