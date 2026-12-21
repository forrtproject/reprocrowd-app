# Monthly model benchmark review

ReproCrowd uses [Artificial Analysis (artificialanalysis.ai)](https://artificialanalysis.ai/models/) as one source for its model recommendations. Its Intelligence Index supplies the general capability comparison. Provider documentation and CLI catalogues identify the specific releases and reasoning settings. ReproCrowd reviewers choose the reference and approve the mappings. The [alpha decision](https://github.com/forrtproject/reprocrowd-app/issues/80) sets an inclusive reference of GPT-6.2 Sol at medium reasoning effort. No internal evaluations or custom weights enter this comparison. The [contract](contracts.md#providers-small-profiles-one-process-contract) explains how readers preserve historical decisions.

## First reviewed list · 2026-12-20

The [bundled list](../backend/src/reprocrowd/vetted_models.py) covers 53 configurations. Of these, 26 meet the provisional benchmark and 27 fall below it. All other configurations remain unknown. The comparison uses Intelligence Index v5.1 from 20 December 2026. All three named default profiles meet the benchmark at high effort.

We checked the IDs against `codex debug models`, `agy models` and the [Claude Code picker](../desktop/src/main/models.ts). Two details matter when interpreting the results.

- For Claude Fable 5.2, Opus 5.5 and Sonnet 5.5, the comparison used the provider’s default fallback setting. ReproCrowd records the model and effort but cannot verify that an individual run used the same fallback policy. See Anthropic’s [effort](https://platform.claude.com/docs/en/build-with-claude/effort) and [fallback](https://platform.claude.com/docs/en/api/cli/beta/messages/create) documentation.
- Antigravity lists Gemini Helium without a version number. Only `gemini-helium-high` at high and `gemini-helium-xhigh` at xhigh were approved. Recheck these names against the provider catalogue at each refresh.

## Prepare a private candidate

Run from the repository root. Keep the dated responses, mapping review and candidate in a private directory outside Git. Set up that directory in your shell, then choose one of the two workflows below.

```sh
umask 077
private="$HOME/.local/share/reprocrowd-benchmark"
mkdir -p "$private" && chmod 700 "$private"
```

### Check an existing extract offline

Set `extract` to your authorised file. This path requires no key or network request.

```sh
extract="$private/2026-12-20.json"
uv run --offline --project backend python backend/tests/refresh_benchmark.py "$extract"
```

### Download a fresh extract

Only this workflow needs a key. Save just the key in `$private/key`. The maintainer tool uses the paginated [free language models endpoint](https://artificialanalysis.ai/data-api/docs/reference) and refuses to overwrite an existing extract.

```sh
extract="$private/$(date -u +%F).json"
chmod 600 "$private/key" &&
  uv run --project backend python backend/tests/refresh_benchmark.py "$extract" --key-file "$private/key"
```

### Review either extract

The JSON object contains `source` (the exact free endpoint URL), `extract_date` (UTC date in `YYYY-MM-DD` format) and `pages` (the original ordered response objects, preserving decimal precision). Never join pages from different captures. Use the endpoint’s numeric index version. It identifies the major and minor version only. If the endpoint changes the version format, pause for review. Check the capture date, final page, row count and any changes in coverage against the original source. Pagination alone cannot establish that the last page contains every row.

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

Artificial Analysis has not endorsed these recommendations. Future task-specific accuracy and stability studies are tracked in [issue 198](https://github.com/forrtproject/reprocrowd-app/issues/198) and [issue 162](https://github.com/forrtproject/reprocrowd-app/issues/162).
