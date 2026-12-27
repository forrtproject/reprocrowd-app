// Step 1: the inputs of the reproduction.
//   The paper's text: its JATS XML from Europe PMC or PLOS, parsed (retrieved by the app; shown here, nothing to choose).
//   Input files:      the study's published data (POST …/inputs; zip archives are unpacked).
import { ApiError, host, pkg, type Work } from "../api";
import { PURE_AI_VOIDING_LABEL } from "../pure-ai-guard";
import { countSentences } from "../doc";
import { ROLES, type AcquireFailure, type AcquireFile, type AcquireLink, type Action, type AcquirePreview, type AcquireResult, type Document, type Resource, type Role } from "../types";
import { confirmDialog, esc, modal, plural, sizeText } from "../util";
import { AutomationPanel } from "./automation";
import type { Step, Wizard } from "./wizard";

const REPOSITORIES = "Zenodo, OSF, GitHub, GitLab, Figshare";
/** The failure code of a file left out because it didn't fit in the download limit. */
const SKIPPED = "acquire_too_large";

/** The status-bar line after a fetch. */
function fetchStatus(r: AcquireResult): [string, "info" | "error"] {
  if (!r.links.length) return [`No data or code links found in the manuscript (looked for ${REPOSITORIES})`, "info"];
  const n = r.resources.length;
  const existing = r.existing.length;
  const links = r.failures.filter((x) => !x.file).length;
  const skipped = r.failures.filter((x) => x.file && x.code === SKIPPED).length;
  const files = r.failures.filter((x) => x.file && x.code !== SKIPPED).length;
  const problems = [
    links && `${plural(links, "link")} could not be read`,
    files && `${plural(files, "file")} could not be downloaded`,
    skipped && `${plural(skipped, "file")} skipped (download limit)`,
  ].filter(Boolean);
  const result = [n && `${plural(n, "file")} added`, existing && `${existing} already present`].filter(Boolean).join(", ") || "no files added";
  return [`Fetched supplemental materials: ${result} from ${plural(r.links.length, "link")}${problems.length ? `; ${problems.join(", ")} (see the list below)` : ""}`, n || existing || !problems.length ? "info" : "error"];
}

type InputRes = Resource & { reprocrowd: Extract<Resource["reprocrowd"], { kind: "input" }> };


/** A file's size for the fetch dialog; null means the repository didn't say (an empty file is 0 B). */
const fileSize = (n: number | null) => (n === null ? "size unknown" : sizeText(n));
const MB = 2 ** 20;

/** Which link a file or failure belongs to: links to different branches or folders of one repository are different sources. */
const linkKey = (x: { repo: string; source: string }) => `${x.repo}:${x.source}`;

/** What a git link resolved to, for the dialog: "branch or tag feature/x, folder data, commit 1a2b3c4". */
function resolved(l: AcquireLink) {
  if (!l.commit) return "";
  const parts = [l.ref ? (/^[0-9a-f]{7,40}$/.test(l.ref) && l.commit.startsWith(l.ref) ? "" : `<code>${esc(l.ref)}</code>`) : "default branch", l.subtree ? `folder <code>${esc(l.subtree)}</code>` : "", `commit <code>${esc(l.commit.slice(0, 7))}</code>`];
  return ` <span class="muted">· ${parts.filter(Boolean).join(", ")}</span>`;
}

/** ``rel``, or ``rel`` with -2, -3 … before the extension if ``used`` holds it (as the backend's Package.free_path). */
function freePath(rel: string, used: Set<string>) {
  if (!used.has(rel)) return rel;
  const cut = rel.lastIndexOf("/"), head = rel.slice(0, cut + 1), name = rel.slice(cut + 1);
  const dot = name.indexOf("."), stem = dot < 0 ? name : name.slice(0, dot), ext = dot < 0 ? "" : name.slice(dot);
  let i = 2;
  while (used.has(`${head}${stem}-${i}${ext}`)) i++;
  return `${head}${stem}-${i}${ext}`;
}

/** The user's choice: the keys of the files to download (always explicit, so a repository that changed since the
 *  preview can't add files nobody saw) and the commit each git link was shown at. */
interface FetchChoice { keys: string[]; commits: Record<string, string> }

/** Ask the user what to download: all files, only the checked ones, or nothing (null). Nothing is downloaded without
 *  this choice. Files larger than the warning threshold (warn_download_mb, 50 MB by default; adjustable here for this
 *  fetch) are flagged and start unticked, and the dialog warns when the selection exceeds the threshold or includes
 *  files of unknown size. Links that couldn't be read are listed with the reason; the download limit applies to each link, so a link whose chosen files add
 *  up to more than it is flagged (files beyond the limit would be skipped). Files already in the package (fetched
 *  before), and files an earlier link already lists, are shown as such, can't be chosen, and don't count towards the
 *  sizes; when every file is already there, the dialog says so and offers no download. A file whose name a file in the
 *  package already holds starts unticked and says which name it would get instead: nothing is overwritten. */
function fetchDialog(p: AcquirePreview): Promise<FetchChoice | null> {
  return new Promise((resolve) => {
    const groups = p.links.map((link) => ({
      link,
      files: p.files.filter((f) => linkKey(f) === linkKey(link)),
      failure: p.failures.find((x) => linkKey(x) === linkKey(link)),
    }));
    const labelOf = new Map(p.links.map((l) => [linkKey(l), l.label]));
    const byKey = new Map(p.files.map((f) => [f.key, f]));
    const listedUnder = (key: string) => { const f = byKey.get(key); return (f && labelOf.get(linkKey(f))) ?? "another link"; };
    const skipped = (f: AcquireFile) => f.present || !!f.duplicate_of;
    let warn = p.warn_bytes ?? 0; // 0: no warning
    const large = (f: AcquireFile) => warn > 0 && f.size !== null && f.size > warn;
    const fresh = p.files.filter((f) => !skipped(f));
    const present = p.files.filter((f) => f.present && !f.duplicate_of).length;
    const conflicts = fresh.filter((f) => f.conflict).length;
    // Where each file lands is worked out again for the files ticked so far (as the backend stores them: in order, each
    // under a free name), so leaving out the first of two same-named files shows the second under its plain name.
    const saved = (f: AcquireFile) => f.saved_as ? ` <span class="rp-fetch-warn" data-saved="${esc(f.key)}" hidden></span>` : "";
    const savedNote = (f: AcquireFile, as: string) => `saved as <code>${esc(as.replace(/^inputs\//, ""))}</code>${f.conflict
      ? `: <code>${esc(f.conflict.replace(/^inputs\//, ""))}</code> is already in the package and is kept` : ""}`;
    const html = groups.map(({ link, files, failure }, g) => {
      const mine = files.filter((f) => !skipped(f));
      const rows = files.map((f) => f.present
        ? `<label class="rp-file rp-present" title="Fetched before; fetching again skips it"><input type="checkbox" disabled /><code>${esc(f.path)}</code> <span class="muted">${fileSize(f.size)}</span> <span class="badge">already added</span></label>`
        : f.duplicate_of
        ? `<label class="rp-file rp-present" title="The same file at the same commit; it is downloaded once"><input type="checkbox" disabled /><code>${esc(f.path)}</code> <span class="muted">${fileSize(f.size)}</span> <span class="badge">also under ${esc(listedUnder(f.duplicate_of))}</span></label>`
        : `<label class="rp-file"><input type="checkbox" data-group="${g}" data-key="${esc(f.key)}" data-size="${f.size ?? ""}" ${f.conflict || large(f) ? "" : "checked"} /><code>${esc(f.path)}</code> <span class="muted">${fileSize(f.size)}</span> <span class="badge rp-large" hidden>large</span>${saved(f)}</label>`).join("");
      const note = failure ? `<p class="rp-fetch-warn">Could not be read: ${esc(failure.error)}</p>`
        : !files.length ? `<p class="muted">No files found.</p>`
        : !mine.length ? `<p class="muted">All ${plural(files.length, "file")} already in the package or listed above.</p>` : "";
      const all = mine.length ? `<label class="rp-file"><input type="checkbox" data-all="${g}" /> all ${mine.length}${mine.length < files.length ? " new" : ""} ${mine.length === 1 ? "file" : "files"}</label>` : "";
      return `<div class="rp-group"><h4><a href="${esc(link.url)}" target="_blank" rel="noopener">${esc(link.label)}</a> <span class="muted">(${esc(link.kind)})</span>${resolved(link)}</h4>
        ${note}${all}<div class="rp-group-files">${rows}</div><p class="rp-fetch-warn" data-over="${g}" hidden></p></div>`;
    }).join("");
    const unknown = fresh.filter((f) => f.size === null).length;
    const bigStart = fresh.filter(large).length;
    const found = `Found ${plural(p.links.length, "link")} with ${plural(fresh.length + present, "file")}`;  // a file two links list counts once
    const summary = !p.files.length ? `${found}.`
      : !fresh.length ? `${found}. All of them are already in the package, so there is nothing new to download.`
      : `${found}${present ? `, ${present} already in the package. The ${fresh.length} new ${fresh.length === 1 ? "file takes" : "files take"}` : ","} <b>${sizeText(p.total_bytes)}</b> in total${unknown ? ` (plus ${plural(unknown, "file")} of unknown size)` : ""}.
        Files beyond the ${sizeText(p.limit_bytes)} download limit per link are skipped.${bigStart ? ` ${plural(bigStart, "file")} larger than ${sizeText(warn)} ${bigStart === 1 ? "starts" : "start"} unticked.` : ""}${conflicts ? ` ${plural(conflicts, "file")} would be saved under another name because a file in the package already has the name; ${conflicts === 1 ? "it starts" : "they start"} unticked.` : ""} Choose what to download:`;
    const dlg = modal("dlg-fetch", `
      <h3>Fetch supplemental materials</h3>
      <p>${summary}</p>
      ${fresh.length ? `<div class="rp-fetch-tools"><label class="rp-file"><input type="checkbox" id="rp-fetch-every" /> Select all ${fresh.length}${present ? " new" : ""} ${fresh.length === 1 ? "file" : "files"}</label>
        <label class="rp-file" title="Downloads above this size are flagged, and so are single files larger than it. The default comes from warn_download_mb under [downloads] in the backend configuration (Settings); 0 turns the warning off.">Warn above <input type="number" id="rp-fetch-warn-mb" min="0" step="1" value="${Math.round(warn / MB)}" /> MB</label></div>` : ""}
      <div class="rp-fetch-list">${html}</div>
      <p class="rp-fetch-warn" id="rp-fetch-big" hidden></p>
      <p class="muted" id="rp-fetch-sum" ${fresh.length ? "" : "hidden"}></p>
      <menu>
        <button value="cancel">${fresh.length ? "Don't download" : "Close"}</button>
        ${fresh.length ? `<button value="selected" class="primary">Download selected</button><button value="all" class="primary" id="rp-fetch-all">Download all${present ? " new" : ""}</button>` : ""}
      </menu>`);
    const boxes = (g?: number) => [...dlg.querySelectorAll<HTMLInputElement>(g === undefined ? "input[data-key]" : `input[data-group="${g}"]`)];
    const update = () => {
      const on = boxes().filter((c) => c.checked);
      const ticked = new Set(on.map((c) => c.dataset.key!));
      // a conflict counts as taken too: on a case-insensitive disk, Data.csv in the package holds the name data.csv
      const used = new Set([...(p.taken ?? []), ...fresh.map((f) => f.conflict).filter((c): c is string => !!c)]);
      fresh.forEach((f) => {
        const el = dlg.querySelector<HTMLElement>(`[data-saved="${CSS.escape(f.key)}"]`);
        if (!el) return;
        const as = freePath(`inputs/${f.name}`, used);
        if (ticked.has(f.key)) used.add(as);
        el.hidden = as === `inputs/${f.name}`;
        el.innerHTML = el.hidden ? "" : savedNote(f, as);
      });
      const bytes = on.reduce((n, c) => n + Number(c.dataset.size), 0);
      const sel = dlg.querySelector<HTMLButtonElement>('button[value="selected"]');
      if (sel) sel.disabled = !on.length;
      const every = dlg.querySelector<HTMLInputElement>("#rp-fetch-every");
      if (every) { every.checked = on.length === fresh.length; every.indeterminate = !every.checked && on.length > 0; }
      boxes().forEach((c) => { c.parentElement!.querySelector<HTMLElement>(".rp-large")!.hidden = !(warn > 0 && c.dataset.size !== "" && Number(c.dataset.size) > warn); });
      const unknownOn = on.filter((c) => c.dataset.size === "").length;
      dlg.querySelector("#rp-fetch-sum")!.textContent = `Selected: ${on.length} of ${fresh.length}${present ? " new" : ""} ${fresh.length === 1 ? "file" : "files"}, ${sizeText(bytes)}${unknownOn ? ` + ${unknownOn} of unknown size` : ""}`;
      const big = dlg.querySelector<HTMLElement>("#rp-fetch-big")!;
      const over = warn > 0 && bytes > warn;
      const warnUnknown = warn > 0 && unknownOn > 0;  // 0 turns the warning off, for unknown sizes too
      big.hidden = !over && !warnUnknown;
      big.textContent = [
        over && `The selection is ${sizeText(bytes)}, more than ${sizeText(warn)}.`,
        warnUnknown && `${plural(unknownOn, "selected file")} ${unknownOn === 1 ? "has an" : "have"} unknown size and could be large; the ${sizeText(p.limit_bytes)} download limit per link still applies.`,
      ].filter(Boolean).join(" ");
      const allBtn = dlg.querySelector<HTMLButtonElement>("#rp-fetch-all");
      if (allBtn) allBtn.textContent = `Download all${present ? " new" : ""} (${sizeText(p.total_bytes)}${unknown ? ` + ${unknown} of unknown size` : ""})`;
      groups.forEach((_, g) => {
        const mine = boxes(g);
        const all = dlg.querySelector<HTMLInputElement>(`input[data-all="${g}"]`);
        if (all) { all.checked = mine.every((c) => c.checked); all.indeterminate = !all.checked && mine.some((c) => c.checked); }
        const used = mine.filter((c) => c.checked).reduce((n, c) => n + Number(c.dataset.size), 0);
        const over = dlg.querySelector<HTMLElement>(`[data-over="${g}"]`)!;
        over.hidden = used <= p.limit_bytes;
        over.textContent = `The chosen files (${sizeText(used)}) exceed the ${sizeText(p.limit_bytes)} download limit; some will be skipped.`;
      });
    };
    dlg.querySelectorAll<HTMLInputElement>("input[data-all]").forEach((all) =>
      all.addEventListener("change", () => { boxes(Number(all.dataset.all)).forEach((c) => (c.checked = all.checked)); update(); }));
    boxes().forEach((c) => c.addEventListener("change", update));
    dlg.querySelector<HTMLInputElement>("#rp-fetch-every")?.addEventListener("change", (e) => {
      const on = (e.target as HTMLInputElement).checked;
      boxes().forEach((c) => (c.checked = on));
      update();
    });
    // For this fetch only: it changes the flags and the warning, not what is ticked (the user's choices stay).
    dlg.querySelector<HTMLInputElement>("#rp-fetch-warn-mb")?.addEventListener("input", (e) => {
      const mb = Number((e.target as HTMLInputElement).value);
      warn = Number.isFinite(mb) && mb > 0 ? mb * MB : 0;
      update();
    });
    update();
    let keys: string[] = [];
    dlg.querySelectorAll<HTMLButtonElement>("menu button").forEach((b) => {
      b.addEventListener("click", () => {
        // The files already in the package go along, so the fetch reports them as already present instead of not chosen.
        const chosen = b.value === "all" ? fresh.map((f) => f.key) : boxes().filter((c) => c.checked).map((c) => c.dataset.key!);
        keys = [...chosen, ...p.files.filter((f) => f.present && !f.duplicate_of).map((f) => f.key)];
        dlg.close(b.value);
      });
    });
    dlg.addEventListener("close", () => {
      const commits = Object.fromEntries(p.links.filter((l) => l.commit).map((l) => [linkKey(l), l.commit!]));
      resolve(dlg.returnValue === "all" || dlg.returnValue === "selected" ? { keys, commits } : null);
    });
  });
}

export class InputsStep implements Step {
  title = "Inputs";

  private inputs: InputRes[] = [];
  private docs = new Map<string, Document | Error>();
  private fetch?: AcquireResult;
  /** Links ("repo:id") the user chose no files from in the last fetch, so the list doesn't call them empty. */
  private unchosen = new Map<string, string>();

  private auto: AutomationPanel;

  constructor(private w: Wizard) {
    this.auto = new AutomationPanel(w);
  }

  pollMs = () => (this.auto.running ? 1500 : 10000);

  /** Fast while the automated workflow runs; slower when idle so CLI-started passes still appear. */
  poll() {
    return this.auto.poll();
  }

  async load() {
    this.inputs = this.w.extractionOnly ? [] : ((await pkg.get<Resource[]>("/inputs")) as InputRes[]);
    await this.auto.load();
    const name = this.w.app.jats();
    if (!(this.docs.get(name) && !(this.docs.get(name) instanceof Error))) this.docs.set(name, await this.w.app.loadDoc(name).catch((e) => e as Error));
  }

  /** The result of the last fetch: each detected link with the files it added and what failed, or why nothing was found. */
  private fetchList() {
    const f = this.fetch;
    if (!f) return "";
    if (!f.links.length)
      return `<div class="card rp-fetch">
      <div class="card-head"><h3>No data or code links found</h3></div>
      <p>The manuscript doesn't link to a record on a supported repository (${REPOSITORIES}).</p>
      <p class="hint">If the data or code is elsewhere (another repository, the journal's supplementary files, or "available on request"), download it yourself and add it with <b>Add files…</b> or <b>Add a folder…</b>.</p>
    </div>`;
    const rows = f.links.map((l) => {
      const mine = f.failures.filter((x) => linkKey(x) === linkKey(l));
      const linkErr = mine.find((x) => !x.file);
      const skipped = mine.filter((x) => x.file && x.code === SKIPPED);
      const fileErrs = mine.filter((x) => x.file && x.code !== SKIPPED);
      const files = l.added?.length ?? 0;
      const existing = l.existing?.length ?? 0;
      const parts: string[] = [];
      if (files) parts.push(`<span class="ok small">✓ ${plural(files, "file")} added</span>`);
      if (existing) parts.push(`<span class="muted">${existing} already present</span>`);
      if (linkErr) parts.push(`<span class="warn-inline">${files ? "stopped early" : "could not be fetched"}: ${esc(linkErr.error)}</span>`);
      if (!files && !existing && !linkErr && !fileErrs.length && !skipped.length)
        parts.push(`<span class="muted">${this.unchosen.get(linkKey(l)) ?? "no downloadable files in this record"}</span>`);
      const group = (list: AcquireFailure[], summary: (n: number) => string) =>
        list.length
          ? `<details><summary class="warn-inline">${summary(list.length)}</summary><ul>${list
              .map((x) => `<li><a href="${esc(x.file_url ?? "")}" target="_blank" rel="noopener">${esc(x.file ?? "")}</a>: ${esc(x.error)}</li>`)
              .join("")}</ul></details>`
          : "";
      const details = group(skipped, (n) => `${plural(n, "file")} skipped: over the download limit`) + group(fileErrs, (n) => `${plural(n, "file")} could not be downloaded`);
      return `<li><a href="${esc(l.url)}" target="_blank" rel="noopener">${esc(l.label)}</a> <span class="muted">(${esc(l.kind)})</span>${resolved(l)} — ${parts.join("; ")}${details}</li>`;
    }).join("");
    return `<div class="card rp-fetch">
      <div class="card-head"><h3>Detected data &amp; code links</h3><span class="muted">${plural(f.links.length, "link")}</span></div>
      <ul class="rp-links">${rows}</ul>
      <p class="hint">Click a link to open it; files it added appear in the table above. Files that were skipped or could not be downloaded can be downloaded from their links and added by hand.</p>
    </div>`;
  }

  /** A file's path as the list shows it. */
  private shown(name: string) {
    return this.inputs.find((r) => r.name === name)?.path.replace(/^inputs\//, "") ?? name;
  }

  /** The backend's in_use refusal, said for people: which files, used by which analysis steps, and where to change that. */
  private async inUse(err: ApiError, bulk: boolean): Promise<ApiError> {
    const p = err.problem as { by_input?: Record<string, string[]>; inputs?: string[] } | undefined;
    const byInput = p?.by_input ?? Object.fromEntries((p?.inputs ?? []).map((n) => [n, []]));
    const actions = await pkg.get<{ item: Action }[]>("/actions", { include_disabled: true }).catch(() => []);
    const step = (id: string) => {
      const a = actions.find((x) => x.item.id === id)?.item;
      return `<b>${esc(id)}</b>${a?.summary ? ` <span class="muted">${esc(a.summary)}</span>` : ""}`;
    };
    const names = Object.keys(byInput);
    const one = names.length === 1;
    const text = `${names.map((n) => this.shown(n)).join(", ")} ${one ? "is" : "are"} used by analysis steps; remove ${one ? "it" : "them"} from those steps in step 3 (Analysis plan) first.${bulk ? " Nothing was deleted." : ""}`;
    const html = `<p>${bulk ? `Nothing was deleted: ${one ? "this file is" : `these ${names.length} files are`}` : one ? "This file is" : `These ${names.length} files are`} used by analysis steps.
        Remove ${one ? "it" : "them"} from those steps in <b>3. Analysis plan</b> first.</p>
      <ul class="err-files">${names.map((n) => `<li><code>${esc(this.shown(n))}</code> — used by ${(byInput[n].length ? byInput[n] : ["an analysis step"]).map(step).join(", ")}</li>`).join("")}</ul>`;
    return new ApiError(text, err.problem, html);
  }

  draw(body: HTMLElement) {
    const app = this.w.app;
    const d = this.docs.get(app.jats());
    const ids = app.summary().identifiers ?? {};
    const contents = d instanceof Error ? `<span class="warn-inline">${esc(d.message)}</span>` : d ? `${d.sections.length} sections · ${countSentences(d)} sentences · ${d.figures.length} figures · ${d.tables.length} tables` : "";
    const archives = this.inputs.filter((r) => this.inputs.some((m) => m.reprocrowd.archive === r.name));
    const loose = this.inputs.filter((r) => !r.reprocrowd.archive && !archives.includes(r));
    const inputsBusy = ["upload", "fetch", "delete"].some((k) => this.w.running.has(k));
    const locked = inputsBusy || this.auto.active;
    const roleSel = (r: InputRes) => `<select data-f="role" ${locked || !r.reprocrowd.used ? "disabled" : ""}>${ROLES.map((x) => `<option ${x === r.reprocrowd.role ? "selected" : ""}>${x}</option>`).join("")}</select>`;
    const row = (r: InputRes, nested: string) => `<tr data-name="${esc(r.name)}" class="${nested} ${r.reprocrowd.used ? "" : "rp-disabled"}">
        <td><input type="checkbox" data-f="used" ${r.reprocrowd.used ? "checked" : ""} ${locked ? "disabled" : ""} title="Use this file in the reproduction" /></td>
        <td><code>${esc(nested ? r.path.split("/").slice(2).join("/") || r.path : r.path.replace(/^inputs\//, ""))}</code></td><td>${roleSel(r)}</td>
        <td><input data-f="note" value="${esc(r.reprocrowd.note)}" placeholder="note" ${locked || !r.reprocrowd.used ? "disabled" : ""} /></td>
        <td class="nowrap">${sizeText(r.bytes)}</td><td>${nested ? "" : `<button data-act="del" title="Delete from the package" ${locked ? "disabled" : ""}>✕</button>`}</td></tr>`;
    let rows = loose.map((r) => row(r, "")).join("");
    for (const a of archives) {
      const members = this.inputs.filter((m) => m.reprocrowd.archive === a.name);
      const off = members.filter((m) => !m.reprocrowd.used).length;
      rows += `<tr class="rp-archive" data-name="${esc(a.name)}"><td></td><td colspan="3"><span class="badge">zip</span> <b>${esc(a.path.replace(/^inputs\//, ""))}</b> <span class="muted">${members.length} files unpacked${off ? `, ${off} not used` : ""}</span></td><td class="nowrap">${sizeText(a.bytes)}</td><td><button data-act="del" title="Remove the archive and all its files" ${locked ? "disabled" : ""}>✕</button></td></tr>`;
      rows += members.map((m) => row(m, "rp-nested")).join("");
    }
    const counts = ROLES.map((r) => `${this.inputs.filter((i) => i.reprocrowd.used && i.reprocrowd.role === r && !archives.includes(i)).length} ${r}`).join(" · ");
    const busy = locked;

    // Bulk deletion. "Unselected" matches the backend: loose files not used, and archives none of whose files is
    // used; unused files in a partly used archive stay (members can't be deleted on their own, only left out).
    const members = (a: InputRes) => this.inputs.filter((m) => m.reprocrowd.archive === a.name);
    const deadArchives = archives.filter((a) => !members(a).some((m) => m.reprocrowd.used));
    const unusedTops = [...loose.filter((r) => !r.reprocrowd.used), ...deadArchives];
    const unusedCount = unusedTops.reduce((n, r) => n + (deadArchives.includes(r) ? members(r).length : 1), 0);
    const keptUnused = archives.filter((a) => !deadArchives.includes(a)).reduce((n, a) => n + members(a).filter((m) => !m.reprocrowd.used).length, 0);
    const files = this.inputs.filter((r) => !archives.includes(r));
    const authorCode = this.w.originalCode ? files.filter((r) => r.reprocrowd.role === "code") : [];
    const keptNote = keptUnused ? ` ${plural(keptUnused, "unticked file")} in partly used archives ${keptUnused === 1 ? "stays" : "stay"}: files can't be removed from an archive, only left out.` : "";
    const bulkButtons = `<button id="rp-del-unused" ${locked || !unusedCount ? "disabled" : ""} title="Delete the files that aren't ticked as used; an archive goes when none of its files is used.${keptNote}">Delete unselected${unusedCount ? ` (${unusedCount})` : ""}</button>
         <button id="rp-del-all" ${locked ? "disabled" : ""} title="Delete every input file from the package">Delete all</button>`;
    const toolbar = this.inputs.length
      ? `<div class="rp-bulk"><span class="muted small">${files.filter((r) => r.reprocrowd.used).length} of ${plural(files.length, "file")} used${keptUnused ? ` · ${plural(keptUnused, "unticked file")} in partly used archives can only be left out` : ""}</span><span class="spacer"></span>${bulkButtons}</div>`
      : "";

    const doi = ids.doi ?? (app.summary().identifier?.scheme === "doi" ? app.summary().identifier!.value : "");
    const hasMeta = !!app.meta()?.title;
    const doiLine = doi
      ? `<p class="small muted">DOI: <code>${esc(doi)}</code>${hasMeta ? "" : " (metadata not yet fetched)"} · <a href="#" id="rp-link-doi">${hasMeta ? "Change DOI…" : "Fetch / change DOI…"}</a></p>`
      : `<p class="small muted">No DOI linked — <a href="#" id="rp-link-doi">Link a DOI…</a> to fetch bibliographic metadata from OpenAlex.</p>`;

    if (this.w.extractionOnly) {
      body.innerHTML = `
      <div class="card">
        <div class="card-head"><h3>The paper's text</h3><span class="ok small">✓ ${ids.pmcid ? `JATS XML from Europe PMC (${esc(ids.pmcid)})` : "Text extracted"}</span></div>
        <p class="small">${contents}</p>
        ${doiLine}
        <p class="hint">Shared extraction reads only the paper's text (no study data or author code). Results extracted here are saved as immutable snapshots for both tracks.</p>
      </div>${this.auto.html(false)}`;
      this.auto.bind(body);
      body.querySelector("#rp-link-doi")?.addEventListener("click", (e) => {
        e.preventDefault();
        this.openLinkDoiDialog(doi, d instanceof Error ? undefined : d);
      });
      return;
    }

    body.innerHTML = `
    <div class="card">
      <div class="card-head"><h3>The paper's text</h3><span class="ok small">✓ ${ids.pmcid ? `JATS XML from Europe PMC (${esc(ids.pmcid)})` : "Text extracted"}</span></div>
      <p class="small">${contents}</p>
      ${doiLine}
      <p class="hint">${this.w.originalCode ? "Targets (step 2) are extracted from this text and linked to their source passages." : "Targets (step 2) and analysis steps (step 3) are extracted from this text and linked to their source passages."}</p>
    </div>
    <div class="card rp-drop">
      ${(() => { const p = document.querySelector<HTMLElement>("#paper-back, #paper-btn"); return p && !p.hidden; })() ? '<p class="hint">Changes here apply only to this workflow. Use <b>← Paper</b> to add study data to both workflows.</p>' : ""}
      <div class="card-head"><h3>Input files</h3><span class="muted">${counts}</span><span class="spacer"></span>
        <button id="rp-fetch" ${busy ? "disabled" : ""} title="Find data/code repository links in the manuscript and download them here">Fetch supplemental materials…</button>
        <label class="btn primary ${busy ? "disabled" : ""}">Add files…<input type="file" multiple hidden id="rp-add-files" ${busy ? "disabled" : ""} /></label><button id="rp-add-dir" ${busy ? "disabled" : ""}>Add a folder…</button></div>
      <p class="hint">${this.w.originalCode ? "Add the study's data and the authors' analysis scripts, leaving files needed for execution ticked so Original code (step 4) can scan them." : "Add published data and supporting documents. Recreation excludes author scripts and ZIP files, even if ticked. Select unpacked data files instead."} Roles are guessed from file types; your notes are passed on to the LLM and the report. ZIP archives unpack automatically (untick files to exclude them without altering the archive). Drag files here or use <b>Fetch supplemental materials…</b> to pull from Zenodo, OSF, GitHub, GitLab, or Figshare.</p>
      ${this.w.originalCode ? `<div class="original-note">${authorCode.length ? `<details><summary>${authorCode.length} file${authorCode.length === 1 ? "" : "s"} marked as code · ${authorCode.filter((r) => r.reprocrowd.used).length} in use</summary>
        <ul class="original-findings">${authorCode.map((r) => `<li><code>${esc(r.path)}</code>${r.reprocrowd.used ? "" : " (unticked)"}</li>`).join("")}</ul></details>` : "No files marked as code yet."}</div>` : ""}
      ${toolbar}
      <table class="tbl-list rp-inputs"><thead><tr><th title="Used">Use</th><th>File</th><th>Role</th><th>Note</th><th>Size</th><th></th></tr></thead>
        <tbody>${rows || `<tr><td colspan="6" class="muted">No input files yet.</td></tr>`}</tbody></table>
    </div>${this.auto.html(inputsBusy)}${this.fetchList()}`;
    this.auto.bind(body);

    body.querySelector("#rp-link-doi")?.addEventListener("click", (e) => {
      e.preventDefault();
      this.openLinkDoiDialog(doi, d instanceof Error ? undefined : d);
    });
    const add = async (files: File[]) => {
      if (locked || this.auto.active) return;
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.inputsEdit))) return;
      await this.w.busy("upload", files.length > 1 ? "Adding files" : "Adding a file", async (progress) => {
        if (files.length > 1) progress(0, files.length);
        for (const [index, file] of files.entries()) {
          await pkg.upload("inputs", file);
          if (files.length > 1) progress(index + 1, files.length);
        }
      });
    };
    body.querySelector<HTMLInputElement>("#rp-add-files")!.addEventListener("change", (e) => {
      const input = e.target as HTMLInputElement;
      const files = Array.from(input.files ?? []);
      input.value = "";
      if (files.length) void add(files);
    });
    body.querySelector("#rp-add-dir")?.addEventListener("click", async () => {
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.inputsEdit))) return;
      await this.w.busy("upload", "Adding a folder", () => host.addFiles("inputs", true));
    });
    body.querySelector("#rp-fetch")?.addEventListener("click", async () => {
      // busy() reports errors itself and returns undefined.
      const preview = await this.w.busy("fetch", "Checking supplemental materials", () => pkg.acquirePreview({}));
      if (!preview) return;
      if (!preview.links.length) {
        // Show the "no links found" card, with its advice on adding the files by hand.
        this.fetch = { links: [], resources: [], existing: [], failures: [] };
        await this.w.render();
        this.w.setStatus(...fetchStatus(this.fetch));
        return;
      }
      const choice = await fetchDialog(preview);
      if (!choice || this.auto.active) return;
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.inputsEdit))) return;
      const chosen = new Set(choice.keys);
      this.unchosen = new Map(preview.links.map(linkKey).flatMap((k) => {
        const files = preview.files.filter((f) => linkKey(f) === k);
        if (!files.length || files.some((f) => chosen.has(f.key))) return [];
        return [[k, files.every((f) => f.duplicate_of) ? "its files are listed under another link" : "no files chosen"] as [string, string]];
      }));
      const r = await this.w.busy("fetch", "Fetching supplemental materials", async () => {
        const res = await pkg.acquire({ selected: choice.keys, commits: choice.commits });
        // A link nothing was chosen from isn't asked again, so what the preview found wrong with it is kept.
        const asked = new Set(res.links.filter((l) => l.added !== undefined).map(linkKey));
        res.failures.push(...preview.failures.filter((x) => !asked.has(linkKey(x))));
        return (this.fetch = res);
      });
      if (r) this.w.setStatus(...fetchStatus(r));
    });

    const shortList = (rs: InputRes[], max = 8) =>
      `<ul class="rp-del-list">${rs.slice(0, max).map((r) => `<li><code>${esc(r.path.replace(/^inputs\//, ""))}</code>${deadArchives.includes(r) ? ` <span class="muted">(archive, ${members(r).length} files)</span>` : ""}</li>`).join("")}${rs.length > max ? `<li class="muted">and ${rs.length - max} more</li>` : ""}</ul>`;
    const bulkDelete = async (which: "all" | "unused") => {
      if (which === "all") {
        const what = archives.length ? `, including ${plural(archives.length, "archive")} and the ${plural(files.length - loose.length, "file")} unpacked from them` : "";
        if (!(await confirmDialog("Delete all inputs", `Delete all ${plural(files.length, "input file")} from the package${what}? This can't be undone.`, "Delete all", true))) return;
      } else {
        const kept = keptUnused ? `<p class="hint">${esc(keptNote.trim())}</p>` : "";
        if (!(await confirmDialog("Delete unselected inputs", `Delete the ${plural(unusedCount, "file")} not ticked as used?${shortList(unusedTops)}${kept}`, "Delete", true))) return;
      }
      const label = which === "all" ? "Deleting all inputs" : "Deleting unselected inputs";
      if (this.auto.active) return;
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.inputsEdit))) return;
      const r = await this.w.busy("delete", label, async () => {
        try {
          return await pkg.post<{ deleted: string[] }>("/inputs:delete", { which });
        } catch (err) {
          throw err instanceof ApiError && err.code === "in_use" ? await this.inUse(err, true) : err;
        }
      });
      if (r) this.w.setStatus(`Deleted ${plural(r.deleted.filter((n) => !archives.some((a) => a.name === n)).length, "input file")}${which === "unused" && keptUnused ? ` (${plural(keptUnused, "unticked file")} in partly used archives kept)` : ""}`);
    };
    body.querySelector("#rp-del-all")?.addEventListener("click", () => bulkDelete("all"));
    body.querySelector("#rp-del-unused")?.addEventListener("click", () => bulkDelete("unused"));

    const card = body.querySelector<HTMLElement>(".rp-drop")!;
    card.addEventListener("dragover", (e) => {
      e.preventDefault();
      if (!locked && !this.auto.active) card.classList.add("over");
    });
    card.addEventListener("dragleave", () => card.classList.remove("over"));
    card.addEventListener("drop", (e) => {
      e.preventDefault();
      card.classList.remove("over");
      const files = Array.from(e.dataTransfer?.files ?? []);
      if (files.length) add(files);
    });

    const table = body.querySelector<HTMLElement>(".rp-inputs")!;
    table.addEventListener("change", async (e) => {
      const el = e.target as HTMLInputElement | HTMLSelectElement;
      const name = el.closest<HTMLElement>("tr[data-name]")?.dataset.name;
      const f = el.dataset.f;
      if (!name || !f || this.auto.active) return;
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.inputsEdit))) {
        this.w.draw();
        return;
      }
      const value = f === "used" ? (el as HTMLInputElement).checked : f === "role" ? (el.value as Role) : el.value.trim();
      try {
        const r = (await pkg.patch<Resource>(`/inputs/${encodeURIComponent(name)}`, { [f]: value })) as InputRes;
        this.inputs = this.inputs.map((x) => (x.name === name ? r : x));
        if (f === "used" || f === "role") this.w.draw();
      } catch (err) {
        this.w.setStatus(`Changing ${name} failed: ${(err as Error).message}`, "error");
        this.w.render();
      }
    });
    table.addEventListener("click", async (e) => {
      const b = (e.target as HTMLElement).closest<HTMLButtonElement>("button[data-act=del]");
      const name = b?.closest<HTMLElement>("tr[data-name]")?.dataset.name;
      if (!name) return;
      const n = this.inputs.filter((m) => m.reprocrowd.archive === name).length;
      const what = n ? `the archive <code>${esc(this.shown(name))}</code> and all ${n} files unpacked from it` : `<code>${esc(this.shown(name))}</code>`;
      if (!(await confirmDialog("Delete input", `Delete ${what} from the package?`, "Delete", true))) return;
      if (this.auto.active) return;
      if (!(await this.w.confirmPureAiEdit(PURE_AI_VOIDING_LABEL.inputsEdit))) return;
      await this.w.busy("delete", `Deleting ${this.shown(name)}`, async () => {
        try {
          await pkg.del(`/inputs/${encodeURIComponent(name)}`);
        } catch (err) {
          throw err instanceof ApiError && err.code === "in_use" ? await this.inUse(err, false) : err;
        }
      });
    });
  }

  private detectDoiInDoc(doc?: Document): string {
    if (!doc) return "";
    const parts: string[] = [];
    for (const sec of doc.sections) {
      if (sec.title) parts.push(sec.title);
      for (const p of sec.paragraphs) {
        for (const s of p.sentences) {
          parts.push(s.text);
          if (parts.length >= 40) break;
        }
        if (parts.length >= 40) break;
      }
      if (parts.length >= 40) break;
    }
    const text = parts.join("\n");
    const raw = (/(?:https?:\/\/(?:dx\.)?doi\.org\/\s*|(?<![\w./-])(?:dx\.)?doi\.org\/\s*|doi\s*:\s*)(10\.\d{4,9}\/[^\s"{}|\\^\[\]`]+)/i.exec(text)
      ?? /(?<![\w./-])(10\.\d{4,9}\/[^\s"{}|\\^\[\]`]+)/i.exec(text))?.[1] ?? "";
    let s = raw.trim();
    if (s.includes("</")) s = s.split("</", 1)[0];
    while (s) {
      if (/[.,;:!?'"<]$/.test(s)) { s = s.slice(0, -1); continue; }
      const last = s[s.length - 1];
      const open = last === ")" ? "(" : last === "]" ? "[" : last === "}" ? "{" : last === ">" ? "<" : "";
      if (open && s.split(last).length > s.split(open).length) { s = s.slice(0, -1); continue; }
      break;
    }
    return s.toLowerCase();
  }

  private openLinkDoiDialog(currentDoi: string, doc?: Document) {
    const suggested = currentDoi ? "" : this.detectDoiInDoc(doc);
    const dlg = modal("dlg-new", `<form method="dialog">
      <h3>${currentDoi ? "Change linked DOI" : "Link paper DOI"}</h3>
      <p class="hint">Linking the paper's DOI fetches its title, authors, venue, and bibliographic metadata from OpenAlex.</p>
      <label>DOI of the paper <span class="row"><input name="doi" value="${esc(currentDoi || suggested)}" placeholder="10.1371/journal.pbio.1002106 or https://doi.org/…" spellcheck="false" autofocus /><button type="button" id="ld-lookup">Look up</button></span></label>
      ${suggested ? `<p class="hint">Suggested from the extracted paper text — edit or clear if this isn't the paper's DOI.</p>` : ""}
      <div id="ld-work" class="work-box" hidden></div>
      <p class="nd-error warn-inline" hidden></p>
      <menu><button value="cancel" formnovalidate>Cancel</button><button value="save" class="primary" id="ld-save" ${currentDoi || suggested ? "" : "disabled"}>Link DOI &amp; fetch metadata</button></menu>
    </form>`);
    const doiIn = dlg.querySelector<HTMLInputElement>("[name=doi]")!;
    const workBox = dlg.querySelector<HTMLElement>("#ld-work")!;
    const errEl = dlg.querySelector<HTMLElement>(".nd-error")!;
    const saveBtn = dlg.querySelector<HTMLButtonElement>("#ld-save")!;
    let work: Work | undefined;
    let lookedUp = "";
    let seq = 0;
    const setErr = (msg: string) => {
      errEl.textContent = msg;
      errEl.hidden = !msg;
    };
    const lookup = async () => {
      const raw = doiIn.value.trim();
      if (!raw || raw === lookedUp) return;
      lookedUp = raw;
      const n = ++seq;
      work = undefined;
      workBox.hidden = false;
      workBox.innerHTML = `<span class="muted">Looking up ${esc(raw)} in OpenAlex…</span>`;
      setErr("");
      try {
        const resolved = await host.lookupDoi(raw);
        if (n !== seq || doiIn.value.trim() !== raw) return;
        work = resolved;
      } catch (e) {
        if (n !== seq || doiIn.value.trim() !== raw) return;
        workBox.innerHTML = `<span class="warn-inline">${esc((e as Error).message)}</span>`;
        return;
      }
      workBox.innerHTML = `<b class="serif">${esc(work.title ?? "(no title)")}</b><br><span class="small">${esc(work.authors.slice(0, 5).join(", "))}${work.authors.length > 5 ? " et al." : ""}${work.year ? ` (${work.year})` : ""}${work.venue ? ` · <i>${esc(work.venue)}</i>` : ""}</span>`;
    };
    doiIn.addEventListener("input", () => {
      saveBtn.disabled = !doiIn.value.trim();
      setErr("");
      if (doiIn.value.trim() !== lookedUp) {
        lookedUp = "";
        seq++;
        work = undefined;
        if (!doiIn.value.trim()) workBox.hidden = true;
      }
    });
    doiIn.addEventListener("change", () => void lookup());
    doiIn.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        void lookup();
      }
    });
    dlg.querySelector("#ld-lookup")!.addEventListener("click", () => {
      lookedUp = "";
      void lookup();
    });
    if (currentDoi || suggested) void lookup();
    dlg.querySelector<HTMLFormElement>("form")!.addEventListener("submit", async (e) => {
      if ((e.submitter as HTMLButtonElement | null)?.value !== "save") return;
      e.preventDefault();
      const raw = (work?.doi ?? doiIn.value.trim());
      if (!raw) return;
      saveBtn.disabled = true;
      saveBtn.textContent = "Fetching…";
      setErr("");
      try {
        await pkg.put("/metadata", { identifier: raw });
        await this.w.app.refreshMetadata();
        dlg.close("save");
        this.w.setStatus(`Linked DOI ${raw} and fetched OpenAlex metadata.`);
        this.w.draw();
      } catch (e2) {
        saveBtn.disabled = false;
        saveBtn.textContent = "Link DOI & fetch metadata";
        setErr((e2 as Error).message);
      }
    });
  }
}
