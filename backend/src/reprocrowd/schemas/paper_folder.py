"""paper.json: the folder that holds one paper's packages, one per track."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from .badges import BadgeKind
from .common import Identifier
from .manifest import unsafe_parts


class PaperFile(BaseModel):
    """``paper.json`` in a reproduction folder."""

    model_config = {"extra": "forbid"}

    schema_version: Literal["1"] = "1"
    identifier: Identifier | None = None
    created_at: datetime
    packages: dict[Literal["recreation", "original_code"], str] = Field(description="track → the sub-folder (one path component) that "
                                                                                    "holds its package", min_length=1)

    def folder(self, root: Path, track: str) -> Path | None:
        name = self.packages.get(track)  # type: ignore[call-overload]
        if not name or name == "." or "/" in name or "\\" in name or unsafe_parts([name]):
            return None
        return root / name


class PaperChecks(BaseModel):
    """Local preferences beside paper.json. Never part of either package or consent for a run. Version 2 allows no checks: the
    desktop app creates a paper with an empty list, and its checks are added on its page. Leaving ``checks`` out, or a folder
    without this file, gives the default. ``papers.summary`` reads a version 1 file, which names at least one check, as
    version 2; this model itself accepts only version 2."""

    model_config = {"extra": "forbid"}
    schema_version: Literal["2"] = "2"
    checks: list[BadgeKind] = Field(default=["computational", "recreation"],
                                    description="the checks of interest; may be empty (what the desktop app sends for a new paper). "
                                                "Left out, or a folder without this file, gives the default")
