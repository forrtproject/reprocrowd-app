---
name: reprocrowd
description: Run ReproCrowd's automated reproduction workflow on an existing package with `rc automation` (recreation or original code), up to the local report. Use when asked to reproduce a paper with ReproCrowd, run or resume its automated workflow, or explain an automation status.
---

# ReproCrowd automated workflow

`rc automation` drives the same backend coordinator as **Full AI** in the desktop app (the choice at the top of a check). The service runs each pass; `rc` only starts, follows and resumes it. Setup: `backend/README.md`. Contract: `docs/contracts.md#automated-workflow`.

## Boundaries

- **Scope:** an existing package with its paper parsed (an extraction) and its inputs added, as prepared in `backend/README.md` (`rc package create`, `rc fulltext add`, `rc extract parse`, `rc input add`). Prepare missing prerequisites only when the user asked for that.
- **Consent:** pass `--allow-execution` only after the user said, in this conversation, that the analysis may run on this machine. Ask them when a pass pauses with `execution_consent_required`. Consent covers one pass and is never stored.
- **Review:** a `targets_review` pause belongs to the person. Show them the targets (`rc target list PKG`), let them edit, and resume only when they say the review is done.
- **Manual by design:** interpretation (`rc interpret`), archives, pilots, Zenodo and the package database. Report the local report path and leave sharing to the user.
- **Settings:** keep the user's configuration, profiles and sandbox setting as they are; report a blocker rather than changing them.

## Steps

### Prepare inputs when requested

1. Create the package with the requested track if it does not exist. Add the supplied paper with `rc fulltext add` and parse it with `rc extract parse`.
2. Find the data deposit linked in the paper or supplied by the user. Follow the repository's file listings to the individual files, download the public inputs to a working directory, and check that they are the expected files (for example, a CSV instead of a login or preview page). Report access restrictions and unavailable files.
3. For recreation, register the deposited data and supporting materials with `rc input add`. For original-code verification, keep the scripts, data, and supporting files in their original directory layout. Register the project directory or ZIP with a single `rc input add` call so relative paths survive. For a remote service, use a ZIP with `--upload`. Then use `rc original-code discover` to inspect the entry points and identify missing inputs. Computational can run unreviewed AI repairs and translations with execution consent. Execution consent also permits installing missing R and Python packages outside the sandbox, including packages required by translations and repairs.

### Run the workflow

1. `rc automation status PKG`: see whether a pass exists (prints `null` if none; exit 0 completed, 3 paused, 4 running, 1 otherwise or none).
2. Start: `rc automation start PKG --mode full` (or `--mode review-targets` when the user wants to check targets first). Add `--extraction NAME` when the package has several, `--llm-profile`/`--agent-profile` when the user named them.
3. Read the final JSON on stdout. On a pause, act on `problem.code` with `problem.hint`, then `rc automation resume PKG` (with `--allow-execution` once consented). An explicit resume gives Computational up to three more assistant calls. Never loop on an unresolved setup problem.
4. Done when `status` is `completed`: report `outcome.report` (in the package folder), the reproduced count or, for original code, `outcome.package_status`, `outcome.run_status`, any `figures_pending` (they need a person's visual attestation in step 6) and `warnings`.

### Checks for one paper

When the user wants a combination of checks for a paper, or a batch of papers, use a reproduction folder: `rc paper create PATH --id DOI`, then `rc paper fulltext`, `rc paper input` (`--role code` for Computational and Descriptive only), and `rc paper run PATH...` with a `--check` for each requested check (`computational`, `descriptive`, `recreation`). Only include `--check descriptive` when asked. It can run alone without study data or execution permission. Read each requested check's `status` and `problem` under `computational`, `descriptive` or `recreation` in each paper's JSON entry. Use `rc paper show PATH` for package IDs. Computational and Descriptive share `original_code`. Recreation uses `recreation`. Without a working OS sandbox, including on Windows, the execution workflows use staged copies that exclude other projects. For Recreation, report that blinding is unverified. For Computational, report the staged-workspace warning that the code could still read other files on this computer. Contract: `docs/contracts.md#one-paper-both-tracks-reproduction-folders`.

## Statuses

| `problem.code` | Meaning, and who acts |
|---|---|
| `source_missing`, `source_ambiguous`, `inputs_missing` | prerequisites: parse the paper, pick `--extraction`, add data |
| `targets_review` | person reviews targets, then resume |
| `targets_empty`, `actions_empty` | every item disabled or none usable; the workflow never re-extracts over a person's choices |
| `script_stale` | the implemented script no longer matches targets/steps; the person regenerates it or undoes the change |
| `exec_restriction_unsupported` | the agent profile cannot run editing-only; the user picks another profile |
| `codegen_failed`, `todo_remaining`, `run_failed`, `outputs_invalid` | a stage failed; show the job id and hints; resume retries |
| `execution_consent_required` | ask for consent, then resume with `--allow-execution` |
| `original_code_setup_required` | supply the authors’ scripts or syntax |
| `original_code_blocked` | inspect `problem.detail` and the referenced job log. Address the reported cause, such as a failed assistant, invalid configuration, disabled entrypoints or a failed translation |
| `mapping_review_required` | review confirmations invalidated by edits to targets |
| `isolation_unavailable` | report the specific workspace or provider restriction without changing settings |
| `automation_interrupted`, `automation_cancelled`, `run_stopped` | stopped; resume when the user wants |

An original-code attempt can finish with a report and verdict even when the run failed or was blocked. Check whether
`outcome.report` is present. A cancelled or interrupted run or a run that stopped before reaching the authors' scripts
can end without writing a report.
