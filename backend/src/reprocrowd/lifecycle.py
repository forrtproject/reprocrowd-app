"""What ends with the process that started it: automated workflows, PDF conversions and jobs. Their programs run in process
groups of their own, so without this they would outlive it."""
from __future__ import annotations

import atexit
import os
import threading

from . import automation, converters, extraction_stage, jobs

_lock = threading.Lock()
_registered: int | None = None  # the process that stops its work at exit


def start_accepting() -> None:
    automation.start_accepting()
    extraction_stage.start_accepting()


def stop_all() -> None:
    """End this process's running work, recorded as interrupted. Passes first: one would start its next job otherwise."""
    try:
        extraction_stage.stop_all()
        automation.stop_all()
    finally:
        try:
            converters.stop_all()
        finally:
            jobs.stop_all()


def stop_at_exit() -> None:
    """Have ``stop_all`` run when this process ends normally (the end of a script, an exception, Ctrl+C). A killed process
    can't: its records read as interrupted, but a program it started may go on."""
    global _registered
    with _lock:
        if _registered == os.getpid():
            return
        _registered = owner = os.getpid()

    def stop() -> None:
        if os.getpid() == owner:  # a forked child has a copy of this, and of the list of jobs that aren't its own
            stop_all()

    atexit.register(stop)
