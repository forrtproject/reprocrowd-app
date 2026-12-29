"""Uploaded files (multipart): safe names and a size limit."""
from __future__ import annotations

from pathlib import Path
from typing import BinaryIO

from .config import settings
from .errors import ApiError
from .package import CONTROL


def upload_name(filename: str | None) -> str:
    """The client's file name without any path; hidden or empty names, and names with line breaks or other control
    characters, are refused."""
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or name.startswith(".") or name in ("..",) or CONTROL.search(name):
        raise ApiError(400, "invalid_filename", f"unusable file name {filename!r}")
    return name


def check_upload_size(size: int) -> None:
    limit = settings().max_upload_mb
    if size > limit * 2**20:
        raise ApiError(413, "upload_too_large", f"uploads are limited to {limit} MB")


def copy_limited(data: BinaryIO, dest: Path) -> None:
    n = 0
    with dest.open("wb") as out:
        while chunk := data.read(1 << 20):
            n += len(chunk)
            check_upload_size(n)
            out.write(chunk)
