# Scoring descriptive checks against human annotations (#162, #198)

This describes a research tool, not app policy. `backend/src/reprocrowd/descriptive_eval.py` scores `descriptive.json` files against a human reference. It is outside the app's workflow, schemas, reports and archives, and it defines no gold labels. People prepare the reference, the pairing and any citation reviews, and freeze them before scoring.

```sh
uv run --project backend python -m reprocrowd.descriptive_eval \
  --reference reference.json --pairing pairing.json --predictions runs/ --split held_out \
  [--citations reviews.json] [--json result.json]
```

`runs/` holds one `<paper>.descriptive.json` per paper, read through the app's `Descriptive` model.

The tests (`backend/tests/test_descriptive_eval.py`) use invented papers and labels only. Nothing in this repository comes from Wittmann's workbook, the CodeBot predictions, or any held-out paper.

## Inputs

**Reference** (`reference.json`). `dimensions` lists the dimensions that were annotated. Each paper has:

- `paper`: its key, such as the workbook sheet name
- `materials`: `as_cited`, `unavailable` or `changed`, with an optional `materials_note`
- `development_use`: any use in development before scoring
- `items`: the paper-driven inventory
- `code_only`: extra code the reference found, kept apart from paper claims

Each item has:

- `id` and `analysis`
- `in_code`: `false` means the reference judges the analysis missing from code
- `ratings`: for each rated dimension, one label using the app's status names (`consistent`, `differs`, `unclear`). A list of several accepted labels is allowed only when the reference explicitly gives alternatives; a one-element list is scored as that single label.

A dimension that is absent from `ratings` has no rating. The harness translates no rater codes: whoever prepares the reference converts the thesis's codes, and decides what each 99 becomes. Values such as `99`, `uncertain` or `match` are rejected.

```json
{"dimensions": ["test", "variable", "transformation", "inference"],
 "papers": [{"paper": "example", "items": [
   {"id": "R1", "analysis": "Study 1 t-test on accuracy", "in_code": true,
    "ratings": {"test": "differs", "variable": "consistent", "inference": ["consistent", "unclear"]}},
   {"id": "R2", "analysis": "Exploratory moderation", "in_code": false}]}]}
```

**Pairing** (`pairing.json`). For each paper:

- `pairs`: links between reference items and model rows (`D01`…). One item can link to several rows (a split analysis), and one row to several items (a grouped analysis).
- `code_only_pairs`: links between reference code-only items and model code-only items (`C01`…).
- `pending_review`: model rows nobody has reviewed yet. A paper with any is not scored.

The harness never matches rows and items by itself.

**Citation reviews** (`reviews.json`, optional). Each review records whether a cited passage or script range supports the judgement. It identifies the citation by paper, row, `paper`/`code`, dimension (or null for the row's own evidence) and 0-based index. A shared difference has its own citations, counted once. Use row `S01` for shared difference 1 and a null dimension.

The harness rejects inconsistent inputs instead of guessing. It refuses duplicate papers in the reference and pairing (ignoring case), repeated dimensions, repeated pairs, pairs that link the wrong kind of model item, `pending_review` ids that are malformed or not in the check, and citations reviewed twice. In scored papers it also refuses duplicate model row ids. It also refuses ratings for dimensions not listed in `dimensions`, and pairings or reviews for papers missing from the reference.

## Rules

- **Split.** `DEVELOPMENT = {"bloy", "radtke"}`, the two papers #162 reserves, matched regardless of case. These papers, and any paper with `development_use` recorded, are never part of `held_out` estimates. `development` scores only them. Papers with unavailable or changed materials, papers with no check or pairing, and papers with rows awaiting review are listed as excluded, with the reason.
- **Reference states stay distinct.** A rated dimension is scored. A dimension with no rating is counted as `no_rating` and never treated as a match. An item that is missing from code enters only the missing-from-code detection table.
- **Dimensions.** The thesis's four dimensions map to `test`, `variable`, `transformation` and `inference`. `sample`, `coding` and `parameter_model` are reported as `not_annotated` until separate annotations exist.
- **Shared differences.** For scoring, each affected analysis receives `differs` on the shared rule's dimension, even if its own step on that dimension is consistent or unclear. Each rated reference item contributes once per dimension, including when several affected rows map to it. This leaves the report's local statuses and single count for the shared rule unchanged.
- **Predicted columns.** These are the row's status on that dimension (`consistent`, `differs`, `unclear`), plus three more:
  - `not_assessed`: the paired row has no check on that dimension
  - `not_found_in_code`: the paired row says the analysis is missing from code
  - `not_inventoried`: the model listed no row for the item

  Unpaired reference items therefore stay in every recall denominator, and in-code items also in dimension agreement, so scores are never limited to cases both sides found. A split item takes the strongest status of its rows: differs > unclear > consistent, the app's own precedence. It counts as found in code when any of its rows finds it; a sibling row that reports `not_found_in_code` then lowers no score.
- **Precision is conditional.** Unpaired model rows lower only inventory precision (`D…` rows) or code-only precision (`C…` items). Missing-from-code precision counts predictions on paired reference items, and dimension precision counts predictions on paired, rated items that are in code. A model row the reference has no item for does not enter them.
- **Accepted labels (#198).** A single label is the default. When the reference explicitly lists alternatives, a prediction agrees with an item when it is one of them. A single-label reference is scored exactly as before.
  - Confusion-matrix rows are the accepted label sets, such as `consistent|unclear`, so nothing is collapsed.
  - Precision for `differs` or `unclear` counts a prediction as correct when the item accepts that label.
  - Recall counts only items whose sole accepted label it is. Items that also accept other labels are reported as `ambiguous`.
- **Metrics.** For each paper and pooled over the scored papers:
  - inventory recall and precision
  - code-only recall and precision
  - missing-from-code recall and precision
  - per dimension: agreement, the confusion matrix, `no_rating`, and precision and recall for `differs` and `unclear`
  - the rate of verbatim citations (machine-checked quote fidelity) and the reviewed citation accuracy

  Each proportion has its numerator, its denominator and a Wilson 95% interval. Its value and interval are null when the denominator is 0.
- **Frozen configuration.** The result lists each distinct configuration: policy, profile, model, effort, template, a short hash of any custom instructions, and budgets. It flags `mixed_configurations` and papers with incomplete coverage.

## Not done here

- **Stability.** Scoring repeated runs of the same inputs against each other is not implemented. Score each run separately for now.
- **Uncertainty.** Pooled Wilson intervals treat items as independent, but items cluster within papers. Read them next to the per-paper results. A paper-level (cluster) bootstrap would be the next step.
- **No labelling policy.** The harness sets no rules for building references: whether alternatives may be accepted (the benchmark's `model-gating/benchmark/SPEC.md`, gold v1.4, keeps one label), how rating 99 is resolved, and how commented-out code is judged are open questions in #162 and #198.
- **No real annotations.** The reference has not been built, and no independent review or adjudication has happened. No score has been computed for any real paper.
