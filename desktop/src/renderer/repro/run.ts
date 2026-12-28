// Step 6: run the master script (a job of the backend, with its log streaming in), then compare the reproduced
// results with the targets: numbers by the reported rounding and the distance in the last digit, tables cell by cell, figures side by
// side with crops of the originals.
import { taskProvider } from "../profiles";
import { ApiError, cliOf, host, type Pkg } from "../api";
import { sandboxControls, sandboxPlatform, stagedNote } from "../isolation";
import { PURE_AI_VOIDING_LABEL } from "../pure-ai-guard";
import type { AttemptsView, Cell, CodeCheckReport, Comparison, CompareRow, CropOutcome, DeterminismCheck, FailureHint, FigureAttestation, FigureComparison, FigureComparisons, FigureOriginal, Blocker, PackageVerdict, Job, LlmProfile, RunIsolation, RunIsolationStatus, ScriptState, Status } from "../types";
import { FIGURE_HEIGHT, partialUnits } from "../state";
import { blobUrl, confirmDialog, dataUrl, esc, showError, tip, trunc, when } from "../util";
import { summaryHtml } from "./attempts";
import { appendEvents, JobFollower, statusBadge } from "./jobs";
import { installSummary } from "./script";
import { blockersHtml, claimCountsHtml, claimLabel, infoPopup, provenanceLabel, reviewDecision, verdictBadge } from "./original-code";
import type { StageHost, Step } from "./wizard";

const IMAGE_TYPES: Record<string, string> = { png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", gif: "image/gif", webp: "image/webp", svg: "image/svg+xml", bmp: "image/bmp", avif: "image/avif" };

/**
 * The media type to show a package image as: the one the backend serves it with if that is an image type, else one
 * from the file's extension, else PNG (the original figures, served without one). An SVG needs its own type to show.
 */
export function imageType(path: string, served?: string | null): string {
  const t = served?.split(";")[0].trim().toLowerCase();
  if (t?.startsWith("image/")) return t;
  const ext = /\.([a-z0-9]+)$/i.exec(path.split("?")[0])?.[1]?.toLowerCase();
  return (ext && IMAGE_TYPES[ext]) || "image/png";
}

/** A package image's bytes with its media type. */
export async function packageImage(pkg: Pkg, sub: string): Promise<{ data: ArrayBuffer; type: string }> {
  const f = await pkg.file(sub);
  return { data: f.data, type: imageType(sub, f.type) };
}

export const STATUS_LABEL: Record<Status, string> = { match: "match", rounding_match: "rounding match", partial: "partial", deviation: "deviation", missing: "missing", figure: "compare visually", unparsable: "unparsable" };

/** "176 of 190 table cells", with cells the code doesn't produce. */
export function tableCellsText(tc?: { matched: number; total: number; not_produced: number } | null): string {
  if (!tc?.total) return "";
  return `${tc.matched} of ${tc.total} table cells match${tc.not_produced ? ` (${tc.not_produced} not produced by the code)` : ""}`;
}

export class RunStep implements Step {
  title = "Run & compare";
  private job = new JobFollower(() => this.w.pkg, "run");
  /** Track B: installing what the scripts need (the Original code step has its own for the authors' code). */
  private install = new JobFollower(() => this.w.pkg, "install_deps");
  private script?: ScriptState;
  private codeChecks?: CodeCheckReport;
  private cmp?: Comparison;
  private cmpSort: CompareSort = { key: "id", dir: "ascending" };
  private cmpError?: string;
  private originals: FigureOriginal[] = [];
  private figureAdvice: FigureComparison[] = [];
  private adviceSeq = 0;
  private urls: string[] = [];
  private codeChecksSeq = 0;
  private runTwice?: boolean;
  private allowUnconfined = false;
  private isolation?: RunIsolationStatus;
  private verdict?: PackageVerdict;
  private hasEntrypoints = false;
  private attempts?: AttemptsView;
  /** Track B: the first attempt is still open, so the comparison waits until the person reveals it (which freezes the attempt). */
  private held = false;
  private attemptsError: string | undefined;
  private revealed = false;

  constructor(private w: StageHost) {}

  async load() {
    const advice = ++this.adviceSeq;
    void this.w.pkg.get<FigureComparisons>("/figures/comparison").then((r) => {
      if (advice !== this.adviceSeq) return;
      const changed = JSON.stringify(r.figures) !== JSON.stringify(this.figureAdvice);
      this.figureAdvice = r.figures;
      if (changed) this.w.draw(true);
    }, () => { if (advice === this.adviceSeq) this.figureAdvice = []; });
    if (this.w.originalCode) {
      // Start following any active job before reading verdict and comparison, so its completion triggers a reload.
      await this.job.load();
      const [spec, isolation, verdict, originals] = await Promise.all([
        this.w.pkg.originalCode(), host.runIsolation(), this.w.pkg.verdict(), this.w.pkg.get<FigureOriginal[]>("/figures"),
        this.loadComparison(),
      ]);
      this.hasEntrypoints = !!spec?.entrypoints.some((e) => e.enabled);
      this.isolation = isolation;
      this.verdict = verdict;
      this.originals = originals;
      if (!sandboxControls(isolation).allowUnconfined) this.allowUnconfined = false;
      return;
    }
    const jobs = await this.w.pkg.get<Job[]>("/jobs");
    [this.script] = await Promise.all([this.w.pkg.get<ScriptState>("/script"), this.job.load(jobs), this.install.load(jobs)]);
    // Load advisory static checks asynchronously so large text inputs never block Step 6 or /comparison.
    const seq = ++this.codeChecksSeq;
    this.w.pkg.get<CodeCheckReport>("/code-checks").then(
      (cc) => {
        if (seq !== this.codeChecksSeq) return;
        const changed = JSON.stringify(cc) !== JSON.stringify(this.codeChecks);
        this.codeChecks = cc;
        if (changed) this.w.draw(true);
      },
      () => {
        if (seq !== this.codeChecksSeq) return;
        this.codeChecks = undefined;
        this.w.draw(true);
      },
    );
    await this.loadAttempts();
    if (this.held) {
      this.cmp = undefined;
      this.cmpError = undefined;
    } else await this.loadComparison();
    this.originals = await this.w.pkg.get<FigureOriginal[]>("/figures").catch(() => []);
  }

  /** Track B: install what the scripts need, with the latest installation's outcome and log. */
  private installHtml(disabled: boolean): string {
    const j = this.install.job;
    const res = j?.result?.type === "install_deps" ? j.result : undefined;
    return `<div class="actions"><button id="rp-install" ${disabled ? "disabled" : ""} title="Install what the scripts load or install.R / requirements.txt list and this computer doesn't have">${this.install.running ? "Installing packages…" : "Install missing packages…"}</button></div>
      ${j ? `<details ${this.install.running || j.status !== "succeeded" ? "open" : ""}><summary>Package installation ${statusBadge(j)} · ${esc(when(j.created_at))}</summary>
        ${res ? installSummary(res) : ""}${j.error ? `<p class="warn">${esc(j.error)}</p>` : ""}<div id="rp-install-log" class="log"></div></details>` : ""}`;
  }

  /** An unknown stage holds the comparison: revealing it by accident would freeze the first attempt. */
  private async loadAttempts() {
    try {
      this.attempts = await this.w.pkg.attempts();
      this.attemptsError = undefined;
      // Any comparison shown freezes the first attempt, hand-written code included: it waits for an explicit reveal.
      this.held = this.attempts.stage === "first";
    } catch (e) {
      this.attempts = undefined;
      this.attemptsError = (e as Error).message;
      this.held = !this.revealed;
    }
  }

  /** Errors (run_required, results_missing, job_running) leave the attempt open and are shown; the wizard redraws after. */
  private async reveal() {
    await this.loadComparison();
    if (this.cmpError) throw new Error(this.cmpError);
    this.revealed = true;
    this.held = false;
  }

  private async loadComparison() {
    const c = this.w.app.state.compare;
    try {
      this.cmp = await this.w.pkg.get<Comparison>("/comparison", { rounding: String(c.rounding), partial_units: c.partial_units });
      this.cmpError = undefined;
    } catch (e) {
      this.cmp = undefined;
      this.cmpError = e instanceof ApiError && e.code === "results_missing"
        ? this.w.originalCode ? "No reproduced results are available." : "No outputs/results.json yet: run the master script."
        : e instanceof ApiError && e.code === "run_required"
          ? "Run the master script first: the first attempt is compared on the results of its latest run."
        : e instanceof ApiError && e.code === "script_missing"
          ? this.w.originalCode ? "Freeze the targets in step 4 to compare results." : "No master script yet (step 4)."
          : (e as Error).message;
    }
  }

  pollMs = () => 1000;

  async poll() {
    if (this.install.running) {
      await this.install.poll();
      if (!this.install.running) return this.w.render();
      const log = this.w.body.querySelector<HTMLElement>("#rp-install-log");
      if (log) appendEvents(log, this.install.events, false);
    }
    if (!this.job.running) return;
    await this.job.poll();
    if (!this.job.running) return this.w.render();
    const log = this.w.body.querySelector<HTMLElement>("#rp-log");
    if (log) appendEvents(log, this.job.events, true);
  }

  draw(body: HTMLElement) {
    const st = this.w.app.state;
    const j = this.job.job;
    const running = this.job.running;
    const installing = this.install.running;
    const res = j?.result?.type === "run" ? j.result : undefined;
    const c = st.compare;
    const original = this.w.originalCode;
    const twice = this.runTwice ?? original;
    const unconfined = sandboxControls(this.isolation).allowUnconfined;
    const busy = ["run-start", "stop", "attest", "endorse", "crop", "figure-advice"].some((key) => this.w.running.has(key));
    const det = original ? res?.claim_determinism : res?.determinism;
    const attesting = original ? {
      disabled: !!running || busy,
      recorded: new Map((this.verdict?.claims ?? [])
        .flatMap((c) => c.figure_attestation ? [[c.target_id, c.figure_attestation] as const] : [])),
    } : undefined;
    body.innerHTML = `
    <div class="card">
      <div class="card-head"><h3>${original ? "Authors' scripts" : "Run the analysis"}</h3>${original ? "" : tip(`Runs ${this.script?.command ?? "the master script"} in the package folder (in a staged copy of it where no OS sandbox is available). Any previous outputs/results.json is cleared first.`)}<span class="spacer"></span>
        <label class="inline small" title="${original ? "Run in two independent staged workspaces and compare extracted claims" : "Run the master script twice sequentially and compare outputs/results.json and generated files"}"><input id="rp-twice" type="checkbox" ${twice ? "checked" : ""} ${running || (original && busy) ? "disabled" : ""} /> Check determinism (2 runs)</label>
        <button id="rp-run" class="primary" ${running || installing || (original ? busy || !this.isolation || !this.hasEntrypoints || (unconfined && !this.allowUnconfined) : !this.script?.template) ? "disabled" : ""}>${running ? "Running…" : original ? (twice ? "Run original code (2×)" : "Run original code") : twice ? "Run twice" : "Run master script"}</button>
        <button id="rp-run-stop" ${running && (!original || !busy) ? "" : "disabled"}>Stop</button></div>
      ${original ? this.originalRunHint(unconfined, !!running || busy) : ""}
      ${original ? "" : this.installHtml(!!running || installing || busy || !this.script?.template)}
      ${j ? `<p>${statusBadge(j)} · ${esc(when(j.created_at))}${res ? ` · results file ${res.results_file ? "✓" : "✗ missing"}` : ""}</p>` : ""}
      ${!original ? stagedNote(j, "run") : ""}
      ${!original && res?.isolation ? isolationHtml(res.isolation) : ""}
      ${res?.failure_hints?.length ? failureHintsHtml(res.failure_hints) : ""}
      ${det ? determinismHtml(det, original) : ""}
      ${res?.output_errors.length ? `<div class="warn"><b>outputs/results.json has problems:</b><ul>${res.output_errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></div>` : ""}
      ${res?.output_warnings.length ? `<details class="warn-soft"><summary>${res.output_warnings.length} ${res.output_warnings.length === 1 ? "warning" : "warnings"}</summary><ul>${res.output_warnings.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></details>` : ""}
      ${this.codeChecks ? codeChecksHtml(this.codeChecks) : ""}
      ${j ? `<details ${running || (j.status !== "succeeded") ? "open" : ""}><summary>Run log</summary><div id="rp-log" class="log"></div></details>` : ""}
    </div>
    ${this.verdict ? verdictHtml(this.verdict, !!running || busy) : ""}
    <div class="card" id="rp-compare" style="--fig-h:${st.figureHeight}px">
      <div class="card-head"><h3>${original ? "Exploratory comparison" : "Comparison"}</h3><span class="spacer"></span>
        ${this.cmp?.rows.some((r) => r.type === "figure") ? `<label title="Height of figures in the table">Figure size <input id="rp-figsize" type="range" min="${FIGURE_HEIGHT.min}" max="${FIGURE_HEIGHT.max}" step="20" value="${st.figureHeight}" /></label>` : ""}
        <label>Rounding <select id="rp-round"><option value="reported" ${c.rounding === "reported" ? "selected" : ""}>as reported</option>${Array.from({ length: 11 }, (_, d) => `<option value="${d}" ${c.rounding === d ? "selected" : ""}>${d} decimal${d === 1 ? "" : "s"}</option>`).join("")}</select></label>
        <label title="A number off by 1 in its last decimal is a rounding match and counts as a match. Any other counts as partial if it is off by at most this many units of the last digit, or by 1 if the paper prints a single significant digit. Bounds such as p &lt; .05 are never partial. A partial result is not a match.">Partial up to ±<input id="rp-partial" type="number" min="0" max="9" step="1" value="${c.partial_units}" style="width:4em" /> in the last digit</label>
        <button id="rp-crop" title="Get the original figures of figure targets: as published where possible, otherwise from the PDF" ${original && (running || busy) ? "disabled" : ""}>Get original figures</button>
        ${this.originals.length && this.cmp?.rows.some((r) => r.status === "figure") ? `<button id="rp-figure-advice" class="llm-action" aria-busy="${this.w.running.has("figure-advice")}" title="Ask a model what differs between each original and reproduced figure. Advice only." ${running || busy ? "disabled" : ""}>Compare figures with AI…</button>` : ""}</div>
      ${!original && this.held ? `<div class="gen-row"><div><b>The results haven't been compared with the paper yet.</b><div>Comparing freezes the first attempt: its code, runs and results stay on record, and later changes count as informed revisions. This can't be undone. ${tip("Run the analysis as often as you like before that; an unchanged rerun is a repeat run of the same attempt.")}</div>${this.attemptsError ? `<div class="hint warn-inline">The record of attempts could not be read (${esc(this.attemptsError)}); the comparison stays hidden until you reveal it.</div>` : ""}</div><button id="rp-reveal-cmp" class="primary" ${running || this.w.running.has("reveal") ? "disabled" : ""}>Compare and freeze</button></div>` : ""}
      ${!original && !this.held && this.attempts?.summary ? summaryHtml(this.attempts.summary) : ""}
      ${this.cmpError ? `<p class="hint">${esc(this.cmpError)}</p>` : this.cmp ? compareHtml(this.cmp, this.originals, attesting, this.figureAdvice, this.cmpSort) : ""}
    </div>`;
    const log = body.querySelector<HTMLElement>("#rp-log");
    if (log) appendEvents(log, this.job.events, true);
    const installLog = body.querySelector<HTMLElement>("#rp-install-log");
    if (installLog) appendEvents(installLog, this.install.events, false);
    body.querySelector("#rp-install")?.addEventListener("click", async () => {
      if (!await confirmDialog("Install missing packages", `<p>Installs the packages the scripts load, or <code>install.R</code> / <code>requirements.txt</code> list, that this computer doesn't have. They are downloaded from CRAN or PyPI and installed outside the sandbox, into the package's own library unless ⚙ Settings say otherwise.</p><p>None of the package's scripts runs, and <code>install.R</code> is only read for its package names.</p>`, "Install")) return;
      await this.w.busy("run-start", "Starting package installation", () => this.install.start({ from_discovery: true }));
    });
    body.querySelector<HTMLInputElement>("#rp-twice")!.addEventListener("change", (e) => {
      this.runTwice = (e.target as HTMLInputElement).checked;
      this.w.draw();
    });
    body.querySelector("#rp-run")!.addEventListener("click", async () => {
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.manualRun))) return;
      const options = {
        runs: twice ? 2 : 1,
        ...(original ? { allow_unconfined: unconfined && this.allowUnconfined } : {}),
      } satisfies { runs: 1 | 2; allow_unconfined?: boolean };
      await this.w.busy("run-start", twice ? "Starting 2-run determinism check" : "Starting the run", async () => {
        try {
          await this.job.start(options);
        } finally {
          this.allowUnconfined = false;
        }
      });
    });
    body.querySelector<HTMLInputElement>("#rp-unconfined")?.addEventListener("change", (e) => {
      this.allowUnconfined = (e.target as HTMLInputElement).checked;
      body.querySelector<HTMLButtonElement>("#rp-run")!.disabled = !!running || busy || !this.hasEntrypoints || !this.allowUnconfined;
    });
    body.querySelector("#rp-iso-info")?.addEventListener("click", (e) => {
      e.preventDefault();
      const iso = this.isolation;
      const runIso = res?.isolation;
      if (!iso) return;
      const platform = sandboxPlatform(iso.platform);
      const risks = iso.residual_risks?.length
        ? `<h4>Limits</h4><ul class="original-findings">${iso.residual_risks.map((r) => `<li>${esc(r)}</li>`).join("")}</ul>` : "";
      const envRow = runIso
        ? `<span>Last run environment</span><span>${esc(runIso.network_denied_by === "proxy" ? "Proxy-restricted network" : "Network blocked by sandbox")} · TZ ${esc(runIso.tz)} · ${esc(runIso.locale)}${runIso.clean_home ? " · isolated HOME/TMPDIR" : ""}</span>` : "";
      infoPopup("Sandbox & environment", `
        <div class="kv">
          <span>Platform</span><span>${esc(platform)}</span>
          <span>Backend</span><code>${esc(iso.backend)}</code>
          <span>Status</span><span>${esc(iso.detail)}</span>
          ${envRow}
        </div>
        ${risks}`);
    });
    const shown = this.verdict;
    body.querySelector("#rp-review-verdict")?.addEventListener("click", async () => {
      if (!shown) return;
      const decision = await reviewDecision("Review Computational verdict", `
        <p>${verdictBadge(shown.package_status)} ${esc(shown.reason)}</p>
        ${claimCountsHtml(shown.counts)}
        <p>Endorse this assessment if you have reviewed the method, discrepancies and unchecked results.
        Individual mappings keep their original provenance. Figures still need a separate visual check.</p>
        <p class="hint">Your name will appear in the report and archive. Regenerate the report in step 7 after endorsing.</p>`,
        [["endorse", "Endorse verdict"]]);
      // The backend refuses the review of a verdict that has changed since. The page may have reloaded it unchanged.
      if (decision)
        await this.w.busy("endorse", "Recording overall review", () => this.w.pkg.put("/verdict/review", { expected: shown, reviewed_by: decision.name }));
    });
    body.querySelector("#rp-verdict-info")?.addEventListener("click", (e) => {
      e.preventDefault();
      infoPopup("How verification verdicts work", `
        <p>Verdicts compare every frozen target strictly at the paper's printed precision with zero tolerance, independent of the exploratory comparison settings below.</p>
        <ul class="original-findings">
          <li><b>Reproduced (unmodified author code):</b> all checked results reproduced from unmodified author scripts.</li>
          <li><b>Reproduced (technical adaptations only):</b> only auto-approved technical adaptations (paths, encoding, non-interactive calls, output folders).</li>
          <li><b>Reproduced (translation of the authors' code):</b> the run used a translated script, such as a Stata analysis translated into R.</li>
          <li><b>Reproduced (with changes that may affect results):</b> the run used changes such as a replacement for a package that no longer exists or a bug fix. A change does not show that the authors made an error.</li>
          <li><b>Reproduced (translation and changes that may affect results):</b> both, on different targets or on the same target. All are disclosed in <code>REPRODUCTION-NOTES.txt</code>.</li>
          <li>A full match requires every checked result to reproduce and every required script to succeed in each run. Otherwise at least half matching earns a partial result. Fewer than half means the results did not reproduce.</li>
          <li>A failed script leaves its results unchecked unless the other run produced them. Missing, cancelled or interrupted runs and runs without comparable results are inconclusive unless blocked or stale.</li>
          <li>Judged by AI means a model contributed to the assessment and no one has endorsed it overall or reviewed all contributing decisions. A person can review the method and exceptions once for the package. Figures need their own visual check.</li>
        </ul>`);
    });
    body.querySelector("#rp-run-stop")!.addEventListener("click", () => this.w.busy("stop", "Stopping the run", () => this.job.cancel()));
    const recompare = async () => {
      this.w.app.save();
      if (this.held) return;  // the settings apply once the comparison is revealed
      await this.loadComparison();
      this.w.draw();
    };
    // Moves the rows without a redraw, so that opened cell comparisons, loaded figures and the focus stay.
    body.querySelectorAll<HTMLButtonElement>(".tbl-compare th[data-sort] > button").forEach((b) => b.addEventListener("click", () => {
      const th = b.closest("th")!, key = th.dataset.sort as CompareSort["key"], { key: was, dir } = this.cmpSort;
      this.cmpSort = { key, dir: was === key ? (dir === "ascending" ? "descending" : "ascending") : key === "id" ? "ascending" : "descending" };
      const table = th.closest("table")!;
      table.querySelectorAll("th[aria-sort]").forEach((h) => h.removeAttribute("aria-sort"));
      th.setAttribute("aria-sort", this.cmpSort.dir);
      const bodies = new Map([...table.tBodies].map((t) => [t.dataset.row, t]));
      table.append(...sortedRows(this.cmp!.rows, this.cmpSort).map((r) => bodies.get(r.target)!));
    }));
    body.querySelector<HTMLSelectElement>("#rp-round")!.addEventListener("change", (e) => {
      const v = (e.target as HTMLSelectElement).value;
      c.rounding = v === "reported" ? "reported" : Number(v);
      recompare();
    });
    body.querySelector<HTMLInputElement>("#rp-partial")!.addEventListener("change", (e) => {
      c.partial_units = partialUnits((e.target as HTMLInputElement).value);
      recompare();
    });
    // Rescales live, without a redraw (which would load the images again).
    const figsize = body.querySelector<HTMLInputElement>("#rp-figsize");
    figsize?.addEventListener("input", () => {
      st.figureHeight = Number(figsize.value);
      body.querySelector<HTMLElement>("#rp-compare")!.style.setProperty("--fig-h", `${st.figureHeight}px`);
    });
    figsize?.addEventListener("change", () => this.w.app.save());
    body.querySelector("#rp-reveal-cmp")?.addEventListener("click", () => this.w.busy("reveal", "Revealing the comparison", () => this.reveal()));
    body.querySelector("#rp-figure-advice")?.addEventListener("click", () => void this.compareFigures());
    body.querySelector("#rp-crop")!.addEventListener("click", async () => {
      const out = await this.w.busy("crop", "Getting the original figures", () => this.w.pkg.put<CropOutcome[]>("/figures", {}));
      const bad = out?.data.filter((o) => !o.ok) ?? [];
      if (bad.length) showError("Getting some figures", new Error(bad.map((o) => `${o.target}: ${o.error}`).join("\n")));
      const count = (method: CropOutcome["method"]) => out?.data.filter((o) => o.ok && o.method === method).length ?? 0;
      const kinds = [[count("published"), "published"], [count("crop"), "cropped from the PDF"], [count("page"), "full page"]].filter(([n]) => n).map(([n, kind]) => `${n} ${kind}`);
      const note = out?.data.find((o) => o.note)?.note;
      if (kinds.length) this.w.setStatus(`Original figures: ${kinds.join(", ")}${note ? ` (${note})` : ""}`);
    });
    body.querySelectorAll<HTMLButtonElement>("[data-attest]").forEach((b) => b.addEventListener("click", () => {
      const row = this.cmp?.rows.find((r) => r.target === b.dataset.attest);
      if (row?.type === "figure" && row.status === "figure") void this.attest(row, b);
    }));
    this.loadImages(body);
  }

  private originalRunHint(unconfined: boolean, disabled: boolean) {
    const iso = this.isolation;
    if (!iso) return `<p class="hint">Checking sandbox status…</p>`;
    const platform = sandboxPlatform(iso.platform);
    const status = !iso.active_on_platform ? `OS sandbox inactive on ${platform}.`
      : !iso.enforce_sandbox ? "OS sandbox is off in Settings."
        : iso.available ? `OS sandbox active (${platform}).` : "OS sandbox unavailable.";
    return `<p class="hint">Runs the authors' scripts in a clean copy and extracts the frozen targets.${this.hasEntrypoints ? "" : " Enable at least one script in step 4."}</p>
      <p class="small ${iso.available && iso.enforce_sandbox ? "muted" : "warn-inline"}">${esc(status)} <a href="#" id="rp-iso-info">Sandbox &amp; environment…</a></p>
      ${unconfined ? `<label class="inline"><input id="rp-unconfined" type="checkbox" ${this.allowUnconfined ? "checked" : ""} ${disabled ? "disabled" : ""} /> Allow unconfined run (no OS sandbox)</label>` : ""}`;
  }

  /** Images need a profile that takes them, which only the Codex CLI is known to do: the one chosen for LLM steps, or the first. */
  private async compareFigures() {
    const st = this.w.app.state;
    const profiles = (await host.service<LlmProfile[]>("/v1/llm-profiles")).filter((p) => p.available && cliOf(p.argv) === "codex" && p.argv[1] === "exec");
    const provider = taskProvider(profiles, st.providers, "extraction");
    const profile = provider.selected ?? profiles.find((p) => p.effort === "high") ?? profiles[0];
    const model = provider.selected ? provider.request.model : undefined;
    if (!profile) return showError("Comparing figures", new Error("Only the Codex CLI is known to take images. Install it and sign in."));
    if (!await confirmDialog("Compare figures with AI", `<p>Sends each original figure and its reproduction to <b>Codex</b> (${esc(model || profile.model)}), one call per figure. Figures already compared are skipped.</p>
      <p class="hint">The answers are advice shown next to the figures. They stay in this package and never count as a match, a review or part of the verdict.</p>`, "Compare")) return;
    const out = await this.w.busy("figure-advice", "Comparing the figures", () => this.w.pkg.post<FigureComparisons>("/figures/comparison", { llm_profile: profile.name, llm_model: model }));
    if (out?.skipped.length) showError("Comparing some figures", new Error(out.skipped.map((s) => `${s.target}: ${s.reason}`).join("\n")));
  }

  private async attest(row: CompareRow, button: HTMLButtonElement) {
    button.disabled = true;
    // The run shown now: the attestation is refused if a newer run replaces it before saving, even with identical figures.
    const job = this.verdict?.basis.attempt_job_id;
    try {
      if (!job) throw new Error("No run to review: run the code again.");
      const [reproduced, original] = await Promise.all([
        reviewImage(this.w.pkg, `/files/${row.reproduced_text.split("/").map(encodeURIComponent).join("/")}`),
        reviewImage(this.w.pkg, `/figures/${encodeURIComponent(row.target)}`).catch((e) => {
          if (e instanceof ApiError && e.code === "not_found") return undefined;
          throw e;
        }),
      ]);
      if (!button.isConnected) return;
      const review = await reviewDecision(`Attest figure ${row.target}`, `<div class="figs attestation-figures">
        <figure><figcaption>Original</figcaption>${original ? `<img src="${esc(original.url)}" alt="Original figure" />` :
          `<p class="hint">Compare with the figure in the paper. To see it here, use Get original figures first.</p>`}</figure>
        <figure><figcaption>Reproduced</figcaption><img src="${esc(reproduced.url)}" alt="Reproduced figure" /></figure>
      </div>${adviceHtml(this.figureAdvice.find((a) => a.target === row.target))}`, [["match", "Match"], ["mismatch", "Mismatch"]], true);
      if (!review) return;
      // busy shows a refusal (attestation_stale included) and reloads the step, so the reviewer sees the run and figures as they are now
      await this.w.busy("attest", "Recording figure attestation", () => this.w.pkg.attestFigure(row.target, {
        verdict: review.decision,
        attested_by: review.name,
        note: review.note,
        expected_attempt_job_id: job,
        expected_reproduced_figure_sha256: reproduced.sha256,
        expected_original_figure_sha256: original?.sha256 ?? null,
      }));
    } catch (e) {
      showError("Reviewing figure", e);
    } finally {
      button.disabled = false;
    }
  }

  private async loadImages(body: HTMLElement) {
    this.urls.forEach(URL.revokeObjectURL);
    this.urls = [];
    for (const img of body.querySelectorAll<HTMLImageElement>("img[data-src]")) {
      try {
        const { data, type } = await packageImage(this.w.pkg, img.dataset.src!);
        const url = blobUrl(data, type);
        this.urls.push(url);
        img.src = url;
      } catch {
        img.replaceWith(Object.assign(document.createElement("span"), { className: "muted", textContent: img.alt }));
      }
    }
  }
}

async function reviewImage(pkg: Pkg, path: string) {
  const { data, type } = await packageImage(pkg, path);
  const [url, digest] = await Promise.all([dataUrl(data, type), crypto.subtle.digest("SHA-256", data)]);
  const image = new Image();
  image.src = url;
  await image.decode();
  return { url, sha256: `sha256:${Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("")}` };
}

function verdictHtml(v: PackageVerdict, busy: boolean) {
  const reviewable = v.judged_by === "Judged by AI" && v.run_complete && !["blocked", "inconclusive", "stale_or_invalid"].includes(v.package_status);
  const key = (b: Blocker) => JSON.stringify([b.code, b.detail, b.entrypoint ?? null, b.target_ids]);
  const counted = new Set((v.ai_blockers ?? []).map(key));
  const otherSuggestions = (v.suggested_blockers ?? []).filter((b) => !counted.has(key(b)));
  const detLabel = v.claim_determinism_status === "identical" ? "Identical in 2 runs"
    : v.claim_determinism_status ? `Determinism check: ${v.claim_determinism_status.replaceAll("_", " ")}` : "Not yet repeated";
  return `<section class="card original-verdict">
    <div class="card-head"><h3>Computational verdict</h3>${verdictBadge(v.package_status)}${v.judged_by ? `<strong>${esc(v.judged_by)}</strong>` : ""}<span class="spacer"></span>
      ${reviewable ? `<button id="rp-review-verdict" ${busy ? "disabled" : ""}>Review verdict…</button>` : ""}
      <a href="#" id="rp-verdict-info" class="small">How verdicts work…</a></div>
    <p>${esc(v.reason)}</p>
    ${claimCountsHtml(v.counts)}
    <p class="summary">
      <span class="badge ${v.confined === true ? "ok-badge" : v.confined === false ? "warn-badge" : ""}">${v.confined === true ? "Sandboxed" : v.confined === false ? "No OS sandbox" : "Sandbox unverified"}</span>
      <span class="badge ${v.claim_determinism_status === "identical" ? "ok-badge" : ""}">${esc(detLabel)}</span>
    </p>
    ${v.blockers.length ? `<h4>Blockers</h4>${blockersHtml(v.blockers)}` : ""}
    ${v.ai_blockers.length ? `<h4>Blockers suggested by the model and counted</h4>${blockersHtml(v.ai_blockers)}` : ""}
    ${otherSuggestions.length ? `<h4>Other suggestions excluded from this verdict</h4>${blockersHtml(otherSuggestions)}` : ""}
    ${v.claims.length ? `<div class="tbl-wrap"><table class="tbl-list verdict-table">
      <thead><tr><th>Target</th><th>Verdict</th><th>Provenance</th><th>Match</th><th>Output</th></tr></thead>
      <tbody>${v.claims.map((c) => `<tr>
        <td><b>${esc(c.target_id)}</b>${c.external_id ? `<div class="muted small">${esc(c.external_id)}</div>` : ""}</td>
        <td><b>${esc(claimLabel(c.status))}</b><div class="small">${esc(c.reason)}</div>${c.repeat_note ? `<div class="small">${esc(c.repeat_note)}</div>` : ""}</td>
        <td>${c.provenance ? esc(provenanceLabel(c.provenance)) : "—"}</td><td>${esc(c.match_basis === "categorical_exact" ? "Text ignoring case and extra whitespace" : c.match_basis?.replaceAll("_", " ") ?? "—")}</td>
        <td>${c.artifact_relpath ? `<code>${esc(c.artifact_relpath)}</code>${c.artifact_sha256 ? `<div class="muted small mono" title="${esc(c.artifact_sha256)}">${esc(c.artifact_sha256.replace(/^sha256:/, "").slice(0, 10))}…</div>` : ""}` : "—"}</td>
      </tr>`).join("")}</tbody>
    </table></div>` : `<p class="hint">No frozen targets to verify.</p>`}
  </section>`;
}

function isolationHtml(iso: RunIsolation): string {
  const caches = iso.runtime_caches.length ? ` · <span class="warn-inline">caches left: ${esc(iso.runtime_caches.join(", "))}</span>` : "";
  const net = iso.network_denied_by === "proxy"
    ? `network restricted best-effort via <code>proxy</code> env vars`
    : `network denied via <code>${esc(iso.network_denied_by)}</code>`;
  return `<p class="small muted">Clean-room run: ${net} · <code>TZ=${esc(iso.tz)}</code> · locale <code>${esc(iso.locale)}</code>${iso.clean_home ? " · private <code>HOME</code>/<code>TMPDIR</code>" : ""}${caches}</p>`;
}

export function failureHintsHtml(hints: FailureHint[]): string {
  const items = hints.map((h) => `<li><code>${esc(h.kind)}</code> ${esc(h.detail)}<div class="muted small">${esc(h.suggestion)}</div></li>`).join("");
  return `<div class="warn"><b>Likely cause${hints.length > 1 ? "s" : ""}:</b><ul>${items}</ul></div>`;
}

function determinismHtml(det: DeterminismCheck, original: boolean): string {
  const cls = det.status === "identical" ? "ok-badge" : det.status === "numerically_close" ? "badge" : "warn-badge";
  const label = det.status.replace("_", " ");
  const header = `<span class="badge ${cls}">${original ? "Claim determinism" : "Determinism"}: ${esc(label)}</span> ${esc(det.summary)}`;
  const run1 = (det.run1_output_errors ?? []).map((e) => `<li>Run 1: ${esc(e)}</li>`);
  if (!det.differences.length && !run1.length) return `<p class="small">${header}</p>`;
  const items = run1.join("") + det.differences.map((d) => {
    const loc = d.target ?? d.path ?? d.kind;
    const clock = d.looks_like_clock ? ` <span class="badge warn-badge">clock/timestamp</span>` : "";
    return `<li><code>${esc(loc)}</code>: ${esc(d.detail)}${clock}</li>`;
  }).join("");
  return `<details class="${det.status === "numerically_close" ? "warn-soft" : "warn"}" open><summary>${header}</summary><ul>${items}</ul></details>`;
}

function codeChecksHtml(cc: CodeCheckReport): string {
  if (!cc.checked_files.length && !cc.findings.length) return "";
  if (!cc.findings.length) {
    return `<p class="small muted">Static code checks (${esc(cc.checked_files.join(", "))}): ✓ no warnings.</p>`;
  }
  const items = cc.findings.map((f) => {
    const loc = f.file ? (f.line ? `${f.file}:${f.line}` : f.file) : "";
    return `<li><code>${esc(f.rule)}</code>${loc ? ` (<code>${esc(loc)}</code>)` : ""}: ${esc(f.message)}${f.suggestion ? `<div class="muted small">${esc(f.suggestion)}</div>` : ""}</li>`;
  }).join("");
  return `<details class="warn-soft"><summary>Static code checks: ${cc.findings.length} advisory warning${cc.findings.length === 1 ? "" : "s"}</summary><ul>${items}</ul></details>`;
}

const ADVICE = { looks_same: "looks the same", differs: "differs", cannot_tell: "can't tell" };

/** What a model said about a figure, marked as advice. */
export function adviceHtml(a: FigureComparison | undefined): string {
  if (!a) return "";
  return `<div class="small"><b>AI advice: ${ADVICE[a.judgement]}</b> <span class="muted">(${esc(a.confidence)} confidence, ${esc(a.model)})</span>${a.stale ? ` <span class="warn-inline">Out of date: a figure or the prompt changed since.</span>` : ""}
    <p>${esc(a.summary)}</p>${a.differences.length ? `<ul>${a.differences.map((d) => `<li>${esc(d)}</li>`).join("")}</ul>` : ""}
    <p class="muted">Advice only. It doesn't count as a match or a review.</p></div>`;
}

interface FigureReview { disabled: boolean; recorded: Map<string, FigureAttestation> }

export function compareHtml(cmp: Comparison, originals: FigureOriginal[] = [], review?: FigureReview, advice: FigureComparison[] = [], sort: CompareSort = { key: "id", dir: "ascending" }): string {
  const summary = `<p class="small">Matches follow the selected rounding. Strict &lt; and &gt; bounds use unrounded values.${cmp.settings.rounding !== 0 ? " Rounding match: off by 1 in the last decimal. It counts as a match." : ""}${cmp.settings.partial_units ? ` Partial: off by at most ${cmp.settings.partial_units} in the last digit${cmp.settings.partial_units > 1 ? ", or by 1 if only one significant digit is printed" : ""}. A partial result is not a match.` : ""}</p><p class="summary">${Object.entries(cmp.summary).map(([k, v]) => `<span class="st st-${k}">${STATUS_LABEL[k as Status] ?? k}: ${v}</span>`).join(" ")}${cmp.table_cells?.total ? ` <span class="muted">· ${esc(tableCellsText(cmp.table_cells))}</span>` : ""}</p>`;
  const problems = cmp.output_errors.length ? `<div class="warn"><ul>${cmp.output_errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></div>` : "";
  const rows = sortedRows(cmp.rows, sort).map((r) => `<tbody data-row="${esc(r.target)}">${rowHtml(r, cmp.settings.rounding, originals.find((o) => o.target === r.target), review, advice.find((a) => a.target === r.target))}</tbody>`).join("");
  const head = (key: CompareSort["key"], label: string, title: string) => `<th data-sort="${key}"${sort.key === key ? ` aria-sort="${sort.dir}"` : ""}><button type="button" title="${title}">${label}</button></th>`;
  return problems + summary + `<table class="tbl-list tbl-compare"><colgroup><col class="c-id" /><col /><col class="c-reported" /><col class="c-reproduced" /><col class="c-abs" /><col class="c-rel" /><col class="c-status" /></colgroup><thead><tr>${head("id", "ID", "Sort by ID")}<th>Result</th><th>Reported</th><th>Reproduced</th>${head("absolute_error", "Abs. error", "Sort by absolute error (a table by its worst cell)")}${head("relative_error", "% error", "Sort by error in % of the paper's value (a table by its worst cell)")}${head("units_off", "Status", "Sort by how far off in the last digit (a table by its worst cell)")}</tr></thead>${rows}</table>`;
}

export interface CompareSort { key: "id" | "absolute_error" | "relative_error" | "units_off"; dir: "ascending" | "descending" }

/** The rows in the order chosen in the table's heading. Those without the error sorted by come last, whichever the direction. */
export function sortedRows(rows: CompareRow[], { key, dir }: CompareSort): CompareRow[] {
  const sign = dir === "ascending" ? 1 : -1;
  if (key === "id") return [...rows].sort((a, b) => sign * a.target.localeCompare(b.target, "en", { numeric: true }));
  return [...rows].sort((a, b) => {
    const x = a[key], y = b[key];
    return x == null || y == null ? Number(x == null) - Number(y == null) : sign * (x - y);
  });
}

/** An absolute error: three significant digits, or whole numbers from 1,000; as absolute_text() in the backend. */
function absoluteText(x: number | null | undefined): string {
  if (x == null) return "—";
  return x >= 999.5 ? Math.round(x).toLocaleString("en-US") : String(Number(x.toPrecision(3)));
}

/** "off by 1 in the last digit" of a number (or a table's worst one) that isn't an exact match, as units_text() in the backend. */
export function unitsText(x: CompareRow | Cell, rounding: "reported" | number): string {
  if (!x.units_off || (x.status !== "rounding_match" && x.status !== "partial" && x.status !== "deviation")) return "";
  const n = x.units_off < 1000 ? String(x.units_off) : "more than 999";
  const worst = "parts" in x && x.parts?.length ? x.parts.reduce((a, b) => ((b.units_off ?? 0) > (a.units_off ?? 0) ? b : a)) : null;
  const tens = worst ? worst.quantum === 1 && worst.comparator === "~" : x.quantum === 1 && /^[~≈]/.test("expected_text" in x ? x.expected_text : x.expected);
  const place = rounding !== "reported" ? (rounding ? `decimal ${rounding}` : "the units digit")
    : tens ? "the tens digit" : "the last digit";
  return `off by ${("type" in x ? x.type === "table" : x.parts) && x.units_off > 1 ? "up to " : ""}${n} in ${place}`;
}

function rowHtml(r: CompareRow, rounding: "reported" | number, original?: FigureOriginal, review?: FigureReview, advice?: FigureComparison): string {
  const offBy = unitsText(r, rounding);
  const main = `<tr><td><b>${esc(r.target)}</b></td><td>${esc(trunc(r.description, 200))}</td><td class="num">${esc(r.expected_text)}</td>
    <td class="num">${esc(trunc(r.reproduced_text, 60))}${r.note ? `<div class="muted small">${esc(r.note)}</div>` : ""}</td>
    <td class="num">${absoluteText(r.absolute_error)}</td><td class="num">${r.relative_error != null ? `${r.relative_error.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}%` : "—"}</td><td><span class="st st-${r.status}">${STATUS_LABEL[r.status]}</span>${offBy ? `<div class="muted small">${offBy}</div>` : ""}</td></tr>`;
  if (r.type === "figure") {
    const rep = r.status === "figure" ? `<img data-src="/files/${r.reproduced_text.split("/").map(encodeURIComponent).join("/")}" alt="(reproduced figure not readable)" />` : `<span class="muted">not produced</span>`;
    const kind = original?.method === "published" ? "published image" : original?.method === "page" ? `full page ${original.page}, no exact crop` : "";
    const recorded = review?.recorded.get(r.target);
    const actions = review && r.status === "figure" ? `<div class="actions">
      <button data-attest="${esc(r.target)}" ${review.disabled ? "disabled" : ""}>Attest figure…</button>
      ${recorded ? `<span class="small">${recorded.verdict === "match" ? "Match" : "Mismatch"} · ${esc(recorded.attested_by)}</span>` : ""}
    </div>` : "";
    return main + `<tr><td></td><td colspan="6"><div class="figs"><figure><figcaption>Original${kind ? ` <span class="muted">(${kind})</span>` : ""}</figcaption><img data-src="/figures/${encodeURIComponent(r.target)}" alt="(not yet: Get original figures)" /></figure><figure><figcaption>Reproduced</figcaption>${rep}</figure></div>${adviceHtml(advice)}${actions}</td></tr>`;
  }
  if (r.cells)
    return main + `<tr><td></td><td colspan="6"><details><summary>Cells (${r.matched ?? 0}/${r.total ?? 0}${r.not_produced ? `; ${r.not_produced} not produced by the code` : ""})</summary><div class="tbl-wrap"><table class="cells">${r.cells.map((row) => `<tr>${row.map((c) => `<td class="st-${c.status}" title="reported ${esc(c.expected)}${unitsText(c, rounding) && ` · ${unitsText(c, rounding)}`}${c.relative_error != null ? ` · error ${c.relative_error.toFixed(2)}%` : ""}${c.reason ? ` · ${c.status === "not_produced" ? "not produced by the code: " : ""}${esc(c.reason)}` : ""}">${esc(c.reproduced)}<br><small>${esc(c.expected)}</small></td>`).join("")}</tr>`).join("")}</table></div></details></td></tr>`;
  return main;
}
