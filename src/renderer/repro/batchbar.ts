// The batch of claims the backend runs (…/batches), as the Runs view shows it: the bar above the tabs (what runs, its
// progress, Pause/Resume/Stop) and the "{n} waiting" tab whose menu lists the claims not started yet. While a batch is
// active the package is locked against edits (409 batch_running): the window says so with LOCKED.
import { pkg } from "../api";
import type { ClaimBatch } from "../types";
import { esc, showError, trunc } from "../util";

/** The lock banner, and the message of a write the backend refused because a batch is active. */
export const LOCKED = "A batch is in progress — stop it to edit.";

/** Running, paused or stopping: the package is locked, and the batch may start more claims. */
export const isActive = (b?: ClaimBatch): boolean => !!b && (b.status === "running" || b.status === "paused" || b.status === "stopping");

/** The batch's claims (taken-out ones left out), counted by state. */
export function counts(b: ClaimBatch) {
  const live = b.claims.filter((c) => c.state !== "removed");
  const n = (s: string) => live.filter((c) => c.state === s).length;
  return { total: live.length, done: n("done"), running: n("running"), waiting: n("waiting"), succeeded: live.filter((c) => c.state === "done" && c.outcome === "succeeded").length };
}

/** A time in the user's local time, as "3:40 PM". */
const clock = (iso: string) => new Date(iso).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" }).replace(/[\u202f\u00a0]/g, " ");

/** The bar's headline and its buttons ([action, label, primary]). */
function state(b: ClaimBatch): { head: string; sub: string; buttons: [string, string, boolean][]; cls: string } {
  const k = counts(b);
  const progress = `${k.done} done · ${k.running} running · ${k.waiting} waiting`;
  const claims = k.total === 1 ? "1 claim" : `${k.total} claims`;
  switch (b.status) {
    case "running":
      return { head: `Running ${claims}`, sub: `${b.concurrency} at a time · ${progress}`, buttons: [["pause", "Pause", false], ["stop", "Stop", false]], cls: "" };
    case "stopping":
      return { head: "Stopping…", sub: `the running claims are being stopped · ${progress}`, buttons: [], cls: "" };
    case "paused": {
      const head =
        b.pause_reason === "usage_limit"
          ? b.resume_at
            ? `Paused: usage limit — resumes at ${clock(b.resume_at)}`
            : "Paused: usage limit"
          : b.pause_reason === "restart"
            ? "Paused when the app closed"
            : b.pause_reason === "prepare_failed"
              ? `Paused: ${b.prepare_claim ?? "a claim"} could not implement the shared preparation`
              : "Paused";
      const resume = b.pause_reason === "usage_limit" ? "Resume now" : "Resume";
      return { head, sub: progress, buttons: [["resume", resume, true], ["stop", "Stop", false]], cls: "paused" };
    }
    case "done": {
      const not = k.done - k.succeeded;
      return { head: `Ran ${claims}`, sub: `${k.succeeded} succeeded${not ? ` · ${not} did not` : ""}${b.report_error ? ` · the report was not built: ${b.report_error}` : ""}`, buttons: [], cls: "ended" };
    }
    case "stopped":
      return { head: "Stopped", sub: `${k.done} of ${claims} done${b.report_error ? ` · the report was not built: ${b.report_error}` : ""}`, buttons: [], cls: "ended" };
  }
}

/** The bar above the run view's tabs. An ended batch's bar can be closed. */
export function batchBarHtml(b: ClaimBatch): string {
  const s = state(b);
  const k = counts(b);
  const pct = (n: number) => (k.total ? (100 * n) / k.total : 0).toFixed(1);
  return `<div class="rv-batch ${s.cls}" id="rv-batch" data-batch="${esc(b.id)}" data-status="${esc(b.status)}">
    <span class="rv-batch-text"><b class="rv-batch-head">${esc(s.head)}</b> <span class="rv-batch-sub">· ${esc(s.sub)}</span></span>
    <span class="rv-bar" title="${k.done} done, ${k.running} running"><i class="b-done" style="width:${pct(k.done)}%"></i><i class="b-run" style="width:${pct(k.running)}%"></i></span>
    <span class="spacer"></span>
    ${s.buttons.map(([act, label, primary]) => `<button type="button" class="${primary ? "primary" : ""}" data-batch-act="${act}">${esc(label)}</button>`).join("")}
    ${s.cls === "ended" ? `<button type="button" class="rv-x" data-batch-act="close" title="Close this bar">×</button>` : ""}</div>`;
}

/** The claims waiting their turn, folded into one tab with a menu (each can be taken out of the batch). */
export function waitingTabHtml(b: ClaimBatch, claimText: (id: string) => string, open: boolean): string {
  const waiting = b.claims.filter((c) => c.state === "waiting");
  if (!waiting.length) return "";
  return `<details class="rv-tab rv-wait rv-menu" id="rv-waiting" ${open ? "open" : ""}><summary><span class="rv-dot d-q"></span>${waiting.length} waiting ▾</summary>
    <div class="rv-menu-body"><ul class="rv-list rv-wait-list">${waiting
      .map((c) => `<li data-claim="${esc(c.claim)}" title="${esc(claimText(c.claim))}"><span class="rv-dot d-q"></span><b>${esc(c.claim)}</b><span class="rv-wait-text">${esc(trunc(claimText(c.claim), 60))}</span>
        <button type="button" class="link" data-take="${esc(c.claim)}">Take out of the batch</button></li>`)
      .join("")}</ul></div></details>`;
}

/** Pause, resume or stop the batch, or take a waiting claim out of it; then `after` (refresh and redraw). */
export async function batchAction(b: ClaimBatch, act: string, after: () => Promise<void>, claim?: string) {
  const id = encodeURIComponent(b.id);
  const label = claim ? `Taking ${claim} out of the batch` : { pause: "Pausing the batch", resume: "Resuming the batch", stop: "Stopping the batch" }[act] ?? act;
  try {
    if (claim) await pkg.del(`/batches/${id}/claims/${encodeURIComponent(claim)}`);
    else await pkg.post(`/batches/${id}:${act}`, {});
  } catch (e) {
    showError(label, e);
  } finally {
    await after();
  }
}
