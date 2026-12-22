<!-- Copy to YYYY-MM-DD-<what-is-compared>.md. Keep every heading, and the form of the Supervision and Status lines; write "None" or "Not applicable: why" instead of removing one. The rules are in AGENTS.md. -->

# Benchmark title

- Supervision: Fully autonomous
- Status: preliminary
- Date run: YYYY-MM-DD

<!-- Supervision: "Fully autonomous" or "Human supervised"; see "Supervision label" in AGENTS.md. Status: "preliminary", "final" or "superseded by [name](name.md)". Date run: first and last day if longer. -->

| Part | Done by | Checked by a person |
| --- | --- | --- |
| Reference data | person (role), or model | no, or: all items (role, date) |
| Adjudication | script's rules, person or model | no, none needed, or: all cases (role, date) |
| Final write-up | person (role), or model | no, or: yes (role, date) |

## Goal

- **Question:** what this measures, in one sentence.
- **Decision it informs:** what we would do differently depending on the answer.

### Earlier benchmarks

- **Related:** links to entries and open PRs, with what each already showed. Or "none found", with what was searched.
- **What this one adds:** for example a larger sample than the pilot, a replication, or a new model or set of papers, and why that is worth its cost.

## Setup

- **Papers:** DOI, version, licence and why each was chosen.
- **Models and effort:** exact model ID, reasoning effort, and provider CLI with its version.
- **Recipes:** codename for each task.
- **Repeats:** runs per paper and condition.
- **App commit:** full SHA, linked.
- **Reference data:** what it contains, who made it and how, who checked it, its SHA-256 and how to ask for it.
- **Metrics:** definitions, matching and exclusion rules, fixed before the first live run in commit (full SHA, linked).
- **Limit:** maximum spend or calls, and what was used.

### Command

The exact command, with placeholders for private paths. Link the script at the commit that ran. Keep the form that applies:

```sh
# subscription sign-in: limit the calls
uv run --project backend python benchmarks/<name>.py --live --max-calls <limit> --answer-key <path> --out <folder>
# metered API key: limit the spend, with the ledger from "Live provider checks" in docs/contracts.md
uv run --project backend python benchmarks/<name>.py --live --spend-ledger <path> --max-usd <limit> --answer-key <path> --out <folder>
```

## Results

The script's table, copied unchanged: each metric with its denominator, number of repeats and spread between them (say which: range, standard deviation or interval).

Then the answer to the question in a sentence or two, no stronger than the numbers allow.

### Failures and exclusions

Every failed, unfinished or excluded case, with its reason and how it was counted.

### Limitations

What the result doesn't show, such as few papers, papers that the models may have seen in training, or unchecked reference data.

### Evidence

A link to each run's release in [forrtproject/reprocrowd-pilots](https://github.com/forrtproject/reprocrowd-pilots), or why there is none.
