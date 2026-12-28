// The UI runs in a sandboxed window; every call goes to the main process (src/main/api.ts) through the preload's
// bridge. Errors keep the backend's problem details (code, detail, extra members) so callers can react to specific
// problems.
import type {
  AcquirePreview, AcquireResult, AttemptsView, AttestationCreate, DependencyInstallScope, DescriptiveRequest, DescriptiveView, DiscoveryReport, EntrypointSpec, ExtractionArchiveInfo, ExtractionRun, ExtractionSnapshot, ExtractionSnapshotRef, ExtractionSnapshotSummary, FigureAttestation,
  GithubPilot, InterpretationPrompt, InterpretationRequest, InterpretationView, OriginalCodeSpec, PackageSummary, Check, NewPaper, Paper, PaperExtraction, PackageVerdict, PortApproval, PromptPreview, RepairApproval, RepairPatch, RepairsFile, ResultsSchema, RevisionChange, RunIsolationStatus,
  BaselineDiff, HistoryEvent, HistoryList, PackageProvenance, UpstreamSnapshotStatus, ZenodoDeposit,
} from "./types";

/** Docling (PDF → sections and tables): usable now, and the app's own install of it (src/main/docling.ts). */
export interface DoclingStatus {
  /** the version of a `docling` command on the PATH that is older than minVersion, so it isn't used */
  oldCommand: string | null;
  minVersion: string;
  /** the backend configuration sets the Docling command itself */
  configured: boolean;
  available: boolean; canInstall: boolean; installed: boolean; running: boolean;
  stepNo: number; steps: number; step: string | null; line: string | null; elapsed: number; stepElapsed: number; error: string | null;
}

export interface Problem { status: number; code: string; title?: string; detail?: string; [k: string]: unknown }

export class ApiError extends Error {
  /** `html`: a richer explanation for the error pop-up than the plain message; it replaces the problem's own details,
   *  which it should say in words. */
  constructor(message: string, public problem?: Problem, public html?: string) {
    super(message);
  }
  get code() {
    return this.problem?.code;
  }
}

/** Codes meaning the backend can't be used at all (see main/service.ts); the window shows one banner for them. */
export const BACKEND_DOWN = new Set(["backend_start_failed", "backend_unreachable", "backend_timeout"]);
export const isBackendDown = (e: unknown) => e instanceof ApiError && BACKEND_DOWN.has(e.code ?? "");

interface Bridge {
  call(method: string, args: unknown[]): Promise<{ ok?: unknown; err?: string; problem?: Problem }>;
  onFilesChanged(fn: (paths: string[] | null) => void): void;
  pathForFile(file: File): string | null;
}
const bridge = (window as unknown as { reprocrowd: Bridge }).reprocrowd;

interface Reply<T> { status: number; etag: string | null; location: string | null; total: number | null; type?: string | null; data: T }

async function call<T>(method: string, ...args: unknown[]): Promise<T> {
  const r = await bridge.call(method, args);
  if (r.err === undefined) return r.ok as T;
  const error = new ApiError(r.err, r.problem);
  if (isBackendDown(error)) window.dispatchEvent(new CustomEvent("reprocrowd-backend-down", { detail: { code: error.code, message: error.message } }));
  throw error;
}

type Query = Record<string, string | number | boolean>;
const data = async <T>(p: Promise<Reply<T>>) => (await p).data;

export interface Info { key: string; title: string; doi: string; folder: string; apiUrl: string }
export interface Creator { name: string; orcid: string; affiliation: string }
export interface BackendStatus {
  state: "stopped" | "starting" | "running" | "failed";
  url: string | null;
  command: string | null;
  kind: "custom" | "bundled" | "development" | null;
  pid: number | null;
  message: string | null;
  configFile: string;
  userConfigFile: string;
}
export interface LlmModel { cli: "claude" | "opencode" | "codex" | "t3" | "agy"; provider: string; id: string; name: string }
/** Model availability belongs to a CLI, independently of its output parser. Never auto-route. */
/** The CLI a command runs, by the executable's name (no promise about wrappers). */
export function cliOf(argv: string[] | undefined): string {
  const executable = (argv?.[0] ?? "").replaceAll("\\", "/").split("/").pop()!.replace(/\.(exe|cmd|bat|ps1)$/i, "");
  return executable === "t3code" ? "t3" : executable;
}
export function modelCompatible(model: LlmModel | undefined, argv: string[] | undefined): boolean {
  return !!model && cliOf(argv) === model.cli;
}
export const CLI_LABELS: Record<string, string> = { claude: "Claude Code", codex: "Codex", opencode: "OpenCode", t3: "T3 Code", agy: "Antigravity" };

/** installed: the supported CLIs found on PATH (absent from an older main process). */
export interface LlmModels { available: LlmModel[]; claudeNeedsLogin: boolean; needsLogin: LlmModel["cli"][]; installed?: LlmModel["cli"][]; loginUnknown?: LlmModel["cli"][] }
/** The model as its CLI takes it: Claude Code, Codex and Antigravity models are listed as `claude/<name>`, `codex/<slug>`
 * and `agy/<id>` (each its own family), but their --model/-m takes the bare name; OpenCode's ids (`provider/model`) are
 * used as they are. */
export const cliModel = (id: string) => id.replace(/^(claude|codex|agy)\//, "");
/** The first entry of a per-run model picker: the profile's own model, or, when the profile names none, a prompt to
 * choose one. Runs never fall back on a CLI's default model (the backend refuses them: model_missing). The text is
 * escaped here, so callers can insert it as it is. */
export const profileModelOption = (model: string | undefined) => {
  const text = model ? `profile's model (${cliModel(model)})` : "choose a model (the profile names none)";
  return `<option value="">${text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")}</option>`;
};
export interface Config {
  packagesRoot: string;
  editorCmd: string;
  zenodo: { sandbox: boolean; community: string; creator: Creator };
  github: { repo: string };
  backendCmd: string;
  checkUpdates: boolean;
  autoUpdate: boolean;
  theme: "system" | "light" | "dark";
  warnVoidPureAi: boolean;
  tokens: { zenodo: boolean; sandbox: boolean };
  /** The GitHub CLI, whose login submits pilots: logged in, logged out, or not installed. */
  ghLogin: "ok" | "logged-out" | "missing";
  secretStorage: "secure" | "weak" | "none";
  backend: BackendStatus;
  backendConfig: string;
  defaultBackendConfig: string;
}
/** Per task: the profiles the app ships, an empty profile's values, and the output protocols the backend reads. */
export type ProfilePresets = Record<"llm" | "agent", { profiles: Record<string, ConfiguredProfile>; empty: Omit<ConfiguredProfile, "argv">; protocols: string[] }>;
export type BackendCheck = { ok: true; url: string; version: string } | { ok: false; url: string; code: string; message: string };
export type UpdateStatus =
  | { state: "idle"; current: string }
  | { state: "disabled"; current: string; reason: string }
  | { state: "checking"; current: string }
  | { state: "not-available"; current: string; note?: string }
  | { state: "available"; current: string; version: string; url: string }
  | { state: "downloading"; current: string; version: string; percent: number; url: string }
  | { state: "ready"; current: string; version: string; url: string }
  | { state: "manual"; current: string; version: string; url: string; howTo: string }
  | { state: "error"; current: string; message: string; detail?: string; url?: string; during?: "download" };
export interface UpdateInfo { mode: "auto" | "notify" | "off"; explain: string; status: UpdateStatus; pending: boolean; installOnQuit: boolean }
/** What the window's creation or opening of a package is doing: step `step` (1-based) of `steps`, for `elapsed` ms. */
export interface TextProgress { step: number; steps: number; label: string; elapsed: number; cancelling: boolean }
export interface JatsAvailability { doi: string; available: boolean; source: "Europe PMC" | "PLOS" | null; pmcid: string | null; url: string | null; title: string | null; reason: string | null }
export const JATS_ONLY = "Starting from a DOI requires JATS XML full text from Europe PMC or PLOS. If you have a copy of the paper, start from a local file instead.";
export interface Work { doi: string; title: string | null; authors: string[]; year: number | null; venue: string | null; license: string | null; open_access: boolean | null }
export interface ZenodoRecord { id: number | string | null; doi: string | null; title: string | null; creators: string[]; published: string | null; url: string }
export interface ZenodoAccount { sandbox: boolean; hasToken: boolean; creator: Creator; community: string }
export interface WorkCandidate { doi: string; title: string | null; year: number | null; authors: string[]; venue: string | null; score: number }
export interface DoiCheck {
  status: "match" | "uncertain" | "mismatch" | "unavailable";
  doi: string; doi_in_file: "same" | "other" | "none"; other_doi: string | null;
  title_found: boolean; authors_found: number; authors_checked: number; fulltexts: string[];
}
export interface PaperSource { title: string; authors: string[]; year: number | null; venue: string | null; url: string | null; version: string }
/** For a paper from a local file: the declaration publishing needs (#131), and the file's check against its DOI (#76). */
export interface PaperSharing {
  results_permission: true; fulltexts: Record<string, string>; doi: string | null; check: DoiCheck | null; mismatch_confirmed: boolean; source: PaperSource | null;
  version: string | null; declared_at: string;
}
export interface PaperSharingStatus {
  required: boolean; fulltexts: string[]; doi: string | null; metadata: boolean; check: DoiCheck | null;
  declaration: PaperSharing | null;
  current: boolean; stale_reason: string | null;
}
export interface DepositPreview {
  metadata: Record<string, any>;
  contents: {
    groups: Record<string, { description: string; resources: string[]; bytes: number }>; paper_license: string | null; default_exclude: string[];
    /** Every file of the package; group null: always uploaded. flags: why it may not belong in a public record. */
    files: { path: string; bytes: number; group: string | null; flags: string[]; checked: boolean }[];
    /** The upload when the inputs are left out: a copy built with the ZIP (its own file list, report, licences and excluded-files.json). */
    files_without_inputs: { path: string; bytes: number; group: string | null; flags: string[]; checked: boolean }[] | null;
    /** What that copy still says about the inputs. */
    retained_without_inputs: string | null;
    /** Why an upload without the inputs would be refused (a repair patch that names no source for the originals), or null. */
    unusable_without_inputs: string | null;
  };
  exclude: string[];
  /** The responsible submitter (the first creator) if their ORCID iD is valid; else why the draft can't be published yet. */
  submitter: { name: string; orcid: string; identity: "supplied" } | null;
  submitter_problem: string | null;
}
/** A pilot issue for a paper in the pilots repository (anyone's reproduction of it). */
export interface PilotRecord {
  number: number; title: string; url: string; state: string | null; author: string | null; created_at: string | null;
  reproduction_id: string; runs: number; latest_version: number | null; latest_date: string | null; latest_summary: string | null; synthetic: boolean;
}
export interface PilotAccount { repo: string; hasToken: boolean }
export interface GithubCheck { repo: string; url: string | null; login: string; private: boolean | null; can_submit: boolean; files_in: string }
export interface PilotPreview {
  repo: string; reproduction_id: string; run_key: string; tag: string; issue_title: string; summary: string;
  assets: { name: string; bytes: number | null; sha256: string | null }[]; exclude: string[]; excluded: string[];
  licenses: Record<string, string>; existing: GithubPilot | null;
}
export type LibraryEntry = PackageSummary & { paper_path?: string; missing: boolean; example?: boolean };

/** A file the user picked or dropped: by path (the backend runs on this computer), or its bytes if it has none. */
async function fileArg(file: File) {
  const path = bridge.pathForFile(file);
  return path ? { name: file.name, path } : { name: file.name, data: new Uint8Array(await file.arrayBuffer()) };
}

/** Requests to one package, which the page has opened (host.openPackage): `sub` is below /v1/packages/{id}, like
 * "/targets" or ":sync". */
export function forPackage(id: string) {
  const on = <T>(method: string, ...args: unknown[]) => call<T>("package", id, method, ...args);
  const pkg = {
    id,
    get: <T>(sub: string, query?: Query) => data(on<Reply<T>>("pkg", "GET", sub, undefined, query)),
    post: <T>(sub: string, body: unknown = {}) => data(on<Reply<T>>("pkg", "POST", sub, body)),
    put: <T>(sub: string, body: unknown = {}) => on<Reply<T>>("pkg", "PUT", sub, body),
    patch: <T>(sub: string, body: unknown) => data(on<Reply<T>>("pkg", "PATCH", sub, body)),
    del: (sub: string) => on<Reply<null>>("pkg", "DELETE", sub),
    bytes: (sub: string) => on<ArrayBuffer>("pkgBytes", sub),
    /** The bytes with the media type the backend serves them as (null if it sent none). */
    file: (sub: string) => on<{ data: ArrayBuffer; type: string | null }>("pkgFile", sub),
    text: (sub: string) => on<string>("pkgText", sub),
    upload: async <T>(kind: "inputs", file: File, fields: Record<string, string | boolean | undefined> = {}) => on<T>("upload", kind, await fileArg(file), fields),
    /** Scan a full text for data/code repository links (Zenodo, GitHub, GitLab, OSF, Figshare) and fetch them as inputs. */
    acquire: (opts: { fulltext?: string; role?: string; note?: string; unpack?: boolean; repos?: string[]; selected?: string[]; commits?: Record<string, string> } = {}) => pkg.post<AcquireResult>("/acquire", opts),
    /** What an acquire would download: the files with their sizes and the total, without downloading anything. */
    acquirePreview: (opts: { fulltext?: string; repos?: string[] } = {}) => pkg.post<AcquirePreview>("/acquire:preview", opts),
    discoverOriginalCode: () => pkg.post<DiscoveryReport>("/original-code:discover"),
    getProvenance: () => pkg.get<PackageProvenance>("/provenance"),
    getProvenanceDiff: () => pkg.get<BaselineDiff>("/provenance/diff"),
    restorePureAiBaseline: () => pkg.post<PackageProvenance>("/provenance:restore-baseline"),
    getHistory: (query?: { component?: HistoryEvent["component"]; since_seq?: number; limit?: number }) => pkg.get<HistoryList>("/history", query),
    originalCode: () => pkg.get<OriginalCodeSpec>("/original-code").catch((e) => {
      if (e instanceof ApiError && e.code === "not_found") return undefined;
      throw e;
    }),
    saveOriginalCode: (spec: OriginalCodeSpec) => data(pkg.put<OriginalCodeSpec>("/original-code", spec)),
    approvePort: (id: string, approval: PortApproval) => pkg.post<EntrypointSpec>(`/original-code/ports/${encodeURIComponent(id)}:approve`, approval),
    /** Accept (declare) or dismiss one of the assistant's suggested blockers, as reviewed in this configuration. */
    decideSuggestedBlocker: (index: number, decision: { action: "accept"; expected_spec_sha256: string; accepted_by: string } | { action: "dismiss"; expected_spec_sha256: string }) => {
      const { action, ...body } = decision;
      return pkg.post<OriginalCodeSpec>(`/original-code/suggested-blockers/${index}:${action}`, body);
    },
    freezeTargets: () => pkg.post<ResultsSchema>("/targets:freeze"),
    repairs: () => pkg.get<RepairsFile>("/repairs"),
    approveRepair: (id: string, approval: RepairApproval) => pkg.post<RepairPatch>(`/repairs/${encodeURIComponent(id)}:approve`, approval),
    rejectRepair: (id: string) => pkg.post<RepairPatch>(`/repairs/${encodeURIComponent(id)}:reject`),
    verdict: () => pkg.get<PackageVerdict>("/verdict"),
    attestFigure: (id: string, attestation: AttestationCreate) => data(pkg.put<FigureAttestation>(`/figures/${encodeURIComponent(id)}/attestation`, attestation)),
    interpretation: () => pkg.get<InterpretationView>("/interpretation").catch((e) => {
      if (e instanceof ApiError && e.code === "not_found") return undefined;
      throw e;
    }),
    interpretationPrompt: () => pkg.get<InterpretationPrompt>("/interpretation/prompt"),
    previewInterpretation: (req: InterpretationRequest = {}) => pkg.post<PromptPreview>("/interpretation:preview", req),
    runInterpretation: (req: InterpretationRequest = {}) => data(pkg.put<InterpretationView>("/interpretation", req)),
    deleteInterpretation: () => pkg.del("/interpretation"),
    descriptive: () => pkg.get<DescriptiveView>("/descriptive").catch((e) => {
      if (e instanceof ApiError && e.code === "not_found") return undefined;
      throw e;
    }),
    previewDescriptive: (req: DescriptiveRequest = {}) => pkg.post<PromptPreview>("/descriptive:preview", req),
    runDescriptive: (req: DescriptiveRequest = {}) => data(pkg.put<DescriptiveView>("/descriptive", req)),
    deleteDescriptive: () => pkg.del("/descriptive"),
    /** Track B: the blinded first attempt and the informed revisions. */
    attempts: () => pkg.get<AttemptsView>("/attempts"),
    openRevision: (rationale: string, changes: RevisionChange[]) => pkg.post("/attempts", { rationale, changes }),
    setRationale: (attempt: number, rationale: string, changes: RevisionChange[]) => pkg.put(`/attempts/${attempt}/rationale`, { rationale, changes }),
    /** Extraction stage snapshots and standalone archive export. */
    listSnapshots: () => pkg.get<ExtractionSnapshotSummary[]>("/extraction/snapshots"),
    takeSnapshot: (force = false) => data(on<Reply<ExtractionSnapshot>>("pkg", "POST", "/extraction/snapshots", {}, { force })),
    applySnapshot: (body: { source_package: string; number: number; overwrite?: boolean }) => pkg.post<ExtractionSnapshotRef>("/extraction/snapshots:apply", body),
    upstreamExtraction: () => pkg.get<UpstreamSnapshotStatus>("/extraction/upstream"),
    snapshotRef: () => pkg.get<ExtractionSnapshotRef | null>("/extraction/snapshot-ref"),
    exportExtractionArchive: (includePlan = false) => data(on<Reply<ExtractionArchiveInfo>>("pkg", "PUT", "/extraction-archive", {}, { include_plan: includePlan })),
    // its folder, the window's settings for it, and publishing it
    info: () => on<Info>("info"),
    connect: () => on<PackageSummary & { metadata_error?: string; text_notes?: string[]; jats: string }>("connect"),
    addFiles: <T>(kind: "inputs", directory = false) => on<T[]>("addFiles", kind, directory),
    openInEditor: () => on<string>("openInEditor"),
    reveal: (rel = "") => on<void>("reveal", rel),
    /** How often this window has saved something in the package: what was loaded at another count may be out of date. */
    saves: () => on<number>("saves"),
    loadState: () => on<any>("loadState"),
    saveState: (state: unknown) => on<void>("saveState", state),
    depositPreview: (opts: { note: string; exclude?: string[] }) => on<DepositPreview>("depositPreview", opts),
    deposit: (opts: { note: string; exclude?: string[]; publish: boolean }) => on<ZenodoDeposit>("deposit", opts),
    depositAction: (id: string, action: "refresh" | "publish" | "discard") => on<ZenodoDeposit>("depositAction", id, action),
    openDeposit: (id: string) => on<void>("openDeposit", id),
    pilotPreview: (opts: { note: string; exclude?: string[] }) => on<PilotPreview>("pilotPreview", opts),
    pilotSubmit: (opts: { note: string; exclude?: string[] }) => on<GithubPilot>("pilotSubmit", opts),
  };
  return pkg;
}
export type Pkg = ReturnType<typeof forPackage>;

export const host = {
  // library
  appInfo: () => call<{ version: string; platform: string; backend: BackendStatus }>("appInfo"),
  logWindowError: (text: string) => call<void>("logWindowError", text),
  activityLog: (lines = 200) => call<string>("activityLog", lines),
  revealLog: () => call<void>("revealLog"),
  reportIssue: (summary: string, details: string) => call<{ shortened: boolean }>("reportIssue", summary, details),
  checkForUpdates: () => call<UpdateStatus>("checkForUpdates"),
  updateInfo: () => call<UpdateInfo>("updateInfo"),
  downloadUpdate: () => call<UpdateStatus>("downloadUpdate"),
  installUpdate: () => call<void>("installUpdate"),
  createPaper: (opts: NewPaper) => call<{ folder: string; notes: string[] }>("createPaper", opts),
  paper: (folder: string) => call<Paper>("paper", folder),
  /** Follow the open folder. On focus check state ([]) or reload fully (null) if watching failed at any point. */
  watch: async (of: { paper: string } | { package: string }, changed: (paths: string[] | null) => void) => {
    let reliable = true;
    bridge.onFilesChanged((paths) => {
      if (paths === null) reliable = false;
      changed(paths);
    });
    if (!await call<boolean>("watch", of).catch(() => false)) reliable = false;
    window.addEventListener("focus", () => changed(reliable ? [] : null));
  },
  paperExtraction: (folder: string) => call<PaperExtraction>("paperExtraction", folder),
  runPaperExtraction: (folder: string, opts: Record<string, unknown> = {}) => call<ExtractionRun>("runPaperExtraction", folder, opts),
  cancelPaperExtraction: (folder: string) => call<{ cancelled: boolean }>("cancelPaperExtraction", folder),
  takePaperSnapshot: (folder: string, force = false) => call<ExtractionSnapshot>("takePaperSnapshot", folder, force),
  selectChecks: (folder: string, checks: Check[]) => call<Paper>("selectChecks", folder, checks),
  paperInputs: (folder: string, role: "code" | "data", directory: boolean) => call<string[]>("paperInputs", folder, role, directory),
  listPackages: () => call<LibraryEntry[]>("listPackages"),
  listExamples: () => call<{ id: string; name: string; description?: string; source?: string }[]>("listExamples"),
  openExample: (id: string) => call<string>("openExample", id),
  packageDeposits: (id: string) => call<ZenodoDeposit[]>("packageDeposits", id),
  packageMetadata: (id: string) => call<Record<string, any>>("packageMetadata", id),
  lookupDoi: (doi: string) => call<Work>("lookupDoi", doi),
  searchWorks: (opts: { title: string; year?: number; author?: string }) => call<WorkCandidate[]>("searchWorks", opts),
  zenodoRecords: (doi: string) => call<ZenodoRecord[]>("zenodoRecords", doi),
  pilotRecords: (doi: string) => call<PilotRecord[]>("pilotRecords", doi),
  suggestFolder: (name: string, beside?: string) => call<string>("suggestFolder", name, beside),
  chooseFolder: (defaultPath?: string) => call<string | null>("chooseFolder", defaultPath),
  jatsAvailability: (doi: string) => call<JatsAvailability>("jatsAvailability", doi),
  detectDoi: (filePath: string) => call<{ doi: string | null; source: "pdf_metadata" | "text" | null }>("detectDoi", filePath),
  doclingStatus: () => call<DoclingStatus>("doclingStatus"),
  installDocling: () => call<void>("installDocling"),
  cancelDoclingInstall: () => call<void>("cancelDoclingInstall"),
  textProgress: () => call<TextProgress | null>("textProgress"),
  cancelText: () => call<void>("cancelText"),
  chooseFile: () => call<string | null>("chooseFile"),
  adoptFolder: () => call<string | { paper: string } | null>("adoptFolder"),
  removePackage: (id: string) => call<void>("removePackage", id),
  revealPackage: (id: string) => call<void>("revealPackage", id),
  /** Let this page work with a package: see forPackage. */
  openPackage: (id: string) => call<void>("openPackage", id),
  openLibrary: () => call<void>("openLibrary"),
  openUrl: (url: string) => call<void>("openUrl", url),
  // settings and backend
  getConfig: () => call<Config>("getConfig"),
  getSetup: () => call<{ sandbox: boolean; hasName: boolean; name?: string; hasToken: boolean; warnVoidPureAi?: boolean }>("getSetup"),
  getTheme: () => call<Config["theme"]>("getTheme"),
    confirmSettings: (patch: { editorCmd?: string; backendCmd?: string }, backendConfig?: string) => call<void>("confirmSettings", patch, backendConfig),
    setConfig: (patch: { packagesRoot?: string; editorCmd?: string; backendCmd?: string; checkUpdates?: boolean; autoUpdate?: boolean; theme?: Config["theme"]; warnVoidPureAi?: boolean; zenodo?: { sandbox?: boolean; community?: string; creator?: Partial<Creator> }; github?: { repo?: string } }) => call<void>("setConfig", patch),
    llmModels: (refresh?: boolean) => call<LlmModels>("llmModels", refresh),
    claudeLogin: () => call<string>("claudeLogin"),
    cliLogin: (cli: string) => call<string>("cliLogin", cli),
  setZenodoToken: (server: "zenodo" | "sandbox", token: string | null) => call<void>("setZenodoToken", server, token),
  verifyZenodoToken: (sandbox: boolean, token?: string) => call<{ ok: boolean; url: string; sandbox: boolean }>("verifyZenodoToken", sandbox, token),
  profilePresets: () => call<ProfilePresets>("profilePresets"),
  profileConfig: () => call<Record<"llm" | "agent", Record<string, ConfiguredProfile>>>("profileConfig"),
  saveProfile: (kind: "llm" | "agent", name: string, profile: ConfiguredProfile) => call<string>("saveProfile", kind, name, profile),
  runIsolation: () => host.service<RunIsolationStatus>("/v1/run-isolation"),
  saveSandboxEnforcement: (enforce: boolean) => call<string>("saveSandboxEnforcement", enforce),
  saveDependencyInstallScope: (scope: DependencyInstallScope) => call<string>("saveDependencyInstallScope", scope),
  /** Make a profile the default for text parsing (llm) or code generation (agent); restarts the backend. */
  setDefaultProfile: (kind: "llm" | "agent", name: string) => call<void>("setDefaultProfile", kind, name),
  runningJobs: () => call<unknown[]>("runningJobs"),
  commandFound: (command: string) => call<boolean>("commandFound", command),
  checkGithubToken: (repo?: string) => call<GithubCheck>("checkGithubToken", repo),
  githubLogin: () => call<string>("githubLogin"),
  saveBackendConfig: (text: string) => call<void>("saveBackendConfig", text),
  backendStatus: () => call<BackendStatus>("backendStatus"),
  backendLog: () => call<string>("backendLog"),
  restartBackend: () => call<BackendStatus>("restartBackend"),
  checkBackend: () => call<BackendCheck>("checkBackend"),
  service: <T>(path: string, query?: Record<string, string>) => call<T>("service", path, query),
  // Zenodo
  zenodoAccount: () => call<ZenodoAccount>("zenodoAccount"),
  zenodoStatus: () => call<{ url: string; sandbox: boolean; reachable: boolean; error: string | null }>("zenodoStatus"),
  // GitHub pilots
  pilotAccount: () => call<PilotAccount>("pilotAccount"),
};

/** OpenAlex stores abstracts as an inverted index { word: [positions] }. */
export function reconstructAbstract(inv: Record<string, number[]> | null | undefined): string {
  if (!inv) return "";
  const words: string[] = [];
  for (const [w, ps] of Object.entries(inv)) for (const p of ps) words[p] = w;
  return words.filter((w) => w !== undefined).join(" ");
}


export interface ConfiguredProfile {
  argv: string[]; model: string; effort: string; timeout_s: number;
  output?: string; events?: string; tools?: string[]; exec_tools?: string[];
  read_files_argv?: string[]; json_schema_argv?: string[];
  no_exec_argv?: string[]; no_exec_env?: Record<string, string>; env_pass?: string[];
}

/** How an agent profile honours "don't run the analysis", derived like the backend (providers.exec_restriction). */
export function execRestriction(p: ConfiguredProfile): "tool_allowlist" | "cli_settings" | "unsupported" {
  if ((p.no_exec_argv ?? []).length || Object.keys(p.no_exec_env ?? {}).length) return "cli_settings";
  return p.argv.some((a) => a.includes("{tools}")) && (p.tools ?? []).length && (p.exec_tools ?? []).length ? "tool_allowlist" : "unsupported";
}
export const RESTRICTION_LABELS: Record<string, string> = {
  tool_allowlist: "partial: CLI tool allowlist; commands it treats as read-only (ls, cat) may still run",
  cli_settings: "CLI settings that remove its command tools (not an OS sandbox)",
  unsupported: "none: this profile cannot run editing-only",
};
