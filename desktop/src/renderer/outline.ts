// The sidebar's outline of the page: it follows the scroll position, and a click goes to that place.
import type { Sidebar, SidebarStage } from "./sidebar";

export interface OutlineItem extends SidebarStage {
  /** Go there, opening it if needed. Without it the page just scrolls to the element with the item's id. */
  go?(): void;
  /** It came into view. */
  seen?(): void;
}

const smooth = (): ScrollBehavior => (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth");

export class Outline {
  private items: OutlineItem[] = [];
  private drawn = "";
  /** The place somebody asked for: the outline stays on it until they scroll on. */
  private pinned: string | null = null;
  /** The place in view. */
  active = "";

  constructor(private readonly scroller: HTMLElement, private readonly sidebar: Sidebar) {
    let frame = 0;
    const own = () => { this.pinned = null; };
    for (const type of ["wheel", "touchmove", "pointerdown", "keydown"]) scroller.addEventListener(type, own, { passive: true });
    scroller.addEventListener("scroll", () => {
      frame ||= requestAnimationFrame(() => {
        frame = 0;
        this.follow();
      });
    }, { passive: true });
  }

  /** What is on the page now, from top to bottom. */
  set(items: OutlineItem[]) {
    this.items = items;
    const stages = items.map(({ id, label, state, stateLabel, detail, sub }) => ({ id, label, state, stateLabel, detail, sub }));
    const key = JSON.stringify(stages);
    if (key !== this.drawn) {
      this.drawn = key;
      this.sidebar.setStages(stages);
      this.active = "";
    }
    this.follow();
  }

  click(id: string) {
    const item = this.items.find((x) => x.id === id);
    if (item?.go) item.go();
    else this.go(id);
  }

  /** Scroll to an element of the page and stay on it in the outline. */
  go(id: string, behavior = smooth()) {
    this.pin(id);
    document.getElementById(id)?.scrollIntoView({ behavior, block: "start" });
  }

  pin(id: string) {
    this.pinned = id;
    this.show(id);
  }

  isPinned(id: string) {
    return this.pinned === id;
  }

  /** The last heading above a line near the top of the window; at the end of the page, the last one in the window. */
  private follow() {
    if (this.pinned !== null && this.items.some((x) => x.id === this.pinned)) return this.show(this.pinned);
    const s = this.scroller, box = s.getBoundingClientRect();
    const end = s.scrollTop > 0 && s.scrollHeight - s.scrollTop - s.clientHeight < 4;
    const line = box.top + (end ? box.height : 120);
    let on = this.items[0];
    for (const x of this.items) {
      const el = document.getElementById(x.id);
      if (el && el.getBoundingClientRect().top < line) on = x;
    }
    if (on) this.show(on.id);
  }

  private show(id: string) {
    if (id === this.active) return;
    const k = this.items.findIndex((x) => x.id === id);
    if (k < 0) return;
    this.active = id;
    this.sidebar.setActiveStage(k);
    this.items[k].seen?.();
  }
}

/** The parts of a page that are redrawn one at a time. */
const PARTS = ".ph-part, .nb-auto, .nb-stage";

/** Redraw `body` without moving what the person is looking at: the first part that reaches into the window stays where it
 * is, unless that is the one redrawn. */
export function keepPlace(scroller: HTMLElement | undefined, body: HTMLElement, draw: () => void) {
  if (!scroller) return draw();
  const top = scroller.getBoundingClientRect().top;
  const inView = [...scroller.querySelectorAll<HTMLElement>(PARTS)].find((el) => el.getBoundingClientRect().bottom > top + 1);
  const before = scroller.scrollTop;
  const at = inView && !inView.contains(body) ? inView.getBoundingClientRect().top : null;
  draw();
  if (at === null || !inView!.isConnected) scroller.scrollTop = before;
  else scroller.scrollTop += inView!.getBoundingClientRect().top - at;
}
