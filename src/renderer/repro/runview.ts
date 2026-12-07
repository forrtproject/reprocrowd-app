// The run view of the Claims step: one tab per claim run (a record of …/claim-runs), live or finished. Inside a tab, the
// coding agent's messages and tool calls on the left and the code it writes on the right; a terminal opens in the bottom
// half of a panel when something first runs there (the agent's Bash calls; the claim's pipeline run). A live run's files
// are fetched from disk after each edit, with the lines that changed tinted; a finished run shows its files as they were
// committed when it ran. Everything comes from stored records and job events, so a finished run reopens as it was.
// A batch of claims (see batchbar.ts) gets a bar above the tabs, and a tab for each claim run it starts, opened as it
// starts: running ones first, then ended ones, the claims still waiting folded into one "{n} waiting" tab.
import { ApiError, host, pkg } from "../api";
import type { UiState } from "../state";
import type { Claim, ClaimBatch, ClaimRun, Comparison, FigureOriginal, Job, JobEvent } from "../types";
import { esc, nearEnd, showError, trunc, when } from "../util";
import { batchAction, batchBarHtml, isActive, LOCKED, waitingTabHtml } from "./batchbar";
import { bindComparison, comparisonHtml } from "./claimresults";
import { changedLines } from "./linediff";
import type { Wizard } from "./wizard";

export interface RunViewCtx {
  /** The window, for the comparison's figure controls. */
  wizard: Wizard;
  claims(): Claim[];
  state: UiState;
  launch(claimIds: string[]): void;
  /** The package's active or latest batch, refreshed on each poll. While it is active, its bar's Stop is the only stop
   *  (the package is locked against a single claim's cancel). */
  batch(): ClaimBatch | undefined;
}

const NO_GIT = "This package has no git history, so these are the files as they are now.";
const NO_COMMIT = "No commit was recorded for this run, so these are the files as they are now.";
const OUTSIDE = "This file is outside the package, so it is not shown.";
const EDITS = new Set(["Write", "Edit", "MultiEdit"]);
const STAGES = [["script", "Script"], ["codegen", "Coding agent"], ["run", "Run"], ["report", "Report"]] as const;
const STAGE_INDEX: Record<ClaimRun["stage"], number> = { script: 0, codegen: 1, run: 2, done: 3 };
/** Launched with "Skip the coding agent": the run ran the user's own code. */
const skipped = (rec: ClaimRun) => rec.settings?.skip_agent === true;
/** A run's claim file and prepare file, in its script language. */
const ownFiles = (rec: ClaimRun) => {
  const ext = String(rec.settings?.template ?? "").toLowerCase() === "r" ? "R" : "py";
  return [`claims/${rec.claim}.${ext}`, `prepare.${ext}`];
};

/** A job of the run: its record, and its events fetched incrementally (…/events?after=N). */
class Follow {
  job?: Job;
  events: JobEvent[] = [];
  /** All events are in: they were fetched after the job had ended. */
  complete = false;
  constructor(readonly id: string) {}

  get live() {
    return !this.job || this.job.status === "running";
  }

  /** Fetch the job and its new events; true if anything changed. */
  async poll(): Promise<boolean> {
    if (this.complete) return false;
    const before = this.job?.status;
    this.job = await pkg.get<Job>(`/jobs/${this.id}`);
    const ended = this.job.status !== "running";
    const fresh = await pkg.get<JobEvent[]>(`/jobs/${this.id}/events`, { after: this.events.at(-1)?.seq ?? 0 });
    this.events.push(...fresh);
    this.complete = ended;
    return fresh.length > 0 || this.job.status !== before;
  }
}

/** What a tab knows about its run. */
class RunTab {
  rec?: ClaimRun;
  error?: string;
  codegen?: Follow;
  run?: Follow;
  /** The files the agent's edits touched, in the order first touched (package-relative paths). */
  files: string[] = [];
  text = new Map<string, string>();
  changed = new Map<string, Set<number>>();
  fileError = new Map<string, string>();
  activeFile = "";
  /** codegen events already looked at for edits. */
  seen = 0;
  /** The files are the run's final ones: read at this commit ("disk" without one). */
  settled = "";
  note = "";
  /** This claim's records (the Earlier runs menu), newest first. */
  earlier?: ClaimRun[];
  /** Paths the agent named outside the package: a tab with a note, never fetched. */
  outside = new Set<string>();
  /** A live run's files as they were before the agent touched them (the claim's and the prepare file), the first
   *  version the tint compares with; read during the script stage and once when the agent starts. */
  base = new Map<string, string>();
  baseAtCodegen = false;
  /** The package's files when the agent started: a path not among them is new, so all its lines tint. */
  existing?: Set<string>;
  /** A finished run's results against the paper: the claim's own targets, read once per record version. */
  results?: { key: string; cmp?: Comparison; originals: FigureOriginal[]; only: Set<string>; error?: string };
  constructor(readonly id: string) {}
}

export class RunView {
  private tabs = new Map<string, RunTab>();
  /** The package's runs, listed while no tab is open. */
  private recent?: ClaimRun[];
  private menuOpen = false;
  private openTools = new Set<string>();
  private folder?: string;
  private polling?: Promise<boolean>;
  private again = false;
  private scroll = new Map<string, { top: number; end: boolean }>();
  /** The run whose panels are in the DOM (their scroll positions are saved under it). */
  private drawnRun = "";
  /** Records to fetch at the next poll although they have ended (a tab just shown: it may have been reported since). */
  private refetch = new Set<string>();
  /** Batches seen active in this window: their bar stays (until closed) once they have ended. */
  private seen = new Set<string>();
  /** Batch runs whose tab was opened as they started: a tab the user hides stays hidden. */
  private opened = new Set<string>();
  private waitOpen = false;
  /** The batch as last drawn (its counts changed: draw again). */
  private batchKey = "";

  /** onChange: the open tabs changed (the window saves its state). */
  constructor(private host: HTMLElement, private ctx: RunViewCtx, private onChange: () => void = () => {}) {}

  private get st() {
    return this.ctx.state;
  }

  private tab(id: string) {
    let t = this.tabs.get(id);
    if (!t) this.tabs.set(id, (t = new RunTab(id)));
    return t;
  }

  private get active(): RunTab | undefined {
    const ids = this.st.openRuns;
    if (!ids.length) return undefined;
    if (!ids.includes(this.st.activeRun)) this.st.activeRun = ids[0];
    return this.tab(this.st.activeRun);
  }

  /** Something to follow: an open run still running (or not loaded yet), or the shown run's jobs not fully read. */
  get live(): boolean {
    if (isActive(this.ctx.batch())) return true;
    const a = this.active;
    if (a && ((a.codegen && !a.codegen.complete) || (a.run && !a.run.complete))) return true;
    return this.st.openRuns.some((id) => {
      const t = this.tabs.get(id);
      return t?.rec ? t.rec.status === "running" : !t?.error;
    });
  }

  /** The view was brought on screen: list the runs again and refresh the shown record (it may have been reported). */
  shown() {
    this.recent = undefined;
    if (this.st.activeRun) this.refetch.add(this.st.activeRun);
    // the comparison may have changed (settings, original figures): read it again
    for (const t of this.tabs.values()) (t.results = undefined), (t.earlier = undefined);
    this.draw();
    this.refresh();
  }

  /** Show the run's tab (adding it if it isn't open). */
  open(runId: string) {
    if (!this.st.openRuns.includes(runId)) this.st.openRuns.push(runId);
    this.activate(runId);
  }

  private activate(runId: string) {
    this.st.activeRun = runId;
    this.refetch.add(runId);
    const t = this.tabs.get(runId);
    if (t) t.earlier = undefined; // a newer run of its claim may have started since: listed again
    this.menuOpen = false;
    this.onChange();
    this.draw();
    this.refresh();
  }

  /** Hide a tab: the run stays, and reopens from its claim or the Earlier runs menu. */
  private hide(runId: string) {
    const ids = this.st.openRuns;
    const i = ids.indexOf(runId);
    if (i < 0) return;
    ids.splice(i, 1);
    if (this.st.activeRun === runId) this.st.activeRun = ids[Math.min(i, ids.length - 1)] ?? "";
    this.tabs.delete(runId);
    if (!ids.length) this.recent = undefined;
    this.onChange();
    this.draw();
    this.refresh();
  }

  /** Show another run of the claim in this tab (or its own tab, when it is open already). */
  private switchTo(runId: string) {
    const ids = this.st.openRuns;
    if (!ids.includes(runId)) {
      const i = ids.indexOf(this.st.activeRun);
      if (i >= 0) {
        this.tabs.delete(ids[i]);
        ids[i] = runId;
      } else ids.push(runId);
    }
    this.activate(runId);
  }

  private refresh() {
    this.poll()
      .then(() => this.draw())
      .catch(() => {});
  }

  // ---------- data ----------

  /** Fetch what changed: the open runs' records, the shown run's jobs and files. True if anything did. */
  poll(): Promise<boolean> {
    if (this.polling) {
      this.again = true;
      return this.polling;
    }
    this.polling = (async () => {
      let any = false;
      do {
        this.again = false;
        any = (await this.pollOnce()) || any;
      } while (this.again);
      return any;
    })().finally(() => (this.polling = undefined));
    return this.polling;
  }

  private async pollOnce(): Promise<boolean> {
    let changed = this.openBatchRuns();
    const b = this.shownBatch();
    const key = b ? `${b.id}|${b.status}|${b.updated_at}` : "";
    if (key !== this.batchKey) (this.batchKey = key), (changed = true);
    if (!this.st.openRuns.length) {
      // a failed listing shows none, rather than asking again at every draw
      const runs = await pkg.get<ClaimRun[]>("/claim-runs").catch(() => this.recent ?? []);
      if (JSON.stringify(runs) !== JSON.stringify(this.recent)) {
        this.recent = runs;
        changed = true;
      }
      return changed;
    }
    for (const id of this.st.openRuns) {
      const t = this.tab(id);
      // an ended run changes no more, except being marked reported: refetched when its tab or the view is shown
      if (t.rec && t.rec.status !== "running" && !this.refetch.has(id)) continue;
      this.refetch.delete(id);
      try {
        const rec = await pkg.get<ClaimRun>(`/claim-runs/${encodeURIComponent(id)}`);
        if (rec.updated_at !== t.rec?.updated_at || rec.status !== t.rec?.status) changed = true;
        t.rec = rec;
        t.error = undefined;
      } catch (e) {
        if (t.error !== (e as Error).message) changed = true;
        t.error = (e as Error).message;
      }
    }
    const t = this.active;
    if (t?.rec) changed = (await this.follow(t)) || changed;
    return changed;
  }

  /** The batch whose bar shows: the latest one, once this window has seen it active. */
  private shownBatch(): ClaimBatch | undefined {
    const b = this.ctx.batch();
    if (!b) return undefined;
    if (isActive(b)) this.seen.add(b.id);
    return this.seen.has(b.id) ? b : undefined;
  }

  /** Open a tab for each run the batch has started (once: a hidden one stays hidden). A claim started again after an
   *  interruption shows its new run in the old run's tab. A new run is shown unless a live run is. */
  private openBatchRuns(): boolean {
    const b = this.shownBatch();
    if (!b) return false;
    const ids = this.st.openRuns;
    let changed = false;
    for (const c of b.claims) {
      const cur = c.run;
      if (!cur || this.opened.has(cur)) continue;
      this.opened.add(cur);
      if (ids.includes(cur)) continue;
      const i = ids.findIndex((id) => c.runs.includes(id));
      if (i >= 0) {
        this.tabs.delete(ids[i]);
        if (this.st.activeRun === ids[i]) this.st.activeRun = cur;
        ids[i] = cur;
      } else ids.push(cur);
      const shown = ids.includes(this.st.activeRun) ? this.tabs.get(this.st.activeRun)?.rec : undefined;
      if (!ids.includes(this.st.activeRun) || (shown && shown.status !== "running")) this.st.activeRun = cur;
      this.refetch.add(cur);
      changed = true;
    }
    if (changed) this.onChange();
    return changed;
  }

  /** The open tabs in the order shown: the batch's runs first (running ones, then ended ones, each in batch order),
   *  then the others as they were opened. */
  private ordered(b: ClaimBatch | undefined): string[] {
    const ids = this.st.openRuns;
    if (!b) return ids;
    const pos = new Map<string, [number, number]>();
    b.claims.forEach((c, i) => c.runs.forEach((r) => pos.set(r, [c.state === "running" && r === c.run ? 0 : 1, i])));
    const key = (id: string) => pos.get(id)!;
    const ours = ids.filter((id) => pos.has(id)).sort((x, y) => key(x)[0] - key(y)[0] || key(x)[1] - key(y)[1]);
    return [...ours, ...ids.filter((id) => !pos.has(id))];
  }

  /** Stop a run that is not part of an active batch: cancel its live job (the backend then ends the record "stopped");
   *  a running record without one is ended. */
  private async stopRun(runId: string): Promise<void> {
    const cancel = async (job: string) => {
      try {
        await pkg.del(`/jobs/${encodeURIComponent(job)}`);
        return true;
      } catch (e) {
        if (e instanceof ApiError && e.code === "job_finished") return false;
        throw e;
      }
    };
    const rec = await pkg.get<ClaimRun>(`/claim-runs/${encodeURIComponent(runId)}`);
    if (rec.status !== "running") return;
    const job = rec.stage === "run" ? rec.run_job : rec.stage === "codegen" ? rec.codegen_job : null;
    if (job && (await cancel(job))) return;
    try {
      await pkg.patch(`/claim-runs/${encodeURIComponent(runId)}`, { status: "stopped", error: "Stopped by the user." });
    } catch (e) {
      if (!(e instanceof ApiError && e.code === "claim_run_finished")) throw e;
    }
  }

  private async follow(t: RunTab): Promise<boolean> {
    const rec = t.rec!;
    let changed = false;
    if (rec.codegen_job && t.codegen?.id !== rec.codegen_job) t.codegen = new Follow(rec.codegen_job);
    if (rec.run_job && t.run?.id !== rec.run_job) t.run = new Follow(rec.run_job);
    for (const f of [t.codegen, t.run]) if (f) changed = (await f.poll().catch(() => false)) || changed;
    changed = (await this.edits(t)) || changed;
    if (t.earlier === undefined) changed = (await this.loadEarlier(t)) || changed;
    if (rec.stage === "done" && !this.newer(t) && t.results?.key !== rec.updated_at) changed = (await this.loadResults(t)) || changed;
    return changed;
  }

  /** A newer run of the tab's claim, if there is one: the results against the paper are today's, so they show on the
   *  claim's latest run only. Known from the claim's runs (listed when the tab is shown) and the other open tabs. */
  private newer(t: RunTab): ClaimRun | undefined {
    const rec = t.rec!;
    const time = (r: ClaimRun) => Date.parse(r.created_at);
    const after = (a: ClaimRun, b: ClaimRun) => time(a) > time(b) || (time(a) === time(b) && a.id > b.id);
    let best: ClaimRun | undefined;
    for (const r of [...(t.earlier ?? []), ...[...this.tabs.values()].map((o) => o.rec)])
      if (r && r.claim === rec.claim && r.id !== rec.id && after(r, rec) && (!best || after(r, best))) best = r;
    return best;
  }

  /** The comparison with the stored settings (as the verdicts of the Claims view), the figure originals, and the
   *  claim's evidence target ids: its own and its sub-claims'. */
  private async loadResults(t: RunTab): Promise<boolean> {
    const rec = t.rec!;
    const key = rec.updated_at;
    const [claim, cmp, originals] = await Promise.all([
      pkg.get<{ item: Claim }>(`/claims/${encodeURIComponent(rec.claim)}`).then((r) => r.item).catch(() => undefined),
      pkg.get<Comparison>("/comparison").then(
        (c) => ({ c }),
        (e) => ({ e: e instanceof ApiError && e.code === "results_missing" ? "No outputs/results.json yet." : (e as Error).message }),
      ),
      pkg.get<FigureOriginal[]>("/figures").catch(() => [] as FigureOriginal[]),
    ]);
    const only = new Set<string>([...(claim?.evidence ?? []), ...(claim?.sub_claims ?? []).flatMap((s) => s.evidence)]);
    t.results = { key, cmp: "c" in cmp ? cmp.c : undefined, originals, only, error: "e" in cmp ? cmp.e : claim ? undefined : "The claim could not be read." };
    return true;
  }

  private async loadEarlier(t: RunTab): Promise<boolean> {
    if (!t.rec) return false;
    const list = await pkg.get<ClaimRun[]>("/claim-runs", { claim: t.rec.claim }).catch(() => undefined);
    if (!list) return false;
    t.earlier = list;
    return true;
  }

  /** The agent's edits: a file tab per path; while the agent works, each file is read from disk after an edit of it
   *  (once per poll, however many edits came in). Once its job has ended, the files are read at the run's commit. */
  private async edits(t: RunTab): Promise<boolean> {
    const rec = t.rec!;
    const cg = t.codegen;
    if (!cg && skipped(rec)) return this.ownCode(t);
    const events = cg?.events ?? [];
    let changed = false;
    const paths = new Map<string, string>();
    for (const e of events) if (e.kind === "tool_use" && e.tool && EDITS.has(e.tool) && e.tool_use_id && e.input?.file_path) paths.set(e.tool_use_id, e.input.file_path);
    const live = rec.status === "running" && (rec.stage === "script" || rec.stage === "codegen") && (!cg || cg.live) && !t.settled;
    const toRead = new Set<string>();
    for (; t.seen < events.length; t.seen++) {
      const e = events[t.seen];
      const raw = e.tool_use_id ? paths.get(e.tool_use_id) : undefined;
      if (!raw) continue;
      const { path, outside } = await this.rel(raw);
      if (e.kind === "tool_use") {
        if (!t.files.includes(path)) t.files.push(path);
        if (outside) {
          t.outside.add(path);
          t.fileError.set(path, OUTSIDE);
        }
        t.activeFile = path;
        changed = true;
      } else if (e.kind === "tool_result" && live && !e.is_error && !outside) toRead.add(path);
    }
    if (live) await this.readBases(t);
    for (const path of toRead) changed = (await this.readLive(t, path)) || changed;
    if (!cg) return changed;
    // the record has its commit once the code generation's end is written to it
    const final = !cg.live && (!!rec.commit || rec.status !== "running" || rec.stage !== "codegen");
    const at = rec.commit ?? "disk";
    if (final && t.settled !== at && t.files.length) {
      await this.readFinal(t, at);
      changed = true;
    }
    return changed;
  }

  /** A run of the user's own code (no agent): its claim file and prepare file, read from disk while it runs and at the
   *  run's commit once it has ended. */
  private async ownCode(t: RunTab): Promise<boolean> {
    const rec = t.rec!;
    let changed = false;
    for (const p of ownFiles(rec))
      if (!t.files.includes(p)) {
        t.files.push(p);
        changed = true;
      }
    t.activeFile ||= t.files[0];
    if (rec.status !== "running") {
      const at = rec.commit ?? "disk";
      if (t.settled !== at) {
        await this.readFinal(t, at);
        changed = true;
      }
    } else for (const p of t.files) if (!t.text.has(p) && !t.fileError.has(p)) changed = (await this.readLive(t, p)) || changed;
    return changed;
  }

  /** The first versions of a live run's files, before the agent edits them: the claim's file and the prepare file
   *  (written by the script stage, so read again while it lasts), and which files exist when the agent starts. */
  private async readBases(t: RunTab) {
    const rec = t.rec!;
    if (rec.stage === "codegen" && t.baseAtCodegen) return;
    for (const path of ownFiles(rec)) {
      if (t.files.includes(path)) continue; // the agent has touched it: too late to read its first version
      const text = await pkg.text(this.fileUrl(path)).catch((e) => (e instanceof ApiError && e.code === "not_found" ? "" : undefined));
      if (text === undefined) t.base.delete(path);
      else t.base.set(path, text);
    }
    if (rec.stage === "codegen") {
      const files = await pkg.get<{ path: string }[]>("/files").catch(() => undefined);
      if (files) t.existing = new Set(files.map((f) => f.path));
      t.baseAtCodegen = true;
    }
  }

  /** A package-relative path, or `outside` when it does not resolve inside the package (it is then never fetched). The
   *  agent may name files by their absolute path in the package folder. */
  private async rel(p: string): Promise<{ path: string; outside: boolean }> {
    let s = p.replace(/\\/g, "/");
    if (s.startsWith("/") || /^[A-Za-z]:\//.test(s)) {
      this.folder ??= await host.info().then((i) => i.folder.replace(/\\/g, "/").replace(/\/+$/, "")).catch(() => "");
      const f = this.folder;
      if (!f || !s.startsWith(f + "/")) return { path: p, outside: true };
      s = s.slice(f.length + 1);
    }
    const parts: string[] = [];
    for (const seg of s.split("/")) {
      if (!seg || seg === ".") continue;
      if (seg !== "..") parts.push(seg);
      else if (!parts.length) return { path: p, outside: true };
      else parts.pop();
    }
    return parts.length ? { path: parts.join("/"), outside: false } : { path: p, outside: true };
  }

  private fileUrl(path: string) {
    return `/files/${path.split("/").map(encodeURIComponent).join("/")}`;
  }

  private async readLive(t: RunTab, path: string): Promise<boolean> {
    try {
      const text = await pkg.text(this.fileUrl(path));
      // the previous version: the last one read, else the one from before the agent started (a new file: empty)
      const prev = t.text.get(path) ?? t.base.get(path) ?? (t.existing && !t.existing.has(path) ? "" : undefined);
      if (t.text.get(path) === text) return false;
      t.changed.set(path, prev === undefined ? new Set() : changedLines(prev, text));
      t.text.set(path, text);
      t.fileError.delete(path);
    } catch (e) {
      t.fileError.set(path, (e as Error).message);
    }
    return true;
  }

  /** The run's files at its commit, the lines it changed tinted (against the commit the agent started from). */
  private async readFinal(t: RunTab, at: string) {
    const before = t.codegen?.job?.result?.type === "codegen" ? t.codegen.job.result.commit_before : null;
    let disk = at === "disk";
    t.note = disk ? ((await this.noGit(t)) ? NO_GIT : NO_COMMIT) : "";
    for (const path of t.files) {
      if (t.outside.has(path)) continue;
      let text: string | undefined;
      try {
        if (!disk) {
          try {
            text = await pkg.text(this.fileUrl(path), { at });
          } catch (e) {
            if (!(e instanceof ApiError && e.code === "git_unavailable")) throw e;
            disk = true;
            t.note = NO_GIT;
          }
        }
        text ??= await pkg.text(this.fileUrl(path));
        t.fileError.delete(path);
      } catch (e) {
        t.fileError.set(path, e instanceof ApiError && e.code === "not_found" ? "This file is not in the run's commit (the agent may have removed it)." : (e as Error).message);
        t.text.delete(path);
        continue;
      }
      if (!disk && before && before !== at) {
        const old = await pkg.text(this.fileUrl(path), { at: before }).catch((e) => (e instanceof ApiError && e.code === "not_found" ? "" : undefined));
        if (old !== undefined) t.changed.set(path, old === "" ? changedLines("", text) : changedLines(old, text));
      } else if (t.text.get(path) !== text) t.changed.set(path, new Set());
      t.text.set(path, text);
    }
    t.settled = at;
  }

  /** A run without a commit: is that because the package has no git? The code generation says so (its git note);
   *  without it, asking for a file at a commit answers git_unavailable only in a package without git. */
  private async noGit(t: RunTab): Promise<boolean> {
    const r = t.codegen?.job?.result;
    if (r?.type === "codegen" && r.git_note) return true;
    const path = t.files.find((p) => !t.outside.has(p));
    if (!path) return false;
    return pkg.text(this.fileUrl(path), { at: "0".repeat(40) }).then(
      () => false,
      (e) => e instanceof ApiError && e.code === "git_unavailable",
    );
  }

  // ---------- drawing ----------

  draw() {
    this.keepScroll();
    const ids = this.st.openRuns;
    const t = this.active;
    const b = this.shownBatch();
    const locked = isActive(this.ctx.batch());
    const tabs = this.ordered(b).map((id) => this.tabHtml(this.tab(id), id === t?.id, b)).join("") + (b ? waitingTabHtml(b, (c) => this.claimText(c), this.waitOpen) : "");
    this.host.innerHTML = `<div class="rv">
      ${b ? batchBarHtml(b) : ""}
      <div class="rv-tabs" id="rv-tabs">${tabs}<button class="rv-tab rv-new" type="button" ${locked ? `disabled title="${esc(LOCKED)}"` : ""}>+ Run claims…</button></div>
      ${t ? this.runHtml(t) : this.emptyHtml()}</div>`;
    this.bind();
    this.restoreScroll();
    if (!ids.length && this.recent === undefined) this.refresh();
  }

  private claimText(id: string) {
    return this.ctx.claims().find((c) => c.id === id)?.text ?? "";
  }

  private dot(rec?: ClaimRun) {
    // a stopped or interrupted run is never shown failed
    const cls = !rec ? "d-q" : { running: "d-run", succeeded: "d-ok", failed: "d-bad", stopped: "d-stop", interrupted: "d-pause" }[rec.status];
    return `<span class="rv-dot ${cls}" title="${esc(rec?.status ?? "queued")}"></span>`;
  }

  /** A tab: the claim's ID and its dot; the tooltip is the claim's text (an interrupted run whose claim waits to start
   *  again says so). */
  private tabHtml(t: RunTab, on: boolean, b: ClaimBatch | undefined) {
    const rec = t.rec;
    const item = b?.claims.find((c) => c.runs.includes(t.id));
    const claim = rec?.claim ?? item?.claim;
    const label = claim ?? (t.error ? "Run not found" : "…");
    const paused = rec?.status === "interrupted" && item?.state === "waiting" && item.run === t.id;
    const title = paused ? "Paused: will restart" : claim ? this.claimText(claim) || claim : t.id;
    return `<div class="rv-tab ${on ? "on" : ""}" data-run="${esc(t.id)}" title="${esc(title)}">
      ${this.dot(rec)}<span class="rv-label">${esc(label)}</span><button class="rv-x" type="button" title="Hide this tab">×</button></div>`;
  }

  private emptyHtml() {
    const runs = this.recent;
    return `<div class="rv-empty"><p class="muted">No claim runs open. Start one with <b>+ Run claims…</b>${runs?.length ? ", or open an earlier run" : ""}.</p>
      ${runs === undefined ? `<p class="muted small">Loading the runs…</p>` : runs.length ? `<ul id="rv-runs-list" class="rv-list">${runs.slice(0, 30).map((r) => `<li>${this.runButton(r, "data-open-run")}</li>`).join("")}</ul>` : ""}</div>`;
  }

  private runButton(r: ClaimRun, attr: string, current = false) {
    return `<button type="button" class="link ${current ? "on" : ""}" ${attr}="${esc(r.id)}">${this.dot(r)} <b>${esc(r.claim)}</b> ${esc(when(r.created_at))} · ${esc(r.status)}${current ? " (shown)" : ""}</button>`;
  }

  private stagesHtml(rec: ClaimRun) {
    const cur = STAGE_INDEX[rec.stage];
    return STAGES.map(([, label], i) => {
      let cls = "";
      let mark = "";
      if (i === 3) {
        if (rec.reported_at) (cls = "done"), (mark = "✓ ");
      } else if (i === 1 && skipped(rec)) return `<span class="stg skip" title="Skipped: this run used your own code">${label} · skipped</span>`;
      else if (i < cur || (rec.status === "succeeded" && i <= 2)) (cls = "done"), (mark = "✓ ");
      else if (i === cur) {
        if (rec.status === "running") (cls = "now"), (mark = "● ");
        else if (rec.status === "failed") (cls = "fail"), (mark = "✗ ");
        else cls = "halt"; // stopped or interrupted: never shown failed
      }
      return `<span class="stg ${cls}">${mark}${label}</span>`;
    }).join("");
  }

  private runHtml(t: RunTab) {
    const rec = t.rec;
    if (!rec) return `<div class="rv-head">${t.error ? `<span class="warn">Couldn't load the run ${esc(t.id)}: ${esc(t.error)}</span>` : `<span class="muted">Loading…</span>`}</div>`;
    const live = rec.status === "running";
    const text = this.claimText(rec.claim);
    const earlier = t.earlier;
    return `<div class="rv-head">
        <b>${esc(rec.claim)}</b>${text ? `<span class="rv-claim">“${esc(trunc(text, 160))}”</span>` : ""}
        <details id="rv-earlier" class="rv-menu" ${this.menuOpen ? "open" : ""}><summary>Earlier runs</summary>
          <div class="rv-menu-body">${earlier === undefined ? `<p class="muted small">Loading…</p>` : `<ul class="rv-list">${earlier.map((r) => `<li>${this.runButton(r, "data-earlier", r.id === rec.id)}</li>`).join("")}</ul>`}</div></details>
        <span class="spacer"></span>
        ${live && !isActive(this.ctx.batch()) ? `<button type="button" id="rv-stop">Stop this claim</button>` : ""}
        <div class="rv-stages">${this.stagesHtml(rec)}</div>
      </div>
      ${rec.error ? `<div class="rv-error ${rec.status === "failed" ? "" : "halt"}">${esc(rec.status)}: ${esc(rec.error)}</div>` : ""}
      <div class="rv-body">${this.agentPaneHtml(t)}${this.codePaneHtml(t)}</div>
      ${this.resultsHtml(t)}`;
  }

  /** A finished run: this claim's values against the paper. */
  private resultsHtml(t: RunTab) {
    if (t.rec!.stage !== "done") return "";
    const newer = this.newer(t);
    if (newer)
      return `<div class="card rv-results"><div class="card-head"><h3>Results against the paper</h3></div>
        <p class="hint">This claim has run again since, so its results against the paper are shown on its latest run. <button type="button" class="link" id="rv-latest" data-run="${esc(newer.id)}">Open the latest run</button></p></div>`;
    const r = t.results;
    if (!r) return "";
    return `<div class="card rv-results" id="rv-compare"><div class="card-head"><h3>Results against the paper</h3></div>
      ${r.error ? `<p class="hint">${esc(r.error)}</p>` : r.cmp ? comparisonHtml(r.cmp, r.originals, r.only) : ""}</div>`;
  }

  private agentPaneHtml(t: RunTab) {
    const events = t.codegen?.events ?? [];
    const results = new Map<string, JobEvent>();
    for (const e of events) if (e.kind === "tool_result" && e.tool_use_id) results.set(e.tool_use_id, e);
    const items: string[] = [];
    const bash: string[] = [];
    for (const e of events) {
      if (e.kind === "text") items.push(`<div class="rv-msg">${esc(e.text)}</div>`);
      else if (e.kind === "tool_use") {
        const res = e.tool_use_id ? results.get(e.tool_use_id) : undefined;
        const what = e.input?.file_path ?? e.input?.command ?? e.input?.path ?? e.input?.pattern ?? e.input?.url ?? e.input?.description ?? e.text;
        const key = e.tool_use_id ?? `seq${e.seq}`;
        const state = !res ? "pending" : res.is_error ? "err" : "ok";
        const open = this.openTools.has(key);
        // a result (up to 64 KB) is drawn only while its call is open: a long session's closed calls cost a summary line
        items.push(`<details class="rv-tool ${state}" data-tool="${esc(key)}" ${open ? "open" : ""}>
          <summary><span class="t">${esc(e.tool ?? "tool")}</span> ${esc(trunc(what ?? "", 300))}</summary>
          ${!open ? "" : res ? `<pre>${esc(res.text)}</pre>` : `<p class="muted small">${t.codegen?.live ? "Running…" : "No result."}</p>`}</details>`);
        if (e.tool === "Bash")
          bash.push(`<div class="rv-cmd">$ ${esc(e.input?.command ?? e.text)}</div>${res ? `<div class="${res.is_error ? "rv-term-err" : ""}">${esc(res.text)}</div>` : ""}`);
      } else if (e.kind === "result") items.push(`<div class="rv-msg rv-final ${e.is_error ? "err" : ""}">${e.is_error ? "✗" : "✓"} ${esc(e.text)}</div>`);
      else if (e.kind === "log") items.push(`<div class="rv-log">${esc(e.text)}</div>`);
    }
    const job = t.codegen?.job;
    const head = !t.codegen ? "" : job ? ` <span class="muted">· ${esc(job.status)}${job.exit_code != null ? `, exit ${job.exit_code}` : ""}</span>` : "";
    const empty = !t.codegen
      ? t.rec!.stage === "script" && t.rec!.status === "running"
        ? "Writing the script files…"
        : skipped(t.rec!)
          ? "The coding agent was skipped: this run used your own code."
          : "The coding agent did not start."
      : "Waiting for the agent…";
    return `<div class="rv-pane">
      <div class="rv-pane-title">Coding agent${head}</div>
      <div class="rv-top" id="rv-agent" data-scroll="agent" data-follow="1">${items.join("") || `<p class="muted small">${empty}</p>`}</div>
      ${bash.length ? `<div class="rv-term" id="rv-agent-term" data-scroll="agent-term" data-follow="1"><div class="rv-term-title">Terminal · the agent's commands</div>${bash.join("")}</div>` : ""}
    </div>`;
  }

  private codePaneHtml(t: RunTab) {
    const path = t.files.includes(t.activeFile) ? t.activeFile : t.files.at(-1) ?? "";
    const ftabs = t.files.map((p) => `<button type="button" class="rv-ftab ${p === path ? "on" : ""}" data-path="${esc(p)}">${esc(p)}</button>`).join("");
    let body: string;
    if (!path) body = `<p class="muted small pad">${t.codegen && !t.codegen.live ? "The agent edited no files." : "The agent has not written a file yet."}</p>`;
    else if (t.fileError.has(path)) body = `<p class="warn small pad">${esc(t.fileError.get(path))}</p>`;
    else if (!t.text.has(path)) body = `<p class="muted small pad">Loading…</p>`;
    else {
      const text = t.text.get(path)!;
      const lines = text.split("\n");
      if (lines.length > 1 && lines.at(-1) === "") lines.pop();
      const chg = t.changed.get(path) ?? new Set<number>();
      body = `<pre class="code-view rv-code" id="rv-code">${lines.map((l, i) => `<span class="ln${chg.has(i) ? " chg" : ""}" data-n="${i + 1}">${esc(l)}</span>`).join("")}</pre>`;
    }
    const run = t.run;
    let term = "";
    if (t.rec!.run_job) {
      const logs = (run?.events ?? []).filter((e) => e.kind === "log").map((e) => `<div>${esc(e.text)}</div>`).join("");
      const j = run?.job;
      const end = j && j.status !== "running" ? `<div class="${j.status === "succeeded" ? "rv-term-ok" : "rv-term-err"}">${esc(j.status)}${j.exit_code != null ? ` · exit ${j.exit_code}` : ""}${j.error ? ` · ${esc(j.error)}` : ""}</div>` : "";
      term = `<div class="rv-term" id="rv-pipe-term" data-scroll="pipe-term" data-follow="1"><div class="rv-term-title">Terminal · the claim's pipeline run</div>${logs || (j?.status === "running" || !j ? `<div class="rv-term-mut">Starting…</div>` : "")}${end}</div>`;
    }
    return `<div class="rv-pane">
      <div class="rv-pane-title">Code</div>
      ${ftabs ? `<div class="rv-ftabs" id="rv-ftabs">${ftabs}</div>` : ""}
      ${t.note && path ? `<p class="rv-note">${esc(t.note)}</p>` : ""}
      <div class="rv-top" data-scroll="code:${esc(path)}">${body}</div>
      ${term}
    </div>`;
  }

  private bind() {
    const h = this.host;
    h.querySelector("#rv-tabs")!.addEventListener("click", (e) => {
      const el = e.target as HTMLElement;
      if (el.closest(".rv-new")) return this.ctx.launch([]);
      const tab = el.closest<HTMLElement>(".rv-tab[data-run]");
      if (!tab) return;
      if (el.closest(".rv-x")) return this.hide(tab.dataset.run!);
      if (tab.dataset.run !== this.st.activeRun) this.activate(tab.dataset.run!);
    });
    h.querySelector("#rv-runs-list")?.addEventListener("click", (e) => {
      const b = (e.target as HTMLElement).closest<HTMLElement>("[data-open-run]");
      if (b) this.open(b.dataset.openRun!);
    });
    const menu = h.querySelector<HTMLDetailsElement>("#rv-earlier");
    menu?.addEventListener("toggle", () => {
      // drawing the menu open fires a toggle too: only the user's own toggles count
      if (menu.open === this.menuOpen) return;
      this.menuOpen = menu.open;
      const t = this.active;
      if (menu.open && t) this.loadEarlier(t).then((c) => c && this.draw());
    });
    menu?.addEventListener("click", (e) => {
      const b = (e.target as HTMLElement).closest<HTMLElement>("[data-earlier]");
      if (!b) return;
      if (b.dataset.earlier === this.st.activeRun) {
        this.menuOpen = false;
        return this.draw();
      }
      this.switchTo(b.dataset.earlier!);
    });
    h.querySelector("#rv-ftabs")?.addEventListener("click", (e) => {
      const b = (e.target as HTMLElement).closest<HTMLElement>("[data-path]");
      const t = this.active;
      if (b && t) {
        t.activeFile = b.dataset.path!;
        this.draw();
      }
    });
    h.querySelectorAll<HTMLDetailsElement>("details[data-tool]").forEach((d) =>
      d.addEventListener("toggle", () => {
        const key = d.dataset.tool!;
        // drawing a call open fires a toggle too: only the user's own toggles count
        if (d.open === this.openTools.has(key)) return;
        if (d.open) {
          this.openTools.add(key);
          this.draw(); // its result is drawn now
        } else this.openTools.delete(key);
      }),
    );
    h.querySelector<HTMLElement>("#rv-latest")?.addEventListener("click", (e) => this.switchTo((e.currentTarget as HTMLElement).dataset.run!));
    const cmp = h.querySelector<HTMLElement>("#rv-compare");
    if (cmp) bindComparison(cmp, this.ctx.wizard);
    const id = this.st.activeRun;
    h.querySelector("#rv-stop")?.addEventListener("click", () => this.stopRun(id).catch((e) => showError("Stopping the claim", e)));
    this.bindBatch();
  }

  /** The batch bar's buttons, and the waiting tab's menu. */
  private bindBatch() {
    const b = this.shownBatch();
    if (!b) return;
    // after an action: the batch read again (an ended one reloads the whole step), then drawn
    const after = async () => {
      if (await this.ctx.wizard.followBatch()) this.draw();
    };
    this.host.querySelector("#rv-batch")?.addEventListener("click", (e) => {
      const btn = (e.target as HTMLElement).closest<HTMLButtonElement>("[data-batch-act]");
      if (!btn) return;
      const act = btn.dataset.batchAct!;
      if (act === "close") {
        this.seen.delete(b.id);
        return this.draw();
      }
      btn.disabled = true;
      void batchAction(b, act, after);
    });
    const wait = this.host.querySelector<HTMLDetailsElement>("#rv-waiting");
    // the tab row scrolls sideways, which would clip the menu: it is placed on the page, under its tab
    const place = () => {
      const menu = wait?.querySelector<HTMLElement>(".rv-menu-body");
      if (!wait?.open || !menu) return;
      const r = wait.getBoundingClientRect();
      Object.assign(menu.style, { position: "fixed", top: `${r.bottom}px`, left: `${Math.max(8, Math.min(r.left, window.innerWidth - 400))}px` });
    };
    place();
    wait?.addEventListener("toggle", () => {
      this.waitOpen = wait.open;
      place();
    });
    wait?.addEventListener("click", (e) => {
      const btn = (e.target as HTMLElement).closest<HTMLButtonElement>("[data-take]");
      if (!btn) return;
      btn.disabled = true;
      void batchAction(b, "take", after, btn.dataset.take);
    });
  }

  /** Scroll positions survive a redraw; a log or the agent's messages follow their end unless scrolled up. */
  private keepScroll() {
    const run = this.drawnRun;
    this.host.querySelectorAll<HTMLElement>("[data-scroll]").forEach((el) => this.scroll.set(`${run}|${el.dataset.scroll}`, { top: el.scrollTop, end: nearEnd(el) }));
  }

  private restoreScroll() {
    const run = (this.drawnRun = this.active?.id ?? "");
    this.host.querySelectorAll<HTMLElement>("[data-scroll]").forEach((el) => {
      const k = this.scroll.get(`${run}|${el.dataset.scroll}`);
      const follow = !!el.dataset.follow;
      el.scrollTop = k ? (follow && k.end ? el.scrollHeight : k.top) : follow ? el.scrollHeight : 0;
    });
  }
}
