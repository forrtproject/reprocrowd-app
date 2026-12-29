// What the UI may ask of the main process (renderer → preload → ipc "call"). Two scopes:
//   library   listing, creating and opening packages, settings, the backend, Zenodo account
//   package   requests to a package the window has opened (openPackage), each naming it
// Package requests are restricted to those packages and a few read-only backend endpoints. The Zenodo token is added
// here, never handed to the renderer.
import { app, BrowserWindow, dialog, shell, WebContents } from "electron";
import { execFile } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import * as applog from "./applog";
import * as backend from "./backend";
import * as docling from "./docling";
import { changedCommands, confirmCommands, confirmToolSettings, preconfirmCommands } from "./confirm";
import { savedProviders, type ProviderChange, type Task } from "../provider-types";
import { runtimeProviders } from "./providers";
import { DEFAULT_USER_CONFIG } from "./defaults";
import { detectLlmModels, LlmModel } from "./models";
import { openInTerminal, searchPath, spawnDetached, splitCommand, which } from "./processes";
import { get, post, request, ResponseType, ServiceError } from "./service";
import { pilotRepoChanged, zenodoSubmitterChanged, zenodoUploadTargetChanged } from "./publish-guard";
import { applyTheme, Creator, loadSettings, parseObject, writeJson, saveSettings, secretStorageKind, serverOf, setSecret, getSecret, hasSecret, userData, zenodoKey, ZenodoServer } from "./settings";
import { pilotPage } from "./web-links";
import * as updater from "./updater";
import { notAsRecorded, watchFolder } from "./watch";
import type { AiSettings, Check, NewPaper, Paper, RunIsolationStatus } from "../renderer/types";

/** Read-only backend endpoints any window may call. */
const GLOBAL_GETS = new Set(["/v1/health", "/v1/templates", "/v1/recipes", "/v1/llm-profiles", "/v1/agent-profiles", "/v1/zenodo", "/v1/run-isolation", "/v1/descriptive-budgets"]);
export const JATS_ONLY = "Starting from a DOI requires JATS XML full text from Europe PMC or PLOS. If you have a copy of the paper, start from a local file instead.";
const EDITORS = ["code", "codium", "cursor", "zed", "subl", "xdg-open"];
const LONG = 3 * 3600_000; // LLM calls and conversions are synchronous requests bounded by the backend's own timeouts

const opened = new Map<number, Set<string>>(); // webContents id → the packages it opened
const enc = encodeURIComponent;
const norm = (p: string) => path.resolve(p).replace(/[\\/]+$/, "");
const stateFile = (id: string) => path.join(userData(), "ui-state", `${id.replace(/[^\w.-]/g, "_")}.json`);

function readState(file: string) {
  try {
    return parseObject(fs.readFileSync(file, "utf8"));
  } catch {
    return null;
  }
}

/** Forget the packages a window opened. */
export const closePackages = (wc: WebContents) => void opened.delete(wc.id);
function mustBeOpen(wc: WebContents, id: string) {
  if (!opened.get(wc.id)?.has(id)) throw new Error("This window hasn't opened that package.");
}

const watching = new Map<number, { stop?: () => void }>(); // webContents id → the folder its page watches
/** Stop watching for the page a window showed. */
export function unwatch(wc: WebContents) {
  watching.get(wc.id)?.stop?.();
  watching.delete(wc.id);
}

export function slug(s: string): string {
  return (
    s
      .toLowerCase()
      .replace(/^https?:\/\/(dx\.)?doi\.org\//, "")
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 60) || "paper"
  );
}

export function normalizeDoi(raw: string): string {
  const s = raw.trim().replace(/^doi:\s*/i, "").replace(/^https?:\/\/(dx\.)?doi\.org\//i, "");
  return /^10\.\d{4,9}\/\S+$/.test(s) ? s.toLowerCase() : "";
}

function zenodoToken(sandbox: boolean) {
  return getSecret(zenodoKey(serverOf(sandbox)));
}

/** What stopping the backend would interrupt, in words. */
export async function runningWork(timeout?: number): Promise<string[]> {
  const work = await get<{ package: string; kind: string }[]>("/v1/running", undefined, timeout);
  return work.map((w) => (w.kind === "automation" ? "Full AI" : w.kind.replaceAll("_", " ")));
}

export type GhLogin = "ok" | "logged-out" | "missing";

/** The GitHub CLI's login (`gh auth token`), if gh is installed and logged in. Never shown to the renderer. */
function ghToken(): Promise<{ token?: string; gh: GhLogin }> {
  const gh = which("gh");
  if (!gh) return Promise.resolve({ gh: "missing" });
  return new Promise((resolve) =>
    execFile(gh, ["auth", "token", "--hostname", "github.com"], { timeout: 10_000, env: { ...process.env, PATH: searchPath() } }, (err, stdout) => {
      const token = stdout?.trim();
      resolve(!err && token ? { token, gh: "ok" } : { gh: "logged-out" });
    }),
  );
}

const NO_GITHUB_TOKEN = "No GitHub login: run “gh auth login” in a terminal (Settings → GitHub pilots → Log in with gh). If gh isn’t installed, get it from https://cli.github.com first.";

function formatCreators(c: Creator) {
  if (!c.name.trim()) return undefined;
  return [{ name: c.name.trim(), ...(c.orcid.trim() ? { orcid: c.orcid.trim() } : {}), ...(c.affiliation.trim() ? { affiliation: c.affiliation.trim() } : {}) }];
}

function creators() {
  return formatCreators(loadSettings().zenodo.creator);
}

/** Check the encoded path before URL normalization and the decoded path the backend will see. */
export function packagePath(base: string, sub: string): string {
  const invalid = () => new Error(`invalid package path ${sub}`);
  if (typeof sub !== "string" || !/^([/:][\w./:%!'()*~-]*)?$/.test(sub)) throw invalid();
  let decoded: string;
  try {
    decoded = decodeURIComponent(sub);
  } catch {
    throw invalid();
  }
  if (/[\\\x00-\x1f\x7f?#]/.test(decoded) || decoded.split("/").some((part) => part === "." || part === "..")) throw invalid();
  const target = new URL(base + sub, "http://backend").pathname;
  if (target !== base && !target.startsWith(base + "/") && !target.startsWith(base + ":")) throw invalid();
  return decoded;
}

async function openOutside(url: string) {
  if (!/^https?:\/\//i.test(url)) throw new Error(`not a web address: ${url}`);
  await shell.openExternal(url);
}

/** A free folder for a new package, under `root` (default: the packages folder). */
function suggestFolder(name: string, root = loadSettings().packagesRoot): string {
  let p = path.join(root, slug(name));
  for (let i = 2; fs.existsSync(p) && fs.readdirSync(p).length; i++) p = path.join(root, `${slug(name)}-${i}`);
  return p;
}

// ---------- bundled examples ----------

/** Where the bundled example packages live (resources/examples in a checkout, examples/ in a packaged app). */
function examplesDir() {
  return app.isPackaged ? path.join(process.resourcesPath, "examples") : path.join(app.getAppPath(), "resources", "examples");
}
/** The marker file that says a package is a bundled example (and which one). */
const exampleMarker = (p: string) => path.join(p, ".reprocrowd-example");
const exampleOf = (p: string) => (fs.existsSync(exampleMarker(p)) ? fs.readFileSync(exampleMarker(p), "utf8").trim() : "");

export interface Work {
  doi: string;
  title: string | null;
  authors: string[];
  year: number | null;
  venue: string | null;
  license: string | null;
  open_access: boolean | null;
}

/** The paper's OpenAlex record, to confirm a DOI before creating the package. */
async function lookupDoi(raw: string): Promise<Work> {
  const doi = normalizeDoi(raw);
  if (!doi) throw new Error(`“${raw.trim()}” doesn't look like a DOI (10.xxxx/…).`);
  let r: Response;
  try {
    r = await fetch(`https://api.openalex.org/works/doi:${encodeURIComponent(doi)}`, { signal: AbortSignal.timeout(15_000) });
  } catch (e) {
    throw new Error(`Couldn't reach OpenAlex: ${(e as Error).message}`);
  }
  if (r.status === 404) throw new Error(`OpenAlex has no work with the DOI ${doi}.`);
  if (!r.ok) throw new Error(`OpenAlex answered HTTP ${r.status}.`);
  const w = await r.json();
  const loc = w.best_oa_location ?? w.primary_location ?? {};
  return {
    doi,
    title: w.title ?? null,
    authors: (w.authorships ?? []).map((a: any) => a.author?.display_name).filter(Boolean),
    year: typeof w.publication_year === "number" ? w.publication_year : null,
    venue: w.primary_location?.source?.display_name ?? null,
    license: loc.license ?? null,
    open_access: w.open_access?.is_oa ?? null,
  };
}

async function uploadPath(id: string, file: string, fields: Record<string, unknown> = {}) {
  return (await request("POST", `/v1/packages/${enc(id)}/inputs`, { json: { path: file, ...fields }, timeout: LONG })).data;
}

// ---------- progress of getting a paper's text ----------

/** The steps of creating or opening a package that can take a while, mostly waiting on OpenAlex and Europe PMC. */
const STEPS = {
  open: "Opening the package",
  create: "Creating the package",
  metadata: "Fetching the paper's metadata from OpenAlex",
  locate: "Finding the article's JATS XML",
  download: "Downloading the article's JATS XML",
  parse: "Converting the JATS XML into the paper's text",
  upload: "Adding the paper file to the package",
  convert: "Converting the PDF with Docling (the first run may download models)",
  extract: "Extracting the text of the paper file",
} as const;
export type Step = keyof typeof STEPS;

/** What a window's running creation or opening is doing: step `step` (1-based) of `steps`, for `elapsed` ms. */
export interface TextProgress { step: number; steps: number; label: string; elapsed: number; cancelling: boolean }

/**
 * One creation or opening, as a planned list of steps; the window polls it (textProgress) to show a progress bar.
 * Steps that turn out not to be needed are skipped; one that wasn't planned is put in next. Cancelling takes effect
 * when the running step ends: the next one throws a `cancelled` error instead of starting, and the caller undoes what
 * was done.
 */
export class Progress {
  workspace = "";
  private i = -1;
  private since = Date.now();
  cancelled = false;
  constructor(private plan: Step[]) {}
  to(step: Step) {
    this.check();
    let k = this.plan.indexOf(step, this.i + 1);
    if (k < 0) this.plan.splice((k = this.i + 1), 0, step);
    this.i = k;
    this.since = Date.now();
  }
  check() {
    if (this.cancelled) throw new ServiceError("Cancelled.", { status: 0, code: "cancelled" });
  }
  snapshot(): TextProgress {
    const i = Math.max(this.i, 0);
    return { step: i + 1, steps: this.plan.length, label: this.workspace + STEPS[this.plan[i]], elapsed: Date.now() - this.since, cancelling: this.cancelled };
  }
}

/** Whether the backend can run Docling: the command it is configured with exists, unless that is a `docling` command
 * on the PATH too old for its command line, used only because the app can't install its own (it would fail). */
async function doclingAvailable(): Promise<boolean> {
  if (docling.pathDocling()?.tooOld && !docling.status().canInstall && !backend.doclingConfiguredByUser()) return false;
  return !!(await get<any[]>("/v1/converters")).find((c) => c.name === "docling")?.available;
}

/** Conversion failures that leave the plain-text route open; anything else (cancelled, backend down) stops. */
const CONVERSION_FAILED = ["conversion_failed", "conversion_timeout", "integrity_check_failed", "parse_failed", "converter_not_configured"];

/**
 * A PDF full text into the paper's text. Docling, when installed, converts it first: its layout and table models keep
 * sections and tables' rows and columns, which a PDF's text layer doesn't have. Without Docling, or if it fails, the
 * PDF's text layer is parsed as plain text; `note` hears when Docling failed (the new-from-file dialog already says
 * when it isn't installed).
 */
async function pdfText(P: string, ft: { name: string; reprocrowd?: any }, progress?: Progress, note?: (msg: string) => void): Promise<string> {
  const parse = async (name: string) => ((await request("POST", `${P}/extractions`, { json: { method: "parse", fulltext: name }, timeout: 300_000 })).data as any).name as string;
  if (await doclingAvailable().catch(() => false)) {
    progress?.to("convert");
    let converted: string | undefined;
    try {
      converted = await request("POST", `${P}/fulltexts`, { json: { source: ft.name, converter: "docling", name: "ft-docling" }, timeout: LONG })
        .then((r) => (r.data as any).name as string)
        .catch((e) => {
          // Another window converted it meanwhile (Docling's output is the same): use that.
          const p = (e as ServiceError).problem;
          if (p?.code === "duplicate_fulltext" && typeof p.resource === "string") return p.resource;
          throw e;
        });
      progress?.to("extract");
      return await parse(converted);
    } catch (e) {
      if (!CONVERSION_FAILED.includes((e as ServiceError).problem?.code as string)) throw e;
      // Not left in the package: opening it again would try to parse this file rather than the PDF.
      if (converted) await request("DELETE", `${P}/fulltexts/${enc(converted)}`).catch(() => {});
      note?.(`Docling couldn't convert the PDF (${(e as Error).message}); it was read as plain text instead, so table structure was lost. Check table values against the PDF.`);
    }
  }
  progress?.to("extract");
  const name = await parse(ft.name);
  const empty = (ft.reprocrowd?.check?.notes as string[] | undefined)?.find((n) => n.startsWith("no text layer on page(s)"));
  if (empty) note?.(`The PDF has no text on ${empty.replace(/^no text layer on /, "").replace(/ \(scanned\?\)$/, "")} (scanned images?), so those pages are missing from the paper's text. Docling reads scanned pages: install it from New from file and create the reproduction again.`);
  return name;
}

/**
 * The paper's text: a full text parsed into the common document schema. Returns the extraction's name, retrieving and
 * parsing the JATS XML first if the package has no full text yet. Throws `jats_unavailable` if there is no JATS XML.
 * A PDF is converted with Docling when it is installed (pdfText); `note` hears when Docling failed.
 */
export async function ensureText(id: string, progress?: Progress, note?: (msg: string) => void): Promise<string> {
  const P = `/v1/packages/${enc(id)}`;
  const [fulltexts, extractions] = await Promise.all([get<any[]>(`${P}/fulltexts`), get<any[]>(`${P}/extractions`)]);
  // An extraction already made from a full text (a local PDF/DOCX/MD, or the JATS XML): use it.
  const parsed = extractions.find((x) => x.reprocrowd?.method === "parse");
  if (parsed) return parsed.name;
  // A full text present but not yet parsed: parse the most structured one (a plain PDF last).
  const ft = fulltexts.find((f) => f.reprocrowd?.flavor !== "pdf") ?? fulltexts[0];
  if (ft?.reprocrowd?.flavor === "pdf") return pdfText(P, ft, progress, note);
  const pdf = fulltexts.find((f) => f.name === ft?.reprocrowd?.origin?.source && f.reprocrowd?.flavor === "pdf");
  if (pdf && ft.reprocrowd?.origin?.type === "conversion") {
    // A conversion left from an earlier attempt that stopped before its parse: parse it, or start again from the PDF.
    try {
      progress?.to("extract");
      return ((await request("POST", `${P}/extractions`, { json: { method: "parse", fulltext: ft.name }, timeout: 300_000 })).data as any).name;
    } catch (e) {
      if (!CONVERSION_FAILED.includes((e as ServiceError).problem?.code as string)) throw e;
      await request("DELETE", `${P}/fulltexts/${enc(ft.name)}`).catch(() => {});
      return pdfText(P, pdf, progress, note);
    }
  }
  if (ft) {
    progress?.to(ft.reprocrowd?.flavor === "jats" ? "parse" : "extract");
    return ((await request("POST", `${P}/extractions`, { json: { method: "parse", fulltext: ft.name }, timeout: 300_000 })).data as any).name;
  }
  // No full text: fetch the paper's JATS XML (a DOI package).
  progress?.to("locate");
  const { candidates, notes } = await get<{ candidates: any[]; notes: string[] }>(`${P}/fulltexts/candidates`, undefined, 60_000);
  // Europe PMC first (its archive has the published figures), then the publisher's (PLOS).
  const jats = candidates.filter((x) => x.format === "jats");
  if (!jats.length) throw new ServiceError(`${JATS_ONLY} ${notes.find((n) => /PMCID/.test(n)) ?? "There is no JATS XML for this paper."}`, { status: 409, code: "jats_unavailable" });
  // A source whose file can't be downloaded or parsed is skipped for the next one.
  const failures: string[] = [];
  for (const c of jats) {
    let ftName: string;
    try {
      progress?.to("download");
      ftName = ((await request("POST", `${P}/fulltexts`, { json: { candidate: c.id, name: "ft-jats", document_role: "article" }, timeout: 300_000 })).data as any).name;
    } catch (e) {
      const code = (e as ServiceError).problem?.code;
      if (code !== "download_failed" && code !== "integrity_check_failed") throw e;
      failures.push((e as Error).message);
      continue;
    }
    try {
      progress?.to("parse");
      return ((await request("POST", `${P}/extractions`, { json: { method: "parse", fulltext: ftName }, timeout: 300_000 })).data as any).name;
    } catch (e) {
      if ((e as ServiceError).problem?.code !== "parse_failed") throw e;
      failures.push(`${c.label}: ${(e as Error).message}`);
      // Not left in the package: opening it again would try to parse this file rather than the next source.
      await request("DELETE", `${P}/fulltexts/${enc(ftName)}`);
    }
  }
  throw new ServiceError(`${JATS_ONLY} No JATS XML could be used for this paper (${failures.join("; ")}).`, { status: 409, code: "jats_unavailable" });
}

/** New editor/backend commands in a settings patch, as the confirmation lists them. Clearing one goes back to the
 * built-in default and needs no confirmation. */
function settingsCommands(before: ReturnType<typeof loadSettings>, patch: Parameters<typeof saveSettings>[0]): string[] {
  return (["editorCmd", "backendCmd"] as const)
    .filter((k) => typeof patch[k] === "string" && patch[k]!.trim() && patch[k]!.trim() !== before[k].trim())
    .map((k) => `${k === "editorCmd" ? "Code editor" : "Backend"}: ${patch[k]!.trim()}`);
}

export function makeApi(wc: WebContents) {
  const win = () => BrowserWindow.fromWebContents(wc)!;
  // The window's creation or opening of a package in progress, if any (one at a time per window).
  let running: Progress | null = null;
  async function track<T>(plan: Step[], work: (p: Progress) => Promise<T>): Promise<T> {
    const p = new Progress(plan);
    running = p;
    try {
      return await work(p);
    } finally {
      if (running === p) running = null;
    }
  }

  /** What this window is saving, by package: its page shows that already, so the watcher needn't report it. */
  const saving = new Map<string, { root: string; running: number; ended: number; count: number }>();
  const SAVES = new Set(["upload", "addFiles", "deposit", "depositAction", "pilotSubmit"]);
  const JUST_NOW = 3000; // the watcher reports a change at most 2 s after it
  async function withoutOwn(root: string, paths: string[]) {
    for (const s of saving.values()) {
      if (!s.running && Date.now() - s.ended > JUST_NOW) continue;
      const below = path.relative(root, s.root).replaceAll("\\", "/");
      if (below.startsWith("..")) continue;
      const prefix = below && `${below}/`;
      const inside = paths.filter((p) => p && p.startsWith(prefix));
      const others = new Set((await notAsRecorded(s.root, inside.map((p) => p.slice(prefix.length)), s.running ? Infinity : s.ended)).map((p) => prefix + p));
      paths = paths.filter((p) => !inside.includes(p) || others.has(p));
    }
    return paths;
  }

  async function summary(id: string) {
    return get<any>(`/v1/packages/${enc(id)}`);
  }

  /** What a page may do with one package. */
  function packageApi(id: string) {
    const base = `/v1/packages/${enc(id)}`;
    const folder = async () => (await summary(id)).path as string;
    async function pkg(method: string, sub: string, json?: unknown, query?: Record<string, string | number | boolean>, responseType: ResponseType = "json") {
      const rest = packagePath(base, sub);
      if (!["GET", "POST", "PUT", "PATCH", "DELETE"].includes(method)) throw new Error(`invalid method ${method}`);
      if (method !== "GET" && /^\/(fulltexts|extractions)\b/.test(rest)) throw new Error("The paper's text is managed by ReproCrowd and cannot be edited directly here.");
      return request(method, base + sub, { json, query, responseType, timeout: method === "GET" ? 120_000 : LONG });
    }

    return {
      info: async () => {
        const s = await summary(id);
        const doi = s.identifiers?.doi ?? (s.identifier?.scheme === "doi" ? s.identifier.value : "");
        return { key: s.id, title: s.title ?? path.basename(s.paper_path ?? s.path), doi, folder: s.path, apiUrl: backend.status().url ?? "" };
      },
      connect: () => track(["open", "locate", "download", "parse", "metadata"], async (p) => {
        p.to("open");
        let s = await summary(id);
        // A package at another version is never written to (#245): no text or metadata is fetched; the window says why.
        if (s.version && s.version.access !== "writable") return { ...s, text_notes: [], jats: "", example: !!exampleOf(s.path) };
        const notes: string[] = [];
        const jats = await ensureText(s.id, p, (msg) => notes.push(msg));
        let metadata_error: string | undefined;
        const doi = s.identifier?.scheme === "doi" ? s.identifier.value : "";
        if (doi && !s.metadata_fetched_at) {
          try {
            p.to("metadata");
            await pkg("POST", "/metadata", {});
            s = await summary(id);
          } catch (e) {
            metadata_error = (e as Error).message;
          }
        }
        return { ...s, metadata_error, text_notes: notes, jats, example: !!exampleOf(s.path) };
      }),
      pkg,
      pkgBytes: async (sub: string) => (await pkg("GET", sub, undefined, undefined, "bytes")).data as ArrayBuffer,
      /** A package file's bytes with the media type the backend serves it as (e.g. image/svg+xml for a figure). */
      pkgFile: async (sub: string) => {
        const r = await pkg("GET", sub, undefined, undefined, "bytes");
        return { data: r.data as ArrayBuffer, type: r.type };
      },
      pkgText: async (sub: string) => (await pkg("GET", sub, undefined, undefined, "text")).data as string,
      /** Input files from the renderer: by path on disk (the backend runs here), or their bytes. */
      upload: async (kind: "inputs", file: { name: string; path?: string; data?: Uint8Array }, fields: Record<string, string | boolean | undefined> = {}) => {
        if (kind !== "inputs") throw new Error("only input files are added from this computer");
        const clean = Object.fromEntries(Object.entries(fields).filter(([, v]) => v !== undefined && v !== ""));
        if (file.path) return uploadPath(id, file.path, clean);
        if (!file.data) throw new Error("no file content");
        return (await request("POST", `${base}/inputs`, { form: { file: { name: file.name, data: file.data }, fields: clean }, timeout: LONG })).data;
      },
      addFiles: async (kind: "inputs", directory = false) => {
        if (kind !== "inputs") throw new Error("only input files are added from this computer");
        const r = await dialog.showOpenDialog(win(), { title: directory ? "Add a folder of input files" : "Add input files", properties: directory ? ["openDirectory"] : ["openFile", "multiSelections"] });
        if (r.canceled) return [];
        const out = [];
        for (const p of r.filePaths) out.push(await uploadPath(id, p));
        return out;
      },
      openInEditor: async () => {
        let cmd = loadSettings().editorCmd.trim();
        if (!cmd) cmd = EDITORS.find((c) => which(c)) ?? "";
        if (!cmd) throw new Error("No code editor found; set one in Settings.");
        const argv = splitCommand(cmd);
        const dir = await folder();
        spawnDetached([...argv, dir], dir);
        return argv[0];
      },
      reveal: async (rel = "") => {
        const parts = rel.split("/").filter(Boolean);
        if (parts.some((p) => p === ".." || p.includes("\\"))) throw new Error(`invalid path ${rel}`);
        const dir = await folder();
        if (parts.length) shell.showItemInFolder(path.join(dir, ...parts));
        else shell.openPath(dir);
      },
      loadState: async () => readState(stateFile(id)),
      saveState: async (state: unknown) => writeJson(stateFile(id), state),

      // ---------- Zenodo ----------
      depositPreview: async (opts: { note: string; exclude?: string[] }) =>
        post(base + "/deposits:preview", { note: opts.note, exclude: opts.exclude, creators: creators(), community: loadSettings().zenodo.community }, 60_000),
      deposit: async (opts: { note: string; exclude?: string[]; publish: boolean; expectedSandbox?: boolean; expectedCreator?: Creator }) => {
        const s = loadSettings();
        const token = await zenodoToken(s.zenodo.sandbox);
        if (!token) throw new ServiceError(`No Zenodo token for ${s.zenodo.sandbox ? "the sandbox" : "zenodo.org"}; add one in Settings.`, { status: 400, code: "zenodo_token_missing" });
        const current = loadSettings();
        if (zenodoUploadTargetChanged({ sandbox: opts.expectedSandbox, creator: opts.expectedCreator }, { sandbox: current.zenodo.sandbox, creator: current.zenodo.creator })) {
          throw new Error("The Zenodo server or creator details changed in Settings while the confirmation was open. Review the destination and upload again.");
        }
        const verifiedToken = current.zenodo.sandbox === s.zenodo.sandbox ? token : await zenodoToken(current.zenodo.sandbox);
        if (!verifiedToken) throw new ServiceError(`No Zenodo token for ${current.zenodo.sandbox ? "the sandbox" : "zenodo.org"}; add one in Settings.`, { status: 400, code: "zenodo_token_missing" });
        const r = await request("POST", `${base}/deposits`, {
          json: { zenodo_token: verifiedToken, sandbox: current.zenodo.sandbox, note: opts.note, exclude: opts.exclude, creators: formatCreators(current.zenodo.creator), community: current.zenodo.community, publish: opts.publish },
          timeout: LONG,
        });
        return r.data;
      },
      /** A deposit's page, only on the configured Zenodo server: the record's url comes from datapackage.json, which a shared
       *  package fills in at will (a fake login page, say). */
      openDeposit: async (dep: string) => {
        if (!/^zen-[0-9a-f]+$/.test(dep)) throw new Error("invalid deposit");
        const d = await get<any>(`${base}/deposits/${dep}`);
        const { url: server } = await get<any>("/v1/zenodo", { sandbox: !!d.sandbox, probe: false }, 10_000);
        let page: URL;
        try {
          page = new URL(d.url);
        } catch {
          throw new Error(`The deposit's address isn't a web address: ${d.url}`);
        }
        if (String(d.server).replace(/\/+$/, "") !== server || page.origin !== new URL(server).origin) {
          throw new Error(`The deposit's page (${page.origin}) isn't on the configured ${d.sandbox ? "Zenodo sandbox" : "Zenodo"} server (${server}); not opening it.`);
        }
        await openOutside(page.href);
      },
      depositAction: async (dep: string, action: "refresh" | "publish" | "discard", opts?: { expectedSubmitter?: Creator }) => {
        if (!["refresh", "publish", "discard"].includes(action) || !/^zen-[0-9a-f]+$/.test(dep)) throw new Error("invalid deposit action");
        const d = await get<any>(`${base}/deposits/${dep}`);
        const token = await zenodoToken(d.sandbox);
        if (!token) throw new ServiceError(`No Zenodo token for ${d.sandbox ? "the sandbox" : "zenodo.org"}; add one in Settings.`, { status: 400, code: "zenodo_token_missing" });
        // Publishing: the Settings' creator is the responsible submitter (the backend checks their ORCID iD).
        const submitter = action === "publish" ? creators()?.[0] : undefined;
        if (action === "publish" && zenodoSubmitterChanged(opts?.expectedSubmitter, submitter)) {
          throw new Error("The responsible submitter details changed in Settings while the confirmation was open. Review the submitter and publish again.");
        }
        return post(`${base}/deposits/${dep}:${action}`, { zenodo_token: token, ...(submitter ? { submitter } : {}) }, 600_000);
      },

      // ---------- GitHub pilots (the token is added here) ----------
      pilotPreview: async (opts: { note: string; exclude?: string[] }) =>
        post(base + "/pilots:preview", { note: opts.note, exclude: opts.exclude, repo: loadSettings().github.repo }, 60_000),
      pilotSubmit: async (opts: { note: string; exclude?: string[]; expectedRepo?: string }) => {
        const { token } = await ghToken();
        if (!token) throw new ServiceError(NO_GITHUB_TOKEN, { status: 400, code: "github_token_missing" });
        const configuredRepo = loadSettings().github.repo;
        let defaultRepo = "";
        if (opts.expectedRepo !== undefined && (!opts.expectedRepo.trim() || !configuredRepo.trim())) {
          const st = await get<{ repo?: string }>("/v1/github-pilots", undefined, 10_000).catch(() => undefined);
          defaultRepo = st?.repo ?? "";
        }
        if (pilotRepoChanged(opts.expectedRepo, configuredRepo, defaultRepo)) {
          throw new Error("The GitHub pilots repository changed in Settings while the confirmation was open. Review the destination and submit again.");
        }
        const r = await request("POST", `${base}/pilots`, { json: { github_token: token, repo: configuredRepo, note: opts.note, exclude: opts.exclude }, timeout: LONG });
        return r.data;
      },
    };
  }

  return {
    // ---------- library ----------
    appInfo: async () => ({ version: (await import("electron")).app.getVersion(), platform: process.platform, backend: backend.status() }),
    // ---------- activity log and problem reports (applog.ts) ----------
    /** An unexpected error the window showed, for the activity log. */
    logWindowError: async (text: string) => applog.windowError(String(text).slice(0, 20_000)),
    /** The end of the activity log, secrets masked. */
    activityLog: async (lines = 200) => applog.tail(Math.min(Math.max(1, Number(lines) || 200), 2000)),
    revealLog: async () => {
      applog.write("app", "Activity log shown"); // the file exists afterwards, so there is something to show
      shell.showItemInFolder(applog.logFile());
    },
    /** Opens a new GitHub issue in the browser, filled in with the error, the environment and the end of the log
     * (home folder and secrets hidden). Nothing is sent: the person reads it there and submits it, or not. */
    reportIssue: async (summary: string, details: string) => {
      const st = backend.status();
      const { url, shortened } = applog.reportUrl(String(summary), String(details), `${st.kind ?? "none"}, ${st.state}`);
      await shell.openExternal(url);
      return { shortened };
    },
    // ---------- updates ----------
    checkForUpdates: () => updater.checkForUpdates(),
    updateInfo: async () => updater.updateInfo(),
    downloadUpdate: async () => updater.startDownload(),
    installUpdate: async () => updater.installUpdate(),
    listPackages: async () => {
      const all = await get<any[]>("/v1/packages");
      return all.map((p) => ({ ...p, missing: !fs.existsSync(path.join(p.path, "datapackage.json")), example: !!exampleOf(p.path) }));
    },
    listExamples: async () => {
      const dir = examplesDir();
      if (!fs.existsSync(dir)) return [];
      const out: any[] = [];
      // Sorted by folder name, so the first one (opened by "Try an example") doesn't depend on the file system.
      for (const d of fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
        if (!d.isDirectory()) continue;
        const meta = path.join(dir, d.name, "example.json");
        if (!fs.existsSync(meta)) continue;
        try {
          out.push({ ...JSON.parse(fs.readFileSync(meta, "utf8")), id: d.name }); // the folder is what openExample opens
        } catch {
          /* skip a malformed example */
        }
      }
      return out;
    },
    openExample: async (id: string) => {
      if (!/^[\w.-]+$/.test(id) || id.startsWith(".")) throw new Error(`No bundled example ${id}`);
      const src = path.join(examplesDir(), id);
      if (!fs.existsSync(path.join(src, "datapackage.json"))) throw new Error(`No bundled example ${id}`);
      const all = await get<any[]>("/v1/packages");
      // An updated example opens alongside the user's earlier copy, preserving any edits.
      const meta = JSON.parse(fs.readFileSync(path.join(src, "example.json"), "utf8"));
      const marker = meta.revision ? `${id}@${meta.revision}` : id;
      const known = all.find((p) => exampleOf(p.path) === marker);
      if (known) return known.id as string; // already opened before
      const root = loadSettings().packagesRoot;
      let dest = path.join(root, slug(id));
      for (let i = 2; fs.existsSync(dest); i++) dest = path.join(root, `${slug(id)}-${i}`);
      // example.json only describes the example for the library; it isn't part of the package
      fs.cpSync(src, dest, { recursive: true, filter: (f) => f !== path.join(src, "example.json") });
      fs.writeFileSync(exampleMarker(dest), marker);
      return ((await request("POST", "/v1/packages", { json: { path: dest, adopt: true } })).data as any).id as string;
    },
    packageDeposits: async (id: string) => get<any[]>(`/v1/packages/${enc(id)}/deposits`),
    packageMetadata: async (id: string) => get<Record<string, any>>(`/v1/packages/${enc(id)}/metadata`),
    lookupDoi,
    /** Works in OpenAlex that may be a paper without a known DOI: only the title and year are sent (the author only ranks). */
    searchWorks: async (opts: { title: string; year?: number; author?: string }) =>
      post("/v1/works:search", { title: String(opts.title), ...(opts.year ? { year: Number(opts.year) } : {}), ...(opts.author ? { author: String(opts.author) } : {}) }, 30_000),
    jatsAvailability: async (doi: string) => get<any>("/v1/jats", { doi }, 60_000),
    /** Whether a local PDF will be converted with Docling (tables keep their structure) or read as plain text, and
     * the state of the app's own Docling install (made on request: installDocling). */
    doclingStatus: async () => {
      const st = docling.status(), configured = backend.doclingConfiguredByUser();
      // A command set in the backend configuration wins over the app's install, so installing wouldn't help.
      return { ...st, configured, canInstall: st.canInstall && !configured, oldCommand: configured ? null : st.oldCommand,
        available: await doclingAvailable() };
    },
    /** Install Docling into the app's data folder (bundled Python); progress through doclingStatus. Returns at once. */
    installDocling: async () => {
      const p = docling.install();
      p.catch(() => {}); // a failure during the install is in doclingStatus
      if (!docling.status().running) await p; // one before it started (nothing to install with) is thrown here
    },
    cancelDoclingInstall: async () => docling.cancel(),
    zenodoRecords: async (doi: string) => get<any[]>("/v1/zenodo/records", { doi, sandbox: loadSettings().zenodo.sandbox }, 20_000),
    pilotRecords: async (doi: string) => get<any[]>("/v1/github-pilots/records", { doi, repo: loadSettings().github.repo }, 20_000),
    /** `beside`: a package to put the new one next to. */
    suggestFolder: async (name: string, beside?: string) => {
      if (!beside) return suggestFolder(name);
      const entry = await summary(beside);
      return suggestFolder(name, path.dirname(entry.paper_path ?? entry.path));
    },
    chooseFolder: async (defaultPath?: string) => {
      const r = await dialog.showOpenDialog(win(), { title: "Folder for the package", defaultPath, properties: ["openDirectory", "createDirectory"] });
      return r.canceled ? null : r.filePaths[0];
    },
    /** Detect a DOI in a local paper file (PDF metadata/opening pages, DOCX, Markdown) before creating a package. */
    detectDoi: async (filePath: string) => post<{ doi: string | null; source: "pdf_metadata" | "text" | null }>("/v1/fulltexts:detect-doi", { path: filePath }, 15_000),
    paper: (folder: string) => get<Paper>("/v1/papers", { path: folder }, LONG),
    paperExtraction: (folder: string) => get<any>("/v1/papers/extraction", { path: folder }, LONG),
    runPaperExtraction: (folder: string, opts: Record<string, unknown> = {}, go: { breaking?: true } = {}) =>
      request("POST", "/v1/papers/extraction", { query: { path: folder, ...go }, json: opts, timeout: LONG }).then((r) => r.data),
    cancelPaperExtraction: (folder: string) =>
      request("POST", "/v1/papers/extraction:cancel", { query: { path: folder }, json: {}, timeout: 30_000 }).then((r) => r.data),
    sharedExtraction: (id: string) => get<any>(`/v1/packages/${enc(id)}/extraction/shared`, undefined, LONG),
    selectChecks: async (folder: string, checks: Check[]) =>
      (await request("PUT", "/v1/papers/checks", { json: { path: folder, checks }, timeout: LONG })).data,
    paperInputs: async (folder: string, role: "code" | "data", directory: boolean) => {
      const r = await dialog.showOpenDialog(win(), { title: role === "code" ? "Authors’ scripts" : "Study data",
        properties: directory ? ["openDirectory"] : ["openFile", "multiSelections"] });
      if (r.canceled) return [];
      const added: string[] = [];
      for (const file of r.filePaths) {
        try {
          const result = await request("POST", "/v1/papers/inputs", { query: { path: folder }, json: { path: file, role }, timeout: LONG });
          const shared = "recreation" in (result.data as object);
          added.push(path.basename(file) + (shared ? " · study inputs" : " · author workspace only"));
        } catch (e) {
          throw new Error([...added, (e as Error).message].join("\n"));
        }
      }
      return added;
    },
    createPaper: (opts: NewPaper) => {
      const doi = normalizeDoi(opts.doi ?? "");
      if (!doi && (opts.doi || !opts.path)) throw new Error("Enter a DOI (10.xxxx/…).");
      const prepare: Step[] = opts.path ? ["upload", "convert", "extract"] : ["locate", "download", "parse"];
      const steps: Step[] = doi ? ["metadata", ...prepare] : prepare;
      return track(["create", ...steps, ...(doi ? (["metadata"] as Step[]) : [])], async (p) => {
        const target = path.resolve(opts.folder);
        const existed = fs.existsSync(target);
        p.to("create");
        const paper = await post<Paper>("/v1/papers", { path: target, identifier: doi || undefined, checks: [], starts_over: opts.startsOver }, 60_000);
        const ext = paper.extraction ? { id: paper.extraction.package_id, path: paper.extraction.path, label: "Extraction · " } : null;
        const tracks = Object.entries(paper.packages).map(([track, item]) =>
          item ? { id: item.id, path: item.path, label: track === "original_code" ? "Author workspace · " : "Recreation · " } : null);
        const allItems = [...(ext ? [ext] : []), ...tracks];
        const notes = new Set<string>();
        let preparedFirst = false;
        try {
          for (const item of allItems) {
            if (!item) throw new Error("A newly created workspace is missing.");
            p.workspace = item.label;
            const base = `/v1/packages/${enc(item.id)}`;
            if (doi) {
              p.to("metadata");
              try {
                await post(base + "/metadata", {}, 60_000);
              } catch (e) {
                if (!opts.path) throw e;
                notes.add(`Could not fetch OpenAlex metadata for ${doi} (${(e as Error).message}). You can retry later.`);
              }
            }
            if (preparedFirst) {
              // Reuse the already-converted fulltext and parsed extraction from the extraction package (or first
              // workspace for v1 papers) instead of running Docling or downloading JATS again.
              let copied = false;
              try {
                await post(base + "/fulltexts:copy-sibling", {}, 300_000);
                copied = true;
              } catch (e) {
                if ((e as ServiceError).problem?.code === "cancelled") throw e;
              }
              if (!copied) {
                if (opts.path) {
                  p.to("upload");
                  await post(base + "/fulltexts", { path: opts.path, name: "ft-local", document_role: "article" }, 300_000);
                }
                await ensureText(item.id, p, (msg) => notes.add(msg));
              }
            } else {
              if (opts.path) {
                p.to("upload");
                await post(base + "/fulltexts", { path: opts.path, name: "ft-local", document_role: "article" }, 300_000);
              }
              await ensureText(item.id, p, (msg) => notes.add(msg));
              preparedFirst = true;
            }
            p.check();
          }
        } catch (e) {
          for (const item of allItems) if (item) {
            await request("DELETE", `/v1/packages/${enc(item.id)}`).catch(() => {});
            fs.rmSync(item.path, { recursive: true, force: true });
          }
          fs.rmSync(path.join(target, "paper-checks.json"), { force: true });
          fs.rmSync(path.join(target, "paper.json"), { force: true });
          if (!existed && !fs.readdirSync(target).length) fs.rmdirSync(target);
          throw e;
        }
        return { folder: paper.path, notes: [...notes] };
      });
    },
    /** What the window's creation or opening of a package is doing (null when there is none): for its progress bar. */
    textProgress: async () => running?.snapshot() ?? null,
    /** Cancel the window's creation of a package: it stops when the running step ends, and is undone. */
    cancelText: async () => {
      if (running) running.cancelled = true;
    },
    /** A local paper file the user picked (PDF, DOCX, Markdown) to run ReproCrowd on. */
    chooseFile: async () => {
      const r = await dialog.showOpenDialog(win(), {
        title: "The paper file",
        properties: ["openFile"],
        filters: [
          { name: "Papers (PDF, DOCX, Markdown)", extensions: ["pdf", "docx", "md", "markdown"] },
          { name: "All files", extensions: ["*"] },
        ],
      });
      return r.canceled ? null : r.filePaths[0];
    },
    adoptFolder: async () => {
      const r = await dialog.showOpenDialog(win(), { title: "Open a paper or package folder", properties: ["openDirectory"] });
      if (r.canceled) return null;
      const dir = r.filePaths[0];
      const paper = fs.existsSync(path.join(dir, "paper.json")) && !fs.existsSync(path.join(dir, "datapackage.json"))
        ? await get<Paper>("/v1/papers", { path: dir }, LONG) : null;
      const folders = paper
        ? [...(paper.extraction_folder ? [paper.extraction_folder] : []), ...Object.values(paper.folders)].filter((f): f is string => !!f)
        : [dir];
      const known = await get<any[]>("/v1/packages");
      const pending = folders.filter((folder) => !known.some((p) => norm(p.path) === norm(folder)));
      if (!folders.length) throw new Error("This paper lists no usable workspace folders.");
      // Tools launched in a workspace may also read configuration from its parent.
      if (paper && !(await confirmToolSettings(win(), dir))) return null;
      for (const folder of pending) {
        if (!fs.existsSync(path.join(folder, "datapackage.json"))) throw new Error(`${folder} has no datapackage.json. Choose a paper or package folder.`);
        if (!(await confirmToolSettings(win(), folder))) return null;
      }
      let entry = known.find((p) => norm(p.path) === norm(dir));
      for (const folder of pending) {
        const item = await post<{ id: string }>("/v1/packages", { path: folder, adopt: true });
        if (!paper) entry = await summary(item.id);
      }
      if (paper) return { paper: paper.path };

      return entry.paper_path ? { paper: entry.paper_path } : entry.id as string;
    },
    removePackage: async (id: string) => {
      await request("DELETE", `/v1/packages/${enc(id)}`);
    },
    revealPackage: async (id: string) => {
      const entry = await summary(id);
      shell.showItemInFolder(entry.paper_path ? path.join(entry.paper_path, "paper.json") : path.join(entry.path, "datapackage.json"));
    },
    openPackage: async (id: string) => {
      const { path: root } = await summary(id);
      if (!saving.has(id)) saving.set(id, { root, running: 0, ended: 0, count: 0 });
      const ids = opened.get(wc.id);
      if (ids) ids.add(id);
      else opened.set(wc.id, new Set([id]));
    },
    /** Watch a folder the page shows, a paper's or a package's, until the page is left. False when it can't be watched. */
    watch: async (of: { paper: string } | { package: string }) => {
      if ("package" in of) mustBeOpen(wc, of.package);
      unwatch(wc);
      const own: { stop?: () => void } = {};
      watching.set(wc.id, own);
      const root = "paper" in of ? (await get<Paper>("/v1/papers", { path: of.paper }, LONG)).path : (await summary(of.package)).path as string;
      if (watching.get(wc.id) !== own) return false;
      const stop = await watchFolder(root, async (changed) => {
        const paths = changed && await withoutOwn(root, changed);
        if (watching.get(wc.id) === own && !wc.isDestroyed()) wc.send("files-changed", paths);
      });
      if (!stop) return false;
      if (watching.get(wc.id) !== own) stop(); // the page was left meanwhile
      else own.stop = stop;
      return true;
    },
    openLibrary: async () => {
      closePackages(wc); // a paper or package was left
      if (running) running.cancelled = true; // an opening still under way stops at the end of its step
    },
    openUrl: openOutside,
    openPilot: async (url: string) => {
      const { api_url } = await get<{ api_url?: string }>("/v1/github-pilots", undefined, 10_000);
      await openOutside(pilotPage(url, api_url));
    },

    // ---------- settings, backend, Zenodo account ----------
    /** Just the saved appearance, without the token and keychain lookups of getConfig. */
    getTheme: async () => loadSettings().theme,
    /** What the start page's setup note needs. It loads at every start, so it must not use the keychain (see hasSecret). */
    getSetup: async () => {
      const s = loadSettings();
      const { sandbox, creator } = s.zenodo;
      return {
        sandbox,
        hasName: !!creator.name.trim(),
        name: creator.name.trim(),
        hasToken: hasSecret(zenodoKey(serverOf(sandbox))),
        warnVoidPureAi: s.warnVoidPureAi,
      };
    },
    getConfig: async () => {
      const s = loadSettings();
      return {
        ...s,
        tokens: { zenodo: !!(await getSecret(zenodoKey("zenodo"))), sandbox: !!(await getSecret(zenodoKey("sandbox"))) },
        ghLogin: (await ghToken()).gh,
        secretStorage: await secretStorageKind(),
        backend: backend.status(),
        backendConfig: backend.readUserConfig(),
        defaultBackendConfig: DEFAULT_USER_CONFIG,
      };
    },
    setConfig: async (patch: Parameters<typeof saveSettings>[0]) => {
      const before = loadSettings();
      await confirmCommands(win(), settingsCommands(before, patch));
      const after = saveSettings(patch);
      if (before.autoUpdate !== after.autoUpdate) updater.applyUpdateSettings();
      if (before.theme !== after.theme) applyTheme(after.theme);
      // The backend gets the Zenodo choices and its start command at start.
      if (before.backendCmd !== after.backendCmd || before.zenodo.sandbox !== after.zenodo.sandbox || before.zenodo.community !== after.zenodo.community) await backend.restart().catch(() => {});
    },
    llmModels: async (refresh?: boolean) => detectLlmModels(refresh),
    claudeLogin: async () => cliLogin("claude"),
    cliLogin: async (cli: string) => cliLogin(cli),
    setZenodoToken: async (server: ZenodoServer, token: string | null) => {
      const value = token?.trim() || null;
      const storage = value ? await secretStorageKind() : "secure";
      if (storage === "secure") return setSecret(zenodoKey(server), value);
      // No keyring (#91): saving the token with Electron's fixed key is only obfuscation, so it is the user's choice.
      const weak = storage === "weak";
      const { response } = await dialog.showMessageBox(win(), {
        type: "warning",
        title: "No keyring",
        message: weak ? "This system has no keyring, so the token can't be saved securely." : "This system offers no secure storage for the token.",
        detail: (weak ? "Saved unprotected, the token is only obfuscated, with a key that is the same on every computer: any program running as you can read it. " : "")
          + "Kept for this session, it works until ReproCrowd quits, and you paste it again next time.",
        buttons: weak ? ["Cancel", "Keep for this session", "Save unprotected"] : ["Cancel", "Keep for this session"],
        defaultId: 1,
        cancelId: 0,
        noLink: true,
      });
      if (response === 0) throw new Error("The token was not saved.");
      return setSecret(zenodoKey(server), value, { sessionOnly: response === 1 });
    },
    verifyZenodoToken: async (sandbox: boolean, token?: string) => {
      const t = token?.trim() || (await zenodoToken(sandbox));
      if (!t) throw new ServiceError("No token stored for this server.", { status: 400, code: "zenodo_token_missing" });
      return post("/v1/zenodo:verify-token", { zenodo_token: t, sandbox }, 20_000);
    },
    providerCatalog: async () => runtimeProviders(backend.readUserConfig()).catalog,
    /** Work that is running goes on: it keeps the profile it started with, and the backend isn't restarted. */
    saveProviders: (change: ProviderChange) => backend.saveProviders(change, (previous, next) => confirmCommands(win(), changedCommands(previous, next)),
      () => post("/v1/profiles:reload")),
    saveSandboxEnforcement: async (enforce: boolean) => {
      const isolation = await get<RunIsolationStatus>("/v1/run-isolation");
      if (!isolation.active_on_platform) throw new Error(`OS sandbox enforcement is inactive on ${isolation.platform}.`);
      if (enforce === false) await confirmCommands(win(), ["run.enforce_sandbox = false"]);
      return backend.saveSandboxEnforcement(enforce);
    },
    saveDependencyInstallScope: (scope: Parameters<typeof backend.saveDependencyInstallScope>[0]) => backend.saveDependencyInstallScope(scope),
    runningWork: () => runningWork(),
    /** `repo` as typed in Settings ("" = the default pilots repository, as Save would store it); omitted = the saved one. */
    checkGithubToken: async (repo?: string) => {
      const t = (await ghToken()).token;
      if (!t) throw new ServiceError(NO_GITHUB_TOKEN, { status: 400, code: "github_token_missing" });
      const r = ((repo === undefined ? loadSettings().github.repo : repo) ?? "").trim();
      return post("/v1/github-pilots:check", { github_token: t, repo: r || null }, 20_000);
    },
    githubLogin: async () => {
      const gh = which("gh");
      if (!gh) throw new Error("The GitHub CLI (gh) isn't installed. Install it from https://cli.github.com, then click “Log in with gh” again.");
      if (!openInTerminal([gh, "auth", "login", "--hostname", "github.com", "--web"], os.homedir())) {
        throw new Error("No terminal app was found. Run “gh auth login” in a terminal, then click Check.");
      }
      return "GitHub's login opened in a terminal window. Finish it there (it opens your browser), then click Check.";
    },
    /** Before a Settings save: one confirmation for its new commands, in the settings and the backend configuration. */
    confirmSettings: async (patch: Parameters<typeof saveSettings>[0], backendConfig?: string) =>
      preconfirmCommands(win(), [...settingsCommands(loadSettings(), patch), ...(backendConfig === undefined ? [] : changedCommands(backend.readUserConfig(), backendConfig))]),
    saveBackendConfig: async (text: string) => {
      const previous = backend.readUserConfig();
      await confirmCommands(win(), changedCommands(previous, text));
      await backend.saveRawConfig(previous, text);
    },
    backendStatus: async () => backend.status(),
    backendLog: async () => backend.logTail(200),
    restartBackend: async () => {
      await backend.restart();
      return backend.status();
    },
    checkBackend: async () => {
      try {
        const h = await get<{ version: string }>("/v1/health", undefined, 5000);
        return { ok: true, url: backend.status().url ?? "", version: h.version };
      } catch (e) {
        return { ok: false, url: "", code: (e as ServiceError).problem?.code ?? "backend_error", message: (e as Error).message };
      }
    },

    // ---------- the window's package ----------
    service: async <T>(p: string, query?: Record<string, string>) => {
      if (!GLOBAL_GETS.has(p)) throw new Error(`not allowed: ${p}`);
      return get<T>(p, query);
    },
    /** The AI settings of a reproduction. Choices that an earlier version kept on this computer become its settings, unless it already ran. */
    aiSettings: async (id: string) => {
      const url = `/v1/packages/${enc(id)}/ai-settings`;
      const settings = await get<AiSettings>(url);
      const file = stateFile(id);
      const state = readState(file);
      const old = ["providers", "llmProfile", "llmModel", "agentProfile", "agentModel"];
      if (!state || !old.some((k) => k in state)) return settings;
      const tasks = Object.fromEntries(Object.entries(savedProviders(state)).filter(([t, choice]) => choice && settings.tasks[t as Task]?.source === "default"));
      old.forEach((k) => delete state[k]);
      writeJson(file, state); // first: a choice that no longer works is reported once
      if (!Object.keys(tasks).length) return settings;
      return (await request("PATCH", url, { json: { tasks } }).catch((e: Error) => {
        throw new Error(`The AI provider chosen for this reproduction can't be used any more, so it follows the app default now. ${e.message}`);
      })).data as AiSettings;
    },
    /** Loads whenever the report step opens, so it must not use the keychain either; depositing reads the token. */
    zenodoAccount: async () => {
      const s = loadSettings();
      return { sandbox: s.zenodo.sandbox, hasToken: hasSecret(zenodoKey(serverOf(s.zenodo.sandbox))), creator: s.zenodo.creator, community: s.zenodo.community };
    },
    zenodoStatus: async () => get<any>("/v1/zenodo", { sandbox: loadSettings().zenodo.sandbox }, 10_000),
    pilotAccount: async () => {
      return { repo: loadSettings().github.repo, hasToken: !!(await ghToken()).token };
    },
    /** A request to a package the window has opened. */
    package: async (id: string, method: string, ...args: unknown[]) => {
      mustBeOpen(wc, id);
      const api = packageApi(id) as unknown as Record<string, (...a: unknown[]) => Promise<unknown>>;
      if (method === "saves") return saving.get(id)!.count;
      if (!Object.hasOwn(api, method)) throw new Error(`unknown package method ${method}`);
      // What a job writes after it was started is news to the page.
      const own = method === "pkg" ? args[0] !== "GET" && !/^\/(jobs|automation)\b/.test(String(args[1])) : SAVES.has(method);
      if (!own) return api[method](...args);
      const s = saving.get(id)!;
      s.running++;
      try {
        return await api[method](...args);
      } finally {
        s.running--;
        s.count++;
        s.ended = Date.now();
      }
    },
  };
}

export type Api = ReturnType<typeof makeApi>;


/** A CLI's own login, in a visible terminal: these are browser OAuth flows that may ask for a code back. */
const LOGINS: Record<string, { label: string; args: string[] }> = {
  claude: { label: "Claude Code", args: ["auth", "login"] },
  codex: { label: "Codex", args: ["login"] },
  agy: { label: "Antigravity", args: ["login"] },
};
function cliLogin(cli: string): string {
  const login = Object.hasOwn(LOGINS, cli) ? LOGINS[cli] : undefined;
  if (!login) throw new Error(`No login is known for ${cli}.`);
  const exe = which(cli);
  if (!exe) throw new Error(`${login.label} isn't installed, or not on the PATH.`);
  if (!openInTerminal([exe, ...login.args], os.homedir())) {
    throw new Error(`No terminal app was found to run the login in. Run “${cli} ${login.args.join(" ")}” in a terminal, then refresh the model list.`);
  }
  return `${login.label}'s login opened in a terminal window. Finish it there, then refresh the model list.`;
}

