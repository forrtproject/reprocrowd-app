"""Workflow templates: switching templates while keeping edited shared files."""
from pathlib import Path

from reprocrowd.package import Package
from reprocrowd.scripts import current_template
from test_api import problem


def _scriptable(client, pkg) -> str:
    P = f"/v1/packages/{pkg}"
    client.post(P + "/targets", json={"type": "number", "description": "t", "expected": 2.31, "unreferenced": True, "note": "test"})
    client.post(P + "/actions", json={"kind": "analysis", "summary": "Run the test", "unreferenced": True, "note": "test"})
    return P


def test_switch_template_keeping_edited_shared_files(client, pkg):
    P = _scriptable(client, pkg)
    assert client.put(P + "/script", json={"template": "targets"}).status_code == 201
    root = Path(client.get(P).json()["path"])
    edited = {"README.md": b"# My own notes\n", "AGENT_PROMPT.md": b"Implement it my way.\n"}
    for name, data in edited.items():
        (root / name).write_bytes(data)

    r = client.put(P + "/script", json={"template": "snakemake", "on_modified": "keep"})
    assert r.status_code == 200, r.text
    assert sorted(r.json()["kept"]) == ["AGENT_PROMPT.md", "README.md"]
    for name, data in edited.items():
        assert (root / name).read_bytes() == data
    assert not (root / "_targets.R").exists() and (root / "Snakefile").exists()

    p = Package(pkg, root)
    tpl = current_template(p)
    assert tpl is not None and (tpl.id, tpl.master) == ("snakemake", "Snakefile")
    by_path = {r.path: r.reprocrowd.template for r in p.load().by_kind("script")}
    assert by_path["README.md"] == "snakemake" and by_path["AGENT_PROMPT.md"] == "snakemake"
    state = client.get(P + "/script").json()
    assert (state["template"], state["master"], state["command"]) == ("snakemake", "Snakefile", "snakemake --cores 1")
    # The kept files are still known as edited: a plain regeneration asks again.
    assert sorted(problem(client.put(P + "/script", json={"template": "snakemake"}), 409, "script_modified")["files"]) == ["AGENT_PROMPT.md", "README.md"]


def test_current_template_ignores_stale_shared_file_metadata(client, pkg):
    """Packages written before the fix: kept shared files still name the old template and come first."""
    P = _scriptable(client, pkg)
    assert client.put(P + "/script", json={"template": "snakemake"}).status_code == 201
    root = Path(client.get(P).json()["path"])
    p = Package(pkg, root)
    with p.edit() as m:
        shared = [r for r in m.resources if r.path in ("README.md", "AGENT_PROMPT.md")]
        for r in shared:
            r.reprocrowd = r.reprocrowd.model_copy(update={"template": "targets"})
        m.resources = shared + [r for r in m.resources if r not in shared]
    assert p.load().by_kind("script")[0].reprocrowd.template == "targets"
    assert current_template(p).id == "snakemake"
    assert client.get(P + "/script").json()["command"] == "snakemake --cores 1"


def _rule(text: str, name: str) -> tuple[str, str]:
    """The comment header above ``rule <name>:`` and the rule's body, from a generated Snakefile."""
    before, found, after = text.partition(f"\nrule {name}:\n")
    assert found, f"no rule {name}"
    return before.rsplit("\n\n", 1)[-1], after.split("\n\n", 1)[0]


def _also_supplied(client, pkg, tmp_path) -> Package:
    """Two data inputs: an action names raw.csv (L01); no action names other.csv, which the "Also supplied" step L02 lists."""
    P = _scriptable(client, pkg)
    for name in ("raw.csv", "other.csv"):
        (tmp_path / name).write_text("code,x\n1,6\n")
        assert client.post(P + "/inputs", json={"path": str(tmp_path / name)}).status_code == 201
    assert client.patch(P + "/actions/A01", json={"inputs": ["in-raw.csv"]}).status_code == 200
    return Package(pkg, Path(client.get(P).json()["path"]))


def _check_also_supplied(text: str):
    header, body = _rule(text, "l02")
    assert "# Inputs: inputs/other.csv" in header  # documented for the agent, as in _targets.R
    assert "    input: []\n" in body and "inputs/other.csv" not in body  # but no dependency: a rule's input: is a read
    assert '    input: "inputs/raw.csv"\n' in _rule(text, "l01")[1]
    assert '    input: "inputs/raw.csv"\n' in _rule(text, "a01")[1]


def test_snakefile_lists_also_supplied_inputs_without_reading_them(client, pkg, tmp_path, monkeypatch):
    from reprocrowd import attempts, scripts

    p = _also_supplied(client, pkg, tmp_path)
    monkeypatch.setattr(attempts, "stage", lambda pkg: "revision")  # not blinded: the step summaries as planned
    scripts.write(p, "snakemake")
    text = p.path("Snakefile").read_text(encoding="utf-8")
    assert "Also supplied" in _rule(text, "l02")[0]
    _check_also_supplied(text)
    assert [(s.id, s.inputs) for s in scripts.resolve_plan(p).steps if s.kind == "load"] == [
        ("L01", ["inputs/raw.csv"]), ("L02", ["inputs/other.csv"])]
    scripts.write(p, "targets", on_modified="overwrite")
    assert "# Inputs: inputs/other.csv" in p.path("_targets.R").read_text(encoding="utf-8")


def test_snakefile_also_supplied_step_found_by_id_when_blinded(client, pkg, tmp_path, monkeypatch):
    """The first attempt's summaries are redacted: the template tells the optional step by its id, not by its prose."""
    from reprocrowd import attempts, blinding, scripts

    p = _also_supplied(client, pkg, tmp_path)
    assert attempts.stage(p) == "first"
    monkeypatch.setattr(blinding.Redactor, "__call__", lambda self, text: "Withheld." if text else text)
    scripts.write(p, "snakemake")
    text = p.path("Snakefile").read_text(encoding="utf-8")
    assert "Also supplied" not in text
    _check_also_supplied(text)
