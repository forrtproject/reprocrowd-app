"""Local snapshots across the paper/track boundary. All model calls are offline fakes."""
import json
import zipfile

import pytest
from typer.testing import CliRunner

from reprocrowd import blinding, cli, curation, extraction_stage as stage, main_claims, package_provenance, passages, recreation, same_results, staging, versions
from reprocrowd.errors import ApiError
from reprocrowd.library import Workspace
from reprocrowd.package import atomic_write, dump_json
from test_automation import client, new_package  # noqa: F401
from test_extraction_stage import package, paper  # noqa: F401


@pytest.fixture
def source(client, paper, monkeypatch):
    monkeypatch.setattr(passages, "MIN_CHARS", 0)
    pkg = package(paper)
    stage.run(pkg, stage.Options(targets_recipe="targets/coastal-island"))
    return pkg


def test_numbering_and_versions(source):
    first = stage.take_snapshot(source)
    raw = source.path("snapshots/1.json").read_bytes()
    assert first.sha256 == stage.load(source).sha256 and not first.has_person_edits
    assert stage.take_snapshot(source) == first
    assert stage.take_snapshot(source, force=True).number == 2
    curation.Curation(source, "targets").patch("T001", {"disabled": True})
    changed = stage.take_snapshot(source)
    assert changed.number == 3 and changed.has_person_edits and changed.sha256 != first.sha256
    assert [s.number for s in stage.list_snapshots(source)] == [1, 2, 3]
    assert source.path("snapshots/1.json").read_bytes() == raw and stage.get_snapshot(source, 1) == first
    assert versions.check(source.root).access == "writable"
    atomic_write(source.path("snapshots/3.json"), dump_json({"schema_version": "9.0"}))
    assert versions.check(source.root).access == "newer"


def test_empty_missing_and_links(client, paper, tmp_path):
    pkg = package(paper)
    assert stage.list_snapshots(pkg) == [] and stage.snapshot_ref(pkg) is None
    with pytest.raises(stage.Stopped, match="target"):
        stage.take_snapshot(pkg)
    with pytest.raises(ApiError) as err:
        stage.get_snapshot(pkg, 1)
    assert err.value.status == 404
    assert client.get(paper + "/extraction/snapshots/0").status_code == 422
    external = tmp_path / "outside"
    external.mkdir()
    try:
        pkg.path("snapshots").symlink_to(external, target_is_directory=True)
        pkg.path(stage.SNAPSHOT_REF_FILE).symlink_to(external / "missing")
    except OSError:
        pytest.skip("symlinks unavailable")
    for read in (stage.snapshot_ref, stage.list_snapshots, lambda p: stage.get_snapshot(p, 1)):
        with pytest.raises(ApiError, match="without links"):
            read(pkg)


@pytest.mark.parametrize("kind", ["manual", "edit", "run", "same", "different", "claim"])
def test_person_edits(source, kind):
    cur = curation.Curation(source, "targets")
    first = stage.take_snapshot(source)
    if kind == "manual":
        cur.add(first.targets[0].model_dump(exclude={"id"}))
    elif kind == "edit":
        cur.patch("T001", {"description": "Revised contrast"})
    elif kind == "run":
        stage.extract(cur, first.documents[0].name, None, stage.Asking(), recipe="targets/coastal-island")
        cur.patch_run(first.llm_runs[0].id, True)
    elif kind == "claim":
        main_claims.add(source, first.targets[0].refs)
    else:
        same_results.decide(source, kind, ["T001", "T002"])
    assert stage.take_snapshot(source).has_person_edits


@pytest.mark.parametrize("track", ["original_code", "recreation"])
def test_apply_and_provenance(client, source, tmp_path, track):
    dst = package(new_package(client, tmp_path, track=track, paper=False, data=False))
    package_provenance.begin_auto(dst, full=True, resumes=False)
    snap = stage.take_snapshot(source)
    assert snap.bundles[0].id == "B001" and snap.passages_selection
    url = f"/v1/packages/{dst.id}/extraction"
    body = {"source_package": source.id, "number": 1}
    r = client.post(url + "/snapshots:apply", json=body)
    assert r.status_code == 200, r.text
    assert client.get(url + "/snapshot-ref").json() == r.json()
    assert stage.snapshot_ref(dst).snapshot_sha256 == snap.sha256 == stage.load(dst).sha256
    assert package_provenance.get(dst).mode == "pure_ai"
    tf = curation.Curation(dst, "targets").load()
    assert tf.bundles == snap.bundles and stage.load(dst).targets == snap.targets
    assert tf.llm_runs[0].request["shown"] == snap.calls[0].shown
    assert tf.llm_runs[0].request["copied_from_snapshot"]["number"] == 1
    assert same_results._load(dst) == snap.same_results and main_claims._load(dst) == snap.main_claims
    assert dst.read_json(passages.FILE) == snap.passages_selection
    assert dst.load().by_kind("fulltext") and client.get(url.removesuffix("/extraction") + "/validation").json()["valid"]
    cur = curation.Curation(dst, "targets")
    manual = cur.add(snap.targets[0].model_dump(exclude={"id"}))
    cur.patch("T001", {"description": "Keep me"})
    curation.freeze_targets(dst)
    frozen = dst.path("results_schema.json").read_bytes()
    before = dst.path("targets.json").read_bytes()
    response = client.post(url + "/snapshots:apply", json=body)
    assert response.status_code == 409 and response.json()["code"] == "targets_exist"
    assert response.json()["manual"] == [manual.id] and response.json()["edited"] == ["T001"]
    assert dst.path("targets.json").read_bytes() == before
    curation.Curation(source, "targets").patch("T001", {"description": "Updated contrast"})
    edited = stage.take_snapshot(source)
    stage.apply_snapshot(dst, edited, src_pkg=source, overwrite=True)
    assert dst.path("results_schema.json").read_bytes() == frozen and stage.load(dst).targets == edited.targets
    assert cur.load().last_item >= int(manual.id[1:])
    part = package_provenance.get(dst).components["extraction"]
    assert "copied_edits" in part.reasons and part.event_ids


def test_changed_document(client, source, tmp_path):
    dst = package(new_package(client, tmp_path))
    snap = stage.take_snapshot(source)
    doc = snap.documents[0]
    with dst.edit() as m:
        res = m.get(doc.name)
        dst.write_json(m, doc.name, res.path, doc.document.model_copy(update={"title": "Changed"}), schema="document", meta=res.reprocrowd)
    with pytest.raises(ApiError) as err:
        stage.apply_snapshot(dst, snap, src_pkg=source)
    assert (err.value.status, err.value.code) == (409, "extraction_changed")
    stage.apply_snapshot(dst, snap, src_pkg=source, overwrite=True)
    assert dst.load().get(doc.name).hash == doc.sha256


def test_library_and_cli(client, source, tmp_path, monkeypatch):
    ws = Workspace()
    src = ws.package(source.id)
    snap = src.take_snapshot()
    assert src.snapshots()[0].number == 1 and src.snapshot(1) == snap
    dst = ws.create(tmp_path / "track")
    assert dst.apply_snapshot(src.id, 1) == dst.snapshot_ref()

    def request(method, path, body=None, params=None):
        response = client.request(method, "/v1" + path, json=body, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(cli, "call", request)

    def rc(*args):
        result = CliRunner().invoke(cli.app, ["extraction", "snapshot", *args], catch_exceptions=False)
        return json.loads(result.stdout)

    assert rc("take", src.id, "--force")["number"] == 2
    assert len(rc("list", src.id)) == 2
    assert rc("show", src.id, "1")["sha256"] == snap.sha256
    assert rc("apply", dst.id, src.id, "2", "--overwrite")["snapshot_number"] == 2
    atomic_write(dst.path / stage.SNAPSHOT_REF_FILE, dump_json({"schema_version": "9.0"}))
    assert dst.version().access == "newer"


def test_blinded_stage_and_shareable_zip(client, tmp_path):
    from test_submit import ready

    url = new_package(client, tmp_path, paper=False, data=False)
    pkg = package(url)
    ready(client, pkg.id)
    snap = stage.take_snapshot(pkg)
    stage.apply_snapshot(pkg, snap, src_pkg=pkg, overwrite=True)
    private = {"snapshots", "extraction_snapshot.json"}
    assert private <= set(blinding.SENSITIVE)
    mask = blinding.masked(recreation.Access("staged", [], []), pkg)
    work = staging.prepare(pkg, mask.hidden, mask.allowed)
    try:
        assert all(not (work.root / name).exists() for name in private)
    finally:
        staging.remove(work.root)
    stale = client.put(url + "/archive")
    assert stale.status_code == 409 and stale.json()["code"] == "report_stale"
    assert client.put(url + "/report", json={}).status_code == 200
    result = client.put(url + "/archive")
    assert result.status_code == 200, result.text
    with zipfile.ZipFile(pkg.path(result.json()["path"])) as archive:
        assert private.isdisjoint(p.split("/")[0] for p in archive.namelist())
        assert b"Extraction snapshot #1" in archive.read("report.html")


def test_detached_snapshot_and_optional_records(client, source, tmp_path):
    dst = package(new_package(client, tmp_path, paper=False, data=False))
    snap = stage.take_snapshot(source)
    stage.apply_snapshot(dst, snap)
    doc = snap.documents[0]
    assert doc.fulltexts and dst.load().get(doc.name).reprocrowd.fulltexts == []
    assert dst.read_json(dst.load().get(doc.name).path)["source"]["fulltexts"] == []
    assert stage.load(dst).targets == snap.targets
    for rel in (passages.FILE, same_results.FILE, main_claims.FILE):
        source.path(rel).unlink()
    stage.apply_snapshot(dst, stage.take_snapshot(source, force=True), src_pkg=source, overwrite=True)
    assert not any(dst.path(rel).exists() for rel in (passages.FILE, same_results.FILE, main_claims.FILE))


def test_tampered_paper_and_snapshot_link(source, tmp_path):
    snap = stage.take_snapshot(source)
    path = source.path(source.load().get(snap.documents[0].name).path)
    raw = path.read_bytes()
    path.write_bytes(raw + b" ")
    with pytest.raises(ApiError) as err:
        stage.take_snapshot(source)
    assert err.value.code == "extraction_changed"
    path.write_bytes(raw)
    outside = tmp_path / "outside.json"
    outside.write_bytes(source.path("snapshots/1.json").read_bytes())
    try:
        source.path("snapshots/2.json").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(ApiError, match="without links"):
        stage.get_snapshot(source, 2)
    with pytest.raises(ApiError, match="without links"):
        stage.list_snapshots(source)
    assert stage.take_snapshot(source, force=True).number == 3
    assert outside.read_bytes() == source.path("snapshots/1.json").read_bytes()
