// Sorting and filtering the saved reproductions by where each stands. The stage comes only from what the backend
// found recorded (PackageActivity); a package whose activity is unknown (a folder that's gone, or an older backend)
// is "unknown", never guessed into another stage, and a date that isn't recorded sorts last and fails a date range.
import type { LibraryEntry } from "./api";
import type { PackageActivity } from "./types";

/** Most advanced first: the order of the status sort. */
export const STAGES = ["published", "draft", "sandbox", "running", "failed", "reported", "ran", "not-run", "unknown"] as const;
export type Stage = (typeof STAGES)[number];

export const STAGE_LABEL: Record<Stage, string> = {
  published: "On Zenodo",
  draft: "Zenodo draft",
  sandbox: "On the Zenodo sandbox",
  running: "Running",
  failed: "Last run failed or stopped",
  reported: "Report written",
  ran: "Run finished",
  "not-run": "Not run yet",
  unknown: "Status unknown",
};

/** A symbol that tells the stages apart without colour. */
export const STAGE_ICON: Record<Stage, string> = {
  published: "✓", draft: "◐", sandbox: "◇", running: "↻", failed: "✕", reported: "▤", ran: "●", "not-run": "○", unknown: "?",
};

/** The recorded report (and its comparison and verdict) predates the last readable run, so it may not describe it. */
export const reportOutdated = (a: PackageActivity) => !!(a.report_at && a.last_run && Date.parse(a.last_run.at) > Date.parse(a.report_at));

export function stageOf(a: PackageActivity | null | undefined): Stage {
  if (!a) return "unknown";
  if (a.deposit) return a.deposit.sandbox ? "sandbox" : a.deposit.status; // the sandbox is a test instance, not a record
  const run = a.last_run?.status;
  if (run === "running") return "running";
  if (run && run !== "succeeded") return "failed"; // failed, timed out, cancelled or interrupted
  if (a.report_at && !reportOutdated(a)) return "reported";
  if (run === "succeeded" || a.compared) return "ran";
  return a.runs_unreadable ? "unknown" : "not-run"; // an unreadable record may be a run
}

export type LibSort = "newest" | "oldest" | "name-asc" | "name-desc" | "run-new" | "run-old" | "status";
export const LIB_SORTS: LibSort[] = ["newest", "oldest", "run-new", "run-old", "status", "name-asc", "name-desc"];
export const LIB_SORT_LABEL: Record<LibSort, string> = {
  newest: "Added (newest first)", oldest: "Added (oldest first)", "run-new": "Last run (newest first)", "run-old": "Last run (oldest first)",
  status: "Status", "name-asc": "Name (A–Z)", "name-desc": "Name (Z–A)",
};

export type DateField = "created" | "run";
export interface LibFilter {
  query: string;
  hideMissing: boolean;
  /** "" for every stage. */
  stage: Stage | "";
  dateField: DateField;
  /** yyyy-mm-dd, inclusive; "" for open. */
  from: string;
  to: string;
}

export const pkgName = (p: LibraryEntry) => p.title ?? (p.paper_path || p.path).split(/[\\/]/).pop() ?? p.id;
const time = (iso: string | null | undefined) => (iso ? Date.parse(iso) : NaN);
export const dateOf = (p: LibraryEntry, f: DateField) => time(f === "run" ? p.activity?.last_run?.at : p.activity?.created_at);

/** Local midnight of a yyyy-mm-dd day, or of the day after it (`end`). */
function dayStart(day: string, end = false): number {
  const [y, m, d] = day.split("-").map(Number);
  return new Date(y, m - 1, d + (end ? 1 : 0)).getTime();
}

export const libraryGroupKey = (p: LibraryEntry) => p.paper_path || p.id;

/** Group linked packages (including a v2 paper's trackless extraction/) under one entry per paper. */
export function groupLibraryEntries(all: LibraryEntry[]): Map<string, LibraryEntry[]> {
  const groups = new Map<string, LibraryEntry[]>();
  for (const p of all) {
    const key = libraryGroupKey(p);
    groups.set(key, [...(groups.get(key) ?? []), p]);
  }
  return groups;
}

export function filterLib(list: LibraryEntry[], f: LibFilter): LibraryEntry[] {
  const q = f.query.trim().toLowerCase();
  const lo = f.from ? dayStart(f.from) : -Infinity, hi = f.to ? dayStart(f.to, true) : Infinity;
  return list.filter((p) => {
    if (f.hideMissing && p.missing) return false;
    if (q && !pkgName(p).toLowerCase().includes(q) && !p.path.toLowerCase().includes(q)) return false;
    if (f.stage && stageOf(p.activity) !== f.stage) return false;
    if (f.from || f.to) {
      const t = dateOf(p, f.dateField);
      if (!(t >= lo && t < hi)) return false; // an unrecorded date (NaN) is outside every range
    }
    return true;
  });
}

/** `list` sorted. Packages without the date sorted by (never run, or a missing folder) go last; ties keep the list's order. */
export function sortLib(list: LibraryEntry[], sort: LibSort): LibraryEntry[] {
  const byDate = (field: DateField, dir: 1 | -1) => (a: LibraryEntry, b: LibraryEntry) => {
    const x = dateOf(a, field), y = dateOf(b, field);
    if (Number.isNaN(x) || Number.isNaN(y)) return Number.isNaN(x) ? (Number.isNaN(y) ? 0 : 1) : -1;
    return dir * (x - y);
  };
  const all = [...list];
  switch (sort) {
    case "oldest": return all.sort(byDate("created", 1));
    case "name-asc": return all.sort((a, b) => pkgName(a).localeCompare(pkgName(b)));
    case "name-desc": return all.sort((a, b) => pkgName(b).localeCompare(pkgName(a)));
    case "run-new": return all.sort(byDate("run", -1));
    case "run-old": return all.sort(byDate("run", 1));
    case "status": return all.sort((a, b) => STAGES.indexOf(stageOf(a.activity)) - STAGES.indexOf(stageOf(b.activity)) || byDate("run", -1)(a, b));
    default: return all.sort(byDate("created", -1));
  }
}
