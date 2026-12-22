// How well the paper specifies each analysis step, as the plan step shows it: a badge on each step's card, and a foldable list of the
// decisions (settings) behind it, where a person can settle or correct them. Advice: no comparison or verdict depends on it.
import type { SettingAssumption, SettingLabel, StepSetting, StepSettings } from "../types";
import { esc } from "../util";
import type { AlignedFlag } from "./aligned";

/** From the least to the most certain. The words carry the meaning; the colour only repeats it. */
export const LABELS: Record<SettingLabel, { hint: string; card: string }> = {
  unspecified: { hint: "The paper doesn't settle this", card: "The paper doesn't settle every decision in this step" },
  assumed: { hint: "The paper doesn't settle this; someone chose a value", card: "Decisions that the paper leaves open were settled by a person, the data or the coding agent" },
  unambiguous: { hint: "The paper states this", card: "The paper states every decision that was found in this step" },
};
const CHOSEN_BY = { person: "Your choice", data: "From the data", agent: "The coding agent assumed" } as const;

const count = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
const ofLabel = (r: StepSettings, label: SettingLabel, step?: string) => r.settings.filter((s) => s.label === label && (!step || s.actions.includes(step)));

/** The badge on a step's card: the label of its least certain setting. */
export function flagsOf(r: StepSettings | undefined, step: string): AlignedFlag[] {
  const label = r?.steps[step];
  if (!r || !label) return [];
  const these = ofLabel(r, label, step);
  return [{ key: label, act: "settings", label: label === "unambiguous" ? label : `${these.length} ${label}`,
    hint: `${LABELS[label].card}${label === "unambiguous" ? "." : `:\n${these.map((s) => `– ${s.question}`).join("\n")}`}` }];
}

/** What the list says when folded. */
export function settingsSummary(r: StepSettings): string {
  if (!r.search && !r.settings.length) return r.unpredicted.length ? `Not searched yet · ${count(r.unpredicted.length, "assumption")} in the code` : "Not searched yet";
  const parts = (Object.keys(LABELS) as SettingLabel[]).map((l) => [ofLabel(r, l).length, l] as const).filter(([n]) => n).map(([n, l]) => `${n} ${l}`);
  return parts.join(" · ") || "No decisions found";
}

const where = (a: SettingAssumption) => `<span class="muted">${esc(a.path)}, line ${a.line}</span>`;

function settingHtml(s: StepSetting): string {
  const chosen = s.value === null || s.value === undefined ? "" : s.stated ? `<div>${esc(s.value)}</div>` : s.chosen_by === "agent" ? "" : `<div>${CHOSEN_BY[s.chosen_by!]}: <b>${esc(s.value)}</b></div>`;
  const options = s.stated || s.chosen_by === "person" ? [] : s.options;
  return `<li class="ss-item" data-setting="${esc(s.id)}"><div class="ss-head"><span class="badge ss-${s.label}" title="${LABELS[s.label].hint}">${s.label}</span><span class="ss-q">${esc(s.question)}</span>
      <span class="muted small">${esc(s.id)} · ${esc(s.actions.join(", "))}</span>${s.reviewed ? `<span class="badge edited" title="Kept when you search again">yours</span>` : ""}
      ${s.changed_steps.length ? `<span class="warn-inline small" title="The question may no longer apply. Search again to check.">${s.changed_steps.length === s.actions.length ? "" : `${esc(s.changed_steps.join(", "))} `}changed since the search</span>` : ""}</div>
    ${chosen}${s.stated ? `<div class="muted">“${esc(s.stated.quote)}” <span class="small">(${esc(s.stated.ref.id)})</span></div>` : ""}
    ${s.assumptions.map((a) => `<div>${CHOSEN_BY.agent}: <b>${esc(a.text)}</b> ${where(a)}</div>`).join("")}
    ${s.detail ? `<div class="muted">${esc(s.detail)}</div>` : ""}
    <div class="ss-actions">${options.map((o, i) => `<button type="button" data-ss="use" data-option="${i}" title="Settle it this way">${esc(o)}</button>`).join("")}
      <button type="button" data-ss="edit">${s.stated || s.chosen_by === "person" ? "Edit…" : "Settle or edit…"}</button>
      ${s.reviewed ? `<button type="button" data-ss="reset" title="Go back to what the search found; a decision you added is deleted">Undo my changes</button>` : ""}
      <button type="button" data-ss="remove" title="This is no decision for this analysis">Not relevant</button></div></li>`;
}

/** The foldable list. `only`: the label it is limited to; `busy`: a search is running; `steps`: the plan's steps, in order. */
export function settingsHtml(r: StepSettings, o: { open: boolean; busy: boolean; only: SettingLabel | null; steps: { id: string; summary: string }[] }): string {
  if (!o.steps.length && !r.settings.length) return "";
  const order = Object.keys(LABELS) as SettingLabel[];
  const labels = order.filter((l) => ofLabel(r, l).length);
  const only = o.only && labels.includes(o.only) ? o.only : null;
  const shown = only ? ofLabel(r, only) : r.settings;
  const groups = o.steps.map((a) => ({ a, items: shown.filter((s) => s.actions[0] === a.id).sort((x, y) => order.indexOf(x.label) - order.indexOf(y.label)) })).filter((g) => g.items.length);
  const filter = labels.length > 1 ? `<div class="seg" role="group" aria-label="Which decisions to show">${[null, ...labels].map((l) => `<button type="button" data-ss="only" data-label="${l ?? ""}" class="${only === l ? "on" : ""}" aria-pressed="${only === l}">${l ?? "All"} ${l ? ofLabel(r, l).length : r.settings.length}</button>`).join("")}</div>` : "";
  const loose = only ? [] : r.unpredicted;
  const stale = r.stale ? ` <span class="warn-inline">${r.changed_steps.length ? `${count(r.changed_steps.length, "step")} new or changed since the search` : "the paper's text or the prompt has changed since the search"}</span>` : "";
  return `<details class="same-results step-settings" ${o.open ? "open" : ""}><summary><b>How well the paper specifies the steps</b> <span class="muted">${esc(settingsSummary(r))}</span>${stale}</summary>
    <p class="hint">Decisions that whoever codes a step has to make. A model looks for them without seeing the paper's results or the expected values. It can miss some and list trivial ones, and nothing here changes a comparison. The coding agent is told which of the listed ones are open, and what you or the data settled.</p>
    <div class="form-row"><button type="button" data-ss="find" class="llm-action" ${o.busy ? `aria-busy="true" disabled` : ""}>${o.busy ? "Searching…" : r.search ? "Search again…" : "Find open decisions…"}</button><button type="button" data-ss="add">Add a decision…</button>${filter}</div>
    ${groups.map((g) => `<h4>${esc(g.a.id)} <span class="muted">${esc(g.a.summary)}</span></h4><ul class="ss-list">${g.items.map(settingHtml).join("")}</ul>`).join("")}
    ${loose.length ? `<h4>${r.settings.length ? "Other assumptions" : "Assumptions"} in the code</h4><ul class="ss-list">${loose.map((a) => `<li class="ss-item">${a.action ? `<b>${esc(a.action)}</b> ` : ""}${esc(a.text)} ${where(a)}</li>`).join("")}</ul>` : ""}
    ${!only && r.removed.length ? `<h4>Not relevant</h4><ul class="ss-list">${r.removed.map((s) => `<li class="ss-item" data-setting="${esc(s.id)}"><span class="muted">${esc(s.question)}</span> <button type="button" data-ss="restore">Restore</button></li>`).join("")}</ul>` : ""}
  </details>`;
}

export type Settled = "open" | "chosen" | "stated";
export interface SettingForm { actions: string[]; aspect: string; question: string; settled: Settled; value: string; detail: string; quote: string; passage: string }

/** Why the form can't be saved yet; empty when it can. */
export function formProblem(f: SettingForm): string {
  if (!f.question.trim()) return "Say what has to be decided.";
  if (!f.actions.length) return "Choose at least one step.";
  if (f.settled === "chosen" && !f.value.trim()) return "Say what was chosen.";
  if (f.settled === "stated" && !(f.quote.trim() && f.passage.trim())) return "Copy the words from the paper and give the passage's ID, such as sec2.p1.s2. If you mark the sentence in the text first, both are filled in.";
  return "";
}

/** The form as the API takes it. */
export function formBody(f: SettingForm, extraction: string) {
  return {
    actions: f.actions, aspect: f.aspect, question: f.question.trim(), detail: f.detail.trim() || null,
    value: f.settled === "open" ? null : f.value.trim() || null,
    stated: f.settled === "stated" ? { ref: { extraction, id: f.passage.trim() }, quote: f.quote.trim() } : null,
  };
}
