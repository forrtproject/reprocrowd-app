// The Run tab of the old pipeline screens (for packages without claims): run the master script (a job of the backend,
// with its log streaming in), then compare the reproduced results with the targets: numbers by the reported rounding
// and a tolerance (the package's stored comparison settings, the same as the Claims step's), tables cell by cell,
// figures side by side with crops of the originals.
import { ApiError, pkg } from "../api";
import type { Comparison, CompareSettings, FigureOriginal, ScriptState } from "../types";
import { esc, when } from "../util";
import { bindComparison, comparisonHtml, cropButtonHtml, STATUS_LABEL } from "./claimresults";
import { appendEvents, JobFollower, statusBadge } from "./jobs";
import type { Step, Wizard } from "./wizard";

export { STATUS_LABEL };

export class RunStep implements Step {
  title = "Run & compare";
  private job = new JobFollower("run");
  private script?: ScriptState;
  private cmp?: Comparison;
  private cmpError?: string;
  private settings: CompareSettings = { rounding: "reported", threshold: 5 };
  private originals: FigureOriginal[] = [];

  constructor(private w: Wizard) {}

  async load() {
    [this.script, this.settings] = await Promise.all([pkg.get<ScriptState>("/script"), pkg.compareSettings(), this.job.load()]);
    await this.loadComparison();
    this.originals = await pkg.get<FigureOriginal[]>("/figures").catch(() => []);
  }

  private async loadComparison() {
    try {
      this.cmp = await pkg.get<Comparison>("/comparison");
      this.cmpError = undefined;
    } catch (e) {
      this.cmp = undefined;
      this.cmpError = e instanceof ApiError && e.code === "results_missing" ? "No outputs/results.json yet: run the master script." : e instanceof ApiError && e.code === "script_missing" ? "No master script yet (the Script tab)." : (e as Error).message;
    }
  }

  pollMs = () => 1000;

  async poll() {
    if (!this.job.running) return;
    await this.job.poll();
    if (!this.job.running) return this.w.render();
    const log = document.querySelector<HTMLElement>("#rp-log");
    if (log) appendEvents(log, this.job.events, true);
  }

  draw(body: HTMLElement) {
    const st = this.w.app.state;
    const j = this.job.job;
    const running = this.job.running;
    const res = j?.result?.type === "run" ? j.result : undefined;
    const c = this.settings;
    body.innerHTML = `
    <div class="card">
      <div class="card-head"><h3>Full run</h3><span class="spacer"></span>
        <button id="rp-run" class="primary" ${running || !this.script?.template ? "disabled" : ""}>${running ? "Running…" : "Run master script"}</button>
        <button id="rp-stop" ${running ? "" : "disabled"}>Stop</button></div>
      <p class="hint">Runs <code>${esc(this.script?.command ?? "(no master script yet)")}</code> in the package folder, as configured in the template. The previous <code>outputs/results.json</code> is removed first, so a failed run never leaves stale results.</p>
      ${j ? `<p>${statusBadge(j)} · ${esc(when(j.created_at))}${res ? ` · results file ${res.results_file ? "✓" : "✗ missing"}` : ""}</p>` : ""}
      ${res?.output_errors.length ? `<div class="warn"><b>outputs/results.json has problems:</b><ul>${res.output_errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></div>` : ""}
      ${res?.output_warnings.length ? `<details class="warn-soft"><summary>${res.output_warnings.length} warning(s)</summary><ul>${res.output_warnings.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></details>` : ""}
      ${j ? `<details ${running || (j.status !== "succeeded") ? "open" : ""}><summary>Run log</summary><div id="rp-log" class="log"></div></details>` : ""}
    </div>
    <div class="card" id="rp-compare">
      <div class="card-head"><h3>Comparison</h3><span class="spacer"></span>
        <label>Rounding <select id="rp-round"><option value="reported" ${c.rounding === "reported" ? "selected" : ""}>as reported</option>${[0, 1, 2, 3, 4, 5, 6].map((d) => `<option value="${d}" ${c.rounding === d ? "selected" : ""}>${d} decimals</option>`).join("")}</select></label>
        <label>Within tolerance up to <input id="rp-thr" type="number" min="0" step="0.5" value="${c.threshold}" style="width:5em" /> %</label></div>
      ${this.cmpError ? `<p class="hint">${esc(this.cmpError)}</p>` : ""}${this.cmp ? comparisonHtml(this.cmp, this.originals) : `<div class="cmp-bar">${cropButtonHtml()}</div>`}
    </div>`;
    const log = body.querySelector<HTMLElement>("#rp-log");
    if (log) appendEvents(log, this.job.events, true);
    body.querySelector("#rp-run")!.addEventListener("click", async () => {
      await this.w.busy("run-start", "Starting the run", () => this.job.start({}));
    });
    body.querySelector("#rp-stop")!.addEventListener("click", () => this.w.busy("stop", "Stopping the run", () => this.job.cancel()));
    // The package's stored settings: every grading view (claims, this comparison, the report) uses the same ones.
    const recompare = (next: CompareSettings) => this.w.busy("compare", "Saving the comparison settings", () => pkg.setCompareSettings(next));
    body.querySelector<HTMLSelectElement>("#rp-round")!.addEventListener("change", (e) => {
      const v = (e.target as HTMLSelectElement).value;
      recompare({ ...c, rounding: v === "reported" ? "reported" : Number(v) });
    });
    body.querySelector<HTMLInputElement>("#rp-thr")!.addEventListener("change", (e) => {
      recompare({ ...c, threshold: Math.max(0, Number((e.target as HTMLInputElement).value) || 0) });
    });
    bindComparison(body, this.w);
  }
}
