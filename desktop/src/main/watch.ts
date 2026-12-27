// Watches the folder a window shows, so that its page can follow changes made outside the app (an editor, the command line,
// an analysis writing its outputs). One folder per window, only while its page is open. No Electron here, so tests can use it.
import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";

/** Folders holding installed packages, caches or version control: many files, and nothing a page shows. */
const SKIPPED = new Set([".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__", ".snakemake", "_targets", ".Rproj.user", ".ipynb_checkpoints"]);
const SKIPPED_IN: Record<string, string[]> = { ".reprocrowd": ["libs"], renv: ["library", "staging", "sandbox"] };
export function skipped(rel: string): boolean {
  const parts = rel.split(/[\\/]/);
  return parts.some((name, i) => SKIPPED.has(name) || !!SKIPPED_IN[parts[i - 1]]?.includes(name));
}

const MAX_FOLDERS = 4000; // each takes one of the system's inotify watches on Linux, which every program shares
const MAX_PATHS = 200;

/**
 * Report changes below `root` (as paths relative to it, with "/"; "" when there are too many to list), gathered until
 * it has been quiet for `quietMs`, but at least every `longestMs`. Returns false when the folder can't be watched (the
 * page then checks when its window is used again), else what stops it.
 */
export async function watchFolder(root: string, report: (paths: string[]) => void, { quietMs = 400, longestMs = 2000 } = {}): Promise<(() => void) | false> {
  const watchers = new Map<string, fs.FSWatcher>(); // by path relative to the root ("" is the root)
  const paths = new Set<string>();
  let since = 0;
  let timer: NodeJS.Timeout | undefined;
  let stopped = false;

  const stop = () => {
    stopped = true;
    clearTimeout(timer);
    for (const w of watchers.values()) w.close();
    watchers.clear();
  };
  const flush = () => {
    const batch = [...paths];
    since = 0;
    paths.clear();
    report(batch);
  };
  const changed = (rel: string) => {
    if (stopped || skipped(rel)) return;
    since ||= Date.now();
    if (paths.size < MAX_PATHS) paths.add(rel.replaceAll("\\", "/"));
    else paths.add("");
    clearTimeout(timer);
    timer = setTimeout(flush, Math.max(0, Math.min(quietMs, since + longestMs - Date.now())));
  };
  const forget = (rel: string) => {
    for (const [dir, w] of watchers) if (dir === rel || dir.startsWith(rel + path.sep)) {
      w.close();
      watchers.delete(dir);
    }
  };
  const add = (rel: string, recursive: boolean) => {
    const w = fs.watch(path.join(root, rel), { recursive, persistent: false }, (event, name) => {
      const at = name === null ? rel : path.join(rel, name.toString());
      changed(at);
      // A folder that came or went: Linux watches each by itself.
      if (!recursive && event === "rename" && name !== null && !stopped) void follow(at);
    });
    w.on("error", () => (rel ? forget(rel) : stop())); // e.g. the folder was deleted
    watchers.set(rel, w);
  };
  const follow = async (rel: string) => {
    const info = await fs.promises.lstat(path.join(root, rel)).catch(() => null);
    if (stopped) return;
    forget(rel); // gone, or another folder under the same name
    if (info?.isDirectory()) await addTree(rel).catch(() => {});
  };
  const addTree = async (top: string) => {
    const todo = [top];
    while (todo.length && !stopped) {
      const rel = todo.pop()!;
      if (rel && skipped(rel)) continue;
      if (watchers.size >= MAX_FOLDERS) throw new Error("too many folders to watch");
      if (!watchers.has(rel)) add(rel, false);
      const entries = await fs.promises.readdir(path.join(root, rel), { withFileTypes: true }).catch(() => []);
      for (const e of entries) if (e.isDirectory()) todo.push(path.join(rel, e.name)); // not links: they could lead anywhere
    }
  };

  try {
    // macOS and Windows watch a whole tree at once. On Linux Node would add a watch for every file, installed packages included.
    if (process.platform === "linux") await addTree("");
    else add("", true);
    return stop;
  } catch {
    stop();
    return false;
  }
}

/** What the app keeps for itself, or writes before recording it. */
const BOOKKEEPING = /^(datapackage\.json|(jobs|llm-calls|archive|evidence|\.reprocrowd)(\/.*)?)$/;

async function sha256(file: string) {
  const hash = createHash("sha256");
  for await (const chunk of fs.createReadStream(file)) hash.update(chunk);
  return `sha256:${hash.digest("hex")}`;
}

/**
 * Whether any of these files of a package was changed by something other than the app, which records the hash of every
 * file it writes in datapackage.json. `odd` keeps the paths that differ, so that a file put back counts as a change too.
 */
export async function changedOutside(root: string, paths: string[], odd: Set<string>): Promise<boolean> {
  if (paths.includes("")) return true;
  const own = paths.filter((p) => !BOOKKEEPING.test(p));
  if (!own.length) return false;
  let recorded: Map<string, { hash?: string; bytes?: number }>;
  try {
    const manifest = JSON.parse(await fs.promises.readFile(path.join(root, "datapackage.json"), "utf8"));
    recorded = new Map(manifest.resources.map((r: { path: string }) => [r.path, r]));
  } catch {
    return true;
  }
  const differs = async (rel: string): Promise<boolean> => {
    const file = path.join(root, rel);
    const known = recorded.get(rel);
    const info = await fs.promises.stat(file).catch(() => null);
    if (!info) return !!known; // an unrecorded file that is gone was a temporary one
    if (info.isDirectory()) return (await fs.promises.readdir(file, { withFileTypes: true })).some((e) => e.isFile() && !recorded.has(`${rel}/${e.name}`));
    return !known || info.size !== known.bytes || (await sha256(file)) !== known.hash;
  };
  let outside = false;
  for (const rel of own) {
    const now = await differs(rel).catch(() => true);
    if (now || odd.has(rel)) outside = true;
    if (now) odd.add(rel);
    else odd.delete(rel);
  }
  return outside;
}
