# ReproCrowd

Contributor and coding-agent guide for `forrtproject/reprocrowd-app`.

## Alpha posture

This project is in **alpha**. Fix awkward names, schemas, stored IDs, API shapes, and designs at the root rather than preserving compatibility shims or layering display-only labels over poor identifiers. Update backend models, exported schemas, CLI, and desktop UI together so every layer speaks the same names.

## Before you start

- **Check open PRs first** so you do not duplicate in-flight work.
- Check existing assignments. If authorised, assign an unclaimed issue to your human operator so others can see who is working on it.
- **Work on a dedicated branch** per issue/change (e.g. `issue/NNN-short-title`) and open a PR — never commit directly to `main`.
- **Use `git worktree`** when multiple agents work on the same local checkout at the same time.
- **Make atomic, bisectable commits.** Each commit should build cleanly and represent one logical step.

## Architecture map

### Source files (edit these)

| Path | Responsibility |
| --- | --- |
| `desktop/src/main/` | Electron main process (window lifecycle, backend spawning/shutdown, settings, profiles, updater, Docling helper) |
| `desktop/src/preload/` | Electron preload bridge (`window.reprocrowd`) |
| `desktop/src/renderer/` | Desktop UI (TypeScript + Vite, workflow steps under `desktop/src/renderer/repro/`) |
| `backend/src/reprocrowd/` | Python library (`library.py`, the public API), FastAPI service, `rc` CLI, schemas, runners/drivers, provenance, comparison, reporting, Zenodo/pilot submission |
| `backend/tests/` | Backend pytest suite, offline scenario (`scenario.py`), provider conformance fakes (`conformance/`) |
| `desktop/test/` | JS contract tests (`contracts.mjs`, `ensure-text.mjs`, `docling-version.mjs`), packaged `smoke.mjs`, live `e2e.mjs` |
| `desktop/scripts/` | Build (`build.mjs`), backend bundler (`bundle-backend.mjs`), Linux/macOS installer (`install.sh`), macOS signing (`sign-mac.sh`) |
| `docs/contracts.md` | Authoritative policy & architecture contracts (tracks, comparison, evidence, interpretive pass, providers, licences) |
| `desktop/resources/` | App icons and bundled example reproductions |

### Generated files

| Path | Committed? | How to update |
| --- | --- | --- |
| `backend/schemas/*.schema.json` | **Yes** — never hand-edit | Run `uv run --project backend reprocrowd-schemas export backend` (or `npm run schemas` in `desktop/`) and verify with `uv run --project backend reprocrowd-schemas check backend` |
| `backend/schemas/config-profiles.json` | **Yes** — never hand-edit | Written by the same `export` from the profile models in `config.py`; the desktop app is built with it and with `backend/src/reprocrowd/default-config.toml` (edit that one by hand) |
| `backend/schemas/frozen/<name>/<version>.schema.json` | **Yes** — written once by `export` for each new version, never edited or removed (CI checks) | Change a stored file's shape → bump its `schema_version` (prompt formats: their version in `SCHEMAS`) and run `export`; `check` fails on a shape change without a bump |
| `backend/src/reprocrowd/recipes/published/<task>/<codename>.json` | **Yes** — written once by `export` for each new extraction recipe, never edited or removed (CI checks) | Change a target or action prompt, its answer format or its adapter → add a new recipe with a new codename (see `recipes/__init__.py`); `check` fails when a published one changed |
| `backend/docs/schemas.md`, `backend/docs/openapi.json` | **No** (gitignored) | Generate the Markdown reference and OpenAPI snapshot locally with `uv run --project backend reprocrowd-schemas docs backend` |
| `desktop/build/`, `desktop/dist/`, `test-output/` (also under `desktop/`) | **No** (gitignored) — never commit | Rebuilt locally via `npm run build`, `npm run bundle-backend`, `npm run dist`, or test runs |

## Change workflow

1. **Read `docs/contracts.md`** before changing Track A/B semantics, verdict tiers, comparison/evidence rules, interpretive assessment, sandboxing, archiving, pilot submission, or provider profiles.
2. **Edit across all affected layers together** (Pydantic models/FastAPI routes, `rc` CLI, Electron main/renderer TypeScript, docs). Keep option explanations in UI help/tooltips rather than cluttering inline labels.
3. **Regenerate schemas and local documentation** after changing models or routes. Use the commands above.
4. **Add or update tests** covering the new behavior or bug fix.
5. **Run the offline checks** listed below before committing.
6. **Do not bump `desktop/package.json`'s `version`** in feature/fix PRs — versions are bumped only when cutting a release tag `v<version>`. The backend has its own version (`backend/pyproject.toml`, `reprocrowd.__version__`, `uv.lock`), raised once per release that changes `backend/`; the Release workflow fails if it wasn't.

## What not to break

- **Package schema parity:** `uv run --project backend reprocrowd-schemas check backend` must stay clean, and backend/CLI/UI field names must agree.
- **Deterministic vs. advisory outputs:** The optional assessments (`interpretation.json` and `descriptive.json`) must never alter deterministic `comparison.json` or `verdict.json`. Stale or mismatched assessments must stay excluded from reports, archives, and submissions.
- **Cross-platform & packaged-app assumptions:** Windows users do not necessarily have `bash` or `python3` on `PATH` (see `.github/workflows/release.yml`). Packaged apps enforce Electron fuses (`runAsNode: false`, `onlyLoadAppFromAsar: true`), so do not rely on loading unpackaged files outside `app.asar` / `extraResources`.
- **Process lifecycle & locking:** Quitting the app or cancelling/timing out a job must stop child processes cleanly without leaving orphaned backends or analysis runs. Package mutations must respect package locking.
- **Saved user data & settings:** Never break or silently wipe existing reproductions or `settings.json`.
- **Cross-repo pilot copier:** `backend/src/reprocrowd/pilot_copy.py` is mirrored in `forrtproject/reprocrowd-pilots/.github/scripts/pilot_copy.py`; keep changes to verdict statuses or archived pilot artifacts in sync there.
- **Docs are for people, never an input:** No code, test, build script or CI job may read data from documentation (`docs/`, READMEs, this file). Keep detailed specs, such as lists, version tables, thresholds and mappings, in a standalone machine-readable file (JSON or TOML, e.g. `backend/src/reprocrowd/vetted-models.json`) and maintain them only there. Code and tests load that file; docs explain it and link to it instead of repeating it.
- **Offline, zero-cost defaults:** Default test suites must run without network access, live LLM calls, or external deposits.

## Desktop UI conventions

Follow these in new desktop UI, and bring existing UI in line when you touch it.

- **A button that can't go ahead yet looks greyed out but stays pressable.** Mark it `aria-disabled="true"` (styled like a disabled button), not `disabled`. Pressing it shows a notice next to it that says why it can't go ahead and what to do, and the notice goes once that reason no longer applies. `createGate()` in `desktop/src/renderer/library.ts` (the New dialogs' Create) is the pattern. While an operation is running, its dialog may lock its fields if it shows progress and Cancel still works.
- **Show that a wait is a wait.** A status line for something that takes time, such as a network lookup or a check, carries a spinner while it runs (`busyLine()` and `.spinner`).
- **Grow downwards.** Dialogs and panels keep their top edge fixed (`dialog[open] { margin: 6vh auto auto; }` in `style.css`; never centre them vertically). Expanding, loading or changing content may move only what is below the element the person clicked.
- **Unexpected errors go in the banner** under the header (`reportProblem()` in `desktop/src/renderer/errors.ts`; `showError()` in `util.ts` sends a backend failure there), never in a pop-up or as raw text in the page.

## Supported Python versions

The backend follows [SPEC 0](https://scientific-python.org/specs/spec-0000/): it supports the Python versions released in the last three years, as the scientific Python libraries its users run alongside it do. Today that means Python 3.13 and later (`requires-python` in `backend/pyproject.toml`). The floor moves to 3.14 in October 2027.

- **Raise the floor on the SPEC 0 schedule**, in a PR of its own, and never as a side effect of a feature that wants newer syntax.
- **Lower it only when a user needs an older version.** Lowering breaks no one; raising does. So we don't promise versions ahead of demand.
- **Write code for the floor.** CI runs the backend tests on the floor version (`--python` in `.github/actions/setup-backend/action.yml`), which is the check that counts: static tools such as vermin miss some newer syntax and APIs.
- **An optional extra may need a newer Python** without raising the floor for everyone.
- **`backend/.python-version` is the development and bundled version, not the floor.** The desktop app ships its own interpreter, and `desktop/scripts/bundle-backend.mjs` reads this file. It may move ahead of the floor once the dependencies support the newer version; CI must then test both.

## Testing guidance

Install checkout dependencies once with `npm ci` (in `desktop/`) and `uv sync --project backend --locked` (at the repository root). Run `npm` commands in `desktop/` and `uv` commands at the root.

### Standard offline checks

Run `npm run typecheck` locally before opening a PR. In `.github/workflows/test.yml`, changes in `desktop/`, `backend/src/` or `backend/schemas/` trigger `desktop`, and changes in `backend/` (excluding `backend/README.md` and `backend/docs/`) or the example packages trigger `backend` and the Windows process checks. Changes in `.github/` or `.gitattributes` trigger both sets of checks. `macos-sandbox` runs focused sandbox and staging tests when a PR touches the sandbox code, its tests, the workflow or the shared backend setup. Pushes to `main` run all these checks. Merge when `ci-pass` succeeds. When a test starts reading another module's files, add them to that job's filter.

`.github/workflows/nightly.yml` runs the full backend suite on Ubuntu (with bubblewrap), macOS and Windows when `main` has changed since its last run, whatever that run's outcome, or whenever triggered manually.

```sh
npm run test:contracts
npm run build
uv run --project backend reprocrowd-schemas check backend
uv run --project backend pytest backend/tests -q -n auto --dist worksteal
```

### Additional targeted checks

- Run `npm run test:providers` to repeat the fake transport checks in `test_provider_conformance.py` and save a report in `test-output/providers/`.
- **Deterministic end-to-end offline scenario** (keeps inspectable artifacts in `test-output/paper-scenario/`): `npm run test:scenario` (run twice to confirm identical projections; `test_scenario.py` also runs this inside `npm run test:backend`).
- **Packaged app smoke test** (offline, isolated via temp `REPROCROWD_USER_DATA` and `REPROCROWD_UPDATES=off`): `node test/smoke.mjs [path/to/ReproCrowd]` (in `desktop/`).
- **Live checks** require explicit authorisation. Keep them out of CI and follow the billing safeguards in `docs/contracts.md`. After building, `npm run test:e2e` contacts OpenAlex. The provider and scenario examples below use a signed-in Codex CLI.

```sh
uv run --project backend python backend/tests/provider_smoke.py --live --profile codex
uv run --project backend python backend/tests/scenario.py --live --llm codex --agent codex
```

### Environment caveats to note

- The backend suite includes `test_scenario.py`. Its mutation check calls `python3 analysis.py`, so both the full suite and `npm run test:scenario` need `python3` on PATH. On Windows, a `py` launcher alone is insufficient.
- `desktop/test/docling-version.mjs` skips on Windows (its fake `docling` binaries are POSIX shell scripts).
- Descendant-process cancellation in `npm run test:providers` is checked on POSIX and skipped elsewhere.
- Some changes (native packaging, installers, OS-specific subprocess/sandbox behavior, live CLI providers) can only be verified on the target OS or real environment — state this explicitly rather than assuming it passed.

## Pull request expectations

- Keep PRs small, focused on a single issue/change, and reference the issue (e.g. `Closes #NNN`). Never negate GitHub closing keywords next to an issue number (e.g. `not closed: #NNN`, `does not close #NNN`, `doesn't fix #NNN`) — GitHub's parser ignores negation and auto-closes those issues on merge; use neutral phrasing like `Related: #NNN` instead.
- In anything posted to GitHub (issue bodies, comments, PR descriptions, review replies, commit messages), write `#N` only for a real issue or PR you mean to link. For numbered items inside a document (audit findings, list points), write "finding N" / "point N", never `#N`.
- Commit only source, docs, tests, and regenerated schema contracts (`backend/schemas/`). Keep local schema documentation and build outputs out of Git.
- Describe **what was tested** and **what could not be tested locally** (such as other OSes, installers, or live LLM providers).
- Add the **`build-all`** label on PRs that touch packaging, `desktop/package.json`/lock files, `desktop/src/main/`, `desktop/scripts/`, or backend dependencies so CI builds and smoke-tests Windows, macOS, and Linux installers before merge.
