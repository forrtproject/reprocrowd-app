"""Backend-owned command lines for author entrypoints."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Sequence

from .. import sandbox
from .stata import check_stata_completion, find_stata_cli, stage_stata_wrapper

__all__ = [
    "DriverCommand", "Completion", "build_driver", "build_driver_argv", "check_completion",
    "check_pandoc", "driver_path", "find_stata_cli",
]

_DRIVER_FILES = {"run_r.R", "run_rmd.R", "run_py.py", "run_tool.py", "run_stata_wrapper.do", "extract_rds.R"}


@dataclass(frozen=True)
class DriverCommand:
    argv: list[str]
    cwd: Path
    nonce: str
    sentinel_path: Path
    env: dict[str, str] = field(default_factory=dict)
    log_path: Path | None = None

    @property
    def read_allow(self) -> list[Path]:
        """Static driver source required even if the backend source tree is hidden."""
        return [path for name in sorted(_DRIVER_FILES) if str(path := driver_path(name)) in self.argv]


@dataclass(frozen=True)
class Completion:
    ok: bool
    error_code: str | None = None
    detail: str | None = None


def driver_path(name: str) -> Path:
    if name not in _DRIVER_FILES:
        raise ValueError(f"Unknown backend driver {name!r}.")
    return Path(__file__).resolve().with_name(name)


def _program(name: str) -> list[str]:
    # Lazy import lets the runner use these drivers and retain its runtime discovery.
    from ..run import find_program

    program = find_program(name)
    if not program:
        raise FileNotFoundError(f"{name} could not be found.")
    return program


def check_pandoc(env: Mapping[str, str] | None = None) -> bool:
    """Check that the Pandoc binary R Markdown will see can actually start."""
    from .. import childenv

    env = dict(env) if env is not None else childenv.for_script()
    configured = env.get("RSTUDIO_PANDOC")
    pandoc = (shutil.which("pandoc", path=configured) if configured else None) or shutil.which(
        "pandoc", path=env.get("PATH"),
    )
    if not pandoc:
        return False
    try:
        return sandbox.run([pandoc, "--version"], env=env, capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def build_driver(
    kind: str,
    script: Path,
    *,
    working_dir: Path,
    nonce: str,
    sentinel_path: Path,
    output_dir: Path | None = None,
    python_paths: Sequence[Path] = (),
    python_libs: Sequence[Path] = (),
    runtime: Sequence[str] | None = None,
    script_args: Sequence[str] | None = None,
) -> DriverCommand:
    """Build argv and optional environment additions, with all paths passed as data.

    The caller supplies a clean base environment, an attempt-specific nonce and paths
    under scratch. Stata places its batch log next to the working directory's wrapper.
    ``python_libs`` come before the interpreter's own libraries (like PYTHONPATH, which -I ignores), ``python_paths`` after.
    """
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", nonce):
        raise ValueError("Invalid driver completion nonce.")
    script, work, sentinel = (Path(p).resolve() for p in (script, working_dir, sentinel_path))
    output = Path(output_dir).resolve() if output_dir is not None else work
    env: dict[str, str] = {}

    if kind == "r_script":
        argv = [*(runtime or _program("Rscript")), "--vanilla", str(driver_path("run_r.R"))]
        if script_args is None:
            argv.extend([str(script), nonce, str(sentinel)])
        else:
            env = {"RC_R_SCRIPT": str(script), "RC_R_NONCE": nonce, "RC_R_SENTINEL": str(sentinel)}
            argv.extend(script_args)
    elif kind == "r_markdown":
        argv = [*(runtime or _program("Rscript")), "--vanilla", str(driver_path("run_rmd.R"))]
        if script_args is None:
            argv.extend([str(script), str(output), nonce, str(sentinel), str(work)])
        else:
            env = {"RC_R_SCRIPT": str(script), "RC_R_NONCE": nonce, "RC_R_SENTINEL": str(sentinel),
                   "RC_R_WORK": str(work), "RC_R_OUTPUT": str(output)}
            argv.extend(script_args)
    elif kind == "python_script":
        argv = [*(runtime or _program("python3")), "-I", "-u", str(driver_path("run_py.py")),
                str(script), str(work), nonce, str(sentinel), *(str(Path(p).resolve()) for p in python_paths)]
        if script_args:
            env["RC_PYTHON_ARGS"] = json.dumps(list(script_args))
        if python_libs:
            env["RC_PYTHON_LIBS"] = json.dumps([str(Path(p).resolve()) for p in python_libs])
    elif kind == "stata_do":
        executable = list(runtime) if runtime else find_stata_cli()
        if not executable:
            raise FileNotFoundError("A Stata command-line executable could not be found.")
        argv, env, log = stage_stata_wrapper(executable, script, work, sentinel, nonce, script_args or ())
        return DriverCommand(argv, work, nonce, sentinel, env, log)
    elif kind in {"quarto", "jupyter"}:
        if script_args:
            raise ValueError(f"{kind} uses a fixed render command and does not accept script arguments.")
        command = list(runtime or _program(kind))
        if kind == "quarto":
            command.extend(["render", str(script), "--execute", "--output-dir", str(output)])
        else:
            command.extend(["nbconvert", "--to", "notebook", "--execute", "--ExecutePreprocessor.allow_errors=False",
                            "--output-dir", str(output), str(script)])
        argv = [*_program("python3"), "-I", "-u", str(driver_path("run_tool.py")),
                nonce, str(sentinel), *command]
    else:
        raise ValueError(f"Unsupported author entrypoint {kind!r}.")
    return DriverCommand(argv, work, nonce, sentinel, env)


def build_driver_argv(kind: str, script: Path, **options) -> list[str]:
    """Convenience for callers that require only argv. The process also needs DriverCommand.env."""
    return build_driver(kind, script, **options).argv


def sentinel_matches(path: Path, nonce: str) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        expected = nonce.encode("ascii")
        with path.open("rb") as stream:
            return stream.read(len(nonce) + 3) in {expected, expected + b"\n", expected + b"\r\n"}
    except OSError:
        return False


def check_completion(command: DriverCommand, returncode: int) -> Completion:
    sentinel = sentinel_matches(command.sentinel_path, command.nonce)
    if command.log_path is not None:
        code, detail = check_stata_completion(returncode, command.log_path, command.nonce, sentinel)
        return Completion(code is None, code, detail)
    if returncode != 0:
        return Completion(False, "entrypoint_failed", f"Driver exited with status {returncode}.")
    if not sentinel:
        return Completion(False, "missing_sentinel", "The driver did not record its completion nonce.")
    return Completion(True)
