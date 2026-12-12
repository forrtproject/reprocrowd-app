import json
from pathlib import Path

from reprocrowd.schemas.export import main, schema_outputs

ROOT = Path(__file__).parent.parent


def test_generated_files_up_to_date():
    stale = [str(p.relative_to(ROOT)) for p, text in schema_outputs(ROOT).items()
             if not p.exists() or p.read_text(encoding="utf-8") != text]
    assert not stale, f"regenerate with `uv run reprocrowd-schemas export`: {stale}"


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
