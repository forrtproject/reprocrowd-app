// The paper's main claims, as the Targets step shows them: a foldable list, a card next to each quote in the reader, and a badge on
// the targets that directly support one. Advice: no comparison or verdict depends on them.
import type { ClaimEstimate, ClaimPassage, MainClaim, MainClaims, Ref } from "../types";
import { esc, trunc } from "../util";
import type { AlignedFlag, AlignedItem } from "./aligned";
import { parseKeys } from "./same-results";

const count = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
export const claimName = (index: number) => `Claim ${index + 1}`;

/** What the list says when folded. */
export function claimsSummary(r: MainClaims): string {
  if (!r.claims.length) return r.search ? (r.removed.length ? "None left" : "The model found none") : "Not searched yet";
  const bare = r.claims.filter((c) => !c.direct.length).length;
  return [count(r.claims.length, "claim"), bare && `${bare} without a supporting target`].filter(Boolean).join(" · ");
}

function estimateHtml(e: ClaimEstimate): string {
  const what = e.printed ? `<b>${esc(e.printed)}</b> <span class="muted">${esc(e.key)} · ${esc(e.place)}, ${esc(trunc(e.description, 110))}</span>` : `<b>${esc(e.key)}</b> <span class="muted">${esc(trunc(e.description, 110))}</span>`;
  return `<li title="${esc(e.description)}">${what}${e.through ? ` <span class="badge mc-through" title="${esc(`The claim names ${e.through}. This number is linked to it as the same result, and such a link can be wrong.`)}">via ${esc(e.through)}</span>` : ""}</li>`;
}

/** What supports a claim, or that nothing does. */
function supportHtml(c: MainClaim): string {
  const places = c.not_extracted.map((p) => `<li>${esc(p.place)}: <span class="muted">“${esc(trunc(p.text, 160))}”</span></li>`).join("");
  return `${c.direct.length ? `<div class="small">Directly supported by</div><ul>${c.direct.map(estimateHtml).join("")}</ul>` : places ? "" : `<div class="small">${c.by_person ? "No supporting number is linked." : "No number in the paper was found that directly supports this."}</div>`}
    ${places ? `<div class="small warn-inline">The paper reports a number for this that isn't a target yet, in</div><ul>${places}</ul>` : ""}
    ${c.context.length ? `<details class="small"><summary>${count(c.context.length, "related result")}</summary><ul>${c.context.map(estimateHtml).join("")}</ul></details>` : ""}`;
}

/** The buttons of a claim, in the list (`mc`) or on its card (`act`, passed on by the reader). */
function buttons(c: MainClaim, attr: "mc" | "act"): string {
  const b = (act: string, label: string, name: string, hint: string) => `<button type="button" data-${attr}="${act}" ${attr === "act" ? `data-claim="${esc(c.id)}"` : ""} title="${hint}" aria-label="${name}">${label}</button>`;
  return b("edit", "Edit", "Edit claim", "Change its sentences or what supports it") + (c.corrected ? b("restore", "↺", "Restore the model's claim", "Go back to the model's version") : "") + b("remove", "✕", "Remove claim", "This isn't a main claim");
}

const byHand = (c: MainClaim) => (c.by_person ? `<span class="badge edited" title="${c.corrected ? "You corrected the model's version" : "You added this claim"}">${c.corrected ? "edited" : "by hand"}</span>` : "");
const quoteHtml = (q: ClaimPassage) => `<div><q>${esc(q.text)}</q> <span class="muted small">${esc(q.place)}</span></div>`;

/** The foldable list. `busy`: a search is running. */
export function mainClaimsHtml(r: MainClaims, open: boolean, busy: boolean): string {
  const claim = (c: MainClaim, i: number) => `<div class="sr-group mc-claim" data-claim="${esc(c.id)}"><div class="sr-head"><b>${claimName(i)}</b>${byHand(c)}<span class="spacer"></span>${buttons(c, "mc")}</div>
    ${c.quotes.map(quoteHtml).join("")}${supportHtml(c)}</div>`;
  const removed = r.removed.map((c) => `<div class="sr-group" data-claim="${esc(c.id)}"><div class="sr-head"><span class="muted">${esc(trunc(c.quotes.map((q) => q.text).join(" "), 160))}</span><span class="spacer"></span><button type="button" data-mc="restore">Undo</button></div></div>`).join("");
  return `<details class="same-results main-claims" ${open ? "open" : ""}><summary><b>Main claims</b> <span class="muted">${esc(claimsSummary(r))}</span>${r.stale ? ` <span class="warn-inline">${r.changed_targets.length ? `${count(r.changed_targets.length, "target")} new or changed since the search` : "something they rest on changed, so search again"}</span>` : ""}</summary>
    <p class="hint">What the paper mainly concludes, in its own words, and the targets that state the numbers behind it. A model picks at most five claims and can be wrong. They change no comparison or verdict.</p>
    <div class="form-row"><button type="button" data-mc="find" class="llm-action" ${busy ? `aria-busy="true" disabled` : ""}>${busy ? "Searching…" : r.search ? "Search again…" : "Find main claims…"}</button><button type="button" data-mc="add">+ Add claim…</button>${busy ? `<span role="status"><span class="spinner"></span> The model is reading the paper. This can take a few minutes.</span>` : ""}</div>
    ${r.claims.map(claim).join("")}
    ${removed ? `<h4>Removed by you</h4>${removed}` : ""}
  </details>`;
}

/** The claims as cards next to their quotes. */
export function claimItems(r: MainClaims | undefined, extraction: string | null | undefined): AlignedItem[] {
  return (r?.claims ?? []).map((c, i) => ({
    id: claimName(i),
    kind: "claim",
    anchors: c.quotes.filter((q) => q.extraction === extraction).map((q) => q.id),
    label: `${claimName(i)}, main claim`,
    html: `<div class="al-card-head"><b>${claimName(i)}</b><span class="badge al-kind">main claim</span>${byHand(c)}<span class="spacer"></span>${buttons(c, "act")}</div>
      <div class="al-desc">${esc(trunc((c.quotes.find((q) => q.extraction === extraction) ?? c.quotes[0])?.text ?? "", 160))}</div>${supportHtml(c)}`,
  }));
}

/** The badge of a target that directly supports a main claim, also through one of its cells. */
export function claimFlags(r: MainClaims | undefined, target: string): AlignedFlag[] {
  const found = (r?.claims ?? []).flatMap((c, i) => {
    const mine = c.direct.filter((e) => e.target === target);
    return mine.length ? [{ name: claimName(i), quote: c.quotes[0]?.text ?? "", through: mine.every((e) => e.through) ? mine[0].through! : null }] : [];
  });
  if (!found.length) return [];
  const through = found.every((f) => f.through) ? found[0].through : null;
  return [{ key: "main-claim", act: "claims", label: through ? `main claim, via ${through}` : "main claim",
    hint: found.map((f) => `${f.through ? `Linked as the same result as ${f.through}, which directly supports` : "Directly supports"} ${f.name}: ${f.quote}`).join("\n") }];
}

export interface ClaimForm { quotes: string; direct: string; context: string; not_extracted: string }
export interface ClaimBody { quotes: Ref[]; direct: string[]; context: string[]; not_extracted: Ref[] }

/** Passages typed by a person: sec1.p2.s1, or EXTRACTION#ID for another text than `extraction`. */
export function parsePassages(text: string, extraction: string): Ref[] {
  return [...new Set(text.split(/[\s,;]+/).filter(Boolean))].map((p) => {
    const at = p.indexOf("#");
    return at < 0 ? { extraction, id: p } : { extraction: p.slice(0, at), id: p.slice(at + 1) };
  });
}

/** Refs as the form shows them. */
export const passagesText = (refs: Ref[], extraction: string) => refs.map((r) => (r.extraction === extraction ? r.id : `${r.extraction}#${r.id}`)).join(", ");

/** What is wrong with the form, or the request it stands for. */
export function readClaim(f: ClaimForm, extraction: string): { problem: string; body: ClaimBody } {
  const direct = parseKeys(f.direct);
  const context = parseKeys(f.context);
  const bad = [...direct.bad, ...context.bad, ...[...direct.keys, ...context.keys].filter((k) => k.includes("#"))];
  const both = direct.keys.filter((k) => context.keys.includes(k));
  const body = { quotes: parsePassages(f.quotes, extraction), direct: direct.keys, context: context.keys, not_extracted: parsePassages(f.not_extracted, extraction) };
  const problem = !body.quotes.length ? "Name at least one sentence that states the claim, such as sec1.p1.s3."
    : bad.length ? `Not a target or a table cell: ${bad.join(", ")}.`
    : both.length ? `${both.join(", ")} can't be both direct support and a related result.` : "";
  return { problem, body };
}
