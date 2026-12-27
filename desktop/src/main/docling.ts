// Docling, installed by the app when the user asks (one click in "New from file"): its layout and table models turn a
// PDF into sections and tables with rows and columns, where the PDF's text layer has neither.
//
// Everything goes in one folder, userData/tools/docling (about 2 GB; deleting it uninstalls Docling):
//   site/     Docling and its dependencies (PyTorch, …), installed with pip --target by the backend's own Python
//   models/   the layout, table-structure and OCR models, downloaded once, so conversions need no network
//   run.py    runs Docling's command line from site/; written last, so it only exists once all of the above does
//   installed.json  the Python version it was installed for (compiled packages need the same one)
//
// The backend's config points its Docling converter at run.py from the start (writeConfig), and the backend counts
// the converter as available once the files its command line names exist: an install takes effect without
// restarting the backend (which would end running jobs).
import { app } from "electron";
import { ChildProcess, spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { searchPath, which } from "./processes";
import { userData } from "./settings";

const MODELS = ["layout", "tableformer", "rapidocr"]; // what a default PDF conversion uses
const CPU_TORCH = "https://download.pytorch.org/whl/cpu";
// Tested with 2.156; the backend runs its command line (docling --to json … --fail-on partial), which a major version
// may change. A `docling` command the user installed must be this recent too (pathDocling).
const MIN_VERSION = "2.156";
const DOCLING = `docling>=${MIN_VERSION},<3`;

const dir = () => path.join(userData(), "tools", "docling");
const partial = () => `${dir()}.partial`;
const runner = () => path.join(dir(), "run.py");
const marker = () => path.join(dir(), "installed.json");
const models = () => path.join(dir(), "models");

const bundleDir = () => (app.isPackaged ? path.join(process.resourcesPath, "backend") : path.join(app.getAppPath(), "build", "backend"));
const bundledPython = () => path.join(bundleDir(), "python", process.platform === "win32" ? "python.exe" : path.join("bin", "python3"));

/** The bundled Python's pip wheel (ensurepip's): pip runs from it without being installed. */
function pipWheel(): string | undefined {
  const lib = path.join(bundleDir(), "python", process.platform === "win32" ? "Lib" : "lib");
  const stdlib = process.platform === "win32" ? lib : path.join(lib, fs.readdirSync(lib).find((d) => /^python3\.\d+$/.test(d)) ?? "");
  const bundled = path.join(stdlib, "ensurepip", "_bundled");
  const whl = fs.existsSync(bundled) ? fs.readdirSync(bundled).find((f) => /^pip-.*\.whl$/.test(f)) : undefined;
  return whl && path.join(bundled, whl);
}

/** How to install. With the bundled Python: its pip wheel fetches uv (one small download), and uv installs Docling,
 * downloading in parallel (pip, one file at a time, took four times as long). In a development checkout without a
 * bundle: the uv on the PATH and its Python 3.13. Undefined if neither is there. */
type Installer = { python: string; uv: (tmp: string) => Promise<string> };
let found: { how: Installer | undefined } | undefined; // looked up once: it doesn't change while the app runs
const installer = () => (found ??= { how: findInstaller() }).how;

function findInstaller(): Installer | undefined {
  // PyTorch has no builds for Intel Macs with this Python (3.13), so Docling can't be installed there.
  if (process.platform === "darwin" && process.arch === "x64") return undefined;
  if (fs.existsSync(bundledPython())) {
    const whl = pipWheel();
    if (!whl) return undefined;
    return {
      python: bundledPython(),
      uv: async (tmp) => {
        const target = path.join(tmp, "uv");
        await run([bundledPython(), "-I", path.join(whl, "pip"), "install", "--target", target, "--no-cache-dir", "--disable-pip-version-check",
          "--no-input", "--progress-bar", "off", "--retries", "5", "--timeout", "120", "uv"]);
        const exe = ["bin", "Scripts"].map((d) => path.join(target, d, process.platform === "win32" ? "uv.exe" : "uv")).find((f) => fs.existsSync(f));
        if (!exe) throw new Error(`pip installed uv, but its program isn't in ${target}`);
        return exe;
      },
    };
  }
  const uv = !app.isPackaged ? which("uv") : undefined;
  if (!uv) return undefined;
  const r = spawnSync(uv, ["python", "find", "--no-project", "3.13"], { encoding: "utf8", env: { ...process.env, PATH: searchPath() } });
  const python = r.status === 0 ? r.stdout.trim() : "";
  return python ? { python, uv: async () => uv } : undefined;
}

/** uv's command line installing Docling into `target` for `python`. Linux: PyTorch's CPU build (PyPI's is the CUDA
 * build, several GB more). */
const uvInstall = (uv: string, target: string, python: string) => [uv, "pip", "install", "--target", target, "--python", python,
  ...(process.platform === "linux" ? ["--index-strategy", "unsafe-best-match", "--extra-index-url", CPU_TORCH] : []), DOCLING];

const RUNNER = `# Written by ReproCrowd: runs Docling from the folder next to this file (see src/main/docling.ts).
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).with_name("site")))
if sys.argv[1:2] == ["--tools"]:  # docling-tools (model downloads)
    from docling.cli.tools import app
    sys.argv = ["docling-tools", *sys.argv[2:]]
else:
    from docling.cli.main import app
    sys.argv[0] = "docling"
sys.exit(app())
`;

function pythonVersion(python: string): string {
  const r = spawnSync(python, ["-I", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], { encoding: "utf8" });
  return r.status === 0 ? r.stdout.trim() : "";
}

/** Whether a complete install is there for the current Python. Only the version is compared, not the path: an
 * AppImage is mounted somewhere new at each start, and a Mac app can be moved. A new Python version (a new app
 * version) needs a new install, since compiled packages are made for one version. */
let checked: { key: string; ok: boolean } | undefined; // the Python version check is a process start
function installed(): boolean {
  try {
    const python = installer()?.python;
    if (!python || !fs.existsSync(runner())) return false;
    const key = `${python}|${fs.statSync(marker()).mtimeMs}`;
    if (checked?.key !== key) {
      const m = JSON.parse(fs.readFileSync(marker(), "utf8")) as { version: string };
      checked = { key, ok: !!m.version && pythonVersion(python) === m.version };
    }
    return checked.ok;
  } catch {
    return false;
  }
}

/** Delete a folder, or leave it if that fails (Windows: a file still open); a later attempt tries again. */
const remove = (p: string) => {
  try {
    fs.rmSync(p, { recursive: true, force: true });
  } catch {
    /* left for next time */
  }
};

/** Whether version `v` ("2.40.0") is older than `min` ("2.156"), comparing the numbers. */
export const olderThan = (v: string, min: string) => {
  const a = v.split(".").map((n) => parseInt(n, 10) || 0), b = min.split(".").map((n) => parseInt(n, 10) || 0);
  for (let i = 0; i < Math.max(a.length, b.length); i++) if ((a[i] ?? 0) !== (b[i] ?? 0)) return (a[i] ?? 0) < (b[i] ?? 0);
  return false;
};

/** The Python a `docling` command runs with: its shebang (or, for the /bin/sh trampoline pip and uv write, the
 * interpreter it execs), else the python next to it (a venv's bin/ or Scripts/). Undefined if neither is found. */
function commandPython(exe: string): string | undefined {
  try {
    const head = fs.readFileSync(exe, { encoding: "latin1" }).slice(0, 2000).split(/\r?\n/);
    const bang = head[0].startsWith("#!") ? head[0].slice(2).trim().split(/\s+/)[0] : "";
    const exec = /^'''exec' (?:'([^']+)'|"([^"$]+)")/.exec(head[1] ?? "");
    const dir = path.dirname(fs.realpathSync(exe));
    const candidates = [/python[\d.]*$/.test(bang) ? bang : "", exec?.[1] ?? exec?.[2] ?? "",
      ...["python", "python3", "python.exe"].map((n) => path.join(dir, n))];
    return candidates.find((c) => c && path.isAbsolute(c) && fs.existsSync(c));
  } catch {
    return undefined;
  }
}

export interface PathDocling { exe: string; version?: string; tooOld: boolean }
let pathChecked: { key: string; found: PathDocling } | undefined;
/** The `docling` command on the PATH, if any, with its version when it can be read (from its Python's package
 * metadata: `docling --version` takes ~10 s). `tooOld`: older than the backend's command line needs. A version that
 * can't be read counts as recent enough; the backend says so if a conversion then fails for that reason. */
export function pathDocling(): PathDocling | undefined {
  const exe = which("docling");
  if (!exe) return undefined;
  let key = exe;
  try {
    key += `|${fs.statSync(exe).mtimeMs}`; // an upgrade rewrites the command
  } catch {
    /* gone meanwhile */
  }
  if (pathChecked?.key !== key) {
    const python = commandPython(exe);
    const r = python ? spawnSync(python, ["-I", "-c", "import importlib.metadata as m; print(m.version('docling'))"], { encoding: "utf8", timeout: 20_000 }) : undefined;
    const out = r?.status === 0 ? r.stdout.trim() : "";
    const version = /^\d+\.\d+/.test(out) ? out : undefined; // 2.156.0, 2.157.0rc1, …
    pathChecked = { key, found: { exe, version, tooOld: !!version && olderThan(version, MIN_VERSION) } };
  }
  return pathChecked.found;
}

/**
 * The [converters.docling] argv for the backend, unless the user configured Docling themselves or has a recent enough
 * `docling` command (e.g. from `uv tool install docling`), which the backend's default argv runs. Points at the app's
 * install even before it exists: the backend sees the converter as available once run.py and models/ are there.
 */
export function converterArgv(): string[] | undefined {
  if (!state.running) remove(partial()); // an install cut short (the app quit)
  const own = pathDocling();
  if (own && !own.tooOld) return undefined;
  const python = installer()?.python;
  if (!python) return undefined;
  if (!installed()) remove(runner()); // incomplete, or made for another Python: install again
  return [python, "-I", runner(), "--to", "json", "--image-export-mode", "placeholder", "--fail-on", "partial", "--artifacts-path", models(), "--output", "{outdir}", "{input}"];
}

// ---------- installing ----------

export interface InstallStatus {
  /** the version of a `docling` command on the PATH that is too old to use (then the app's install is used, if any) */
  oldCommand: string | null;
  minVersion: string;
  /** an installation can be made here (the bundled Python, or uv in a development checkout) */
  canInstall: boolean;
  running: boolean;
  /** the running step: its number (of `steps`) and what it does */
  stepNo: number;
  steps: number;
  step: string | null;
  /** the installer's latest output line (for a bug report; not shown) */
  line: string | null;
  elapsed: number;
  stepElapsed: number;
  error: string | null;
  installed: boolean;
}

let child: ChildProcess | undefined;
const STEPS = ["Downloading Docling and PyTorch (about 1 GB)", "Downloading Docling's layout and table models (about 0.7 GB)"];
let state: { running: boolean; stepNo: number; line: string | null; since: number; stepSince: number; error: string | null; cancelled: boolean } =
  { running: false, stepNo: 0, line: null, since: 0, stepSince: 0, error: null, cancelled: false };

export function status(): InstallStatus {
  const own = pathDocling();
  return { oldCommand: own?.tooOld ? own.version! : null, minVersion: MIN_VERSION, canInstall: !!installer(), running: state.running, stepNo: state.stepNo, steps: STEPS.length, step: STEPS[state.stepNo - 1] ?? null,
    line: state.line, elapsed: state.running ? Date.now() - state.since : 0, stepElapsed: state.running ? Date.now() - state.stepSince : 0,
    error: state.error, installed: installed() };
}

function run(argv: string[], env: Record<string, string> = {}): Promise<void> {
  return new Promise((resolve, reject) => {
    if (state.cancelled) throw new Error("Cancelled."); // between two steps, when there was no process to end
    const proc = spawn(argv[0], argv.slice(1), { env: { ...process.env, PATH: searchPath(), ...env }, stdio: ["ignore", "pipe", "pipe"], windowsHide: true });
    child = proc;
    const tail: string[] = [];
    const take = (buf: Buffer) => {
      for (const l of buf.toString("utf8").split(/\r?\n|\r/)) {
        const line = l.replace(/\x1b\[[0-9;]*m/g, "").trim();
        if (!line) continue;
        state.line = line.slice(0, 200);
        tail.push(line);
        if (tail.length > 15) tail.shift();
      }
    };
    proc.stdout!.on("data", take);
    proc.stderr!.on("data", take);
    proc.on("error", (e) => reject(e));
    proc.on("exit", (code) => {
      child = undefined;
      if (state.cancelled) reject(new Error("Cancelled."));
      else if (code === 0) resolve();
      else reject(new Error(`${path.basename(argv[0])} exited with ${code}:\n${tail.join("\n")}`));
    });
  });
}

/** Install Docling and its models; resolves when done (status() reports progress meanwhile). One at a time. */
export async function install(): Promise<void> {
  if (state.running) return;
  if (closing) throw new Error("ReproCrowd is quitting.");
  const how = installer();
  if (!how) throw new Error("One-click Docling installation isn't available on this build (unsupported platform or no bundled Python). Install Docling manually with `uv tool install docling`.");
  state = { running: true, stepNo: 1, line: null, since: Date.now(), stepSince: Date.now(), error: null, cancelled: false };
  const tmp = partial();
  try {
    fs.rmSync(tmp, { recursive: true, force: true });
    fs.mkdirSync(tmp, { recursive: true });
    const uv = await how.uv(tmp);
    // Its own cache, deleted below: a second copy of ~1 GB of packages would otherwise stay in the user's uv cache.
    await run(uvInstall(uv, path.join(tmp, "site"), how.python), { UV_CACHE_DIR: path.join(tmp, "cache"), UV_HTTP_TIMEOUT: "300", UV_HTTP_RETRIES: "5" });
    for (const d of ["uv", "cache"]) fs.rmSync(path.join(tmp, d), { recursive: true, force: true });
    fs.writeFileSync(path.join(tmp, "run.py.partial"), RUNNER);
    state = { ...state, stepNo: 2, stepSince: Date.now() };
    // Downloaded into the final place's sibling, then moved with the rest: run.py names models/ by its final path.
    await run([how.python, "-I", path.join(tmp, "run.py.partial"), "--tools", "models", "download", "-o", path.join(tmp, "models"), ...MODELS]);
    fs.writeFileSync(path.join(tmp, "installed.json"), JSON.stringify({ version: pythonVersion(how.python), docling: DOCLING, at: new Date().toISOString() }, null, 1));
    fs.rmSync(dir(), { recursive: true, force: true });
    fs.renameSync(tmp, dir());
    fs.renameSync(path.join(dir(), "run.py.partial"), runner()); // last: the backend sees Docling once run.py exists
    state = { ...state, running: false, stepNo: 0, line: null };
  } catch (e) {
    state = { ...state, running: false, error: state.cancelled ? null : (e as Error).message };
    remove(tmp);
    throw e;
  }
}

/** Stop an install in progress; nothing half-installed is left. */
export function cancel() {
  if (!state.running) return;
  state.cancelled = true;
  child?.kill();
}

let closing = false;
/** Stop an install for good, as the app quits, and wait until its process is gone (SIGKILL after 5 s). */
export async function shutdown(): Promise<void> {
  closing = true;
  cancel();
  const proc = child;
  if (!proc || proc.pid === undefined) return;
  await new Promise<void>((resolve) => {
    const timer = setTimeout(() => proc.kill("SIGKILL"), 5_000);
    proc.once("exit", () => {
      clearTimeout(timer);
      resolve();
    });
  });
}
