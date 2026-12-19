// The app's own ReproCrowd backend (backend/, `python -m reprocrowd serve`), started on demand on a free local
// port with a random bearer token, and stopped when the app quits. Nothing else can use it without the token.
//
// Which backend runs, in order:
//   1. Settings → Backend → Advanced: start command, if set ({host}, {port} filled in)
//   2. the bundled Python runtime with reprocrowd installed (resources/backend, made by scripts/bundle-backend.mjs)
//   3. in a development checkout: `uv run --project backend python -m reprocrowd serve`
//
// Its config (REPROCROWD_CONFIG) is written at every start from the user's part (userData/backend.toml: LLM and
// agent profiles, OpenAlex, run limits; editable in Settings) and the app's part ([server], no package
// database, the Zenodo choices from Settings, and [converters.docling] argv for the app's own Docling install unless
// the user's part sets it).
import { app } from "electron";
import { ChildProcess, execFile, spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import net from "node:net";
import path from "node:path";
import { applyProfileChange, replaceDependencyInstallScope, replaceProfile, replaceSandboxEnforcement, setDefaultProfile, upgradeShippedProfiles, configuredProfiles, type ProfileKind, type Profile } from "./profiles";
import { parse, stringify } from "smol-toml";
import * as applog from "./applog";
import * as docling from "./docling";
import { searchPath, splitCommand, which } from "./processes";
import { loadSettings, userData } from "./settings";

const READY_TIMEOUT = 180_000; // `uv run` may build the environment first
const RETRY_AFTER = 30_000;
const LOG_LINES = 400;

export type BackendState = "stopped" | "starting" | "running" | "failed";

export interface BackendStatus {
  state: BackendState;
  url: string | null;
  command: string | null;
  kind: "custom" | "bundled" | "development" | null;
  pid: number | null;
  message: string | null;
  configFile: string;
  userConfigFile: string;
}

interface Running {
  proc: ChildProcess;
  base: string;
  token: string;
  argv: string[];
  kind: BackendStatus["kind"];
  ready: Promise<void>;
  exited?: number | null;
}

let running: Running | undefined;
let lastFailure: { at: number; message: string } | undefined;
let starting: Promise<Running> | undefined;
// The process start() spawned and is waiting on, before it answers; stop() ends it too (quitting during startup).
let launching: Running | undefined;
// Bumped by stop(): a start() begun before it gives up, and doesn't spawn or keep polling.
let generation = 0;
const log: string[] = [];

export const userConfigFile = () => path.join(userData(), "backend.toml");
const configFile = () => path.join(userData(), "backend", "config.toml");
const pidFile = () => path.join(userData(), "backend", "pid");

const run = (file: string, args: string[], timeout: number) =>
  new Promise<string>((resolve, reject) =>
    execFile(file, args, { encoding: "utf8", timeout, windowsHide: true }, (error, stdout) => (error ? reject(error) : resolve(stdout))));

const identityFile = () => path.join(userData(), "backend", "pid-identity.json");

/** When a process started and its command line, where both can be read (Linux and Windows); null if it is gone; undefined
 * where it can't be told (macOS). Throws if the answer is incomplete (the caller then keeps its record and tries later).
 * The start time tells a recycled pid apart from the process it once named. */
async function identity(pid: number): Promise<{ started: string; cmd: string } | null | undefined> {
  if (!Number.isInteger(pid) || pid <= 0) return null;
  if (process.platform === "linux") {
    let stat: string;
    try {
      stat = fs.readFileSync(`/proc/${pid}/stat`, "utf8");
    } catch {
      return null;
    }
    const started = stat.slice(stat.lastIndexOf(")") + 2).split(" ")[19];
    return { started, cmd: fs.readFileSync(`/proc/${pid}/cmdline`, "utf8").split("\0").join(" ") };
  }
  if (process.platform !== "win32") return undefined;
  const powershell = path.join(process.env.SystemRoot ?? "C:\\Windows", "System32", "WindowsPowerShell", "v1.0", "powershell.exe");
  const script = `$ErrorActionPreference = 'Stop'; $p = Get-CimInstance Win32_Process -Filter "ProcessId=${pid}"; if ($p) { @{ started = "$($p.CreationDate.ToUniversalTime().Ticks)"; cmd = $p.CommandLine } | ConvertTo-Json -Compress }`;
  const out = (await run(powershell, ["-NoProfile", "-NonInteractive", "-Command", script], 15_000)).trim();
  if (!out) return null;
  const { started, cmd } = JSON.parse(out);
  if (!/^\d+$/.test(String(started)) || typeof cmd !== "string") throw new Error(`incomplete process record for ${pid}`);
  return { started: String(started), cmd };
}

/** Note who the backend just started is, so a later start can recognise it if the app is killed. */
async function rememberIdentity(pid: number, port: number, kind: string) {
  try {
    const id = await identity(pid);
    if (id && fs.existsSync(pidFile()) && fs.readFileSync(pidFile(), "utf8").trim() === String(pid))
      fs.writeFileSync(identityFile(), JSON.stringify({ pid, port, kind, started: id.started }));
  } catch {
    /* no record: a backend left behind is then not stopped */
  }
}

/** A backend a previous run left behind (the app was killed): stop it, only if it is provably that process — the same
 * pid, start time and `reprocrowd serve --port` command line recorded when it started. Where that can't be checked
 * (macOS, or no record), or if the check itself fails, nothing is touched; the record stays until this start replaces it. Returns
 * what was done, for the log. The bundled backend alone is ended (its Job Object ends the jobs it started); a wrapper
 * (development `uv run`, a custom command) with what it started. */
async function stopStale(): Promise<string | undefined> {
  let pid: number;
  let known: { pid?: number; port?: number; kind?: string; started?: string } | undefined;
  try {
    pid = Number(fs.readFileSync(pidFile(), "utf8").trim());
    known = fs.existsSync(identityFile()) ? JSON.parse(fs.readFileSync(identityFile(), "utf8")) : undefined;
  } catch {
    return undefined; // no record
  }
  const forget = (): undefined => {
    try {
      fs.rmSync(pidFile(), { force: true });
      fs.rmSync(identityFile(), { force: true });
    } catch {
      /* a record that can't be removed now never stops the backend from starting */
    }
    return undefined;
  };
  if (!pid || known?.pid !== pid || !known.started || !known.port) return forget();
  try {
    const now = await identity(pid);
    if (now === undefined) return forget();
    const cmd = ` ${now?.cmd ?? ""} `;
    const same = now !== null && now.started === known.started && cmd.includes("reprocrowd") && cmd.includes(" serve ")
      && (cmd.includes(` --port ${known.port} `) || cmd.includes(` --port=${known.port} `));
    if (same) {
      if (process.platform === "win32") await run(path.join(process.env.SystemRoot ?? "C:\\Windows", "System32", "taskkill.exe"), ["/PID", String(pid), ...(known.kind === "bundled" ? [] : ["/T"]), "/F"], 15_000);
      else process.kill(pid, "SIGTERM");
    }
    forget();
    return same ? `(stopped a backend left over from an earlier run, pid ${pid})` : undefined;
  } catch {
    // Couldn't tell now: that process is left alone, and the record stays. Once this start writes its own backend's record
    // the old one is gone; if this start fails before that, the next start checks it again and stops the process only if
    // it then proves to be that backend (never a wrong process; see the contracts).
    return undefined;
  }
}

export const DEFAULT_USER_CONFIG = `# ReproCrowd backend configuration (the part you can change). The app adds [server], the Zenodo
# choices from Settings and (unless set here) [converters.docling] argv, when it starts the backend. Saving here
# restarts the backend.

[openalex]
api_key = ""               # needed for OpenAlex cached content (PDF, GROBID TEI)
mailto = ""                # your e-mail for OpenAlex's polite pool (optional)

[downloads]
max_download_mb = 200
warn_download_mb = 50      # the fetch dialog warns above this and leaves larger files unticked; 0: no warning
max_upload_mb = 500
max_unpack_mb = 20000      # a zip archive that unpacks to more is refused (zip bombs)
max_unpack_files = 20000

[zenodo]
license = "cc-by-4.0"

# Runs of the master script (the template's command, in your environment: R, Python, …).
[run]
timeout_s = 7200
enforce_sandbox = true
dependency_install_scope = "isolated"   # original code: "isolated" (a library in the package folder) or "global" (your own R and Python libraries)

# Prompt budgets of the descriptive reproducibility check, in characters (step 7 can change the paper budget per run).
# Over the paper budget, small documents (supplements) and methods/results are kept first and the rest is excerpted.
# A full prompt at the defaults is ~175k tokens for Codex (272k window) and ~400k for Claude (1M window); lower them for smaller models.
[descriptive]
# paper_budget = 400000    # paper text
# code_budget = 200000     # author scripts in total
# script_budget = 80000    # one author script; a longer one is left out whole

[llm]
# Text parsing (extracting targets and analysis steps): the profile picked unless a step chooses another.
default_profile = "claude-opus"

# {model} and {effort} are substituted; the prompt is sent on stdin, in the package folder. Every run names both (the
# profile's, or a model picked for the run); a profile without them can't run, since no run falls back on a CLI's own
# defaults, so each call records what it asked for.
# Each CLI gets only the environment any program needs plus its own and its model providers' variables;
# env_pass = ["MY_GATEWAY_*"] in a profile passes on more.
[llm.profiles.claude-opus]
argv = ["claude", "-p", "--output-format", "json", "--model", "{model}", "--effort", "{effort}"]
read_files_argv = ["--allowedTools", "Read"]
json_schema_argv = ["--json-schema", "{schema}"]
output = "claude-json"
model = "claude-opus-5-5"
effort = "high"
timeout_s = 1800

# OpenCode (https://opencode.ai), with the models you have there. The prompt goes to stdin; output =
# "opencode-json" reads its "run --format json" event stream. Its models depend on your providers, so set one of
# yours and its variant (effort) in the profile form (LLM button); until then its runs are refused.
[llm.profiles.opencode]
argv = ["opencode", "run", "--format", "json", "-m", "{model}", "--variant", "{effort}"]
output = "opencode-json"
model = ""
effort = ""
timeout_s = 1800

# Codex CLI (https://developers.openai.com/codex), signed in with "codex login". exec --json emits one event per line
# ("codex-json"). The read-only sandbox lets it read the package files without changing them. --ignore-user-config skips
# ~/.codex/config.toml (MCP servers, default model) but keeps the login; --disable apps/plugins keeps ChatGPT
# connectors (e.g. GitHub actions) away from the agent. The prompt goes to stdin.
[llm.profiles.codex]
argv = ["codex", "exec", "--json", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--disable", "apps",
        "--disable", "plugins", "-m", "{model}", "-c", "model_reasoning_effort={effort}", "-s", "read-only"]
output = "codex-json"
model = "gpt-6.2-sol"
effort = "high"
timeout_s = 1800

# Antigravity's CLI (agy), signed in with "agy login". It reads the prompt only as a stream-json message (the app
# wraps it); output = "agy-stream-json" reads its events. The settings deny commands, writes, MCP servers (plugins)
# and opening URLs. Its model names include the effort (gemini-4-neon-low, ...).
[llm.profiles.antigravity]
argv = ["agy", "--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands", "--model", "{model}", "--effort", "{effort}", "--settings", '{"permissions":{"deny":["mcp(*)","read_url(*)","execute_url(*)","command(*)","write_file(*)"]}}']
json_schema_argv = ["--json-schema", "{schema}"]
output = "agy-stream-json"
model = "gemini-4-neon-high"
effort = "high"
timeout_s = 1800

# Coding agents for code generation. {tools}: the allowed tools, plus exec_tools when running the analysis is allowed.
[agent]
# Code generation: the profile picked unless the step chooses another.
default_profile = "claude-opus"

[agent.profiles.claude-opus]
argv = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits",
        "--model", "{model}", "--effort", "{effort}", "--allowedTools", "{tools}"]
# When the analysis must not run: --allowedTools only pre-approves tools (Claude Code still runs read-only commands
# such as ls), so Bash is denied outright.
no_exec_argv = ["--disallowedTools", "Bash"]
tools = ["Read", "Write", "Edit", "Glob", "Grep"]
exec_tools = ["Bash(Rscript:*)", "Bash(R:*)", "Bash(python:*)", "Bash(python3:*)", "Bash(snakemake:*)", "Bash(pip:*)", "Bash(ls:*)"]
model = "claude-opus-5-5"
effort = "high"
timeout_s = 7200
events = "claude-stream-json"

# OpenCode as a headless coding agent: --auto approves the tool calls it makes (Read/Write/Edit/Glob/Grep/Bash).
# When the analysis must not run, no_exec_env denies every tool but reading and editing (--auto approves only what
# is not denied). Set one of your models and its variant (effort) in the profile form (LLM button); until then its
# runs are refused.
[agent.profiles.opencode]
argv = ["opencode", "run", "--format", "json", "-m", "{model}", "--variant", "{effort}", "--auto"]
no_exec_env = { OPENCODE_PERMISSION = '{"*":"deny","read":"allow","edit":"allow","glob":"allow","grep":"allow","list":"allow","todowrite":"allow"}' }
model = ""
effort = ""
timeout_s = 7200
events = "opencode-json"

# Codex as a headless coding agent, in the workspace-write sandbox (writes confined to the package folder by Codex).
# When the analysis must not run, no_exec_argv removes its shell and sub-agents and gives it ReproCrowd's read-only
# file server instead ({python} = the backend's Python); it edits with apply_patch.
[agent.profiles.codex]
argv = ["codex", "exec", "--json", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--disable", "apps",
        "--disable", "plugins", "-m", "{model}", "-c", "model_reasoning_effort={effort}", "-s", "workspace-write"]
no_exec_argv = ["--disable", "shell_tool", "--disable", "unified_exec", "--disable", "multi_agent", "-c", "mcp_servers.rc_files.command='{python}'", "-c", 'mcp_servers.rc_files.args=["-I", "-m", "reprocrowd.mcp_files"]', "-c", 'mcp_servers.rc_files.default_tools_approval_mode="approve"']
tools = []
exec_tools = []
model = "gpt-6.2-sol"
effort = "high"
timeout_s = 7200
events = "codex-json"

# Antigravity (agy) as a coding agent: every tool call is approved except MCP servers (plugins) and opening URLs.
# When the analysis must not run, no_exec_argv adds command(*) to the denied tools (deny rules win over
# --dangerously-skip-permissions; a later --settings wins or merges, so the superset applies either way).
[agent.profiles.antigravity]
argv = ["agy", "--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands", "--model", "{model}", "--effort", "{effort}", "--dangerously-skip-permissions", "--settings", '{"permissions":{"deny":["mcp(*)","read_url(*)","execute_url(*)"]}}']
no_exec_argv = ["--settings", '{"permissions":{"deny":["mcp(*)","read_url(*)","execute_url(*)","command(*)"]}}']
tools = []
exec_tools = []
model = "gemini-4-neon-high"
effort = "high"
timeout_s = 7200
events = "agy-stream-json"
`;

/** Whether the user's backend configuration sets the Docling command itself ([converters.docling] argv): then the app's
 * own install isn't used. */
export function doclingConfiguredByUser(): boolean {
  try {
    return (parse(readUserConfig()) as any).converters?.docling?.argv !== undefined;
  } catch {
    return false;
  }
}

export function readUserConfig(): string {
  const f = userConfigFile();
  if (!fs.existsSync(f)) {
    fs.mkdirSync(path.dirname(f), { recursive: true });
    fs.writeFileSync(f, DEFAULT_USER_CONFIG, { mode: 0o600 });
  } else if (process.platform !== "win32" && (fs.statSync(f).mode & 0o077) !== 0) {
    fs.chmodSync(f, 0o600); // written world-readable by older versions
  }
  const text = fs.readFileSync(f, "utf8");
  // Claude Code profiles an earlier version shipped and nobody edited become today's (claude-opus).
  let upgraded: string | null = null;
  try {
    upgraded = upgradeShippedProfiles(text, DEFAULT_USER_CONFIG);
  } catch { /* unparsable: the backend reports it */ }
  if (upgraded === null) return text;
  const backup = f + ".before-upgrade";
  if (!fs.existsSync(backup)) fs.writeFileSync(backup, text, { mode: 0o600 });
  fs.writeFileSync(f, upgraded, { mode: 0o600 });
  return upgraded;
}

/** Check and save the user's part of the config; the caller restarts the backend. */
function writeUserConfig(text: string) {
  const user = parse(text) as Record<string, any>;
  for (const k of ["server", "database"]) if (k in user) throw new Error(`[${k}] is set by the app; remove it from the backend configuration.`);
  fs.writeFileSync(userConfigFile(), text, { mode: 0o600 }); // it may hold API keys (OpenAlex)
  fs.chmodSync(userConfigFile(), 0o600);
}

function remember(line: string) {
  applog.write("backend", line);
  log.push(line);
  if (log.length > LOG_LINES) log.splice(0, log.length - LOG_LINES);
}

export const logTail = (n = 40) => log.slice(-n).join("\n");

const bundleDir = () => (app.isPackaged ? path.join(process.resourcesPath, "backend") : path.join(app.getAppPath(), "build", "backend"));
const bundledPython = () => path.join(bundleDir(), "python", process.platform === "win32" ? "python.exe" : path.join("bin", "python3"));
const devProject = () => path.join(app.getAppPath(), "..", "backend");

function launch(host: string, port: number): { argv: string[]; kind: BackendStatus["kind"]; env: Record<string, string> } {
  const custom = loadSettings().backendCmd.trim();
  if (custom) {
    const argv = splitCommand(custom).map((w) => w.replaceAll("{host}", host).replaceAll("{port}", String(port)));
    return { argv, kind: "custom", env: {} };
  }
  const serve = ["-m", "reprocrowd", "serve", "--host", host, "--port", String(port)];
  if (fs.existsSync(bundledPython())) return { argv: [bundledPython(), ...serve], kind: "bundled", env: { PYTHONNOUSERSITE: "1" } };
  if (!app.isPackaged && fs.existsSync(path.join(devProject(), "pyproject.toml"))) {
    const uv = which("uv");
    if (uv) return { argv: [uv, "run", "--project", devProject(), "python", ...serve], kind: "development", env: {} };
  }
  throw new Error("No ReproCrowd backend found: this build has no bundled backend, and there is no ../backend/ source with uv to run it. Set a start command in Settings → Backend → Advanced: start command.");
}

function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const port = (srv.address() as net.AddressInfo).port;
      srv.close(() => resolve(port));
    });
  });
}

function writeConfig(port: number, token: string) {
  let user: Record<string, any>;
  try {
    user = parse(readUserConfig()) as Record<string, any>;
  } catch (e) {
    throw new Error(`The backend configuration (Settings → Backend) isn't valid TOML: ${(e as Error).message}`);
  }
  const s = loadSettings();
  const llm = (user.llm ?? {}) as Record<string, any>;
  const profiles = { ...((llm.profiles ?? {}) as Record<string, any>) };
  // The OpenCode profile is the model-capable profile the "LLM models" feature relies on; keep it present even if the
  // user's config was written by an older version or edited to drop it.
  if (!profiles.opencode) profiles.opencode = { argv: ["opencode", "run", "--format", "json", "-m", "{model}", "--variant", "{effort}"], output: "opencode-json", model: "", effort: "", timeout_s: 1800 };
  // Docling: the app's own install (made on request), unless the user configured it or has a docling command.
  const converters = (user.converters ?? {}) as Record<string, any>;
  const doclingArgv = converters.docling?.argv !== undefined ? undefined : docling.converterArgv();
  const agent = (user.agent ?? {}) as Record<string, any>;
  const agentProfiles = { ...((agent.profiles ?? {}) as Record<string, any>) };
  // Same for the headless coding agent: keep an OpenCode profile so the agent can use the user's OpenCode models.
  if (!agentProfiles.opencode) agentProfiles.opencode = { argv: ["opencode", "run", "--format", "json", "-m", "{model}", "--variant", "{effort}", "--auto"], model: "", effort: "", timeout_s: 7200, events: "opencode-json",
    no_exec_env: { OPENCODE_PERMISSION: '{"*":"deny","read":"allow","edit":"allow","glob":"allow","grep":"allow","list":"allow","todowrite":"allow"}' } };
  const cfg = {
    ...user,
    llm: { ...llm, profiles },
    agent: { ...agent, profiles: agentProfiles },
    ...(doclingArgv ? { converters: { ...converters, docling: { ...(converters.docling ?? {}), argv: doclingArgv } } } : {}),
    server: { host: "127.0.0.1", port, token, registry: path.join(userData(), "registry.json"), allowed_roots: [] },
    database: { url: "" },
    zenodo: { ...(user.zenodo ?? {}), sandbox: s.zenodo.sandbox, community: s.zenodo.community, token: "" },
  };
  fs.mkdirSync(path.dirname(configFile()), { recursive: true });
  fs.writeFileSync(configFile(), stringify(cfg), { mode: 0o600 });
}

async function healthy(base: string, token: string): Promise<boolean> {
  try {
    const r = await fetch(`${base}/v1/health`, { headers: { Authorization: `Bearer ${token}` }, signal: AbortSignal.timeout(2000) });
    return r.ok;
  } catch {
    return false;
  }
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

function drain(stream: NodeJS.ReadableStream | null) {
  if (!stream) return;
  let rest = "";
  stream.setEncoding("utf8");
  stream.on("data", (chunk: string) => {
    const lines = (rest + chunk).split(/\r?\n/);
    rest = lines.pop()!;
    lines.filter((l) => l.trim()).forEach(remember);
  });
  stream.on("end", () => rest.trim() && remember(rest));
}

class Cancelled extends Error {}

async function start(): Promise<Running> {
  const gen = generation;
  const cancelled = () => gen !== generation;
  const host = "127.0.0.1";
  const port = await freePort();
  if (cancelled()) throw new Cancelled("The backend was stopped while it was starting.");
  const token = crypto.randomBytes(24).toString("base64url");
  const stale = await stopStale();
  if (cancelled()) throw new Cancelled("The backend was stopped while it was starting.");
  writeConfig(port, token);
  const { argv, kind, env } = launch(host, port);
  const exe = which(argv[0]);
  if (!exe) throw new Error(`Can't start the backend: “${argv[0]}” isn't installed, or not on the PATH.`);
  log.length = 0;
  if (stale) remember(stale);
  remember(`$ ${argv.join(" ")}`);
  const proc = spawn(exe, argv.slice(1), {
    cwd: userData(),
    env: { ...process.env, ...env, PATH: searchPath(), REPROCROWD_CONFIG: configFile(), PYTHONUNBUFFERED: "1" },
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: true,
  });
  // Recorded while the backend starts (PowerShell is slow on Windows) and finished before it counts as ready, so only a
  // kill during the start itself can leave a backend the next start won't recognise.
  let identityRecorded: Promise<void> = Promise.resolve();
  if (proc.pid) {
    fs.writeFileSync(pidFile(), String(proc.pid));
    identityRecorded = rememberIdentity(proc.pid, port, kind ?? "custom");
  }
  const base = `http://${host}:${port}`;
  const me: Running = { proc, base, token, argv, kind, ready: Promise.resolve() };
  launching = me;
  drain(proc.stdout);
  drain(proc.stderr);
  const spawnError = new Promise<Error>((resolve) => proc.on("error", resolve));
  proc.on("exit", (code, signal) => {
    me.exited = code;
    if (fs.existsSync(pidFile()) && fs.readFileSync(pidFile(), "utf8").trim() === String(proc.pid)) {
      fs.rmSync(pidFile(), { force: true });
      fs.rmSync(identityFile(), { force: true });
    }
    remember(`(exited with ${code !== null ? `code ${code}` : `signal ${signal}`})`);
    if (running === me) running = undefined;
    if (launching === me) launching = undefined;
  });
  let failed: Error | undefined;
  spawnError.then((e) => (failed = e));
  const deadline = Date.now() + READY_TIMEOUT;
  while (Date.now() < deadline) {
    if (cancelled()) throw new Cancelled("The backend was stopped while it was starting.");
    if (failed) {
      if (launching === me) launching = undefined;
      throw new Error(`Couldn't run “${argv[0]}”: ${failed.message}`);
    }
    if (me.exited !== undefined) throw new Error(`The backend stopped right away (exit code ${me.exited}).\n\n${logTail(20)}`);
    if (await healthy(base, token)) {
      await identityRecorded;
      if (cancelled()) throw new Cancelled("The backend was stopped while it was starting.");
      launching = undefined;
      running = me;
      return me;
    }
    await sleep(400);
  }
  if (launching === me) launching = undefined;
  proc.kill("SIGTERM");
  throw new Error(`The backend didn't answer within ${READY_TIMEOUT / 1000} s, so it was stopped.\n\n${logTail(20)}`);
}

/** The running backend, started if needed. Concurrent callers share one start; a failed start is not retried for a while. */
export async function ensure(): Promise<{ base: string; token: string }> {
  if (running && running.exited === undefined) return running;
  if (starting) return starting;
  if (lastFailure && Date.now() - lastFailure.at < RETRY_AFTER) throw new StartError(lastFailure.message);
  const p = start().then(
    (r) => {
      lastFailure = undefined;
      return r;
    },
    (e: Error) => {
      if (!(e instanceof Cancelled)) lastFailure = { at: Date.now(), message: e.message };
      throw new StartError(e.message);
    },
  );
  starting = p;
  try {
    return await p;
  } finally {
    if (starting === p) starting = undefined; // stop() may have dropped it, and a new start begun since
  }
}

export class StartError extends Error {}

export function status(): BackendStatus {
  const r = running && running.exited === undefined ? running : undefined;
  return {
    state: r ? "running" : starting ? "starting" : lastFailure ? "failed" : "stopped",
    url: r?.base ?? null,
    command: r ? r.argv.join(" ") : null,
    kind: r?.kind ?? null,
    pid: r?.proc.pid ?? null,
    message: !r && lastFailure ? lastFailure.message : null,
    configFile: configFile(),
    userConfigFile: userConfigFile(),
  };
}

/** Stop the backend: SIGTERM lets it end running jobs (they're recorded as interrupted); SIGKILL after 10 s.
 * A backend that is still starting is stopped too, and its start() gives up. */
export async function stop(): Promise<void> {
  generation++;
  starting = undefined;
  const r = running ?? launching;
  running = undefined;
  launching = undefined;
  if (!r || r.exited !== undefined || r.proc.pid === undefined) return;
  const done = new Promise<void>((resolve) => r.proc.once("exit", () => resolve()));
  r.proc.kill("SIGTERM");
  const timer = setTimeout(() => r.proc.kill("SIGKILL"), 10_000);
  await done;
  clearTimeout(timer);
}

export async function restart() {
  await stop();
  lastFailure = undefined;
  return ensure();
}


export const profileConfig = () => configuredProfiles(readUserConfig());

/** Local administrator operation. Restore the exact previous text on failed restart. */
export async function saveProfile(kind: ProfileKind, name: string, profile: Profile, confirm?: (previous: string, next: string) => Promise<void>): Promise<string> {
  const previous = readUserConfig();
  const next = replaceProfile(previous, kind, name, profile);
  await confirm?.(previous, next);
  return saveConfigChange(previous, next, "profile");
}

/** Make a profile the default for its task (text parsing or code generation); restarts the backend like saveProfile. */
export async function setDefault(kind: ProfileKind, name: string): Promise<string> {
  const previous = readUserConfig();
  const next = setDefaultProfile(previous, kind, name);
  if (previous === next) return previous;
  return saveConfigChange(previous, next, "default profile");
}

export async function saveSandboxEnforcement(enforce: boolean): Promise<string> {
  const previous = readUserConfig();
  const next = replaceSandboxEnforcement(previous, enforce);
  if (previous === next) return previous;
  return saveConfigChange(previous, next, "sandbox setting");
}

export async function saveDependencyInstallScope(scope: Parameters<typeof replaceDependencyInstallScope>[1]): Promise<string> {
  const previous = readUserConfig();
  const next = replaceDependencyInstallScope(previous, scope);
  if (previous === next) return previous;
  return saveConfigChange(previous, next, "package install location");
}

export async function saveRawConfig(previous: string, next: string): Promise<void> {
  await saveConfigChange(previous, next, "configuration");
}

let configChangePending = false;
async function withConfigChange<T>(previous: string, change: () => Promise<T>): Promise<T> {
  if (configChangePending || readUserConfig() !== previous) throw new Error("The backend configuration changed. Reopen Settings and try again.");
  configChangePending = true;
  try {
    return await change();
  } finally {
    configChangePending = false;
  }
}

function saveConfigChange(previous: string, next: string, subject: string) {
  return withConfigChange(previous, () => applyProfileChange(previous, next, {
    backup(text) {
      const backup = userConfigFile() + ".bak";
      if (!fs.existsSync(backup)) fs.writeFileSync(backup, text, { mode: 0o600 });
    },
    write: writeUserConfig,
    restart,
  }, subject));
}
