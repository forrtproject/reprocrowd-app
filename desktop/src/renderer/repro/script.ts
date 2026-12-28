// Step 4: the master script. The templates are listed vertically as the backend reports them (GET /v1/templates), so
// templates added to the backend show up here without changes to the plugin. Creating the script writes the
// resolved plan (load steps → actions → results step), results_schema.json and the template's files.
import { ApiError, cliModel, host, RESTRICTION_LABELS, type LlmModels } from "../api";
import { PURE_AI_VOIDING_LABEL } from "../pure-ai-guard";
import type {
  AgentProfile, Blocker, DiscoveryReport, EntrypointSpec, InstallDepsJobCreate, InstallDepsResult, Job, OriginalCodeAssistJobCreate,
  OriginalCodeAssistResult, OriginalCodeSpec, PromptPreview, RepairPatch, ResultsSchema, ScriptState, TemplateView, ValidationReport,
} from "../types";
import { $, choose, commandLine, confirmDialog, esc, plural, showError, showPrompt, tip, when } from "../util";
import { agentModelOptions } from "./codegen";
import { appendEvents, JobFollower, statusBadge } from "./jobs";
import { blockersHtml, hazardLabel, infoPopup, reviewDecision, runnerLabel } from "./original-code";
import type { StageHost, Step } from "./wizard";

const TODO_LINE = /TODO\(LLM\):/;

export class ScriptStep implements Step {
  private codeOpen = false;
  title = "Master script";
  private templates: TemplateView[] = [];
  private script?: ScriptState;
  private master = "";
  private counts = { targets: 0, actions: 0 };
  private validation?: ValidationReport;
  private writing = false;

  constructor(private w: StageHost) {}

  async load() {
    const [templates, script, targets, actions] = await Promise.all([
      this.templates.length ? Promise.resolve(this.templates) : host.service<TemplateView[]>("/v1/templates"),
      this.w.pkg.get<ScriptState>("/script"),
      this.w.pkg.get<unknown[]>("/targets"),
      this.w.pkg.get<unknown[]>("/actions"),
    ]);
    this.templates = templates;
    this.script = script;
    this.counts = { targets: targets.length, actions: actions.length };
    this.master = script.master ? await this.w.pkg.text(`/files/${script.master.split("/").map(encodeURIComponent).join("/")}`).catch(() => "") : "";
    this.validation = await this.w.pkg.get<ValidationReport>("/validation").catch(() => undefined);
  }

  private get chosen(): string {
    const st = this.w.app.state;
    const ids = this.templates.map((t) => t.id);
    return ids.includes(st.template) ? st.template : this.script?.template && ids.includes(this.script.template) ? this.script.template : ids[0] ?? "";
  }

  draw(body: HTMLElement) {
    const s = this.script!;
    const chosen = this.chosen;
    const current = s.template;
    const busy = this.w.running.has("script");
    const issues = [!this.counts.targets && "No targets in use (step 2).", !this.counts.actions && "No analysis steps in use (step 3)."].filter(Boolean) as string[];
    const errs = this.validation?.errors ?? [];
    const masterHtml = this.master
      ? this.master
          .split("\n")
          .map((line, i) => `<span class="ln${TODO_LINE.test(line) ? " todo" : ""}" data-n="${i + 1}">${esc(line) || " "}</span>`)
          .join("")
      : "";
    // Once there is a script, the choice of its form steps back: one line, with the rest folded away.
    const tpl = this.templates.find((t) => t.id === current);
    body.innerHTML = `
      <section class="card">
        ${tpl ? `<p><b>${esc(tpl.label)}</b> <span class="muted">runs <code>${esc(tpl.command)}</code></span> ${s.todo ? `<span class="tag ${s.todo.remaining ? "need" : "done"}">${s.todo.remaining ? `${s.todo.remaining} × TODO(LLM) left` : "✓ implemented"}</span>` : ""}</p>` : ""}
        <${tpl ? "details" : "div"} class="tpl-choice" ${tpl && chosen !== current ? "open" : ""}>${tpl ? `<summary>Change the template</summary>` : `<h3>Template ${tip("The language and structure of the generated analysis.")}</h3>`}<div class="tpl-list">${this.templates
          .map(
            (t) => `<label class="tpl ${t.id === chosen ? "on" : ""}"><input type="radio" name="tpl" value="${esc(t.id)}" ${t.id === chosen ? "checked" : ""} />
              <span class="tpl-main"><span class="tpl-title"><b>${esc(t.label)}</b> <span class="badge">${esc(t.language)}</span>${t.id === current ? ` <span class="badge on">current</span>` : ""}</span>
              <span class="tpl-meta">master <code>${esc(t.master)}</code> · runs <code>${esc(t.command)}</code></span></span></label>`,
          )
          .join("")}</div></${tpl ? "details" : "div"}>
        ${issues.length ? `<div class="warn">${issues.map((i) => `⚠ ${esc(i)}`).join("<br>")}</div>` : ""}
        ${errs.length ? `<details class="warn-soft"><summary>${plural(errs.length, "validation problem")} in the package</summary><ul>${errs.slice(0, 40).map((e) => `<li><code>${esc(e.stage)}</code> ${esc(e.resource ?? "")} ${esc(e.message)}</li>`).join("")}</ul></details>` : ""}
        <div class="actions">
          <button id="rp-script" class="${current && current === chosen ? "" : "primary"}" ${busy || !this.counts.targets || !this.counts.actions || !chosen ? "disabled" : ""}>${current ? (current === chosen ? "Update master script" : "Switch template") : "Create master script"}</button>
          <button id="rp-editor">Open in editor</button><button id="rp-reveal">Show folder</button>
          ${tip("Also writes analysis_plan.json, results_schema.json, README.md and AGENT_PROMPT.md. Files edited after generation are protected: you'll be asked whether to keep or overwrite them.")}
        </div>
        ${s.files.length ? `<details><summary>${plural(s.files.length, "generated file")}</summary><ul class="small">${s.files.map((f) => `<li><code>${esc(f.path)}</code></li>`).join("")}</ul></details>` : ""}
        ${this.master ? `<details class="code-fold" id="rp-master" ${this.codeOpen ? "open" : ""}><summary><code>${esc(s.master ?? "")}</code> <span class="muted">${plural(this.master.split("\n").length, "line")}, read-only here</span></summary><pre class="code-view"><code>${masterHtml}</code></pre></details>` : ""}
      </section>`;
    const fold = body.querySelector<HTMLDetailsElement>("#rp-master");
    fold?.addEventListener("toggle", () => (this.codeOpen = fold.open));
    body.querySelectorAll<HTMLInputElement>("input[name=tpl]").forEach((r) =>
      r.addEventListener("change", () => {
        this.w.app.state.template = r.value;
        this.w.app.save();
        this.w.draw();
      }),
    );
    body.querySelector("#rp-script")!.addEventListener("click", () => this.write(chosen));
    body.querySelector("#rp-editor")!.addEventListener("click", () => this.w.pkg.openInEditor().then((n) => this.w.setStatus(`Opened the package in ${n}`), (e) => this.w.setStatus((e as Error).message, "error")));
    body.querySelector("#rp-reveal")!.addEventListener("click", () => this.w.pkg.reveal());
  }

  private async write(template: string) {
    if (this.writing || this.w.running.has("script")) return;
    this.writing = true;
    try {
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.scriptEdit))) return;
      const put = (on_modified: string) => this.w.pkg.put("/script", { template, on_modified });
      await this.w.busy("script", "Writing the master script", async () => {
        try {
          await put("refuse");
        } catch (e) {
          if (!(e instanceof ApiError && e.code === "script_modified")) throw e;
          const files = (e.problem?.files as string[] | undefined) ?? [];
          const choice = await choose(
            "Files were edited",
            `<p>${esc(e.message)}</p>${files.length ? `<ul>${files.map((f) => `<li><code>${esc(f)}</code></li>`).join("")}</ul>` : ""}
             <p><b>Keep</b> leaves the edited files as they are and regenerates everything else (e.g. after targets changed). <b>Overwrite</b> replaces them with the template's placeholders. Copy any edits you want to keep first. They may be lost.</p>`,
            [["cancel", "Cancel"], ["overwrite", "Overwrite", "danger"], ["keep", "Keep edited files", "primary"]],
          );
          if (choice !== "keep" && choice !== "overwrite") return;
          await put(choice);
        }
      });
    } finally {
      this.writing = false;
    }
  }
}

const EMPTY_SPEC = {
  schema_version: "1.7", author_root: "inputs", staged_paths: {},
  source_bundle: { license_info: { redistribution_allowed: "unknown" } },
  entrypoints: [], quarantine_preexisting: [], mappings: [], blockers: [], allow_localhost: false,
};
const json = (value: unknown) => JSON.stringify(value, null, 2);

function optionalFile<T>(request: Promise<T>) {
  return request.catch((e) => {
    if (e instanceof ApiError && e.code === "not_found") return undefined;
    throw e;
  });
}

export class OriginalCodeStep implements Step {
  title = "Original code";
  private spec?: OriginalCodeSpec;
  private edits?: string;
  /** The unsaved configuration. The mappings below wait for it, so they redraw when it comes or goes. */
  private get draft() { return this.edits; }
  private set draft(text: string | undefined) {
    const changed = (text === undefined) !== (this.edits === undefined);
    this.edits = text;
    if (changed) this.w.changed();
  }
  get hasDraft() { return this.draft !== undefined; }
  private discovery?: DiscoveryReport;
  private frozen?: ResultsSchema;
  private patches: RepairPatch[] = [];
  private notes?: string;
  private portDigests = new Map<string, string | undefined>();
  private install = new JobFollower(() => this.w.pkg, "install_deps");
  private rPackageSpecs = { r: "", r_forge: "", r_github: "" };
  private assist = new JobFollower(() => this.w.pkg, "original_code_assist");
  private assistPending = false;
  private discoveryJobs = "";
  private discoveryError?: string;
  private profiles: AgentProfile[] = [];
  private models?: LlmModels;
  private agentProfile = "";
  private agentModel = "";
  private instructions = "";
  private allowInstall = false;
  private polling = false;

  constructor(private w: StageHost) {}

  async load() {
    const jobs = await this.w.pkg.get<Job[]>("/jobs");
    const [, , profiles, models] = await Promise.all([
      this.install.load(jobs), this.assist.load(jobs),
      host.service<AgentProfile[]>("/v1/agent-profiles").catch(() => []),
      host.llmModels().catch(() => undefined),
    ]);
    this.profiles = profiles;
    this.models = models;
    // The assistant may be writing proposals and the specification. Keep the last snapshot until its checks finish.
    if (this.assist.running) return;
    const [spec, repairs, frozen, notes] = await Promise.all([
      this.w.pkg.originalCode(), this.w.pkg.repairs(),
      optionalFile(this.w.pkg.get<ResultsSchema>("/files/results_schema.json")),
      optionalFile(this.w.pkg.text("/files/REPRODUCTION-NOTES.txt")), this.currentDiscovery(),
    ]);
    this.spec = spec;
    this.patches = repairs.patches.filter((p) => p.status === "proposed" || p.status === "approved");
    this.frozen = frozen;
    this.notes = notes;
    const approved = this.ports.filter((e) => e.port_approved_by);
    const paths = new Set(approved.flatMap((e) => [e.path, e.ported_from!]));
    this.portDigests = new Map(await Promise.all([...paths].map(async (path) =>
      [path, await optionalFile(this.w.pkg.bytes(fileUrl(path)).then(sha256))] as const)));
    const completed = [this.install.job, this.assist.job].flatMap((job) => job && job.status !== "running" ? [job.id] : []).join("/");
    if (completed && completed !== this.discoveryJobs) {
      this.discoveryJobs = completed;
      try {
        await this.discover();
      } catch (e) {
        this.discoveryError = (e as Error).message;
      }
    }
  }

  private get ports() {
    return this.spec?.entrypoints.filter((e) => e.ported_from) ?? [];
  }

  private get jobRunning() {
    return this.install.running || this.assist.running;
  }

  pollMs = () => this.jobRunning ? 1200 : 4000;

  async poll() {
    if (this.polling || !this.jobRunning || this.w.running.has("original-code")) return;
    this.polling = true;
    try {
      const active = [this.install, this.assist].filter((f) => f.running);
      await Promise.all(active.map((f) => f.poll()));
      if (active.some((f) => !f.running)) await this.w.render();
      else this.drawJobEvents();
    } finally {
      this.polling = false;
    }
  }

  private async currentDiscovery() {
    const scan = this.discovery;
    if (!scan) return;
    const fingerprint = await this.w.pkg.get<string>("/original-code/bundle-fingerprint");
    if (this.discovery !== scan) return;
    if (fingerprint === scan.bundle_fingerprint) return scan;
    this.discovery = undefined;
    this.discoveryError = "Inputs changed since the last scan. Scan the inputs again before prefilling.";
  }

  private async discover() {
    this.discovery = await this.w.pkg.discoverOriginalCode();
    this.discoveryError = undefined;
  }

  draw(body: HTMLElement) {
    const updating = this.w.running.has("original-code");
    const busy = updating || this.jobRunning ? "disabled" : "";
    const install = this.install.job;
    const installed = install?.result?.type === "install_deps" ? install.result : undefined;
    body.innerHTML = `
      <div class="cols cols-script original-code-cols">
        <section class="card">
          <div class="card-head"><h3>The authors' scripts</h3>${tip("Scanning finds scripts, missing packages and existing outputs without running any code.")}</div>
          <div class="actions"><button id="oc-discover" ${busy}>Scan inputs</button>
            <button id="oc-prefill" ${busy || !this.discovery ? "disabled" : ""}>Prefill configuration</button></div>
          ${this.discoveryError ? `<p class="warn">${esc(this.discoveryError)}</p>` : ""}
          ${this.discovery ? discoveryHtml(this.discovery, busy) : ""}
          <details class="original-repair" ${Object.values(this.rPackageSpecs).some(Boolean) ? "open" : ""}>
            <summary>Install specific R packages</summary>
            <form id="oc-install-specific">
              <p class="hint">Use commas to separate packages. Source packages may require a compiler.</p>
              <label>CRAN or CRAN Archive <input name="r" placeholder="e.g. car@3.1-2" value="${esc(this.rPackageSpecs.r)}" ${busy}></label>
              <label>R-Forge <input name="r_forge" placeholder="e.g. carEx" value="${esc(this.rPackageSpecs.r_forge)}" ${busy}></label>
              <label>GitHub <input name="r_github" placeholder="owner/repo@full commit SHA" value="${esc(this.rPackageSpecs.r_github)}" ${busy}></label>
              <label class="inline"><input name="allow_github" type="checkbox" ${this.rPackageSpecs.r_github.trim() ? "required" : ""} ${busy}>
                I reviewed the GitHub code at the specified commits and allow installation.
              </label>
              <div class="actions"><button type="submit" ${busy}>Install R packages</button></div>
            </form>
          </details>
          ${install ? `<div class="log-head"><h4>Package installation</h4>${statusBadge(install)}</div>
            ${install.error ? `<p class="warn">${esc(install.error)}</p>` : ""}
            <ul id="oc-install-events" class="events original-events"></ul>
            ${installed ? installSummary(installed) : ""}` : ""}
        </section>
        <section class="card">
          <div class="card-head"><h3>Configuration</h3>${tip("Saved as original_code.json. Scan and prefill it, then check the scripts and quarantined outputs. Saving freezes the targets the first time.")}<span class="spacer"></span><span id="oc-state" class="badge">${this.draft !== undefined ? "Unsaved edits" : this.spec ? "Saved" : "Draft"}</span></div>
          <div class="actions"><button id="oc-freeze" ${busy}>Freeze targets</button>
            <span class="small muted">${this.frozen ? `${this.frozen.results.length} frozen` : "Freeze targets before running"} · <a href="#" id="oc-freeze-info">Why freeze?</a></span></div>
          ${this.frozen?.results.length ? `<details><summary>Frozen targets (${this.frozen.results.length})</summary><ul class="original-findings">${this.frozen.results.map((t) =>
            `<li><code>${esc(t.id)}</code> ${esc(t.description)}</li>`).join("")}</ul></details>` : ""}
          <div id="oc-scripts"></div>
          <details><summary>Advanced configuration (JSON)</summary>
          <details><summary>Mapping example</summary>
            <p class="hint">Each mapping reads a target value from a fresh output file. Set <code>confirmed_by</code> to the reviewer's name once verified.</p>
            <pre class="code-view"><code>${esc(json({ target_id: "T001", entrypoint: "E01", artifact_relpath: "results.csv", kind: "csv_cell", selector: { row: 1, col: "estimate" } }))}</code></pre>
          </details>
          <textarea id="oc-spec" aria-label="Original code specification JSON" class="mono original-spec" spellcheck="false" rows="18" ${busy ? "readonly" : ""}>${esc(this.draft ?? json(this.spec ?? EMPTY_SPEC))}</textarea></details>
          <div class="actions"><button id="oc-save" class="primary" ${busy}>Save configuration</button>
            <button id="oc-discard" ${busy} ${this.hasDraft ? "" : "hidden"}>Discard edits</button></div>
        </section>
      </div>
      ${this.patches.length || this.notes ? `<section class="card">
        <h3>Repairs to the authors' code</h3>
        ${this.patches.map((p) => patchHtml(p, busy)).join("")}
        ${this.notes ? `<details><summary><code>REPRODUCTION-NOTES.txt</code></summary><pre class="code-view">${esc(this.notes)}</pre></details>` : ""}
      </section>` : ""}
      ${this.ports.length ? `<section class="card">
        <h3>Translated scripts</h3>
        ${this.ports.map((e) => this.portHtml(e, busy)).join("")}
      </section>` : ""}
      ${this.suggestedBlockersHtml(busy)}
      ${this.assistHtml(busy, updating)}`;
    this.drawJobEvents();
    this.bindAssist(body);
    const editor = $<HTMLTextAreaElement>("#oc-spec", body);
    const scripts = $("#oc-scripts", body);
    const updateScripts = () => {
      try {
        const draft = this.readDraft(editor.value);
        scripts.innerHTML = scriptChoices(draft, busy);
      } catch {
        scripts.innerHTML = '<p class="warn">Check the JSON in Advanced configuration before saving.</p>';
      }
    };
    updateScripts();
    editor.addEventListener("input", () => {
      this.draft = editor.value;
      $("#oc-state", body).textContent = "Unsaved edits";
      $("#oc-discard", body).hidden = false;
      updateScripts();
    });
    scripts.onchange = event => {
      const input = event.target as HTMLInputElement;
      const draft = this.readDraft(editor.value);
      const step = draft.entrypoints[Number(input.dataset.script)];
      if (input.name === "enabled" || input.name === "required") step[input.name] = input.checked;
      else return;
      editor.value = json(draft);
      editor.dispatchEvent(new Event("input"));
    };
    $("#oc-discover", body).addEventListener("click", () => this.w.busy("original-code", "Scanning inputs", () => this.discover()));
    body.querySelector("#oc-install")?.addEventListener("click", () => {
      const request: InstallDepsJobCreate = { type: "install_deps", from_discovery: true };
      void this.w.busy("original-code", "Starting package installation", () => this.install.start(request));
    });
    const form = $<HTMLFormElement>("#oc-install-specific", body);
    const fields = ["r", "r_forge", "r_github"] as const;
    for (const field of fields) {
      const input = $<HTMLInputElement>(`[name=${field}]`, form);
      input.addEventListener("input", () => { this.rPackageSpecs[field] = input.value; });
    }
    const github = $<HTMLInputElement>("[name=r_github]", form);
    const optIn = $<HTMLInputElement>("[name=allow_github]", form);
    github.addEventListener("input", () => {
      optIn.checked = false;
      optIn.required = Boolean(github.value.trim());
    });
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      const request: InstallDepsJobCreate = { type: "install_deps", allow_github: optIn.checked };
      for (const field of fields) {
        request[field] = this.rPackageSpecs[field].split(",").map((name) => name.trim()).filter(Boolean);
      }
      if (!request.r?.length && !request.r_forge?.length && !request.r_github?.length) {
        showError("Starting package installation", new Error("Enter at least one R package."));
        return;
      }
      void this.w.busy("original-code", "Starting package installation", () => this.install.start(request));
    });
    $("#oc-prefill", body).addEventListener("click", () => this.w.busy("original-code", "Checking scanned inputs", async () => {
      const d = await this.currentDiscovery();
      if (!d) return;
      const draft = this.readDraft(editor.value);
      this.draft = json({
        ...draft,
        author_root: this.spec || this.draft !== undefined ? draft.author_root : d.author_root_candidates[0] ?? "inputs",
        entrypoints: draft.entrypoints?.length ? draft.entrypoints : d.executable_entrypoints,
        quarantine_preexisting: [...new Set([...(draft.quarantine_preexisting ?? []), ...d.preexisting_outputs])],
      });
    }));
    $("#oc-freeze", body).addEventListener("click", () => this.w.busy("original-code", "Freezing targets", () => this.w.pkg.freezeTargets()));
    body.querySelector("#oc-freeze-info")?.addEventListener("click", (e) => {
      e.preventDefault();
      infoPopup("Freezing targets", `
        <p>Freezing locks the list of reported results from step 2 before you run the authors' code, so verification is scored against a fixed target set.</p>
        <p>Freezing a changed target set clears mapping confirmations. Deleted targets lose their mappings. Disabled targets keep theirs for later review.</p>`);
    });
    $("#oc-discard", body).onclick = async () => {
      if (await confirmDialog("Discard edits?", "Restore the last saved configuration and lose your unsaved changes?", "Discard", true)) {
        this.draft = undefined;
        await this.w.render();
      }
    };
    $("#oc-save", body).addEventListener("click", async () => {
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.originalCodeEdit))) return;
      await this.w.busy("original-code", "Saving original code", async () => {
        this.spec = await this.w.pkg.saveOriginalCode(this.readDraft(editor.value));
        this.draft = undefined;
      });
    });
    body.querySelectorAll<HTMLButtonElement>("[data-repair]").forEach((b) => b.addEventListener("click", async () => {
      const patch = this.patches.find((p) => p.id === b.dataset.repair)!;
      if (b.dataset.action === "approve") void this.approve(patch);
      else {
        if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.originalCodeEdit))) return;
        await this.w.busy("original-code", "Rejecting repair", () => this.w.pkg.rejectRepair(patch.id));
      }
    }));
    body.querySelectorAll<HTMLButtonElement>("[data-port]").forEach((b) => b.addEventListener("click", async () => {
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.originalCodeEdit))) return;
      await this.w.busy("original-code", "Reviewing translation", () => this.approvePort(b.dataset.port!));
    }));
    body.querySelectorAll<HTMLButtonElement>("[data-suggestion]").forEach((b) => b.addEventListener("click", () =>
      void this.decideSuggestion(Number(b.dataset.suggestion), b.dataset.action as "accept" | "dismiss")));
  }

  private suggestedBlockersHtml(busy: string) {
    const suggested = this.spec?.suggested_blockers ?? [];
    if (!suggested.length) return "";
    return `<section class="card">
      <h3>Suggested blockers ${tip("The Computational check counts eligible suggestions for unmapped results. Accept a blocker only if it prevents verification of every result it covers, including any mapped results. After either decision, regenerate the report. Older runs may need repeating if marked stale.")}</h3>
      ${suggested.map((b, i) => `<div class="map-row"><div>${blockersHtml([b])}</div><div class="actions">
        <button data-suggestion="${i}" data-action="accept" ${busy}>Accept…</button>
        <button data-suggestion="${i}" data-action="dismiss" ${busy}>Dismiss</button></div></div>`).join("")}
    </section>`;
  }

  private async decideSuggestion(index: number, action: "accept" | "dismiss") {
    const shown = this.spec?.suggested_blockers?.[index];
    if (!shown) return;
    if (this.draft !== undefined) {
      // the decision rewrites original_code.json: a later Save of the older draft would undo it
      await this.w.busy("original-code", "Checking configuration", async () => { throw new Error("Save or discard the unsaved configuration edits first."); });
      return;
    }
    if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.originalCodeEdit))) return;
    let reviewer = "";
    if (action === "accept") {
      const decision = await reviewDecision("Accept suggested blocker", blockersHtml([shown]), [["accept", "Declare blocker"]]);
      if (!decision) return;
      reviewer = decision.name;
    }
    await this.w.busy("original-code", action === "accept" ? "Declaring blocker" : "Dismissing suggestion", async () => {
      // Decide on the suggestion as shown: find it again in the current configuration, which the hash then pins.
      const review = await this.w.pkg.get<{ spec: OriginalCodeSpec | null; spec_sha256: string | null }>("/original-code/mappings");
      const key = (b: Blocker) => JSON.stringify([b.code, b.detail, b.entrypoint, b.target_ids]);
      const current = review.spec?.suggested_blockers?.findIndex((b) => key(b) === key(shown)) ?? -1;
      if (current < 0 || !review.spec_sha256) throw new Error("The suggestion changed. Review it again.");
      const expected_spec_sha256 = review.spec_sha256;
      this.spec = await this.w.pkg.decideSuggestedBlocker(current, action === "accept" ? { action, expected_spec_sha256, accepted_by: reviewer } : { action, expected_spec_sha256 });
    });
  }

  private drawJobEvents() {
    const install = this.w.body.querySelector<HTMLElement>("#oc-install-events");
    if (install) appendEvents(install, this.install.events, false);
    const assist = this.w.body.querySelector<HTMLElement>("#oc-assist-events");
    if (assist) appendEvents(assist, this.assist.events, false);
  }

  private portHtml(e: EntrypointSpec, disabled: string) {
    const approved = e.port_approved_by && e.port_approved_at && e.port_sha256 && e.port_source_sha256
      && this.portDigests.get(e.path) === e.port_sha256 && this.portDigests.get(e.ported_from!) === e.port_source_sha256;
    const reviewed = approved && e.port_approved_by !== "Applied by AI (unreviewed)";
    return `<div class="original-repair">
      <p><b>${esc(e.id)}</b> <code>${esc(e.path)}</code> from <code>${esc(e.ported_from)}</code>
        <span class="badge ${reviewed ? "ok-badge" : "warn-badge"}">${reviewed ? `Approved by ${esc(e.port_approved_by)}` : approved ? esc(e.port_approved_by) : "Needs review"}</span></p>
      <p>${esc(e.port_rationale)}</p>
      ${!approved && e.port_approved_by ? `<p class="hint">A file changed or is missing since the previous approval.</p>` : ""}
      ${reviewed ? "" : `<button data-port="${esc(e.id)}" ${disabled}>Approve translation…</button>`}
    </div>`;
  }

  private async approvePort(id: string) {
    const entrypoint = async () => (await this.w.pkg.originalCode())?.entrypoints.find((e) => e.id === id);
    const e = await entrypoint();
    if (!e?.ported_from) throw new Error("This translated entrypoint is no longer configured.");
    const url = fileUrl(e.path);
    const [translation, source, text] = await Promise.all([this.w.pkg.bytes(url), this.w.pkg.bytes(fileUrl(e.ported_from)), this.w.pkg.text(url)]);
    const [portHash, sourceHash] = await Promise.all([sha256(translation), sha256(source)]);
    if (new TextDecoder().decode(translation) !== text) throw new Error("The translation changed while it was loading. Open the review again.");

    type Manifest = { resources: { path: string; hash?: string | null }[] };
    const manifest = () => this.w.pkg.get<Manifest>("/manifest");
    const digest = (m: Manifest, path: string) => m.resources.find((r) => r.path === path)?.hash;
    let m = await manifest();
    if (digest(m, e.ported_from) !== sourceHash) {
      throw new Error("The source file differs from the package manifest. Restore the registered input before approving its translation.");
    }
    if (digest(m, e.path) !== portHash) {
      await this.w.pkg.post(":sync"); // register a new port or refresh one edited outside the app
      m = await manifest();
    }
    const expectedPort = digest(m, e.path);
    const expectedSource = digest(m, e.ported_from);
    if (expectedPort !== portHash || expectedSource !== sourceHash) throw new Error("The files changed while the review was loading. Open the review again.");

    const reviewer = await reviewDecision(`Approve translation ${id}`, `<div class="kv original-hashes">
        <span>Translation</span><code>${esc(e.path)}<br>${esc(expectedPort)}</code>
        <span>Source</span><code>${esc(e.ported_from)}<br>${esc(expectedSource)}</code>
        <span>Rationale</span><span>${esc(e.port_rationale)}</span>
      </div>
      <pre class="code-view port-review-code"><code>${esc(text)}</code></pre>`, [["approve", "Approve translation"]]);
    if (!reviewer) return;
    const current = await entrypoint();
    if (current?.path !== e.path || current.ported_from !== e.ported_from || current.port_rationale !== e.port_rationale) {
      throw new Error("The translation settings changed during review. Open the review again.");
    }
    await this.w.pkg.approvePort(id, { expected_port_sha256: expectedPort, expected_source_sha256: expectedSource, attested_by: reviewer.name });
  }

  private get selectedProfile() {
    return this.profiles.find((p) => p.name === this.agentProfile) ?? this.profiles.find((p) => p.default) ?? this.profiles[0];
  }

  private assistHtml(disabled: string, updating: boolean) {
    const p = this.selectedProfile;
    const j = this.assist.job;
    const editingUnsupported = p?.exec_restriction === "unsupported" && !this.allowInstall;
    const res = j?.result?.type === "original_code_assist" ? j.result : undefined;
    return `<section class="card">
      <h3>Assist with coding agent</h3>
      <div class="form-row">
        <label>Profile <select id="oc-agent-profile" ${disabled}>
          ${this.profiles.map((profile) => `<option value="${esc(profile.name)}" ${profile === p ? "selected" : ""}>${esc(profile.name)} · ${esc(profile.model || "no model")}</option>`).join("")}
        </select></label>
        <label>Model <select id="oc-agent-model" ${disabled}>${agentModelOptions(this.models, p)}</select></label>
      </div>
      <label class="inline"><input type="checkbox" id="oc-allow-install" ${this.allowInstall ? "checked" : ""} ${disabled} />
        Allow package installation
      </label>
      <p class="hint">Editing-only by default: drafts repairs and translations without modifying <code>inputs/</code>. <a href="#" id="oc-assist-info">Permissions &amp; safety…</a></p>
      ${!p ? `<p class="hint">Add a coding-agent profile with the LLM button (open a CLI's row, then + Add profile).</p>`
        : p.available === false ? `<p class="warn">Executable not found on PATH. Check the command (LLM button → its CLI's row → Edit…).</p>`
        : editingUnsupported ? `<p class="warn">Choose a profile that supports editing-only mode.</p>` : ""}
      <label>Extra instructions <textarea id="oc-agent-instructions" rows="2" ${disabled} placeholder="optional">${esc(this.instructions)}</textarea></label>
      <div class="actions">
        <button id="oc-agent-prompt" ${disabled || !p || editingUnsupported ? "disabled" : ""}>Show prompt</button>
        <button id="oc-agent-run" class="primary llm-action" ${this.assist.running ? `aria-busy="true"` : ""} ${disabled || !p?.available || editingUnsupported ? "disabled" : ""}>${this.assist.running ? "Agent running…" : "Run agent…"}</button>
        <button id="oc-agent-stop" ${updating || !this.assist.running ? "disabled" : ""}>Stop</button>
      </div>
      ${j ? `<div class="log-head"><h4>Agent activity</h4><span class="muted small">${statusBadge(j)}</span></div>
        ${j.error ? `<p class="warn">${esc(j.error)}</p>` : ""}
        <details ${this.assist.running ? "open" : ""}><summary>Log</summary><ul id="oc-assist-events" class="events original-events"></ul></details>
        ${res ? assistSummary(res) : ""}` : ""}
    </section>`;
  }

  private bindAssist(body: HTMLElement) {
    const profile = $<HTMLSelectElement>("#oc-agent-profile", body);
    const model = $<HTMLSelectElement>("#oc-agent-model", body);
    if ([...model.options].some((option) => option.value === this.agentModel)) model.value = this.agentModel;
    const allow = $<HTMLInputElement>("#oc-allow-install", body);
    const instructions = $<HTMLTextAreaElement>("#oc-agent-instructions", body);
    profile.addEventListener("change", () => { this.agentProfile = profile.value; this.w.draw(); });
    model.addEventListener("change", () => { this.agentModel = model.value; });
    allow.addEventListener("change", () => { this.allowInstall = allow.checked; this.w.draw(); });
    body.querySelector("#oc-assist-info")?.addEventListener("click", (e) => {
      e.preventDefault();
      infoPopup("Coding assistant permissions", `
        <p><b>Editing-only (default):</b> the agent reads scripts, discovery findings, and run errors; flags missing packages or runtimes; proposes repairs in <code>repairs.json</code>; and drafts translated scripts under <code>ports/</code>.</p>
        <p><b>Allow package installation:</b> grants shell access outside the sandbox so the agent can install R/Python packages and check availability.</p>
        <p>In both modes, <code>inputs/</code> is protected and restored if touched, and manual setup requires review of translations and changes that may affect results.</p>`);
    });
    instructions.addEventListener("input", () => { this.instructions = instructions.value; });
    const request = (): OriginalCodeAssistJobCreate => ({
      type: "original_code_assist", profile: profile.value || undefined,
      model: cliModel(model.value) || undefined, allow_install: allow.checked, instructions: instructions.value.trim(),
    });
    const preview = (req: OriginalCodeAssistJobCreate) => this.w.pkg.post<PromptPreview>("/jobs:preview", req);
    const commandAccess = "Command access to install packages and inspect availability (outside the sandbox)";
    $("#oc-agent-prompt", body).addEventListener("click", () => {
      const req = request();
      return showPrompt("Prompt for the original-code assistant", () => preview(req), req.allow_install ? commandAccess : undefined);
    });
    $("#oc-agent-run", body).addEventListener("click", async () => {
      if (this.assistPending) return;
      this.assistPending = true;
      try {
        if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.originalCodeAssistant))) return;
        const req = request();
        let p: PromptPreview;
        try {
          p = await preview(req);
        } catch (e) {
          return showError("Preparing the original-code assistant", e);
        }
        const access = req.allow_install ? commandAccess : RESTRICTION_LABELS[p.exec_restriction];
        const ok = (await choose("Run the original-code assistant?", `
          <div class="kv">
            <span>Profile</span><span>${esc(p.profile)} · ${esc(p.model || "no model")}</span>
            <span>Command</span><code>${esc(commandLine(p.argv))}</code>
            <span>Permissions</span><span>${esc(access)}</span>
          </div>`, [["cancel", "Cancel"], ["ok", "Run agent", "primary llm-action"]])) === "ok";
        if (!ok) return;
        await this.w.busy("original-code", "Starting the original-code assistant", () => this.assist.start(req));
      } finally {
        this.assistPending = false;
      }
    });
    $("#oc-agent-stop", body).addEventListener("click", () => this.w.busy("original-code", "Stopping the assistant", () => this.assist.cancel()));
  }

  private readDraft(value: string): OriginalCodeSpec {
    const spec = JSON.parse(value);
    if (!spec || typeof spec !== "object" || Array.isArray(spec)) throw new Error("The specification must be a JSON object.");
    return spec;
  }

  private async approve(patch: RepairPatch) {
    const composed = patch.composed_plan_fingerprint;
    if (!composed) return;
    if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.originalCodeEdit))) return;
    const reviewer = await reviewDecision(`Approve ${patch.output_changing ? "change that may affect results" : "technical adaptation"} ${patch.id}`, patchDetails(patch),
      [["approve", patch.output_changing ? "Approve change" : "Approve technical adaptation"]]);
    if (!reviewer) return;
    await this.w.busy("original-code", "Approving repair", () => this.w.pkg.approveRepair(patch.id, {
      expected_plan_fingerprint: patch.plan_fingerprint,
      expected_composed_plan_fingerprint: composed,
      attested_by: reviewer.name,
    }));
  }
}

// The Electron bridge accepts percent-encoded paths. Encode even the punctuation encodeURIComponent leaves alone.
const fileUrl = (path: string) => "/files/" + path.split("/").map((part) =>
  encodeURIComponent(part).replace(/[!'()*~]/g, (char) => "%" + char.charCodeAt(0).toString(16))).join("/");

async function sha256(bytes: ArrayBuffer) {
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  return "sha256:" + [...hash].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

export function installSummary(result: InstallDepsResult) {
  return `<div class="original-repair">
    <h4>${result.scope === "isolated" ? "Isolated per-package library" : "Global R / Python user library"}</h4>
    ${([["r", "R", result.r_lib_path], ["python", "Python", result.python_lib_path]] as const).map(([lang, label, path]) => {
      const installed = Object.entries(result.installed[lang] ?? {});
      const already = result.already_installed[lang] ?? [];
      if (!path && !installed.length && !already.length) return "";
      return `<p><b>${label}</b> ${path ? `<code class="path">${esc(path)}</code>` : ""}</p>
        <ul class="original-findings">
          <li>Installed: ${installed.length ? installed.map(([name, version]) => `<code>${esc(name)}</code> ${esc(version)}`).join(", ") : "None"}</li>
          <li>Already installed: ${already.length ? already.map((name) => `<code>${esc(name)}</code>`).join(", ") : "None"}</li>
        </ul>`;
    }).join("")}
    ${result.unavailable.length ? `<div class="warn"><h4>Unavailable packages</h4>
      <ul class="original-findings">${result.unavailable.map((x) =>
        `<li><b>${x.language === "r" ? "R" : "Python"}</b> <code>${esc(x.package)}</code> · ${esc(x.reason)}</li>`).join("")}</ul></div>` : ""}
  </div>`;
}

function assistSummary(result: OriginalCodeAssistResult) {
  const list = (title: string, items: string[], warning = false) => `<div class="${warning ? "warn" : ""}">
    <h4>${title}</h4>${items.length ? `<ul class="original-findings">${items.map((item) =>
      `<li>${warning ? esc(item) : `<code>${esc(item)}</code>`}</li>`).join("")}</ul>` : "<p>None</p>"}</div>`;
  return `<div class="original-repair">
    ${list("Changed files", result.changed_files)}
    ${list("Draft translations", result.ports_created)}
    ${list("Proposed repairs", result.repairs_proposed)}
    ${result.rejected.length ? list("Rejected proposals", result.rejected, true) : ""}
    ${result.violations.length ? list("Reverted changes", result.violations, true) : ""}
  </div>`;
}

export function scriptChoices(spec: OriginalCodeSpec, disabled: string) {
  if (!spec.entrypoints?.length) return '<p class="hint">No scripts configured.</p>';
  const enabled = new Set(spec.entrypoints.filter(e => e.enabled !== false).map(e => e.id));
  const quarantine = spec.quarantine_preexisting ?? [];
  return `<h4>Scripts to run · ${enabled.size} of ${spec.entrypoints.length}</h4>
    <p class="hint">Every enabled script marked Required must succeed each time it runs for a positive verdict.</p>
    ${spec.entrypoints.map((e, i) => {
      const missing = e.depends_on?.filter(id => !enabled.has(id)) ?? [];
      const prep = spec.preparation?.[e.id];
      return `<div class="oc-choice">
        <label><input type="checkbox" data-script="${i}" name="enabled" ${enabled.has(e.id) ? "checked" : ""} ${disabled}>
          <b>${esc(e.id)}</b> <code>${esc(e.path)}</code></label>
        <label><input type="checkbox" data-script="${i}" name="required" ${e.required !== false ? "checked" : ""}
          ${disabled || !enabled.has(e.id) ? "disabled" : ""}> Required</label>
        ${e.depends_on?.length ? `<div class="small muted">After ${esc(e.depends_on.join(", "))}</div>` : ""}
        ${enabled.has(e.id) && prep?.supplied_to.some(id => enabled.has(id)) ? `<div class="small muted">
          ${prep.failed_run ? "Preparation failed." : "An input needed for preparation is missing."}
          The analysis uses the supplied data.${e.required !== false ? " This still counts as a failed required script." : ""}</div>` : ""}
        ${enabled.has(e.id) && missing.length ? `<div class="warn">Blocked until you enable ${esc(missing.join(", "))}.</div>` : ""}
      </div>`;
    }).join("")}
    ${quarantine.length ? `<details><summary>Quarantined outputs (${quarantine.length})</summary>
      <ul class="original-findings">${quarantine.map(p => `<li><code>${esc(p)}</code></li>`).join("")}</ul></details>` : ""}`;
}

function discoveryHtml(d: DiscoveryReport, disabled: string) {
  const missing = Object.entries(d.missing_libraries).filter(([, names]) => names.length);
  return `<div class="original-discovery">
    <h4>Scripts found</h4>
    ${d.executable_entrypoints.length ? `<ul class="original-findings">${d.executable_entrypoints.map((e) =>
      `<li><b>${esc(e.id)}</b> <code>${esc(e.path)}</code> <span class="muted">(${esc(runnerLabel(e.runner))}${e.enabled ? "" : ", disabled"})</span></li>`).join("")}</ul>` : "<p>No scripts with a native runner found.</p>"}
    ${d.unsupported_language_files.length ? `<h4>Scripts to translate</h4><ul class="original-findings">${d.unsupported_language_files.map((path) => `<li><code>${esc(path)}</code></li>`).join("")}</ul>` : ""}
    <h4>Pre-existing outputs to quarantine</h4>
    ${d.preexisting_outputs.length ? `<ul class="original-findings">${d.preexisting_outputs.map((path) => `<li><code>${esc(path)}</code></li>`).join("")}</ul>` : "<p>None found.</p>"}
    <details><summary>All runtime checks</summary>
      <ul class="original-findings">${d.runtimes.map(r =>
        `<li>${esc(r.name)} · ${r.available ? "Available" : "Unavailable"}</li>`).join("")}</ul></details>
    <h4>Missing packages</h4>
    ${missing.length ? `<ul class="original-findings">${missing.map(([lang, names]) => `<li><b>${lang === "r" ? "R" : lang === "python" ? "Python" : esc(lang)}</b>: ${esc(names.join(", "))}</li>`).join("")}</ul>
      <button id="oc-install" ${disabled}>Install missing packages…</button>` : "<p>None missing.</p>"}
    <h4>Portability warnings</h4>
    ${d.hazards.length ? `<ul class="original-findings">${d.hazards.map((h) => `<li><b>${esc(hazardLabel(h.rule))}:</b> ${h.file ? `<code>${esc(h.file)}${h.line ? `:${h.line}` : ""}</code> — ` : ""}${esc(h.message)}${h.suggestion ? `<div class="hint">${esc(h.suggestion)}</div>` : ""}</li>`).join("")}</ul>` : "<p>None detected.</p>"}
    <h4>Likely blockers</h4>
    ${d.suggested_blockers.length ? blockersHtml(d.suggested_blockers) : "<p>None detected.</p>"}
  </div>`;
}

const PATCH_CATEGORY_LABELS: Record<string, string> = {
  path_portability: "File path adjustment",
  encoding: "Text encoding",
  non_interactive: "Remove interactive prompt",
  output_dir_creation: "Create output directory",
  dependency_compat: "Dependency API adaptation",
  dependency_substitution: "Package substitution",
  bugfix: "Bug fix",
  seed_added: "Random seed added",
  estimator_change: "Estimator change",
  data_filter_change: "Data filter change",
};

function patchDetails(p: RepairPatch) {
  const cat = PATCH_CATEGORY_LABELS[p.category] ?? p.category.replaceAll("_", " ");
  return `<p><code>${esc(p.target_file)}</code> · ${esc(cat)} · ${p.output_changing ? "Change that may affect results" : "Technical adaptation"}</p>
    <p>${esc(p.rationale)}</p>
    ${p.edits.map((e) => `<p class="small">Lines ${e.start_line}–${e.end_line}</p><pre class="code-view"><code>${
      esc([...e.expected_lines.map((line) => `- ${line}`), ...e.replacement_lines.map((line) => `+ ${line}`)].join("\n"))
    }</code></pre>`).join("")}`;
}

function patchHtml(p: RepairPatch, disabled: string) {
  const autoApproved = p.status === "approved" && !p.output_changing && p.attested_by === "auto:technical_adaptation";
  const ai = p.attested_by === "Applied by AI (unreviewed)";
  const badge = ai ? "AI · unreviewed" : autoApproved ? "auto-approved" : p.status;
  return `<details class="original-repair">
    <summary><b>${esc(p.id)}</b> <code>${esc(p.target_file)}</code> <span class="badge">${esc(badge)}</span></summary>
    ${patchDetails(p)}
    ${p.attested_by ? `<p class="small">${ai ? esc(p.attested_by) : autoApproved ? "Auto-approved technical adaptation" : `Reviewed by ${esc(p.attested_by)}`} · ${esc(when(p.attested_at))}</p>` : ""}
    <div class="actions">${p.status === "proposed" ? `<button data-repair="${esc(p.id)}" data-action="approve" ${disabled || !p.composed_plan_fingerprint ? "disabled" : ""}>${p.output_changing ? "Approve change…" : "Approve technical adaptation…"}</button>` : ""}
      <button data-repair="${esc(p.id)}" data-action="reject" ${disabled}>${ai ? "Withdraw change" : p.status === "approved" ? "Withdraw approval" : "Reject"}</button></div>
    ${p.status === "proposed" && !p.composed_plan_fingerprint ? `<p class="hint">This proposal no longer applies to the current file and applied repairs.</p>` : ""}
  </details>`;
}
