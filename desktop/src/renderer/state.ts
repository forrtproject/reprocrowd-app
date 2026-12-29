// What the window remembers about a package between sessions (in the app's data folder, not in the package).
import type { CompareSettings } from "./types";

export interface Scope { sections: string[]; items: string[] }

/** Height of the figures in the comparison table of step 7 (px). */
export const FIGURE_HEIGHT = { min: 160, max: 900, default: 320 };

/** How the reproduction runs, chosen once at the top of its page. */
export type RunMode = "full" | "steps";
export type CurationView = "list" | "reader" | "table";
type PerKind<T> = Record<"targets" | "actions", T>;

export interface UiState {
  layout: 3;
  /** null: not chosen yet. */
  runMode: RunMode | null;
  step: number; // 0: inputs, 1: targets, 2: analysis plan, …
  /** Targets and analysis plan: a list, the paper with the items aligned next to it, or a table of all fields. */
  curationView: PerKind<CurationView>;
  /** In the reader: the whole paper, or only the passages items refer to with some context. */
  readerText: PerKind<"full" | "focused">;
  /** Last scope per "<kind>:<extraction>" chosen in the LLM dialogs. */
  scopes: Record<string, Scope>;
  allowExec: boolean;
  agentInstructions: string;
  template: string;
  compare: CompareSettings;
  figureHeight: number;
  collapsed: string[]; // LLM run groups collapsed in the tables ("targets:run1")
}

export const DEFAULT_COMPARE: Readonly<CompareSettings> = { rounding: "reported", partial_units: 5 };

export function customComparison(c: CompareSettings): boolean {
  return c.rounding !== DEFAULT_COMPARE.rounding || c.partial_units !== DEFAULT_COMPARE.partial_units;
}

/** Units of the last digit up to which a number counts as partial: 0 to 9, 5 unless chosen. */
export function partialUnits(v: unknown): number {
  const n = typeof v === "number" ? v : typeof v === "string" && v.trim() ? Number(v) : NaN;
  return Number.isFinite(n) ? Math.max(0, Math.min(9, Math.round(n))) : DEFAULT_COMPARE.partial_units;
}

export function loadUiState(raw: any): UiState {
  const s = raw && typeof raw === "object" ? raw : {};
  // Before layout 3 one setting held for both stages, and the whole paper with the items next to it was the default. With
  // every stage on one page the list is, and the focused text in the paper, so only a later choice of those counts.
  const now = s.layout === 3;
  const perKind = <T>(raw: any, read: (v: unknown) => T): PerKind<T> => ({ targets: read(now ? raw?.targets : raw), actions: read(now ? raw?.actions : raw) });
  return {
    layout: 3,
    runMode: s.runMode === "full" || s.runMode === "steps" ? s.runMode : null,
    // Windows saved before layout 2 had the text (with the PDF) as step 0.
    step: Number.isInteger(s.step) ? Math.max(0, s.layout >= 2 ? s.step : s.step - 1) : 0,
    curationView: perKind(s.curationView, (v) => (v === "table" || (now && v === "reader") ? v : "list")),
    readerText: perKind(s.readerText, (v) => (now && v === "full" ? "full" : "focused")),
    scopes: s.scopes && typeof s.scopes === "object" ? s.scopes : {},
    allowExec: s.allowExec !== false,
    agentInstructions: String(s.agentInstructions ?? ""),
    template: String(s.template ?? ""),
    compare: { rounding: s.compare?.rounding === "reported" || Number.isInteger(s.compare?.rounding) ? s.compare.rounding : DEFAULT_COMPARE.rounding, partial_units: partialUnits(s.compare?.partial_units) },
    figureHeight: Math.max(FIGURE_HEIGHT.min, Math.min(FIGURE_HEIGHT.max, Number(s.figureHeight) || FIGURE_HEIGHT.default)),
    collapsed: Array.isArray(s.collapsed) ? s.collapsed.map(String) : [],
  };
}
