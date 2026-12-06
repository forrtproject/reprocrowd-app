# Parallel claim runs (Phase 2) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Run a package's claims in parallel (N at a time, in git worktrees) from a backend-managed batch that survives the window, pauses on the coding agent's usage limit and resumes on its own; one-after-another becomes the same batch with 1 at a time.

**Architecture:** Jobs learn to run in a *working copy* (the package itself or a worktree under `jobs/worktrees/`), with one job per working copy instead of per package. Code generation and claim-scoped runs take that working copy. A new `batches` module stores a batch record and runs a scheduler thread that starts claim runs, applies finished worktree claims back to the package with a path-limited commit, detects the usage limit, pauses and resumes. While a batch is active, every package write outside the batch is refused. The window's queue (`runqueue.ts`) is replaced by creating and polling a batch; the run view gains a batch bar and option-B tabs.

**Tech Stack:** Python 3.13 / FastAPI / Pydantic (backend, `pytest` via `uv`), TypeScript / plain DOM (renderer), Electron + playwright-core end-to-end test.

**Spec:** `docs/superpowers/specs/2026-12-06-parallel-claim-runs-design.md` (Phase 1: `docs/superpowers/specs/2026-12-01-claim-run-view-design.md`)

## Global Constraints

- Concurrency: an integer **1–8, default 3**, chosen in the launcher only for *In parallel*. *One after another* is a batch with `mode: "serial"`, `concurrency: 1`.
- **One active batch per package** (status `running`, `paused` or `stopping`). A second create → `409 batch_running`.
- **While a batch is active, every `POST`/`PUT`/`PATCH`/`DELETE` under `/v1/packages/{pkg}` is refused** with `409 batch_running`, except: the batch routes themselves, and `PATCH …/claim-runs/{id}` with only `reported`. `GET`s are never refused.
- Parallel mode needs git (`gitrepo.available()` and a repository); without it the launcher disables *In parallel* and the backend refuses `mode: "parallel"` with `409 git_unavailable`.
- Worktrees live at `jobs/worktrees/<claim-run id>`; they never contain a copy of `inputs/` (a symlink to the package's `inputs/` instead), and no commit, in a worktree or the package, ever records a change under `inputs/` because of a worktree.
- A claim stopped (Stop) or interrupted (usage limit, restart) is **never** shown failed: its claim-run record ends `stopped` / `interrupted`.
- Phase 1's shapes stay: `ClaimRun` record fields, run view panels, `?at=` file reads, the `claims.json` `ran` record.
- Every Pydantic schema change regenerates the exported schemas: `cd backend && uv run reprocrowd-schemas export`; commit `backend/schemas/`, `backend/docs/schemas.md`, `backend/docs/openapi.json` with it.
- Copy (exact):
  - Launcher modes: `One after another` / `In parallel`; count label `How many at once`; no-git note on *In parallel*: `Running in parallel needs git, which this package doesn't have.`
  - Batch bar, running: `Running {n} claims · {k} at a time · {done} done · {running} running · {waiting} waiting`; buttons `Pause` · `Stop`
  - Batch bar, paused by the usage limit: `Paused: usage limit — resumes at {h:mm a}` (without a known time: `Paused: usage limit`); buttons `Resume now` · `Stop`
  - Batch bar, paused by the user: `Paused`; buttons `Resume` · `Stop`. After a restart: `Paused when the app closed`; buttons `Resume` · `Stop`. Prepare failed: `Paused: {claim} could not implement the shared preparation`; buttons `Resume` · `Stop`
  - Waiting tab: `{n} waiting ▾`; its menu item action `Take out of the batch`
  - A paused claim's tab tooltip: `Paused: will restart`
  - Lock banner and refusal message: `A batch is running — pause or stop it to edit.`
  - Apply failure: `changed files outside its claim: {paths}`
- Tab label: the claim ID only (`C3`) with its status dot, in both modes; tooltip = the claim's full text.
- Tests: backend `cd backend && uv run pytest -q`; renderer `npm run typecheck && npm run build && npm run test:e2e` (several minutes, needs network; the package-creation step allows 300 s).

## Review Focus

1. **The window closes mid-batch.** The batch keeps starting claims and ends `done` with no window open. (Test in Task 5.)
2. **Two worktree claims finish at the same moment.** Applies are serialized: both claims' rows end up in `results.json`, each in its own commit, neither commit containing the other's file. (Test in Task 6.)
3. **The usage limit hits while 3 claims run.** All three end `interrupted` (not failed), go back to the front of the line in their original order, and restart at `resume_at`; no worktree is left behind. (Test in Task 7.)
4. **An edit request arrives mid-batch** (the user edits a claim's text in another view, or the legacy Run screen starts a job). Refused with `batch_running`, the package untouched. (Test in Task 4.)
5. **The app restarts mid-batch.** The batch comes back `paused` (`restart`), its stale records `interrupted`, `git worktree list` shows no leftovers, and Resume continues with the claims not yet done. (Test in Task 7.)

---

### Task 1: Usage-limit detection

**Files:**
- Modify: `backend/src/reprocrowd/config.py` (`AgentProfile`), `backend/src/reprocrowd/events.py`
- Create: `backend/src/reprocrowd/limits.py`
- Test: `backend/tests/test_limits.py`

**Interfaces:**
- Produces: `AgentProfile.usage_limit: list[str]` — regexes matched against the text of the job's `result` events and the last 4 KB of stdout/stderr; a match may carry a named group `epoch` (Unix seconds) or `time` (free text such as `3pm` or `3:40pm (Europe/Berlin)`). `limits.detect(pkg: Package, job: Job, profile: AgentProfile) -> UsageLimit | None`; `UsageLimit(reset_at: datetime | None, message: str)`.

- [ ] **Step 1: Verify what Claude Code prints.** Search the installed CLI (`claude --version` is 2.1.323; its package is under the directory `readlink -f $(which claude)` points into) for the usage-limit message text, e.g. `grep -rao "usage limit[^\"']\{0,80\}" <dir> | sort -u` and `grep -rao "limit reached[^\"']\{0,80\}" <dir> | sort -u`. Record the exact forms found (and whether a reset epoch or time follows) in the task report. Write the default Claude profile's `usage_limit` patterns from what you found; if nothing is found, use `usage limit reached\|(?P<epoch>\d{10})` and `limit reached.*?resets (?P<time>[^"\n]+)` and say so in the report.
- [ ] **Step 2: Write the failing tests** in `test_limits.py`:
  - `test_epoch_form`: a `result` event `"Claude AI usage limit reached|1796550000"` → `reset_at == datetime.fromtimestamp(1796550000, timezone.utc)`.
  - `test_time_form`: `"5-hour limit reached ∙ resets 3:40pm"` → `reset_at` is today's (or tomorrow's, if already past) 15:40 local time.
  - `test_no_time`: a matching message with no time → `UsageLimit(reset_at=None, …)`.
  - `test_ordinary_failure_is_not_a_limit`: a failed job whose output is a traceback → `None`.
  - `test_profile_without_patterns`: `usage_limit == []` → always `None`.
  - Each form found in Step 1 gets its own test with the exact text.
- [ ] **Step 3: Run** `cd backend && uv run pytest tests/test_limits.py -q` — expect FAIL.
- [ ] **Step 4: Implement** `limits.detect`. Add the fake agent profile `limit` to the tests' agent fixtures (alongside `ok`): it prints one assistant message and the result line `Claude AI usage limit reached|<epoch from env FAKE_RESET or now+120>` and exits 1.
- [ ] **Step 5: Run** `uv run pytest -q` (schemas regenerated) — expect all pass.
- [ ] **Step 6: Commit** `git commit -m "limits: detect the coding agent's usage limit and its reset time"`

### Task 2: Working copies — jobs per working copy, worktrees

**Files:**
- Modify: `backend/src/reprocrowd/jobs.py`, `backend/src/reprocrowd/schemas/jobs.py` (`Job`), `backend/src/reprocrowd/gitrepo.py`, `backend/src/reprocrowd/claimruns.py` (`_stuck`)
- Create: `backend/src/reprocrowd/worktrees.py`
- Test: `backend/tests/test_worktrees.py`

**Interfaces:**
- Produces:
  - `jobs.start(pkg, …, work: Package | None = None)`: the job's record and logs stay under `pkg` (`jobs/<id>…`); the process runs with `cwd=(work or pkg).root`. `Job.workdir: str | None` — `None` for the package itself, else the worktree's path relative to the package (`jobs/worktrees/<id>`).
  - One job per working copy: `jobs.ensure_idle(pkg, work: Package | None = None)` refuses only if a job runs in that same working copy; `jobs.active(pkg, work=None)` likewise; `jobs.active_any(pkg) -> list[Job]` lists every running job of the package. `claimruns._stuck` checks the record's own stage job, not "any job in the package".
  - `worktrees.create(pkg: Package, name: str) -> Package` — `git worktree add --detach jobs/worktrees/<name> HEAD`, with `inputs/` left out of the checkout (`git sparse-checkout` with `/*` and `!/inputs/`, or equivalent) and a symlink `inputs → <package>/inputs`, excluded from the worktree's commits (the worktree's `info/exclude` or `.git/info/exclude` gets `/inputs`); returns a `Package` rooted at the worktree.
  - `worktrees.remove(pkg, name)`, `worktrees.prune(pkg) -> list[str]` (removes every `jobs/worktrees/*`, runs `git worktree prune`; returns the names removed).
  - `gitrepo.commit_paths(pkg, message: str, paths: list[str]) -> str | None` — stages and commits only those paths (deleted paths included); `None` when nothing among them changed.

- [ ] **Step 1: Write the failing tests:**
  - `test_worktree_has_no_inputs_copy`: a package with a 1 MB `inputs/data.csv` committed; `create` → the worktree's `inputs` is a symlink to the package's; `du` of the worktree excluding the symlink < 100 KB; `git -C <wt> status --porcelain` is empty.
  - `test_worktree_commit_never_touches_inputs`: write a file in the worktree, `gitrepo.commit(wt, …)` → `git show --stat HEAD` lists that file and nothing under `inputs/`.
  - `test_two_jobs_two_working_copies`: start a `sleep 1` job in the package and one in a worktree → both run; a second in the same worktree → `409 job_running`.
  - `test_job_record_under_package`: the worktree job's record is `jobs/<id>.json` in the package with `workdir == "jobs/worktrees/<name>"`.
  - `test_prune_removes_leftovers`: create two worktrees, kill nothing, `prune` → both folders gone, `git worktree list` shows only the package.
  - `test_commit_paths_only_those`: change `a.txt` and `b.txt`; `commit_paths(pkg, "m", ["a.txt"])` → `b.txt` still modified, HEAD contains only `a.txt`.
- [ ] **Step 2: Run** `uv run pytest tests/test_worktrees.py -q` — expect FAIL.
- [ ] **Step 3: Implement.** The `_procs` key becomes `<package root>::<working-copy root>::<job id>`; `stop_all`, `cancel`, `load` keep working on it. Regenerate schemas.
- [ ] **Step 4: Run** `uv run pytest -q` — expect all pass (Phase 1's job tests unchanged).
- [ ] **Step 5: Commit** `git commit -m "jobs: one job per working copy; worktrees without a copy of the inputs"`

### Task 3: Code generation and claim runs in a working copy

**Files:**
- Modify: `backend/src/reprocrowd/codegen.py`, `backend/src/reprocrowd/run.py`, `backend/src/reprocrowd/scripts.py` (`write`, only to accept `work`)
- Test: `backend/tests/test_claim_scoped_run.py` (extend)

**Interfaces:**
- Consumes: Task 2's `jobs.start(…, work=)`, `worktrees.create`.
- Produces: `codegen.start(pkg, …, work: Package | None = None)`, `run.start(pkg, claim, claim_run, work: Package | None = None)`, `scripts.write(pkg, template, on_modified, work: Package | None = None)`: every file read, `files.sync`, git commit and `results.json` operation uses `work or pkg`; job and claim-run records stay on `pkg`. `CodegenResult.changed_files` is the worktree's change list when run there.

- [ ] **Step 1: Write the failing tests:**
  - `test_codegen_in_worktree_leaves_package_untouched`: with the `ok` fake agent, codegen for C1 in a worktree → the worktree's `claims/C1.py` changed, the package's unchanged, the package HEAD unchanged, the claim-run record (on the package) at stage `codegen` with `commit` = the worktree's commit.
  - `test_scoped_run_in_worktree`: then a run of C1 in the same worktree → the worktree's `outputs/results.json` has C1's rows; the package's `outputs/results.json` unchanged.
- [ ] **Step 2: Run** — expect FAIL.
- [ ] **Step 3: Implement** (thread `work` through; no behaviour change when it is `None`).
- [ ] **Step 4: Run** `uv run pytest -q` — expect all pass.
- [ ] **Step 5: Commit** `git commit -m "codegen, run: run a claim in a working copy"`

### Task 4: The batch record, its API, and the edit lock

**Files:**
- Create: `backend/src/reprocrowd/batches.py`, `backend/src/reprocrowd/schemas/batches.py`
- Modify: `backend/src/reprocrowd/api/app.py`, `backend/src/reprocrowd/api/models.py`, `backend/src/reprocrowd/api/problems.py`, `backend/src/reprocrowd/schemas/__init__.py` (export)
- Test: `backend/tests/test_batches_api.py`

**Interfaces:**
- Produces:
  - `ClaimBatch` (`jobs/claim-batches/<bt-…>.json`): `id`, `mode: "serial" | "parallel"`, `concurrency: int` (1–8), `settings: dict` (Phase 1's claim-run settings: `template`, `profile`, `allow_exec`, `instructions`, `skip_agent`), `claims: list[BatchClaim]` with `BatchClaim(claim: str, state: "waiting" | "running" | "done" | "removed", run: str | None, runs: list[str], outcome: ClaimRun status | None)`, `status: "running" | "paused" | "stopping" | "stopped" | "done"`, `pause_reason: "user" | "usage_limit" | "restart" | "prepare_failed" | None`, `resume_at: datetime | None`, `prepare_claim: str | None`, `report_error: str | None`, `created_at`, `updated_at`, `finished_at`.
  - `batches.active(pkg) -> ClaimBatch | None`; `batches.ensure_no_batch(pkg)` raising `409 batch_running` with the copy above.
  - Routes: `GET /packages/{pkg}/batches:options` → `{git: bool, concurrency: {min: 1, max: 8, default: 3}}` (`git`: git is installed and the package has a repository) · `POST /packages/{pkg}/batches` (body `{claims, mode, concurrency, settings}`; 201) · `GET /packages/{pkg}/batches` (newest first) · `GET …/batches/{id}` · `POST …/batches/{id}:pause` · `POST …/batches/{id}:resume` · `POST …/batches/{id}:stop` · `DELETE …/batches/{id}/claims/{claim}` (only while that claim is `waiting`). Problems: `batch_running`, `batch_finished`, `claim_not_waiting`, `git_unavailable` (parallel without git), `claim_not_runnable` (a claim not ticked/testable at create).
  - The lock: one FastAPI dependency (or middleware) applied to the `api` router that calls `ensure_no_batch` for every non-GET request on `/packages/{pkg}…` except the batch routes and a `PATCH …/claim-runs/{id}` whose body has only `reported`.
  - In this task `POST /batches` only creates the record (`running`, all claims `waiting`); Task 5 starts its scheduler.

- [ ] **Step 1: Write the failing tests:**
  - `test_create_and_read_batch`; `test_second_batch_refused` (`batch_running`); `test_parallel_needs_git` (`gitrepo.available` → False ⇒ `git_unavailable`); `test_concurrency_bounds` (0 and 9 → 422).
  - `test_lock_refuses_every_write`: with an active batch, parametrized over at least `PATCH /claims/C1`, `POST /targets`, `PUT /compare-settings`, `PUT /script`, `POST /jobs`, `PUT /report`, `POST /inputs`, `DELETE /packages/{pkg}` → each 409 `batch_running`, the package's files unchanged; `GET /claims` → 200.
  - `test_lock_allows_reported_patch_and_batch_routes`.
  - `test_lock_lifts_when_stopped`: `:stop` on a batch with no running claims → `stopped`; `PATCH /claims/C1` → 200.
  - `test_remove_waiting_claim`; removing a `running`/`done` one → `claim_not_waiting`.
- [ ] **Step 2: Run** — expect FAIL.
- [ ] **Step 3: Implement.** Writes hold `pkg.locked()`. Regenerate schemas.
- [ ] **Step 4: Run** `uv run pytest -q` — expect all pass.
- [ ] **Step 5: Commit** `git commit -m "batches: the batch record, its API, and the edit lock while one is active"`

### Task 5: The scheduler — serial batches

**Files:**
- Modify: `backend/src/reprocrowd/batches.py`, `backend/src/reprocrowd/api/app.py` (startup hook)
- Test: `backend/tests/test_batches_serial.py`

**Interfaces:**
- Consumes: Phase 1's per-claim steps (`claimruns.create`, `scripts.write(…, on_modified="refuse")`, `codegen.start(…, claim, claim_run)`, `run.start(…, claim, claim_run)`), `report.build` (whatever `PUT /report` calls), `claimruns.patch(reported=True)`.
- Produces: `batches.kick(pkg, batch_id)` — advances the batch: called after create, from every claim job's finish hook (via `claimruns.hooked`'s `after`), on resume, and by a 5-second timer thread per active batch (it also fires `resume_at`). One claim's steps run as Phase 1's `runClaim` does, in the backend: record → script → codegen (unless `skip_agent`) → run; a failed step ends that claim (its record ended as Phase 1 does) and the next starts.
  - **Prepare first:** when the preparation file (`prepare.py` / `prepare.R`) has actionable TODO markers at the time the batch starts its first claim, that claim is `prepare_claim` and no other claim starts until it is done. If it does not succeed, the batch pauses `prepare_failed`.
  - **End:** when no claim is waiting or running: if any claim's run job started, rebuild the report (a `results_missing` refusal is not an error; any other error goes to `report_error`), mark the succeeded claims' records `reported`, status `done`.
  - **Interrupted in the package itself** (serial, concurrency 1, or the prepare claim): before restarting it, restore its claim file (and the preparation file for the prepare claim) from its record's codegen `commit_before` with `git checkout <commit> -- <paths>` (no git: leave as is).
  - `startup(app)`: on service start, for every package with an active batch: claim runs still `running` → reconciled `interrupted` and their claims back to `waiting`; `worktrees.prune`; the batch → `paused` with `pause_reason: "restart"`.

- [ ] **Step 1: Write the failing tests** (fake agent `ok`, three ticked claims):
  - `test_serial_batch_runs_all_in_order`: create serial → wait (helper polling `GET /batches/{id}` ≤ 60 s) → `done`, three claim runs `succeeded` in order C1, C2, C3, `results.json` has all rows, the report rebuilt once.
  - `test_failed_claim_moves_on`: C2's fake agent fails → C2 `failed`, C3 still runs, batch `done`.
  - `test_runs_without_a_window`: nothing polls the API between create and the end — the test only sleeps, then reads the final record — still `done`. (Review Focus 1.)
  - `test_prepare_first`: `prepare.py` with a TODO → C1's codegen job starts and finishes before any job for C2 exists.
  - `test_prepare_failure_pauses`: the prepare claim fails → batch `paused` / `prepare_failed`, C2 and C3 `waiting`.
  - `test_restart_reconciles`: simulate a restart (stop the scheduler thread, mark a claim run's job interrupted, call `startup`) → batch `paused` / `restart`, that claim `waiting`, its record `interrupted`.
- [ ] **Step 2: Run** — expect FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest -q` — expect all pass.
- [ ] **Step 5: Commit** `git commit -m "batches: the scheduler runs claims one after another in the backend"`

### Task 6: Parallel claims in worktrees, and applying them

**Files:**
- Modify: `backend/src/reprocrowd/batches.py`
- Create: `backend/src/reprocrowd/apply.py`
- Test: `backend/tests/test_batches_parallel.py`

**Interfaces:**
- Consumes: Tasks 2–5.
- Produces: in `parallel` mode with `concurrency > 1`, after the prepare claim (which runs in the package), each claim runs in `worktrees.create(pkg, <claim-run id>)` with its codegen and run jobs given `work=`. `apply.apply_claim(pkg, wt: Package, rec: ClaimRun, prepare: bool) -> ApplyResult` under `pkg.locked()`:
  1. **Allowed set check:** the codegen job's `changed_files` must be within {`claims/<claim>.<ext>`, the preparation file when `prepare`, `datapackage.json`, `claims.json`, `results_schema.json`}; anything else → the claim's record ends `failed` with `changed files outside its claim: {paths}` and nothing is applied.
  2. Copy the claim file (and the preparation file when `prepare`) into the package.
  3. Merge the claim's rows from the worktree's `outputs/results.json` into the package's, by Phase 1's rules (`run._claim_targets`, all-or-none); copy other new files under the worktree's `outputs/` that the package doesn't have.
  4. In the package: `files.sync`, `scripts.mark_revised` for the claim when its codegen succeeded, `claims.record_run(pkg, run_job, [claim])`.
  5. `gitrepo.commit_paths(pkg, f"Claim {claim} (claim run {rec.id})", <the paths above + datapackage.json + claims.json + outputs/>)`; the record's `commit` becomes this commit.
  6. `worktrees.remove`.
  A failed claim is applied minus step 3. A stopped or interrupted claim is not applied; its worktree is removed.

- [ ] **Step 1: Write the failing tests** (fake agent `ok`, four claims, concurrency 2):
  - `test_two_at_a_time`: at most 2 claim jobs running at any poll; all four `succeeded`; `results.json` has all rows; four commits titled `Claim C… (claim run …)`, each containing only its own claim file among `claims/`. (Review Focus 2: assert that commits for claims finishing within 100 ms of each other both landed.)
  - `test_outside_changes_fail_the_claim`: a fake agent that also edits `prepare.py` after prepare is done → that claim `failed` with `changed files outside its claim: prepare.py`; the package's `prepare.py` unchanged.
  - `test_failed_claim_keeps_its_file_not_rows`.
  - `test_stopped_claim_applies_nothing`: `:stop` while two run → both `stopped`, package unchanged, `git worktree list` only the package, batch `stopped`.
  - `test_files_at_commit_still_work`: `GET /files/claims/C2.py?at=<C2 record's commit>` returns C2's code.
- [ ] **Step 2: Run** — expect FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest -q` — expect all pass.
- [ ] **Step 5: Commit** `git commit -m "batches: run claims in parallel worktrees and apply each to the package"`

### Task 7: Pause, resume, stop, and the usage limit

**Files:**
- Modify: `backend/src/reprocrowd/batches.py`
- Test: `backend/tests/test_batches_pause.py`

**Interfaces:**
- Consumes: Task 1's `limits.detect`.
- Produces:
  - `:pause` (user): no new claim starts; running claims finish; status `paused` / `user`.
  - `:resume`: status `running`, `pause_reason`/`resume_at` cleared, `kick`.
  - `:stop`: status `stopping` while running claims are cancelled (their records `stopped`), then `stopped`; waiting claims stay `waiting` (never started).
  - Usage limit: when a codegen job of a batch claim fails and `limits.detect` matches, the batch pauses `usage_limit` with `resume_at = reset_at` (None when unknown); every other running claim of the batch is cancelled and its record ended `interrupted` with error `Paused: will restart`; all of them go back to `waiting` at the front, in their original order; their worktrees are removed (package-run claims are restored per Task 5). The timer resumes the batch at `resume_at`.

- [ ] **Step 1: Write the failing tests:**
  - `test_usage_limit_pauses_and_resumes`: three claims, concurrency 3, C2's agent is the `limit` profile with `FAKE_RESET=now+3` → batch `paused` / `usage_limit` with `resume_at`; C1, C2, C3 records `interrupted` (none `failed`); claims back to `waiting` as C1, C2, C3; no worktrees; after ~5 s the batch is `running` again, and with the agent switched to `ok` all three end `succeeded`, each with two records (the interrupted one and the new one) in `BatchClaim.runs`. (Review Focus 3.)
  - `test_usage_limit_without_time_waits_for_resume`: no reset time → stays `paused` until `:resume`.
  - `test_user_pause_lets_running_finish`.
  - `test_stop_while_paused`.
- [ ] **Step 2: Run** — expect FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest -q` — expect all pass.
- [ ] **Step 5: Commit** `git commit -m "batches: pause, resume and stop; pause on the usage limit and resume at its reset"`

### Task 8: The launcher creates a batch; the window's queue goes

**Files:**
- Modify: `src/renderer/repro/runlauncher.ts`, `src/renderer/repro/claims.ts`, `src/renderer/types.ts` (`ClaimBatch`, `BatchClaim`)
- Delete: `src/renderer/repro/runqueue.ts` (move `writeScript` and `errorText` into `runlauncher.ts`)
- Test: `test/e2e.mjs`

**Interfaces:**
- Produces: `LaunchOptions` gains `mode: "serial" | "parallel"` and `concurrency: number`. The launcher enables *In parallel* (disabled with the no-git note when Task 4's `GET …/batches:options` says `git: false`), shows `How many at once` (number input 1–8, default 3, remembered with the other launcher choices) only for *In parallel*. Run: `writeScript` (the edited-script question) → `POST /batches` → switch to the runs view. `ClaimsStep.launch` refuses while `GET /batches` shows an active one, with the lock copy.

- [ ] **Step 1: Update the e2e:** the launcher's *In parallel* is enabled; choosing it shows `How many at once` with value 3; Phase 1's "two claims, one after another" scenario now goes through a batch (assert `GET /batches` has a `serial` batch that ends `done`).
- [ ] **Step 2: Implement.** Remove every `runqueue` import. Until Task 9 replaces them, `claims.ts` passes the run view: `queued: () => []`, `stopQueue` → `POST …/batches/{active id}:stop`, and `stop(id)` → cancel the record's live job (`DELETE …/jobs/{id}`, the logic of Phase 1's `stopRun`, moved into `claims.ts`).
- [ ] **Step 3: Run** `npm run typecheck && npm run build` — expect clean; then `npm run test:e2e` — expect pass.
- [ ] **Step 4: Commit** `git commit -m "launcher: run claims as a backend batch, one after another or in parallel"`

### Task 9: The run view follows the batch

**Files:**
- Modify: `src/renderer/repro/runview.ts`, `src/renderer/repro/claims.ts`, `src/renderer/wizard.ts` (lock banner), `src/renderer/style.css`
- Test: `test/e2e.mjs`

**Interfaces:**
- Consumes: the batch routes; `ClaimBatch`.
- Produces: `RunViewCtx` loses `queued`/`stop`/`stopQueue` and gains `batch(): ClaimBatch | undefined` (the active or latest batch, refreshed on each poll). The run view:
  - **Batch bar** above the tabs while a batch is active or ended in this session (copy above), with a progress bar (done / running segments), buttons wired to `:pause` / `:resume` / `:stop`.
  - **Tabs (option B):** a tab for each claim run the batch has started (running first, then ended, each group in batch order), opened automatically as the batch starts them; the label is the claim ID with its dot; tooltip the claim's text (`Paused: will restart` for an interrupted run whose claim is waiting again). One `{n} waiting ▾` tab while claims wait; its menu lists them in order, each with `Take out of the batch` (`DELETE …/claims/{claim}`).
  - Phase 1's `Stop this claim` stays for a single run when no batch is active; `Stop queue` is removed (the bar's `Stop` replaces it).
  - **Lock:** while a batch is active the wizard shows the banner `A batch is running — pause or stop it to edit.` on every step, and the claims view's edit controls and `Run claims…` are disabled; a refused write (`batch_running`) shows the same text.
- [ ] **Step 1: Update the e2e:**
  - A parallel batch of 3 claims at 2 at a time with the `ok` fake agent: the bar reads `Running 3 claims · 2 at a time · …`; at most 2 tabs have a running dot at any check; a `1 waiting ▾` tab appears while one waits; the batch ends `done` and the claims view shows each claim's result.
  - Labels are IDs only: every `.rv-tab .rv-label` matches `/^C\d+(\.\d+)?$/`.
  - Lock: while that batch runs, the banner shows and editing a claim's notes is refused with the lock text.
  - Usage limit: a batch using the `limit` fake profile (FAKE_RESET far away) shows `Paused: usage limit — resumes at …` with `Resume now`; `Stop` ends it `stopped`, the banner goes.
- [ ] **Step 2: Implement.**
- [ ] **Step 3: Run** `npm run typecheck && npm run build && npm run test:e2e` — expect pass.
- [ ] **Step 4: Commit** `git commit -m "run view: the batch bar, ID tabs with a waiting tab, and the edit lock"`
