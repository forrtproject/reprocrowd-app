"""Paper-level extraction, verified text reuse and isolation, with offline providers."""
import json
import sys
from pathlib import Path
from threading import Event, Thread

import pytest

from reprocrowd import Workspace, extraction_stage, extractions, fulltexts, original_code_agent, papers, recreation, sandbox, staging
from reprocrowd.config import settings
from reprocrowd.errors import ApiError
from reprocrowd.package import Registry, sha256_file
from test_papers import DOI, FIXTURES, client, rc  # noqa: F401


def test_paper_packages_and_metadata(client, tmp_path, monkeypatch):
    fetched = []
    monkeypatch.setattr(papers.metadata, "fetch", lambda pkg, *a, **kw: fetched.append(pkg.root.name))
    root = tmp_path / "study"
    summary = Workspace().create_paper(root, DOI, fetch_metadata=True)
    data = json.loads((root / "paper.json").read_bytes())
    assert data["schema_version"] == "2" and data["extraction"] == "extraction"
    assert set(fetched) == {p.name for p in root.iterdir() if p.is_dir()} == {*papers.TRACKS, "extraction"}
    assert summary.extraction_folder == summary.extraction.path == str(root.resolve() / "extraction")
    assert summary.extraction.package_id == "study-extraction"
    entries = client.get("/v1/packages").json()
    assert len(entries) == 3 and all(p["paper_path"] == summary.path for p in entries)
    assert next(p for p in entries if p["id"] == "study-extraction")["track"] is None
    index = client.get("/v1/papers/index", params={"doi": DOI}).json()
    assert index["summary"]["by_kind"] == {"extraction": 1, "original_code": 1, "recreation": 1, "descriptive": 0}
    for name in ("..", ".", "x/y", "x\\y", "C:x", "x\0y"):
        assert papers.read(root).model_copy(update={"extraction": name}).extraction_folder(root) is None


def test_rollback_after_three_registrations(client, tmp_path, monkeypatch):
    root = tmp_path / "study"
    write = papers.atomic_write

    def fail(path, data):
        if path.name == "paper.json":
            assert len(Registry().list()) == 3
            raise OSError("disk full")
        write(path, data)

    monkeypatch.setattr(papers, "atomic_write", fail)
    with pytest.raises(OSError, match="disk full"):
        Workspace().create_paper(root)
    assert not list(root.iterdir()) and not Registry().list()


@pytest.mark.parametrize("parse", [True, False])
def test_one_parse_and_verified_copies(client, tmp_path, monkeypatch, parse):
    ws = Workspace()
    root = tmp_path / "study"
    ws.create_paper(root)
    calls = []
    real = extractions.parse

    def counted(pkg, *args, **kwargs):
        calls.append(pkg.root)
        return real(pkg, *args, **kwargs)

    monkeypatch.setattr(extractions, "parse", counted)
    added = ws.add_paper_fulltext(root, FIXTURES / "scenario.jats.xml", parse=parse)
    assert set(added) == set(papers.TRACKS)
    assert calls == ([root.resolve() / "extraction"] if parse else [])
    source = papers.extraction_package(root)
    for pkg in Registry().list():
        for kind in ("fulltext", "extraction"):
            resources = pkg.load().by_kind(kind)
            if kind == "extraction" and not parse:
                assert not resources
                continue
            resource, = resources
            assert resource.hash == source.load().by_kind(kind)[0].hash == "sha256:" + sha256_file(pkg.path(resource.path))
            if pkg.id != source.id and kind == ("extraction" if parse else "fulltext"):
                assert added[pkg.root.name] == resource


def test_cli_converts_pdf_once_in_extraction(client, tmp_path, rc, monkeypatch):
    root = tmp_path / "study"
    paper = Workspace().create_paper(root)
    settings().docling_argv = [sys.executable, str(Path(__file__).with_name("fake_docling.py")), "--to", "json",
                               "--output", "{outdir}", "{input}"]
    convert = fulltexts.convert
    calls = []

    def counted(pkg, *args, **kwargs):
        calls.append(pkg.id)
        return convert(pkg, *args, **kwargs)

    monkeypatch.setattr(fulltexts, "convert", counted)
    out = rc("paper", "fulltext", str(root), str(FIXTURES / "paper.pdf"), "--convert", "docling")
    assert out.exit_code == 0, out.output
    assert calls == [paper.extraction.package_id]
    assert set(json.loads(out.stdout)) == set(papers.TRACKS)
    for pkg in Registry().list():
        pdf, converted = pkg.load().by_kind("fulltext")
        assert converted.reprocrowd.origin.source == pdf.name
        assert pkg.load().by_kind("extraction")[0].reprocrowd.fulltexts == [converted.name]


def test_copy_prefers_paper_text(client, tmp_path):
    root = tmp_path / "study"
    paper = Workspace().create_paper(root)
    dst = Registry().get(paper.packages["recreation"].id)
    src = papers.extraction_for(dst)
    assert src.id == paper.extraction.package_id and papers.extraction_for(src) is None
    wanted = fulltexts.add_local(src, str(FIXTURES / "scenario.jats.xml"))
    fulltexts.add_local(papers.sibling_package(dst), str(FIXTURES / "paper.jats.xml"))
    texts, _ = papers.copy_sibling_text(dst)
    assert [t.hash for t in texts] == [wanted.hash]


def test_unregistered_extraction_is_private(client, tmp_path, monkeypatch):
    ws = Workspace()
    paper = ws.create_paper(tmp_path / "study")
    folder = Path(paper.extraction_folder)
    (folder / "secret.txt").write_text("expected values")
    ws.unregister(paper.extraction.package_id)
    a, b = [Registry().get(paper.packages[t].id) for t in papers.TRACKS]
    assert folder in recreation._paper_siblings(b.root)
    monkeypatch.setattr(recreation.shutil, "which", lambda name: "/usr/bin/" + name)
    for platform, backend in (("linux", "linux_bwrap"), ("darwin", "macos_sandbox_exec")):
        cap = sandbox.SandboxCapability(platform, backend, True, True, "test")
        monkeypatch.setattr(sandbox, "probe_sandbox", lambda: cap)
        assert folder in recreation.access(b).hidden
    assert folder in original_code_agent._automated_boundary(a).hidden
    monkeypatch.setattr(sandbox, "probe_sandbox", lambda: sandbox.SandboxCapability("windows", "none", False, False, "test"))
    access = recreation.access(b)
    stage = staging.prepare(b, access.hidden, access.allowed)
    try:
        assert not list(stage.root.rglob("secret.txt"))
    finally:
        staging.cleanup(stage)
    monkeypatch.setattr(staging.tempfile, "tempdir", str(folder))
    with pytest.raises(ApiError) as exc:
        staging.empty(b)
    assert exc.value.code == "isolation_unavailable"


def test_workspace_and_summary(client, tmp_path):
    ws = Workspace()
    root = tmp_path / "study"
    initial = ws.create_paper(root).extraction
    assert initial.status == "not_started" and not initial.has_unsnapshotted_changes
    assert not ws.cancel_paper_extraction(root)
    ws.add_paper_fulltext(root, FIXTURES / "scenario.jats.xml")
    result = ws.extract_paper(root).result
    assert result == ws.paper_extraction(root)
    status = ws.paper(root).extraction
    assert status.status == "completed" and status.has_unsnapshotted_changes
    assert status.target_count == len(result.targets) > 0
    assert status.bundle_count == len(result.bundles)
    assert status.same_result_groups == len(result.same_results.linked)
    assert status.main_claims_count == len(result.main_claims.claims)
    snap = ws.take_paper_snapshot(root)
    status = ws.paper(root).extraction
    assert status.latest_snapshot == snap.number == 1
    assert status.latest_snapshot_sha256 == snap.sha256 == result.sha256
    assert not status.has_unsnapshotted_changes
    url = f"/v1/packages/{status.package_id}/targets/{result.targets[0].id}"
    assert client.patch(url, json={"disabled": True}).status_code == 200
    assert ws.paper(root).extraction.has_unsnapshotted_changes


def test_cli_and_api(client, tmp_path, rc):
    path = str(tmp_path / "study")
    Workspace().create_paper(path)

    def invoke(*args):
        response = rc("paper", *args)
        assert response.exit_code == 0, response.output
        return json.loads(response.stdout)

    invoke("fulltext", path, str(FIXTURES / "scenario.jats.xml"))
    result = invoke("extract", path, "--no-link-same-results", "--no-find-main-claims")["result"]
    assert result["targets"] and result["main_claims"]["search"] is result["same_results"]["search"] is None
    assert invoke("extraction", "show", path) == result
    assert invoke("extraction", "cancel", path) == {"cancelled": False}
    assert invoke("extraction", "snapshot", path)["number"] == 1
    assert invoke("extraction", "snapshot", path, "--force")["number"] == 2


def test_progress_failure_and_cancellation(client, tmp_path, monkeypatch):
    ws = Workspace()
    root = tmp_path / "study"
    ws.create_paper(root)
    with pytest.raises(extraction_stage.Stopped):
        ws.extract_paper(root)
    assert ws.paper(root).extraction.status == "paused"
    ws.add_paper_fulltext(root, FIXTURES / "scenario.jats.xml")
    with pytest.raises(ApiError):
        ws.extract_paper(root, profile="fail")
    assert ws.paper(root).extraction.status == "failed"
    started, replies = Event(), []

    def wait(cur, text, chosen, ask, **kwargs):
        started.set()
        assert ask.cancel.wait(10)
        raise ApiError(409, "llm_call_cancelled", "cancelled")

    monkeypatch.setattr(extraction_stage, "extract", wait)
    params = {"path": str(root)}
    thread = Thread(target=lambda: replies.append(client.post("/v1/papers/extraction", params=params)))
    thread.start()
    try:
        assert started.wait(10)
        status = ws.paper(root).extraction
        assert (status.status, status.stage) == ("running", "targets")
    finally:
        ws.cancel_paper_extraction(root)
        thread.join(10)
        assert not thread.is_alive()
    assert replies[0].json()["code"] == "llm_call_cancelled"
    assert ws.paper(root).extraction.status == "cancelled"
