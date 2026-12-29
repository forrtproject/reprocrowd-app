// The workflow of one check, as part of a page (check-view.ts): the Full AI / Step by step choice, then every stage under
// its heading, in order.
// - A stage with something in it is drawn in full, and so is the next one to do. Stages that haven't been reached, and
//   those the person folded, show their heading with a one-line summary.
// - Each stage has its own StageHost: it loads, draws and polls that stage only. Ids repeat between stages, so a stage
//   looks things up below its own body, never in the document.
// - The sidebar outline mirrors the stage states and follows the scroll position.
// - Forms and questions open in the page (panel.ts); only the warnings before an edit are pop-ups (confirmPureAiEdit).
import { ApiError, isBackendDown, type Info, type Pkg } from "../api";
import { reportProblem } from "../errors";
import { INLINE, keepPanels, pressed, selectorOf } from "../panel";
import { confirmVoidPureAi, PURE_AI_VOIDING_LABEL } from "../pure-ai-guard";
import { confirmExtractionChange } from "../shared-extraction";
import { keepPlace, type Outline, type OutlineItem } from "../outline";
import type { SidebarStage } from "../sidebar";
import type { UiState } from "../state";
import type { AiSettings, AutomationState, DescriptiveView, Document, Go, Job, PackageProvenance, PackageSummary, SharedExtraction } from "../types";
import { esc, isBackendFailure, showError } from "../util";
import { AutomationPanel } from "./automation";
import { CodegenStep } from "./codegen";
import { CurationStep } from "./curation";
import { InputsStep } from "./inputs";
import { LookupMappingsStep } from "./mappings";
import { ReportStep } from "./report";
import { RunStep } from "./run";
import { OriginalCodeStep, ScriptStep } from "./script";
import { bindUsage } from "./usage";
import { automationStep, STATE_ICON, STATE_LABEL, StepState, stepStates, withAiSettings, withExtraction } from "./step-states";

/** Which stages are unfolded: everything up to the last one with something in it, and the next one to do. The authors'
 * code track doesn't use the analysis plan, so that stays folded there. What the person folded or unfolded wins. */
export function openStages(states: (StepState | undefined)[], opts: { originalCode?: boolean; chosen?: Map<number, boolean> } = {}): boolean[] {
  const reached = states.reduce((last, st, k) => (st && st !== "todo" ? k : last), 0);
  const next = states.indexOf("todo");
  const until = Math.max(reached, next);
  return states.map((_, k) => opts.chosen?.get(k) ?? (k <= until && !(opts.originalCode && k === 2)));
}

/** What a view of a package shows: the whole workflow, only the descriptive assessment, or only the paper's extraction. */
export type ViewKind = "workflow" | "assessment" | "extraction";

export interface StageReceiptFacts {
  originalCode: boolean;
  extractionOnly: boolean;
  assessmentOnly?: boolean;
  inputCount: number;
  targets?: number;
  /** The check hasn't used the paper's targets yet, or they changed since it did. */
  sharedUse?: SharedExtraction["use"];
  actions?: number;
  hasReport: boolean;
  hasScript: boolean;
  runStatus?: Job["status"];
  codegenStatus?: Job["status"];
  assistStatus?: Job["status"];
}

/** Pure helper: stage progress state for a descriptive-only assessment view. */
export function descriptiveStageState(view: { stale?: boolean; descriptive?: unknown } | "invalid" | undefined): StepState {
  if (view === "invalid" || view?.stale) return "outdated";
  if (view?.descriptive && !view.stale) return "done";
  return "todo";
}

/** Pure helper: map step-states StepState to the sidebar outline icon state. */
export function toSidebarStageState(st: StepState | undefined): SidebarStage["state"] {
  if (st === "done") return "done";
  if (st === "running") return "running";
  if (st === "failed") return "bad";
  if (st === "stopped") return "need";
  if (st === "outdated") return "stale";
  return "todo";
}

/** Pure helper: concise 1-line receipt summary shown on collapsed/inactive notebook stages. */
export function stageReceiptText(index: number, st: StepState | undefined, f: StageReceiptFacts): string {
  if (st === "running") return "Running…";
  if (f.extractionOnly) {
    if (index === 0) return f.inputCount ? `${f.inputCount} input file${f.inputCount === 1 ? "" : "s"}` : "Paper text & inputs";
    return f.targets !== undefined ? `${f.targets} target${f.targets === 1 ? "" : "s"} extracted` : "Not started";
  }
  if (f.assessmentOnly) {
    if (st === "done") return "Assessment ready";
    if (st === "outdated") return "Out of date";
    return "Not started";
  }
  // How its last job ended is of what was there before: the stage itself still tells.
  if (st === "outdated" && (index === 4 || index === 5 || (index === 3 && f.originalCode))) return "Needs to run again";
  switch (index) {
    case 0:
      return f.inputCount ? `${f.inputCount} input file${f.inputCount === 1 ? "" : "s"}` : "No input files yet";
    case 1:
      return f.targets !== undefined && f.targets > 0 ? `${f.targets} target${f.targets === 1 ? "" : "s"}` : "No targets yet";
    case 2:
      if (f.originalCode) return "Optional for this check";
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
  readonly pkg: Pkg;
  readonly state: UiState;
  save(): void;
  info(): Info;
  summary(): PackageSummary;
  refreshSummary(): Promise<void>;
  refreshMetadata(): Promise<void>;
  meta(): any;
  /** The AI settings of the reproduction, as last read; `refreshAi` reads them again. null: they can't be read. */
  ai(): AiSettings | null;
  refreshAi(): Promise<AiSettings | null>;
  /** The extraction of the paper's JATS XML: the text everything is extracted from and points into. */
  jats(): string;
  loadDoc(name: string): Promise<Document>;
  status(msg: string, kind?: "info" | "error"): void;
  /** Where the Full AI / Step by step choice goes. */
  autoContainer: HTMLElement;
  stagesContainer: HTMLElement;
  scrollContainer: HTMLElement;
  outline: Outline;
  /** Before the stages' ids, so that they are unique on a page with several checks. */
  prefix: string;
  /** Part of a paper's page, with the paper's own inputs above it. */
  inPaper: boolean;
  /** The stages for the page's outline, whenever they change. */
  onStages(stages: OutlineItem[]): void;
  onProvenance?(prov: PackageProvenance | null): void;
  /** The AI settings are others than before. */
  onAi?(): void;
  /** Go to the extraction that the paper's checks share. */
  openExtraction?(): void;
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

export function taskProgress(label: string, completed?: number, total?: number): string {
  const name = esc(label);
  if (!total || completed === undefined) return `<div>${name}…</div>`;
  return `<div>${name}… ${completed} of ${total} complete
    <progress aria-label="${name}" value="${completed}" max="${total}"></progress></div>`;
}

/** One stage of the page (or the Full AI panel, index -1): what a Step uses to draw itself, run something, and reach the
 * rest of the workflow. */
export class StageHost {
  /** What runs in it, by key: shown below its heading. */
  readonly running = new Map<string, { label: string; completed?: number; total?: number }>();
  /** The step, set right after it is made with this host. */
  part!: Step;
  /** What the stage showed is loaded and drawn. */
  loaded = false;
  open = false;
  /** Its first load is under way or waits for the stages above it. */
  loading = false;
  /** What the package held when the stage last loaded (see Wizard.refreshStates). */
  seen?: string;
  /** How often this window had saved something in the package when the stage began to load. */
  saves = 0;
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
  /** Requests to the package this stage works on. */
  get pkg() { return this.wizard.app.pkg; }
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
  confirmExtractionChange(action: string) { return this.wizard.confirmExtractionChange(action); }
  setProvenance(p: PackageProvenance) { this.wizard.setProvenance(p); }
  refreshStates() { return this.wizard.refreshStates(); }
  /** The stage saved something and shows it already: the next look at the package needn't draw it again. */
  async upToDate() {
    this.saves = await this.pkg.saves();
    this.seen = undefined;
  }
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
    let saves = 0;
    try {
      saves = await this.pkg.saves();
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
    this.saves = saves;
    this.draw(quiet);
    if (!quiet) void this.wizard.refreshStates();
    else if (this.index >= 0) this.wizard.settle();
  }

  /** Redraw the stage from what it already loaded. */
  draw(quiet = false) {
    this.wizard.showProgress();
    if (!this.loaded) return;
    const active = document.activeElement as HTMLElement | null;
    const focus = active && active !== this.body && this.body.contains(active) && !active.closest("dialog") ? selectorOf(active, this.body) : "";
    const typed = quiet
      ? [...this.touched].filter((el) => this.body.contains(el)).map((el) => [selectorOf(el, this.body), el] as [string, HTMLInputElement])
      : [];
    keepPlace(this.app.scrollContainer, this.body, () => keepPanels(this.body, () => {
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
    if (!this.open || !this.loaded || this.wizard.paused || ms <= 0) return;
    this.timer = window.setInterval(() => void this.part.poll!().catch(() => {}), ms);
  }

  startTask(key: string, label: string) {
    this.running.set(key, { label });
    this.setStatus(this.index < 0 ? `${label}…` : ""); // a stage shows it below its heading
    this.draw();
  }

  /** Run fn with `key` marked as running (buttons disable), errors shown where the person is, then reload this stage
   * and the ones that build on it. */
  async busy<T>(key: string, label: string, fn: (progress: (completed: number, total: number) => void) => Promise<T>): Promise<T | undefined> {
    const at = pressed();
    this.startTask(key, label);
    let failed: unknown;
    try {
      const r = await fn((completed, total) => {
        if (!this.running.has(key)) return;
        this.running.set(key, { label, completed, total });
        this.wizard.showProgress();
      });
      this.setStatus(`${label}: done`);
      return r;
    } catch (e) {
      failed = e;
      const where = isBackendFailure(e) ? " (details in the banner above)" : "";
      this.setStatus(isBackendDown(e) ? `${label} failed: the ReproCrowd backend isn't available` : `${label} failed${where}`, "error");
      return undefined;
    } finally {
      this.running.delete(key);
      this.wizard.showProgress();
      await this.render();
      if (failed !== undefined) showError(label, failed, at);
      this.wizard.refreshAfter(this.index);
      this.wizard.usage?.follow(); // it may have called a model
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
  usage?: ReturnType<typeof bindUsage>;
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
  /** The AI settings that are shown. */
  private seenAi?: string;
  private pendingFrom = Infinity;
  private refreshing?: Promise<void>;
  private again = false;
  private statesTimer?: number;
  private settleTimer?: number;
  private lastNavKey = "";
  /** The stage somebody asked for or is at. */
  private at = 0;
  /** Its check is closed: nothing is read until it opens again. */
  paused = false;

  constructor(readonly app: AppContext) {
    this.stagesRoot = app.stagesContainer;
    this.autoRoot = app.autoContainer;
    this.stagesRoot.addEventListener("click", (e) => {
      const b = (e.target as HTMLElement).closest<HTMLElement>("[data-toggle]");
      if (b) this.fold(Number(b.dataset.toggle), !this.stages[Number(b.dataset.toggle)].open);
    });
  }

  private stageId(k: number) {
    return `${this.app.prefix}stage-${k}`;
  }

  private section(k: number) {
    return this.stagesRoot.querySelector<HTMLElement>(`[data-stage="${k}"]`)!;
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
    return (!!f.targets && f.sharedUse !== "unused") || !!f.actions || f.hasScript || f.hasReport || !!f.runStatus || !!f.codegenStatus || !!f.assistStatus;
  }

  setProvenance(prov: PackageProvenance | null) {
    this.provenance = prov;
    this.app.onProvenance?.(prov);
  }

  /**
   * Confirmation gate for any interactive edit, manual run, or manual revision that voids Full AI provenance, or that
   * changes the paper's extraction while checks use it.
   * Always fetches fresh provenance so a recent baseline restore or external change never bypasses the warning.
   * Returns what to send along with the change as its query, or null if it was cancelled.
   */
  async confirmPureAiEdit(actionLabel: string): Promise<Go | null> {
    try {
      this.setProvenance(await this.app.pkg.get<PackageProvenance>("/provenance"));
    } catch (e) {
      showError("Checking workflow provenance", e);
      return null;
    }
    // AI settings have their own invalidation check once the user chooses the tasks to change.
    if (this.extractionOnly && actionLabel !== PURE_AI_VOIDING_LABEL.inputsEdit && actionLabel !== PURE_AI_VOIDING_LABEL.providersEdit) {
      const go = await this.confirmExtractionChange(actionLabel, this.provenance?.mode === "pure_ai");
      if (!go || go.breaking) return go;
    }
    const agreed = await confirmVoidPureAi({
      provenanceMode: this.provenance?.mode,
      actionLabel,
      canRestore: this.provenance?.can_restore_baseline,
    });
    return agreed ? {} : null;
  }

  /** Ask before changing the paper's extraction while checks use it. Returns the change's query, or null if it was cancelled. */
  async confirmExtractionChange(action: string, badge = false): Promise<Go | null> {
    try {
      return await confirmExtractionChange(await this.app.pkg.sharedExtraction(), action, badge);
    } catch (e) {
      showError("Checking which checks use the extraction", e);
      return null;
    }
  }

  /** Draw the stages; with `at`, go to that one. */
  async start(kind: ViewKind, at?: number) {
    const assessment = this.assessmentOnly = kind === "assessment";
    const extractionOnly = this.extractionOnly = kind === "extraction";
    const make: ((w: StageHost) => Step)[] = assessment
      ? [(w) => new ReportStep(w, true)]
      : extractionOnly
        ? [(w) => Object.assign(new InputsStep(w), { title: "Paper & Text" }), (w) => Object.assign(new CurationStep(w, "targets"), { title: "Extraction" })]
        : [(w) => new InputsStep(w), (w) => new CurationStep(w, "targets"), (w) => new CurationStep(w, "actions"), (w) => (this.originalCode ? new OriginalCodeStep(w) : new ScriptStep(w)),
          (w) => (this.originalCode ? new LookupMappingsStep(w, this.stages[3].part as OriginalCodeStep) : new CodegenStep(w)), (w) => new RunStep(w), (w) => new ReportStep(w)];
    this.facts = { ...this.facts, originalCode: this.originalCode, extractionOnly, assessmentOnly: assessment };
    this.stages = [];
    const h = this.app.inPaper ? "h3" : "h2";
    this.stagesRoot.innerHTML = make.map((_, k) => `<section class="nb-stage" id="${this.stageId(k)}" data-stage="${k}" aria-labelledby="${this.stageId(k)}-title">
        <${h} class="nb-head"><button type="button" class="nb-toggle" data-toggle="${k}" aria-controls="${this.stageId(k)}-body" aria-expanded="false">
          <span class="nb-title" id="${this.stageId(k)}-title"></span><span class="nb-summary" data-stage-summary="${k}"></span><span class="nb-state" data-stage-state="${k}"></span></button></${h}>
        <div class="stage-progress sm" role="status" hidden></div>
        <div class="nb-stage-body" id="${this.stageId(k)}-body" hidden></div>
      </section>`).join("") + `<details class="model-usage sm"><summary>Model usage</summary><p role="status"></p><div class="usage-calls"></div></details>`;
    this.usage = bindUsage(this.stagesRoot.querySelector<HTMLDetailsElement>(".model-usage")!, this.app.pkg);
    make.forEach((fn, k) => {
      const host = new StageHost(this, k, this.section(k).querySelector<HTMLElement>(".nb-stage-body")!);
      this.stages.push(host);
      host.part = fn(host);
      this.section(k).querySelector(".nb-title")!.textContent = assessment ? host.part.title : `${k + 1}. ${host.part.title}`;
    });
    this.autoHost = new StageHost(this, -1, this.autoRoot);
    this.auto = new AutomationPanel(this.autoHost);
    this.autoHost.part = this.auto;
    this.autoHost.open = !assessment;

    this.at = Math.max(0, Math.min(at ?? 0, this.stages.length - 1));
    this.started = true;
    if (at !== undefined) {
      this.chosen.set(this.at, true);
      this.app.outline.pin(this.stageId(this.at));
    }
    await this.refreshStates();
    if (at !== undefined) {
      this.chosen.delete(this.at); // it stays open: only what the person folds counts as their choice
      this.lockOpen(this.at);
    }
    await Promise.all([assessment ? undefined : this.autoHost.render(true), this.loadOpen()]);
    if (at !== undefined) this.scrollToPinned(this.at, "auto");
    this.followingFiles = true;
    if (this.pendingFrom !== Infinity) void this.refreshStates();
  }

  /** Go to a stage, unfolding it if needed. */
  async go(step: number) {
    if (!this.started || step < 0 || step >= this.stages.length) return;
    this.at = step;
    this.lockOpen(step);
    this.syncStages();
    this.app.outline.go(this.stageId(step));
    const loaded = this.stages[step].loaded;
    await this.stages[step].render(loaded);
    if (!loaded) this.scrollToPinned(step);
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
    const first = due.filter((s) => s.index < 2 || s.index === this.at);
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
    if (!paths || paths.some((p) => !p || /^(llm-calls|jobs)(\/|$)/.test(p))) this.usage?.follow();
    if (this.followingFiles) return this.refreshStates();
  }

  pause(paused: boolean) {
    this.paused = paused;
    if (paused) clearTimeout(this.statesTimer);
    for (const s of [this.autoHost, ...this.stages]) s?.repoll();
    if (!paused && this.started) void this.refreshStates();
  }

  /** Something was done in stage `index`: reload the stages below it, and how the package was made. */
  refreshAfter(index: number) {
    for (const s of this.stages) if (s.index > index && s.open && s.loaded) void s.render(true);
    if (!this.assessmentOnly && index >= 0) void this.autoHost.render(true);
  }

  automationChanged() {
    this.stages[0]?.draw(true);
  }

  /** Loading a stage moves what is below it: go there again, unless the person has scrolled on. */
  private scrollToPinned(k: number, behavior?: ScrollBehavior) {
    if (this.app.outline.isPinned(this.stageId(k))) this.app.outline.go(this.stageId(k), behavior);
  }

  /** Headings, summaries and which stages are unfolded. */
  private syncStages(reload = (s: StageHost) => { void s.render(true); }) {
    const open = openStages(this.paddedStates(), { originalCode: this.trackPlanUnused, chosen: this.chosen });
    this.stages.forEach((s, k) => {
      const sec = this.section(k);
      const changed = s.open !== open[k];
      s.open = open[k];
      s.body.hidden = !open[k];
      sec.classList.toggle("is-open", open[k]);
      sec.querySelector("[data-toggle]")!.setAttribute("aria-expanded", String(open[k]));
      if (!changed) return;
      if (open[k] && s.loaded) reload(s); // it may have changed while folded
      s.repoll();
    });
    this.showProgress();
  }

  /** What runs in a stage, or how far it got: below its heading (also while it is folded), in its tag and in the outline. */
  showProgress() {
    const states = this.stages.map((s, k) => (s.running.size ? "running" : this.states[k]));
    const show = (el: Element, html: string) => { if (el.innerHTML !== html) el.innerHTML = html; }; // a screen reader reads each change
    this.stages.forEach((s, k) => {
      const sec = this.section(k);
      const progress = sec.querySelector<HTMLElement>(".stage-progress")!;
      progress.hidden = !s.running.size;
      show(progress, [...s.running.values()].map(({ label, completed, total }) => taskProgress(label, completed, total)).join(""));
      show(sec.querySelector("[data-stage-state]")!, this.statusTagHtml(states[k]));
      sec.querySelector("[data-stage-summary]")!.textContent = states[k] === "running" ? "" : stageReceiptText(k, states[k], this.facts);
    });
    this.drawNav(states);
  }

  private statusTagHtml(st: StepState | undefined): string {
    if (!st || st === "todo") return "";
    const cls = st === "done" ? "done" : st === "running" ? "run" : st === "failed" ? "bad" : "need";
    return `<span class="tag ${cls}">${st === "running" ? `<span class="spin" aria-hidden="true"></span>` : esc(STATE_ICON[st])} ${esc(STATE_LABEL[st])}</span>`;
  }

  /** What each stage shows, as a text to compare: when it changes behind a stage's back (Full AI, the command line), the
   * stage is drawn again. */
  private signatures(resources: ManifestResource[], jobs: Job[], targets: unknown, actions: unknown, shared?: SharedExtraction, descView?: DescriptiveView | "invalid"): string[] {
    const files = (...kinds: string[]) => resources.filter((r) => kinds.includes(r.reprocrowd?.kind ?? "")).map((r) => [r.path, r.hash]);
    const last = (...types: Job["type"][]) => jobs.filter((j) => types.includes(j.type)).map((j) => [j.id, j.status]);
    const inputs = files("input");
    const all = [resources.map((r) => [r.path, r.hash]), jobs.map((j) => [j.id, j.status]), targets];
    const code = files("script", "code");
    const descSig = descView === "invalid" ? "invalid" : descView ? [!!descView.descriptive, !!descView.stale, descView.stale_reason] : null;
    const parts: unknown[] = this.extractionOnly ? [[], [targets, resources.length]] : this.assessmentOnly ? [[all, descSig]] : [
      inputs, [targets, shared?.use, shared?.target_count], [targets, actions, inputs], [targets, actions, inputs, code, last("original_code_assist")],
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
    if (this.paused) return;
    clearTimeout(this.statesTimer);
    let running = false;
    try {
      const [manifest, jobs, targetList, actionList, auto, prov, shared, descView, ai] = await Promise.all([
        this.app.pkg.get<{ resources?: ManifestResource[] }>("/manifest"),
        this.app.pkg.get<Job[]>("/jobs"),
        this.app.pkg.get<unknown[]>("/targets").catch(() => undefined),
        this.originalCode ? undefined : this.app.pkg.get<unknown[]>("/actions").catch(() => undefined),
        this.app.pkg.get<AutomationState | null>("/automation").catch(() => null),
        this.app.pkg.get<PackageProvenance>("/provenance").catch(() => null),
        this.extractionOnly || this.assessmentOnly ? undefined : this.app.pkg.sharedExtraction().catch(() => undefined),
        this.assessmentOnly
          ? this.app.pkg.descriptive().catch((e) => (e instanceof ApiError && e.code === "descriptive_invalid" ? ("invalid" as const) : undefined))
          : undefined,
        this.app.refreshAi(),
      ]);
      const saves = await this.app.pkg.saves(); // after the rest, so that a save in between counts
      running = auto?.status === "running" || jobs.some((j) => j.status === "running");
      if (prov !== null || this.provenance !== null) this.setProvenance(prov);
      const shownAi = JSON.stringify(ai && Object.values(ai.tasks).map((t) => [t.choice, t.source, t.outdated]));
      if (this.seenAi !== undefined && this.seenAi !== shownAi) {
        this.app.onAi?.();
        this.pendingFrom = 0; // the stages name the provider
      }
      this.seenAi = shownAi;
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
        assessmentOnly: this.assessmentOnly,
        inputCount: resources.filter((r) => r.kind === "input").length,
        targets,
        sharedUse: shared?.use,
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
          ? [descriptiveStageState(descView)]
          : withExtraction(stepStates({ originalCode: this.originalCode, resources, jobs, targets, actions }), shared, jobs);
      if (!this.assessmentOnly) {
        this.states = withAiSettings(this.states, ai, this.extractionOnly ? "extraction" : this.originalCode ? "computational" : "recreation", !shared?.extraction);
      }
      if (!this.assessmentOnly && !this.extractionOnly) {
        const step = auto?.status === "running" ? automationStep(auto.stage, this.originalCode) : undefined;
        if (step !== undefined) this.states[step] = "running";
        if (lastOf("install_deps") === "running") this.states[this.originalCode ? 3 : 5] = "running";
      }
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
      this.signatures(manifest.resources ?? [], jobs, targetList, actionList, shared, descView).forEach((sig, k) => {
        const s = this.stages[k];
        const stale = s.seen !== undefined ? s.seen !== sig : s.saves !== saves;
        if (s.loaded) s.seen = sig;
        if ((stale || k >= from) && s.open && !s.running.size && s.loaded) reload.add(s);
      });
      // The extraction is in another package, so it can change again before the last change was noted here.
      const targetsStage = this.stages[1];
      if (shared && targetsStage?.open && targetsStage.loaded && !targetsStage.running.size) {
        const drawn = (targetsStage.part as CurationStep).shared;
        if (drawn && (drawn.use !== shared.use || drawn.target_count !== shared.target_count)) reload.add(targetsStage);
      }
      await Promise.all([...reload].map((s) => s.render(true)));
      if (this.followingFiles) await this.loadOpen();
    } catch (e) {
      if (isBackendDown(e)) return;
      reportProblem("Reading the package", e);
    }
    if (!this.paused && (running || this.pendingFrom !== Infinity)) {
      this.statesTimer = window.setTimeout(() => void this.refreshStates(), 4000);
    }
  }

  private drawNav(states: (StepState | undefined)[]) {
    const stages = this.stages.map(({ part }, k) => ({
      id: this.stageId(k),
      label: this.assessmentOnly ? part.title : `${k + 1}. ${part.title}`,
      state: toSidebarStageState(states[k]),
      stateLabel: states[k] && STATE_LABEL[states[k]],
      detail: states[k] === "running" ? undefined : stageReceiptText(k, states[k], this.facts),
    }));
    const navKey = JSON.stringify(stages);
    if (navKey === this.lastNavKey) return;
    this.lastNavKey = navKey;
    this.app.onStages(stages.map((s, k) => ({ ...s, go: () => void this.go(k), seen: () => this.inView(k) })));
  }

  /** The stage the person is at, for the next time the package opens. */
  private inView(k: number) {
    if (this.assessmentOnly || this.app.state.step === k) return;
    this.app.state.step = k;
    this.app.save();
  }

  setStatus(msg: string, kind: "info" | "error" = "info") {
    this.app.status(msg, kind);
  }
}
