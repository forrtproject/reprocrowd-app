"""ReproCrowd: building computational-reproducibility packages for papers, as a Python library, a REST service and a CLI.

``Workspace`` is the way in for Python code; see ``reprocrowd.library``."""
from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

__version__ = "0.2.0"

#: Loaded at first use, so that ``import reprocrowd`` stays quick for programs that need only a part of it.
_EXPORTS = {"Workspace": "library", "PackageHandle": "library", "JobHandle": "library", "Settings": "config", "load_settings": "config",
            "using": "config", "ApiError": "errors"}
#: The same names spelt out: type checkers read no computed list.
__all__ = ["Workspace", "PackageHandle", "JobHandle", "Settings", "load_settings", "using", "ApiError", "__version__"]

if TYPE_CHECKING:
    from .config import Settings, load_settings, using
    from .errors import ApiError
    from .library import JobHandle, PackageHandle, Workspace


def __getattr__(name: str) -> Any:
    if (module := _EXPORTS.get(name)) is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = globals()[name] = getattr(import_module(f".{module}", __name__), name)
    return value


def __dir__() -> list[str]:
    return sorted([*globals(), *_EXPORTS])
