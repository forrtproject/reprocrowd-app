"""Fast target extraction: deterministic table rows, cache-friendly prefix, and parallel section chunking."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path

import pytest

from reprocrowd import ApiError, Workspace, curation, llm, recipes
from reprocrowd.config import LlmProfile
from reprocrowd.extractions import Scope, listing_with_ids
from reprocrowd.recipes import extract
from reprocrowd.schemas.common import LlmCall, LlmCallRecord, now
from reprocrowd.schemas.document import Document
from reprocrowd.schemas.manifest import ExtractionMeta
from test_library import _no_user_file, ready, settings, ws  # noqa: F401


def _large_doc(*, sections: int = 5, chars_per_section: int = 4200, with_backmatter: bool = True,
               with_tables: bool = True) -> Document:
    secs = []
    for i in range(1, sections + 1):
        pad = f" Finding {i} sentence text. " * (chars_per_section // 25)
        mention = " See Table 1 for details." if (with_tables and i in (2, 3)) else ""
        secs.append({
            "id": f"sec{i}",
            "title": f"Study {i} Results",
            "level": 1,
            "paragraphs": [{"id": f"sec{i}.p1", "sentences": [
                {"id": f"sec{i}.p1.s1", "text": f"Mean for study {i} was {10 + i}.25.{mention}"},
                {"id": f"sec{i}.p1.s2", "text": pad.strip()},
            ]}],
        })
    if with_backmatter:
        ref_idx = sections + 1
        secs.append({
            "id": f"sec{ref_idx}",
            "title": "References",
            "level": 1,
            "paragraphs": [{"id": f"sec{ref_idx}.p1", "sentences": [
                {"id": f"sec{ref_idx}.p1.s1", "text": "Author (2020). Some cited work. " * 200},
            ]}],
        })
        ack_idx = sections + 2
        secs.append({
            "id": f"sec{ack_idx}",
            "title": "Acknowledgments",
            "level": 1,
            "paragraphs": [{"id": f"sec{ack_idx}.p1", "sentences": [
                {"id": f"sec{ack_idx}.p1.s1", "text": "Supported by grant 12345. " * 100},
            ]}],
        })
    tables = []
    figures = []
    if with_tables:
        tables = [
            {"id": "tab1", "label": "Table 1", "section": None,
             "caption": [{"id": "tab1.s1", "text": "Summary statistics across conditions."}],
             "rows": [["Condition", "Mean", "SD"], ["Control", "12.34", "2.10"], ["Treatment", "15.67", "1.95"]]},
            {"id": "tab2", "label": "Table 2", "section": None,
             "caption": [{"id": "tab2.s1", "text": "Unreferenced supplemental table."}],
             "rows": [["Metric", "Value"], ["R2", "0.42"]]},
        ]
        figures = [
            {"id": "fig1", "label": "Figure 1", "section": "sec2",
             "caption": [{"id": "fig1.s1", "text": "Trajectory over time."}]},
        ]
    return Document.model_validate({
        "title": "Large Multi-Study Paper",
        "source": {"method": "parse", "fulltexts": ["ft-large"]},
        "sections": secs,
        "figures": figures,
        "tables": tables,
    })


def _make_call(root: Path, task: str, prompt_text: str, out: str, *, profile_name: str | None = None,
               recipe=None, model: str | None = None) -> LlmCall:
    cid, folder = llm._new_call_folder(root, task)
    (folder / "prompt.txt").write_text(prompt_text, encoding="utf-8")
    (folder / "stdout.txt").write_text(out, encoding="utf-8")
    (folder / "stderr.txt").write_text("", encoding="utf-8")
    call = LlmCall(id=cid, task=task, profile=profile_name or "fake", argv=["fake"], model=model or "m",
                   effort="low", recipe=recipe, prompt=prompt_text, output=out, output_format="text",
                   started_at=now(), duration_ms=10, exit_code=0)
    (folder / "call.json").write_text(LlmCallRecord(**dict(call)).model_dump_json(), encoding="utf-8")
    return call


def test_compact_targets_recipe_has_document_first_and_resolves_table_rows(ws, tmp_path, monkeypatch):
    recipe = recipes.default("targets")
    assert recipe.name == "targets/windy-russet-thicket"
    assert recipe.derived_from == "targets/linen-lantern"
    assert recipe.prompt.index("$document") < recipe.prompt.index("Guidelines:") < recipe.prompt.index("$schema")
    assert 'Set "expected" to null' in recipe.prompt

    pkg = ready(ws, tmp_path / "pkg")
    extraction, = pkg.extractions()
    # Model returns expected=None for tab1 (no re-typed rows!), plus a typo'd table for a second check
    monkeypatch.setattr(llm, "output_json", lambda call: {"targets": [
        {"type": "number", "description": "Mean A", "expected": "512.40", "refs": ["sec3.p1.s1"]},
        {"type": "table", "description": "Group means", "expected": None, "refs": ["tab1"]},
    ]})
    run = pkg.extract_targets(extraction.name)
    assert run.rejected == []
    by_type = {e.base.type: e.base for e in run.entries}
    assert by_type["table"].expected == [["Group", "M"], ["A", "512.40"], ["B", "498.10"]]

    # Even if the model supplies corrupted rows, doc.tables[tab1].rows wins deterministically.
    monkeypatch.setattr(llm, "output_json", lambda call: {"targets": [
        {"type": "table", "description": "Group means", "expected": [["WRONG", "999"]], "refs": ["tab1"]},
    ]})
    run2 = pkg.extract_targets(extraction.name)
    assert run2.entries[0].base.expected == [["Group", "M"], ["A", "512.40"], ["B", "498.10"]]


def test_compact_targets_keeps_model_rows_when_doc_table_has_no_rows(tmp_path):
    doc = Document.model_validate({
        "title": "Empty Table Paper",
        "source": {"method": "parse", "fulltexts": ["ft-x"]},
        "sections": [{"id": "sec1", "title": "Results", "level": 1,
                      "paragraphs": [{"id": "sec1.p1", "sentences": [{"id": "sec1.p1.s1", "text": "See Table 1."}]}]}],
        "tables": [{"id": "tab1", "label": "Table 1", "section": "sec1",
                    "caption": [{"id": "tab1.s1", "text": "Empty extracted table."}], "rows": []}],
    })
    index = doc.index()
    cand = extract._candidate("targets", {"type": "table", "description": "T1", "expected": [["A", "1"]], "refs": ["tab1"]},
                              "ex-x", index, set(index), resolve_tables=True)
    assert cand.errors == [] and cand.item.expected == [["A", "1"]]


def test_published_recipes_remain_single_call_and_include_tables(ws, tmp_path, monkeypatch):
    # Published targets/linen-lantern stays single-call even on a large document!
    large = _large_doc(sections=5, chars_per_section=4200, with_backmatter=True, with_tables=True)
    calls = 0

    def fake_run_outside(root, task, prompt_text, *, profile_name, instructions, template=None, recipe=None,
                         schema=None, model=None, cancel=None):
        nonlocal calls
        calls += 1
        return _make_call(Path(root), task, prompt_text, json.dumps({"targets": [
            {"type": "number", "description": "Mean 1", "expected": "11.25", "refs": ["sec1.p1.s1"]},
        ]}), profile_name=profile_name, recipe=recipe, model=model)

    monkeypatch.setattr(llm, "run_outside", fake_run_outside)
    out_dir = tmp_path / "pub"
    out_dir.mkdir()
    res = extract.extract(recipes.RECIPES["targets/linen-lantern"], large, "ex-large", calls=out_dir)
    assert calls == 1 and res.chunks == () and res.chunk_calls == ()

    # Published actions recipes keep table cell grids (with_tables=True); new default actions recipe omits them!
    pkg = ready(ws, tmp_path / "pkg")
    extraction, = pkg.extractions()
    cur = curation.Curation(pkg._pkg, "actions")
    for pub_name in ("actions/mossy-lantern", "actions/foggy-linen-hare"):
        pub_prompt = cur.render_prompt(extraction.name, Scope(), instructions="", prompt=None, recipe=pub_name)
        assert "A\t512.40" in pub_prompt and "B\t498.10" in pub_prompt
    default_act = recipes.default("actions")
    assert default_act.derived_from == "actions/foggy-linen-hare"
    assert default_act.prompt.index("$document") < default_act.prompt.index("Guidelines:") < default_act.prompt.index("$schema")
    new_prompt = cur.render_prompt(extraction.name, Scope(), instructions="", prompt=None)
    assert "[tab1]" in new_prompt and "Group means." in new_prompt
    assert "A\t512.40" not in new_prompt and "B\t498.10" not in new_prompt


def test_chunk_scopes_partitions_large_docs_and_skips_backmatter():
    doc = _large_doc(sections=5, chars_per_section=4200, with_backmatter=True, with_tables=True)
    scopes = extract.chunk_scopes(doc)
    assert scopes is not None and 2 <= len(scopes) <= extract.CHUNK_MAX_WORKERS
    all_sections = [s for sc in scopes for s in sc.sections]
    assert all_sections == ["sec1", "sec2", "sec3", "sec4", "sec5"]
    # References (sec6) and Acknowledgments (sec7) are skipped
    assert "sec6" not in all_sections and "sec7" not in all_sections
    # Unreferenced orphan table (tab2) is placed in an items scope
    assert "tab2" in [i for sc in scopes for i in sc.items]

    # Small document stays single-call
    small = _large_doc(sections=4, chars_per_section=500)
    assert extract.chunk_scopes(small) is None

    # Few sections (< 3) stays single-call even if long
    few = _large_doc(sections=2, chars_per_section=9000, with_tables=False)
    assert extract.chunk_scopes(few) is None


def test_parallel_chunked_extraction_runs_concurrently_merges_and_deduplicates(tmp_path, monkeypatch):
    doc = _large_doc(sections=5, chars_per_section=4200, with_backmatter=True, with_tables=True)
    active = 0
    max_active = 0
    lock = threading.Lock()
    prompts_seen: list[str] = []

    def fake_run_outside(root, task, prompt_text, *, profile_name, instructions, template=None, recipe=None,
                         schema=None, model=None, cancel=None):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            prompts_seen.append(prompt_text)
        time.sleep(0.08)
        with lock:
            active -= 1
        # Emit targets for whatever sections/tables appear in this chunk's prompt
        targets = []
        for i in range(1, 6):
            if f"[sec{i}.p1.s1]" in prompt_text:
                targets.append({"type": "number", "description": f"Mean study {i}", "expected": f"{10 + i}.25", "refs": [f"sec{i}.p1.s1"]})
        if "[tab1]" in prompt_text:
            # Both chunks mentioning Table 1 emit it with expected=None; merger must deduplicate to 1 table with deterministic rows!
            targets.append({"type": "table", "description": "Summary stats", "expected": None, "refs": ["tab1"]})
        if "[tab2]" in prompt_text:
            targets.append({"type": "table", "description": "Supplemental", "expected": None, "refs": ["tab2"]})
        if "[fig1]" in prompt_text:
            targets.append({"type": "figure", "description": "Trajectory", "expected": None, "refs": ["fig1"]})
        return _make_call(Path(root), task, prompt_text, json.dumps({"targets": targets}),
                          profile_name=profile_name, recipe=recipe, model=model)

    monkeypatch.setattr(llm, "run_outside", fake_run_outside)
    out_dir = tmp_path / "exp"
    out_dir.mkdir()
    res = extract.extract(recipes.default("targets"), doc, "ex-large", calls=out_dir)

    assert len(res.chunk_calls) >= 2
    assert max_active >= 2  # actually ran concurrently!
    # Every chunk call was recorded cleanly under llm-calls/, and chunk 0's call.output was NOT overwritten with merged output!
    recorded = sorted(p.name for p in (out_dir / "llm-calls").iterdir())
    assert recorded == sorted(c.id for c in res.chunk_calls)
    chunk0_stdout = (out_dir / "llm-calls" / res.chunk_calls[0].id / "stdout.txt").read_text(encoding="utf-8")
    assert res.call.output == chunk0_stdout
    # Deterministic document-order merge: sec1..sec5 numbers, fig1, tab1 (deduped!), tab2
    refs_order = [tuple(i.refs) for i in res.items]
    assert refs_order == [("sec1.p1.s1",), ("sec2.p1.s1",), ("sec3.p1.s1",), ("sec4.p1.s1",), ("sec5.p1.s1",),
                          ("fig1",), ("tab1",), ("tab2",)]
    # Table rows were filled deterministically from doc.tables
    by_ref = {i.refs[0]: i for i in res.items}
    assert by_ref["tab1"].expected == [["Condition", "Mean", "SD"], ["Control", "12.34", "2.10"], ["Treatment", "15.67", "1.95"]]
    assert by_ref["tab2"].expected == [["Metric", "Value"], ["R2", "0.42"]]
    # References & Acknowledgments were never sent to the model
    assert all("Some cited work" not in p and "grant 12345" not in p for p in prompts_seen)

    # A small scope or a custom template stays single-call even on a large document
    prompts_seen.clear()
    res_scoped = extract.extract(recipes.default("targets"), doc, "ex-large", calls=out_dir, scope=Scope(sections=["sec1"]))
    assert res_scoped.chunk_calls == () and len(prompts_seen) == 1
    prompts_seen.clear()
    res_custom = extract.extract(recipes.default("targets"), doc, "ex-large", calls=out_dir,
                                 template="Custom RESULTS:\n$document\n$schema")
    assert res_custom.chunk_calls == () and len(prompts_seen) == 1


@pytest.mark.parametrize("scope", [
    Scope(sections=["sec1", "sec2", "sec3", "sec5"]),
    Scope(sections=["sec1", "sec2", "sec4"], items=["sec5.p1.s1", "sec5.p1.s2", "tab2", "fig1.s1"]),
    Scope(sections=["sec2", "sec3", "sec4", "sec6"], items=["tab1"]),
])
def test_a_large_scope_is_read_in_chunks_that_show_exactly_it(tmp_path, monkeypatch, scope):
    doc = _large_doc(sections=5, chars_per_section=6000, with_backmatter=True, with_tables=True)
    assert extract.chunk_scopes(doc, Scope(sections=["sec1"])) is None
    shown = []

    def fake_run_outside(root, task, prompt_text, *, profile_name, instructions, template=None, recipe=None,
                         schema=None, model=None, cancel=None):
        shown.append(prompt_text)
        return _make_call(Path(root), task, prompt_text, json.dumps({"targets": []}), profile_name=profile_name, recipe=recipe, model=model)

    monkeypatch.setattr(llm, "run_outside", fake_run_outside)
    res = extract.extract(recipes.default("targets"), doc, "ex-large", calls=tmp_path, scope=scope)
    assert len(res.chunks) == len(shown) >= 2
    assert {i for ch in res.chunks for i in ch.shown.passages} == listing_with_ids(doc, scope)[1]
    assert {ch.shown.record()["selected_by"] for ch in res.chunks} == {"request"}


def test_chunk_dedup_preserves_distinct_same_value_items_in_one_sentence(tmp_path, monkeypatch):
    doc = _large_doc(sections=5, chars_per_section=4200, with_backmatter=False, with_tables=True)

    def fake_run_outside(root, task, prompt_text, *, profile_name, instructions, template=None, recipe=None,
                         schema=None, model=None, cancel=None):
        targets = []
        if "[sec1.p1.s1]" in prompt_text:
            # Two distinct groups with identical n = 32 in the exact same sentence (must NEVER collide!)
            targets.append({"type": "number", "description": "Sample size in control group", "expected": "32", "unit": "participants", "refs": ["sec1.p1.s1"]})
            targets.append({"type": "number", "description": "Sample size in treatment group", "expected": "32", "unit": "participants", "refs": ["sec1.p1.s1"]})
            # Even two items with identical key within the SAME chunk are never collapsed against each other.
            targets.append({"type": "number", "description": "Duplicate within chunk", "expected": "5", "refs": ["sec1.p1.s1"]})
            targets.append({"type": "number", "description": "Duplicate within chunk", "expected": "5", "refs": ["sec1.p1.s1"]})
        if "[tab1]" in prompt_text:
            targets.append({"type": "table", "description": "Summary table", "expected": None, "refs": ["tab1"]})
        return _make_call(Path(root), task, prompt_text, json.dumps({"targets": targets}),
                          profile_name=profile_name, recipe=recipe, model=model)

    monkeypatch.setattr(llm, "run_outside", fake_run_outside)
    out_dir = tmp_path / "dedup"
    out_dir.mkdir()
    res = extract.extract(recipes.default("targets"), doc, "ex-large", calls=out_dir)
    n32 = [i for i in res.items if i.type == "number" and i.expected == "32"]
    assert {i.description for i in n32} == {"Sample size in control group", "Sample size in treatment group"}
    same_chunk_dups = [i for i in res.items if i.description == "Duplicate within chunk"]
    assert len(same_chunk_dups) == 2
    # Cross-chunk shared Table 1 is still deduplicated to 1.
    assert len([i for i in res.items if i.type == "table"]) == 1


def test_chunk_failure_raises_originating_non_cancel_error(tmp_path, monkeypatch):
    doc = _large_doc(sections=5, chars_per_section=4200, with_backmatter=False, with_tables=False)

    def fake_run_outside(root, task, prompt_text, *, profile_name, instructions, template=None, recipe=None,
                         schema=None, model=None, cancel=None):
        if "[sec1.p1.s1]" in prompt_text:
            # Chunk 0 waits for sibling failure to trigger cancel, then raises llm_call_cancelled.
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and (cancel is None or not cancel.is_set()):
                time.sleep(0.01)
            raise ApiError(409, "llm_call_cancelled", "Cancelled because sibling failed.")
        # Later chunk raises the originating upstream failure.
        time.sleep(0.05)
        raise ApiError(502, "llm_call_failed", "Originating chunk failure")

    monkeypatch.setattr(llm, "run_outside", fake_run_outside)
    out_dir = tmp_path / "err"
    out_dir.mkdir()
    with pytest.raises(ApiError) as exc_info:
        extract.extract(recipes.default("targets"), doc, "ex-large", calls=out_dir)
    assert exc_info.value.code == "llm_call_failed"
    assert "Originating chunk failure" in exc_info.value.message


def test_chunked_package_extraction_records_per_chunk_runs_scopes_and_origins(ws, tmp_path, monkeypatch):
    pkg = ready(ws, tmp_path / "pkg")
    doc = _large_doc(sections=5, chars_per_section=4200, with_backmatter=True, with_tables=True)
    with pkg._pkg.edit() as m:
        pkg._pkg.write_json(m, "ex-large", "extractions/ex-large.json", doc, schema="document",
                            meta=ExtractionMeta(added_at=now(), method="parse", fulltexts=["ft-large"]))

    def fake_run(p, task, prompt_text, *, profile_name, instructions, template=None, recipe=None,
                 read_files=False, schema=None, model=None, cwd=None, cancel=None, **kw):
        targets = []
        for i in range(1, 6):
            if f"[sec{i}.p1.s1]" in prompt_text:
                targets.append({"type": "number", "description": f"Mean study {i}", "expected": f"{10 + i}.25", "refs": [f"sec{i}.p1.s1"]})
        if "[tab1]" in prompt_text:
            targets.append({"type": "table", "description": "Summary stats", "expected": None, "refs": ["tab1"]})
        if "[tab2]" in prompt_text:
            targets.append({"type": "table", "description": "Supplemental", "expected": None, "refs": ["tab2"]})
        return _make_call(p.root, task, prompt_text, json.dumps({"targets": targets}),
                          profile_name=profile_name, recipe=recipe, model=model)

    monkeypatch.setattr(llm, "run", fake_run)
    first_run = pkg.extract_targets("ex-large")
    saved = curation.Curation(pkg._pkg, "targets").load()
    assert len(saved.llm_runs) >= 2
    assert saved.llm_runs[0].id == first_run.id
    # Every chunk run keeps its exact unmodified call record matching llm-calls/<id>/stdout.txt and exact chunk scope.
    for run in saved.llm_runs:
        disk_out = (pkg.path / "llm-calls" / run.call.id / "stdout.txt").read_text(encoding="utf-8")
        assert run.call.output == disk_out
        sc = run.request["scope"]
        assert sc["sections"] or sc["items"]  # never falsely empty/whole_document!
        shown = run.request["shown"]
        assert shown["chunk"] == {"number": saved.llm_runs.index(run) + 1, "of": len(saved.llm_runs)} and shown["selected_by"] == "whole_document"
        text, ids = listing_with_ids(doc, Scope(**sc), exclude_backmatter=True)
        assert text in run.call.prompt and set(shown["passages"]) == ids
        assert shown["sha256"] == f"sha256:{hashlib.sha256(text.encode()).hexdigest()}" and shown["characters"] == len(text) and shown["table_cells"] is True
    # Every target was assigned a unique sequential ID across chunks without duplicates.
    all_targets = pkg.targets()
    assert len(all_targets) == 7  # 5 study means + tab1 (deduped) + tab2

    # Freezing records per-target chunk run & call origins and honest per-chunk scopes (with skipped backmatter in not_shown!).
    frozen = pkg.freeze_targets()
    assert frozen.selection is not None
    assert len(frozen.selection.extraction_runs) == len(saved.llm_runs)
    assert all(not r.whole_document for r in frozen.selection.extraction_runs)
    # Skipped backmatter sections sec6 (References) & sec7 (Acknowledgments) appear in not_shown of every chunk run!
    for er in frozen.selection.extraction_runs:
        not_shown_ids = {p.id for p in (er.not_shown or [])}
        assert {"sec6", "sec7"} <= not_shown_ids
    origins_by_id = {o.id: o for o in frozen.origins}
    run_by_id = {r.id: r for r in saved.llm_runs}
    for run in saved.llm_runs:
        for entry in run.entries:
            origin = origins_by_id[entry.base.id]
            assert origin.run == run.id and origin.llm_call == run.call.id
            assert origin.llm_call == run_by_id[origin.run].call.id
    assert pkg.validate().valid
