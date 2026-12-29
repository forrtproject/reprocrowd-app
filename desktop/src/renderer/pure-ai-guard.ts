// Confirmation gate before any interactive edit or manual revision that voids a package's Full AI badge.
import { host } from "./api";
import type { ProvenanceMode } from "./types";
import { esc, modal, showError } from "./util";

export interface PureAiGuardOptions {
  provenanceMode: ProvenanceMode | null | undefined;
  /** Short description of the action, e.g. "edit this target" or "run the analysis by hand". */
  actionLabel: string;
  /** True when the package has a restorable local Full AI baseline. */
  canRestore?: boolean;
}

/** Pure decision helper: warn only on pure_ai packages while the user preference is enabled. */
export function shouldWarnVoidPureAi(
  provenanceMode: ProvenanceMode | null | undefined,
  warnEnabled: boolean,
): boolean {
  return warnEnabled && provenanceMode === "pure_ai";
}

/** Human-readable descriptions for common actions that transition a Full AI package to Edited AI. */
export const PURE_AI_VOIDING_LABEL = {
  targetEdit: "edit targets",
  actionEdit: "edit the analysis plan",
  scriptEdit: "edit the master script",
  originalCodeEdit: "edit original-code settings or repairs",
  mappingEdit: "edit extraction mappings",
  manualCodegen: "run code generation by hand",
  manualRun: "run the analysis by hand",
  originalCodeAssistant: "run the original-code assistant",
  manualRevision: "open a manual revision",
  reportEdit: "create the report with different comparison settings",
  providersEdit: "change the AI settings for this reproduction",
  restart: "start another automated pass",
  inputsEdit: "change study inputs",
} as const;

/**
 * Show a grow-downward warning dialog before an action voids the Full AI badge.
 * Returns true to proceed, false to cancel. Respects and updates `warnVoidPureAi` in settings.json.
 */
export async function confirmVoidPureAi(opts: PureAiGuardOptions): Promise<boolean> {
  const warnEnabled = await host.getSetup().then((s) => s.warnVoidPureAi ?? true).catch(() => true);
  if (!shouldWarnVoidPureAi(opts.provenanceMode, warnEnabled)) return true;

  const restoreNote = opts.canRestore
    ? `<p class="hint">A local Full AI baseline checkpoint is kept so you can restore the original AI run later if inputs stay unchanged.</p>`
    : `<p class="hint">The original automation history stays recorded locally, and this badge cannot be re-earned by editing back.</p>`;

  return new Promise<boolean>((resolve) => {
    const dlg = modal(
      "dlg-pure-ai-warn",
      `<h3>This voids the Full AI badge</h3>
      <p>Continuing to <b>${esc(opts.actionLabel)}</b> changes this package from <b>Full AI</b> to <b>Edited AI</b>.</p>
      ${restoreNote}
      <label class="inline"><input type="checkbox" name="dontShowAgain" /> Don’t show this warning again</label>
      <p class="hint">You can turn this warning back on in Settings → Packages.</p>
      <menu>
        <button type="button" value="cancel">Cancel</button>
        <button type="button" value="ok" class="primary">Continue</button>
      </menu>`,
    );
    const checkbox = dlg.querySelector<HTMLInputElement>('[name="dontShowAgain"]')!;
    dlg.querySelectorAll<HTMLButtonElement>("menu button").forEach((b) => {
      b.addEventListener("click", () => dlg.close(b.value));
    });
    dlg.addEventListener("close", () => {
      const accepted = dlg.returnValue === "ok";
      if (accepted && checkbox.checked) {
        void host.setConfig({ warnVoidPureAi: false }).catch((e) => showError("Saving Full AI warning preference", e));
      }
      resolve(accepted);
    });
  });
}
