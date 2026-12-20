# Monthly model benchmark review

ReproCrowd uses one general [Artificial Analysis Intelligence Index](https://artificialanalysis.ai/models/) extract per list. The [alpha decision](https://github.com/forrtproject/reprocrowd-app/issues/80) sets an inclusive reference of GPT-6.2 Sol at medium reasoning effort. No internal evaluations or custom weights enter this comparison. The [contract](contracts.md#schema-kinds-and-versions) explains how readers preserve historical decisions.

## Prepare a private candidate

Use a private directory outside Git with restricted permissions. Keep the key, dated responses, mapping review and candidate there. The maintainer tool runs separately from the app. It uses only the paginated [free language models endpoint](https://artificialanalysis.ai/data-api/docs/reference). The key file contains just the key. Run from the repository root with a fresh destination each month.

```sh
umask 077
private="$HOME/.local/share/reprocrowd-benchmark"
mkdir -p "$private"
extract="$private/$(date -u +%F).json"
uv run --project backend python backend/tests/refresh_benchmark.py "$extract" --key-file "$private/key"
```

For an existing authorised extract, run the same command without `--key-file`. The JSON object contains `source` (the exact free endpoint URL), `extract_date` (UTC date in `YYYY-MM-DD` format) and `pages` (the original ordered response objects, preserving decimal precision). Never join pages from different captures. Use the endpoint’s numeric index version. It identifies the major and minor version only. If the endpoint changes the version format, pause for review. Check the capture date, final page, row count and any changes in coverage against the original source. Pagination alone cannot establish that the last page contains every row.

Review all rows privately. Verify the creator, release, variant, effort and exact provider spellings against provider documentation. Record the support for each mapping and unresolved configurations alongside the private review. Include all verified configurations, including ones below the reference. Never infer effort from a family, transfer a score to a different snapshot, or treat the high default as medium. Unresolved identities stay unknown. A score of zero is a score. A missing or null score is unknown.

Write a private `review.json` with these fields.

- `extract_sha256` and `row_count` bind the review to the inspected capture. The tool prints both after validation.
- `list_version` is a new ReproCrowd identifier such as the review date.
- `unresolved` maps each unmapped row ID to a short reason. Every row must be accounted for once.
- `configurations` lists the reviewed mappings. Each object carries `id`, `name`, `slug` and `creator` (the row’s `model_creator.name`), plus the exact ReproCrowd `model`, `effort` and optional `aliases` array. Use lower-case model IDs. An alias must name the same release across efforts. Include it on each effort row for which the mapping is verified. The reference must identify OpenAI’s GPT-6.2 Sol (medium) and map to `gpt-6.2-sol` with `medium`. If its source naming changes, investigate before updating the identity check.

```sh
uv run --project backend python backend/tests/refresh_benchmark.py "$extract" --review "$private/review.json"
```

Inspect the sibling `.candidate.json` privately. Compare the decisions, additions, omissions and mapping changes against the last list. A failed check, incomplete capture, missing reference or unexplained change requires investigation. Retain the last valid release. No command replaces a published list.

## Release separately

Check the [applicable terms](https://artificialanalysiscdn.com/legal/ProDataPlatformTerms.pdf) and the account’s permissions before releasing any decisions. Internal analysis alone does not establish permission to publish a machine-readable list. Never commit or distribute the private files, raw data, scores or ranks. Once authorised, append only the approved ReproCrowd decisions and source metadata as a new `RecommendationList` in `PUBLISHED` in `backend/src/reprocrowd/vetted_models.py`. Use the candidate’s validated structure, review the diff, document coverage and rationale, and run the offline suite. Historical lists must remain intact.

Source: [Artificial Analysis (artificialanalysis.ai)](https://artificialanalysis.ai/). ReproCrowd chooses the threshold and recommendations independently. Artificial Analysis has not endorsed them. Future task-specific accuracy and stability studies are tracked in [issue 198](https://github.com/forrtproject/reprocrowd-app/issues/198) and [issue 162](https://github.com/forrtproject/reprocrowd-app/issues/162).
