"""Tests for 3-phase parallel map-reduce and backmatter stripping in the descriptive check."""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from reprocrowd import config, descriptive
from reprocrowd.config import LlmProfile, Settings, settings
from reprocrowd.errors import ApiError
from reprocrowd.package import Package
from reprocrowd.schemas import json_schema
from reprocrowd.schemas.common import LlmCall
from reprocrowd.schemas.descriptive import Descriptive


def _make_call(call_id: str, output_obj: Any, *, schema: str | None = None, profile: str = "fake", model: str = "fake-m") -> LlmCall:
    text = output_obj if isinstance(output_obj, str) else json.dumps(output_obj)
    return LlmCall(
        id=call_id,
        task="descriptive",
        profile=profile,
        argv=["fake-llm"],
        model=model,
        model_used="fake-m-2026",
        effort="high",
        template="default",
        instructions="",
        prompt="",
        output=text,
        output_format="text",
        output_schema=schema,
        started_at=datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc),
        duration_ms=15,
        exit_code=0,
    )


def _create_multi_analysis_pkg(client, tmp_path: Path, n_analyses: int = 11, *, with_backmatter: bool = False):
    folder = tmp_path / f"mr-pkg-{n_analyses}"
    r = client.post("/v1/packages", json={"path": str(folder), "track": "original_code"})
    assert r.status_code == 201, r.text
    pkg_id = r.json()["id"]
    p = f"/v1/packages/{pkg_id}"

    method_sents = [
        "We averaged two readings for each session before fitting every regression model."
    ] + [
        f"Model {i + 1} predicted outcome y{i + 1} from predictor x{i + 1} using linear regression."
        for i in range(n_analyses)
    ]
    backmatter = ""
    if with_backmatter:
        refs = " ".join(f"Reference entry {i}: Smith et al. (2020) Journal of Testing." for i in range(60))
        backmatter = (
            f'<sec id="s-refs"><title>References</title><p>{refs}</p></sec>'
            '<sec id="s-ack"><title>Acknowledgments</title><p>We thank colleagues for feedback.</p></sec>'
            '<sec id="s-fund"><title>Funding</title><p>Funded by Grant 12345.</p></sec>'
            '<sec id="s-coi"><title>Conflicts of interest</title><p>None declared.</p></sec>'
            '<sec id="s-eth"><title>Ethics statement</title><p>Approved by IRB 99.</p></sec>'
            '<sec id="s-data"><title>Data availability</title><p>Available upon request.</p></sec>'
        )

    jats = tmp_path / f"paper_{n_analyses}.jats.xml"
    jats.write_text(
        "<article><front><article-meta><title-group><article-title>Map-Reduce Test Study</article-title></title-group></article-meta></front>"
        f"<body><sec id='s1'><title>Methods</title><p>{' '.join(method_sents)}</p></sec>"
        f"<sec id='s2'><title>Results</title><p>All {n_analyses} models converged cleanly.</p></sec>"
        f"{backmatter}</body></article>",
        encoding="utf-8",
    )
    ft = client.post(p + "/fulltexts", json={"path": str(jats)})
    assert ft.status_code == 201, ft.text
    ex = client.post(p + "/extractions", json={"method": "parse", "fulltext": ft.json()["name"]})
    assert ex.status_code == 201, ex.text
    ex_name = ex.json()["name"]

    script_lines = [
        "# Upstream shared derivation and data correction",
        "session_score <- pmax(reading_one, reading_two, na.rm = TRUE)  # takes max instead of mean",
        "df$age[df$id == 42] <- 31  # hard-coded fix for logging typo",
    ]
    for i in range(n_analyses):
        script_lines.append(f"fit_{i + 1} <- lm(y{i + 1} ~ x{i + 1} + session_score, data = df)")
    script_lines.append("extra_subgroup_model <- lm(y1 ~ x1 + z_unreported, data = subset(df, group == 'B'))")
    script = tmp_path / f"analysis_{n_analyses}.R"
    script.write_text("\n".join(script_lines) + "\n", encoding="utf-8")
    inp = client.post(p + "/inputs", json={"path": str(script), "role": "code"})
    assert inp.status_code == 201, inp.text
    script_rel = inp.json()[0]["path"]
    return Package(pkg_id, folder), p, ex_name, script_rel, script_lines


def _paper_quote(ex_name: str, idx: int) -> dict[str, Any]:
    # sec1.p1.s1 is the shared scoring sentence; Model k (0-based idx) is sec1.p1.s{idx+2}.
    return {
        "extraction": ex_name,
        "passage": f"sec1.p1.s{idx + 2}",
        "quote": f"Model {idx + 1} predicted outcome y{idx + 1} from predictor x{idx + 1} using linear regression.",
    }


def _inventory_payload(ex_name: str, n: int) -> dict[str, Any]:
    return {
        "reported_analyses": [
            {
                "title": f"Model {i + 1}",
                "paper_description": f"Linear regression of y{i + 1} on x{i + 1}.",
                "paper_evidence": [_paper_quote(ex_name, i)],
            }
            for i in range(n)
        ]
    }


def _batch_analysis(ex_name: str, script_rel: str, script_lines: list[str], idx: int, *, found: bool = True, extra_dims: list[dict] | None = None, line_offset: int = 0) -> dict[str, Any]:
    line_no = 4 + idx  # 1-based line in script_lines
    line_txt = script_lines[line_no - 1]
    if not found:
        return {
            "inventory_index": idx,
            "title": f"Model {idx + 1}",
            "paper_description": f"Linear regression of y{idx + 1} on x{idx + 1}.",
            "found_in_code": False,
            "summary": "No implementation found.",
            "dimensions": [],
            "paper_evidence": [_paper_quote(ex_name, idx)],
            "code_evidence": [],
        }
    dims = [
        {
            "dimension": "test",
            "status": "consistent",
            "paper_says": "Linear regression.",
            "code_does": "Fits linear model.",
            "paper_evidence": [],
            "code_evidence": [],
        },
        *(extra_dims or []),
    ]
    return {
        "inventory_index": idx,
        "title": f"Model {idx + 1}",
        "paper_description": f"Linear regression of y{idx + 1} on x{idx + 1}.",
        "found_in_code": True,
        "summary": f"Model {idx + 1} matches linear regression specification.",
        "dimensions": dims,
        "paper_evidence": [_paper_quote(ex_name, idx)],
        "code_evidence": [{"path": script_rel, "line_start": line_no + line_offset, "line_end": line_no + line_offset, "quote": line_txt}],
    }


def test_phase2_true_concurrency_and_prompt_cache_prefix(client, tmp_path, monkeypatch):
    """Phase 1 sends paper only; Phase 2 fans out balanced batches + extras concurrently with identical cache prefix."""
    pkg, _, ex_name, script_rel, script_lines = _create_multi_analysis_pkg(client, tmp_path, n_analyses=11)
    ctx = descriptive.build_context(pkg)
    expected_prefix = f"## PACKAGE MATERIALS (PAPER AND AUTHOR SCRIPTS)\n\n{ctx.text}\n\n---"

    # 11 analyses -> 3 balanced batches (4, 4, 3) + 1 extras worker = 4 concurrent Phase-2 workers.
    barrier = threading.Barrier(4, timeout=5.0)
    lock = threading.Lock()
    counter = 0
    phase1_prompts: list[str] = []
    phase2_prompts: list[tuple[str, str]] = []
    batch_sizes_seen: list[int] = []

    def fake_run(p, task, prompt_text, *, schema=None, **kwargs):
        nonlocal counter
        with lock:
            counter += 1
            cid = f"descriptive-call-{counter:02d}"
        if schema == descriptive.INVENTORY_LLM_OUTPUT_SCHEMA:
            phase1_prompts.append(prompt_text)
            return _make_call(cid, _inventory_payload(ex_name, 11), schema=schema)

        # Prove true concurrent execution of all 4 Phase-2 workers!
        barrier.wait()
        with lock:
            phase2_prompts.append((schema or "", prompt_text))

        if schema == descriptive.BATCH_LLM_OUTPUT_SCHEMA:
            import re

            assigned = [int(m) for m in re.findall(r"`inventory_index:\s*(\d+)`", prompt_text)]
            with lock:
                batch_sizes_seen.append(len(assigned))
            return _make_call(
                cid,
                {"reported_analyses": [_batch_analysis(ex_name, script_rel, script_lines, i) for i in assigned]},
                schema=schema,
            )
        if schema == descriptive.EXTRAS_LLM_OUTPUT_SCHEMA:
            return _make_call(
                cid,
                {
                    "summary": "All eleven models are implemented consistently.",
                    "shared_differences": [],
                    "data_corrections": [],
                    "code_only": [],
                },
                schema=schema,
            )
        raise AssertionError(f"Unexpected schema {schema}")

    monkeypatch.setattr(descriptive.llm, "run", fake_run)
    desc, created, _ = descriptive.generate(pkg)
    assert created is True

    # Phase 1 received ONLY the paper (zero author scripts — methodological blinding!).
    assert len(phase1_prompts) == 1
    assert "### Script:" not in phase1_prompts[0]
    assert "session_score <- pmax" not in phase1_prompts[0]
    assert "Model 1 predicted outcome y1" in phase1_prompts[0]

    # Balanced batches: 11 -> [4, 4, 3]
    assert sorted(batch_sizes_seen) == [3, 4, 4]

    # Prompt-cache prefix identity across ALL Phase-2 workers (3 batches + 1 extras).
    assert len(phase2_prompts) == 4
    for schema_name, ptext in phase2_prompts:
        assert ptext.startswith(expected_prefix), f"{schema_name} did not begin with the exact shared static prefix"

    # Exact Phase-1 order & D01..D11 numbering preserved.
    assert [a.id for a in desc.reported_analyses] == [f"D{i:02d}" for i in range(1, 12)]
    assert [a.title for a in desc.reported_analyses] == [f"Model {i}" for i in range(1, 12)]
    assert desc.counts == {"consistent": 11, "differs": 0, "not_found_in_code": 0, "unclear": 0}
    assert desc.coverage.complete is True
    assert desc.provenance.llm_call_id == "descriptive-call-01"
    assert len(desc.provenance.sub_call_ids) == 4
    assert len(set(desc.provenance.sub_call_ids)) == 4
    Draft202012Validator(json_schema("descriptive")).validate(desc.model_dump(mode="json"))


def test_map_reduce_shared_differences_dedup_grounding_repair_and_redaction(client, tmp_path, monkeypatch):
    """Shared differences map inventory indices -> D-IDs, deduplicate overlapping local dims while keeping distinct
    local diffs, repair offset citations, ground code_only/data_corrections, and redact withheld code lines."""
    pkg, _, ex_name, script_rel, script_lines = _create_multi_analysis_pkg(client, tmp_path, n_analyses=6)
    leaked_line = script_lines[1]  # >= 30 chars
    assert len(" ".join(leaked_line.split())) >= 30

    call_n = 0
    lock = threading.Lock()

    def fake_run(p, task, prompt_text, *, schema=None, **kwargs):
        nonlocal call_n
        with lock:
            call_n += 1
            cid = f"mr-shared-{call_n:02d}"
        if schema == descriptive.INVENTORY_LLM_OUTPUT_SCHEMA:
            return _make_call(cid, _inventory_payload(ex_name, 6), schema=schema)
        if schema == descriptive.BATCH_LLM_OUTPUT_SCHEMA:
            import re

            assigned = [int(m) for m in re.findall(r"`inventory_index:\s*(\d+)`", prompt_text)]
            rows = []
            for idx in assigned:
                if idx == 0:
                    # Batch ALSO flags upstream transformation diff on L2 + has a wrong line_start that repairs!
                    rows.append(_batch_analysis(
                        ex_name, script_rel, script_lines, idx, line_offset=2,
                        extra_dims=[{
                            "dimension": "transformation",
                            "status": "differs",
                            "paper_says": "Averages two readings.",
                            "code_does": f"Runs {leaked_line} instead of averaging.",
                            "paper_evidence": [{"extraction": ex_name, "passage": "sec1.p1.s1", "quote": "We averaged two readings for each session"}],
                            "code_evidence": [{"path": script_rel, "line_start": 2, "line_end": 2, "quote": leaked_line}],
                        }],
                    ))
                elif idx == 2:
                    # Affected by shared diff #1 AND has its own distinct local discrepancy on variable!
                    rows.append(_batch_analysis(
                        ex_name, script_rel, script_lines, idx,
                        extra_dims=[
                            {
                                "dimension": "transformation",
                                "status": "differs",
                                "paper_says": "Averages two readings.",
                                "code_does": "Takes the maximum reading.",
                                "paper_evidence": [{"extraction": ex_name, "passage": "sec1.p1.s1", "quote": "We averaged two readings for each session"}],
                                "code_evidence": [{"path": script_rel, "line_start": 2, "line_end": 2, "quote": leaked_line}],
                            },
                            {
                                "dimension": "variable",
                                "status": "differs",
                                "paper_says": "Includes only x3.",
                                "code_does": "Also enters session_score in model 3.",
                                "paper_evidence": [_paper_quote(ex_name, idx)],
                                "code_evidence": [{"path": script_rel, "line_start": 4 + idx, "line_end": 4 + idx, "quote": script_lines[3 + idx]}],
                            },
                        ],
                    ))
                elif idx == 5:
                    rows.append(_batch_analysis(ex_name, script_rel, script_lines, idx, found=False))
                else:
                    rows.append(_batch_analysis(ex_name, script_rel, script_lines, idx))
            return _make_call(cid, {"reported_analyses": rows}, schema=schema)
        if schema == descriptive.EXTRAS_LLM_OUTPUT_SCHEMA:
            return _make_call(
                cid,
                {
                    "summary": f"Upstream scoring differs because code executes {leaked_line} for three models.",
                    "shared_differences": [
                        {
                            "id": 1,
                            "dimension": "transformation",
                            # Includes index 5 (not_found_in_code), which Phase 3 filters out while keeping [0, 1, 2]!
                            "affected_inventory_indices": [0, 1, 2, 5],
                            "paper_says": "Session score is the average of two readings.",
                            "code_does": f"Computes maximum via {leaked_line}.",
                            "paper_evidence": [{"extraction": ex_name, "passage": "sec1.p1.s1", "quote": "We averaged two readings for each session"}],
                            "code_evidence": [{"path": script_rel, "line_start": 2, "line_end": 2, "quote": leaked_line}],
                        }
                    ],
                    "data_corrections": [
                        {
                            "description": "Replaces one participant age value to correct a logging typo.",
                            "question": "Was the corrected age used in all reported models?",
                            "code_evidence": [{"path": script_rel, "line_start": 3, "line_end": 3, "quote": script_lines[2]}],
                        }
                    ],
                    "code_only": [
                        {
                            "title": "Unreported subgroup B model",
                            "kind": "variant",
                            "dimension": "sample",
                            "description": "Fits an extra subgroup regression with z_unreported.",
                            "code_evidence": [{"path": script_rel, "line_start": len(script_lines), "line_end": len(script_lines), "quote": script_lines[-1]}],
                        }
                    ],
                },
                schema=schema,
            )
        raise AssertionError(schema)

    monkeypatch.setattr(descriptive.llm, "run", fake_run)
    desc, _, _ = descriptive.generate(pkg)

    # Validate against both Python model and exported JSON Schema
    dumped = desc.model_dump(mode="json")
    Descriptive.model_validate(dumped)
    Draft202012Validator(json_schema("descriptive")).validate(dumped)

    assert desc.schema_version == "1.6"
    assert desc.coverage.complete is True
    assert desc.coverage.repaired_citations == 1  # Model 1's offset line was repaired
    assert desc.basis.code_quotes == "withheld"

    # Shared difference #1 linked to D01, D02, D03 (D06 filtered out since not_found_in_code)
    assert len(desc.shared_differences) == 1
    sd = desc.shared_differences[0]
    assert sd.id == 1 and sd.affected_analyses == ["D01", "D02", "D03"]
    assert [a.shared_difference_ids for a in desc.reported_analyses] == [[1], [1], [1], [], [], []]

    # Overlapping local transformation dim was deduplicated on D01 and D03, while D03 kept its local variable diff!
    assert desc.reported_analyses[0].status == "consistent"
    assert [d.dimension for d in desc.reported_analyses[0].dimensions] == ["test"]
    assert desc.reported_analyses[2].status == "differs"
    assert desc.reported_analyses[2].differing_dimensions == ["variable"]
    assert desc.reported_analyses[5].status == "not_found_in_code"
    assert desc.counts == {"consistent": 4, "differs": 1, "not_found_in_code": 1, "unclear": 0, "shared_differences": 1}

    # Code-only and data corrections preserved
    assert len(desc.code_only) == 1 and desc.code_only[0].id == "C01"
    assert len(desc.data_corrections) == 1

    # Withheld code redaction: leaked line never appears anywhere in descriptive.json and every stored code quote is None
    raw_saved = (pkg.root / "descriptive.json").read_text(encoding="utf-8")
    assert leaked_line not in raw_saved
    assert "[code not shown]" in desc.summary
    assert "[code not shown]" in sd.code_does
    all_code_evs = [
        ev
        for item in [*desc.reported_analyses, *(d for r in desc.reported_analyses for d in r.dimensions), *desc.shared_differences, *desc.code_only, *desc.data_corrections]
        for ev in item.code_evidence
    ]
    assert all_code_evs and all(ev.quote is None and ev.verbatim for ev in all_code_evs)


def test_single_call_fallback_for_custom_prompt_or_single_worker(client, tmp_path, monkeypatch):
    """Setting descriptive_max_workers=1 OR supplying a custom prompt falls back cleanly to single-call mode."""
    pkg, _, ex_name, script_rel, script_lines = _create_multi_analysis_pkg(client, tmp_path, n_analyses=2)
    schemas_called: list[str | None] = []

    def fake_run(p, task, prompt_text, *, schema=None, template=None, **kwargs):
        schemas_called.append(schema)
        out = {
            "summary": "Single-call summary.",
            "reported_analyses": [
                {k: v for k, v in _batch_analysis(ex_name, script_rel, script_lines, 0).items() if k != "inventory_index"}
            ],
            "shared_differences": [],
            "data_corrections": [],
            "code_only": [],
        }
        call = _make_call(f"single-{len(schemas_called)}", out, schema=schema)
        return call.model_copy(update={"template": template or "default"})

    monkeypatch.setattr(descriptive.llm, "run", fake_run)

    # 1. Custom prompt template forces single-call even when max_workers == 6.
    monkeypatch.setattr(settings(), "descriptive_max_workers", 6)
    custom_tpl = "Custom descriptive check.\n$schema\n$context"
    pv_custom = descriptive.preview(pkg, prompt=custom_tpl)[0]
    assert "Execution mode: 3-phase parallel map-reduce" not in pv_custom
    d_custom, _, _ = descriptive.generate(pkg, prompt=custom_tpl)
    assert schemas_called == [descriptive.LLM_OUTPUT_SCHEMA]
    assert d_custom.provenance.template == "custom"
    assert d_custom.provenance.sub_call_ids == []

    # 2. descriptive_max_workers == 1 forces single-call with default prompt.
    schemas_called.clear()
    monkeypatch.setattr(settings(), "descriptive_max_workers", 1)
    pv_single = descriptive.preview(pkg)[0]
    assert "Execution mode: 3-phase parallel map-reduce" not in pv_single
    d_single, _, _ = descriptive.generate(pkg)
    assert schemas_called == [descriptive.LLM_OUTPUT_SCHEMA]
    assert d_single.provenance.template == "default"
    assert d_single.provenance.sub_call_ids == []

    # 3. Default max_workers > 1 preview shows map-reduce header.
    monkeypatch.setattr(settings(), "descriptive_max_workers", 6)
    pv_mr = descriptive.preview(pkg)[0]
    assert "Execution mode: 3-phase parallel map-reduce (up to 6 workers)" in pv_mr


def test_per_batch_retry_recovery_and_partial_preservation(client, tmp_path, monkeypatch):
    """A single batch returning invalid JSON/schema is retried once; persistent failure preserves surviving batches."""
    pkg, _, ex_name, script_rel, script_lines = _create_multi_analysis_pkg(client, tmp_path, n_analyses=6)

    # Case A: Batch 2 fails with invalid JSON on attempt 1, succeeds on attempt 2 -> full complete result.
    batch_attempts: dict[tuple[int, ...], int] = {}
    lock = threading.Lock()
    seq = 0

    def fake_transient(p, task, prompt_text, *, schema=None, **kwargs):
        nonlocal seq
        with lock:
            seq += 1
            cid = f"retry-ok-{seq:02d}"
        if schema == descriptive.INVENTORY_LLM_OUTPUT_SCHEMA:
            return _make_call(cid, _inventory_payload(ex_name, 6), schema=schema)
        if schema == descriptive.BATCH_LLM_OUTPUT_SCHEMA:
            import re

            assigned = tuple(int(m) for m in re.findall(r"`inventory_index:\s*(\d+)`", prompt_text))
            with lock:
                batch_attempts[assigned] = batch_attempts.get(assigned, 0) + 1
                attempt = batch_attempts[assigned]
            if assigned == (3, 4, 5) and attempt == 1:
                return _make_call(cid, "not valid json at all", schema=schema)
            return _make_call(
                cid,
                {"reported_analyses": [_batch_analysis(ex_name, script_rel, script_lines, i) for i in assigned]},
                schema=schema,
            )
        return _make_call(cid, {"summary": "Recovered cleanly.", "shared_differences": [], "data_corrections": [], "code_only": []}, schema=schema)

    monkeypatch.setattr(descriptive.llm, "run", fake_transient)
    d_ok, _, _ = descriptive.generate(pkg)
    assert batch_attempts == {(0, 1, 2): 1, (3, 4, 5): 2}
    assert d_ok.coverage.complete is True
    assert len(d_ok.reported_analyses) == 6
    assert len(d_ok.provenance.sub_call_ids) == 4  # batch1 + batch2(attempt1) + batch2(attempt2) + extras

    # Case B: Batch 2 fails schema on BOTH attempts -> Batch 1 & Extras survive with coverage.dropped!
    batch_attempts.clear()

    def fake_persistent(p, task, prompt_text, *, schema=None, **kwargs):
        nonlocal seq
        with lock:
            seq += 1
            cid = f"retry-fail-{seq:02d}"
        if schema == descriptive.INVENTORY_LLM_OUTPUT_SCHEMA:
            return _make_call(cid, _inventory_payload(ex_name, 6), schema=schema)
        if schema == descriptive.BATCH_LLM_OUTPUT_SCHEMA:
            import re

            assigned = tuple(int(m) for m in re.findall(r"`inventory_index:\s*(\d+)`", prompt_text))
            with lock:
                batch_attempts[assigned] = batch_attempts.get(assigned, 0) + 1
            if assigned == (3, 4, 5):
                return _make_call(cid, {"unexpected_bad_root": True}, schema=schema)
            return _make_call(
                cid,
                {"reported_analyses": [_batch_analysis(ex_name, script_rel, script_lines, i) for i in assigned]},
                schema=schema,
            )
        return _make_call(
            cid,
            {
                "summary": "Should be replaced due to dropped batch.",
                "shared_differences": [],
                "data_corrections": [],
                "code_only": [{
                    "title": "Extra model",
                    "kind": "variant",
                    "dimension": "sample",
                    "description": "Extra subgroup fit.",
                    "code_evidence": [{"path": script_rel, "line_start": len(script_lines), "line_end": len(script_lines), "quote": script_lines[-1]}],
                }],
            },
            schema=schema,
        )

    monkeypatch.setattr(descriptive.llm, "run", fake_persistent)
    d_part, _, _ = descriptive.generate(pkg)
    assert batch_attempts == {(0, 1, 2): 1, (3, 4, 5): 2}
    assert [a.title for a in d_part.reported_analyses] == ["Model 1", "Model 2", "Model 3"]
    assert [a.id for a in d_part.reported_analyses] == ["D01", "D02", "D03"]
    assert len(d_part.code_only) == 1
    assert d_part.coverage.complete is False
    assert any("analyses 4–6" in note and "retry" in note for note in d_part.coverage.dropped)
    assert d_part.summary == "Only verified findings are shown."
    Draft202012Validator(json_schema("descriptive")).validate(d_part.model_dump(mode="json"))

    # Case C: Extras fails twice while batches succeed -> analyses survive with coverage warning.
    def fake_extras_fail(p, task, prompt_text, *, schema=None, **kwargs):
        nonlocal seq
        with lock:
            seq += 1
            cid = f"extras-fail-{seq:02d}"
        if schema == descriptive.INVENTORY_LLM_OUTPUT_SCHEMA:
            return _make_call(cid, _inventory_payload(ex_name, 3), schema=schema)
        if schema == descriptive.BATCH_LLM_OUTPUT_SCHEMA:
            import re

            assigned = [int(m) for m in re.findall(r"`inventory_index:\s*(\d+)`", prompt_text)]
            rows = [_batch_analysis(ex_name, script_rel, script_lines, i) for i in assigned]
            # Also verify PR #327's repeated-dimension merge works inside Phase-2 batches.
            if assigned and assigned[0] == 0:
                rows[0]["dimensions"].append({
                    "dimension": "test",
                    "status": "differs",
                    "paper_says": "Linear regression.",
                    "code_does": "Uses another test.",
                    "paper_evidence": [_paper_quote(ex_name, 0)],
                    "code_evidence": [{"path": script_rel, "line_start": 4, "line_end": 4, "quote": script_lines[3]}],
                })
            return _make_call(cid, {"reported_analyses": rows}, schema=schema)
        return _make_call(cid, "broken extras json", schema=schema)

    monkeypatch.setattr(descriptive.llm, "run", fake_extras_fail)
    d_no_ex, _, _ = descriptive.generate(pkg)
    assert len(d_no_ex.reported_analyses) == 3
    assert d_no_ex.reported_analyses[0].status == "differs"
    assert d_no_ex.coverage.complete is False
    assert any("Repeated dimension checks omitted · 1" in note for note in d_no_ex.coverage.dropped)
    assert any("Cross-cutting pass" in note for note in d_no_ex.coverage.dropped)


def test_empty_and_tiny_inventory_contextvar_and_cancellation(client, tmp_path, monkeypatch):
    """0-analysis skips batches; <=4 runs 1 batch + 1 extras; config.using propagates into threads; cancel aborts."""
    pkg, _, ex_name, script_rel, script_lines = _create_multi_analysis_pkg(client, tmp_path, n_analyses=3)
    schemas_seen: list[str | None] = []
    lock = threading.Lock()

    # 1. Empty inventory (0 analyses) -> skips analysis batches, only runs extras worker (2 calls total).
    def fake_empty(p, task, prompt_text, *, schema=None, **kwargs):
        with lock:
            schemas_seen.append(schema)
            cid = f"empty-{len(schemas_seen)}"
        if schema == descriptive.INVENTORY_LLM_OUTPUT_SCHEMA:
            return _make_call(cid, {"reported_analyses": []}, schema=schema)
        return _make_call(
            cid,
            {
                "summary": "Only unreported script activity was found.",
                "shared_differences": [],
                "data_corrections": [],
                "code_only": [{
                    "title": "Extra model",
                    "kind": "analysis",
                    "dimension": "test",
                    "description": "Standalone analysis in code.",
                    "code_evidence": [{"path": script_rel, "line_start": len(script_lines), "line_end": len(script_lines), "quote": script_lines[-1]}],
                }],
            },
            schema=schema,
        )

    monkeypatch.setattr(descriptive.llm, "run", fake_empty)
    d_empty, _, _ = descriptive.generate(pkg)
    assert schemas_seen == [descriptive.INVENTORY_LLM_OUTPUT_SCHEMA, descriptive.EXTRAS_LLM_OUTPUT_SCHEMA]
    assert d_empty.reported_analyses == [] and len(d_empty.code_only) == 1
    assert d_empty.coverage.complete is True

    # 2. Tiny inventory (3 analyses <= 4) + config.using ContextVar propagation into worker threads!
    schemas_seen.clear()
    worker_profile_seen: list[str] = []
    custom_cfg = Settings(
        llm_default_profile="ctx-profile",
        llm_profiles={
            "ctx-profile": LlmProfile(argv=["fake", "--model", "{model}", "--effort", "{effort}"], model="m", effort="low"),
        },
        descriptive_max_workers=4,
    )

    def fake_tiny(p, task, prompt_text, *, schema=None, **kwargs):
        with lock:
            schemas_seen.append(schema)
            worker_profile_seen.append(config.settings().llm_default_profile)
            cid = f"tiny-{len(schemas_seen)}"
        if schema == descriptive.INVENTORY_LLM_OUTPUT_SCHEMA:
            return _make_call(cid, _inventory_payload(ex_name, 3), schema=schema)
        if schema == descriptive.BATCH_LLM_OUTPUT_SCHEMA:
            return _make_call(
                cid,
                {"reported_analyses": [_batch_analysis(ex_name, script_rel, script_lines, i) for i in range(3)]},
                schema=schema,
            )
        return _make_call(cid, {"summary": "Three analyses consistent.", "shared_differences": [], "data_corrections": [], "code_only": []}, schema=schema)

    monkeypatch.setattr(descriptive.llm, "run", fake_tiny)
    with config.using(custom_cfg):
        d_tiny, _, _ = descriptive.generate(pkg)
    assert len(schemas_seen) == 3
    assert schemas_seen[0] == descriptive.INVENTORY_LLM_OUTPUT_SCHEMA
    assert set(schemas_seen[1:]) == {descriptive.BATCH_LLM_OUTPUT_SCHEMA, descriptive.EXTRAS_LLM_OUTPUT_SCHEMA}
    assert worker_profile_seen == ["ctx-profile", "ctx-profile", "ctx-profile"]
    assert len(d_tiny.reported_analyses) == 3

    # 3. Cancellation aborts cleanly without writing descriptive.json.
    (pkg.root / "descriptive.json").unlink(missing_ok=True)
    cancel_ev = threading.Event()

    def fake_cancel(p, task, prompt_text, *, schema=None, cancel=None, **kwargs):
        if schema == descriptive.INVENTORY_LLM_OUTPUT_SCHEMA:
            cancel_ev.set()
            return _make_call("cancel-inv", _inventory_payload(ex_name, 3), schema=schema)
        assert cancel is not None and cancel.is_set()
        raise ApiError(409, "llm_call_cancelled", "The LLM call was cancelled.")

    monkeypatch.setattr(descriptive.llm, "run", fake_cancel)
    with pytest.raises(ApiError) as exc_info:
        descriptive.generate(pkg, cancel=cancel_ev)
    assert exc_info.value.code == "llm_call_cancelled"
    assert not (pkg.root / "descriptive.json").exists()


def test_backmatter_sections_stripped_without_marking_paper_incomplete(client, tmp_path):
    """Structured extractions skip _BACKMATTER_RE sections cleanly without setting paper_complete=False."""
    pkg, p, ex_name, _, _ = _create_multi_analysis_pkg(client, tmp_path, n_analyses=2, with_backmatter=True)

    # Even with a tight budget where Methods+Results fit ONLY because References/Backmatter were stripped,
    # paper_complete must stay True!
    ctx = descriptive.build_context(pkg, descriptive.budgets(paper=1_500))
    assert ctx.coverage.paper_complete is True
    assert ctx.coverage.complete is True
    assert "Model 1 predicted outcome y1" in ctx.sent_paper_text
    assert "All 2 models converged cleanly." in ctx.sent_paper_text
    for stripped in ("Reference entry 0", "We thank colleagues", "Grant 12345", "None declared", "IRB 99", "Available upon request"):
        assert stripped not in ctx.sent_paper_text
        assert stripped not in ctx.paper_only_context
        assert stripped not in ctx.text
    # Backmatter passages are not citeable in sent_passages
    assert not any("Reference entry" in txt for txt in ctx.sent_passages.values())

    # Preview also omits backmatter and reports complete paper coverage
    pv = client.post(p + "/descriptive:preview", json={"paper_budget": 1_500})
    assert pv.status_code == 200, pv.text
    assert "(1, complete)" in pv.json()["prompt"]
    assert "Reference entry 0" not in pv.json()["prompt"]

    # Degenerate fallback: an extraction containing ONLY a backmatter section still keeps it so paper text is non-empty.
    folder2 = tmp_path / "only-backmatter"
    pkg2_id = client.post("/v1/packages", json={"path": str(folder2), "track": "original_code"}).json()["id"]
    p2 = f"/v1/packages/{pkg2_id}"
    bm_jats = tmp_path / "only_bm.jats.xml"
    bm_jats.write_text(
        "<article><front><article-meta><title-group><article-title>Only Backmatter</article-title></title-group></article-meta></front>"
        "<body><sec id='s1'><title>Declarations</title><p>All analyses used linear models.</p></sec></body></article>",
        encoding="utf-8",
    )
    ft2 = client.post(p2 + "/fulltexts", json={"path": str(bm_jats)}).json()["name"]
    assert client.post(p2 + "/extractions", json={"method": "parse", "fulltext": ft2}).status_code == 201
    sc2 = tmp_path / "m.R"
    sc2.write_text("lm(y ~ x)\n")
    assert client.post(p2 + "/inputs", json={"path": str(sc2), "role": "code"}).status_code == 201
    ctx2 = descriptive.build_context(Package(pkg2_id, folder2))
    assert "All analyses used linear models." in ctx2.sent_paper_text
    assert ctx2.coverage.paper_complete is True
