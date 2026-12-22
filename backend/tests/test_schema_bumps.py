"""A schema's shape changes only with a version bump; frozen copies are written once (issue #245, point 1)."""
from __future__ import annotations

import dataclasses
import json
import shutil
from pathlib import Path

import pytest

from reprocrowd.schemas import SCHEMAS, json_schema_text
from reprocrowd.schemas.export import FROZEN, _canonical, frozen_path, main, substance, version_problems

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


def test_a_new_field_without_a_bump_is_refused(root):
    edit_frozen(root, "targets", lambda s: s["properties"].pop("schema_version"))
    [problem] = version_problems(root, write=False)
    assert problem.startswith("targets 1.3: the shape changed without a version bump; bump the model's schema_version")
    assert version_problems(root, write=True) == [problem]  # export refuses too, and leaves the frozen copy alone
    assert "schema_version" not in json.loads(frozen_path(root, "targets").read_text())["properties"]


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


@pytest.fixture
def fresh_schema_texts():
    """json_schema_text caches by name; a test that changes SCHEMAS needs texts made from the changed entries."""
    json_schema_text.cache_clear()
    yield
    json_schema_text.cache_clear()


def test_a_bump_adds_a_frozen_copy_and_keeps_the_old_one(root, monkeypatch, fresh_schema_texts):
    old = frozen_path(root, "target-llm-output")
    before = old.read_bytes()
    monkeypatch.setitem(SCHEMAS, "target-llm-output", dataclasses.replace(SCHEMAS["target-llm-output"], prompt_version="2"))
    json_schema_text.cache_clear()
    assert version_problems(root, write=False) == ["target-llm-output 2: no frozen copy yet; run export"]
    (root / "schemas").mkdir(exist_ok=True)
    assert main(["export", str(root)]) == 0
    new = frozen_path(root, "target-llm-output")
    assert new.name == "2.schema.json" and "prompt format 2" in json.loads(new.read_text())["title"]
    assert old.read_bytes() == before
    assert main(["check", str(root)]) == 0


def test_check_fails_on_a_missing_frozen_copy(root, capsys):
    frozen_path(root, "comparison").unlink()
    assert main(["export", str(root)]) == 0  # the current schemas themselves are written too
    frozen_path(root, "comparison").unlink()
    assert main(["check", str(root)]) == 1
    assert "comparison 1.4: no frozen copy yet; run export" in capsys.readouterr().err


def test_the_manifest_is_bumped_by_its_own_version_field(root):
    edit_frozen(root, "datapackage", lambda s: s["properties"].pop("name"))
    [problem] = version_problems(root, write=False)
    assert "bump reprocrowd.version (PackageMeta)" in problem
