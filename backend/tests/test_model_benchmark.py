"""Synthetic configurations and index values only."""
import hashlib
import json

import pytest
from pydantic import ValidationError

from refresh_benchmark import INDEX, URL, Review, candidate
from reprocrowd import vetted_models as vm
from reprocrowd.package import dump_json
from reprocrowd.schemas.common import ModelBenchmark


def fixture():
    rows, mappings = [], []
    for i, (name, model, effort, value) in enumerate([
        ("GPT-6.2 Sol (medium)", "gpt-6.2-sol", "medium", 10),
        ("Fixture 1 high", "fixture-1", "high", 10),
        ("Fixture 1 low", "fixture-1", "low", 9),
        ("Fixture 2 high", "fixture-2", "high", None),
        ("Claude Example 3", "claude-example-3", "high", 11),
    ]):
        identity = dict(id=str(i), name=name, slug=f"sample-{i}")
        creator = "OpenAI" if not i else "Fixture"
        rows.append(dict(**identity, model_creator={"name": creator}, evaluations={INDEX: value}))
        mappings.append(dict(**identity, creator=creator, model=model, effort=effort,
                             aliases=["vendor/fixture-1"] if i == 1 else []))
    pages = [dict(intelligence_index_version=1.1, data=rows[3*i:3*i+3],
                  pagination=dict(page=i+1, total_pages=2, page_size=3, has_more=i == 0)) for i in range(2)]
    return dict(source=URL, extract_date="2026-01-02", pages=pages), mappings


def build(data, mappings, *, precise=False):
    raw = json.dumps(data).encode()
    if precise:
        raw = raw.replace(b': 9}', b': 9.9999999999999999999999999999}')
    review = Review(extract_sha256=hashlib.sha256(raw).hexdigest(), row_count=5, list_version="fixture", configurations=mappings)
    return candidate(raw, review)


def test_precise_inclusive_reference_and_exact_identities(monkeypatch):
    example = build(*fixture(), precise=True)
    monkeypatch.setattr(vm, "PUBLISHED", (example,))
    assert vm.check("gpt-6.2-sol", None, "medium").status == "meets"
    assert vm.check("fixture-1", None, "high").status == "meets"
    assert vm.check("fixture-1", None, "low").status == "below"
    assert vm.check("vendor/fixture-1", "FIXTURE-1", "high").mismatch is False
    assert vm.check("fixture-1-20260101", "fixture-1-20260102", "high").mismatch
    assert vm.check("vendor/fixture-1", "other/fixture-1", "high").mismatch
    assert not vm.check("opus[1m]", "claude-opus-5-5", "high").mismatch
    assert vm.check("vendor/fixture-1", None, "high").status == "meets"
    assert vm.check("claude-example-3[1m]", None, "high").status == "meets"
    for model in ("opus", "sol", "neon", "gpt-6.2-sol", "gpt-6.2-sol-mini", "fixture-1-fast", "fixture-1-20261101",
                  "unverified/fixture-1", "fixture-1[other]", "fixture-2", "claude-example-3[1m]-mini"):
        assert vm.check(model, None, "high").status == "unknown"
    for effort in ("", None, "MEDIUM", "high", "xhigh"):
        assert vm.check("gpt-6.2-sol", None, effort).status == "unknown"
    assert vm.check(None, "", "high") is None
    assert vm.check("fixture-1", "fixture-2", "high").status == "unknown"
    v = vm.check("fixture-2", "fixture-1", "low")
    assert (v.mismatch, v.status, v.reported, v.requested) == (True, "below", "fixture-1", "fixture-2")
    assert v.benchmark.index_version == "1.1" and v.benchmark.reference_effort == "medium"
    assert v.list_version == "fixture" and v.benchmark.extract_date.isoformat() == "2026-01-02"
    assert "sample-" not in example.model_dump_json() and INDEX not in example.model_dump_json()
    monkeypatch.setattr(vm, "PUBLISHED", ())
    assert vm.check("fixture-1", None, "low").status == "unknown"
    assert "below benchmark" in vm.label(json.loads(dump_json(v)))
    assert "model mismatch" in vm.label(v)
    with pytest.raises(ValidationError):
        ModelBenchmark.model_validate(v.model_dump() | {"effort": None})


def test_no_list_is_distinct_from_legacy(monkeypatch):
    monkeypatch.setattr(vm, "PUBLISHED", ())
    v = vm.check("gpt-6.2-sol", None, "medium")
    assert v.status == "unknown" and v.list_version is None and v.benchmark is None
    assert "no comparable benchmark available" in vm.label(json.loads(dump_json(v)))
    assert vm.historical_check("gpt-6.2-sol", None).vetted


@pytest.mark.parametrize("damage", ["page", "row", "partial", "version", "duplicate", "reference", "missing", "variant", "wrong-row",
                                    "identity", "effort", "alias", "score", "nonfinite", "reused"])
def test_failed_refresh_leaves_published_list_alone(damage, monkeypatch):
    previous = build(*fixture()).model_copy(update={"list_version": "earlier"})
    monkeypatch.setattr(vm, "PUBLISHED", (previous,))
    data, mapping = fixture()
    first, last = data["pages"]
    ref = first["data"][0]
    match damage:
        case "partial": mapping.pop()
        case "page": data["pages"].pop()
        case "row": last["data"].pop()
        case "version": last["intelligence_index_version"] = 2
        case "duplicate": last["data"][0] = ref
        case "reference": mapping.pop(0)
        case "missing": ref["evaluations"].clear()
        case "variant": ref["name"] = mapping[0]["name"] = "GPT-6.2 Sol Mini (medium)"
        case "wrong-row": mapping[0]["id"] = "1"
        case "identity": mapping[1]["slug"] = "other"
        case "effort": mapping[0]["effort"] = "high"
        case "alias": mapping[1]["aliases"] = ["fixture-2"]
        case "score": ref["evaluations"][INDEX] = True
        case "nonfinite": ref["evaluations"][INDEX] = float("nan")
        case "reused": mapping.append(mapping[0])
    with pytest.raises(ValueError):
        build(data, mapping)
    assert vm.PUBLISHED == (previous,)


def test_private_refresh_with_mocked_free_pages(tmp_path, monkeypatch, capsys, respx_mock):
    import os
    import sys

    import httpx

    from refresh_benchmark import main

    data, mapping = fixture()
    for i, page in enumerate(data["pages"], 1):
        respx_mock.get(URL, params={"page": i}).mock(return_value=httpx.Response(200, json=page))
    key = tmp_path / "key"
    key.write_text("test-only-key")
    path = tmp_path / "extract.json"
    monkeypatch.setattr(sys, "argv", ["refresh", str(path), "--key-file", str(key)])
    old = os.umask(0o077)
    try:
        main()
        assert len(respx_mock.calls) == 2
        assert all(call.request.headers["x-api-key"] == "test-only-key" for call in respx_mock.calls)
        review = tmp_path / "review.json"
        review.write_text(json.dumps(dict(extract_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                                          row_count=5, list_version="private", configurations=mapping[:-1],
                                          unresolved={"4": "unverified release"})))
        monkeypatch.setattr(sys, "argv", ["refresh", str(path), "--review", str(review)])
        main()
        out = tmp_path / "extract.candidate.json"
        contents = out.read_text()
        assert len(json.loads(contents)["decisions"]) == 3
        assert INDEX not in contents and "sample-" not in contents
        with pytest.raises(SystemExit):
            main()
        assert out.read_text() == contents
        assert "test-only-key" not in path.read_text() + contents + capsys.readouterr().out
    finally:
        os.umask(old)


def test_cli_shows_stored_status_without_a_live_list(monkeypatch):
    from typer.testing import CliRunner

    from reprocrowd import cli

    monkeypatch.setattr(vm, "PUBLISHED", (build(*fixture()),))
    calls = [dict(id="sample", stage="targets", profile="test", model="fixture-1", status="exited_zero",
                  usage=None, vetting=vm.check("fixture-1", None, effort).model_dump(mode="json"))
             for effort in ("high", "low", "other")]
    monkeypatch.setattr(vm, "PUBLISHED", ())
    monkeypatch.setattr(cli, "call", lambda *args: dict(calls=calls, totals=None, unmeasured=3))
    result = CliRunner().invoke(cli.app, ["usage", "fixture"])
    assert result.exit_code == 0
    for label in vm.STATUS.values():
        assert label in result.output


def test_report_and_usage_keep_the_reported_configuration(client, pkg, monkeypatch):
    from test_interpretation import _add_fake_profiles, _track_b_with_report

    _add_fake_profiles(monkeypatch)
    root, url = _track_b_with_report(client, pkg)
    before = (root / "comparison.json").read_bytes()
    data, mapping = fixture()
    mapping[2]["model"] = "fake-1-2026"
    monkeypatch.setattr(vm, "PUBLISHED", (build(data, mapping),))
    response = client.put(url + "/interpretation", json={"profile": "interp-structured"})
    assert response.status_code == 201
    snapshot = response.json()["interpretation"]["provenance"]["vetting"]
    assert snapshot["status"] == "below" and snapshot["mismatch"] and snapshot["effort"] == "low"
    monkeypatch.setattr(vm, "PUBLISHED", ())
    usage = client.get(url + "/usage").json()["calls"]
    assert next(row for row in usage if row["stage"] == "interpretation")["vetting"] == snapshot
    html = (root / "report.html").read_text()
    assert "below benchmark (list fixture, Artificial Analysis Intelligence Index v1.1, 2026-01-02)" in html
    assert (root / "comparison.json").read_bytes() == before
