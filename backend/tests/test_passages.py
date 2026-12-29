"""Selecting what each extraction reads: what is always kept, what a bad selection does, the follow-up and the record."""
from __future__ import annotations

import json
import shutil

import pytest

from reprocrowd import config, curation, llm, passages, recipes
from reprocrowd.errors import ApiError
from reprocrowd.extractions import Scope, listing_with_ids
from reprocrowd.recipes import extract as extract_module
from reprocrowd.schemas.common import now
from reprocrowd.schemas.document import Document
from reprocrowd.schemas.manifest import ExtractionMeta
from test_fast_targets import _make_call
from test_library import _no_user_file, ready, ws  # noqa: F401

PAD = "Plain words without any figures in them. " * 60


def paper(pad: str = PAD) -> Document:
    def sec(i, title, level=1, *paragraphs):
        return {"id": f"sec{i}", "title": title, "level": level,
                "paragraphs": [{"id": f"sec{i}.p{k}", "sentences": [{"id": f"sec{i}.p{k}.s1", "text": t}]} for k, t in enumerate(paragraphs, 1)]}

    def table(i, section, rows):
        return {"id": f"tab{i}", "label": f"Table {i}", "section": section, "caption": [{"id": f"tab{i}.s1", "text": "Some values."}], "rows": rows}

    return Document.model_validate({
        "title": "A paper", "source": {"method": "parse", "format": "jats", "fulltexts": ["ft-x"]},
        "sections": [
            sec(1, "Abstract", 1, "Group A was slower, by 14.3 ms."),
            sec(2, "1. Introduction", 1, pad, "Smith (2019) found an effect of 0.31 in 40 people."),
            sec(3, "2. Methods", 1),
            sec(4, "Participants", 2, "We tested 120 adults."),
            sec(5, "The task", 2, pad),
            sec(6, "3. Results", 1, "The mean was 512.4 ms.", pad),
            sec(7, "Discussion", 1, pad, "The effect was 14.3 ms (d = 0.42).", "Studies 1 and 2 of 2019 agree, see Table 1 [3, 4]."),
            sec(8, "References", 1, "Smith 2019. 12.5."),
        ],
        "tables": [table(1, "sec6", [["Group", "M"], ["A", "512.4"]]), table(2, "sec4", [["Site", "N"], ["X", "60"]]), table(3, "sec7", [["Term", "Meaning"], ["a", "b"]])],
        "figures": [{"id": "fig1", "label": "Figure 1", "section": "sec7", "caption": [{"id": "fig1.s1", "text": "A sketch."}]}],
    })


def chosen(doc, targets=(), actions=()):
    left = [{"task": t, "id": i, "reason": "background"} for t, ids in (("targets", targets), ("actions", actions)) for i in ids]
    return passages.apply(doc, passages.PassageSelection(extraction="ex", sha256="h", recipe="r", call="c1", left_out=left))


def left(out, task):
    return [x["id"] for x in out.selected[task].left_out]


def test_each_extraction_gets_its_own_passages():
    doc = paper()
    out = chosen(doc, targets=["sec2", "sec3", "sec7.p1"], actions=["sec2", "sec6"])
    shown = listing_with_ids(doc, out.scopes["targets"])[1]
    assert not any(i.startswith(("sec2", "sec4", "sec5", "sec7.p1", "sec8")) for i in shown)
    assert {"sec1.p1.s1", "sec6.p1.s1", "sec7.p2.s1", "tab1"} <= shown
    assert left(out, "targets") == ["sec2", "sec3", "sec7.p1"]
    assert out.selected["targets"].left_out[1] == {"id": "sec3", "title": "2. Methods", "reason": "background"}
    shown = listing_with_ids(doc, out.scopes["actions"])[1]
    assert {"sec4.p1.s1", "sec5.p1.s1", "sec7.p1.s1"} <= shown and "sec6.p1.s1" not in shown


def test_the_abstract_the_results_tables_and_the_methods_stay_whatever_the_model_says():
    doc = paper()
    out = chosen(doc, targets=["sec1", "sec6", "tab1", "tab2"], actions=["sec3", "sec4.p1", "sec5"])
    shown = listing_with_ids(doc, out.scopes["targets"])[1]
    assert {"sec1.p1.s1", "tab1"} <= shown and not any(i.startswith("sec6") for i in shown)
    assert left(out, "targets") == ["sec6.p1", "sec6.p2", "tab2"]  # not sec6: its table is shown
    assert out.scopes["actions"].empty() and left(out, "actions") == []


def test_what_was_left_out_but_prints_numbers(monkeypatch):
    doc = paper()
    out = chosen(doc, targets=["sec2", "sec7", "tab2", "tab3"])
    shown = listing_with_ids(doc, out.scopes["targets"])[1]
    scope, rest = passages._unread_numbers(doc, shown)
    assert scope.items == ["sec2.p2.s1", "sec7.p2.s1", "tab2"] and rest == []
    monkeypatch.setattr(passages, "FOLLOW_UP_CHARS", 60)
    scope, rest = passages._unread_numbers(doc, shown)
    assert scope.items == ["sec2.p2.s1"] and rest == ["sec7.p2", "tab2"]


@pytest.fixture()
def pkg(ws, tmp_path):
    handle = ready(ws, tmp_path / "pkg")
    with handle._pkg.edit() as m:
        handle._pkg.write_json(m, "ex-paper", "extractions/ex-paper.json", paper(PAD * 2), schema="document",
                               meta=ExtractionMeta(added_at=now(), method="parse", fulltexts=["ft-x"]))
    with config.using(ws.settings):
        yield handle._pkg


class Model:
    """Answers the selection and the extractions; ``prompts``: (recipe, prompt) of each call."""

    def __init__(self, selection, follow_up=None):
        self.selection, self.follow_up, self.prompts = selection, follow_up, []

    def __call__(self, pkg, task, prompt, *, recipe=None, profile_name=None, model=None, **_):
        self.prompts.append((recipe.name, prompt))
        if recipe.name.startswith("passages/"):
            out = self.selection
        elif "were set aside" in prompt:
            if isinstance(self.follow_up, Exception):
                raise self.follow_up
            out = json.dumps({"targets": self.follow_up or []})
        else:
            shown = [s for s in ("sec1.p1.s1", "sec6.p1.s1") if f"[{s}]" in prompt]
            out = json.dumps({"targets": [{"type": "number", "description": f"from {s}", "expected": "14.3", "refs": [s]} for s in shown]})
        name, profile = llm.profile(profile_name)
        return _make_call(pkg.root, task, prompt, out, profile_name=name, recipe=recipe, model=model or profile.model)

    def asked(self, kind):
        return [p for name, p in self.prompts if name.startswith(kind)]


def answer(targets=(), actions=()):
    return json.dumps({"targets": [{"id": i, "reason": "background"} for i in targets], "actions": [{"id": i, "reason": "background"} for i in actions]})


def extract(pkg, selected):
    cur = curation.Curation(pkg, "targets")
    result, sha256, warnings = passages.read(cur, "ex-paper", selected)
    cur._save_run(result, "ex-paper", result.scope, sha256, None)
    return cur.load().llm_runs, warnings


def test_the_selection_is_recorded_reused_and_followed_up(pkg, monkeypatch):
    late = {"type": "number", "description": "effect", "expected": "0.42", "refs": ["sec7.p2.s1"]}
    model = Model(answer(["sec2", "sec7"], ["sec2"]), [late, {**late, "description": "made up", "refs": ["sec6.p1.s1"]}])
    monkeypatch.setattr(llm, "run", model)
    selected = passages.select(pkg, "ex-paper")
    again = passages.select(pkg, "ex-paper")
    assert again == selected and len(model.asked("passages/")) == 1 and selected.warning is None
    record = json.loads(next(p for p in (pkg.root / "llm-calls").glob("*/call.json")).read_text())
    assert record["task"] == "targets" and record["recipe"] == recipes.default("passages").use().model_dump()

    runs, warnings = extract(pkg, selected)
    assert warnings == [] and [r.request["shown"]["selected_by"] for r in runs] == ["selection", "follow_up"]
    first, more = runs
    assert first.request["shown"]["selection"]["call"] == selected.selected["targets"].call
    assert [x["id"] for x in first.request["shown"]["selection"]["left_out"]] == ["sec2", "sec7"]
    assert more.request["shown"]["passages"] == ["sec2.p2.s1", "sec7.p2.s1"] and [e.base.expected for e in more.entries] == [0.42]
    assert "sec6.p1.s1" in more.rejected[0].errors[0]  # it wasn't shown that one
    assert "- from sec6.p1.s1: 14.3" in more.call.prompt


def test_a_selection_made_with_other_ai_settings_is_not_reused(pkg, monkeypatch):
    profiles = config.settings().llm_profiles
    first = profiles["fake"]
    monkeypatch.setitem(profiles, "same", first)
    monkeypatch.setitem(profiles, "other", first.model_copy(update={"model": "other-1"}))
    model = Model(answer(["sec2"]), [])
    monkeypatch.setattr(llm, "run", model)
    calls = [passages.select(pkg, "ex-paper", profile=name).selected["targets"].call for name in (None, "same", "other", "other", None)]
    assert calls[0] == calls[1] != calls[2] == calls[3] != calls[4] and len(model.asked("passages/")) == 3
    # One that came with an extraction made in another package has no call here, and stays.
    shutil.rmtree(pkg.root / "llm-calls")
    assert passages.select(pkg, "ex-paper", profile="other").selected["targets"].call == calls[4]


@pytest.mark.parametrize("recipe", [recipes.DEFAULTS["targets"], "targets/windy-russet-thicket", "targets/inland-slate-thistle"])
def test_every_target_recipe_reads_a_selection(pkg, monkeypatch, recipe):
    """Single-call and chunked, flat and grouped: a finding of the follow-up keeps its values, though its key is one the first answers use too."""
    grouped = recipes.RECIPES[recipe].schema.startswith("target-nested")

    def run(pkg, task, prompt, *, recipe=None, profile_name=None, model=None, **_):
        if recipe.name.startswith("passages/"):
            out = answer(["sec2", "sec7"])
        else:
            shown = [s for s in ("sec1.p1.s1", "sec6.p1.s1", "sec7.p2.s1") if f"[{s}]" in prompt]
            flat = [{"type": "number", "description": f"from {s}", "expected": "14.3", "refs": [s]} for s in shown]
            nested = [{"key": f"B{k}", "kind": "descriptive", "description": f"from {s}", "refs": [s], "numbers": [{"role": "point", "expected": "14.3"}]}
                      for k, s in enumerate(shown, 1)]
            out = json.dumps({"bundles": nested, "tables": None, "figures": None} if grouped else {"targets": flat})
        name, profile = llm.profile(profile_name)
        return _make_call(pkg.root, task, prompt, out, profile_name=name, recipe=recipe, model=model or profile.model)

    monkeypatch.setattr(llm, "run", run)
    cur = curation.Curation(pkg, "targets")
    result, sha256, warnings = passages.read(cur, "ex-paper", passages.select(pkg, "ex-paper"), recipe=recipe)
    cur._save_run(result, "ex-paper", result.scope, sha256, None)
    saved = cur.load()
    assert warnings == [] and saved.llm_runs[-1].request["shown"]["selected_by"] == "follow_up" and not any(r.rejected for r in saved.llm_runs)
    entries = [e.base for r in saved.llm_runs for e in r.entries]
    assert [t.refs[0].id for t in entries] == ["sec1.p1.s1", "sec6.p1.s1", "sec7.p2.s1"]
    if grouped:
        described = {b.id: b.description for b in saved.bundles}
        assert [described[t.bundle] for t in entries] == [f"from {t.refs[0].id}" for t in entries]


def test_a_failed_follow_up_keeps_the_first_results(pkg, monkeypatch):
    monkeypatch.setattr(llm, "run", Model(answer(["sec7"]), ApiError(502, "llm_call_failed", "overloaded")))
    runs, warnings = extract(pkg, passages.select(pkg, "ex-paper"))
    assert {r.request["shown"]["selected_by"] for r in runs} == {"selection"} and sum(len(r.entries) for r in runs) == 2 and "overloaded" in warnings[0]
    monkeypatch.setattr(llm, "run", Model("", ApiError(409, "llm_call_cancelled", "cancelled")))
    with pytest.raises(ApiError, match="cancelled"):
        extract(pkg, passages.select(pkg, "ex-paper"))


@pytest.mark.parametrize("bad", ["Sorry, no.", None])
def test_an_unusable_selection_means_the_whole_document(pkg, monkeypatch, bad):
    if bad is None:  # leaves the action extraction nothing: a paper without a methods section
        monkeypatch.setattr(passages, "_always_kept", lambda doc, task: set())
        bad = answer(actions=[f"sec{i}" for i in range(1, 8)])
    monkeypatch.setattr(llm, "run", Model(bad))
    selected = passages.select(pkg, "ex-paper")
    assert "read the whole document" in selected.warning and selected.scopes == {"targets": Scope(), "actions": Scope()}
    assert not pkg.path(passages.FILE).exists()  # asked again next time
    runs, _ = extract(pkg, selected)
    shown = runs[0].request["shown"]
    assert shown["selected_by"] == "fallback" and shown["selection"]["note"] and shown["selection"]["call"]
    assert {i for r in runs for i in r.request["shown"]["passages"]} == listing_with_ids(paper(), exclude_backmatter=True)[1]


def test_a_selection_is_not_used_for_other_text(pkg, monkeypatch):
    model = Model(answer(["sec2"]))
    monkeypatch.setattr(llm, "run", model)
    selected = passages.select(pkg, "ex-paper")
    doc = paper(PAD * 2)
    doc.sections[1].paragraphs[1].sentences[0].text = "Changed."
    with pkg.edit() as m:
        pkg.write_json(m, "ex-paper", "extractions/ex-paper.json", doc, schema="document",
                       meta=ExtractionMeta(added_at=now(), method="parse", fulltexts=["ft-x"]))
    with pytest.raises(ApiError, match="changed while"):
        extract(pkg, selected)
    passages.select(pkg, "ex-paper")
    assert len(model.asked("passages/")) == 2
