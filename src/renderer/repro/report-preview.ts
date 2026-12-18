// The in-app report preview is a sandboxed frame with no scripts (sandbox=""), so a package's report.html, which may
// come from someone else, never runs code in the app. Its provenance diagram highlights through a script, though, and
// its in-page links (the contents, "Show in the diagram") would navigate the frame to the app's own address. So the
// parsed copy shown in the preview (never report.html itself) gets the same behaviour without scripts:
// - each diagram node holds a hidden radio button, and a label over the node selects it; CSS (:has) dims everything
//   outside the selected node's lineage, as the report's script does. "Show all" clears the selection.
// - "Show in the diagram" becomes a label for its node's radio button: it selects the node and scrolls to it.
// - other in-page links become labels for a hidden control at their target, so following one scrolls there.
// Scripts and inline event handlers are dropped from the copy. The lineage is read as JSON data, and the injected CSS names nodes only by their index, never by text from the file.

const SVG = "http://www.w3.org/2000/svg";
const FOCUS = "rc-focus";

/** Rewrites `doc` (a DOMParser document of report.html) for the sandboxed preview. */
export function scriptFreeReport(doc: Document): void {
  const rules = provenance(doc); // reads the lineage before the scripts go
  inPageLinks(doc);
  // The frame would block them anyway; dropping scripts and inline handlers from the copy also keeps them out of the console.
  doc.querySelectorAll("script").forEach((el) => el.remove());
  doc.querySelectorAll("*").forEach((el) => {
    for (const a of [...el.attributes]) if (/^on/i.test(a.name)) el.removeAttribute(a.name);
  });
  const style = doc.createElement("style");
  style.textContent = `.rc-hidden{position:absolute;opacity:0;width:1px;height:1px;margin:0;pointer-events:none}
label.rc-link{color:inherit;text-decoration:underline;cursor:pointer}
.rc-show-all{font:inherit;font-size:.85rem;margin:0 0 6px}
.dag .node:has(.${FOCUS}:checked) rect{stroke:#000;stroke-width:2}
.dag .node:has(.${FOCUS}:focus-visible) rect{stroke:#000;stroke-width:3;stroke-dasharray:3 2}
${rules}`;
  doc.head.append(style);
}

function provenance(doc: Document): string {
  const dag = doc.querySelector<SVGSVGElement>("svg.dag");
  if (!dag) return "";
  let lineage: Record<string, unknown> = {};
  try {
    const parsed = JSON.parse(doc.getElementById("lineage")?.textContent ?? "{}");
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) lineage = parsed;
  } catch {
    /* no lineage: each node highlights only itself */
  }
  const nodes = [...dag.querySelectorAll<SVGGElement>("g.node[data-node]")];
  const index = new Map(nodes.map((g, k) => [g.dataset.node!, k]));
  // keep[k]: the node itself and everything it was made from or that was made from it.
  const keep = nodes.map((g) => {
    const id = g.dataset.node!;
    const rel = Array.isArray(lineage[id]) ? (lineage[id] as unknown[]) : [];
    return new Set([id, ...rel.filter((x): x is string => typeof x === "string")]);
  });
  nodes.forEach((g, k) => {
    for (let j = 0; j < nodes.length; j++) if (keep[j].has(g.dataset.node!)) g.classList.add(`rcl-${j}`);
    const rect = g.querySelector("rect");
    if (!rect) return;
    const fo = doc.createElementNS(SVG, "foreignObject");
    for (const a of ["x", "y", "width", "height"]) fo.setAttribute(a, rect.getAttribute(a) ?? "0");
    const radio = doc.createElement("input");
    radio.type = "radio";
    radio.name = FOCUS;
    radio.id = `rcf-${k}`;
    radio.className = `${FOCUS} rc-hidden`;
    const title = g.querySelector("title")?.textContent ?? g.dataset.node!;
    radio.setAttribute("aria-label", title);
    const label = doc.createElement("label");
    label.htmlFor = radio.id;
    label.title = title;
    label.setAttribute("style", "display:block;width:100%;height:100%;cursor:pointer");
    fo.append(radio, label);
    g.append(fo);
  });
  dag.querySelectorAll<SVGPathElement>("path[data-from][data-to]").forEach((p) => {
    keep.forEach((set, j) => {
      if (set.has(p.dataset.from!) && set.has(p.dataset.to!)) p.classList.add(`rcl-${j}`);
    });
  });
  // "Show all": a radio button outside the diagram that clears the selection (a radio can't be unticked by clicking it again).
  const none = doc.createElement("input");
  none.type = "radio";
  none.name = FOCUS;
  none.id = "rcf-none";
  none.className = "rc-hidden";
  const all = doc.createElement("label");
  all.htmlFor = none.id;
  all.className = "rc-show-all rc-link";
  all.textContent = "Show all (clear the highlighting)";
  const wrap = dag.closest(".dagwrap") ?? dag;
  wrap.before(none, all);
  // The report's own instructions say to click a node again; here "Show all" does that.
  for (const p of doc.querySelectorAll("#provenance p")) {
    for (const t of p.childNodes) if (t.nodeType === 3) t.textContent = t.textContent!.replace("click it again to clear", "use Show all to clear");
  }
  // "Show in the diagram" links: select their node (and scroll to it), as focusNode() does in the report.
  doc.querySelectorAll<HTMLAnchorElement>("a[onclick]").forEach((a) => {
    const id = /focusNode\('([^']*)'\)/.exec(a.getAttribute("onclick") ?? "")?.[1];
    const k = id === undefined ? undefined : index.get(id);
    if (k !== undefined) a.replaceWith(linkLabel(doc, a, `rcf-${k}`));
  });
  return nodes
    .map((_, k) => `.dag:has(#rcf-${k}:checked) .node:not(.rcl-${k}),.dag:has(#rcf-${k}:checked) path:not(.rcl-${k}){opacity:.15}.dag:has(#rcf-${k}:checked) path.rcl-${k}{stroke:#333;stroke-width:1.8}`)
    .join("\n");
}

function inPageLinks(doc: Document) {
  let n = 0;
  const jump = new Map<string, string>();
  doc.querySelectorAll<HTMLAnchorElement>('a[href^="#"]').forEach((a) => {
    let target: HTMLElement | null = null;
    try {
      target = doc.getElementById(decodeURIComponent(a.getAttribute("href")!.slice(1)));
    } catch {
      /* a malformed escape: no target */
    }
    if (!target || target.closest("svg")) {
      a.removeAttribute("href"); // leaving it would load the app's own page in the frame
      return;
    }
    let id = jump.get(target.id);
    if (!id) {
      const marker = doc.createElement("input");
      marker.type = "checkbox";
      marker.tabIndex = -1;
      marker.setAttribute("aria-hidden", "true");
      marker.className = "rc-hidden";
      marker.id = id = `rcj-${n++}`;
      target.prepend(marker);
      jump.set(target.id, id);
    }
    a.replaceWith(linkLabel(doc, a, id));
  });
}

/** A label standing in for the link `a`, with its content: clicking it focuses (so scrolls to) the control `forId`. */
function linkLabel(doc: Document, a: HTMLAnchorElement, forId: string): HTMLLabelElement {
  const label = doc.createElement("label");
  label.htmlFor = forId;
  label.className = `rc-link ${a.className}`.trim();
  label.append(...a.childNodes);
  return label;
}
