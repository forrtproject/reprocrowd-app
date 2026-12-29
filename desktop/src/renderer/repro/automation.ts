// How the reproduction runs, at the top of the page: Full AI (the backend coordinator behind `rc automation`) or step by
// step. Full AI runs the stages up to the local report and pauses where a person is needed; this panel starts it, shows
// its progress, takes the person to the stage where they can act, and resumes it. Consent to run the analysis is asked for
// each start or resume and never stored. (The problem's `hint` names rc commands, for the CLI; here the stage's button
// stands in for it.)
import { PURE_AI_VOIDING_LABEL } from "../pure-ai-guard";
import { RUN_AGAIN } from "../shared-extraction";
import { automationStep } from "./step-states";
import { bindRecipe, loadRecipes, recipePicker, type Recipe } from "./recipes";
import { ApiError, host } from "../api";
import type { AutomationMode, AutomationPlace, AutomationRequest, AutomationState, BaselineDiff, FailureHint, PackageProvenance, ProvenanceComponent, ProvenanceMode, ScriptState, TemplateView } from "../types";
import { choose, esc, showError, tip } from "../util";
import { failureHintsHtml } from "./run";
import type { RunMode } from "../state";
import type { StageHost, Step } from "./wizard";

const PROV_LABELS: Record<ProvenanceMode | "not_run", [string, string]> = {
  pure_ai: ["Full AI", "ok-badge"],
  edited_ai: ["Edited AI", "warn-badge"],
  custom: ["Custom", ""],
  not_run: ["Not run", ""],
};
const PROV_COMPONENTS: [ProvenanceComponent, string][] = [
  ["inputs", "Inputs"],
  ["extraction", "Extraction"],
  ["code", "Code"],
  ["run", "Run"],
  ["report", "Report"],
];

/** Render the workflow provenance badge, per-component breakdown, and optional baseline restore control. */
export function provenanceHtml(
  prov: PackageProvenance | null,
  diff: BaselineDiff | null,
  opts: { open?: boolean; busy?: boolean; notice?: string; disabled?: boolean } = {},
): string {
  if (!prov) return "";
  const [modeLabel, modeCls] = PROV_LABELS[prov.mode];
  const edited = prov.mode === "edited_ai";
  const rows = PROV_COMPONENTS.map(([key, label]) => {
    const part = prov.components[key];
    const [stLabel, stCls] = PROV_LABELS[part.status];
    const detail = part.status === "edited_ai"
      ? [part.reasons.map((r) => r.replace(/_/g, " ")).join(", "), part.changed_files.length ? `${part.changed_files.length} changed file${part.changed_files.length === 1 ? "" : "s"}` : ""].filter(Boolean).join(" · ") || "edited"
      : "—";
    return `<tr><th scope="row">${esc(label)}</th><td><span class="badge ${stCls}">${esc(stLabel)}</span></td><td class="small muted">${esc(detail)}</td></tr>`;
  }).join("");
  const changed = diff ? [...diff.added, ...diff.modified, ...diff.deleted, ...diff.input_mismatches] : [];
  const restorable = diff ? diff.can_restore_baseline : prov.can_restore_baseline;
  const canRestore = restorable && !opts.disabled && !opts.busy;
  const restoreArea = edited
    ? `<div class="prov-restore">
        ${changed.length ? `<p class="small"><b>Changes since AI run:</b> ${changed.slice(0, 6).map((f) => `<code>${esc(f)}</code>`).join(", ")}${changed.length > 6 ? ` and ${changed.length - 6} more` : ""}</p>` : ""}
        <div class="auto-actions">
          <button type="button" id="auto-restore-baseline"${canRestore ? "" : ` aria-disabled="true"`}${opts.busy ? ` aria-busy="true"` : ""}>${opts.busy ? "Restoring…" : "Restore the Full AI run"}</button>
          ${opts.busy ? `<span role="status" class="small muted"><span class="spinner" aria-hidden="true"></span> Restoring the Full AI run…</span>` : ""}
          ${opts.notice ? `<span class="small warn-inline" id="auto-restore-notice" role="alert">${esc(opts.notice)}</span>` : ""}
        </div>
      </div>`
    : "";
  return `<div class="prov-panel" id="auto-provenance-panel">
    <details id="auto-provenance"${opts.open ? " open" : ""}>
      <summary>How it was made <span class="badge ${modeCls}">${esc(modeLabel)}</span></summary>
      <table class="prov-table"><thead><tr><th>Component</th><th>Status</th><th>Changes</th></tr></thead><tbody>${rows}</tbody></table>
      ${restoreArea}
    </details>
  </div>`;
}

/** The wizard step where the person acts on a pause (the steps are the same for both tracks; step 3 is Original code there). */
const STEP: Partial<Record<AutomationPlace, number>> = { inputs: 0, targets: 1, actions: 2, script: 3, original_code: 3, codegen: 4, run: 5, report: 6 };
const STAGES: Record<AutomationState["stage"], string> = {
  passages: "selecting passages", same_results: "linking repeated results", main_claims: "finding main claims", snapshot: "saving the extraction",
  prerequisites: "checking the package", targets: "extracting targets", review: "targets ready", actions: "extracting the analysis plan",
  script: "writing the master script", codegen: "implementing the script (coding agent, editing only)", setup: "preparing the authors' code and checking mappings",
  revision: "revising the analysis with reported values (editing only)",
  correction: "correcting the script before comparison (editing only)", mappings: "checking the mappings", consent: "ready to run", dependencies: "installing the packages the scripts need",
  run: "running the analysis", report: "writing the report", figures: "comparing the figures (advice)", done: "done",
};
const STATUS: Record<AutomationState["status"], [string, string]> = {
  running: ["running", "run"], paused: ["needs you", "need"], completed: ["completed", "done"],
  failed: ["failed", "bad"], cancelled: ["cancelled", ""], interrupted: ["interrupted", "need"],
};

/** Build the /automation POST body; binds resume requests to the reviewed pass identity and timestamp. */
export function buildAutomationRequest(opts: {
  action: AutomationRequest["action"];
  allow: boolean;
  state: AutomationState | null;
  mode: AutomationMode;
  extractionOnly: boolean;
  originalCode: boolean;
  template: string;
  scriptTemplate: string | null;
  targetsRecipe: string;
  actionsRecipe: string;
  selectPassages: boolean;
  linkSameResults: boolean;
  findStepSettings: boolean;
  findMainClaims: boolean;
  compareFigures: boolean;
  maxRevisions: number;
  extraction: string | null;
}): AutomationRequest {
  const problem = opts.state?.problem?.code;
  const replaceSource = opts.action === "start" || problem === "source_missing" || problem === "source_ambiguous";
  return {
    action: opts.action,
    ...(opts.action === "start" ? {
      mode: opts.extractionOnly ? "extraction" : opts.mode,
      ...(!opts.extractionOnly ? { template: (!opts.scriptTemplate && opts.template) || undefined } : {}),
      targets_recipe: opts.targetsRecipe || null,
      ...(!opts.originalCode && !opts.extractionOnly && opts.actionsRecipe ? { actions_recipe: opts.actionsRecipe } : {}),
      select_passages: opts.selectPassages,
      link_same_results: opts.linkSameResults,
      ...(!opts.extractionOnly ? { find_step_settings: opts.findStepSettings } : {}),
      find_main_claims: opts.findMainClaims,
      ...(!opts.extractionOnly ? { compare_figures: opts.compareFigures } : {}),
    } : opts.state ? {
      expected_started_at: opts.state.started_at,
      expected_updated_at: opts.state.updated_at,
    } : {}),
    allow_execution: opts.extractionOnly ? false : opts.allow,
    ...(opts.action === "start" && !opts.originalCode && !opts.extractionOnly ? { max_revisions: opts.maxRevisions } : {}),
    ...(replaceSource ? { extraction: opts.extraction || null } : {}),
  };
}

export class AutomationPanel implements Step {
  title = "Full AI";
  state: AutomationState | null = null;
  private mode: AutomationMode = "full";
  private settingsOpen = false;
  private againOpen = false;
  private maxRevisions = 2;
  private actionsRecipe = "";
  private targetsRecipe = "";
  private selectPassages = true;
  private searchesOpen = false;
  private linkSameResults = true;
  private findStepSettings = true;
  private findMainClaims = true;
  private compareFigures = false;
  private templates: TemplateView[] = [];
  /** The template picked here; "" = the workflow's own default. */
  private template = "";
  /** The template of the script the package has, which a pass keeps. */
  private scriptTemplate: string | null = null;
  private busy = false;
  /** Start or resume while its request is under way (their buttons say so). */
  private pending?: "start" | "resume";
  private provenance: PackageProvenance | null = null;
  private provenanceDiff: BaselineDiff | null = null;
  private provenanceOpen = false;
  private restoring = false;
  private restoreNotice = "";

  constructor(private w: StageHost) {
    if (w.extractionOnly) this.mode = "extraction";
  }

  get running() {
    return this.state?.status === "running";
  }

  get active() {
    return this.busy || this.running;
  }

  private recipes: Recipe[] = [];

  async load() {
    this.recipes = await loadRecipes().catch((e) => {
      showError("Loading recipes", e);
      return [];
    });
    if (!this.recipes.some((r) => r.task === "targets" && r.name === this.targetsRecipe)) this.targetsRecipe = "";
    if (!this.recipes.some((r) => r.task === "actions" && r.name === this.actionsRecipe)) this.actionsRecipe = "";
    this.state = await this.w.pkg.get<AutomationState | null>("/automation");
    await this.loadProvenance();
    if (this.w.originalCode || this.w.extractionOnly) return;
    [this.templates, this.scriptTemplate] = await Promise.all([
      host.service<TemplateView[]>("/v1/templates"),
      this.w.pkg.get<ScriptState>("/script").then((s) => s.template),
    ]);
    if (!this.templates.find((t) => t.id === this.template)?.usable) this.template = ""; // its program is gone
  }

  private async loadProvenance() {
    const prov = await this.w.pkg.getProvenance();
    this.provenance = prov;
    this.provenanceDiff = prov.baseline
      ? await this.w.pkg.getProvenanceDiff().catch((e) => {
        if (e instanceof ApiError && e.code === "baseline_missing") return null;
        throw e;
      })
      : null;
    const restorable = this.provenanceDiff ? this.provenanceDiff.can_restore_baseline : prov.can_restore_baseline;
    if (restorable || prov.mode !== "edited_ai") this.restoreNotice = "";
  }

  private async restoreBaseline() {
    const p = this.provenance;
    if (!p || this.restoring) return;
    if (this.busy || this.running) {
      this.restoreNotice = "Wait for the running workflow to finish before restoring the Full AI run.";
      return this.w.draw();
    }
    const restorable = this.provenanceDiff ? this.provenanceDiff.can_restore_baseline : p.can_restore_baseline;
    const blockers = this.provenanceDiff?.restore_blockers.length ? this.provenanceDiff.restore_blockers : p.restore_blockers;
    if (!restorable) {
      this.restoreNotice = blockers.length
        ? `Cannot restore yet: ${blockers.join("; ")}.`
        : "No intact Full AI run is available to restore.";
      return this.w.draw();
    }
    this.restoreNotice = "";
    this.restoring = true;
    this.w.draw();
    try {
      this.provenance = await this.w.pkg.restorePureAiBaseline();
      this.provenanceDiff = null;
      this.w.setProvenance(this.provenance);
      this.w.setStatus("Full AI run restored. Earlier edits remain in the package history.", "info");
      void this.w.refreshStates();
    } catch (e) {
      showError("Restoring the Full AI run", e);
      await this.loadProvenance();
    } finally {
      this.restoring = false;
      this.w.draw();
    }
  }

  /** Fast while Full AI runs; slower when idle, so that passes started from the command line still appear. */
  pollMs = () => (this.running ? 1500 : 10000);

  /** While a pass runs: refresh, and when it stops, take the person to where they can act (or to the report). */
  async poll() {
    if (this.busy) return;
    const before = this.state;
    const beforeProv = JSON.stringify([this.provenance, this.provenanceDiff]);
    const state = await this.w.pkg.get<AutomationState | null>("/automation");
    if (this.busy || this.state !== before) return;
    if (JSON.stringify(before) === JSON.stringify(state)) {
      if (!state || state.status !== "running") {
        await this.loadProvenance().catch(() => {});
        if (!this.busy && this.state === before
            && JSON.stringify([this.provenance, this.provenanceDiff]) !== beforeProv) {
          this.w.draw();
        }
      }
      return;
    }
    this.state = state;
    await this.loadProvenance().catch((e) => showError("Loading workflow provenance", e));
    void this.w.refreshStates(); // the route follows the workflow's stages and jobs
    this.w.automationChanged();
    if (!state || state.status === "running") return this.w.draw();
    const place = state.status === "completed" ? (state.mode === "extraction" ? "targets" : "report") : state.problem?.place ?? undefined;
    const step = state.status === "completed" || (state.status === "paused" && state.problem?.code !== "execution_consent_required")
      ? place && STEP[place] : undefined;
    // Stopped without a stage to go to: the panel is where the person is, and says it itself.
    if (state.status !== "completed" && step === undefined) this.w.setStatus("");
    else this.w.setStatus(state.status === "completed" ? (state.mode === "extraction" ? "Extraction finished" : "Full AI finished: the report is ready") : `Full AI ${STATUS[state.status][0]}: ${state.problem?.detail ?? ""}${step !== undefined ? " Resume it at the top when you're done." : ""}`,
      state.status === "failed" || state.status === "interrupted" ? "error" : "info");
    await this.w.render();
    if (step !== undefined) await this.w.go(step);
  }

  /** It names no profiles: the backend uses the reproduction's AI settings. */
  private request(action: AutomationRequest["action"], allow: boolean): AutomationRequest {
    return buildAutomationRequest({
      action,
      allow,
      state: this.state,
      mode: this.mode,
      extractionOnly: !!this.w.extractionOnly,
      originalCode: !!this.w.originalCode,
      template: this.template,
      scriptTemplate: this.scriptTemplate,
      targetsRecipe: this.targetsRecipe,
      actionsRecipe: this.actionsRecipe,
      selectPassages: this.selectPassages,
      linkSameResults: this.linkSameResults,
      findStepSettings: this.findStepSettings,
      findMainClaims: this.findMainClaims,
      compareFigures: this.compareFigures,
      maxRevisions: this.maxRevisions,
      extraction: this.w.app.jats(),
    });
  }

  /** Consent for this pass: run when the workflow reaches the analysis, or stop there and ask again. null: not started. */
  private async consent(atRun: boolean, action: AutomationRequest["action"]): Promise<boolean | null> {
    const limit = action === "start" ? this.maxRevisions : this.state?.options.max_revisions ?? 2;
    const runs = this.w.originalCode
      ? ["It may call the setup assistant three times, install additional packages outside the sandbox for its repairs or translations, and run the code twice per attempt, without human review.",
        "It enforces available OS isolation. Otherwise, a staged copy can still access other files on this computer."]
      : ["It runs the generated script twice, and again after each change. The script can access files outside the package.",
        "It may ask the agent for one blinded correction.",
        ...(limit ? [`After the comparison, the agent may use reported values to revise the analysis, including repairs to a failed run: at most ${limit} informed revision${limit === 1 ? "" : "s"} in total, applied without human review.`] : [])];
    const need = (this.state?.problem?.data.packages ?? {}) as Partial<Record<"r" | "python", string[]>>;
    const names = [...(need.r ?? []), ...(need.python ?? [])];
    const install = atRun && names.length
      ? [`First it installs what the scripts need and this computer doesn't have: ${names.map((n) => `<code>${esc(n)}</code>`).join(", ")}. They are downloaded from CRAN or PyPI and installed outside the sandbox, into the package's own library unless ⚙ Settings say otherwise.`]
      : atRun ? [] : ["It first installs any packages the scripts need and this computer doesn't have (downloaded from CRAN or PyPI, outside the sandbox)."];
    const figures = (action === "start" ? this.compareFigures : this.state?.options.compare_figures)
      ? ["After the report, it sends the original and the reproduced figures to the extraction provider for advice on what differs."] : [];
    const points = `<ul>${[...install, ...runs, ...figures].map((x) => `<li>${x}</li>`).join("")}</ul>`;
    const text = atRun
      ? `<p>The analysis is ready to run on this computer.</p>${points}<p>Only continue if you trust the inputs.</p>`
      : `<p>Full AI uses the selected providers and goes up to the local report. Sharing and deposits stay with you. When it reaches the analysis:</p>${points}
         <p>Allow that now, or have it stop there and ask you.</p>`;
    const choice = await choose(atRun ? "Run the analysis?" : "Before it starts", text, atRun
      ? [["cancel", "Cancel"], ["run", "Allow and run", this.w.originalCode ? "primary llm-action" : "primary"]]
      : [["cancel", "Cancel"], ["ask", "Ask before running", "llm-action"], ["run", "Allow running", "primary llm-action"]]);
    return choice === "run" ? true : choice === "ask" ? false : null;
  }

  private async submit(action: AutomationRequest["action"]) {
    const go = action === "start"
      ? await this.w.confirmPureAiEdit(this.w.extractionOnly ? RUN_AGAIN : PURE_AI_VOIDING_LABEL.restart)
      : this.w.extractionOnly ? await this.w.confirmExtractionChange(RUN_AGAIN) : {};
    if (!go) return;
    const atRun = action === "resume" && this.state?.problem?.code === "execution_consent_required";
    const needsAsk = !this.w.extractionOnly && (action === "start" ? this.mode === "full" : this.state?.mode !== "extraction");
    const request = this.request(action, false);
    const allow = needsAsk ? await this.consent(atRun, action) : false;
    if (allow === null) return;
    this.pending = action;
    await this.act(action === "start" ? "Starting Full AI" : "Resuming Full AI", async () => {
      this.state = await this.w.pkg.post<AutomationState>("/automation", { ...request, allow_execution: allow }, go);
    });
  }

  private async act(label: string, fn: () => Promise<void>) {
    this.busy = true;
    this.w.draw();
    this.w.automationChanged();
    try {
      await fn();
    } catch (e) {
      showError(label, e);
      await this.load().catch(() => {});
    } finally {
      this.busy = false;
      this.pending = undefined;
      this.w.draw();
      this.w.automationChanged();
      void this.w.refreshStates();
    }
  }

  /** The form of the generated analysis. Only for a new script: a pass keeps the one the package has. */
  private templateHtml(off: string): string {
    const kept = this.templates.find((t) => t.id === this.scriptTemplate);
    const chosen = kept?.id ?? (this.template || this.templates.find((t) => t.automatic)?.id);
    const options = [...this.templates].sort((a, b) => Number(b.id === "targets") - Number(a.id === "targets"));
    const hint = kept
      ? "This package already has an analysis script, so the workflow keeps it. To use another form, switch the template in 4. Master script."
      : "The form of the analysis script that the coding agent writes. Packages it needs are installed before the run.";
    return `<div class="set-row"><label>Analysis code <select id="auto-template" ${kept ? "disabled" : off} aria-describedby="auto-template-help">${options.map((t) =>
      `<option value="${esc(t.id)}" ${t.id === chosen ? "selected" : ""} ${t.usable ? "" : "disabled"}>${esc(t.label)}${t.usable ? "" : ` (${esc(t.command.split(" ")[0])} not found)`}</option>`).join("")}</select></label>${tip(hint, "auto-template-help")}</div>`;
  }

  draw(body: HTMLElement) {
    body.innerHTML = this.html(this.w.inputsBusy);
    body.classList.toggle("is-running", this.running);
    this.bind(body);
  }

  /** What was chosen at the top. Packages from before the choice existed: Full AI if it ran here, step by step if the
   * person did the work, and otherwise not chosen yet. */
  private get runMode(): RunMode | null {
    if (this.w.extractionOnly || this.state) return "full";
    return this.w.app?.state?.runMode ?? (this.w.begun ? "steps" : null);
  }

  private setRunMode(mode: RunMode) {
    this.w.app.state.runMode = mode;
    this.w.app.save();
    this.w.draw();
  }

  private check(id: string, on: boolean, off: string, label: string, help: string) {
    return `<div class="set-row"><label class="inline"><input id="${id}" type="checkbox" ${on ? "checked" : ""} ${off} aria-describedby="${id}-help" /> ${label}</label>${tip(help, `${id}-help`)}</div>`;
  }

  /** The settings of a new pass. Everything has a default, so they stay folded away. */
  private settingsHtml(off: string): string {
    const original = this.w.originalCode;
    const extractionOnly = !!this.w.extractionOnly;
    const same = this.check("auto-same-results", this.linkSameResults, off, "Link numbers that report the same result",
      extractionOnly ? "Links repeated values across text and tables without affecting numeric comparison." : "Without links, the analysis may compute a result that the paper prints in several places more than once.");
    const claims = this.check("auto-main-claims", this.findMainClaims, off, "Find the main claims",
      extractionOnly ? "Links the paper's main claims to supporting targets." : "Without this search, the report won't automatically link the paper's main claims to the numbers that support them.");
    return `<details class="auto-settings" id="auto-settings" ${this.settingsOpen ? "open" : ""}><summary>Settings</summary>
      ${extractionOnly ? "" : this.check("auto-review-targets", this.mode === "review_targets", off, "Pause after the targets", "Stops once the targets are found, so you can check and edit them, and goes on when you resume. The reproduction then counts as custom, not as Full AI.")}
      ${recipePicker(this.recipes, "targets", this.targetsRecipe, true, off, extractionOnly ? "" : `Automatic reuses the other workflow’s targets when available. Choosing a recipe limits reuse to targets made with that recipe. Each value is checked separately. A package that already has targets${original ? "" : " or analysis steps"} keeps them.`)}
      ${original || extractionOnly ? "" : recipePicker(this.recipes, "actions", this.actionsRecipe, false, off)}
      ${this.check("auto-passages", this.selectPassages, off, "Select passages first", extractionOnly
        ? "For a long paper, one extra model call picks what target extraction needs to read."
        : `For a long paper, one extra model call picks what the extraction of targets${original ? "" : " and of analysis steps"} needs to read. Passages left out that print numbers are checked for missed results afterwards. The details of each LLM run show what was left out and why.`)}
      <details id="auto-searches" ${this.searchesOpen ? "open" : ""}><summary>Optional searches</summary>
        ${original ? "" : same}
        ${original || extractionOnly ? "" : this.check("auto-step-settings", this.findStepSettings, off, "Find what the paper leaves open in each step", "Takes about five minutes per paper. Without it, the coding agent gets no list of the choices it has to name.")}
        ${claims}
      </details>
      ${extractionOnly ? "" : this.check("auto-figures", this.compareFigures, off, "Compare figures with AI (experimental)", "After the report, sends each original figure and its reproduction to the extraction provider and asks what differs. The answers appear next to the figures in 6. Run & compare. They are advice and never count as a match or a review. Requires Codex.")}
      ${original || extractionOnly ? "" : `${this.templateHtml(off)}
      <div class="set-row"><label>Maximum informed revisions <input id="auto-revisions" type="number" min="0" max="5" step="1" required value="${this.maxRevisions}" ${off} aria-describedby="auto-revisions-help" /></label>${tip("After the first attempt, the agent can repair a failed analysis or investigate differences from the paper. Accepted changes are run twice. Refused or unsuccessful revisions still count toward the limit. Set 0 to disable revisions.", "auto-revisions-help")}</div>`}
    </details>`;
  }

  private startHtml(off: string, label: string): string {
    return `<button id="auto-start" class="primary llm-action" ${off} ${this.pending === "start" ? `aria-busy="true"` : ""}>${this.pending === "start" ? "Starting…" : label}</button>`;
  }

  html(inputsBusy = false): string {
    const s = this.state;
    const original = this.w.originalCode;
    const extractionOnly = !!this.w.extractionOnly;
    const name = extractionOnly ? "Extraction" : "Full AI";
    const provBlock = s || this.provenance?.mode === "edited_ai" ? provenanceHtml(this.provenance, this.provenanceDiff, {
      open: this.provenanceOpen, busy: this.restoring, notice: this.restoreNotice, disabled: this.busy || this.running,
    }) : "";
    const off = this.busy || inputsBusy ? "disabled" : "";
    const box = (cls: string, html: string) => `<section class="auto ${cls}" id="auto-card" aria-label="${extractionOnly ? "Extraction" : "How it runs"}">${html}</section>`;
    if (s?.status === "running") {
      // the installation shows in the Run stage, or for the authors' code in the Original code stage
      const where = ["codegen", "correction", "revision", "run", "dependencies"].includes(s.stage) ? automationStep(s.stage, original) : undefined;
      return box("auto-live", `<p role="status"><span class="spinner" aria-hidden="true"></span> <b>${name}</b> ${esc(STAGES[s.stage])}…${s.cancel_requested ? " <b>Stopping</b>" : ""}</p>
        <div class="auto-actions">${where !== undefined ? `<button id="auto-show" data-step="${where}">Show progress</button>` : ""}<button id="auto-cancel" ${this.busy || s.cancel_requested ? "disabled" : ""}>Interrupt / Stop</button></div>`);
    }
    if (s && s.status !== "completed") {
      const p = s.problem;
      const step = p?.place ? STEP[p.place] : undefined;
      const consent = p?.code === "execution_consent_required";
      const hints = (p?.data.failure_hints ?? []) as FailureHint[]; // a failed run: what the backend recognised in its log
      // A failed model command: what it printed (a sandboxed CLI that couldn't start says why there). One that never started
      // has no output; its detail names the cause.
      const output = [p?.data.stderr, p?.data.stdout].filter((x): x is string => typeof x === "string" && !!x.trim()).join("\n").trim();
      const [label, cls] = STATUS[s.status];
      return box("", `<div class="auto-head"><h2>${name}</h2><span class="tag ${cls}">${esc(label)}</span></div>
        <div class="${s.status === "paused" ? "warn-soft" : "warn"}" role="alert"><p>${esc(p?.detail ?? "Stopped.")}</p>${output ? `<details><summary>Command output</summary><pre class="auto-output">${esc(output)}</pre></details>` : ""}${p?.place === "settings" ? `<p class="hint">${output ? "If the output shows the provider is the cause, change" : "Change"} the provider in Advanced or select a new app default, then resume.</p>` : ""}</div>
        ${hints.length ? failureHintsHtml(hints) : ""}
        ${s.warnings.map((x) => `<p class="hint">${esc(x)}</p>`).join("")}
        <div class="auto-actions">
          <button id="auto-resume" class="primary${consent ? "" : " llm-action"}" ${off} ${this.pending === "resume" ? `aria-busy="true"` : ""} title="Goes on with the package as it is now, including your edits">${this.pending === "resume" ? "Resuming…" : consent ? "Allow and run…" : "Resume"}</button>
          ${step !== undefined && (step !== 0 || p?.place === "inputs") ? `<button id="auto-go" data-step="${step}">Go to ${esc(this.w.titles?.[step] ?? "the stage")}</button>` : ""}
          <button id="auto-discard" ${off} title="Forget this Full AI run and go on step by step. The package's files stay as they are.">Discard</button>
        </div>${provBlock}`);
    }
    const o = s?.outcome;
    const warnings = s?.warnings.map((x) => `<p class="hint">${esc(x)}</p>`).join("") ?? "";
    if (extractionOnly) {
      const done = s && o ? `<p role="status"><span class="ok">✓</span> Extracted ${esc(o.target_count)} targets.</p>${warnings}` : "";
      return box("", `${done || `<p>Extracts the targets, links and claims that all checks of the paper use.</p>`}
        <div class="auto-actions">${this.startHtml(off, s ? "Run extraction again" : "Run extraction")}${done ? `<button id="auto-extraction-step">Go to the targets</button>` : ""}</div>
        ${this.settingsHtml(off)}${provBlock}`);
    }
    if (s && o) {
      return box("", `<p role="status"><span class="ok">✓</span> <b>Full AI</b> finished${o.headline ? ` · ${esc(o.headline.replace(/\.$/, ""))}` : o.reproduced ? ` · ${esc(o.reproduced)} reproduced` : ""}${o.run_status && o.run_status !== "succeeded" ? ` · the run ${esc(o.run_status)}` : ""}.</p>
        ${o.figures_pending.length ? `<p class="hint">Figures awaiting your visual check (6. Run & compare): ${o.figures_pending.map(esc).join(", ")}</p>` : ""}
        ${o.unmapped?.length ? `<p class="warn-inline small">No extraction mapping (5. Lookup mappings): ${o.unmapped.map(esc).join(", ")}</p>` : ""}
        ${o.not_extracted?.length ? `<p class="warn-inline small">The run produced nothing for: ${o.not_extracted.map((x) =>
        `${esc(x.target_id)}${x.artifact_relpath ? ` (expected <code>${esc(x.artifact_relpath)}</code>${x.entrypoint ? ` from ${esc(x.entrypoint)}` : ""})` : " (a file its mapping reads; see the report)"}`).join(", ")}</p>` : ""}
        ${o.hint ? `<p class="hint">Fix the scripts (4) or the mappings (5), then run it again; targets without results can't be checked until the run extracts them.</p>` : ""}
        ${warnings}
        <div class="auto-actions"><button id="auto-report" class="primary">Go to the report</button></div>
        <details class="auto-again" id="auto-again" ${this.againOpen ? "open" : ""}><summary>Run it again</summary>${this.settingsHtml(off)}<div class="auto-actions">${this.startHtml(off, "Start Full AI")}</div></details>${provBlock}`);
    }
    const mode = this.runMode;
    if (mode === "steps") {
      return box("auto-line", `<p><b>Step by step</b> <span class="muted">You decide at each stage below.</span></p>
        <button type="button" class="link-btn" data-run-mode="full" title="AI does the stages that are left, up to the report.${this.w.begun ? " As you started by hand, the reproduction isn't marked Full AI." : ""}">Switch to Full AI</button>${provBlock}`);
    }
    const pick = (m: RunMode, title: string, text: string) =>
      `<button type="button" class="pick" data-run-mode="${m}" aria-pressed="${mode === m}"><b>${title}</b><span>${text}</span></button>`;
    return box("", `<h2>How should it run?</h2>
      <div class="picks" role="group" aria-label="How should it run?">
        ${pick("full", "Full AI", "Asks for permission once, then runs through to the report. You can interrupt it.")}
        ${pick("steps", "Step by step", "Stops for your decisions: targets, open questions, running code and the comparison.")}
      </div>
      <div class="auto-full" ${mode === "full" ? "" : "hidden"}>
        <div class="auto-actions">${this.startHtml(off, "Start Full AI")}<span class="hint">${this.w.inputCount ? "" : original ? "Add the data and the authors' scripts below first. " : "Add the study's data below first. "}Paper text goes to your AI provider.</span></div>
        ${this.settingsHtml(off)}
      </div>${provBlock}`);
  }

  bind(body: HTMLElement) {
    body.querySelectorAll<HTMLButtonElement>("[data-run-mode]").forEach((b) => b.addEventListener("click", () => this.setRunMode(b.dataset.runMode as RunMode)));
    const review = body.querySelector<HTMLInputElement>("#auto-review-targets");
    review?.addEventListener("change", () => (this.mode = review.checked ? "review_targets" : "full"));
    const folds: [string, (open: boolean) => void][] = [["#auto-settings", (o) => (this.settingsOpen = o)], ["#auto-again", (o) => (this.againOpen = o)]];
    for (const [id, set] of folds) {
      const d = body.querySelector<HTMLDetailsElement>(id);
      d?.addEventListener("toggle", (e) => { if (e.target === d) set(d.open); });
    }
    bindRecipe(body, this.recipes, "targets", (name) => this.targetsRecipe = name);
    bindRecipe(body, this.recipes, "actions", (name) => this.actionsRecipe = name);
    const select = body.querySelector<HTMLInputElement>("#auto-passages");
    select?.addEventListener("change", () => (this.selectPassages = select.checked));
    const searches = body.querySelector<HTMLDetailsElement>("#auto-searches");
    searches?.addEventListener("toggle", () => (this.searchesOpen = searches.open));
    const links = body.querySelector<HTMLInputElement>("#auto-same-results");
    links?.addEventListener("change", () => (this.linkSameResults = links.checked));
    const settings = body.querySelector<HTMLInputElement>("#auto-step-settings");
    settings?.addEventListener("change", () => (this.findStepSettings = settings.checked));
    const claims = body.querySelector<HTMLInputElement>("#auto-main-claims");
    claims?.addEventListener("change", () => (this.findMainClaims = claims.checked));
    const figures = body.querySelector<HTMLInputElement>("#auto-figures");
    figures?.addEventListener("change", () => (this.compareFigures = figures.checked));
    body.querySelector<HTMLSelectElement>("#auto-template")?.addEventListener("change", (e) => (this.template = (e.currentTarget as HTMLSelectElement).value));
    const revisions = body.querySelector<HTMLInputElement>("#auto-revisions");
    revisions?.addEventListener("input", () => {
      if (revisions.validity.valid) this.maxRevisions = revisions.valueAsNumber;
    });
    body.querySelector("#auto-start")?.addEventListener("click", () => {
      if (revisions && !revisions.reportValidity()) return;
      this.submit("start").catch((e) => showError("Full AI", e));
    });
    body.querySelector("#auto-resume")?.addEventListener("click", () => this.submit("resume").catch((e) => showError("Full AI", e)));
    body.querySelector("#auto-cancel")?.addEventListener("click", () =>
      this.act("Stopping Full AI", async () => { await this.w.pkg.post("/automation:cancel", {}); await this.load(); }));
    body.querySelector("#auto-discard")?.addEventListener("click", () =>
      this.act("Discarding the Full AI run", async () => {
        await this.w.pkg.del("/automation");
        this.w.app.state.runMode = "steps";
        this.w.app.save();
        await this.load();
      }));
    body.querySelector<HTMLButtonElement>("#auto-go")?.addEventListener("click", (e) => this.w.go(Number((e.currentTarget as HTMLButtonElement).dataset.step)));
    body.querySelector<HTMLElement>("#auto-show")?.addEventListener("click", (e) => this.w.go(Number((e.currentTarget as HTMLElement).dataset.step)));
    body.querySelector("#auto-report")?.addEventListener("click", () => this.w.go(6));
    body.querySelector("#auto-extraction-step")?.addEventListener("click", () => this.w.go(1));
    const provDetails = body.querySelector<HTMLDetailsElement>("#auto-provenance");
    provDetails?.addEventListener("toggle", () => (this.provenanceOpen = provDetails.open));
    body.querySelector("#auto-restore-baseline")?.addEventListener("click", () => {
      this.restoreBaseline().catch((e) => showError("Restoring the Full AI run", e));
    });
  }
}
