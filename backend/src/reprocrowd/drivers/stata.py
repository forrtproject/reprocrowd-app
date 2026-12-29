"""Stata console discovery, static batch wrapper staging and completion checks."""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Sequence

_CLI_NAMES = ("stata-mp", "stata-se", "stata-be", "stata")
_WINDOWS_NAMES = ("StataMP-64", "StataSE-64", "StataBE-64", "Stata-64", "StataMP", "StataSE", "Stata")
_MARKER = "__REPROCROWD_STATA_COMPLETE__"
_ERROR = re.compile(r"^\s*r\(([1-9]\d*)\);\s*$")
_LICENSE = re.compile(
    r"cannot find (?:a |the )?(?:Stata )?licen[cs]e|"
    r"(?:Stata )?licen[cs]e (?:file )?(?:is |has )?(?:invalid|not found|expired)|"
    r"not licensed|licen[cs]e (?:error|limit|initialization failed)|"
    r"(?:invalid|expired|unable to (?:open|read|find)) (?:Stata )?licen[cs]e",
    re.IGNORECASE,
)


def _is_console(path: Path) -> bool:
    try:
        target = path.resolve(strict=True)
        # A case-insensitive lookup of 'stata' can find the GUI named 'Stata'.
        return (target.name in _CLI_NAMES and target.name in os.listdir(target.parent)
                and target.is_file() and os.access(target, os.X_OK))
    except OSError:
        return False


def find_stata_cli(path: str | None = None) -> list[str] | None:
    names = (*_CLI_NAMES, *_WINDOWS_NAMES) if os.name == "nt" else _CLI_NAMES
    for name in names:
        executable = shutil.which(name, path=path) if path is not None else shutil.which(name)
        if executable:
            # Reject aliases pointing at a GUI bundle's mixed-case executable.
            if os.name == "nt" or _is_console(Path(executable)):
                return [executable]
    if os.name == "nt":
        for key in ("ProgramFiles", "ProgramFiles(x86)"):
            if root := os.environ.get(key):
                for folder in sorted(Path(root).glob("Stata*"), reverse=True):
                    for name in _WINDOWS_NAMES:
                        candidate = folder / f"{name}.exe"
                        if candidate.is_file():
                            return [str(candidate)]
    else:
        apps = Path("/Applications")
        folders = [
            *sorted(apps.glob("Stata*/Stata*.app/Contents/MacOS")),
            *sorted(apps.glob("Stata*.app/Contents/MacOS")),
            *sorted(apps.glob("Stata*")),
            *sorted(Path("/usr/local").glob("stata*")),
        ]
        for folder in folders:
            for name in _CLI_NAMES:
                candidate = folder / name
                if _is_console(candidate):
                    return [str(candidate)]
    return None


def _stata_literal(value: str) -> str:
    if any(char in value for char in "`'$\"") or any(ord(char) < 32 for char in value):
        raise ValueError(f"Value contains characters that Stata could interpret as macro syntax: {value!r}.")
    return value


def stage_stata_wrapper(
    executable: list[str], script: Path, work: Path, sentinel: Path, nonce: str, script_args: Sequence[str] = (),
) -> tuple[list[str], dict[str, str], Path]:
    """Copy the static wrapper. Do not generate any Stata code from paths or nonce."""
    env = {
        "RC_STATA_TARGET": _stata_literal(script.as_posix()),
        "RC_STATA_SENTINEL": _stata_literal(sentinel.as_posix()),
        "RC_STATA_NONCE": nonce,
        "RC_STATA_ARGS": " ".join(f'"{_stata_literal(arg)}"' for arg in script_args),
    }
    # Keep the unique wrapper/log out of the author's filenames. Stata writes
    # the batch log in its current directory using the wrapper's basename.
    wrapper = work / f".reprocrowd-stata-{nonce}.do"
    log = wrapper.with_suffix(".log")
    if log.exists() or log.is_symlink():
        raise FileExistsError(log)
    with wrapper.open("xb") as stream:
        stream.write(Path(__file__).with_name("run_stata_wrapper.do").read_bytes())
    return [*executable, "/e" if os.name == "nt" else "-b", "do", wrapper.name], env, log


def check_stata_completion(
    returncode: int, log_path: Path, nonce: str, sentinel_matches: bool,
) -> tuple[str | None, str | None]:
    """Require a successful exit, an intact completion record and the matching sentinel.

    License failures take precedence. An r(n); before the completion marker can
    be output from capture noisily. One after the marker is an error.
    """
    marker = f"{_MARKER} {nonce}"
    terminal_error = None
    saw_marker = False
    log_readable = False
    licence_failed_before = False
    licence_failed_after = False
    try:
        if not log_path.is_symlink() and log_path.is_file():
            with log_path.open("r", encoding="utf-8", errors="replace") as stream:
                # Read bounded chunks so a single malicious log line cannot consume memory.
                at_line_start = True
                for chunk in iter(lambda: stream.readline(64 * 1024), ""):
                    ends_line = chunk.endswith("\n")
                    if at_line_start and ends_line:
                        if _LICENSE.search(chunk):
                            if saw_marker:
                                licence_failed_after = True
                            else:
                                licence_failed_before = True
                        if chunk.rstrip("\r\n").strip() == marker:
                            saw_marker = True
                            terminal_error = None
                        elif match := _ERROR.fullmatch(chunk):
                            terminal_error = match[1]
                    elif _LICENSE.search(chunk):
                        if saw_marker:
                            licence_failed_after = True
                        else:
                            licence_failed_before = True
                    at_line_start = ends_line
            log_readable = True
    except OSError:
        pass
    clean_completion = returncode == 0 and log_readable and saw_marker and sentinel_matches and terminal_error is None
    if licence_failed_after or (licence_failed_before and not clean_completion):
        return "stata_license_failure", "The Stata log reports a licence failure."
    if terminal_error is not None:
        return "stata_return_code", f"The Stata log reports terminal r({terminal_error});."
    if returncode != 0:
        return "entrypoint_failed", f"Stata exited with status {returncode}."
    if not log_readable or not saw_marker:
        return "stata_log_incomplete", "The Stata batch log is missing or has no complete driver footer."
    if not sentinel_matches:
        return "missing_sentinel", "The Stata driver did not record its completion nonce."
    return None, None
