// Step 7, for a paper whose text came from a file on the user's computer: what publishing it needs (#131, #76).
// The submitter declares permission to share the reproduction's results (not the paper file, which is never uploaded,
// nor the inputs, which keep their licences). The paper is identified by its DOI, checked against the file, or, if it has
// none, by a source and version the submitter confirms. A missing DOI can be looked up by title, with the user's consent.
import { host, PaperSharingStatus, WorkCandidate } from "../api";
import { esc, tip } from "../util";
import type { StageHost } from "./wizard";

const CHECK_TEXT = {
  match: "The file matches the DOI",
  uncertain: "The file may not be the DOI's paper",
  mismatch: "The file doesn't match the DOI",
  unavailable: "The file's text couldn't be read for the check",
} as const;

export function checkDetail(c: NonNullable<PaperSharingStatus["check"]>): string {
  const doi = c.doi_in_file === "same" ? "it names this DOI" : c.doi_in_file === "other" ? `it names another DOI, ${c.other_doi} (another version, such as a preprint?)` : "it names no DOI";
  return `In the file's opening text ${doi}; the title is ${c.title_found ? "" : "not "}there; ${c.authors_found} of ${c.authors_checked} author names ${c.authors_found === 1 ? "was" : "were"} found.`;
}

export class PaperSharingPanel {
  status?: PaperSharingStatus;
  private error?: string;
  private candidates?: WorkCandidate[] | Error;
  private searching = false;
  private noDoi = false;
  /** What the user typed into the search and source fields, kept across redraws. */
  private query: { title?: string; year?: string; author?: string } = {};
  private draft?: Record<string, string>;
  private version?: string;

  constructor(private w: StageHost) {}

  async load() {
    [this.status, this.error] = await this.w.pkg.get<PaperSharingStatus>("/paper-sharing").then((s) => [s, undefined] as const, (e) => [undefined, (e as Error).message] as const);
    if (this.status?.declaration?.source && !this.status.doi) this.noDoi = true;
  }

  get required() {
    return !!this.status?.required;
  }

  /** The checklist line for a destination (Zenodo takes a paper identified by its source; pilots need the DOI). */
  check(dest: "zenodo" | "github"): [boolean, string] {
    const s = this.status;
    if (!s?.current) return [false, s?.stale_reason ? `The declaration for the paper file is out of date (${s.stale_reason})` : "Your declaration for the paper file (above)"];
    if (dest === "github" && !s.doi) return [false, "GitHub pilots need the paper's DOI"];
    return [true, s.doi ? `Paper file declared for DOI ${s.doi}` : "Paper file declared, identified by its source"];
  }

  html(): string {
    const s = this.status;
    if (this.error) return `<section class="card"><h3>Paper source</h3><p class="warn-inline small">${esc(this.error)}</p></section>`;
    if (!s?.required) return "";
    const d = s.current ? s.declaration : null;
    const busy = this.w.running.has("sharing") ? "disabled" : "";
    const title = (this.w.app.summary().title as string | undefined) ?? "";
    const check = s.check;
    const doiPart = s.doi
      ? `<p>DOI <code>${esc(s.doi)}</code></p>
         ${!s.metadata ? `<p class="hint">The file is checked against the DOI's title and authors from OpenAlex.</p><div class="actions"><button id="ps-fetch" ${busy}>Check the file against its DOI</button></div>`
          : check ? `<p class="${check.status === "match" ? "ok" : "warn-inline"} small"><b>${esc(CHECK_TEXT[check.status])}.</b> ${esc(checkDetail(check))}</p>` : ""}`
      : `<p class="warn-soft small">The paper has no DOI here. Add it if it has one: the record then links to the paper and can be found from it.</p>
         <label>DOI <span class="row"><input id="ps-doi" placeholder="10.xxxx/…" spellcheck="false" /><button id="ps-doi-use" ${busy}>Use this DOI</button></span></label>
         <details ${this.candidates || this.searching || this.query.title !== undefined ? "open" : ""}><summary>Look up the DOI by the paper's title</summary>
           <p class="hint">Sends only the title, and the year if you give one, to OpenAlex. The author's name isn't sent; it only orders the results.</p>
           <div class="grid3"><label>Title <input id="ps-q-title" value="${esc(this.query.title ?? title)}" /></label><label>Year <input id="ps-q-year" inputmode="numeric" placeholder="optional" value="${esc(this.query.year ?? "")}" /></label><label>An author <input id="ps-q-author" placeholder="optional" value="${esc(this.query.author ?? "")}" /></label></div>
           <div class="actions"><button id="ps-search" ${this.searching ? "disabled" : ""}>${this.searching ? "Searching…" : "Search OpenAlex"}</button></div>
           ${this.candidates instanceof Error ? `<p class="warn-inline small">${esc(this.candidates.message)}</p>` : this.candidates ? (this.candidates.length ? `<ul class="small">${this.candidates.map((c) => `<li><b>${esc(c.title ?? "(no title)")}</b> ${esc(c.authors.slice(0, 3).join(", "))}${c.year ? ` (${c.year})` : ""}${c.venue ? ` · <i>${esc(c.venue)}</i>` : ""} · <code>${esc(c.doi)}</code> <button data-ps-doi="${esc(c.doi)}" ${busy}>Use this DOI</button></li>`).join("")}</ul>` : `<p class="small muted">No work with a DOI matches this title.</p>`) : ""}
         </details>
         <label class="inline"><input type="checkbox" id="ps-nodoi" ${this.noDoi ? "checked" : ""} /> The paper has no DOI (confirmed)</label>
         ${this.noDoi ? this.sourceForm(title) : ""}`;
    return `<section class="card submit-card paper-sharing">
      <h3>Paper source ${tip("The paper file itself is never uploaded. The inputs follow their own licences, and you choose below whether to include them.")}</h3>
      <p>The paper's text comes from a file on your computer. To publish, declare that you may share this reproduction's results. Local work needs nothing more.</p>
      ${doiPart}
      ${d ? `<p class="ok small">✓ You declared permission to share the results ${d.doi ? `for DOI <code>${esc(d.doi)}</code>` : `for “${esc(d.source?.title ?? "")}” (${esc(d.source?.version ?? "")})`}${d.version ? ` (your file: ${esc(d.version)})` : ""}${d.mismatch_confirmed ? ", confirming the file is this paper although the check disagreed" : ""}.</p>
        <div class="actions"><button id="ps-withdraw" ${busy}>Withdraw</button></div>`
      : `${s.stale_reason ? `<p class="warn-inline small">Your earlier declaration is out of date: ${esc(s.stale_reason)}.</p>` : ""}
        ${check?.status === "mismatch" ? `<label class="inline"><input type="checkbox" id="ps-mismatch" /> The file is this DOI's paper, although the check disagrees</label>` : ""}
        ${s.doi ? `<label>Which version of the paper is your file? <input id="ps-version" value="${esc(this.version ?? s.declaration?.version ?? "")}" placeholder="e.g. version of record, accepted manuscript, preprint" /></label>` : ""}
        <label class="inline"><input type="checkbox" id="ps-permission" /> I have permission to share this reproduction's results</label>
        <div class="actions"><button id="ps-declare" class="primary" ${busy} ${s.doi && !s.metadata ? "disabled" : ""}>Save the declaration</button></div>`}
    </section>`;
  }

  private sourceForm(title: string) {
    const src = this.status?.declaration?.source;
    const d = this.draft;
    const v = (key: string, x: unknown) => esc(d ? d[key] : x ?? "");
    return `<div class="grid3">
      <label>Title <input id="ps-s-title" value="${v("title", src?.title ?? title)}" /></label>
      <label>Authors <input id="ps-s-authors" value="${v("authors", src?.authors.join("; "))}" placeholder="Family, Given; …" /></label>
      <label>Year <input id="ps-s-year" value="${v("year", src?.year)}" inputmode="numeric" /></label>
      <label>Venue <input id="ps-s-venue" value="${v("venue", src?.venue)}" placeholder="journal, proceedings, book" /></label>
      <label>Where it is available <input id="ps-s-url" value="${v("url", src?.url)}" placeholder="https://…" /></label>
      <label>Version of the file <input id="ps-s-version" value="${v("version", src?.version)}" placeholder="e.g. version of record" /></label></div>`;
  }

  bind(root: HTMLElement) {
    const q = <T extends HTMLElement = HTMLInputElement>(sel: string) => root.querySelector<T>(sel);
    const act = (label: string, fn: () => Promise<unknown>) => this.w.busy("sharing", label, fn);
    q("#ps-fetch")?.addEventListener("click", () => act("Checking the file against its DOI", () => this.w.pkg.post("/metadata", {})));
    const useDoi = (doi: string) => act("Linking the DOI", () => this.w.pkg.put("/metadata", { identifier: doi }));
    q("#ps-doi-use")?.addEventListener("click", () => {
      const doi = q("#ps-doi")!.value.trim();
      if (doi) void useDoi(doi);
    });
    root.querySelectorAll<HTMLElement>("[data-ps-doi]").forEach((b) => b.addEventListener("click", () => void useDoi(b.dataset.psDoi!)));
    q("#ps-search")?.addEventListener("click", async () => {
      // read the fields before redrawing, which replaces them
      this.query = { title: q("#ps-q-title")!.value, year: q("#ps-q-year")!.value.trim(), author: q("#ps-q-author")!.value.trim() };
      const year = Number(this.query.year) || undefined;
      this.searching = true;
      this.w.draw();
      this.candidates = await host.searchWorks({ title: this.query.title!, year, author: this.query.author || undefined }).catch((e) => e as Error);
      this.searching = false;
      this.w.draw();
    });
    q("#ps-version")?.addEventListener("input", (e) => { this.version = (e.target as HTMLInputElement).value; });  // kept across redraws
    q("#ps-nodoi")?.addEventListener("change", (e) => {
      this.noDoi = (e.target as HTMLInputElement).checked;
      this.w.draw();
    });
    q("#ps-withdraw")?.addEventListener("click", () => act("Withdrawing the declaration", async () => {
      await this.w.pkg.del("/paper-sharing");
      this.version = undefined;
    }));
    q("#ps-declare")?.addEventListener("click", () => {
      const permission = !!q("#ps-permission")?.checked;
      if (!permission) {
        this.w.setStatus("Tick the box to declare that you may share the results", "error");
        return;
      }
      const val = (id: string) => q(id)?.value.trim() ?? "";
      if (this.status?.doi) this.version = val("#ps-version");  // "" when cleared: not refilled from the earlier declaration
      const mismatch = !!q("#ps-mismatch")?.checked;  // read before busy() redraws the card
      if (!this.status?.doi && this.noDoi)  // kept if the save is refused and the card is redrawn
        this.draft = Object.fromEntries(["title", "authors", "year", "venue", "url", "version"].map((k) => [k, val(`#ps-s-${k}`)]));
      const source = !this.status?.doi && this.noDoi ? {
        title: val("#ps-s-title"), version: val("#ps-s-version"), authors: val("#ps-s-authors").split(";").map((a) => a.trim()).filter(Boolean),
        year: Number(val("#ps-s-year")) || null, venue: val("#ps-s-venue") || null, url: val("#ps-s-url") || null,
      } : undefined;
      const typed = this.version, draft = this.draft;
      void act("Saving the declaration", async () => {
        const r = await this.w.pkg.put("/paper-sharing", { results_permission: true, mismatch_confirmed: mismatch, ...(source ? { source } : { version: typed || undefined }) });
        if (this.draft === draft) this.draft = undefined;  // saved: show the declaration as stored, unless edited meanwhile
        if (this.version === typed) this.version = undefined;
        return r;
      });
    });
  }
}
