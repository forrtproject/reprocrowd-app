"""Tests for CLI isolation hygiene, AJV strictTypes schema normalization, backmatter stripping, and Claude usage accounting."""
from __future__ import annotations

import os
import hashlib
import json
import sys

import jsonschema

from reprocrowd import curation, extractions, grounding, llm, usage
from reprocrowd.config import LlmProfile, _default_profiles, isolate_argv, settings
from reprocrowd.errors import ApiError
from reprocrowd.package import Registry
from reprocrowd.recipes import default as default_recipe
from reprocrowd.recipes.extract import prompt as recipe_prompt
from reprocrowd.schemas import SCHEMAS
from reprocrowd.schemas.document import Document


def test_claude_isolate_argv_blocks_user_customizations_and_session_persistence():
    argv = isolate_argv(["claude", "-p", "--output-format", "json", "--model", "claude-opus-5-5", "--effort", "high"])
    assert argv[:4] == ["claude", "--setting-sources", "user", "--strict-mcp-config"]
    assert "--safe-mode" in argv
    assert "--disable-slash-commands" in argv
    assert "--no-session-persistence" in argv

    # Flags already supplied by the user are not duplicated.
    custom = isolate_argv(["claude", "-p", "--safe-mode", "--disable-slash-commands", "--no-session-persistence",
                           "--setting-sources", "local", "--strict-mcp-config"])
    assert custom.count("--safe-mode") == 1
    assert custom.count("--disable-slash-commands") == 1
    assert custom.count("--no-session-persistence") == 1
    assert custom.count("--setting-sources") == 1
    assert custom[custom.index("--setting-sources") + 1] == "local"

    # Non-print Claude commands do not get --no-session-persistence (which is --print only).
    interactive = isolate_argv(["claude", "--model", "claude-opus-5-5"])
    assert "--safe-mode" in interactive and "--no-session-persistence" not in interactive


def test_no_model_process_can_consult_the_users_advisor_model(tmp_path, monkeypatch):
    """--safe-mode keeps the advisorModel of the user's settings: a second model that costs a minute per job and is in no record."""
    from reprocrowd import config, jobs
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_ADVISOR_TOOL", "0")
    script = tmp_path / "claude"
    script.write_text(f"#!{sys.executable}\nimport os, sys\nsys.stdin.read()\nprint(os.environ.get('CLAUDE_CODE_DISABLE_ADVISOR_TOOL'))\n")
    script.chmod(0o755)
    if os.name == "nt":  # which runs no script by its first line
        source, script = script, tmp_path / "claude.cmd"
        script.write_text(f'@"{sys.executable}" "{source}" %*\n', encoding="utf-8")
    profile = config.LlmProfile(argv=[str(script), "-p", "--model", "{model}", "--effort", "{effort}"], model="m", effort="low")
    with config.using(config.Settings(llm_default_profile="p", llm_profiles={"p": profile})):
        call = llm.run_outside(tmp_path, "interpretation", "hello", profile_name=None, instructions="", template="default")
    assert call.output.strip() == "1" and jobs.job_env()["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"] == "1"


def test_claude_is_told_to_give_a_descriptive_answer_once(monkeypatch):
    """Claude Code makes Claude repeat an answer that it wrote as text instead of through the StructuredOutput tool."""
    for name in ("claude", "codex", "antigravity"):
        monkeypatch.setitem(settings().llm_profiles, name, _default_profiles()[name])

    def command(name, schema="descriptive-batch-llm-output"):
        return llm.command(name, schema=schema)[2]

    argv = command("claude")
    assert "StructuredOutput" in argv[argv.index("--append-system-prompt") + 1]
    assert "--append-system-prompt" not in command("claude", None) + command("claude", "target-llm-output") + command("codex") + command("antigravity")

    own = _default_profiles()["claude"]
    monkeypatch.setitem(settings().llm_profiles, "claude", own.model_copy(update={"argv": [*own.argv, "--append-system-prompt", "mine"]}))
    assert command("claude").count("--append-system-prompt") == 1


def test_codex_isolate_argv_disables_project_docs_and_sets_approval_policy_never():
    argv = isolate_argv(["codex", "exec", "--json", "-m", "gpt-6.2-sol", "-s", "workspace-write"])
    assert ["-c", 'approval_policy="never"'] == argv[-4:-2]
    assert ["-c", "project_doc_max_bytes=0"] == argv[-2:]

    # Leading global options before exec (or alias e) still inject approval_policy="never".
    global_exec = isolate_argv(["codex", "--disable", "apps", "-c", "foo=1", "exec", "--json"])
    assert ["-c", 'approval_policy="never"'] == global_exec[-4:-2]
    global_alias = isolate_argv(["codex", "--search", "e", "--json"])
    assert ["-c", 'approval_policy="never"'] == global_alias[-4:-2]

    # Explicit non-never approval settings (separate and attached) are preserved without injecting a conflicting never.
    for explicit in (
        ["codex", "exec", "-c", 'approval_policy="on-request"'],
        ["codex", "exec", "--config", 'approval_policy="on-request"'],
        ["codex", "exec", '--config=approval_policy="on-request"'],
        ["codex", "exec", '-capproval_policy="on-request"'],
        ["codex", "exec", "-a", "on-request"],
        ["codex", "exec", "-a=on-request"],
        ["codex", "exec", "--ask-for-approval", "on-request"],
        ["codex", "exec", "--ask-for-approval=on-request"],
        ["codex", "--approve-for-me", "exec", "--json"],
    ):
        res = isolate_argv(explicit)
        assert res[:len(explicit)] == explicit
        assert 'approval_policy="never"' not in res
        assert res[-2:] == ["-c", "project_doc_max_bytes=0"]

    # Attached project_doc_max_bytes is not duplicated either.
    attached_doc = isolate_argv(["codex", "exec", "--config=project_doc_max_bytes=1024"])
    assert attached_doc.count("project_doc_max_bytes=0") == 0

    # Non-exec subcommands (with or without leading global options) do not receive approval_policy="never".
    for non_exec in (["codex", "review"], ["codex", "--disable", "apps", "review"]):
        res = isolate_argv(non_exec)
        assert not any("approval_policy" in a for a in res)
        assert res[-2:] == ["-c", "project_doc_max_bytes=0"]


def test_text_only_llm_calls_disable_tools_for_claude_and_codex(monkeypatch):
    for name in ("claude", "codex"):
        monkeypatch.setitem(settings().llm_profiles, name, _default_profiles()[name])

    _, _, claude_text, _ = llm.command("claude", read_files=False)
    idx = claude_text.index("--tools")
    assert claude_text[idx + 1] == ""
    assert "--allowedTools" not in claude_text

    _, _, claude_read, _ = llm.command("claude", read_files=True)
    assert "--tools" not in claude_read
    assert ["--allowedTools", "Read"] == claude_read[claude_read.index("--allowedTools"):claude_read.index("--allowedTools") + 2]

    _, _, codex_text, _ = llm.command("codex", read_files=False)
    disabled = {codex_text[i + 1] for i, a in enumerate(codex_text) if a == "--disable" and i + 1 < len(codex_text)}
    assert {"apps", "plugins", "shell_tool", "unified_exec", "multi_agent"} <= disabled

    _, _, codex_read, _ = llm.command("codex", read_files=True)
    disabled_read = {codex_read[i + 1] for i, a in enumerate(codex_read) if a == "--disable" and i + 1 < len(codex_read)}
    assert {"apps", "plugins"} <= disabled_read
    assert not ({"shell_tool", "unified_exec", "multi_agent"} & disabled_read)


def test_cli_schema_adds_explicit_types_for_strict_ajv_validators():
    """Every conditional sub-schema using array/string/number keywords carries an explicit type for AJV strictTypes."""
    array_kw = {"minItems", "maxItems", "uniqueItems", "items", "prefixItems"}
    string_kw = {"minLength", "maxLength", "pattern", "format"}
    number_kw = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"}
    type_kw = {"type", "$ref", "anyOf", "oneOf", "const", "enum"}

    def walk(node, path="#"):
        if isinstance(node, list):
            for i, item in enumerate(node):
                walk(item, f"{path}/{i}")
        elif isinstance(node, dict):
            if not (node.keys() & type_kw):
                assert not (node.keys() & array_kw), f"missing array type at {path}: {node}"
                assert not (node.keys() & string_kw), f"missing string type at {path}: {node}"
                assert not (node.keys() & number_kw), f"missing number type at {path}: {node}"
            for k, v in node.items():
                walk(v, f"{path}/{k}")

    for name, entry in SCHEMAS.items():
        if entry.kind != "prompt":
            continue
        parsed = json.loads(llm.cli_schema(name))
        assert "$schema" not in parsed and "$id" not in parsed
        jsonschema.Draft202012Validator.check_schema(parsed)
        walk(parsed, name)

    # Specifically verify the descriptive-llm-output rules that previously triggered AJV strictTypes warnings.
    desc = json.loads(llm.cli_schema("descriptive-llm-output"))
    reported = desc["$defs"]["ReportedAnalysisLlm"]
    assert reported["then"]["properties"]["dimensions"]["type"] == "array"
    assert reported["then"]["properties"]["code_evidence"]["type"] == "array"
    assert reported["else"]["properties"]["dimensions"]["type"] == "array"
    assert reported["else"]["properties"]["code_evidence"]["type"] == "array"
    dim = desc["$defs"]["DimensionCheckLlm"]
    assert dim["allOf"][0]["then"]["properties"]["paper_evidence"]["type"] == "array"
    assert dim["allOf"][0]["then"]["properties"]["code_evidence"]["type"] == "array"

    # Property/definition maps whose keys happen to match JSON Schema keywords never get a bogus "type" key.
    raw = {
        "type": "object",
        "properties": {
            "pattern": {"minLength": 1},
            "format": {"type": "string"},
            "items": {"minItems": 1},
            "minimum": {"maximum": 10},
        },
        "$defs": {
            "pattern": {"pattern": "^[a-z]+$"},
        },
    }
    normalized = llm._normalize_cli_schema(raw)
    assert "type" not in normalized["properties"]
    assert "type" not in normalized["$defs"]
    assert normalized["properties"]["pattern"] == {"minLength": 1, "type": "string"}
    assert normalized["properties"]["items"] == {"minItems": 1, "type": "array"}
    assert normalized["properties"]["minimum"] == {"maximum": 10, "type": "number"}
    assert normalized["$defs"]["pattern"] == {"pattern": "^[a-z]+$", "type": "string"}


def test_claude_safe_mode_upgrade_hint_on_old_cli(tmp_path, monkeypatch):
    import sys
    fake_claude = tmp_path / "claude"
    fake_claude.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stderr.write(\"error: unknown option '--safe-mode'\\n\")\nsys.exit(2)\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)
    if os.name == "nt":  # which runs no script by its first line
        script, fake_claude = fake_claude, tmp_path / "claude.cmd"
        fake_claude.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    profile = LlmProfile(argv=[str(fake_claude), "-p", "--model", "{model}", "--effort", "{effort}"],
                         model="claude-opus-5-5", effort="high", output="claude-json")
    monkeypatch.setitem(settings().llm_profiles, "claude", profile)
    try:
        llm.run_outside(tmp_path, "descriptive", "hi", profile_name="claude", template="default", instructions="")
        assert False, "expected ApiError"
    except ApiError as exc:
        assert exc.code == "llm_call_failed"
        assert "2.1.169" in exc.message and "--safe-mode" in exc.message


def _doc_with_references() -> Document:
    return Document.model_validate({
        "title": "Sample Study",
        "source": {"method": "parse", "fulltexts": ["ft-paper"]},
        "sections": [
            {"id": "sec1", "title": "Methods", "level": 1, "paragraphs": [{"id": "sec1.p1", "sentences": [
                {"id": "sec1.p1.s1", "text": "We fit a linear regression with N = 100."}]}]},
            {"id": "sec2", "title": "Results", "level": 1, "paragraphs": [{"id": "sec2.p1", "sentences": [
                {"id": "sec2.p1.s1", "text": "Mean RT was 512.40 ms."}]}]},
            {"id": "sec3", "title": "Acknowledgments", "level": 1, "paragraphs": [{"id": "sec3.p1", "sentences": [
                {"id": "sec3.p1.s1", "text": "We thank the grant agency."}]}]},
            {"id": "sec4", "title": "References", "level": 1, "paragraphs": [{"id": "sec4.p1", "sentences": [
                {"id": "sec4.p1.s1", "text": "Smith (2020). Journal of Testing, 12, 1-10."}]}]},
        ],
        "figures": [],
        "tables": [{"id": "tab1", "label": "Table 1", "section": "sec2", "caption": [{"id": "tab1.s1", "text": "Means."}], "rows": [["A", "1"]]}],
    })


def test_backmatter_exclusion_in_listings_and_recipe_prompts():
    doc = _doc_with_references()

    # Default listing_with_ids keeps everything for backwards compatibility.
    full_text, full_ids = extractions.listing_with_ids(doc)
    assert "sec4.p1.s1" in full_ids and "Smith (2020)" in full_text

    # With exclude_backmatter=True, References & Acknowledgments are omitted from both text and supplied IDs.
    trimmed, trimmed_ids = extractions.listing_with_ids(doc, exclude_backmatter=True)
    assert "sec1.p1.s1" in trimmed_ids and "sec2.p1.s1" in trimmed_ids and "tab1" in trimmed_ids
    assert "sec3.p1.s1" not in trimmed_ids and "sec4.p1.s1" not in trimmed_ids
    assert "Smith (2020)" not in trimmed and "grant agency" not in trimmed

    # Explicit scope overrides backmatter filtering.
    scoped, scoped_ids = extractions.listing_with_ids(doc, extractions.Scope(sections=["sec4"]), exclude_backmatter=True)
    assert scoped_ids == {"sec4.p1.s1"} and "Smith (2020)" in scoped

    # Recipe extraction prompts drop References automatically when unscoped.
    text, supplied = recipe_prompt(default_recipe("targets"), doc)
    assert "Smith (2020)" not in text and "sec4.p1.s1" not in supplied and "sec2.p1.s1" in supplied

    # Outline formatting keeps referenced backmatter sections and omits unreferenced ones.
    outline = "\n".join(grounding.format_extraction_outline("ex-paper", doc, exclude_backmatter=True, keep_sections={"sec3"}))
    assert "grant agency" in outline and "Smith (2020)" not in outline

    # Fail-safe: a document with ONLY a References section still returns its text.
    only_refs = Document.model_validate({
        "title": "Only Refs",
        "source": {"method": "parse", "fulltexts": ["ft-paper"]},
        "sections": [{"id": "sec1", "title": "References", "level": 1, "paragraphs": [{"id": "sec1.p1", "sentences": [
            {"id": "sec1.p1.s1", "text": "Smith (2020)."}]}]}],
    })
    kept, kept_ids = extractions.listing_with_ids(only_refs, exclude_backmatter=True)
    assert kept_ids == {"sec1.p1.s1"} and "Smith (2020)" in kept
    assert extractions.effective_scope(only_refs, extractions.Scope(), exclude_backmatter=True).empty()


def test_backmatter_heading_matching_preserves_substantive_sections():
    for administrative in (
        "References",
        "5. Acknowledgments",
        "IV. Funding and Competing Interests",
        "Data and Code Availability Statement",
        "Author Contributions",
        "Declarations",
        "Ethics approval and consent to participate",
        "Open Practices",
    ):
        assert extractions.is_backmatter(administrative), f"should match backmatter: {administrative}"

    for substantive in (
        "Results: Conflict resolution by condition",
        "Reference group comparisons",
        "Reference-Dependent Preferences",
        "Conflict and Violence",
        "Funding and Investment",
        "Ethical decision-making",
        "3. Effects of funding on outcomes",
        "Consent rates across experimental arms",
    ):
        assert not extractions.is_backmatter(substantive), f"must NOT match substantive heading: {substantive}"


def test_backmatter_preserves_mentioned_floats_and_records_effective_scope(pkg, monkeypatch):
    doc = Document.model_validate({
        "title": "Floats Study",
        "source": {"method": "parse", "fulltexts": ["ft-paper"]},
        "sections": [
            {"id": "sec1", "title": "Results: Conflict resolution by condition", "level": 1, "paragraphs": [
                {"id": "sec1.p1", "sentences": [{"id": "sec1.p1.s1", "text": "See Table 1 for means."}]}]},
            {"id": "sec2", "title": "References", "level": 1, "paragraphs": [
                {"id": "sec2.p1", "sentences": [{"id": "sec2.p1.s1", "text": "Doe (2021)."}]}]},
        ],
        "figures": [
            {"id": "fig1", "label": "Figure 1", "section": None, "caption": [{"id": "fig1.s1", "text": "Overview."}]},
        ],
        "tables": [
            {"id": "tab1", "label": "Table 1", "section": "sec2", "caption": [{"id": "tab1.s1", "text": "Condition means."}], "rows": [["A", "1"]]},
            {"id": "tab2", "label": "Table 2", "section": "sec2", "caption": [{"id": "tab2.s1", "text": "Appendix ref list."}], "rows": [["B", "2"]]},
        ],
    })

    # Unscoped listing keeps substantive conflict heading, keeps mentioned Table 1 and unassigned Figure 1, drops References and unmentioned Table 2.
    trimmed, supplied = extractions.listing_with_ids(doc, exclude_backmatter=True)
    assert "sec1.p1.s1" in supplied and "tab1" in supplied and "fig1" in supplied
    assert "sec2.p1.s1" not in supplied and "tab2" not in supplied
    assert "Condition means." in trimmed and "Appendix ref list." not in trimmed

    # Grounding outline matches the same float rule and honors explicit keep_items.
    outline = "\n".join(grounding.format_extraction_outline("ex-paper", doc, exclude_backmatter=True))
    assert "Condition means." in outline and "Overview." in outline and "Appendix ref list." not in outline
    outline_kept = "\n".join(grounding.format_extraction_outline("ex-paper", doc, exclude_backmatter=True, keep_items={"tab2.s1"}))
    assert "Appendix ref list." in outline_kept

    # effective_scope reproduces the exact supplied ID set when passed back to listing_with_ids.
    eff = extractions.effective_scope(doc, extractions.Scope(), exclude_backmatter=True, supplied=supplied)
    assert not eff.empty()
    assert eff.sections == ["sec1"]
    assert set(eff.items) == {"fig1", "tab1"}
    _, replayed = extractions.listing_with_ids(doc, eff)
    assert replayed == supplied

    # Saving a filtered run records its effective scope so frozen selection never claims whole_document=True.
    from reprocrowd.schemas.common import LlmCall, now
    from reprocrowd.schemas.manifest import ExtractionMeta
    package = Registry().get(pkg)
    extractions._store(package, "ex-paper", doc, ExtractionMeta(added_at=now(), method="parse", fulltexts=["ft-paper"]), replace=True)
    fake_answer = json.dumps({"bundles": [], "targets": [
        {"type": "number", "description": "Condition A mean", "expected": "1", "refs": ["tab1"]},
    ]})
    def fake_run(calls, task, text, **kwargs):
        return LlmCall(id="call-1", profile="test", task=task, argv=["fake"], model="test-model", effort="high",
                       recipe=kwargs["recipe"], prompt=text, output_format="text", output=fake_answer,
                       exit_code=0, duration_ms=10, started_at=now())
    monkeypatch.setattr(llm, "run", fake_run)
    run = curation.Curation(package, "targets").generate("ex-paper", extractions.Scope(), instructions="", prompt=None, profile="test")
    assert run.request["scope"] == {"sections": ["sec1"], "items": ["fig1", "tab1"]}
    text, shown_ids = extractions.listing_with_ids(doc, extractions.Scope(), exclude_backmatter=True)
    assert text in run.call.prompt
    assert run.request["shown"] == {"selected_by": "whole_document", "passages": [i for i in doc.index() if i in shown_ids], "table_cells": True,
                                    "sha256": f"sha256:{hashlib.sha256(text.encode()).hexdigest()}", "characters": len(text)}
    chosen = curation.Curation(package, "targets").generate("ex-paper", extractions.Scope(items=["tab1"]), instructions="", prompt=None, profile="test")
    assert chosen.request["shown"]["selected_by"] == "request" and "tab1" in chosen.request["shown"]["passages"]
    curation.Curation(package, "targets").delete_run(chosen.id)
    sel = curation.target_selection(package)
    assert len(sel.extraction_runs) == 1
    es = sel.extraction_runs[0]
    assert es.whole_document is False
    assert es.sections == ["sec1"]
    not_shown_ids = {p.id for p in (es.not_shown or [])}
    assert not_shown_ids == {"sec2", "tab2"}

    # Historical run with empty stored scope preserves whole_document=True.
    f = curation.Curation(package, "targets").load()
    f.llm_runs[0].request["scope"] = {"sections": [], "items": []}
    curation.Curation(package, "targets")._save(f)
    legacy_sel = curation.target_selection(package)
    assert legacy_sel.extraction_runs[0].whole_document is True
    assert legacy_sel.extraction_runs[0].not_shown == []


def test_claude_usage_accounting_for_json_and_stream_json(client, pkg):
    root = Registry().get(pkg).root
    call_dir = root / "llm-calls" / "descriptive-1"
    call_dir.mkdir(parents=True)
    (call_dir / "call.json").write_text(json.dumps({
        "schema_version": "1.1", "profile": "claude-opus", "task": "descriptive",
        "model": "claude-opus-5-5", "model_used": "claude-opus-5-5",
        "output_format": "claude-json", "exit_code": 0,
    }))
    envelope = {
        "type": "result", "subtype": "success",
        "modelUsage": {
            "claude-opus-5-5": {
                "inputTokens": 100, "cacheReadInputTokens": 2000, "cacheCreationInputTokens": 500,
                "outputTokens": 400, "thinkingTokens": 150,
            },
            "claude-haiku-5-5": {
                "inputTokens": 50, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0,
                "outputTokens": 20, "thinkingTokens": 0,
            },
        },
    }
    (call_dir / "stdout.txt").write_text(json.dumps(envelope) + "\n")

    # Also test a claude-stream-json agent job using fallback `usage` (no modelUsage).
    job_dir = root / "jobs" / "job-20261221-120000-abcd"
    job_dir.mkdir(parents=True)
    (root / "jobs" / "job-20261221-120000-abcd.json").write_text(json.dumps({
        "schema_version": "1.3", "id": "job-20261221-120000-abcd", "type": "codegen",
        "status": "succeeded", "profile": "claude-opus", "argv": ["claude", "-p"],
        "events_format": "claude-stream-json",
        "request": {"model": "claude-opus-5-5", "effort": "high"},
        "created_at": "2026-12-21T12:00:00Z", "finished_at": "2026-12-21T12:01:00Z",
        "stdout": "jobs/job-20261221-120000-abcd/stdout.log", "stderr": "jobs/job-20261221-120000-abcd/stderr.log",
    }))
    (job_dir / "stdout.log").write_text(
        '{"type":"system","subtype":"init","model":"claude-opus-5-5"}\n'
        + json.dumps({"type": "result", "subtype": "success", "usage": {
            "input_tokens": 300, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 200, "output_tokens": 600,
        }}) + "\n"
    )

    rep = client.get(f"/v1/packages/{pkg}/usage").json()
    assert rep["unmeasured"] == 0 and len(rep["calls"]) == 2
    by_id = {c["id"]: c for c in rep["calls"]}
    assert by_id["descriptive-1"]["usage"] == {
        "input_tokens": 2650, "cached_input_tokens": 2000, "cache_write_input_tokens": 500,
        "output_tokens": 420, "reasoning_output_tokens": 150, "total_tokens": 3070,
    }
    assert by_id["job-20261221-120000-abcd"]["usage"] == {
        "input_tokens": 1500, "cached_input_tokens": 1000, "cache_write_input_tokens": 200,
        "output_tokens": 600, "reasoning_output_tokens": None, "total_tokens": 2100,
    }
    assert rep["totals"]["total_tokens"] == 5170
    assert rep["totals"]["cached_input_tokens"] == 3000

    # Malformed counters stay unmeasured rather than inventing numbers.
    assert usage.claude_results(['{"type":"result","modelUsage":{"m":{"inputTokens":10,"outputTokens":5,"thinkingTokens":9}}}']) == []
    assert usage.claude_results(['{"type":"result","usage":{"input_tokens":10}}']) == []
    assert usage.claude_results(['{"type":"result","usage":{"input_tokens":10,"output_tokens":5}}']) == []
    assert usage.claude_results(['{"type":"result","modelUsage":{"m":{"inputTokens":10,"outputTokens":5}}}']) == []

    # Partial modelUsage missing cache counters falls back to complete aggregate usage instead of zeroing cache counts.
    partial_model = json.dumps({
        "type": "result",
        "modelUsage": {"claude-opus-5-5": {"inputTokens": 100, "outputTokens": 32}},
        "usage": {
            "input_tokens": 100, "cache_read_input_tokens": 80, "cache_creation_input_tokens": 32, "output_tokens": 32,
            "output_tokens_details": {"thinking_tokens": 12},
        },
    })
    res = usage.claude_results([partial_model])
    assert len(res) == 1
    assert res[0].model_dump() == {
        "input_tokens": 212, "cached_input_tokens": 80, "cache_write_input_tokens": 32,
        "output_tokens": 32, "reasoning_output_tokens": 12, "total_tokens": 244,
    }

    # Complete modelUsage without thinkingTokens adopts validated usage.output_tokens_details.thinking_tokens.
    with_nested_thinking = json.dumps({
        "type": "result",
        "modelUsage": {"claude-opus-5-5": {
            "inputTokens": 100, "cacheReadInputTokens": 80, "cacheCreationInputTokens": 20, "outputTokens": 50,
        }},
        "usage": {
            "input_tokens": 100, "cache_read_input_tokens": 80, "cache_creation_input_tokens": 20, "output_tokens": 50,
            "output_tokens_details": {"thinking_tokens": 15},
        },
    })
    res2 = usage.claude_results([with_nested_thinking])
    assert len(res2) == 1 and res2[0].reasoning_output_tokens == 15

    # Invalid nested thinking_tokens (> output_tokens) makes the envelope unmeasured.
    bad_thinking = json.dumps({
        "type": "result",
        "usage": {
            "input_tokens": 100, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 10,
            "output_tokens_details": {"thinking_tokens": 11},
        },
    })
    assert usage.claude_results([bad_thinking]) == []
