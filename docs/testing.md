# Testing guide

The [root guide](../AGENTS.md#standard-checks) has the setup and the standard offline checks. As there, run `npm` commands in `desktop/` and `uv` commands at the repository root.

## What CI runs

In `.github/workflows/test.yml`, changes in `desktop/`, `backend/src/` or `backend/schemas/` trigger `desktop`, and changes in `backend/` (excluding `backend/README.md` and `backend/docs/`) or the example packages trigger `backend` and the Windows process checks. Changes in `.github/` or `.gitattributes` trigger both sets of checks. `macos-sandbox` runs focused sandbox and staging tests when a PR touches the sandbox code, its tests, the workflow or the shared backend setup. Pushes to `main` run all these checks. When a test starts reading another module's files, add them to that job's filter.

`.github/workflows/nightly.yml` runs the full backend suite on Ubuntu (with bubblewrap), macOS and Windows when `main` has changed since its last run, whatever that run's outcome, or whenever triggered manually.

Every nightly run also audits the desktop lockfile against the npm registry, including build and packaging dependencies. The audit runs even when `main` has stayed at the same commit and fails on moderate or higher findings. It uses the lockfile without installing packages.

## Pre-merge live verification

Run live checks locally before merging qualifying changes into `main`. GitHub Actions workflows stay offline (no live model calls, external credentials, or deposits in GitHub Actions).

### When live verification is required

Ask one question: **with the same inputs, could a live run now go differently, or record or conclude something different?** That covers what a model is sent, how its answer is used, which steps run, and what is stored or judged. If so, or if you can't tell, the gate applies. If the change only affects how outcomes that are already recorded are read, labelled or shown, it doesn't.

In detail, apply this gate to the aggregate diff entering `main` whenever it changes any of the following runtime behaviours (including via configuration defaults or dependencies):

- Provider invocation, model selection, permissions, environment, structured output, parsing, retries, cancellation, or token accounting.
- Model-facing prompts, recipes, schemas, context selection, extraction, mapping, code generation, or advisory assessments.
- Automated workflow orchestration, execution, sandboxing, staging, concurrency, caching, reuse, or recovery.
- Paper conversion or input preparation that changes what models or scripts receive.
- Comparison, evidence, verdicts, or reports when changing how live workflow outputs are consumed or judged.

Changes confined to documentation, tests, CI maintenance, styling, unrelated UI, status labels worked out from existing records, or mechanical refactors without runtime effects remain offline-only. A label that also decides what runs, is reused, or may be archived or submitted is not exempt.

Decide this yourself and write the answer with its reason on the PR, for example "Live check: not needed, only labels of recorded runs change". Don't leave it as an open question for the reviewer. Ask the human operator only when you can't tell, or for an exception to a check that is needed.

### Procedure

1. **Test once per integrated change.** For a single qualifying PR, verify that PR before merge. For coordinated multi-PR work, target component PRs at a short-lived `dev/<topic>` branch (reviewed and checked offline on each PR), update from `main`, and run live verification once on the integrated candidate PR into `main`.
2. **Agree on harnesses and reasoning effort.** Confirm with the human operator which installed CLI harnesses (`claude`, `codex`, `antigravity`, etc.) and reasoning effort to test for the affected workflows. Run provider smoke (`provider_smoke.py --live --profile PROFILE`) for provider, permission, or process-control changes, and fresh end-to-end workflow checks (`rc paper run` or the affected track) using synthetic fixtures that exercise every changed path.
3. **Follow billing and safety safeguards.** Use signed-in native subscriptions and synthetic fixtures by default. The smoke and scenario scripts enforce `live.refuse_api_billing` automatically; `rc paper run` and `rc serve` do not, so ensure API-billing environment variables are unset (or check the backend environment with `live.refuse_api_billing` before starting `rc serve`) and do not run metered profiles unless separately authorised and tracked under ["Live provider checks"](contracts.md#live-provider-checks-explicit-never-in-ci). External publication and changes to host security settings require separate authorisation.
4. **Inspect outcomes, not just exit codes.** Verify recorded verdicts, comparisons, assertions (including Track B mutation checks), coverage warnings, provenance, and evidence that each changed path actually ran. A skipped, cached, blocked, or incomplete step is not a pass.
5. **Record evidence on the PR.** Note the tested commit SHA and base, fixture, platform, CLI versions, models and efforts, isolation backend, outcomes, timings, and usage (without exposing credentials or private inputs). If functional changes land after testing, repeat the affected live checks before merge; documentation-only follow-ups may retain the prior evidence with an explicit note. If a provider is unavailable or an exception is needed, agree on it explicitly with the human operator and record it on the PR.

## Additional targeted checks

- Run `npm run test:providers` to repeat the fake transport checks in `test_provider_conformance.py` and save a report in `test-output/providers/`.
- **Deterministic end-to-end offline scenario** (keeps inspectable artifacts in `test-output/paper-scenario/`): `npm run test:scenario` (run twice to confirm identical projections; `test_scenario.py` also runs this inside `npm run test:backend`).
- **Packaged app smoke test** (offline, isolated via temp `REPROCROWD_USER_DATA` and `REPROCROWD_UPDATES=off`): `node test/smoke.mjs [path/to/ReproCrowd]` (in `desktop/`).
- **Live checks** run locally under the [pre-merge live verification gate](#pre-merge-live-verification) or on explicit request, following the billing safeguards in ["Live provider checks"](contracts.md#live-provider-checks-explicit-never-in-ci). After building, `npm run test:e2e` contacts OpenAlex. The provider and scenario examples below use a signed-in Codex CLI.

```sh
uv run --project backend python backend/tests/provider_smoke.py --live --profile codex
uv run --project backend python backend/tests/scenario.py --live --llm codex --agent codex
```

## Environment caveats to note

- CI's backend job has no R and no real Snakemake, so tests that need R are skipped there. Skip a new one the same way (`shutil.which("Rscript")`), test what you can without R, and run the R tests locally when you change R code.
- After a stored package file's schema version goes up, packages kept from earlier `npm run test:scenario` runs can't be changed any more, or don't open. Run it again, also after rebasing onto such a change.
- Offline checks run Snakefiles with `backend/tests/fake_snakemake.py`, a stand-in for Snakemake that needs only the Python standard library: `conftest.py` and `scenario.py` make `snakemake` that script, and the desktop checks install it as a `snakemake` command (`desktop/test/snakemake.mjs`). It covers what the template and the tests write, not all of Snakemake: run the real one when you change the Snakemake template. Reading the steps' wiring for the provenance graph (`code_dag.py`, `test_code_dag.py`) only scans `_targets.R` and `Snakefile` text, so it needs neither R nor Snakemake.
- `desktop/test/docling-version.mjs` skips on Windows (its fake `docling` binaries are POSIX shell scripts).
- Descendant-process cancellation in `npm run test:providers` is checked on POSIX and skipped elsewhere.
- Some changes (native packaging, installers, OS-specific subprocess/sandbox behavior, live CLI providers) can only be verified on the target OS or real environment — state this explicitly rather than assuming it passed.
