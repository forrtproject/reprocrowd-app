// Step 4: the master script. The templates are listed vertically as the backend reports them (GET /v1/templates), so
// templates added to the backend show up here without changes to the plugin. Creating the script writes the
// resolved plan (load steps → actions → results step), results_schema.json and the template's files.
import { ApiError, host, pkg } from "../api";
import type { DiscoveryReport, OriginalCodeSpec, RepairPatch, ResultsSchema, ScriptState, TemplateView, ValidationReport } from "../types";
import { $, choose, esc, showError, when } from "../util";
import { blockersHtml, reviewDecision } from "./original-code";
import type { Step, Wizard } from "./wizard";

const TODO_LINE = /TODO\(LLM\):/;

export class ScriptStep implements Step {
  title = "Master script";
  private templates: TemplateView[] = [];
  private script?: ScriptState;
  private master = "";
  private counts = { targets: 0, actions: 0 };
  private validation?: ValidationReport;

  constructor(private w: Wizard) {}

  async load() {
    const [templates, script, targets, actions] = await Promise.all([
      this.templates.length ? Promise.resolve(this.templates) : host.service<TemplateView[]>("/v1/templates"),
      pkg.get<ScriptState>("/script"),
      pkg.get<unknown[]>("/targets"),
      pkg.get<unknown[]>("/actions"),
    ]);
    this.templates = templates;
    this.script = script;
    this.counts = { targets: targets.length, actions: actions.length };
    this.master = script.master ? await pkg.text(`/files/${script.master.split("/").map(encodeURIComponent).join("/")}`).catch(() => "") : "";
    this.validation = await pkg.get<ValidationReport>("/validation").catch(() => undefined);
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
    body.innerHTML = `
    <div class="cols cols-script">
      <section class="card">
        <h3>Template</h3>
        <p class="hint">The language and layout of the generated pipeline. The list comes from the backend's templates.</p>
        <div class="tpl-list">${this.templates
          .map(
            (t) => `<label class="tpl ${t.id === chosen ? "on" : ""}"><input type="radio" name="tpl" value="${esc(t.id)}" ${t.id === chosen ? "checked" : ""} />
              <span class="tpl-main"><span class="tpl-title"><b>${esc(t.label)}</b> <span class="badge">${esc(t.language)}</span>${t.id === current ? ` <span class="badge on">current</span>` : ""}</span>
              <span class="tpl-meta">master <code>${esc(t.master)}</code> · runs <code>${esc(t.command)}</code></span></span></label>`,
          )
          .join("")}</div>
        <h3>Package</h3>
        ${issues.length ? `<div class="warn">${issues.map((i) => `⚠ ${esc(i)}`).join("<br>")}</div>` : ""}
        ${errs.length ? `<details class="warn-soft"><summary>${errs.length} validation problem(s) in the package</summary><ul>${errs.slice(0, 40).map((e) => `<li><code>${esc(e.stage)}</code> ${esc(e.resource ?? "")} ${esc(e.message)}</li>`).join("")}</ul></details>` : this.validation ? `<p class="ok">✓ The package validates.</p>` : ""}
        <p>Folder: <code class="path">${esc(this.w.app.summary().path)}</code></p>
        <div class="actions">
          <button id="rp-script" class="primary" ${busy || !this.counts.targets || !this.counts.actions || !chosen ? "disabled" : ""}>${current ? (current === chosen ? "Update master script" : "Switch template") : "Create master script"}</button>
          <button id="rp-editor">Open in editor</button><button id="rp-reveal">Show folder</button>
        </div>
        <p class="hint">Creating the script also writes <code>analysis_plan.json</code>, <code>results_schema.json</code>, a README and <code>AGENT_PROMPT.md</code>. Files edited since they were generated (e.g. by the coding agent) are protected: you'll be asked whether to keep or overwrite them.</p>
        ${s.files.length ? `<details><summary>${s.files.length} generated files</summary><ul class="small">${s.files.map((f) => `<li><code>${esc(f.path)}</code></li>`).join("")}</ul></details>` : ""}
      </section>
      <section class="card editor">
        <div class="card-head"><h3>${esc(s.master ?? "Master script")}</h3>
          ${s.todo ? `<span class="badge ${s.todo.remaining ? "warn-badge" : "ok-badge"}">${s.todo.remaining} × TODO(LLM)</span>` : ""}<span class="spacer"></span>
          ${s.master ? `<span class="muted small">read-only here; edit it in your editor or let the agent implement it (step 5)</span>` : ""}</div>
        ${this.master ? `<pre class="code-view"><code>${masterHtml}</code></pre>` : `<p class="muted">No master script yet. Choose a template and create it.</p>`}
      </section>
    </div>`;
    body.querySelectorAll<HTMLInputElement>("input[name=tpl]").forEach((r) =>
      r.addEventListener("change", () => {
        this.w.app.state.template = r.value;
        this.w.app.save();
        this.w.draw();
      }),
    );
    body.querySelector("#rp-script")!.addEventListener("click", () => this.write(chosen));
    body.querySelector("#rp-editor")!.addEventListener("click", () => host.openInEditor().then((n) => this.w.setStatus(`Opened the package in ${n}`), (e) => this.w.setStatus((e as Error).message, "error")));
    body.querySelector("#rp-reveal")!.addEventListener("click", () => host.reveal());
  }

  private async write(template: string) {
    const put = (on_modified: string) => pkg.put("/script", { template, on_modified });
    await this.w.busy("script", "Writing the master script", async () => {
      try {
        await put("refuse");
      } catch (e) {
        if (!(e instanceof ApiError && e.code === "script_modified")) throw e;
        const files = (e.problem?.files as string[] | undefined) ?? [];
        const choice = await choose(
          "Files were edited",
          `<p>${esc(e.message)}</p>${files.length ? `<ul>${files.map((f) => `<li><code>${esc(f)}</code></li>`).join("")}</ul>` : ""}
           <p><b>Keep</b> leaves the edited files as they are and regenerates everything else (e.g. after targets changed). <b>Overwrite</b> replaces them with the template's placeholders; the edited versions stay in the package's git history.</p>`,
          [["cancel", "Cancel"], ["overwrite", "Overwrite", "danger"], ["keep", "Keep edited files", "primary"]],
        );
        if (choice !== "keep" && choice !== "overwrite") return;
        await put(choice);
      }
    });
  }
}

const EMPTY_SPEC = {
  schema_version: "1.0", author_root: "inputs", staged_paths: {},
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
  private draft?: string;
  private discovery?: DiscoveryReport;
  private frozen?: ResultsSchema;
  private patches: RepairPatch[] = [];
  private notes?: string;

  constructor(private w: Wizard) {}

  async load() {
    const [spec, repairs, frozen, notes] = await Promise.all([
      pkg.originalCode(), pkg.repairs(),
      optionalFile(pkg.get<ResultsSchema>("/files/results_schema.json")),
      optionalFile(pkg.text("/files/REPRODUCTION-NOTES.txt")),
    ]);
    this.spec = spec;
    this.patches = repairs.patches.filter((p) => p.status === "proposed" || p.status === "approved");
    this.frozen = frozen;
    this.notes = notes;
  }

  draw(body: HTMLElement) {
    const busy = this.w.running.has("original-code") ? "disabled" : "";
    body.innerHTML = `
      <div class="cols cols-script original-code-cols">
        <section class="card">
          <div class="card-head"><h3>Discover the authors' scripts</h3></div>
          <p class="hint">Scan the inputs marked for use. Discovery reads files and checks runtimes without running the authors' analysis.</p>
          <div class="actions"><button id="oc-discover" ${busy}>Scan inputs (discover)</button>
            <button id="oc-prefill" ${busy || !this.discovery ? "disabled" : ""}>Prefill from discovery</button></div>
          ${this.discovery ? discoveryHtml(this.discovery) : ""}
        </section>
        <section class="card">
          <div class="card-head"><h3><code>original_code.json</code></h3><span class="badge">${this.draft !== undefined ? "Unsaved edits" : this.spec ? "Saved" : "Draft"}</span></div>
          <p class="hint">Review enabled entrypoints and quarantine paths. Set the source license and map targets to outputs written by each script.</p>
          <div class="actions"><button id="oc-freeze" ${busy}>Freeze targets</button>
            <span class="small muted">${this.frozen ? `${this.frozen.results.length} frozen · changing the target set clears affected mapping confirmations` : "Freeze the targets from step 2 before running."}</span></div>
          ${this.frozen?.results.length ? `<details><summary>Frozen targets</summary><ul class="original-findings">${this.frozen.results.map((t) =>
            `<li><code>${esc(t.id)}</code> ${esc(t.description)}</li>`).join("")}</ul></details>` : ""}
          <details><summary>Mapping example</summary>
            <p class="hint">Find the value in the first data row of the column <code>estimate</code>. Set <code>confirmed_by</code> to the reviewer’s name once they confirm the lookup. When re-confirming an edited mapping, remove the old <code>confirmed_at</code>, <code>mapping_fingerprint</code> and <code>target_freeze_sha256</code> fields.</p>
            <pre class="code-view"><code>${esc(json({ target_id: "T001", entrypoint: "E01", artifact_relpath: "results.csv", kind: "csv_cell", selector: { row: 1, col: "estimate" } }))}</code></pre>
          </details>
          <textarea id="oc-spec" aria-label="Original code specification JSON" class="mono original-spec" spellcheck="false" rows="18" ${busy ? "readonly" : ""}>${esc(this.draft ?? json(this.spec ?? EMPTY_SPEC))}</textarea>
          <div class="actions"><button id="oc-save" class="primary" ${busy}>Save original code</button></div>
        </section>
      </div>
      <section class="card">
        <h3>Repairs to the authors' code</h3>
        ${this.patches.length ? this.patches.map((p) => patchHtml(p, busy)).join("") : `<p class="hint">No proposed or approved repairs.</p>`}
        ${this.notes ? `<details><summary><code>REPRODUCTION-NOTES.txt</code></summary><pre class="code-view">${esc(this.notes)}</pre></details>` : ""}
      </section>`;
    const editor = $<HTMLTextAreaElement>("#oc-spec", body);
    editor.addEventListener("input", () => { this.draft = editor.value; });
    $("#oc-discover", body).addEventListener("click", () => this.w.busy("original-code", "Scanning inputs", async () => {
      this.discovery = await pkg.discoverOriginalCode();
    }));
    $("#oc-prefill", body).addEventListener("click", () => {
      const d = this.discovery!;
      try {
        const draft = this.readDraft(editor.value);
        this.draft = json({
          ...draft,
          author_root: this.spec || this.draft !== undefined ? draft.author_root : d.author_root_candidates[0] ?? "inputs",
          entrypoints: draft.entrypoints?.length ? draft.entrypoints : d.executable_entrypoints,
          quarantine_preexisting: [...new Set([...(draft.quarantine_preexisting ?? []), ...d.preexisting_outputs])],
        });
        this.w.draw();
      } catch (e) {
        showError("Prefilling original code", e);
      }
    });
    $("#oc-freeze", body).addEventListener("click", () => this.w.busy("original-code", "Freezing targets", () => pkg.freezeTargets()));
    $("#oc-save", body).addEventListener("click", () => this.w.busy("original-code", "Saving original code", async () => {
      this.spec = await pkg.saveOriginalCode(this.readDraft(editor.value));
      this.draft = undefined;
    }));
    body.querySelectorAll<HTMLButtonElement>("[data-repair]").forEach((b) => b.addEventListener("click", () => {
      const patch = this.patches.find((p) => p.id === b.dataset.repair)!;
      if (b.dataset.action === "approve") void this.approve(patch);
      else void this.w.busy("original-code", "Rejecting repair", () => pkg.rejectRepair(patch.id));
    }));
  }

  private readDraft(value: string): OriginalCodeSpec {
    const spec = JSON.parse(value);
    if (!spec || typeof spec !== "object" || Array.isArray(spec)) throw new Error("The specification must be a JSON object.");
    return spec;
  }

  private async approve(patch: RepairPatch) {
    const composed = patch.composed_plan_fingerprint;
    if (!composed) return;
    const reviewer = await reviewDecision(`Approve repair ${patch.id}`, patchDetails(patch), [["approve", "Approve repair"]]);
    if (!reviewer) return;
    await this.w.busy("original-code", "Approving repair", () => pkg.approveRepair(patch.id, {
      expected_file_sha256: patch.file_sha256,
      expected_bundle_fingerprint: patch.bundle_fingerprint,
      expected_plan_fingerprint: patch.plan_fingerprint,
      expected_composed_plan_fingerprint: composed,
      attested_by: reviewer.name,
    }));
  }
}

function discoveryHtml(d: DiscoveryReport) {
  const missing = Object.entries(d.missing_libraries).filter(([, names]) => names.length);
  return `<div class="original-discovery">
    <h4>Executable entrypoints</h4>
    ${d.executable_entrypoints.length ? `<ul class="original-findings">${d.executable_entrypoints.map((e) =>
      `<li><b>${esc(e.id)}</b> <code>${esc(e.path)}</code> <span class="muted">(${esc(e.runner)}${e.enabled ? "" : ", disabled"})</span></li>`).join("")}</ul>` : "<p>No executable entrypoints found.</p>"}
    ${d.unsupported_language_files.length ? `<h4>Unsupported files</h4><ul class="original-findings">${d.unsupported_language_files.map((path) => `<li><code>${esc(path)}</code></li>`).join("")}</ul>` : ""}
    <h4>Pre-existing outputs to quarantine</h4>
    ${d.preexisting_outputs.length ? `<ul class="original-findings">${d.preexisting_outputs.map((path) => `<li><code>${esc(path)}</code></li>`).join("")}</ul>` : "<p>None found.</p>"}
    <h4>Unavailable runtimes on this computer</h4>
    <p>${d.runtimes.some((r) => !r.available) ? esc(d.runtimes.filter((r) => !r.available).map((r) => r.name).join(", ")) : "No missing runtimes found."}</p>
    <h4>Missing packages used by the scripts</h4>
    ${missing.length ? `<ul class="original-findings">${missing.map(([lang, names]) => `<li><b>${esc(lang)}</b> ${esc(names.join(", "))}</li>`).join("")}</ul>` : "<p>No missing packages found.</p>"}
    <h4>Static hazards</h4>
    ${d.hazards.length ? `<ul class="original-findings">${d.hazards.map((h) => `<li><code>${esc(h.rule)}</code> ${h.file ? `<code>${esc(h.file)}${h.line ? `:${h.line}` : ""}</code> ` : ""}${esc(h.message)}${h.suggestion ? `<div class="hint">${esc(h.suggestion)}</div>` : ""}</li>`).join("")}</ul>` : "<p>None detected.</p>"}
    <h4>Suggested blockers</h4>
    ${d.suggested_blockers.length ? blockersHtml(d.suggested_blockers) : "<p>None detected.</p>"}
  </div>`;
}

function patchDetails(p: RepairPatch) {
  return `<p><code>${esc(p.target_file)}</code> · ${esc(p.category.replaceAll("_", " "))} · ${p.output_changing ? "May change outputs" : "Compatibility repair"}</p>
    <p>${esc(p.rationale)}</p>
    ${p.edits.map((e) => `<p class="small">Lines ${e.start_line}–${e.end_line}</p><pre class="code-view"><code>${
      esc([...e.expected_lines.map((line) => `- ${line}`), ...e.replacement_lines.map((line) => `+ ${line}`)].join("\n"))
    }</code></pre>`).join("")}`;
}

function patchHtml(p: RepairPatch, disabled: string) {
  return `<details class="original-repair">
    <summary><b>${esc(p.id)}</b> <code>${esc(p.target_file)}</code> <span class="badge">${esc(p.status)}</span></summary>
    ${patchDetails(p)}
    ${p.attested_by ? `<p class="small">Reviewed by ${esc(p.attested_by)} · ${esc(when(p.attested_at))}</p>` : ""}
    <div class="actions">${p.status === "proposed" ? `<button data-repair="${esc(p.id)}" data-action="approve" ${disabled || !p.composed_plan_fingerprint ? "disabled" : ""}>Approve</button>` : ""}
      <button data-repair="${esc(p.id)}" data-action="reject" ${disabled}>${p.status === "approved" ? "Withdraw approval" : "Reject"}</button></div>
    ${p.status === "proposed" && !p.composed_plan_fingerprint ? `<p class="hint">This proposal no longer applies to the current file and approved repairs.</p>` : ""}
  </details>`;
}
