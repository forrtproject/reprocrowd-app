# Claim run view (Phase 1) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the Script, Code and Run wizard steps with a per-claim run view in the Claims step — tabs per claim run, the coding agent and the code side by side, terminals underneath — driven by a "Run claims" launcher that runs claims one after another.

**Architecture:** The backend gains claim-scoped pipeline runs that merge `results.json`, richer agent tool events, files served at a git commit, stored comparison settings, and a stored *claim run* record linking a claim's code-generation and run jobs. The frontend drops three wizard steps (kept behind links for claim-less packages), adds a run view and a launcher to the Claims step, and replaces `runClaim()` with a frontend queue.

**Tech Stack:** Python 3.13 / FastAPI / Pydantic (backend, `pytest` via `uv`), TypeScript / plain DOM (renderer), Electron + playwright-core end-to-end test.

**Spec:** `docs/superpowers/specs/2026-12-01-claim-run-view-design.md`

## Global Constraints

- Phase 1 runs claims **one after another** only. *In parallel* is shown in the launcher, disabled, with the note `Running claims in parallel is coming soon.`
- **One job per package** stays (`jobs.py`). No task relaxes it.
- Script languages offered: **Python and R only** (the templates with a `[claims]` section).
- A finished run shows files **as they were when the claim ran**: the run record's `commit`.
- Every Pydantic schema change regenerates the exported schemas: `cd backend && uv run reprocrowd-schemas export` (a test fails on drift). Commit `backend/schemas/`, `backend/docs/schemas.md` and `backend/docs/openapi.json` with the change.
- Wizard after Task 7: **Paper, Inputs, Claims, Report** (4 steps). Every user-facing "step N" matches it.
- Copy (exact):
  - Legacy link, claim-less packages only: `Script, code and run (packages without claims)`
  - Launcher title `Run claims`; primary button `Run 1 claim` / `Run N claims`
  - Run modes: `One after another` / `In parallel`
  - Language note: `Chosen for this package on its first run. Changing it later rewrites every claim's code.`
  - Secondary launcher actions: `Preview the agent's instructions` · `Use your own editor`
  - Stage strip: `Script` · `Coding agent` · `Run` · `Report`
  - Stop buttons: `Stop this claim` · `Stop queue`
  - No-git note on a finished run: `This package has no git history, so these are the files as they are now.`
- Tests: backend `cd backend && uv run pytest -q`; renderer `npm run typecheck && npm run build && npm run test:e2e` (several minutes, needs network).

## Review Focus

1. **The window closes or reloads mid-queue.** The running claim's job still finishes in the backend and its record ends with the job's outcome; a record left running between stages becomes `interrupted` rather than staying amber forever. (Tests in Task 5.)
2. **A long traceback from the agent's own command.** The agent terminal shows it in full up to the new cap, with an explicit marker beyond it. (Test in Task 1.)
3. **A package without git.** Codegen records no commit; a finished tab must show current files with the no-git note, not an error. (Task 2 tests the `409 git_unavailable`. The e2e app always has git, so Task 8's fallback to current files is checked by its reviewer in code.)
4. **A claim run twice.** Each run is its own tab and record; the tab's "Earlier runs" menu lists both, newest first. (Test in Task 8.)
5. **Starting a stage fails** (e.g. `job_running` because another window started a job). The record must end `failed` with that error, never stay running. (Test in Task 9.)

---

### Task 1: Richer agent tool events

**Files:**
- Modify: `backend/src/reprocrowd/events.py`, `backend/src/reprocrowd/schemas/jobs.py` (`JobEvent`)
- Test: `backend/tests/test_events.py` (create)

**Interfaces:**
- Produces: `JobEvent` gains `tool_use_id: str | None` (set on `tool_use` and on the `tool_result` that answers it) and `input: dict[str, str] | None` (on `tool_use` only: the string values of the keys `file_path`, `command`, `path`, `pattern`, `url`, `description` present in the tool's input). `TOOL_RESULT_MAX = 65536`; beyond it the text is cut and ends with `\n… [N more characters]`. The `text` summary is unchanged.

- [ ] **Step 1: Write the failing tests** in `test_events.py`, feeding `parse_claude` stream-json lines:
  - `test_tool_use_carries_id_and_input`: a `tool_use` `{"id": "t9", "name": "Bash", "input": {"command": "python3 x.py", "timeout": 5}}` yields `tool_use_id == "t9"`, `input == {"command": "python3 x.py"}`, `text == "Bash python3 x.py"`.
  - `test_tool_result_carries_its_tool_use_id`: a `tool_result` with `"tool_use_id": "t9"` yields `tool_use_id == "t9"`.
  - `test_long_tool_result_kept_up_to_cap`: a 10 000-character result comes back whole; a 70 000-character one is 65 536 characters plus the marker `… [4464 more characters]`.
  - `test_events_endpoint_exposes_new_fields`: through the API, a codegen job with the `ok` fake agent returns events where the `Edit` `tool_use` has `input["file_path"]` and its `tool_result` has the same `tool_use_id`.
- [ ] **Step 2: Run** `cd backend && uv run pytest tests/test_events.py -q` — expect FAIL (no such fields).
- [ ] **Step 3: Implement.** `parse_claude` yields the extra fields; `Raw` widens accordingly; `EventReader` passes them into `JobEvent`. Regenerate schemas.
- [ ] **Step 4: Run** `uv run pytest -q` — expect all pass, including the schema-drift test.
- [ ] **Step 5: Commit** `git commit -m "events: tool-use ids, tool inputs, and full tool output up to 64 KB"`

### Task 2: Files at a commit

**Files:**
- Modify: `backend/src/reprocrowd/gitrepo.py`, `backend/src/reprocrowd/api/app.py` (`get_file`), `backend/src/reprocrowd/api/problems.py`
- Test: `backend/tests/test_files_at.py` (create)

**Interfaces:**
- Produces: `gitrepo.show(pkg, commit: str, path: str) -> bytes | None` (None: unknown commit or path). `GET /v1/packages/{pkg}/files/{path}?at=<commit>` serves the file as it was at that commit, with the media type `get_file` uses today. Problems: `409 git_unavailable` (git missing or the package has no repository), `404 not_found` (commit or path unknown). Without `at`, behaviour is unchanged. Bookkeeping paths stay refused.

- [ ] **Step 1: Write the failing tests:** commit a file, change it on disk, assert `?at=<first commit>` returns the old bytes and no `at` returns the new; `?at=deadbeef` → 404; `?at=<commit>` for `jobs/x.json` → 404; with `gitrepo.available` monkeypatched to `False` → 409 `git_unavailable`.
- [ ] **Step 2: Run** `uv run pytest tests/test_files_at.py -q` — expect FAIL.
- [ ] **Step 3: Implement** `show` with `git show <commit>:<path>` (validate the path with the same rule `files.file_path` applies) and the `at` query parameter.
- [ ] **Step 4: Run** `uv run pytest -q` — expect PASS.
- [ ] **Step 5: Commit** `git commit -m "files: serve a file as it was at a commit"`

### Task 3: Stored comparison settings

**Files:**
- Modify: `backend/src/reprocrowd/claims.py` (`settings`), `backend/src/reprocrowd/api/app.py`, `backend/src/reprocrowd/report.py`
- Test: `backend/tests/test_compare_settings.py` (create)

**Interfaces:**
- Produces: `GET /v1/packages/{pkg}/compare-settings` → `CompareSettings`; `PUT` with a `CompareSettings` body stores it in `compare_settings.json` (registered as a resource, kind `other`) and returns it. `claims.settings(pkg)` reads, in order: the stored file, the last report's settings, the defaults. `claims:status`, `claims:trace`, `comparison` and `PUT …/report` all fall back to `claims.settings(pkg)` when their `rounding`/`threshold` are omitted, so a client that stops sending them gets the stored values everywhere.

- [ ] **Step 1: Write the failing tests:** a fresh package's GET returns the defaults; after `PUT {"rounding": 2, "threshold": 10}`, GET returns it, `claims:status` without parameters grades with 2 decimals / 10 % (reuse a reproduced-at-2-decimals case from `test_claims_status_uses_report_settings`), and `PUT …/report` without parameters writes those settings into `comparison.json`.
- [ ] **Step 2: Run** — expect FAIL.
- [ ] **Step 3: Implement.** Regenerate schemas.
- [ ] **Step 4: Run** `uv run pytest -q` — expect PASS.
- [ ] **Step 5: Commit** `git commit -m "comparison settings: stored per package, used by statuses, trace and report"`

### Task 4: Claim-scoped run that merges `results.json`

**Files:**
- Modify: `backend/src/reprocrowd/run.py` (`start`), `backend/src/reprocrowd/api/models.py` (`RunJobCreate`), `backend/src/reprocrowd/api/app.py` (`create_job`), `backend/src/reprocrowd/templates/python/claims_runner.py.j2`, `backend/src/reprocrowd/templates/r/claims_runner.R.j2`, `backend/src/reprocrowd/api/problems.py`
- Test: `backend/tests/test_claim_scoped_run.py` (create)

**Interfaces:**
- Produces: `run.start(pkg, claim: str | None = None)`. `RunJobCreate.claim: str | None` (pattern `^C\d+$`). With a claim:
  - it must be among the claims the runner runs (ticked, file implemented), else `409 claim_not_runnable`;
  - `outputs/results.json` is **not** deleted first;
  - the job's environment has `REPROCROWD_CLAIM=<id>`, and its `request.claims == [id]`;
  - the runner runs `prepare` and that claim only, then **merges**: rows of other targets already in `results.json` are kept, this claim's rows are replaced;
  - if the job does not succeed, or `results.json` lacks any of the claim's evidence targets afterwards, the claim's rows are **removed** from `results.json`;
  - `record_run(pkg, jid, [id])`.
  Without a claim, behaviour is unchanged (delete first, run every runnable claim).

- [ ] **Step 1: Write the failing tests** (Python template; use `_claims`, `_write_claim`, `wait` from the existing tests; tick C1 and C2, implement both):
  - `test_scoped_run_runs_one_claim`: run unscoped, then rewrite C2 to wrong values and run scoped to C2 → C1's rows unchanged in `results.json`, C2's rows hold the new values, `claims:status` C1 still `reproduced`, C2 `not_reproduced`, the job's `request["claims"] == ["C2"]`.
  - `test_failed_scoped_run_drops_its_rows`: after a good unscoped run, make `claims/C2.py` raise → scoped run of C2; C1's rows remain, no row for any C2 target has a non-null value.
  - `test_scoped_run_of_unrunnable_claim_refused`: C2 unticked → `409 claim_not_runnable`.
  - `test_r_runner_scoped` (`pytest.mark.skipif(shutil.which("Rscript") is None)`): the same as the first test with the R template.
- [ ] **Step 2: Run** — expect FAIL.
- [ ] **Step 3: Implement** in `run.py` and both runner templates (`os.environ.get` / `Sys.getenv`; merge by reading the existing file before writing).
- [ ] **Step 4: Run** `uv run pytest -q` — expect PASS.
- [ ] **Step 5: Commit** `git commit -m "run: a claim-scoped run that merges results.json"`

### Task 5: Claim run records

**Files:**
- Create: `backend/src/reprocrowd/claimruns.py`
- Modify: `backend/src/reprocrowd/schemas/claims.py` (`ClaimRun`), `backend/src/reprocrowd/codegen.py`, `backend/src/reprocrowd/run.py`, `backend/src/reprocrowd/api/models.py`, `backend/src/reprocrowd/api/app.py`
- Test: `backend/tests/test_claim_runs.py` (create)

**Interfaces:**
- Produces `ClaimRun` (stored at `jobs/claim-runs/<id>.json`, so it inherits the `jobs/` exclusions from git, listings and the archive):
  ```python
  class ClaimRun(Model):
      id: str                      # "cr-YYYYmmdd-HHMMSS-xxxx"
      claim: str
      status: Literal["running", "succeeded", "failed", "stopped", "interrupted"]
      stage: Literal["script", "codegen", "run", "done"]
      settings: dict[str, Any]     # template, profile, allow_exec, instructions as launched
      codegen_job: str | None
      run_job: str | None
      commit: str | None           # files are read at it
      error: str | None
      created_at: datetime
      updated_at: datetime
      finished_at: datetime | None
      reported_at: datetime | None
  ```
- Routes:
  - `POST /v1/packages/{pkg}/claim-runs {claim, settings}` → 201 `ClaimRun` (status `running`, stage `script`).
  - `GET …/claim-runs?claim=C1` → newest first. `GET …/claim-runs/{id}`.
  - `PATCH …/claim-runs/{id} {status?: "failed"|"stopped", error?: str, reported?: true}` — `status` only while `running`; `reported` sets `reported_at`.
- `CodegenJobCreate` and `RunJobCreate` gain `claim_run: str | None`. Starting the job sets `codegen_job`/`run_job`, the stage, `updated_at`. The job's `finish` hook updates the record:
  - codegen: `commit = result.commit_after or result.commit_before`; on a non-succeeded job: status `stopped` if `cancelled`, else `failed`, with `error = job.error or "exit <code>"`, `finished_at` set.
  - run: succeeded with the claim's rows present → status `succeeded`, stage `done`, `finished_at`; otherwise as for codegen.
- `claimruns.load` reconciles: a record still `running` when **no job is active in the package** and either its stage is `script` or its stage's job has finished, and `updated_at` is older than `INTERRUPTED_GRACE_S = 30` → saved as `interrupted`. (The frontend advances a stage within seconds; the grace stops a mid-queue poll from misfiring.)

- [ ] **Step 1: Write the failing tests:**
  - `test_claim_run_lifecycle`: POST a run for C1, PUT `/script`, start codegen with `claim_run`, wait, start the scoped run with `claim_run`, wait → record `succeeded`, stage `done`, both job ids set, `commit` equals the codegen job's `commit_after`.
  - `test_record_finished_by_backend_alone` (Review Focus 1): start codegen with the `fail` profile and `claim_run`, never read the record until the job ends → record `failed` with an error.
  - `test_cancelled_job_stops_record`: `short`-timeout or cancelled codegen → record `stopped`.
  - `test_stuck_record_becomes_interrupted`: create a record, monkeypatch `INTERRUPTED_GRACE_S` to 0 → GET returns `interrupted`.
  - `test_unchanged_code_records_commit_before`: codegen that changes nothing → `commit == commit_before`.
  - `test_list_newest_first_and_patch`: two records for C1 → list order; PATCH `failed` on a running one works, on a finished one → 409.
- [ ] **Step 2: Run** — expect FAIL.
- [ ] **Step 3: Implement.** Regenerate schemas.
- [ ] **Step 4: Run** `uv run pytest -q` — expect PASS.
- [ ] **Step 5: Commit** `git commit -m "claim runs: a stored record linking a claim's codegen and run jobs"`

### Task 6: Staleness from `prepare.py` and the script language

**Files:**
- Modify: `backend/src/reprocrowd/schemas/curation.py` (`ClaimRunRecord`), `backend/src/reprocrowd/claims.py` (`record_run`, `statuses`), `backend/src/reprocrowd/scripts.py` (`write`)
- Test: `backend/tests/test_claims_results.py` (extend)

**Interfaces:**
- Produces: `ClaimRunRecord` gains `prepare_hash: str | None` (sha256 of the prepare file at run time) and `template: str | None`. `statuses` marks a claim stale also when its record's `prepare_hash` differs from the current prepare file's hash, or its `template` differs from the current template. `scripts.write` switching from one claims template to another removes `outputs/results.json`.

- [ ] **Step 1: Write the failing tests:**
  - `test_prepare_change_makes_claim_stale`: run C1 → `reproduced`; edit `prepare.py` → C1 `stale` with its old result kept.
  - `test_template_switch_makes_claims_stale`: run C1 with Python, `PUT /script {"template": "r", "on_modified": "overwrite"}` → C1 `stale`, `outputs/results.json` gone.
  - `test_records_without_new_fields_not_stale`: a `claims.json` record written without the two fields stays not stale (packages from before this change).
- [ ] **Step 2: Run** — expect FAIL. **Step 3: Implement**, regenerate schemas. **Step 4: Run** `uv run pytest -q` — expect PASS.
- [ ] **Step 5: Commit** `git commit -m "claims: stale when prepare.py or the script language changed since the run"`

### Task 7: Four wizard steps; legacy screens for claim-less packages; settings in the Claims view

**Files:**
- Modify: `src/renderer/repro/wizard.ts`, `src/renderer/repro/claims.ts` (legacy hosting, compare controls), `src/renderer/state.ts` (`loadUiState`, `layout`), `src/renderer/repro/report.ts`, `src/renderer/repro/script.ts`, `src/renderer/repro/codegen.ts`, `src/renderer/repro/run.ts`, `src/renderer/repro/inputs.ts`, `src/renderer/repro/text.ts`, `src/renderer/api.ts`
- Test: `test/e2e.mjs`

**Interfaces:**
- Produces:
  - `ClaimsStep.legacy?: { kind: "targets" | "actions" | "script" | "codegen" | "run"; step: Step }`. The link `#cl-pipeline` (copy above) shows **only when the package has no effective claims** and opens a sub-view with three tabs (Script, Code, Run) hosting the existing `ScriptStep`/`CodegenStep`/`RunStep`; their `poll()` is forwarded while shown. Any `this.w.go(n)` in those screens must not move the wizard to a step that no longer exists.
  - `UiState.layout` becomes `3`; `loadUiState` maps a layout-2 step index: 0–2 unchanged, 3–5 → 2, 6 → 3.
  - Rounding and tolerance controls in the Claims step header (`#cl-round`, `#cl-thr`), read from and written to `…/compare-settings` (Task 3). The Claims step and the Report step stop sending `rounding`/`threshold`; `UiState.compare` is removed.
- Consumes: Task 3's routes.

- [ ] **Step 1: Update the e2e test first:** `#route button` count 4; report at `nth(3)`; the "every step renders" loop over 4; before claims are extracted, `#cl-pipeline` is visible and opens the old Run screen (`#rp-run` present); after extraction `#cl-pipeline` is gone; setting `#cl-thr` to 10 makes `GET …/compare-settings` return `threshold: 10`.
- [ ] **Step 2: Run** `npm run build && npm run test:e2e` — expect FAIL at the step count.
- [ ] **Step 3: Implement.** Renumber every user-facing step string (`grep -rn "step [0-9]" src/renderer`), including the Report hint that cites the comparison settings.
- [ ] **Step 4: Run** `npm run typecheck && npm run build && npm run test:e2e` — expect PASS.
- [ ] **Step 5: Commit** `git commit -m "app: four steps; the old pipeline screens only for packages without claims"`

### Task 8: The run view

**Files:**
- Create: `src/renderer/repro/runview.ts` (tabs, stage strip, panels, terminals), `src/renderer/repro/linediff.ts`
- Modify: `src/renderer/repro/claims.ts` (a `runs` view in the segment; `poll()` forwards), `src/renderer/types.ts` (`ClaimRun`, `JobEvent` fields), `src/renderer/state.ts` (`openRuns: string[]`, `activeRun: string`), `src/renderer/style.css`
- Test: `test/e2e.mjs`

**Interfaces:**
- Consumes: Task 1 events, Task 2 `?at=`, Task 5 records.
- Produces:
  - `class RunView { constructor(host: HTMLElement, ctx: RunViewCtx); open(runId: string): void; poll(): Promise<boolean>; draw(): void }` with `RunViewCtx = { claims(): Claim[]; state: UiState; launch(claimIds: string[]): void; stop(runId: string): Promise<void>; stopQueue(): Promise<void> }` (Task 9 supplies `launch`/`stop`/`stopQueue`; until then they are no-ops).
  - `changedLines(before: string, after: string): Set<number>` in `linediff.ts` — 0-based indexes of lines in `after` that are new or changed (an LCS over lines; files here are at most a few thousand lines).
- Behaviour:
  - Tabs = `state.openRuns`, labelled `<claim> · <claim text, 40 chars>`, dot by status (running amber, succeeded green, failed/stopped/interrupted red, queued grey), `×` hides the tab, last tab `+ Run claims…` calls `ctx.launch([])`. Each tab has an **Earlier runs** menu listing that claim's other records (`GET …/claim-runs?claim=`), newest first.
  - Stage strip from `stage`/`status`/`reported_at`.
  - Agent panel: `text` and `tool_use` events, each `tool_use` paired with its result by `tool_use_id`. The agent terminal appears at the first `Bash` call and lists each command with its output.
  - Code panel: one file tab per path in a `Write`/`Edit`/`MultiEdit` `tool_use` `input.file_path`, the latest active. While the run is live, after each such tool's result the file is fetched from disk and `changedLines` against its previous version tints lines. For a finished run, files are fetched with `?at=<commit>`; on `git_unavailable` they are fetched from disk with the no-git note.
  - Pipeline terminal appears when the record has a `run_job`, showing its `log` events.
  - `Stop this claim` / `Stop queue` shown while a run is live.

- [ ] **Step 1: Write the e2e step** "claims run view": through the API (as the setup already does), create a claim run for C1, PUT `/script`, start codegen with `claim_run`, wait, start the scoped run with `claim_run`, wait; put the run id in the view by clicking `#cl-view [data-view=runs]` and opening it. Assert: one tab with a green dot; the agent panel holds the fake agent's text `I will implement the steps.`; the code panel has a file tab `claims/C1.py` showing that file's committed content; the pipeline terminal is present. Repeat the run for C1 → **Earlier runs** lists two records (Review Focus 4).
- [ ] **Step 2: Run** — expect FAIL (no `runs` view).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `npm run typecheck && npm run build && npm run test:e2e` — expect PASS.
- [ ] **Step 5: Commit** `git commit -m "claims: the run view — tabs, agent and code panels, terminals"`

### Task 9: The launcher and the one-after-another queue

**Files:**
- Create: `src/renderer/repro/runlauncher.ts`, `src/renderer/repro/runqueue.ts`
- Delete: `src/renderer/repro/claimrun.ts` (its `writeScript` moves to `runqueue.ts`)
- Modify: `src/renderer/repro/claims.ts` (Review's **Run this claim** opens the launcher with that claim ticked; `runOne` and its data check move into the launcher's run action; a claim with a run record gets **View last run** in its Review detail, opening its newest run's tab in the run view)
- Test: `test/e2e.mjs`

**Interfaces:**
- Consumes: Task 4 (`claim`), Task 5 (records, `claim_run`, PATCH), Task 8 (`RunView`, `RunViewCtx`).
- Produces:
  - `openLauncher(w: Wizard, preselect: string[]): Promise<LaunchOptions | undefined>` with `LaunchOptions = { claims: string[]; template: "python" | "r"; profile: string; allowExec: boolean; instructions: string }`. Mode `In parallel` disabled with its note. The language select is shown; after the first run, changing it asks before continuing. `Preview the agent's instructions` opens `POST …/jobs:preview` for the first selected claim. `Use your own editor` (one claim selected) opens the package folder and copies that claim's agent instructions, as the Code screen's editor option does today.
  - `runQueue(w: Wizard, opts: LaunchOptions, view: RunView): Promise<void>` — for each claim in order: `POST …/claim-runs`, open its tab, write the script (the existing keep/overwrite choice), start codegen with `{claim, claim_run}`, wait, start the scoped run with `{claim, claim_run}`, wait. **A failure moves on to the next claim.** Any error starting a stage → `PATCH {status: "failed", error}` (Review Focus 5). After the last claim: `PUT …/report` (no settings parameters) and `PATCH {reported: true}` on each run of the queue that succeeded.
  - `stop(runId)` cancels its live job (`DELETE …/jobs/{id}`); `stopQueue()` stops the current claim and starts no more.
  - Before the queue starts, the launcher's run action does today's data check once (no data files → the existing choice dialog).

- [ ] **Step 1: Update the e2e claims step:**
  - Tick C1, click **Run this claim** → the launcher opens with C1 ticked and `In parallel` disabled; click `Run 1 claim`; handle the existing data and keep dialogs; the C1 tab reaches green and the claim's pill in Review reads a verdict. Back in Review, **View last run** opens that tab.
  - With C1 and C2 ticked, launch both: both tabs appear at once, both end green, and through the API the C2 run's codegen job was created after the C1 run's run job finished (they ran one after another).
  - Review Focus 5: start a pipeline job through the API, then launch C1 immediately so its first job hits `job_running`; assert C1's tab ends red with `job_running` in its error.
- [ ] **Step 2: Run** — expect FAIL.
- [ ] **Step 3: Implement**; delete `claimrun.ts`.
- [ ] **Step 4: Run** `npm run typecheck && npm run build && npm run test:e2e` — expect PASS.
- [ ] **Step 5: Commit** `git commit -m "claims: run claims one after another from a launcher"`

### Task 10: Per-claim comparison in the run tab

**Files:**
- Create: `src/renderer/repro/claimresults.ts` (the comparison table, figures side by side, `Get original figures`, figure-size control — moved from `run.ts`)
- Modify: `src/renderer/repro/run.ts` (uses `claimresults.ts`), `src/renderer/repro/runview.ts`
- Test: `test/e2e.mjs`

**Interfaces:**
- Produces: `comparisonHtml(cmp: Comparison, originals: FigureOriginal[], only?: Set<string>): string` and `bindComparison(el: HTMLElement, w: Wizard): void` in `claimresults.ts`. `run.ts` calls them with no filter (unchanged legacy screen); a finished run tab calls them with the claim's evidence target ids, below the panels, after the Run stage.

- [ ] **Step 1: Write the e2e assertion:** the finished C1 tab shows a comparison table whose rows are exactly C1's evidence targets (`GET …/claims/C1` evidence plus sub-claim evidence), and the legacy Run screen still shows every target.
- [ ] **Step 2: Run** — expect FAIL. **Step 3: Implement.** **Step 4: Run** `npm run typecheck && npm run build && npm run test:e2e` — expect PASS.
- [ ] **Step 5: Commit** `git commit -m "claims: each run tab shows its claim's results against the paper"`
