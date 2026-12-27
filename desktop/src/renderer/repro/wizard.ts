// Continuous single-canvas workflow notebook rendered inside the unified shell (#scroll > #thread):
// - Every stage renders vertically with a .sep editorial divider and status indicator.
// - To prevent duplicate DOM IDs (#rp-log, #rp-events, #rp-profile, keyboard listeners), ONLY the active stage
//   mounts its full interactive body (#rp-body); other stages display compact 1-line receipts with an Open action.
// - The paper-scoped sidebar (#route) mirrors stage states and jumps straight to any stage smoothly.
// - Loads package provenance and exposes confirmPureAiEdit() so step modules can guard Pure AI-voiding actions.
import { isBackendDown, pkg, type Info } from "../api";
import { reportProblem } from "../errors";
import { confirmVoidPureAi } from "../pure-ai-guard";
import type { Sidebar, SidebarStage } from "../sidebar";
import type { UiState } from "../state";
import type { AutomationState, Document, Job, PackageProvenance, PackageSummary } from "../types";
import { esc, isBackendFailure, showError } from "../util";
import { CodegenStep } from "./codegen";
import { CurationStep } from "./curation";
import { InputsStep } from "./inputs";
import { LookupMappingsStep } from "./mappings";
import { ReportStep } from "./report";
import { RunStep } from "./run";
import { OriginalCodeStep, ScriptStep } from "./script";
import { bindUsage } from "./usage";
import { automationStep, STATE_ICON, STATE_LABEL, StepState, stepStates } from "./step-states";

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
  /** Called every pollMs while the step is shown, if defined. */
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

export class Wizard {
  readonly steps: Step[];
  readonly running = new Map<string, { step: number; label: string; completed?: number; total?: number }>();
  extractionOnly = false;
  assessmentOnly = false;
  provenance: PackageProvenance | null = null;
  private stagesRoot: HTMLElement;
  private body: HTMLElement;
  private pollTimer?: number;
  private seq = 0;
  private drawnStep = -1;
  private started = false;
  /** The route's step states and receipt facts, refreshed on every load and while anything runs. */
  private states: (StepState | undefined)[] = [];
  private receiptFacts: StageReceiptFacts = {
    originalCode: false,
    extractionOnly: false,
    inputCount: 0,
    hasReport: false,
    hasScript: false,
  };
  private statesSeq = 0;
  private statesTimer?: number;
  private lastNavKey = "";

  constructor(readonly app: AppContext) {
    this.stagesRoot = app.stagesContainer ?? document.querySelector<HTMLElement>("#nb-stages") ?? document.querySelector<HTMLElement>("#rp-body")!;
    this.body = document.createElement("div");
    this.body.id = "rp-body";
    this.body.className = "nb-stage-body";
    this.steps = [
      new InputsStep(this),
      new CurationStep(this, "targets"),
      new CurationStep(this, "actions"),
      new ScriptStep(this),
      new CodegenStep(this),
      new RunStep(this),
      new ReportStep(this),
    ];
  }

  get step() {
    return Math.max(0, Math.min(this.app.state.step, this.steps.length - 1));
  }

  get originalCode() {
    return this.app.summary().track === "original_code";
  }

  /**
   * Confirmation gate for any interactive edit, manual run, or manual revision that voids Pure AI provenance.
   * Always fetches fresh provenance so a recent baseline restore or external change never bypasses the warning.
   */
  async confirmPureAiEdit(actionLabel: string): Promise<boolean> {
    try {
      this.provenance = await pkg.get<PackageProvenance>("/provenance");
      this.app.onProvenance?.(this.provenance);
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

  /** Show the saved step inside the continuous vertical notebook. */
  async start(assessment = false, extractionOnly = false) {
    this.assessmentOnly = assessment;
    this.extractionOnly = extractionOnly;
    if (assessment) {
      this.steps.splice(0, this.steps.length, new ReportStep(this, true));
    } else if (extractionOnly) {
      const inputs = new InputsStep(this);
      inputs.title = "Paper & Text";
      const targets = new CurationStep(this, "targets");
      targets.title = "Extraction";
      this.steps.splice(0, this.steps.length, inputs, targets);
    } else if (this.originalCode) {
      const setup = new OriginalCodeStep(this);
      this.steps[3] = setup;
      this.steps[4] = new LookupMappingsStep(this, setup);
    }
    this.receiptFacts = {
      ...this.receiptFacts,
      originalCode: this.originalCode,
      extractionOnly: this.extractionOnly,
    };
    this.started = true;
    this.mountNotebookSkeleton();
    await this.render();
    if (this.step > 0) this.scrollToStage(this.step, "auto");
  }

  async go(step: number) {
    if (!this.started || step < 0 || step >= this.steps.length) return;
    this.app.state.step = step;
    this.app.save();
    await this.render();
    if (this.step === step) this.scrollToStage(step, "smooth");
  }

  scrollToStage(step: number, behavior: ScrollBehavior = "smooth") {
    const effective: ScrollBehavior = behavior === "smooth" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ? "auto" : behavior;
    if (step === 0 && this.app.scrollContainer) {
      this.app.scrollContainer.scrollTo({ top: 0, behavior: effective });
      return;
    }
    const el = this.stagesRoot.querySelector<HTMLElement>(`#stage-${step}`);
    if (el) el.scrollIntoView({ behavior: effective, block: "start" });
  }

  /** Load and draw the current step (updating inactive stage receipts cleanly). */
  async render() {
    const seq = ++this.seq;
    const i = this.step;
    const s = this.steps[i];
    this.syncStageChrome();
    if (this.drawnStep !== i) {
      this.body.innerHTML = `<p class="muted pad"><span class="spinner" aria-hidden="true"></span> Loading ${esc(s.title)}…</p>`;
    }
    try {
      await s.load();
    } catch (e) {
      if (seq !== this.seq) return;
      this.body.innerHTML = isBackendDown(e)
        ? `<div class="card"><p class="muted">Waiting for the ReproCrowd backend (see the message at the top). This step loads again when it's back.</p><button id="rp-retry">Retry</button></div>`
        : `<div class="card"><p class="warn">Couldn't load this step. The banner at the top has the details.</p><button id="rp-retry">Retry</button></div>`;
      if (!isBackendDown(e)) reportProblem(`Loading step ${i + 1} (${s.title})`, e);
      this.body.querySelector("#rp-retry")?.addEventListener("click", () => void this.render());
      return;
    }
    if (seq !== this.seq) return;
    this.draw();
    if (this.steps.length >= 1) void this.refreshStates();
  }

  /** Redraw the current step from what it already loaded (keeps scroll position). */
  draw() {
    const i = this.step;
    const same = this.drawnStep === i;
    const scroller = this.app.scrollContainer;
    const top = scroller?.scrollTop ?? 0;
    this.syncStageChrome();
    this.steps[i].draw(this.body);
    if (same && scroller) scroller.scrollTop = top;
    this.drawnStep = i;
    this.managePolling();
  }

  /** Build the vertical notebook section list once. Active stage owns `#rp-body`; others show 1-line receipts. */
  private mountNotebookSkeleton() {
    this.stagesRoot.innerHTML = `<details class="model-usage sm">
      <summary>Model usage</summary>
      <div class="actions"><span role="status"></span><button type="button" class="ghost small-btn">Refresh</button></div>
      <div class="usage-calls"></div>
    </details>` + this.steps
      .map(
        (s, k) => `<section class="nb-stage" id="stage-${k}" data-step="${k}">
          <div class="sep nb-sep">
            <span class="nb-sep-title">${this.assessmentOnly ? esc(s.title) : `${k + 1}. ${esc(s.title)}`}</span>
            <span class="nb-sep-state" data-stage-state="${k}"></span>
          </div>
          <div class="stage-progress sm" role="status" hidden></div>
          <div class="nb-receipt" data-stage-receipt="${k}" hidden>
            <span class="nb-receipt-text sm m" data-stage-summary="${k}"></span>
            <button type="button" class="ghost small-btn" data-open-stage="${k}">Open</button>
          </div>
          <div class="nb-slot" data-stage-slot="${k}"></div>
        </section>`,
      )
      .join("");
    bindUsage(this.stagesRoot.querySelector<HTMLDetailsElement>(".model-usage")!);
    this.stagesRoot.querySelectorAll<HTMLButtonElement>("[data-open-stage]").forEach((b) => {
      b.addEventListener("click", () => void this.go(Number(b.dataset.openStage)));
    });
  }

  /** Update stage dividers, receipts, `#rp-body` placement, and sidebar outline. */
  private syncStageChrome() {
    const active = this.step;
    const states = this.states.slice();
    for (const task of this.running.values()) states[task.step] = "running";
    if (!this.stagesRoot.querySelector("#stage-0")) this.mountNotebookSkeleton();

    for (let k = 0; k < this.steps.length; k++) {
      const sec = this.stagesRoot.querySelector<HTMLElement>(`#stage-${k}`);
      if (!sec) continue;
      const isOn = k === active;
      sec.classList.toggle("is-active", isOn);
      const tasks = [...this.running.values()].filter((task) => task.step === k);
      const st = states[k];
      const progress = sec.querySelector<HTMLElement>(".stage-progress")!;
      progress.hidden = !tasks.length;
      const message = tasks.map(({ label, completed, total }) =>
        taskProgress(label, completed, total)).join("");
      if (progress.innerHTML !== message) progress.innerHTML = message;
      const badgeEl = sec.querySelector<HTMLElement>(`[data-stage-state="${k}"]`);
      const badge = this.statusTagHtml(st);
      if (badgeEl && badgeEl.innerHTML !== badge) badgeEl.innerHTML = badge;
      const receipt = sec.querySelector<HTMLElement>(`[data-stage-receipt="${k}"]`);
      const summaryEl = sec.querySelector<HTMLElement>(`[data-stage-summary="${k}"]`);
      const slot = sec.querySelector<HTMLElement>(`[data-stage-slot="${k}"]`);
      if (receipt) receipt.hidden = isOn;
      if (summaryEl) summaryEl.textContent = stageReceiptText(k, st, this.receiptFacts);
      if (isOn && slot && this.body.parentElement !== slot) {
        slot.append(this.body);
      }
    }

    this.drawNav(states);
  }

  private statusTagHtml(st: StepState | undefined): string {
    if (!st || st === "todo") return "";
    const cls = st === "done" ? "done" : st === "running" ? "run" : st === "failed" ? "bad" : "need";
    return `<span class="tag ${cls}">${st === "running" ? `<span class="spin" aria-hidden="true"></span>` : esc(STATE_ICON[st])} ${esc(STATE_LABEL[st])}</span>`;
  }

  /** Reads step states, receipt counts, and package provenance without disturbing edits. */
  async refreshStates() {
    clearTimeout(this.statesTimer);
    const seq = ++this.statesSeq;
    let automating = false;
    try {
      const [manifest, jobs, targets, actions, auto, prov] = await Promise.all([
        pkg.get<{ resources?: { path: string; reprocrowd?: { kind?: string } }[] }>("/manifest"),
        pkg.get<Job[]>("/jobs"),
        pkg.get<unknown[]>("/targets").then((v) => v.length).catch(() => undefined),
        this.originalCode ? undefined : pkg.get<unknown[]>("/actions").then((v) => v.length).catch(() => undefined),
        pkg.get<AutomationState | null>("/automation").catch(() => null),
        pkg.get<PackageProvenance>("/provenance").catch(() => null),
      ]);
      if (seq !== this.statesSeq) return;
      automating = auto?.status === "running";
      if (prov !== null || this.provenance !== null) {
        this.provenance = prov;
        this.app.onProvenance?.(prov);
      }
      const resources = (manifest.resources ?? []).map((r) => ({ path: r.path, kind: r.reprocrowd?.kind ?? "" }));
      const autoState: StepState | undefined = auto?.status === "running"
        ? "running"
        : auto?.status === "failed"
          ? "failed"
          : auto?.status === "paused" || auto?.status === "cancelled" || auto?.status === "interrupted"
            ? "stopped"
            : undefined;
      const lastOf = (type: Job["type"]) => [...jobs].reverse().find((j) => j.type === type)?.status;
      this.receiptFacts = {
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
      if (!this.assessmentOnly && !this.extractionOnly) {
        const step = auto?.status === "running" ? automationStep(auto.stage, this.originalCode) : undefined;
        if (step !== undefined) this.states[step] = "running";
        if (lastOf("install_deps") === "running") this.states[this.originalCode ? 3 : 5] = "running";
      }
      this.syncStageChrome();
    } catch (e) {
      if (isBackendDown(e)) return;
    }
    if (seq === this.statesSeq && (automating || this.states.includes("running"))) {
      this.statesTimer = window.setTimeout(() => void this.refreshStates(), 4000);
    }
  }

  private drawNav(states: (StepState | undefined)[]) {
    const sidebar = this.app.sidebar;
    if (!sidebar) return;
    const i = this.step;
    const stages = this.steps.map((s, k) => {
      const st = states[k];
      return {
        id: `stage-${k}`,
        label: this.assessmentOnly ? s.title : `${k + 1}. ${s.title}`,
        state: toSidebarStageState(st),
        stateLabel: st && STATE_LABEL[st],
        detail: k === i || st === "running" ? undefined : stageReceiptText(k, st, this.receiptFacts),
        active: k === i,
      };
    });
    const navKey = JSON.stringify(stages);
    if (navKey === this.lastNavKey) return;
    this.lastNavKey = navKey;
    sidebar.setStages(stages);
  }

  private managePolling() {
    clearInterval(this.pollTimer);
    this.pollTimer = undefined;
    const s = this.steps[this.step];
    if (!this.started || !s.poll) return;
    const ms = s.pollMs?.() ?? 3000;
    if (ms <= 0) return;
    const i = this.step;
    this.pollTimer = window.setInterval(() => {
      if (this.step !== i) return;
      s.poll!().catch(() => {});
    }, ms);
  }

  /** Re-arm polling after a step changed its pace (e.g. a job started). */
  repoll() {
    this.managePolling();
  }

  setStatus(msg: string, kind: "info" | "error" = "info") {
    this.app.status(msg, kind);
  }

  startTask(key: string, label: string) {
    this.running.set(key, { step: this.step, label });
    this.setStatus("");
    this.draw();
  }

  /** Run fn with `key` marked as running (buttons disable), errors in a pop-up (or the problem banner), then reload
   * the step. */
  async busy<T>(key: string, label: string, fn: (progress: (completed: number, total: number) => void) => Promise<T>): Promise<T | undefined> {
    this.startTask(key, label);
    try {
      const r = await fn((completed, total) => {
        const task = this.running.get(key);
        if (!task) return;
        this.running.set(key, { ...task, completed, total });
        this.syncStageChrome();
      });
      this.setStatus(`${label}: done`);
      return r;
    } catch (e) {
      const where = isBackendFailure(e) ? "details in the banner above" : "details in the pop-up";
      this.setStatus(isBackendDown(e) ? `${label} failed: the ReproCrowd backend isn't available` : `${label} failed (${where})`, "error");
      showError(label, e);
      return undefined;
    } finally {
      this.running.delete(key);
      await this.render();
    }
  }
}
