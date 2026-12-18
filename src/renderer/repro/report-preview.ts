// The in-app report preview is a sandboxed frame with no scripts (sandbox=""), so a package's report.html, which may
// come from someone else, never runs code in the app. Its provenance diagram highlights through a script, though, and
// its in-page links ("#x": the contents, "Show in the diagram") resolve against the app's own address, so following one
// would load the app's page into the frame. The parsed copy shown in the preview (never report.html itself) gets the
// same behaviour without scripts, using links to "about:srcdoc#x", which scroll within the frame:
// - each diagram node holds a link to itself; CSS (:target, :has) dims everything outside the targeted node's lineage,
//   as the report's script does. "Show all", a link to a spot above the diagram, clears it.
// - "Show in the diagram" links to its node; other in-page links to their target. All of them work by keyboard.
// Scripts and inline event handlers are dropped from the copy. The lineage is read as JSON data, and the injected CSS
// names nodes only by their index, never by text from the file.

const SVG = "http://www.w3.org/2000/svg";
/** A link the sandboxed frame follows within itself. */
const inFrame = (fragment: string) => `about:srcdoc${fragment}`;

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
  style.textContent = `.rc-node{display:block;width:100%;height:100%;scroll-margin-block:40vh}
.rc-show-all{display:inline-block;font-size:.85rem;margin:0 0 6px;scroll-margin-top:30vh}
.dag .node:has(.rc-node:target) rect{stroke:#000;stroke-width:2}
.dag .node:has(.rc-node:focus-visible) rect{stroke:#000;stroke-width:3;stroke-dasharray:3 2}
.rc-node:focus{outline:none}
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
    const link = doc.createElement("a");
    link.id = `rcn-${k}`;
    link.href = inFrame(`#rcn-${k}`);
    link.className = "rc-node";
    const title = g.querySelector("title")?.textContent ?? g.dataset.node!;
    link.setAttribute("aria-label", `Highlight the lineage of ${title}`);
    link.title = title;
    fo.append(link);
    g.append(fo);
  });
  dag.querySelectorAll<SVGPathElement>("path[data-from][data-to]").forEach((p) => {
    keep.forEach((set, j) => {
      if (set.has(p.dataset.from!) && set.has(p.dataset.to!)) p.classList.add(`rcl-${j}`);
    });
  });
  // "Show all": a link to a spot above the diagram, so no node is the target any more.
  const all = doc.createElement("a");
  all.id = "rc-all";
  all.href = inFrame("#rc-all");
  all.className = "rc-show-all";
  all.textContent = "Show all (clear the highlighting)";
  const wrap = dag.closest(".dagwrap") ?? dag;
  wrap.before(all);
  // The report's own instructions say to click a node again; here "Show all" does that.
  for (const p of doc.querySelectorAll("#provenance p")) {
    for (const t of p.childNodes) if (t.nodeType === 3) t.textContent = t.textContent!.replace("click it again to clear", "use Show all to clear");
  }
  // "Show in the diagram" links: target their node (and scroll to it), as focusNode() does in the report.
  doc.querySelectorAll<HTMLAnchorElement>("a[onclick]").forEach((a) => {
    const id = /focusNode\('([^']*)'\)/.exec(a.getAttribute("onclick") ?? "")?.[1];
    const k = id === undefined ? undefined : index.get(id);
    if (k !== undefined) a.href = inFrame(`#rcn-${k}`);
  });
  return nodes
    .map((_, k) => `.dag:has(#rcn-${k}:target) .node:not(.rcl-${k}),.dag:has(#rcn-${k}:target) path:not(.rcl-${k}){opacity:.15}.dag:has(#rcn-${k}:target) path.rcl-${k}{stroke:#333;stroke-width:1.8}`)
    .join("\n");
}

function inPageLinks(doc: Document) {
  doc.querySelectorAll<HTMLAnchorElement>('a[href^="#"]').forEach((a) => {
    const fragment = a.getAttribute("href")!;
    let target: HTMLElement | null = null;
    try {
      target = doc.getElementById(decodeURIComponent(fragment.slice(1)));
    } catch {
      /* a malformed escape: no target */
    }
    if (target && !target.closest("svg")) a.href = inFrame(fragment);
    else a.removeAttribute("href"); // leaving it would load the app's own page in the frame
  });
}
