"""Files the script step writes for the code-generation agent, and the format the agent must produce."""
from __future__ import annotations

import math
import re
from decimal import Decimal
from typing import Literal

from pydantic import ConfigDict, Field, StrictFloat, StrictInt, model_serializer, model_validator

from ..numbers import reproduced_decimal
from .common import Identifier, Model, Producer, RecipeUse
from .curation import Ref, Target, TargetBundle, bundle_errors


class Paper(Model):
    doi: str | None = Field(default=None, description="the paper's DOI, if known (the package database requires it)")
    title: str | None = None
    identifier: Identifier | None = None
    identifiers: dict[str, str] = Field(default_factory=dict)


class ItemOrigin(Model):
    """Where a frozen target or plan step came from, recorded when it was frozen. Names the model call that produced a model's
    item, never its prompt, instructions or answer, which stay in the working package."""

    id: str
    source: Literal["manual", "model", "model_edited", "unknown"] = Field(description="manual: added by hand or imported; model: as a "
                                                                                       "model extracted it; model_edited: a model's item a "
                                                                                       "person changed; unknown: not found when frozen")
    run: str | None = Field(default=None, description="the LLM run that extracted it")
    extraction: str | None = Field(default=None, description="the extraction the run read")
    llm_call: str | None = Field(default=None, description="id of the recorded LLM call")
    task: str | None = Field(default=None, description="the call's task (targets, actions)")
    recipe: RecipeUse | None = Field(default=None, description="how the model was asked")
    profile: str | None = Field(default=None, description="name of the LLM profile")
    model_requested: str | None = Field(default=None, description="the model asked for; null: the CLI's default")
    model_reported: str | None = Field(default=None, description="the model the CLI reported it ran, if known")


class LeftOutTarget(Model):
    """A target that was extracted but left out before the check: enough to identify it, without its reported value."""

    id: str
    type: Literal["number", "categorical", "table", "figure"]
    description: str
    refs: list[Ref] = Field(default_factory=list)
    where: list[str] = Field(default_factory=list, description="titles of the sections, figures or tables its refs are in, cut to their first eight words")
    left_out: Literal["entry", "run"] = Field(description="entry: this target was left out; run: its whole LLM run was")
    run: str = Field(description="the LLM run that extracted it")
    reason: str | None = Field(default=None, description="why it was left out, as the person gave it; null: no reason given")


class PassageRef(Model):
    id: str = Field(description="a section, figure or table id of the extraction")
    title: str = Field(description="the section title, or the figure's or table's label")


class ExtractionScope(Model):
    """What one LLM run that extracted targets was shown of its extraction."""

    run: str
    extraction: str
    whole_document: bool = Field(description="the run was shown the whole extraction")
    sections: list[str] = Field(default_factory=list, description="sections chosen for the run (empty for the whole document)")
    items: list[str] = Field(default_factory=list, description="single sentences, figures or tables chosen for the run")
    not_shown: list[PassageRef] | None = Field(default=None, description="sections (not shown in full), figures and tables of the extraction "
                                                                          "the run was not shown; null: not known (the extraction can no longer be read)")
    left_out: bool = Field(default=False, description="the whole run was left out")

    @model_validator(mode="after")
    def _whole_means_no_choice(self):
        if self.whole_document != (not self.sections and not self.items):
            raise ValueError("whole_document is true exactly when no sections or items were chosen")
        return self


class TargetSelection(Model):
    """Which extracted targets were checked, recorded when the targets were frozen. Selecting everything that was extracted cannot
    show that extraction found every result in the paper: that stays unknown."""

    policy: Literal["reprocrowd-selection/1"] = "reprocrowd-selection/1"
    selected: list[str] = Field(description="ids of the targets checked (the results)")
    by_hand: list[str] = Field(default_factory=list, description="selected targets added by hand or imported, not extracted by a model run")
    left_out: list[LeftOutTarget] = Field(default_factory=list, description="extracted targets left out before the check; deleted "
                                                                             "targets leave no record")
    extraction_runs: list[ExtractionScope] = Field(default_factory=list, description="the LLM runs that extracted targets and what they were shown")


class ResultsSchema(Model):
    """results_schema.json: the enabled targets at the time the master script was created. The list is called
    "results", as in the package database's format."""

    schema_version: Literal["1.1"] = "1.1"
    paper: Paper
    results: list[Target] = Field(description="the targets")
    bundles: list[TargetBundle] = Field(default_factory=list, description="the findings the targets belong to, and the bundles that enclose those")
    target_set_sha256: str | None = Field(default=None, description="hash of the targets alone (set when they are frozen without a master script)")
    disabled_targets: list[str] = Field(default_factory=list, description="ids of targets disabled when the targets were frozen")
    selection: TargetSelection | None = Field(default=None, description="which extracted targets were checked and which were left out, "
                                                                     "and why; null: recorded before this was kept")
    producer: Producer | None = Field(default=None, description="the tool that froze the targets; null: not recorded")
    origins: list[ItemOrigin] | None = Field(default=None, description="where each result came from, in the order of results; null: not "
                                                                        "recorded (every origin unknown)")

    @model_validator(mode="after")
    def _one_origin_per_result(self):
        if self.origins is not None and [o.id for o in self.origins] != [t.id for t in self.results]:
            raise ValueError("origins must name the results, one each, in their order")
        return self

    @model_validator(mode="after")
    def _bundles_resolve(self):
        if errors := bundle_errors(self.bundles, self.results):
            raise ValueError("; ".join(errors))
        return self

    @model_serializer(mode="wrap")
    def _omit_empty(self, handler):
        data = handler(self)  # files written by the script step keep their format
        if not data.get("disabled_targets"):
            data.pop("disabled_targets", None)
        for key in ("selection", "producer", "origins"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


class PlanStep(Model):
    id: str = Field(description="L01… load steps, A… actions, OUT the results step")
    kind: Literal["load", "transform", "analysis", "results"]
    summary: str
    refs: list[Ref] = Field(default_factory=list)
    note: str | None = Field(default=None, description="the action's note: anything beyond the referenced text, or where an unreferenced action comes from")
    inputs: list[str] = Field(default_factory=list, description="package-relative paths of input files")
    produces: list[str] = Field(default_factory=list, description="target ids")


class AnalysisPlan(Model):
    """analysis_plan.json: load steps, enabled actions and the results step, as a flat list. Which step uses which is the
    workflow code's (_targets.R, Snakefile)."""

    schema_version: Literal["1.2"] = "1.2"
    steps: list[PlanStep]
    producer: Producer | None = Field(default=None, description="the tool that wrote the plan; null: not recorded")
    origins: list[ItemOrigin] | None = Field(default=None, description="where each action step came from (load steps and the results "
                                                                        "step are generated); null: not recorded (every origin unknown)")

    @model_validator(mode="after")
    def _one_origin_per_action(self):
        actions = [s.id for s in self.steps if s.kind not in ("load", "results")]
        if self.origins is not None and [o.id for o in self.origins] != actions:
            raise ValueError("origins must name the action steps, one each, in their order")
        return self


OutputValue = StrictFloat | StrictInt | str | None


_PLAIN_DECIMAL = re.compile(r"-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")


class OutputResult(Model):
    id: str = Field(description="target id")
    value: OutputValue = Field(default=None, description="number/categorical targets; unrounded")
    table: list[list[OutputValue]] | None = Field(default=None, description="table targets; same layout as expected")
    unit: Literal["%", "proportion"] | None = Field(default=None, description="scalar number targets reported in %: the scale of value. Table cells are compared as written, without unit scaling")
    interval: tuple[str, str] | None = Field(
        default=None, description="number targets: [low, high], decimal strings, when the value is known only to its printed precision (a "
        "value printed to a console, or derived from rounded values): the true value lies in this closed range. If only part of the "
        "range matches, an equality or approximation agrees when the range contains the paper's printed value and differs "
        "if the ranges only touch at a rounding tie. Other partial overlaps are inconclusive at the printed precision. "
        "Set only by the app for Track A's console and derived values: results a recreation script writes must omit it (an output "
        "error, and the value is compared as written). The comparison policy in docs/contracts.md describes the separate exploratory tolerance.")
    file: str | None = Field(default=None, description="figure targets: package-relative image path")
    step: str | None = Field(default=None, description="plan step that produced it")
    note: str | None = None

    @model_validator(mode="after")
    def _interval(self):
        if isinstance(self.value, float) and not math.isfinite(self.value):
            raise ValueError("value must be finite")
        if self.table is not None:
            for row in self.table:
                for cell in row:
                    if isinstance(cell, float) and not math.isfinite(cell):
                        raise ValueError("table cell values must be finite")
        if self.interval is None:
            return self
        if not all(_PLAIN_DECIMAL.fullmatch(x) for x in self.interval):
            raise ValueError("interval needs two plain decimal numbers")
        try:
            value = reproduced_decimal(self.value)
        except ValueError as error:
            raise ValueError("an interval needs a numeric value") from error
        lo, hi = (Decimal(x) for x in self.interval)
        if not lo <= value <= hi:
            raise ValueError("the value must lie in its interval")
        return self


class ReproducedOutput(Model):
    """outputs/results.json, written by the reproduction code."""

    schema_version: Literal["1.0"] = "1.0"
    results: list[OutputResult]


class InputEntry(Model):
    path: str
    role: str
    note: str = ""
    used: bool = True
    archive: str | None = Field(default=None, description="path of the zip archive it was unpacked from")


class InputsList(Model):
    """inputs.json: the input files (also in datapackage.json), in the package database's format. A copy that leaves the
    inputs out lists none: excluded-files.json identifies them."""

    schema_version: Literal["1.0"] = "1.0"
    inputs: list[InputEntry]


class ExcludedFile(Model):
    name: str
    path: str
    kind: str
    group: str = Field(description="the group of files it was left out with (inputs)")
    bytes: int = Field(ge=0)
    hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    origin: dict | None = Field(default=None, description="where the file came from, as the package records it")


class ExcludedFiles(Model):
    """excluded-files.json: in a copy of the ZIP that leaves files out, the files of the package it doesn't hold. Their contents
    and notes are not in the copy; their paths and hashes still appear where the reproduction describes how it was made
    (evidence/execution.json, original_code.json, repairs/patch.json, report.html)."""

    schema_version: Literal["1.0"] = "1.0"
    note: str
    files: list[ExcludedFile]


class LicenseEntry(Model):
    # The JSON Schema states the same rule as _rights_match_license, for schema-only consumers.
    model_config = ConfigDict(extra="forbid", json_schema_extra={"allOf": [
        {"if": {"properties": {"rights": {"const": "third-party"}}}, "then": {"properties": {"license": {"type": "null"}}}},
        {"if": {"properties": {"rights": {"const": "ours"}}}, "then": {"properties": {"license": {"type": "string"}}, "required": ["license"]}},
    ]})

    path: str = Field(description="archive-relative path")
    kind: str = Field(description="resource kind (fulltext, input, script, output, report, …)")
    rights: Literal["ours", "third-party"] = Field(description="ours: authored for this reproduction; third-party: the article's or the source's")
    license: str | None = Field(default=None, min_length=1, description="SPDX id of the licence we grant; null for third-party material (see source_license)")
    source_license: str | None = Field(default=None, description="licence of third-party material in this file, as reported by the source")
    source: str | None = Field(default=None, description="origin of third-party material in this file (DOI, URL or repository id)")
    note: str = ""

    @model_validator(mode="after")
    def _rights_match_license(self):
        if (self.rights == "third-party") != (self.license is None):
            raise ValueError(f"{self.path}: third-party files have no licence of ours (license null); our own files need one")
        return self


class LicenseMap(Model):
    """licenses.json (written with the archive): which licence applies to which file. Our licence covers only our own
    contribution; third-party articles, data and code keep their original terms."""

    schema_version: Literal["1.0"] = "1.0"
    policy: Literal["reprocrowd-licensing/1"] = Field(description="version of the licence policy")
    rules: dict[str, str] = Field(description="the policy in words, by category")
    paper_license: str | None = Field(default=None, description="the article's licence as reported by OpenAlex; null = unknown")
    files: list[LicenseEntry]
