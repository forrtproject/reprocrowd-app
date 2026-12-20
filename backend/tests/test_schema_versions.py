"""Every schema has a kind, and every stored kind a version (issue #245)."""
from __future__ import annotations

import json
import tomllib
import typing
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

import reprocrowd
from reprocrowd import recipes
from reprocrowd.schemas import SCHEMAS, json_schema
from reprocrowd.schemas.common import LlmCall, LlmCallRecord
from reprocrowd.schemas.manifest import Manifest, PackageMeta

STORED = [n for n, e in SCHEMAS.items() if e.kind != "prompt"]
PROMPTS = [n for n, e in SCHEMAS.items() if e.kind == "prompt"]


def _version_field(name: str):
    entry = SCHEMAS[name]
    return PackageMeta.model_fields["version"] if entry.model is Manifest else entry.model.model_fields.get("schema_version")


@pytest.mark.parametrize("name", STORED)
def test_stored_files_carry_a_fixed_version_that_may_be_missing(name):
    field = _version_field(name)
    assert field is not None, f"{name}: a stored file needs a schema_version"
    assert typing.get_origin(field.annotation) is typing.Literal, f"{name}: the version is one fixed value per model"
    assert typing.get_args(field.annotation) == (SCHEMAS[name].version,)
    assert not field.is_required(), f"{name}: a file written before the field existed is at the first version"
    assert "schema_version" not in json_schema(name).get("required", [])


@pytest.mark.parametrize("name", PROMPTS)
def test_prompt_formats_are_versioned_in_the_registry_not_in_the_answer(name):
    entry = SCHEMAS[name]
    assert entry.prompt_version, f"{name}: a prompt format needs its version in SCHEMAS"
    assert "schema_version" not in entry.model.model_fields, f"{name}: the model shouldn't have to write a version"
    assert f"prompt format {entry.prompt_version}" in json_schema(name)["title"]


def test_only_prompt_formats_have_a_prompt_version():
    assert all(e.prompt_version is None for n, e in SCHEMAS.items() if e.kind != "prompt")


def test_new_packages_copy_the_package_and_prompt_schemas_only(tmp_path):
    from reprocrowd.package import init_package

    init_package(tmp_path / "p", "p", None)
    copied = {p.name.removesuffix(".schema.json") for p in (tmp_path / "p" / "schemas").iterdir()}
    assert copied == {n for n, e in SCHEMAS.items() if e.kind in ("package", "prompt")}
    assert "paper" not in copied and "automation" not in copied


def test_call_json_is_versioned_but_embedded_calls_are_not():
    call = LlmCall(id="targets-1", task="targets", profile="p", argv=["x"], model="m", effort="low", recipe=recipes.default("targets").use(), prompt="q",
                   output="a", started_at=datetime(2026, 1, 1, tzinfo=timezone.utc), duration_ms=1)
    record = LlmCallRecord(**dict(call))
    assert record.model_dump()["schema_version"] == "1.2"
    assert "schema_version" not in call.model_dump()


def test_a_call_names_its_recipe_or_its_template():
    use = recipes.default("targets").use()
    common = dict(id="x", profile="p", argv=["x"], model="m", effort="low", prompt="q", output="a",
                  started_at=datetime(2026, 1, 1, tzinfo=timezone.utc), duration_ms=1)
    assert LlmCall(task="targets", recipe=use, **common).template is None
    assert LlmCall(task="reconcile", template="custom", **common).recipe is None
    for bad in (dict(task="targets"), dict(task="actions", template="default"), dict(task="targets", recipe=use, template="default"),
                dict(task="interpretation"), dict(task="descriptive", recipe=use)):
        with pytest.raises(ValidationError, match="names its recipe"):
            LlmCall(**bad, **common)


def test_the_backend_states_one_version():
    """Packages and records name ``__version__``; the Release workflow checks the one in pyproject.toml."""
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["version"] == reprocrowd.__version__
