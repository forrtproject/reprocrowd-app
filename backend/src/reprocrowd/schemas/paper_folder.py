"""paper.json: the folder that links a paper’s extraction and track packages."""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, WithJsonSchema

from .badges import BadgeKind
from .common import Identifier
from .manifest import unsafe_parts

# Single safe cross-platform path component: no Windows-invalid chars, control chars, trailing dots/spaces,
# ".", "..", or reserved Windows device names (CON, PRN, AUX, NUL, COM1-9, LPT1-9).
_FOLDER_PATTERN = r'^([^<>:"/\\|?*\x00-\x1f. ]|[^<>:"/\\|?*\x00-\x1f][^<>:"/\\|?*\x00-\x1f]*[^<>:"/\\|?*\x00-\x1f. ])$'
_WINDOWS_RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$", re.IGNORECASE)


def _check_folder_name(value: str) -> str:
    if value in (".", "..") or _WINDOWS_RESERVED.match(value) or unsafe_parts([value]):
        raise ValueError(f"unsafe folder name: {value!r}")
    return value


FolderName = Annotated[
    str,
    Field(min_length=1, pattern=_FOLDER_PATTERN),
    AfterValidator(_check_folder_name),
    WithJsonSchema({
        "type": "string",
        "minLength": 1,
        "pattern": _FOLDER_PATTERN,
        "not": {"pattern": r"^(?:\.{1,2}|(?:[Cc][Oo][Nn]|[Pp][Rr][Nn]|[Aa][Uu][Xx]|[Nn][Uu][Ll]|[Cc][Oo][Mm][1-9]|[Ll][Pp][Tt][1-9])(?:\..*)?)$"},
    }),
]


class PaperFile(BaseModel):
    """``paper.json`` in a reproduction folder."""

    model_config = {"extra": "forbid"}

    schema_version: Literal["2"] = "2"
    identifier: Identifier | None = None
    created_at: datetime
    packages: dict[Literal["recreation", "original_code"], FolderName] = Field(description="track → the sub-folder (one path component) that "
                                                                                            "holds its package", min_length=1)
    extraction: FolderName | None = Field(default=None, description="sub-folder (one path component) holding the paper's extraction package; null in version 1 folders")

    def folder(self, root: Path, track: str) -> Path | None:
        return self._folder(root, self.packages.get(track))  # type: ignore[call-overload]

    def extraction_folder(self, root: Path) -> Path | None:
        return self._folder(root, self.extraction)

    @staticmethod
    def _folder(root: Path, name: str | None) -> Path | None:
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
