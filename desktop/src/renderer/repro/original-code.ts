import type { Blocker, ClaimCounts, ClaimStatus, PackageStatus, ProvenanceClass } from "../types";
import { esc, modal } from "../util";

const CLAIM_LABELS: Record<ClaimStatus, string> = {
  verified: "Verified",
  verified_within_rounding: "Verified within rounding",
  different_specification: "Different specification",
  unverifiable_blocked: "Not checked",
  failed_verification: "Did not reproduce",
};
const PACKAGE_LABELS: Record<PackageStatus, string> = {
  reproduced_original: "Reproduced (unmodified author code)",
  reproduced_with_technical_adaptations: "Reproduced (technical adaptations only)",
  reproduced_with_translation: "Reproduced (approved translation of the authors' code)",
  reproduced_with_approved_changes: "Reproduced (with approved changes that may affect results)",
  reproduced_with_translation_and_approved_changes: "Reproduced (approved translation, and approved changes that may affect results)",
  partial_reproduction: "Partially reproduced",
  blocked: "Blocked",
  failed_reproduction: "Did not reproduce",
  inconclusive: "Inconclusive",
  stale_or_invalid: "Stale or invalid",
};
/** Labels of a verdict.json written before reprocrowd-verdict/2, shown until its report is regenerated. */
const LEGACY_PACKAGE_LABELS: Record<string, string> = {
  reproduced_with_code_corrections: "Reproduced (approved changes or translations; this earlier verdict doesn't tell them apart)",
};
const LEGACY_PROVENANCE_LABELS: Record<string, string> = { code_correction: "Approved change that may affect results" };
const PROVENANCE_LABELS: Record<ProvenanceClass, string> = {
  unmodified_author_code: "Unmodified author code",
  technical_adaptation: "Technical adaptation",
  approved_change: "Approved change that may affect results",
  translated: "Approved translation",
  translated_with_approved_change: "Approved translation with an approved change that may affect results",
  reconstructed: "Reconstructed",
};
const BLOCKER_LABELS: Record<string, string> = {
  no_author_code: "No author code",
  not_computed_by_code: "Not computed by the authors' code",
  unsupported_language: "Unsupported language",
  missing_runtime: "Missing runtime",
  missing_dependency: "Missing package",
  missing_input: "Missing input",
  private_data: "Private data",
  license_restricted: "Licence restricted",
  entrypoint_failed: "Script failed",
  inaccessible_output: "Output inaccessible",
  isolation_unavailable: "Sandbox unavailable",
  rds_requires_sandbox: "RDS requires sandbox",
  unverified_extraction: "Unverified extraction",
};
const HAZARD_LABELS: Record<string, string> = {
  external_path: "External file path",
  absolute_path: "Absolute path",
  missing_seed: "No random seed",
  network_access: "Network access",
  interactive_prompt: "Interactive prompt",
  setwd: "Working directory change",
};
const RUNNER_LABELS: Record<string, string> = {
  r_script: "R",
  r_markdown: "R Markdown",
  python_script: "Python",
  stata_do: "Stata",
  quarto: "Quarto",
  jupyter: "Jupyter",
};

export const claimLabel = (status: ClaimStatus) => CLAIM_LABELS[status] ?? status;
export const provenanceLabel = (provenance: string) => PROVENANCE_LABELS[provenance as ProvenanceClass] ?? LEGACY_PROVENANCE_LABELS[provenance] ?? provenance.replaceAll("_", " ");
export const blockerLabel = (code: string) => BLOCKER_LABELS[code] ?? code.replaceAll("_", " ");
export const hazardLabel = (rule: string) => HAZARD_LABELS[rule] ?? rule.replaceAll("_", " ");
export const runnerLabel = (runner: string) => RUNNER_LABELS[runner] ?? runner.replaceAll("_", " ");

export function infoPopup(title: string, bodyHtml: string) {
  modal("dlg-info", `<form method="dialog">
    <h3>${esc(title)}</h3>
    ${bodyHtml}
    <menu><button value="close" class="primary">Close</button></menu>
  </form>`);
}

export const verdictLabel = (status: PackageStatus) => PACKAGE_LABELS[status] ?? LEGACY_PACKAGE_LABELS[status] ?? status;

export function checkedCounts(counts: ClaimCounts) {
  const ok = counts.verified + counts.verified_within_rounding;
  const failed = counts.failed_verification;
  return `${ok} of ${ok + failed} checked results reproduced · ${failed} did not reproduce · ${counts.unverifiable_blocked + counts.different_specification} not checked`;
}

export function claimCountsHtml(counts: ClaimCounts) {
  return `<p>${checkedCounts(counts)}</p><dl class="verdict-counts">${(Object.keys(CLAIM_LABELS) as ClaimStatus[]).map((status) =>
    `<div><dt>${esc(claimLabel(status))}</dt><dd>${counts[status] ?? 0}</dd></div>`).join("")}</dl>`;
}
export function verdictBadge(status: PackageStatus) {
  const tone = ["reproduced_original", "reproduced_with_technical_adaptations", "reproduced_with_translation", "reproduced_with_approved_changes",
    "reproduced_with_translation_and_approved_changes", "reproduced_with_code_corrections"].includes(status) ? "ok-badge" : "warn-badge";
  return `<span class="badge ${tone}">${esc(verdictLabel(status))}</span>`;
}
export function blockersHtml(blockers: Blocker[]) {
  return `<ul class="original-findings">${blockers.map((b) =>
    `<li><b>${esc(blockerLabel(b.code))}:</b> ${esc(b.detail)}${b.entrypoint ? ` (${esc(b.entrypoint)})` : ""}${b.target_ids.length ? ` · ${esc(b.target_ids.join(", "))}` : ""}</li>`).join("")}</ul>`;
}

/** Record the name of the person who reviewed this evidence. */
export function reviewDecision<T extends string>(
  title: string, preview: string, choices: [T, string][], withNote = false,
) {
  return new Promise<{ decision: T; name: string; note: string } | undefined>((resolve) => {
    const dlg = modal("dlg-wide", `<form method="dialog">
      <h3>${esc(title)}</h3>${preview}
      <label>Your name <input name="reviewer" required /></label>
      ${withNote ? `<label>Note (optional) <textarea name="note" rows="2"></textarea></label>` : ""}
      <menu><button value="cancel" formnovalidate>Cancel</button>${choices.map(([value, label]) =>
        `<button value="${esc(value)}" class="primary">${esc(label)}</button>`).join("")}</menu>
    </form>`);
    const name = dlg.querySelector<HTMLInputElement>("[name=reviewer]")!;
    name.addEventListener("input", () => name.setCustomValidity(""));
    dlg.querySelector("form")!.addEventListener("submit", (e) => {
      if ((e.submitter as HTMLButtonElement | null)?.value === "cancel" || name.value.trim()) return;
      e.preventDefault();
      name.setCustomValidity("Enter the name of the reviewer.");
      name.reportValidity();
    });
    dlg.addEventListener("close", () => {
      const decision = choices.find(([value]) => value === dlg.returnValue)?.[0];
      const note = dlg.querySelector<HTMLTextAreaElement>("[name=note]")?.value.trim() ?? "";
      resolve(decision ? { decision, name: name.value.trim(), note } : undefined);
    });
  });
}
