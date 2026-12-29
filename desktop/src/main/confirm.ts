// Changes to what the app runs are confirmed in a native dialog shown by the main process (#91). The window could
// otherwise set a command line on its own: a single renderer bug (or a "paste this into the console" trick) would be
// enough to run any program.
import { BrowserWindow, dialog } from "electron";
import fs from "node:fs";
import path from "node:path";
import { parse } from "smol-toml";

/** Keys of the backend configuration that decide what runs, or with which tools and environment. */
const COMMAND_KEY = /(^|_)(argv|env)$|^(exec_)?tools$|^env_pass$/;
/** Servers the backend sends the user's tokens to: another address there would receive them. */
const TOKEN_SERVERS = new Set(["zenodo.url", "zenodo.sandbox_url", "github.api_url"]);

/** Every command-bearing value of a TOML text, by its dotted key (unparseable text has none). */
export function commandEntries(text: string): Map<string, string> {
  const out = new Map<string, string>();
  let data: unknown;
  try {
    data = parse(text);
  } catch {
    return out;
  }
  const walk = (v: unknown, at: string[]) => {
    if (!v || typeof v !== "object" || Array.isArray(v)) return;
    for (const [k, x] of Object.entries(v as Record<string, unknown>)) {
      const key = [...at, k].join(".");
      if (COMMAND_KEY.test(k) || TOKEN_SERVERS.has(key) || key === "run.enforce_sandbox") out.set(key, JSON.stringify(x));
      else walk(x, [...at, k]);
    }
  };
  walk(data, []);
  return out;
}

/** Removing a restriction can also change what a command may do. */
export function changedCommands(previous: string, next: string): string[] {
  const before = commandEntries(previous);
  const after = commandEntries(next);
  const changes = [...after].filter(([k, v]) => before.get(k) !== v).map(([k, v]) => `${k} = ${v}`);
  for (const k of before.keys()) if (!after.has(k)) changes.push(`${k} = (removed)`);
  return changes;
}

export class NotConfirmed extends Error {
  constructor() {
    super("Not saved: the change was not confirmed.");
    this.name = "NotConfirmed";
  }
}

// Changes confirmed for a whole Settings save (preflight), so its separate writes don't ask again or stop half-way.
// Only this module adds to it, after the user confirmed in the dialog.
let approved = { changes: new Set<string>(), until: 0 };

/** Ask before saving new commands; throws NotConfirmed when the user declines. No changes, no dialog. */
export async function confirmCommands(win: BrowserWindow | null, changes: string[]): Promise<void> {
  if (Date.now() < approved.until) changes = changes.filter((c) => !approved.changes.has(c));
  if (!changes.length) return;
  const opts = {
    type: "warning" as const,
    title: "Confirm settings changes",
    message: "These changes affect what ReproCrowd can run or which servers receive your tokens.",
    detail: `${changes.join("\n\n")}\n\nOnly confirm changes you made yourself.`,
    buttons: ["Cancel", "Apply changes"],
    defaultId: 0,
    cancelId: 0,
    noLink: true,
  };
  const { response } = await (win ? dialog.showMessageBox(win, opts) : dialog.showMessageBox(opts));
  if (response !== 1) throw new NotConfirmed();
}

/** One confirmation for every change of a save that writes in several steps; the steps then pass without asking. */
export async function preconfirmCommands(win: BrowserWindow | null, changes: string[]): Promise<void> {
  await confirmCommands(win, changes);
  approved = { changes: new Set(changes), until: Date.now() + 60_000 };
}

// Project settings of coding tools that a package folder from someone else may carry (#91). Claude Code and Codex, as
// ReproCrowd starts them, skip the first group (backend: config.isolate_argv). OpenCode documents no switch for its
// project config, and Codex's depends on its trust list. Antigravity (agy 1.6.0) has no switch either: it reads
// AGENTS.md, GEMINI.md, .agents/ (or .agent/, _agents/, _agent/) and skills under .claude/, .gemini/ and .cursor/.
// A file can be in two groups: each line names its own tools, so the lines never contradict each other.
const SKIPPED = [".claude", ".mcp.json", "CLAUDE.md", "AGENTS.md"];
const READ = ["opencode.json", "opencode.jsonc", ".opencode", ".codex"];
const ANTIGRAVITY = ["AGENTS.md", "GEMINI.md", ".agents", ".agent", "_agents", "_agent", ".claude/skills", ".gemini/skills", ".cursor/skills"];

/** Before adopting a folder: name the tool settings it carries and ask. True when there are none or the user goes on. */
export async function confirmToolSettings(win: BrowserWindow | null, dir: string): Promise<boolean> {
  const present = (names: string[]) => names.filter((n) => fs.existsSync(path.join(dir, n)));
  const skipped = present(SKIPPED);
  const read = present(READ);
  const agy = present(ANTIGRAVITY);
  if (!skipped.length && !read.length && !agy.length) return true;
  const lines = [
    ...(read.length ? [`OpenCode or Codex may still use: ${read.join(", ")}. Don't use those agents for this package unless you have checked these files, or remove them first.`] : []),
    ...(agy.length ? [`Antigravity uses: ${agy.join(", ")}. Don't use it for this package unless you have checked these files, or remove them first.`] : []),
    ...(skipped.length ? [`Claude Code and Codex, as ReproCrowd starts them, ignore: ${skipped.join(", ")}.`] : []),
    "These files can make a coding tool run commands or follow instructions. If you open this folder in a coding tool yourself, they take effect there.",
  ];
  const opts = {
    type: "warning" as const,
    title: "AI tool configuration files found",
    message: "This folder contains configuration files for AI coding tools.",
    detail: [dir, ...lines].join("\n\n"),
    buttons: ["Cancel", "Open folder"],
    defaultId: 1,
    cancelId: 0,
    noLink: true,
  };
  const { response } = await (win ? dialog.showMessageBox(win, opts) : dialog.showMessageBox(opts));
  return response === 1;
}
