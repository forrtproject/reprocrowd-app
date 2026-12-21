"""Track B editing-only codegen inlines compact blinded targets, previews, and master script under blinding."""
from __future__ import annotations

import os
from pathlib import Path

from reprocrowd import codegen
from reprocrowd.config import _default_agents, settings
from reprocrowd.package import Registry
from reprocrowd.scripts import current_template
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
    # Never tell the agent to skip jobs/blind/analysis_plan.json (which is NOT inlined).
    assert "do not spend turns reading jobs/blind/targets.json, jobs/data-preview-*.txt, or analysis.py separately." in sent
    assert "Read jobs/blind/analysis_plan.json, jobs/blind/paper.md, or raw study data files as needed." in sent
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
    url = new_package(client, tmp_path)
    assert client.post(url + "/targets/runs", json={"extraction": "ex-scenario-jats"}).status_code == 201
    assert client.post(url + "/actions/runs", json={"extraction": "ex-scenario-jats"}).status_code == 201
    assert client.put(url + "/script", json={"template": "python"}).status_code == 201

    pkg = Registry().get(url.rsplit("/", 1)[-1])
    tpl = current_template(pkg)
    assert tpl is not None
    # Verify the default budget DOES inline context for this setup.
    default_inlined = codegen._inline_blind_context(pkg, tpl, {}, {}, include_master=True)
    assert default_inlined is not None and default_inlined[0]["master"]

    monkeypatch.setattr(codegen, "INLINE_CONTEXT_BUDGET", 50)
    post(client, url, action="start")
    state = settle(client, url)
    assert state["stage"] == "consent", state

    root = Path(client.get(url).json()["path"])
    sent = (root / "jobs" / state["jobs"]["codegen"] / "stdin.txt").read_text(encoding="utf-8")
    assert "## Inline blinded targets" not in sent
    assert "are already included inline below" not in sent


def test_inline_context_rejects_symlink_and_hardlink_master_script(client, tmp_path):
    url = new_package(client, tmp_path)
    assert client.post(url + "/targets/runs", json={"extraction": "ex-scenario-jats"}).status_code == 201
    assert client.post(url + "/actions/runs", json={"extraction": "ex-scenario-jats"}).status_code == 201
    assert client.put(url + "/script", json={"template": "python"}).status_code == 201

    pkg = Registry().get(url.rsplit("/", 1)[-1])
    tpl = current_template(pkg)
    assert tpl is not None
    outside = tmp_path / "outside_secret.py"
    outside.write_text("OUTSIDE_SECRET_PAYLOAD = 999\n", encoding="utf-8")

    # Symlinked master script must never be read or inlined.
    master = pkg.path(tpl.master)
    master.unlink()
    master.symlink_to(outside)
    inlined = codegen._inline_blind_context(pkg, tpl, {}, {}, include_master=True)
    assert inlined is not None
    assert inlined[0]["master"] is None
    assert "OUTSIDE_SECRET_PAYLOAD" not in inlined[1]

    # Hardlinked master script (st_nlink > 1) must also be refused.
    master.unlink()
    os.link(outside, master)
    inlined_hl = codegen._inline_blind_context(pkg, tpl, {}, {}, include_master=True)
    assert inlined_hl is not None
    assert inlined_hl[0]["master"] is None
    assert "OUTSIDE_SECRET_PAYLOAD" not in inlined_hl[1]


def test_inline_context_does_not_charge_master_budget_on_correction(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    assert client.post(url + "/targets/runs", json={"extraction": "ex-scenario-jats"}).status_code == 201
    assert client.post(url + "/actions/runs", json={"extraction": "ex-scenario-jats"}).status_code == 201
    assert client.put(url + "/script", json={"template": "python"}).status_code == 201

    pkg = Registry().get(url.rsplit("/", 1)[-1])
    tpl = current_template(pkg)
    assert tpl is not None
    # Make master script exceed the test budget while blinded targets fit comfortably.
    pkg.path(tpl.master).write_text("# padding\n" * 600, encoding="utf-8")
    monkeypatch.setattr(codegen, "INLINE_CONTEXT_BUDGET", 2_000)

    assert codegen._inline_blind_context(pkg, tpl, {}, {}, include_master=True) is None
    corr_ctx = codegen._inline_blind_context(pkg, tpl, {}, {}, include_master=False)
    assert corr_ctx is not None
    assert corr_ctx[0]["master"] is None
    assert '"T001"' in corr_ctx[0]["targets_json"]


def test_codex_editing_only_preview_mentions_patch_script(client, tmp_path, monkeypatch):
    monkeypatch.setitem(settings().agent_profiles, "codex", _default_agents()["codex"])
    url = new_package(client, tmp_path)
    assert client.post(url + "/targets/runs", json={"extraction": "ex-scenario-jats"}).status_code == 201
    assert client.post(url + "/actions/runs", json={"extraction": "ex-scenario-jats"}).status_code == 201
    assert client.put(url + "/script", json={"template": "python"}).status_code == 201
    preview = client.post(url + "/jobs:preview", json={"type": "codegen", "profile": "codex", "allow_exec": False}).json()
    assert "rc_files.patch_script" in preview["prompt"] and "rc_files.write_script" in preview["prompt"]
