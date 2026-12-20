"""Who writes a package: this backend, on behalf of the front end a request names. Package.save() puts both in
datapackage.json (``written_by``, ``front_end``), so that a backend that can't read a package can say what wrote it."""
from __future__ import annotations

import re
from contextvars import ContextVar

from . import __version__
from .errors import ApiError
from .schemas.common import Producer, Program

HEADER = "ReproCrowd-Front-End"
_NAMED = re.compile(r"([A-Za-z0-9][\w.-]{0,63})(?:/([\w.+-]{1,64}))?", re.ASCII)
#: Set for each request. Work a request starts in a thread runs in a copy of its context, so it names the same front end.
_front_end: ContextVar[Program | None] = ContextVar("reprocrowd_front_end", default=None)


def producer() -> Producer:
    return Producer(version=__version__)


def front_end() -> Program | None:
    return _front_end.get()


def set_front_end(header: str | None) -> None:
    """``header``: the request's ReproCrowd-Front-End, ``name`` or ``name/version``; None: the request names none."""
    if header is None:
        _front_end.set(None)
        return
    m = _NAMED.fullmatch(header.strip())
    if m is None:
        raise ApiError(422, "request_invalid", f"{HEADER} must be name or name/version, e.g. my-script/1.0")
    _front_end.set(Program(name=m[1], version=m[2]))
