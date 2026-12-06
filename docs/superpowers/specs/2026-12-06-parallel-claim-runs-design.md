# Parallel claim runs (Phase 2 of the claim run view)

Phase 1 (`2026-12-01-claim-run-view-design.md`) shipped the per-claim run view: a launcher picks claims, a queue in
the window runs them **one after another**, and each claim run gets a tab with the agent and code panels. This design
adds running claims **in parallel**, and moves the queue for both modes into the backend.

## Intent

Getting through papers with many claims (10–20) faster. A user picks the claims, chooses *In parallel*, and walks
away; several coding agents work at once, each claim in its own tab, results flowing back into the claims view as each
claim finishes.

## Goals

- *In parallel* in the launcher, with **how many at once** chosen there: 1–8, **default 3**. Claims past that number
  wait and start as slots free.
- A batch keeps going without the window: closing or reloading the window strands nothing.
- When the coding agent hits the **usage limit**, the batch **pauses and resumes on its own** at the reset time.
- Tabs as in mockup option B (below).

## Non-goals

- Running claims across packages, or more than one batch per package at a time.
- Surviving an app quit: the backend runs inside the app, so quitting stops every job. The batch is picked up again
  the next time the app opens (see Restart).
- Changing what a claim run does (script, coding agent, run) or the run view's panels.
- Aesthetic revision of the run view (still pending from Phase 1).

## Anti-goals (a failure even if it works)

- **A parallel batch that needs babysitting**: claims that silently never start, a usage limit that ends claims red,
  or a closed window that stops the fan-out.
- **Red tabs that aren't real failures**: a claim stopped by the usage limit, by Pause or by Stop is never shown as
  failed.
- **Parallel runs corrupting the package**: two claims' changes interleaving in git history, in `outputs/`, or in
  `results.json`.
- **Barely faster than one after another** because of serial steps that didn't need to be serial.

## Decisions (made with the user)

1. **Why: speed** on papers with many claims.
2. **Concurrency:** chosen in the launcher, 1–8, default 3.
3. **Usage limit:** pause the whole batch, put the affected claims back in line, resume on its own at the reset
   time. The batch bar shows "Paused: usage limit — resumes at <time>" with **Resume now** and **Stop**.
4. **Tabs (mockup B):** tabs only for claims that have started (running first, then finished); waiting claims fold
   into one "<n> waiting ▾" tab whose menu lists them in order and can take one out of the batch. A **batch bar**
   above the tabs shows "Running <n> claims · <k> at a time · <done> done · <running> running · <waiting> waiting", a
   progress bar, and **Pause** / **Stop**.
5. **Tab labels: the claim ID only** (with the status dot), in both modes; the full claim text is the tab's tooltip
   and is in the header under the tabs. (Phase 1's `ID · first 40 characters` label changes to match.)
6. **Isolation: a git worktree per parallel claim** (Phase 1's approach A; see Approaches).
7. **The backend runs the batch** (approach 1 below), for both modes: one after another is a batch with 1 at a
   time, and Phase 1's queue in the window is removed.

8. **Edits are locked while a batch is active** (running or paused): changing claims, ticks, targets, compare
   settings, the script or its language, and starting any job outside the batch are refused by the backend
   (`batch_running`) and disabled in the window with "A batch is running — pause or stop it to edit". Reading,
   browsing and the run view stay open. Every claim in a batch is graded against the same setup. (Paused counts as
   active: a usage-limit pause resumes on its own, so it must find the setup unchanged. Stop ends the lock.)

Already settled in Phase 1 and kept: if `prepare.py` (or `prepare.R`) still has TODO markers, one claim runs first to
implement it, then the rest fan out; parallel mode needs git, and without it the launcher offers one after another
only (*In parallel* disabled with a note).

## Approaches

### Isolation (decided in Phase 1)

- **A. Git worktree per parallel claim (chosen).** Each claim's agent and claim-scoped run work in their own checkout
  at the package's current commit. Its claim file comes back and is committed. Merges can't conflict: the agent's
  rule forbids editing any file but its own claim file.
- B. Plain folder copy: rebuilds by hand what git gives; the per-claim record is a git commit anyway.
- C. All agents in one folder, the lock relaxed: concurrent agents' `commit_before`/`commit_after` interleave, and
  pipeline runs collide in `outputs/`. Rejected.

### Where the batch is managed

- **1. The backend runs the batch (chosen).** A stored batch record and a scheduler in the backend start claim runs,
  apply finished ones to the package, pause on the usage limit and resume. The window only displays. Both modes use
  it. Most backend work; the only option under which "walk away" holds.
- 2. The window runs it, as in Phase 1, with the backend only learning to run a job in a worktree. Less backend work,
  but pause/resume and the fan-out stop when the window closes, and serial and parallel queue logic sit side by side.
  Rejected for the anti-goal "needs babysitting".

## How it works

### The batch

A **batch** is a stored backend record, one active per package (`jobs/claim-batches/<id>.json`, next to Phase 1's
claim-run records):

- the claims in order, each with its state: *waiting*, *running* (with its claim-run id), *done* (with the claim
  run's outcome), *removed*;
- `concurrency` (1–8), the launcher's settings (script language, compare settings, "Skip the coding agent", agent
  instructions), and `mode` (`serial` | `parallel`);
- `status`: *running*, *paused* (with `reason`: `usage_limit` | `user`, and `resume_at` when known), *stopping*,
  *stopped*, *done*.

API (under `/v1/packages/{id}`): create a batch (launcher), read the active batch and recent ones, **pause**,
**resume** (also "Resume now"), **stop**, **remove a waiting claim**. Creating a batch while one is active is refused
(`batch_running`).

### The scheduler

A backend thread per active batch (or one loop over all), driven by job finish hooks plus a timer for `resume_at`:

1. **Prepare first.** If the shared preparation file has actionable TODO markers, start only the first claim (in the
   package itself, as in Phase 1) and wait for it; then fan out. If that claim fails, the batch pauses with reason
   `prepare_failed` and the tab says why (fanning out would only repeat the failure).
2. **Fan out.** While fewer than `concurrency` claims run and some wait, start the next waiting claim:
   - `serial` mode, or `concurrency` 1: in the package itself, exactly as Phase 1 runs a claim.
   - `parallel` with `concurrency` > 1: in a **worktree** (below).
3. **A claim finishes** → apply it (below), mark it done with its outcome, start the next.
4. **All done** → rebuild the report once (as Phase 1 does at the end of a queue), batch *done*.

Pause stops starting new claims; running claims finish (user pause) or are stopped and put back in line (usage
limit). Stop stops running claims (they end *stopped*, not failed) and leaves waiting ones unstarted.

### Worktrees

- Created at `jobs/worktrees/<claim-run-id>` (`jobs/` is already git-ignored) from the package's HEAD, detached, and
  removed after the claim is applied.
- **`inputs/` is tracked in git** (Phase 1), so a plain `git worktree add` would copy every input file into every
  worktree. Instead the worktree leaves `inputs/` out of its checkout (sparse or no-checkout of that path) and gets a
  **symlink** to the package's `inputs/`; the worktree's own commits must never record `inputs/` as changed (the
  symlink is excluded from them). The mechanism is the builder's; the requirements are: no copy of the inputs, and no
  `inputs/` change in any commit.
- The claim's codegen job and its claim-scoped run job run with the worktree as their folder; Phase 1's commits
  (`commit_before`/`commit_after`) happen in the worktree.
- **The one-job rule becomes one job per working copy**: the package itself and each worktree each run at most one
  job. Jobs stay listed under the package (the run view and claim-run records don't change shape); each job records
  which working copy it ran in.

### Applying a finished claim to the package

Under a per-package lock, so finishes never interleave:

1. Copy the claim's file (and the preparation file when this claim implemented it) from the worktree into the
   package.
2. Merge the claim's rows from the worktree's `outputs/results.json` into the package's (Phase 1's merge rules: only
   that claim's targets; incomplete or failed → none of its rows). Copy the claim's other new outputs it produced, if
   any, by the same rule.
3. Redo the package's bookkeeping **in the package**, not by copying it: `files.sync` (registers new outputs),
   `mark_revised` for the claim when its codegen succeeded, `claims.json` → `ran[claim]` (Phase 1's `record_run`).
4. Commit **only those paths** (the claim file, the preparation file if applied, `outputs/`, the manifest,
   `claims.json`), never `git add -A`, so nothing else in the package is swept into the claim's commit: "Claim C3
   (claim run <id>)". The claim run record's `commit` is this commit, so "show the files as they were when the claim
   ran" keeps working.
5. Remove the worktree.

**Changes outside the allowed set.** Before applying, the worktree's changes are compared with the allowed set (its
claim file; the preparation file only on the prepare run; `outputs/`). A change anywhere else (the agent broke its
rule, e.g. edited `prepare.py` after it was done or added a helper module) **fails the claim** with "changed files
outside its claim: <paths>", and nothing of it is applied — a claim must never be graded on code that doesn't reach
the package.

A claim that fails is applied the same way minus the rows (its file is kept, as Phase 1 keeps a failed claim's file).
A claim **stopped** (Stop) or **interrupted** (usage limit, restart) is not applied at all: its worktree is discarded.

**A claim interrupted in the package itself** (serial mode, concurrency 1, or the prepare claim): "start over" first
restores the claim file (and the preparation file on the prepare run) to their state at the run's `commit_before`,
so serial and parallel claims behave the same. Without git there is nothing to restore from, and the partial file is
kept (the restarted agent revises it).

### The usage limit

- Detected from the coding agent's output: the agent ends with a usage-limit error and, when it says so, the reset
  time. **To verify first** (before building on it): what Claude Code's stream-json prints when the limit is hit,
  whether the reset time is machine-readable, and its exit code. If the reset time can't be read, the batch pauses
  with no `resume_at` and the bar shows **Resume** instead of a time.
- On detection: the batch pauses (`usage_limit`), every running claim's agent is stopped, those claims go back to
  *waiting* at the front of the line (their claim-run records end `interrupted`, not failed, and their tabs show
  "Paused: will restart"), and their worktrees are discarded. At `resume_at` (or **Resume now**) the scheduler
  starts them again from the beginning.
- The limit could also be hit by a configured agent profile other than Claude Code; detection is per profile, and a
  profile without it behaves as today (the claim fails).

### Restart

On backend start, an active batch's record is reconciled: claim runs whose jobs no longer exist end `interrupted`
(Phase 1's rule) and go back in line, leftover worktrees are removed (`git worktree prune`), and the batch comes back
**paused** (reason `restart`) — so reopening the app shows where it stopped and one click resumes it, rather than
agents starting unasked.

## The window

- **Launcher:** *In parallel* enabled (disabled without git, with a note), a "How many at once" number (1–8, default
  3) shown only for *In parallel*. Starting creates the batch and opens the run view.
- **Run view:** the batch bar above the tabs when a batch is active or just ended; tabs per decision 4 and 5; the
  "<n> waiting ▾" tab replaces Phase 1's queued tabs. A paused batch shows the paused bar (mockup, bottom).
- The window polls the batch (as the run view polls today) and opens a tab for each claim run the batch starts.
- **Phase 1's queue in the window (`runqueue.ts`) is removed**; one-after-another launches create a serial batch.
  The "Files were edited" question and the script-language switch stay in the launcher, before the batch is created.

## Constraints

- Python and R runners only (Phase 1).
- Git is required for parallel mode; serial mode keeps working without git (as Phase 1 does today).
- Backend: FastAPI + pydantic schemas exported via `reprocrowd-schemas export` (drift test); frontend: plain-DOM
  TypeScript; e2e: Electron + Playwright.
- Phase 1's claim-run record, run view and `?at=` file reads keep their shapes.

## Calls I made (the user can override)

- **Worktrees live in `jobs/worktrees/`** inside the package (already git-ignored), so they're found and cleaned with
  the package rather than scattered in a temp folder.
- **Serial mode runs in the package itself**, not in a worktree, so it keeps working without git, as today.
- **A restarted app brings the batch back paused**, not running, so agents never start without the user seeing it.
- **Usage-limit restarts start the claim over**, discarding the interrupted agent's partial work: resuming an agent
  session mid-claim is fragile and the claim's own record stays clean.
- **A user Pause lets running claims finish**; only Stop and the usage limit stop them mid-run.
- **The preparation claim failing pauses the batch** rather than fanning out claims that would all fail the same way.
- **One active batch per package**; a second launch while one runs is refused with a note pointing at the run view.
- **Phase 1's tab label changes to the ID only**, so both modes look alike.
- **Worktrees don't copy `inputs/`** (tracked in git): they link to the package's instead.
- **A worktree that changed files outside its claim fails the claim**, rather than silently dropping those changes
  or copying them back.
- **Bookkeeping is redone in the package** (outputs registered, claim marked revised, `ran` recorded) and a claim's
  commit names only its own paths.
- **Stopped or interrupted claims leave nothing behind**: a worktree is discarded; in the package itself, the claim
  file is restored from the run's `commit_before` before starting over (kept as-is without git).

## Left to the builder

- Scheduler mechanics (one thread per batch or one loop; locking granularity beyond "applying is serialized").
- Exact API paths, problem codes, and record field names.
- How a job records its working copy, and how `ensure_idle` keys on it.
- The usage-limit parser, after verifying the agent's real output.
- Updating `test/e2e.mjs` (a parallel batch of at least 3 claims with concurrency 2; a usage-limit pause using a fake
  agent profile that prints the limit message).
