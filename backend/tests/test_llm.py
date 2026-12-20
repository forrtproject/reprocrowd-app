"""Unit tests for the LLM runner's new pieces: OpenCode's event-stream output and running CLI shims.

These avoid the app's client fixture (which needs a TOML config) and test the pure functions directly.
"""
import json
import sys
from datetime import datetime, timezone

from reprocrowd import llm, providers, recipes
from reprocrowd.schemas.common import LlmCall


def test_custom_prompt_preserves_instructions_and_only_counts_real_placeholders():
    values = {"instructions": "Use study 2 only.", "document": "Paper text"}
    for template in ("Custom", "$$instructions $documentary", "$instructions $document", "${instructions} ${document}"):
        rendered = llm.render(template, values, required=("document",))
        assert rendered.count("Use study 2 only.") == rendered.count("Paper text") == 1
    assert llm.render("Custom", {"instructions": ""}) == "Custom"


def _call(output: str, fmt: str) -> LlmCall:
    return LlmCall(id="x", task="targets", profile="opencode", argv=[], model="m", effort="",
                   recipe=recipes.default("targets").use(), instructions="", prompt="p", output=output, output_format=fmt,
                   started_at=datetime.now(timezone.utc), duration_ms=1)


def test_opencode_output_json_reads_text_events():
    events = "\n".join([
        json.dumps({"type": "step_start"}),
        json.dumps({"type": "text", "part": {"text": "Here you go:\n"}}),
        json.dumps({"type": "text", "part": {"text": '{"ok": true}'}}),
        json.dumps({"type": "step_finish"}),
    ])
    assert llm.output_json(_call(events, "opencode-json")) == {"ok": True}


def test_opencode_output_ignores_other_events():
    events = (
        json.dumps({"type": "step_start"}) + "\n"
        + json.dumps({"type": "text", "part": {"text": '{"ok": true}'}}) + "\n"
        + json.dumps({"type": "reasoning", "part": {"text": "thinking"}}) + "\n"
    )
    assert llm.output_json(_call(events, "opencode-json")) == {"ok": True}


def test_opencode_output_without_json_is_an_error():
    events = json.dumps({"type": "text", "part": {"text": "I can't help with that."}}) + "\n"
    try:
        llm.output_json(_call(events, "opencode-json"))
    except ValueError:
        return
    raise AssertionError("expected ValueError when the answer has no JSON")


def test_resolve_argv_leaves_a_real_executable_alone():
    assert llm.resolve_argv([sys.executable, "--version"]) == [sys.executable, "--version"]


def test_resolve_argv_handles_unknown_command_gracefully():
    # An executable that isn't found is left as-is, so Popen raises its usual error.
    assert llm.resolve_argv(["definitely-not-a-command-xyz", "x"]) == ["definitely-not-a-command-xyz", "x"]


def test_calls_in_the_same_second_get_their_own_folders(tmp_path, monkeypatch):
    """The folder name has the second and a short random suffix; a suffix already used that second is drawn again."""
    from reprocrowd.package import Package, init_package

    init_package(tmp_path / "pkg", "pkg", None)
    pkg = Package("pkg", tmp_path / "pkg")
    monkeypatch.setattr(llm.time, "strftime", lambda fmt: "20260101T000000")
    suffixes = iter(["abcd", "abcd", "ef01"])
    monkeypatch.setattr(llm.secrets, "token_hex", lambda n: next(suffixes))
    first, second = llm._new_call_folder(pkg.root, "reconcile"), llm._new_call_folder(pkg.root, "reconcile")
    assert [c for c, _ in (first, second)] == ["reconcile-20260101T000000-abcd", "reconcile-20260101T000000-ef01"]
    assert first[1].is_dir() and second[1].is_dir()


def _envelope(usage: dict) -> str:
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "{}", "modelUsage": usage})


def test_model_used_claude_json_names_the_version_behind_an_alias():
    # Claude Code's own housekeeping model (Haiku) shows up next to the one that answered.
    out = _envelope({"claude-haiku-5-5": {"outputTokens": 12}, "claude-sonnet-5-5": {"outputTokens": 900}})
    assert providers.model_used(out, "claude-json", "sonnet") == "claude-sonnet-5-5"
    assert providers.model_used(out, "claude-json", "claude-sonnet-5-5") == "claude-sonnet-5-5"
    assert providers.model_used(out, "claude-json", "") == "claude-sonnet-5-5"  # the CLI's default: the one that wrote the most
    assert providers.model_used(out, "claude-json", "haiku") == "claude-haiku-5-5"
    assert providers.model_used(_envelope({"claude-haiku-5-5": {"outputTokens": 5}}), "claude-json", "haiku") == "claude-haiku-5-5"


def test_model_used_is_none_when_the_output_does_not_say():
    assert providers.model_used(_envelope({}), "claude-json", "sonnet") is None
    assert providers.model_used("not json", "claude-json", "sonnet") is None
    assert providers.model_used(json.dumps({"type": "text", "part": {"text": "{}"}}), "opencode-json", "x/y") is None
    assert providers.model_used("{}", "codex-json", "gpt-x") is None
    assert providers.model_used("hello", "text", "") is None


def test_model_used_does_not_break_ties_or_guess_from_malformed_counts():
    for other in (9, None, True, -1, "10"):
        out = _envelope({"claude-haiku-5-5": {"outputTokens": 9}, "claude-opus-5-5": {"outputTokens": other}})
        assert providers.model_used(out, "claude-json") is None
        assert providers.model_used(out, "claude-json", "opus[1m]") == "claude-opus-5-5"
    assert providers.model_used(_envelope({"bad": None}), "claude-json") is None


def test_model_used_claude_stream_json_reads_the_session_start():
    events = [{"type": "system", "subtype": "init", "model": "claude-opus-5-5"}, {"type": "result", "subtype": "success"}]
    lines = [json.dumps(e) + "\n" for e in events]
    assert providers.model_used(iter(lines), "claude-stream-json", "opus") == "claude-opus-5-5"
    assert providers.model_used("".join(lines[1:]), "claude-stream-json", "opus") is None


def test_extract_json_skips_braces_in_prose():
    text = 'I used the {variable} placeholder and a set {1, 2}. Here it is:\n{"targets": [{"id": "T1"}]}\nDone {ok}.'
    assert llm.extract_json(text) == {"targets": [{"id": "T1"}]}


def test_extract_json_skips_placeholder_objects_in_prose():
    assert llm.extract_json('Use {} as a placeholder; result: {"targets": [{"id": "T1"}]}') == {"targets": [{"id": "T1"}]}
    assert llm.extract_json('{"targets": [{"id": "T1"}]}\nNote: {} means empty.') == {"targets": [{"id": "T1"}]}
    assert llm.extract_json('```json\n{}\n```\n```json\n{"targets": [{"id": "T1"}]}\n```') == {"targets": [{"id": "T1"}]}
    assert llm.extract_json("{}") == {}


def test_extract_json_reads_fenced_blocks_first():
    text = 'Use {} as the default.\n```json\n{"a": 1, "b": {"c": [1, 2]}}\n```\nThe set {x} is unused.'
    assert llm.extract_json(text) == {"a": 1, "b": {"c": [1, 2]}}
    assert llm.extract_json('```\n{"plain": true}\n```') == {"plain": True}


def test_extract_json_returns_the_outer_object():
    assert llm.extract_json('{"outer": {"inner": {"deep": 1}}, "n": 2} trailing } brace') == {"outer": {"inner": {"deep": 1}}, "n": 2}


def test_extract_json_without_an_object_is_an_error():
    import pytest

    for text in ("no json here", "[1, 2, 3]", "{not json} and {also: not}"):
        with pytest.raises(ValueError):
            llm.extract_json(text)


def test_every_run_names_its_model_and_effort():
    """A run never falls back on a CLI's default model or effort: the picked model wins, else the profile's; a missing
    model or effort is refused, and so is a command line that has nowhere to pass either."""
    import pytest

    from reprocrowd.config import AgentProfile, LlmProfile, Settings, resolve_effort, resolve_model
    from reprocrowd.errors import ApiError

    def refused(code, check, *args):
        with pytest.raises(ApiError) as e:
            check(*args)
        assert (e.value.status, e.value.code) == (409, code)

    argv = ["cli", "--model", "{model}", "--effort", "{effort}"]
    p = LlmProfile(argv=argv, model="m-1", effort="low")
    assert resolve_model("p", p) == resolve_model("p", p, "") == resolve_model("p", p, "  ") == "m-1"
    assert resolve_model("p", p, "m-2") == "m-2"
    assert llm.build_argv(p, False, resolve_model("p", p), resolve_effort("p", p)) == ["cli", "--model", "m-1", "--effort", "low"]
    refused("model_missing", resolve_model, "blank", LlmProfile(argv=argv, effort="low"), None)
    refused("model_missing", resolve_model, "blank", AgentProfile(argv=argv, model=" ", effort="low"), "")
    assert resolve_model("blank", LlmProfile(argv=argv), "picked") == "picked"
    refused("model_not_passed", resolve_model, "hidden", LlmProfile(argv=["cli", "--effort", "{effort}"], model="m-1"))
    refused("effort_missing", resolve_effort, "blank", AgentProfile(argv=argv, model="m-1", effort=" "))
    refused("effort_not_passed", resolve_effort, "hidden", LlmProfile(argv=["cli", "--model", "{model}"], effort="low"))
    # The shipped profiles all pass both; all but OpenCode's (the user's providers decide its models) name both.
    s = Settings()
    for group in (s.llm_profiles, s.agent_profiles):
        for name, prof in group.items():
            assert any("{model}" in a for a in prof.argv) and any("{effort}" in a for a in prof.argv), name
            assert bool(prof.model) == bool(prof.effort) == (name != "opencode"), name
