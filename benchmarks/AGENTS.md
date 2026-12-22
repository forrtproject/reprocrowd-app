# Benchmarks guide

For changes in `benchmarks/`. The [root guide](../AGENTS.md) applies too. Copy [`TEMPLATE.md`](TEMPLATE.md) for a new benchmark. The folder listing is the index, so adding a benchmark changes no shared file.

## What goes here

- **Two files per benchmark:** `<name>.md` (the write-up, with the template's headings) and `<name>.py` (the script that runs it; another language is fine if the setup needs it).
- **Name:** `YYYY-MM-DD-<what-is-compared>`, such as `2026-12-22-target-recipes-by-effort`, with the date the script was first committed. Don't rename it later.
- **Nothing else.** No raw outputs, packages, paper text or answer keys. The script takes the answer key's path as an argument, and the write-up gives the key's SHA-256.
- **Complete runs only.** An entry needs a complete run of the evaluation from its script. One-off attempts, and debugging done before that run, don't qualify.
- **Post early.** Once a setup has run properly from start to finish, open a PR promptly, with status `preliminary` if its setup or conclusions may still change, so that the team knows about it and can give feedback.
- **Nothing private.** No credentials, personal details, private data or paths from your computer. Name a person who checked something by role or, if they agree, by GitHub login. Follow each paper's licence, and quote no more of it than a result needs.

## Check earlier benchmarks first

Before designing a benchmark, read the earlier ones on the same question or part of the workflow ([list them](README.md#list-the-benchmarks) from up-to-date `main`), and the open PRs that add one:

```sh
gh pr list --limit 200 --json number,title,files --jq '.[] | select(any(.files[]; .path | startswith("benchmarks/"))) | "\(.number) \(.title)"'
```

Build on what they showed and don't repeat them without a reason. A larger sample after a pilot, a replication, or a new model or set of papers is a good reason. The write-up's "Earlier benchmarks" part must link the related ones and say what they showed and what this one adds. If there are none, it says "none found" and what was searched.

## Supervision label

Every write-up starts, directly under its title, with the template's `- Supervision:` and `- Status:` lines. Keep their form exactly, because the [listing command](README.md#list-the-benchmarks) searches for them. `Supervision` has one of the two labels below. It says what a reader can rely on, so when unsure, use `Fully autonomous`.

**`Human supervised`**: a person did or checked all three parts below, in the version that is reported.

1. **Reference data:** compared every item with its source, such as the paper.
2. **Adjudication:** decided, or looked at the evidence and confirmed, every score that a fixed rule in the script didn't decide. If the script's rules decide every score, write "none needed"; the other two parts still apply.
3. **Final write-up:** read all of it, compared its numbers with the script's output and agreed with its conclusions.

**`Fully autonomous`**: everything else, even if a person did or checked one or two of the parts.

These don't count as checking:

- starting or watching the run, writing the prompt, or approving the plan, the spending or the PR's merge
- checking a sample or skimming (say so in the write-up, with the sample's size)
- a review by a model, whichever one it is, or an agent's statement that a person checked

Below these lines, the template's table says who did and who checked each part: a person, or which model. Fill it in for every benchmark, so that mixed cases are clear. A change to a checked part undoes its check until a person checks the change. Agents never change a label to `Human supervised` unless a person has told them, for that benchmark, that they checked each part.

## The script

One command runs the whole evaluation, from the inputs to the reported numbers, including scoring and the results table. Results put together by hand, from separate runs or across a conversation with a model don't qualify. If people adjudicate, the script writes out the cases to decide, takes the file of decisions as an argument and does the rest when the command is run again.

The script must:

- **Ask for live calls explicitly.** Without `--live` it makes no model calls and says what it would run. Agents need a person's authorisation for each live evaluation. It never runs in CI, and no test imports it.
- **Stop at a limit.** It requires a maximum spend, or a maximum number of calls for subscription sign-ins, and counts earlier attempts towards it when it resumes. Follow the billing safeguards in ["Live provider checks"](../docs/contracts.md#live-provider-checks-explicit-never-in-ci).
- **Resume.** Running the same command again reuses finished work only if its inputs, settings and versions are the same. Try this once without `--live` before the first live run.
- **Record versions:** the app commit (refuse uncommitted changes), the script's own commit, provider CLI versions, models, effort, recipe codenames, and the SHA-256 of each input and answer key.
- **Report everything.** Failed, excluded and unfinished cases appear in the results, with the spread between repeats. It never drops or retries a case silently.
- **Write outside Git,** to a folder given as an argument or to `test-output/`.

While it runs, leave its checkout alone, because the script reads the app's code from there. Edit and switch branches in another worktree.

Fix the metrics and exclusion rules before the first live run: commit the script first, run it from that commit, and add the write-up in a later commit. The write-up copies the script's table unchanged. Neither the script nor any check reads the write-up, because [docs are never an input](../AGENTS.md#what-not-to-break).

## Evidence

Package runs live in [forrtproject/reprocrowd-pilots](https://github.com/forrtproject/reprocrowd-pilots), never here. Submit them as [GitHub pilots](../docs/contracts.md#github-pilots-and-output-licences), which publishes them, so agents need a person's authorisation for that too.

- **Link each run's release** in that repository (`…/releases/tag/<reproduction-id>-<run-key>`). Published releases there can't be changed. Don't link only the issue, whose content can change, or the submitter's fork.
- **Link files in a repository by commit** (`…/blob/<full commit SHA>/<path>`), never by branch.
- If a run has no release, for example because it only extracted targets or its paper can't be shared, say so and why.
