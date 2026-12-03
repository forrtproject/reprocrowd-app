// The comparison of reproduced results with the paper: numbers by the reported rounding and a tolerance (the package's
// stored comparison settings), tables cell by cell, figures side by side with crops of the originals. It serves the old
// Run screen (every target) and a finished claim run's tab (only the claim's own targets).
import { pkg } from "../api";
import type { Comparison, CompareRow, CropOutcome, FigureOriginal, Status } from "../types";
import { FIGURE_HEIGHT } from "../state";
import { blobUrl, esc, showError, trunc } from "../util";
import type { Wizard } from "./wizard";

export const STATUS_LABEL: Record<Status, string> = { match: "match", within: "within tolerance", deviation: "deviation", missing: "missing", figure: "compare visually", unparsable: "unparsable" };

/** The original figures come from the paper, so the button also stands alone where there is no comparison yet. */
export function cropButtonHtml(): string {
  return `<button id="rp-crop" type="button" title="Get the original figures of figure targets: as published where possible, otherwise from the PDF">Get original figures</button>`;
}

/** The comparison with its toolbar (figure size, Get original figures); `only` limits the rows to those targets. */
export function comparisonHtml(cmp: Comparison, originals: FigureOriginal[] = [], only?: Set<string>): string {
  const rows = only ? cmp.rows.filter((r) => only.has(r.target)) : cmp.rows;
  const summary = only ? rows.reduce<Record<string, number>>((s, r) => ((s[r.status] = (s[r.status] ?? 0) + 1), s), {}) : cmp.summary;
  const summaryHtml = `<p class="summary">${Object.entries(summary).map(([k, v]) => `<span class="st st-${k}">${STATUS_LABEL[k as Status] ?? k}: ${v}</span>`).join(" ")}</p>`;
  const problems = cmp.output_errors.length ? `<div class="warn"><ul>${cmp.output_errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></div>` : "";
  const bar = `<div class="cmp-bar">
      ${rows.some((r) => r.type === "figure") ? `<label title="Height of the figures in the table; they never get wider than their column">Figure size <input id="rp-figsize" type="range" min="${FIGURE_HEIGHT.min}" max="${FIGURE_HEIGHT.max}" step="20" /></label>` : ""}
      ${cropButtonHtml()}</div>`;
  const table = rows.length
    ? `<table class="tbl-list tbl-compare"><colgroup><col class="c-id" /><col /><col class="c-reported" /><col class="c-reproduced" /><col class="c-dev" /><col class="c-status" /></colgroup><thead><tr><th>ID</th><th>Result</th><th>Reported</th><th>Reproduced</th><th>Dev.</th><th>Status</th></tr></thead><tbody>${rows.map((r) => rowHtml(r, originals.find((o) => o.target === r.target))).join("")}</tbody></table>`
    : only ? `<p class="hint">None of this claim's values are in the comparison.</p>` : "";
  return `<div class="cmp-block" data-cmp>${bar}${problems}${summaryHtml}${table}</div>`;
}

// Object URLs of the images on screen: one comparison at a time, so a new bind revokes the previous one's (its
// elements are gone after a redraw) and stops its image loading.
let urls: string[] = [];
let generation = 0;

/** Wire up what comparisonHtml drew inside `el`: the figure-size control, the original-figures button, the images. */
export function bindComparison(el: HTMLElement, w: Wizard): void {
  const st = w.app.state;
  const block = el.querySelector<HTMLElement>("[data-cmp]");
  block?.style.setProperty("--fig-h", `${st.figureHeight}px`);
  // Rescales live, without a redraw (which would load the images again).
  const figsize = el.querySelector<HTMLInputElement>("#rp-figsize");
  if (block && figsize) {
    figsize.value = String(st.figureHeight);
    figsize.addEventListener("input", () => {
      st.figureHeight = Number(figsize.value);
      block.style.setProperty("--fig-h", `${st.figureHeight}px`);
    });
    figsize.addEventListener("change", () => w.app.save());
  }
  el.querySelector("#rp-crop")?.addEventListener("click", async () => {
    const out = await w.busy("crop", "Getting the original figures", () => pkg.put<CropOutcome[]>("/figures", {}));
    const bad = out?.data.filter((o) => !o.ok) ?? [];
    if (bad.length) showError("Getting some figures", new Error(bad.map((o) => `${o.target}: ${o.error}`).join("\n")));
    const count = (method: CropOutcome["method"]) => out?.data.filter((o) => o.ok && o.method === method).length ?? 0;
    const kinds = [[count("published"), "published"], [count("crop"), "cropped from the PDF"], [count("page"), "full page"]].filter(([n]) => n).map(([n, kind]) => `${n} ${kind}`);
    const note = out?.data.find((o) => o.note)?.note;
    if (kinds.length) w.setStatus(`Original figures: ${kinds.join(", ")}${note ? ` (${note})` : ""}`);
  });
  void loadImages(el);
}

async function loadImages(el: HTMLElement) {
  urls.forEach(URL.revokeObjectURL);
  const mine: string[] = (urls = []);
  const mygen = ++generation;
  for (const img of el.querySelectorAll<HTMLImageElement>("img[data-src]")) {
    if (mygen !== generation) return; // superseded by a redraw
    try {
      const url = blobUrl(await pkg.bytes(img.dataset.src!), "image/png");
      if (mygen !== generation) return URL.revokeObjectURL(url);
      mine.push(url);
      img.src = url;
    } catch {
      img.replaceWith(Object.assign(document.createElement("span"), { className: "muted", textContent: img.alt }));
    }
  }
}

function rowHtml(r: CompareRow, original?: FigureOriginal): string {
  const main = `<tr><td><b>${esc(r.target)}</b></td><td>${esc(trunc(r.description, 200))}</td><td>${esc(r.expected_text)}</td>
    <td>${esc(trunc(r.reproduced_text, 60))}${r.note ? `<div class="muted small">${esc(r.note)}</div>` : ""}</td>
    <td>${r.deviation != null && Number.isFinite(r.deviation) ? `${r.deviation.toFixed(2)}%` : ""}</td><td class="st st-${r.status}">${STATUS_LABEL[r.status]}</td></tr>`;
  if (r.type === "figure") {
    const rep = r.status === "figure" ? `<img data-src="/files/${r.reproduced_text.split("/").map(encodeURIComponent).join("/")}" alt="(reproduced figure not readable)" />` : `<span class="muted">not produced</span>`;
    const kind = original?.method === "published" ? "published image" : original?.method === "page" ? `full page ${original.page}, no exact crop` : "";
    return main + `<tr><td></td><td colspan="5"><div class="figs"><figure><figcaption>Original${kind ? ` <span class="muted">(${kind})</span>` : ""}</figcaption><img data-src="/figures/${encodeURIComponent(r.target)}" alt="(not yet: Get original figures)" /></figure><figure><figcaption>Reproduced</figcaption>${rep}</figure></div></td></tr>`;
  }
  if (r.cells)
    return main + `<tr><td></td><td colspan="5"><details><summary>Cells (${r.matched ?? 0}/${r.total ?? 0})</summary><div class="tbl-wrap"><table class="cells">${r.cells.map((row) => `<tr>${row.map((c) => `<td class="st-${c.status}" title="reported ${esc(c.expected)}${c.deviation != null ? ` · dev ${c.deviation.toFixed(2)}%` : ""}">${esc(c.reproduced)}<br><small>${esc(c.expected)}</small></td>`).join("")}</tr>`).join("")}</table></div></details></td></tr>`;
  return main;
}
