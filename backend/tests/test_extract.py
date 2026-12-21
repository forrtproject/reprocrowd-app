"""Extraction apart from saving (issue #269): a recipe run on a document outside any package writes no targets or actions.

The scenario model cites sec3.p1.s1, sec3.p1.s2 and tab1 for targets.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from reprocrowd import ApiError, Workspace, curation, recipes
from reprocrowd.config import LlmProfile
from reprocrowd.extractions import Scope
from reprocrowd.recipes import extract
from reprocrowd.schemas.document import Document
from test_library import _no_user_file, ready, settings, ws  # noqa: F401  (fixtures)

OUTSIDE = "but not in the text supplied for this request"


@pytest.fixture
def paper(ws, tmp_path):
    """A package with a parsed paper, and the path of its extraction."""
    pkg = ready(ws, tmp_path / "pkg")
    extraction, = pkg.extractions()
    return pkg, pkg.path / extraction.path


def test_an_extraction_outside_a_package_writes_only_its_call(ws, paper, tmp_path):
    pkg, doc_path = paper
    before = sorted(p.relative_to(pkg.path) for p in pkg.path.rglob("*"))
    result = ws.extract(doc_path, tmp_path / "experiment")  # the default recipe for targets

    assert [i.refs for i in result.items] == [["sec3.p1.s1"], ["sec3.p1.s2"], ["tab1"]] and result.rejected == []
    assert result.recipe.name == recipes.DEFAULTS["targets"] and result.answer["targets"]
    assert result.call.recipe == recipes.default("targets").use() and result.call.workspace is None
    folder = tmp_path / "experiment" / "llm-calls" / result.call.id
    assert sorted(p.name for p in folder.iterdir()) == ["call.json", "prompt.txt", "stderr.txt", "stdout.txt"]
    assert json.loads((folder / "call.json").read_text())["recipe"]["name"] == recipes.DEFAULTS["targets"]
    assert sorted(p.relative_to(pkg.path) for p in pkg.path.rglob("*")) == before  # no target, no run, no call record
    assert pkg.targets() == []

    # The prompt is the one a run in the package would send.
    name = doc_path.name.removesuffix(".json")
    with_pkg = curation.Curation(pkg._pkg, "targets").render_prompt(name, Scope(), instructions="", prompt=None)
    assert (folder / "prompt.txt").read_text(encoding="utf-8") == with_pkg == result.call.prompt


def test_the_model_answers_the_same_way_in_a_package(ws, paper, tmp_path):
    pkg, doc_path = paper
    name = doc_path.name.removesuffix(".json")
    outside = ws.extract(doc_path, tmp_path / "experiment")
    run = pkg.extract_targets(name)
    assert [[(r.extraction, r.id) for r in e.base.refs] for e in run.entries] == [[(name, r) for r in i.refs] for i in outside.items]
    assert [e.base.description for e in run.entries] == [i.description for i in outside.items]


def test_citations_outside_the_shown_text_are_rejected_without_a_package(ws, paper, tmp_path):
    _, doc_path = paper
    doc = Document.model_validate_json(doc_path.read_bytes())
    result = ws.extract(doc, tmp_path / "experiment", name="ex-x", items=["sec3.p1.s1"])
    assert [i.refs for i in result.items] == [["sec3.p1.s1"]]
    assert [r.errors for r in result.rejected] == [[f"refs: 'sec3.p1.s2' is in ex-x {OUTSIDE}"], [f"refs: 'tab1' is in ex-x {OUTSIDE}"]]


def test_the_cli_starts_in_an_empty_folder_that_is_removed_afterwards(tmp_path, paper):
    """It gets the prompt and nothing else of the caller's: not the experiment folder, not the paper."""
    _, doc_path = paper
    script = ("import json, os, sys; sys.stdin.read(); "
              "print(json.dumps({'cwd': os.getcwd(), 'pwd': os.environ.get('PWD'), 'files': os.listdir('.')}), file=sys.stderr); "
              "print(json.dumps({'targets': []}))")
    cfg = settings(tmp_path).model_copy(update={"llm_profiles": {"probe": LlmProfile(
        argv=[sys.executable, "-c", script, "--model", "{model}", "--effort", "{effort}"], model="m", effort="low", timeout_s=30)},
        "llm_default_profile": "probe"})
    out = tmp_path / "experiment"
    (out / "answers").mkdir(parents=True)  # e.g. an answer key next to the calls
    result = Workspace(cfg).extract(doc_path, out)
    seen = json.loads((out / "llm-calls" / result.call.id / "stderr.txt").read_text())
    cwd = Path(seen["cwd"]).resolve()
    assert seen["files"] == [] and Path(seen["pwd"]).resolve() == cwd  # resolved: macOS's temporary folder is behind a symlink
    assert not cwd.is_relative_to(out.resolve()) and not cwd.is_relative_to(doc_path.parent.resolve())
    assert not cwd.exists()
    assert result.candidates == []


def test_unknown_recipes_and_missing_context_are_refused(ws, paper, tmp_path):
    _, doc_path = paper
    with pytest.raises(ApiError) as e:
        ws.extract(doc_path, tmp_path / "experiment", recipe="targets/no-such-recipe")
    assert e.value.code == "unknown_recipe"
    with pytest.raises(ApiError) as e:  # an action prompt lists the package's inputs and targets
        ws.extract(doc_path, tmp_path / "experiment", recipe="actions/mossy-lantern")
    assert e.value.code == "request_invalid" and e.value.details == {"missing": ["inputs", "targets"]}
    assert not (tmp_path / "experiment" / "llm-calls").exists()  # refused before any call


def test_actions_get_their_context_from_the_caller(ws, paper, tmp_path):
    _, doc_path = paper
    context = {"inputs": "- in-data: inputs/data.csv [data]", "targets": "- T001 (number): Mean A"}
    result = ws.extract(doc_path, tmp_path / "experiment", recipe="actions/mossy-lantern", context=context)
    assert context["inputs"] in result.call.prompt and context["targets"] in result.call.prompt
    assert result.items and all(isinstance(i, extract.ITEMS["actions"]) for i in result.items)
