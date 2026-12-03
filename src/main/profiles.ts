// Pure validation/serialization for the trusted local profile editor. No IPC or process access here.
import { isDeepStrictEqual } from "node:util";
import { parse, stringify, type TomlTable } from "smol-toml";

export type ProfileKind = "llm" | "agent";
export type Profile = {
  argv: string[]; model: string; effort: string; timeout_s: number;
  output?: string; events?: string; tools?: string[]; exec_tools?: string[];
  read_files_argv?: string[]; json_schema_argv?: string[];
  no_exec_argv?: string[]; no_exec_env?: Record<string, string>; env_pass?: string[];
};
const strings = (v: unknown): v is string[] => Array.isArray(v) && v.every((x) => typeof x === "string");

export function replaceProfile(text: string, kind: ProfileKind, name: string, profile: Profile): string {
  if (!["llm", "agent"].includes(kind) || !/^[\w-]+$/.test(name)) throw new Error("Choose a profile name using letters, numbers, underscores or hyphens.");
  if (!strings(profile.argv) || !profile.argv.length || !profile.argv[0].trim()) throw new Error("A command and an argument list are required.");
  if (typeof profile.model !== "string" || typeof profile.effort !== "string" || !Number.isFinite(profile.timeout_s) || profile.timeout_s <= 0) throw new Error("Model/effort must be text and timeout must be positive.");
  const allowed = new Set(["argv", "model", "effort", "timeout_s", "env_pass", ...(kind === "llm" ? ["output", "read_files_argv", "json_schema_argv"] : ["events", "tools", "exec_tools", "no_exec_argv", "no_exec_env"])]);
  if (Object.keys(profile).some((key) => !allowed.has(key))) throw new Error("Unrecognized profile field.");
  const protocols = kind === "llm" ? ["text", "claude-json", "opencode-json", "codex-json"] : ["text", "claude-stream-json", "opencode-json", "codex-json"];
  if (!protocols.includes(kind === "llm" ? profile.output ?? "" : profile.events ?? "")) throw new Error("Choose a supported output protocol.");
  for (const key of ["tools", "exec_tools", "read_files_argv", "json_schema_argv", "no_exec_argv", "env_pass"] as const) {
    if (profile[key] !== undefined && !strings(profile[key])) throw new Error(`${key} must be a list of text arguments.`);
  }
  for (const n of profile.env_pass ?? []) if (!/^[A-Za-z_][A-Za-z0-9_]*\*?$/.test(n)) throw new Error(`“${n}” isn't an environment variable name (or a PREFIX_* group).`);
  if (profile.no_exec_env !== undefined) {
    const env = profile.no_exec_env;
    if (typeof env !== "object" || env === null || Array.isArray(env)) throw new Error("The no-analysis environment must be NAME=value lines.");
    for (const [k, v] of Object.entries(env)) {
      if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(k) || typeof v !== "string") throw new Error(`Invalid environment variable ${k}.`);
      if (/KEY|TOKEN|SECRET|PASSW|AUTH|CREDENTIAL|COOKIE|SESSION/i.test(k)) throw new Error(`${k} looks like a credential; keep credentials in the CLI's own login, not in a profile.`);
    }
  }
  const data = parse(text) as Record<string, any>;
  data[kind] ??= {};
  data[kind].profiles ??= {};
  data[kind].profiles[name] = profile;
  // Edit only this profile's [kind.profiles.name] table (and its sub-tables, e.g. no_exec_env) so
  // comments elsewhere survive. Keep the splice only if it parses to exactly the intended
  // configuration; otherwise rewrite the whole file.
  const path = `${kind}.profiles.${name}`;
  const spliced = spliceProfile(text, path, stringify({ [kind]: { profiles: { [name]: profile } } }));
  try {
    if (spliced !== null && isDeepStrictEqual(parse(spliced), parse(stringify(data)))) return spliced;
  } catch { /* fall back */ }
  return stringify(data);
}

const isComment = (line: string) => /^\s*(#.*)?$/.test(line);
/** The dotted key of a [table] header line, without whitespace (TOML allows [ a . b ]); null otherwise. */
const tableKey = (line: string) => /^\s*\[[^\[]/.test(line) ? line.replace(/#.*$/, "").replace(/\s+/g, "").slice(1, -1) : /^\s*\[/.test(line) ? "" : null;

/** Replace one table and its sub-tables with `block` (which starts with that table's header),
 * keeping the comments just after the old header and before the next unrelated table. */
function spliceProfile(text: string, path: string, block: string): string | null {
  const eol = text.includes("\r\n") ? "\r\n" : "\n";
  const lines = text.split(/\r?\n/);
  const blockLines = block.trimEnd().split("\n");
  const own = blockLines.findIndex((line) => tableKey(line) === path);
  if (own < 0) return null;
  const [header, ...content] = blockLines.slice(own);
  const start = lines.findIndex((line) => tableKey(line) === path);
  if (start < 0) {
    const kept = text.replace(/\s*$/, "");
    return `${kept}${kept ? eol + eol : ""}${[header, ...content].join(eol)}${eol}`;
  }
  const inside = (key: string | null) => key !== null && key.startsWith(path + ".");
  let end = lines.findIndex((line, i) => i > start && tableKey(line) !== null && !inside(tableKey(line)));
  if (end < 0) end = lines.length;
  let first = start + 1;
  while (first < end && isComment(lines[first]) && lines[first].trim()) first++;
  let last = end;
  while (last > first && isComment(lines[last - 1])) last--;
  return [...lines.slice(0, first), ...content, ...lines.slice(last)].join(eol);
}

export function configuredProfiles(text: string): Record<ProfileKind, Record<string, Profile>> {
  const data = parse(text) as Record<string, any>;
  const defaults = (kind: ProfileKind) => ({ model: "", effort: "", timeout_s: kind === "agent" ? 7200 : 1800,
    ...(kind === "agent" ? { events: "claude-stream-json", tools: ["Read", "Write", "Edit", "Glob", "Grep"], exec_tools: ["Bash(Rscript:*)", "Bash(R:*)", "Bash(python:*)", "Bash(python3:*)", "Bash(snakemake:*)", "Bash(pip:*)", "Bash(ls:*)"], no_exec_argv: [], no_exec_env: {} }
      : { output: "text", read_files_argv: [], json_schema_argv: [] }) });
  const group = (kind: ProfileKind): Record<string, Profile> => Object.fromEntries(
    Object.entries(data[kind]?.profiles ?? {}).map(([name, profile]) => [name, { ...defaults(kind), ...(profile as Profile) }])
  );
  return { llm: group("llm"), agent: group("agent") };
}

export function replaceSandboxEnforcement(text: string, enforce: boolean): string {
  if (typeof enforce !== "boolean") throw new Error("Sandbox enforcement must be true or false.");
  return replaceRunSetting(text, "enforce_sandbox", enforce, /(?:true|false)\b/, "sandbox enforcement");
}

export function replaceDependencyInstallScope(text: string, scope: "isolated" | "global"): string {
  if (scope !== "isolated" && scope !== "global") throw new Error('Package install location must be "isolated" or "global".');
  const stringValue = /(?:"""[\s\S]*?"""|'''[\s\S]*?'''|"(?:[^"\\\r\n]|\\.)*"|'[^'\r\n]*')/;
  return replaceRunSetting(text, "dependency_install_scope", scope, stringValue, "package install location");
}

/** Change one value in place. Verify each candidate against the parsed TOML. */
function replaceRunSetting(text: string, key: string, value: string | boolean, literal: RegExp, label: string): string {
  const expected = parse(text);
  const run = expected.run ?? (expected.run = Object.create(null) as TomlTable);
  if (typeof run !== "object" || Array.isArray(run) || run instanceof Date) throw new Error("Expected a run table in backend.toml.");
  if (run[key] === value) return text;
  const hadKey = Object.hasOwn(run, key);
  run[key] = value;
  const serialized = JSON.stringify(value);
  const matches = (candidate: string) => {
    try { return isDeepStrictEqual(parse(candidate), expected); } catch { return false; }
  };
  if (hadKey) {
    // Works for table entries, dotted keys and inline tables, including quoted keys.
    const assignment = new RegExp(`(?:\\b${key}|"${key}"|'${key}')\\s*=\\s*(${literal.source})`, "g");
    for (const match of text.matchAll(assignment)) {
      const end = match.index + match[0].length;
      const candidate = text.slice(0, end - match[1].length) + serialized + text.slice(end);
      if (matches(candidate)) return candidate;
    }
  } else {
    const eol = text.includes("\r\n") ? "\r\n" : "\n";
    const setting = `${key} = ${serialized}`;
    const candidates = [
      `${text}${text && !text.endsWith("\n") ? eol : ""}${eol}[run]${eol}${setting}${eol}`,
      `run.${setting}${eol}${text}`,
    ];
    for (const header of text.matchAll(/^[ \t]*\[[ \t]*(?:run|"run"|'run')[ \t]*\][^\r\n]*(?:\r?\n|$)/gm)) {
      const end = header.index + header[0].length;
      candidates.unshift(text.slice(0, end) + (header[0].endsWith("\n") ? "" : eol) + setting + eol + text.slice(end));
    }
    for (const inline of text.matchAll(/(?:\brun|"run"|'run')\s*=\s*\{/g)) {
      const end = inline.index + inline[0].length;
      candidates.push(text.slice(0, end) + ` ${setting}${/^\s*\}/.test(text.slice(end)) ? " " : ","}` + text.slice(end));
    }
    const edited = candidates.find(matches);
    if (edited !== undefined) return edited;
  }
  throw new Error(`Couldn't edit ${label} in place. Set ${key} in the run table in the raw editor.`);
}

/** The local settings transaction; injected I/O keeps rollback testable without Electron. */
export async function applyProfileChange(previous: string, next: string, io: {
  backup(text: string): void; write(text: string): void; restart(): Promise<unknown>;
}, subject = "profile"): Promise<string> {
  io.backup(previous);
  try {
    io.write(next); // inside try: a failed or partial write is rolled back too
    await io.restart();
    return next;
  } catch (e) {
    const reason = `The ${subject} was not saved: ${(e as Error).message}.`;
    try {
      io.write(previous);
    } catch (err) {
      throw new Error(`${reason} Restoring the previous configuration failed too (${(err as Error).message}); check backend.toml in the raw editor.`);
    }
    const again = await io.restart().then(() => undefined, (err: unknown) => err as Error);
    throw new Error(`${reason} The previous configuration was restored`
      + (again ? `, but the backend did not start with it either: ${again.message}` : " and the backend restarted with it."));
  }
}
