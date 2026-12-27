# Backend guide

For changes in `backend/`. The [root guide](../AGENTS.md) applies too. Paths and commands are relative to the repository root.

## Generated files

| Path | Committed? | How to update |
| --- | --- | --- |
| `backend/schemas/*.schema.json` | **Yes** — never hand-edit | Run `uv run --project backend reprocrowd-schemas export backend` (or `npm run schemas` in `desktop/`) and verify with `uv run --project backend reprocrowd-schemas check backend` |
| `backend/schemas/config-profiles.json` | **Yes** — never hand-edit | Written by the same `export` from the profile models in `config.py`; the desktop app is built with it and with `backend/src/reprocrowd/default-config.toml` (edit that one by hand) |
| `backend/schemas/frozen/<name>/<version>.schema.json` | **Yes** — written once by `export` for each new version, never edited or removed (CI checks) | Change a stored file's shape → bump its `schema_version` (prompt formats: their version in `SCHEMAS`) and run `export`; `check` fails on a shape change without a bump |
| `backend/src/reprocrowd/recipes/published/<task>/<codename>.json` | **Yes** — written once by `export` for each new extraction recipe, never edited or removed (CI checks) | Change a target or action prompt, its answer format or its adapter → add a new recipe with a new codename (see `recipes/__init__.py`); `check` fails when a published one changed |
| `backend/docs/schemas.md`, `backend/docs/openapi.json` | **No** (gitignored) | Generate the Markdown reference and OpenAPI snapshot locally with `uv run --project backend reprocrowd-schemas docs backend` |
| `desktop/build/`, `desktop/dist/`, `test-output/` (also under `desktop/`) | **No** (gitignored) — never commit | Rebuilt locally via `npm run build`, `npm run bundle-backend`, `npm run dist`, or test runs |

## Writing recipe descriptions

Write the `description` in [the recipe registry](src/reprocrowd/recipes/__init__.py) for a researcher choosing how to read a paper. Keep it to one or two short sentences.

- Lead with what the reader will get. Use a concrete example when the distinction is subtle, such as grouping an estimate with its confidence interval.
- Compare the choices for the same task side by side. Give similar choices parallel wording, then name the difference that matters, such as whether the model transcribes table cells or the app copies them from the parsed paper.
- Mention limits that affect the decision, including hidden inputs or findings split across sections. Avoid implementation shorthand, codenames, call counts and unsupported claims about speed or quality.
- Check the wording against the prompt, answer format, adapter and extraction code. Keep the description useful on its own even if the default changes.

Descriptions are display text outside the published digest. A wording edit alone keeps the codename. Changes to the prompt, answer format or adapter require a new recipe.

## Changes that reach further than they look

- **A new kind of model call:** record it under an existing `LlmCall.task` with a recipe of its own, as `passages.py` does. A new task raises the call record's schema version, which makes existing packages read-only at best.
- **The workflow templates' wiring** (`needs = list(...)` and `tar_target()` in [`backend/src/reprocrowd/templates/targets/`](src/reprocrowd/templates/targets/), `input:`/`output:` and rule names in [`backend/src/reprocrowd/templates/snakemake/`](src/reprocrowd/templates/snakemake/)) is what `code_dag.py` reads for the report's provenance graph. Change both together, with `test_code_dag.py`, and check the result on the bundled example's `_targets.R`.
- **Files in a package's `jobs/`:** a `.json` directly in it is read as a job record (only `automation.json` is exempt). Put other state in a subfolder.
- **The automation state's version** (`schemas/automation.py`) is also in `test_computational_automation.py`, `test_package_versions.py` (which needs a newer one) and `AutomationState` in `desktop/src/renderer/types.ts`.
- **The comparison policy or its result statuses** reach the schema and its old-version reader, verdict, report, revision and interpretation code, the desktop app, `docs/contracts.md` and these:
  - If older clients would go wrong, raise `API_VERSION` (`reprocrowd/__init__.py`) and `BACKEND_API` (`desktop/src/main/compat.ts`) together.
  - The bundled example has no regeneration command. Follow ["Schema kinds and versions"](../docs/contracts.md#schema-kinds-and-versions): run it again through the backend and raise `revision` in its `example.json`.
  - `pilot_copy.py` has a copy in forrtproject/reprocrowd-pilots. If you can't merge there, open the PR and tell your human operator that it is waiting.

## Supported Python versions

The backend follows [SPEC 0](https://scientific-python.org/specs/spec-0000/): it supports the Python versions released in the last three years, as the scientific Python libraries its users run alongside it do. Today that means Python 3.13 and later (`requires-python` in `backend/pyproject.toml`). The floor moves to 3.14 in October 2027.

- **Raise the floor on the SPEC 0 schedule**, in a PR of its own, and never as a side effect of a feature that wants newer syntax.
- **Lower it only when a user needs an older version.** Lowering breaks no one; raising does. So we don't promise versions ahead of demand.
- **Write code for the floor.** CI runs the backend tests on the floor version (`--python` in `.github/actions/setup-backend/action.yml`), which is the check that counts: static tools such as vermin miss some newer syntax and APIs.
- **An optional extra may need a newer Python** without raising the floor for everyone.
- **`backend/.python-version` is the development and bundled version, not the floor.** The desktop app ships its own interpreter, and `desktop/scripts/bundle-backend.mjs` reads this file. It may move ahead of the floor once the dependencies support the newer version; CI must then test both.
