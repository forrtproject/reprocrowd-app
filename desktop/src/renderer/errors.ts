// Unexpected errors: a warning banner under the header instead of raw messages in the page or a pop-up. It says that
// something went wrong, in one line; Details opens the raw error below it, with Copy, the activity log (which the
// main process keeps on disk, so it is still there after the app is closed) and a prefilled GitHub issue. Every
// error shown here also goes to the activity log.
//
// The banner sits under the header, like the backend's: its top stays put, and its details grow downwards.
import { ApiError, host, isBackendDown } from "./api";

// Not util's esc: util imports this module (showError), and this one stays free of that cycle.
const esc = (s: unknown) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]!);

interface Problem { at: Date; where: string; summary: string; details: string; times: number; key: string }

const problems: Problem[] = [];
const MAX = 20;

/** One line for the banner: the backend's title or the message's first line, shortened. */
export function summarise(e: unknown): string {
  const p = e instanceof ApiError ? e.problem : undefined;
  const msg = (e as Error)?.message ?? String(e);
  const line = msg.split("\n")[0].trim() || p?.title || "Unknown error";
  return line.length > 160 ? `${line.slice(0, 157)}…` : line;
}

/** Any thrown value as text; JSON can't hold some (a BigInt, a circular object), and then this must not throw instead. */
function asText(v: unknown): string {
  try {
    return JSON.stringify(v, null, 2) ?? String(v);
  } catch {
    try {
      return String(v);
    } catch {
      return Object.prototype.toString.call(v);
    }
  }
}

/** Everything known about the error, for the details and a bug report. */
export function describe(where: string, e: unknown): string {
  const out = [where ? `While: ${where}` : ""];
  if (e instanceof ApiError) {
    const { status, code, title, detail, request_id, ...extra } = (e.problem ?? {}) as Record<string, unknown>;
    out.push(e.message);
    if (e.problem) {
      out.push("", `Backend problem: ${code}${status ? ` (HTTP ${status})` : ""}${title ? ` · ${title}` : ""}${request_id ? ` · request ${request_id}` : ""}`);
      if (detail && detail !== e.message) out.push(String(detail));
      delete extra.type;
      delete extra.instance;
      if (Object.keys(extra).length) out.push(asText(extra));
    }
  } else if (e instanceof Error) out.push(e.stack && e.stack.includes(e.message) ? e.stack : `${e.message}\n${e.stack ?? ""}`);
  else out.push(typeof e === "string" ? e : asText(e));
  return out.filter((x, i) => x || i > 0).join("\n").trim();
}

/** Errors that already have their own message elsewhere, or none is wanted. */
function ignored(e: unknown): boolean {
  if (isBackendDown(e)) return true; // the backend banner says so, and reconnects
  if (e instanceof ApiError && e.code === "cancelled") return true;
  const msg = (e as Error)?.message ?? String(e);
  return /^ResizeObserver loop/.test(msg);
}

/** Show an unexpected error in the banner (and log it). `where`: what the app was doing, e.g. "Loading step 2". */
export function reportProblem(where: string, e: unknown) {
  if (ignored(e)) return;
  const p: Problem = { at: new Date(), where, summary: summarise(e), details: describe(where, e), times: 1,
    key: `${where}\n${(e as Error)?.message ?? String(e)}` };
  // The same error again (a retry, reopening the step) moves to the top with a count instead of a second entry; the
  // details may differ only by the backend's request id.
  const same = problems.findIndex((x) => x.key === p.key);
  if (same >= 0) p.times += problems.splice(same, 1)[0].times;
  problems.unshift(p);
  problems.length = Math.min(problems.length, MAX);
  host.logWindowError(`${location.hash ? `${location.hash} · ` : ""}${p.details}`).catch(() => {});
  render();
}

let open = false;

function banner(): HTMLElement {
  let el = document.querySelector<HTMLElement>("#problem-banner");
  if (!el) {
    el = document.createElement("div");
    el.id = "problem-banner";
    el.setAttribute("role", "alert");
    const main = document.querySelector("#app.rc-shell #main");
    const mobileHeader = main?.querySelector("#hd");
    const backendBanner = main?.querySelector("#banner");
    const header = document.querySelector("#app > header");
    if (mobileHeader) mobileHeader.after(el);
    else if (backendBanner) backendBanner.after(el);
    else if (main) main.prepend(el);
    else if (header) header.after(el);
    else (document.querySelector("#app") ?? document.body).prepend(el);
  }
  return el;
}

function render() {
  const el = banner();
  if (!problems.length) {
    el.hidden = true;
    return;
  }
  const [latest] = problems;
  const more = problems.length > 1 ? ` <span class="muted small">(${problems.length} problems)</span>` : "";
  el.hidden = false;
  el.innerHTML = `<div class="pb-head">
      <span class="pb-icon" aria-hidden="true">⚠</span>
      <span class="pb-text"><b>Something went wrong.</b> ${esc(latest.summary)}${more}</span>
      <button type="button" class="ghost small-btn" id="pb-toggle" aria-expanded="${open}" aria-controls="pb-details">${open ? "Hide details" : "Details"}</button>
      <button type="button" class="ghost small-btn" id="pb-close" title="Dismiss" aria-label="Dismiss">✕</button>
    </div>
    <div id="pb-details" class="pb-details" ${open ? "" : "hidden"}>
      <div class="pb-actions">
        <button type="button" id="pb-report" class="primary" title="Opens a new GitHub issue in your browser, filled in with this error, your app version and the end of the activity log (home folder and common secrets masked). No issue is created until you check it and submit it there.">Report on GitHub…</button>
        <button type="button" id="pb-copy">Copy</button>
        <button type="button" id="pb-reveal" title="The log is kept in the app's data folder, also after the app is closed">Show the log file</button>
        <span class="pb-note muted small"></span>
      </div>
      ${problems.map((p, i) => `<details class="pb-problem" ${i === 0 ? "open" : ""}><summary>${esc(p.at.toLocaleTimeString())} · ${esc(p.summary)}${p.times > 1 ? ` <span class="muted">(${p.times}×)</span>` : ""}</summary><pre class="mono">${esc(p.details)}</pre></details>`).join("")}
      <details class="pb-log"><summary>Activity log (the last 200 lines)</summary><pre class="mono">Loading…</pre></details>
    </div>`;
  const q = <T extends HTMLElement>(s: string) => el.querySelector<T>(s)!;
  const note = (t: string) => (q(".pb-note").textContent = t);
  q("#pb-toggle").addEventListener("click", () => {
    open = !open;
    render();
  });
  q("#pb-close").addEventListener("click", () => {
    problems.length = 0;
    open = false;
    render();
  });
  q<HTMLDetailsElement>(".pb-log").addEventListener("toggle", async (ev) => {
    const d = ev.currentTarget as HTMLDetailsElement;
    if (!d.open) return;
    const pre = d.querySelector("pre")!;
    pre.textContent = (await host.activityLog(200).catch((e) => `Couldn't read the log: ${(e as Error).message}`)) || "(empty)";
    pre.scrollTop = pre.scrollHeight;
  });
  q("#pb-copy").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(problems.map((p) => `[${p.at.toISOString()}] ${p.details}`).join("\n\n---\n\n"));
      note("Copied.");
    } catch (e) {
      note(`Couldn't copy: ${(e as Error)?.message ?? e}. Select the text below and copy it instead.`);
    }
  });
  q("#pb-reveal").addEventListener("click", () => host.revealLog().catch((e) => note(`Couldn't show it: ${(e as Error).message}`)));
  q("#pb-report").addEventListener("click", async () => {
    try {
      const r = await host.reportIssue(latest.summary, problems.map((p) => p.details).join("\n\n---\n\n"));
      note(`Opened in your browser${r.shortened ? " (shortened to fit; attach the log file if you can)" : ""}. Check it, then submit it there.`);
    } catch (e) {
      note(`Couldn't open the browser: ${(e as Error).message}`);
    }
  });
}

/** Errors nobody caught (a failed click handler, a promise without catch) go to the banner. */
export function installErrorCatcher() {
  window.addEventListener("error", (ev) => {
    if (!ev.error && !ev.message) return; // a resource that failed to load: not an app error
    reportProblem("", ev.error ?? ev.message);
  });
  window.addEventListener("unhandledrejection", (ev) => reportProblem("", ev.reason));
}
