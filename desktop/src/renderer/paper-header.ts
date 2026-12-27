// Reusable Paper-First editorial header with IntersectionObserver sticky mini-header.
// Displays title (Domine serif h1), authors, venue, year, OA/licence, clickable DOI, folder reveal,
// and read-only provenance badge (never a mode toggle).
import { host } from "./api";
import type { PackageTrack, ProvenanceMode } from "./types";
import { esc, showError, trackBadge } from "./util";

export interface PaperHeaderInfo {
  title: string;
  authors?: string[];
  year?: number | null;
  venue?: string | null;
  doi?: string | null;
  openAccess?: boolean | null;
  license?: string | null;
  path?: string | null;
  revealPackageId?: string | null;
  track?: PackageTrack | null;
  provenance?: ProvenanceMode | null;
  /** Optional extra chips placed inline with track/provenance/OA chips (kept clear of the corner ribbon). */
  extraChipsHtml?: string;
  /** Optional right-aligned action buttons HTML (e.g. Refresh). */
  actionsHtml?: string;
}

/** Extract normalized bibliographic fields from a raw OpenAlex metadata JSON object (if present). */
export function extractMetaFields(meta: Record<string, any> | null | undefined): Pick<PaperHeaderInfo, "authors" | "year" | "venue" | "doi" | "openAccess" | "license"> {
  if (!meta || typeof meta !== "object") return {};
  const authors = Array.isArray(meta.authorships)
    ? meta.authorships.map((a: any) => a?.author?.display_name).filter((x: unknown): x is string => typeof x === "string" && !!x.trim())
    : Array.isArray(meta.authors)
      ? meta.authors.filter((x: unknown): x is string => typeof x === "string" && !!x.trim())
      : undefined;
  const year = typeof meta.publication_year === "number" ? meta.publication_year : typeof meta.year === "number" ? meta.year : null;
  const loc = meta.best_oa_location ?? meta.primary_location ?? {};
  const venue = meta.primary_location?.source?.display_name ?? (typeof meta.venue === "string" ? meta.venue : null);
  const rawDoi = typeof meta.doi === "string" ? meta.doi : typeof meta.identifiers?.doi === "string" ? meta.identifiers.doi : null;
  const doi = rawDoi ? rawDoi.replace(/^https?:\/\/(?:dx\.)?doi\.org\//i, "").trim() : null;
  const openAccess = typeof meta.open_access?.is_oa === "boolean"
    ? meta.open_access.is_oa
    : typeof meta.open_access === "boolean"
      ? meta.open_access
      : null;
  const license = typeof loc?.license === "string" ? loc.license : typeof meta.license === "string" ? meta.license : null;
  return { authors, year, venue, doi, openAccess, license };
}

/** Format the single bibliographic line (authors, year, venue). */
export function formatPaperMetaLine(info: Pick<PaperHeaderInfo, "authors" | "year" | "venue">): string {
  const parts: string[] = [];
  if (info.authors?.length) {
    const shown = info.authors.slice(0, 5).join(", ");
    parts.push(`${shown}${info.authors.length > 5 ? " et al." : ""}`);
  }
  if (info.year) parts.push(`(${info.year})`);
  const lead = parts.join(" ");
  if (info.venue) return lead ? `${lead} · ${info.venue}` : info.venue;
  return lead;
}

/** Read-only provenance pill (never interactive/toggleable). */
export function provenancePillHtml(mode: ProvenanceMode | null | undefined): string {
  if (mode === "pure_ai") return `<span class="tag done" data-provenance-badge="pure_ai">Pure AI</span>`;
  if (mode === "edited_ai") return `<span class="tag need" data-provenance-badge="edited_ai">Edited AI</span>`;
  if (mode === "custom") return `<span class="tag" data-provenance-badge="custom">Custom</span>`;
  return "";
}

export function paperHeaderHtml(info: PaperHeaderInfo): string {
  const metaLine = formatPaperMetaLine(info);
  const prov = provenancePillHtml(info.provenance);
  const track = info.track !== undefined ? trackBadge(info.track) : "";
  const doiHtml = info.doi
    ? `<a href="#" class="mono ph-doi" data-ph-doi="${esc(info.doi)}">doi:${esc(info.doi)}</a>`
    : "";
  const oaHtml = info.openAccess === true
    ? `<span class="tag done">Open access</span>`
    : info.openAccess === false
      ? `<span class="tag">Closed access</span>`
      : "";
  const licHtml = info.license ? `<span class="tag">${esc(info.license)}</span>` : "";
  const folderHtml = info.revealPackageId
    ? `<button type="button" class="link-btn ph-folder mono sm" data-ph-reveal="${esc(info.revealPackageId)}" title="${esc(info.path ?? "Show folder")}">Show folder</button>`
    : info.path
      ? `<span class="mono sm m ph-path" title="${esc(info.path)}">${esc(info.path)}</span>`
      : "";
  const chips = [track, info.extraChipsHtml ?? "", prov, oaHtml, licHtml].filter(Boolean).join(" ");
  const metaItems = [doiHtml, folderHtml].filter(Boolean).join(`<span class="ph-dot" aria-hidden="true">·</span>`);

  return `<header class="paper-first" id="paper-first">
    <div class="pf-top">
      <div class="pf-copy">
        ${chips ? `<div class="pf-chips">${chips}</div>` : ""}
        <h1 class="pf-title">${esc(info.title)}</h1>
        ${metaLine ? `<p class="pf-authors">${esc(metaLine)}</p>` : ""}
        ${metaItems ? `<p class="pf-meta">${metaItems}</p>` : ""}
      </div>
      ${info.actionsHtml ? `<div class="pf-actions">${info.actionsHtml}</div>` : ""}
    </div>
  </header>`;
}

/**
 * Bind interactive links inside the rendered paper header and mount a compact sticky mini-header
 * inside `#main` that appears ONLY once the full serif `<h1>` scrolls out of `#scroll`.
 * Returns a cleanup function.
 */
export function bindPaperHeader(
  root: HTMLElement,
  mainEl: HTMLElement,
  scrollEl: HTMLElement,
  info: PaperHeaderInfo,
): () => void {
  root.querySelectorAll<HTMLAnchorElement>("[data-ph-doi]").forEach((a) => {
    a.addEventListener("click", (e) => {
      e.preventDefault();
      host.openUrl(`https://doi.org/${a.dataset.phDoi}`).catch((err) => showError("Opening DOI", err));
    });
  });
  root.querySelectorAll<HTMLButtonElement>("[data-ph-reveal]").forEach((b) => {
    b.addEventListener("click", () => {
      host.revealPackage(b.dataset.phReveal!).catch((err) => showError("Showing folder", err));
    });
  });

  // Ensure a single compact sticky mini-header inside #main directly above #scroll.
  let mini = mainEl.querySelector<HTMLElement>("#paper-mini-hd");
  if (!mini) {
    mini = document.createElement("div");
    mini.id = "paper-mini-hd";
    mini.className = "paper-mini-hd";
    mini.hidden = true;
    scrollEl.before(mini);
  }
  const prov = provenancePillHtml(info.provenance);
  mini.innerHTML = `<span class="pm-title">${esc(info.title)}</span>${prov ? `<span class="pm-badges">${prov}</span>` : ""}`;
  mini.hidden = true;

  const target = root.querySelector<HTMLElement>(".pf-title");
  let obs: IntersectionObserver | null = null;
  if (target && typeof IntersectionObserver !== "undefined") {
    obs = new IntersectionObserver(
      (entries) => {
        const entry = entries[0];
        if (!mini) return;
        mini.hidden = entry.isIntersecting;
      },
      { root: scrollEl, threshold: 0.05 },
    );
    obs.observe(target);
  }

  return () => {
    obs?.disconnect();
    if (mini) mini.hidden = true;
  };
}
