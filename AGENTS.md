# ReproCrowd

Contributor and coding-agent guide for `forrtproject/reprocrowd-app`. This file holds what applies to every change. The rest is in the guides below.

## Read before you edit

Read the guide for each area you touch, before the first edit there. Not every agent loads nested guides by itself, so open them explicitly.

| When you | Read first |
| --- | --- |
| edit anything in `desktop/` | [`desktop/AGENTS.md`](desktop/AGENTS.md): desktop UI conventions |
| edit anything in `backend/`, or change a schema, prompt, recipe or Python dependency | [`backend/AGENTS.md`](backend/AGENTS.md): generated files, supported Python versions |
| add or change a benchmark, or report evaluation results | [`benchmarks/AGENTS.md`](benchmarks/AGENTS.md): supervision label, script and evidence rules |
| run more than the standard checks, make live calls, change CI, or see a check fail or skip on your system | [`docs/testing.md`](docs/testing.md): CI triggers, targeted and live checks, environment caveats |
| change a behaviour named in step 1 of the [change workflow](#change-workflow) | the matching sections of `docs/contracts.md` |

## Alpha posture

This project is in **alpha**. Fix awkward names, schemas, stored IDs, API shapes, and designs at the root rather than preserving compatibility shims or layering display-only labels over poor identifiers. Update backend models, exported schemas, CLI, and desktop UI together so every layer speaks the same names.

## Before you start

- **Check open PRs first** so you do not duplicate in-flight work.
- Check existing assignments. If authorised, assign an unclaimed issue to your human operator so others can see who is working on it.
- **Work on a dedicated branch** per issue/change (e.g. `issue/NNN-short-title`) and open a PR — never commit directly to `main`.
- For coordinated changes spanning multiple PRs, branch `dev/<topic>` from `main`, target component PRs there (reviewed and tested normally), and verify the integrated change once through its final PR to `main`. A single PR needs no additional branch.
- **Use `git worktree`** when multiple agents work on the same local checkout at the same time.
- **Make atomic, bisectable commits.** Each commit should build cleanly and represent one logical step.

## Architecture map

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
| `benchmarks/` | Evaluation write-ups, each with the script that runs it. Package runs are linked, not stored here |
| `desktop/resources/` | App icons and bundled example reproductions |

**Never hand-edit or remove generated files.** Those in `backend/schemas/` and `backend/src/reprocrowd/recipes/published/` are committed and written by `export` ([how to update each](backend/AGENTS.md#generated-files)). Never commit `desktop/build/`, `desktop/dist/`, `test-output/`, `backend/docs/schemas.md` or `backend/docs/openapi.json`.

## Change workflow

1. **Read the sections of `docs/contracts.md` that cover your change** ([how to find them](#contract-sections)) before changing Track A/B semantics, verdict tiers, comparison/evidence rules, interpretive assessment, sandboxing, archiving, pilot submission, or provider profiles.
2. **Edit across all affected layers together** (Pydantic models/FastAPI routes, `rc` CLI, Electron main/renderer TypeScript, docs). Keep option explanations in UI help/tooltips rather than cluttering inline labels.
3. **Regenerate schemas and local documentation** after changing models or routes. Run `uv run --project backend reprocrowd-schemas export backend`, `uv run --project backend reprocrowd-schemas check backend` and `uv run --project backend reprocrowd-schemas docs backend`; [`backend/AGENTS.md`](backend/AGENTS.md#generated-files) says when a version bump or a new recipe is needed.
4. **Add or update tests** covering the new behavior or bug fix.
5. **Run the offline checks** listed below before committing.
6. **Do not bump `desktop/package.json`'s `version`** in feature/fix PRs — versions are bumped only when cutting a release tag `v<version>`. The backend has its own version (`backend/pyproject.toml`, `reprocrowd.__version__`, `uv.lock`), raised once per release that changes `backend/`; the Release workflow fails if it wasn't.

## Contract sections

`docs/contracts.md` is authoritative but about 200 KB long, so don't load all of it. List its headings with `grep -n '^##' docs/contracts.md`, then read each section your change touches in full, and any section it refers to. Where the heading doesn't say it:

- **Verdict tiers:** "Computational verdict", under "Track A: original code".
- **Evidence:** both "Execution evidence" and "Three lifetimes of evidence".
- **Archives:** both "Shareable archives" and "Blocked reports, archives and redistribution".
- **Sandboxing:** no section of its own. Search for `sandbox` and `bubblewrap`; the rules are spread over the track, automation and provider sections.

## What not to break

- **Package schema parity:** `uv run --project backend reprocrowd-schemas check backend` must stay clean, and backend/CLI/UI field names must agree.
- **Deterministic vs. advisory outputs:** The optional assessments (`interpretation.json` and `descriptive.json`) must never alter deterministic `comparison.json` or `verdict.json`. Stale or mismatched assessments must stay excluded from reports, archives, and submissions.
- **Cross-platform & packaged-app assumptions:** Windows users do not necessarily have `bash` or `python3` on `PATH` (see `.github/workflows/release.yml`). Packaged apps enforce Electron fuses (`runAsNode: false`, `onlyLoadAppFromAsar: true`), so do not rely on loading unpackaged files outside `app.asar` / `extraResources`.
- **Process lifecycle & locking:** Quitting the app or cancelling/timing out a job must stop child processes cleanly without leaving orphaned backends or analysis runs. Package mutations must respect package locking.
- **Saved user data & settings:** Never break or silently wipe existing reproductions or `settings.json`.
- **Cross-repo pilot copier:** `backend/src/reprocrowd/pilot_copy.py` is mirrored in `forrtproject/reprocrowd-pilots/.github/scripts/pilot_copy.py`; keep changes to verdict statuses or archived pilot artifacts in sync there.
- **No runtime git dependency:** ReproCrowd never runs git to track, commit or undo changes in a package, and does not bundle git or dugite-native. Read what a job changed from content snapshots (`backend/src/reprocrowd/snapshot.py`), undo what an agent may not change from its backup outside the package, stage Track B work in a copy outside the project (`staging.py`) where no OS sandbox is available, and for revision proposals (otherwise it runs in the package folder with private paths masked), and record history in the app's own job records and provenance. A project's own `.git` folder is the user's: leave it untouched (it stays hidden from agents and runs, and out of staged copies).
- **Workflow code wires the steps:** In a recreation, the workflow code (`_targets.R`, `Snakefile`) alone says which step uses which. `actions.json` and `analysis_plan.json` are flat lists of what each step does, reads and computes, with no `depends_on`. Read step-to-step edges with `code_dag.extract()` (it scans the code, never runs it), and don't add ordering or dependency fields to those files, to the default action recipe (`actions/snowy-lilac-cove`) or to new ones. The older published action recipes (`actions/mossy-lantern` and the ones derived from it) still ask the model for `depends_on`: published recipes never change, so leave them intact. Their `depends_on` is ignored when the actions are read. Track A's edges stay its entrypoints' `depends_on` in `original_code.json`.
- **Docs are for people, never an input:** No code, test, build script or CI job may read data from documentation (`docs/`, READMEs, the agent guides). Shipping a README as a package's description (`readme` in `backend/pyproject.toml`) is fine. Keep detailed specs, such as lists, version tables, thresholds and mappings, in a standalone machine-readable file (JSON or TOML, e.g. `backend/src/reprocrowd/vetted-models.json`) and maintain them only there. Code and tests load that file; docs explain it and link to it instead of repeating it. Some older docs still repeat specs: fix those when you touch them.
- **Offline by default:** Standard development checks and GitHub Actions test suites stay offline (no live models, network services, or external deposits). Before merging into `main`, apply the [pre-merge live verification gate](docs/testing.md#pre-merge-live-verification) if a live run could now go differently, or record or conclude something different. Changes only to how recorded outcomes are read, labelled or shown don't need it. Say on the PR which it is and why.

## Standard checks

Install checkout dependencies once with `npm ci` (in `desktop/`) and `uv sync --project backend --locked` (at the repository root). Run `npm` commands in `desktop/` and `uv` commands at the root.

Run these offline checks before committing (`npm run build` includes the typecheck):

```sh
npm run test:contracts
npm run build
uv run --project backend reprocrowd-schemas check backend
uv run --project backend pytest backend/tests -q -n auto --dist worksteal
```

The full backend suite takes several minutes and needs `python3` on PATH. Run it in the background, and don't switch branches in a worktree while it or another agent is running there. A change only to documentation that CI [runs no checks for](docs/testing.md#what-ci-runs) doesn't need these checks. **Live checks** are required before merging qualifying runtime changes into `main`: see [`docs/testing.md`](docs/testing.md#pre-merge-live-verification).

## Pull request expectations

- Keep PRs small, focused on a single issue/change, and reference the issue (e.g. `Closes #NNN`). Never negate GitHub closing keywords next to an issue number (e.g. `not closed: #NNN`, `does not close #NNN`, `doesn't fix #NNN`) — GitHub's parser ignores negation and auto-closes those issues on merge; use neutral phrasing like `Related: #NNN` instead.
- In anything posted to GitHub (issue bodies, comments, PR descriptions, review replies, commit messages), write `#N` only for a real issue or PR you mean to link. For numbered items inside a document (audit findings, list points), write "finding N" / "point N", never `#N`.
- Commit only source, docs, tests, and regenerated schema contracts (`backend/schemas/`). Keep local schema documentation and build outputs out of Git.
- Describe **what was tested** and **what could not be tested locally** (such as other OSes, installers, or live LLM providers).
- Add the **`build-all`** label on PRs that touch packaging, `desktop/package.json`/lock files, `desktop/src/main/`, `desktop/scripts/`, or backend dependencies so CI builds and smoke-tests Windows, macOS, and Linux installers before merge.

## Merging

GitHub blocks neither failing checks nor open review threads, so check both yourself.

- **Merge only your own PRs**, unless told otherwise, once `ci-pass` has succeeded on the latest commit. Use a merge commit, so that atomic commits survive.
- **Verify qualifying runtime changes live before merge.** For changes covered by the [pre-merge live verification gate](docs/testing.md#pre-merge-live-verification), record passing live verification of the final candidate on the PR alongside `ci-pass` and resolved review threads (unless an exception is explicitly agreed with the human operator and recorded on the PR).
- **Resolve every review thread first.** Cubic's check can pass with findings open, so list what is open (`NNN` is the PR; add paging above 100 threads):
  ```sh
  gh api graphql -f query='{repository(owner:"forrtproject",name:"reprocrowd-app"){pullRequest(number:NNN){reviewThreads(first:100){nodes{id isResolved path}}}}}' --jq '.data.repository.pullRequest.reviewThreads.nodes[]|select(.isResolved|not)'
  ```
  Fix real problems, reply with the reason where you disagree, then resolve.
- **A neutral Cubic check means that the review was cancelled**, for example by a force-push. If no new review starts, comment `@cubic-dev-ai review`.
