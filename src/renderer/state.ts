// What the window remembers about a package between sessions (in the app's data folder, not in the package).
export interface Scope { sections: string[]; items: string[] }

/** Height of the figures in the comparison table of the Run screen (px). */
export const FIGURE_HEIGHT = { min: 160, max: 900, default: 320 };

export interface UiState {
  layout: 3;
  step: number; // 0: paper, 1: inputs, 2: claims, 3: report
  /** The targets and analysis steps tables (legacy views): the paper with the items aligned next to it, or the table. */
  curationView: "reader" | "table";
  /** Last scope per "<kind>:<extraction>" chosen in the LLM dialogs. */
  scopes: Record<string, Scope>;
  llmProfile: string;
  agentProfile: string;
  allowExec: boolean;
  agentInstructions: string;
  template: string;
  /** The launcher's last choices: one after another or in parallel, and how many at once. */
  batchMode: "serial" | "parallel";
  concurrency: number;
  figureHeight: number;
  collapsed: string[]; // LLM run groups collapsed in the tables ("targets:run1")
  /** The claim runs open as tabs in the Claims step's run view (record ids, in tab order), and the one shown. */
  openRuns: string[];
  activeRun: string;
}

export function loadUiState(raw: any): UiState {
  const s = raw && typeof raw === "object" ? raw : {};
  return {
    layout: 3,
    step: Number.isInteger(s.step) ? stepOf(s.layout, s.step) : 0,
    curationView: s.curationView === "table" ? "table" : "reader",
    scopes: s.scopes && typeof s.scopes === "object" ? s.scopes : {},
    llmProfile: String(s.llmProfile ?? ""),
    agentProfile: String(s.agentProfile ?? ""),
    allowExec: s.allowExec !== false,
    agentInstructions: String(s.agentInstructions ?? ""),
    template: String(s.template ?? ""),
    batchMode: s.batchMode === "parallel" ? "parallel" : "serial",
    concurrency: Math.max(1, Math.min(8, Math.round(Number(s.concurrency)) || 3)),
    figureHeight: Math.max(FIGURE_HEIGHT.min, Math.min(FIGURE_HEIGHT.max, Number(s.figureHeight) || FIGURE_HEIGHT.default)),
    collapsed: Array.isArray(s.collapsed) ? s.collapsed.map(String) : [],
    openRuns: Array.isArray(s.openRuns) ? [...new Set(s.openRuns.filter((x: unknown) => typeof x === "string" && x))] as string[] : [],
    activeRun: typeof s.activeRun === "string" ? s.activeRun : "",
  };
}

/** The step of a window saved with an older layout. Before layout 2 the text (with the PDF) was step 0. Layout 2 had
 *  seven steps (paper, inputs, claims, script, code, run, report); script, code and run are now reached from the
 *  claims step, and the report is step 3. */
function stepOf(layout: unknown, step: number): number {
  if (layout === 3) return Math.max(0, step);
  const two = Math.max(0, layout === 2 ? step : step - 1);
  return two <= 2 ? two : two <= 5 ? 2 : 3;
}
