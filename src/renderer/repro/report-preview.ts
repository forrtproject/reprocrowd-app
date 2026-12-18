// The in-app report preview is a sandboxed frame with no scripts (sandbox="allow-popups": only links that open a new window, which the app hands to the browser), so a package's report.html, which may
// come from someone else, never runs code in the app. Its provenance diagram highlights through a script, though, and
// its in-page links ("#x": the contents, "Show in the diagram") resolve against the app's own address, so following one
// would load the app's page into the frame. The parsed copy shown in the preview (never report.html itself) gets the
// same behaviour without scripts, using links to "about:srcdoc#x", which scroll within the frame:
// - each diagram node holds a link to itself; CSS (:target, :has) dims everything outside the targeted node's lineage,
//   as the report's script does. "Show all", a link to a spot above the diagram, clears it.
// - "Show in the diagram" links to its node; other in-page links to their target. All of them work by keyboard.
// - web links open in the browser; links to the package's other files (which only work in report.html itself) become text.
// Scripts, inline event handlers, <base> and refresh tags are dropped from the copy. The lineage is read as JSON data,
// and the injected CSS names nodes only by their index, never by text from the file. The main process also keeps the
// frame on the report if anything else tries to navigate it.

const SVG = "http://www.w3.org/2000/svg";
/** Diagrams with more nodes than this keep their links but get no highlighting rules (they would grow very large). */
const MAX_NODES = 1000;

/** A link the sandboxed frame follows within itself. */
const inFrame = (id: string) => `about:srcdoc#${encodeURIComponent(id)}`;

/** Rewrites `doc` (a DOMParser document of report.html) for the sandboxed preview. */
export function scriptFreeReport(doc: Document): void {
  const rules = provenance(doc); // reads the lineage before the scripts go
  inPageLinks(doc);
  // The frame would block them anyway; dropping scripts and inline handlers from the copy also keeps them out of the console.
  doc.querySelectorAll("script, base, meta[http-equiv='refresh' i]").forEach((el) => el.remove());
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

/** An id prefix no element of the report uses yet, so the added targets can't clash with its own. */
function freshPrefix(doc: Document, base: string): string {
  const used = [...doc.querySelectorAll("[id]")].map((e) => e.id);
  for (let n = 0; ; n++) {
    const prefix = n ? `${base}${n}-` : `${base}-`;
    if (!used.some((id) => id.startsWith(prefix))) return prefix;
  }
}

function provenance(doc: Document): string {
  const dag = doc.querySelector<SVGSVGElement>("svg.dag");
  const nodes = dag ? [...dag.querySelectorAll<SVGGElement>("g.node[data-node]")].filter((g) => g.querySelector("rect")) : [];
  if (!dag || !nodes.length) return "";
  let lineage: Record<string, unknown> = {};
  try {
    const parsed = JSON.parse(doc.getElementById("lineage")?.textContent ?? "{}");
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) lineage = parsed;
  } catch {
    /* no lineage: each node highlights only itself */
  }
  const P = freshPrefix(doc, "rcn");
  const index = new Map(nodes.map((g, k) => [g.dataset.node!, k]));
  const highlight = nodes.length <= MAX_NODES;
  if (highlight) {
    // Node k is in the lineage of node j (and gets class rcl-j) if j's lineage lists it, or it is j itself.
    const lin = nodes.map(() => [] as number[]);
    nodes.forEach((g, j) => {
      const rel = Array.isArray(lineage[g.dataset.node!]) ? (lineage[g.dataset.node!] as unknown[]) : [];
      const members = new Set([j, ...rel.map((x) => (typeof x === "string" ? index.get(x) : undefined)).filter((k): k is number => k !== undefined)]);
      for (const k of members) lin[k].push(j);
    });
    nodes.forEach((g, k) => g.classList.add(...lin[k].map((j) => `rcl-${j}`)));
    dag.querySelectorAll<SVGPathElement>("path[data-from][data-to]").forEach((p) => {
      const a = index.get(p.dataset.from!), b = index.get(p.dataset.to!);
      if (a === undefined || b === undefined) return;
      const both = new Set(lin[b]);
      p.classList.add(...lin[a].filter((j) => both.has(j)).map((j) => `rcl-${j}`));
    });
  }
  nodes.forEach((g, k) => {
    const rect = g.querySelector("rect")!;
    const fo = doc.createElementNS(SVG, "foreignObject");
    for (const a of ["x", "y", "width", "height"]) fo.setAttribute(a, rect.getAttribute(a) ?? "0");
    const link = doc.createElement("a");
    link.id = `${P}${k}`;
    link.setAttribute("href", inFrame(link.id));
    link.className = "rc-node";
    const title = g.querySelector("title")?.textContent?.trim() || g.querySelector("text")?.textContent?.trim() || g.dataset.node!;
    link.setAttribute("aria-label", highlight ? `Highlight the lineage of ${title}` : title);
    link.title = title;
    fo.append(link);
    g.append(fo);
  });
  if (highlight) {
    // "Show all": a link to a spot above the diagram, so no node is the target any more.
    const all = doc.createElement("a");
    all.id = `${P}all`;
    all.setAttribute("href", inFrame(all.id));
    all.className = "rc-show-all";
    all.textContent = "Show all (clear the highlighting)";
    (dag.closest(".dagwrap") ?? dag).before(all);
    // The report's own instructions say to click a node again; here "Show all" does that.
    for (const p of doc.querySelectorAll("#provenance p")) {
      for (const t of p.childNodes) if (t.nodeType === 3) t.textContent = t.textContent!.replace("click it again to clear", "use Show all to clear");
    }
  } else {
    const note = doc.createElement("p");
    note.className = "rc-show-all";
    note.textContent = `Lineage highlighting is off in this preview for diagrams with more than ${MAX_NODES} nodes; open the report file to use it.`;
    (dag.closest(".dagwrap") ?? dag).before(note);
  }
  // "Show in the diagram" links: target their node (and scroll to it), as focusNode() does in the report.
  doc.querySelectorAll("a[onclick]").forEach((a) => {
    const id = /focusNode\('([^']*)'\)/.exec(a.getAttribute("onclick") ?? "")?.[1];
    const k = id === undefined ? undefined : index.get(id);
    if (k !== undefined) a.setAttribute("href", inFrame(`${P}${k}`));
  });
  if (!highlight) return "";
  // Everything dims while a node is the target; the target's lineage stays (more specific, so it wins).
  return [`.dag:has(.rc-node:target) .node,.dag:has(.rc-node:target) path{opacity:.15}`,
    ...nodes.map((_, k) => `.dag:has(#${P}${k}:target) .rcl-${k}{opacity:1}.dag:has(#${P}${k}:target) path.rcl-${k}{stroke:#333;stroke-width:1.8}`)].join("\n");
}

/** The element a "#fragment" link points at, as the browser finds it: the fragment as written, else percent-decoded. */
function fragmentTarget(doc: Document, fragment: string): HTMLElement | null {
  if (!fragment) return null;
  const raw = doc.getElementById(fragment);
  if (raw) return raw;
  try {
    return doc.getElementById(decodeURIComponent(fragment));
  } catch {
    return null; // a malformed escape
  }
}

/** In-page links scroll within the frame; web links open in the browser (a new window, which the app hands to the
 *  browser and never opens itself); links to the package's other files lead nowhere in the preview, so they become text. */
function inPageLinks(doc: Document) {
  doc.querySelectorAll("a[href], area[href]").forEach((a) => {
    const href = a.getAttribute("href")!.replace(/^[\t\n\f\r ]+|[\t\n\f\r ]+$/g, ""); // as the browser trims it
    if (/^https?:\/\//i.test(href)) {
      a.setAttribute("target", "_blank");
      a.setAttribute("rel", "noopener noreferrer");
      return;
    }
    a.removeAttribute("target"); // anything else stays in the frame (a new window opens web pages only)
    if (href.startsWith("about:srcdoc#")) return; // set above
    const target = href.startsWith("#") ? fragmentTarget(doc, href.slice(1)) : null;
    if (target && !target.closest("svg")) a.setAttribute("href", inFrame(target.id));
    else a.removeAttribute("href"); // a relative link would load the app's own address in the frame
  });
}
