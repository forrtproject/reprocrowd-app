# Claim run view — Phase 1

Date: 2026-12-01 · Branch: `claude/claims-analysis-plan-ui-e36d3f` (builds on the claims Reader merge)

## Intent

Everything after the Claims step is still four whole-package wizard screens — Script, Code, Run, Report — while the
real way to reproduce a paper is already per claim: the Claims Review pane has **Run this claim**, which drives all four
stages invisibly (`runClaim()` in `src/renderer/repro/claimrun.ts`) and fills the claim's verdict back in. While it
runs you see a one-line status and, on failure, a dialog. You cannot watch the agent, see the code it writes, or see
what ran.

The goal: **you pick claims in the Claims view, and you watch each one being reproduced** — the coding agent's
messages and tool calls on one side, the code it writes on the other, a terminal under each when something runs —
and the result lands back in the Claims view. A finished run stays reachable as the record of how that claim was
reproduced.

This is Phase 1 of two. Phase 2 (below, out of scope here) adds running claims **in parallel**.

## Goals

- A **run view** with one Chrome-style tab per claim run (live or finished).
- Inside a tab, two panels side by side:
  - **Coding agent:** the agent's messages and tool calls as they stream.
  - **Code:** the files this run touched, with a file tab each, the content refreshed as the agent edits it and the
    lines it just wrote tinted.
- A **terminal** in the bottom half of a panel, appearing when something first runs there: under the agent, its own
  shell commands (Bash tool calls) and their output; under the code, the pipeline run for this claim.
- A **stage strip** per tab: Script → Coding agent → Run → Report.
- A **"Run claims" launcher**: choose claims, choose *one after another* (Phase 1) or *in parallel* (Phase 2), and
  the settings the Script and Code screens hold today.
- A finished run is **reachable later**, showing the files **as they were when that claim ran**, not as they are now.
- The per-claim path becomes **the only way** to generate and run code.

## Non-goals (Phase 1)

- Running claims in parallel. The launcher shows the choice; *In parallel* is disabled with a note until Phase 2.
- The Report step: it stays as it is, the last step. It is package-wide and is the next phase of this UI work.
- Keystroke-level live code. The code panel refreshes per agent edit (each `Write`/`Edit` tool call), not per
  character.
- Aesthetic polish. The mockups (below) fix the layout; the look will be revised after Phase 1.

## Anti-goals (a failure even if it works)

- The record of a finished claim showing **today's** files instead of the ones that ran.
- A terminal that hides the end of a long traceback — the moment this screen earns its keep is a failed run.
- A claim-scoped run that silently drops other claims' results from the report.
- Losing the package's consistency when the window closes mid-run (today's guarantee: each stage is a backend job, so
  a closed window leaves the package consistent and the claim shows its real state on reopening).

## The layout (agreed with mockups)

The mockups are in `.superpowers/brainstorm/23877-1796178871/content/` (`run-view.html`, `run-launcher.html`).

```
 [● C1 · The effect was significant ×] [● C2 · Both outcomes… ×] [● C4 · Reproduced ×] [+ Run claims…]
 C1 “The effect was significant.”                      ✓ Script  ● Coding agent  Run  Report
 ┌ Coding agent ─────────────────────┬ Code ─────────────────────────────────────────┐
 │ I'll start with prepare.py…       │  prepare.py │ claims/C1.py ●                  │
 │ [Read] inputs/data/study1.csv     │  # C1 — The effect was significant.             │
 │ [Edit] prepare.py                 │  a = df[df.group == "A"].outcome   ← tinted     │
 │ [Bash] python3 -c "…"             │  t, p = stats.ttest_ind(a, b)                   │
 ├ Terminal (agent's commands) ──────┼ Terminal (pipeline run) ───────────────────────┤
 │ $ python3 -c "…"  (40, 6)  exit 0 │  appears at the Run stage                       │
 └───────────────────────────────────┴─────────────────────────────────────────────────┘
```

Tab dot: amber running, green done, grey queued.

## Decisions taken with the user

1. **Both run modes**, the user choosing per launch: *one after another* and *in parallel* (tabs for each). Phase 1
   builds one-after-another; Phase 2 builds parallel.
2. **Parallel isolation (Phase 2): approach A**, a git worktree per parallel claim (see Approaches).
3. **Records show files as they were when the claim ran**, not current files.
4. **The per-claim path is the only way for now.** The Script, Code and Run wizard steps are removed.
5. **Terminals appear on demand**, when something first runs in that panel (the user's original wording).
6. Layout and launcher as in the mockups; aesthetics to be revised later.

## Approaches considered (for parallel isolation)

- **A. Git worktree per parallel claim (chosen).** Each claim gets its own checkout of the package at the current
  commit, with `inputs/` symlinked rather than checked out. The agent and that claim's pipeline run there; its claim
  file (plus `prepare.py` if this run implemented it) is copied back and committed. Merges cannot conflict: the agent's
  rule forbids editing any file but its own. Costs: parallel mode needs git; worktrees need cleanup after a crash; most
  backend work.
- **B. Plain folder copy per claim.** No git dependency, but the per-claim record *is* a git commit, so this would
  rebuild by hand what git already gives.
- **C. All agents in one folder, the one-job lock relaxed.** Rejected: agent runs bracket themselves with git commits
  (`commit_before`/`commit_after`), so concurrent runs interleave into each other's history and break decision 3;
  concurrent pipeline runs collide in `outputs/`. `jobs.py`'s own docstring rules it out.

Delivery in two phases (chosen): Phase 1 works entirely under today's one-job-per-package rule and is usable alone.

## How the pieces fit today (constraints)

- **One job per package** (`backend/src/reprocrowd/jobs.py`): a second job is refused with `job_running`. Phase 1
  respects it; the one-after-another queue runs jobs strictly in sequence.
- **Claim files** (`templates/<lang>/template.toml`, `[claims]`): `analysis.py` is a generated runner (never
  agent-edited), `prepare.py` is shared, `claims/<id>.py` is one per claim. `claims.claim_files(pkg, id)` finds a
  claim's files by tag.
- **When the agent touches `prepare.py`** (`scripts.agent_prompt`): only while it still has `TODO(LLM):` markers — so
  on the first claim run, and again only if the preparation steps change and the file was not hand-edited.
- **Job events** (`events.py`): the codegen job's stdout (Claude Code `stream-json`) becomes `start`/`text`/
  `tool_use`/`tool_result`/`result` events; `_tool_summary` keeps only a one-line summary of a tool call (the path
  or command) and discards its input; `tool_result` text is cut at `TOOL_RESULT_MAX = 2000` characters. Run jobs
  produce one `log` event per stdout line.
- **Git** (`gitrepo.py`): optional; when present, every job is bracketed by commits, and codegen records
  `commit_before`/`commit_after` and `changed_files` in its result. `inputs/` is committed (not ignored).
- **The run job runs every implemented ticked claim** and rewrites `outputs/results.json` with only the claims it ran
  (`templates/*/claims_runner.*.j2`).
- **Claim statuses** (`claims.statuses`) survive a run that omits a claim: a current claim's result is the live
  comparison, falling back to its stored per-run snapshot (`claims.json` → `ran[claim].result`). **The report does
  not**: it reads `results.json` directly.
- **Settings the removed screens hold** and every claim run reads: the script language (Script screen, falls back to
  Python), the coding agent's profile / "let it run the analysis" / extra instructions (Code screen), and rounding /
  tolerance (Run screen — every claim's verdict is computed with them).

## Design

### Backend

1. **Claim-scoped run.** `POST …/jobs {type: "run", claim: "C1"}` runs `prepare.py` and that one claim only. The run
   job records `request.claims = ["C1"]` (so `statuses` marks only it running) and `record_run` records only it.
2. **`results.json` is merged, not overwritten, by a claim-scoped run**: the runner replaces the entries of that
   claim's targets and keeps the rest. This keeps the report (which reads `results.json`) complete. An unscoped run
   keeps today's behaviour.
3. **Richer tool events.** `JobEvent` gains, for `tool_use`: the tool-use id and a structured input carrying at least
   the file path (`Write`, `Edit`, `MultiEdit`, `Read`) or the command (`Bash`); for `tool_result`: the tool-use id
   it answers. The `tool_result` cap rises so a full traceback fits, with an explicit truncation marker when it is
   still exceeded. The existing `text` summary stays, so the CLI and current consumers are unaffected.
4. **Files at a commit.** `GET …/files/{path}?at=<commit>` serves a file as it was at that commit (`git show`). Without
   git, or for an unknown commit, it is refused with a problem the UI can explain.

The codegen job already records `commit_after` and `changed_files`; the claim-scoped run job records its
`commit_after` likewise. Together these locate a finished run's files.

### Frontend

1. **Wizard:** Script, Code and Run steps removed. Steps: Paper, Inputs, Claims, Report. Every user-facing "step N"
   string renumbered (including the Report step's "as set in step 6" hint, now pointing at the Claims view). For
   packages without claims the old screens stay reachable behind a link (see "Decided after review").
2. **Run view:** a new view in the Claims step, with the tab strip, the stage strip and the two panels.
   - The **agent panel** renders `text` and `tool_use` events as they stream (pairing each call with its result by
     tool-use id). Its terminal shows each `Bash` call's command and output.
   - The **code panel** shows a file tab for each file the run's tool calls touched. While live, it fetches a file
     from disk after each tool result for an edit of it, and tints lines that changed since its previous version. For
     a finished run, it fetches each file at the run's commit (`?at=`).
   - The **pipeline terminal** shows the claim-scoped run job's `log` events.
3. **Launcher ("Run claims"):** the claims (ticked, testable ones selectable, each with its current state); run mode
   (*In parallel* disabled in Phase 1 with a note); script language, Python or R (shown; changing it after the first
   run warns that every claim's code is rewritten); coding agent profile, "let it run the analysis", extra
   instructions; a "Preview the agent's instructions" link; and, as a secondary action, "Use your own editor" for the
   selected claim.
4. **One-after-another:** for each claim in order: write the script files, run code generation for that claim, run
   the claim-scoped pipeline. The report is regenerated **once at the end**, not per claim. Each claim gets a tab,
   grey until its turn.
5. **Comparison settings** (rounding, tolerance) move to the Claims view, next to the results they grade.
6. **Entry points:** the launcher opens from the run view's **+** tab and from the Claims view (Review's existing
   **Run this claim** opens it with that claim pre-ticked). Opening a claim whose run has finished opens its tab.

### Stays reachable

A tab for a finished run is rebuilt from stored data — the codegen and run job records and their events, plus the
files at the run's commit — so it is the same view reading finished data rather than a stream.

## Calls I made (the user can override)

- **Run view location:** a new view inside the Claims step, alongside Review / Reader / Table / JSON, rather than a
  separate wizard step — the user framed it as part of looking at the claims.
- **Which tabs are open:** the runs launched in this session plus any reopened from a claim; closing a tab only hides
  it. The open set is remembered per package with the rest of the window state.
- **The one-after-another queue lives in the frontend**, like today's `runClaim`. A window closed mid-queue finishes
  the current claim's job in the backend (package stays consistent) but the remaining queued claims do not start.
  Phase 2 needs backend orchestration anyway and will revisit this.
- **Report once at the end** of a queue rather than after each claim — it is package-wide and identical either way.
- **Code-panel refresh granularity:** per tool result, by fetching the file, rather than carrying file contents in
  the event stream — the files are on disk already, and the event log stays small.
- **A claim run is a stored backend record.** Today nothing links a script write, a codegen job and a run job: the
  only per-claim record (`claims.json` → `ran[claim]`) names the run job alone, and is written only when the claim got
  a result, so a failed run leaves no trace. A new record per claim run holds: its id, the claim, the codegen job, the
  run job, the commit the files are read at, its outcome (including failed and stopped) and its times. The commit is
  the run's `commit_after`, or `commit_before` when the agent changed nothing (`gitrepo.commit` returns None then).
  The open-tab set stores these ids.
- **Every run of a claim is kept and reopenable**, failed ones included. A claim's tab opens its latest run; an
  "Earlier runs" menu on the tab reaches the rest. Runs from before this feature have no record and cannot be opened
  as tabs; their claims show their results as they do today.
- **A failure does not stop the queue.** The failed claim's tab turns red with the error, and the queue moves on. The
  report is still regenerated at the end.
- **A failed claim-scoped run removes that claim's entries from `results.json`** rather than leaving its previous
  values in place, so a stale value never shows as current (preserving the guarantee today's run gives by deleting
  `results.json` first). The claim shows as not computed.
- **Stop.** The run view has Stop for the current claim (ends its job, as the Code and Run steps' Stop does today) and
  Stop queue (ends the current claim and starts no more).
- **Rounding and tolerance become stored package settings**, read by `record_run`, the statuses and the report alike.
  Today they live in per-window state and `record_run` snapshots each result with the last report's settings, so the
  Claims view and the stored snapshots could disagree once the report is built only at the end of a queue.
- **What invalidates a finished claim:**
  - **Changing the script language** after any run rewrites every claim's code (`scripts.write` removes the previous
    template's files). The launcher asks first; on confirming, every run claim is marked stale and its
    `results.json` entries are removed.
  - **Re-implementing `prepare.py`** (it changed since a claim ran): that claim is marked stale. Each run record keeps
    the hash of `prepare.py` it ran with; a different current hash makes the claim stale, the same way a change to
    the claim itself does today.
- **The Code screen's prompt preview** (`/jobs:preview`) moves into the launcher as a "Preview the agent's
  instructions" link. **The Script screen's view of the master script and plan** is dropped: the code panel shows the
  files, and the plan is the claims and their methods.

## Decided after review (with the user)

1. **Python and R only.** Only these two templates have a claims mode (`[claims]` in `template.toml`); R targets and
   Snakemake do not, and `_write_claims` refuses them (`template_not_claims_ready`). The launcher offers Python and R.
   The claim-scoped run and the `results.json` merge are built for these two runner templates only.
2. **Packages without claims keep the old screens behind a link.** For a package with no effective claims, the Claims
   header shows a link to the old Script, Code and Run screens, hosted inside the Claims step the same way the legacy
   Targets and Analysis steps tables are (`ClaimsStep.legacy`). This also covers a package with an implemented
   monolithic `analysis.py`. A package that has claims never shows the link.
3. **The comparison view moves into each claim's run tab.** After the Run stage, the tab shows that claim's results
   against the paper: numbers, tables compared cell by cell, figures side by side with the originals, with "Get
   original figures" and the figure-size control. It covers that claim's evidence targets only.
4. **"Your own editor" moves into the launcher** as a secondary option for the selected claim: open the package folder
   and copy the agent's instructions for it, instead of starting the agent.

## Phase 2 (agreed approach, not designed here)

Parallel mode via approach A: a worktree per parallel claim, `inputs/` symlinked, the agent and its claim-scoped run
inside it, the claim file (and `prepare.py` on the run that implemented it) copied back and committed. Points already
settled: if `prepare.py` still has TODO markers, it is implemented first (one claim, serially), then the rest fan out;
parallel mode requires git and the launcher falls back to one-after-another without it. Everything else is for its
own design.

## Left to the builder

- The exact `JobEvent` field names and the new `tool_result` cap.
- How the runner learns it is scoped to one claim (a runner argument or environment variable) and how it merges
  `results.json`, in the Python and R runner templates.
- Line-diff method for tinting changed lines.
- Updating `test/e2e.mjs`, which today drives steps 4–7 for C1 through the Review pane's **Run this claim**.
