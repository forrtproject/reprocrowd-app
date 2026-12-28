// Small DOM and formatting helpers shared by the views and dialogs.
import { ApiError, isBackendDown, RESTRICTION_LABELS, type PilotRecord } from "./api";
import type { ModelVetting, PackageTrack, PromptPreview } from "./types";
import { reportProblem } from "./errors";
import { modal, panel, pressed } from "./panel";

export const $ = <T extends HTMLElement = HTMLElement>(sel: string, root: ParentNode = document) => root.querySelector<T>(sel)!;
export const esc = (s: unknown) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]!);
/** Plain text for completed calls. A CLI can leave the actual model unknown. */
export function modelLabel(requested: string, used?: string | null): string {
  if (!used) return requested ? `requested ${requested}` : "CLI default (model unknown)";
  return used === requested ? used : `${used} (requested ${requested || "CLI default"})`;
}
/** Display the stored recommendation, including historical family flags. */
export function vettingLabel(v?: ModelVetting | null): string {
  if (!v) return "not checked against the vetted-model list";
  if ("status" in v) {
    const status = { meets: "meets provisional benchmark", below: "below benchmark", unknown: "no comparable benchmark available" }[v.status];
    const list = v.benchmark ? ` (list ${v.list_version})` : "";
    return `effort ${v.effort || "unknown"} · ${status}${list}${v.mismatch ? " · model mismatch" : ""}`;
  }
  const text = v.vetted ? `vetted model (list ${v.list_version})` : `not on the vetted-model list (${v.list_version})`;
  return v.mismatch ? `${text}; the CLI reported ${v.reported}, not the requested ${v.requested}` : text;
}

let benchmarkNoteId = 0;
export function vettingHtml(v?: ModelVetting | null): string {
  const text = esc(vettingLabel(v));
  if (!v || !("status" in v)) return text;
  const b = v.benchmark;
  const id = `benchmark-note-${++benchmarkNoteId}`;
  const source = b ? `ReproCrowd compares each reviewed model and effort with ${b.reference} at ${b.reference_effort} effort using the ${b.source} v${b.index_version} (${b.extract_date}).` : "No benchmark list is available.";
  return `${text} · <button type="button" class="model-benchmark" popovertarget="${id}" aria-describedby="${id}">Advisory only</button>
    <span id="${id}" class="benchmark-note" popover>All models remain usable. This recommendation has no effect on the verdict.
      Accuracy and repeatability on these tasks are unknown. ${esc(source)} Artificial Analysis has not endorsed this recommendation.</span>`;
}
export const trackBadge = (track: PackageTrack | null) => track === "original_code"
  ? `<span class="badge track-badge original-track">original code</span>`
  : track === null
    ? `<span class="badge track-badge">no track</span>`
    : `<span class="badge track-badge">recreation</span>`;
export const trunc = (s: string, n: number) => (s.length > n ? s.slice(0, n - 1) + "…" : s);
export const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
export const sizeText = (n: number) => (n < 1024 ? `${n} B` : n < 1024 ** 2 ? `${(n / 1024).toFixed(0)} KB` : `${(n / 1024 ** 2).toFixed(1)} MB`);
export const when = (iso: string | number | null | undefined) => (iso ? new Date(iso).toLocaleString() : "");
export const seconds = (ms?: number | null) => (ms == null ? "" : ms < 10_000 ? `${(ms / 1000).toFixed(1)} s` : ms < 3_600_000 ? `${Math.round(ms / 1000)} s` : `${(ms / 3_600_000).toFixed(1)} h`);
export const nearEnd = (el: Element) => el.scrollHeight - el.scrollTop - el.clientHeight < 8;
/** An argv vector as one shell-style line: arguments with spaces or shell characters are single-quoted, so each stays one argument. */
export const commandLine = (argv: string[]) => argv.map((a) => (/^[\w@%+=:,./-]+$/.test(a) ? a : `'${a.replace(/'/g, `'\\''`)}'`)).join(" ");
/** A text input with a <datalist>: Chromium filters the suggestions by the text already in the field, so once a value
 * is set only that value is offered. On focus the value moves into the placeholder and every suggestion is shown;
 * typing filters as usual. Leaving (or submitting) without typing or picking puts the previous value back;
 * Backspace/Delete in the emptied field clears it instead. */
export function showAllSuggestions(input: HTMLInputElement) {
  const placeholder = input.placeholder;
  let kept: string | null = null; // the value moved aside on focus, until something is typed or picked
  const restore = () => {
    if (kept !== null && input.value === "") input.value = kept;
    kept = null;
    input.placeholder = placeholder;
  };
  input.addEventListener("focus", () => {
    if (!input.value) return;
    kept = input.value;
    input.placeholder = kept;
    input.value = "";
  });
  input.addEventListener("input", () => { kept = null; input.placeholder = placeholder; });
  // Backspace/Delete in the emptied field clears the value on purpose (e.g. back to the CLI's default).
  input.addEventListener("keydown", (e) => { if (!input.value && (e.key === "Backspace" || e.key === "Delete")) { kept = null; input.placeholder = placeholder; } });
  input.addEventListener("blur", restore);
  input.form?.addEventListener("submit", restore, true); // Enter while the field has focus: save the shown value
}
/** Why an ORCID iD can't be used (null if it can): its form, or its ISO 7064 MOD 11-2 check digit, as the backend checks it. */
export function orcidProblem(raw: string): string | null {
  const s = raw.trim().replace(/^https?:\/\/(www\.)?(sandbox\.)?orcid\.org\//i, "").toUpperCase();
  const m = /^(\d{4})-?(\d{4})-?(\d{4})-?(\d{3}[\dX])$/.exec(s);
  if (!s) return "No ORCID iD is given.";
  if (!m) return `“${raw.trim()}” isn't an ORCID iD (0000-0000-0000-0000).`;
  const digits = m.slice(1).join("");
  let total = 0;
  for (const d of digits.slice(0, -1)) total = (total + Number(d)) * 2;
  const check = (12 - (total % 11)) % 11;
  if (digits.slice(-1) !== (check === 10 ? "X" : String(check))) return `“${raw.trim()}” isn't a valid ORCID iD: its last character doesn't match the check digit. Check for a typo.`;
  return null;
}

/** An ORCID iD in its canonical form (0000-0000-0000-000X); call orcidProblem first. */
export const orcidCanonical = (raw: string) => {
  const s = raw.trim().replace(/^https?:\/\/(www\.)?(sandbox\.)?orcid\.org\//i, "").toUpperCase().replace(/-/g, "");
  return `${s.slice(0, 4)}-${s.slice(4, 8)}-${s.slice(8, 12)}-${s.slice(12, 16)}`;
};

export const list = (s: string) => s.split(/[,\s]+/).map((x) => x.trim()).filter(Boolean);

export { modal, panel, pressed };

/** Help on a control: a "?" whose text shows while it is pointed at or focused. `id`: what the control's
 * aria-describedby names. */
export const tip = (text: string, id = "") =>
  `<span class="tip" tabindex="0" role="note" aria-label="${esc(text)}">?<span class="tip-text"${id ? ` id="${id}"` : ""} aria-hidden="true">${esc(text)}</span></span>`;

/** OK/Cancel; or with `buttons`, any set of choices (value → label); resolves with the value, "" when dismissed. */
export function choose(title: string, messageHtml: string, buttons: [string, string, string?][]): Promise<string> {
  return new Promise((resolve) => {
    const dlg = panel("dlg-confirm", `<h3>${esc(title)}</h3><div>${messageHtml}</div>
      <menu>${buttons.map(([v, label, cls]) => `<button value="${esc(v)}" class="${cls ?? ""}">${esc(label)}</button>`).join("")}</menu>`);
    dlg.querySelectorAll<HTMLButtonElement>("menu button").forEach((b) => b.addEventListener("click", () => dlg.close(b.value)));
    dlg.addEventListener("close", () => resolve(dlg.returnValue));
  });
}

export const confirmDialog = async (title: string, messageHtml: string, ok = "OK", danger = false) =>
  (await choose(title, messageHtml, [["cancel", "Cancel"], ["ok", ok, danger ? "danger" : "primary"]])) === "ok";

/** A failure inside the backend (an unexpected exception there): showError puts it in the problem banner. */
export const isBackendFailure = (e: unknown) => {
  const p = e instanceof ApiError ? e.problem : undefined;
  return !!p && p.status >= 500 && (p.code === "internal_error" || p.code === "backend_error");
};

/** An error where the person is working (below the control they pressed in the workflow, a pop-up elsewhere): the backend's problem code and extra details when there are any. When the backend itself
 * can't be reached, the tab's banner already says so, and no pop-up is added. */
export function showError(label: string, e: unknown, at = pressed()) {
  if (isBackendDown(e)) return;
  const p = e instanceof ApiError ? e.problem : undefined;
  // A failure inside the backend (an unexpected exception there) isn't something to read in a pop-up: the banner says
  // that something went wrong and keeps the details, the log and a bug report one click away.
  if (isBackendFailure(e)) return reportProblem(label, e);
  const html = e instanceof ApiError ? e.html : undefined;
  const msg = (e as Error)?.message ?? String(e);
  const extra = p ? Object.entries(p).filter(([k]) => !["type", "title", "status", "detail", "code", "instance", "request_id"].includes(k)) : [];
  // Lists of names (e.g. used_by) and validation messages are for the user; dumps (a response body, stderr, argv, …)
  // help with a bug report, like the problem code, HTTP status and request id: those are folded away.
  const shown: string[] = [];
  const folded: string[] = [];
  for (const [k, v] of extra) {
    const list = (items: string[]) => `<h4>${esc(k)}</h4><ul>${items.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>`;
    if (Array.isArray(v) && v.every((x) => typeof x === "string")) shown.push(list(v));
    else if (k === "errors" && Array.isArray(v) && v.every((x) => typeof x?.msg === "string"))
      shown.push(list(v.map((x) => `${Array.isArray(x.loc) ? `${x.loc.filter((l: unknown) => l !== "body").join(".")}: ` : ""}${x.msg}`)));
    else folded.push(`<h4>${esc(k)}</h4><pre>${esc(typeof v === "string" ? v : JSON.stringify(v, null, 2))}</pre>`);
  }
  // With an html explanation, it says what the extras would have: they are left out.
  const tech = p
    ? `<details class="err-tech"><summary>Technical details</summary>
        <p class="muted small">${esc(p.title ?? "")} · <code>${esc(p.code)}</code>${p.status ? ` · HTTP ${p.status}` : ""}${p.request_id ? ` · request ${esc(p.request_id)}` : ""}</p>
        ${html ? "" : folded.join("")}</details>`
    : "";
  // Title and Close stay in place; only the body scrolls.
  panel("dlg-error", `<h3>${esc(label)} failed</h3>
    <div class="err-body">${html ?? `<p>${esc(msg)}</p>${shown.join("")}`}${tech}</div>
    <form method="dialog"><menu><button class="primary">Close</button></menu></form>`, { notice: true, at });
}

/** Show the prompt a call would send. The backend renders it, from the same request the call itself would make. */
export async function showPrompt(title: string, preview: () => Promise<PromptPreview>, executionDescription?: string) {
  const at = pressed();
  let p: PromptPreview;
  try {
    p = await preview();
  } catch (e) {
    return showError("Showing the prompt", e, at);
  }
  panel("dlg-wide", `<h3>${esc(title)}</h3>
    <p class="hint">This is what would be sent now. Nothing has been run.</p>
    <div class="kv">
      <span>Profile</span><span>${esc(p.profile)} · model ${esc(p.model || "none")} · effort ${esc(p.effort || "none")}${p.output_schema ? ` · structured output (${esc(p.output_schema)})` : ""}</span>
      <span>Command</span><code>${esc(commandLine(p.argv))}</code>
      <span>Availability</span><span>${p.available ? "Executable found" : "Executable not found"} · ${esc(p.output_protocol)} · timeout ${p.timeout_s}s</span>
      ${p.env && Object.keys(p.env).length ? `<span>Environment</span><code>${esc(Object.entries(p.env).map(([k, v]) => `${k}=${v}`).join(" "))}</code>` : ""}
      ${(executionDescription ?? RESTRICTION_LABELS[p.exec_restriction]) ? `<span>Execution restriction</span><span>${esc(executionDescription ?? RESTRICTION_LABELS[p.exec_restriction]!)}</span>` : ""}
    </div>
    <h4>Prompt</h4><textarea class="mono big" readonly>${esc(p.prompt)}</textarea>
    <form method="dialog"><menu><button class="primary">Close</button></menu></form>`, { at });
}

export function blobUrl(data: ArrayBuffer, type: string) {
  return URL.createObjectURL(new Blob([data], { type }));
}

export function dataUrl(data: ArrayBuffer, type: string) {
  return new Promise<string>((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(r.result as string);
    r.onerror = () => reject(r.error);
    r.readAsDataURL(new Blob([data], { type }));
  });
}

/** One pilot issue in a list: number, who opened it, how far it got. Shown in New from DOI and in step 8. */
export function pilotLabel(p: PilotRecord) {
  const state = p.latest_version ? `v${p.latest_version}${p.latest_date ? `, ${p.latest_date}` : ""}` : "no run copied yet";
  return `#${p.number} by ${esc(p.author ?? "unknown")} (${esc(state)}${p.state === "closed" ? ", closed" : ""}${p.synthetic ? ", synthetic" : ""})`;
}
