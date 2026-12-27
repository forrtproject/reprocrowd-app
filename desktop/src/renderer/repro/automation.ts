// The automated workflow, shown on the Inputs step: the same backend coordinator as `rc automation` (POST/GET/DELETE
// …/automation). It runs the existing steps in the backend up to the local report and pauses where a person is needed;
// this card starts it, shows its progress, takes the person to the step where they can act, and resumes it. Consent to
// run the analysis is asked for each start or resume and never stored. (The problem's `hint` names rc commands, for the
// CLI; here the step button stands in for it.)
import { bindRecipe, loadRecipes, recipePicker, type Recipe } from "./recipes";
import { ApiError, cliModel, host, pkg } from "../api";
import { clearRunIntent, getRunIntent } from "../new-repro";
import type { AutomationMode, AutomationPlace, AutomationRequest, AutomationState, BaselineDiff, FailureHint, PackageProvenance, ProvenanceComponent, ProvenanceMode, ScriptState, TemplateView } from "../types";
import { choose, esc, showError } from "../util";
import { failureHintsHtml } from "./run";
import type { Wizard } from "./wizard";

const PROV_LABELS: Record<ProvenanceMode | "not_run", [string, string]> = {
  pure_ai: ["Pure AI", "ok-badge"],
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
          <button type="button" id="auto-restore-baseline"${canRestore ? "" : ` aria-disabled="true"`}${opts.busy ? ` aria-busy="true"` : ""}>${opts.busy ? "Restoring…" : "Restore pure AI run"}</button>
          ${opts.busy ? `<span role="status" class="small muted"><span class="spinner" aria-hidden="true"></span> Restoring pure AI baseline…</span>` : ""}
          ${opts.notice ? `<span class="small warn-inline" id="auto-restore-notice" role="alert">${esc(opts.notice)}</span>` : ""}
        </div>
      </div>`
    : "";
  return `<div class="prov-panel" id="auto-provenance-panel">
    <details id="auto-provenance"${opts.open ? " open" : ""}>
      <summary>Workflow provenance <span class="badge ${modeCls}">${esc(modeLabel)}</span></summary>
      <table class="prov-table"><thead><tr><th>Component</th><th>Status</th><th>Changes</th></tr></thead><tbody>${rows}</tbody></table>
      ${restoreArea}
    </details>
  </div>`;
}

/** The wizard step where the person acts on a pause (the steps are the same for both tracks; step 3 is Original code there). */
const STEP: Partial<Record<AutomationPlace, number>> = { inputs: 0, targets: 1, actions: 2, script: 3, original_code: 3, codegen: 4, run: 5, report: 6 };
const STAGES: Record<AutomationState["stage"], string> = {
  passages: "selecting passages", same_results: "linking repeated results", main_claims: "finding main claims", snapshot: "saving the extraction snapshot",
  prerequisites: "checking the package", targets: "extracting targets", review: "targets ready", actions: "extracting the analysis plan",
  script: "writing the master script", codegen: "implementing the script (coding agent, editing only)", setup: "preparing the authors' code and checking mappings",
  revision: "revising the analysis with reported values (editing only)",
  correction: "correcting the script before comparison (editing only)", mappings: "checking the mappings", consent: "ready to run", dependencies: "installing the packages the scripts need",
  run: "running the analysis", report: "writing the report", figures: "comparing the figures (advice)", done: "done",
};
const STATUS: Record<AutomationState["status"], [string, string]> = {
  running: ["running", "job-running"], paused: ["needs you", "warn-badge"], completed: ["completed", "ok-badge"],
  failed: ["failed", "warn-badge"], cancelled: ["cancelled", ""], interrupted: ["interrupted", "warn-badge"],
};

export class AutomationPanel {
  state: AutomationState | null = null;
  private mode: AutomationMode = "full";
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
  private upfrontAutoIntent = false;

  constructor(private w: Wizard) {
    if (w.extractionOnly) {
      this.mode = "extraction";
    } else if (typeof location !== "undefined") {
      const p = new URLSearchParams(location.hash.slice(1));
      const paper = p.get("paper");
      if (p.get("mode") === "auto" || (paper && getRunIntent(paper) === "auto")) {
        this.upfrontAutoIntent = true;
        this.mode = "full";
      }
    }
  }

  private clearAutoIntent() {
    this.upfrontAutoIntent = false;
    const p = new URLSearchParams(location.hash.slice(1));
    const paper = p.get("paper");
    if (paper) clearRunIntent(paper);
    if (p.has("mode")) {
      p.delete("mode");
      history.replaceState(null, "", "#" + p.toString());
    }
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
    this.state = await pkg.get<AutomationState | null>("/automation");
    await this.loadProvenance();
    if (this.w.originalCode || this.w.extractionOnly) return;
    [this.templates, this.scriptTemplate] = await Promise.all([
      host.service<TemplateView[]>("/v1/templates"),
      pkg.get<ScriptState>("/script").then((s) => s.template),
    ]);
    if (!this.templates.find((t) => t.id === this.template)?.usable) this.template = ""; // its program is gone
  }

  private async loadProvenance() {
    const prov = await pkg.getProvenance();
    this.provenance = prov;
    this.provenanceDiff = prov.baseline
      ? await pkg.getProvenanceDiff().catch((e) => {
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
      this.restoreNotice = "Wait for the running workflow to finish before restoring the pure AI run.";
      return this.w.draw();
    }
    const restorable = this.provenanceDiff ? this.provenanceDiff.can_restore_baseline : p.can_restore_baseline;
    const blockers = this.provenanceDiff?.restore_blockers.length ? this.provenanceDiff.restore_blockers : p.restore_blockers;
    if (!restorable) {
      this.restoreNotice = blockers.length
        ? `Cannot restore yet: ${blockers.join("; ")}.`
        : "No intact pure AI baseline is available to restore.";
      return this.w.draw();
    }
    this.restoreNotice = "";
    this.restoring = true;
    this.w.draw();
    try {
      this.provenance = await pkg.restorePureAiBaseline();
      this.provenanceDiff = null;
      this.w.provenance = this.provenance;
      this.w.app.onProvenance?.(this.provenance);
      this.w.setStatus("Pure AI run restored. Earlier edits remain in the package history.", "info");
      void this.w.refreshStates();
    } catch (e) {
      showError("Restoring the pure AI run", e);
      await this.loadProvenance();
    } finally {
      this.restoring = false;
      this.w.draw();
    }
  }

  /** While a pass runs: refresh, and when it stops, take the person to where they can act (or to the report). */
  async poll() {
    if (this.busy) return;
    const before = this.state;
    const beforeProv = JSON.stringify([this.provenance, this.provenanceDiff]);
    const currentStep = this.w.step;
    const state = await pkg.get<AutomationState | null>("/automation");
    if (this.busy || this.state !== before || this.w.step !== currentStep) return;
    if (JSON.stringify(before) === JSON.stringify(state)) {
      if (!state || state.status !== "running") {
        await this.loadProvenance().catch(() => {});
        if (!this.busy && this.state === before && this.w.step === currentStep
            && JSON.stringify([this.provenance, this.provenanceDiff]) !== beforeProv) {
          this.w.draw();
        }
      }
      return;
    }
    this.state = state;
    await this.loadProvenance().catch((e) => showError("Loading workflow provenance", e));
    void this.w.refreshStates(); // the route follows the workflow's stages and jobs
    if (!state || state.status === "running") return this.w.draw();
    const place = state.status === "completed" ? (state.mode === "extraction" ? "targets" : "report") : state.problem?.place;
    const step = state.status === "completed" || (state.status === "paused" && state.problem?.code !== "execution_consent_required")
      ? STEP[place ?? "inputs"] : undefined;
    this.w.setStatus(state.status === "completed" ? (state.mode === "extraction" ? "Automated extraction: snapshot saved" : "Automated workflow: the report is ready") : `Automated workflow ${STATUS[state.status][0]}: ${state.problem?.detail ?? ""}${step ? " Resume it in step 1 (Inputs) when you're done." : ""}`,
      state.status === "failed" || state.status === "interrupted" ? "error" : "info");
    if (step !== undefined && step !== currentStep) return this.w.go(step);
    return this.w.render();
  }

  private request(action: AutomationRequest["action"], allow: boolean): AutomationRequest {
    const st = this.w.app.state;
    const problem = this.state?.problem?.code;
    const replaceProfiles = action === "start" || this.state?.problem?.place === "settings";
    const replaceSource = action === "start" || problem === "source_missing" || problem === "source_ambiguous";
    const extractionOnly = !!this.w.extractionOnly;
    return {
      action, ...(action === "start" ? {
        mode: extractionOnly ? "extraction" : this.mode,
        ...(!extractionOnly ? { template: (!this.scriptTemplate && this.template) || undefined } : {}),
        targets_recipe: this.targetsRecipe || null,
        ...(!this.w.originalCode && !extractionOnly && this.actionsRecipe ? { actions_recipe: this.actionsRecipe } : {}),
        select_passages: this.selectPassages,
        link_same_results: this.linkSameResults,
        ...(!extractionOnly ? { find_step_settings: this.findStepSettings } : {}),
        find_main_claims: this.findMainClaims,
        ...(!extractionOnly ? { compare_figures: this.compareFigures } : {}),
      } : {}), allow_execution: extractionOnly ? false : allow,
      ...(action === "start" && !this.w.originalCode && !extractionOnly ? { max_revisions: this.maxRevisions } : {}),
      ...(replaceSource ? { extraction: this.w.app.jats() || null } : {}),
      ...(replaceProfiles || problem === "llm_output_invalid" ? {
        llm_profile: st.llmProfile || null, llm_model: st.llmModel ? cliModel(st.llmModel) : null,
      } : {}),
      ...(replaceProfiles && !extractionOnly ? {
        agent_profile: st.agentProfile || null, agent_model: st.agentModel ? cliModel(st.agentModel) : null,
      } : {}),
    };
  }

  /** Consent for this pass: run when the workflow reaches the analysis, or stop there and ask again. null: not started. */
  private async consent(atRun: boolean, action: AutomationRequest["action"]): Promise<boolean | null> {
    const limit = action === "start" ? this.maxRevisions : this.state?.options.max_revisions ?? 2;
    const informed = limit ? ` The agent may use reported values and any comparison to revise the analysis, including repairs to a failed run. This pass allows at most ${limit} revision${limit === 1 ? "" : "s"} in total. The workflow applies these revisions without human review.` : "";
    const what = this.w.originalCode
      ? "may call the setup assistant three times, install additional packages outside the sandbox for its repairs or translations and run the code twice per attempt without human review. It enforces available OS isolation. Otherwise, a staged copy can still access other files on this computer"
      : `runs the generated script twice. It may ask the agent for one blinded correction.${informed} After each change it can install new dependencies outside the sandbox and repeat both runs. The script can access files outside the package`;
    const need = (this.state?.problem?.data.packages ?? {}) as Partial<Record<"r" | "python", string[]>>;
    const names = [...(need.r ?? []), ...(need.python ?? [])];
    const install = atRun && names.length
      ? `<p>First it installs what the scripts need and this computer doesn't have: ${names.map((n) => `<code>${esc(n)}</code>`).join(", ")}. They are downloaded from CRAN or PyPI and installed outside the sandbox, into the package's own library unless ⚙ Settings say otherwise.</p>`
      : atRun ? "" : "<p>Before that, it installs any packages the scripts need and this computer doesn't have (downloaded from CRAN or PyPI, outside the sandbox).</p>";
    const figures = (action === "start" ? this.compareFigures : this.state?.options.compare_figures)
      ? "<p>After the report, it sends the original and the reproduced figures to the provider of the LLM profile for advice on what differs.</p>" : "";
    const text = atRun
      ? `<p>The workflow is ready to run the analysis. It ${what}.</p>${install}${figures}<p>Only continue if you trust the inputs.</p>`
      : `<p>The workflow uses the configured profiles and ends with the local report. Sharing and deposits stay with you.</p>
         <p>When it reaches the analysis, it ${what}.</p>${install}${figures}<p>Allow that now, or have it stop there and ask you.</p>`;
    const choice = await choose("Automated workflow", text, atRun
      ? [["cancel", "Cancel"], ["run", "Allow and run", this.w.originalCode ? "primary llm-action" : "primary"]]
      : [["cancel", "Cancel"], ["ask", "Ask before running", "llm-action"], ["run", "Allow running", "primary llm-action"]]);
    return choice === "run" ? true : choice === "ask" ? false : null;
  }

  private async submit(action: AutomationRequest["action"]) {
    const atRun = action === "resume" && this.state?.problem?.code === "execution_consent_required";
    const needsAsk = !this.w.extractionOnly && (action === "start" ? this.mode === "full" : this.state?.mode !== "extraction");
    const allow = needsAsk ? await this.consent(atRun, action) : false;
    if (allow === null) return;
    this.pending = action;
    if (action === "start" && this.upfrontAutoIntent) this.clearAutoIntent();
    await this.act(action === "start" ? "Starting the automated workflow" : "Resuming the automated workflow", async () => {
      this.state = await pkg.post<AutomationState>("/automation", this.request(action, allow));
    });
  }

  private async act(label: string, fn: () => Promise<void>) {
    this.busy = true;
    this.w.draw();
    try {
      await fn();
    } catch (e) {
      showError(label, e);
      await this.load().catch(() => {});
    } finally {
      this.busy = false;
      this.pending = undefined;
      this.w.draw();
      this.w.repoll();
      void this.w.refreshStates();
    }
  }

  /** The form of the generated analysis. Only for a new script: a pass keeps the one the package has. */
  private templateHtml(off: string): string {
    const kept = this.templates.find((t) => t.id === this.scriptTemplate);
    const chosen = kept?.id ?? (this.template || this.templates.find((t) => t.automatic)?.id);
    const options = [...this.templates].sort((a, b) => Number(b.id === "targets") - Number(a.id === "targets"));
    const hint = kept
      ? "This package already has an analysis script, so the workflow keeps it. To use another form, switch the template in step 4."
      : "The form of the analysis script that the coding agent writes. Packages it needs are installed before the run.";
    return `<label>Analysis code <select id="auto-template" ${kept ? "disabled" : off} aria-describedby="auto-template-help">${options.map((t) =>
      `<option value="${esc(t.id)}" ${t.id === chosen ? "selected" : ""} ${t.usable ? "" : "disabled"}>${esc(t.label)}${t.usable ? "" : ` (${esc(t.command.split(" ")[0])} not found)`}</option>`).join("")}</select></label>
        <p id="auto-template-help" class="hint">${hint}</p>`;
  }

  html(inputsBusy = false): string {
    const s = this.state;
    const original = this.w.originalCode;
    const extractionOnly = !!this.w.extractionOnly;
    const [label, cls] = s ? STATUS[s.status] : ["", ""];
    const head = `<div class="card-head"><h3>${extractionOnly ? "Automated extraction" : "Automated workflow"}</h3>${s ? `<span class="badge ${cls}">${esc(label)}</span>` : ""}</div>`;
    const provBlock = provenanceHtml(this.provenance, this.provenanceDiff, {
      open: this.provenanceOpen, busy: this.restoring, notice: this.restoreNotice, disabled: this.busy || this.running,
    });
    const off = this.busy || inputsBusy ? "disabled" : "";
    if (s?.status === "running") {
      const job = s.job ? ` <span class="muted small">job ${esc(s.job)}</span>` : "";
      // the installation shows in the Run step, or for the authors' code in the Original code step
      const where = s.stage === "codegen" || s.stage === "correction" || s.stage === "revision" ? 4 : s.stage === "run" ? 5 : s.stage === "dependencies" ? (original ? 3 : 5) : undefined;
      return `<div class="card auto-card" id="auto-card">${head}${provBlock}
        <p role="status"><span class="spinner" aria-hidden="true"></span> ${esc(STAGES[s.stage])}…${job}${s.cancel_requested ? " <b>Cancelling</b>" : ""}</p>
        <div class="auto-actions">${where !== undefined ? `<button id="auto-show" data-step="${where}">Show progress</button>` : ""}<button id="auto-cancel" ${this.busy || s.cancel_requested ? "disabled" : ""}>Interrupt / Stop</button></div>
      </div>`;
    }
    if (s && s.status !== "completed") {
      const p = s.problem;
      const step = p?.place ? STEP[p.place] : undefined;
      const consent = p?.code === "execution_consent_required";
      const hints = (p?.data.failure_hints ?? []) as FailureHint[]; // a failed run: what the backend recognised in its log
      // A failed model command: what it printed (a sandboxed CLI that couldn't start says why there). One that never started
      // has no output; its detail names the cause.
      const output = [p?.data.stderr, p?.data.stdout].filter((x): x is string => typeof x === "string" && !!x.trim()).join("\n").trim();
      return `<div class="card auto-card" id="auto-card">${head}${provBlock}
        <div class="${s.status === "paused" ? "warn-soft" : "warn"}" role="alert"><p>${esc(p?.detail ?? "Stopped.")}</p>${output ? `<details><summary>Command output</summary><pre class="auto-output">${esc(output)}</pre></details>` : ""}${p?.place === "settings" ? `<p class="hint">${output ? "If the output shows the profile is the cause, change" : "Change"} the profile in step 2 or 5, or in ⚙ Settings, then resume.</p>` : ""}</div>
        ${hints.length ? failureHintsHtml(hints) : ""}
        ${s.warnings.map((x) => `<p class="hint">${esc(x)}</p>`).join("")}
        <div class="auto-actions">
          ${step !== undefined && step !== 0 ? `<button id="auto-go" data-step="${step}">Go to ${esc(this.w.steps[step].title)}</button>` : ""}
          <button id="auto-resume" class="primary${consent ? "" : " llm-action"}" ${off} ${this.pending === "resume" ? `aria-busy="true"` : ""}>${this.pending === "resume" ? "Resuming…" : consent ? "Allow and run…" : "Resume"}</button>
          <button id="auto-discard" ${off} title="Forget this paused workflow (the package's files stay as they are)">Discard</button>
        </div>
        <p class="hint">Resuming uses the package as it is now, including your edits.</p>
      </div>`;
    }
    const o = s?.outcome;
    const done = s?.mode === "extraction" && o
      ? `<p class="ok" role="status">Saved extraction snapshot #${esc(o.extraction_snapshot)} with ${esc(o.target_count)} targets.</p>
         ${s.warnings.map((x) => `<p class="hint">${esc(x)}</p>`).join("")}
         <div class="auto-actions"><button id="auto-extraction-step" class="primary">Open extraction</button></div>`
      : s && o ? `<p class="ok" role="status">✓ Local report written${o.headline ? ` · ${esc(o.headline)}` : o.reproduced ? ` · ${esc(o.reproduced)} reproduced` : ""}${o.run_status && o.run_status !== "succeeded" ? ` · the run ${esc(o.run_status)}` : ""}.</p>
      ${o.figures_pending.length ? `<p class="hint">Figures awaiting your visual check (step 6): ${o.figures_pending.map(esc).join(", ")}</p>` : ""}
      ${o.unmapped?.length ? `<p class="warn-inline small">No extraction mapping (step 5): ${o.unmapped.map(esc).join(", ")}</p>` : ""}
      ${o.not_extracted?.length ? `<p class="warn-inline small">The run produced nothing for: ${o.not_extracted.map((x) =>
        `${esc(x.target_id)}${x.artifact_relpath ? ` (expected <code>${esc(x.artifact_relpath)}</code>${x.entrypoint ? ` from ${esc(x.entrypoint)}` : ""})` : " (a file its mapping reads; see the report)"}`).join(", ")}</p>` : ""}
      ${o.hint ? `<p class="hint">Fix the scripts (step 4) or the mappings (step 5), then run the workflow again; targets without results can't be checked until the run extracts them.</p>` : ""}
      ${s.warnings.map((x) => `<p class="hint">${esc(x)}</p>`).join("")}
      <div class="auto-actions"><button id="auto-report" class="primary">Open the report</button></div>` : "";
    const radio = (m: AutomationMode, title: string, hint: string) =>
      `<label><input type="radio" name="auto-mode" value="${m}" ${this.mode === m ? "checked" : ""} ${off} /> <b>${title}</b></label><p class="hint">${hint}</p>`;
    if (extractionOnly) {
      const intentBanner = this.upfrontAutoIntent && !s
      ? `<p class="notice small" id="auto-intent-banner"><b>Full AI run selected upfront.</b> Review options if needed, then press <b>Start</b> to approve execution and run end-to-end. <button type="button" class="ghost small-btn" id="auto-intent-dismiss">Dismiss</button></p>`
      : "";
    return `<div class="card auto-card" id="auto-card">${head}${provBlock}${intentBanner}${done}
        <fieldset class="track-choices auto-modes"><legend class="small">${s ? "Run extraction again" : "Extract targets, links and claims from the paper"}</legend>
          ${recipePicker(this.recipes, "targets", this.targetsRecipe, true, off)}
          <label class="inline"><input id="auto-passages" type="checkbox" ${this.selectPassages ? "checked" : ""} ${off} aria-describedby="auto-passages-help" /> Select passages first</label>
          <p id="auto-passages-help" class="hint">For a long paper, one extra model call picks what target extraction needs to read.</p>
          <details id="auto-searches" ${this.searchesOpen ? "open" : ""}>
            <summary>Optional searches</summary>
            <label class="inline"><input id="auto-same-results" type="checkbox" ${this.linkSameResults ? "checked" : ""} ${off} aria-describedby="auto-same-results-help" /> Link numbers that report the same result</label>
            <p id="auto-same-results-help" class="hint">Links repeated values across text and tables without affecting numeric comparison.</p>
            <label class="inline"><input id="auto-main-claims" type="checkbox" ${this.findMainClaims ? "checked" : ""} ${off} aria-describedby="auto-main-claims-help" /> Find the main claims</label>
            <p id="auto-main-claims-help" class="hint">Links the paper's main claims to supporting targets.</p>
          </details>
        </fieldset>
        <div class="auto-actions"><button id="auto-start" class="primary llm-action" ${off} ${this.pending === "start" ? `aria-busy="true"` : ""}>${this.pending === "start" ? "Starting…" : "Run extraction"}</button></div>
        <p class="hint">Runs no study code and needs no data files. Saves an immutable snapshot when finished.</p>
      </div>`;
    }
    const intentBanner = this.upfrontAutoIntent && !s
      ? `<p class="notice small" id="auto-intent-banner"><b>Full AI run selected upfront.</b> Review options if needed, then press <b>Start</b> to approve execution and run end-to-end. <button type="button" class="ghost small-btn" id="auto-intent-dismiss">Dismiss</button></p>`
      : "";
    return `<div class="card auto-card" id="auto-card">${head}${provBlock}${intentBanner}${done}
      <fieldset class="track-choices auto-modes"><legend class="small">${s ? "Run it again" : "Let ReproCrowd do the steps for you, up to the local report"}</legend>
        ${radio("full", "Full run", original
          ? "Extracts and freezes targets, sets up the authors' code, checks mappings against actual outputs and retries failed steps before writing the report. AI repairs and translations can run without human review."
          : "Extracts the targets and the analysis plan, writes the master script, lets the coding agent implement it (editing only), runs it twice and writes the report. The agent can fix failed or incomplete runs once before seeing any comparison.")}
        ${radio("review_targets", "Review targets first", "Stops after the targets so you can check and edit them in step 2; then resume here.")}
        ${recipePicker(this.recipes, "targets", this.targetsRecipe, true, off)}
        <p class="hint">Automatic reuses the other workflow’s targets when available. Choosing a recipe limits reuse to targets made with that recipe. Each value is checked separately.</p>
        ${original ? "" : recipePicker(this.recipes, "actions", this.actionsRecipe, false, off)}
        <p class="hint">This package keeps its existing targets${original ? "" : " and analysis steps"}.</p>
        <label class="inline"><input id="auto-passages" type="checkbox" ${this.selectPassages ? "checked" : ""} ${off} aria-describedby="auto-passages-help" /> Select passages first</label>
        <p id="auto-passages-help" class="hint">For a long paper, one extra model call picks what the extraction of targets${original ? "" : " and of actions"} needs to read. Passages left out that print numbers are checked for missed results afterwards. The details of each LLM run show what was left out and why.</p>
        <details id="auto-searches" ${this.searchesOpen ? "open" : ""}>
          <summary>Optional searches</summary>
          ${original ? "" : `<label class="inline"><input id="auto-same-results" type="checkbox" ${this.linkSameResults ? "checked" : ""} ${off} aria-describedby="auto-same-results-help" /> Link numbers that report the same result</label>
          <p id="auto-same-results-help" class="hint">Without links, the analysis may compute a result that the paper prints in several places more than once.</p>
          <label class="inline"><input id="auto-step-settings" type="checkbox" ${this.findStepSettings ? "checked" : ""} ${off} aria-describedby="auto-step-settings-help" /> Find what the paper leaves open in each step</label>
          <p id="auto-step-settings-help" class="hint">Takes about five minutes per paper. Without it, the coding agent gets no list of the choices it has to name.</p>`}
          <label class="inline"><input id="auto-main-claims" type="checkbox" ${this.findMainClaims ? "checked" : ""} ${off} aria-describedby="auto-main-claims-help" /> Find the main claims</label>
          <p id="auto-main-claims-help" class="hint">Without this search, the report won't automatically link the paper's main claims to the numbers that support them.</p>
        </details>
        <label class="inline"><input id="auto-figures" type="checkbox" ${this.compareFigures ? "checked" : ""} ${off} aria-describedby="auto-figures-help" /> Compare figures with AI (experimental)</label>
        <p id="auto-figures-help" class="hint">After the report, sends each original figure and its reproduction to the LLM profile's provider and asks what differs. The answers appear next to the figures in step 6. They are advice and never count as a match or a review. Needs a profile that runs the Codex CLI, otherwise it is skipped.</p>
        ${original ? "" : `${this.templateHtml(off)}
        <label>Maximum informed revisions <input id="auto-revisions" type="number" min="0" max="5" step="1" required value="${this.maxRevisions}" ${off} aria-describedby="auto-revisions-help" /></label>
        <p id="auto-revisions-help" class="hint">After the first attempt, the agent can repair a failed analysis or investigate differences from the paper. The workflow runs accepted changes twice. Refused or unsuccessful revisions still count toward the limit. Set 0 to disable revisions.</p>`}
      </fieldset>
      <div class="auto-actions"><button id="auto-start" class="primary llm-action" ${off} ${this.pending === "start" ? `aria-busy="true"` : ""}>${this.pending === "start" ? "Starting…" : "Start"}</button></div>
      <p class="hint">Both modes can send paper text to your AI provider before you approve running code. Interpretation, sharing and deposits stay manual.</p>
    </div>`;
  }

  bind(body: HTMLElement) {
    body.querySelectorAll<HTMLInputElement>('input[name="auto-mode"]').forEach((r) => r.addEventListener("change", () => (this.mode = r.value as AutomationMode)));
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
    body.querySelector("#auto-intent-dismiss")?.addEventListener("click", () => {
      this.clearAutoIntent();
      this.w.draw();
    });
    body.querySelector("#auto-start")?.addEventListener("click", () => {
      if (revisions && !revisions.reportValidity()) return;
      this.submit("start").catch((e) => showError("Automated workflow", e));
    });
    body.querySelector("#auto-resume")?.addEventListener("click", () => this.submit("resume").catch((e) => showError("Automated workflow", e)));
    body.querySelector("#auto-cancel")?.addEventListener("click", () =>
      this.act("Cancelling the automated workflow", async () => { await pkg.post("/automation:cancel", {}); await this.load(); }));
    body.querySelector("#auto-discard")?.addEventListener("click", () =>
      this.act("Discarding the automated workflow", async () => { await pkg.del("/automation"); await this.load(); }));
    body.querySelector<HTMLButtonElement>("#auto-go")?.addEventListener("click", (e) => this.w.go(Number((e.currentTarget as HTMLButtonElement).dataset.step)));
    body.querySelector<HTMLElement>("#auto-show")?.addEventListener("click", (e) => this.w.go(Number((e.currentTarget as HTMLElement).dataset.step)));
    body.querySelector("#auto-report")?.addEventListener("click", () => this.w.go(6));
    body.querySelector("#auto-extraction-step")?.addEventListener("click", () => this.w.go(1));
    const provDetails = body.querySelector<HTMLDetailsElement>("#auto-provenance");
    provDetails?.addEventListener("toggle", () => (this.provenanceOpen = provDetails.open));
    body.querySelector("#auto-restore-baseline")?.addEventListener("click", () => {
      this.restoreBaseline().catch((e) => showError("Restoring the pure AI run", e));
    });
  }
}
