import os
from pathlib import Path

from conformance.runner import run_conformance, write_report


def test_fake_transports_conform():
    result = run_conformance()
    if output := os.getenv("REPROCROWD_CONFORMANCE_DIR"):
        write_report(result, Path(output))
    assert result["passed"], [row for row in result["cases"] if not row["passed"]]


def test_claude_json_multiline_envelope_preserves_structured_output():
    from reprocrowd import providers

    raw = '{"structured_output":{"targets":[\n{"id":1}\n]}}'
    assert providers.envelope(raw) == {"structured_output": {"targets": [{"id": 1}]}}
    assert providers.answer(raw, "claude-json") == {"targets": [{"id": 1}]}
