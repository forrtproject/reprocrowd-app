import json

from reprocrowd.schemas.export import main



def test_documentation_generated_on_demand(tmp_path):
    root = str(tmp_path)
    assert main(["export", root]) == 0
    assert main(["check", root]) == 0
    docs = tmp_path / "docs"
    assert not docs.exists()

    assert main(["docs", root]) == 0
    markdown = docs / "schemas.md"
    assert "## `datapackage`" in markdown.read_text(encoding="utf-8")
    openapi = json.loads((docs / "openapi.json").read_text(encoding="utf-8"))
    assert "/v1/packages" in openapi["paths"]

    markdown.write_text("stale documentation", encoding="utf-8")
    assert main(["check", root]) == 0


def test_archive_schema_distinguishes_legacy_open_and_closed():
    from jsonschema import Draft202012Validator
    from reprocrowd.schemas.manifest import ArchiveInfo

    validator = Draft202012Validator(ArchiveInfo.model_json_schema())
    legacy = dict(path="archive/pkg.zip", bytes=1, sha256="hash", created_at="2026-01-01T00:00:00Z",
                  manifest_sha256="hash", files=1)
    public = legacy | dict(paper_access="open", pdf_status="annotated", source_manifest_sha256="hash", annotated_passages=2)
    closed = public | dict(paper_access="closed", pdf_status="no_licensed_pdf", annotated_passages=0)
    for record in (legacy, public, closed):
        validator.validate(record)
    for record in (legacy | dict(annotated_passages=0), public | dict(source_manifest_sha256=None),
                   public | dict(pdf_status="pdf_unavailable"), closed | dict(annotated_passages=1),
                   closed | dict(pdf_status="annotated")):
        assert not validator.is_valid(record)


def test_conditional_evidence_requirements_in_exports():
    from jsonschema import Draft202012Validator
    from reprocrowd.schemas.original_code import EntrypointSpec, ExtractionMapping
    from reprocrowd.schemas.paper import PaperEvidence

    entry = dict(id="E01", path="ports/run.R", runner="r_script", ported_from="inputs/run.do")
    mapping = dict(target_id="T001", entrypoint="E01", artifact_relpath="out.csv", kind="csv_cell",
                   selector={"row": 1, "column": "x"}, specification_status="different")
    for model, data, key in ((EntrypointSpec, entry, "port_rationale"), (ExtractionMapping, mapping, "specification_note")):
        schema = Draft202012Validator(model.model_json_schema())
        assert not schema.is_valid(data)
        assert not schema.is_valid(data | {key: " "})
        schema.validate(data | {key: "Reason for change"})

    schema = Draft202012Validator(PaperEvidence.model_json_schema())
    pdf = dict(source_url="https://example.org", source_license="CC BY", source_sha256="a" * 64)
    passage = dict(extraction="ex-paper", id="sec1.p1.s1", kind="sentence", sha256="b" * 64, targets=[], pdf_page=1)
    data = dict(access="open", pdf_status="annotated", pdf=pdf, passages=[passage])
    schema.validate(data)
    passage["quote"] = "An excerpt"
    assert not schema.is_valid(data)
    pdf.update(source_title="Article", source_authors=[" "])
    assert not schema.is_valid(data)
    pdf.update(source_authors=["Author"])
    schema.validate(data)


def test_inputs_that_could_never_be_used_are_refused_when_saved():
    """#129: an absolute disclosure path, args for a fixed render command and a non-finite expected value."""
    import pytest
    from pydantic import ValidationError

    from reprocrowd.schemas.curation import Target
    from reprocrowd.schemas.original_code import EntrypointSpec, InputDisclosure

    assert InputDisclosure(kind="private_data", path="data/raw.csv", detail="d").path == "data/raw.csv"
    for path in ("/home/me/raw.csv", "~/raw.csv", "../raw.csv", "data/\x07raw.csv", "https://example.org/raw.csv", "file:/raw.csv",
                 " https://example.org/raw.csv", " /home/me/raw.csv", "data/raw.csv ", "   ",
                 "./~/raw.csv", "./file:/raw.csv", "./ /home/me/raw.csv"):
        with pytest.raises(ValidationError):
            InputDisclosure(kind="private_data", path=path, detail="d")
    assert EntrypointSpec(id="E01", path="inputs/a.py", runner="python_script", args=["x"]).args == ["x"]
    for runner, path in (("quarto", "inputs/a.qmd"), ("jupyter", "inputs/a.ipynb")):
        assert EntrypointSpec(id="E01", path=path, runner=runner).args == []
        with pytest.raises(ValidationError, match="takes no args"):
            EntrypointSpec(id="E01", path=path, runner=runner, args=["x"])
    target = {"id": "T001", "type": "number", "description": "t", "unreferenced": True, "note": "n"}
    assert Target.model_validate(target | {"expected": 2.5}).expected == 2.5
    for value in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValidationError):
            Target.model_validate(target | {"expected": value})


def test_a_configuration_saved_before_the_checks_still_opens():
    import pytest
    from pydantic import ValidationError

    from reprocrowd.schemas.original_code import OriginalCodeSpec

    old = {"source_bundle": {"disclosures": [{"kind": "private_data", "path": "/abs/raw.csv", "detail": "d"}]},
           "entrypoints": [{"id": "E01", "path": "inputs/a.qmd", "runner": "quarto", "args": ["x"]}]}
    spec = OriginalCodeSpec.model_validate(old, context={"stored": True})  # as original_code.load_spec reads it
    assert spec.source_bundle.disclosures[0].path == "/abs/raw.csv" and spec.entrypoints[0].args == ["x"]
    with pytest.raises(ValidationError):
        OriginalCodeSpec.model_validate(old)  # a new save is checked


def test_duplicate_curation_ids_and_nonfinite_outputs_rejected():
    import pytest
    from pydantic import ValidationError

    from reprocrowd.schemas.curation import Action, ActionsFile, Target, TargetsFile
    from reprocrowd.schemas.exports import OutputResult

    t1 = Target(id="T001", type="number", description="a", expected="12", unreferenced=True, note="n")
    t2 = Target(id="T001", type="number", description="b", expected="32", unreferenced=True, note="n")
    with pytest.raises(ValidationError, match="duplicate target id"):
        TargetsFile(manual=[t1, t2])

    a1 = Action(id="A01", kind="analysis", summary="a", produces=[], unreferenced=True, note="n")
    a2 = Action(id="A01", kind="analysis", summary="b", produces=[], unreferenced=True, note="n")
    with pytest.raises(ValidationError, match="duplicate action id"):
        ActionsFile(manual=[a1, a2])

    with pytest.raises(ValidationError, match="finite"):
        OutputResult(id="T001", value=float("inf"))
    with pytest.raises(ValidationError, match="finite"):
        OutputResult(id="T001", table=[["β"], [float("nan")]])
