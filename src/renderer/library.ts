// The library: your reproductions (packages the app's backend knows), a new one from a DOI, or a package folder
// opened from disk. Opening one switches the window to its numbered workflow (package.ts).
import { ApiError, CLI_LABELS, host, isBackendDown, modelCompatible, JATS_ONLY, JatsAvailability, LibraryEntry, LlmModel, LlmModels, PilotRecord, UpdateInfo, Work, ZenodoRecord } from "./api";
import { backendProblem } from "./backend";
import { DateField, filterLib, LibFilter, LibSort, LIB_SORT_LABEL, LIB_SORTS, reportOutdated, sortLib, STAGE_ICON, STAGE_LABEL, STAGES, stageOf } from "./library-list";
import { verdictBadge } from "./repro/original-code";
import { brandHtml } from "./brand";
import { withProgress } from "./progress";
import { settingsDialog } from "./settings";
import type { PackageTrack, ZenodoDeposit } from "./types";
import { $, choose, confirmDialog, esc, modal, pilotLabel, showError, trackBadge } from "./util";
import type { DoclingStatus } from "./api";
import sticker from "../../resources/hex-sticker.gif";

const STEPS: [string, string][] = [
  ["Choose an article", "Start from a DOI (fetches metadata and JATS XML from Europe PMC or PLOS) or a local PDF, DOCX, or Markdown file (published only with your declaration that you may share the results). Pick either Recreation or Original code."],
  ["Run the check", "Extract reported results, then either run the authors' scripts in an OS sandbox where available or rebuild the analysis with a coding agent, and compare outputs."],
  ["Review the report", "Inspect every target, its provenance, and any caveats or repairs in report.html. Publishing on Zenodo names you, with your ORCID iD, as the responsible submitter."],
  ["Share the reproduction", "Submit a public pilot on GitHub for feedback, or deposit the reproduction package on Zenodo. A paper from a local file needs your declaration first; GitHub pilots need its DOI."],
];

export const openPackage = (id: string) => {
  location.hash = `pkg=${encodeURIComponent(id)}`;
  location.reload();
};

/** The appearance switch: the main process stores it in settings.json and applies it to every window. */
function bindTheme() {
  const sel = $<HTMLSelectElement>("#theme-select");
  let picked = false;
  host.getTheme().then((t) => { if (!picked) sel.value = t; }).catch(() => {}); // a choice made meanwhile wins
  sel.addEventListener("change", () => {
    picked = true;
    host.setConfig({ theme: sel.value as "system" | "light" | "dark" }).catch((e) => showError("Changing the appearance", e));
  });
}

export async function start() {
  document.title = "ReproCrowd";
  document.querySelector("#app")!.innerHTML = `
  <header class="lib-header">${brandHtml()}<span class="spacer"></span>
    <a href="#" id="about-link" class="navlink">About ReproCrowd</a>
    <label class="theme-pick" title="Appearance: follow the system, or always light or dark (kept for next time)"><span aria-hidden="true">◐</span>
      <select id="theme-select" aria-label="Appearance"><option value="system">System</option><option value="light">Light</option><option value="dark">Dark</option></select></label>
    <button id="settings-btn" class="ghost" title="Settings">⚙ Settings</button></header>
  <div id="ribbon" class="ribbon" hidden>Zenodo sandbox</div>
  <div id="update-banner" class="update-banner" hidden></div>
  <main class="library">
    <section class="hero"><div class="hero-grid container">
      <div class="hero-copy">
        <h1 class="hero-title">Crowdsourcing AI reproductions</h1>
        <p class="hero-sub">Check whether a paper's reported results reproduce from its data, either by running the authors' original code or rebuilding the analysis from the methods with AI assistance under your review. Share finished reproduction packages as GitHub pilots or citable Zenodo records.</p>
        <div class="hero-actions"><button id="new-btn" class="btn-primary">New from DOI</button><button id="file-btn" class="btn-secondary">New from file</button><button id="examples-btn" class="btn-secondary">Try an example</button><button id="adopt-btn" class="btn-secondary">Open a package folder…</button></div>
        <p id="setup-note" class="notice" hidden></p>
      </div>
      <div class="hero-visual"><img src="${sticker}" alt="ReproCrowd" class="hero-sticker" /></div>
    </div></section>
    <section class="container lib-list"><div id="lib-body"><p class="muted">Loading…</p></div></section>
    <section class="container llm-models"><div id="llm-models"></div></section>
  </main>`;

  $("#settings-btn").addEventListener("click", () => settingsDialog(() => { void render(); void renderLlmModels(); }));
  $("#about-link").addEventListener("click", (e) => {
    e.preventDefault();
    host.openUrl("https://forrt.org/reprocrowd/");
  });
  bindTheme();
  $("#new-btn").addEventListener("click", () => newDialog());
  $("#file-btn").addEventListener("click", () => newFileDialog());
  $("#examples-btn").addEventListener("click", async () => {
    if (!examples.length) examples = await host.listExamples().catch(() => []);
    if (!examples.length) return showError("Opening the example", "No bundled examples are available.");
    try {
      openPackage(await host.openExample(examples[0].id));
    } catch (e) {
      showError("Opening the example", e);
    }
  });
  $("#adopt-btn").addEventListener("click", async () => {
    try {
      const id = await host.adoptFolder();
      if (id) openPackage(id);
    } catch (e) {
      showError("Opening the folder", e);
    }
  });
  await render();
  void renderUpdate();
  await renderLlmModels();
}

let updateTimer: number | undefined;
const DISMISSED = "reprocrowd-update-dismissed"; // "Later": that version stays quiet for the rest of the session

/** The update prompt lives here, on the starting screen, instead of a pop-up: a banner with the new version, its release
 * notes, and "Download" / "Restart & install" (or the release page, where ReproCrowd can't install it itself). It only
 * shows what the update check found (the one at start runs only with the "check for updates" setting), and nothing is
 * downloaded unless the user asks (or turned on automatic updates). */
async function renderUpdate() {
  window.clearTimeout(updateTimer);
  const el = $("#update-banner");
  if (!el) return;
  let info: UpdateInfo;
  try {
    info = await host.updateInfo();
  } catch {
    return;
  }
  const s = info.status;
  // Follow the check at start and a download.
  if (info.pending || s.state === "checking" || s.state === "downloading") updateTimer = window.setTimeout(renderUpdate, s.state === "downloading" ? 1000 : 2000);
  const version = "version" in s ? s.version : "";
  const key = version || s.state; // what "Later" / "Close" quiets
  const shown = s.state === "available" || s.state === "downloading" || s.state === "ready" || s.state === "manual" || (s.state === "error" && s.during === "download");
  if (!shown || sessionStorage.getItem(DISMISSED) === key) {
    el.hidden = true;
    return;
  }
  const btn = (act: string, label: string, cls = "") => `<button type="button" data-upd="${act}" class="small-btn ${cls}">${label}</button>`;
  const notes = "url" in s && s.url ? btn("page", s.state === "manual" || s.state === "error" ? "Open the release page" : "Release notes") : "";
  let msg = "";
  const actions: string[] = [];
  if (s.state === "available") {
    msg = `ReproCrowd <b>${esc(s.version)}</b> is available (you have ${esc(s.current)}).`;
    actions.push(btn("download", "Download", "primary"), notes);
  } else if (s.state === "downloading") {
    msg = `Downloading ReproCrowd <b>${esc(s.version)}</b>… ${s.percent}%`;
    actions.push(notes);
  } else if (s.state === "ready") {
    msg = `ReproCrowd <b>${esc(s.version)}</b> is downloaded. Restart to install${info.installOnQuit ? " (or it installs when you quit)" : ""}.`;
    actions.push(btn("install", "Restart and install", "primary"), notes);
  } else if (s.state === "manual") {
    msg = `ReproCrowd <b>${esc(s.version)}</b> is available (you have ${esc(s.current)}). <span class="upd-how">${esc(s.howTo)}</span>`;
    actions.push(notes);
  } else if (s.state === "error") {
    msg = `<span class="warn-inline">${esc(s.message)}</span>`;
    actions.push(btn("retry", "Try again"), notes);
  }
  actions.push(btn("dismiss", s.state === "error" ? "Close" : "Later", "ghost"));
  el.innerHTML = `<span class="upd-msg">${msg}</span><span class="upd-actions">${actions.join("")}</span>`;
  el.hidden = false;
  el.querySelectorAll<HTMLButtonElement>("[data-upd]").forEach((b) =>
    b.addEventListener("click", async () => {
      const act = b.dataset.upd!;
      if (act === "page") {
        if ("url" in s && s.url) host.openUrl(s.url).catch((e) => showError("Opening the release page", e));
        return;
      }
      if (act === "dismiss") {
        sessionStorage.setItem(DISMISSED, key);
        window.clearTimeout(updateTimer);
        el.hidden = true;
        return;
      }
      el.querySelectorAll<HTMLButtonElement>("button").forEach((x) => (x.disabled = true));
      if (act === "download") await host.downloadUpdate().catch((e) => showError("Downloading the update", e));
      else if (act === "retry") await host.checkForUpdates().catch((e) => showError("Checking for updates", e));
      else if (act === "install") await host.installUpdate().catch((e) => showError("Installing the update", e));
      void renderUpdate();
    }),
  );
}

async function setupNote() {
  const cfg = await host.getConfig().catch(() => undefined);
  if (!cfg) return;
  $("#ribbon").hidden = !cfg.zenodo.sandbox;
  const missing = [!cfg.zenodo.creator.name && "your name", !cfg.tokens[cfg.zenodo.sandbox ? "sandbox" : "zenodo"] && `a Zenodo token for ${cfg.zenodo.sandbox ? "the sandbox" : "zenodo.org"}`].filter(Boolean);
  const el = $("#setup-note");
  el.hidden = !missing.length;
  if (missing.length) {
    el.innerHTML = `To deposit reproductions, add ${esc(missing.join(" and "))} in <a href="#" id="setup-link">Settings</a>.`;
    $("#setup-link").addEventListener("click", (e) => {
      e.preventDefault();
      settingsDialog(() => render(), "zenodo");
    });
  }
}

/** The starting page: the LLM models the user can actually use, grouped by provider/family, so they can turn off whole
 * families or single models and not spend tokens on them by accident. */
async function renderLlmModels(refresh = false) {
  const el = $("#llm-models");
  // Detecting asks each installed agent CLI (OpenCode, T3 Code, Claude Code), which can take a few seconds.
  el.innerHTML = `<h2 class="section-title">LLM models</h2>
    <div class="card llm-models-card"><p class="waiting muted"><span class="spinner" aria-hidden="true"></span> Looking for the models your coding agents offer (Claude Code, Codex, OpenCode, T3 Code)…</p></div>`;
  let m: LlmModels;
  try {
    m = await host.llmModels(refresh);
  } catch {
    el.innerHTML = "";
    return;
  }
  // null when the profiles can't be read: then no "no compatible profile" label, rather than a false one.
  const profiles = await Promise.all([host.service<{argv: string[]}[]>("/v1/llm-profiles"), host.service<{argv: string[]}[]>("/v1/agent-profiles")]).then((groups) => groups.flat()).catch(() => null);
  const off = new Set(m.disabled);
  const byFamily = new Map<string, LlmModel[]>();
  for (const x of m.available) {
    const a = byFamily.get(x.provider) ?? [];
    a.push(x);
    byFamily.set(x.provider, a);
  }
  const isOn = (x: LlmModel) => !off.has(x.id);
  const familyHtml = [...byFamily.entries()]
    .map(([family, models]) => `<div class="llm-model-family" data-family="${esc(family)}">
      <label class="llm-family"><input type="checkbox" data-family-toggle="${esc(family)}" /> <b>${esc(family)}</b> <span class="muted small">${models.length} model${models.length === 1 ? "" : "s"}</span></label>
      <div class="llm-model-list">${models
        .map((x) => `<label class="inline llm-model"><input type="checkbox" data-model="${esc(x.id)}" ${isOn(x) ? "checked" : ""} /> <code>${esc(x.name)}</code> <span class="muted small">${esc(x.cli)}${!profiles || profiles.some((p) => modelCompatible(x, p.argv)) ? "" : " · no compatible profile"}</span></label>`)
        .join("")}</div>
    </div>`)
    .join("");
  el.innerHTML = `<h2 class="section-title">LLM models <button class="ghost icon-btn" id="llm-recheck" title="Refresh the model list" aria-label="Refresh the model list"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="23 4 23 10 17 10"></polyline><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"></path></svg></button></h2>
    <div class="card llm-models-card">${familyHtml || '<p class="muted">No models found. Install and sign in to a supported CLI (Claude Code, Codex, or OpenCode), then refresh.</p>'}
      ${(m.needsLogin ?? (m.claudeNeedsLogin ? ["claude"] : [])).map((cli) => `<div class="claude-login"><p class="hint">${esc(CLI_LABELS[cli] ?? cli)} is installed but not signed in.</p><button class="btn" data-login="${esc(cli)}">Log in to ${esc(CLI_LABELS[cli] ?? cli)}</button></div>`).join("")}</div>`;
  el.querySelector("#llm-recheck")?.addEventListener("click", () => renderLlmModels(true));
  el.querySelectorAll<HTMLButtonElement>("[data-login]").forEach((button) => button.addEventListener("click", async () => {
    try {
      const msg = await host.cliLogin(button.dataset.login!);
      const hint = button.parentElement?.querySelector(".hint");
      if (hint) hint.textContent = msg;
    } catch (e) {
      showError("Logging in", e);
    }
  }));
  const syncFamilies = () => {
    el.querySelectorAll<HTMLInputElement>("[data-family-toggle]").forEach((f) => {
      const models = m.available.filter((x) => x.provider === f.dataset.familyToggle);
      const on = models.filter(isOn).length;
      f.checked = on === models.length && models.length > 0;
      f.indeterminate = on > 0 && on < models.length;
    });
  };
  syncFamilies();
  const save = () => host.setLlmModels([...off]).catch((e) => showError("Saving the model choice", e));
  el.querySelectorAll<HTMLInputElement>("[data-model]").forEach((cb) =>
    cb.addEventListener("change", () => {
      if (cb.checked) off.delete(cb.dataset.model!);
      else off.add(cb.dataset.model!);
      syncFamilies();
      save();
    }),
  );
  el.querySelectorAll<HTMLInputElement>("[data-family-toggle]").forEach((cb) =>
    cb.addEventListener("change", () => {
      const family = cb.dataset.familyToggle!;
      for (const x of m.available) if (x.provider === family) {
        if (cb.checked) off.delete(x.id);
        else off.add(x.id);
      }
      el.querySelectorAll<HTMLInputElement>(`[data-family="${CSS.escape(family)}"] [data-model]`).forEach((mc) => (mc.checked = cb.checked));
      syncFamilies();
      save();
    }),
  );
}

interface Example { id: string; name: string; description?: string; source?: string }
let examples: Example[] = [];

function examplesHtml(exs: Example[]): string {
  if (!exs.length) return "";
  return `<section class="examples"><h2 class="section-title">Try an example</h2>
    <div class="cards">${exs
      .map((x) => `<article class="card pkg-card example-card" data-example="${esc(x.id)}">
        <h3 class="pkg-title">${esc(x.name)}</h3>
        <p class="small muted">${esc(x.description ?? "")}</p>
        ${x.source ? `<p class="small"><a href="#" data-src="${esc(x.source)}">${esc(x.source)}</a></p>` : ""}
        <div class="actions"><button class="btn-primary small-btn" data-open-example="${esc(x.id)}">Open example</button></div>
      </article>`)
      .join("")}</div></section>`;
}

function bindExamples(body: HTMLElement) {
  body.querySelectorAll<HTMLElement>("[data-open-example]").forEach((b) =>
    b.addEventListener("click", async () => {
      try {
        openPackage(await host.openExample(b.dataset.openExample!));
      } catch (e) {
        showError("Opening the example", e);
      }
    }),
  );
  body.querySelectorAll<HTMLElement>("[data-src]").forEach((a) =>
    a.addEventListener("click", (e) => {
      e.preventDefault();
      host.openUrl(a.dataset.src!);
    }),
  );
}

// ---------- sort & filter the list ----------

interface LibPrefs extends LibFilter { sort: LibSort }
const LIB_PREFS_KEY = "reprocrowd.lib.prefs"; // sort, status and hide-missing, kept across launches
const LIB_QUERY_KEY = "reprocrowd.lib.query"; // filter text and dates, kept only for this session (survives opening a package and coming back)
const DAY = /^\d{4}-\d{2}-\d{2}$/;

const libPrefs = (): LibPrefs => {
  const read = (store: Storage, key: string) => {
    try {
      const v = JSON.parse(store.getItem(key) ?? "{}");
      return v && typeof v === "object" ? v : {};
    } catch {
      return {};
    }
  };
  const p = read(localStorage, LIB_PREFS_KEY);
  // The session's filter: an object now; a plain string (the text alone) from before dates were added.
  const raw = sessionStorage.getItem(LIB_QUERY_KEY) ?? "";
  const s = raw.startsWith("{") ? read(sessionStorage, LIB_QUERY_KEY) : { query: raw };
  return {
    sort: LIB_SORTS.includes(p.sort) ? p.sort : "newest",
    hideMissing: !!p.hideMissing,
    stage: STAGES.includes(p.stage) ? p.stage : "",
    query: typeof s.query === "string" ? s.query : "",
    dateField: s.dateField === "run" ? "run" : "created",
    from: DAY.test(s.from) ? s.from : "",
    to: DAY.test(s.to) ? s.to : "",
  };
};
const saveLibPrefs = ({ query, dateField, from, to, ...rest }: LibPrefs) => {
  localStorage.setItem(LIB_PREFS_KEY, JSON.stringify(rest));
  sessionStorage.setItem(LIB_QUERY_KEY, JSON.stringify({ query, dateField, from, to }));
};

const opt = (v: string, label: string, on: boolean) => `<option value="${esc(v)}"${on ? " selected" : ""}>${esc(label)}</option>`;

function libToolbar(p: LibPrefs): string {
  const dated = !!(p.from || p.to);
  return `<div class="lib-toolbar">
    <label class="small">Sort
      <select data-lib="sort">${LIB_SORTS.map((v) => opt(v, LIB_SORT_LABEL[v], p.sort === v)).join("")}</select></label>
    <label class="small">Status
      <select data-lib="stage" title="Where each reproduction stands, from what is recorded in its folder">${opt("", "All", !p.stage)}${STAGES.map((v) => opt(v, `${STAGE_ICON[v]} ${STAGE_LABEL[v]}`, p.stage === v)).join("")}</select></label>
    <input data-lib="query" type="search" placeholder="Filter by title or folder…" value="${esc(p.query)}" aria-label="Filter reproductions" />
    <span class="lib-dates small" title="Reproductions never run have no last-run date and are left out while a last-run range is set">
      <select data-lib="date-field" aria-label="Which date the range applies to">${opt("created", "Created", p.dateField === "created")}${opt("run", "Last run", p.dateField === "run")}</select>
      <input data-lib="from" type="date" value="${esc(p.from)}" aria-label="From (inclusive)" /> – <input data-lib="to" type="date" value="${esc(p.to)}" aria-label="To (inclusive)" />
      <button type="button" class="ghost small-btn" data-lib="clear-dates" ${dated ? "" : "hidden"}>Any date</button></span>
    <label class="small"><input data-lib="hide-missing" type="checkbox" ${p.hideMissing ? "checked" : ""} /> Hide missing folders</label>
  </div>`;
}

const day = (iso: string) => new Date(iso).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
const RUN_ENDED: Record<string, string> = { succeeded: "finished", failed: "failed", timeout: "timed out", cancelled: "cancelled", interrupted: "interrupted", running: "running since" };

/** Where the package stands: its stage, and the recorded facts behind it. */
function statusLine(p: LibraryEntry): string {
  const a = p.activity;
  const st = stageOf(a);
  const badge = `<span class="badge stage st-${st}" title="${esc(STAGE_LABEL[st])}"><span aria-hidden="true">${STAGE_ICON[st]}</span> ${esc(STAGE_LABEL[st])}</span>`;
  if (!a) return `<p class="small pkg-status">${badge}</p>`;
  const run = a.last_run;
  const facts = [
    run ? `Last run ${RUN_ENDED[run.status] ?? run.status} ${day(run.at)}` : a.runs_unreadable ? "" : "Never run in ReproCrowd",
    a.runs_unreadable ? `<span class="warn-inline" title="A job record in the package's jobs folder couldn't be read, so the last run may be newer than shown">some job records are unreadable</span>` : "",
    a.verdict || a.compared?.total ? `${reportOutdated(a) ? `<span class="warn-inline" title="Regenerate the report to compare the latest run">report predates the last run:</span> ` : ""}${a.verdict ? verdictBadge(a.verdict) : `${a.compared!.matched} of ${a.compared!.total} targets match`}` : "",
  ].filter(Boolean);
  return `<p class="small pkg-status">${badge} <span class="muted">${facts.join(" · ")}</span></p>`;
}

function card(p: LibraryEntry) {
  const doi = p.identifiers?.doi ?? (p.identifier?.scheme === "doi" ? p.identifier.value : "");
  const r = p.resources ?? {};
  const counts = [["fulltext", "full text"], ["input", "input"], ["output", "output"]]
    .filter(([k]) => r[k])
    .map(([k, label]) => `${r[k]} ${label}${r[k] === 1 ? "" : "s"}`)
    .join(" · ");
  return `<article class="card pkg-card ${p.missing ? "missing" : ""}" data-id="${esc(p.id)}">
    <h3 class="pkg-title">${esc(p.title ?? p.path.split(/[\\/]/).pop())}${p.example ? ` <span class="badge example-badge" title="A bundled example reproduction">example</span>` : ""}</h3>
    ${doi ? `<p class="small"><a href="#" data-doi="${esc(doi)}">doi:${esc(doi)}</a></p>` : `<p class="small muted">No DOI</p>`}
    <p class="small muted mono path" title="${esc(p.path)}">${esc(p.path)}</p>
    <p class="small">${trackBadge(p.track)} ${p.missing ? `<span class="warn-inline">Folder missing</span>` : esc(counts || "No files yet")}</p>
    ${statusLine(p)}
    <p class="small deposit-line" data-dep-for="${esc(p.id)}"></p>
    <div class="actions">${p.missing ? "" : `<button class="btn-primary small-btn" data-open="${esc(p.id)}">Open</button><button data-reveal="${esc(p.id)}">Show folder</button>`}<button data-remove="${esc(p.id)}" title="Remove from the list (the files stay on disk)">Remove</button></div>
  </article>`;
}

function depositLine(ds: ZenodoDeposit[]) {
  const live = ds.filter((d) => d.status === "published" || d.status === "draft");
  if (!live.length) return "";
  // As the status badge ranks them: a record on zenodo.org first (published, then draft), else the latest on the sandbox.
  const rank = (x: ZenodoDeposit) => (x.sandbox ? 1 : x.status === "published" ? 3 : 2);
  const d = live.reduce((best, x) => (rank(x) >= rank(best) ? x : best));
  return `<span class="badge st-${d.status}">${d.status === "published" ? "On Zenodo" : "Zenodo draft"}</span>${d.sandbox ? ` <span class="badge sandbox">Sandbox</span>` : ""}${d.doi ? ` <code>${esc(d.doi)}</code>` : ""}`;
}

async function render() {
  setupNote();
  const body = $("#lib-body");
  let all: LibraryEntry[];
  try {
    all = await host.listPackages();
  } catch (e) {
    if (isBackendDown(e)) {
      body.innerHTML = `<div class="offline-card"><h2>The ReproCrowd backend isn't running</h2><div class="backend-problem"></div></div>`;
      backendProblem($(".backend-problem", body), () => render());
    } else body.innerHTML = `<p class="warn">${esc((e as Error).message)}</p>`;
    return;
  }
  if (!examples.length) examples = await host.listExamples().catch(() => []);
  if (!all.length) {
    body.innerHTML = `<h2 class="section-title">How it works</h2>
       <ol class="process-cards">${STEPS.map(([t, d], i) => `<li class="card"><span class="card-step">${i + 1}</span><h3>${esc(t)}</h3><p>${esc(d)}</p></li>`).join("")}</ol>
       <p class="note">Your reproductions will be listed here. Start with <b>New from DOI</b> or <b>New from file</b>.</p>
       ${examplesHtml(examples)}`;
    bindExamples(body);
    return;
  }
  body.innerHTML = `<h2 class="section-title">Your reproductions</h2>${libToolbar(libPrefs())}<p class="small muted lib-count" id="lib-count" role="status"></p><div id="lib-cards"></div>${examplesHtml(examples)}`;
  bindExamples(body);
  const wrap = $("#lib-cards", body);
  // Deposits are fetched once per list load; sorting/filtering only redraws the cards.
  const deposits = new Map<string, ZenodoDeposit[]>();
  for (const p of all.filter((x) => !x.missing))
    host
      .packageDeposits(p.id)
      .then((ds) => {
        deposits.set(p.id, ds);
        const el = wrap.querySelector<HTMLElement>(`[data-dep-for="${CSS.escape(p.id)}"]`);
        if (el) el.innerHTML = depositLine(ds);
      })
      .catch(() => {});
  const redraw = () => renderCards(wrap, all, deposits);
  bindLibToolbar(body, redraw);
  redraw();
}

function renderCards(wrap: HTMLElement, all: LibraryEntry[], deposits: Map<string, ZenodoDeposit[]>) {
  const prefs = libPrefs();
  const list = sortLib(filterLib(all, prefs), prefs.sort);
  // One live region that stays in place, so a changed count is announced.
  const count = wrap.parentElement!.querySelector<HTMLElement>("#lib-count")!;
  count.textContent = !list.length ? `No reproductions match your filter (${all.length} saved).` : list.length === all.length ? "" : `${list.length} of ${all.length} reproductions shown`;
  wrap.innerHTML = list.length ? `<div class="cards">${list.map(card).join("")}</div>` : "";
  wrap.querySelectorAll<HTMLElement>("[data-dep-for]").forEach((el) => {
    const ds = deposits.get(el.dataset.depFor!);
    if (ds) el.innerHTML = depositLine(ds);
  });
  wrap.querySelectorAll<HTMLElement>("[data-open]").forEach((b) => b.addEventListener("click", () => openPackage(b.dataset.open!)));
  wrap.querySelectorAll<HTMLElement>(".pkg-title").forEach((t) =>
    t.addEventListener("click", () => {
      const c = t.closest<HTMLElement>(".pkg-card")!;
      if (!c.classList.contains("missing")) openPackage(c.dataset.id!);
    }),
  );
  wrap.querySelectorAll<HTMLElement>("[data-reveal]").forEach((b) => b.addEventListener("click", () => host.revealPackage(b.dataset.reveal!).catch((e) => showError("Showing the folder", e))));
  wrap.querySelectorAll<HTMLElement>("[data-doi]").forEach((a) =>
    a.addEventListener("click", (e) => {
      e.preventDefault();
      host.openUrl(`https://doi.org/${a.dataset.doi}`);
    }),
  );
  wrap.querySelectorAll<HTMLElement>("[data-remove]").forEach((b) =>
    b.addEventListener("click", async () => {
      if (!(await confirmDialog("Remove from the list", "<p>The package is removed from ReproCrowd's list. Its folder and files stay on disk; open it again with <b>Open a package folder…</b>.</p>", "Remove"))) return;
      await host.removePackage(b.dataset.remove!).catch((e) => showError("Removing the package", e));
      render();
    }),
  );
}

function bindLibToolbar(body: HTMLElement, redraw: () => void) {
  const bar = body.querySelector<HTMLElement>(".lib-toolbar");
  if (!bar) return;
  const field = (name: string) => bar.querySelector<HTMLInputElement & HTMLSelectElement>(`[data-lib="${name}"]`)!;
  const set = (change: Partial<LibPrefs>) => {
    saveLibPrefs({ ...libPrefs(), ...change });
    redraw();
  };
  field("sort").addEventListener("change", (e) => set({ sort: (e.target as HTMLSelectElement).value as LibSort }));
  field("stage").addEventListener("change", (e) => set({ stage: (e.target as HTMLSelectElement).value as LibPrefs["stage"] }));
  field("date-field").addEventListener("change", (e) => set({ dateField: (e.target as HTMLSelectElement).value as DateField }));
  // The date fields stay in place while they change (redrawing them would reset the segment being typed in).
  const clear = field("clear-dates");
  for (const k of ["from", "to"] as const)
    field(k).addEventListener("change", (e) => {
      set({ [k]: (e.target as HTMLInputElement).value });
      clear.hidden = !(field("from").value || field("to").value);
    });
  clear.addEventListener("click", () => {
    field("from").value = field("to").value = "";
    clear.hidden = true;
    set({ from: "", to: "" });
    field("from").focus();
  });
  let timer: ReturnType<typeof setTimeout> | undefined;
  const q = field("query");
  q.addEventListener("input", () => {
    saveLibPrefs({ ...libPrefs(), query: q.value });
    clearTimeout(timer);
    timer = setTimeout(redraw, 150);
  });
  field("hide-missing").addEventListener("change", (e) => set({ hideMissing: (e.target as HTMLInputElement).checked }));
}

// ---------- a new reproduction ----------

/**
 * Creates the package with `run`, showing its progress in the dialog (retrieving and converting the paper's text can
 * take a while). Meanwhile the dialog's fields are locked, and Cancel or Esc cancel the creation instead of closing
 * the dialog: it stops at the end of the running step and is undone, and `run` fails with a `cancelled` error.
 */
async function creating<T>(dlg: HTMLDialogElement, run: () => Promise<T>): Promise<T> {
  const cancel = dlg.querySelector<HTMLButtonElement>("button[value=cancel]")!;
  const locked = [...dlg.querySelectorAll<HTMLInputElement | HTMLButtonElement>("input, button[type=button]")].filter((x) => !x.disabled);
  const stop = (e: Event) => {
    e.preventDefault();
    if (cancel.disabled) return;
    cancel.disabled = true;
    cancel.textContent = "Cancelling…";
    host.cancelText().catch(() => {});
  };
  locked.forEach((x) => (x.disabled = true));
  cancel.addEventListener("click", stop);
  dlg.addEventListener("cancel", stop);
  try {
    return await withProgress(dlg.querySelector<HTMLElement>(".nd-progress")!, run());
  } finally {
    cancel.removeEventListener("click", stop);
    dlg.removeEventListener("cancel", stop);
    cancel.disabled = false;
    cancel.textContent = "Cancel";
    locked.forEach((x) => (x.disabled = false));
  }
}

const TRACK_CHOICES = `<fieldset class="track-choices"><legend>Reproduction track</legend>
  <label class="inline"><input type="radio" name="track" value="recreation" aria-describedby="track-recreation-help" checked /> <b>Recreation (from paper &amp; data)</b></label>
  <p id="track-recreation-help" class="hint">Rebuild the analysis from the methods in the paper and the study data.</p>
  <label class="inline"><input type="radio" name="track" value="original_code" aria-describedby="track-original-help" /> <b>Original code (run authors' scripts)</b></label>
  <p id="track-original-help" class="hint">Run the authors' scripts on their data and verify the reported results.</p>
</fieldset>`;

function newDialog() {
  const dlg = modal("dlg-new", `<form method="dialog">
    <h3>New from DOI</h3>
    <label>DOI of the paper <span class="row"><input name="doi" placeholder="10.1371/journal.pbio.1002106 or https://doi.org/…" spellcheck="false" autofocus /><button type="button" id="nd-lookup">Look up</button></span></label>
    <div id="nd-work" class="work-box" hidden></div>
    <div id="nd-jats" hidden></div>
    <div id="nd-records" hidden></div>
    ${TRACK_CHOICES}
    <label>Save the reproduction in <span class="row"><input name="folder" spellcheck="false" /><button type="button" id="nd-folder">Choose…</button></span></label>
    <p class="hint">A new or empty folder: ReproCrowd keeps everything for this reproduction there (the paper’s text, data, code and results).</p>
    <div class="nd-progress" hidden></div>
    <p class="nd-error warn-inline" hidden></p>
    <menu><button value="cancel" formnovalidate>Cancel</button><button value="create" class="primary" id="nd-create" disabled>Create</button></menu></form>`);
  const q = <T extends HTMLElement = HTMLInputElement>(s: string) => dlg.querySelector<T>(s)!;
  const doiIn = q("[name=doi]");
  const folderIn = q("[name=folder]");
  const create = q<HTMLButtonElement>("#nd-create");
  let work: Work | undefined;
  let jats: JatsAvailability | undefined;
  let folderTouched = false;
  let lookedUp = "";
  let seq = 0;
  const err = (msg: string) => {
    q<HTMLElement>(".nd-error").textContent = msg;
    q<HTMLElement>(".nd-error").hidden = !msg;
  };
  const suggest = async () => {
    if (!folderTouched) folderIn.value = await host.suggestFolder(work?.doi || doiIn.value.trim() || "paper").catch(() => folderIn.value);
  };
  suggest();
  folderIn.addEventListener("input", () => (folderTouched = true));

  async function lookup() {
    const raw = doiIn.value.trim();
    if (!raw || raw === lookedUp) return;
    lookedUp = raw;
    const n = ++seq;
    const box = q<HTMLElement>("#nd-work");
    const jbox = q<HTMLElement>("#nd-jats");
    const rec = q<HTMLElement>("#nd-records");
    box.hidden = false;
    jbox.hidden = rec.hidden = true;
    create.disabled = true;
    box.innerHTML = `<span class="muted">Looking up ${esc(raw)} in OpenAlex…</span>`;
    work = jats = undefined;
    try {
      work = await host.lookupDoi(raw);
    } catch (e) {
      box.innerHTML = `<span class="warn-inline">${esc((e as Error).message)}</span>`;
      return;
    }
    if (n !== seq) return;
    box.innerHTML = `<b class="serif">${esc(work.title ?? "(no title)")}</b><br><span class="small">${esc(work.authors.slice(0, 5).join(", "))}${work.authors.length > 5 ? " et al." : ""}${work.year ? ` (${work.year})` : ""}${work.venue ? ` · <i>${esc(work.venue)}</i>` : ""}</span>
      <br><span class="small muted">${work.open_access ? "Open access" : "Not open access"}${work.license ? ` · licence ${esc(work.license)}` : ""}</span>`;
    err("");
    suggest();
    jbox.hidden = false;
    jbox.innerHTML = `<p class="muted small">Checking for the article's JATS XML…</p>`;
    try {
      jats = await host.jatsAvailability(work.doi);
    } catch (e) {
      if (n !== seq) return;
      jbox.innerHTML = `<p class="warn-soft small">Couldn't check for JATS XML: ${esc((e as Error).message)} <a href="#" id="nd-retry">Try again</a></p>`;
      jbox.querySelector("#nd-retry")!.addEventListener("click", (ev) => {
        ev.preventDefault();
        lookedUp = "";
        lookup();
      });
      return;
    }
    if (n !== seq) return;
    if (!jats.available) {
      jbox.innerHTML = `<div class="refusal"><b>No JATS XML available for this DOI.</b> ${esc(JATS_ONLY)}<br><span class="small">${esc(jats.reason ?? "")}</span>
        <p style="margin-top:8px"><button type="button" id="nd-use-file">Use a local PDF / file with this DOI…</button></p></div>`;
      jbox.querySelector("#nd-use-file")!.addEventListener("click", () => {
        const track = q("[name=track]:checked").value as PackageTrack;
        const doi = work!.doi;
        dlg.close("cancel");
        newFileDialog({ doi, track });
      });
      return;
    }
    jbox.innerHTML = `<p class="ok small">✓ JATS XML available from ${esc(jats.source ?? "Europe PMC")}${jats.pmcid ? ` (${esc(jats.pmcid)})` : ""}.</p>`;
    create.disabled = false;
    const [records, pilots] = await Promise.all([
      host.zenodoRecords(work.doi).catch(() => [] as ZenodoRecord[]),
      host.pilotRecords(work.doi).catch(() => [] as PilotRecord[]),
    ]);
    if (n !== seq || !(records.length || pilots.length)) return;
    rec.hidden = false;
    const zenodo = records.length
      ? `Already on Zenodo: ${records.length} ReproCrowd record${records.length > 1 ? "s" : ""} for this paper — ${records.map((r) => `<a href="#" data-url="${esc(r.url)}">${esc(r.creators.join("; ") || "record")}, ${esc(r.published ?? "")}</a>`).join(" · ")}.`
      : "";
    const github = pilots.length
      ? `Pilots on GitHub (unreviewed): ${pilots.length} reproduction${pilots.length > 1 ? "s" : ""} of this paper — ${pilots.map((p) => `<a href="#" data-url="${esc(p.url)}">${pilotLabel(p)}</a>`).join(" · ")}.`
      : "";
    rec.innerHTML = `<p class="notice small">${[zenodo, github].filter(Boolean).join("<br>")} You can still make your own.</p>`;
    rec.querySelectorAll<HTMLElement>("[data-url]").forEach((a) =>
      a.addEventListener("click", (e) => {
        e.preventDefault();
        host.openUrl(a.dataset.url!);
      }),
    );
  }
  q("#nd-lookup").addEventListener("click", () => {
    lookedUp = "";
    lookup();
  });
  doiIn.addEventListener("change", lookup);
  doiIn.addEventListener("input", () => {
    if (doiIn.value.trim() !== lookedUp) create.disabled = true;
  });
  doiIn.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      lookup();
    }
  });
  q("#nd-folder").addEventListener("click", async () => {
    const dir = await host.chooseFolder(folderIn.value);
    if (dir) {
      folderIn.value = dir;
      folderTouched = true;
    }
  });
  q<HTMLFormElement>("form").addEventListener("submit", async (e) => {
    if ((e.submitter as HTMLButtonElement | null)?.value !== "create") return;
    e.preventDefault();
    if (!work || !jats?.available) return;
    if (!folderIn.value.trim()) return err("Choose a folder for the package.");
    create.disabled = true;
    create.textContent = "Creating…";
    err("");
    try {
      const track = q("[name=track]:checked").value as PackageTrack;
      const r = await creating(dlg, () => host.createPackage({ doi: work!.doi, folder: folderIn.value.trim(), track }));
      dlg.close("create");
      openPackage(r.id);
    } catch (e2) {
      if (e2 instanceof ApiError && e2.code === "cancelled") return dlg.close("cancel");
      create.disabled = false;
      create.textContent = "Create";
      err((e2 as Error).message);
    }
  });
}

/** How a PDF will be read: with Docling, sections and tables keep their structure; without it, a PDF is plain text.
 * Offers to install Docling (into the app's data folder; nothing to type, no restart) and shows its progress with
 * the same bar as creating a package: one segment per step, the running one filling over the minutes a step takes. */
function doclingPanel(p: HTMLElement, dlg: HTMLDialogElement) {
  let timer: number | undefined;
  const clock = (ms: number) => `${Math.floor(ms / 60000)}:${String(Math.floor(ms / 1000) % 60).padStart(2, "0")}`;
  const fill = (ms: number) => 0.05 + 0.9 * (1 - Math.exp(-ms / 150_000)); // a step takes minutes; never quite full
  const show = (st: DoclingStatus) => {
    p.hidden = false;
    if (st.available && !st.running) {
      p.className = "nf-pdf ready";
      p.innerHTML = `<span class="ok-mark">✓</span> PDFs are read with Docling, which keeps sections and tables’ rows and columns.`;
    } else if (st.running) {
      p.className = "nf-pdf box";
      const segs = Array.from({ length: st.steps }, (_, i) => i + 1 < st.stepNo ? `<span class="done"></span>`
        : i + 1 === st.stepNo ? `<span class="now" style="--pct: ${(fill(st.stepElapsed) * 100).toFixed(1)}%"></span>` : "<span></span>").join("");
      const pct = Math.round(((st.stepNo - 1 + fill(st.stepElapsed)) / st.steps) * 100);
      p.innerHTML = `<h4>Installing Docling</h4>
        <div class="progress"><div class="progress-bar" role="progressbar" aria-label="Installing Docling" aria-valuemin="0" aria-valuemax="100"
            aria-valuenow="${pct}" aria-valuetext="${esc(`Step ${st.stepNo} of ${st.steps}: ${st.step ?? ""}`)}">${segs}</div>
          <p class="progress-label"><span class="spinner"></span><span class="progress-name">${esc(st.step ?? "")}…</span>
            <span class="muted">step ${st.stepNo} of ${st.steps} · ${clock(st.elapsed)}</span></p></div>
        <p class="hint">You can carry on or close this window; PDFs use Docling as soon as it’s ready.
          <button type="button" class="ghost" data-dl="cancel">Cancel</button></p>`;
    } else {
      p.className = "nf-pdf box";
      p.innerHTML = `<h4>Preserve PDF tables with Docling</h4>
        <p>Without Docling, PDFs are read as plain text and tables lose their structure (DOCX and Markdown don’t need it).</p>`
        + (st.oldCommand
          ? `<p class="hint">Found <code>docling</code> ${esc(st.oldCommand)}, which is older than ${esc(st.minVersion)}. Upgrade with <code>uv tool upgrade docling</code> and restart${st.canInstall ? ", or install Docling here" : ""}.</p>`
          : "")
        + (st.configured
          ? `<p class="hint">Your custom <code>[converters.docling] argv</code> in Settings → Backend cannot run. Fix or remove it there to install Docling here.</p>`
          : st.canInstall
          ? `<p class="row"><button type="button" class="primary" data-dl="install">Install Docling</button><span class="hint">~1.7 GB download · 5–10 min · no restart</span></p>`
          : st.oldCommand ? "" : `<p class="hint">Install with <code>uv tool install docling</code>, then restart ReproCrowd.</p>`)
        + (st.error ? `<details class="warn-inline"><summary>${/Connection refused|ProxyError|ConnectError|Name or service|nodename|timed out|getaddrinfo|Network is unreachable/i.test(st.error)
            ? "Download failed: check your internet connection or proxy and try again."
            : "Install didn’t finish. Try again or see the log."}</summary><pre class="mono">${esc(st.error.slice(-1500))}</pre></details>` : "");
    }
    clearTimeout(timer);
    if (st.running && dlg.open) timer = window.setTimeout(refresh, 1000);
  };
  let running = false;
  const refresh = () => host.doclingStatus()
    .then((st) => { running = st.running; show(st); })
    .catch(() => { clearTimeout(timer); if (running && dlg.open) timer = window.setTimeout(refresh, 2000); }); // keep following an install
  p.addEventListener("click", async (e) => {
    const act = (e.target as HTMLElement).closest<HTMLButtonElement>("[data-dl]")?.dataset.dl;
    if (act === "install") await host.installDocling().catch((err) => showError("Installing Docling", err));
    else if (act === "cancel") await host.cancelDoclingInstall().catch(() => {});
    if (act) refresh();
  });
  dlg.addEventListener("close", () => clearTimeout(timer));
  refresh();
}

/** A reproduction from a paper the user already has on disk: a PDF, DOCX or Markdown file. Auto-detects a DOI when present. */
function newFileDialog(initial?: { doi?: string; track?: PackageTrack }) {
  const dlg = modal("dlg-new", `<form method="dialog">
    <h3>New from file</h3>
    <p class="hint">Extract text from a local PDF, DOCX, or Markdown file (no JATS XML required).</p>
    <p class="hint small">Add the paper's DOI if it has one: it fetches the bibliographic metadata from OpenAlex, is checked against the file, and links a published reproduction to the paper. To publish the reproduction later (Zenodo, GitHub pilots), you declare that you may share its results; the paper file itself is never uploaded. If you use AI features, your provider may receive paper text and other project material.</p>
    <label>Paper file <span class="row"><input name="file" placeholder="paper.pdf, paper.docx, or paper.md" spellcheck="false" /><button type="button" id="nf-file">Choose…</button></span></label>
    <label>Paper DOI <span class="muted">(optional; auto-detected when present)</span> <span class="row"><input name="doi" placeholder="10.1371/journal.pbio.1002106 or https://doi.org/…" spellcheck="false" /><button type="button" id="nf-lookup">Look up</button></span></label>
    <p id="nf-doi-note" class="hint" hidden></p>
    <div id="nf-work" class="work-box" hidden></div>
    <div id="nf-records" hidden></div>
    ${TRACK_CHOICES}
    <label>Save the reproduction in <span class="row"><input name="folder" spellcheck="false" /><button type="button" id="nf-folder">Choose…</button></span></label>
    <p class="hint">A new or empty folder: ReproCrowd keeps everything for this reproduction there (the paper’s text, data, code and results).</p>
    <div class="nf-pdf" hidden></div>
    <div class="nd-progress" hidden></div>
    <p class="nd-error warn-inline" hidden></p>
    <menu><button value="cancel" formnovalidate>Cancel</button><button value="create" class="primary" id="nf-create" disabled>Create</button></menu></form>`);
  const q = <T extends HTMLElement = HTMLInputElement>(s: string) => dlg.querySelector<T>(s)!;
  const fileIn = q("[name=file]");
  const doiIn = q("[name=doi]");
  const folderIn = q("[name=folder]");
  const create = q<HTMLButtonElement>("#nf-create");
  const doiNote = q<HTMLElement>("#nf-doi-note");
  const workBox = q<HTMLElement>("#nf-work");
  const recBox = q<HTMLElement>("#nf-records");
  let work: Work | undefined;
  let folderTouched = false;
  let doiTouched = false;
  let autoDetectedDoi = "";
  let lookedUp = "";
  let lookupSeq = 0;
  let detectSeq = 0;
  if (initial?.track) {
    const r = dlg.querySelector<HTMLInputElement>(`[name=track][value="${initial.track}"]`);
    if (r) r.checked = true;
  }
  const err = (msg: string) => {
    q<HTMLElement>(".nd-error").textContent = msg;
    q<HTMLElement>(".nd-error").hidden = !msg;
  };
  const setDoiNote = (msg: string) => {
    doiNote.textContent = msg;
    doiNote.hidden = !msg;
  };
  const canCreate = () => {
    create.disabled = !(fileIn.value.trim() && folderIn.value.trim());
  };
  const suggestFrom = async (seed: string) => {
    if (!folderTouched && seed.trim()) {
      const suggested = await host.suggestFolder(seed).catch(() => folderIn.value);
      if (!folderTouched) folderIn.value = suggested;
      canCreate();
    }
  };
  async function lookupDoi() {
    const raw = doiIn.value.trim();
    if (!raw) {
      lookedUp = "";
      work = undefined;
      workBox.hidden = recBox.hidden = true;
      return;
    }
    if (raw === lookedUp) return;
    lookedUp = raw;
    const n = ++lookupSeq;
    work = undefined;
    workBox.hidden = false;
    recBox.hidden = true;
    workBox.innerHTML = `<span class="muted">Looking up ${esc(raw)} in OpenAlex…</span>`;
    try {
      const resolved = await host.lookupDoi(raw);
      if (n !== lookupSeq || doiIn.value.trim() !== raw) return;
      work = resolved;
    } catch (e) {
      if (n !== lookupSeq || doiIn.value.trim() !== raw) return;
      workBox.innerHTML = `<span class="warn-inline">${esc((e as Error).message)}</span>`;
      return;
    }
    workBox.innerHTML = `<b class="serif">${esc(work.title ?? "(no title)")}</b><br><span class="small">${esc(work.authors.slice(0, 5).join(", "))}${work.authors.length > 5 ? " et al." : ""}${work.year ? ` (${work.year})` : ""}${work.venue ? ` · <i>${esc(work.venue)}</i>` : ""}</span>
      <br><span class="small muted">${work.open_access ? "Open access" : "Not open access"}${work.license ? ` · licence ${esc(work.license)}` : ""}</span>`;
    await suggestFrom(work.doi);
    const [records, pilots] = await Promise.all([
      host.zenodoRecords(work.doi).catch(() => [] as ZenodoRecord[]),
      host.pilotRecords(work.doi).catch(() => [] as PilotRecord[]),
    ]);
    if (n !== lookupSeq || !(records.length || pilots.length)) return;
    recBox.hidden = false;
    const zenodo = records.length
      ? `Already on Zenodo: ${records.length} ReproCrowd record${records.length > 1 ? "s" : ""} for this paper — ${records.map((r) => `<a href="#" data-url="${esc(r.url)}">${esc(r.creators.join("; ") || "record")}, ${esc(r.published ?? "")}</a>`).join(" · ")}.`
      : "";
    const github = pilots.length
      ? `Pilots on GitHub (unreviewed): ${pilots.length} reproduction${pilots.length > 1 ? "s" : ""} of this paper — ${pilots.map((p) => `<a href="#" data-url="${esc(p.url)}">${pilotLabel(p)}</a>`).join(" · ")}.`
      : "";
    recBox.innerHTML = `<p class="notice small">${[zenodo, github].filter(Boolean).join("<br>")} You can still make your own.</p>`;
    recBox.querySelectorAll<HTMLElement>("[data-url]").forEach((a) =>
      a.addEventListener("click", (e) => {
        e.preventDefault();
        host.openUrl(a.dataset.url!);
      }),
    );
  }
  async function detectFromFile(filePath: string) {
    const p = filePath.trim();
    if (!p || doiTouched) return;
    const n = ++detectSeq;
    setDoiNote("Checking the file for a DOI…");
    try {
      const res = await host.detectDoi(p);
      if (n !== detectSeq || doiTouched) return;
      if (res.doi) {
        autoDetectedDoi = res.doi;
        doiIn.value = res.doi;
        setDoiNote(res.source === "pdf_metadata"
          ? "Detected from PDF metadata. Edit or clear if incorrect."
          : "Detected from the opening text. Edit or clear if incorrect.");
        lookedUp = "";
        void lookupDoi();
      } else {
        if (autoDetectedDoi && doiIn.value.trim() === autoDetectedDoi) {
          doiIn.value = "";
          lookedUp = "";
          work = undefined;
          workBox.hidden = recBox.hidden = true;
        }
        autoDetectedDoi = "";
        setDoiNote("No DOI detected in this file. Add one above if this is a published paper, or leave blank for a draft.");
      }
    } catch {
      if (n === detectSeq && !doiTouched) setDoiNote("");
    }
  }
  fileIn.addEventListener("input", canCreate);
  fileIn.addEventListener("change", () => {
    const p = fileIn.value.trim();
    if (p) void detectFromFile(p);
  });
  doiIn.addEventListener("input", () => {
    doiTouched = true;
    autoDetectedDoi = "";
    setDoiNote("");
    if (doiIn.value.trim() !== lookedUp) {
      lookedUp = "";
      lookupSeq++;
      work = undefined;
      if (!doiIn.value.trim()) workBox.hidden = recBox.hidden = true;
    }
  });
  doiIn.addEventListener("change", () => void lookupDoi());
  doiIn.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      void lookupDoi();
    }
  });
  q("#nf-lookup").addEventListener("click", () => {
    lookedUp = "";
    void lookupDoi();
  });
  doclingPanel(q<HTMLElement>(".nf-pdf"), dlg);
  folderIn.addEventListener("input", () => {
    folderTouched = true;
    canCreate();
  });
  q("#nf-file").addEventListener("click", async () => {
    const f = await host.chooseFile();
    if (!f) return;
    fileIn.value = f;
    if (!doiIn.value.trim() || doiIn.value.trim() === autoDetectedDoi) doiTouched = false;
    await suggestFrom((doiTouched ? work?.doi : undefined) || f.split(/[\\/]/).pop()!.replace(/\.[^.]+$/, "") || "paper");
    canCreate();
    void detectFromFile(f);
  });
  q("#nf-folder").addEventListener("click", async () => {
    const dir = await host.chooseFolder(folderIn.value);
    if (dir) {
      folderIn.value = dir;
      folderTouched = true;
      canCreate();
    }
  });
  if (initial?.doi) {
    doiIn.value = initial.doi;
    doiTouched = true;
    void lookupDoi();
  }
  q<HTMLFormElement>("form").addEventListener("submit", async (e) => {
    if ((e.submitter as HTMLButtonElement | null)?.value !== "create") return;
    e.preventDefault();
    if (!fileIn.value.trim() || !folderIn.value.trim()) return;
    create.disabled = true;
    create.textContent = "Creating…";
    err("");
    try {
      const track = q("[name=track]:checked").value as PackageTrack;
      const doi = (work?.doi ?? doiIn.value.trim()) || undefined;
      const r = await creating(dlg, () => host.createPackageFromFile({ path: fileIn.value.trim(), folder: folderIn.value.trim(), track, doi }));
      dlg.close("create");
      // Before opening it: opening reloads the window.
      if (r.notes?.length) await choose("The paper’s text", r.notes.map((n) => `<p>${esc(n)}</p>`).join(""), [["ok", "Open the package", "primary"]]);
      openPackage(r.id);
    } catch (e2) {
      if (e2 instanceof ApiError && e2.code === "cancelled") return dlg.close("cancel");
      create.disabled = false;
      create.textContent = "Create";
      err((e2 as Error).message);
    }
  });
}
