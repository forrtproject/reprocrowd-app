// Sorting and filtering the saved reproductions by where each stands. The stage comes only from what the backend
// found recorded (PackageActivity); a package whose activity is unknown (a folder that's gone, or an older backend)
// is "unknown", never guessed into another stage, and a date that isn't recorded sorts last and fails a date range.
import type { LibraryEntry } from "./api";
import type { PackageActivity, ProvenanceMode } from "./types";

/** Most advanced first: the order of the status sort. */
export const STAGES = ["published", "draft", "sandbox", "running", "outdated", "failed", "reported", "ran", "not-run", "unknown"] as const;
export type Stage = (typeof STAGES)[number];

export const STAGE_LABEL: Record<Stage, string> = {
  published: "On Zenodo",
  draft: "Zenodo draft",
  sandbox: "On the Zenodo sandbox",
  running: "Running",
  outdated: "Out of date",
  failed: "Last run failed or stopped",
  reported: "Report written",
  ran: "Run finished",
  "not-run": "Not run yet",
  unknown: "Status unknown",
};

/** A symbol that tells the stages apart without colour. */
export const STAGE_ICON: Record<Stage, string> = {
  published: "✓", draft: "◐", sandbox: "◇", running: "↻", outdated: "↻", failed: "✕", reported: "▤", ran: "●", "not-run": "○", unknown: "?",
};

/** The recorded report (and its comparison and verdict) predates the last readable run, so it may not describe it. */
export const reportOutdated = (a: PackageActivity) => !!(a.report_at && a.last_run && Date.parse(a.last_run.at) > Date.parse(a.report_at));

export function stageOf(a: PackageActivity | null | undefined): Stage {
  if (!a) return "unknown";
  if (a.deposit) return a.deposit.sandbox ? "sandbox" : a.deposit.status; // the sandbox is a test instance, not a record
  const run = a.last_run?.status;
  if (run === "running") return "running";
  if (a.last_run ? a.last_run.outdated : a.outdated) return "outdated";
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

/** Timestamp (ms) of the latest real recorded activity for a package, never updated by reading. */
export function lastActivityTime(p: LibraryEntry): number {
  const a = p.activity;
  if (!a) return NaN;
  const direct = time(a.last_activity_at);
  if (!Number.isNaN(direct)) return direct;
  let latest = NaN;
  for (const iso of [a.last_run?.at, a.report_at, a.created_at]) {
    const t = time(iso);
    if (!Number.isNaN(t) && (Number.isNaN(latest) || t > latest)) latest = t;
  }
  return latest;
}

/** Latest real activity timestamp (ms) across all linked members of a paper/package group. */
export function groupActivityTime(members: LibraryEntry[]): number {
  let latest = NaN;
  for (const m of members) {
    const t = lastActivityTime(m);
    if (!Number.isNaN(t) && (Number.isNaN(latest) || t > latest)) latest = t;
  }
  return latest;
}

/** A report written at or after a failed/timed-out job supersedes that failure (e.g. a Track A verdict after authors' code failed). */
function jobSupersededByReport(a: PackageActivity): boolean {
  const job = a.last_job ?? a.last_run;
  if (!job || (job.status !== "failed" && job.status !== "timeout") || !a.report_at) return false;
  return time(a.report_at) >= time(job.at);
}

function unfinishedVerdict(a: PackageActivity): boolean {
  return a.verdict === "blocked" || a.verdict === "stale_or_invalid";
}

/** Include standalone extraction and setup/codegen jobs as well as analysis runs. How something ended doesn't count once what it was
 * made from is out of date. */
function processStatuses(a: PackageActivity) {
  const job = a.last_job ?? a.last_run;
  const jobStatus = job?.outdated || jobSupersededByReport(a) ? undefined : job?.status;
  return [a.extraction_status, a.automation_outdated ? undefined : a.automation_status, jobStatus];
}

function groupFailed(members: LibraryEntry[]): boolean {
  return members.some(({ activity }) => activity && processStatuses(activity).some((s) =>
    s === "failed" || s === "timeout"));
}

function groupStoppedOrPaused(members: LibraryEntry[]): boolean {
  return members.some(({ activity }) => activity && processStatuses(activity).some((s) =>
    s === "cancelled" || s === "interrupted" || s === "paused"));
}

export function groupNeedsAttention(members: LibraryEntry[]): boolean {
  return groupFailed(members) || groupStoppedOrPaused(members) || members.some(({ activity }) =>
    activity && unfinishedVerdict(activity));
}

export type GroupStatus = "Running" | "Failed" | "Incomplete" | "Done" | "Not run";

export function groupStatus(members: LibraryEntry[]): GroupStatus {
  const active = members.flatMap((m) => m.activity ? [m.activity] : []);
  if (active.some((a) => processStatuses(a).includes("running"))) return "Running";
  if (groupFailed(members)) return "Failed";
  if (groupStoppedOrPaused(members)) return "Incomplete";

  // A finished extraction alone is only the first stage of a paper. A new job
  // also supersedes an older report until this track has a fresh result.
  let done = false;
  let started = false;
  for (const { activity: a, track, resources } of members) {
    if (!a) continue;
    const job = a.last_job ?? a.last_run;
    if (job && a.report_at && time(job.at) > time(a.report_at)) return "Incomplete";
    if (a.outdated || unfinishedVerdict(a)) return "Incomplete";
    if (a.runs_unreadable) return "Incomplete"; // the unreadable record may be a newer run, with any outcome
    if (a.report_at || a.deposit?.status === "published" || (a.automation_status === "completed" && track !== null)) {
      done = true;
    } else if (job || a.compared || a.verdict) {
      return "Incomplete";
    } else if (a.has_target_history || a.extraction_status || a.automation_status || resources?.report || resources?.script || resources?.output) {
      started = true;
    }
  }
  return done ? "Done" : started ? "Incomplete" : "Not run";
}

/**
 * Group-level provenance mode across linked packages.
 * Trackless extraction packages alone don't override a computational/recreation track when one has a recorded mode.
 * Precedence among considered members: edited_ai > pure_ai > custom > null.
 */
export function groupProvenanceMode(members: LibraryEntry[]): ProvenanceMode | null {
  const tracks = members.filter((m) => m.track !== null && m.activity?.provenance_mode);
  const pool = tracks.length ? tracks : members.filter((m) => m.activity?.provenance_mode);
  if (!pool.length) return null;
  const modes = new Set(pool.map((m) => m.activity!.provenance_mode!));
  if (modes.has("edited_ai")) return "edited_ai";
  if (modes.has("pure_ai")) return "pure_ai";
  if (modes.has("custom")) return "custom";
  return null;
}

/** Sort paper/package groups by most recent real activity descending (unrecorded last, deterministic tie-break on key). */
export function sortGroupsByActivity<T extends { members: LibraryEntry[]; key: string }>(groups: T[]): T[] {
  return [...groups].sort((a, b) => {
    const x = groupActivityTime(a.members), y = groupActivityTime(b.members);
    if (Number.isNaN(x) || Number.isNaN(y)) {
      if (Number.isNaN(x) && Number.isNaN(y)) return a.key < b.key ? -1 : a.key > b.key ? 1 : 0;
      return Number.isNaN(x) ? 1 : -1;
    }
    return y - x || (a.key < b.key ? -1 : a.key > b.key ? 1 : 0);
  });
}
