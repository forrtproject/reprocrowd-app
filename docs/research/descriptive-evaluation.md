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
- `ratings`: for each rated dimension, a list of accepted labels (`match`, `mismatch`, `uncertain`)

A dimension that is absent from `ratings` has no rating.

```json
{"dimensions": ["test", "variable", "transformation", "inference"],
 "papers": [{"paper": "example", "items": [
   {"id": "R1", "analysis": "Study 1 t-test on accuracy", "in_code": true,
    "ratings": {"test": ["mismatch"], "variable": ["match"], "inference": ["match", "uncertain"]}},
   {"id": "R2", "analysis": "Exploratory moderation", "in_code": false}]}]}
```

**Pairing** (`pairing.json`). For each paper:

- `pairs`: links between reference items and model rows (`D01`…). One item can link to several rows (a split analysis), and one row to several items (a grouped analysis).
- `code_only_pairs`: links between reference code-only items and model code-only items (`C01`…).
- `pending_review`: model rows nobody has reviewed yet. A paper with any is not scored.

The harness never matches rows and items by itself.

**Citation reviews** (`reviews.json`, optional). Each review records whether a cited passage or script range supports the judgement. It identifies the citation by paper, row, `paper`/`code`, dimension (or null for the row's own evidence) and 0-based index.

The harness rejects inconsistent inputs instead of guessing. It refuses duplicate papers, duplicate model row ids and citations reviewed twice. It also refuses ratings for dimensions not listed in `dimensions`, and pairings or reviews for papers missing from the reference.

## Rules

- **Split.** `DEVELOPMENT = {"bloy", "radtke"}`, the two papers #162 reserves. These papers, and any paper with `development_use` recorded, are never part of `held_out` estimates. `development` scores only them. Papers with unavailable or changed materials, papers with no check or pairing, and papers with rows awaiting review are listed as excluded, with the reason.
- **Reference states stay distinct.** A rated dimension (including `uncertain`, the thesis's 99) is scored. A dimension with no rating is counted as `no_rating` and never treated as a match. An item that is missing from code enters only the missing-from-code detection table.
- **Label mapping.** `match` → `consistent`, `mismatch` → `differs`, `uncertain` → `unclear`. The thesis's four dimensions map to `test`, `variable`, `transformation` and `inference`. `sample`, `coding` and `parameter_model` are reported as `not_annotated` until separate annotations exist.
- **Predicted columns.** These are the row's status on that dimension (`consistent`, `differs`, `unclear`), plus three more:
  - `not_assessed`: the paired row has no check on that dimension
  - `not_found_in_code`: the paired row says the analysis is missing from code
  - `not_inventoried`: the model listed no row for the item

  Unpaired items therefore stay in every denominator, so scores are never limited to cases both sides found. A split item takes the strongest status of its rows: differs > unclear > consistent, the app's own precedence.
- **Accepted labels (#198).** A prediction agrees with an item when it is one of the item's accepted labels.
  - Confusion-matrix rows are the accepted label sets, such as `consistent|unclear`, so nothing is collapsed.
  - Precision for `differs` or `unclear` counts a prediction as correct when the item accepts that label.
  - Recall counts only items whose sole accepted label it is. Items that also accept other labels are reported as `ambiguous`.
- **Metrics.** For each paper and pooled over the scored papers:
  - inventory recall and precision
  - code-only recall and precision
  - missing-from-code recall and precision
  - per dimension: agreement, the confusion matrix, `no_rating`, and precision and recall for `differs` and `unclear`
  - the rate of verbatim citations (machine-checked quote fidelity) and the reviewed citation accuracy

  Each proportion has its numerator, its denominator and a Wilson 95% interval. Both are null when the denominator is 0.
- **Frozen configuration.** The result lists each distinct configuration: policy, profile, model, effort, template, whether custom instructions were used, and budgets. It flags `mixed_configurations` and papers with incomplete coverage.

## Not done here

- **Stability.** Scoring repeated runs of the same inputs against each other is not implemented. Score each run separately for now.
- **Uncertainty.** Pooled Wilson intervals treat items as independent, but items cluster within papers. Read them next to the per-paper results. A paper-level (cluster) bootstrap would be the next step.
- **No real annotations.** The reference has not been built, and no independent review or adjudication has happened. No score has been computed for any real paper.

## Decisions for the team

1. **Accepted alternatives.** #198 asks for several accepted labels where humans agree that more than one is defensible. The benchmark repository's `model-gating/benchmark/SPEC.md` (gold v1.4) instead removed `acceptable_statuses`, so it keeps one label and holds unsettled cases. The harness supports both: a single-label reference is a special case. Which rule applies to descriptive references is a team decision.
2. **What `uncertain` means.** Treating the thesis's 99 as the expected answer `unclear` assumes that the rater's uncertainty marks a genuinely undecidable claim. If adjudication resolves 99s instead, the resolved label should replace them before scoring.
3. **Commented-out code.** #162 asks for a test that tells runnable steps apart from commented-out alternatives (the Bloy 90% removal checks). The decision rule lives in the prompt and policy (`reprocrowd-descriptive/3`), so changing it means a policy change. It is not part of this harness.
