// The numbers that report the same result, as the Targets step shows them: a foldable list with the contradictions first in each part,
// and a line on each target's card. The links decide no comparison; the plan and the code compute a linked result once.
import type { LinkedGroup, LinkedNumber, SameResults } from "../types";
import { esc } from "../util";

const AGREEMENT = {
  same: ["", ""],
  rounded: ["rounded", "The same number, printed less precisely or as a bound"],
  conflict: ["values differ", "These can't all be right, so the paper reports this result inconsistently. Each is still compared by itself."],
} as const;

const value = (m: LinkedNumber) => `${m.comparator && m.comparator !== "=" ? `${m.comparator} ` : ""}${m.printed}`;

/** One number: its value, and where the paper prints it. */
function numberHtml(m: LinkedNumber): string {
  return `<b>${esc(value(m))}</b> <span class="muted" title="${esc(m.description)}">${esc(m.target)} · ${esc(m.place)}${m.row === null || m.row === undefined ? "" : `, ${esc(m.description)}`}</span>`;
}

function groupHtml(g: LinkedGroup, index: number, unsure: boolean): string {
  const [label, hint] = AGREEMENT[g.agreement];
  const parts = g.members.map((m) => `<li>${numberHtml(m)}${unsure || g.members.length < 3 ? "" : ` <button type="button" data-sr="split" data-key="${esc(m.key)}" title="This number reports another result than the rest" aria-label="Separate ${esc(m.key)} from the others">Separate</button>`}</li>`).join("");
  const actions = unsure
    ? `<button type="button" data-sr="same">Same result</button><button type="button" data-sr="different">Different results</button>`
    : `${g.by_person ? `<button type="button" data-sr="undo" title="Go back to what the last search found">Undo my links</button>` : ""}<button type="button" data-sr="different" title="None of these numbers reports the same result as another one here">Separate all</button>`;
  return `<div class="sr-group" data-list="${unsure ? "unsure" : "linked"}" data-index="${index}">
    <div class="sr-head"><span>${esc(g.quantity || g.members[0].description)}</span>${label ? `<span class="badge sr-${g.agreement}" title="${esc(hint)}">${label}</span>` : ""}${g.by_person ? `<span class="badge edited" title="You linked numbers here">by hand</span>` : ""}<span class="spacer"></span>${actions}</div>
    <ul>${parts}</ul></div>`;
}

const count = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/** What the list says when folded. */
export function summaryText(r: SameResults): string {
  if (!r.search && !r.linked.length) return "Not searched yet";
  const differ = r.linked.filter((g) => g.agreement === "conflict").length;
  return [count(r.linked.length, "result printed more than once", "results printed more than once"), differ && `${differ} with values that differ`, r.unsure.length && `${r.unsure.length} uncertain`].filter(Boolean).join(" · ");
}

/** The foldable list. `busy`: a search is running. */
export function sameResultsHtml(r: SameResults, open: boolean, busy: boolean): string {
  if (r.numbers < 2 && !r.separated.length) return "";
  const first = (groups: LinkedGroup[]) => groups.map((g, i) => [g, i] as const).sort(([a], [b]) => Number(b.agreement === "conflict") - Number(a.agreement === "conflict"));
  const section = (title: string, html: string) => (html ? `<h4>${title}</h4>${html}` : "");
  return `<details class="same-results" ${open ? "open" : ""}><summary><b>Same results</b> <span class="muted">${esc(summaryText(r))}</span>${r.stale ? ` <span class="warn-inline">${r.changed_targets.length ? `${count(r.changed_targets.length, "target")} new or changed since the search` : "search again to use the current method"}</span>` : ""}</summary>
    <p class="hint">A paper often prints one result in several places. Linked numbers are computed once, and each is still compared with the paper by itself. The model matches them by meaning, without seeing the values. Numbers it isn't sure about are linked only if you say so.</p>
    <div class="form-row"><button type="button" data-sr="find" class="llm-action" ${busy ? `aria-busy="true" disabled` : ""}>${busy ? "Searching…" : r.search ? "Search again…" : "Find same results…"}</button><button type="button" data-sr="link">Link numbers…</button>${busy ? `<span role="status"><span class="spinner"></span> The model is reading the sentences and tables. This can take a few minutes.</span>` : ""}</div>
    ${section("Uncertain", first(r.unsure).map(([g, i]) => groupHtml(g, i, true)).join(""))}
    ${section("Linked", first(r.linked).map(([g, i]) => groupHtml(g, i, false)).join(""))}
    ${section("Separated by you", r.separated.map(([a, b]) => `<div class="sr-group"><div class="sr-head"><span>${esc(a)} and ${esc(b)}</span><span class="spacer"></span><button type="button" data-sr="unseparate" data-key="${esc(a)}" data-other="${esc(b)}">Undo</button></div></div>`).join(""))}
  </details>`;
}

/** Where else the paper prints a number target's result or a table's numbers, for the target's card. */
export function alsoHtml(r: SameResults | undefined, target: string): string {
  const groups = r?.linked.filter((g) => g.members.some((m) => m.target === target)) ?? [];
  if (!groups.length) return "";
  const group = groups.find((g) => g.members.some((m) => m.key === target));
  if (!group) { // a table: its linked numbers are in the list above
    const elsewhere = [...new Set(groups.flatMap((g) => g.members.map((m) => m.target)))].filter((id) => id !== target);
    const differ = groups.filter((g) => g.agreement === "conflict").length;
    return `<div class="small sr-also">Same results: ${count(groups.length, "result")} of this table printed more than once${elsewhere.length ? ` <span class="muted">(also in ${esc(elsewhere.join(", "))})</span>` : ""}${differ ? ` <span class="badge sr-conflict" title="${esc(AGREEMENT.conflict[1])}">${differ} with values that differ</span>` : ""}</div>`;
  }
  const others = group.members.filter((m) => m.key !== target);
  return `<div class="small sr-also">Same result: ${others.map((m) => `${esc(value(m))} <span class="muted" title="${esc(m.description)}">(${esc(m.target)}, ${esc(m.place)})</span>`).join(", ")}${group.agreement === "conflict" ? ` <span class="badge sr-conflict" title="${esc(AGREEMENT.conflict[1])}">${AGREEMENT.conflict[0]}</span>` : ""}</div>`;
}

/** Keys typed by a person: T001, T006[3,1]. Commas inside brackets don't separate. `bad`: the parts that aren't a key. */
export function parseKeys(text: string): { keys: string[]; bad: string[] } {
  const parts = text.toUpperCase().replace(/\s*([[\]])\s*/g, (_, b) => (b === "]" ? "] " : "[")).replace(/\[[^\]]*\]/g, (cell) => cell.replace(/\s/g, "")).replace(/\] #/g, "]#")
    .split(/(?:[\s;]|,(?![^[]*\]))+/).filter((p) => p && p !== "AND");
  const ok = (p: string) => /^T\d{3,}(\[\d+,\d+\](#\d+)?)?$/.test(p);
  return { keys: [...new Set(parts.filter(ok))], bad: parts.filter((p) => !ok(p)) };
}

/** The decision a button in the list stands for. */
export function decisionOf(r: SameResults, button: HTMLElement): { action: "same" | "different" | "undo"; members: string[]; others?: string[] } | null {
  const act = button.dataset.sr;
  if (act === "unseparate") return { action: "undo", members: [button.dataset.key!, button.dataset.other!] };
  const box = button.closest<HTMLElement>("[data-list]");
  if (!box) return null;
  const members = r[box.dataset.list as "linked" | "unsure"][Number(box.dataset.index)].members.map((m) => m.key);
  if (act === "split") return { action: "different", members: [button.dataset.key!], others: members.filter((k) => k !== button.dataset.key) };
  if (act === "same" || act === "different" || act === "undo") return { action: act, members };
  return null;
}
