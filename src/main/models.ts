// Which LLM models the user can use, and from which CLI. Each installed agent CLI is asked for its own list:
// `opencode models` lists only providers the user has credentials for (plus OpenCode's free models), `codex debug
// models` the models of the signed-in Codex account, `agy models` those of the signed-in Antigravity account. Claude
// Code has no list command: once it is signed in, the app offers a fixed list of versioned model names (CLAUDE_MODELS),
// never the tier aliases, so a run names the exact version it asked for. A model belongs to the CLI that listed it;
// the renderer never routes it to another CLI.
import { exec } from "node:child_process";
import { searchPath, which } from "./processes";

export interface LlmModel {
  cli: "claude" | "opencode" | "codex" | "t3" | "agy";
  /** The model's provider/family, e.g. "unigpt", "opencode", "ollama". */
  provider: string;
  /** Full id passed to the CLI, e.g. "unigpt/DeepSeek-V4-Flash". */
  id: string;
  /** Human-readable name, e.g. "DeepSeek V4 Flash". */
  name: string;
}

const TTL = 5 * 60_000; // the CLI's model list doesn't change often; re-detect at most every few minutes
type Cli = LlmModel["cli"];
/** installed: the supported CLIs found on PATH. needsLogin: installed CLIs that report no login. loginUnknown: installed
 * CLIs whose login check couldn't tell. claudeNeedsLogin is kept for older renderer code. */
interface ModelSet { available: LlmModel[]; claudeNeedsLogin: boolean; needsLogin: Cli[]; installed: Cli[]; loginUnknown: Cli[] }
let cache: { at: number; value: ModelSet } | undefined;

function run(cmd: string): Promise<string> {
  return new Promise((resolve) => {
    exec(cmd, { timeout: 20_000, maxBuffer: 16 * 1024 * 1024, env: { ...process.env, PATH: searchPath() } }, (_err, stdout) => resolve(stdout ?? ""));
  });
}

/** Whether Codex is signed in, from `codex login status` ("Logged in using …" / "Not logged in"); undefined if it can't tell. */
function codexLoggedIn(): Promise<boolean | undefined> {
  return new Promise((resolve) => {
    exec("codex login status", { timeout: 20_000, env: { ...process.env, PATH: searchPath() } }, (_err, stdout, stderr) => {
      const text = `${stdout ?? ""}\n${stderr ?? ""}`;
      resolve(/not logged in/i.test(text) ? false : /logged in/i.test(text) ? true : undefined);
    });
  });
}

/** Whether Antigravity is signed in: `agy login --status` exits 0 if so, 1 if not; undefined if it can't tell. */
function agyLoggedIn(): Promise<boolean | undefined> {
  return new Promise((resolve) => {
    exec("agy login --status", { timeout: 20_000, env: { ...process.env, PATH: searchPath() } }, (err) => {
      resolve(!err ? true : typeof err.code === "number" && err.code === 1 ? false : undefined);
    });
  });
}

/** Antigravity's models (`agy models`): one `id<TAB>name` line each, as `agy/<id>`. */
export function parseAgyModels(out: string): LlmModel[] {
  return out.split(/\r?\n/).flatMap((line) => {
    const [id, name] = line.split("\t").map((x) => x.trim());
    return id && /^[\w.-]+$/.test(id) ? [{ cli: "agy" as const, provider: "antigravity", id: `agy/${id}`, name: name || id }] : [];
  });
}

/** Codex's model catalog (`codex debug models`, JSON): the models listed for the signed-in account, as `codex/<slug>`. */
export function parseCodexModels(out: string): LlmModel[] {
  try {
    const raw = JSON.parse(out);
    const list: any[] = Array.isArray(raw) ? raw : Array.isArray(raw?.models) ? raw.models : [];
    return list.filter((m) => m && typeof m.slug === "string" && (m.visibility ?? "list") === "list")
      .map((m) => ({ cli: "codex", provider: "codex", id: `codex/${m.slug}`, name: typeof m.display_name === "string" ? m.display_name : m.slug }));
  } catch {
    return [];
  }
}

/** Lines like `provider/model` (OpenCode lists one id per line). */
function parseModels(out: string): string[] {
  return out
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter((l) => /^[^\s]+\/[^\s]+$/.test(l));
}

/** Claude Code's models by full name, newest first per tier; `--model` takes these as they are. Update when Anthropic
 * releases a model. Fable needs usage credits on top of a subscription; without them Claude Code says so at run time. */
export const CLAUDE_MODELS: [string, string][] = [
  ["claude-opus-5-5", "Opus 5.5"],
  ["claude-opus-5", "Opus 5"],
  ["claude-opus-4-8", "Opus 4.8"],
  ["claude-sonnet-5-5", "Sonnet 5.5"],
  ["claude-sonnet-5", "Sonnet 5"],
  ["claude-sonnet-4-6", "Sonnet 4.6"],
  ["claude-haiku-5-5", "Haiku 5.5"],
  ["claude-haiku-4-5", "Haiku 4.5"],
  ["claude-fable-5-2", "Fable 5.2"],
  ["claude-fable-5-1", "Fable 5.1"],
];

/** Whether Claude Code is signed in (`claude auth status` prints JSON with `loggedIn`); undefined if it can't tell. */
async function claudeLoggedIn(): Promise<boolean | undefined> {
  try {
    const st = JSON.parse(await run("claude auth status --json"));
    return typeof st?.loggedIn === "boolean" ? st.loggedIn : undefined;
  } catch {
    return undefined;
  }
}

function displayName(short: string): string {
  return short.replace(/[-_]+/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

function modelOf(id: string, cli: LlmModel["cli"]): LlmModel {
  const i = id.indexOf("/");
  const provider = i > 0 ? id.slice(0, i) : "";
  const short = i > 0 ? id.slice(i + 1) : id;
  return { cli, provider, id, name: displayName(short) };
}

let pending: Promise<ModelSet> | undefined;

/** The models the user can use. Cached for a few minutes; callers asking while a detection runs share it. */
export function detectLlmModels(refresh = false): Promise<ModelSet> {
  if (!refresh && cache && Date.now() - cache.at < TTL) return Promise.resolve(cache.value);
  if (!pending) pending = detect().finally(() => (pending = undefined));
  return pending;
}

async function detect(): Promise<ModelSet> {
  const lists: { cli: Cli; command: string }[] = [];
  if (which("opencode")) lists.push({ cli: "opencode", command: "opencode models" });
  // T3 Code's list is shown for information only: no shipped profile runs t3code, so its models are labelled
  // "no compatible profile" and can't be selected for a run, whichever providers they come from.
  if (which("t3code")) lists.push({ cli: "t3", command: "t3code models" });
  else if (which("t3")) lists.push({ cli: "t3", command: "t3 models" });
  const hasCodex = !!which("codex");
  const hasAgy = !!which("agy");
  // The CLIs are asked at the same time: each can take a while (it may check its providers over the network).
  const [outs, claude, codexIn, codexModels, agyIn, agyModels] = await Promise.all([
    Promise.all(lists.map(async (c) => ({ cli: c.cli, out: await run(c.command) }))),
    which("claude") ? claudeLoggedIn() : Promise.resolve(undefined),
    hasCodex ? codexLoggedIn() : Promise.resolve(undefined),
    hasCodex ? run("codex debug models") : Promise.resolve(""),
    hasAgy ? agyLoggedIn() : Promise.resolve(undefined),
    hasAgy ? run("agy models") : Promise.resolve(""),
  ]);
  const found: LlmModel[] = [];
  const seen = new Set<string>();
  for (const { cli, out } of outs) {
    for (const id of parseModels(out)) {
      if (seen.has(`${cli}:${id}`)) continue;
      seen.add(`${cli}:${id}`);
      found.push(modelOf(id, cli));
    }
  }
  // Claude Code: the versioned models once signed in. The `claude/` (and Codex's `codex/`, Antigravity's `agy/`)
  // prefix makes each CLI its own family; the renderer strips it before handing the model to the CLI (cliModel).
  if (claude) for (const [model, name] of CLAUDE_MODELS) found.push({ cli: "claude", provider: "claude", id: `claude/${model}`, name });
  if (codexIn !== false) found.push(...parseCodexModels(codexModels)); // unknown login state: still list the catalog
  if (agyIn !== false) found.push(...parseAgyModels(agyModels));
  // Claude's and Antigravity's models keep their order (newest first per tier); the others are listed by name.
  const ordered = (m: LlmModel) => m.cli === "claude" || m.cli === "agy";
  found.sort((a, b) => a.provider.localeCompare(b.provider) || (ordered(a) && ordered(b) ? 0 : a.name.localeCompare(b.name)));
  const needsLogin: Cli[] = [...(claude === false ? ["claude" as const] : []), ...(codexIn === false ? ["codex" as const] : []), ...(agyIn === false ? ["agy" as const] : [])];
  const installed: Cli[] = [...(which("claude") ? ["claude" as const] : []), ...(hasCodex ? ["codex" as const] : []), ...(hasAgy ? ["agy" as const] : []), ...lists.map((l) => l.cli)];
  // Installed, but the login probe couldn't tell (timeout, unexpected output): not counted as signed in by the light.
  const loginUnknown: Cli[] = [...(which("claude") && claude === undefined ? ["claude" as const] : []), ...(hasCodex && codexIn === undefined ? ["codex" as const] : []),
    ...(hasAgy && agyIn === undefined ? ["agy" as const] : [])];
  const value: ModelSet = { available: found, claudeNeedsLogin: claude === false, needsLogin, installed, loginUnknown };
  cache = { at: Date.now(), value };
  return value;
}
