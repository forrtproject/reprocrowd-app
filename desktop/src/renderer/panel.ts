// Where a form or a question opens. In the workflow it opens in the page, right below the control that was pressed, and
// pushes down only what is below it; anywhere else (Home, settings) it is a pop-up. Both are <dialog> elements, so the
// code that fills them is the same: `form method="dialog"`, close(value), returnValue and the "close" event.
//
// A stage of the workflow redraws while work runs. Its open panels are taken out first and put back below their control
// afterwards (keepPanels), so what somebody is typing survives.

/** Marks an element whose forms open in the page. */
export const INLINE = "data-inline";

export interface Spot {
  root: HTMLElement;
  /** The control, or the one drawn in its place since. */
  find(): HTMLElement | null;
}
interface Panel { dlg: HTMLDialogElement; spot: Spot; holder: HTMLElement; touched: boolean; notice: boolean }

const CONTROL = "button, a, summary, select, input, textarea, label, [data-act]";
/** The blocks a control can stand in: the panel goes below the whole block, not into the middle of a line of buttons. */
const BLOCK = ".actions, .auto-actions, .card-head, .form-row, .gen-row, .map-row, .oc-choice, .ss-item, .sr-group, .snapshot-bar, .upstream-banner, .rp-bulk, .log-head, .deposit, .token-row, li, p, fieldset";

let last: Spot | null = null;
const panels: Panel[] = [];

/** A selector for `el` below `root` that still finds it after a redraw: by ids and data attributes; with its exact place
 * where those also fit another element. Empty for `root` itself. */
export function selectorOf(el: Element, root: Element): string {
  const loose = partsOf(el, root, false).join(" ");
  return !loose || root.querySelector(loose) === el ? loose : partsOf(el, root, true).join(" > ");
}

function partsOf(el: Element, root: Element, exact: boolean): string[] {
  const parts: string[] = [];
  for (let e: Element | null = el; e && e !== root; e = e.parentElement) {
    if (e.id) {
      parts.unshift(`#${CSS.escape(e.id)}`);
      break;
    }
    const attrs = [...e.attributes].filter((a) => (a.name.startsWith("data-") && a.name !== "data-kind") || (e === el && (a.name === "name" || a.name === "value")));
    const place = exact || (e === el && !attrs.length) ? `:nth-child(${[...(e.parentElement?.children ?? [])].indexOf(e) + 1})` : "";
    if (attrs.length || place) parts.unshift(e.tagName.toLowerCase() + attrs.map((a) => `[${a.name}="${CSS.escape(a.value)}"]`).join("") + place);
    if (exact && e.parentElement === root) parts.unshift(":scope");
  }
  return parts;
}

function remember(target: EventTarget | null) {
  if (!(target instanceof HTMLElement)) return;
  if (target.closest(".dlg-pure-ai-warn")) return; // asked before a form opens: that still belongs below its control
  const root = target.closest<HTMLElement>(`[${INLINE}]`);
  if (!root) {
    last = null;
    return;
  }
  const el = target.closest<HTMLElement>(CONTROL) ?? target;
  // A control in an open form goes with it: what opens after that belongs where the form was.
  const form = panels.filter((p) => p.dlg.contains(el)).at(-1);
  const within = form?.dlg ?? root;
  const selector = selectorOf(el, within);
  last = { root, find: () => (el.isConnected ? el : (selector && within.isConnected ? within.querySelector<HTMLElement>(selector) : null) ?? form?.spot.find() ?? null) };
}

/** The control pressed last. Keep it before waiting for something, and pass it to `panel()` as `at`: the person may
 * press something else meanwhile. */
export const pressed = () => last;
// Absent where the contract tests load this module.
for (const type of ["click", "change", "drop"]) globalThis.document?.addEventListener?.(type, (e) => remember(e.target), true);

export function modal(cls: string, html: string): HTMLDialogElement {
  const dlg = document.createElement("dialog");
  dlg.className = `dlg ${cls}`;
  dlg.innerHTML = html;
  document.body.append(dlg);
  dlg.addEventListener("close", () => dlg.remove());
  dlg.showModal();
  return dlg;
}

const relayout = (el: Element | null) => el?.dispatchEvent(new CustomEvent("relayout", { bubbles: true }));

function place(p: Panel) {
  const el = p.spot.find();
  const row = el?.closest("tr");
  const into = el?.closest<HTMLElement>(".al-card, .al-bar");
  p.holder = p.dlg;
  if (into) into.append(p.dlg);
  else if (row) {
    const tr = document.createElement("tr");
    tr.className = "panel-row";
    const td = document.createElement("td");
    td.colSpan = 99;
    td.append(p.dlg);
    tr.append(td);
    row.after(tr);
    p.holder = tr;
  } else if (el) {
    const block = el.closest<HTMLElement>("summary") ?? el.closest<HTMLElement>(BLOCK) ?? el;
    if (block.tagName === "LI") block.append(p.dlg);
    else (p.spot.root.contains(block) ? block : el).after(p.dlg);
  } else p.spot.root.prepend(p.dlg);
  relayout(p.dlg);
}

/** Point to the form that is still open, instead of throwing away what was typed there. */
function pointTo(dlg: HTMLElement) {
  dlg.scrollIntoView({ block: "nearest" });
  dlg.classList.remove("nudge");
  void dlg.offsetWidth; // restart the animation
  dlg.classList.add("nudge");
  if (!dlg.querySelector(".nudge-note")) dlg.insertAdjacentHTML("afterbegin", `<p class="warn-soft nudge-note" role="alert">Finish or cancel this first.</p>`);
}

/** Open a form or a question: in the page if the control pressed last is in the workflow, otherwise as a pop-up.
 *  `notice`: a message that leaves an open form alone. `at`: the control it belongs to, if that was pressed earlier. */
export function panel(cls: string, html: string, opts: { notice?: boolean; at?: Spot | null } = {}): HTMLDialogElement {
  const spot = opts.at === undefined ? last : opts.at;
  if (!spot?.root.isConnected) return modal(cls, html);
  const dlg = document.createElement("dialog");
  dlg.className = `dlg inline-panel ${cls}`;
  dlg.innerHTML = html;
  const at = spot.find();
  const other = panels.find((p) => p.spot.root === spot.root && p.dlg.open && p.notice === !!opts.notice && !p.dlg.contains(at));
  if (other && other.touched && !opts.notice) {
    pointTo(other.dlg);
    queueMicrotask(() => dlg.dispatchEvent(new Event("close"))); // as if cancelled
    return dlg;
  }
  other?.dlg.close("cancel");
  const p: Panel = { dlg, spot, holder: dlg, touched: false, notice: !!opts.notice };
  panels.push(p);
  // The panel stands inside cards, rows and other forms that listen for the same events.
  for (const type of ["click", "submit", "change", "input", "keydown", "mouseover"]) dlg.addEventListener(type, (e) => e.stopPropagation());
  dlg.addEventListener("input", () => { p.touched = true; });
  dlg.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || e.defaultPrevented) return;
    e.preventDefault();
    if (dlg.dispatchEvent(new Event("cancel", { cancelable: true }))) dlg.close("");
  });
  const size = new ResizeObserver(() => relayout(dlg));
  dlg.addEventListener("close", () => {
    size.disconnect();
    panels.splice(panels.indexOf(p), 1);
    for (const inner of panels.filter((x) => dlg.contains(x.dlg))) inner.dlg.close("");
    const from = p.holder.parentElement;
    const back = dlg.contains(document.activeElement) || document.activeElement === document.body;
    p.holder.remove();
    relayout(from);
    if (back) spot.find()?.focus({ preventScroll: true });
  });
  place(p);
  dlg.show();
  size.observe(dlg);
  dlg.scrollIntoView({ block: "nearest" });
  return dlg;
}

/** Run `draw`, which replaces what `root` shows, and put its open panels back below their controls. */
export function keepPanels(root: HTMLElement, draw: () => void) {
  const mine = panels.filter((p) => p.dlg.open && root.contains(p.dlg) && !p.dlg.parentElement?.closest("dialog"));
  const focused = document.activeElement as HTMLInputElement | null;
  const typing = !!focused && mine.some((p) => p.dlg.contains(focused));
  let range: [number | null, number | null] = [null, null];
  try {
    if (typing) range = [focused!.selectionStart, focused!.selectionEnd];
  } catch { /* a control without a text selection */ }
  for (const p of mine) p.holder.remove();
  draw();
  for (const p of mine) place(p);
  if (!typing) return;
  focused!.focus({ preventScroll: true });
  try {
    if (range[0] !== null) focused!.setSelectionRange(range[0], range[1]);
  } catch { /* as above */ }
}
