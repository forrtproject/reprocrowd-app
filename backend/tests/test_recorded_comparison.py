"""Issue #169: previews and submissions describe the comparison that is in the ZIP, never a working comparison.json
edited since the report and archive were made."""
import json
import zipfile
from datetime import timedelta

import httpx
import pytest
import respx

from test_api import problem
from test_original_code_e2e import blocked_package, confined, published, report  # noqa: F401
from test_original_code_stage1 import pkg_a  # noqa: F401
from test_pilots import TOKEN, gh  # noqa: F401
from test_submit import UPLOAD
from test_zenodo import ME, mock_zenodo, ready_published

EDITS = {
    "counts": lambda c: c["summary"].update(match=1),
    "rows": lambda c: c["rows"][0].update(status="deviation"),
    "settings": lambda c: c["settings"].update(partial_units=9),
}


def edit(pkg, change):
    path = pkg.path("comparison.json")
    saved = path.read_bytes()
    c = json.loads(saved)
    change(c)
    path.write_text(json.dumps(c, indent=2))  # still a valid comparison: only the agreement with the ZIP tells
    return saved


def refused(client, P):
    """Every place that publishes the recorded comparison refuses it, sending nothing."""
    db = respx.post("http://db.test/api/uploads").mock(return_value=httpx.Response(201, json=UPLOAD))
    for path, body in (("/deposits:preview", {}), ("/pilots:preview", {}), ("/submissions", {}),
                       ("/deposits", {"zenodo_token": "t", "creators": ME}), ("/pilots", {"github_token": TOKEN})):
        assert "regenerate the report" in problem(client.post(P + path, json=body), 409, "report_stale")["detail"], path
    problem(client.get(P + "/archive"), 409, "report_stale")
    assert not db.called


def accepted(client, P):
    for path in ("/deposits:preview", "/pilots:preview"):
        r = client.post(P + path, json={})
        assert r.status_code == 200, (path, r.text)
    assert client.get(P + "/archive").status_code == 200


@pytest.mark.parametrize("what", EDITS)
def test_an_edited_comparison_is_not_published_track_b(client, pkg, gh, what):  # noqa: F811
    from reprocrowd.package import Registry

    P = f"/v1/packages/{pkg}"
    ready_published(client, pkg)
    z = mock_zenodo()
    accepted(client, P)  # the unchanged control
    saved = edit(Registry().get(pkg), EDITS[what])
    refused(client, P)
    assert not z["create"].called and gh.writes == []
    Registry().get(pkg).path("comparison.json").write_bytes(saved)  # put back byte for byte: current again
    accepted(client, P)


def test_an_existing_draft_is_not_published_after_an_edit(client, pkg, monkeypatch):
    from reprocrowd import publication_archive
    from reprocrowd.package import Registry

    P = f"/v1/packages/{pkg}"
    with respx.mock:
        from test_api import mock_openalex
        mock_openalex()
        ready_published(client, pkg)
        z = mock_zenodo()
        d = client.post(P + "/deposits", json={"zenodo_token": "t", "creators": ME})
        assert d.status_code == 201, d.text
        edit(Registry().get(pkg), EDITS["counts"])
        problem(client.post(f"{P}/deposits/{d.json()['id']}:publish", json={"zenodo_token": "t"}), 409, "report_stale")
        assert not z["publish"].called
        # regenerating the report and the ZIP is the way out: the old draft holds another ZIP, a new deposit is accepted
        # The report recomputes comparison.json, undoing the edit, so only the export time tells the two ZIPs apart. It
        # has one-second resolution: a clock a minute ahead keeps a fast run from rebuilding the draft's ZIP byte for byte.
        later = publication_archive.now() + timedelta(minutes=1)
        monkeypatch.setattr(publication_archive, "now", lambda: later)
        assert client.put(P + "/report", json={}).status_code in (200, 201)
        assert client.put(P + "/archive").status_code in (200, 201)
        problem(client.post(f"{P}/deposits/{d.json()['id']}:publish", json={"zenodo_token": "t"}), 409, "archive_stale")
        assert client.post(P + "/deposits:preview", json={}).json()["metadata"]


def test_a_zip_whose_comparison_differs_is_refused(client, pkg):
    """The ZIP's own file list and comparison.json replaced consistently: only comparing with the working one tells."""
    from reprocrowd.package import Registry, sha256_file

    P = f"/v1/packages/{pkg}"
    with respx.mock:
        from test_api import mock_openalex
        mock_openalex()
        ready_published(client, pkg)
        p = Registry().get(pkg)
        info = p.load().reprocrowd.archive
        archive = p.path(info.path)
        tmp = archive.with_suffix(".tmp")
        with zipfile.ZipFile(archive) as src, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as dst:
            for item in src.infolist():
                data = src.read(item)
                if item.filename == "comparison.json":
                    c = json.loads(data)
                    c["summary"]["match"] = 1
                    changed = json.dumps(c).encode()  # compact, so shorter than the indented original
                    assert len(changed) <= len(data)
                    data = changed.ljust(len(data))  # same size, other counts, still valid JSON
                dst.writestr(item.filename, data)
        tmp.replace(archive)
        with p.edit() as m:  # as if the app had made this ZIP
            m.reprocrowd.archive = info.model_copy(update={"sha256": sha256_file(archive), "bytes": archive.stat().st_size})
        detail = problem(client.post(P + "/deposits:preview", json={}), 409, "archive_stale")["detail"]
        assert "recreate the ZIP" in detail


@pytest.mark.parametrize("what", EDITS)
@respx.mock
def test_an_edited_comparison_is_not_published_original_code(confined, published, what):  # noqa: F811
    from test_api import mock_openalex

    mock_openalex()
    pkg, url = published()
    z = mock_zenodo()
    respx.route(host="api.github.test").mock(return_value=httpx.Response(500))  # never reached: refused first
    accepted(confined, url)
    edit(pkg, EDITS[what])
    refused(confined, url)
    assert not z["create"].called
    report(confined, url)  # regenerate the report and the ZIP: current again
    assert confined.put(url + "/archive").status_code in (200, 201)
    accepted(confined, url)


def test_a_blocked_package_legitimately_has_no_comparison(client, tmp_path):
    from reprocrowd import publication_archive
    from reprocrowd.package import Registry
    from test_original_code_e2e import DOI

    pkg = Registry().create(tmp_path / "kiss", None, track="original_code")
    with pkg.edit() as m:
        m.reprocrowd.identifiers = {"doi": DOI}
    url = blocked_package(client, pkg)
    report(client, url)
    assert client.put(url + "/archive").status_code == 201
    assert not pkg.path("comparison.json").exists()
    assert client.get(url + "/archive").status_code == 200  # no comparison in the package or the ZIP: nothing to disagree
    path = pkg.path(pkg.load().reprocrowd.archive.path)
    publication_archive.require_comparison_matches(pkg, path, publication_archive.manifest(pkg, path))


@respx.mock
def test_validation_and_evidence_reused_across_report_recorded_and_archive(confined, published, monkeypatch):  # noqa: F811
    from reprocrowd import evidence, report as report_mod, validation, verdict as verdict_mod
    from reprocrowd.schemas.comparison import CompareSettings
    from test_api import mock_openalex

    mock_openalex()
    pkg, url = published()

    val_calls = 0
    ev_calls = 0
    real_val = validation.validate_package
    real_ev = evidence.collect

    def spy_val(p, *a, **kw):
        nonlocal val_calls
        val_calls += 1
        return real_val(p, *a, **kw)

    def spy_ev(p, *a, **kw):
        nonlocal ev_calls
        ev_calls += 1
        return real_ev(p, *a, **kw)

    monkeypatch.setattr(validation, "validate_package", spy_val)
    monkeypatch.setattr(report_mod, "validate_package", spy_val)
    monkeypatch.setattr(verdict_mod, "validate_package", spy_val)
    monkeypatch.setattr(evidence, "collect", spy_ev)

    # 1. report.recorded(): single validation + single evidence.collect
    val_calls = ev_calls = 0
    cmp, v = report_mod.recorded(pkg)
    assert cmp is not None and v is not None
    assert val_calls == 1 and ev_calls == 1

    # 2. report.write_report(): single validation + single evidence.collect
    val_calls = ev_calls = 0
    report_mod.write_report(pkg, CompareSettings())
    assert val_calls == 1 and ev_calls == 1

    # 3. report.write_archive() (builds both full + without-inputs ZIPs): single validation + single evidence.collect
    val_calls = ev_calls = 0
    info = report_mod.write_archive(pkg)
    assert info.without_inputs is not None
    assert val_calls == 1 and ev_calls == 1

    # 4. report.require_archive_matches(): single validation + single evidence.collect
    val_calls = ev_calls = 0
    report_mod.require_archive_matches(pkg)
    assert val_calls == 1 and ev_calls == 1
