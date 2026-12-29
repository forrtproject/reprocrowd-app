// Watches the folder a window shows, so that its page can follow changes made outside the app (an editor, the command line,
// an analysis writing its outputs). One folder per window, only while its page is open. No Electron here, so tests can use it.
import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";

/** Folders holding installed packages, caches or version control: many files, and nothing a page shows. */
const SKIPPED = new Set([".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__", ".snakemake", "_targets", ".Rproj.user", ".ipynb_checkpoints"]);
const SKIPPED_IN = new Map([[".reprocrowd", ["libs"]], ["renv", ["library", "staging", "sandbox"]]]);
export function skipped(rel: string): boolean {
  const parts = rel.split(/[\\/]/);
  return parts.some((name, i) => SKIPPED.has(name) || !!SKIPPED_IN.get(parts[i - 1])?.includes(name));
}

const MAX_FOLDERS = 4000; // each takes one of the system's inotify watches on Linux, which every program shares
const MAX_PATHS = 200;

/**
 * Report changes below `root` (as paths relative to it, with "/"; "" when there are too many to list), gathered until
 * it has been quiet for `quietMs`, but at least every `longestMs`. Returns false when the folder can't be watched (the
 * page then checks when its window is used again), else what stops it. Report null if coverage is lost later.
 */
export async function watchFolder(root: string, report: (paths: string[] | null) => void, { quietMs = 400, longestMs = 2000 } = {}): Promise<(() => void) | false> {
  const watchers = new Map<string, fs.FSWatcher>(); // by path relative to the root ("" is the root)
  const following = new Map<string, Promise<void>>();
  const paths = new Set<string>();
  let since = 0;
  let timer: NodeJS.Timeout | undefined;
  let stopped = false;
  let original: fs.Stats | undefined;

  const stop = () => {
    stopped = true;
    clearTimeout(timer);
    for (const w of watchers.values()) w.close();
    watchers.clear();
  };
  const failed = () => {
    if (stopped) return;
    stop();
    report(null);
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
      if (!name) {
        // Without the name a new subtree on Linux would go unwatched.
        if (!recursive && event === "rename") failed();
        else changed("");
        return;
      }
      const at = path.join(rel, name.toString());
      changed(at);
      // A folder that came or went: Linux watches each by itself.
      if (original && !rel && event === "rename" && at === path.basename(root)) {
        // Moving the root can leave inotify watching the old directory without emitting an error.
        const { dev, ino } = original;
        void fs.promises.stat(root).then((now) => {
          if (dev !== now.dev || ino !== now.ino) failed();
        }, failed);
      }
      if (!recursive && event === "rename" && !stopped && !skipped(at)) {
        // Replacing a directory can deliver both events before the first lstat finishes.
        const previous = following.get(at) ?? Promise.resolve();
        const next = previous.then(() => follow(at)).catch(failed);
        following.set(at, next);
        void next.then(() => {
          if (following.get(at) === next) following.delete(at);
        });
      }
    });
    w.on("error", failed);
    watchers.set(rel, w);
  };
  const follow = async (rel: string) => {
    if (stopped) return;
    const info = await fs.promises.lstat(path.join(root, rel)).catch((e) => {
      if (e.code === "ENOENT" || e.code === "ENOTDIR") return null;
      throw e;
    });
    if (stopped) return;
    forget(rel); // gone, or another folder under the same name
    if (info?.isDirectory()) await addTree(rel);
  };
  const addTree = async (top: string) => {
    const todo = [top];
    while (todo.length && !stopped) {
      const rel = todo.pop()!;
      if (rel && skipped(rel)) continue;
      try {
        if (!watchers.has(rel)) {
          if (watchers.size >= MAX_FOLDERS) throw new Error("too many folders to watch");
          add(rel, false);
        }
        const entries = await fs.promises.readdir(path.join(root, rel), { withFileTypes: true });
        for (const e of entries) if (e.isDirectory()) todo.push(path.join(rel, e.name)); // not links: they could lead anywhere
      } catch (e) {
        // Temporary folders can disappear while we walk the tree. Other errors leave a gap in coverage.
        if (!rel || !["ENOENT", "ENOTDIR"].includes((e as NodeJS.ErrnoException).code ?? "")) throw e;
        forget(rel);
      }
    }
  };

  try {
    // macOS and Windows watch a whole tree at once. On Linux Node would add a watch for every file, installed packages included.
    if (process.platform === "linux") {
      original = await fs.promises.stat(root);
      await addTree("");
    } else add("", true);
    return stopped ? false : stop;
  } catch {
    stop();
    return false;
  }
}

async function sha256(file: string) {
  const hash = createHash("sha256");
  for await (const chunk of fs.createReadStream(file)) hash.update(chunk);
  return `sha256:${hash.digest("hex")}`;
}

/** The package's own records, which only the backend writes, and the temporary files (".name.xyz") it writes them through. */
const RECORDS = /^(datapackage\.json$|\.reprocrowd\/)|(^|\/)\.[^/]+\.[^/.]+$/;

/**
 * The paths (relative to a package's folder) that aren't exactly what the package recorded when it wrote them. While the
 * window saves something itself, the others are its own changes, which its page already shows; an edit made elsewhere in
 * the same moment has other contents. One that puts the recorded contents back was written after `until`, when the save ended.
 */
export async function notAsRecorded(root: string, paths: string[], until = Infinity): Promise<string[]> {
  let recorded: Map<string, { hash?: string; bytes?: number }>;
  try {
    const manifest = JSON.parse(await fs.promises.readFile(path.join(root, "datapackage.json"), "utf8"));
    recorded = new Map(manifest.resources.map((r: { path: string }) => [r.path, r]));
  } catch {
    return paths;
  }
  const same = await Promise.all(paths.map(async (rel) => {
    const known = recorded.get(rel);
    if (!known) return RECORDS.test(rel);
    try {
      const file = path.join(root, rel);
      const { size, mtimeMs } = await fs.promises.stat(file);
      return size === known.bytes && Math.floor(mtimeMs) <= until && /* the clock counts whole milliseconds */ (await sha256(file)) === known.hash;
    } catch {
      return false; // gone, or being replaced
    }
  }));
  return paths.filter((_, i) => !same[i]);
}
