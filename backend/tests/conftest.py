import os
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

HERE = Path(__file__).parent
FIXTURES = HERE / "fixtures"


@pytest.fixture
def benchmark_provenance(monkeypatch):
    """Pin these API checks to the first review, including when a later list ships."""
    from reprocrowd import vetted_models

    monkeypatch.setattr(vetted_models, "PUBLISHED", (vetted_models.PUBLISHED[0],))
    return {"list_version": "2026-12-20", "benchmark": {
        "source": "Artificial Analysis Intelligence Index", "index_version": "5.1",
        "extract_date": "2026-12-20", "reference": "gpt-6.2-sol", "reference_effort": "medium",
    }}


def _toml_path(p: Path) -> str:
    # Windows paths have backslashes, which TOML reads as escapes; use forward slashes instead.
    return str(p).replace("\\", "/")


def _profile(mode: str, timeout: int = 30) -> str:
    return f'[llm.profiles.{mode}]\nargv = ["{sys.executable.replace(chr(92), "/")}", "{_toml_path(HERE / "fake_llm.py")}", "{mode}", "--model", "{{model}}", "--effort", "{{effort}}"]\nmodel = "fake-1"\neffort = "low"\ntimeout_s = {timeout}\n'


@pytest.fixture(scope="session", autouse=True)
def _own_temp_folder(tmp_path_factory):
    """With pytest-xdist, each worker's temporary files go to its own folder: some tests list the temp folder to check that
    nothing was left behind, and would otherwise see the files of tests running at the same time."""
    if "PYTEST_XDIST_WORKER" not in os.environ:
        yield
        return
    with pytest.MonkeyPatch.context() as mp:
        base = str(tmp_path_factory.getbasetemp())  # holds every tmp_path, as the system's temp folder does
        for name in ("TMPDIR", "TEMP", "TMP"):
            mp.setenv(name, base)
        mp.setattr(tempfile, "tempdir", base)
        yield


@pytest.fixture(autouse=True)
def _lock_dir(tmp_path_factory, monkeypatch):
    # Package locks are files in a per-user folder; keep the tests' out of the real one (subprocesses inherit this too).
    monkeypatch.setenv("REPROCROWD_LOCK_DIR", str(tmp_path_factory.mktemp("locks")))


@pytest.fixture(autouse=True)
def _snakemake_by_default(request, monkeypatch):
    """The automated workflow's default template depends on whether R is installed; the tests' fake agents write Snakefiles."""
    if "real_default_template" not in request.fixturenames:
        from reprocrowd import scripts

        monkeypatch.setattr(scripts, "default_template", lambda: "snakemake")


@pytest.fixture
def real_default_template():
    """Asks for the default template of this computer."""


@pytest.fixture(autouse=True)
def _fake_snakemake(request, monkeypatch):
    """Snakemake is rarely installed where the tests run: ``snakemake`` is the offline stand-in fake_snakemake.py."""
    if "real_snakemake" not in request.fixturenames:
        import fake_snakemake
        from reprocrowd import run

        find = run.find_program
        monkeypatch.setattr(run, "find_program", lambda name: fake_snakemake.argv() if name == "snakemake" else find(name))


@pytest.fixture
def real_snakemake():
    """Looks for the real snakemake, as the app does."""


@pytest.fixture
def client(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[server]\nregistry = "{_toml_path(tmp_path / "registry.json")}"\n\n[openalex]\napi_key = ""\n\n'
        f'[converters.grobid]\nurl = "http://grobid.test"\n\n'
        '[database]\nurl = "http://db.test"\n\n'
        '[zenodo]\nurl = "http://zenodo.test"\nsandbox_url = "http://sandbox.zenodo.test"\n\n'
        f'[converters.docling]\nargv = ["{sys.executable.replace(chr(92), "/")}", "{_toml_path(HERE / "fake_docling.py")}", "--to", "json", "--output", "{{outdir}}", "{{input}}"]\n\n'
        '[llm]\ndefault_profile = "ok"\n\n'
        + "".join(_profile(m) for m in ("ok", "garbage", "badschema", "fail"))
        + _profile("sleep", timeout=1)
        + "".join(_profile(m) + 'json_schema_argv = ["--json-schema", "{schema}"]\noutput = "claude-json"\n' for m in ("structured", "structured-error"))
        + '\n[agent]\ndefault_profile = "ok"\n'
        + "".join(f'[agent.profiles.{name}]\nargv = ["{sys.executable.replace(chr(92), "/")}", "{_toml_path(HERE / "fake_agent.py")}", "{mode}", "--model", "{{model}}", "--effort", "{{effort}}", "--tools", "{{tools}}"]\nmodel = "fake-agent-1"\neffort = "low"\ntimeout_s = {t}\n'
                  for name, mode, t in (("ok", "ok", 30), ("slow", "slow", 30), ("fail", "fail", 30), ("short", "slow", 1), ("probe", "probe", 30)))
    )
    monkeypatch.setenv("REPROCROWD_CONFIG", str(cfg))
    from reprocrowd.config import file_settings

    file_settings.cache_clear()
    from reprocrowd.api.app import app

    with TestClient(app) as c:
        yield c
    file_settings.cache_clear()


@pytest.fixture
def pkg(client, tmp_path):
    r = client.post("/v1/packages", json={"path": str(tmp_path / "pkg"), "identifier": "10.1371/journal.pbio.1002106"})
    assert r.status_code == 201, r.text
    return r.json()["id"]
