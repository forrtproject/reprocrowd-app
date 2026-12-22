"""Local advice for a person comparing a published figure with its reproduction."""
from __future__ import annotations

import hashlib
import tempfile
import warnings
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from threading import Event
from typing import Literal

from PIL import Image
from pydantic import Field, ValidationError

from . import attestations, evidence, jobs, llm, locks, recreation, versions
from .curation import Curation
from .errors import ApiError, conflict, pydantic_errors
from .package import Package, atomic_write, dump_json
from .pdfium import open_pdf
from .schemas import json_schema_text
from .schemas.common import Model, now
from .schemas.figure_comparison import FigureComparisonLlmOutput

FILE = "jobs/figures/comparison.json"
LLM_OUTPUT_SCHEMA = "figure-comparison-llm-output"
MAX_SIDE = 2000


class FigureComparison(FigureComparisonLlmOutput):
    target: str
    original_sha256: str
    reproduced_sha256: str
    prompt_sha256: str
    call: str
    model: str
    compared_at: datetime
    stale: bool = False


class SkippedFigure(Model):
    target: str
    reason: str


class FigureComparisons(Model):
    schema_version: Literal["1"] = "1"
    figures: list[FigureComparison] = Field(default_factory=list)
    skipped: list[SkippedFigure] = Field(default_factory=list)


def _prompt() -> tuple[str, str]:
    text = llm.render(llm.load_prompt("figure_comparison"), {"schema": json_schema_text(LLM_OUTPUT_SCHEMA)}, required=("schema",))
    return text, "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def _figures(pkg: Package) -> dict[str, str | None]:
    """Enabled targets and the files named by the recorded comparison, if any."""
    if versions.regular_stat(pkg.root.resolve(), pkg.path("comparison.json")) is None:
        raise conflict("comparison_missing", "Create the report first to record a comparison.")
    try:
        comparison = versions.read("comparison", pkg.read_json("comparison.json"))
    except (OSError, ValueError) as e:
        raise conflict("comparison_missing", "Cannot read the recorded comparison. Create the report again.") from e
    paths = {row.target: row.reproduced_text for row in comparison.rows if row.status == "figure"}
    return {t.id: paths.get(t.id) for t, _ in Curation(pkg, "targets").effective() if t.type == "figure"}


def _digest(pkg: Package, rel: str | None, which: str) -> str:
    if not rel or versions.regular_stat(pkg.root.resolve(), pkg.path(rel)) is None:
        raise ValueError(f"No {which} figure is available.")
    suffix = Path(rel).suffix.lower()
    if suffix not in {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".pdf"}:
        raise ValueError(f"Unsupported {which} figure format ({suffix or 'no extension'}).")
    digest = evidence.digest(pkg, rel)
    if digest is None:
        raise ValueError(f"The {which} figure is missing.")
    return digest


def _result_path(pkg: Package) -> Path:
    # A link from jobs/figures to the package root would replace the recorded comparison.
    path = pkg.path(FILE)
    if path.resolve() != pkg.root.resolve() / FILE:
        raise conflict("package_invalid", "The local figure comparison must be stored under jobs/figures without links.")
    return path


def _saved(pkg: Package) -> FigureComparisons:
    try:
        path = _result_path(pkg)
        if path.is_file():
            return FigureComparisons.model_validate_json(path.read_bytes())
    except (ApiError, ValueError):
        pass  # not a file this version wrote
    except OSError as e:  # raised, so that saving never replaces results it couldn't read
        raise conflict("package_invalid", f"The saved figure comparisons could not be read ({e.strerror or e}).") from e
    return FigureComparisons()


def load(pkg: Package) -> FigureComparisons:
    saved = _saved(pkg)
    if not saved.figures:
        return saved
    try:
        paths = _figures(pkg)
    except (ApiError, OSError, ValueError):
        paths = {}
    _, prompt_sha256 = _prompt()
    for item in saved.figures:
        try:
            item.stale = (item.prompt_sha256 != prompt_sha256 or not paths.get(item.target)
                          or item.original_sha256 != _digest(pkg, attestations.original_path(item.target), "original")
                          or item.reproduced_sha256 != _digest(pkg, paths[item.target], "reproduced"))
        except (ApiError, OSError, ValueError):
            item.stale = True
    return saved


def _ensure_idle(pkg: Package, in_workflow: bool) -> None:
    jobs.ensure_idle(pkg)
    if not in_workflow and locks.probe(locks.automation_slot(pkg.root)):
        raise conflict("automation_running", "Wait for the automated workflow to finish before comparing figures.")


def _save(pkg: Package, result: FigureComparison, in_workflow: bool) -> None:
    # Another request may have finished a different figure while the model ran.
    with pkg.locked():
        _ensure_idle(pkg, in_workflow)
        by_target = {item.target: item for item in _saved(pkg).figures}
        by_target[result.target] = result
        saved = FigureComparisons(figures=list(by_target.values()))
        data = saved.model_dump(mode="json", exclude={"skipped": True, "figures": {"__all__": {"stale"}}})
        atomic_write(_result_path(pkg), dump_json(data))


def _png(source: Path, destination: Path) -> None:
    try:
        if source.suffix.lower() == ".pdf":
            with open_pdf(source) as doc:
                if len(doc) != 1:
                    raise ValueError(f"The PDF has {len(doc)} pages, so which one shows the figure is unknown.")
                page = doc[0]
                image = page.render(scale=MAX_SIDE / max(page.get_size())).to_pil()
        else:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                image = Image.open(source, formats=("PNG", "JPEG", "TIFF"))
        with image:
            image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
            rgba = image.convert("RGBA")
            white = Image.new("RGB", rgba.size, "white")
            white.paste(rgba, mask=rgba.getchannel("A"))
            white.save(destination, format="PNG")
    except Exception as e:
        # Pillow and PDFium raise different exceptions for damaged files and oversized images.
        raise ValueError(f"Cannot read the {destination.stem} figure as an image. {e}") from e


def compare(pkg: Package, *, profile: str | None = None, model: str | None = None, cancel: Event | None = None,
            only: Sequence[str] | None = None, in_workflow: bool = False) -> FigureComparisons:
    """Ask once per new or changed pair. Save each answer before starting the next call.
    The automated workflow sets ``in_workflow`` when it already holds the workflow lock."""
    _ensure_idle(pkg, in_workflow)
    llm.require_images(profile)
    paths = _figures(pkg)
    _result_path(pkg)
    prompt, prompt_sha256 = _prompt()
    boundary = recreation.access(pkg)
    temp_parent = pkg.root.parent if Path(tempfile.gettempdir()).resolve().is_relative_to(pkg.root.resolve()) else None
    saved = {item.target: item for item in _saved(pkg).figures}
    skipped = [SkippedFigure(target=t, reason="There is no enabled figure target with this id.") for t in dict.fromkeys(only or ()) if t not in paths]
    for target, reproduced in paths.items():
        if only is not None and target not in only:
            continue
        if cancel is not None and cancel.is_set():
            raise conflict("llm_call_cancelled", "The figure comparison was cancelled.")
        _ensure_idle(pkg, in_workflow)
        original = attestations.original_path(target)
        try:
            original_sha256 = _digest(pkg, original, "original")
            reproduced_sha256 = _digest(pkg, reproduced, "reproduced")
            previous = saved.get(target)
            if (previous and previous.original_sha256 == original_sha256 and previous.reproduced_sha256 == reproduced_sha256
                    and previous.prompt_sha256 == prompt_sha256):
                continue
            with tempfile.TemporaryDirectory(prefix="reprocrowd-figures-", dir=temp_parent) as directory:
                cwd = Path(directory)
                images = [cwd / "original.png", cwd / "reproduced.png"]
                _png(pkg.path(original), images[0])
                _png(pkg.path(reproduced), images[1])
                call = llm.run(pkg, "interpretation", prompt, profile_name=profile, instructions="", template="default",
                               read_files=False, schema=LLM_OUTPUT_SCHEMA, model=model, cwd=cwd, cancel=cancel,
                               boundary=boundary, no_tools=True, images=images)
            answer = FigureComparisonLlmOutput.model_validate(llm.output_json(call))
        except ApiError as e:
            if e.code == "llm_call_cancelled":
                raise
            skipped.append(SkippedFigure(target=target, reason=e.message))
            continue
        except ValidationError as e:
            skipped.append(SkippedFigure(target=target, reason="Invalid model answer. " + " ".join(pydantic_errors(e))))
            continue
        except (OSError, ValueError) as e:
            skipped.append(SkippedFigure(target=target, reason=str(e)))
            continue
        _save(pkg, FigureComparison(**answer.model_dump(), target=target, original_sha256=original_sha256,
                                    reproduced_sha256=reproduced_sha256, prompt_sha256=prompt_sha256,
                                    call=call.id, model=call.model, compared_at=now()), in_workflow)
    result = load(pkg)
    result.skipped = skipped
    return result
