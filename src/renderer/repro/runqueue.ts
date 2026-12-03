// The claims chosen in the launcher, run one after another: each gets a claim-run record (…/claim-runs) and a tab in the
// run view, then its stages: the script files, the coding agent (a codegen job scoped to the claim), the claim's run (a run
// job scoped to it). A claim waiting its turn has no record yet: the run view shows it as a grey tab from this queue's
// own state. A claim that fails moves the queue on to the next; the report is built once, at the end.
// Who ends a record: the backend, when a job it started ends (failed, stopped, succeeded); this queue, when a stage
// fails before its job exists (the script, or a job the backend refuses to start), or when the user stops the claim
// between jobs. A record left running would later be reconciled to "interrupted" with a misleading reason.
import { ApiError, pkg } from "../api";
import type { ClaimRun, Job } from "../types";
import { choose, esc, showError } from "../util";
import type { LaunchOptions } from "./runlauncher";
import type { RunView } from "./runview";
import type { Wizard } from "./wizard";

/** A record's error text: the message, with the backend's problem code (e.g. job_running) when it has one. */
export function errorText(e: unknown): string {
  const msg = (e as Error)?.message ?? String(e);
  const code = e instanceof ApiError ? e.code : undefined;
  return code && !msg.includes(code) ? `${msg} (${code})` : msg;
}

/** PUT /script; an edited monolithic master script is kept (moved aside) or overwritten only if the user says so.
 *  False when the user cancelled. */
export async function writeScript(template: string): Promise<boolean> {
  const put = (on_modified: string) => pkg.put("/script", { template, on_modified });
  try {
    await put("refuse");
    return true;
  } catch (e) {
    if (!(e instanceof ApiError && e.code === "script_modified")) throw e;
    const files = (e.problem?.files as string[] | undefined) ?? [];
    const choice = await choose(
      "Files were edited",
      `<p>${esc(e.message)}</p>${files.length ? `<ul>${files.map((f) => `<li><code>${esc(f)}</code></li>`).join("")}</ul>` : ""}
       <p>Running claims replaces the master script with a runner. <b>Keep</b> moves the edited script aside (as <code>…pre-claims…</code>); <b>Overwrite</b> replaces it, and the edited version stays in the package's git history.</p>`,
      [["cancel", "Cancel"], ["overwrite", "Overwrite", "danger"], ["keep", "Keep edited files", "primary"]],
    );
    if (choice !== "keep" && choice !== "overwrite") return false;
    await put(choice);
    return true;
  }
}

/** The claim being run: its record once made, its live job, and whether the user asked to stop it. */
interface Current {
  claim: string;
  run?: string;
  job?: string;
  stop: boolean;
}

/** The queue of this window (one at a time). */
interface Queue {
  pending: string[];
  current?: Current;
  stopped: boolean;
}
let queue: Queue | undefined;

export const queueRunning = () => !!queue;

/** The claims waiting their turn (the current one too until its record exists), for the run view's grey tabs. */
export function queuedClaims(): string[] {
  const q = queue;
  if (!q) return [];
  return [...(q.current && !q.current.run ? [q.current.claim] : []), ...q.pending];
}

/** Cancel a job; false if it had already ended. */
async function cancelJob(id: string): Promise<boolean> {
  try {
    await pkg.del(`/jobs/${encodeURIComponent(id)}`);
    return true;
  } catch (e) {
    if (e instanceof ApiError && e.code === "job_finished") return false;
    throw e;
  }
}

/** End a running record (a stage failed before its job existed, or the user stopped it between jobs). A record the
 *  backend has ended already (409 claim_run_finished) keeps its own outcome. */
async function endRun(id: string, status: "failed" | "stopped", error: string) {
  try {
    await pkg.patch(`/claim-runs/${encodeURIComponent(id)}`, { status, error });
  } catch (e) {
    if (e instanceof ApiError && e.code === "claim_run_finished") return;
    showError(`Ending the claim run ${id}`, e);
  }
}

/** Stop a run: cancel its live job (the backend then ends the record "stopped"). The queue's own claim between jobs
 *  is ended by the queue before its next stage; any other running record without a live job is ended here. */
export async function stopRun(runId: string): Promise<void> {
  const cur = queue?.current;
  if (cur?.run === runId) {
    cur.stop = true;
    if (cur.job) await cancelJob(cur.job);
    return;
  }
  const rec = await pkg.get<ClaimRun>(`/claim-runs/${encodeURIComponent(runId)}`);
  if (rec.status !== "running") return;
  const job = rec.stage === "run" ? rec.run_job : rec.stage === "codegen" ? rec.codegen_job : null;
  if (job && (await cancelJob(job))) return;
  await endRun(runId, "stopped", "Stopped by the user.");
}

/** Stop the claim being run and start no more. */
export async function stopQueue(): Promise<void> {
  const q = queue;
  if (!q) return;
  q.stopped = true;
  q.pending = [];
  if (q.current?.run) await stopRun(q.current.run);
  else if (q.current) q.current.stop = true;
}

const pause = (ms: number) => new Promise((r) => setTimeout(r, ms));

/** Wait until the job has ended (it is the claim's live job meanwhile, so Stop can cancel it). */
async function waitFor(cur: Current, job: Job): Promise<Job> {
  cur.job = job.id;
  // stopped while the job was being started: cancel it now
  if (cur.stop) await cancelJob(job.id).catch(() => {});
  let misses = 0;
  try {
    while (job.status === "running") {
      await pause(1000);
      try {
        job = await pkg.get<Job>(`/jobs/${encodeURIComponent(job.id)}`);
        misses = 0;
      } catch (e) {
        if (++misses >= 30) throw e;
      }
    }
    return job;
  } finally {
    cur.job = undefined;
  }
}

/**
 * Run one claim through its stages. Returns the record's id if it succeeded. Each failure ends the record (or leaves
 * it to the backend when the failing job had started) and returns, so the queue moves on.
 */
async function runClaim(q: Queue, cur: Current, opts: LaunchOptions, view: RunView): Promise<string | undefined> {
  const claim = cur.claim;
  const settings = { template: opts.template, profile: opts.profile, allow_exec: opts.allowExec, instructions: opts.instructions };
  let rec: ClaimRun;
  try {
    rec = await pkg.post<ClaimRun>("/claim-runs", { claim, settings });
  } catch (e) {
    showError(`Starting claim ${claim}`, e); // no record, so no tab to show it in
    return undefined;
  }
  const id = rec.id;
  cur.run = id;
  view.open(id);
  const fail = (e: unknown) => endRun(id, "failed", errorText(e));
  const stopped = () => endRun(id, "stopped", "Stopped by the user.");
  if (cur.stop) return void (await stopped()); // the queue was stopped while the record was being made

  // the script files
  try {
    if (!(await writeScript(opts.template))) {
      // the user cancelled keeping or overwriting the edited files: every later claim would ask again
      q.stopped = true;
      q.pending = [];
      await endRun(id, "stopped", "Cancelled: the edited files were left as they are.");
      return undefined;
    }
  } catch (e) {
    await fail(e);
    return undefined;
  }
  if (cur.stop) return void (await stopped());

  // the coding agent; once its job has started, the backend ends the record if it doesn't succeed
  let job: Job;
  try {
    job = await pkg.post<Job>("/jobs", { type: "codegen", claim, claim_run: id, profile: opts.profile || undefined, allow_exec: opts.allowExec, instructions: opts.instructions });
  } catch (e) {
    await fail(e);
    return undefined;
  }
  try {
    job = await waitFor(cur, job);
  } catch (e) {
    await fail(e);
    return undefined;
  }
  if (job.status !== "succeeded") return undefined;
  if (cur.stop) return void (await stopped());

  // the claim's run (refused with claim_not_runnable when the agent left its file unimplemented)
  try {
    job = await pkg.post<Job>("/jobs", { type: "run", claim, claim_run: id });
  } catch (e) {
    await fail(e);
    return undefined;
  }
  try {
    job = await waitFor(cur, job);
  } catch (e) {
    await fail(e);
    return undefined;
  }
  if (job.status !== "succeeded") return undefined;
  const end = await pkg.get<ClaimRun>(`/claim-runs/${encodeURIComponent(id)}`).catch(() => undefined);
  return end?.status === "succeeded" ? id : undefined;
}

/** Run the launcher's claims one after another, each in its own tab, then build the report once and mark the runs
 *  that succeeded reported. */
export async function runQueue(w: Wizard, opts: LaunchOptions, view: RunView): Promise<void> {
  if (queue) throw new Error("Claims are already running: stop the queue or wait for it first.");
  const q: Queue = (queue = { pending: [...opts.claims], stopped: false });
  w.running.add("queue");
  const succeeded: string[] = [];
  let failed = 0;
  view.draw();
  try {
    while (q.pending.length && !q.stopped) {
      const cur: Current = (q.current = { claim: q.pending.shift()!, stop: false });
      w.setStatus(`⏳ Running claim ${cur.claim}${q.pending.length ? ` (${q.pending.length} more queued)` : ""}…`);
      let ok: string | undefined;
      try {
        ok = await runClaim(q, cur, opts, view);
      } catch (e) {
        // not a stage's failure (those are handled in runClaim): never leave the record running
        if (cur.run) await endRun(cur.run, "failed", errorText(e));
        else showError(`Running claim ${cur.claim}`, e);
      }
      if (ok) succeeded.push(ok);
      else failed++;
      q.current = undefined;
      view.draw();
      await w.render().catch(() => {}); // the claims' pills follow
    }
  } finally {
    queue = undefined;
    w.running.delete("queue");
  }
  view.draw();
  if (succeeded.length) {
    try {
      w.setStatus("⏳ Creating the report…");
      await pkg.put("/report", {});
      for (const id of succeeded) await pkg.patch(`/claim-runs/${encodeURIComponent(id)}`, { reported: true });
    } catch (e) {
      showError("Creating the report", e);
    }
  }
  const n = opts.claims.length;
  const skipped = n - succeeded.length - failed;
  w.setStatus(
    `Ran ${n === 1 ? `claim ${opts.claims[0]}` : `${n} claims`}: ${succeeded.length} succeeded${failed ? `, ${failed} did not` : ""}${skipped ? `, ${skipped} not started` : ""}`,
    failed || skipped ? "error" : "info",
  );
  await w.render();
}
