import type { RunIsolationStatus } from "./types";

export function sandboxControls(status?: RunIsolationStatus) {
  const active = status?.active_on_platform === true;
  return {
    editable: active,
    checked: active && status.enforce_sandbox,
    allowUnconfined: active && !status.available && status.enforce_sandbox,
  };
}

export function sandboxPlatform(platform: string): string {
  return ({ darwin: "macOS", linux: "Linux", windows: "Windows" } as Record<string, string>)[platform] ?? platform;
}

/** A Track B job recorded as staged: it ran in a temporary copy, not behind an OS sandbox. Says so without suggesting
 * that the computer's other files were out of reach. */
export function stagedNote(job: { request?: Record<string, unknown> } | undefined, what: "run" | "agent"): string {
  if (job?.request?.code_context !== "staged") return "";
  const back = what === "run" ? "only its outputs/ folder was copied back" : "only the files it may change were copied back";
  return `<p class="small muted" title="No OS sandbox is available on this computer, so ReproCrowd stages a temporary copy of the project's permitted files for each step.">Staged workspace: ${what === "run" ? "the analysis" : "the agent"} worked in a temporary copy holding only the selected study inputs and permitted files; ${back}. OS isolation is unavailable here, so other files on this computer stayed readable to it.</p>`;
}
