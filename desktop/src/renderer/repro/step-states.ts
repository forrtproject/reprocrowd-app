// The states a workflow stage can have, as the backend works them out (backend/src/reprocrowd/stages.py). Each has an icon and a word,
// not only a colour. A stage whose state isn't recorded anywhere shows none.
import type { AutomationStage, StepState } from "../types";

export const STATE_ICON: Record<StepState, string> = { done: "✓", running: "↻", failed: "✕", stopped: "■", outdated: "↻", todo: "○" };
export const STATE_LABEL: Record<StepState, string> = { done: "done", running: "running", failed: "failed", stopped: "stopped before finishing", outdated: "out of date", todo: "not started" };

/** The stage doing the work, even while the person is looking at a different one. */
export function automationStep(stage: AutomationStage, original: boolean): number | undefined {
  const steps: Record<AutomationStage, number | undefined> = {
    prerequisites: 0, passages: 1, targets: 1, same_results: 1, main_claims: 1, snapshot: 1, review: 1,
    actions: 2, script: 3, setup: 3, mappings: 4, codegen: 4, correction: 4, revision: 4,
    dependencies: original ? 3 : 5, consent: 0, run: 5, figures: 6, report: 6, done: undefined,
  };
  return steps[stage];
}
