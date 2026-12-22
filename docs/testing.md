# Testing guide

The [root guide](../AGENTS.md#standard-checks) has the setup and the standard offline checks. As there, run `npm` commands in `desktop/` and `uv` commands at the repository root.

## What CI runs

In `.github/workflows/test.yml`, changes in `desktop/`, `backend/src/` or `backend/schemas/` trigger `desktop`, and changes in `backend/` (excluding `backend/README.md` and `backend/docs/`) or the example packages trigger `backend` and the Windows process checks. Changes in `.github/` or `.gitattributes` trigger both sets of checks. `macos-sandbox` runs focused sandbox and staging tests when a PR touches the sandbox code, its tests, the workflow or the shared backend setup. Pushes to `main` run all these checks. When a test starts reading another module's files, add them to that job's filter.

`.github/workflows/nightly.yml` runs the full backend suite on Ubuntu (with bubblewrap), macOS and Windows when `main` has changed since its last run, whatever that run's outcome, or whenever triggered manually.

## Additional targeted checks

- Run `npm run test:providers` to repeat the fake transport checks in `test_provider_conformance.py` and save a report in `test-output/providers/`.
- **Deterministic end-to-end offline scenario** (keeps inspectable artifacts in `test-output/paper-scenario/`): `npm run test:scenario` (run twice to confirm identical projections; `test_scenario.py` also runs this inside `npm run test:backend`).
- **Packaged app smoke test** (offline, isolated via temp `REPROCROWD_USER_DATA` and `REPROCROWD_UPDATES=off`): `node test/smoke.mjs [path/to/ReproCrowd]` (in `desktop/`).
- **Live checks** require explicit authorisation. Keep them out of CI and follow the billing safeguards in ["Live provider checks"](contracts.md#live-provider-checks-explicit-never-in-ci). After building, `npm run test:e2e` contacts OpenAlex. The provider and scenario examples below use a signed-in Codex CLI.

```sh
uv run --project backend python backend/tests/provider_smoke.py --live --profile codex
uv run --project backend python backend/tests/scenario.py --live --llm codex --agent codex
```

## Environment caveats to note

- CI's backend job has no R, so tests that need it are skipped there. Skip a new one the same way (`shutil.which("Rscript")`), test what you can without R, and run the R tests locally when you change R code.
- After a stored package file's schema version goes up, packages kept from earlier `npm run test:scenario` runs can't be changed any more, or don't open. Run it again, also after rebasing onto such a change.
- The backend suite includes `test_scenario.py`. Its mutation check calls `python3 analysis.py`, so both the full suite and `npm run test:scenario` need `python3` on PATH. On Windows, a `py` launcher alone is insufficient.
- `desktop/test/docling-version.mjs` skips on Windows (its fake `docling` binaries are POSIX shell scripts).
- Descendant-process cancellation in `npm run test:providers` is checked on POSIX and skipped elsewhere.
- Some changes (native packaging, installers, OS-specific subprocess/sandbox behavior, live CLI providers) can only be verified on the target OS or real environment — state this explicitly rather than assuming it passed.
