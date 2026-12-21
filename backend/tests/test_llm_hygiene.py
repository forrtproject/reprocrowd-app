"""Tests for CLI isolation hygiene, AJV strictTypes schema normalization, backmatter stripping, and Claude usage accounting."""
from __future__ import annotations

import json

import jsonschema

from reprocrowd import extractions, grounding, llm, usage
from reprocrowd.config import LlmProfile, _default_profiles, isolate_argv, settings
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
        "schema_version": "1.2", "id": "job-20261221-120000-abcd", "type": "codegen",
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
