// The workflow as one page inside the unified shell (#scroll > #thread): the Full AI / Step by step choice, then every
// stage under its heading, in order.
// - A stage with something in it is drawn in full, and so is the next one to do. Stages that haven't been reached, and
//   those the person folded, show their heading with a one-line summary.
// - Each stage has its own StageHost: it loads, draws and polls that stage only. Ids repeat between stages, so a stage
//   looks things up below its own body, never in the document.
// - The sidebar outline mirrors the stage states and follows the scroll position.
// - Forms and questions open in the page (panel.ts); only the Full AI warning is a pop-up (confirmPureAiEdit).
import { isBackendDown, pkg, type Info } from "../api";
import { reportProblem } from "../errors";
import { INLINE, keepPanels, selectorOf } from "../panel";
import { confirmVoidPureAi } from "../pure-ai-guard";
import type { Sidebar, SidebarStage } from "../sidebar";
import type { UiState } from "../state";
import type { AutomationState, Document, Job, PackageProvenance, PackageSummary } from "../types";
import { esc, isBackendFailure, showError } from "../util";
import { AutomationPanel } from "./automation";
import { CodegenStep } from "./codegen";
import { CurationStep } from "./curation";
import { InputsStep } from "./inputs";
import { LookupMappingsStep } from "./mappings";
import { ReportStep } from "./report";
import { RunStep } from "./run";
import { OriginalCodeStep, ScriptStep } from "./script";
import { STATE_ICON, STATE_LABEL, StepState, stepStates } from "./step-states";

/** Which stages are unfolded: everything up to the last one with something in it, and the next one to do. The authors'
 * code track doesn't use the analysis plan, so that stays folded there. What the person folded or unfolded wins. */
export function openStages(states: (StepState | undefined)[], opts: { originalCode?: boolean; chosen?: Map<number, boolean> } = {}): boolean[] {
  const reached = states.reduce((last, st, k) => (st && st !== "todo" ? k : last), 0);
  const next = states.indexOf("todo");
  const until = Math.max(reached, next);
  return states.map((_, k) => opts.chosen?.get(k) ?? (k <= until && !(opts.originalCode && k === 2)));
}

/** Whether a package window shows the focused 2-step Extraction stage view. */
export function isExtractionView(track: PackageSummary["track"], hashParams: URLSearchParams): boolean {
  return hashParams.get("stage") === "extraction" || (!!hashParams.get("paper") && track === null);
}

export interface StageReceiptFacts {
  originalCode: boolean;
  extractionOnly: boolean;
  inputCount: number;
  targets?: number;
  actions?: number;
  hasReport: boolean;
  hasScript: boolean;
  runStatus?: Job["status"];
  codegenStatus?: Job["status"];
  assistStatus?: Job["status"];
}

/** Pure helper: map step-states StepState to the sidebar outline icon state. */
export function toSidebarStageState(st: StepState | undefined): SidebarStage["state"] {
  if (st === "done") return "done";
  if (st === "running") return "running";
  if (st === "failed") return "bad";
  if (st === "stopped") return "need";
  return "todo";
}

/** Pure helper: concise 1-line receipt summary shown on collapsed/inactive notebook stages. */
export function stageReceiptText(index: number, st: StepState | undefined, f: StageReceiptFacts): string {
  if (st === "running") return "Running…";
  if (f.extractionOnly) {
    if (index === 0) return f.inputCount ? `${f.inputCount} input file${f.inputCount === 1 ? "" : "s"}` : "Paper text & inputs";
    return f.targets !== undefined ? `${f.targets} target${f.targets === 1 ? "" : "s"} extracted` : "Not started";
  }
  switch (index) {
    case 0:
      return f.inputCount ? `${f.inputCount} input file${f.inputCount === 1 ? "" : "s"}` : "No input files yet";
    case 1:
      return f.targets !== undefined && f.targets > 0 ? `${f.targets} target${f.targets === 1 ? "" : "s"}` : "No targets yet";
    case 2:
      if (f.originalCode) return "Optional context (Track A uses entrypoints)";
      return f.actions !== undefined && f.actions > 0 ? `${f.actions} analysis step${f.actions === 1 ? "" : "s"}` : "No analysis plan yet";
    case 3:
      if (f.originalCode) return f.assistStatus ? `Setup assistant: ${f.assistStatus}` : "Entrypoints & environment";
      return f.hasScript ? "Master script generated" : "Not generated yet";
    case 4:
      if (f.originalCode) return "Map script outputs to targets";
      return f.codegenStatus ? `Code generation: ${f.codegenStatus}` : st === "done" ? "Code ready" : "Not run yet";
    case 5:
      return f.runStatus ? `Last run: ${f.runStatus}` : "Not run yet";
    case 6:
      return f.hasReport ? "Report generated" : "No report yet";
    default:
      return st ? STATE_LABEL[st] : "Not started";
  }
}

export interface AppContext {
  readonly state: UiState;
  save(): void;
  info(): Info;
  summary(): PackageSummary;
  refreshSummary(): Promise<void>;
  refreshMetadata(): Promise<void>;
  meta(): any;
  /** The extraction of the paper's JATS XML: the text everything is extracted from and points into. */
  jats(): string;
  loadDoc(name: string): Promise<Document>;
  status(msg: string, kind?: "info" | "error"): void;
  /** Optional shell hooks when rendered in the unified single-canvas notebook. */
  sidebar?: Sidebar;
  /** Where the Full AI / Step by step choice goes. */
  autoContainer?: HTMLElement;
  stagesContainer?: HTMLElement;
  scrollContainer?: HTMLElement;
  onProvenance?(prov: PackageProvenance | null): void;
}

export interface Step {
  title: string;
  /** Fetch what the step shows. */
  load(): Promise<void>;
  /** Render into the body (synchronous; uses what load fetched). */
  draw(body: HTMLElement): void;
  /** Called every pollMs while the step is unfolded, if defined. */
  poll?(): Promise<void>;
  /** Polling interval in ms (defaults to 3000); returning <= 0 disables polling. */
  pollMs?(): number;
}

/** One stage of the page (or the Full AI panel, index -1): what a Step uses to draw itself, run something, and reach the
 * rest of the workflow. */
export class StageHost {
  readonly running = new Set<string>();
  /** The step, set right after it is made with this host. */
  part!: Step;
  /** What the stage showed is loaded and drawn. */
  loaded = false;
  open = false;
  /** Its first load is under way or waits for the stages above it. */
  loading = false;
  /** What the package held when the stage last loaded (see Wizard.refreshStates). */
  seen?: string;
  private seq = 0;
  private timer?: number;
  /** Fields the person changed since the last draw: a refresh that wasn't asked for keeps them. */
  private touched = new Set<HTMLElement>();
  private folds = new Map<string, boolean>();

  constructor(private readonly wizard: Wizard, readonly index: number, readonly body: HTMLElement) {
    body.setAttribute(INLINE, "");
    body.addEventListener("input", (e) => {
      const el = e.target as HTMLElement;
      if (el.matches("textarea, select, input")) this.touched.add(el);
    });
  }

  private foldKey(d: HTMLDetailsElement) {
    return `${selectorOf(d, this.body)}|${d.querySelector("summary")?.textContent?.replace(/\d+/g, "").trim() ?? ""}`;
  }

  get app() { return this.wizard.app; }
  get extractionOnly() { return this.wizard.extractionOnly; }
  get assessmentOnly() { return this.wizard.assessmentOnly; }
  get originalCode() { return this.wizard.originalCode; }
  get titles() { return this.wizard.titles; }
  /** Full AI is running or being started: what it works on can't be changed by hand. */
  get automating() { return this.wizard.auto.active; }
  get inputsBusy() { return this.wizard.inputsBusy; }
  /** How many input files the package has, once known. */
  get inputCount() { return this.wizard.inputCount; }
  /** Something was already made in this package. */
  get begun() { return this.wizard.begun; }
  go(step: number) { return this.wizard.go(step); }
  setStatus(msg: string, kind: "info" | "error" = "info") { this.wizard.setStatus(msg, kind); }
  confirmPureAiEdit(actionLabel: string) { return this.wizard.confirmPureAiEdit(actionLabel); }
  setProvenance(p: PackageProvenance) { this.wizard.setProvenance(p); }
  refreshStates() { return this.wizard.refreshStates(); }
  /** Something the stages below build on changed here without being saved. */
  changed() { this.wizard.refreshAfter(this.index); }
  /** Full AI started, stopped or moved on: the inputs lock or unlock with it. */
  automationChanged() { this.wizard.automationChanged(); }

  showLoading() {
    this.body.innerHTML = `<p class="muted"><span class="spinner" aria-hidden="true"></span> Loading ${esc(this.part.title)}…</p>`;
  }

  /** Load and draw the stage. `quiet`: it wasn't asked for, so what the person is entering in it stays. */
  async render(quiet = false) {
    const seq = ++this.seq;
    if (!this.loaded) this.showLoading();
    try {
      await this.part.load();
    } catch (e) {
      if (seq !== this.seq) return;
      if (this.loaded && isBackendDown(e)) return; // the banner says so; what is shown stays
      this.loaded = false;
      this.body.innerHTML = isBackendDown(e)
        ? `<p class="muted">Waiting for the ReproCrowd backend (see the message at the top). This loads again when it's back.</p><button id="rp-retry">Retry</button>`
        : `<p class="warn">Couldn't load ${esc(this.part.title)}. The banner at the top has the details.</p><button id="rp-retry">Retry</button>`;
      if (!isBackendDown(e)) reportProblem(`Loading ${this.part.title}`, e);
      this.body.querySelector("#rp-retry")?.addEventListener("click", () => void this.render());
      return;
    }
    if (seq !== this.seq) return;
    this.loaded = true;
    this.seen = undefined;
    this.draw(quiet);
    if (!quiet) void this.wizard.refreshStates();
    else if (this.index >= 0) this.wizard.settle();
  }

  /** Redraw the stage from what it already loaded. */
  draw(quiet = false) {
    if (!this.loaded) return;
    const active = document.activeElement as HTMLElement | null;
    const focus = active && active !== this.body && this.body.contains(active) && !active.closest("dialog") ? selectorOf(active, this.body) : "";
    const typed = quiet
      ? [...this.touched].filter((el) => this.body.contains(el)).map((el) => [selectorOf(el, this.body), el] as [string, HTMLInputElement])
      : [];
    this.wizard.keepPlace(this.body, () => keepPanels(this.body, () => {
      // A file notification can redraw the stage before the browser delivers the toggle event.
      for (const d of this.body.querySelectorAll("details")) this.folds.set(this.foldKey(d), d.open);
      this.part.draw(this.body);
      for (const d of this.body.querySelectorAll("details")) {
        const open = this.folds.get(this.foldKey(d));
        if (open !== undefined && open !== d.open) d.open = open;
      }
    }));
    this.touched.clear();
    for (const [selector, old] of typed) {
      const el = this.body.querySelector<HTMLInputElement>(selector);
      if (!el || el.type === "file") continue;
      if (el.type === "checkbox" || el.type === "radio") el.checked = old.checked;
      else el.value = old.value;
      this.touched.add(el);
    }
    if (focus && document.activeElement !== active) this.body.querySelector<HTMLElement>(focus)?.focus({ preventScroll: true });
    this.repoll();
  }

  /** Set the polling again, e.g. after a job started: its pace is the step's. */
  repoll() {
    clearInterval(this.timer);
    this.timer = undefined;
    const ms = this.part.poll ? this.part.pollMs?.() ?? 3000 : 0;
    if (!this.open || !this.loaded || ms <= 0) return;
    this.timer = window.setInterval(() => void this.part.poll!().catch(() => {}), ms);
  }

  /** Run fn with `key` marked as running (buttons disable), errors shown where the person is, then reload this stage
   * and the ones that build on it. */
  async busy<T>(key: string, label: string, fn: () => Promise<T>): Promise<T | undefined> {
    this.running.add(key);
    this.setStatus(`${label}…`);
    this.draw();
    let failed: unknown;
    try {
      const r = await fn();
      this.setStatus(`${label}: done`);
      return r;
    } catch (e) {
      failed = e;
      const where = isBackendFailure(e) ? " (details in the banner above)" : "";
      this.setStatus(isBackendDown(e) ? `${label} failed: the ReproCrowd backend isn't available` : `${label} failed${where}`, "error");
      return undefined;
    } finally {
      this.running.delete(key);
      await this.render();
      if (failed !== undefined) showError(label, failed);
      this.wizard.refreshAfter(this.index);
    }
  }
}

interface ManifestResource { path: string; hash?: string; reprocrowd?: { kind?: string } }

/** First stage that reads this file. Later stages build on it. Job progress and history have their own
 * readers, so just check signatures for those. Unknown paths (including an overflow) invalidate the page. */
function firstAffected(path: string): number {
  const [name, child] = path.split("/", 2);
  if (name === "jobs") {
    if (child === "passages") return 1;
    if (child === "figures") return 5;
    return Infinity;
  }
  if (name === "llm-calls" || name === "datapackage.json" || (name === ".reprocrowd" && child === "history")) return Infinity;
  if (["targets.json", "same_results.json", "main_claims.json"].includes(name)) return 1;
  if (["actions.json", "step_settings.json"].includes(name)) return 2;
  if (["Snakefile", "_targets.R", "code", "ports", "original_code.json", "repairs.json", "analysis_plan.json", "results_schema.json"].includes(name)) return 3;
  if (name === "attempts.json") return 4;
  if (["outputs", "comparison.json", "verdict.json"].includes(name)) return 5;
  if (["archive", "report.html", "interpretation.json", "descriptive.json"].includes(name)) return 6;
  return 0;
}

export class Wizard {
  extractionOnly = false;
  assessmentOnly = false;
  provenance: PackageProvenance | null = null;
  auto!: AutomationPanel;
  private stages: StageHost[] = [];
  private autoHost!: StageHost;
  private readonly stagesRoot: HTMLElement;
  private readonly autoRoot: HTMLElement;
  private started = false;
  /** The stages' states and summary facts, refreshed on every load and while anything runs. */
  private states: (StepState | undefined)[] = [];
  private facts: StageReceiptFacts = { originalCode: false, extractionOnly: false, inputCount: 0, hasReport: false, hasScript: false };
  /** Stages the person folded or unfolded themselves. */
  private readonly chosen = new Map<number, boolean>();
  private followingFiles = false;
  private pendingFrom = Infinity;
  private refreshing?: Promise<void>;
  private again = false;
  private statesTimer?: number;
  private settleTimer?: number;
  private lastNavKey = "";
  /** The stage somebody asked for: the outline stays on it until they scroll on. */
  private pinned: number | null = null;

  constructor(readonly app: AppContext) {
    this.stagesRoot = app.stagesContainer ?? document.querySelector<HTMLElement>("#nb-stages")!;
    this.autoRoot = app.autoContainer ?? document.createElement("div");
  }

  /** The stage in view. */
  get step() {
    return Math.max(0, Math.min(this.app.state.step, this.stages.length - 1));
  }

  get originalCode() {
    return this.app.summary().track === "original_code";
  }

  get titles() {
    return this.stages.map((s) => s.part.title);
  }

  get inputsBusy() {
    return ["upload", "fetch", "delete"].some((k) => !!this.stages[0]?.running.has(k));
  }

  get begun() {
    const f = this.facts;
    return !!f.targets || !!f.actions || f.hasScript || f.hasReport || !!f.runStatus || !!f.codegenStatus || !!f.assistStatus;
  }

  setProvenance(prov: PackageProvenance | null) {
    this.provenance = prov;
    this.app.onProvenance?.(prov);
  }

  /**
   * Confirmation gate for any interactive edit, manual run, or manual revision that voids Full AI provenance.
   * Always fetches fresh provenance so a recent baseline restore or external change never bypasses the warning.
   */
  async confirmPureAiEdit(actionLabel: string): Promise<boolean> {
    try {
      this.setProvenance(await pkg.get<PackageProvenance>("/provenance"));
    } catch (e) {
      showError("Checking workflow provenance", e);
      return false;
    }
    return confirmVoidPureAi({
      provenanceMode: this.provenance?.mode,
      actionLabel,
      canRestore: this.provenance?.can_restore_baseline,
    });
  }

  /** Draw the page, and show the stage it was left at. */
  async start(assessment = false, extractionOnly = false) {
    this.assessmentOnly = assessment;
    this.extractionOnly = extractionOnly;
    const make: ((w: StageHost) => Step)[] = assessment
      ? [(w) => new ReportStep(w, true)]
      : extractionOnly
        ? [(w) => Object.assign(new InputsStep(w), { title: "Paper & Text" }), (w) => Object.assign(new CurationStep(w, "targets"), { title: "Extraction" })]
        : [(w) => new InputsStep(w), (w) => new CurationStep(w, "targets"), (w) => new CurationStep(w, "actions"), (w) => (this.originalCode ? new OriginalCodeStep(w) : new ScriptStep(w)),
          (w) => (this.originalCode ? new LookupMappingsStep(w, this.stages[3].part as OriginalCodeStep) : new CodegenStep(w)), (w) => new RunStep(w), (w) => new ReportStep(w)];
    this.facts = { ...this.facts, originalCode: this.originalCode, extractionOnly };
    this.stages = [];
    this.stagesRoot.innerHTML = make.map((_, k) => `<section class="nb-stage" id="stage-${k}" data-step="${k}" aria-labelledby="stage-title-${k}">
        <h2 class="nb-head"><button type="button" class="nb-toggle" data-toggle="${k}" aria-controls="stage-body-${k}" aria-expanded="false">
          <span class="nb-title" id="stage-title-${k}"></span><span class="nb-summary" data-stage-summary="${k}"></span><span class="nb-state" data-stage-state="${k}"></span></button></h2>
        <div class="nb-stage-body" id="stage-body-${k}" hidden></div>
      </section>`).join("");
    make.forEach((fn, k) => {
      const host = new StageHost(this, k, this.stagesRoot.querySelector<HTMLElement>(`#stage-body-${k}`)!);
      this.stages.push(host);
      host.part = fn(host);
      this.stagesRoot.querySelector(`#stage-title-${k}`)!.textContent = assessment ? host.part.title : `${k + 1}. ${host.part.title}`;
    });
    this.autoHost = new StageHost(this, -1, this.autoRoot);
    this.auto = new AutomationPanel(this.autoHost);
    this.autoHost.part = this.auto;
    this.autoHost.open = !assessment;
    this.stagesRoot.addEventListener("click", (e) => {
      const b = (e.target as HTMLElement).closest<HTMLElement>("[data-toggle]");
      if (b) this.fold(Number(b.dataset.toggle), !this.stages[Number(b.dataset.toggle)].open);
    });
    this.watchScroll();

    const at = this.step;
    this.started = true;
    this.pinned = at;
    if (at > 0) this.chosen.set(at, true);
    await this.refreshStates();
    this.chosen.delete(at); // it stays open: only what the person folds counts as their choice
    this.lockOpen(at);
    await Promise.all([assessment ? undefined : this.autoHost.render(true), this.loadOpen()]);
    if (at > 0 && this.pinned === at) this.scrollToStage(at, "auto");
    this.followingFiles = true;
    if (this.pendingFrom !== Infinity) void this.refreshStates();
  }

  /** Go to a stage, unfolding it if needed. */
  async go(step: number) {
    if (!this.started || step < 0 || step >= this.stages.length) return;
    this.pinned = step;
    this.setStep(step);
    this.lockOpen(step);
    this.syncStages();
    this.scrollToStage(step, "smooth");
    const loaded = this.stages[step].loaded;
    await this.stages[step].render(loaded);
    if (!loaded && this.pinned === step) this.scrollToStage(step, "smooth");
  }

  /** Keep a stage unfolded that would be folded by itself, e.g. one that hasn't been reached. */
  private lockOpen(k: number) {
    if (!openStages(this.paddedStates(), { originalCode: this.trackPlanUnused, chosen: this.chosen })[k]) this.chosen.set(k, true);
  }

  private fold(k: number, open: boolean) {
    this.chosen.set(k, open);
    this.syncStages();
    void this.loadOpen();
  }

  get inputCount() { return this.facts.inputCount; }

  private get trackPlanUnused() {
    return this.originalCode && !this.extractionOnly && !this.assessmentOnly;
  }

  private paddedStates() {
    return this.stages.map((_, k) => this.states[k]);
  }

  /** Load the open stages that haven't been yet. The current stage and the top of the page come first: the backend
   * answers one request at a time, and in a large package some stages below take seconds. */
  private async loadOpen() {
    const due = this.stages.filter((s) => s.open && !s.loaded && !s.loading);
    for (const s of due) {
      s.loading = true;
      s.showLoading();
    }
    const first = due.filter((s) => s.index < 2 || s.index === this.step);
    for (const batch of [first, due.filter((s) => !first.includes(s))])
      await Promise.all(batch.map(async (s) => {
        try {
          if (!s.loaded) await s.render(true);
        } finally {
          s.loading = false;
        }
      }));
  }

  /** Reload everything shown, e.g. once the backend is back. */
  async render() {
    if (!this.started) return;
    await this.refreshStates();
    await Promise.all([this.assessmentOnly ? undefined : this.autoHost.render(true), ...this.stages.filter((s) => s.open).map((s) => s.render(true))]);
  }

  /** Once stages have loaded, note what they show, so that the next change is seen as one. */
  settle() {
    clearTimeout(this.settleTimer);
    this.settleTimer = window.setTimeout(() => void this.refreshStates(), 500);
  }

  /** One number holds the union of pending changes, even during a long run. A lost watch means reload everything. */
  filesChanged(paths: string[] | null) {
    const from = paths === null ? 0 : Math.min(...paths.map(firstAffected));
    this.pendingFrom = Math.min(this.pendingFrom, this.assessmentOnly && from !== Infinity ? 0 : from);
    if (this.followingFiles) return this.refreshStates();
  }

  /** Something was done in stage `index`: reload the stages below it, and how the package was made. */
  refreshAfter(index: number) {
    for (const s of this.stages) if (s.index > index && s.open && s.loaded) void s.render(true);
    if (!this.assessmentOnly && index >= 0) void this.autoHost.render(true);
  }

  automationChanged() {
    this.stages[0]?.draw(true);
  }

  private setStep(step: number) {
    if (this.app.state.step !== step) {
      this.app.state.step = step;
      this.app.save();
    }
    this.drawNav();
  }

  private scrollToStage(step: number, behavior: ScrollBehavior) {
    const effective: ScrollBehavior = behavior === "smooth" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ? "auto" : behavior;
    this.stagesRoot.querySelector<HTMLElement>(`#stage-${step}`)?.scrollIntoView({ behavior: effective, block: "start" });
  }

  /** The outline follows the page: the stage at the top of the window, or the last one at the end of the page. */
  private watchScroll() {
    const scroller = this.app.scrollContainer;
    if (!scroller) return;
    let frame = 0;
    const own = () => { this.pinned = null; };
    for (const type of ["wheel", "touchmove", "pointerdown", "keydown"]) scroller.addEventListener(type, own, { passive: true });
    scroller.addEventListener("scroll", () => {
      if (frame) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        if (this.pinned !== null) return;
        const box = scroller.getBoundingClientRect();
        const end = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 4;
        const line = box.top + (end ? box.height : 120);
        let on = 0;
        this.stagesRoot.querySelectorAll<HTMLElement>(".nb-stage").forEach((el, k) => { if (el.getBoundingClientRect().top < line) on = k; });
        this.setStep(on);
      });
    }, { passive: true });
  }

  /** Redraw one stage without moving what the person is looking at. */
  keepPlace(body: HTMLElement, draw: () => void) {
    const scroller = this.app.scrollContainer;
    if (!scroller) return draw();
    const top = scroller.getBoundingClientRect().top;
    // The first section that reaches into the window: if that isn't the one redrawn, it stays where it is.
    const inView = [this.autoRoot, ...this.stagesRoot.querySelectorAll<HTMLElement>(".nb-stage")].find((el) => el.getBoundingClientRect().bottom > top + 1);
    const before = scroller.scrollTop;
    const at = inView && !inView.contains(body) ? inView.getBoundingClientRect().top : null;
    draw();
    if (at === null) scroller.scrollTop = before;
    else scroller.scrollTop += inView!.getBoundingClientRect().top - at;
  }

  /** Headings, summaries and which stages are unfolded. */
  private syncStages(reload = (s: StageHost) => { void s.render(true); }) {
    const open = openStages(this.paddedStates(), { originalCode: this.trackPlanUnused, chosen: this.chosen });
    this.stages.forEach((s, k) => {
      const sec = this.stagesRoot.querySelector<HTMLElement>(`#stage-${k}`)!;
      const st = this.states[k];
      const changed = s.open !== open[k];
      s.open = open[k];
      s.body.hidden = !open[k];
      sec.classList.toggle("is-open", open[k]);
      sec.querySelector("[data-toggle]")!.setAttribute("aria-expanded", String(open[k]));
      sec.querySelector("[data-stage-state]")!.innerHTML = this.statusTagHtml(st);
      sec.querySelector("[data-stage-summary]")!.textContent = stageReceiptText(k, st, this.facts);
      if (!changed) return;
      if (open[k] && s.loaded) reload(s); // it may have changed while folded
      s.repoll();
    });
    this.drawNav();
  }

  private statusTagHtml(st: StepState | undefined): string {
    if (!st || st === "todo") return "";
    const cls = st === "done" ? "done" : st === "running" ? "run" : st === "failed" ? "bad" : "need";
    return `<span class="tag ${cls}">${st === "running" ? `<span class="spin" aria-hidden="true"></span>` : esc(STATE_ICON[st])} ${esc(STATE_LABEL[st])}</span>`;
  }

  /** What each stage shows, as a text to compare: when it changes behind a stage's back (Full AI, the command line), the
   * stage is drawn again. */
  private signatures(resources: ManifestResource[], jobs: Job[], targets: unknown, actions: unknown): string[] {
    const files = (...kinds: string[]) => resources.filter((r) => kinds.includes(r.reprocrowd?.kind ?? "")).map((r) => [r.path, r.hash]);
    const last = (...types: Job["type"][]) => jobs.filter((j) => types.includes(j.type)).map((j) => [j.id, j.status]);
    const inputs = files("input");
    const all = [resources.map((r) => [r.path, r.hash]), jobs.map((j) => [j.id, j.status]), targets];
    const code = files("script", "code");
    const parts: unknown[] = this.extractionOnly ? [[], [targets, resources.length]] : this.assessmentOnly ? [all] : [
      inputs, [targets], [targets, actions, inputs], [targets, actions, inputs, code, last("original_code_assist")],
      [targets, code, last("codegen", "original_code_assist")], [targets, actions, code, last("run", "codegen", "original_code_assist"), all], all];
    return parts.map((p) => JSON.stringify(p));
  }

  /** Coalesce changes during a read or redraw into one follow-up pass. */
  refreshStates(): Promise<void> {
    this.again = true;
    return this.refreshing ??= this.followChanges();
  }

  private async followChanges() {
    try {
      while (this.again) {
        this.again = false;
        await this.readStates();
      }
    } finally {
      this.refreshing = undefined;
    }
  }

  /** Reads step states, receipt counts, and package provenance without disturbing edits. */
  private async readStates() {
    clearTimeout(this.statesTimer);
    let running = false;
    try {
      const [manifest, jobs, targetList, actionList, auto, prov] = await Promise.all([
        pkg.get<{ resources?: ManifestResource[] }>("/manifest"),
        pkg.get<Job[]>("/jobs"),
        pkg.get<unknown[]>("/targets").catch(() => undefined),
        this.originalCode ? undefined : pkg.get<unknown[]>("/actions").catch(() => undefined),
        pkg.get<AutomationState | null>("/automation").catch(() => null),
        pkg.get<PackageProvenance>("/provenance").catch(() => null),
      ]);
      running = auto?.status === "running" || jobs.some((j) => j.status === "running");
      if (prov !== null || this.provenance !== null) this.setProvenance(prov);
      const targets = targetList?.length;
      const actions = actionList?.length;
      const resources = (manifest.resources ?? []).map((r) => ({ path: r.path, kind: r.reprocrowd?.kind ?? "" }));
      const autoState: StepState | undefined = auto?.status === "running"
        ? "running"
        : auto?.status === "failed"
          ? "failed"
          : auto?.status === "paused" || auto?.status === "cancelled" || auto?.status === "interrupted"
            ? "stopped"
            : undefined;
      const inputsBefore = this.facts.inputCount;
      const lastOf = (type: Job["type"]) => [...jobs].reverse().find((j) => j.type === type)?.status;
      this.facts = {
        originalCode: this.originalCode,
        extractionOnly: this.extractionOnly,
        inputCount: resources.filter((r) => r.kind === "input").length,
        targets,
        actions,
        hasReport: resources.some((r) => r.path === "report.html"),
        hasScript: resources.some((r) => r.kind === "script"),
        runStatus: lastOf("run"),
        codegenStatus: lastOf("codegen"),
        assistStatus: lastOf("original_code_assist"),
      };
      this.states = this.extractionOnly
        ? [
          resources.some((r) => r.kind === "extraction") ? "done" : "todo",
          autoState ?? (targets === undefined ? undefined : targets > 0 ? "done" : "todo"),
        ]
        : this.assessmentOnly
          ? [resources.some((r) => r.path === "report.html") ? "done" : "todo"]
          : stepStates({ originalCode: this.originalCode, resources, jobs, targets, actions });
      if (!!inputsBefore !== !!this.facts.inputCount) this.autoHost?.draw(true); // it asks for the inputs
      const reload = new Set<StageHost>();
      this.syncStages((s) => reload.add(s));
      // Progress still updates through signatures while busy. Keep file edits until the first idle pass,
      // even when a file has been restored to the exact bytes recorded in the manifest.
      const idle = !running && !this.auto.active && !this.stages.some((s) => s.running.size);
      const from = this.followingFiles && idle ? this.pendingFrom : Infinity;
      if (from !== Infinity) {
        this.pendingFrom = Infinity;
        if (!this.assessmentOnly) reload.add(this.autoHost);
      }
      this.signatures(manifest.resources ?? [], jobs, targetList, actionList).forEach((sig, k) => {
        const s = this.stages[k];
        const stale = s.seen !== undefined && s.seen !== sig;
        if (s.loaded) s.seen = sig;
        if ((stale || k >= from) && s.open && !s.running.size && s.loaded) reload.add(s);
      });
      await Promise.all([...reload].map((s) => s.render(true)));
      if (this.followingFiles) await this.loadOpen();
    } catch (e) {
      if (isBackendDown(e)) return;
      reportProblem("Reading the package", e);
    }
    if (running || this.pendingFrom !== Infinity) {
      this.statesTimer = window.setTimeout(() => void this.refreshStates(), 4000);
    }
  }

  private drawNav() {
    const sidebar = this.app.sidebar;
    if (!sidebar) return;
    const i = this.step;
    const stages = this.stages.map(({ part }, k) => {
      const st = this.states[k];
      return {
        id: `stage-${k}`,
        label: this.assessmentOnly ? part.title : `${k + 1}. ${part.title}`,
        state: toSidebarStageState(st),
        detail: stageReceiptText(k, st, this.facts),
        active: k === i,
      };
    });
    const navKey = JSON.stringify(stages);
    if (navKey === this.lastNavKey) return;
    this.lastNavKey = navKey;
    sidebar.setStages(stages);
  }

  setStatus(msg: string, kind: "info" | "error" = "info") {
    this.app.status(msg, kind);
  }
}
