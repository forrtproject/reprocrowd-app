"""Offline recommendation tests. All numeric benchmark scores are synthetic."""
import hashlib
import json

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from refresh_benchmark import INDEX, URL, Review, candidate, fetch
from reprocrowd import vetted_models as vm
from reprocrowd.package import dump_json
from reprocrowd.schemas import json_schema
from reprocrowd.schemas.common import ModelBenchmark, ModelVetting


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


def build(data, mappings, *, precise=False, version="fixture"):
    raw = json.dumps(data).encode()
    if precise:
        raw = raw.replace(b': 9}', b': 9.9999999999999999999999999999}')
    review = Review(extract_sha256=hashlib.sha256(raw).hexdigest(), row_count=5, list_version=version, configurations=mappings)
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
    tier = vm.check("opus", "claude-opus", "high")
    assert tier.mismatch is False and tier.status == "unknown"
    assert vm.check("opus", "claude-sonnet", "high").mismatch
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


def test_model_identity_does_not_transfer_evidence_between_configurations(monkeypatch):
    monkeypatch.setattr(vm, "PUBLISHED", ())
    assert not vm.check("claude-opus-5-5", "claude-opus-5-5-20261101", "high").mismatch
    assert vm.check("claude-opus-5-5-20261101", "claude-opus-5-5-20261201", "high").mismatch
    assert vm.check("claude-opus-5-5", "claude-opus-5-5-fast-20261101", "high").mismatch
    monkeypatch.setattr(vm, "PUBLISHED", (build(*fixture()),))
    for model, reported, effort in [
        ("fixture-1", "vendor/fixture-1", "low"),
        ("vendor/fixture-1", "fixture-1", "unmapped"),
        ("claude-example-3", "anthropic/claude-example-3", "high"),
        ("claude-example-3", "claude-example-3-20261101", "high"),
    ]:
        v = vm.check(model, reported, effort)
        assert v.mismatch is False and v.status == "unknown"


def test_zero_is_a_score_even_for_the_reference():
    data, mapping = fixture()
    data["pages"][0]["data"][2]["evaluations"][INDEX] = 0
    assert build(data, mapping).lookup("fixture-1", "low").status == "below"
    data["pages"][0]["data"][0]["evaluations"][INDEX] = 0
    assert build(data, mapping).lookup("fixture-1", "low").status == "meets"


@pytest.mark.parametrize("version", ["", "  ", "2026-12-19 ", "2026-12-19"])
def test_list_version_must_be_new_and_unambiguous(version):
    with pytest.raises(ValueError):
        build(*fixture(), version=version)


def test_refresh_checks_the_active_list_version(monkeypatch):
    previous = build(*fixture(), version="earlier")
    monkeypatch.setattr(vm, "PUBLISHED", (previous,))
    with pytest.raises(ValueError, match="list version already used"):
        build(*fixture(), version=previous.list_version)


def test_no_list_is_distinct_from_legacy(monkeypatch):
    monkeypatch.setattr(vm, "PUBLISHED", ())
    v = vm.check("gpt-6.2-sol", None, "medium")
    assert v.status == "unknown" and v.list_version is None and v.benchmark is None
    assert "no comparable benchmark available" in vm.label(json.loads(dump_json(v)))
    assert vm.historical_check("gpt-6.2-sol", None).vetted


@pytest.mark.parametrize("damage", ["page", "row", "partial", "version", "duplicate", "reference", "missing", "variant", "wrong-row",
                                    "identity", "effort", "alias", "score", "nonfinite", "reused", "date", "evaluations",
                                    "conflicting-alias", "page-type"])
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
        case "conflicting-alias": mapping[2]["aliases"] = ["fixture-2"]
        case "date": data["extract_date"] = 0
        case "evaluations": ref["evaluations"] = None
        case "page-type": first["pagination"]["page"] = True
        case "score": ref["evaluations"][INDEX] = True
        case "nonfinite": ref["evaluations"][INDEX] = float("nan")
        case "reused": mapping.append(mapping[0])
    with pytest.raises(ValueError):
        build(data, mapping)
    assert vm.PUBLISHED == (previous,)


def test_empty_key_never_makes_a_request(tmp_path, respx_mock):
    key = tmp_path / "empty"
    key.write_text("   ")
    with pytest.raises(ValueError, match="empty key"):
        fetch(key)
    assert not respx_mock.calls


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
    assert "ReproCrowd’s provisional benchmark" not in (root / "report.html").read_text()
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
    assert "ReproCrowd’s provisional benchmark" in html
    assert '<a href="https://artificialanalysis.ai/">Artificial Analysis</a> Intelligence Index' in html
    assert (root / "comparison.json").read_bytes() == before


def test_first_reviewed_list(monkeypatch):
    first = vm.PUBLISHED[0]
    monkeypatch.setattr(vm, "PUBLISHED", (first,))
    assert first.list_version == "2026-12-20"
    assert first.benchmark.index_version == "5.1"
    assert first.benchmark.extract_date.isoformat() == first.list_version
    assert len(first.decisions) == 53
    assert sum(d.status == "meets" for d in first.decisions) == 26
    for model in ("gpt-6.2-sol", "claude-opus-5-5", "gemini-4-neon-high", "gemini-helium-high"):
        assert vm.check(model, None, "high").status == "meets"
    assert vm.check("gemini-helium-xhigh", None, "xhigh").status == "meets"
    assert vm.check("gpt-6.2-sol", None, "medium").status == "meets"
    assert vm.check("gpt-6.2-sol", None, "low").status == "below"
    assert vm.check("claude-opus-5-5", None, "medium").status == "below"
    for model in ("gemini-helium", "gemini-helium-xhigh", "agy/gemini-helium-high", "opus"):
        assert vm.check(model, None, "high").status == "unknown"


@pytest.mark.parametrize("model,effort", [("gemini-helium", "high"), ("gemini-helium-high", "medium"), ("opus", "max")])
def test_unversioned_names_still_require_a_reviewed_pair(model, effort):
    data, mapping = fixture()
    mapping[1].update(model=model, effort=effort)
    with pytest.raises(ValidationError, match="unversioned"):
        build(data, mapping)


@pytest.mark.parametrize("name", ["job", "llm-call", "actions", "targets", "interpretation", "descriptive"])
def test_exported_snapshot_invariants_match_python(name, benchmark_provenance):
    defs = json_schema(name)["$defs"]

    def verify(model, snapshot, valid):
        validator = Draft202012Validator({"$defs": defs, "$ref": f"#/$defs/{model.__name__}"})
        assert validator.is_valid(snapshot) == valid, snapshot
        if valid:
            model.model_validate(snapshot)
        else:
            with pytest.raises(ValidationError):
                model.model_validate(snapshot)

    single = {"requested": "fixture-1", "status": "unknown"}
    verify(ModelBenchmark, single, True)
    verify(ModelBenchmark, {"reported": "fixture-1", "status": "unknown", "mismatch": None}, True)
    verify(ModelBenchmark, {"status": "unknown"}, False)
    verify(ModelBenchmark, single | {"mismatch": False}, False)
    verify(ModelBenchmark, single | {"reported": "fixture-1"}, False)
    complete = {**single, **benchmark_provenance, "reported": "fixture-1", "mismatch": False, "effort": "high"}
    for status in ("meets", "below"):
        record = complete | {"status": status}
        verify(ModelBenchmark, record, True)
        for key in ("requested", "reported", "mismatch", "effort", "benchmark", "list_version"):
            verify(ModelBenchmark, record | {key: None}, False)
            verify(ModelBenchmark, {k: v for k, v in record.items() if k != key}, False)
    for key in ("benchmark", "list_version"):
        verify(ModelBenchmark, complete | {key: None}, False)
    legacy = {"requested": "opus", "list_version": vm.LEGACY, "vetted": True, "entry": "opus"}
    verify(ModelVetting, legacy, True)
    verify(ModelVetting, legacy | {"entry": None}, False)
    verify(ModelVetting, legacy | {"vetted": False}, False)
    verify(ModelVetting, legacy | {"vetted": False, "entry": None}, True)
