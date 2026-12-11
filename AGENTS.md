# ReproCrowd

## Alpha posture

This project is in **alpha**. Fix awkward names, schemas, stored IDs, API shapes, and designs at the root rather than preserving compatibility shims or layering display-only labels over poor identifiers. Update backend models, exported schemas, CLI, and desktop UI together so every layer speaks the same names.

## Unwritten conventions

- **Generated contracts:** After editing package schemas, run `uv run --project backend reprocrowd-schemas export backend` and verify with `uv run --project backend reprocrowd-schemas check backend`. Generate the Markdown schema reference and OpenAPI snapshot locally with `uv run --project backend reprocrowd-schemas docs backend`.
- **Architecture & policy contracts:** Read `docs/contracts.md` when changing Track A/B semantics, verdict tiers, sandboxing, archiving, pilot submission, or provider profiles.
- **Cross-repo pilot copier:** `backend/src/reprocrowd/pilot_copy.py` is mirrored in `forrtproject/reprocrowd-pilots/.github/scripts/pilot_copy.py`; keep changes to verdict statuses or archived pilot artifacts in sync there.
