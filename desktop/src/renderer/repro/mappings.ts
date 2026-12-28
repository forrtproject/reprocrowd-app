// Computational check, step 5. Keep reported values out of the editor and preserve advanced selectors on the server.
import { ApiError } from "../api";
import { PURE_AI_VOIDING_LABEL } from "../pure-ai-guard";
import type { ExtractionMapping, Job, OriginalCodeSpec, ReversedContrast, Target as FrozenTarget } from "../types";
import { $, confirmDialog, esc, panel, showError, tip } from "../util";
import type { OriginalCodeStep } from "./script";
import type { StageHost, Step } from "./wizard";

const formats = {
  csv_cell: "CSV cell", tsv_cell: "TSV cell", json_pointer: "JSON pointer",
  csv_table: "Whole CSV table", tsv_table: "Whole TSV table", figure_file: "Figure file",
};
type Target = Pick<FrozenTarget, "id" | "type" | "description"> & { incompatible: boolean };
type MappingReview = {
  spec?: OriginalCodeSpec;
  spec_sha256?: string;
  target_set_sha256?: string;
  targets: Target[];
};
type Snapshot = { expected_spec_sha256: string; expected_target_set_sha256: string };
type Format = keyof typeof formats;
const choices = (t: Target): Format[] => t.type === "figure" ? ["figure_file"] :
  t.type === "table" ? ["csv_table", "tsv_table"] : ["csv_cell", "tsv_cell", "json_pointer"];

function simple(t: Target, m: ExtractionMapping) {
  if (m.reversed_contrast || m.undirected_difference || !choices(t).includes(m.kind as Format)) return false;
  const s = m.selector;
  if (m.kind.endsWith("_cell")) return Object.keys(s).length === 2 &&
    [s.row, s.col].every(v => typeof v === "string" || Number.isSafeInteger(v));
  if (m.kind === "json_pointer") return Object.keys(s).length === 1 && typeof s.pointer === "string";
  return !Object.keys(s).length;
}

function address(axis: "row" | "col", value: unknown) {
  return `<div class="map-pair"><label>${axis === "row" ? "Row" : "Column"} by
    <select name="${axis}Mode"><option value="label">Exact label</option>
      <option value="index" ${typeof value === "number" ? "selected" : ""}>Index (from 0)</option></select></label>
    <label>${axis === "row" ? "Row" : "Column"} value<input name="${axis}" required value="${esc(value)}"></label></div>`;
}

// Compound selectors nest sources inside outcomes, conditions, operands, terms and cell parts.
export function additionalFiles(m: ExtractionMapping) {
  const files = new Set<string>();
  function visit(value: unknown) {
    if (!value || typeof value !== "object") return;
    if ("artifact_relpath" in value && typeof value.artifact_relpath === "string") files.add(value.artifact_relpath);
    if ("console" in value && value.console && typeof value.console === "object" &&
        !("artifact_relpath" in value.console)) files.add("stdout.log");
    Object.values(value).forEach(visit);
  }
  if (["table_cells", "categorical_predicate", "derived_value"].includes(m.kind)) visit(m.selector);
  files.delete(m.artifact_relpath);
  return [...files];
}

export function mappingLabel(m: ExtractionMapping) {
  if (m.kind === "derived_value") {
    switch (m.selector.aggregate) {
      case "min": return "Minimum";
      case "max": return "Maximum";
      case "count": return "Count of true conditions";
      default: return "Linear combination";
    }
  }
  return formats[m.kind as Format] ?? m.kind;
}

function location(m: ExtractionMapping) {
  const { row, col, pointer } = m.selector;
  const direction = (rev: ReversedContrast) =>
    `Reversed ${esc(rev.statistic)} · Code “${esc(rev.code_label)}”, paper “${esc(rev.paper_wording)}”`;
  const notes = m.reversed_contrast ? [direction(m.reversed_contrast)] : [];
  if (m.undirected_difference) notes.push(`Compare magnitudes · Paper “${esc(m.undirected_difference.paper_wording)}”`);
  if (m.kind === "table_cells") {
    const unchecked = m.selector.not_checked as { row: number; col: number; reason: string }[] | undefined;
    unchecked?.forEach(({ row, col, reason }) => {
      const r = row + (m.selector.omit_header ? 2 : 1), c = col + (m.selector.omit_row_labels ? 2 : 1);
      notes.push(`Paper row ${r}, column ${c} · Not checked · ${esc(reason)}`);
    });
    const cells = m.selector.cells as ({ reversed_contrast?: ReversedContrast } | null)[][];
    cells.forEach((line, i) => line.forEach((cell, j) => {
      if (!cell?.reversed_contrast) return;
      const r = i + (m.selector.omit_header ? 2 : 1), c = j + (m.selector.omit_row_labels ? 2 : 1);
      notes.push(`Paper row ${r}, column ${c} · ${direction(cell.reversed_contrast)}`);
    }));
  }
  const files = additionalFiles(m);
  if (files.length) notes.push(`Also reads ${files.map(esc).join(", ")}`);
  const at = row !== undefined && col !== undefined ? ` · row ${JSON.stringify(row)}, column ${JSON.stringify(col)}` :
    pointer !== undefined ? ` · ${pointer || "(root)"}` : "";
  return `<code>${esc(m.entrypoint)} → ${esc(m.artifact_relpath)}</code> · ${esc(mappingLabel(m))}${esc(at)}
    ${notes.length ? " · " + notes.join(" · ") : ""}
    ${m.unit ? " · " + esc(m.unit) : ""}${m.confirmed_by ? " · Confirmed by " + esc(m.confirmed_by) : ""}`;
}

export class LookupMappingsStep implements Step {
  title = "Lookup mappings";
  private review: MappingReview = { targets: [] };
  private artifacts = new Map<string, string[]>();
  private hasRun = false;

  constructor(private w: StageHost, private setup: OriginalCodeStep) {}

  async load() {
    const [review, jobs] = await Promise.all([
      this.w.pkg.get<MappingReview>("/original-code/mappings"),
      this.w.pkg.get<Job[]>("/jobs"),
    ]);
    this.review = review;
    const run = jobs.filter(j => j.type === "run").at(-1);
    this.hasRun = !!run;
    const steps = run?.result?.type === "run" ? run.result.entrypoints : [];
    this.artifacts = new Map(steps?.map(e => [e.id, Object.keys(e.artifacts)]));
  }

  draw(body: HTMLElement) {
    const { targets, spec, spec_sha256, target_set_sha256 } = this.review;
    const reason = this.setup.hasDraft ? "Save the unsaved configuration in step 4 before changing mappings." :
      !spec?.entrypoints.some(e => e.enabled) ? "Scan the inputs and save at least one enabled script in step 4." :
      !targets.length || !target_set_sha256 ? "Add targets in step 2 and freeze them in step 4." : "";
    if (reason || !spec || !spec_sha256 || !target_set_sha256) {
      body.innerHTML = `<section class="card"><h3>Where each result is written ${tip("Choose where each script writes its result. Reported values are hidden during mapping. The run checks the selections against fresh outputs. Unmapped targets remain unverified.")}</h3><p>${reason}</p>
        <button class="primary">Go to original code</button></section>`;
      $("button", body).onclick = () => this.w.go(3);
      return;
    }
    const snapshot = { expected_spec_sha256: spec_sha256, expected_target_set_sha256: target_set_sha256 };
    const mappings = new Map(spec.mappings.map(m => [m.target_id, m]));
    const enabled = new Set(spec.entrypoints.filter(e => e.enabled).map(e => e.id));
    let ready = 0;
    const rows = targets.map((t, i) => {
      const m = mappings.get(t.id);
      const warning = !m ? "Unmapped" : t.incompatible ? "Incompatible output" : !enabled.has(m.entrypoint) ? "Script disabled" :
        m.specification_status === "different" ? "Different specification" : "";
      if (!warning) ready++;
      return `<div class="map-row"><div>
        <div class="card-head"><b>${esc(t.id)}</b><span class="muted small">${esc(t.type)}</span>
        <span class="badge ${warning ? "warn-badge" : "ok-badge"}">${warning || "Ready to run"}</span></div>
        ${esc(t.description)}${m ? `<div class="small muted">${location(m)}</div>` : ""}
        ${m?.uses_shipped_intermediate ? '<div class="small muted">Starts from the authors’ processed data</div>' : ""}
        </div><div class="actions"><button data-map="${i}">${!m ? "Map output" : t.incompatible ? "Remap" : simple(t, m) ? "Edit" : "Review"}</button>
        ${m ? `<button data-remove="${i}">Remove</button>` : ""}</div></div>`;
    });
    body.innerHTML = `<section class="card"><div class="card-head"><h3>Lookup mappings</h3>
      <b>${ready} of ${targets.length} ready to run</b></div>
      ${rows.join("")}</section>`;
    body.querySelectorAll<HTMLButtonElement>("[data-map]").forEach(b => {
      const t = targets[Number(b.dataset.map)];
      b.onclick = async () => {
        if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.mappingEdit))) return;
        this.edit(t, mappings.get(t.id), snapshot);
      };
    });
    body.querySelectorAll<HTMLButtonElement>("[data-remove]").forEach(b => {
      const t = targets[Number(b.dataset.remove)];
      b.onclick = async () => {
        if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.mappingEdit))) return;
        if (await confirmDialog("Remove mapping?", `Keep ${esc(t.id)} and clear its output selection and confirmation?`, "Remove", true)) {
          await this.w.busy("mapping", "Removing mapping", () => this.save(t, snapshot, null));
        }
      };
    });
  }

  private save(t: Target, snapshot: Snapshot, mapping: unknown) {
    return this.w.pkg.put("/original-code/mappings/" + encodeURIComponent(t.id), { ...snapshot, mapping });
  }

  private edit(t: Target, m: ExtractionMapping | undefined, snapshot: Snapshot) {
    const advanced = m && !t.incompatible && !simple(t, m);
    const steps = this.review.spec!.entrypoints.filter(e => e.enabled);
    const seen = this.hasRun || m?.outputs_seen;
    const dlg = panel("dlg-mapping", `<h3>${advanced ? "Review mapping" : "Map output"} · ${esc(t.id)}</h3>
      <p>${esc(t.description)}</p>
      ${t.incompatible && m ? `<p class="warn">${m.kind === "categorical_predicate" && t.type === "categorical"
        ? "The saved predicate can give an answer its output doesn't establish: its labels aren't among the target's answers, or it uses two labels for a target with more than two."
        : `The saved ${esc(m.kind)} selector cannot produce this ${esc(t.type)} target.`}
        Saving replaces the selector. You can also edit it in step 4.</p>` : ""}
      <form>${advanced ? `<div>${location(m)}</div><pre>${esc(JSON.stringify(m.selector, null, 2))}</pre>
        <p class="hint">Edit this advanced selector in step 4. Confirmation keeps it unchanged.</p>` : `
      <label>Script that produces the output<select name="entrypoint" required>
        ${steps.length > 1 || (m && !steps.some(e => e.id === m.entrypoint)) ? '<option value="">Choose script…</option>' : ""}
        ${steps.map(e => `<option value="${esc(e.id)}" ${e.id === m?.entrypoint ? "selected" : ""}>${esc(e.id)} · ${esc(e.path)}</option>`).join("")}
      </select></label>
      <label>Output path relative to the workspace<input name="path" required list="map-files" placeholder="results/estimates.csv" value="${esc(m?.artifact_relpath)}"></label>
      <datalist id="map-files"></datalist>
      <div class="map-pair"><label>Read from<select name="kind">${choices(t).map(k =>
        `<option value="${k}" ${k === m?.kind ? "selected" : ""}>${formats[k]}</option>`).join("")}</select></label>
        ${t.type === "number" ? `<label>Output unit<select name="unit"><option value="">As written</option>
          <option ${m?.unit === "%" ? "selected" : ""}>%</option><option ${m?.unit === "proportion" ? "selected" : ""}>proportion</option></select></label>` : ""}</div>
      <fieldset id="map-cell">${address("row", m?.selector.row)}${address("col", m?.selector.col)}
        <div class="hint">Labels come from the first column and header. Indices count every row and column, starting at 0.</div></fieldset>
      <fieldset id="map-json"><label>JSON pointer (blank selects the root)<input name="pointer" pattern="/.*" placeholder="/model/estimate" value="${esc(m?.selector.pointer)}"></label></fieldset>
      <label class="inline"><input name="seen" type="checkbox" ${seen ? "checked disabled" : ""}> Outputs or reported values were visible${this.hasRun ? " (code already run)" : ""}</label>`}
      ${m?.author === "llm" ? "<b>Proposed by a model</b>" : ""}
      ${m?.uses_shipped_intermediate ? "<b>Starts from the authors’ processed data</b>" : ""}
      ${m?.specification_status === "different" ? `<b>Different specification · ${esc(m.specification_note)}</b>` : ""}
      <label title="Confirming each mapping is optional: you can review the overall verdict once, after the run. Confirming a mapping requires a new run.">Confirm this selection with your name${advanced ? "" : " (optional)"}<input name="reviewer" autocomplete="off" ${advanced ? "required" : ""}></label>
      ${m?.confirmed_by && !advanced ? `<div class="hint">Saving clears the previous confirmation.</div>` : ""}
      <menu><button type="button">Cancel</button><button class="primary" type="submit">${advanced ? "Confirm" : "Save mapping"}</button></menu></form>`);
    const form = $("form", dlg) as HTMLFormElement;
    const field = (name: string) => form.elements.namedItem(name) as HTMLInputElement;
    $("button", form).onclick = () => dlg.close();
    if (!advanced) {
      const refresh = () => {
        const kind = field("kind").value;
        for (const [id, visible] of [["cell", kind.endsWith("_cell")], ["json", kind === "json_pointer"]] as const) {
          const group = $<HTMLFieldSetElement>("#map-" + id, dlg);
          group.hidden = group.disabled = !visible;
        }
        for (const axis of ["row", "col"]) field(axis).pattern = field(axis + "Mode").value === "index" ? "[0-9]+" : ".+";
        $("#map-files", dlg).innerHTML = (this.artifacts.get(field("entrypoint").value) ?? []).map(p => `<option value="${esc(p)}"></option>`).join("");
      };
      form.onchange = refresh;
      refresh();
    }
    form.onsubmit = async event => {
      event.preventDefault();
      const submit = $<HTMLButtonElement>("button.primary", form);
      if (submit.disabled) return;
      submit.disabled = true;
      try {
        const reviewer = field("reviewer").value.trim();
        const axis = (key: string) => {
          const raw = field(key).value;
          if (field(key + "Mode").value === "label") return raw;
          if (!Number.isSafeInteger(Number(raw))) throw new Error("The index is too large.");
          return Number(raw);
        };
        if (advanced) await this.save(t, snapshot, { reviewer });
        else {
          const kind = field("kind").value;
          await this.save(t, snapshot, {
            ...m, target_id: t.id, entrypoint: field("entrypoint").value, artifact_relpath: field("path").value, kind,
            selector: kind.endsWith("_cell") ? { row: axis("row"), col: axis("col") } :
              kind === "json_pointer" ? { pointer: field("pointer").value } : {},
            unit: t.type === "number" ? field("unit").value || null : m?.unit,
            outputs_seen: field("seen").checked, confirmed_by: reviewer || null, confirmed_at: null,
            mapping_fingerprint: null, target_freeze_sha256: null,
          });
        }
        dlg.close();
        this.w.setStatus("Mapping saved for " + t.id);
        await this.w.render();
        this.w.changed();
      } catch (err) {
        submit.disabled = false;
        if (err instanceof ApiError && err.code === "mapping_stale") {
          dlg.close();
          await this.w.render();
        }
        showError("Saving mapping", err);
      }
    };
  }
}
