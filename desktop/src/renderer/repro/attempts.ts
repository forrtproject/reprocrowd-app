// Track B attempts: the blinded first attempt (coded before the comparison is revealed) and the informed revisions after it.
// Shown in step 5 (what the next agent run will be), step 6 (revealing the comparison freezes the first attempt) and step 7.
import type { Pkg } from "../api";
import type { AttemptsSummary, AttemptsView, BlindingStatus, RevisionBasis, TargetChange } from "../types";
import { esc, panel, showError, tip } from "../util";

export const BLINDING_LABEL: Record<BlindingStatus, string> = {
  blinded: "blinded",
  partial: "partly blinded",
  unverified: "blinding not verified",
  not_blinded: "not blinded",
  not_recorded: "blinding not recorded",
};

const BASIS: Record<RevisionBasis, string> = {
  ambiguity: "The paper leaves this open",
  departure: "Departs from a method the paper states",
  correction: "Fixes a coding error",
};

const CHANGE: Record<string, string> = { gained: "now matches", lost: "stopped matching", added: "added", removed: "removed" };

/** One line for the step headers: which attempt a coding agent started now belongs to. */
export function stageHtml(view: AttemptsView | undefined): string {
  if (!view) return "";
  if (view.stage === "first") {
    const freeze = "The comparison with the paper comes in step 6; revealing it freezes this attempt.";
    if (view.record && !view.record.recorded_from_start) {
      return `<p class="hint"><b>First attempt · blinding not recorded.</b> Code was generated or run before the record of attempts began, so this attempt is never called blinded. ${freeze}</p>`;
    }
    const sofar = view.summary?.first ? ` So far: ${esc(BLINDING_LABEL[view.summary.first.blinding_status])}.` : "";
    return `<p><b>First attempt.</b>${sofar} ${tip(`With the expected values withheld, the agent gets the targets without them and the article without the passages that report them, so it can run and debug its code freely. The record calls it blinded only when an OS file mask hid the originals and no expected value was found in what the agent could read; otherwise partly blinded or not verified. ${freeze}`)}</p>`;
  }
  const open = view.summary?.attempts.at(-1);
  const next = open && open.kind === "revision" && open.run_status === null ? open.number - 1 : (view.summary?.revisions ?? 0) + 1;
  return `<p><b>Informed revision ${next}</b> ${tip("Agent work and changed code from now on. The first attempt is frozen, so the agent may see the expected values. Record why this revision is made, especially which ambiguity in the paper supports it.")}</p>`;
}

/** The headline and what changed per target. */
export function summaryHtml(s: AttemptsSummary | null | undefined): string {
  if (!s) return "";
  // Regressions besides the latest status change: a loss a later revision undid, or an earlier one.
  const earlier = (c: TargetChange) => c.lost_in.filter((n) => !(c.change === "lost" && n === c.changed_in));
  const moved = s.changes.filter((c) => c.change !== "unchanged" || c.lost_in.length);
  return `<p><b>${esc(s.headline)}</b></p>
    ${s.rationale_missing.length ? `<p class="hint warn-inline">No rationale recorded for revision ${s.rationale_missing.map((n) => n - 1).join(", ")}.</p>` : ""}
    ${moved.length ? `<details class="small"><summary>${moved.length} ${moved.length === 1 ? "result" : "results"} changed after the first attempt</summary><ul>${moved.map((c) => `<li><code>${esc(c.target)}</code> ${esc(c.description)}: ${esc(c.first ?? "—")} → ${esc(c.latest ?? "—")} (${c.change === "lost" ? `<span class="warn-inline">${CHANGE.lost}</span>` : esc(CHANGE[c.change] ?? c.change)}${c.changed_in ? `, revision ${c.changed_in - 1}` : ""}${earlier(c).length ? `; <span class="warn-inline">${c.change === "unchanged" ? "stopped matching" : "also stopped matching"} in revision ${earlier(c).map((n) => n - 1).join(", ")}${c.change === "unchanged" && (c.latest === "match" || c.latest === "rounding_match") ? ", matches again now" : ""}</span>` : ""})</li>`).join("")}</ul></details>` : ""}`;
}

/** Ask for a revision's rationale and the basis of its change. The latest revision gets it when it ran without one; otherwise
 *  the next revision opens with it. Resolves true when recorded. */
export function openRevisionDialog(pkg: Pkg, view: AttemptsView | undefined): Promise<boolean> {
  const last = view?.summary?.attempts.at(-1);
  const missing = last && last.kind === "revision" && last.run_status !== null && !last.rationale ? last.number : undefined;
  return new Promise((resolve) => {
    const dlg = panel("dlg-wide", `<form method="dialog"><h3>${missing ? `Record the rationale of revision ${missing - 1}` : "Record an informed revision"}</h3>
      <p class="hint">A revision follows the frozen first attempt. Explain why the change is justified. The report shows the first attempt and all informed revisions.</p>
      <label>Why this revision <textarea id="rv-why" rows="3" required placeholder="e.g. the paper does not say how the confidence interval is computed"></textarea></label>
      <div class="form-row">
        <label>Basis <select id="rv-basis">${Object.entries(BASIS).map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join("")}</select></label>
        <label>Targets <input id="rv-targets" placeholder="T001, T004" /></label>
      </div>
      <label>What changes <input id="rv-note" placeholder="e.g. Wald interval instead of a profile interval" /></label>
      <menu><button value="cancel" formnovalidate>Cancel</button><button value="ok" class="primary">Record</button></menu></form>`);
    dlg.addEventListener("close", async () => {
      if (dlg.returnValue !== "ok") return resolve(false);
      const why = dlg.querySelector<HTMLTextAreaElement>("#rv-why")!.value.trim();
      const note = dlg.querySelector<HTMLInputElement>("#rv-note")!.value.trim();
      const targets = dlg.querySelector<HTMLInputElement>("#rv-targets")!.value.split(/[\s,]+/).filter(Boolean);
      const basis = dlg.querySelector<HTMLSelectElement>("#rv-basis")!.value as RevisionBasis;
      try {
        const changes = note ? [{ basis, targets, note }] : [];
        await (missing ? pkg.setRationale(missing, why, changes) : pkg.openRevision(why, changes));
        resolve(true);
      } catch (e) {
        showError("Recording the revision", e);
        resolve(false);
      }
    });
  });
}
