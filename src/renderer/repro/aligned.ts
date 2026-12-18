// The paper with extracted items aligned next to it, like comments in the margin. Each item (a target, or an
// analysis step) is a card at the height of the first passage it refers to; cards that would overlap move down, and a
// line in the gutter joins each to its passage. Hovering a card lights up its passages, hovering a passage its cards.
// Clicking sentences (or figures and tables) marks them; the step offers to add an item or run the LLM on the marks.
// Items that refer to no passage of this text are listed above the cards.
// With many items on one paragraph the pushed-down cards end up far from it, so one card at a time can be active
// (clicked, focused, or stepped to with Previous/Next or the j/k keys): it sits level with its passage, and the cards
// before it stack upward instead of pushing it down. The active card survives redraws (the step keeps its id).
import { paperHtml } from "../paper";
import type { Document } from "../types";
import { esc } from "../util";

export interface AlignedItem {
  id: string;
  /** Ids of the elements of the text the item refers to (sentences, paragraphs, sections, figures, tables). */
  anchors: string[];
  /** The card's inner HTML. */
  html: string;
  /** Extra classes of the card, e.g. "off" for items not used. */
  cls?: string;
  /** The card's accessible name, e.g. its heading in words (default: the id). */
  label?: string;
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
  /** The active card's id, kept by the step across redraws (e.g. after an edit). */
  active?: string | null;
  onActive?(id: string | null): void;
}

const GAP = 8;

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
        <div class="al-text">${paperHtml(o.doc, o.meta)}</div>
        <div class="al-gutter"><svg class="al-lines"></svg></div>
        <div class="al-side">
          ${linked.length > 1 ? `<div class="al-nav" role="toolbar" aria-label="Step through the ${linked.length} linked cards">
            <button type="button" data-nav="-1" title="Previous card (k)" aria-label="Previous card">↑ Prev</button>
            <span class="al-pos small muted" aria-live="polite"></span>
            <button type="button" data-nav="1" title="Next card (j)" aria-label="Next card">Next ↓</button></div>` : ""}
          ${unlinked.length ? `<div class="al-unlinked"><h4>${esc(o.unlinkedLabel)} <span class="muted">${unlinked.length}</span></h4>${unlinked.map((i) => this.card(i)).join("")}</div>` : ""}
          <div class="al-cards">${linked.map((i) => this.card(i)).join("")}</div>
        </div>
      </div>
      <div class="al-bar" hidden></div>`;
    this.grid = root.querySelector(".al-grid")!;
    this.side = root.querySelector(".al-side")!;
    this.svg = root.querySelector(".al-lines")!;
    this.readingOrder();
    this.markRefs();
    this.showMarks();
    this.bind();
    this.showActive();
    this.schedule();
    if (restoreFocus) this.cardEl(this.active!)?.focus({ preventScroll: true });
    this.resize = new ResizeObserver(() => {
      this.barHeight(root.querySelector<HTMLElement>(".al-bar")!);
      this.schedule();
    });
    this.resize.observe(root.querySelector(".al-text")!);
    this.resize.observe(root.querySelector(".al-bar")!);
    document.fonts?.ready.then(() => this.schedule());
  }

  private card(i: AlignedItem) {
    return `<div class="al-card ${i.cls ?? ""}" data-id="${esc(i.id)}" tabindex="0" role="group" aria-label="${esc(i.label ?? i.id)}">${i.html}</div>`;
  }

  /** Put the cards in the order of their passages in the text, so Tab follows the same order as the layout and Prev/Next. */
  private readingOrder() {
    const box = this.side.querySelector(".al-cards");
    if (!box) return;
    const before = (a: HTMLElement, b: HTMLElement) => a !== b && !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    // By earliest passage in the text, then (stably) by where the layout anchors each card, which places a card whose
    // passages aren't in the text at the top of the cards box rather than first.
    const first = (c: HTMLElement) => this.o.items.find((i) => i.id === c.dataset.id)?.anchors.flatMap((a) => this.els(a)).reduce<HTMLElement | undefined>((m, e) => (!m || before(e, m) ? e : m), undefined);
    const cards = [...box.querySelectorAll<HTMLElement>(":scope > .al-card")].map((c) => ({ c, el: first(c) }));
    cards.sort((a, b) => (!a.el || !b.el ? (a.el ? 1 : b.el ? -1 : 0) : a.el === b.el ? 0 : before(a.el, b.el) ? -1 : 1));
    const at = new Map(this.anchored(cards.map((x) => x.c)).map((p) => [p.c, p.anchor]));
    cards.sort((a, b) => at.get(a.c)! - at.get(b.c)!);
    box.append(...cards.map((x) => x.c));
  }

  private cardEl(id: string) {
    return this.side.querySelector<HTMLElement>(`.al-card[data-id="${CSS.escape(id)}"]`);
  }

  /** Make `id` the active card (null: none) and lay the cards out around it. */
  private activate(id: string | null, opts: { reveal?: boolean; focus?: boolean } = {}) {
    if (id !== this.active) {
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
    const pos = this.root.querySelector<HTMLElement>(".al-pos");
    if (pos && this.order.length) { // before the first layout there is no order yet: nothing to announce
      const k = this.active ? this.order.indexOf(this.active) : -1;
      pos.textContent = k >= 0 ? `${k + 1} of ${this.order.length}` : `${this.order.length} cards`;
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

  /** Underline every passage some item refers to (dimmed if only unused items do). */
  private markRefs() {
    const used = new Set<string>();
    const any = new Set<string>();
    for (const i of this.o.items) for (const a of i.anchors) (i.cls?.includes("off") ? any : used).add(a);
    for (const id of new Set([...used, ...any])) for (const el of this.els(id)) el.classList.add(used.has(id) ? "ref" : "ref-off");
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
      if ((e.target as HTMLElement).closest("summary") || String(window.getSelection() ?? "").trim()) return;
      const el = (e.target as HTMLElement).closest<HTMLElement>(".sent[data-hid], figure[data-hid]");
      if (!el) return;
      const id = el.dataset.hid!;
      if (this.o.marked.has(id)) this.o.marked.delete(id);
      else this.o.marked.add(id);
      this.showMarks();
      this.o.onMark();
    });
    text.addEventListener("mouseover", (e) => {
      const el = (e.target as HTMLElement).closest<HTMLElement>("[data-hid]");
      this.hot(el ? this.o.items.filter((i) => this.covers(i, el)).map((i) => i.id) : []);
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
    // j/k and Esc work anywhere on the page while this view is shown, not only with focus inside it. The listener goes
    // away with the view (the step replaces it on every redraw).
    const keys = this.keys;
    viewKeys.get(this.root)?.abort(); // a view drawn again into the same element
    viewKeys.set(this.root, keys);
    document.addEventListener("keydown", (e) => {
      if (!this.root.isConnected) return keys.abort();
      const t = e.target instanceof HTMLElement ? e.target : null;
      if (e.altKey || e.ctrlKey || e.metaKey || document.querySelector("dialog[open]") || t?.isContentEditable || t?.closest("input, textarea, select, [contenteditable], dialog")) return;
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
    this.grid.querySelectorAll(".hot").forEach((e) => e.classList.remove("hot"));
    for (const id of ids) {
      this.side.querySelector(`.al-card[data-id="${CSS.escape(id)}"]`)?.classList.add("hot");
      const item = this.o.items.find((i) => i.id === id);
      for (const a of item?.anchors ?? []) this.els(a).forEach((e) => e.classList.add("hot"));
    }
    this.svg.querySelectorAll("path").forEach((p) => p.classList.toggle("hot", ids.includes(p.dataset.id!)));
  }

  /** Scroll the item's first passage into view and flash it. */
  private reveal(id: string) {
    const item = this.o.items.find((i) => i.id === id);
    const el = item?.anchors.flatMap((a) => this.els(a)).map((e) => this.visible(e))[0];
    if (!el) return;
    el.scrollIntoView({ block: "center", behavior: "smooth" });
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

  /** Each card's anchor: the top of its earliest visible passage, or the top of the cards box if none is in the text. */
  private anchored(cards: HTMLElement[]) {
    const g = this.grid.getBoundingClientRect();
    const base = this.side.querySelector(".al-cards")!.getBoundingClientRect().top - g.top;
    return cards.map((c) => {
      const item = this.o.items.find((i) => i.id === c.dataset.id)!;
      const tops = item.anchors.flatMap((a) => this.els(a)).map((e) => this.visible(e).getBoundingClientRect().top - g.top);
      return { c, id: item.id, anchor: tops.length ? Math.min(...tops) : base };
    });
  }

  /** Place the cards at their passages, pushing overlapping ones down, and draw the gutter lines. */
  layout() {
    if (!this.root.isConnected) return this.resize?.disconnect();
    const g = this.grid.getBoundingClientRect();
    const box = this.side.querySelector<HTMLElement>(".al-cards")!;
    const base = box.getBoundingClientRect().top - g.top; // cards are positioned inside the box, below the unlinked list
    const placed = this.anchored([...box.querySelectorAll<HTMLElement>(":scope > .al-card")]).sort((a, b) => a.anchor - b.anchor);
    const order = placed.map((p) => p.id);
    if (order.join("\n") !== this.order.join("\n")) {
      this.order = order;
      this.showActive();
    }
    const tops = cardTops(placed.map((p) => ({ anchor: p.anchor, height: p.c.offsetHeight })), base, this.active ? order.indexOf(this.active) : -1);
    const w = (this.svg.parentElement as HTMLElement).offsetWidth;
    const lines: string[] = [];
    let bottom = base;
    for (const [k, p] of placed.entries()) {
      const top = tops[k];
      p.c.style.top = `${top - base}px`;
      bottom = top + p.c.offsetHeight + GAP;
      const y0 = p.anchor + 10;
      const y1 = top + 14;
      lines.push(`<path data-id="${esc(p.id)}" class="${p.c.classList.contains("off") ? "off" : ""}${p.id === this.active ? " current" : ""}" d="M0,${y0} C${w / 2},${y0} ${w / 2},${y1} ${w},${y1}" />`);
    }
    box.style.height = `${Math.max(0, bottom - base)}px`;
    this.svg.setAttribute("width", String(w));
    this.svg.setAttribute("height", String(Math.max(bottom, this.grid.offsetHeight)));
    this.svg.innerHTML = lines.join("");
  }
}

/**
 * Tops of cards sorted by anchor: each at its anchor or below the card before it. With an active card (index
 * `active`), that card stays at its anchor and the cards before it stack upward from it, as far as the top (`base`)
 * allows; only if they don't fit above is it pushed down.
 */
export function cardTops(cards: { anchor: number; height: number }[], base: number, active = -1): number[] {
  const tops = cards.map((c) => c.anchor);
  if (active >= 0 && active < cards.length) {
    let limit = Math.max(cards[active].anchor, base);
    for (let i = active - 1; i >= 0; i--) limit = tops[i] = Math.min(cards[i].anchor, limit - cards[i].height - GAP);
  }
  let bottom = base;
  for (const [i, c] of cards.entries()) {
    tops[i] = Math.max(tops[i], bottom);
    bottom = tops[i] + c.height + GAP;
  }
  return tops;
}
