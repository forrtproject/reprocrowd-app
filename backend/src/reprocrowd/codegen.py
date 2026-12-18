"""Code generation: a headless coding agent implements the TODO(LLM): markers of the master script.

Runs as a job. Before it starts, the package is committed to its git repository; afterwards the manifest is
synced with the files the agent created or changed, the changes are committed, and the remaining actionable
markers are counted.
"""
from __future__ import annotations

import sys
from typing import NamedTuple

from . import files, gitrepo, jobs, recreation
from .providers import exec_restriction, stdin as cli_stdin, terminal_error
from .childenv import cli_name
from .config import CODEX_FILES_ARGS, AgentProfile, expand_argv, isolate_argv, settings
from .errors import ApiError, conflict
from .package import Package
from .schemas.jobs import CodegenResult, Job
from .scripts import Template, agent_prompt, current_template, todo_status


def agent_profile(name: str | None) -> tuple[str, AgentProfile]:
    cfg = settings()
    name = name or cfg.agent_default_profile
    p = cfg.agent_profiles.get(name)
    if p is None:
        raise ApiError(400, "unknown_profile", f"no agent profile {name!r}; configured: {', '.join(cfg.agent_profiles)}")
    return name, p


class Plan(NamedTuple):
    name: str
    profile: AgentProfile
    template: Template
    tools: list[str]
    argv: list[str]
    prompt: str
    env: dict[str, str]


def command(name: str, prof: AgentProfile, *, allow_exec: bool, model: str | None) -> tuple[list[str], list[str], dict[str, str]]:
    """(allowed tools, command line, added environment) of an agent, which may run commands only with ``allow_exec``."""
    tools = prof.tools + (prof.exec_tools if allow_exec else [])
    restriction = exec_restriction(prof, tools)
    if not allow_exec and restriction == "unsupported":
        raise conflict("exec_restriction_unsupported", f"Profile {name!r} has neither a tool allowlist ({{tools}} with editing and execution tools) nor no-analysis settings (no_exec_argv/no_exec_env); it cannot honor no-analysis mode. Re-apply its preset in the app (LLM button → its CLI's row → Edit…; Claude Code, Codex, OpenCode and Antigravity presets support it) or explicitly allow execution.")
    argv = expand_argv(prof.argv, {"model": model or prof.model, "effort": prof.effort, "tools": ",".join(tools)})
    restricted = not allow_exec and restriction == "cli_settings"
    # {python}: the backend's interpreter, for helper servers such as reprocrowd.mcp_files (Codex's read-only file tools).
    argv += expand_argv(prof.no_exec_argv, {"python": sys.executable, "model": model or prof.model, "effort": prof.effort}) if restricted else []
    return tools, isolate_argv(argv), dict(prof.no_exec_env) if restricted else {}


def plan(pkg: Package, *, profile: str | None, allow_exec: bool, instructions: str, model: str | None = None) -> Plan:
    """What a code-generation job would run; nothing is written."""
    if allow_exec and pkg.load().reprocrowd.track == "original_code":
        raise conflict("track_exec_disallowed", "in an original-code package an agent may not execute code; results come only from the authors' code")
    name, prof = agent_profile(profile)
    tpl = current_template(pkg)
    if tpl is None:
        raise conflict("script_missing", "create the master script first (PUT …/script)")
    tools, argv, env = command(name, prof, allow_exec=allow_exec, model=model)
    prompt = agent_prompt(pkg, tpl, instructions, allow_exec=allow_exec)
    # With a second OS sandbox around Codex, its own patch helper can require
    # interactive approval. Give only the app's editing-only profile a scoped writer.
    if (not allow_exec and pkg.load().reprocrowd.track == "recreation" and cli_name(argv) == "codex"
            and CODEX_FILES_ARGS in argv and f"mcp_servers.rc_files.command='{sys.executable}'" in argv):
        argv[argv.index(CODEX_FILES_ARGS)] = CODEX_FILES_ARGS[:-1] + f', "--edit-master", "{tpl.master}"]'
        prompt += (f"\nUse rc_files.write_script to save {tpl.master} and its dependency file. "
                   "Pass the complete file contents. Use this tool instead of apply_patch.\n")
        if sys.platform == "win32":
            prompt += "Direct PDF reading is disabled on Windows. Use the article text in extractions/ instead.\n"
    return Plan(name, prof, tpl, tools, argv, prompt, env)


def start(pkg: Package, *, profile: str | None, allow_exec: bool, instructions: str, model: str | None = None) -> Job:
    name, prof, tpl, tools, argv, prompt, env = plan(pkg, profile=profile, allow_exec=allow_exec, instructions=instructions, model=model)
    jobs.ensure_idle(pkg)
    boundary = recreation.access(pkg)
    boundary.require_login(argv, env)
    jid = jobs.new_id(pkg)

    git_note, before = None, None
    if gitrepo.available():
        files.sync(pkg)
        before = gitrepo.commit(pkg, f"Before code generation ({jid})") or gitrepo.head(pkg)
    else:
        git_note = "git not found: changes are not committed"

    def finish(job: Job) -> CodegenResult:
        if job.status == "succeeded":
            with pkg.path(job.stdout).open(encoding="utf-8", errors="replace") as log:  # line by line: logs can be large
                failure = terminal_error(log, prof.events)
            if failure:
                job.status, job.error = "failed", f"the agent reported an error: {failure}"
        files.sync(pkg)
        after, changed = None, []
        if git_note is None:
            after = gitrepo.commit(pkg, f"Code generated by the agent ({jid}, {job.status}, exit {job.exit_code})")
            changed = gitrepo.changed_files(pkg, before, after)
        return CodegenResult(commit_before=before, commit_after=after, changed_files=changed, todo=todo_status(pkg, tpl), git_note=git_note)

    request = {"profile": name, "model": model or prof.model, "effort": prof.effort, "allow_exec": allow_exec, "instructions": instructions,
               "template": tpl.id, "tools": tools, "env": env,
               # What restricted this run: "none" when execution was allowed, whatever the profile could have enforced.
               "exec_restriction": "none" if allow_exec else exec_restriction(prof, tools),
               "code_context": boundary.backend,
               "code_files_on_disk": [r.path for r in pkg.load().by_kind("input") if recreation.author_code(r) and pkg.path(r.path).exists()]}
    return jobs.start(pkg, jid=jid, type="codegen", argv=argv, stdin=cli_stdin(prompt, prof.events), timeout_s=prof.timeout_s, events_format=prof.events,
                      profile=name, request=request, exec_argv=boundary.wrap(argv), finish=finish, env=env, env_pass=prof.env_pass)
