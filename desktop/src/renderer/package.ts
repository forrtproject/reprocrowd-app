// Package workflow view inside the unified editorial shell (#pkg=<id>).
// Renders the Paper-First header (with sticky mini-header), continuous vertical notebook (#nb-stages),
// and paper-scoped sidebar (← Home, optional ← Paper, stage outline only — no repeated title, no mode toggle).
import { ApiError, host, Info, isBackendDown, pkg } from "./api";
import { backendProblem, TITLES } from "./backend";
import { reportProblem, summarise } from "./errors";
import { startOver } from "./library";
import { libraryGroupKey } from "./library-list";
import { bindPaperHeader, extractMetaFields, paperHeaderHtml, type PaperHeaderInfo } from "./paper-header";
import { mountProviders } from "./profiles";
import { withProgress } from "./progress";
import { reportPreview } from "./repro/report";
import { isExtractionView, Wizard } from "./repro/wizard";
import { BACKEND_CONFIG_SAVED, settingsDialog } from "./settings";
import { mountShell } from "./shell";
import { startUpdateBanner, syncSandboxRibbon } from "./shell-chrome";
import { loadUiState, UiState } from "./state";
import type { ArchiveInfo, Document, PackageProvenance, PackageSummary, PackageVersion, Resource } from "./types";
import { confirmDialog, esc, showError, when } from "./util";

const params = new URLSearchParams(location.hash.slice(1));
const paper = params.get("paper");

let info: Info;
let summary: (PackageSummary & { jats?: string; example?: boolean }) | undefined;
let meta: any = null;
let state: UiState = loadUiState(null);
let restoring = true;
let leaving = false;
let reloading = false;
let currentProvenance: PackageProvenance | null = null;
let disposeHeader: (() => void) | null = null;
const docs = new Map<string, { hash: string; doc: Document }>();

const openPackageHash = async (pkgId: string) => {
  if (!restoring) await host.saveState(state).catch(() => {});
  leaving = true;
  location.hash = `pkg=${encodeURIComponent(pkgId)}`;
  location.reload();
};
const openPaperHash = async (paperFolder: string) => {
  if (!restoring) await host.saveState(state).catch(() => {});
  leaving = true;
  location.hash = new URLSearchParams({ paper: paperFolder }).toString();
  location.reload();
};
const goHome = async () => {
  if (!restoring) await host.saveState(state).catch(() => {});
  leaving = true;
  await host.openLibrary().catch(() => {});
  location.hash = "";
  location.reload();
};
const goPaper = async () => {
  if (!paper) return;
  if (!restoring) await host.saveState(state).catch(() => {});
  leaving = true;
  await host.openLibrary().catch(() => {});
  openPaperHash(paper);
};

const shell = mountShell({
  onHome: () => void goHome(),
  onOpenPaper: (p) => void openPaperHash(p),
  onOpenPackage: (p) => void openPackageHash(p),
  onOpenFolder: async () => {
    try {
      const item = await host.adoptFolder();
      if (typeof item === "string") await openPackageHash(item);
      else if (item) await openPaperHash(item.paper);
    } catch (e) {
      showError("Opening the folder", e);
    }
  },
  onOpenExample: async () => {
    try {
      const examples = await host.listExamples().catch(() => []);
      if (!examples.length) return showError("Opening the example", "No bundled examples are available.");
      await openPackageHash(await host.openExample(examples[0].id));
    } catch (e) {
      showError("Opening the example", e);
    }
  },
  onRevealPackage: (pkgId) => {
    void host.revealPackage(pkgId).catch((e) => showError("Showing the folder", e));
  },
  onRemoveGroup: async (members) => {
    const ok = await confirmDialog(
      "Remove from the list",
      "<p>This project and its linked workspaces leave the list. Files stay on disk.</p>",
      "Remove",
    );
    if (!ok) return;
    for (const item of members) await host.removePackage(item.id).catch((e) => showError("Removing the package", e));
    void goHome();
  },
  onConfigChanged: (reconnect, source) => {
    if (reconnect || source === "llm") return void saveAndReload();
    void syncSandboxRibbon(shell.ribbon);
    void shell.sidebar.refreshAccount();
    if (summary?.track === "original_code" && (!summary.version || summary.version.access === "writable")) void wizard.render();
  },
});

void syncSandboxRibbon(shell.ribbon);
startUpdateBanner(shell.updateBanner);

// Build notebook skeleton inside shell.thread: Paper-First header, subtle status line, vertical stages.
shell.thread.innerHTML = `
  <div id="pkg-header"></div>
  <div id="pkg-providers"></div>
  <p id="status" class="nb-status sm" role="status" hidden></p>
  <div id="nb-stages" class="nb-stages"></div>`;

const pkgHeaderEl = shell.thread.querySelector<HTMLElement>("#pkg-header")!;
const statusEl = shell.thread.querySelector<HTMLElement>("#status")!;
const stagesEl = shell.thread.querySelector<HTMLElement>("#nb-stages")!;

function status(msg: string, kind: "info" | "error" = "info") {
  statusEl.textContent = msg;
  statusEl.className = `nb-status sm ${kind}`;
  statusEl.hidden = !msg;
}

let saveTimer: number | undefined;
function save() {
  if (restoring) return;
  clearTimeout(saveTimer);
  saveTimer = window.setTimeout(() => host.saveState(state).catch(() => {}), 400);
}

async function loadDoc(name: string): Promise<Document> {
  const res = (await pkg.get<Resource[]>("/extractions")).find((x) => x.name === name);
  if (!res) throw new Error(`no extraction ${name}`);
  const hit = docs.get(name);
  if (hit?.hash === res.hash) return hit.doc;
  const doc = await pkg.get<Document>(`/extractions/${encodeURIComponent(name)}`);
  docs.set(name, { hash: res.hash, doc });
  return doc;
}

function renderHeader() {
  if (!info) return;
  disposeHeader?.();
  const title = meta?.title || summary?.title || (paper && paper.split(/[\\/]/).pop()) || info.title;
  info.title = title;
  document.title = `ReproCrowd — ${title}`;
  shell.mobileTitle.textContent = title;
  shell.mobileStatus.textContent = currentProvenance?.mode === "pure_ai" ? "Pure AI" : currentProvenance?.mode === "edited_ai" ? "Edited AI" : "";

  const metaFields = extractMetaFields(meta);
  const doi = metaFields.doi ?? summary?.identifiers?.doi ?? (summary?.identifier?.scheme === "doi" ? summary.identifier.value : null) ?? info.doi ?? null;
  const extractionView = summary ? isExtractionView(summary.track, params) : false;
  const assessment = !extractionView && summary?.track === "original_code" && params.get("check") === "descriptive";
  const trackLabelChip = summary?.example
    ? `<span class="tag" title="This is a bundled example reproduction">Example</span>`
    : "";
  const extraLabel = extractionView
    ? `<span class="tag">Extraction</span>`
    : paper && summary
      ? `<span class="tag">${assessment ? "Descriptive" : summary.track === "original_code" ? "Computational" : "Recreation"}</span>`
      : "";

  const headerInfo: PaperHeaderInfo = {
    title,
    authors: metaFields.authors,
    year: metaFields.year,
    venue: metaFields.venue,
    doi,
    openAccess: metaFields.openAccess,
    license: metaFields.license,
    path: summary?.path ?? null,
    revealPackageId: info.key,
    track: extractionView || (paper && summary) ? undefined : summary?.track,
    extraChipsHtml: `${extraLabel}${trackLabelChip}`.trim() || undefined,
    provenance: currentProvenance?.mode ?? null,
  };
  pkgHeaderEl.innerHTML = paperHeaderHtml(headerInfo);
  disposeHeader = bindPaperHeader(pkgHeaderEl, shell.main, shell.scroll, headerInfo);
}

const wizard = new Wizard({
  get state() {
    return state;
  },
  save,
  info: () => info,
  summary: () => summary!,
  refreshSummary: async () => {
    summary = { ...(await pkg.get<PackageSummary>("")), jats: summary?.jats, example: summary?.example };
    renderHeader();
  },
  refreshMetadata: async () => {
    const [freshSummary, freshInfo, freshMeta] = await Promise.all([
      pkg.get<PackageSummary>(""),
      host.info(),
      pkg.get<any>("/metadata").catch(() => null),
    ]);
    summary = { ...freshSummary, jats: summary?.jats, example: summary?.example };
    info = freshInfo;
    meta = freshMeta;
    renderHeader();
  },
  meta: () => meta,
  jats: () => summary?.jats ?? "",
  loadDoc,
  status,
  sidebar: shell.sidebar,
  stagesContainer: stagesEl,
  scrollContainer: shell.scroll,
  onProvenance: (prov) => {
    if (prov?.mode !== currentProvenance?.mode) {
      currentProvenance = prov;
      renderHeader();
    } else {
      currentProvenance = prov;
    }
  },
});

async function saveAndReload() {
  if (reloading) return;
  reloading = true;
  if (!restoring) await host.saveState(state).catch(() => {});
  leaving = true;
  location.reload();
}

window.addEventListener(BACKEND_CONFIG_SAVED, () => void saveAndReload());

// ---------- offline / version cards ----------

function offline(e: unknown) {
  status("");
  shell.offline.hidden = false;
  stagesEl.hidden = true;
  if (e instanceof ApiError && e.code === "jats_unavailable") {
    shell.offline.innerHTML = `<div class="offline-card"><h2>This article isn't supported</h2><p>${esc(e.message)}</p>
      <p class="hint">ReproCrowd works from the article's JATS XML, which Europe PMC provides for the open-access subset of PubMed Central, and PLOS for its own articles.</p>
      <div class="actions"><button class="primary" id="back-lib">← Home</button></div></div>`;
    shell.offline.querySelector("#back-lib")?.addEventListener("click", () => void goHome());
    return;
  }
  if (!isBackendDown(e)) {
    reportProblem("Opening the package", e);
    shell.offline.innerHTML = `<div class="offline-card"><h2>Couldn't open the package</h2><p>${esc(summarise(e))}</p><p class="hint">The banner at the top has the details.</p>
      <div class="actions"><button class="primary" id="retry">Retry</button><button id="back-lib">← Home</button></div></div>`;
    shell.offline.querySelector("#retry")?.addEventListener("click", () => location.reload());
    shell.offline.querySelector("#back-lib")?.addEventListener("click", () => void goHome());
    return;
  }
  shell.offline.innerHTML = `<div class="offline-card"><h2>The ReproCrowd backend isn't running</h2><div class="backend-problem"></div></div>`;
  backendProblem(shell.offline.querySelector(".backend-problem")!, () => location.reload());
}

const RECORD = "A reproduction is a record: it is never rewritten to fit a newer format. Its files stay exactly as they are.";
const START_OVER = `<button id="start-over" class="primary">Start a new reproduction of this paper</button>`;
const bindStartOver = (root: HTMLElement) =>
  root.querySelector("#start-over")?.addEventListener("click", () => startOver({ id: info.key, title: info.title, doi: info.doi, track: summary?.track }));

async function readOnlyView(v: PackageVersion) {
  status("");
  renderHeader();
  stagesEl.innerHTML = `<section class="ed-section read-only-card">
      <h2>Made with an older version of ReproCrowd <span class="badge version-badge">Read-only</span></h2>
      <p>${esc(v.message)}</p>
      <p class="hint">${esc(RECORD)}</p>
      <div class="actions">${START_OVER}<button id="ro-report" disabled>Show report file</button><button id="ro-zip" disabled>Show ZIP</button><button id="ro-folder">Show folder</button></div>
      <p class="small" id="ro-zip-note" role="status">Checking the ZIP…</p>
    </section>
    <iframe id="ro-preview" class="preview" sandbox="allow-popups" title="Report"></iframe>`;
  bindStartOver(stagesEl);
  const reveal = (what: string, rel?: string) => void host.reveal(rel).catch((e) => reportProblem(`Showing the ${what}`, e));
  const reportBtn = stagesEl.querySelector<HTMLButtonElement>("#ro-report")!;
  const zipBtn = stagesEl.querySelector<HTMLButtonElement>("#ro-zip")!;
  stagesEl.querySelector("#ro-folder")?.addEventListener("click", () => reveal("folder"));
  reportBtn.addEventListener("click", () => reveal("report", "report.html"));
  const note = (text: string) => {
    stagesEl.querySelector<HTMLIFrameElement>("#ro-preview")!.srcdoc = `<p style="font:15px 'Source Sans 3',system-ui;color:#6b7280;padding:2em">${esc(text)}</p>`;
  };
  const showReport = async () => {
    try {
      const html = await pkg.text("/report");
      stagesEl.querySelector<HTMLIFrameElement>("#ro-preview")!.srcdoc = await reportPreview(html, "it is in the package folder, under llm-calls");
      reportBtn.disabled = false;
    } catch (e) {
      if (e instanceof ApiError && e.code === "report_missing") return void note("No report was made for this reproduction.");
      note("The report couldn't be read.");
      reportProblem("Reading the report", e);
    }
  };
  const showZip = async () => {
    const line = stagesEl.querySelector<HTMLElement>("#ro-zip-note")!;
    try {
      const zip = await pkg.get<ArchiveInfo>("/archive/status");
      line.innerHTML = `ZIP: <code>${esc(zip.path)}</code>, as it was made ${esc(when(zip.created_at))}`;
      zipBtn.addEventListener("click", () => reveal("ZIP", zip.path));
      zipBtn.disabled = false;
    } catch (e) {
      if (e instanceof ApiError && e.code === "archive_missing") return void (line.textContent = "No ZIP was made of this reproduction, and none can be made while it is read-only.");
      if (!(e instanceof ApiError) || e.problem?.status !== 409) reportProblem("Checking the ZIP", e);
      line.textContent = `The ZIP in this package can't be shared as it is: ${(e as Error).message}`;
    }
  };
  await Promise.all([showReport(), showZip()]);
}

function versionCard(v: PackageVersion) {
  status("");
  shell.offline.hidden = false;
  stagesEl.hidden = true;
  const older = v.access !== "newer";
  const title = !older ? "Made with a newer version of ReproCrowd" : "Made with an older version of ReproCrowd";
  const hint = !older
    ? "Opening it here could lose what the newer version recorded, so it stays as it is."
    : `${RECORD} You can still look at them in its folder.`;
  shell.offline.innerHTML = `<div class="offline-card"><h2>${esc(title)}</h2><p>${esc(v.message)}</p><p class="hint">${esc(hint)}</p>
    <div class="actions">${older ? START_OVER : ""}<button class="${older ? "" : "primary"}" id="back-lib">← Home</button><button id="show-folder">Show folder</button></div></div>`;
  if (older) bindStartOver(shell.offline);
  shell.offline.querySelector("#back-lib")?.addEventListener("click", () => void goHome());
  shell.offline.querySelector("#show-folder")?.addEventListener("click", () => void host.reveal().catch((e) => reportProblem("Showing the folder", e)));
}

// ---------- losing the backend while working ----------

let bannerPoll: number | undefined;
window.addEventListener("reprocrowd-backend-down", (e) => {
  if (restoring || !shell.offline.hidden) return;
  const { code, message } = (e as CustomEvent).detail as { code: string; message: string };
  const el = shell.backendBanner;
  el.hidden = false;
  el.innerHTML = `<b>${esc(TITLES[code] ?? "Lost the connection to the ReproCrowd backend")}.</b> ${esc(message)}
    <span class="spacer"></span><span class="muted small">Reconnects automatically.</span><button id="banner-retry">Retry now</button><button id="banner-settings">Settings…</button>`;
  el.querySelector("#banner-retry")?.addEventListener("click", reconnect);
  el.querySelector("#banner-settings")?.addEventListener("click", () => settingsDialog(() => reconnect()));
  clearInterval(bannerPoll);
  bannerPoll = window.setInterval(reconnect, 5000);
});

async function reconnect() {
  const c = await host.checkBackend().catch(() => undefined);
  if (!c?.ok) return;
  clearInterval(bannerPoll);
  shell.backendBanner.hidden = true;
  status("Reconnected to the ReproCrowd backend");
  await wizard.render();
}

export async function start(id: string) {
  try {
    await host.openPackage(id);
    info = await host.info();
    document.title = `ReproCrowd — ${info.title}`;
    shell.mobileTitle.textContent = info.title;
    const resolvedGroupKey = paper ?? await host.listPackages()
      .then((all) => {
        const entry = all.find((e) => e.id === id);
        return entry ? libraryGroupKey(entry) : id;
      })
      .catch(() => id);
    shell.sidebar.setScope({
      groupKey: resolvedGroupKey,
      paperBackLabel: paper ? "Paper" : undefined,
      onPaperBack: paper ? () => void goPaper() : undefined,
      stages: [],
      onStageClick: (_sid, index) => void wizard.go(index),
    });

    state = loadUiState(await host.loadState().catch(() => null));
    stagesEl.innerHTML = `<div class="opening"><div class="opening-progress" hidden></div></div>`;
    summary = await withProgress(stagesEl.querySelector<HTMLElement>(".opening-progress")!, host.connect());
    const extractionView = isExtractionView(summary.track, params);
    const assessment = !extractionView && summary.track === "original_code" && params.get("check") === "descriptive";

    if (summary.version && summary.version.access !== "writable") {
      restoring = false;
      return summary.version.access === "read_only" ? await readOnlyView(summary.version) : versionCard(summary.version);
    }

    const problems = [...(summary.text_notes ?? []), ...(summary.metadata_error ? [`OpenAlex metadata: ${summary.metadata_error}`] : [])];
    status(problems.join(" "), problems.length ? "error" : "info");
    meta = await pkg.get<any>("/metadata").catch(() => null);
    currentProvenance = await pkg.get<PackageProvenance>("/provenance").catch(() => null);
    renderHeader();

    restoring = false;
    mountProviders(shell.thread.querySelector<HTMLElement>("#pkg-providers")!,
      extractionView ? ["extraction"] : assessment ? ["descriptive"] :
        summary.track === "original_code" ? ["extraction", "coding", "interpretation", "descriptive"] :
        ["extraction", "coding", "interpretation"], state.providers, async (providers) => {
        clearTimeout(saveTimer);
        await host.saveState({ ...state, providers });
        state.providers = providers;
        // Only the two coding stages capture the provider while drawing.
        if (wizard.step === (wizard.originalCode ? 3 : 4)) wizard.draw();
      });
    if (extractionView) {
      if (params.get("inputs")) state.step = 0;
      else state.step = Math.min(state.step, 1);
    } else {
      if (params.get("report")) state.step = 6;
      if (params.get("inputs")) state.step = 0;
    }
    if (params.has("report") || params.has("inputs")) {
      params.delete("inputs");
      params.delete("report");
      history.replaceState(null, "", "#" + params.toString());
    }
    await wizard.start(assessment, extractionView);
  } catch (e) {
    restoring = false;
    offline(e);
  }
}

window.addEventListener("beforeunload", () => {
  if (!restoring && !leaving) host.saveState(state).catch(() => {});
});
