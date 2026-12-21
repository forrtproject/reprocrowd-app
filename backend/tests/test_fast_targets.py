"""Fast target extraction: deterministic table rows, cache-friendly prefix, and parallel section chunking."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from reprocrowd import Workspace, curation, llm, recipes
from reprocrowd.config import LlmProfile
from reprocrowd.extractions import Scope
from reprocrowd.recipes import extract
from reprocrowd.schemas.document import Document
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
        cid, folder = llm._new_call_folder(Path(root), task)
        out = json.dumps({"targets": targets})
        (folder / "prompt.txt").write_text(prompt_text, encoding="utf-8")
        (folder / "stdout.txt").write_text(out, encoding="utf-8")
        (folder / "stderr.txt").write_text("", encoding="utf-8")
        from reprocrowd.schemas.common import LlmCall, LlmCallRecord, now
        call = LlmCall(id=cid, task=task, profile=profile_name or "fake", argv=["fake"], model=model or "m",
                       effort="low", recipe=recipe, prompt=prompt_text, output=out, output_format="text",
                       started_at=now(), duration_ms=10, exit_code=0)
        (folder / "call.json").write_text(LlmCallRecord(**dict(call)).model_dump_json(), encoding="utf-8")
        return call

    monkeypatch.setattr(llm, "run_outside", fake_run_outside)
    out_dir = tmp_path / "exp"
    out_dir.mkdir()
    res = extract.extract(recipes.default("targets"), doc, "ex-large", calls=out_dir)

    assert len(res.chunk_calls) >= 2
    assert max_active >= 2  # actually ran concurrently!
    # Every chunk call was recorded cleanly under llm-calls/
    recorded = sorted(p.name for p in (out_dir / "llm-calls").iterdir())
    assert recorded == sorted(c.id for c in res.chunk_calls)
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

    # Explicit scope or custom template stays single-call even on a large document
    prompts_seen.clear()
    res_scoped = extract.extract(recipes.default("targets"), doc, "ex-large", calls=out_dir, scope=Scope(sections=["sec1"]))
    assert res_scoped.chunk_calls == () and len(prompts_seen) == 1
    prompts_seen.clear()
    res_custom = extract.extract(recipes.default("targets"), doc, "ex-large", calls=out_dir,
                                 template="Custom RESULTS:\n$document\n$schema")
    assert res_custom.chunk_calls == () and len(prompts_seen) == 1
