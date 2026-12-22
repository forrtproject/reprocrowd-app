"""Running LLM calls through configured profiles, and reading JSON out of their output.

Every call leaves an audit trail in llm-calls/<id>/: prompt.txt, stdout.txt, stderr.txt, call.json. That folder is in the package
the call is for, or, for a call made for no package (``run_outside``), in the folder the caller names.
Errors are classed so callers can tell them apart:
    unknown_profile     400  the requested profile is not configured
    llm_call_failed     502  the command could not start or exited non-zero
    llm_timeout         504  it ran longer than the profile's timeout_s
    llm_output_invalid  422  (raised by callers) the output is not what the schema requires
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import time
from importlib import resources
from pathlib import Path
from string import Template
from threading import Event
from typing import Any

from . import providers, sandbox, recreation, staging, vetted_models
from . import childenv
from .config import ISOLATION_ENV, LlmProfile, expand_argv, isolate_argv, resolve_effort, resolve_model, settings
from .errors import ApiError, conflict
from .package import Package, atomic_write, dump_json
from .schemas import json_schema
from .schemas.common import LlmCall, LlmCallRecord, RecipeUse, now

log = logging.getLogger(__name__)


def profile(name: str | None) -> tuple[str, LlmProfile]:
    cfg = settings()
    name = name or cfg.llm_default_profile
    p = cfg.llm_profiles.get(name)
    if p is None:
        raise ApiError(400, "unknown_profile", f"no LLM profile {name!r}; configured: {', '.join(cfg.llm_profiles)}")
    return name, p


def takes_images(profile_name: str | None) -> bool:
    argv = profile(profile_name)[1].argv
    return childenv.cli_name(argv) == "codex" and argv[1:2] == ["exec"]


def require_images(profile_name: str | None) -> None:
    if not takes_images(profile_name):
        raise conflict("images_unsupported", "This profile cannot take images. Choose a profile that runs codex exec.")


def _has_flag(argv: list[str], flag: str) -> bool:
    return any(a == flag or a.startswith(flag + "=") for a in argv)


def _codex_disabled(argv: list[str]) -> set[str]:
    disabled: set[str] = set()
    for i, arg in enumerate(argv):
        if arg == "--disable" and i + 1 < len(argv):
            disabled.add(argv[i + 1])
        elif arg.startswith("--disable="):
            disabled.add(arg.split("=", 1)[1])
    return disabled


def build_argv(p: LlmProfile, read_files: bool, model: str, effort: str) -> list[str]:
    """Substitute {model} and {effort}, already resolved (config.resolve_model, config.resolve_effort).
    When ``read_files`` is False (text-only stdin calls), strip built-in/shell tools for Claude Code and Codex so
    one-shot extractions do not spend turns running commands or bloating context with unused tool schemas."""
    argv = expand_argv(p.argv, {"model": model, "effort": effort}) + (p.read_files_argv if read_files else [])
    if not read_files and argv:
        cli = childenv.cli_name(argv)
        if cli == "claude" and not _has_flag(argv, "--tools"):
            argv += ["--tools", ""]
        elif cli == "codex":
            already = _codex_disabled(argv)
            for feature in ("shell_tool", "unified_exec", "multi_agent"):
                if feature not in already:
                    argv += ["--disable", feature]
    return argv


def resolve_argv(argv: list[str]) -> list[str]:
    """Make a command line runnable where the CLI is a shell shim. On Windows, npm installs agent CLIs as
    ``.cmd``/``.ps1`` wrappers, which ``subprocess`` can't start on its own; run those through the shell they need."""
    if not argv:
        return argv
    exe = shutil.which(argv[0])
    if exe is None:
        return argv  # let Popen raise its usual error
    if os.name == "nt":
        low = exe.lower()
        if low.endswith((".cmd", ".bat")):
            return ["cmd", "/c", exe, *argv[1:]]
        if low.endswith(".ps1"):
            return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", exe, *argv[1:]]
    return [exe, *argv[1:]]


def load_prompt(name: str) -> str:
    return resources.files("reprocrowd.prompts").joinpath(f"{name}.md").read_text(encoding="utf-8")


def render(template: str, values: dict[str, str], required: tuple[str, ...] = ()) -> str:
    """Fill $placeholders. Required placeholders missing from a custom template are appended as sections,
    so the model always gets the material it must work on."""
    prompt = Template(template)
    text = prompt.safe_substitute(values)
    identifiers = prompt.get_identifiers()
    if values.get("instructions", "").strip() and "instructions" not in identifiers:
        text += "\n" + values["instructions"]
    for key in required:
        if key not in identifiers:
            text += f"\n\n## {key}\n\n{values[key]}"
    return text


#: Claude Code takes a structured answer only through its StructuredOutput tool. The prompts ask for one JSON object, as other CLIs need, so
#: Claude sometimes wrote the whole answer as text first and Claude Code then made it write everything again, doubling a call's time.
#: Only for the Descriptive check, where the slowest of several long answers sets the pace. The other calls are short.
_ONE_ANSWER = ("Where the request asks you to output a JSON object, give that object only as the input of the StructuredOutput tool. "
               "Never write it as text first.")


def command(profile_name: str | None, *, read_files: bool = False, schema: str | None = None, model: str | None = None) -> tuple[str, LlmProfile, list[str], str | None]:
    """The profile's name, the profile, the exact command line, and the output schema if the CLI gets one.
    ``schema``: name of the output's JSON Schema; passed to the CLI if the profile supports structured output.
    ``model`` overrides the profile's model (a model chosen from the CLI's available ones); a run without either is
    refused (config.resolve_model), and so is a profile without an effort level (config.resolve_effort)."""
    name, p = profile(profile_name)
    argv = build_argv(p, read_files, resolve_model(name, p, model), resolve_effort(name, p))
    structured = schema if schema and p.json_schema_argv else None
    if structured:
        argv += expand_argv(p.json_schema_argv, {"schema": cli_schema(structured)})
        if structured.startswith("descriptive") and childenv.cli_name(argv) == "claude" and not any(a.startswith(("--append-system-prompt", "--system-prompt")) for a in argv):
            argv += ["--append-system-prompt", _ONE_ANSWER]
    return name, p, isolate_argv(argv), structured


def _new_call_folder(root: Path, task: str) -> tuple[str, Path]:
    """A new folder in ``root``/llm-calls for a call, named by its task and the second it started. Calls in the same second get
    different suffixes; creating the folder reserves the name, so calls running at the same time can't share one either."""
    while True:
        call_id = f"{task}-{time.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(2)}"
        folder = root / "llm-calls" / call_id
        try:
            folder.mkdir(parents=True)
            return call_id, folder
        except FileExistsError:
            continue


class _CallCancelled(Exception):
    pass


def _communicate(proc: subprocess.Popen[str], prompt: str, timeout: float, cancel: Event | None) -> tuple[str, str]:
    if cancel is None:
        return proc.communicate(prompt, timeout=timeout)
    deadline = time.monotonic() + timeout
    pending: str | None = prompt
    while not cancel.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        try:
            return proc.communicate(pending, timeout=min(0.2, remaining))
        except subprocess.TimeoutExpired:
            pending = None  # communicate retains the input and output buffers between waits
    raise _CallCancelled


def _no_tools(argv: list[str]) -> tuple[list[str], dict[str, str]]:
    """CLI flags and environment that disable tool/command invocation for pure-text structured calls."""
    cli = childenv.cli_name(argv)
    if cli == "claude":
        return (argv if "--tools" in argv else [*argv, "--tools", ""], {})
    if cli == "codex":
        existing = {argv[i + 1] for i, a in enumerate(argv) if a == "--disable" and i + 1 < len(argv)}
        extra = [tok for feat in ("shell_tool", "unified_exec", "multi_agent") if feat not in existing for tok in ("--disable", feat)]
        return ([*argv, *extra], {})
    if cli == "opencode":
        return (argv, {"OPENCODE_PERMISSION": '{"*":"deny"}'})
    if cli == "agy":
        return ([*argv, "--settings",
                 '{"permissions":{"deny":["*","mcp(*)","read_url(*)","execute_url(*)","command(*)","write_file(*)","read_file(*)","list_dir(*)","grep_search(*)","find_by_name(*)"]}}'], {})
    return (argv, {})


def run(pkg: Package, task: str, prompt: str, *, profile_name: str | None, instructions: str, template: str | None = None, recipe: RecipeUse | None = None,
        read_files: bool = False, schema: str | None = None, model: str | None = None, cwd: Path | None = None, cancel: Event | None = None,
        boundary: recreation.Access | None = None, no_tools: bool = False, images: list[Path] | None = None) -> LlmCall:
    """``recipe``: for targets and actions; the other tasks say whether their ``template`` was the default or a custom one.
    ``cwd``: where the CLI starts; default the package folder, or, where no OS sandbox can mask a Track B project, a
    staged copy of its permitted files and selected inputs (removed afterwards; nothing is copied back)."""
    if images:
        require_images(profile_name)
    effective_boundary = boundary if boundary is not None else recreation.access(pkg)  # once: the staging decision and the enforced boundary are the same
    if cwd is None and effective_boundary.backend == "staged":
        _, _, argv, _ = command(profile_name, read_files=False if no_tools else read_files, schema=schema, model=model)
        extra_env: dict[str, str] = {}
        if no_tools:
            argv, extra_env = _no_tools(argv)
        effective_boundary.require_login(argv, extra_env)  # an unusable profile fails before anything is copied
        stage = staging.prepare(pkg, effective_boundary.hidden, effective_boundary.allowed, track=False)  # nothing comes back: no hashes
        try:
            return _run(pkg.root, task, prompt, profile_name=profile_name, template=template, recipe=recipe, instructions=instructions,
                        read_files=read_files, schema=schema, model=model, cwd=stage.root, cancel=cancel, workspace="staged",
                        boundary=effective_boundary, no_tools=no_tools, images=images)
        finally:
            staging.cleanup(stage)
    return _run(pkg.root, task, prompt, profile_name=profile_name, template=template, recipe=recipe, instructions=instructions, read_files=read_files,
                schema=schema, model=model, cwd=cwd or pkg.root, cancel=cancel, boundary=effective_boundary, no_tools=no_tools, images=images)


def run_outside(root: Path, task: str, prompt: str, *, profile_name: str | None, instructions: str, template: str | None = None,
                recipe: RecipeUse | None = None, schema: str | None = None, model: str | None = None, cancel: Event | None = None) -> LlmCall:
    """A call made for no package, such as one of an experiment: ``run`` with its record in ``root``/llm-calls/<id>/. The CLI starts
    in a new empty folder, removed afterwards, so the files it finds there are none of the caller's; it gets only the prompt. No
    sandbox masks anything else on the computer, as for a package of the original-code track."""
    with tempfile.TemporaryDirectory(prefix="reprocrowd-llm-", ignore_cleanup_errors=True) as start:
        return _run(Path(root), task, prompt, profile_name=profile_name, template=template, recipe=recipe, instructions=instructions,
                    read_files=False, schema=schema, model=model, cwd=Path(start), cancel=cancel, boundary=recreation.Access("none", [], []))


def _run(root: Path, task: str, prompt: str, *, profile_name: str | None, template: str | None, recipe: RecipeUse | None, instructions: str, read_files: bool,
         schema: str | None, model: str | None, cwd: Path, cancel: Event | None, workspace: str | None = None,
         boundary: recreation.Access, no_tools: bool = False, images: list[Path] | None = None) -> LlmCall:
    """``root``: the folder whose llm-calls/ gets the record; ``cwd``: where the CLI starts."""
    name, p, argv, structured = command(profile_name, read_files=False if no_tools else read_files, schema=schema, model=model)
    if images:
        # Codex accepts several values after -i. Keep the other flags between the images and any positional arguments.
        argv[2:2] = [arg for path in images for arg in ("-i", str(path))]
    extra_env: dict[str, str] = {}
    if no_tools:
        argv, extra_env = _no_tools(argv)
    requested_model = resolve_model(name, p, model)
    effort = resolve_effort(name, p)
    boundary.require_login(argv, extra_env)
    call_id, folder = _new_call_folder(root, task)
    (folder / "prompt.txt").write_text(prompt, encoding="utf-8", newline="")
    started, t0 = now(), time.monotonic()

    def record(out: str, err: str, code: int | None) -> LlmCall:
        (folder / "stdout.txt").write_text(out, encoding="utf-8")
        (folder / "stderr.txt").write_text(err, encoding="utf-8")
        used = providers.model_used(out, p.output, requested_model)
        call = LlmCall(id=call_id, task=task, profile=name, argv=argv, model=requested_model, model_used=used,
                       effort=effort, vetting=vetted_models.check(requested_model, used, effort), template=template, recipe=recipe,
                       instructions=instructions, prompt=prompt, output=out, output_format=p.output, output_schema=structured, started_at=started,
                       duration_ms=int((time.monotonic() - t0) * 1000), exit_code=code, workspace=workspace)
        atomic_write(folder / "call.json", dump_json(LlmCallRecord(**dict(call))))
        return call

    try:
        # PWD follows cwd: some CLIs (OpenCode) resolve relative paths from $PWD, which would otherwise be the service's folder.
        proc = sandbox.popen(boundary.wrap(resolve_argv(argv), root=cwd.resolve()), cwd=cwd,
                             env={**childenv.for_cli(argv, p.env_pass), **ISOLATION_ENV, **extra_env, "PWD": str(cwd)},
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", errors="replace")
    except OSError as e:
        record("", str(e), None)
        raise ApiError(502, "llm_call_failed", f"could not start the LLM command: {e}", {"call": call_id, "argv": argv})
    # Windows: a CLI may be a command shim whose descendants hold the output pipes; its Job Object ends them all.
    managed_windows = os.name == "nt"
    try:
        if managed_windows:
            out, err = sandbox.communicate(proc, providers.stdin(prompt, p.output), timeout=p.timeout_s, stop=cancel.is_set if cancel is not None else None)
        else:
            out, err = _communicate(proc, providers.stdin(prompt, p.output), p.timeout_s, cancel)
    except (subprocess.TimeoutExpired, _CallCancelled, sandbox.Stopped) as e:
        if managed_windows:  # already ended, with what it wrote so far
            out, err = e.output or "", e.stderr or ""
        else:
            try:
                if hasattr(os, "killpg"):
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except ProcessLookupError:
                pass
            except PermissionError:  # macOS, if the group has already exited; kill() checks that first
                proc.kill()
            out, err = proc.communicate()
        record(out, err, None)
        if isinstance(e, (_CallCancelled, sandbox.Stopped)):
            raise ApiError(409, "llm_call_cancelled", "The LLM call was cancelled.", {"call": call_id}) from e
        raise ApiError(504, "llm_timeout", f"the LLM call exceeded {p.timeout_s} s", {"call": call_id})
    finally:
        if managed_windows:
            try:
                sandbox.kill_process_tree(proc, grace_s=1)
            except Exception:
                log.exception("could not end the LLM command's Job Object")
    call = record(out, err, proc.returncode)
    if proc.returncode != 0:
        msg = f"the LLM command exited with {proc.returncode}"
        if childenv.cli_name(argv) == "claude" and "--safe-mode" in argv and "--safe-mode" in err:
            msg += " (Claude Code >= 2.1.169 is required for --safe-mode; upgrade Claude Code)"
        raise ApiError(502, "llm_call_failed", msg,
                       {"call": call_id, "stderr": err[-2000:], "stdout": out[-2000:]})
    failure = providers.terminal_error(out, p.output)
    if failure:
        extra = {"subtype": (providers.envelope(out) or {}).get("subtype")} if p.output == "claude-json" else {}
        raise ApiError(502, "llm_call_failed", f"the LLM CLI reported an error: {failure}", {"call": call_id, "result": failure, "stdout": out[-2000:], **extra})
    return call


_ARRAY_KEYWORDS = frozenset({"minItems", "maxItems", "uniqueItems", "items", "prefixItems"})
_STRING_KEYWORDS = frozenset({"minLength", "maxLength", "pattern", "format"})
_NUMBER_KEYWORDS = frozenset({"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"})
_TYPE_DEFINING_KEYWORDS = frozenset({"type", "$ref", "anyOf", "oneOf", "const", "enum"})
# Map-valued JSON Schema keywords whose dict keys are user property/definition names, not schema keywords.
_SCHEMA_MAP_KEYWORDS = frozenset({"properties", "$defs", "definitions", "patternProperties", "dependentSchemas"})


def _normalize_cli_schema(node: Any, *, is_map: bool = False) -> Any:
    """Recursively ensure conditional sub-schemas carry explicit ``type`` alongside type-specific keywords so strict
    validators such as AJV ``strictTypes`` (used by Claude Code's ``--json-schema``) do not warn or reject turn 1.
    Never treats property/definition maps (whose keys may be named ``pattern``, ``format``, ``items``, …) as schema nodes."""
    if isinstance(node, list):
        return [_normalize_cli_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    if is_map:
        return {k: _normalize_cli_schema(v) for k, v in node.items()}
    out = {k: _normalize_cli_schema(v, is_map=(k in _SCHEMA_MAP_KEYWORDS)) for k, v in node.items()}
    if not (out.keys() & _TYPE_DEFINING_KEYWORDS):
        if out.keys() & _ARRAY_KEYWORDS:
            out["type"] = "array"
        elif out.keys() & _STRING_KEYWORDS:
            out["type"] = "string"
        elif out.keys() & _NUMBER_KEYWORDS:
            out["type"] = "number"
    return out


def cli_schema(name: str) -> str:
    """The output schema for a CLI's structured-output flag: without the "$schema"/"$id" metadata, which some
    validators reject (Claude Code: no schema with key "https://json-schema.org/draft/2020-12/schema"), and with
    explicit ``type`` keywords on conditional sub-schemas for strict validators (AJV ``strictTypes``)."""
    raw = {k: v for k, v in json_schema(name).items() if k not in ("$schema", "$id")}
    return json.dumps(_normalize_cli_schema(raw), separators=(",", ":"))


def output_json(call: LlmCall) -> Any:
    """The JSON object the call produced: the structured output if the CLI gave one, else parsed from the text."""
    found = providers.answer(call.output, call.output_format)
    return found if isinstance(found, (dict, list)) else extract_json(found)


def _json_objects(chunk: str) -> list[tuple[int, int, dict[str, Any]]]:
    """Every top-level JSON object in ``chunk``, as ``(span, start, obj)``."""
    decoder = json.JSONDecoder()
    found: list[tuple[int, int, dict[str, Any]]] = []
    start = chunk.find("{")
    while start >= 0:
        try:
            obj, end = decoder.raw_decode(chunk, start)
        except json.JSONDecodeError:
            start = chunk.find("{", start + 1)
            continue
        if isinstance(obj, dict):
            found.append((end - start, start, obj))
            start = chunk.find("{", end)
        else:
            start = chunk.find("{", start + 1)
    return found


def extract_json(text: str) -> Any:
    """The JSON object in the output. Tolerates prose and ``` fences around it, and braces or small placeholder
    objects (such as ``{}``) in the prose before or after it: fenced blocks are tried first, and within either
    pass the largest top-level JSON object wins."""
    fenced_objs = [(span, m.start(1) + start, obj) for m in _FENCE.finditer(text) for span, start, obj in _json_objects(m.group(1))]
    if fenced_objs:
        return max(fenced_objs, key=lambda c: (c[0], c[1]))[2]
    plain_objs = _json_objects(text)
    if plain_objs:
        return max(plain_objs, key=lambda c: (c[0], c[1]))[2]
    if "{" not in text:
        raise ValueError("the output contains no JSON object")
    raise ValueError("the output contains no parseable JSON object")


_FENCE = re.compile(r"```[A-Za-z0-9_-]*[ \t]*\r?\n?(.*?)```", re.S)


def output_invalid(call: LlmCall, stage: str, errors: list[str]) -> ApiError:
    """The call ran fine but its output is unusable. ``stage``: json | schema | references."""
    return ApiError(422, "llm_output_invalid", f"the LLM output failed at the {stage} stage",
                    {"stage": stage, "errors": errors[:50], "call": call.id, "raw_output": f"llm-calls/{call.id}/stdout.txt"})
