"""Track B editing-only codegen inlines compact blinded targets, previews, and master script under blinding."""
from __future__ import annotations

from pathlib import Path

from reprocrowd import codegen
from reprocrowd.config import _default_agents, settings
from test_automation import client, new_package, post, settle  # noqa: F401
from test_data_preview import workbook


def test_editing_only_track_b_inlines_blinded_context_without_leaking_values(client, tmp_path):
    url = new_package(client, tmp_path)
    assert client.post(url + "/inputs", json={"path": str(workbook(tmp_path / "plots.xlsx"))}).status_code == 201
    post(client, url, action="start")
    state = settle(client, url)
    assert state["stage"] == "consent", state

    root = Path(client.get(url).json()["path"])
    sent = (root / "jobs" / state["jobs"]["codegen"] / "stdin.txt").read_text(encoding="utf-8")
    # Compact blinded targets, data preview, and master script are inlined directly in the prompt!
    assert "are already included inline below" in sent
    assert "## Inline blinded targets (jobs/blind/targets.json)" in sent
    assert "## Inline current analysis.py" in sent
    assert "## Inline data preview: jobs/data-preview-1.txt (inputs/plots.xlsx)" in sent
    assert "plot 24" in sent
    # Blinding is 100% preserved: reported values are withheld everywhere in the final prompt!
    for secret in ("512.40", "498.10", "14.30"):
        assert secret not in sent
    # Blinding record scanned the final prompt and kept AGENT_PROMPT.md on disk untouched as generated.
    first_job = client.get(url + "/attempts").json()["record"]["attempts"][0]["agent_jobs"][0]
    assert first_job["blinding"]["leaks"] == []
    assert "Inline blinded targets" not in (root / "AGENT_PROMPT.md").read_text(encoding="utf-8")


def test_inline_context_skips_inlining_when_over_budget(client, tmp_path, monkeypatch):
    monkeypatch.setattr(codegen, "INLINE_CONTEXT_BUDGET", 50)
    url = new_package(client, tmp_path)
    post(client, url, action="start")
    state = settle(client, url)
    assert state["stage"] == "consent", state

    root = Path(client.get(url).json()["path"])
    sent = (root / "jobs" / state["jobs"]["codegen"] / "stdin.txt").read_text(encoding="utf-8")
    assert "## Inline blinded targets" not in sent
    assert "are already included inline below" not in sent


def test_codex_editing_only_preview_mentions_patch_script(client, tmp_path, monkeypatch):
    monkeypatch.setitem(settings().agent_profiles, "codex", _default_agents()["codex"])
    url = new_package(client, tmp_path)
    assert client.post(url + "/targets/runs", json={"extraction": "ex-scenario-jats"}).status_code == 201
    assert client.post(url + "/actions/runs", json={"extraction": "ex-scenario-jats"}).status_code == 201
    assert client.put(url + "/script", json={"template": "python"}).status_code == 201
    preview = client.post(url + "/jobs:preview", json={"type": "codegen", "profile": "codex", "allow_exec": False}).json()
    assert "rc_files.patch_script" in preview["prompt"] and "rc_files.write_script" in preview["prompt"]
