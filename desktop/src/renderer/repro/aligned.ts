// The paper with extracted items aligned next to it, like comments in the margin. Each item (a target, or an
// analysis step) is a card at the height of the first passage it refers to; cards that would overlap move down. A
// passage is tinted in the colour of its items' kind: lightly at rest, more when pointed at, most for the active card.
// Hovering a card lights up its passages, hovering a passage its cards. Lines in the gutter join only the hovered and
// the active card to their passages: with a line for every card, none could be followed. Next to each passage the gutter
// has a chip with its items' ids ("T028 +14"); pressing it steps through them. The legend names the kinds and hides or
// shows their items everywhere at once (filter.ts).
// The focused view leaves only the passages in sight, with their headings and a sentence of context on each side
// (focus.ts); buttons in the gaps bring the skipped text back.
// Clicking sentences (or figures and tables) marks them; the step offers to add an item or run the LLM on the marks.
// Items that refer to no passage of this text are listed above the cards.
// With many items on one paragraph the pushed-down cards end up far from it, so one card at a time can be active
// (clicked, focused, or stepped to with Previous/Next or the j/k keys): it sits level with its passage, and the cards
// before it stack upward instead of pushing it down. The active card survives redraws (the step keeps its id).
import { paperHtml, readerDoc } from "../paper";
import type { Document } from "../types";
import { esc } from "../util";
import { type Filter, legend, noFilter, shows, toggle } from "./filter";
import { sharedLevels } from "./findings";
import { focusPlan } from "./focus";
import { byPassage, chipNext, chipText, findPrinted } from "./passages";

/** Whether `a` comes before `b` in the document. */
const before = (a: HTMLElement, b: HTMLElement) => a !== b && !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

export interface AlignedItem {
  id: string;
  /** Ids of the elements of the text the item refers to (sentences, paragraphs, sections, figures, tables). */
  anchors: string[];
  /** What sort of item it is (a target's type, a step's kind): its colour, `--kind-<kind>` in style.css. */
  kind: string;
  /** The number as the paper prints it, underlined where it stands in the item's passages. */
  printed?: string;
  /** Remarks about the item, such as "main claim", shown as badges on its card. */
  flags?: AlignedFlag[];
  /** The groups the item is in, outermost first: the first card of a group in reading order gets its title (HTML) on top. */
  groups?: { id: string; title: string }[];
  /** The card's inner HTML. */
  html: string;
  /** Not used: left out of the reproduction, but still listed. */
  unused?: boolean;
  /** The card's accessible name, e.g. its heading in words (default: the id). */
  label?: string;
}

export interface AlignedFlag {
  key: string;
  label: string;
  /** What the flag means, as a tooltip. */
  hint?: string;
  /** Pressing it does this (passed to onCard). */
  act?: string;
}

export interface AlignedOptions {
  doc: Document | undefined;
  meta: any;
  items: AlignedItem[];
  marked: Set<string>;
  /** The marks changed (clicks in the text). */
  onMark(): void;
  /** Bar shown while something is marked: buttons with data-act are passed to onBar. */
  barHtml(n: number): string;
  onBar(act: string): void;
  /** Clicks on [data-act] elements inside a card. */
  onCard(id: string, act: string, el: HTMLElement): void;
  unlinkedLabel: string;
  /** Where the legend goes, the order of the kinds in it, and what it hides (kept by the step, changed in place). */
  legend: HTMLElement;
  kinds: string[];
  filter: Filter;
  /** Show only the passages and their context, and the gaps opened there (kept by the step, changed in place). */
  focused: boolean;
  gaps: Set<string>;
  /** The active card's id, kept by the step across redraws (e.g. after an edit). */
  active?: string | null;
  onActive?(id: string | null): void;
}

const GAP = 8;

/** Scrolling that glides, unless the system asks for less motion. */
const glide = (): ScrollBehavior => (matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth");

/** Whether focus last moved by Tab or by a pointer, to tell a card reached by Tab from one clicked. Keys pressed in a
 *  dialog don't count: closing it hands focus back to the button that opened it, which is no choice of card. */
let lastInput: "keyboard" | "pointer" = "pointer";
/** The page-wide key listener of the view shown in each element. */
const viewKeys = new WeakMap<HTMLElement, AbortController>();
globalThis.addEventListener?.("keydown", (e: KeyboardEvent) => { // absent where the contract tests load this module
  if (e.key === "Tab" && !(e.target as Element | null)?.closest?.("dialog")) lastInput = "keyboard";
}, true);
globalThis.addEventListener?.("pointerdown", () => (lastInput = "pointer"), true);

export class AlignedView {
  private grid!: HTMLElement;
  private side!: HTMLElement;
  private svg!: SVGSVGElement;
  private resize?: ResizeObserver;
  private frame = 0;
  private active: string | null;
  /** Linked items in reading order (by their first passage), for Previous/Next. */
  private order: string[] = [];
  private laidOut = false;
  /** The cards lit up by the pointer. */
  private hotIds: string[] = [];
  /** The kind whose colour each passage has at rest. */
  private kinds = new Map<HTMLElement, string>();
  /** The passage whose chip made the active card active: the card goes there, not to its item's first passage. */
  private at: HTMLElement | null = null;
  /** Where each linked card's line ends, at the card. */
  private ends = new Map<string, number>();
  /** The chips in reading order, with their items. Passages of a collapsed section share the chip at its heading. */
  private chips: { el: HTMLElement; at: HTMLElement; ids: string[] }[] = [];
  /** The items each underlined value belongs to. */
  private values = new Map<HTMLElement, string[]>();
  /** Ends the page-wide key listener. */
  private keys = new AbortController();

  constructor(private root: HTMLElement, private o: AlignedOptions) {
    const linked = o.items.filter((i) => i.anchors.length);
    const unlinked = o.items.filter((i) => !i.anchors.length);
    this.active = linked.some((i) => i.id === o.active) ? o.active! : null;
    if (o.active && !this.active) o.onActive?.(null); // it was deleted, or no longer refers to this text
    const restoreFocus = !!this.active && (!document.activeElement || document.activeElement === document.body);
    root.innerHTML = `
      <div class="al-grid">
        <div class="sr-only al-said" role="status"></div><div class="al-text">${paperHtml(o.doc, o.meta)}</div>
        <div class="al-gutter"><svg class="al-lines"></svg><div class="al-chips" role="toolbar" aria-orientation="vertical" aria-label="Passages and the cards that refer to them"></div></div>
        <div class="al-side">
          ${linked.length > 1 ? `<div class="al-nav" role="toolbar" aria-label="Step through the linked cards">
            <button type="button" data-nav="-1" title="Previous card (k)" aria-label="Previous card">↑ Prev</button>
            <span class="al-pos small muted" aria-live="polite"></span>
            <button type="button" data-nav="1" title="Next card (j)" aria-label="Next card">Next ↓</button></div>` : ""}
          ${unlinked.length ? `<div class="al-unlinked"><h4>${esc(o.unlinkedLabel)} <span class="muted al-unlinked-n"></span></h4>${unlinked.map((i) => this.card(i)).join("")}</div>` : ""}
          <div class="al-cards">${linked.map((i) => this.card(i)).join("")}</div>
        </div>
      </div>
      <div class="al-bar" hidden></div>`;
    this.grid = root.querySelector(".al-grid")!;
    this.side = root.querySelector(".al-side")!;
    this.svg = root.querySelector(".al-lines")!;
    this.readingOrder();
    this.markValues();
    this.showMarks();
    this.bind();
    this.applyFilter();
    this.showActive();
    this.schedule();
    if (restoreFocus) this.cardEl(this.active!)?.focus({ preventScroll: true });
    const bar = root.querySelector<HTMLElement>(".al-bar")!;
    this.resize = new ResizeObserver(() => {
      if (!this.root.isConnected) return this.resize?.disconnect();
      this.barHeight(bar);
      this.schedule();
    });
    this.resize.observe(root.querySelector(".al-text")!);
    this.resize.observe(bar);
    document.fonts?.ready.then(() => this.schedule());
  }

  private card(i: AlignedItem) {
    const flags = (i.flags ?? []).map((f) => {
      const tag = f.act ? "button" : "span";
      return `<${tag} ${f.act ? `type="button" data-act="${esc(f.act)}"` : ""} class="badge al-flag" data-flag="${esc(f.key)}" title="${esc(f.hint ?? "")}">${esc(f.label)}</${tag}>`;
    }).join(" ");
    return `<div class="al-card ${i.unused ? "off" : ""}" data-id="${esc(i.id)}" data-kind="${esc(i.kind)}" ${i.groups?.length ? `style="--depth:${Math.min(i.groups.length, 4)}"` : ""} tabindex="0" role="group" aria-label="${esc(i.label ?? i.id)}">${i.html}${flags ? `<div class="al-flags">${flags}</div>` : ""}</div>`;
  }

  private shown(i: AlignedItem) {
    return shows(this.o.filter, { kind: i.kind, unused: !!i.unused }, this.o.focused);
  }

  private item(id: string) {
    return this.o.items.find((i) => i.id === id)!;
  }

  /** Show the cards and passages of the items the filter lets through, and draw the legend. */
  private applyFilter() {
    for (const c of this.side.querySelectorAll<HTMLElement>(".al-card")) c.hidden = !this.shown(this.item(c.dataset.id!));
    const unlinked = this.side.querySelector<HTMLElement>(".al-unlinked");
    if (unlinked) {
      const n = unlinked.querySelectorAll(".al-card:not([hidden])").length;
      unlinked.hidden = !n;
      unlinked.querySelector(".al-unlinked-n")!.textContent = String(n);
    }
    this.groupTitles();
    this.markRefs();
    if (this.active && !this.shown(this.item(this.active))) {
      this.active = null;
      this.o.onActive?.(null);
    }
    this.hotIds = [];
    this.drawLegend();
    this.applyFocus();
  }

  /** Switch between the full text and the focused view, keeping the text at hand where it is on the screen. */
  setFocused(on: boolean) {
    if (on === this.o.focused) return;
    this.o.focused = on;
    this.keepPlace(() => {
      this.applyFilter();
      this.layout();
      this.showActive();
    });
    const quoted = this.chips.length;
    const skipped = ([["sentence", ".sent[hidden]"], ["figure", ".fig[hidden]"], ["table", ".tbl[hidden]"]] as const)
      .map(([noun, sel]) => [noun, this.grid.querySelectorAll(`.al-text ${sel}`).length] as const)
      .filter(([, n]) => n)
      .map(([noun, n]) => `${n} ${noun}${n === 1 ? "" : "s"}`);
    this.root.querySelector(".al-said")!.textContent = on
      ? `Focused view: ${quoted} quoted passage${quoted === 1 ? "" : "s"}, ${skipped.length ? `${skipped.join(", ")} skipped` : "nothing skipped"}.`
      : "Full text shown.";
  }

  /** Fade the context and replace what the focused view skips with gaps (or, in the full text, undo that). */
  private applyFocus() {
    const text = this.grid.querySelector<HTMLElement>(".al-text")!;
    const focused = (document.activeElement as HTMLElement | null)?.closest<HTMLElement>(".al-gap")?.dataset.gap;
    text.querySelectorAll(".al-gap").forEach((e) => e.remove());
    text.querySelectorAll<HTMLElement>(".sent, figure, p").forEach((e) => {
      e.hidden = false;
      e.classList.remove("ctx");
    });
    if (!this.o.focused) return;
    const quoted = this.o.items.filter((i) => this.shown(i)).flatMap((i) => i.anchors);
    for (const n of focusPlan(readerDoc(this.o.doc, this.o.meta), quoted, this.o.gaps)) {
      if (n.type === "sentence" && n.role === "context") this.els(n.id).forEach((e) => e.classList.add("ctx"));
      if (n.type !== "gap") continue;
      const skipped = n.ids.flatMap((id) => this.els(id));
      if (!skipped.length) continue;
      const p = skipped[0].closest("p");
      (p?.querySelector(".sent") === skipped[0] ? p : skipped[0]).before(this.gapButton(n));
      for (const e of skipped) {
        if (n.expanded) e.classList.add("ctx");
        else e.hidden = true;
      }
    }
    for (const p of text.querySelectorAll("p")) if (p.querySelector(".sent") && !p.querySelector(".sent:not([hidden])")) p.hidden = true;
    if (focused) text.querySelector<HTMLElement>(`.al-gap[data-gap="${CSS.escape(focused)}"]`)?.focus({ preventScroll: true });
  }

  private gapButton(gap: { id: string; text: string; expanded: boolean }) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "al-gap";
    b.dataset.gap = gap.id;
    b.setAttribute("aria-expanded", String(gap.expanded));
    b.title = gap.expanded ? "Hide this text again" : "Show the skipped text";
    b.textContent = gap.text;
    return b;
  }

  /** Run a change of the text and scroll so that the passage at the top of the view, or the nearest one still shown,
   *  stays where it was. The active card's passage goes first if it is in view. */
  private keepPlace(change: () => void) {
    let scroller: HTMLElement | null = this.root.parentElement;
    while (scroller && !/auto|scroll/.test(getComputedStyle(scroller).overflowY)) scroller = scroller.parentElement;
    if (!scroller) return change();
    const top = Math.max(scroller.getBoundingClientRect().top, this.o.legend.getBoundingClientRect().bottom);
    const bottom = scroller.getBoundingClientRect().bottom;
    const shown = (e: Element) => e.getClientRects().length > 0;
    const y = (e: Element) => e.getBoundingClientRect().top;
    const inView = (at: number) => at >= top && at < bottom;
    const places = [...this.grid.querySelectorAll<HTMLElement>(".al-text :is(.sent, figure, summary)")].filter(shown).map((el) => ({ el, at: y(el) }));
    const active = this.active ? this.firstPassage(this.active) : undefined;
    change();
    const left = places.filter((p) => shown(p.el)).sort((a, b) => Math.abs(a.at - top) - Math.abs(b.at - top));
    const keep = left.find((p) => p.el === active && inView(p.at)) ?? left.find((p) => inView(p.at)) ?? left[0];
    if (keep) scroller.scrollTop += y(keep.el) - (inView(keep.at) ? keep.at : top + 12);
  }

  private drawLegend() {
    const entries = legend(this.o.items.map((i) => ({ kind: i.kind, unused: !!i.unused })), this.o.kinds, this.o.filter, this.o.focused);
    const focused = this.o.legend.contains(document.activeElement) ? (document.activeElement as HTMLElement).dataset.show : undefined;
    const hiding = entries.some((e) => !e.on);
    this.o.legend.hidden = !entries.length;
    this.o.legend.innerHTML = entries.map((e) => `<button type="button" class="al-key" data-show="${e.kind === null ? "unused" : `kind:${esc(e.kind)}`}" ${e.kind === null ? "" : `data-kind="${esc(e.kind)}"`} aria-pressed="${e.on}" title="${e.on ? "Hide these in the text and the cards" : "Show these again"}">${esc(e.label)} <span class="al-key-n">${e.count}</span></button>`).join("")
      + (hiding ? `<button type="button" class="al-key-all" data-show="all">Show all</button>` : "");
    if (focused) (this.o.legend.querySelector<HTMLElement>(`[data-show="${CSS.escape(focused)}"]`) ?? this.o.legend.querySelector("button"))?.focus();
  }

  /** Put the cards in the order of their passages in the text, so Tab follows the same order as the layout and Prev/Next. */
  private readingOrder() {
    const box = this.side.querySelector(".al-cards");
    if (!box) return;
    // By earliest passage in the text; one whose passages aren't in the text goes first. layout() keeps this order, so
    // Tab, Prev/Next and the placement agree however the page is laid out (collapsed sections, a hidden view).
    const cards = [...box.querySelectorAll<HTMLElement>(":scope > .al-card")].map((c) => ({ c, el: this.firstPassage(c.dataset.id!) }));
    cards.sort((a, b) => (!a.el || !b.el ? (a.el ? 1 : b.el ? -1 : 0) : a.el === b.el ? 0 : before(a.el, b.el) ? -1 : 1));
    box.append(...cards.map((x) => x.c));
  }

  /** Title the groups above their first shown card, in each list; again where cards of other groups come in between. */
  private groupTitles() {
    for (const box of this.side.querySelectorAll<HTMLElement>(".al-cards, .al-unlinked")) {
      box.querySelectorAll(".al-groups").forEach((e) => e.remove()); // of a filter that let other cards through
      let before: string[] = [];
      for (const c of box.querySelectorAll<HTMLElement>(":scope > .al-card:not([hidden])")) {
        const groups = this.o.items.find((i) => i.id === c.dataset.id)?.groups ?? [];
        const path = groups.map((g) => g.id);
        const shared = sharedLevels(before, path);
        const titles = groups.slice(shared).map((g, k) => `<div style="--level:${k}">${g.title}</div>`).join("");
        if (titles) c.insertAdjacentHTML("afterbegin", `<div class="al-groups">${titles}</div>`);
        before = path;
      }
    }
  }

  private cardEl(id: string) {
    return this.side.querySelector<HTMLElement>(`.al-card[data-id="${CSS.escape(id)}"]`);
  }

  /** Make `id` the active card (null: none) and lay the cards out around it. */
  activate(id: string | null, opts: { reveal?: boolean; focus?: boolean; at?: HTMLElement } = {}) {
    const at = opts.at ?? null;
    if (id !== this.active || at !== this.at) {
      this.at = at;
      this.active = id;
      this.o.onActive?.(id);
      this.showActive();
      this.layout();
    }
    if (id && opts.reveal) this.reveal(id);
    if (id && opts.focus) this.cardEl(id)?.focus({ preventScroll: true });
  }

  private showActive() {
    this.side.querySelectorAll(".al-card.current").forEach((c) => {
      c.classList.remove("current");
      c.removeAttribute("aria-current");
    });
    const cur = this.active ? this.cardEl(this.active) : null;
    cur?.classList.add("current");
    cur?.setAttribute("aria-current", "true");
    this.paint();
    const pos = this.root.querySelector<HTMLElement>(".al-pos");
    if (pos && this.laidOut) { // before the first layout there is no order yet: nothing to announce
      const k = this.active ? this.order.indexOf(this.active) : -1;
      pos.textContent = k >= 0 ? `${k + 1} of ${this.order.length}` : `${this.order.length} card${this.order.length === 1 ? "" : "s"}`;
    }
  }

  /** Step to the next (1) or previous (-1) linked card in reading order, showing its passage. */
  private step(dir: 1 | -1, focus = true) {
    if (!this.order.length) return;
    const k = this.active ? this.order.indexOf(this.active) : -1;
    const next = k < 0 ? (dir > 0 ? 0 : this.order.length - 1) : Math.min(this.order.length - 1, Math.max(0, k + dir));
    this.activate(this.order[next], { reveal: true, focus });
  }

  /** The elements an id stands for in the text. */
  private els(id: string): HTMLElement[] {
    return [...this.grid.querySelectorAll<HTMLElement>(`.al-text [data-hid="${CSS.escape(id)}"]`)];
  }

  /** Tint every passage some item refers to in the colour of its commonest kind. Unused items only count
   *  where no used one refers to it: such a passage is just underlined. */
  private markRefs() {
    this.grid.querySelectorAll(".ref, .ref-off").forEach((e) => e.classList.remove("ref", "ref-off"));
    for (const el of this.kinds.keys()) delete el.dataset.kind;
    this.kinds.clear();
    const used = new Map<string, string[]>();
    const unused = new Map<string, string[]>();
    for (const i of this.o.items.filter((x) => this.shown(x))) {
      const to = i.unused ? unused : used;
      for (const a of i.anchors) to.set(a, [...(to.get(a) ?? []), i.kind]);
    }
    for (const id of new Set([...used.keys(), ...unused.keys()])) {
      const at = used.get(id) ?? unused.get(id)!;
      const kind = at.includes("claim") ? "claim" : commonest(at); // a main claim stands out among the numbers in its sentence
      for (const el of this.els(id)) {
        el.classList.add(used.has(id) ? "ref" : "ref-off");
        el.dataset.kind = kind;
        this.kinds.set(el, kind);
      }
    }
  }

  /** Underline each printed value in its item's passages (for a figure or table, its caption and cells), if it is
   *  certain which number is meant. */
  private markValues() {
    const cuts = new Map<HTMLElement, { start: number; end: number; ids: string[] }[]>();
    for (const i of this.o.items) {
      if (!i.printed) continue;
      const texts = [...new Set(i.anchors.flatMap((a) => this.els(a)).flatMap((e) => (e.matches(".sent") ? [e] : [...e.querySelectorAll<HTMLElement>(".sent, td, th")])))];
      const hit = findPrinted(texts.map((e) => e.textContent ?? ""), i.printed);
      if (!hit) continue;
      const list = cuts.get(texts[hit.index]) ?? [];
      cuts.set(texts[hit.index], list);
      const same = list.find((c) => c.start === hit.start && c.end === hit.end);
      if (same) same.ids.push(i.id);
      else if (!list.some((c) => c.start < hit.end && hit.start < c.end)) list.push({ start: hit.start, end: hit.end, ids: [i.id] });
    }
    for (const [el, list] of cuts) {
      const text = el.textContent ?? "";
      let at = 0;
      const parts: (string | HTMLElement)[] = [];
      for (const c of list.sort((a, b) => a.start - b.start)) {
        const val = document.createElement("span");
        val.className = "al-val";
        val.textContent = text.slice(c.start, c.end);
        this.values.set(val, c.ids);
        parts.push(text.slice(at, c.start), val);
        at = c.end;
      }
      el.replaceChildren(...parts, text.slice(at));
    }
  }

  private showMarks() {
    this.grid.querySelectorAll(".marked").forEach((e) => e.classList.remove("marked"));
    for (const id of this.o.marked) this.els(id).forEach((e) => e.classList.add("marked"));
    const bar = this.root.querySelector<HTMLElement>(".al-bar")!;
    bar.hidden = !this.o.marked.size;
    if (this.o.marked.size) bar.innerHTML = this.o.barHtml(this.o.marked.size);
    this.barHeight(bar);
  }

  /** Keep a card scrolled into view clear of the marking bar, however many rows its controls wrap to. */
  private barHeight(bar: HTMLElement) {
    this.root.style.setProperty("--al-bar-h", `${bar.hidden ? 0 : bar.offsetHeight}px`);
  }

  private bind() {
    const text = this.grid.querySelector<HTMLElement>(".al-text")!;
    // Marking: a click on a sentence, figure or table (not while selecting text, and not on a section's twisty).
    text.addEventListener("click", (e) => {
      const gap = (e.target as HTMLElement).closest<HTMLElement>(".al-gap")?.dataset.gap;
      if (gap) {
        if (!this.o.gaps.delete(gap)) this.o.gaps.add(gap);
        this.applyFocus();
        return this.layout();
      }
      if ((e.target as HTMLElement).closest("summary") || String(window.getSelection() ?? "").trim()) return;
      const el = (e.target as HTMLElement).closest<HTMLElement>(".sent[data-hid], figure[data-hid]");
      if (!el || el.closest(".meta-card")) return; // the OpenAlex abstract isn't in the paper's file, so nothing can refer to it
      const id = el.dataset.hid!;
      if (this.o.marked.has(id)) this.o.marked.delete(id);
      else this.o.marked.add(id);
      this.showMarks();
      this.o.onMark();
    });
    text.addEventListener("mouseover", (e) => {
      const el = (e.target as HTMLElement).closest<HTMLElement>("[data-hid]");
      this.hot(el ? this.o.items.filter((i) => this.shown(i) && this.covers(i, el)).map((i) => i.id) : []);
    });
    text.addEventListener("mouseleave", () => this.hot([]));
    // A collapsed or expanded section moves everything below it.
    text.addEventListener("toggle", () => this.schedule(), true);
    this.side.addEventListener("mouseover", (e) => {
      const c = (e.target as HTMLElement).closest<HTMLElement>(".al-card");
      this.hot(c ? [c.dataset.id!] : []);
    });
    this.side.addEventListener("mouseleave", () => this.hot([]));
    this.side.addEventListener("click", (e) => {
      const nav = (e.target as HTMLElement).closest<HTMLElement>("[data-nav]");
      if (nav) return this.step(Number(nav.dataset.nav) as 1 | -1, false); // focus stays on Prev/Next for the next press
      const c = (e.target as HTMLElement).closest<HTMLElement>(".al-card");
      if (!c) return;
      const act = (e.target as HTMLElement).closest<HTMLElement>("[data-act]");
      // A card's own buttons leave the layout alone: moving the card to its passage would take it out of view.
      if (act && act.tagName !== "INPUT") return this.o.onCard(c.dataset.id!, act.dataset.act!, act);
      // Only cards linked to the text can be active, and selecting text in a card to copy it isn't a click on it.
      if (!act && c.closest(".al-cards") && !String(window.getSelection() ?? "").trim()) this.activate(c.dataset.id!, { reveal: true });
    });
    // Keyboard: Tab reaches each card; Enter shows its passage; j/k (or ↓/↑ on a card) step through the cards.
    // Only focus that follows a key moves the layout. After a pointer press the card would shift before the click lands
    // (a click on the card itself activates it afterwards), and focus a closing dialog hands back isn't a choice either.
    this.side.addEventListener("focusin", (e) => {
      const c = (e.target as HTMLElement).closest<HTMLElement>(".al-card");
      if (c && c.closest(".al-cards") && lastInput === "keyboard" && c.dataset.id !== this.active) {
        this.activate(c.dataset.id!);
        c.scrollIntoView({ block: "nearest" }); // it moved to its passage: keep it in view
      }
    });
    const chips = this.grid.querySelector<HTMLElement>(".al-chips")!;
    const chipAt = (e: Event) => this.chips.find((c) => c.el === (e.target as HTMLElement).closest(".al-chip"));
    chips.addEventListener("click", (e) => {
      const c = chipAt(e);
      if (c) this.activate(chipNext(c.ids, this.active), { at: c.at }); // the passage is right there: nothing to scroll to
    });
    chips.addEventListener("mouseover", (e) => this.hot(chipAt(e)?.ids ?? []));
    chips.addEventListener("mouseleave", () => this.hot([]));
    // One stop for Tab; the arrow keys go from chip to chip.
    chips.addEventListener("keydown", (e) => {
      const k = this.chips.findIndex((c) => c.el === e.target);
      const to = { ArrowDown: k + 1, ArrowUp: k - 1, Home: 0, End: this.chips.length - 1 }[e.key];
      if (k < 0 || to === undefined) return;
      e.preventDefault();
      this.chips[to]?.el.focus();
    });
    chips.addEventListener("focusin", (e) => this.chips.forEach((c) => (c.el.tabIndex = c.el === e.target ? 0 : -1)));
    // The legend's element outlives no view: the step draws both anew.
    this.o.legend.addEventListener("click", (e) => {
      const show = (e.target as HTMLElement).closest<HTMLElement>("[data-show]")?.dataset.show;
      if (!show) return;
      if (show === "all") Object.assign(this.o.filter, noFilter(), { unused: true });
      else toggle(this.o.filter, show === "unused" ? null : show.slice("kind:".length), this.o.focused);
      this.applyFilter();
      this.layout();
      this.showActive();
    });
    this.root.addEventListener("relayout", () => this.layout(), { signal: this.keys.signal }); // a form opened or closed in a card (panel.ts)
    // j/k and Esc work anywhere on the page while this view is shown, not only with focus inside it. The listener goes
    // away with the view (the step replaces it on every redraw).
    const keys = this.keys;
    viewKeys.get(this.root)?.abort(); // a view drawn again into the same element
    viewKeys.set(this.root, keys);
    document.addEventListener("keydown", (e) => {
      if (!this.root.isConnected) return keys.abort();
      const t = e.target instanceof HTMLElement ? e.target : null;
      if (e.altKey || e.ctrlKey || e.metaKey || document.querySelector("dialog:modal") || !this.listens() || t?.isContentEditable || t?.closest("input, textarea, select, [contenteditable], dialog")) return;
      const onCard = !!t && this.side.contains(t) && t.classList.contains("al-card") && !!t.closest(".al-cards");
      if (e.key === "j" || (onCard && e.key === "ArrowDown")) this.step(1);
      else if (e.key === "k" || (onCard && e.key === "ArrowUp")) this.step(-1);
      else if (onCard && e.key === "Enter") this.activate(t!.dataset.id!, { reveal: true });
      else if (e.key === "Escape" && this.active) this.activate(null);
      else return;
      e.preventDefault();
    }, { signal: keys.signal });
    this.side.addEventListener("change", (e) => {
      const el = e.target as HTMLElement;
      const c = el.closest<HTMLElement>(".al-card");
      if (c && el.dataset.act) this.o.onCard(c.dataset.id!, el.dataset.act, el);
    });
    this.root.querySelector(".al-bar")!.addEventListener("click", (e) => {
      const b = (e.target as HTMLElement).closest<HTMLElement>("[data-act]");
      if (b) this.o.onBar(b.dataset.act!);
    });
  }

  /** The page can hold two readers (targets and analysis plan): the keys go to the one with the focus, or else to the one
   * in the middle of the window. */
  private listens() {
    const focused = document.activeElement?.closest(".al-host");
    if (focused) return focused === this.root;
    const r = this.root.getBoundingClientRect();
    return r.top < innerHeight / 2 && r.bottom > innerHeight / 2;
  }

  /** Stop listening and laying out: the step is about to replace the view. */
  destroy() {
    this.keys.abort();
    this.resize?.disconnect();
    cancelAnimationFrame(this.frame);
  }

  /** Does the item refer to this element, or to something that contains it? */
  private covers(i: AlignedItem, el: HTMLElement) {
    return i.anchors.some((a) => {
      const hid = el.dataset.hid;
      if (a === hid) return true;
      return this.els(a).some((x) => x.contains(el) || el.contains(x));
    });
  }

  private hot(ids: string[]) {
    if (ids.join("\n") === this.hotIds.join("\n")) return;
    this.hotIds = ids;
    this.paint();
  }

  /** Light up the active and the pointed-at cards with their passages, which take the colour of that item's kind. */
  private paint() {
    this.grid.querySelectorAll(".hot, .cur").forEach((e) => e.classList.remove("hot", "cur"));
    for (const [el, kind] of this.kinds) el.dataset.kind = kind;
    const light = (id: string, cls: "hot" | "cur") => {
      const item = this.o.items.find((i) => i.id === id);
      for (const el of item?.anchors.flatMap((a) => this.els(a)) ?? []) {
        el.classList.add(cls);
        el.dataset.kind = item!.kind;
      }
    };
    for (const id of this.hotIds) {
      this.cardEl(id)?.classList.add("hot");
      light(id, "hot");
    }
    if (this.active) light(this.active, "cur");
    for (const [val, ids] of this.values) {
      val.classList.toggle("shown", ids.some((id) => this.shown(this.item(id))));
      val.classList.toggle("hot", ids.some((id) => this.hotIds.includes(id)));
      val.classList.toggle("cur", !!this.active && ids.includes(this.active));
    }
    this.labelChips();
    this.drawLines();
  }

  /** Rebuild the chips if their passages changed (a section was collapsed), and put each level with its passage. */
  private placeChips(top: number) {
    const groups = [...byPassage(this.order.map((id) => ({ id, passages: this.o.items.find((i) => i.id === id)!.anchors.flatMap((a) => this.els(a)).map((e) => this.visible(e)) })))]
      .sort(([a], [b]) => (a === b ? 0 : before(a, b) ? -1 : 1));
    const box = this.grid.querySelector<HTMLElement>(".al-chips")!;
    if (groups.length !== this.chips.length || groups.some(([at, ids], k) => at !== this.chips[k].at || ids.join("\n") !== this.chips[k].ids.join("\n"))) {
      const focused = this.chips.find((c) => c.el === document.activeElement)?.at;
      this.chips = groups.map(([at, ids], k) => {
        const el = document.createElement("button");
        el.type = "button";
        el.className = "al-chip";
        el.tabIndex = k ? -1 : 0;
        return { el, at, ids };
      });
      box.replaceChildren(...this.chips.map((c) => c.el));
      this.labelChips();
      this.chips.find((c) => c.at === focused)?.el.focus({ preventScroll: true });
    }
    // The chip's middle is level with the middle of the passage's first line.
    const anchors = this.chips.map((c) => {
      const line = c.at.getClientRects()[0] ?? c.at.getBoundingClientRect();
      const inline = c.at.matches(".sent, summary");
      return { anchor: line.top - top + (inline ? (line.height - c.el.offsetHeight) / 2 : 0), height: c.el.offsetHeight };
    });
    cardTops(anchors, 0, -1, 2).forEach((y, k) => (this.chips[k].el.style.top = `${y}px`));
  }

  private labelChips() {
    for (const { el, ids } of this.chips) {
      const shown = this.active && ids.includes(this.active) ? this.active : ids[0];
      const items = ids.map((id) => this.o.items.find((i) => i.id === id)!);
      const names = items.map((i) => i.label ?? i.id);
      el.textContent = chipText(ids, this.active);
      el.dataset.kind = items[ids.indexOf(shown)].kind;
      el.classList.toggle("off", items.every((i) => i.unused));
      el.classList.toggle("current", shown === this.active);
      if (shown === this.active) el.setAttribute("aria-current", "true");
      else el.removeAttribute("aria-current");
      el.setAttribute("aria-label", ids.length > 1 ? `${shown}, one of ${ids.length} on this passage` : names[0]);
      el.title = names.slice(0, 12).join("\n") + (names.length > 12 ? `\n… and ${names.length - 12} more` : "") + (ids.length > 1 ? "\nPress to step through them" : "");
    }
  }

  /** Lines for the active card and the hovered one. A passage with several items lights up its cards without lines. */
  private drawLines() {
    const g = this.grid.getBoundingClientRect();
    const w = (this.svg.parentElement as HTMLElement).offsetWidth;
    const ids = new Set([...(this.hotIds.length === 1 ? this.hotIds : []), ...(this.active ? [this.active] : [])]);
    this.svg.innerHTML = [...ids].map((id) => {
      const y1 = this.ends.get(id);
      const own = this.chips.filter((c) => c.ids.includes(id));
      const chip = ((id === this.active && own.find((c) => c.at === this.at)) || own[0])?.el;
      if (y1 === undefined || !chip) return "";
      const x0 = chip.offsetWidth;
      const y0 = chip.getBoundingClientRect().top - g.top + chip.offsetHeight / 2;
      const mid = (x0 + w) / 2;
      return `<path data-id="${esc(id)}" data-kind="${esc(this.cardEl(id)!.dataset.kind!)}" d="M${x0},${y0} C${mid},${y0} ${mid},${y1} ${w},${y1}" />`;
    }).join("");
  }

  /** The item's passage that comes first in the text, if any is in it. */
  private firstPassage(id: string) {
    const item = this.o.items.find((i) => i.id === id);
    return item?.anchors.flatMap((a) => this.els(a)).reduce<HTMLElement | undefined>((m, e) => (!m || before(e, m) ? e : m), undefined);
  }

  /** Scroll the item's first passage into view and flash it (or, with none in the text, the card itself). */
  private reveal(id: string) {
    const first = this.firstPassage(id);
    const el = first && this.visible(first);
    if (!el) return void this.cardEl(id)?.scrollIntoView({ block: "nearest", behavior: glide() }); // no passage to show: the card itself
    el.scrollIntoView({ block: "center", behavior: glide() });
    el.classList.add("flash");
    setTimeout(() => el.classList.remove("flash"), 1200);
  }

  /** The element itself, or the heading of the collapsed section it is hidden in. */
  private visible(el: HTMLElement): HTMLElement {
    let shown = el;
    for (let d = el.parentElement?.closest("details"); d; d = d.parentElement?.closest("details") ?? null) {
      if (!(d as HTMLDetailsElement).open) shown = d.querySelector(":scope > summary") as HTMLElement;
    }
    return shown;
  }

  private schedule() {
    cancelAnimationFrame(this.frame);
    this.frame = requestAnimationFrame(() => this.layout());
  }

  /** Place the cards at their passages, pushing overlapping ones down, and draw the lines. */
  layout() {
    if (!this.root.isConnected) return this.resize?.disconnect();
    const g = this.grid.getBoundingClientRect();
    const box = this.side.querySelector<HTMLElement>(".al-cards")!;
    const base = box.getBoundingClientRect().top - g.top; // cards are positioned inside the box, below the unlinked list
    // In reading order (the cards box is kept in it): a card whose passages aren't in the text first, at the top.
    const placed = [...box.querySelectorAll<HTMLElement>(":scope > .al-card:not([hidden])")]
      .map((c) => {
        const item = this.o.items.find((i) => i.id === c.dataset.id)!;
        const at = item.id === this.active && this.at?.isConnected ? [this.at] : item.anchors.flatMap((a) => this.els(a));
        const tops = at.map((e) => this.visible(e).getBoundingClientRect().top - g.top);
        return { c, id: item.id, anchor: tops.length ? Math.min(...tops) : base };
      });
    const order = placed.map((p) => p.id);
    this.laidOut = true;
    if (order.join("\n") !== this.order.join("\n")) {
      this.order = order;
      this.showActive();
    }
    const tops = cardTops(placed.map((p) => ({ anchor: p.anchor, height: p.c.offsetHeight })), base, this.active ? order.indexOf(this.active) : -1);
    this.ends.clear();
    let bottom = base;
    for (const [k, p] of placed.entries()) {
      const top = tops[k];
      p.c.style.top = `${top - base}px`;
      bottom = top + p.c.offsetHeight + GAP;
      this.ends.set(p.id, top + 14);
    }
    this.placeChips(g.top);
    box.style.height = `${Math.max(0, bottom - base)}px`;
    this.svg.setAttribute("width", String((this.svg.parentElement as HTMLElement).offsetWidth));
    this.svg.setAttribute("height", String(Math.max(bottom, this.grid.offsetHeight)));
    this.drawLines();
  }
}

/** The kind that occurs most often, the first of them on a tie. */
export function commonest(kinds: string[]): string {
  const n = (k: string) => kinds.filter((x) => x === k).length;
  return kinds.reduce((best, k) => (n(k) > n(best) ? k : best));
}

/**
 * Tops of cards in reading order: each at its anchor or below the card before it. With an active card (index
 * `active`), that card stays at its anchor and the cards before it stack upward from it, as far as the top (`base`)
 * allows; only if they don't fit above is it pushed down. The chips are placed the same way, closer together.
 */
export function cardTops(cards: { anchor: number; height: number }[], base: number, active = -1, gap = GAP): number[] {
  const tops = cards.map((c) => c.anchor);
  if (active >= 0 && active < cards.length) {
    let limit = Math.max(cards[active].anchor, base);
    for (let i = active - 1; i >= 0; i--) limit = tops[i] = Math.min(cards[i].anchor, limit - cards[i].height - gap);
  }
  let bottom = base;
  for (const [i, c] of cards.entries()) {
    tops[i] = Math.max(tops[i], bottom);
    bottom = tops[i] + c.height + gap;
  }
  return tops;
}
