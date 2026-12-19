"""Badges for a paper's three checks, and other_track.json: the other track's badges as a report shows them."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from .common import Model
from .original_code import PackageStatus

BadgeKind = Literal["computational", "descriptive", "recreation"]
BadgeLevel = Literal["earned", "partial", "not_earned", "not_assessed"]


class Badge(Model):
    """One check's badge. The award rules are provisional (see docs/contracts.md); a badge is never a certificate."""

    model_config = ConfigDict(json_schema_extra={  # the validator below, for consumers of the published schema
        "if": {"required": ["certified"], "properties": {"certified": {"type": "string"}}},
        "then": {"properties": {"kind": {"const": "computational"}, "machine": {"const": True}}},
    })

    kind: BadgeKind = Field(description="computational: the authors' code reproduces the paper's results; descriptive: the paper describes "
                                        "what the code does (advisory, machine-assessed); recreation: an analysis rebuilt from the paper "
                                        "reproduces them")
    level: BadgeLevel
    line: str = Field(description="one sentence on what earned this level")
    machine: bool = Field(description="rests on an AI model's work that no person has reviewed")
    certified: PackageStatus | None = Field(default=None, description="computational, while machine-generated: the status of the certified verdict "
                                                            "(verdict.json), which stands until a person reviews the model's work")

    @model_validator(mode="after")
    def _certified_only_for_machine_computational(self):
        if self.certified is not None and not (self.kind == "computational" and self.machine):
            raise ValueError("certified is given only for a machine-generated computational badge")
        return self


class OtherTrack(Model):
    """other_track.json: the other track's package of the same paper (from paper.json in the parent folder) and its badges,
    as they stood when this package's report was written. Absent when the package is not in a paper folder with another track."""

    model_config = ConfigDict(json_schema_extra={  # the validators below, as far as JSON Schema can say them (not: repeated kinds)
        "if": {"properties": {"track": {"const": "recreation"}}},
        "then": {"properties": {"badges": {"maxItems": 1, "items": {"properties": {"kind": {"const": "recreation"}}}}}},
        "else": {"properties": {"badges": {"maxItems": 2, "items": {"properties": {"kind": {"enum": ["computational", "descriptive"]}}}}}},
    })

    schema_version: Literal["1"] = "1"
    package_id: str
    track: Literal["original_code", "recreation"]
    folder: str = Field(pattern=r"^[^/\\]+$", json_schema_extra={"not": {"enum": [".", ".."]}},
                        description="its sub-folder in the paper folder (one path component)")
    taken_at: datetime
    current: bool = Field(description="its recorded result was current then (the checks archiving makes passed)")
    has_report: bool = Field(description="it had a report.html then (the report links to it, except in the ZIP)")
    badges: list[Badge] = Field(description="original_code: computational and descriptive; recreation: recreation. Not assessed while "
                                            "the result is not current")

    @field_validator("folder")
    @classmethod
    def _one_component(cls, v: str) -> str:
        if v in (".", ".."):
            raise ValueError("folder is one sub-folder of the paper folder")
        return v

    @model_validator(mode="after")
    def _badges_match_the_track(self):
        kinds = [b.kind for b in self.badges]
        allowed = {"computational", "descriptive"} if self.track == "original_code" else {"recreation"}
        if len(set(kinds)) != len(kinds) or not set(kinds) <= allowed:
            raise ValueError(f"badges of a {self.track} package: at most one each of {sorted(allowed)}")
        return self
