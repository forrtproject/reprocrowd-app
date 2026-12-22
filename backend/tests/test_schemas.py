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
