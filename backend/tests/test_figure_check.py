"""Offline checks for advisory figure comparisons."""
import io
import json
import sys
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from typer.testing import CliRunner

from conftest import FIXTURES
from reprocrowd import cli, evidence, figure_check, jobs, llm, locks
from reprocrowd.compare import compare
from reprocrowd.config import LlmProfile, settings
from reprocrowd.curation import Curation
from reprocrowd.errors import ApiError
from reprocrowd.library import Workspace
from reprocrowd.package import dump_json
from reprocrowd.schemas.comparison import CompareSettings
from test_api import problem
from test_original_code_e2e import attest, confined, figure_package, put_original, report
from test_original_code_stage1 import pkg_a

ANSWER = {"judgement": "differs", "differences": ["Group A rises instead of falling."],
          "confidence": "high", "summary": "The trends differ."}


@pytest.fixture
def vision(client, monkeypatch):
    profile = LlmProfile(argv=["codex", "exec", "--model", "{model}", "--effort", "{effort}"], model="test", effort="high")
    monkeypatch.setitem(settings().llm_profiles, "vision", profile)
    # Even tests exercising the real call recorder can only start a short Python stub.
    monkeypatch.setattr(llm, "resolve_argv", lambda argv: [sys.executable, "-c", f"print({json.dumps(ANSWER)!r})"])


def image_bytes(fmt="PNG", size=(10, 5)):
    buf = io.BytesIO()
    Image.new("RGB", size, "red").save(buf, fmt)
    return buf.getvalue()


def record(pkg, *suffixes):
    targets, results = [], []
    for suffix in suffixes:
        target = Curation(pkg, "targets").add({"type": "figure", "description": "Plot", "unreferenced": True, "note": "Figure"})
        targets.append(target)
        original = pkg.path(f"targets/figures/{target.id}.png")
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_bytes(image_bytes())
        if suffix:
            path = f"outputs/plot-{target.id}.{suffix}"
            pkg.path(path).parent.mkdir(exist_ok=True)
            pkg.path(path).write_bytes(image_bytes())
            results.append({"id": target.id, "file": path})
    pkg.path("comparison.json").write_bytes(dump_json(compare(targets, {"results": results}, CompareSettings())))


def test_call_record_and_public_files(confined, pkg_a, tmp_path, vision):
    url = figure_package(confined, pkg_a, tmp_path)
    put_original(pkg_a, image_bytes())
    assert attest(confined, url).status_code == 200
    report(confined, url)

    def public_files():
        archive = confined.put(url + "/archive")
        assert archive.status_code in (200, 201), archive.text
        with zipfile.ZipFile(pkg_a.path(archive.json()["path"])) as z:
            assert not any(name.startswith(("jobs/", "llm-calls/")) for name in z.namelist())
            return z.namelist()

    def snapshot():
        return {name: pkg_a.path(name).read_bytes() for name in
                ("comparison.json", "verdict.json", "attestations.json", "datapackage.json", "report.html")}

    names = public_files()
    before = snapshot()
    endpoint = url + "/figures/comparison"
    assert confined.get(endpoint).json()["figures"] == []
    body = {"llm_profile": "vision", "llm_model": "chosen", "targets": ["T001"]}
    result = confined.post(endpoint, json=body)
    assert result.status_code == 200, result.text
    item, = result.json()["figures"]
    assert item["target"] == "T001" and item["model"] == "chosen" and not item["stale"]
    assert item["original_sha256"] == evidence.digest(pkg_a, "targets/figures/T001.png")
    assert item["reproduced_sha256"] == evidence.digest(pkg_a, "outputs/figures/T001.png")
    stored, = pkg_a.read_json("jobs/figures/comparison.json")["figures"]
    assert stored == {k: v for k, v in item.items() if k != "stale"}
    call = pkg_a.read_json(f"llm-calls/{item['call']}/call.json")
    assert call["task"] == "interpretation" and call["template"] == "default"
    argv = call["argv"]
    folder = Path(argv[3]).parent
    assert argv[:7] == ["codex", "exec", "-i", str(folder / "original.png"), "-i", str(folder / "reproduced.png"), "--model"]
    assert not folder.exists() and not folder.is_relative_to(pkg_a.root)
    assert confined.get(endpoint).json() == result.json() == confined.post(endpoint, json=body).json()
    assert len(list(pkg_a.path("llm-calls").glob("*/call.json"))) == 1
    assert snapshot() == before
    assert public_files() == names


def test_preconditions(client, pkg_a, vision, monkeypatch):
    url = f"/v1/packages/{pkg_a.id}/figures/comparison"
    body = {"llm_profile": "vision"}
    problem(client.post(url, json=body), 409, "comparison_missing")
    record(pkg_a, "png")
    assert llm.takes_images("vision") and not llm.takes_images("ok")
    with pytest.raises(ApiError) as error:
        llm.run(pkg_a, "interpretation", "test", profile_name="ok", instructions="", template="default", images=[Path("test.png")])
    assert error.value.code == "images_unsupported" and error.value.status == 409
    monkeypatch.setattr(llm, "run", lambda *a, **kw: pytest.fail("unexpected call"))
    problem(client.post(url, json={}), 409, "images_unsupported")
    with locks.file_lock(locks.automation_slot(pkg_a.root)):
        problem(client.post(url, json=body), 409, "automation_running")
    monkeypatch.setattr(jobs, "active", lambda pkg: SimpleNamespace(id="job", type="run"))
    problem(client.post(url, json=body), 409, "job_running")


def test_link_cannot_redirect_advice_to_the_recorded_comparison(pkg_a, vision, monkeypatch):
    record(pkg_a, "png")
    before = pkg_a.path("comparison.json").read_bytes()
    folder = pkg_a.path("jobs/figures")
    folder.parent.mkdir(exist_ok=True)
    try:
        folder.symlink_to(pkg_a.root, target_is_directory=True)
    except OSError:
        pytest.skip("This system cannot create directory links")
    monkeypatch.setattr(llm, "run", lambda *a, **kw: pytest.fail("unexpected call"))
    assert not figure_check.load(pkg_a).figures
    with pytest.raises(ApiError) as error:
        figure_check.compare(pkg_a, profile="vision")
    assert error.value.code == "package_invalid"
    assert pkg_a.path("comparison.json").read_bytes() == before


def test_stale_and_unreadable(pkg_a, vision, monkeypatch):
    record(pkg_a, "png")
    handle = Workspace().package(pkg_a.id)
    first, = handle.compare_figures(profile="vision").figures
    assert not first.stale
    for path in ("targets/figures/T001.png", "outputs/plot-T001.png"):
        pkg_a.path(path).write_bytes(image_bytes(size=(15, 15)))
        assert handle.figure_comparison().figures[0].stale
        current, = handle.compare_figures(profile="vision").figures
        assert not current.stale and current.call != first.call
        first = current
    with monkeypatch.context() as mp:
        mp.setattr(llm, "load_prompt", lambda name: "Changed $schema")
        assert handle.figure_comparison().figures[0].stale
    with monkeypatch.context() as mp:
        mp.setattr(figure_check, "json_schema_text", lambda name: "{}")
        assert handle.figure_comparison().figures[0].stale
    Curation(pkg_a, "targets").delete("T001")
    assert handle.figure_comparison().figures[0].stale
    pkg_a.path(figure_check.FILE).write_bytes(b"broken")
    assert handle.figure_comparison().figures == []


def test_missing_unsupported_and_damaged_images(pkg_a, vision, monkeypatch):
    record(pkg_a, "png", "svg", "png", None, "pdf", "png")
    pkg_a.path("targets/figures/T001.png").unlink()
    pkg_a.path("outputs/plot-T002.svg").write_bytes(b"<svg/>")
    pkg_a.path("outputs/plot-T003.png").write_bytes(b"broken")
    pkg_a.path("outputs/plot-T005.pdf").write_bytes(b"broken")
    pkg_a.path("outputs/plot-T006.png").write_bytes(image_bytes(size=(100, 100)))
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    monkeypatch.setattr(llm, "run", lambda *a, **kw: pytest.fail("unexpected call"))
    result = figure_check.compare(pkg_a, profile="vision")
    assert result.figures == []
    reasons = {s.target: s.reason.lower() for s in result.skipped}
    for tid, word in enumerate(("original", "svg", "image", "reproduced", "image", "image"), 1):
        assert word in reasons[f"T{tid:03}"]


def test_a_failed_read_never_replaces_the_saved_results(pkg_a, vision, monkeypatch):
    record(pkg_a, "png", "png")
    figure_check.compare(pkg_a, profile="vision", only=["T001"])
    saved = pkg_a.path(figure_check.FILE).read_bytes()

    real = Path.read_bytes

    def unreadable(path):
        if path.name == "comparison.json" and path.parent.name == "figures":
            raise PermissionError(13, "locked")
        return real(path)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_bytes", unreadable)
        for read in (figure_check.load, lambda pkg: figure_check.compare(pkg, profile="vision")):
            with pytest.raises(ApiError, match="could not be read"):
                read(pkg_a)
    assert pkg_a.path(figure_check.FILE).read_bytes() == saved


def test_unknown_targets_are_named(pkg_a, vision, monkeypatch):
    record(pkg_a, "png")
    monkeypatch.setattr(llm, "run", lambda *a, **kw: pytest.fail("unexpected call"))
    skipped, = figure_check.compare(pkg_a, profile="vision", only=["T999"]).skipped
    assert skipped.target == "T999" and "no enabled figure" in skipped.reason


def test_a_pdf_with_several_pages_is_skipped(pkg_a, vision, monkeypatch):
    import pypdfium2 as pdfium

    record(pkg_a, "pdf")
    doc = pdfium.PdfDocument.new()
    for _ in range(2):
        doc.new_page(20, 20)
    doc.save(pkg_a.path("outputs/plot-T001.pdf"))
    monkeypatch.setattr(llm, "run", lambda *a, **kw: pytest.fail("unexpected call"))
    skipped, = figure_check.compare(pkg_a, profile="vision").skipped
    assert "2 pages" in skipped.reason


def test_images_and_selected_targets(pkg_a, vision, monkeypatch):
    record(pkg_a, "png", "jpeg", "tif", "pdf")
    monkeypatch.setattr(tempfile, "tempdir", str(pkg_a.root))
    for i in range(2, 5):
        Image.new("RGBA", (30, 15), (10, 50, 90, 0)).save(pkg_a.path(f"targets/figures/T{i:03}.png"))
    pkg_a.path("outputs/plot-T002.jpeg").write_bytes(image_bytes("JPEG", (2500, 100)))
    pkg_a.path("outputs/plot-T003.tif").write_bytes(image_bytes("TIFF"))
    pkg_a.path("outputs/plot-T004.pdf").write_bytes((FIXTURES / "paper.pdf").read_bytes())
    sizes = []

    def run(pkg, task, prompt, **kw):
        assert kw["no_tools"] and not kw["read_files"] and kw["boundary"].backend == "original_code"
        assert task == "interpretation" and kw["schema"] == "figure-comparison-llm-output"
        assert figure_check.json_schema_text(kw["schema"]) in prompt
        assert not kw["cwd"].is_relative_to(pkg.root)
        assert kw["images"] == [kw["cwd"] / "original.png", kw["cwd"] / "reproduced.png"]
        with Image.open(kw["images"][0]) as original, Image.open(kw["images"][1]) as reproduced:
            assert original.mode == reproduced.mode == "RGB" and original.format == reproduced.format == "PNG"
            assert original.getpixel((0, 0)) == (255, 255, 255)
            sizes.append(reproduced.size)
        return SimpleNamespace(id=str(len(sizes)), model="test", output=json.dumps(ANSWER), output_format="text")

    monkeypatch.setattr(llm, "run", run)
    targets = ["T002", "T003", "T004"]
    result = figure_check.compare(pkg_a, profile="vision", only=targets)
    assert [item.target for item in result.figures] == targets and not result.skipped
    assert sizes[:2] == [(2000, 80), (10, 5)] and max(sizes[2]) <= 2000


def test_failed_calls_and_cancellation_keep_earlier_results(pkg_a, vision, monkeypatch):
    record(pkg_a, *["png"] * 5)
    replies = iter(["no JSON", json.dumps(ANSWER | {"extra": True}), ApiError(502, "llm_call_failed", "Call failed"),
                    json.dumps(ANSWER), ApiError(409, "llm_call_cancelled", "Cancelled")])

    def run(*a, **kw):
        reply = next(replies)
        if isinstance(reply, ApiError):
            raise reply
        return SimpleNamespace(id="call", model="test", output=reply, output_format="text")

    monkeypatch.setattr(llm, "run", run)
    result = figure_check.compare(pkg_a, profile="vision", only=["T001", "T002", "T003"])
    assert [s.target for s in result.skipped if s.reason] == ["T001", "T002", "T003"]
    assert not result.figures
    with pytest.raises(ApiError) as error:
        figure_check.compare(pkg_a, profile="vision", only=["T004", "T005"])
    assert error.value.code == "llm_call_cancelled"
    assert [item.target for item in figure_check.load(pkg_a).figures] == ["T004"]


def test_cli(monkeypatch):
    monkeypatch.setattr(cli, "call", lambda method, path, body=None, **kw: [method, path, body])
    runner = CliRunner()
    endpoint = "/packages/p/figures/comparison"
    result = runner.invoke(cli.app, ["figures", "compare", "p", "T001", "T002", "--profile", "vision", "--model", "chosen"])
    assert json.loads(result.stdout) == ["POST", endpoint, {"targets": ["T001", "T002"], "llm_profile": "vision", "llm_model": "chosen"}]
    assert json.loads(runner.invoke(cli.app, ["figures", "compare", "p"]).stdout)[2]["targets"] is None
    assert json.loads(runner.invoke(cli.app, ["figures", "comparison", "p"]).stdout) == ["GET", endpoint, None]
