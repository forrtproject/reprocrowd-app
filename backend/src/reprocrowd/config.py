"""Configuration (TOML). Everything executable (LLM commands) is configured here, never passed by API callers.
Location: $REPROCROWD_CONFIG, else ~/.config/reprocrowd/config.toml; missing file = defaults. Code using the library can
give another configuration instead of the file (``using``)."""
from __future__ import annotations

import os
import re
import tomllib
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator, Literal

from pydantic import BaseModel, Field, PrivateAttr

from .childenv import cli_name
from .errors import conflict


class LlmProfile(BaseModel):
    argv: list[str] = Field(min_length=1, description="command line; {model} and {effort} are substituted, the prompt goes to stdin")
    read_files_argv: list[str] = Field(default=[], description="appended when the LLM must read package files (cwd = package root)")
    env_pass: list[str] = Field(default=[], description="environment variables passed on besides the defaults for its CLI (childenv); "
                                                        "a trailing * matches a prefix, e.g. MY_GATEWAY_*")
    json_schema_argv: list[str] = Field(default=[], description="appended with {schema} = the task's output JSON Schema, for CLIs "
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
    tools: list[str] = Field(default=["Read", "Write", "Edit", "Glob", "Grep"], description="always allowed")
    exec_tools: list[str] = Field(
        default=["Bash(Rscript:*)", "Bash(R:*)", "Bash(python:*)", "Bash(python3:*)", "Bash(snakemake:*)", "Bash(pip:*)", "Bash(ls:*)"],
        description="added when the caller allows the agent to run the analysis (allow_exec)")
    model: str = Field(default="", description="model passed to the CLI as {model}; required to run (see resolve_model)")
    effort: str = Field(default="", description="effort level passed to the CLI as {effort}; required to run (see resolve_effort)")
    timeout_s: int = Field(default=7200, gt=0)
    events: Literal["claude-stream-json", "opencode-json", "codex-json", "agy-stream-json", "text"] = Field(default="claude-stream-json", description="how to read the agent's stdout as events")
    no_exec_argv: list[str] = Field(default=[], description="appended when the caller forbids running the analysis (allow_exec=false): "
                                                            "CLI flags that remove its command-running tools while keeping its read and edit tools")
    env_pass: list[str] = Field(default=[], description="environment variables passed on besides the defaults for its CLI (childenv); "
                                                        "a trailing * matches a prefix, e.g. MY_GATEWAY_*")
    no_exec_env: dict[str, str] = Field(default={}, description="environment added when allow_exec=false, e.g. OpenCode's "
                                                                "OPENCODE_PERMISSION denying every tool but reading and editing")


# The coding CLIs run in the package folder, where a package from someone else can carry their project settings:
# Claude Code's .claude/settings.json (hooks run commands), .mcp.json (MCP servers start without asking in -p mode)
# and CLAUDE.md; Codex's AGENTS.md; OpenCode's AGENTS.md and CLAUDE.md (#91). For Claude Code, `--safe-mode`,
# `--disable-slash-commands`, and `--no-session-persistence` (in print mode) also stop personal user customizations
# (plugins, skills, hooks, CLAUDE.md) from bloating context or adding extra model calls while keeping
# OAuth sign-in, model selection, built-in tools, and permissions intact. The user's `advisorModel` survives all of these: it lets the
# agent consult a second model, which takes a minute or more per job and is in no record, so ISOLATION_ENV switches it off. They are added when a command is built, so
# configurations written before them get them too. Checked with Claude Code 2.1 and codex-cli 0.152. OpenCode
# documents no switch for a project opencode.json; adopting a folder that has one warns about it.
_ISOLATION_ARGS = {
    "claude": ["--setting-sources", "user", "--strict-mcp-config", "--safe-mode", "--disable-slash-commands"],
    "codex": ["-c", "project_doc_max_bytes=0"],
}
ISOLATION_ENV = {"OPENCODE_DISABLE_PROJECT_CONFIG": "1", "OPENCODE_DISABLE_CLAUDE_CODE": "1", "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "1"}

# Codex top-level options that consume the next argv token before any subcommand.
_CODEX_VALUE_FLAGS = frozenset({
    "-c", "--config", "--enable", "--disable", "--remote", "--remote-auth-token-env", "--env",
    "-i", "--image", "-m", "--model", "--local-provider", "-p", "--profile", "-s", "--sandbox",
    "-C", "--cd", "--add-dir", "-a", "--ask-for-approval",
})


def _codex_subcommand(argv: list[str]) -> str | None:
    """First positional subcommand token in a Codex CLI invocation, skipping leading global flags."""
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            return None
        if tok in _CODEX_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok
    return None


def _codex_has_config_key(argv: list[str], key: str) -> bool:
    """True when ``argv`` sets ``key=...`` via ``-c`` / ``--config`` (separate or attached)."""
    pat = re.compile(rf"^{re.escape(key)}\s*=")
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            break
        if tok in ("-c", "--config") and i + 1 < len(argv):
            if pat.match(argv[i + 1]):
                return True
            i += 2
            continue
        if tok.startswith("--config=") and pat.match(tok.removeprefix("--config=")):
            return True
        if tok.startswith("-c") and len(tok) > 2 and pat.match(tok[2:]):
            return True
        i += 1
    return False


def _codex_has_approval(argv: list[str]) -> bool:
    """True when ``argv`` already configures Codex's approval policy by flag or config override."""
    if _codex_has_config_key(argv, "approval_policy"):
        return True
    for tok in argv[1:]:
        if tok == "--":
            break
        if tok in ("-a", "--ask-for-approval", "--approve-for-me", "--dangerously-bypass-approvals-and-sandbox"):
            return True
        if tok.startswith(("-a=", "--ask-for-approval=")) or (tok.startswith("-a") and len(tok) > 2):
            return True
    return False


def isolate_argv(argv: list[str]) -> list[str]:
    """``argv`` with the flags that keep its CLI from reading the package folder's own settings or personal
    customizations (see above). A flag the command already sets is left as it is."""
    if not argv:
        return argv
    name = cli_name(argv)
    if name == "claude":
        extra = [] if "--setting-sources" in argv else ["--setting-sources", "user"]
        extra += [] if "--strict-mcp-config" in argv else ["--strict-mcp-config"]
        extra += [] if "--safe-mode" in argv else ["--safe-mode"]
        extra += [] if "--disable-slash-commands" in argv else ["--disable-slash-commands"]
        if ("-p" in argv or "--print" in argv) and "--no-session-persistence" not in argv:
            extra.append("--no-session-persistence")
        return [argv[0], *extra, *argv[1:]]
    if name == "codex":
        extra: list[str] = []
        if _codex_subcommand(argv) in ("exec", "e") and not _codex_has_approval(argv):
            extra.extend(["-c", 'approval_policy="never"'])
        if not _codex_has_config_key(argv, "project_doc_max_bytes"):
            extra.extend(_ISOLATION_ARGS["codex"])
        return [*argv, *extra]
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


# The file server an editing-only Codex reads through (no_exec_argv of the shipped profile); recreation codegen adds its script writer.
CODEX_FILES_ARGS = 'mcp_servers.rc_files.args=["-I", "-m", "reprocrowd.mcp_files"]'

#: What a new installation starts with: the desktop app writes it out as its user's backend.toml (and takes its profile presets
#: from it), and its profiles are the defaults here. Each shipped profile's command is explained there.
SHIPPED = Path(__file__).with_name("default-config.toml")


@lru_cache
def _shipped() -> dict[str, Any]:
    return tomllib.loads(SHIPPED.read_text(encoding="utf-8"))


def _shipped_profiles(kind: Literal["llm", "agent"]) -> dict[str, Any]:
    """Without a configuration file, Claude Code's profile is called ``claude``; configurations and scripts name it so."""
    return {"claude" if name == "claude-opus" else name: profile for name, profile in _shipped()[kind]["profiles"].items()}


def _default_agents() -> dict[str, AgentProfile]:
    return {name: AgentProfile.model_validate(p) for name, p in _shipped_profiles("agent").items()}


def _default_profiles() -> dict[str, LlmProfile]:
    return {name: LlmProfile.model_validate(p) for name, p in _shipped_profiles("llm").items()}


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
    descriptive_code_budget: int = Field(default=250_000, ge=1_000, le=5_000_000, description="characters of numbered author scripts the descriptive "
                                         "check sends in total; scripts that don't fit are omitted whole and listed")
    descriptive_script_budget: int = Field(default=250_000, ge=1_000, le=5_000_000, description="characters of one numbered author script; a longer "
                                           "script is omitted whole and listed")
    descriptive_max_workers: int = Field(
        default=6, ge=1, le=12,
        description="maximum parallel LLM calls during the descriptive check's map-reduce phase (1 forces single-call mode)",
    )

    def path_allowed(self, p: Path) -> bool:
        if not self.allowed_roots:
            return True
        p = p.expanduser().resolve()
        return any(p.is_relative_to(r.expanduser().resolve()) for r in self.allowed_roots)


def config_path() -> Path:
    return Path(os.environ.get("REPROCROWD_CONFIG", "~/.config/reprocrowd/config.toml")).expanduser()


_SECTIONS = ("server", "openalex", "downloads", "llm", "converters", "database", "zenodo", "licensing", "github", "run", "descriptive", "agent")


def load_settings(path: str | os.PathLike[str] | None = None) -> Settings:
    """The configuration in ``path`` (default: ``config_path()``); the defaults where there is no such file. A ValueError, such
    as pydantic's or tomllib's, says what is wrong in it."""
    path = Path(path).expanduser() if path else config_path()
    if not path.exists():
        return Settings()
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    for where, prefix, names in ((raw, "", _SECTIONS), (raw.get("converters", {}), "converters.", ("grobid", "docling"))):
        for name in names:
            if not isinstance(where.get(name, {}), dict):
                raise ValueError(f"{prefix}{name} must be a table ([{prefix}{name}]), not {where[name]!r}")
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
    for k in ("paper_budget", "code_budget", "script_budget", "max_workers"):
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


def reload_profiles() -> Settings:
    """Read the LLM and agent profiles in the user's configuration file again, for the running process. Everything else keeps the values it
    started with. Work under way goes on: it names its profiles, and a file that lacks one of the present profiles is refused."""
    cfg, new = file_settings(), load_settings()
    gone = [n for n in cfg.llm_profiles if n not in new.llm_profiles] + [n for n in cfg.agent_profiles if n not in new.agent_profiles]
    if gone:
        raise conflict("profiles_removed", f"The configuration no longer has {', '.join(gone)}. Restart the service to use it.", {"profiles": gone})
    cfg.llm_profiles, cfg.agent_profiles = new.llm_profiles, new.agent_profiles  # before the defaults, which name one of them
    cfg.llm_default_profile, cfg.agent_default_profile = new.llm_default_profile, new.agent_default_profile
    return cfg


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
