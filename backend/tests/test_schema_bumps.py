"""A schema's shape changes only with a version bump; frozen copies are written once (issue #245, point 1)."""
from __future__ import annotations

import dataclasses
import json
import shutil
from pathlib import Path

import pytest

from reprocrowd.schemas import SCHEMAS
from reprocrowd.schemas.export import FROZEN, frozen_path, main, substance, version_problems

BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture
def root(tmp_path):
    """A backend root whose frozen copies are this checkout's."""
    shutil.copytree(BACKEND / FROZEN, tmp_path / FROZEN)
    return tmp_path


def edit_frozen(root: Path, name: str, change) -> None:
    path = frozen_path(root, name)
    schema = json.loads(path.read_text(encoding="utf-8"))
    change(schema)
    path.write_text(json.dumps(schema), encoding="utf-8")


def test_the_committed_schemas_match_their_frozen_versions():
    assert version_problems(BACKEND, write=False) == []


def test_a_new_field_without_a_bump_is_refused(root):
    edit_frozen(root, "targets", lambda s: s["properties"].pop("schema_version"))
    [problem] = version_problems(root, write=False)
    assert problem.startswith("targets 1.0: the shape changed without a version bump; bump the model's schema_version")
    assert version_problems(root, write=True) == [problem]  # export refuses too, and leaves the frozen copy alone
    assert "schema_version" not in json.loads(frozen_path(root, "targets").read_text())["properties"]


def test_a_prompt_format_is_bumped_in_the_registry(root):
    edit_frozen(root, "target-llm-output", lambda s: s["required"].append("extra"))
    [problem] = version_problems(root, write=False)
    assert "bump its version in SCHEMAS" in problem


def test_wording_definition_names_and_field_order_are_not_substance(root):
    def reword(s):
        s["title"] = "something else"
        s["description"] = "reworded"
        s["required"] = list(reversed(s["required"]))
        defs = s["$defs"]
        old = next(iter(defs))
        defs["Renamed"] = defs.pop(old)
        text = json.dumps(s).replace(f'"#/$defs/{old}"', '"#/$defs/Renamed"')
        s.clear()
        s.update(json.loads(text))

    edit_frozen(root, "comparison", reword)
    assert version_problems(root, write=False) == []


def test_field_names_called_title_or_description_are_substance():
    schema = {"type": "object", "properties": {"title": {"type": "string"}}}
    assert substance(schema) != substance({"type": "object", "properties": {}})


def test_self_referring_definitions_are_compared_without_recursing_forever():
    tree = {"$defs": {"Node": {"type": "object", "properties": {"children": {"type": "array", "items": {"$ref": "#/$defs/Node"}}}}},
            "$ref": "#/$defs/Node"}
    renamed = json.loads(json.dumps(tree).replace("Node", "Section"))
    assert substance(tree) == substance(renamed)


def test_a_bump_adds_a_frozen_copy_and_keeps_the_old_one(root, monkeypatch, capsys):
    old = frozen_path(root, "target-llm-output")
    before = old.read_bytes()
    monkeypatch.setitem(SCHEMAS, "target-llm-output", dataclasses.replace(SCHEMAS["target-llm-output"], prompt_version="2"))
    assert version_problems(root, write=False) == ["target-llm-output 2: no frozen copy yet; run export"]
    (root / "schemas").mkdir(exist_ok=True)
    assert main(["export", str(root)]) == 0
    assert frozen_path(root, "target-llm-output").name == "2.schema.json" and frozen_path(root, "target-llm-output").exists()
    assert old.read_bytes() == before
    assert main(["check", str(root)]) == 0


def test_check_fails_on_a_missing_frozen_copy(root, capsys):
    frozen_path(root, "comparison").unlink()
    assert main(["export", str(root)]) == 0  # the current schemas themselves are written too
    frozen_path(root, "comparison").unlink()
    assert main(["check", str(root)]) == 1
    assert "comparison 1.0: no frozen copy yet; run export" in capsys.readouterr().err
