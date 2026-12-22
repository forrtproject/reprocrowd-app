# Finding what a paper leaves open in each analysis step

- Supervision: Fully autonomous
- Status: preliminary
- Date run: 2026-12-22

| Part | Done by | Checked by a person |
| --- | --- | --- |
| Reference data | model (Claude Opus 5.6) | no |
| Adjudication | script's rules | no, none needed |
| Final write-up | model (Claude Opus 5.6) | no |

## Goal

- **Question:** how many of the decisions that a paper leaves open does the app's search for step settings find, when it sees neither the results nor the expected values?
- **Decision it informs:** whether the automated workflow runs this search by default. The bar, set beforehand, was a mean core recall of at least 0.8 on a paper that wasn't used to design it. Otherwise the search would ship as an option.

### Earlier benchmarks

- **Related:** no entry in `benchmarks/` on `main` or in an open PR is about this. [Linking the numbers that report the same result](2026-12-22-same-result-links.md) uses two of the same papers for another question. An unpublished experiment from December 2026 tried a detector of such decisions on those two papers.
- **What this one adds:** the December detector read the whole paper, results included, and the expected values, so what it found couldn't be given to the blinded coding agent. Its prompt also had examples taken from the papers it was tested on. This benchmark runs the search as it is in the app: blinded, with new examples, and on a third paper that wasn't used before.

## Setup

- **Papers:** three open-access papers (CC BY) with public data. The first two are from the December experiment. The third is held out. None has a version number.
  - noma: [10.1371/journal.pgph.0001995](https://doi.org/10.1371/journal.pgph.0001995)
  - strongyloides: [10.1371/journal.pntd.0004150](https://doi.org/10.1371/journal.pntd.0004150)
  - filariasis (held out): [10.1371/journal.pntd.0008322](https://doi.org/10.1371/journal.pntd.0008322)
- **Models and effort:** requested `gpt-6.2-sol` at effort high, through codex-cli 0.177.4 with a ChatGPT sign-in. The CLI doesn't report which model answered.
- **Recipes:** `step-settings/inland-jade-dune` (digest `sha256:175dac69394580908bed37fd04ede0876ef8a62821171b2e860929e61008f00b`).
- **Repeats:** three runs per paper.
- **App commit:** [`d7da8a056d66ccd2cbe98f1dd2aa14bc7f833d63`](https://github.com/forrtproject/reprocrowd-app/commit/d7da8a056d66ccd2cbe98f1dd2aa14bc7f833d63)
- **Reference data:** for each paper, the decisions that it leaves open ("points", with the most consequential marked as core), some that it does state, and the patterns that tell whether a setting is about one of them. It also has the paper's text, data, targets and analysis steps. The points for noma and strongyloides are those of the December experiment. Those for filariasis were written from its text and data before any model output about it was read. Claude Opus 5.6 wrote all of them and **nobody checked them**. SHA-256 `3f785aa20c7b224f1918e2ecc0e308385c968862c0a7bbfabf2078ed913f493f`. Ask for it on this benchmark's pull request.
- **Metrics:** the rules are at the top of the script. They were fixed in [commit `58f61463`](https://github.com/forrtproject/reprocrowd-app/blob/58f61463121ec8bcac506bf3a95c2e4c6301101d/benchmarks/2026-12-22-step-specification.py) before the first live call. Later commits changed how the script resumes, counts calls and runs papers at the same time, not the scoring. After the run, the script was changed to list cited passages that a paper's text doesn't have.
- **Limit:** 10 calls, all used: nine for the results, and one on noma before them to develop the prompt. After that call the prompt was told to leave out decisions that nearly everyone settles alike. The held-out paper hadn't been run by then.

### Command

[The script at the commit that ran](https://github.com/forrtproject/reprocrowd-app/blob/d7da8a056d66ccd2cbe98f1dd2aa14bc7f833d63/benchmarks/2026-12-22-step-specification.py):

```sh
uv run --project backend python benchmarks/2026-12-22-step-specification.py --live --max-calls 10 --answer-key <folder>/key.json --out <folder>
```

## Results

"Flagged" settings are those labelled unspecified or assumed. The rows of the December detector score its stored output with the same rules.

Main results (mean [range over runs]):

| Paper | Runs | Settings per run | Flagged per run | Core recall | Core recall without points that need the results | Raw precision | Label agreement | False assurances per run | Leaked values: prompts, answers | Tokens per run | Seconds per run |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| noma | 3 | 33.7 | 18.0 | 0.67 [0.50–0.75] (2/4, 3/4, 3/4) | 0.67 [0.67–0.67] (2/3, 2/3, 2/3) | 0.47 [0.42–0.53] (8/19, 8/15, 9/20) | 1.00 [1.00–1.00] (9/9, 10/10, 10/10) | 0.0 | 0, 0 | 32413 | 259 |
| noma, December detector (saw the whole paper and the expected values) | 3 | – | 11.3 | 1.00 [1.00–1.00] (4/4, 4/4, 4/4) | 1.00 [1.00–1.00] (3/3, 3/3, 3/3) | 0.91 [0.91–0.92] (10/11, 10/11, 11/12) | – | – | – | – | – |
| strongyloides | 3 | 30.0 | 19.0 | 0.78 [0.67–0.83] (4/6, 5/6, 5/6) | 0.89 [0.67–1.00] (2/3, 3/3, 3/3) | 0.75 [0.74–0.76] (13/17, 14/19, 16/21) | 0.97 [0.90–1.00] (9/9, 9/10, 10/10) | 0.0 | 0, 1 | 45819 | 325 |
| strongyloides, December detector (saw the whole paper and the expected values) | 3 | – | 13.7 | 1.00 [1.00–1.00] (6/6, 6/6, 6/6) | 1.00 [1.00–1.00] (3/3, 3/3, 3/3) | 0.88 [0.86–0.92] (12/14, 12/14, 12/13) | – | – | – | – | – |
| filariasis (held out) | 3 | 60.7 | 41.7 | 0.87 [0.80–0.90] (9/10, 9/10, 8/10) | 0.96 [0.89–1.00] (9/9, 9/9, 8/9) | 0.77 [0.73–0.80] (33/45, 32/40, 31/40) | 1.00 [1.00–1.00] (20/20, 20/20, 19/19) | 0.0 | 0, 0 | 41533 | 318 |

Labels per run:

| Paper | Settings labelled unambiguous | unspecified | assumed (settled by the data) | Stated items called unambiguous |
| --- | --- | --- | --- | --- |
| noma | 15.7 | 15.3 | 2.7 | 1.00 [1.00–1.00] (4/4, 4/4, 4/4) |
| strongyloides | 11.0 | 16.3 | 2.7 | 0.92 [0.75–1.00] (4/4, 3/4, 4/4) |
| filariasis | 19.0 | 40.3 | 1.3 | 1.00 [1.00–1.00] (6/6, 6/6, 6/6) |

Points of the answer key:

| Paper | Point | Core | Needs the results | What the paper leaves open | Found in runs | Called unambiguous only |
| --- | --- | --- | --- | --- | --- | --- |
| noma | CP1 | yes | no | Student or Welch t-test of the change by age group | 3 of 3 | 0 |
| noma | CP2 | yes | no | One patient aged 40 in a children's hospital: in the age analyses or not | 0 of 3 | 0 |
| noma | CP3 | yes | yes | 91 patients in the text and data, 92 behind the percentages and df | 2 of 3 | 0 |
| noma | CP4 | yes | no | Sequestrectomy missing for 10 patients: which denominator | 3 of 3 | 0 |
| noma | CP5 | no | yes | Direction of the age-group difference | 3 of 3 | 0 |
| noma | CP6 | no | no | Change in mouth opening: computed or the MO Change column | 3 of 3 | 0 |
| noma | CP7 | no | no | Age in the multivariable model: years or the two groups | 0 of 3 | 0 |
| noma | CP8 | no | no | Bivariate test per factor: ANOVA, t-test or regression | 3 of 3 | 0 |
| strongyloides | CP1 | yes | no | Method of the 95% intervals of proportions | 2 of 3 | 0 |
| strongyloides | CP2 | yes | yes | Differences between areas are called significant, but no test is named | 3 of 3 | 0 |
| strongyloides | CP3 | yes | yes | Children are 5-17 years in the Methods and 1-17 in two table captions; the cut between children and adults in 2013 | 3 of 3 | 0 |
| strongyloides | CP4 | yes | yes | Certain cases in adults 2013: 2.7% in the text, 3.3% in Table 7 | 0 of 3 | 0 |
| strongyloides | CP5 | yes | no | 2013 'possible' cases: no lower threshold; which column holds the final classification | 3 of 3 | 0 |
| strongyloides | CP6 | yes | no | 2013 stool results missing for 49 people: which denominator | 3 of 3 | 0 |
| strongyloides | CP7 | no | yes | Order of T. trichiura and hookworm in the text against Table 1 | 0 of 3 | 0 |
| strongyloides | CP8 | no | no | Assigning communities to areas | 3 of 3 | 0 |
| filariasis | CP1 | yes | no | Method of the 95% intervals: the Methods never mention intervals | 2 of 3 | 0 |
| filariasis | CP2 | yes | no | Egg counts per slide to eggs per gram: the factor (24) and how two slides are combined | 3 of 3 | 0 |
| filariasis | CP3 | yes | no | FTS scores of -1 (2016, 2017): invalid and left out, or negative | 3 of 3 | 0 |
| filariasis | CP4 | yes | no | Antigen-positive people without a night blood smear: left out of the microfilaremia denominator, or counted as zero | 3 of 3 | 0 |
| filariasis | CP5 | yes | no | Intensity means and tests: everyone examined, zeros included, or positives only | 3 of 3 | 0 |
| filariasis | CP6 | yes | no | Doses received: whom 'present in June 2018' covers (531 examined or the whole census), and which of two dose totals | 3 of 3 | 0 |
| filariasis | CP7 | yes | no | Age groups of the age analyses, and age in which year: not defined in the Methods | 3 of 3 | 0 |
| filariasis | CP8 | yes | no | Continuity-corrected, uncorrected or exact versions of the chi-squared, McNemar and rank tests; no software named | 3 of 3 | 0 |
| filariasis | CP9 | yes | no | SEX is coded 0/1 without a key | 3 of 3 | 0 |
| filariasis | CP10 | yes | yes | T. trichiura in 2018: 2.9% in the text, 2.7% (5 of 184) in Table 3; its p-values differ too | 0 of 3 | 0 |
| filariasis | CP11 | no | no | Treatment coverage: the population of 2 years and older per round isn't in the data; blank against 0 in the treatment columns | 3 of 3 | 0 |
| filariasis | CP12 | no | no | Bed net use: denominator with blanks | 3 of 3 | 0 |
| filariasis | CP13 | no | no | Infected by stool sample: either slide positive or both; one slide missing | 3 of 3 | 0 |
| filariasis | CP14 | no | no | WHO classes of egg counts: thresholds only by citation | 3 of 3 | 0 |
| filariasis | CP15 | no | no | Analysis of variance of doses: interaction, type of sums of squares | 3 of 3 | 0 |
| filariasis | CP16 | no | yes | Total population 2014: 1290 in the text, 1266 in Table 1 | 0 of 3 | 0 |

Mean core recall on the held-out paper: 0.87. The bar for running by default in the automated workflow is 0.8: reached.

The search found most of the core decisions that the held-out paper leaves open, 0.87 on average, so the automated workflow runs it by default. It did less well on the two older papers (0.67 and 0.78). About a quarter of the flagged settings on the held-out paper, and half on noma, match no point in the reference data.

### Failures and exclusions

- No call failed. The development call on noma isn't in the results. With the earlier wording it found 2 of 4 core points and flagged 42 settings.
- **The one leaked value** is `1996` in an answer about strongyloides. It is a survey year, there as part of the name of a data sheet, and not a result.
- **One cited passage was left out:** step A01 of filariasis also cites a sentence of a supplement (`sup2.s1`) that isn't in the text used here. The step kept its other passages.
- **Two wrong decisions by the patterns** were seen when the held-out matches were read afterwards by the model that wrote the reference data. They miss a setting about the 95% intervals of prevalences in runs 1 and 3. In run 1 another setting matched instead, so only run 3 lost a point: read that way, all three held-out runs found 9 of 10. The scores above are unchanged.

### Limitations

- **One held-out paper,** and reference data that a model wrote and nobody checked. The model that wrote it also wrote the search's prompt, after the points of the held-out paper. The prompt names kinds of decisions to look for, such as missing values and interval methods, and that may favour this reference data.
- **Loose matching.** A setting counts as being about a point if a few words match. Some settings match several points, which can raise recall and precision. Unmatched settings aren't necessarily wrong: many are real decisions that the reference data doesn't list.
- **Not a fair comparison with December.** That detector saw the results and expected values, and the points for those two papers come from the same experiment.
- **Contradictions between passages that report results** are mostly out of reach, because the search doesn't see those passages. The four points of that kind (strongyloides CP4 and CP7, filariasis CP10 and CP16) were never found.
- **The blinding is the app's own, with its limits.** It doesn't remove every short value, and the search also reads an outline of the study data, from which some results could be worked out. The count of leaked values covers only distinctive ones.
- **Plans.** The analysis steps came from extractions that had read the whole paper, and some step summaries already settle a decision or say that it is open.
- **Label agreement counts only what was found.** It says little about "assumed", which was rare here: in these packages there was no code yet, and nobody had chosen a value.
- **Not measured:** whether telling the coding agent what is open makes its code better.
- The papers may have been in the model's training data.

### Evidence

None in [forrtproject/reprocrowd-pilots](https://github.com/forrtproject/reprocrowd-pilots): these packages were made for this measurement and hold no reproduction, so they can't be submitted as pilots. The answers and packages are kept outside Git.
