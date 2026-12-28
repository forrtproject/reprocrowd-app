// Steps 2 and 3: targets (results to reproduce) and actions (the analysis plan). Both are curated lists in the
// backend: items added by hand, plus LLM runs whose entries keep the LLM's version and store the user's changes on
// top (restorable). Three views: the list, one line per item that unfolds to its sentence in the paper; the paper with
// each item as a card next to its passage (marking sentences there leads to new items); and a table of all fields.
import { bindRecipe, loadRecipes, recipePicker, type Recipe } from "./recipes";
import { ApiError, CLI_LABELS, cliModel, cliOf, modelCompatible, host, LlmModel, LlmModels, profileModelOption } from "../api";
import { refText } from "../doc";
import { PURE_AI_VOIDING_LABEL } from "../pure-ai-guard";
import { COMPARATORS, type Action, type CurationFile, type Document, type ExtractionSnapshotSummary, type Item, type LlmEntry, type LlmProfile, type LlmRun, type MainClaim, type MainClaims, type PromptPreview, type Resource, type Shown, type SameResults, type SettingLabel, type StepSetting, type StepSettings, type Target, type TargetBundle, type TargetsFile, type UpstreamSnapshotStatus, type VerbatimFinding } from "../types";
import { choose, commandLine, confirmDialog, esc, list, panel, modelLabel, seconds, showError, showPrompt, tip, trunc, vettingHtml, when } from "../util";
import { ACTION_PRESETS, Preset, ScopeTree, TARGET_PRESETS } from "./scope";
import { AlignedItem, AlignedView } from "./aligned";
import { findingPaths, findingTitle, roleBadge, sharedLevels } from "./findings";
import { printedOf } from "./passages";
import { alsoHtml, decisionOf, parseKeys, sameResultsHtml } from "./same-results";
import { claimFlags, claimItems, mainClaimsHtml, passagesText, readClaim, type ClaimForm } from "./main-claims";
import { noFilter } from "./filter";
import { flagsOf, formBody, formProblem, settingsHtml, type SettingForm, type Settled } from "./step-settings";
import type { CurationView } from "../state";
import type { StageHost, Step } from "./wizard";

type Kind = "targets" | "actions";
const NOUN = { targets: "target", actions: "step" } as const;
const KINDS: Record<Kind, string[]> = { targets: ["claim", "number", "categorical", "table", "figure"], actions: ["analysis", "transform"] };

interface Row {
  value: Item;
  manual: boolean;
  entry?: LlmEntry<Item>;
  run?: LlmRun<Item>;
}

const valueOf = (e: LlmEntry<Item>) => ({ ...e.base, ...(e.edit ?? {}) }) as Item;

export interface UpstreamBanner {
  sourcePackage: string;
  number: number;
  targetCount: number;
  shaShort: string;
  hasApplied: boolean;
  appliedNumber: number | null;
  hasPersonEdits: boolean;
}

/** Pure helper deciding whether to show the upstream paper-extraction snapshot banner on track Targets. */
export function upstreamBannerState(status: UpstreamSnapshotStatus | null | undefined): UpstreamBanner | null {
  if (!status || !status.newer_available || !status.latest_snapshot || !status.paper_extraction_package) return null;
  const s = status.latest_snapshot;
  return {
    sourcePackage: status.paper_extraction_package,
    number: s.number,
    targetCount: s.target_count,
    shaShort: s.sha256.replace(/^sha256:/, "").slice(0, 8),
    hasApplied: !!status.applied,
    appliedNumber: status.applied?.snapshot_number ?? null,
    hasPersonEdits: s.has_person_edits,
  };
}

/** How many items a long list starts with; 0 when it is short enough to show whole. */
export const listCut = (n: number) => (n > 16 ? 12 : 0);

/** A target's description without the words of the heading it stands under. */
export function underHeading(description: string, heading: string): string {
  if (!heading || !description.toLowerCase().startsWith(`${heading.toLowerCase()}, `)) return description;
  const rest = description.slice(heading.length + 2).trim();
  return rest ? rest[0].toUpperCase() + rest.slice(1) : description;
}

export class CurationStep implements Step {
  title: string;
  private file?: CurationFile<Item>;
  /** Every item as the backend applies it (LLM edits merged and normalized: printed precision, comparator), by id. */
  private effective = new Map<string, Item>();
  private verbatim: VerbatimFinding[] = [];
  private verbatimUnavailable = false;
  /** Which of the targets' numbers report the same result (targets only). */
  private same?: SameResults;
  private sameOpen = false;
  /** The paper's main claims (targets only), and whether their list is unfolded. */
  private claims?: MainClaims;
  private claimsOpen = false;
  /** How well the paper specifies the steps (plan only), and how its list is shown. */
  private settings?: StepSettings;
  private settingsOpen = false;
  private settingsOnly: SettingLabel | null = null;
  private settingsTop = 0;
  private inputs: Resource[] = [];
  private targets: Target[] = [];
  private profiles: LlmProfile[] = [];
  private doc?: Document;
  /** Passages marked in the reader view (sentence, figure and table ids), for the next new item or LLM run. */
  private marked = new Set<string>();
  /** The reader view's active card, kept across redraws so an edit doesn't lose your place. */
  private activeCard: string | null = null;
  /** What the reader view hides, by kind and use. */
  private filter = noFilter();
  /** The gaps opened in the focused view. */
  private gaps = new Set<string>();
  /** The items unfolded in the list. */
  private unfolded = new Set<string>();
  /** Whether a long list shows every item. */
  private showAll = false;
  private headSize?: ResizeObserver;
  private view?: AlignedView;

  constructor(private w: StageHost, private kind: Kind) {
    this.title = kind === "targets" ? "Targets" : "Analysis plan";
  }

  private recipes: Recipe[] = [];
  private snapshots: ExtractionSnapshotSummary[] = [];
  private upstream: UpstreamSnapshotStatus | null = null;
  private snapNotice = "";

  async load() {
    this.recipes = await loadRecipes().catch((e) => {
      showError("Loading recipes", e);
      return [];
    });
    const [, inputs, targets, snapshots, upstream] = await Promise.all([
      this.refresh(),
      this.kind === "actions" ? this.w.pkg.get<Resource[]>("/inputs") : Promise.resolve([]),
      this.kind === "actions" ? this.w.pkg.get<{ item: Target }[]>("/targets").then((v) => v.map((x) => x.item)) : Promise.resolve([]),
      this.kind === "targets" && this.w.extractionOnly ? this.w.pkg.listSnapshots().catch((e) => {
        showError("Loading extraction snapshots", e);
        return [];
      }) : Promise.resolve([]),
      this.kind === "targets" && !this.w.extractionOnly ? this.w.pkg.upstreamExtraction().catch((e) => {
        showError("Checking paper extraction snapshot", e);
        return null;
      }) : Promise.resolve(null),
    ]);
    this.inputs = inputs;
    this.targets = targets;
    this.snapshots = snapshots;
    this.upstream = upstream;
    this.doc = await this.w.app.loadDoc(this.w.app.jats()).catch(() => undefined);
    if (!this.profiles.length) this.profiles = await host.service<LlmProfile[]>("/v1/llm-profiles").catch(() => []);
  }

  /** The raw file (runs, entries, edit overlays) and the canonical effective items, disabled ones included. */
  private async refresh() {
    const P = `/${this.kind}`;
    const [file, items, verbatim, same, claims, settings] = await Promise.all([
      this.w.pkg.get<CurationFile<Item>>(P, { view: "raw" }), this.w.pkg.get<{ item: Item }[]>(P, { include_disabled: true }),
      this.w.pkg.get<VerbatimFinding[]>(`${P}/verbatim`).catch((e) => {
        showError("Checking for copied wording", e);
        return undefined;
      }),
      this.kind === "targets" ? this.w.pkg.get<SameResults>("/same-results").catch((e) => void showError("Reading which numbers report the same result", e)) : undefined,
      this.kind === "targets" ? this.w.pkg.get<MainClaims>("/main-claims").catch((e) => void showError("Reading the main claims", e)) : undefined,
      this.kind === "actions" && !this.w.originalCode ? this.w.pkg.get<StepSettings>("/step-settings").catch((e) => void showError("Reading how well the paper specifies the steps", e)) : undefined,
    ]);
    this.same = same ?? undefined;
    this.claims = claims ?? undefined;
    this.settings = settings ?? undefined;
    this.file = file;
    this.verbatim = verbatim ?? [];
    this.verbatimUnavailable = verbatim === undefined;
    this.effective = new Map(items.map((x) => [x.item.id, x.item]));
  }

  private get state() {
    return this.w.app.state;
  }

  // ---------- table ----------

  private head(): string[] {
    return this.kind === "targets" ? ["Type", "Description / source text", "Expected", "Cmp", "dp", "Unit", "Refs"] : ["Kind", "Summary / source text", "Inputs", "Produces", "Refs"];
  }

  private cells(v: Item, dis: boolean): string[] {
    const d = dis ? "disabled" : "";
    const refs = `<span class="badge" title="${esc(v.refs.map((r) => `${r.extraction}:${r.id}`).join("\n") || (v.unreferenced ? `unreferenced: ${v.note ?? ""}` : ""))}">${v.refs.length || (v.unreferenced ? "none" : 0)}</span>`;
    const main = v.refs.filter((r) => r.extraction === this.w.app.jats());
    const text = refText(this.doc, main.map((r) => r.id));
    const other = v.refs.length - main.length;
    const source = (text ? `<div class="source">“${esc(trunc(text, 240))}”</div>` : "") + (other ? `<div class="small muted">${other} reference${other > 1 ? "s" : ""} to another text</div>` : "");
    if (this.kind === "targets") {
      const t = v as Target;
      const options = t.type === "categorical" ? `<input data-f="options" value="${esc(this.fieldValue(t, "options"))}" size="8" placeholder="possible answers" title="${esc(OPTIONS_HINT)}" ${d} />` : "";
      const exp = t.type === "table" ? `<button type="button" data-act="rows" title="Edit the table's rows" ${d}>${tableSize(t)} table…</button>` : t.type === "figure" ? `<span class="muted">figure</span>` : `<input data-f="expected" value="${esc(this.fieldValue(t, "expected"))}" size="8" ${d} />${options}`;
      const num = t.type === "number";
      return [
        `<select data-f="type" ${d}>${["number", "categorical", "table", "figure"].map((x) => `<option ${x === t.type ? "selected" : ""}>${x}</option>`).join("")}</select>`,
        `<textarea data-f="description" rows="2" ${d}>${esc(t.description)}</textarea>${source}`,
        exp,
        num ? `<select data-f="comparator" ${d}>${COMPARATORS.map((c) => `<option ${(t.comparator ?? "=") === c ? "selected" : ""}>${c}</option>`).join("")}</select>` : "",
        num ? `<input data-f="decimals" value="${t.decimals ?? ""}" size="2" title="decimals as reported" ${d} ${t.printed ? "readonly" : ""} />` : "",
        num ? `<input data-f="unit" value="${esc(t.unit ?? "")}" size="4" ${d} />` : "",
        refs,
      ];
    }
    const a = v as Action;
    return [
      `<select data-f="kind" ${d}>${["analysis", "transform"].map((k) => `<option ${a.kind === k ? "selected" : ""}>${k}</option>`).join("")}</select>`,
      `<textarea data-f="summary" rows="2" ${d}>${esc(a.summary)}</textarea>${source}`,
      `<input data-f="inputs" value="${esc(a.inputs.join(", "))}" list="rp-input-names" ${d} title="input resource names, comma-separated" />`,
      `<input data-f="produces" value="${esc(a.produces.join(", "))}" size="10" ${d} title="target ids, comma-separated" />`,
      refs,
    ];
  }

  /** What a field's control shows for an item. */
  private fieldValue(v: Item, field: string): string {
    if (this.kind === "targets") {
      const t = v as Target;
      if (field === "expected") return Array.isArray(t.expected) ? "" : String(t.printed ?? t.expected ?? "");
      if (field === "comparator") return t.comparator ?? "=";
      if (field === "decimals") return t.decimals === null || t.decimals === undefined ? "" : String(t.decimals);
      if (field === "unit") return t.unit ?? "";
      if (field === "options") return (t.options ?? []).join(" | ");
    }
    const x = (v as unknown as Record<string, unknown>)[field];
    return Array.isArray(x) ? x.join(", ") : String(x ?? "");
  }

  /** Show the canonical item `v` in the controls of a row or the edit dialog, after a change was saved. A field the
   * user has typed into since (it no longer shows `before`, or for the saved field what was sent) keeps its text. */
  private syncControls(box: HTMLElement, v: Item, before: Item, saved: { el: HTMLElement; raw: string }) {
    box.querySelectorAll<HTMLInputElement>("[data-f]").forEach((el) => {
      const field = el.dataset.f!;
      const untouched = el === saved.el ? el.value.trim() === saved.raw : el.value === this.fieldValue(before, field);
      if (el === document.activeElement && !untouched) return;
      el.value = this.fieldValue(v, field);
      if (field === "decimals") el.readOnly = !!(v as Target).printed;
    });
  }

  private parse(field: string, raw: string, v: Item): unknown {
    if (this.kind === "targets") {
      const t = v as Target;
      if (field === "expected") return raw === "" ? null : raw;
      if (field === "decimals") return raw === "" ? null : Math.max(0, parseInt(raw, 10) || 0);
      if (field === "comparator") return raw === "=" ? null : raw;
      if (field === "unit") return raw || null;
      if (field === "options") return parseOptions(raw);
      return raw;
    }
    return ["inputs", "produces"].includes(field) ? list(raw) : raw;
  }

  /** The patch for one edited field. A categorical target's answer changes in its options too, so a reworded answer
   * stays one of them (the backend refuses an expected value that isn't among the options). */
  private fieldPatch(field: string, raw: string, v: Item): Record<string, unknown> {
    const value = this.parse(field, raw, v);
    const patch: Record<string, unknown> = { [field]: value };
    const t = v as Target;
    if (this.kind === "targets" && field === "expected" && t.type === "categorical" && t.options?.length && typeof value === "string") {
      const key = (x: unknown) => String(x ?? "").toLowerCase().split(/\s+/).filter(Boolean).join(" ");
      if (!t.options.some((o) => key(o) === key(value))) patch.options = t.options.map((o) => (key(o) === key(t.expected) ? value : o));
    }
    return patch;
  }

  private rows(): { manual: Row[]; runs: { run: LlmRun<Item>; rows: Row[] }[] } {
    const f = this.file!;
    return {
      manual: f.manual.map((value) => ({ value: this.effective.get(value.id) ?? value, manual: true })),
      runs: f.llm_runs.map((run) => ({ run, rows: run.entries.map((entry) => ({ value: this.effective.get(entry.base.id) ?? valueOf(entry), manual: false, entry, run })) })),
    };
  }

  /** The findings each target is shown in (targets of a nested recipe); empty for steps. */
  private findings(): Map<string, TargetBundle[]> {
    if (this.kind !== "targets") return new Map();
    return findingPaths(this.allRows().map((r) => r.value as Target), (this.file as TargetsFile).bundles ?? []);
  }

  /** Table rows, with a heading row above the first target of each finding. */
  private rowsHtml(rows: Row[], ncol: number, findings: Map<string, TargetBundle[]>): string {
    let before: string[] = [];
    const list = this.state.curationView[this.kind] === "list";
    const uses = new Map<string, number>();
    for (const r of rows) for (const b of findings.get(r.value.id) ?? []) uses.set(b.id, (uses.get(b.id) ?? 0) + 1);
    return rows.map((r) => {
      // In the list a heading is worth its line only when it has several items under it.
      const path = (findings.get(r.value.id) ?? []).filter((b) => !list || uses.get(b.id)! > 1);
      const ids = path.map((b) => b.id);
      const shared = sharedLevels(before, ids);
      before = ids;
      return path.slice(shared).map((b, k) => `<tr class="rp-finding"><td></td><td colspan="${ncol - 1}" style="--level:${shared + k}">${findingTitle(b)}</td></tr>`).join("") + (list ? this.listRowHtml(r, path.at(-1)?.description) : this.rowHtml(r));
    }).join("");
  }

  private idCell(r: Row) {
    const why = leftOutReason(r);
    return `<b>${esc(r.value.id)}</b>${this.kind === "targets" && (r.value as Target).role ? `<br>${roleBadge(r.value as Target)}` : ""}${r.entry?.edit ? `<br><span class="badge edited" title="Changed from the LLM's extraction">edited</span>` : ""}${why ? `<br><span class="muted small" title="Why it is left out (shown in the report under “What was not checked”)">${esc(trunc(why, 60))}</span>` : ""}${this.verbatim.some((f) => f.item === r.value.id) ? '<br><span class="warn-inline small">Copied wording</span>' : ""}`;
  }

  /** The body that leaves an item out or uses it again; for a target, asks why it is left out. Null: cancelled. */
  private async togglePatch(use: boolean, id: string): Promise<Record<string, unknown> | null> {
    if (use || this.kind !== "targets") return { disabled: !use };
    const reason = await askReason(`Leave out ${id}`, `<b>${esc(id)}</b> stays in the package but is not checked. The report lists it under “What was not checked”, with the reason you give.`);
    return reason === null ? null : { disabled: true, disabled_reason: reason };
  }

  private rowActions(r: Row) {
    if (r.manual) return `<button data-act="remove" title="Delete">✕</button>`;
    return r.entry?.edit ? `<button data-act="restore" title="Restore the LLM's version">↺ Restore</button>` : "";
  }

  private rowHtml(r: Row): string {
    const off = !!(r.entry?.disabled || r.run?.disabled);
    const use = r.manual ? `<span class="muted" title="Added by hand (delete it to drop it)">●</span>` : `<input type="checkbox" data-act="toggle" ${r.entry?.disabled ? "" : "checked"} ${r.run?.disabled ? "disabled" : ""} title="Use this ${NOUN[this.kind]}" />`;
    return `<tr data-id="${esc(r.value.id)}" class="${r.manual ? "" : "rp-nested"} ${off ? "rp-disabled" : ""}">
      <td>${use}</td><td class="rp-id">${this.idCell(r)}</td>${this.cells(r.value, off).map((c) => `<td>${c}</td>`).join("")}
      <td class="nowrap rp-row-actions">${this.rowActions(r)}</td></tr>`;
  }

  /** What the paper reports for a target, as text. */
  private expectedText(t: Target): string {
    if (t.type === "table") return `${tableSize(t)} table`;
    if (t.type === "figure") return "figure";
    if (t.expected === null || t.expected === undefined || t.expected === "") return `<span class="warn-inline">no value</span>`;
    return `${esc(t.comparator && t.comparator !== "=" ? `${t.comparator} ` : "")}${esc(t.printed ?? t.expected)}${t.unit ? ` ${esc(t.unit)}` : ""}`;
  }

  /** The sentence an item comes from, with the reported value marked. */
  private sourceHtml(v: Item): string {
    const text = esc(refText(this.doc, v.refs.filter((r) => r.extraction === this.w.app.jats()).map((r) => r.id)));
    if (!text) return v.unreferenced ? `<p class="muted">Not in the paper's text${v.note ? `: ${esc(v.note)}` : ""}.</p>` : `<p class="muted">Not linked to a passage of the text.</p>`;
    const value = esc((v as Target).printed ?? "");
    const at = value ? text.indexOf(value) : -1;
    return `<blockquote class="li-source">${at < 0 ? text : `${text.slice(0, at)}<mark>${value}</mark>${text.slice(at + value.length)}`}</blockquote>`;
  }

  /** One line per item; pressing it shows where it comes from and what can be done with it. */
  private listRowHtml(r: Row, heading = ""): string {
    const v = r.value;
    const id = esc(v.id);
    const off = !!(r.entry?.disabled || r.run?.disabled);
    const open = this.unfolded.has(v.id);
    const isT = this.kind === "targets";
    const use = r.manual ? `<span class="muted" title="Added by hand (delete it to drop it)">●</span>` : `<input type="checkbox" data-act="toggle" ${r.entry?.disabled ? "" : "checked"} ${r.run?.disabled ? "disabled" : ""} aria-label="Use ${id}" title="Use this ${NOUN[this.kind]}" />`;
    const marks = [r.entry?.edit ? `<span class="tag" title="Changed from the LLM's version">edited</span>` : "", this.verbatim.some((f) => f.item === v.id) ? `<span class="tag need">copied wording</span>` : "",
      ...(isT ? claimFlags(this.claims, v.id) : flagsOf(this.settings, v.id)).map((f) => `<button type="button" class="badge al-flag" data-flag="${esc(f.key)}" data-act="${esc(f.act)}" title="${esc(f.hint)}">${esc(f.label)}</button>`)].join(" ");
    const a = v as Action;
    const last = isT ? `<td class="num">${this.expectedText(v as Target)}</td>` : `<td class="muted">${esc(a.produces.join(", "))}</td>`;
    const why = leftOutReason(r);
    const row = `<tr data-id="${id}" class="li-row ${off ? "rp-disabled" : ""}"><td>${use}</td><td class="rp-id">${id}</td>
      <td><button type="button" class="li-open" data-act="open" aria-expanded="${open}">${esc(isT ? underHeading((v as Target).description, heading) : a.summary)}</button>${marks ? ` ${marks}` : ""}${why ? `<div class="small muted">Left out: ${esc(why)}</div>` : ""}</td>${last}</tr>`;
    if (!open) return row;
    const uses = !isT && a.inputs.length ? `<p class="small muted">Reads ${esc(a.inputs.join(", "))}</p>` : "";
    return `${row}<tr class="li-more" data-id="${id}"><td></td><td></td><td colspan="2">${this.sourceHtml(v)}${isT ? alsoHtml(this.same, v.id) : uses}
      <div class="actions"><button type="button" data-act="edit">Edit</button>${v.refs.length ? `<button type="button" data-act="show">Show in the paper</button>` : ""}${r.manual ? `<button type="button" data-act="remove">Delete</button>` : r.entry?.edit ? `<button type="button" data-act="restore">Restore the LLM's version</button>` : ""}<span class="small muted">${r.manual ? "Added by hand" : `LLM ${esc(r.run!.id)}`}</span></div></td></tr>`;
  }

  /** A long list starts with its first items: the page goes on below it, and the rest is one press away. */
  private shorten(body: HTMLElement) {
    const items = [...body.querySelectorAll<HTMLElement>(".li-list tr.li-row")];
    const rest = listCut(items.length);
    const button = body.querySelector<HTMLButtonElement>(".li-all")!;
    if (!rest) return;
    const rows = [...body.querySelectorAll<HTMLElement>(".li-list tbody > tr")];
    // The headings right before the first hidden item go with it.
    let at = rows.indexOf(items[rest]);
    while (at > 0 && rows[at - 1].matches(".rp-finding, .rp-group")) at--;
    const apply = () => {
      rows.slice(at).forEach((row) => (row.hidden = !this.showAll));
      button.textContent = this.showAll ? `Show only the first ${rest}` : `Show all ${items.length} ${NOUN[this.kind]}s`;
    };
    button.hidden = false;
    button.addEventListener("click", () => { this.showAll = !this.showAll; apply(); });
    apply();
  }

  /** Show an item next to its passage. */
  private showInPaper(id: string) {
    this.state.curationView[this.kind] = "reader";
    this.w.app.save();
    this.activeCard = null;
    this.w.draw();
    this.view?.activate(id, { reveal: true });
  }

  private runSummary(run: LlmRun<Item>) {
    const off = run.entries.filter((e) => e.disabled).length;
    const edited = run.entries.filter((e) => e.edit).length;
    const scope = run.request.scope;
    const scopeText = !scope || (!scope.sections?.length && !scope.items?.length) ? "whole document" : [scope.sections?.length && `${scope.sections.length} ${scope.sections.length === 1 ? "section" : "sections"}`, scope.items?.length && `${scope.items.length} ${scope.items.length === 1 ? "item" : "items"}`].filter(Boolean).join(" + ");
    const by = run.request.shown && CHOSEN_BY[run.request.shown.selected_by];
    return `${esc(run.request.extraction ?? "")} (${by ? by.short : scopeText}) · ${esc(run.call.profile)} / ${esc(modelLabel(run.call.model, run.call.model_used))} · ${esc(when(run.call.started_at))} · ${seconds(run.call.duration_ms)} · ${run.entries.length} ${NOUN[this.kind]}${run.entries.length === 1 ? "" : "s"}${off ? `, ${off} not used` : ""}${edited ? `, ${edited} edited` : ""}${run.rejected?.length ? `, <span class="warn-inline">${run.rejected.length} rejected</span>` : ""}`;
  }

  draw(body: HTMLElement) {
    this.headSize?.disconnect(); // both set again by the reader view
    this.headSize = undefined;
    this.view?.destroy();
    this.view = undefined;
    if (!this.file) return;
    const { manual, runs } = this.rows();
    const findings = this.findings();
    const view = this.state.curationView[this.kind];
    const ncol = view === "list" ? 4 : this.head().length + 3;
    const generating = this.w.running.has(`llm-${this.kind}`);
    const enabled = manual.length + runs.reduce((n, g) => n + (g.run.disabled ? 0 : g.rows.filter((r) => !r.entry?.disabled).length), 0);
    let tbody = "";
    const groups = view === "table" || runs.length > 1 || (runs.length === 1 && manual.length > 0) || runs.some((g) => g.run.disabled);
    if (manual.length && groups) tbody += `<tr class="rp-group"><td colspan="${ncol}"><b>Added by hand</b> <span class="muted">${manual.length}</span></td></tr>`;
    tbody += this.rowsHtml(manual, ncol, findings);
    for (const g of runs) {
      const key = `${this.kind}:${g.run.id}`;
      const collapsed = this.state.collapsed.includes(key);
      if (groups) tbody += `<tr class="rp-group ${g.run.disabled ? "rp-disabled" : ""}" data-run="${esc(g.run.id)}"><td colspan="${ncol}"><div class="rp-group-head">
        <button data-act="collapse" class="twisty" title="${collapsed ? "Expand" : "Collapse"}">${collapsed ? "▸" : "▾"}</button>
        <b>LLM ${esc(g.run.id.replace(/^run(?=\d)/, "run "))}</b> <span class="muted small">${this.runSummary(g.run)}</span><span class="spacer"></span>
        <button data-act="details">Call details</button>
        <button data-act="run-toggle">${g.run.disabled ? "Use this run again" : "Don't use this run"}</button>
        <button data-act="run-delete" class="danger" title="Delete this LLM run and its items">Delete</button></div></td></tr>`;
      if (!collapsed || !groups) tbody += this.rowsHtml(g.rows, ncol, findings);
    }
    const sources = [this.w.app.jats()].filter(Boolean);
    const isT = this.kind === "targets";
    const snapBusy = this.w.running.has("snapshot");
    const exportBusy = this.w.running.has("export-ext");
    const applyBusy = this.w.running.has("apply-snapshot");
    const banner = isT && !this.w.extractionOnly ? upstreamBannerState(this.upstream) : null;
    const upstreamHtml = banner
      ? `<div class="upstream-banner" role="status">
          <span>Paper extraction snapshot <b>#${banner.number}</b> is available (${banner.targetCount} target${banner.targetCount === 1 ? "" : "s"}, <code>${esc(banner.shaShort)}</code>${banner.hasPersonEdits ? ", includes person edits" : ""}${banner.hasApplied ? `; currently on #${banner.appliedNumber}` : ""}).</span>
          <span class="spacer"></span>
          <button type="button" id="rp-apply-snapshot" class="primary"${applyBusy ? ` disabled aria-busy="true"` : ""}>${applyBusy ? "Applying…" : `Apply snapshot #${banner.number}`}</button>
        </div>`
      : "";
    const snapBarHtml = isT && this.w.extractionOnly
      ? `<div class="snapshot-bar">
          <button type="button" id="rp-take-snapshot" class="primary"${snapBusy ? ` disabled aria-busy="true"` : enabled ? "" : ` aria-disabled="true"`}>${snapBusy ? "Saving…" : "Take snapshot"}</button>
          <button type="button" id="rp-export-extraction"${exportBusy ? ` disabled aria-busy="true"` : enabled ? "" : ` aria-disabled="true"`}>${exportBusy ? "Exporting…" : "Export Extraction ZIP"}</button>
          <span class="small muted">${this.snapshots.length ? `${this.snapshots.length} snapshot${this.snapshots.length === 1 ? "" : "s"} saved (latest #${this.snapshots[this.snapshots.length - 1].number})` : "No snapshots yet"}</span>
          <span class="small warn-inline" id="rp-snap-notice" role="alert"${this.snapNotice ? "" : " hidden"}>${esc(this.snapNotice)}</span>
          ${this.snapshots.length ? `<details class="snapshot-list"><summary>Snapshots</summary><ul>${[...this.snapshots].reverse().map((s) =>
            `<li><b>#${s.number}</b> · ${s.target_count} target${s.target_count === 1 ? "" : "s"} · <code>${esc(s.sha256.replace(/^sha256:/, "").slice(0, 8))}</code> · ${s.has_person_edits ? "edited" : "AI only"} · ${esc(when(s.taken_at))}</li>`).join("")}</ul></details>` : ""}
        </div>`
      : "";
    body.innerHTML = `
    <div class="card ${view === "reader" ? "cur-reader" : ""}">
      ${upstreamHtml}
      ${snapBarHtml}
      <div class="card-head"><span class="muted" ${isT ? `title="Every extracted target is checked unless you untick it. Untick a target, or leave out a whole LLM run, to check a subset; give a reason if you can. The report states the scope by its headline and lists every target left out under “What was not checked”."` : ""}>${enabled} in use</span>
        <div class="seg" id="${this.kind}-view" role="group" aria-label="View">${([["list", "List", `One line per ${NOUN[this.kind]}; press it to see its sentence in the paper`], ["reader", "In the paper", `The paper, with each ${NOUN[this.kind]} next to its passage. Click sentences, figures or tables to mark them, then add a ${NOUN[this.kind]} from them. Prev/Next or the j and k keys go through the ${NOUN[this.kind]}s.`], ["table", "All fields", "Every field, editable, grouped by LLM run. Changes are stored on top of the LLM's version and can be restored."]] as const).map(([k, label, hint]) => `<button data-view="${k}" class="${view === k ? "on" : ""}" aria-pressed="${view === k}" title="${hint}">${label}</button>`).join("")}</div>
        ${view === "reader" ? `<div class="seg" id="${this.kind}-text" role="group" aria-label="How much of the paper to show">${([["full", "Full text", "The whole paper"], ["focused", "Focused", `Only the passages ${NOUN[this.kind]}s refer to, with a sentence of context on each side, under their headings`]] as const).map(([k, label, hint]) => `<button data-text="${k}" class="${this.state.readerText[this.kind] === k ? "on" : ""}" aria-pressed="${this.state.readerText[this.kind] === k}" title="${hint}">${label}</button>`).join("")}</div>` : ""}
        ${isT ? "" : tip(this.w.originalCode ? "Not used by the original-code verdict: the authors' scripts are configured in stage 4 and run in stage 6." : "Analysis steps from the paper, linked to the inputs and targets. Steps that load data and write results are added automatically when you create the master script.")}
        <span class="spacer"></span>
        <button id="${this.kind}-add">+ Add ${NOUN[this.kind]}…</button>
        <button id="${this.kind}-llm" class="${enabled ? "" : "primary "}llm-action" ${generating ? `aria-busy="true"` : ""} ${generating || !sources.length ? "disabled" : ""}>${generating ? "Generating…" : "Generate with LLM…"}</button>
        ${view === "reader" ? `<div class="al-legend" role="group" aria-label="Show or hide ${NOUN[this.kind]}s by kind"></div>` : ""}</div>
      <div data-curation-verbatim aria-live="polite">${verbatimNotice(this.verbatim, this.verbatimUnavailable)}</div>
      ${this.claims && (enabled || this.claims.claims.length || this.claims.removed.length) ? mainClaimsHtml(this.claims, this.claimsOpen, this.w.running.has("main-claims")) : ""}
      ${this.same ? sameResultsHtml(this.same, this.sameOpen, this.w.running.has("same-results")) : ""}
      ${this.settings ? this.settingsList() : ""}
      ${isT ? "" : `<datalist id="rp-input-names">${this.inputs.map((i) => `<option value="${esc(i.name)}">${esc(i.path)}</option>`).join("")}</datalist>`}
      ${view === "reader" ? `<div class="al-host"></div>` : `<table class="tbl-list rp-items ${view === "list" ? "li-list" : ""}">${view === "list" && !tbody ? "" : `<thead><tr><th>Use</th><th>ID</th>${view === "list" ? (isT ? `<th>Result</th><th class="num">Paper says</th>` : "<th>Step</th><th>For</th>") : `${this.head().map((h) => `<th>${h}</th>`).join("")}<th></th>`}</tr></thead>`}
        <tbody>${tbody || `<tr><td colspan="${ncol}" class="muted">No ${NOUN[this.kind]}s yet. Generate them with the LLM or add them by hand.</td></tr>`}</tbody></table>${view === "list" ? `<button type="button" class="li-all" hidden></button>` : ""}`}
    </div>`;
    if (view === "list") this.shorten(body);
    body.querySelector("[data-curation-verbatim]")!.addEventListener("click", (event) => {
      const button = (event.target as HTMLElement).closest<HTMLButtonElement>("[data-edit-bundle]");
      if (button) void this.editBundle(button.dataset.editBundle!);
    });
    body.querySelector(`#${this.kind}-add`)!.addEventListener("click", () => this.addDialog());
    body.querySelector(`#${this.kind}-llm`)!.addEventListener("click", () => this.generateDialog());
    body.querySelector("#rp-take-snapshot")?.addEventListener("click", () => {
      if (this.w.running.has("snapshot")) return;
      if (!enabled) {
        this.snapNotice = "Add or extract at least one target before taking a snapshot.";
        const el = body.querySelector<HTMLElement>("#rp-snap-notice");
        if (el) { el.textContent = this.snapNotice; el.hidden = false; }
        return;
      }
      this.snapNotice = "";
      void this.w.busy("snapshot", "Saving extraction snapshot", async () => {
        const snap = await this.w.pkg.takeSnapshot(false);
        this.w.setStatus(`Saved extraction snapshot #${snap.number} (${snap.targets.length} targets).`);
      });
    });
    body.querySelector("#rp-export-extraction")?.addEventListener("click", () => {
      if (this.w.running.has("export-ext")) return;
      if (!enabled) {
        this.snapNotice = "Add or extract at least one target before exporting an Extraction ZIP.";
        const el = body.querySelector<HTMLElement>("#rp-snap-notice");
        if (el) { el.textContent = this.snapNotice; el.hidden = false; }
        return;
      }
      this.snapNotice = "";
      void this.w.busy("export-ext", "Exporting Extraction ZIP", async () => {
        await this.w.pkg.freezeTargets();
        const info = await this.w.pkg.exportExtractionArchive(false);
        this.w.setStatus(`Exported Extraction ZIP: ${info.path}`);
      });
    });
    body.querySelector("#rp-apply-snapshot")?.addEventListener("click", async () => {
      if (!banner || this.w.running.has("apply-snapshot")) return;
      const askOverwrite = () => confirmDialog(
        `Apply snapshot #${banner.number}`,
        `<p>This workflow already has targets or prior curation decisions. Applying paper extraction snapshot <b>#${banner.number}</b> (${banner.targetCount} target${banner.targetCount === 1 ? "" : "s"}) will replace local targets and may require re-freezing targets or re-running the workflow.</p>`,
        "Replace targets",
        true,
      );
      const hasLocal = this.allRows().length > 0 || !!this.upstream?.applied;
      if (banner.hasPersonEdits && !(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.applyEditedSnapshot))) return;
      if (hasLocal && !(await askOverwrite())) return;
      await this.w.busy("apply-snapshot", `Applying snapshot #${banner.number}`, async () => {
        try {
          await this.w.pkg.applySnapshot({ source_package: banner.sourcePackage, number: banner.number, overwrite: hasLocal });
        } catch (err) {
          if (!hasLocal && err instanceof ApiError && err.code === "targets_exist") {
            if (!(await askOverwrite())) return;
            await this.w.pkg.applySnapshot({ source_package: banner.sourcePackage, number: banner.number, overwrite: true });
          } else {
            throw err;
          }
        }
        this.w.setStatus(`Applied paper extraction snapshot #${banner.number}.`);
      });
    });
    const same = body.querySelector<HTMLDetailsElement>(".same-results:not(.main-claims)");
    same?.addEventListener("toggle", () => (this.sameOpen = same.open));
    same?.addEventListener("click", (e) => {
      const b = (e.target as HTMLElement).closest<HTMLButtonElement>("[data-sr]");
      if (b) void this.sameAction(b);
    });
    const claims = body.querySelector<HTMLDetailsElement>(".main-claims");
    claims?.addEventListener("toggle", (e) => {
      if (e.target === claims) this.claimsOpen = claims.open;
    });
    claims?.addEventListener("click", (e) => {
      const b = (e.target as HTMLElement).closest<HTMLButtonElement>("[data-mc]");
      if (b) void this.claimAction(b.dataset.mc!, b.closest<HTMLElement>("[data-claim]")?.dataset.claim);
    });
    body.querySelector(`#${this.kind}-view`)!.addEventListener("click", (e) => {
      const b = (e.target as HTMLElement).closest<HTMLButtonElement>("[data-view]");
      if (!b || b.dataset.view === view) return;
      this.state.curationView[this.kind] = b.dataset.view as CurationView;
      this.w.app.save();
      this.w.draw();
    });
    body.querySelector(`#${this.kind}-text`)?.addEventListener("click", (e) => {
      const b = (e.target as HTMLElement).closest<HTMLButtonElement>("[data-text]");
      if (!b || b.dataset.text === this.state.readerText[this.kind]) return;
      this.state.readerText[this.kind] = b.dataset.text as "full" | "focused";
      this.w.app.save();
      for (const x of b.parentElement!.querySelectorAll("button")) {
        x.classList.toggle("on", x === b);
        x.setAttribute("aria-pressed", String(x === b));
      }
      this.view?.setFocused(this.state.readerText[this.kind] === "focused"); // in place, so focus and the page stay put
    });
    this.bindSettings(body);
    if (view !== "reader") this.bind(body.querySelector<HTMLElement>(".rp-items")!);
    else this.drawReader(body.querySelector<HTMLElement>(".al-host")!, findings);
  }

  // ---------- how well the paper specifies the steps ----------

  /** The steps in use, in the plan's order. */
  private stepsInUse(): Action[] {
    return this.allRows().filter((r) => !r.entry?.disabled && !r.run?.disabled).map((r) => r.value as Action);
  }

  private settingsList(): string {
    return settingsHtml(this.settings!, { open: this.settingsOpen, busy: this.w.running.has("step-settings"), only: this.settingsOnly, steps: this.stepsInUse() });
  }

  private bindSettings(body: HTMLElement) {
    const box = body.querySelector<HTMLDetailsElement>(".step-settings");
    if (!box) return;
    box.scrollTop = this.settingsTop; // kept across redraws, so settling one doesn't lose your place
    box.addEventListener("scroll", () => (this.settingsTop = box.scrollTop));
    box.addEventListener("toggle", () => (this.settingsOpen = box.open));
    box.addEventListener("click", (e) => {
      const b = (e.target as HTMLElement).closest<HTMLButtonElement>("[data-ss]");
      if (b) void this.settingAction(b, body);
    });
  }

  /** A button in the list of settings. */
  private async settingAction(b: HTMLButtonElement, body: HTMLElement) {
    const act = b.dataset.ss!;
    if (act !== "only" && this.w.running.has("step-setting")) return; // the last change is still being saved
    const id = b.closest<HTMLElement>("[data-setting]")?.dataset.setting;
    const s = this.settings?.settings.find((x) => x.id === id);
    const path = `/step-settings/items/${id}`;
    const save = (label: string, fn: () => Promise<unknown>) => this.w.busy("step-setting", label, fn);
    if (act === "only") {
      this.settingsOnly = (b.dataset.label || null) as SettingLabel | null;
      this.settingsTop = 0;
      body.querySelector(".step-settings")!.outerHTML = this.settingsList();
      this.bindSettings(body);
      return body.querySelector<HTMLElement>(`[data-ss=only][data-label="${b.dataset.label}"]`)?.focus();
    }
    if (act === "find") {
      const st = this.state;
      const profile = this.profiles.find((p) => p.name === st.llmProfile) ?? this.profiles.find((p) => p.default) ?? this.profiles[0];
      if (!profile) return showError("Finding open decisions", new Error("No LLM profile is configured. Add one with the LLM button."));
      const model = profile.name === st.llmProfile && st.llmModel ? cliModel(st.llmModel) : null;
      if (!await confirmDialog("Find open decisions", `<p>One call to profile <b>${esc(profile.name)}</b> (${esc(model ?? cliModel(profile.model))}). It sends the paper without its results, the steps, the targets without their values, and an outline of the data: column names, types and the values of columns with few distinct ones, but no rows. This can take several minutes.</p>
        <p class="hint">Replaces what the last search found. What you settled, added or removed stays.</p>`, "Search")) return;
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.actionEdit))) return;
      this.settingsOpen = true;
      return void this.w.busy("step-settings", "Finding open decisions", () => this.w.pkg.post("/step-settings", { llm_profile: profile.name, llm_model: model }));
    }
    if (act === "add") return void this.settingDialog();
    if (act === "restore") return void save("Restoring the decision", () => this.w.pkg.patch(path, { removed: false }));
    if (!s) return;
    if (act === "edit") return void this.settingDialog(s);
    if (act === "use") return void save(`Settling ${id}`, () => this.w.pkg.patch(path, { value: s.options[Number(b.dataset.option)] }));
    if (act === "remove") return void save(`Removing ${id}`, () => this.w.pkg.patch(path, { removed: true }));
    if (act === "reset") return void save(`Undoing your changes to ${id}`, () => this.w.pkg.del(`${path}/review`));
  }

  /** Open the list at a step's settings. */
  private showSettings(step: string) {
    this.settingsOpen = true;
    this.settingsOnly = null;
    this.w.draw();
    const first = this.settings?.settings.find((s) => s.actions.includes(step));
    const el = first && this.w.body.querySelector<HTMLElement>(`.step-settings [data-setting="${CSS.escape(first.id)}"]`);
    el?.scrollIntoView({ block: "center" });
    el?.querySelector<HTMLElement>("button")?.focus({ preventScroll: true });
  }

  /** Correct or settle a setting, or add one. A sentence marked in the text is offered as the passage that states it. */
  private settingDialog(s?: StepSetting) {
    const marked = [...this.marked][0];
    const settled: Settled = s?.stated ? "stated" : s?.value && s.chosen_by !== "agent" ? "chosen" : marked && !s?.value ? "stated" : "open";
    const steps = this.stepsInUse();
    const aspects = ["sample", "missing_data", "coding", "groups", "measure", "test", "interval", "model", "multiple_testing", "other"];
    const dlg = panel("dlg-setting", `<form method="dialog"><h3>${s ? `Decision ${esc(s.id)}` : "Add a decision"}</h3>
      <label>What has to be decided <textarea name="question" rows="2" maxlength="500" placeholder="e.g. Are patients without a second visit left out?">${esc(s?.question ?? "")}</textarea></label>
      <label>About <select name="aspect">${aspects.map((a) => `<option value="${a}" ${a === (s?.aspect ?? "other") ? "selected" : ""}>${a.replaceAll("_", " ")}</option>`).join("")}</select></label>
      <fieldset class="steps"><legend class="edit-label">Steps</legend>${steps.map((a) => `<label class="inline"><input type="checkbox" name="step" value="${esc(a.id)}" ${s?.actions.includes(a.id) || (!s && a.id === this.activeCard) ? "checked" : ""} /> <span><b>${esc(a.id)}</b> ${esc(trunc(a.summary, 90))}</span></label>`).join("")}</fieldset>
      <fieldset><legend class="edit-label">What settles it</legend>${([["open", "Nothing yet: the paper doesn't say, or not clearly"], ["chosen", "My choice"], ["stated", "The paper states it"]] as const).map(([k, label]) => `<label class="inline"><input type="radio" name="settled" value="${k}" ${k === settled ? "checked" : ""} /> <span>${label}</span></label>`).join("")}</fieldset>
      <label data-for="chosen stated">Value <textarea name="value" rows="2" maxlength="500">${esc(s?.value && s.chosen_by !== "agent" ? s.value : "")}</textarea></label>
      <label data-for="stated">Words in the paper <textarea name="quote" rows="2">${esc(s?.stated?.quote ?? (marked ? refText(this.doc, [marked]) : ""))}</textarea></label>
      <label data-for="stated">Passage <input name="passage" value="${esc(s?.stated?.ref.id ?? marked ?? "")}" placeholder="sec2.p1.s2" autocomplete="off" spellcheck="false" /></label>
      <label>What the paper leaves open, or a remark <textarea name="detail" rows="2" maxlength="1000">${esc(s?.detail ?? "")}</textarea></label>
      <p class="warn-inline" role="alert"></p>
      <menu><button value="cancel" formnovalidate>Cancel</button><button value="ok" class="primary">Save</button></menu></form>`);
    const form = dlg.querySelector("form")!;
    const ok = form.querySelector<HTMLButtonElement>("button.primary")!;
    const note = form.querySelector<HTMLElement>("[role=alert]")!;
    const read = (): SettingForm => {
      const d = new FormData(form);
      const text = (k: string) => String(d.get(k) ?? "");
      return { actions: d.getAll("step").map(String), aspect: text("aspect"), question: text("question"), settled: text("settled") as Settled, value: text("value"), detail: text("detail"), quote: text("quote"), passage: text("passage") };
    };
    const update = () => {
      const f = read();
      const problem = formProblem(f);
      form.querySelectorAll<HTMLElement>("[data-for]").forEach((e) => (e.hidden = !e.dataset.for!.split(" ").includes(f.settled)));
      ok.setAttribute("aria-disabled", String(!!problem));
      if (note.textContent && note.textContent !== problem) note.textContent = "";
    };
    form.addEventListener("input", update);
    update();
    ok.addEventListener("click", async (e) => {
      e.preventDefault(); // it closes once saved, so a refused quote doesn't lose what was typed
      const f = read();
      note.textContent = formProblem(f);
      if (note.textContent || ok.getAttribute("aria-busy") === "true") return;
      ok.setAttribute("aria-busy", "true");
      const body = formBody(f, s?.stated?.ref.id === f.passage.trim() ? s.stated.ref.extraction : this.w.app.jats() ?? "");
      try {
        await (s ? this.w.pkg.patch(`/step-settings/items/${s.id}`, body) : this.w.pkg.post("/step-settings/items", body));
      } catch (err) {
        if (!(err instanceof ApiError) || !["quote_not_found", "not_found", "request_invalid"].includes(err.code ?? "")) return showError("Saving the decision", err);
        note.textContent = err.message;
        return;
      } finally {
        ok.removeAttribute("aria-busy");
      }
      dlg.close();
      this.settingsOpen = true;
      await this.refresh();
      this.w.draw();
    });
  }

  /** A button in the list of same results. */
  private async sameAction(b: HTMLButtonElement) {
    const decide = async (label: string, body: object) => {
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.targetEdit))) return;
      return this.w.busy("same-decision", label, () => this.w.pkg.post("/same-results/decisions", body));
    };
    if (b.dataset.sr === "find") {
      const st = this.state;
      const profile = this.profiles.find((p) => p.name === st.llmProfile) ?? this.profiles.find((p) => p.default) ?? this.profiles[0];
      if (!profile) return showError("Finding same results", new Error("No LLM profile is configured. Add one with the LLM button."));
      const model = profile.name === st.llmProfile && st.llmModel ? cliModel(st.llmModel) : null;
      if (!await confirmDialog("Find same results", `<p>One call to profile <b>${esc(profile.name)}</b> (${esc(model ?? cliModel(profile.model))}). It sends the sentences and tables that the targets come from, with the targets' values hidden.</p>
        <p class="hint">Replaces what the last search found. What you linked or separated stays.</p>`, "Search")) return;
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.targetEdit))) return;
      this.sameOpen = true;
      return void this.w.busy("same-results", "Finding same results", () => this.w.pkg.post("/same-results", { llm_profile: profile.name, llm_model: model }));
    }
    if (b.dataset.sr === "link") {
      const members = await askKeys();
      if (members) await decide("Linking the numbers", { action: "same", members });
      return;
    }
    const body = this.same && decisionOf(this.same, b);
    if (body) await decide({ same: "Linking the numbers", different: "Separating the numbers", undo: "Undoing" }[body.action], body);
  }

  // ---------- main claims ----------

  /** A button in the list of main claims or on a claim's card. */
  private async claimAction(act: string, id?: string) {
    const path = `/main-claims/items/${encodeURIComponent(id ?? "")}`;
    if (act === "find") {
      const st = this.state;
      const profile = this.profiles.find((p) => p.name === st.llmProfile) ?? this.profiles.find((p) => p.default) ?? this.profiles[0];
      if (!profile) return showError("Finding main claims", new Error("No LLM profile is configured. Add one with the LLM button."));
      const model = profile.name === st.llmProfile && st.llmModel ? cliModel(st.llmModel) : null;
      if (!await confirmDialog("Find main claims", `<p>One call to profile <b>${esc(profile.name)}</b> (${esc(model ?? cliModel(profile.model))}). It sends the paper's text and tables and the targets.</p>
        <p class="hint">Replaces what the last search found. What you added, corrected or removed stays.</p>`, "Search")) return;
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.targetEdit))) return;
      this.claimsOpen = true;
      return void this.w.busy("main-claims", "Finding main claims", () => this.w.pkg.post("/main-claims", { llm_profile: profile.name, llm_model: model }));
    }
    if (act === "add") return this.claimDialog();
    const claim = this.claims?.claims.find((c) => c.id === id);
    if (act === "edit" && claim) return this.claimDialog(claim);
    if (act === "restore") {
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.targetEdit))) return;
      return void this.w.busy("main-claim", "Restoring the claim", () => this.w.pkg.post(`${path}/restore`));
    }
    if (act === "remove" && claim) {
      const own = claim.by_person && !claim.corrected;
      if (own && !await confirmDialog("Delete claim", "<p>Delete this claim, which you added by hand?</p>", "Delete", true)) return;
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.targetEdit))) return;
      return void this.w.busy("main-claim", "Removing the claim", () => this.w.pkg.post(`${path}/remove`));
    }
  }

  /** Correct a claim or add one. Sentences marked in the text are offered as its quotes. */
  private async claimDialog(c?: MainClaim) {
    if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.targetEdit))) return;
    const main = this.w.app.jats() ?? "";
    const marked = [...this.marked];
    const keys = (of: "direct" | "context") => (c?.[of] ?? []).filter((e) => !e.through).map((e) => e.key).join(", ");
    const field = (name: keyof ClaimForm, label: string, value: string, placeholder: string) => `<label>${label} <textarea name="${name}" rows="2" spellcheck="false" placeholder="${placeholder}">${esc(value)}</textarea></label>`;
    const dlg = panel("dlg-setting", `<form method="dialog"><h3>${c ? "Edit claim" : "Add a main claim"}</h3>
      ${field("quotes", "Sentences that state it", c ? passagesText(c.quotes, main) : marked.join(", "), "sec1.p1.s3")}
      ${c && marked.length ? `<button type="button" data-use="marked">Use the ${marked.length === 1 ? "marked sentence" : `${marked.length} marked sentences`}</button>` : ""}
      <p class="small muted" data-shows></p>
      ${field("direct", "Numbers that directly support it", keys("direct"), "T001, T006[3,1]")}
      ${field("context", "Related results", keys("context"), "T002")}
      ${field("not_extracted", "Where the paper gives a number for it that isn't a target", passagesText(c?.not_extracted ?? [], main), "sec3.p2.s1, tab2")}
      <p class="hint">To quote a sentence, mark it in the text before opening this. Leave the numbers empty if none supports the claim. For a table cell, give the table's ID with row and column, counted from 0: <code>T006[3,1]</code>.</p>
      <p class="warn-inline" role="alert"></p>
      <menu><button value="cancel" formnovalidate>Cancel</button><button value="ok" class="primary">Save</button></menu></form>`);
    const form = dlg.querySelector("form")!;
    const ok = form.querySelector<HTMLButtonElement>("button.primary")!;
    const note = form.querySelector<HTMLElement>("[role=alert]")!;
    const read = () => readClaim(Object.fromEntries(new FormData(form)) as unknown as ClaimForm, main);
    const update = () => {
      const { problem, body } = read();
      const text = refText(this.doc, body.quotes.filter((q) => q.extraction === main).map((q) => q.id));
      form.querySelector("[data-shows]")!.textContent = text && `“${trunc(text, 400)}”`;
      ok.setAttribute("aria-disabled", String(!!problem));
      if (note.textContent !== problem) note.textContent = "";
    };
    form.addEventListener("input", update);
    form.querySelector("[data-use]")?.addEventListener("click", () => {
      form.querySelector<HTMLTextAreaElement>("[name=quotes]")!.value = marked.join(", ");
      update();
    });
    update();
    ok.addEventListener("click", async (e) => {
      e.preventDefault(); // it closes once saved, so a refused sentence doesn't lose what was typed
      const { problem, body } = read();
      note.textContent = problem;
      if (problem || ok.getAttribute("aria-busy") === "true") return;
      ok.setAttribute("aria-busy", "true");
      try {
        await (c ? this.w.pkg.put(`/main-claims/items/${encodeURIComponent(c.id)}`, body) : this.w.pkg.post("/main-claims/items", body));
      } catch (err) {
        if (!(err instanceof ApiError) || !["not_found", "request_invalid"].includes(err.code ?? "")) return showError("Saving the claim", err);
        note.textContent = err.message;
        return;
      } finally {
        ok.removeAttribute("aria-busy");
      }
      dlg.close();
      this.claimsOpen = true;
      await this.refresh();
      this.w.draw();
    });
  }

  /** Open the list at the claims that a target supports. */
  private showClaims(target: string) {
    this.claimsOpen = true;
    this.w.draw();
    const c = this.claims?.claims.find((x) => x.direct.some((e) => e.target === target));
    const el = c && this.w.body.querySelector<HTMLElement>(`.main-claims [data-claim="${CSS.escape(c.id)}"]`);
    el?.scrollIntoView({ block: "center" });
    el?.querySelector<HTMLElement>("button")?.focus({ preventScroll: true });
  }

  // ---------- reader view ----------

  private allRows(): Row[] {
    const { manual, runs } = this.rows();
    return [...manual, ...runs.flatMap((g) => g.rows)];
  }

  /** A target's type, or a step's kind. */
  private kindOf(v: Item): string {
    return this.kind === "targets" ? (v as Target).type : (v as Action).kind;
  }

  private cardHtml(r: Row): string {
    const v = r.value;
    const off = !!(r.entry?.disabled || r.run?.disabled);
    const use = r.manual
      ? `<span class="muted" title="Added by hand (delete it to drop it)">●</span>`
      : `<input type="checkbox" data-act="toggle" ${r.entry?.disabled ? "" : "checked"} ${r.run?.disabled ? "disabled" : ""} title="${r.run?.disabled ? "The whole LLM run is left out (Table view)" : `Use this ${NOUN[this.kind]}`}" />`;
    const actions = [`<button data-act="edit" title="Edit all fields">Edit</button>`, r.manual ? `<button data-act="remove" title="Delete">✕</button>` : r.entry?.edit ? `<button data-act="restore" title="Restore the LLM's version">↺</button>` : ""].join("");
    const why = leftOutReason(r);
    const origin = r.manual ? "added by hand" : `LLM ${esc(r.run!.id)} · ${esc(r.run!.call.profile)}${off && r.run?.disabled ? " · run not used" : ""}${why ? ` · left out: ${esc(why)}` : ""}`;
    const other = v.refs.filter((x) => x.extraction !== this.w.app.jats()).length;
    let detail: string;
    if (this.kind === "targets") {
      const t = v as Target;
      const exp =
        t.type === "table" ? `${(t.expected as string[][] | null)?.length ?? 0}×${(t.expected as string[][] | null)?.[0]?.length ?? 0} table`
        : t.type === "figure" ? "a figure"
        : t.expected === null || t.expected === undefined || t.expected === "" ? `<span class="warn-inline">no expected value</span>`
        : `<b>${esc(t.comparator && t.comparator !== "=" ? `${t.comparator} ` : "")}${esc(t.printed ?? t.expected)}</b>${t.unit ? ` ${esc(t.unit)}` : ""}${t.decimals !== null && t.decimals !== undefined ? ` <span class="muted">(${t.decimals} dp)</span>` : ""}${t.options?.length ? ` <span class="muted" title="${esc(OPTIONS_HINT)}">of ${esc(t.options.join(" | "))}</span>` : ""}`;
      detail = `<div class="al-desc">${esc(t.description)}</div><div class="small">Expected ${exp}</div>${alsoHtml(this.same, t.id)}`;
    } else {
      const a = v as Action;
      const links = [a.inputs.length && `inputs ${a.inputs.join(", ")}`, a.produces.length && `produces ${a.produces.join(", ")}`].filter(Boolean).join(" · ");
      detail = `<div class="al-desc">${esc(a.summary)}</div>${links ? `<div class="small">${esc(links)}</div>` : ""}`;
    }
    return `<div class="al-card-head">${use}<b>${esc(v.id)}</b><span class="badge al-kind">${esc(this.kindOf(v))}</span>${this.kind === "targets" ? roleBadge(v as Target) : ""}${r.entry?.edit ? `<span class="badge edited" title="Changed from the LLM's extraction">edited</span>` : ""}<span class="spacer"></span>${actions}</div>
      ${detail}${this.verbatim.some((f) => f.item === v.id) ? '<div class="warn-inline small">Copied wording</div>' : ""}<div class="small muted">${origin}${v.unreferenced ? ` · no passage${v.note ? `: ${esc(v.note)}` : ""}` : ""}${other ? ` · ${other} reference${other > 1 ? "s" : ""} to another text` : ""}</div>`;
  }

  private drawReader(host: HTMLElement, findings: Map<string, TargetBundle[]>) {
    const jats = this.w.app.jats();
    const items: AlignedItem[] = this.allRows().map((r) => ({
      id: r.value.id,
      groups: findings.get(r.value.id)?.map((b) => ({ id: b.id, title: findingTitle(b) })),
      anchors: r.value.refs.filter((x) => x.extraction === jats).map((x) => x.id),
      kind: this.kindOf(r.value),
      printed: this.kind === "targets" && (r.value as Target).type === "number" ? printedOf(r.value as Target) : undefined,
      html: this.cardHtml(r),
      flags: this.kind === "actions" ? flagsOf(this.settings, r.value.id) : claimFlags(this.claims, r.value.id),
      unused: !!(r.entry?.disabled || r.run?.disabled),
      label: [r.value.id, this.kindOf(r.value), (r.value as Target).role?.replaceAll("_", " "), r.entry?.disabled || r.run?.disabled ? "not used" : ""].filter(Boolean).join(", "),
    }));
    items.push(...claimItems(this.claims, jats));
    const noun = NOUN[this.kind];
    // The card list's Prev/Next bar sticks just below the step's sticky header, whose height changes when it wraps.
    const head = host.closest(".cur-reader")?.querySelector<HTMLElement>(":scope > .card-head");
    this.headSize = head
      ? new ResizeObserver(() => {
          if (!head.isConnected) return this.headSize?.disconnect(); // another step replaced it
          (head.parentElement as HTMLElement).style.setProperty("--al-nav-top", `${head.offsetHeight}px`);
        })
      : undefined;
    if (head) this.headSize!.observe(head);
    this.view = new AlignedView(host, {
      doc: this.doc,
      meta: this.w.app.meta(),
      items,
      marked: this.marked,
      active: this.activeCard,
      onActive: (id) => (this.activeCard = id),
      legend: host.closest(".cur-reader")!.querySelector<HTMLElement>(".al-legend")!,
      kinds: KINDS[this.kind],
      filter: this.filter,
      focused: this.state.readerText[this.kind] === "focused",
      gaps: this.gaps,
      unlinkedLabel: `Not linked to a passage of the text`,
      onMark: () => {},
      barHtml: (n) => `<span><b>${n}</b> marked</span><span class="spacer"></span>
        <button data-act="add" class="primary">+ Add ${noun} from the marked text…</button>
        ${this.claims ? `<button data-act="claim">+ Main claim…</button>` : ""}
        <button data-act="generate" class="llm-action" ${this.w.running.has(`llm-${this.kind}`) ? `disabled aria-busy="true"` : ""}>${this.w.running.has(`llm-${this.kind}`) ? "Generating…" : `Generate ${noun}s from the marked text…`}</button>
        <button data-act="clear">Clear marks</button>`,
      onBar: (act) => {
        if (act === "clear") {
          this.marked.clear();
          return this.w.draw();
        }
        const ids = [...this.marked];
        if (act === "add") this.addDialog(ids);
        if (act === "claim") this.claimDialog();
        if (act === "generate") this.generateDialog({ sections: [], items: ids });
      },
      onCard: (id, act, el) => this.cardAction(id, act, el),
    });
  }

  private async cardAction(id: string, act: string, el: HTMLElement) {
    if (el.dataset.claim) return this.claimAction(act, el.dataset.claim);
    const r = this.find(id);
    if (!r) return;
    const P = `/${this.kind}`;
    if (act === "toggle") {
      const use = (el as HTMLInputElement).checked;
      if (!(await this.w.confirmPureAiEdit(this.kind === "targets" ? PURE_AI_VOIDING_LABEL.targetEdit : PURE_AI_VOIDING_LABEL.actionEdit))) return this.w.draw();
      const body = await this.togglePatch(use, id);
      if (!body) return this.w.draw(); // cancelled: show it as used again
      return void this.w.busy("edit", `${use ? "Using" : "Leaving out"} ${id}`, () => this.w.pkg.patch(`${P}/${encodeURIComponent(id)}`, body));
    }
    if (act === "edit") return this.editDialog(r);
    if (act === "claims") return this.showClaims(id);
    if (act === "settings") return this.showSettings(id);
    if (act === "restore") {
      if (!(await this.w.confirmPureAiEdit(this.kind === "targets" ? PURE_AI_VOIDING_LABEL.targetEdit : PURE_AI_VOIDING_LABEL.actionEdit))) return;
      return void this.w.busy("edit", `Restoring ${id}`, () => this.w.pkg.del(`${P}/${encodeURIComponent(id)}/edit`));
    }
    if (act === "remove") return this.remove(id);
  }

  private async remove(id: string) {
    if (!(await confirmDialog(`Delete ${NOUN[this.kind]}`, `Delete <b>${esc(id)}</b>?`, "Delete", true))) return;
    if (!(await this.w.confirmPureAiEdit(this.kind === "targets" ? PURE_AI_VOIDING_LABEL.targetEdit : PURE_AI_VOIDING_LABEL.actionEdit))) return;
    await this.w.busy("edit", `Deleting ${id}`, async () => {
      try {
        await this.w.pkg.del(`/${this.kind}/${encodeURIComponent(id)}`);
      } catch (e) {
        if (e instanceof ApiError && e.code === "in_use") throw new ApiError(`${id} is still used (e.g. a step produces this target); change that first.`, e.problem);
        throw e;
      }
    });
  }

  private async deleteRun(run: LlmRun<Item>, runId: string) {
    const n = run.entries.length;
    if (!(await confirmDialog(`Delete LLM ${runId}`, `<p>Delete this LLM run and its <b>${n}</b> ${NOUN[this.kind]}${n === 1 ? "" : "s"}? This can't be undone.</p>`, "Delete", true))) return;
    if (!(await this.w.confirmPureAiEdit(this.kind === "targets" ? PURE_AI_VOIDING_LABEL.targetEdit : PURE_AI_VOIDING_LABEL.actionEdit))) return;
    await this.w.busy("edit", `Deleting ${runId}`, async () => {
      try {
        await this.w.pkg.del(`/${this.kind}/runs/${encodeURIComponent(runId)}`);
      } catch (e) {
        if (e instanceof ApiError && e.code === "in_use") throw new ApiError(`This run's items are still used by a step; remove those references first.`, e.problem);
        throw e;
      }
    });
  }

  /** All fields of one item, saved as they change (the same editors as the table). */
  private async editDialog(r: Row) {
    if (!(await this.w.confirmPureAiEdit(this.kind === "targets" ? PURE_AI_VOIDING_LABEL.targetEdit : PURE_AI_VOIDING_LABEL.actionEdit))) return;
    const id = r.value.id;
    const grid = (v: Item) => {
      const head = this.head();
      const cells = this.cells(v, false);
      return head.map((h, i) => (cells[i] ? `<span class="edit-label">${esc(h)}</span><div>${cells[i]}</div>` : "")).join("");
    };
    const dlg = panel("dlg-edit", `<h3>${this.kind === "targets" ? "Target" : "Step"} ${esc(id)}</h3>
      <div class="edit-grid">${grid(r.value)}</div>
      <p class="hint">Changes are saved as you make them${r.manual ? "" : "; ↺ restores the LLM's version"}.</p>
      <form method="dialog"><menu><button class="primary">Done</button></menu></form>`);
    const box = dlg.querySelector<HTMLElement>(".edit-grid")!;
    /** Rebuild the fields (a type change adds or drops some), keeping focus on the field that had it. */
    const redraw = (v: Item) => {
      const focused = (document.activeElement as HTMLElement | null)?.dataset?.f;
      box.innerHTML = grid(v);
      if (focused) box.querySelector<HTMLElement>(`[data-f="${focused}"]`)?.focus();
    };
    const save = async (patch: Record<string, unknown>, before: Item, saved?: { el: HTMLElement; raw: string }) => {
      try {
        await this.w.pkg.patch(`/${this.kind}/${encodeURIComponent(id)}`, patch);
        await this.refresh();
        await this.w.upToDate();
      } catch (e) {
        showError(`Changing ${id}`, e);
      }
      const now = this.find(id);
      if (!now) return;
      if (saved) this.syncControls(box, now.value, before, saved);
      else redraw(now.value);
    };
    dlg.addEventListener("change", async (ev) => {
      const el = ev.target as HTMLInputElement;
      const field = el.dataset.f;
      const now = this.find(id);
      if (!field || !now) return;
      if (field === "type") {
        const patch = await this.typePatch(now.value as Target, el.value);
        return patch ? save(patch, now.value) : redraw(now.value); // cancelled: show the stored type again
      }
      const raw = el.value.trim();
      let patch: Record<string, unknown>;
      try {
        patch = this.fieldPatch(field, raw, now.value);
      } catch (e) {
        showError(`Changing ${id}`, e);
        return redraw(now.value);
      }
      await save(patch, now.value, { el, raw });
    });
    box.addEventListener("click", async (ev) => {
      const b = (ev.target as HTMLElement).closest<HTMLButtonElement>("button[data-act=rows]");
      const now = this.find(id);
      if (!b || !now) return;
      const rows = await expectedDialog("table", id, now.value as Target);
      if (rows !== undefined) await save({ expected: rows }, now.value);
    });
    dlg.addEventListener("close", () => this.w.render());
  }

  /** A type change, with an expected value that fits the new type (asked for; none for a figure), as one patch.
   * Undefined when the user cancels. */
  private async typePatch(t: Target, type: string): Promise<Record<string, unknown> | undefined> {
    if (type === t.type) return undefined;
    const expected = await expectedDialog(type, t.id, t);
    return expected === undefined ? undefined : { type, expected };
  }

  private find(id: string): Row | undefined {
    const { manual, runs } = this.rows();
    return [...manual, ...runs.flatMap((g) => g.rows)].find((r) => r.value.id === id);
  }

  private bind(table: HTMLElement) {
    const P = `/${this.kind}`;
    table.addEventListener("change", async (ev) => {
      const el = ev.target as HTMLInputElement;
      const tr = el.closest<HTMLElement>("tr[data-id]");
      const r = tr && this.find(tr.dataset.id!);
      if (!tr || !r) return;
      const id = r.value.id;
      const raw = el.value.trim();
      let patch: Record<string, unknown> | undefined;
      if (!el.dataset.act && !el.dataset.f) return;
      if (!(await this.w.confirmPureAiEdit(this.kind === "targets" ? PURE_AI_VOIDING_LABEL.targetEdit : PURE_AI_VOIDING_LABEL.actionEdit))) return this.w.draw();
      if (el.dataset.act === "toggle") {
        patch = (await this.togglePatch(el.checked, id)) ?? undefined;
        if (!patch) return this.w.draw(); // cancelled: show it as used again
      }
      else if (el.dataset.f === "type") {
        patch = await this.typePatch(r.value as Target, el.value);
        if (!patch) return this.w.draw(); // cancelled: show the stored type again
      } else if (el.dataset.f) {
        try {
          patch = this.fieldPatch(el.dataset.f, raw, r.value);
        } catch (e) {
          showError(`Changing ${id}`, e);
          return this.w.draw(); // show the stored value again
        }
      }
      if (!patch) return;
      try {
        await this.w.pkg.patch(`${P}/${encodeURIComponent(id)}`, patch);
        await this.refresh();
        await this.w.upToDate();
        const notice = table.closest(".card")?.querySelector("[data-curation-verbatim]");
        if (notice) notice.innerHTML = verbatimNotice(this.verbatim, this.verbatimUnavailable);
        // Redraw only for changes that alter the row's layout; otherwise keep focus on the next field.
        if (el.dataset.act === "toggle") void this.w.refreshStates(); // the route counts the items in use
        if (el.dataset.act === "toggle" || el.dataset.f === "type") return this.w.draw();
        const now = this.find(id);
        if (now) {
          tr.querySelector(".rp-id")!.innerHTML = this.idCell(now);
          tr.querySelector(".rp-row-actions")!.innerHTML = this.rowActions(now);
          this.syncControls(tr, now.value, r.value, { el, raw });
        }
      } catch (e) {
        showError(`Changing ${id}`, e);
        this.w.render();
      }
    });
    table.addEventListener("click", async (ev) => {
      const b = (ev.target as HTMLElement).closest<HTMLButtonElement>("button[data-act]");
      if (!b) return;
      const act = b.dataset.act;
      const runId = b.closest<HTMLElement>("tr[data-run]")?.dataset.run;
      const id = b.closest<HTMLElement>("tr[data-id]")?.dataset.id;
      if (runId) {
        const run = this.file!.llm_runs.find((x) => x.id === runId)!;
        if (act === "collapse") {
          const key = `${this.kind}:${runId}`;
          const c = this.state.collapsed;
          this.state.collapsed = c.includes(key) ? c.filter((k) => k !== key) : [...c, key];
          this.w.app.save();
          return this.w.draw();
        }
        if (act === "details") return callDetails(run, this.kind);
        if (act === "run-toggle") {
          if (!(await this.w.confirmPureAiEdit(this.kind === "targets" ? PURE_AI_VOIDING_LABEL.targetEdit : PURE_AI_VOIDING_LABEL.actionEdit))) return;
          let reason: string | null = null;
          if (!run.disabled && this.kind === "targets") {
            reason = await askReason(`Leave out ${runId}`, `None of the targets of <b>${esc(runId)}</b> will be checked. The report lists them under “What was not checked”, with the reason you give.`);
            if (reason === null) return;
          }
          return void this.w.busy("edit", run.disabled ? `Using ${runId} again` : `Leaving out ${runId}`, () => this.w.pkg.patch(`${P}/runs/${runId}`, { disabled: !run.disabled, disabled_reason: reason || null }));
        }
        if (act === "run-delete") return this.deleteRun(run, runId);
      }
      if (!id) return;
      if (act === "open") {
        if (!this.unfolded.delete(id)) this.unfolded.add(id);
        return this.w.draw();
      }
      if (act === "edit") return void this.editDialog(this.find(id)!);
      if (act === "show") return this.showInPaper(id);
      if (act === "claims") return this.showClaims(id);
      if (act === "settings") return this.showSettings(id);
      if (act === "rows") {
        const r = this.find(id);
        if (!(await this.w.confirmPureAiEdit(this.kind === "targets" ? PURE_AI_VOIDING_LABEL.targetEdit : PURE_AI_VOIDING_LABEL.actionEdit))) return;
        const rows = r && (await expectedDialog("table", id, r.value as Target));
        if (rows !== undefined) {
          return void this.w.busy("edit", `Changing ${id}`, () => this.w.pkg.patch(`${P}/${encodeURIComponent(id)}`, { expected: rows }));
        }
        return;
      }
      if (act === "restore") {
        if (!(await this.w.confirmPureAiEdit(this.kind === "targets" ? PURE_AI_VOIDING_LABEL.targetEdit : PURE_AI_VOIDING_LABEL.actionEdit))) return;
        return void this.w.busy("edit", `Restoring ${id}`, () => this.w.pkg.del(`${P}/${encodeURIComponent(id)}/edit`));
      }
      if (act === "remove") return this.remove(id);
    });
  }

  // ---------- dialogs ----------

  /** The scope tree of the paper's text (its JATS extraction). */
  private async sourcePicker(el: HTMLElement, opts: { floats: boolean; presets: Preset[]; initial?: (name: string) => { sections: string[]; items: string[] } | undefined }) {
    const sources = [this.w.app.jats()].filter(Boolean);
    el.innerHTML = `<select class="src-pick" hidden>${sources.map((s) => `<option>${esc(s)}</option>`).join("")}</select><div class="tree-box"></div>`;
    const sel = el.querySelector<HTMLSelectElement>(".src-pick")!;
    const box = el.querySelector<HTMLElement>(".tree-box")!;
    const picker = { name: "", doc: undefined as Document | undefined, tree: undefined as ScopeTree | undefined };
    const show = async () => {
      picker.name = sel.value;
      box.innerHTML = `<p class="muted">Loading…</p>`;
      try {
        picker.doc = await this.w.app.loadDoc(picker.name);
        picker.tree = new ScopeTree(box, picker.doc, { floats: opts.floats, presets: opts.presets });
        const init = opts.initial?.(picker.name);
        if (init) picker.tree.scope = init;
      } catch (e) {
        box.innerHTML = `<p class="warn">${esc((e as Error).message)}</p>`;
      }
    };
    sel.addEventListener("change", show);
    if (sources.length) await show();
    else el.innerHTML = `<p class="warn-soft">The paper's text isn't available.</p>`;
    return picker;
  }

  private async addDialog(marked: string[] = []) {
    if (!(await this.w.confirmPureAiEdit(this.kind === "targets" ? PURE_AI_VOIDING_LABEL.targetEdit : PURE_AI_VOIDING_LABEL.actionEdit))) return; // before the form, so nobody fills it in for nothing
    const isT = this.kind === "targets";
    const fields = isT
      ? `<div class="form-row"><label>Type <select name="type"><option>number</option><option>categorical</option><option>table</option><option>figure</option></select></label>
           <label class="exp-value">Expected <input name="expected" placeholder="as reported" title="Type it as printed: its precision comes from the printed number, including trailing zeroes." /></label>
           <label class="exp-options" hidden>Possible answers <input name="options" placeholder="favors M1 | favors M2 | no difference" title="${esc(OPTIONS_HINT)}" /></label>
           <label class="exp-number">Comparator <select name="comparator">${COMPARATORS.map((c) => `<option>${c}</option>`).join("")}</select></label>
           <label>Unit <input name="unit" size="6" /></label></div>
         <label class="exp-table" hidden>Rows <textarea name="rows" rows="5" class="mono" placeholder="${esc(TABLE_PLACEHOLDER)}"></textarea><span class="hint">${TABLE_HINT}</span></label>
         <label>Description <textarea name="description" rows="2" placeholder="self-contained: variable, model/test, subgroup" required></textarea></label>`
      : `<div class="form-row"><label>Kind <select name="kind"><option>analysis</option><option>transform</option></select></label>
           <label>Inputs <input name="inputs" list="rp-input-names" placeholder="input names, comma-separated" /></label>
           <label>Produces <input name="produces" placeholder="${esc(this.targets.slice(0, 3).map((t) => t.id).join(", ") || "T001")}" /></label></div>
         <label>Summary <textarea name="summary" rows="2" placeholder="imperative, specific enough to code" required></textarea></label>`;
    const dlg = panel("dlg-wide", `<form method="dialog"><h3>Add ${NOUN[this.kind]}</h3>
      <div class="grid2"><section>${fields}
        <label class="inline"><input type="checkbox" name="unreferenced" /> No passage in the paper (needs a note)</label>
        <label>Note <input name="note" /></label>
        <p class="hint">Mark the passages on the right; they become the ${NOUN[this.kind]}'s references.</p></section>
      <section class="picker"></section></div>
      <menu><button value="cancel" formnovalidate>Cancel</button><button value="ok" class="primary">Add</button></menu></form>`);
    const form = dlg.querySelector("form")!;
    const typeSel = form.querySelector<HTMLSelectElement>("[name=type]");
    // The value fields that fit the chosen type: a number (with comparator), text, table rows, or none for a figure.
    const showType = () => {
      const type = typeSel!.value;
      form.querySelectorAll<HTMLElement>(".exp-value").forEach((x) => (x.hidden = type === "table" || type === "figure"));
      form.querySelectorAll<HTMLElement>(".exp-number").forEach((x) => (x.hidden = type !== "number"));
      form.querySelectorAll<HTMLElement>(".exp-options").forEach((x) => (x.hidden = type !== "categorical"));
      form.querySelector<HTMLElement>(".exp-table")!.hidden = type !== "table";
    };
    typeSel?.addEventListener("change", showType);
    // `picker` is filled in once the text source has loaded; the handlers below are attached before that.
    let picker: Awaited<ReturnType<CurationStep["sourcePicker"]>> | undefined;
    form.addEventListener("submit", async (e) => {
      if ((e.submitter as HTMLButtonElement | null)?.value !== "ok") return;
      e.preventDefault();
      if (!picker) return;
      const v = (n: string) => (form.elements.namedItem(n) as HTMLInputElement).value.trim();
      const refs = (picker.tree?.ids ?? []).map((id) => ({ extraction: picker!.name, id }));
      const unref = (form.elements.namedItem("unreferenced") as HTMLInputElement).checked;
      const body: Record<string, unknown> = { refs, unreferenced: unref || undefined, note: v("note") || undefined };
      if (isT) {
        const type = v("type");
        let expected: unknown;
        let options: string[] | undefined;
        try {
          expected = type === "table" ? parseTableRows((form.elements.namedItem("rows") as HTMLTextAreaElement).value) : type === "figure" ? undefined : v("expected") || undefined;
          options = type === "categorical" ? parseOptions(v("options")) ?? undefined : undefined;
        } catch (err) {
          return showError(`Adding the ${NOUN[this.kind]}`, err);
        }
        Object.assign(body, {
          type,
          description: v("description"),
          expected,
          comparator: type === "number" && v("comparator") !== "=" ? v("comparator") : undefined,
          unit: v("unit") || undefined,
          options,
        });
      } else Object.assign(body, { kind: v("kind"), summary: v("summary"), inputs: list(v("inputs")), produces: list(v("produces")) });
      try {
        await this.w.pkg.post(`/${this.kind}`, body);
        // Once added, the marks have served their purpose; cleared before the redraw, which shows them.
        if (marked.length) this.marked.clear();
        this.filter.hidden.delete(this.kindOf(body as unknown as Item)); // show what was just added
        dlg.close();
        this.w.render();
      } catch (err) {
        showError(`Adding the ${NOUN[this.kind]}`, err);
      }
    });
    picker = await this.sourcePicker(dlg.querySelector(".picker")!, {
      floats: true,
      presets: [],
      initial: () => (marked.length ? { sections: [], items: marked } : undefined),
    });
  }

  private async editBundle(id: string) {
    const bundle = (this.file as TargetsFile).bundles.find((b) => b.id === id);
    if (!bundle || !(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.targetEdit))) return;
    const fields = ["description", "kind", "measure", "method"] as const;
    const dialog = panel("", `<form method="dialog"><h3>Edit finding ${esc(id)}</h3>
      ${fields.map((field) => `<label>${field[0].toUpperCase() + field.slice(1)}
        <textarea name="${field}" rows="2" ${field === "description" ? "required" : ""}>${esc(bundle[field] ?? "")}</textarea>
      </label>`).join("")}
      <menu><button value="cancel" formnovalidate>Cancel</button><button value="ok" class="primary">Save</button></menu></form>`);
    const form = dialog.querySelector("form")!;
    form.addEventListener("submit", (event) => {
      if ((event.submitter as HTMLButtonElement | null)?.value !== "ok") return;
      const values = new FormData(form);
      const patch = Object.fromEntries(fields.map((field) => [field, String(values.get(field)).trim() || null]));
      void this.w.busy("edit", `Editing finding ${id}`, () => this.w.pkg.patch(`/target-bundles/${encodeURIComponent(id)}`, patch));
    });
  }

  private async generateDialog(marked?: { sections: string[]; items: string[] }) {
    if (!(await this.w.confirmPureAiEdit(this.kind === "targets" ? PURE_AI_VOIDING_LABEL.targetEdit : PURE_AI_VOIDING_LABEL.actionEdit))) return;
    this.recipes = await loadRecipes().catch((e) => {
      showError("Loading recipes", e);
      return [];
    });
    const isT = this.kind === "targets";
    const st = this.state;
    // The profile used last time, else the default; offer only models listed by its CLI.
    const defaultProfile = (this.profiles.find((p) => p.name === st.llmProfile) ?? this.profiles.find((p) => p.default) ?? this.profiles[0])?.name;
    const dlg = panel("dlg-wide", `<form method="dialog"><h3>Generate ${NOUN[this.kind]}s with an LLM</h3>
      <div class="grid2"><section class="picker"></section>
      <section>
        <p class="hint">${isT ? "The LLM reads the marked part of the text source (nothing marked: the whole document) and returns one target per reported result, with references to the sentences, tables and figures it comes from." : "The LLM turns the marked methods text (nothing marked: the whole document) into analysis steps, each linked to its passages, the input files of step 1 and the targets of step 2. Which step uses which is left to the analysis code."}</p>
        ${recipePicker(this.recipes, this.kind, "")}
        <label>LLM profile <select name="profile">${this.profiles.map((p) => `<option value="${esc(p.name)}" ${p.name === defaultProfile ? "selected" : ""}>${esc(p.name)}: ${esc(p.model || "no model")}${p.effort ? `, effort ${esc(p.effort)}` : ", no effort"}</option>`).join("")}</select></label>
        <label class="model-row" hidden>Model <select name="model"></select></label>
        <p class="hint model-notice"></p>
        <div class="claude-login" hidden><p class="hint"><span class="cli-name">Claude Code</span> is installed but not signed in.</p><button type="button" id="claude-login">Log in…</button><p class="hint login-msg"></p></div>
        <p class="hint">Command (configured in the backend): <code class="argv"></code></p><p class="hint availability"></p>
        <div class="form-row"><button type="button" class="show-prompt">Show prompt</button></div>
        <label>Extra instructions <textarea name="instructions" rows="4" placeholder="optional, e.g. only the main analyses"></textarea></label>
        <p class="hint">The selected provider receives the prompt, including paper text and source IDs. Check <b>Show prompt</b> before sending. You can review the prompt and answer later in Call details.</p>
      </section></div>
      <menu><button value="cancel" formnovalidate>Cancel</button><button value="ok" class="primary llm-action">Generate</button></menu></form>`);
    const form = dlg.querySelector("form")!;
    let recipe: string | null = null;
    bindRecipe(form, this.recipes, this.kind, (name) => recipe = name);
    const profileSel = form.querySelector<HTMLSelectElement>("[name=profile]")!;
    const modelRow = form.querySelector<HTMLElement>(".model-row")!;
    const modelSel = form.querySelector<HTMLSelectElement>("[name=model]")!;
    const claudeLogin = form.querySelector<HTMLElement>(".claude-login")!;
    const showArgv = () => {
      const profile = this.profiles.find((p) => p.name === profileSel.value);
      form.querySelector(".argv")!.textContent = profile ? commandLine(profile.argv) : "";
      form.querySelector(".availability")!.textContent = profile?.available === false ? "Executable not found. Install and sign into the CLI, or update its command (LLM button → its CLI's row → Edit…)." : "";
    };
    let models: LlmModels | undefined;
    const fillModels = () => {
      const m = models;
      if (!m) return;
      form.querySelector<HTMLElement>(".model-notice")!.textContent = "";
      const cli = cliOf(this.profiles.find((p) => p.name === profileSel.value)?.argv);
      claudeLogin.hidden = !(m.needsLogin ?? (m.claudeNeedsLogin ? ["claude"] : [])).includes(cli as LlmModel["cli"]);
      claudeLogin.querySelector(".cli-name")!.textContent = CLI_LABELS[cli] ?? cli;
      const byProv = new Map<string, LlmModel[]>();
      for (const x of m.available) if (modelCompatible(x, this.profiles.find((p) => p.name === profileSel.value)?.argv)) {
        const a = byProv.get(x.provider) ?? [];
        a.push(x);
        byProv.set(x.provider, a);
      }
      const profileModel = this.profiles.find((p) => p.name === profileSel.value)?.model;
      modelSel.required = !profileModel; // without a model of its own, the profile runs only with one picked here
      modelSel.innerHTML = `${profileModelOption(profileModel)}${[...byProv.entries()]
        .map(([p, arr]) => `<optgroup label="${esc(p)}">${arr.map((x) => `<option value="${esc(x.id)}">${esc(x.name)}</option>`).join("")}</optgroup>`)
        .join("")}`;
      modelRow.hidden = false;
      // The model chosen last time, if it's still offered and runs with the selected profile.
      if (st.llmModel && [...modelSel.options].some((x) => x.value === st.llmModel)) modelSel.value = st.llmModel;
      else if (st.llmModel) {
        st.llmModel = "";
        form.querySelector<HTMLElement>(".model-notice")!.textContent = "Saved model cleared: this profile's CLI doesn't offer it. Choose a model for this profile.";
      }
      showArgv();
    };
    profileSel.addEventListener("change", () => {
      st.llmModel = modelSel.value;
      fillModels();
      showArgv();
    });
    modelSel.addEventListener("change", () => {
      st.llmModel = modelSel.value;
      form.querySelector<HTMLElement>(".model-notice")!.textContent = "";
      showArgv();
    });
    claudeLogin.querySelector("button")!.addEventListener("click", async () => {
      try {
        claudeLogin.querySelector(".login-msg")!.textContent = `${await host.cliLogin(cliOf(this.profiles.find((p) => p.name === profileSel.value)?.argv))} Then reopen this dialog.`;
      } catch (e) {
        showError("Logging in", e);
      }
    });
    showArgv();
    host.llmModels().then((m) => { models = m; fillModels(); }).catch(() => {});
    let picker: Awaited<ReturnType<CurationStep["sourcePicker"]>> | undefined;
    /** The request, once the text source has loaded. */
    const runRequest = () => {
      const scope = picker?.tree?.scope;
      if (!picker || !scope) return undefined;
      return { extraction: picker.name, scope, recipe, instructions: (form.elements.namedItem("instructions") as HTMLTextAreaElement).value.trim(), profile: profileSel.value || undefined, model: modelSel.value ? cliModel(modelSel.value) : undefined };
    };
    form.querySelector(".show-prompt")!.addEventListener("click", () => {
      const request = runRequest();
      if (request) showPrompt(`Prompt for ${NOUN[this.kind]} generation`, () => this.w.pkg.post<PromptPreview>(`/${this.kind}/runs:preview`, request));
    });
    let submitting = false;
    form.addEventListener("submit", (e) => {
      if ((e.submitter as HTMLButtonElement | null)?.value !== "ok") return;
      e.preventDefault();
      if (submitting) return;
      const request = runRequest();
      if (!request) return; // still loading the text source
      submitting = true;
      void (async () => {
        try {
          st.scopes[`${this.kind}:${request.extraction}`] = request.scope;
          st.llmProfile = profileSel.value;
          st.llmModel = modelSel.value;
          this.w.app.save();
          dlg.close("ok");
          const run = await this.w.busy(`llm-${this.kind}`, `Generating ${NOUN[this.kind]}s with ${profileSel.value}`, () => this.w.pkg.post<LlmRun<Item>>(`/${this.kind}/runs`, request));
          if (run?.rejected?.length)
            choose("Some items were rejected", `<p>${run.entries.length} ${NOUN[this.kind]}s were added; ${run.rejected.length} ${run.rejected.length === 1 ? "item" : "items"} of the LLM's answer didn't validate and were left out:</p>${rejectedHtml(run)}`, [["ok", "OK", "primary"]]);
        } finally {
          submitting = false;
        }
      })();
    });
    picker = await this.sourcePicker(dlg.querySelector(".picker")!, { floats: isT, presets: isT ? TARGET_PRESETS : ACTION_PRESETS, initial: (name) => marked ?? st.scopes[`${this.kind}:${name}`] });
  }
}

export function verbatimNotice(findings: VerbatimFinding[], unavailable = false): string {
  if (unavailable) return '<p class="warn-inline">The copied wording check is unavailable. See the error above for details.</p>';
  if (!findings.length) return "";
  return `<details class="warn" open><summary>Copied wording needs review</summary>
    <p>Paraphrase these fields before continuing to a step that uses them.</p>
    <ul>${findings.map((f) => `<li>${esc(f.location)}${f.location.startsWith("Bundle ") ? ` <button type="button" data-edit-bundle="${esc(f.item)}">Edit finding</button>` : ""}</li>`).join("")}</ul></details>`;
}

function rejectedHtml(run: LlmRun<Item>) {
  return `<ul class="rejected">${(run.rejected ?? []).map((r) => `<li><pre>${esc(JSON.stringify(r.item, null, 1).slice(0, 600))}</pre><ul>${r.errors.map((e) => `<li class="warn-inline">${esc(e)}</li>`).join("")}</ul></li>`).join("")}</ul>`;
}

/** How the automated workflow chose what a call read, for the calls whose passages nobody picked by hand. */
const CHOSEN_BY: Partial<Record<Shown["selected_by"], { short: string; long: string }>> = {
  selection: { short: "selected passages", long: "Selected by a model before this step. The rest of the paper was left out." },
  fallback: { short: "whole document", long: "The whole document, because the passages could not be selected." },
  follow_up: { short: "passages left out before", long: "Passages that were left out at first but print numbers. They were checked for missed results." },
};

/** What a call was shown of the paper, and what was left out why. */
export function shownHtml(shown: Shown | undefined): string {
  if (!shown) return "";
  const { selection } = shown, by = CHOSEN_BY[shown.selected_by], left = selection?.left_out ?? [];
  return `<span>Shown to the model</span><div>${shown.passages.length} passages, ${shown.characters.toLocaleString("en")} characters${shown.table_cells ? "" : ", tables by caption only"}${shown.chunk ? ` · part ${shown.chunk.number} of ${shown.chunk.of}` : ""}
    ${by ? `<p class="hint">${by.long}${selection?.note ? ` ${esc(selection.note)}` : ""}${selection?.call ? ` Call <code>${esc(selection.call)}</code>.` : ""}</p>` : ""}
    ${left.length ? `<details><summary>${left.length} left out</summary><ul>${left.map((x) => `<li><code>${esc(x.id)}</code> ${esc(x.title)}: ${esc(x.reason)}</li>`).join("")}</ul></details>` : ""}</div>`;
}

function callDetails(run: LlmRun<Item>, kind: Kind) {
  const c = run.call;
  const scope = run.request.scope;
  panel("dlg-wide", `<h3>LLM ${esc(run.id)} · ${esc(kind)}</h3>
    <div class="kv">
      <span>Text source</span><span><code>${esc(run.request.extraction ?? "")}</code> · scope: ${esc(!scope || (!scope.sections?.length && !scope.items?.length) ? "whole document" : [...(scope.sections ?? []), ...(scope.items ?? [])].join(", "))}</span>
      ${shownHtml(run.request.shown)}
      <span>Profile</span><span>${esc(c.profile)} · ${esc(modelLabel(c.model, c.model_used))} · ${c.vetting && "status" in c.vetting ? "" : `effort ${esc(c.effort || "default")} · `}${vettingHtml(c.vetting)}</span>
      <span>Command</span><code>${esc(commandLine(c.argv))}</code>
      <span>When</span><span>${esc(when(c.started_at))} · ${seconds(c.duration_ms)} · exit ${c.exit_code ?? "?"}</span>
      <span>Prompt</span><span>${c.recipe ? `recipe ${esc(c.recipe.name)}${c.recipe.custom_prompt ? ", with a custom prompt" : ""}` : "unknown"}${c.instructions ? ` + instructions: ${esc(c.instructions)}` : ""}${c.output_schema ? ` · structured output (${esc(c.output_schema)})` : ""}</span>
    </div>
    <h4>Prompt</h4><textarea class="mono big" readonly>${esc(c.prompt)}</textarea>
    <h4>Answer</h4><textarea class="mono big" readonly>${esc(c.output)}</textarea>
    ${run.rejected?.length ? `<h4>Rejected items</h4>${rejectedHtml(run)}` : ""}
    <form method="dialog"><menu><button class="primary">Close</button></menu></form>`);
}

const OPTIONS_HINT = "Categorical: 2 to 8 answers the claim chooses among, separated by |, the expected one among them (e.g. favors M1 | favors M2 | no difference). Leave empty for none. Track A's assistant sees them, sorted, instead of the answer, and labels its findings with them.";
/** How the backend compares categorical answers (answer_key): ignoring case and runs of whitespace. */
const answerKey = (text: string) => text.toLowerCase().split(/\s+/).filter(Boolean).join(" ");
/** Possible answers typed as "a | b | c"; none for an empty field. Throws unless there are 2 to 8 that differ (the backend's rules). */
export const parseOptions = (raw: string): string[] | null => {
  const items = raw.split("|").map((x) => x.trim()).filter(Boolean);
  if (!items.length) return null;
  if (items.length < 2 || items.length > 8) throw new Error(`Give 2 to 8 possible answers separated by | (${items.length} given), or leave the field empty.`);
  const keys = items.map(answerKey);
  const repeated = keys.find((k, i) => keys.indexOf(k) !== i);
  if (repeated !== undefined) throw new Error(`The possible answers must differ, ignoring case and spacing ("${repeated}" is given twice).`);
  return items;
};
const tableSize = (t: Target) => `${(t.expected as string[][] | null)?.length ?? 0}×${(t.expected as string[][] | null)?.[0]?.length ?? 0}`;

const TABLE_HINT = "One row per line. Separate cells with tabs (paste from a spreadsheet), | or commas; with commas, quote a cell that contains one (\"1,234\").";
const TABLE_PLACEHOLDER = "Model\tb\tp\nA\t0.52\t< .001";

/** Table rows typed or pasted as text: one row per line (blank lines skipped, while tab-separated rows of empty cells
 * are kept), cells split on tabs if there are any, else on unquoted |, else on commas (CSV quoting, so "1,234" stays
 * one cell). Cells are trimmed. */
export function parseTableRows(text: string): string[][] {
  const raw = text.split(/\r\n?|\n/);
  const hasTab = raw.some((l) => l.includes("\t"));
  const lines = raw.filter((l) => l.trim() || (hasTab && l.includes("\t")));
  const sep = hasTab ? "\t" : lines.some(hasUnquotedPipe) ? "|" : ",";
  const rows = lines
    .filter((l) => !(sep === "|" && /^[\s|:]*-[\s|:-]*$/.test(l))) // a Markdown header rule
    .map((l) => (sep === "," ? csvCells(l) : (sep === "|" ? l.trim().replace(/^\|/, "").replace(/\|$/, "") : l).split(sep)).map((c) => c.trim()));
  if (!rows.some((row) => row.some(Boolean))) throw new Error(`A table target needs at least one non-blank cell. ${TABLE_HINT}`);
  return rows;
}

function hasUnquotedPipe(line: string): boolean {
  let quoted = false;
  let cellStart = true;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (quoted) {
      if (ch === '"' && line[i + 1] === '"') i++;
      else if (ch === '"') quoted = false;
    } else if (ch === '"' && cellStart) quoted = true;
    else if (ch === "|") return true;
    else if (ch === ",") cellStart = true;
    else if (ch.trim()) cellStart = false;
  }
  return false;
}

function csvCells(line: string): string[] {
  const out: string[] = [];
  let cell = "";
  let quoted = false;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (quoted) {
      if (ch === '"' && line[i + 1] === '"') (cell += '"'), i++;
      else if (ch === '"') quoted = false;
      else cell += ch;
    } else if (ch === '"' && !cell.trim()) (quoted = true), (cell = "");
    else if (ch === ",") out.push(cell), (cell = "");
    else cell += ch;
  }
  if (quoted) throw new Error("Unclosed quoted cell in table row.");
  out.push(cell);
  return out;
}

const csvQuote = (c: string) => (c === "" || /[,"|]/.test(c) ? `"${c.replace(/"/g, '""')}"` : c);

/** Rows as editable text: tab-separated when multi-column, or CSV-quoted single-column lines so round-tripping
 * preserves commas, pipes, quotes and empty rows. */
export const tableText = (rows: string[][]) =>
  rows.some((r) => r.length > 1) ? rows.map((r) => r.join("\t")).join("\n") : rows.map((r) => csvQuote(r[0] ?? "")).join("\n");

/** Ask for a target's expected value in the form its type takes: the number as printed (with an operator if the paper
 * states a bound), text, or table rows; a figure has none (null, without asking). Undefined when cancelled. */
function expectedDialog(type: string, id: string, t: Target): Promise<unknown> {
  if (type === "figure") return Promise.resolve(null);
  const table = type === "table";
  const bound = type === "number" && t.type === "number" && t.comparator && t.comparator !== "=" ? `${t.comparator} ` : "";
  const initial = table ? (Array.isArray(t.expected) ? tableText(t.expected) : "") : Array.isArray(t.expected) ? "" : `${bound}${t.printed ?? t.expected ?? ""}`;
  const hint = table ? TABLE_HINT : type === "number" ? "The number as printed, with its trailing zeroes (they set the precision) and an operator if the paper states a bound, e.g. < .001." : "The result as the paper states it.";
  return new Promise((resolve) => {
    let result: unknown;
    const dlg = panel("dlg-confirm", `<form method="dialog"><h3>${esc(id)}: expected ${esc(type === "categorical" ? "text" : type === "table" ? "table" : "number")}</h3>
      <p class="hint">${esc(hint)}</p>
      ${table ? `<textarea name="v" rows="8" cols="50" class="mono" placeholder="${esc(TABLE_PLACEHOLDER)}">${esc(initial)}</textarea>` : `<input name="v" value="${esc(initial)}" size="30" />`}
      <p class="warn-inline err"></p>
      <menu><button value="cancel" formnovalidate>Cancel</button><button value="ok" class="primary">Save</button></menu></form>`);
    const form = dlg.querySelector("form")!;
    form.addEventListener("submit", (e) => {
      if ((e.submitter as HTMLButtonElement | null)?.value !== "ok") return;
      const raw = (form.elements.namedItem("v") as HTMLInputElement).value;
      try {
        if (table) result = parseTableRows(raw);
        else if (raw.trim()) result = raw.trim();
        else throw new Error(type === "number" ? "Enter the number as printed." : "Enter the expected text.");
      } catch (err) {
        e.preventDefault();
        form.querySelector(".err")!.textContent = (err as Error).message;
      }
    });
    dlg.addEventListener("close", () => resolve(result));
  });
}

/** Why a row is left out: its run's reason when the whole run is (falling back to its own), else its own. */
function leftOutReason(r: { entry?: LlmEntry<Item>; run?: LlmRun<Item> }): string {
  // as the backend's left_out_reason: the run's reason when the whole run is left out, else (or when it gave none) the entry's
  return (r.run?.disabled ? r.run.disabled_reason : null) || (r.entry?.disabled ? r.entry.disabled_reason : null) || "";
}

/** The numbers a person wants to link, by key. Null: cancelled. */
function askKeys(): Promise<string[] | null> {
  return new Promise((resolve) => {
    const dlg = panel("dlg-confirm", `<form method="dialog"><h3>Link numbers</h3>
      <p>Name two or more numbers that report the same result.</p>
      <label>Numbers <input name="keys" placeholder="T001, T006[3,1]" autocomplete="off" spellcheck="false" /></label>
      <p class="hint">A target's ID, or for a table cell the table's ID with row and column, counted from 0: <code>T006[3,1]</code>. Add <code>#1</code> for the second number in a cell.</p>
      <p class="warn-inline" role="alert"></p>
      <menu><button value="cancel" formnovalidate>Cancel</button><button value="ok" class="primary" aria-disabled="true">Link</button></menu></form>`);
    const input = dlg.querySelector("input")!;
    const ok = dlg.querySelector<HTMLButtonElement>("button.primary")!;
    const note = dlg.querySelector<HTMLElement>("[role=alert]")!;
    const problem = () => {
      const { keys, bad } = parseKeys(input.value);
      return bad.length ? `Not a number's ID: ${bad.join(", ")}.` : keys.length < 2 ? "Name at least two numbers, such as T001, T006[3,1]." : "";
    };
    input.addEventListener("input", () => {
      ok.setAttribute("aria-disabled", String(!!problem()));
      if (!problem()) note.textContent = "";
    });
    ok.addEventListener("click", (e) => {
      if (!problem()) return;
      e.preventDefault();
      note.textContent = problem();
    });
    dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok" ? parseKeys(input.value).keys : null));
  });
}

/** An optional reason for leaving targets out; "" when none is given, null when cancelled. */
function askReason(title: string, messageHtml: string): Promise<string | null> {
  return new Promise((resolve) => {
    const dlg = panel("dlg-confirm", `<h3>${esc(title)}</h3><div>${messageHtml}</div>
      <label class="small">Reason (optional) <input type="text" maxlength="500" placeholder="e.g. a robustness check, outside the main claims" style="width:100%"></label>
      <menu><button value="cancel">Cancel</button><button value="ok" class="primary">Leave out</button></menu>`);
    const input = dlg.querySelector("input")!;
    input.focus();
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") dlg.close("ok"); });
    dlg.querySelectorAll<HTMLButtonElement>("menu button").forEach((b) => b.addEventListener("click", () => dlg.close(b.value)));
    dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok" ? input.value.trim() : null));
  });
}
