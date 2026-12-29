// All checks of a paper work from its one extraction. A check shows which it uses, and changing the extraction asks first
// while a check uses it. The backend decides both (GET /extraction/shared), and refuses such a change without `breaking`.
import { modal } from "./panel";
import type { Go, SharedExtraction } from "./types";
import { esc, plural } from "./util";

const NAMES = { computational: "Computational", recreation: "Recreation", descriptive: "Descriptive" } as const;

/** "the Computational and Recreation checks" */
export function checkNames(used: SharedExtraction["used_by"]): string {
  return `the ${used.map((k) => NAMES[k]).join(" and ")} ${used.length === 1 ? "check" : "checks"}`;
}

/** What running the extraction again does: it keeps the targets and adds what is missing, so it may change nothing. */
export const RUN_AGAIN = "run the extraction again and it finds something new";

/** The question before the extraction is changed while checks use it. `badge`: the change also ends its Full AI badge. */
export function changeWarningHtml(used: SharedExtraction["used_by"], action: string, badge = false): string {
  const one = used.length === 1;
  return `<h3>This ${action === RUN_AGAIN ? "may invalidate" : "invalidates"} ${esc(checkNames(used))}</h3>
    <p>${one ? "It uses" : "They use"} this extraction. If you ${esc(action)}, ${one ? "its" : "their"} results no longer count until you bring ${one ? "it" : "each"} up to date and run it again. Nothing is deleted.</p>
    ${badge ? `<p>The extraction also changes from <b>Full AI</b> to <b>Edited AI</b>.</p>` : ""}
    <menu><button type="button" value="cancel">Cancel</button><button type="button" value="ok" class="primary">${action === RUN_AGAIN ? "Run it anyway" : "Change anyway"}</button></menu>`;
}

/** Ask, in a pop-up, before `action` changes the extraction. The answer goes along with the change as its query: `breaking` only after a yes,
 * and nothing if no check uses it. null: cancelled. */
export async function confirmExtractionChange({ used_by }: SharedExtraction, action: string, badge = false): Promise<Go | null> {
  if (!used_by.length) return {};
  const dlg = modal("dlg-invalidates", changeWarningHtml(used_by, action, badge));
  dlg.querySelectorAll<HTMLButtonElement>("menu button").forEach((b) => b.addEventListener("click", () => dlg.close(b.value)));
  return new Promise((resolve) => dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok" ? { breaking: true } : null)));
}

/** The Targets stage of a check that works from the paper's extraction. */
export function sharedStageHtml(s: SharedExtraction, busy = false): string {
  const update = (label: string) => `<button type="button" id="rp-use-extraction" class="primary"${busy ? ` aria-disabled="true" aria-busy="true"` : ""}>${busy ? "Updating…" : label}</button>`;
  const open = (label: string, primary = false) => `<button type="button" id="rp-open-extraction"${primary ? ` class="primary"` : ""}>${label}</button>`;
  const title = "All checks of a paper use the same extraction. Change its targets there.";
  if (s.use === "own") {
    return `<p>This check still has targets of its own, from before all checks of a paper used the same extraction.</p>
      <div class="actions">${update("Use them for the whole paper")}</div>`;
  }
  if (s.use === "unavailable") {
    return `<div class="warn-soft" role="status">The paper’s shared extraction is missing, unregistered, or unreadable, so this check cannot update or share its results. Restore or re-register the paper’s extraction package.</div>`;
  }
  if (s.use === "outdated") {
    return `<div class="warn-soft" role="status">The paper’s extraction changed since this check used it, so its results no longer count. Bring it up to date, then run it again.</div>
      <div class="actions">${update("Bring up to date")}${open("Open the extraction")}</div>`;
  }
  if (!s.target_count) return `<p>The paper has no targets yet. All its checks use the ones in its extraction.</p><div class="actions">${open("Open the extraction", true)}</div>`;
  return `<div class="actions" title="${title}"><span>Uses the paper’s extraction · ${plural(s.target_count, "target")}</span>${open("Open the extraction")}</div>`;
}
