// Step 3: claims. The paper's claims as a tree (claim → sub-claims → evidence values and the method that tests them),
// reviewed by the user before anything is run. Left: the tree with a status pill per claim. Right: the selected
// claim's evidence, quotes, sub-claims, notes, the tick that says "reviewed", the last result and the assumptions the
// coding agent flagged. Five views: Review (this), Reader (the paper with a card per claim), Table, JSON (the claim's
// trace), Runs (a tab per claim run: the coding agent and the code it writes, see runview.ts). Edits of evidence and
// methods untick the claims using them in the backend, so everything reloads after one.
// The header holds the package's comparison settings (rounding, tolerance) every verdict is graded with. A package
// made before claims reaches its old screens from here: the targets and analysis steps tables, and, while it has no
// claims in use, the script, code and run screens.
import { ApiError, host, pkg } from "../api";
import { type Action, type Claim, type ClaimBatch, type ClaimResult, type ClaimRun, type ClaimsFile, type CompareSettings, type ClaimsTrace, type ClaimState, type ClaimStatus, type ClaimTrace, type Document, type ItemOrigin, type LlmProfile, type LlmRun, type Resource, type Target } from "../types";
import { choose, confirmDialog, esc, modal, showError, trunc } from "../util";
import { ClaimsReader, saveMethodField } from "./claimsreader";
import { CodegenStep } from "./codegen";
import { CurationStep } from "./curation";
import { methodIndex } from "./methods";
import { RunStep } from "./run";
import { openLauncher, writeScript } from "./runlauncher";
import { RunView } from "./runview";
import { ScriptStep } from "./script";
import type { Step, Wizard } from "./wizard";

type View = "review" | "reader" | "table" | "json" | "runs";
type LegacyKind = "targets" | "actions" | "script" | "codegen" | "run";
/** The old pipeline screens, as tabs of one sub-view. */
const PIPELINE: [LegacyKind, string][] = [["script", "Script"], ["codegen", "Code"], ["run", "Run"]];

interface Row {
  claim: Claim;
  /** "manual", or the id of the LLM run. */
  origin: string;
  run?: LlmRun<Claim>;
  off: boolean;
  edited: boolean;
}

export const PILL: Record<ClaimState, string> = {
  review: "To review",
  ready: "Ready to run",
  running: "Running",
  reproduced: "Reproduced",
  partly: "Partly reproduced",
  not_reproduced: "Not reproduced",
  not_computed: "Not computed",
  not_testable: "Not testable",
};
export const pill = (s: ClaimState | undefined, stale = false) => (s ? `<span class="pill st-${s}">${PILL[s]}${stale ? " (stale)" : ""}</span>` : "");
const isPipeline = (k: LegacyKind) => k === "script" || k === "codegen" || k === "run";
const LOCKED = "A batch is in progress — stop it to edit.";
const active = (b: ClaimBatch) => b.status === "running" || b.status === "paused" || b.status === "stopping";
export const modeText = (c: Claim) => (!c.testable ? "Not testable" : c.sub_claims.length ? `${c.sub_claims.length} sub-claim${c.sub_claims.length > 1 ? "s" : ""}` : "Atomic");

export class ClaimsStep implements Step {
  title = "Claims";
  /** Run claims: the launcher, then the queue, with these claims ticked in the launcher. */
  onRun?: (claimIds: string[]) => Promise<void> = (ids) => this.launch(ids);

  private file?: ClaimsFile;
  private status = new Map<string, ClaimStatus>();
  private targets = new Map<string, Target>();
  private actions = new Map<string, { item: Action; origin: ItemOrigin }>();
  private inputs: Resource[] = [];
  /** Each claim's newest claim run (the View last run action). */
  private lastRun = new Map<string, ClaimRun>();
  private trace?: ClaimsTrace;
  /** A batch of this package is running, paused or stopping (the claims can't be run or edited meanwhile). */
  private batchActive = false;
  private settings: CompareSettings = { rounding: "reported", threshold: 5 };
  private doc?: Document;
  private profiles: LlmProfile[] = [];
  private selected = "";
  private view: View = "review";
  private marked = new Set<string>();
  /** The Reader's own state: no claim focused (any selection clears it), and the step opened on its own. */
  private readerNone = false;
  private openChip = "";
  private reader?: ClaimsReader;
  /** An old screen, for packages made before claims, shown in place of the claims: the targets or analysis steps
   *  table, or (only while the package has no claims in use) the script, code or run screen. */
  legacy?: { kind: LegacyKind; step: Step };

  /** The Runs view: a tab per claim run. Its element is kept between draws, so its panels keep their state. */
  private runsHost = document.createElement("div");
  readonly runs: RunView;
  /** The Runs view was on screen at the last draw (showing it again refreshes the list and the shown record). */
  private runsShown = false;
  /** The poll interval the wizard last armed. */
  private armedMs = 0;

  constructor(private w: Wizard) {
    const step = this;
    this.runs = new RunView(
      this.runsHost,
      {
        wizard: w,
        claims: () => (step.file ? step.rows().map((r) => r.claim) : []),
        get state() {
          return w.app.state;
        },
        launch: (ids) => void step.onRun?.(ids),
        queued: () => [],
        batchActive: () => step.batchActive,
        stop: (id) => step.stopRun(id),
        stopQueue: () => step.stopBatch(),
      },
      // a tab opened or shown: save the window's state, and poll fast at once if it is a live run
      () => {
        w.app.save();
        if (step.rate() !== step.armedMs) w.repoll();
      },
    );
  }

  async load() {
    // a load comes before every draw of the step after another step was shown: the Runs view, if it is selected,
    // then counts as newly shown (its list and shown record are fetched again, e.g. reported in step 4)
    this.runsShown = false;
    const [file, status, targets, actions, inputs, trace, doc, settings, runs, batches] = await Promise.all([
      pkg.get<ClaimsFile>("/claims", { view: "raw" }),
      pkg.get<ClaimStatus[]>("/claims:status"),
      pkg.get<{ item: Target }[]>("/targets"),
      // Switched-off steps too: the Reader shows them as switched off, and switching one back on happens there.
      pkg.get<{ item: Action; origin: ItemOrigin }[]>("/actions", { include_disabled: true }),
      pkg.get<Resource[]>("/inputs").catch(() => []),
      pkg.get<ClaimsTrace>("/claims:trace").catch(() => undefined),
      this.w.app.loadDoc(this.w.app.jats()).catch(() => undefined),
      pkg.compareSettings(),
      pkg.get<ClaimRun[]>("/claim-runs").catch(() => [] as ClaimRun[]),
      pkg.get<ClaimBatch[]>("/batches").catch(() => [] as ClaimBatch[]),
    ]);
    this.batchActive = batches.some(active);
    this.lastRun = new Map();
    for (const r of runs) if (!this.lastRun.has(r.claim)) this.lastRun.set(r.claim, r); // newest first
    this.settings = settings;
    this.file = file;
    this.status = new Map(status.map((s) => [s.claim, s]));
    this.targets = new Map(targets.map((t) => [t.item.id, t.item]));
    this.actions = new Map(actions.map((a) => [a.item.id, a]));
    this.inputs = inputs;
    this.trace = trace;
    this.doc = doc;
    if (!this.profiles.length) this.profiles = await host.service<LlmProfile[]>("/v1/llm-profiles").catch(() => []);
    // The pipeline screens are for packages without claims: once claims are in use, they are gone.
    if (this.legacy && isPipeline(this.legacy.kind) && this.hasClaims()) this.legacy = undefined;
    if (this.legacy) {
      try {
        await this.legacy.step.load();
      } catch (e) {
        // the wizard's error card has only Retry: drop the old screen so the next load (Retry) shows the claims again
        this.legacy = undefined;
        throw e;
      }
    }
  }

  /** Forwarded to the old screen on show (the run and code screens follow their jobs). */
  pollMs() {
    return (this.armedMs = this.rate());
  }

  /** Fast only while the Runs view follows a live run; otherwise polling does nothing. */
  private rate() {
    return this.legacy?.step.pollMs?.() ?? (this.view === "runs" && this.runs.live ? 1500 : 3000);
  }

  /** The old screen, when one is open; or the Runs view, which follows its live runs. */
  async poll() {
    if (this.legacy) return void (await this.legacy.step.poll?.());
    if (this.view !== "runs" || !this.runsHost.isConnected) return;
    if (this.runs.live && (await this.runs.poll())) this.runs.draw();
    if (this.rate() !== this.armedMs) this.w.repoll();
  }

  // ---------- data ----------

  private rows(): Row[] {
    const f = this.file!;
    const rows: Row[] = f.manual.map((c) => ({ claim: c, origin: "manual", off: false, edited: false }));
    for (const run of f.llm_runs)
      for (const e of run.entries) rows.push({ claim: { ...e.base, ...(e.edit ?? {}) } as Claim, origin: run.id, run, off: !!(e.disabled || run.disabled), edited: !!e.edit });
    return rows;
  }

  private get current(): Row | undefined {
    const rows = this.rows();
    return rows.find((r) => r.claim.id === this.selected) ?? rows.find((r) => !r.off);
  }

  private get state() {
    return this.w.app.state;
  }

  /** Claims in use (not switched off): a package without any is one made before claims. */
  private hasClaims() {
    return this.rows().some((r) => !r.off);
  }

  private openLegacy(kind: LegacyKind) {
    const step = kind === "targets" || kind === "actions" ? new CurationStep(this.w, kind) : kind === "script" ? new ScriptStep(this.w) : kind === "codegen" ? new CodegenStep(this.w) : new RunStep(this.w);
    this.legacy = { kind, step };
    return this.w.render();
  }

  /** Claims runs that are switched off: a new extraction waiting for the user's decision. */
  private pendingRuns() {
    return this.file!.llm_runs.filter((r) => r.disabled);
  }

  private edit(label: string, fn: () => Promise<unknown>) {
    return this.w.busy("edit", label, fn);
  }

  // ---------- drawing ----------

  draw(body: HTMLElement) {
    const wasRuns = this.runsShown;
    this.runsShown = false;
    if (this.legacy) {
      const kind = this.legacy.kind;
      this.legacy.step.draw(body);
      const back = document.createElement("p");
      back.className = "pad";
      back.innerHTML = `<a href="#" id="cl-back">← Back to the claims</a>${
        isPipeline(kind) ? ` <span class="seg" id="cl-legacy-tabs">${PIPELINE.map(([k, label]) => `<button data-legacy="${k}" class="${k === kind ? "on" : ""}">${label}</button>`).join("")}</span>` : ""
      }`;
      body.prepend(back);
      back.querySelector("#cl-back")!.addEventListener("click", (e) => {
        e.preventDefault();
        this.legacy = undefined;
        this.w.render();
      });
      back.querySelector("#cl-legacy-tabs")?.addEventListener("click", (e) => {
        const b = (e.target as HTMLElement).closest<HTMLButtonElement>("[data-legacy]");
        if (b && b.dataset.legacy !== kind) this.openLegacy(b.dataset.legacy as LegacyKind);
      });
      return;
    }
    const rows = this.rows();
    const live = rows.filter((r) => !r.off);
    const cur = this.current;
    if (cur) this.selected = cur.claim.id;
    const generating = this.w.running.has("llm-claims");
    const checked = live.filter((r) => r.claim.checked).length;
    const skipped = this.skippedCount();
    const seg = (["review", "reader", "table", "json", "runs"] as View[]).map((v) => `<button data-view="${v}" class="${this.view === v ? "on" : ""}">${{ review: "Review", reader: "Reader", table: "Table", json: "JSON", runs: "Runs" }[v]}</button>`).join("");
    body.innerHTML = `<div class="card ${this.view === "reader" ? "cur-reader" : ""}">
      <div class="card-head"><h3>Claims</h3><span class="muted">${live.length} in use, ${checked} reviewed</span>
        <div class="seg" id="cl-view">${seg}</div>
        <span class="spacer"></span>
        <a href="#" id="cl-targets" title="The flat table of reproduction targets, for packages made before claims">Targets table</a>
        <a href="#" id="cl-actions-table" title="The analysis steps, for packages made before claims">Analysis steps table</a>
        ${live.length ? "" : `<a href="#" id="cl-pipeline" title="The master script, its code generation and the full run, for packages made before claims">Script, code and run (packages without claims)</a>`}
        ${this.compareHtml()}
        <button id="cl-extract" class="primary" ${generating ? "disabled" : ""}>${generating ? "Extracting…" : rows.length ? "Extract again…" : "Extract claims…"}</button></div>
      <p class="hint">The paper's claims, broken into testable sub-claims with the values that report them and the method that tests them. Review each claim and tick it when you are happy; only ticked claims are run. Edits to evidence or methods untick the claims that use them.</p>
      ${this.banners()}
      <datalist id="rp-input-names">${this.inputs.map((i) => `<option value="${esc(i.name)}">${esc(i.path)}</option>`).join("")}</datalist>
      <div id="cl-main"></div></div>`;
    body.querySelector("#cl-view")!.addEventListener("click", (e) => {
      const b = (e.target as HTMLElement).closest<HTMLButtonElement>("[data-view]");
      if (!b || b.dataset.view === this.view) return;
      this.view = b.dataset.view as View;
      this.w.draw();
    });
    body.querySelector("#cl-extract")!.addEventListener("click", () => this.extractDialog());
    for (const [sel, kind] of [["#cl-targets", "targets"], ["#cl-actions-table", "actions"], ["#cl-pipeline", "script"]] as const)
      body.querySelector(sel)?.addEventListener("click", (e) => {
        e.preventDefault();
        this.openLegacy(kind);
      });
    this.bindCompare(body);
    this.bindBanners(body);
    const main = body.querySelector<HTMLElement>("#cl-main")!;
    if (!rows.length) {
      const last = this.file!.llm_runs.filter((r) => !r.disabled).at(-1);
      main.innerHTML = last ? `<div class="warn-soft">${this.emptyRunHtml(last)}</div>` : `<p class="muted">No claims yet. Extract them from the paper's text with an LLM.</p>`;
      return;
    }
    if (this.view === "runs") {
      this.runsShown = true;
      main.replaceChildren(this.runsHost);
      return wasRuns ? this.runs.draw() : this.runs.shown();
    }
    if (this.view === "reader") return this.drawReader(main);
    if (this.view === "table") return this.drawTable(main, rows);
    if (this.view === "json") return this.drawJson(main, cur);
    main.innerHTML = `<div class="cl-split"><div class="cl-tree">${this.treeHtml(rows)}<div class="cl-skipped muted small">${skipped} sentence${skipped === 1 ? "" : "s"} passed over as background or study design</div></div>
      <div class="cl-detail">${cur ? this.detailHtml(cur) : `<p class="muted">Select a claim.</p>`}</div></div>`;
    this.bindReview(main);
  }

  /** The package's comparison settings: how reproduced numbers are rounded, and the tolerance in %. */
  private compareHtml() {
    const c = this.settings;
    const busy = this.w.running.has("compare") ? "disabled" : "";
    // the backend allows up to 10 decimals: a stored value beyond the usual ones is still shown
    const decimals = [...new Set([0, 1, 2, 3, 4, 5, 6, ...(typeof c.rounding === "number" ? [c.rounding] : [])])].sort((a, b) => a - b);
    return `<span class="cl-compare" title="How every verdict of the package is graded: claims, the comparison and the report">
      <label>Rounding <select id="cl-round" ${busy}><option value="reported" ${c.rounding === "reported" ? "selected" : ""}>as reported</option>${decimals.map((d) => `<option value="${d}" ${c.rounding === d ? "selected" : ""}>${d} decimals</option>`).join("")}</select></label>
      <label>Tolerance <input id="cl-thr" type="number" min="0" step="0.5" value="${c.threshold}" style="width:5em" ${busy} /> %</label></span>`;
  }

  /** A change is stored in the package, then everything reloads, so the verdicts follow at once. */
  private bindCompare(body: HTMLElement) {
    const save = (next: CompareSettings) => this.w.busy("compare", "Saving the comparison settings", () => pkg.setCompareSettings(next));
    body.querySelector<HTMLSelectElement>("#cl-round")!.addEventListener("change", (e) => {
      const v = (e.target as HTMLSelectElement).value;
      save({ ...this.settings, rounding: v === "reported" ? "reported" : Number(v) });
    });
    body.querySelector<HTMLInputElement>("#cl-thr")!.addEventListener("change", (e) => {
      const raw = (e.target as HTMLInputElement).value.trim();
      const v = Number(raw);
      if (raw === "" || !Number.isFinite(v) || v < 0) return void ((e.target as HTMLInputElement).value = String(this.settings.threshold));
      save({ ...this.settings, threshold: v });
    });
  }

  /** An extraction that returned no claims: say so, with what the LLM left out, and point at the text it read. */
  private emptyRunHtml(run: LlmRun<Claim>) {
    const skipped = this.file!.skipped[run.id]?.length ?? 0;
    const rejected = run.rejected?.length ?? 0;
    const extra = [rejected && `${rejected} item${rejected === 1 ? " was" : "s were"} rejected as invalid`, skipped && `${skipped} sentence${skipped === 1 ? " was" : "s were"} passed over as background or study design`].filter(Boolean).join("; ");
    return `<b>The extraction ${esc(run.id)} (${esc(run.call.profile)}) found no claims in this text.</b>
      <span class="small">${extra ? `${esc(extra)}. ` : ""}Check the paper's text in step 1 (Paper): an extraction finds nothing when the text is a correction or retraction notice, the wrong article, or missing its abstract and results.</span>`;
  }

  private skippedCount() {
    const live = new Set(this.file!.llm_runs.filter((r) => !r.disabled).map((r) => r.id));
    return Object.entries(this.file!.skipped).reduce((n, [run, s]) => n + (live.has(run) ? s.length : 0), 0);
  }

  private banners() {
    return this.pendingRuns()
      .map((run) => {
        const n = run.entries.length;
        if (!n) return `<div class="cl-banner" data-run="${esc(run.id)}">${this.emptyRunHtml(run)}</div>`;
        return `<div class="cl-banner" data-run="${esc(run.id)}"><b>New extraction: ${n} claim${n === 1 ? "" : "s"}, switched off</b>
          <span class="muted small">${esc(run.id)} · ${esc(run.call.profile)}. Its claims are not used until you switch the run on. Individual claims of a run that is off cannot be picked.</span>
          <span class="spacer"></span><button data-act="use-run" class="primary">Use this run</button>
          <details><summary class="small">Show the ${n} claim${n === 1 ? "" : "s"}</summary><ul>${run.entries.map((e) => `<li><b>${esc(e.base.id)}</b> ${esc(trunc({ ...e.base, ...(e.edit ?? {}) }.text, 160))}</li>`).join("")}</ul></details></div>`;
      })
      .join("");
  }

  private bindBanners(body: HTMLElement) {
    body.querySelectorAll<HTMLElement>(".cl-banner").forEach((el) =>
      el.addEventListener("click", async (e) => {
        if (!(e.target as HTMLElement).closest("[data-act=use-run]")) return;
        const id = el.dataset.run!;
        const older = this.file!.llm_runs.filter((r) => !r.disabled && r.id !== id);
        let off: string[] = []; // whole runs to switch off
        let offClaims: string[] = []; // single claims to switch off
        if (older.length) {
          const runs = older.map((r) => esc(r.id)).join(", ");
          const live = older.flatMap((r) => r.entries.filter((e) => !e.disabled).map((e) => ({ ...e.base, ...(e.edit ?? {}) }) as Claim));
          // a claim that has run (a run record with a result) is never switched off silently: it is in the deposit
          const ran = live.filter((c) => this.file!.ran[c.id]?.result);
          const notRun = live.filter((c) => !this.file!.ran[c.id]?.result);
          if (!ran.length) {
            const a = await choose("Use the new extraction", `<p>The earlier extraction (${runs}) is still in use, so claims would appear twice. Switch it off?</p>`, [
              ["cancel", "Cancel"],
              ["keep", "Keep both"],
              ["off", "Switch the earlier one off", "primary"],
            ]);
            if (!a || a === "cancel") return;
            if (a === "off") off = older.map((r) => r.id);
          } else {
            const n = ran.length;
            const a = await choose(
              "Use the new extraction",
              `<p>The earlier extraction (${runs}) is still in use, so claims would appear twice. ${n === 1 ? "One of its claims has" : `${n} of its claims have`} run:</p>
              <ul>${ran.map((c) => `<li><b>${esc(c.id)}</b> ${esc(trunc(c.text, 120))}</li>`).join("")}</ul>
              <p>Switch off its ${notRun.length} other claim${notRun.length === 1 ? "" : "s"} and keep ${n === 1 ? "this one" : "these"}?</p>`,
              [
                ["cancel", "Cancel"],
                ["keep", "Keep both"],
                ["all", `Switch the whole earlier run off, including ${n} claim${n === 1 ? " that has" : "s that have"} run; ${n === 1 ? "it leaves" : "they leave"} the next deposit`],
                ["notrun", `Switch off the ${notRun.length} claim${notRun.length === 1 ? "" : "s"} that ${notRun.length === 1 ? "has" : "have"} not run`, "primary"],
              ],
            );
            if (!a || a === "cancel") return;
            if (a === "all") off = older.map((r) => r.id);
            if (a === "notrun") offClaims = notRun.map((c) => c.id);
          }
        }
        await this.edit(`Using ${id}`, async () => {
          await pkg.patch(`/claims/runs/${id}`, { disabled: false });
          for (const o of off) await pkg.patch(`/claims/runs/${o}`, { disabled: true });
          for (const c of offClaims) await pkg.patch(`/claims/${c}`, { disabled: true });
        });
      }),
    );
  }

  private treeHtml(rows: Row[]) {
    return rows
      .map((r) => {
        const c = r.claim;
        const st = this.status.get(c.id);
        return `<div class="cl-item ${c.id === this.selected ? "on" : ""} ${r.off ? "off" : ""}" data-id="${esc(c.id)}">
          <div class="cl-item-head"><b>${esc(c.id)}</b><span class="badge">${esc(c.mode)}</span>${c.checked ? `<span class="cl-tick" title="Reviewed">✓</span>` : ""}<span class="spacer"></span>${r.off ? `<span class="badge">off</span>` : pill(st?.state, st?.stale)}</div>
          <div class="cl-item-text">${esc(trunc(c.text, 140))}</div>
          <div class="small muted">${modeText(c)}${r.edited ? " · edited" : ""}</div>
          ${c.sub_claims.length ? `<ul class="cl-subs">${c.sub_claims.map((s) => `<li><b>${esc(s.id)}</b> ${esc(trunc(s.text, 90))}</li>`).join("")}</ul>` : ""}</div>`;
      })
      .join("");
  }

  private evidenceHtml(ids: string[], label = "") {
    if (!ids.length) return `<p class="muted small">${label ? `<b>${esc(label)}</b> ` : ""}No evidence values.</p>`;
    return `${label ? `<div class="small"><b>${esc(label)}</b></div>` : ""}<table class="tbl-list cl-ev"><thead><tr><th>Value</th><th>Reported</th><th>Cmp</th><th>Unit</th></tr></thead><tbody>${ids
      .map((id) => {
        const t = this.targets.get(id);
        if (!t) return `<tr><td><b>${esc(id)}</b></td><td colspan="3" class="warn-inline">missing target</td></tr>`;
        const editable = t.type === "number" || t.type === "categorical";
        const val = editable ? `<input data-target="${esc(id)}" data-f="expected" value="${esc(t.expected ?? "")}" />` : `<span class="muted">${t.type === "table" ? "a table" : "a figure"}</span>`;
        return `<tr><td><b>${esc(id)}</b> ${esc(trunc(t.description, 100))}</td><td>${val}</td><td>${esc(t.comparator ?? "=")}</td><td>${esc(t.unit ?? "")}</td></tr>`;
      })
      .join("")}</tbody></table>`;
  }

  private methodHtml(id: string | null | undefined, claimId: string) {
    if (!id) return `<div class="muted small">No method yet. It is written when the claim is run.</div>`;
    const a = this.actions.get(id)?.item;
    if (!a) return `<div class="warn-inline small">${esc(id)}: missing step</div>`;
    const others = [...new Set((this.methodUsers().get(id)?.usedBy ?? []).map((l) => l.claim).filter((c) => c !== claimId))];
    const shared = others.length ? `<p class="cl-shared warn-inline small">Also used by ${others.map(esc).join(", ")}: editing this unticks them too</p>` : "";
    const d = `data-action="${esc(a.id)}"`;
    const off = this.actions.get(id)?.origin.disabled ? ` <span class="badge" title="This method is switched off, so it is not in use. Switch it on in the Reader.">off</span>` : "";
    return `<div class="cl-method" data-action="${esc(a.id)}"><div class="small muted"><b>Method ${esc(a.id)}</b> <span class="badge">${esc(a.kind)}</span>${off}</div>
      <label class="small muted">Summary<textarea rows="2" ${d} data-f="summary">${esc(a.summary)}</textarea></label>
      <label class="small muted">Quote<textarea rows="2" ${d} data-f="quote">${esc(a.quote)}</textarea></label>
      <label class="small muted">Inputs<input ${d} data-f="inputs" list="rp-input-names" value="${esc(a.inputs.join(", "))}" title="input resource names, comma-separated" /></label>
      <label class="small muted">Depends on<input ${d} data-f="depends_on" value="${esc(a.depends_on.join(", "))}" title="step ids, comma-separated" /></label>
      ${shared}</div>`;
  }

  private methodUsers() {
    return methodIndex([...this.actions.values()], this.rows());
  }

  private detailHtml(r: Row) {
    const c = r.claim;
    const st = this.status.get(c.id);
    const tr = this.trace?.claims.find((x) => x.claim_id === c.id);
    const quote =
      c.mode === "paraphrase"
        ? `<label class="small muted">Claim (paraphrase)<textarea rows="3" data-claim="${esc(c.id)}" data-f="text">${esc(c.text)}</textarea></label>
           <label class="small muted">Original quote<textarea rows="3" data-claim="${esc(c.id)}" data-f="original_quote">${esc(c.original_quote)}</textarea></label>`
        : `<label class="small muted">Claim (quoted from the paper)<textarea rows="3" data-claim="${esc(c.id)}" data-f="text">${esc(c.text)}</textarea></label>`;
    const numbers = c.sub_claims.length ? c.sub_claims.map((sc) => this.evidenceHtml(sc.evidence, sc.id)).join("") : c.testable ? this.evidenceHtml(c.evidence) : "";
    const subs = c.sub_claims.length
      ? c.sub_claims.map((sc) => `<div class="cl-sub"><label class="small muted"><b>${esc(sc.id)}</b> quote<textarea rows="2" data-claim="${esc(c.id)}" data-sub="${esc(sc.id)}" data-f="text">${esc(sc.text)}</textarea></label>${this.methodHtml(sc.method, c.id)}</div>`).join("")
      : c.testable
        ? this.methodHtml(c.method, c.id)
        : `<p class="muted small">This claim is not testable by computation, so it is not run.</p>`;
    const runnable = c.testable && c.checked && !r.off && st?.state !== "running";
    const queue = this.batchActive;
    const last = this.lastRun.get(c.id);
    const result = st?.result;
    return `<div class="cl-detail-head"><h4>${esc(c.id)}</h4><span class="badge">${esc(c.mode)}</span>${pill(st?.state, st?.stale)}<span class="spacer"></span>
        <button data-act="switch" data-claim="${esc(c.id)}" ${r.run?.disabled ? "disabled" : ""} title="${r.off ? "Use this claim again" : "Leave this claim out"}">${r.off ? "Switch on" : "Switch off"}</button></div>
      ${c.testable ? `<section><h5>Numbers</h5>${numbers}</section>` : ""}
      <section>${quote}</section>
      <section><h5>${c.sub_claims.length ? "Sub-claims and methods" : "Method"}</h5>${subs}</section>
      <section><label class="small muted">Notes<textarea rows="2" data-claim="${esc(c.id)}" data-f="notes" placeholder="Your notes; they do not untick the claim">${esc(c.notes)}</textarea></label></section>
      <section class="cl-actions"><label><input type="checkbox" data-claim="${esc(c.id)}" data-f="checked" ${c.checked ? "checked" : ""} ${c.testable ? "" : "disabled"} /> Reviewed (ticked claims are run)</label>
        <span class="spacer"></span>${last ? `<button data-act="last-run" data-claim="${esc(c.id)}" data-run="${esc(last.id)}" title="Its newest run (${esc(last.status)}), in the Runs view">View last run</button>` : ""}
        <button data-act="run" data-claim="${esc(c.id)}" class="primary" ${runnable && !queue ? "" : "disabled"} title="${queue ? "A batch is in progress — stop it to edit." : runnable ? "Generate and run the code for this claim" : "Tick the claim first"}">Run this claim</button></section>
      ${result ? `<section><h5>Last result ${st!.stale ? `<span class="pill st-stale">stale: ${c.checked ? "the claim changed since" : "unticked or changed since"}</span>` : ""}</h5>${this.resultHtml(result)}</section>` : ""}
      ${tr?.assumptions.length ? `<section><h5>Assumptions made by the coding agent</h5><ul class="cl-assume">${tr.assumptions.map((a) => `<li>${esc(a)}</li>`).join("")}</ul></section>` : ""}`;
  }

  private resultHtml(res: ClaimResult) {
    const rowsOf = (label: string, evid: ClaimResult["evidence"]) => evid.map((e) => `<tr><td>${esc(label)}</td><td>${esc(e.target)}</td><td>${esc(e.expected_text)}</td><td>${esc(e.reproduced_text)}</td><td><span class="badge">${esc(e.status)}</span></td></tr>`).join("");
    const body = [...res.by_sub_claim.map((s) => rowsOf(s.id, s.evidence)), rowsOf("", res.evidence)].join("");
    return `<p>${pill(res.verdict)} ${res.matched} of ${res.tested} computed values match${res.by_sub_claim.length ? `; by sub-claim: ${res.by_sub_claim.map((s) => `${esc(s.id)} ${s.matched}/${s.tested}`).join(", ")}` : ""}</p>
      <table class="tbl-list"><thead><tr><th>Sub-claim</th><th>Value</th><th>Paper</th><th>Reproduced</th><th>Status</th></tr></thead><tbody>${body}</tbody></table>`;
  }

  // ---------- review interactions ----------

  private bindReview(main: HTMLElement) {
    main.querySelector(".cl-tree")!.addEventListener("click", (e) => {
      const it = (e.target as HTMLElement).closest<HTMLElement>(".cl-item");
      if (!it) return;
      this.selected = it.dataset.id!;
      this.w.draw();
    });
    const detail = main.querySelector<HTMLElement>(".cl-detail")!;
    detail.addEventListener("change", (e) => {
      const el = e.target as HTMLInputElement;
      const f = el.dataset.f;
      if (!f) return;
      if (el.dataset.claim) {
        if (el.dataset.sub) {
          const cl = this.rows().find((x) => x.claim.id === el.dataset.claim)?.claim;
          if (!cl) return;
          const sub_claims = cl.sub_claims.map((x) => (x.id === el.dataset.sub ? { ...x, text: el.value } : x));
          return void this.edit(`Changing ${el.dataset.sub}`, () => pkg.patch(`/claims/${encodeURIComponent(cl.id)}`, { sub_claims }));
        }
        const value = f === "checked" ? el.checked : el.value;
        return void this.edit(`Changing ${el.dataset.claim}`, () => pkg.patch(`/claims/${encodeURIComponent(el.dataset.claim!)}`, { [f]: value }));
      }
      if (el.dataset.action) {
        // The same four fields of the same actions as the Reader's preparation card, saved the same way: trimmed,
        // and never as a no-op, which would untick every claim using the method for nothing.
        const info = this.methodUsers().get(el.dataset.action);
        if (info) saveMethodField(info, el, (label, run) => void this.edit(label, run));
        return;
      }
      if (el.dataset.target) {
        const t = this.targets.get(el.dataset.target);
        const v = el.value.trim();
        const value = t?.type === "number" ? Number(v) : v;
        if (t?.type === "number" && (v === "" || !Number.isFinite(value))) {
          el.value = String(t.expected ?? "");
          return showError(`Changing ${el.dataset.target}`, new Error("The value of a number must be a number (it can't be empty)."));
        }
        return void this.edit(`Changing ${el.dataset.target}`, () => pkg.patch(`/targets/${encodeURIComponent(el.dataset.target!)}`, { [f]: value }));
      }
    });
    detail.addEventListener("click", async (e) => {
      const b = (e.target as HTMLElement).closest<HTMLButtonElement>("button[data-act]");
      if (!b) return;
      const id = b.dataset.claim!;
      if (b.dataset.act === "run") return void this.onRun?.([id]);
      if (b.dataset.act === "last-run") {
        this.view = "runs";
        this.w.draw();
        return this.runs.open(b.dataset.run!);
      }
      if (b.dataset.act === "switch") {
        const r = this.rows().find((x) => x.claim.id === id);
        if (!r) return;
        if (!r.off && !(await confirmDialog("Switch off", `Leave out claim <b>${esc(id)}</b>? It is kept and can be switched on again.`, "Switch off"))) return;
        await this.edit(`${r.off ? "Using" : "Leaving out"} ${id}`, () => pkg.patch(`/claims/${encodeURIComponent(id)}`, { disabled: !r.off }));
      }
    });
  }

  /** The launcher (these claims ticked), then a batch the backend runs, followed in the Runs view. */
  private async launch(ids: string[]) {
    try {
      if ((await pkg.get<ClaimBatch[]>("/batches")).some(active)) return this.w.setStatus(LOCKED, "error");
      const opts = await openLauncher(this.w, ids);
      if (!opts) return;
      this.view = "runs";
      if (this.w.step === 2) this.w.draw();
      // an edited monolithic master script is settled before the batch exists
      this.w.setStatus("⏳ Writing the script files…");
      let scriptOk = true;
      try {
        scriptOk = await writeScript(opts.template);
      } catch (e) {
        // any other refusal (e.g. job_running) is the batch's own: it reports it
        if (e instanceof ApiError && e.code === "batch_running") throw e;
      }
      if (!scriptOk) return this.w.setStatus("No claims were run: the edited files were left as they are.", "error");
      const settings = { template: opts.template, profile: opts.profile, allow_exec: opts.allowExec, instructions: opts.instructions, ...(opts.skipAgent ? { skip_agent: true } : {}) };
      const batch = await pkg.post<ClaimBatch>("/batches", { claims: opts.claims, mode: opts.mode, concurrency: opts.concurrency, settings });
      this.batchActive = true;
      void this.follow(batch.id);
    } catch (e) {
      showError("Running claims", e);
    } finally {
      await this.w.render().catch(() => {});
    }
  }

  /** Until Task 9's batch tabs: open each claim's run tab as the batch starts it, and say how it ended. */
  private async follow(id: string) {
    const opened = new Set<string>();
    let misses = 0;
    for (;;) {
      let b: ClaimBatch;
      try {
        b = await pkg.get<ClaimBatch>(`/batches/${encodeURIComponent(id)}`);
        misses = 0;
      } catch (e) {
        if (++misses < 30) {
          await new Promise((r) => setTimeout(r, 1000));
          continue;
        }
        this.batchActive = false;
        return showError("Following the batch", e);
      }
      for (const c of b.claims) for (const r of c.runs) if (!opened.has(r)) (opened.add(r), this.runs.open(r));
      this.batchActive = active(b);
      if (!this.batchActive) {
        const done = b.claims.filter((c) => c.outcome === "succeeded").length;
        const n = b.claims.filter((c) => c.state !== "removed").length;
        this.w.setStatus(`Ran ${n === 1 ? "1 claim" : `${n} claims`}: ${done} succeeded${done < n ? `, ${n - done} did not` : ""}${b.report_error ? `. The report was not built: ${b.report_error}` : ""}`, done < n || b.report_error ? "error" : "info");
        this.runs.draw();
        await this.w.render().catch(() => {});
        return;
      }
      this.w.setStatus(`⏳ Running ${b.claims.filter((c) => c.state === "waiting").length + b.claims.filter((c) => c.state === "running").length} claim(s)…`);
      await new Promise((r) => setTimeout(r, 1000));
    }
  }

  /** Stop the active batch: the backend cancels its running claims and starts no more. */
  private async stopBatch() {
    const b = (await pkg.get<ClaimBatch[]>("/batches")).find(active);
    if (b) await pkg.post(`/batches/${encodeURIComponent(b.id)}:stop`, {});
  }

  /** Stop a run: cancel its live job (the backend then ends the record "stopped"); a running record without one is ended. */
  private async stopRun(runId: string): Promise<void> {
    const cancel = async (job: string) => {
      try {
        await pkg.del(`/jobs/${encodeURIComponent(job)}`);
        return true;
      } catch (e) {
        if (e instanceof ApiError && e.code === "job_finished") return false;
        throw e;
      }
    };
    const rec = await pkg.get<ClaimRun>(`/claim-runs/${encodeURIComponent(runId)}`);
    if (rec.status !== "running") return;
    const job = rec.stage === "run" ? rec.run_job : rec.stage === "codegen" ? rec.codegen_job : null;
    if (job && (await cancel(job))) return;
    try {
      await pkg.patch(`/claim-runs/${encodeURIComponent(runId)}`, { status: "stopped", error: "Stopped by the user." });
    } catch (e) {
      if (!(e instanceof ApiError && e.code === "claim_run_finished")) throw e;
    }
  }

  // ---------- other views ----------

  private drawReader(main: HTMLElement) {
    const rows = this.rows().map((r) => ({ claim: r.claim, off: r.off }));
    if (this.openChip && !this.actions.has(this.openChip)) this.openChip = ""; // the step was deleted
    const host = document.createElement("div");
    host.className = "al-host";
    main.append(host);
    this.reader = new ClaimsReader(host, {
      doc: this.doc,
      meta: this.w.app.meta(),
      jats: this.w.app.jats(),
      rows,
      index: methodIndex([...this.actions.values()], rows),
      status: this.status,
      marked: this.marked,
      focus: () => (this.readerNone ? "" : this.selected),
      openChip: () => this.openChip,
      select: (claimId) => {
        this.readerNone = !claimId;
        if (claimId) this.selected = claimId;
        this.reader?.refocus();
      },
      setOpenChip: (actionId) => {
        this.openChip = actionId;
        this.reader?.refocus();
      },
      review: (claimId) => {
        this.selected = claimId;
        this.readerNone = false;
        this.view = "review";
        this.w.draw();
      },
      edit: (label, fn) => this.edit(label, fn),
      setStatus: (msg) => this.w.setStatus(msg),
    });
  }

  private drawTable(main: HTMLElement, rows: Row[]) {
    main.innerHTML = `<table class="tbl-list"><thead><tr><th>ID</th><th>Claim</th><th>Mode</th><th>Breakdown</th><th>Origin</th><th>Reviewed</th><th>Status</th></tr></thead><tbody>${rows
      .map((r) => {
        const c = r.claim;
        const st = this.status.get(c.id);
        return `<tr class="${r.off ? "rp-disabled" : ""}"><td><b>${esc(c.id)}</b></td><td>${esc(c.text)}${c.mode === "paraphrase" ? `<div class="quote">“${esc(trunc(c.original_quote, 240))}”</div>` : ""}</td><td>${esc(c.mode)}</td><td>${esc(modeText(c))}</td><td>${r.origin === "manual" ? "by hand" : esc(r.origin)}${r.off ? " (off)" : ""}</td><td>${c.checked ? "✓" : ""}</td><td>${r.off ? "" : pill(st?.state, st?.stale)}</td></tr>`;
      })
      .join("")}</tbody></table>`;
  }

  private drawJson(main: HTMLElement, cur: Row | undefined) {
    const tr: ClaimTrace | undefined = this.trace?.claims.find((x) => x.claim_id === cur?.claim.id);
    const text = tr ? JSON.stringify(tr, null, 2) : "No trace for this claim (switched-off claims have none).";
    main.innerHTML = `<div class="card-head"><b>${esc(cur?.claim.id ?? "")}</b><span class="muted small">the claim as the claims trace records it</span><span class="spacer"></span><button id="cl-copy" ${tr ? "" : "disabled"}>Copy</button></div>
      <p class="hint">Pick another claim in the Review view to see its trace.</p><pre class="cl-json">${esc(text)}</pre>`;
    main.querySelector("#cl-copy")!.addEventListener("click", async (e) => {
      const b = e.currentTarget as HTMLButtonElement;
      await navigator.clipboard.writeText(text).catch(() => {});
      b.textContent = "Copied";
      setTimeout(() => (b.textContent = "Copy"), 1500);
    });
  }

  // ---------- extraction ----------

  private extractDialog() {
    const st = this.state;
    const again = this.rows().length > 0;
    const dlg = modal("dlg-wide", `<form method="dialog"><h3>Extract claims with an LLM</h3>
      <p class="hint">The LLM reads the paper's text and returns its claims, each broken into testable sub-claims with the values that report them and the method that tests them.${again ? " The new extraction is added switched off; you choose whether to use it instead of the earlier one." : ""}</p>
      <label>LLM profile <select name="profile">${this.profiles.map((p) => `<option value="${esc(p.name)}" ${(st.llmProfile ? p.name === st.llmProfile : p.default) ? "selected" : ""}>${esc(p.name)}: ${esc(p.model || "default model")}${p.effort ? `, effort ${esc(p.effort)}` : ""}</option>`).join("")}</select></label>
      <p class="hint">Command (configured in the backend): <code class="argv"></code></p>
      <label>Extra instructions <textarea name="instructions" rows="4" placeholder="optional, e.g. only the main findings"></textarea></label>
      <menu><button value="cancel">Cancel</button><button value="ok" class="primary">Extract</button></menu></form>`);
    const form = dlg.querySelector("form")!;
    const sel = form.querySelector<HTMLSelectElement>("[name=profile]")!;
    const argv = () => (form.querySelector(".argv")!.textContent = this.profiles.find((p) => p.name === sel.value)?.argv.join(" ") ?? "");
    sel.addEventListener("change", argv);
    argv();
    form.addEventListener("submit", (e) => {
      if ((e.submitter as HTMLButtonElement | null)?.value !== "ok") return;
      st.llmProfile = sel.value;
      this.w.app.save();
      const request = { extraction: this.w.app.jats(), profile: sel.value || undefined, instructions: (form.elements.namedItem("instructions") as HTMLTextAreaElement).value.trim() };
      this.w.busy("llm-claims", `Extracting claims with ${sel.value}`, () => pkg.post<LlmRun<Claim>>("/claims/runs", request)).then((run) => {
        if (run?.rejected?.length) choose("Some claims were rejected", `<p>${run.entries.length} claims were added; ${run.rejected.length} of the LLM's items didn't validate and were left out.</p>`, [["ok", "OK", "primary"]]);
      });
    });
  }
}
