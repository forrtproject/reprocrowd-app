// What the route in the header shows for each workflow step, from what the package records: files present, items
// curated, and the last job of each kind. A step whose state isn't recorded anywhere (e.g. the lookup mappings of an
// original-code package) shows none rather than a guess. Each state has an icon and a word, not only a colour.
import type { AiSettings, AutomationStage, Job, JobStatus, SharedExtraction } from "../types";

export type StepState = "done" | "running" | "failed" | "stopped" | "outdated" | "todo";

export const STATE_ICON: Record<StepState, string> = { done: "✓", running: "↻", failed: "✕", stopped: "■", outdated: "↻", todo: "○" };
export const STATE_LABEL: Record<StepState, string> = { done: "done", running: "running", failed: "failed", stopped: "stopped before finishing", outdated: "out of date", todo: "not started" };

export interface PackageFacts {
  originalCode: boolean;
  /** Resource paths and kinds from datapackage.json. */
  resources: { path: string; kind: string }[];
  jobs: Job[];
  /** Effective (used) targets and analysis steps; undefined if they couldn't be read. */
  targets?: number;
  actions?: number;
}

const JOB_STATE: Record<JobStatus, StepState> = { running: "running", succeeded: "done", failed: "failed", timeout: "stopped", cancelled: "stopped", interrupted: "stopped" };

function lastJob(jobs: Job[], type: Job["type"]): StepState {
  const j = [...jobs].reverse().find((x) => x.type === type);
  return j ? JOB_STATE[j.status] : "todo";
}

/** A stage that is out of date puts every stage below it out of date, however those ended: a failure with what was there before says
 * nothing about what is there now. What runs, or never ran, stays as it is. */
export function outdatedFrom(states: (StepState | undefined)[], from: number): (StepState | undefined)[] {
  return states.map((st, k) => (k >= from && (st === "done" || st === "failed" || st === "stopped") ? "outdated" : st));
}

/** The stages whose state is that of their last job. */
const STAGE_JOB: Record<number, Job["type"]> = { 3: "original_code_assist", 4: "codegen", 5: "run" };

/** What a check made from the paper's extraction no longer counts once that changed. After it was brought up to date (`rerun`), its results
 * are still from before, and so is each failure or stop from before it took the change. */
export function withExtraction(states: (StepState | undefined)[], shared?: Pick<SharedExtraction, "use" | "rerun" | "taken_at">,
  jobs: Pick<Job, "type" | "created_at">[] = []): (StepState | undefined)[] {
  if (shared?.use === "outdated" || shared?.use === "unavailable") return outdatedFrom(states, 1).map((st, k) => (k === 1 ? "outdated" : st));
  if (!shared?.rerun) return states;
  const taken = shared.taken_at ? Date.parse(shared.taken_at) : NaN;
  return states.map((st, k) => {
    if (st === "done") return k >= 5 ? "outdated" : st;
    if (st !== "failed" && st !== "stopped") return st;
    const job = [...jobs].reverse().find((j) => j.type === STAGE_JOB[k]);
    return job && Date.parse(job.created_at) < taken ? "outdated" : st;
  });
}

/** The stages from the first one that was made with other AI settings than the reproduction has now are out of date. `ownTargets`: the check has
 * targets of its own, from before checks shared an extraction. The extraction itself has nothing above it, so a new attempt that failed shows. */
export function withAiSettings(states: (StepState | undefined)[], ai: Pick<AiSettings, "tasks"> | null, section: "extraction" | "computational" | "recreation", ownTargets = false) {
  const from = Math.min(ai?.tasks.extraction.outdated.includes(section) ? (section === "extraction" || ownTargets ? 1 : 2) : Infinity,
    ai?.tasks.coding.outdated.includes(section) ? (section === "computational" ? 3 : 4) : Infinity);
  return section === "extraction" ? states.map((st, k) => (k >= from && st === "done" ? "outdated" : st)) : outdatedFrom(states, from);
}

const count = (n: number | undefined): StepState | undefined => (n === undefined ? undefined : n > 0 ? "done" : "todo");

/** The stage doing the work, even while the person is looking at a different one. */
export function automationStep(stage: AutomationStage, original: boolean): number | undefined {
  const steps: Record<AutomationStage, number | undefined> = {
    prerequisites: 0, passages: 1, targets: 1, same_results: 1, main_claims: 1, snapshot: 1, review: 1,
    actions: 2, script: 3, setup: 3, mappings: 4, codegen: 4, correction: 4, revision: 4,
    dependencies: original ? 3 : 5, consent: 0, run: 5, figures: 6, report: 6, done: undefined,
  };
  return steps[stage];
}

/** The state of each of the seven steps, in their order (undefined: not recorded). */
export function stepStates(f: PackageFacts): (StepState | undefined)[] {
  const has = (kind: string) => f.resources.some((r) => r.kind === kind);
  return [
    has("input") ? "done" : "todo",
    count(f.targets),
    f.originalCode ? undefined : count(f.actions), // the original-code verdict doesn't use the analysis plan
    f.originalCode ? (f.jobs.some((j) => j.type === "original_code_assist") ? lastJob(f.jobs, "original_code_assist") : undefined) : has("script") ? "done" : "todo",
    // Code written without the agent (e.g. by hand) leaves no codegen job: once the package has run, that isn't "not started".
    f.originalCode ? undefined : f.jobs.some((j) => j.type === "codegen") ? lastJob(f.jobs, "codegen") : f.jobs.some((j) => j.type === "run") ? undefined : "todo",
    lastJob(f.jobs, "run"),
    f.resources.some((r) => r.path === "report.html") ? "done" : "todo",
  ];
}
