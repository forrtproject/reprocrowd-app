"""Configuration (TOML). Everything executable (LLM commands) is configured here, never passed by API callers.
Location: $REPROCROWD_CONFIG, else ~/.config/reprocrowd/config.toml; missing file = defaults. Code using the library can
give another configuration instead of the file (``using``)."""
from __future__ import annotations

import json
import os
import tomllib
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Iterator, Literal

from pydantic import BaseModel, Field, PrivateAttr

from .childenv import cli_name
from .errors import conflict


class LlmProfile(BaseModel):
    argv: list[str] = Field(min_length=1, description="command line; {model} and {effort} are substituted, the prompt goes to stdin")
    read_files_argv: list[str] = Field(default_factory=list, description="appended when the LLM must read package files (cwd = package root)")
    env_pass: list[str] = Field(default_factory=list, description="environment variables passed on besides the defaults for its CLI (childenv); "
                                                              "a trailing * matches a prefix, e.g. MY_GATEWAY_*")
    json_schema_argv: list[str] = Field(default_factory=list, description="appended with {schema} = the task's output JSON Schema, for CLIs "
                                                                          "that constrain output to a schema (claude: --json-schema)")
    output: Literal["text", "claude-json", "opencode-json", "codex-json", "agy-stream-json"] = Field(
        default="text", description="how to read stdout: plain text, Claude's --output-format json envelope (structured_output / result), "
                                    "OpenCode's run --format json event stream (the answer is the text of the text events), Codex's "
                                    "exec --json event stream (the answer is the last agent_message), or Antigravity's stream-json events "
                                    "(the answer is the result event; the prompt is sent as one stream-json user message)")
    model: str = Field(default="", description="model passed to the CLI as {model}; required to run (see resolve_model)")
    effort: str = Field(default="", description="effort level passed to the CLI as {effort}; required to run (see resolve_effort)")
    timeout_s: int = Field(default=1800, gt=0)


class AgentProfile(BaseModel):
    """A headless coding agent for code generation. It runs in the package folder as a job."""

    argv: list[str] = Field(min_length=1, description="command line; {model}, {effort} and {tools} (comma-separated allowed tools) are substituted, the prompt goes to stdin")
    tools: list[str] = Field(default_factory=lambda: ["Read", "Write", "Edit", "Glob", "Grep"], description="always allowed")
    exec_tools: list[str] = Field(
        default_factory=lambda: ["Bash(Rscript:*)", "Bash(R:*)", "Bash(python:*)", "Bash(python3:*)", "Bash(snakemake:*)", "Bash(pip:*)", "Bash(ls:*)"],
        description="added when the caller allows the agent to run the analysis (allow_exec)")
    model: str = Field(default="", description="model passed to the CLI as {model}; required to run (see resolve_model)")
    effort: str = Field(default="", description="effort level passed to the CLI as {effort}; required to run (see resolve_effort)")
    timeout_s: int = Field(default=7200, gt=0)
    events: Literal["claude-stream-json", "opencode-json", "codex-json", "agy-stream-json", "text"] = Field(default="claude-stream-json", description="how to read the agent's stdout as events")
    no_exec_argv: list[str] = Field(default_factory=list, description="appended when the caller forbids running the analysis (allow_exec=false): "
                                                                    "CLI flags that remove its command-running tools while keeping its read and edit tools")
    env_pass: list[str] = Field(default_factory=list, description="environment variables passed on besides the defaults for its CLI (childenv); "
                                                              "a trailing * matches a prefix, e.g. MY_GATEWAY_*")
    no_exec_env: dict[str, str] = Field(default_factory=dict, description="environment added when allow_exec=false, e.g. OpenCode's "
                                                                         "OPENCODE_PERMISSION denying every tool but reading and editing")


# The coding CLIs run in the package folder, where a package from someone else can carry their project settings:
# Claude Code's .claude/settings.json (hooks run commands), .mcp.json (MCP servers start without asking in -p mode)
# and CLAUDE.md; Codex's AGENTS.md; OpenCode's AGENTS.md and CLAUDE.md (#91). These keep the user's own settings
# and logins and skip the package's. They are added when a command is built, so configurations written before
# them get them too. Checked with Claude Code 2.1 and codex-cli 0.152. OpenCode documents no switch for a project
# opencode.json; adopting a folder that has one warns about it.
_ISOLATION_ARGS = {"claude": ["--setting-sources", "user", "--strict-mcp-config"], "codex": ["-c", "project_doc_max_bytes=0"]}
ISOLATION_ENV = {"OPENCODE_DISABLE_PROJECT_CONFIG": "1", "OPENCODE_DISABLE_CLAUDE_CODE": "1"}


def isolate_argv(argv: list[str]) -> list[str]:
    """``argv`` with the flags that keep its CLI from reading the package folder's own settings (see above). A flag
    the command already sets is left as it is."""
    if not argv:
        return argv
    name = cli_name(argv)
    if name == "claude":
        extra = [] if "--setting-sources" in argv else ["--setting-sources", "user"]
        extra += [] if "--strict-mcp-config" in argv else ["--strict-mcp-config"]
        return [argv[0], *extra, *argv[1:]]
    if name == "codex" and not any(a.startswith("project_doc_max_bytes") for a in argv):
        return [*argv, *_ISOLATION_ARGS["codex"]]
    return argv


def resolve_model(name: str, p: "LlmProfile | AgentProfile", override: str | None = None) -> str:
    """The model a run of profile ``name`` names to its CLI: ``override`` (a model picked for this run) if given, else
    the profile's. A run never falls back on the CLI's own default model, which nothing records: a blank model, or a
    command line without {model}, is refused before launch, so every call and job records the model it asked for.
    A configuration saved with a blank model still loads; only its runs and previews are refused."""
    model = (override or "").strip() or p.model.strip()
    if not model:
        raise conflict("model_missing", f"Profile {name!r} names no model, and runs never use a CLI's default model. Choose one for the "
                                        "profile (LLM button → its row → Edit…, or model in its section of the backend configuration) or pick one for this run.")
    if not any("{model}" in a for a in p.argv):
        raise conflict("model_not_passed", f"Profile {name!r} doesn't pass its model to the CLI, which would then use its own default. "
                                           "Add the CLI's model flag with {model} to the profile's arguments (e.g. --model {model}).")
    return model


def resolve_effort(name: str, p: "LlmProfile | AgentProfile") -> str:
    """The effort level a run of profile ``name`` names to its CLI. As with the model (resolve_model), a run never falls
    back on the CLI's own default: a blank effort, or a command line without {effort}, is refused before launch."""
    effort = p.effort.strip()
    if not effort:
        raise conflict("effort_missing", f"Profile {name!r} names no effort level, and runs never use a CLI's default effort. Set one for the "
                                         "profile (LLM button → its row → Edit…, or effort in its section of the backend configuration).")
    if not any("{effort}" in a for a in p.argv):
        raise conflict("effort_not_passed", f"Profile {name!r} doesn't pass its effort level to the CLI, which would then use its own default. "
                                            "Add the CLI's effort flag with {effort} to the profile's arguments (e.g. --effort {effort}).")
    return effort


def expand_argv(argv: list[str], values: dict[str, str]) -> list[str]:
    """Substitute {name} placeholders. An argument with a placeholder whose value is empty is dropped, with the flag
    before it: ``["--out", "{outdir}"]`` vanishes when unset. {model} and {effort} are never empty in a run
    (resolve_model, resolve_effort)."""
    out: list[str] = []
    for arg in argv:
        value = arg
        for k, v in values.items():
            value = value.replace("{" + k + "}", v)
        if (value == "" and arg != "") or any(not v and "{" + k + "}" in arg for k, v in values.items()):
            # A dropped value takes its flag with it (`-c effort={effort}`); a dropped `--model={model}` is its own flag.
            if out and out[-1].startswith("-") and not arg.startswith("-"):
                out.pop()
            continue
        out.append(value)
    return out


# --disable apps/plugins: no ChatGPT connectors (e.g. GitHub or site-deploy actions) for an agent the app runs.
# The prompt is read from stdin (no prompt argument), so mode flags can be appended.
CODEX_ARGV = ["codex", "exec", "--json", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--disable", "apps", "--disable", "plugins",
              "-m", "{model}", "-c", "model_reasoning_effort={effort}"]
# Editing-only Codex has no shell or subagents. The backend interpreter runs a
# package-local file server. Only recreation codegen opts into its script writer.
CODEX_FILES_ARGS = 'mcp_servers.rc_files.args=["-I", "-m", "reprocrowd.mcp_files"]'
CODEX_NO_EXEC = ["--disable", "shell_tool", "--disable", "unified_exec", "--disable", "multi_agent",
                 "-c", "mcp_servers.rc_files.command='{python}'", "-c", CODEX_FILES_ARGS,
                 "-c", 'mcp_servers.rc_files.default_tools_approval_mode="approve"']
# Editing-only OpenCode: every tool denied except reading and editing. --auto approves only what is not denied.
OPENCODE_NO_EXEC = {"OPENCODE_PERMISSION": '{"*":"deny","read":"allow","edit":"allow","glob":"allow","grep":"allow","list":"allow","todowrite":"allow"}'}
# Antigravity's CLI (agy). It reads stdin only as stream-json messages (providers.stdin wraps the prompt), so input and
# output are stream-json. --disable-slash-commands: text in a paper such as "/deploy" must not run one of its skills.
AGY_ARGV = ["agy", "--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands",
            "--model", "{model}", "--effort", "{effort}"]
# Per-run settings: deny rules win over --dangerously-skip-permissions (checked with agy 1.6.0). Every run is kept away
# from MCP servers (plugins such as mail or Zapier) and from opening or scripting URLs; web search stays available.
# The shipped profiles' models (each listed by its CLI: `codex debug models`, `agy models`) and effort levels. agy's model
# names include the effort; its --effort names the same level.
CODEX_MODEL, CODEX_EFFORT = "gpt-6.2-sol", "high"
AGY_MODEL, AGY_EFFORT = "gemini-4-neon-high", "high"
AGY_DENY = ["mcp(*)", "read_url(*)", "execute_url(*)"]


def agy_settings(*deny: str) -> str:
    return json.dumps({"permissions": {"deny": [*AGY_DENY, *deny]}}, separators=(",", ":"))


def _default_agents() -> dict[str, AgentProfile]:
    return {
        "claude": AgentProfile(
            argv=["claude", "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits",
                  "--model", "{model}", "--effort", "{effort}", "--allowedTools", "{tools}"],
            model="claude-opus-5-5",
            effort="high",
            # --allowedTools only pre-approves: Claude Code still runs commands it classes as read-only (ls, cat).
            # Denying Bash removes command execution when the analysis must not run (checked with Claude Code 2.1.322).
            no_exec_argv=["--disallowedTools", "Bash"],
        ),
        # OpenCode (https://opencode.ai) as a headless coding agent: --auto approves the tool calls it makes
        # (Read/Write/Edit/Glob/Grep/Bash), so it can work without a terminal. --format json emits one event per
        # line, read by events.py's opencode-json parser. Its models (and their variants, passed as the effort) depend on the user's
        # providers, so it ships without either and runs are refused until the user sets them (resolve_model, resolve_effort).
        "opencode": AgentProfile(
            argv=["opencode", "run", "--format", "json", "-m", "{model}", "--variant", "{effort}", "--auto"],
            events="opencode-json",
            model="",
            effort="",
            tools=[],
            exec_tools=[],
            no_exec_env=OPENCODE_NO_EXEC,
        ),
        # Codex CLI (https://developers.openai.com/codex): exec --json emits JSONL events (events.py's codex-json parser).
        # workspace-write: Codex's sandbox confines writes to the package. --ignore-user-config skips ~/.codex/config.toml
        # (MCP servers, default model) but keeps the login. No-analysis mode (CODEX_NO_EXEC) removes its shell and
        # sub-agent tools; Codex reads files only through its shell, so it gets the read-only file server instead.
        "codex": AgentProfile(argv=CODEX_ARGV + ["-s", "workspace-write"], events="codex-json", model=CODEX_MODEL, effort=CODEX_EFFORT, tools=[], exec_tools=[], no_exec_argv=CODEX_NO_EXEC),
        # Antigravity (agy): every tool call is approved except the denied ones. No-analysis mode repeats the settings
        # with command(*) added: a later --settings wins or merges, so the superset applies either way.
        "antigravity": AgentProfile(argv=AGY_ARGV + ["--dangerously-skip-permissions", "--settings", agy_settings()], events="agy-stream-json",
                                    model=AGY_MODEL, effort=AGY_EFFORT, tools=[], exec_tools=[], no_exec_argv=["--settings", agy_settings("command(*)")]),
    }


def _default_profiles() -> dict[str, LlmProfile]:
    return {
        "claude": LlmProfile(
            argv=["claude", "-p", "--output-format", "json", "--model", "{model}", "--effort", "{effort}"],
            read_files_argv=["--allowedTools", "Read"],
            json_schema_argv=["--json-schema", "{schema}"],
            output="claude-json",
            model="claude-opus-5-5",
            effort="high",
        ),
        # OpenCode (https://opencode.ai): the prompt goes to stdin; --format json emits one event per line and the
        # model's answer is read from the text events. No model or effort until the user sets theirs (resolve_model, resolve_effort).
        "opencode": LlmProfile(
            argv=["opencode", "run", "--format", "json", "-m", "{model}", "--variant", "{effort}"],
            output="opencode-json",
            model="",
            effort="",
        ),
        # Codex CLI, read-only sandbox: it can read the package files it is pointed to but not change them.
        "codex": LlmProfile(argv=CODEX_ARGV + ["-s", "read-only"], output="codex-json", model=CODEX_MODEL, effort=CODEX_EFFORT),
        # Antigravity (agy): reads the package files it is pointed to; no commands, no writes.
        "antigravity": LlmProfile(argv=AGY_ARGV + ["--settings", agy_settings("command(*)", "write_file(*)")], json_schema_argv=["--json-schema", "{schema}"],
                                  output="agy-stream-json", model=AGY_MODEL, effort=AGY_EFFORT),
    }


class Settings(BaseModel):
    _source: Path | None = PrivateAttr(default=None)  # the file it was read from (load_settings)

    host: str = "127.0.0.1"
    port: int = 8770
    token: str = Field(default="", description="if set, requests need 'Authorization: Bearer <token>'")
    registry: Path = Path("~/.local/share/reprocrowd/registry.json")
    allowed_roots: list[Path] = Field(default_factory=list, description="local paths the service may read/create under; empty = any")
    openalex_api_key: str = ""
    mailto: str = ""
    max_download_mb: int = 200
    warn_download_mb: int = Field(default=50, ge=0, description="the fetch dialog warns about downloads larger than this and leaves "
                                                                "single files larger than this unticked; 0: no warning")
    max_upload_mb: int = 500
    max_unpack_mb: int = Field(default=20000, gt=0, description="limit for the unpacked size of one zip archive (zip bombs)")
    max_unpack_files: int = Field(default=20000, gt=0, description="limit for the number of files in one zip archive")
    llm_default_profile: str = "claude"
    llm_profiles: dict[str, LlmProfile] = Field(default_factory=_default_profiles)
    grobid_url: str = Field(default="", description="GROBID service, e.g. http://localhost:8070; empty = not configured")
    grobid_timeout_s: int = 600
    # Placeholder images: page crops come from the PDF itself, and embedded ones make the JSON ~10x larger.
    # --fail-on partial: a document with pages that failed is an error (Docling's default writes it without them).
    docling_argv: list[str] = Field(default_factory=lambda: ["docling", "--to", "json", "--image-export-mode", "placeholder", "--fail-on", "partial",
                                                             "--output", "{outdir}", "{input}"],
                                    description="{input}: the PDF, {outdir}: folder for the JSON; empty = not configured")
    docling_timeout_s: int = 1800
    database_url: str = Field(default="", description="package database, e.g. http://127.0.0.1:8765; empty = none")
    zenodo_url: str = Field(default="https://zenodo.org", description="Zenodo for deposits")
    zenodo_sandbox_url: str = Field(default="https://sandbox.zenodo.org", description="Zenodo's test instance (separate accounts and tokens)")
    zenodo_sandbox: bool = Field(default=False, description="use the sandbox unless a request says otherwise")
    zenodo_token: str = Field(default="", description="personal access token (scopes deposit:write, deposit:actions) used when a request "
                                                      "brings none; clients usually send the user's own")
    zenodo_community: str = Field(default="", description="Zenodo community the deposits are submitted to; empty = none")
    zenodo_creators: list[dict[str, str]] = Field(default_factory=list, description="creators when a request names none: [{name, orcid?, affiliation?}]")
    zenodo_license: str = Field(default="cc-by-4.0", description="license id of the deposits")
    license_code: Literal["MIT", "CC-BY-4.0"] = Field(default="MIT", description="SPDX licence of newly authored analysis code "
                                                      "(scripts, code) in archives; metadata is CC0-1.0, reports and outputs CC-BY-4.0")
    github_api_url: str = Field(default="https://api.github.com", description="GitHub REST API for pilot submissions")
    github_pilots_repo: str = Field(default="forrtproject/reprocrowd-pilots", pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$",
                                    description="owner/name of the repository that receives pilot submissions")
    github_token: str = Field(default="", description="fallback token for local CLI use; clients usually send the user's own")
    run_timeout_s: int = Field(default=7200, description="limit for a run of the master script")
    run_enforce_sandbox: bool = True
    run_dependency_install_scope: Literal["isolated", "global"] = Field(
        default="isolated", description="where install jobs of original-code packages put R and Python packages: a library in the "
                                        "package folder (.reprocrowd/libs, never archived), or the user's own library")
    agent_default_profile: str = "claude"
    agent_profiles: dict[str, AgentProfile] = Field(default_factory=_default_agents)
    descriptive_paper_budget: int = Field(
        default=400_000, ge=1_000, le=5_000_000,
        description="characters of paper text the descriptive check sends; over it, small documents and methods/results sections "
                    "are kept first and the rest is excerpted. Raise it for long papers if the model's context window allows; a "
                    "larger prompt costs more")
    descriptive_code_budget: int = Field(default=200_000, ge=1_000, le=5_000_000, description="characters of numbered author scripts the descriptive "
                                         "check sends in total; scripts that don't fit are omitted whole and listed")
    descriptive_script_budget: int = Field(default=80_000, ge=1_000, le=5_000_000, description="characters of one numbered author script; a longer "
                                           "script is omitted whole and listed")

    def path_allowed(self, p: Path) -> bool:
        if not self.allowed_roots:
            return True
        p = p.expanduser().resolve()
        return any(p.is_relative_to(r.expanduser().resolve()) for r in self.allowed_roots)


def config_path() -> Path:
    return Path(os.environ.get("REPROCROWD_CONFIG", "~/.config/reprocrowd/config.toml")).expanduser()


def load_settings(path: str | os.PathLike[str] | None = None) -> Settings:
    """The configuration in ``path`` (default: ``config_path()``); the defaults where there is no such file."""
    path = Path(path).expanduser() if path else config_path()
    if not path.exists():
        return Settings()
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    server, openalex, llm = raw.get("server", {}), raw.get("openalex", {}), raw.get("llm", {})
    data: dict = {**server}
    if "api_key" in openalex:
        data["openalex_api_key"] = openalex["api_key"]
    if "mailto" in openalex:
        data["mailto"] = openalex["mailto"]
    for k in ("max_download_mb", "warn_download_mb", "max_upload_mb", "max_unpack_mb", "max_unpack_files"):
        if k in raw.get("downloads", {}):
            data[k] = raw["downloads"][k]
    if "default_profile" in llm:
        data["llm_default_profile"] = llm["default_profile"]
    if "profiles" in llm:
        data["llm_profiles"] = llm["profiles"]
    conv = raw.get("converters", {})
    for name in ("grobid", "docling"):
        for k, v in conv.get(name, {}).items():
            data[f"{name}_{k}"] = v
    if "url" in raw.get("database", {}):
        data["database_url"] = raw["database"]["url"]
    for k, v in raw.get("zenodo", {}).items():
        data[f"zenodo_{k}"] = v
    if "code" in raw.get("licensing", {}):
        data["license_code"] = raw["licensing"]["code"]
    for k, v in raw.get("github", {}).items():  # api_url, pilots_repo, token
        data[f"github_{k}"] = v
    for k in ("timeout_s", "enforce_sandbox", "dependency_install_scope"):
        if k in raw.get("run", {}):
            data[f"run_{k}"] = raw["run"][k]
    for k in ("paper_budget", "code_budget", "script_budget"):
        if k in raw.get("descriptive", {}):
            data[f"descriptive_{k}"] = raw["descriptive"][k]
    agent = raw.get("agent", {})
    if "default_profile" in agent:
        data["agent_default_profile"] = agent["default_profile"]
    if "profiles" in agent:
        data["agent_profiles"] = agent["profiles"]
    cfg = Settings.model_validate(data)
    cfg._source = path.resolve()
    return cfg


@lru_cache
def file_settings() -> Settings:
    """The user's configuration file, read once per process (``file_settings.cache_clear()`` reads it again)."""
    return load_settings()


#: The configuration of the work under way, when a caller gave one (``using``). Jobs and automated workflows run in a copy
#: of the context that started them, so they keep their configuration after the caller has moved on to another.
_current: ContextVar[Settings | None] = ContextVar("reprocrowd_settings", default=None)


def settings() -> Settings:
    """The configuration in force here: the one given with ``using``, else the user's configuration file."""
    given = _current.get()
    return file_settings() if given is None else given


@contextmanager
def using(cfg: Settings) -> Iterator[Settings]:
    """Run the enclosed code, and the jobs it starts, with ``cfg`` instead of the user's configuration file. Other threads
    and the code around it are unaffected, so one process can work with several configurations at once."""
    token = _current.set(cfg)
    try:
        yield cfg
    finally:
        _current.reset(token)


def private_folders() -> list[Path]:
    """Folders with configuration files (tokens, API keys) and the registry, which code under analysis must not read: the
    user's own configuration, and the one in force where it came from another file."""
    cfg = settings()
    files = [config_path(), *([cfg._source] if cfg._source else []), cfg.registry.expanduser()]
    return list(dict.fromkeys(f.resolve().parent for f in files))
