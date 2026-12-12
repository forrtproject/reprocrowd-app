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
