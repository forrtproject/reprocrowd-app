// The package view: one paper's numbered workflow. The paper's text is its JATS XML, which the app retrieves; steps 2
// and 3 show it with the extracted items aligned next to it.
import { brandHtml } from "./brand";
import { ApiError, host, Info, isBackendDown, pkg } from "./api";
import { backendProblem, TITLES } from "./backend";
import { startOver } from "./library";
import { llmButton } from "./llm";
import { withProgress } from "./progress";
import { reportPreview } from "./repro/report";
import { isExtractionView, Wizard } from "./repro/wizard";
import { reportProblem, summarise } from "./errors";
import { BACKEND_CONFIG_SAVED, settingsDialog } from "./settings";
import { loadUiState, UiState } from "./state";
import type { ArchiveInfo, Document, PackageSummary, PackageVersion, Resource } from "./types";
import { $, esc, trackBadge, when } from "./util";

document.querySelector("#app")!.innerHTML = `
<header>
  ${brandHtml()}
  <button id="library-btn" class="ghost" title="All reproductions">← Library</button>
  <div class="package-heading"><span id="paper-title"></span><span id="package-track" hidden></span></div>
  <nav id="route" aria-label="Workflow steps"></nav>
  <button id="settings-btn" title="Settings">⚙ Settings</button>
</header>
<div id="banner" class="banner" hidden></div>
<div id="offline" class="offline" hidden></div>
<div id="rp-body"></div>
<footer id="rp-foot"><button id="rp-back" disabled>← Back</button><span id="status"></span><button id="rp-next" class="primary" disabled>Next →</button></footer>`;

// ---------- state ----------

const params = new URLSearchParams(location.hash.slice(1));
const paper = params.get("paper");
if (paper) {
  const button = document.createElement("button");
  button.textContent = "← Paper";
  button.id = "paper-btn";
  button.onclick = async () => {
    if (!restoring) await host.saveState(state).catch(() => {});
    leaving = true;
    await host.openLibrary();
    location.hash = new URLSearchParams({ paper }).toString();
    location.reload();
  };
  $("#library-btn").after(button);
}

let info: Info;
let summary: (PackageSummary & { jats?: string; example?: boolean }) | undefined;
let meta: any = null;
let state: UiState = loadUiState(null);
let restoring = true;
const docs = new Map<string, { hash: string; doc: Document }>();

function status(msg: string, kind: "info" | "error" = "info") {
  const el = $("#status");
  el.textContent = msg;
  el.className = kind;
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

// ---------- the numbered workflow ----------

const wizard = new Wizard({
  get state() {
    return state;
  },
  save,
  info: () => info,
  summary: () => summary!,
  refreshSummary: async () => {
    summary = { ...(await pkg.get<PackageSummary>("")), jats: summary?.jats };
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
    const title = meta?.title || info.title;
    $("#paper-title").textContent = title;
    document.title = `ReproCrowd — ${title}`;
  },
  meta: () => meta,
  jats: () => summary?.jats ?? "",
  loadDoc,
  status,
});

// Changed models or profiles: save the workflow first (beforeunload's save isn't awaited), then reload, so the steps'
// model pickers and profiles are read again.
let leaving = false;
let reloading = false;
async function saveAndReload() {
  if (reloading) return;
  reloading = true;
  if (!restoring) await host.saveState(state).catch(() => {});
  leaving = true;
  location.reload();
}
$("#settings-btn").before(llmButton("", () => void saveAndReload()).button);
$("#settings-btn").addEventListener("click", () => settingsDialog((reconnect) => {
  if (reconnect) return void saveAndReload();
  status("Settings saved");
  if (summary?.track === "original_code" && (!summary.version || summary.version.access === "writable")) void wizard.render();
}));
// A saved backend configuration may define other profiles, from any Settings link (header, report step, banner).
window.addEventListener(BACKEND_CONFIG_SAVED, () => void saveAndReload());
$("#library-btn").addEventListener("click", async () => {
  if (!restoring) await host.saveState(state).catch(() => {});
  leaving = true;
  await host.openLibrary().catch(() => {});
  location.hash = "";
  location.reload();
});

// ---------- start ----------

/** The package couldn't be opened: the backend can't be started, or the package has a problem. */
function offline(e: unknown) {
  status("");
  const el = $("#offline");
  el.hidden = false;
  $("#rp-body").hidden = true;
  $("#rp-foot").hidden = true;
  if (e instanceof ApiError && e.code === "jats_unavailable") {
    el.innerHTML = `<div class="offline-card"><h2>This article isn't supported</h2><p>${esc(e.message)}</p>
      <p class="hint">ReproCrowd works from the article's JATS XML, which Europe PMC provides for the open-access subset of PubMed Central, and PLOS for its own articles.</p>
      <div class="actions"><button class="primary" id="back-lib">← Library</button></div></div>`;
    $("#back-lib").addEventListener("click", () => $("#library-btn").click());
    return;
  }
  if (!isBackendDown(e)) {
    reportProblem("Opening the package", e);
    el.innerHTML = `<div class="offline-card"><h2>Couldn't open the package</h2><p>${esc(summarise(e))}</p><p class="hint">The banner at the top has the details.</p>
      <div class="actions"><button class="primary" id="retry">Retry</button><button id="back-lib">← Library</button></div></div>`;
    $("#retry").addEventListener("click", () => location.reload());
    $("#back-lib").addEventListener("click", () => $("#library-btn").click());
    return;
  }
  el.innerHTML = `<div class="offline-card"><h2>The ReproCrowd backend isn't running</h2><div class="backend-problem"></div></div>`;
  backendProblem($(".backend-problem", el), () => location.reload());
}

const RECORD = "A reproduction is a record: it is never rewritten to fit a newer format. Its files stay exactly as they are.";

const START_OVER = `<button id="start-over" class="primary">Start a new reproduction of this paper</button>`;
const bindStartOver = () => $("#start-over").addEventListener("click", () => startOver({ id: info.key, title: info.title, doi: info.doi, track: summary?.track }));

/** An older package this ReproCrowd can read (#245): its report and the ZIP made of it, as they are. No step is offered,
 * because each would write to the package; the backend refuses that as well. */
async function readOnlyView(v: PackageVersion) {
  status("");
  $("#rp-foot").hidden = true;
  const body = $("#rp-body");
  body.innerHTML = `<section class="card read-only-card">
      <h2>Made with an older version of ReproCrowd <span class="badge version-badge">Read-only</span></h2>
      <p>${esc(v.message)}</p>
      <p class="hint">${esc(RECORD)}</p>
      <div class="actions">${START_OVER}<button id="ro-report" disabled>Show report file</button><button id="ro-zip" disabled>Show ZIP</button><button id="ro-folder">Show folder</button></div>
      <p class="small" id="ro-zip-note" role="status">Checking the ZIP…</p>
    </section>
    <iframe id="ro-preview" class="preview" sandbox="allow-popups" title="Report"></iframe>`;
  bindStartOver();
  const reveal = (what: string, rel?: string) => void host.reveal(rel).catch((e) => reportProblem(`Showing the ${what}`, e));
  const reportBtn = $<HTMLButtonElement>("#ro-report"), zipBtn = $<HTMLButtonElement>("#ro-zip");
  $("#ro-folder").addEventListener("click", () => reveal("folder"));
  reportBtn.addEventListener("click", () => reveal("report", "report.html"));
  const note = (text: string) => ($<HTMLIFrameElement>("#ro-preview").srcdoc = `<p style="font:15px 'Source Sans 3',system-ui;color:#6b7280;padding:2em">${esc(text)}</p>`);
  const showReport = async () => {
    try {
      const html = await pkg.text("/report");
      $<HTMLIFrameElement>("#ro-preview").srcdoc = await reportPreview(html, "it is in the package folder, under llm-calls");
      reportBtn.disabled = false;
    } catch (e) {
      if (e instanceof ApiError && e.code === "report_missing") return void note("No report was made for this reproduction.");
      note("The report couldn't be read.");
      reportProblem("Reading the report", e);
    }
  };
  const showZip = async () => {
    const line = $("#ro-zip-note");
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

/** The package is at a version this ReproCrowd can't read (#245): say so, and change nothing. */
function versionCard(v: PackageVersion) {
  status("");
  const el = $("#offline");
  el.hidden = false;
  $("#rp-body").hidden = true;
  $("#rp-foot").hidden = true;
  const older = v.access !== "newer"; // a newer one needs an update of ReproCrowd, not a new reproduction
  const title = !older ? "Made with a newer version of ReproCrowd" : "Made with an older version of ReproCrowd";
  const hint = !older
    ? "Opening it here could lose what the newer version recorded, so it stays as it is."
    : `${RECORD} You can still look at them in its folder.`;
  el.innerHTML = `<div class="offline-card"><h2>${esc(title)}</h2><p>${esc(v.message)}</p><p class="hint">${esc(hint)}</p>
    <div class="actions">${older ? START_OVER : ""}<button class="${older ? "" : "primary"}" id="back-lib">← Library</button><button id="show-folder">Show folder</button></div></div>`;
  if (older) bindStartOver();
  $("#back-lib").addEventListener("click", () => $("#library-btn").click());
  $("#show-folder").addEventListener("click", () => void host.reveal().catch((e) => reportProblem("Showing the folder", e)));
}

// ---------- losing the backend while working ----------

let bannerPoll: number | undefined;
window.addEventListener("reprocrowd-backend-down", (e) => {
  if (restoring || !$("#offline").hidden) return; // the start screen handles it
  const { code, message } = (e as CustomEvent).detail as { code: string; message: string };
  const el = $("#banner");
  el.hidden = false;
  el.innerHTML = `<b>${esc(TITLES[code] ?? "Lost the connection to the ReproCrowd backend")}.</b> ${esc(message)}
    <span class="spacer"></span><span class="muted small">Reconnects automatically.</span><button id="banner-retry">Retry now</button><button id="banner-settings">Settings…</button>`;
  $("#banner-retry").addEventListener("click", reconnect);
  $("#banner-settings").addEventListener("click", () => settingsDialog(() => reconnect()));
  clearInterval(bannerPoll);
  bannerPoll = window.setInterval(reconnect, 5000);
});

async function reconnect() {
  const c = await host.checkBackend().catch(() => undefined);
  if (!c?.ok) return;
  clearInterval(bannerPoll);
  $("#banner").hidden = true;
  status("Reconnected to the ReproCrowd backend");
  await wizard.render();
}

export async function start(id: string) {
  try {
    await host.openPackage(id);
    info = await host.info();
    $("#paper-title").textContent = info.title;
    document.title = `ReproCrowd — ${info.title}`;
    state = loadUiState(await host.loadState().catch(() => null));
    // Opening a package that has no text yet retrieves and converts its JATS XML first; that shows its progress.
    const body = $("#rp-body");
    body.innerHTML = `<div class="opening"><div class="opening-progress" hidden></div></div>`;
    summary = await withProgress($(".opening-progress", body), host.connect());
    const track = $("#package-track");
    const extractionView = isExtractionView(summary.track, params);
    const assessment = !extractionView && summary.track === "original_code" && params.get("check") === "descriptive";
    track.innerHTML = extractionView
      ? `<span class="badge track-badge">Extraction</span>`
      : paper
        ? `<span class="badge track-badge${summary.track === "original_code" ? " original-track" : ""}">${assessment ? "Descriptive" : summary.track === "original_code" ? "Computational" : "Recreation"}</span>`
        : trackBadge(summary.track);
    track.hidden = false;
    if (summary.version && summary.version.access !== "writable") {
      restoring = false;
      return summary.version.access === "read_only" ? await readOnlyView(summary.version) : versionCard(summary.version);
    }
    const problems = [...(summary.text_notes ?? []), ...(summary.metadata_error ? [`OpenAlex metadata: ${summary.metadata_error}`] : [])];
    status(problems.join(" "), problems.length ? "error" : "info");
    meta = await pkg.get<any>("/metadata").catch(() => null);
    info.title = meta?.title || summary.title || (paper && paper.split(/[\\/]/).pop()) || info.title;
    $("#paper-title").textContent = info.title;
    document.title = `ReproCrowd — ${info.title}`;
    if (summary.example) {
      const b = document.createElement("span");
      b.className = "badge example-badge";
      b.textContent = "example";
      b.title = "This is a bundled example reproduction";
      $("#paper-title")?.after(b);
    }
    restoring = false;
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
