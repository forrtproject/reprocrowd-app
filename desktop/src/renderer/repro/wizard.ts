// The numbered workflow: seven reproduction steps, each backed by the ReproCrowd backend. A step
// loads what it shows from the backend (load), then draws it (draw); the wizard runs them in that order, drops stale
// loads, and polls steps that watch long-running jobs. The route in the header shows where you are; Back and Next in
// the footer move between the steps. Each step in the route also shows its state (done, running, failed, not
// started) from what the package records, with an icon and its name for screen readers as well as a colour.
import { isBackendDown, pkg, type Info } from "../api";
import { reportProblem } from "../errors";
import type { UiState } from "../state";
import type { AutomationState, Document, Job, PackageSummary } from "../types";
import { $, esc, isBackendFailure, showError } from "../util";
import { LookupMappingsStep } from "./mappings";
import { CodegenStep } from "./codegen";
import { CurationStep } from "./curation";
import { InputsStep } from "./inputs";
import { ReportStep } from "./report";
import { RunStep } from "./run";
import { OriginalCodeStep, ScriptStep } from "./script";
import { STATE_ICON, STATE_LABEL, StepState, stepStates } from "./step-states";

/** Whether a package window shows the focused 2-step Extraction stage view. */
export function isExtractionView(track: PackageSummary["track"], hashParams: URLSearchParams): boolean {
  return hashParams.get("stage") === "extraction" || (!!hashParams.get("paper") && track === null);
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

export class Wizard {
  readonly steps: Step[];
  readonly running = new Set<string>();
  extractionOnly = false;
  private body: HTMLElement;
  private pollTimer?: number;
  private seq = 0;
  private drawnStep = -1;
  private started = false;
  /** The route's step states, from the package's records (refreshed on every load and while any step is running). */
  private states: (StepState | undefined)[] = [];
  private statesSeq = 0;
  private statesTimer?: number;

  /** Uses the page's #route (header), #rp-body, #rp-back and #rp-next (footer). */
  constructor(readonly app: AppContext) {
    this.body = $("#rp-body");
    this.steps = [
      new InputsStep(this),
      new CurationStep(this, "targets"),
      new CurationStep(this, "actions"),
      new ScriptStep(this),
      new CodegenStep(this),
      new RunStep(this),
      new ReportStep(this),
    ];
    $("#rp-back").addEventListener("click", () => this.go(this.step - 1));
    $("#rp-next").addEventListener("click", () => this.go(this.step + 1));
    $("#route").addEventListener("click", (e) => {
      const b = (e.target as HTMLElement).closest<HTMLButtonElement>("button[data-step]");
      if (b) this.go(Number(b.dataset.step));
    });
  }

  get step() {
    return Math.max(0, Math.min(this.app.state.step, this.steps.length - 1));
  }

  get originalCode() {
    return this.app.summary().track === "original_code";
  }

  /** Show the saved step (once the tab has restored its state). */
  async start(assessment = false, extractionOnly = false) {
    this.extractionOnly = extractionOnly;
    if (assessment) {
      this.steps.splice(0, this.steps.length, new ReportStep(this, true));
      $("#route").hidden = $("#rp-back").hidden = $("#rp-next").hidden = true;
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
    this.started = true;
    await this.render();
  }

  async go(step: number) {
    if (!this.started || step < 0 || step >= this.steps.length) return;
    this.app.state.step = step;
    this.app.save();
    await this.render();
  }

  /** Load and draw the current step. */
  async render() {
    const seq = ++this.seq;
    const i = this.step;
    const s = this.steps[i];
    this.drawNav();
    if (this.drawnStep !== i) this.body.innerHTML = `<p class="muted pad">Loading…</p>`;
    try {
      await s.load();
    } catch (e) {
      if (seq !== this.seq) return;
      this.body.innerHTML = isBackendDown(e)
        ? `<div class="card"><p class="muted">Waiting for the ReproCrowd backend (see the message at the top). This step loads again when it's back.</p><button id="rp-retry">Retry</button></div>`
        : `<div class="card"><p class="warn">Couldn't load this step. The banner at the top has the details.</p><button id="rp-retry">Retry</button></div>`;
      if (!isBackendDown(e)) reportProblem(`Loading step ${i + 1} (${s.title})`, e);
      $("#rp-retry", this.body).addEventListener("click", () => this.render());
      return;
    }
    if (seq !== this.seq) return; // a newer render started meanwhile
    this.draw();
    if (this.steps.length > 1) void this.refreshStates();
  }

  /** Redraw the current step from what it already loaded (keeps the scroll position). */
  draw() {
    const i = this.step;
    const same = this.drawnStep === i;
    const top = this.body.scrollTop;
    this.drawNav();
    this.steps[i].draw(this.body);
    if (same) this.body.scrollTop = top;
    this.drawnStep = i;
    this.managePolling();
  }

  /** Reads what the route shows for each step. If the manifest or jobs can't be read, the states shown before stay; an
   *  unreadable target or analysis-step list leaves just that step without a state. Reads again while a step or the
   *  automated workflow runs (from any step: its stages between jobs record nothing a step shows as running), and stops
   *  while the backend is unreachable, whose reconnection redraws and so reads again. */
  async refreshStates() {
    clearTimeout(this.statesTimer);
    const seq = ++this.statesSeq;
    let automating = false;
    try {
      const [manifest, jobs, targets, actions, auto] = await Promise.all([
        pkg.get<{ resources?: { path: string; reprocrowd?: { kind?: string } }[] }>("/manifest"),
        pkg.get<Job[]>("/jobs"),
        pkg.get<unknown[]>("/targets").then((v) => v.length).catch(() => undefined),
        this.originalCode ? undefined : pkg.get<unknown[]>("/actions").then((v) => v.length).catch(() => undefined),
        pkg.get<AutomationState | null>("/automation").catch(() => null),
      ]);
      if (seq !== this.statesSeq) return;
      automating = auto?.status === "running";
      const resources = (manifest.resources ?? []).map((r) => ({ path: r.path, kind: r.reprocrowd?.kind ?? "" }));
      const autoState: StepState | undefined = auto?.status === "running"
        ? "running"
        : auto?.status === "failed"
          ? "failed"
          : auto?.status === "paused" || auto?.status === "cancelled" || auto?.status === "interrupted"
            ? "stopped"
            : undefined;
      const next = this.extractionOnly
        ? [
          resources.some((r) => r.kind === "extraction") ? "done" : "todo",
          autoState ?? (targets === undefined ? undefined : targets > 0 ? "done" : "todo"),
        ] as (StepState | undefined)[]
        : stepStates({ originalCode: this.originalCode, resources, jobs, targets, actions });
      if (next.join() !== this.states.join()) {
        this.states = next;
        this.drawNav();
      }
    } catch (e) {
      if (isBackendDown(e)) return; // keep what is shown; reconnecting redraws
    }
    if (seq === this.statesSeq && (automating || this.states.includes("running"))) this.statesTimer = window.setTimeout(() => void this.refreshStates(), 4000);
  }

  private drawNav() {
    const i = this.step;
    $("#route").innerHTML = this.steps
      .map((s, k) => {
        const st = this.states[k];
        const label = `Step ${k + 1}, ${s.title}${st ? `: ${STATE_LABEL[st]}` : ""}`; // aria-current says which is the current one
        return `<button data-step="${k}" class="${k === i ? "on" : ""} ${st ? `st-${st}` : ""}" ${k === i ? `aria-current="step"` : ""} aria-label="${esc(label)}" title="${esc(label)}">${st ? `<span class="route-state" aria-hidden="true">${STATE_ICON[st]}</span>` : ""}${k + 1}. ${esc(s.title)}</button>`;
      })
      .join(`<span class="route-sep" aria-hidden="true">›</span>`);
    const back = $<HTMLButtonElement>("#rp-back");
    back.disabled = i === 0;
    back.textContent = i > 0 ? `← Back: ${this.steps[i - 1].title}` : "← Back";
    const next = $<HTMLButtonElement>("#rp-next");
    next.disabled = i === this.steps.length - 1;
    next.textContent = i < this.steps.length - 1 ? `Next: ${this.steps[i + 1].title} →` : "Next →";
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

  /** Run fn with `key` marked as running (buttons disable), errors in a pop-up (or the problem banner), then reload
   * the step. */
  async busy<T>(key: string, label: string, fn: () => Promise<T>): Promise<T | undefined> {
    this.running.add(key);
    this.setStatus(`⏳ ${label}…`);
    this.draw();
    try {
      const r = await fn();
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
