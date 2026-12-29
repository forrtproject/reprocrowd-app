// The paper's page (#paper=<folder>): its header, materials, extraction and checks. A check opens in place, below its own
// heading (check-view.ts); several can be open at once. What describes the paper is redrawn part by part around them.
// The sidebar shows "← Home" and the outline of the page, with an open check's stages under it.
import { ApiError, host } from "./api";
import { CheckView } from "./check-view";
import { watchConnection } from "./connection";
import { groupProvenanceMode, libraryGroupKey } from "./library-list";
import { OpenPackage } from "./open-package";
import { keepPlace, Outline, type OutlineItem } from "./outline";
import { bindPaperHeader, extractMetaFields, paperHeaderHtml, provenancePillHtml, type PaperHeaderInfo } from "./paper-header";
import { confirmVoidPureAi, PURE_AI_VOIDING_LABEL } from "./pure-ai-guard";
import { INLINE, selectorOf } from "./panel";
import { BACKEND_CONFIG_SAVED } from "./settings";
import { confirmExtractionChange, RUN_AGAIN } from "./shared-extraction";
import { mountShell } from "./shell";
import { startUpdateBanner, syncSandboxRibbon } from "./shell-chrome";
import type { SidebarStage } from "./sidebar";
import type { ViewKind } from "./repro/wizard";
import type { Check, ExtractionStatus, Go, Paper, ProvenanceMode } from "./types";
import { confirmDialog, esc, plural, showError } from "./util";

const checks: { key: Check; title: string; question: string; needs: string }[] = [
  { key: "computational", title: "Computational", question: "Do the authors’ scripts reproduce the results?", needs: "Scripts, required inputs and a suitable runtime. You approve execution separately." },
  { key: "descriptive", title: "Descriptive", question: "Do the scripts implement the methods described?", needs: "Paper and scripts only. An optional AI assessment that runs no study code." },
  { key: "recreation", title: "Recreation", question: "Can an independent analysis recover the results?", needs: "Paper and study data. The authors’ implementation stays separate." },
];

/** Statuses that ask the person to act (paused, failed and interrupted are the automated workflow's, named as its card names them). */
const WARN = new Set(["blocked", "stale", "paused", "failed", "interrupted"]);

/** Display metadata for the paper-level extraction stage badge. */
export function extractionBadge(ext: ExtractionStatus): { label: string; cls: string } {
  const label = ext.status === "paused" ? "needs you" : ext.status.replaceAll("_", " ");
  const cls = WARN.has(ext.status) ? "warn-badge" : ext.status === "completed" ? "ok-badge" : ext.status === "running" ? "job-running" : "";
  return { label, cls };
}

export function choices(selected: Check[]) {
  return `<fieldset class="track-choices"><legend>What would you like to check?</legend>
    ${checks.map(({ key, title, question, needs }) => `<label class="inline"><input name="check" type="checkbox" value="${key}" aria-describedby="hint-${key}" ${selected.includes(key) ? "checked" : ""} />
      <b>${title}</b> · ${question}</label><p class="hint" id="hint-${key}">${needs}</p>`).join("")}
    <p role="alert" class="empty-choice warn-inline">Choose at least one check.</p>
  </fieldset>`;
}

export const chosen = (el: HTMLElement) => Array.from(el.querySelectorAll<HTMLInputElement>("[name=check]:checked"), (x) => x.value as Check);

/** What opens in place on the paper's page. */
export type Place = "extraction" | Check;
const PLACES: Place[] = ["extraction", "computational", "descriptive", "recreation"];
const KIND: Record<Place, ViewKind> = { extraction: "extraction", computational: "workflow", descriptive: "assessment", recreation: "workflow" };
export const sectionId = (place: Place) => (place === "extraction" ? "section-extraction" : `section-check-${place}`);

/** Which places of a paper are open is remembered on this computer. */
const openKey = (folder: string) => `open:${folder}`;
export function rememberOpen(folder: string, places: Place[]) {
  try {
    localStorage.setItem(openKey(folder), JSON.stringify(places));
  } catch { /* it only saves a click */ }
}
function rememberedOpen(folder: string): Place[] {
  try {
    const saved = JSON.parse(localStorage.getItem(openKey(folder)) ?? "[]");
    return PLACES.filter((p) => saved.includes(p));
  } catch {
    return [];
  }
}

/** The package a place works on; none for a check whose files haven't been added yet. */
export function packageOf(paper: Pick<Paper, "packages" | "extraction">, place: Place): string | null {
  if (place === "extraction") return paper.extraction?.package_id ?? null;
  return paper.packages[place === "recreation" ? "recreation" : "original_code"]?.id ?? null;
}

/** Scripts go only to the authors’ workspace. Study inputs can change both tracks. */
export function affectsPureAiCheck(paper: Pick<Paper, "packages">, role: "code" | "data", modes: ReadonlyMap<string, ProvenanceMode | null>) {
  const { original_code, recreation } = paper.packages;
  return [original_code, role === "data" ? recreation : null].some((pkg) => pkg && modes.get(pkg.id) === "pure_ai");
}

export function openPaper(folder: string) {
  location.hash = new URLSearchParams({ paper: folder }).toString();
  location.reload();
}

/** Pure helper: what an extraction holds, without the kinds it has none of. */
export function extractionCounts(ext: ExtractionStatus): string {
  return ([[ext.target_count, "target"], [ext.bundle_count, "bundle"], [ext.same_result_groups, "same-result link"], [ext.main_claims_count, "main claim"]] as const)
    .filter(([n]) => n > 0).map(([n, noun]) => plural(n, noun)).join(" · ");
}

export interface CancelExtractionDeps {
  cancelOnBackend: () => Promise<{ cancelled?: boolean } | undefined>;
  sleep: (ms: number) => Promise<void>;
  say: (text: string) => void;
  retryDelayMs?: number;
  maxRetries?: number;
}

/** Tracks an in-flight paper extraction launch so Cancel before backend registration aborts it cleanly. */
export class ExtractionRunGuard {
  token = 0;
  running = false;
  cancelRequested = false;
  startedOnBackend = false;

  begin(): number {
    this.token += 1;
    this.running = true;
    this.cancelRequested = false;
    this.startedOnBackend = false;
    return this.token;
  }

  isActive(token: number): boolean {
    return this.token === token;
  }

  shouldAbortBeforeStart(token: number): boolean {
    return this.cancelRequested || this.token !== token;
  }

  markStartedOnBackend(token: number): boolean {
    if (this.shouldAbortBeforeStart(token)) return false;
    this.startedOnBackend = true;
    return true;
  }

  finish(token: number): boolean {
    if (this.token !== token) return false;
    this.running = false;
    this.cancelRequested = false;
    this.startedOnBackend = false;
    return true;
  }

  async requestCancel(deps: CancelExtractionDeps): Promise<"aborted_before_start" | "cancelled" | "not_cancelled"> {
    if (this.running) this.cancelRequested = true;
    if (this.running && !this.startedOnBackend) {
      deps.say("Cancelling before start…");
      return "aborted_before_start";
    }
    const token = this.token;
    const delayMs = deps.retryDelayMs ?? 150;
    const maxRetries = deps.maxRetries ?? 6;
    for (let attempt = 0; attempt <= maxRetries; attempt++) {
      const res = await deps.cancelOnBackend();
      if (res?.cancelled) {
        deps.say("Cancellation requested…");
        return "cancelled";
      }
      if (!this.running || !this.cancelRequested || this.token !== token) {
        return "not_cancelled";
      }
      if (attempt < maxRetries) {
        await deps.sleep(delayMs);
        if (!this.running || !this.cancelRequested || this.token !== token) {
          return "not_cancelled";
        }
      }
    }
    return "not_cancelled";
  }
}

export function extractionSectionHtml(paper: Paper, opts: { running?: boolean; open?: boolean } = {}): string {
  const ext = paper.extraction;
  if (!ext) {
    return `<section class="ed-section extraction-card extraction-legacy" aria-label="Extraction">
      <p class="small muted">This paper was made before its checks shared one extraction. Each check has its own targets.</p>
    </section>`;
  }
  const running = opts.running || ext.status === "running";
  // Open, its stages below have the other buttons.
  const badge = extractionBadge(running ? { ...ext, status: "running" } : ext);
  const counts = extractionCounts(ext);
  // One highlighted button: the step that comes next.
  const next = running ? "" : !ext.target_count || ext.status === "stale" ? "run" : "open";
  const wait = running
    ? `<p class="small muted" role="status"><span class="spinner" aria-hidden="true"></span> ${esc(ext.stage ? `Running (${ext.stage.replaceAll("_", " ")})…` : "Running paper extraction…")}</p>`
    : "";
  return `<section class="ed-section extraction-card" aria-label="Extraction">
    <div class="paper-header">
      <div>
        <p class="small"><span class="badge ${badge.cls}">${esc(badge.label)}</span>${counts ? ` <span class="muted">${esc(counts)}</span>` : ""}</p>
      </div>
      <div class="actions">
        ${running
          ? `<button id="ext-cancel">Cancel</button>`
          : opts.open ? "" : `<button id="ext-run" class="${next === "run" ? "primary " : ""}llm-action">${ext.target_count ? "Run again" : "Run extraction"}</button>`}
        <button id="ext-open" aria-expanded="${!!opts.open}"${next === "open" && !opts.open ? ` class="primary"` : ""}>${opts.open ? "Close" : "Open"} extraction</button>
      </div>
    </div>
    ${ext.detail && !running ? `<p class="small">${esc(ext.detail)}</p>` : ""}
    ${wait}
  </section>`;
}

/** Pure helper: a check's icon in the sidebar. A check that is ready hasn't run yet, so it isn't ticked. */
export function checkStateOf(status: Paper["checks"][Check]["status"]): SidebarStage["state"] {
  if (status === "running") return "running";
  if (status === "in_progress") return "part";
  if (status === "completed") return "done";
  if (status === "failed") return "bad";
  if (status === "blocked" || status === "paused" || status === "interrupted" || status === "cancelled") return "need";
  if (status === "stale") return "stale";
  return "todo";
}

function extractionStateOf(ext: ExtractionStatus | null | undefined, running: boolean): SidebarStage["state"] {
  if (!ext) return "done";
  if (running || ext.status === "running") return "running";
  if (ext.status === "completed") return "done";
  if (ext.status === "stale") return "stale";
  if (ext.status === "failed") return "bad";
  if (ext.status === "paused" || ext.status === "interrupted" || ext.status === "cancelled") return "need";
  return "todo";
}

function checkHead(paper: Paper, { key, title, question, needs }: typeof checks[number], open: boolean, provenance: ProvenanceMode | null) {
  const { status, detail, badge, attempts, evidence, coverage } = paper.checks[key];
  const selected = !!paper.selected?.includes(key);
  const pkg = paper.packages[key === "recreation" ? "recreation" : "original_code"];
  const action = open ? "Close" : key === "descriptive" ? evidence ? "Review assessment" : "Open assessment" : "Open workflow";
  const addScripts = key === "descriptive" && status === "blocked" && pkg && paper.checks[key].needs_scripts;
  const level = badge ? { earned: "Earned", partial: "Partial", not_earned: "Not earned", not_assessed: "Not assessed" }[badge.level] : "";
  return `<div class="check-row">
    <div class="check-copy" title="${esc(needs)}">
      <h2>${title}</h2>
      <p>${question}</p>
    </div>
    <div class="check-result">
      <span class="badge ${WARN.has(status) ? "warn-badge" : badge?.level === "earned" || (status === "completed" && !badge) ? "ok-badge" : ""}">${status === "paused" ? "needs you" : !selected && status === "skipped" ? "not added" : status.replaceAll("_", " ")}</span>
      ${provenance ? provenancePillHtml(provenance) : ""}
      ${level ? `<span class="small"> ${level}</span>` : ""}
      ${badge?.machine && key !== "computational" ? '<span class="small muted"> · Machine assessed</span>' : ""}
      ${badge ? `<p>${esc(badge.line)}</p>` : ""}
      ${detail && detail !== badge?.line ? `<p class="small">${esc(detail)}</p>` : ""}
      ${coverage ? `<p class="small">${esc(coverage)}</p>` : ""}
      ${attempts && !open ? `<p class="small">${esc(attempts)}</p>` : ""}
    </div>
    <div class="actions">
      ${!selected ? `<button data-add="${key}">Add ${title}</button>` : ""}
      ${addScripts ? '<button data-input="code" class="primary">Add author scripts…</button>' :
        selected || open || (key === "descriptive" && evidence) ? `<button class="${open ? "" : "primary"}" data-work="${key}" aria-expanded="${open}" aria-label="${action} · ${title}" ${pkg ? "" : "disabled"}>${action}</button>` : ""}
      ${evidence && key !== "descriptive" && !open ? `<button data-report="${key}" aria-label="Report and coverage · ${title}">Report &amp; coverage</button>` : ""}
    </div></div>`;
}

export async function start(folder: string) {
  let leaving = false;
  const leave = async (hash: string) => {
    leaving = true;
    await OpenPackage.saveAll();
    await host.openLibrary().catch(() => {});
    location.hash = hash;
    location.reload();
  };
  const goHome = () => void leave("");
  const goPackage = (id: string) => void leave(`pkg=${encodeURIComponent(id)}`);
  const goPaper = (path: string) => void leave(new URLSearchParams({ paper: path }).toString());
  /** Start again with new settings, at the same place. */
  const AT = "at";
  const reload = async () => {
    if (leaving) return;
    leaving = true;
    await OpenPackage.saveAll();
    sessionStorage.setItem(AT, JSON.stringify({ folder, id: outline.active }));
    location.reload();
  };

  const shell = mountShell({
    onHome: goHome,
    onOpenPaper: goPaper,
    onOpenPackage: goPackage,
    onOpenFolder: async () => {
      try {
        const item = await host.adoptFolder();
        if (typeof item === "string") goPackage(item);
        else if (item) goPaper(item.paper);
      } catch (e) {
        showError("Opening the folder", e);
      }
    },
    onOpenExample: async () => {
      try {
        const examples = await host.listExamples().catch(() => []);
        if (!examples.length) return showError("Opening the example", "No bundled examples are available.");
        goPackage(await host.openExample(examples[0].id));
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
      goHome();
    },
    onConfigChanged: (reconnect, source) => {
      if (reconnect) return void reload();
      void syncSandboxRibbon(shell.ribbon);
      void shell.sidebar.refreshAccount();
      if (source === "llm") return void aiChanged();
      views.get("computational")?.render();
    },
  });

  void syncSandboxRibbon(shell.ribbon);
  startUpdateBanner(shell.updateBanner);

  const outline = new Outline(shell.scroll, shell.sidebar);
  shell.sidebar.setScope({ groupKey: folder, stages: [], onStageClick: (id) => outline.click(id) });

  let paper!: Paper;
  let busy = false;
  const extGuard = new ExtractionRunGuard();
  let pollTimer: number | undefined;
  let notice = "";
  let loads = 0;
  let shown = "";
  let disposeHeader: (() => void) | null = null;
  let headerInfo!: PaperHeaderInfo;
  let provenances = new Map<string, ProvenanceMode | null>();
  /** The places opened since the page was; a closed one keeps its view, so that nothing typed is lost. */
  const views = new Map<Place, CheckView>();
  const open = new Set<Place>();

  shell.thread.innerHTML = `<p class="muted" role="status"><span class="spinner" aria-hidden="true"></span> Opening paper…</p>`;
  const drawSkeleton = () => {
    const place = (p: Place) => `<section class="ph-place" id="${sectionId(p)}" data-place="${p}"${p === "extraction" ? "" : ` data-check="${p}"`}><div class="ph-part"${p === "extraction" ? ` ${INLINE}` : ""}></div><div class="wf" hidden></div></section>`;
    shell.thread.innerHTML = `<div class="paper-home dossier">
      <div class="ph-part" id="ph-header"></div>
      <div class="ph-part" id="section-materials"></div>
      ${place("extraction")}
      <div class="ph-part" id="section-checks"></div>
      ${checks.map((c) => place(c.key)).join("")}
    </div>`;
  };
  const part = (id: string) => shell.thread.querySelector<HTMLElement>(`#${id}`)!;
  const placeEl = (p: Place) => part(sectionId(p));
  const head = (p: Place) => placeEl(p).querySelector<HTMLElement>(":scope > .ph-part")!;
  const isOpen = (p: Place) => open.has(p);

  // ---------- drawing ----------

  /** Draw what describes the paper. The open checks between these parts are left alone. */
  const draw = () => {
    if (!shell.thread.querySelector(".paper-home")) drawSkeleton();
    const ext = paper.extraction;

    const inParts = document.activeElement?.closest(".ph-part") && shell.thread.contains(document.activeElement);
    const focused = inParts ? selectorOf(document.activeElement!, shell.thread) : "";
    const put = (el: HTMLElement, html: string) => keepPlace(shell.scroll, el, () => { el.innerHTML = html; });

    disposeHeader?.();
    put(part("ph-header"), paperHeaderHtml(headerInfo));
    disposeHeader = bindPaperHeader(part("ph-header"), shell.main, shell.scroll, headerInfo);

    const materials = (role: "code" | "data", label: string, help: string) => {
      const n = role === "code" ? paper.scripts : paper.data_files;
      const hasPkg = !!paper.packages[role === "code" ? "original_code" : "recreation"];
      return `<div class="mat-col">
        <p class="mat-head" title="${esc(help)}"><strong>${label}</strong> <span class="small muted">${n ? plural(n, "file") : "none yet"}</span></p>
        <div class="mat-actions">
          <button data-input="${role}">Add ${role === "code" ? "scripts" : "data"}…</button>
          <button data-input="${role}" data-directory aria-label="Add folder of ${label.toLowerCase()}">Add folder…</button>
          <button class="ghost" data-manage="${role === "code" ? "computational" : "recreation"}"${hasPkg ? "" : ` aria-disabled="true"`}>Review files</button>
        </div>
      </div>`;
    };
    put(part("section-materials"), `<div class="sep">Paper &amp; Materials</div>
      <section class="ed-section materials" aria-label="Materials">
        ${materials("code", "Author scripts", "For computational and descriptive checks only. Include mixed projects here.")}
        ${materials("data", "Study data", "Shared between workflows. Add only study data here.")}
      </section>
      <p class="small" role="status" id="paper-notice">${esc(notice || (!paper.selected ? "Saved choices could not be read. Choose checks again."
        : !paper.selected.length ? "Add the checks you want below. Adding one starts no models or scripts." : ""))}</p>`);
    put(head("extraction"), `<div class="sep">Extraction</div>${extractionSectionHtml(paper, { running: extGuard.running, open: isOpen("extraction") })}`);
    put(part("section-checks"), `<div class="sep">Checks <button type="button" id="choose-checks" class="ghost small-btn sep-action">Change checks</button></div><div id="checks-panel"></div>`);
    for (const c of checks) {
      const mode = provenances.get(packageOf(paper, c.key) ?? "") ?? null;
      // The paper's header says how it was made; a check only repeats that when it differs.
      put(head(c.key), checkHead(paper, c, isOpen(c.key), mode === headerInfo.provenance ? null : mode));
    }
    bind();
    drawOutline();
    if (focused) shell.thread.querySelector<HTMLElement>(focused)?.focus({ preventScroll: true });
  };

  const drawOutline = () => {
    const ext = paper.extraction;
    const stagesOf = (p: Place): OutlineItem[] => (isOpen(p) ? (views.get(p)?.stages ?? []).map((s) => ({ ...s, sub: true })) : []);
    outline.set([
      { id: "section-materials", label: "Paper & Materials", state: paper.scripts || paper.data_files ? "done" : "todo", detail: `${plural(paper.scripts, "script")} · ${plural(paper.data_files, "data file")}` },
      { id: sectionId("extraction"), label: "Extraction", state: extractionStateOf(ext, extGuard.running), detail: !ext ? "In each workflow" : ext.target_count ? plural(ext.target_count, "target") : extractionBadge(extGuard.running ? { ...ext, status: "running" } : ext).label },
      ...stagesOf("extraction"),
      ...checks.flatMap((c) => [{
        id: sectionId(c.key),
        label: c.title,
        state: checkStateOf(paper.checks[c.key].status),
        detail: paper.selected?.includes(c.key) ? paper.checks[c.key].status.replaceAll("_", " ") : "Not added",
      }, ...stagesOf(c.key)]),
    ]);
  };

  // ---------- opening a check in place ----------

  /** Open a check (or the extraction) below its heading, and go to one of its stages if asked. */
  const openPlace = async (p: Place, stage?: number) => {
    const id = packageOf(paper, p);
    if (!id) return;
    const el = placeEl(p).querySelector<HTMLElement>(":scope > .wf")!;
    const before = isOpen(p);
    open.add(p);
    el.hidden = false;
    placeEl(p).classList.add("is-open");
    if (!before) rememberOpen(folder, [...open]);
    let view = views.get(p);
    if (view && view.data.id === id) {
      if (!before) {
        view.pause(false);
        draw();
      }
      if (stage !== undefined) await view.go(stage);
      return;
    }
    view?.pause(true); // its package was replaced
    view = new CheckView(el, OpenPackage.of(id), {
      kind: KIND[p],
      scroller: shell.scroll,
      outline,
      prefix: `${p}-`,
      inPaper: true,
      leave: { label: "Close", go: () => closePlace(p) },
      onStages: drawOutline,
      onHeader: () => void follow(),
      openExtraction: () => {
        outline.go(sectionId("extraction"));
        void openPlace("extraction", 1);
      },
      onAiChanged: aiChanged,
    });
    views.set(p, view);
    draw();
    el.style.minHeight = `${shell.scroll.clientHeight}px`; // room to bring its heading to the top while it loads
    await view.start(stage);
    el.style.minHeight = "";
  };
  const closePlace = (p: Place) => {
    open.delete(p);
    rememberOpen(folder, [...open]);
    views.get(p)?.pause(true);
    placeEl(p).querySelector<HTMLElement>(":scope > .wf")!.hidden = true;
    placeEl(p).classList.remove("is-open");
    draw();
  };
  const toggle = (p: Place) => {
    if (isOpen(p)) return closePlace(p);
    void openPlace(p);
    outline.go(sectionId(p));
  };

  // ---------- loading ----------

  const stopPoll = () => {
    clearTimeout(pollTimer);
    pollTimer = undefined;
  };

  /** Load the paper and draw it. `quiet`: nobody asked, so it is drawn only if something differs, and never over an open form. */
  const refresh = async (say = "", quiet = false) => {
    if (!quiet) loads++;
    const load = loads;
    stopPoll();

    const [fresh, allEntries] = await Promise.all([
      host.paper(folder),
      host.listPackages().catch(() => []),
    ]);
    if (load !== loads) return; // something else drew it meanwhile
    const title = fresh.title || folder.split(/[\\/]/).pop()!;

    const groupMembers = allEntries.filter((e) => libraryGroupKey(e) === folder || e.paper_path === folder);
    const provenance: ProvenanceMode | null = groupProvenanceMode(groupMembers);
    const anyPkg = fresh.packages.original_code?.id ?? fresh.packages.recreation?.id ?? fresh.extraction?.package_id ?? groupMembers[0]?.id ?? null;
    const doiFromList = groupMembers.map((m) => m.identifiers?.doi ?? (m.identifier?.scheme === "doi" ? m.identifier.value : "")).find(Boolean) ?? null;
    // The bibliographic fields are in the primary package's saved metadata.json, if there is one.
    const meta = anyPkg ? extractMetaFields(await host.packageMetadata(anyPkg).catch(() => null)) : {};
    if (load !== loads) return;

    const now = JSON.stringify([fresh, groupMembers, meta, extGuard.running]);
    if (quiet && (now === shown || formOpen())) return poll(fresh);
    shown = now;
    paper = fresh;
    if (!quiet) notice = say;
    document.title = `ReproCrowd — ${title}`;
    shell.mobileTitle.textContent = title;
    shell.mobileStatus.textContent = provenance === "pure_ai" ? "Full AI" : provenance === "edited_ai" ? "Edited AI" : "";
    provenances = new Map(groupMembers.map((m) => [m.id, groupProvenanceMode([m])]));
    headerInfo = {
      title,
      authors: meta.authors,
      year: meta.year,
      venue: meta.venue,
      doi: meta.doi ?? doiFromList,
      openAccess: meta.openAccess,
      license: meta.license,
      path: paper.path,
      revealPackageId: anyPkg,
      extraChipsHtml: groupMembers.some((m) => m.example) ? `<span class="tag" title="This is a bundled example reproduction">Example</span>` : undefined,
      provenance,
    };
    draw();
    poll(paper);
  };

  const formOpen = () => !!shell.thread.querySelector("#checks-panel")?.childElementCount || !!document.querySelector(".ph-part dialog[open]");

  /** While something runs, look again: its status can change without a file changing, e.g. when it is killed. */
  function poll(p: Paper) {
    stopPoll();
    if (extGuard.running || p.extraction?.status === "running" || Object.values(p.checks).some((c) => c.status === "running"))
      pollTimer = window.setTimeout(() => void follow(), 1500);
  }

  /** Follow changes made elsewhere: in the folder, by a running check, or while the window was in the background. */
  let following = false;
  let again = false;
  async function follow() {
    if (busy) return; // it loads the paper when it is done
    again = true;
    if (following) return;
    following = true;
    while (again) {
      again = false;
      await refresh("", true).catch(() => { pollTimer = window.setTimeout(() => void follow(), 5000); });
    }
    following = false;
  }

  /** The paper's AI settings, or the default they follow, changed. */
  function aiChanged() {
    return Promise.all([follow(), ...[...views.values()].map((view) => view.follow())]);
  }

  /** Changed files, by the package they are in. */
  const filesChanged = (paths: string[] | null) => {
    if (paths?.includes("paper-ai.json")) void aiChanged();
    else void follow();
    const inExtraction = !!paths?.some((x) => x.startsWith("extraction/"));
    // Not its jobs and records, which change all the time while it runs.
    const extracted = !!paths?.some((x) => /^extraction\/(?!jobs(\/|$)|llm-calls(\/|$)|\.reprocrowd(\/|$)|datapackage\.json$)/.test(x));
    for (const view of views.values()) {
      if (paths === null || !paths.length || paths.includes("")) {
        void view.filesChanged(paths === null ? null : paths);
        continue;
      }
      const root = view.data.info?.folder.replaceAll("\\", "/"), base = paper.path.replaceAll("\\", "/");
      if (!root?.startsWith(base)) continue;
      const below = root.slice(base.length).replace(/^\/+|\/+$/g, "") + "/";
      const own = paths.filter((x) => x.startsWith(below)).map((x) => x.slice(below.length));
      if (extracted && below !== "extraction/") own.push("targets.json"); // the checks use the extraction
      if (own.length || inExtraction) void view.filesChanged(own);
    }
  };

  function failed(e: unknown) {
    stopPoll();
    showError("Opening the paper", e);
    if (shell.thread.querySelector(".paper-home")) return; // what is shown stays
    shell.thread.innerHTML = `<div class="dossier"><p class="small muted" role="status">Couldn’t load this paper. See the details above or try again.</p><button type="button" id="paper-retry">Retry</button></div>`;
    shell.thread.querySelector("#paper-retry")!.addEventListener("click", () => void refresh().then(reopen).catch(failed));
  }

  // ---------- what the buttons do ----------

  const say = (text: string) => {
    notice = text;
    const el = shell.thread.querySelector<HTMLElement>("#paper-notice");
    if (el) el.textContent = text;
  };
  const update = async (task: () => Promise<string>) => {
    if (busy) return;
    busy = true;
    shell.thread.querySelectorAll<HTMLButtonElement>(".ph-part button").forEach((b) => (b.disabled = true));
    say("Updating paper…");
    try {
      await refresh(await task());
    } catch (e) {
      showError("Updating the paper", e);
      await refresh().catch(failed);
    } finally {
      busy = false;
    }
  };
  const select = (list: Check[], key?: Check) => update(async () => {
    await host.selectChecks(folder, list);
    return "Checks saved. Existing evidence is unchanged.";
  }).then(() => { if (key) head(key).querySelector<HTMLButtonElement>("[data-work]")?.focus({ preventScroll: true }); });

  const bind = () => {
    const on = <T extends HTMLElement = HTMLButtonElement>(selector: string, fn: (el: T) => void) =>
      shell.thread.querySelectorAll<T>(selector).forEach((el) => {
        if (el.closest(".ph-part")) el.addEventListener("click", () => fn(el));
      });
    const ext = paper.extraction;
    on("#ext-open", () => toggle("extraction"));
    on("#ext-run", async () => {
      if (extGuard.running || !ext) return;
      let go: Go | null;
      try {
        go = await confirmExtractionChange(await host.sharedExtraction(ext.package_id), RUN_AGAIN);
      } catch (e) {
        return showError("Checking which checks use the extraction", e);
      }
      if (!go || extGuard.running) return;
      const token = extGuard.begin();
      await refresh("Running paper extraction…").catch(() => {});
      if (extGuard.shouldAbortBeforeStart(token)) {
        if (extGuard.finish(token)) await refresh("Extraction cancelled.").catch(failed);
        return;
      }
      try {
        await host.aiSettings(ext.package_id); // takes over what an earlier version kept on this computer
        if (!extGuard.markStartedOnBackend(token)) {
          if (extGuard.finish(token)) await refresh("Extraction cancelled.").catch(failed);
          return;
        }
        const res = await host.runPaperExtraction(folder, {}, go);
        if (!extGuard.finish(token)) return;
        await refresh(res.warnings.length ? `Extraction finished with warnings: ${res.warnings.join(" · ")}` : `Extraction complete (${plural(res.result.targets.length, "target")}).`);
      } catch (e) {
        const wasCancelled = extGuard.isActive(token) && extGuard.cancelRequested;
        if (!extGuard.finish(token)) return;
        if (wasCancelled || (e instanceof ApiError && e.code === "llm_call_cancelled")) {
          await refresh("Extraction cancelled.").catch(failed);
          return;
        }
        showError("Running paper extraction", e);
        await refresh().catch(failed);
      }
    });
    on("#ext-cancel", async () => {
      try {
        await extGuard.requestCancel({
          cancelOnBackend: () => host.cancelPaperExtraction(folder),
          sleep: (ms) => new Promise((resolve) => window.setTimeout(resolve, ms)),
          say,
        });
      } catch (e) {
        showError("Cancelling extraction", e);
      }
    });
    on("#choose-checks", () => {
      const panel = part("checks-panel");
      const close = () => {
        panel.replaceChildren();
        void follow(); // what changed while it was open
      };
      if (panel.childElementCount) return close();
      panel.innerHTML = `<form class="ed-panel">${choices(paper.selected ?? [])}
        <div class="actions"><button class="primary" value="save">Save checks</button><button type="button" value="cancel">Cancel</button></div></form>`;
      const save = panel.querySelector<HTMLButtonElement>("[value=save]")!;
      const validate = () => { save.setAttribute("aria-disabled", String(!chosen(panel).length)); };
      validate();
      panel.onchange = validate;
      panel.querySelector("[value=cancel]")!.addEventListener("click", close);
      panel.querySelector("form")!.onsubmit = (e) => {
        e.preventDefault();
        const list = chosen(panel);
        if (list.length) void select(list, list[0]); // with none chosen, the form says to choose one
      };
      panel.querySelector<HTMLInputElement>("[name=check]")?.focus({ preventScroll: true });
    });
    on("[data-input]", async (b) => {
      const role = b.dataset.input as "code" | "data";
      if (affectsPureAiCheck(paper, role, provenances) &&
          !(await confirmVoidPureAi({ provenanceMode: "pure_ai", actionLabel: PURE_AI_VOIDING_LABEL.inputsEdit }))) return;
      await update(async () => (await host.paperInputs(folder, role, b.hasAttribute("data-directory"))).join(" · "));
    });
    on("[data-manage]", (b) => {
      const key = b.dataset.manage as Check;
      if (packageOf(paper, key)) return void openPlace(key, 0);
      say(`Add ${key === "recreation" ? "study data" : "author scripts"} first to create the workflow folder before reviewing files.`);
    });
    on("[data-add]", (b) => {
      const key = b.dataset.add as Check;
      void select([...paper.selected ?? [], key], key);
    });
    on("[data-work]", (b) => toggle(b.dataset.work as Check));
    on("[data-report]", (b) => void openPlace(b.dataset.report as Check, 6));
  };

  // ---------- start ----------

  /** Open what was open the last time, and after new settings go back to where the person was. */
  const reopen = async () => {
    await Promise.all(rememberedOpen(folder).map((p) => openPlace(p)));
    const at = JSON.parse(sessionStorage.getItem(AT) ?? "null") as { folder: string; id: string } | null;
    sessionStorage.removeItem(AT);
    if (at?.folder === folder && at.id) outline.go(at.id, "auto");
  };
  const renderViews = () => Promise.all([...views].filter(([p]) => isOpen(p)).map(([, v]) => v.render()));
  watchConnection(shell, () => !!paper, () => Promise.all([follow(), renderViews()]));
  window.addEventListener(BACKEND_CONFIG_SAVED, () => void reload());
  window.addEventListener("beforeunload", () => { if (!leaving) void OpenPackage.saveAll(); });

  await refresh().then(reopen).catch(failed);
  void host.watch({ paper: folder }, filesChanged).then(() => filesChanged([])); // and what changed before it was watched
}
