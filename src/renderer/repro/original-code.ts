import type { Blocker, ClaimCounts, ClaimStatus, PackageStatus, ProvenanceClass } from "../types";
import { esc, modal } from "../util";

const CLAIM_LABELS: Record<ClaimStatus, string> = {
  verified: "Verified",
  verified_within_rounding: "Verified within rounding",
  different_specification: "Different specification",
  unverifiable_blocked: "Unverifiable (blocked)",
  failed_verification: "Failed verification",
};
const PACKAGE_LABELS: Record<PackageStatus, string> = {
  reproduced_original: "Reproduced original",
  reproduced_with_compat_patches: "Reproduced with compatibility patches",
  reproduced_with_documented_fixes: "Reproduced with documented fixes",
  partial_reproduction: "Partial reproduction",
  blocked: "Blocked",
  failed_reproduction: "Failed reproduction",
  inconclusive: "Inconclusive",
  stale_or_invalid: "Stale or invalid",
};
const PROVENANCE_LABELS: Record<ProvenanceClass, string> = {
  original_verbatim: "Original script",
  original_compat_patch: "Original with compatibility repair",
  original_semantic_patch: "Original with semantic repair",
  ported: "Translated script",
  reconstructed: "Reconstructed",
};

export const claimLabel = (status: ClaimStatus) => CLAIM_LABELS[status] ?? status;
export const provenanceLabel = (provenance: string) => PROVENANCE_LABELS[provenance as ProvenanceClass] ?? provenance.replaceAll("_", " ");
export function claimCountsHtml(counts: ClaimCounts) {
  return `<dl class="verdict-counts">${(Object.keys(CLAIM_LABELS) as ClaimStatus[]).map((status) =>
    `<div><dt>${esc(claimLabel(status))}</dt><dd>${counts[status] ?? 0}</dd></div>`).join("")}</dl>`;
}
export function verdictBadge(status: PackageStatus) {
  const tone = ["reproduced_original", "reproduced_with_compat_patches", "reproduced_with_documented_fixes"].includes(status) ? "ok-badge" : "warn-badge";
  return `<span class="badge ${tone}">${esc(PACKAGE_LABELS[status] ?? status)}</span>`;
}
export function blockersHtml(blockers: Blocker[]) {
  return `<ul class="original-findings">${blockers.map((b) =>
    `<li><code>${esc(b.code)}</code> ${esc(b.detail)}${b.entrypoint ? ` <b>${esc(b.entrypoint)}</b>` : ""}${b.target_ids.length ? ` (${esc(b.target_ids.join(", "))})` : ""}</li>`).join("")}</ul>`;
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
