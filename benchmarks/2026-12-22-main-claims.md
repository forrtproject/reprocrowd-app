# Finding a paper's main claims and the estimates behind them

- Supervision: Fully autonomous
- Status: preliminary
- Date run: 2026-12-22

| Part | Done by | Checked by a person |
| --- | --- | --- |
| Reference data | model (Claude Opus 5.6) | no |
| Adjudication | script's rules | no, none needed |
| Final write-up | model (Claude Opus 5.6) | no |

## Goal

- **Question:** how well does one model call find the sentences that state a paper's main claims, and the extracted estimates that directly support each?
- **Decision it informs:** whether the automated workflow looks for main claims and shows them without being asked, or only offers it.

What counts as a main claim is still being discussed (issues #8 and #9). This measures one temporary definition, the one in the recipe: at most five conclusions that the authors draw from their own results, as the abstract, summary or conclusion puts them.

### Earlier benchmarks

- **Related:** none on claims. Searched: `benchmarks/` on `main`, and the open PRs that change it. [Linking the numbers that report the same result](2026-12-22-same-result-links.md) covers a later step: it carries a claim's support from one printing of a number to the others. PR #379, still open, is about what a paper leaves open in each analysis step.
- **What this one adds:** a first measurement of claim finding, small enough to be a pilot, on five papers that the entry above didn't use.

## Setup

- **Papers:** five open-access papers from PLOS journals (CC BY or CC0), chosen for different designs. None has a version number.
  - yaws, a non-inferiority trial: [10.1371/journal.pntd.0005154](https://doi.org/10.1371/journal.pntd.0005154)
  - leprosy, a trial with a null main result: [10.1371/journal.pntd.0005952](https://doi.org/10.1371/journal.pntd.0005952)
  - malaria, a study of a diagnostic test's accuracy: [10.1371/journal.pgph.0001879](https://doi.org/10.1371/journal.pgph.0001879)
  - screens, a cluster-randomised trial that measured mosquitoes: [10.1371/journal.pntd.0009005](https://doi.org/10.1371/journal.pntd.0009005)
  - surgery, a retrospective cohort with propensity score matching: [10.1371/journal.pntd.0012620](https://doi.org/10.1371/journal.pntd.0012620)
- **Models and effort:** requested `gpt-6.2-sol` at effort high, through codex-cli 0.177.4 with a ChatGPT sign-in. The CLI doesn't report which model answered.
- **Recipes:** `main-claims/wooded-velvet-meadow`. The script uses the app's own prompt and its reading of the answer.
- **Repeats:** two runs per paper.
- **App commit:** [`3c1bf7e78cf9a3c14b998b0782bc08f6a0832c4d`](https://github.com/forrtproject/reprocrowd-app/commit/3c1bf7e78cf9a3c14b998b0782bc08f6a0832c4d)
- **Reference data:** for each paper, the claims with the sentences that state them, the estimates that directly support them, and links and sentences that are defensible but not needed. A model wrote it from the papers, after writing the prompt and before seeing any answer to it. Nobody checked it. The targets come from an earlier extraction of the same papers by a model. In leprosy, the five targets on serious adverse events were withheld, to see whether the model says that an estimate is missing. SHA-256 `58f2188ef2cd998963030581d47d7b7a720a0e69282513aa642b8c5f2463e07c`. To see it, ask in the PR that added this entry.
- **Metrics:** defined at the top of [the script](https://github.com/forrtproject/reprocrowd-app/blob/3c1bf7e78cf9a3c14b998b0782bc08f6a0832c4d/benchmarks/2026-12-22-main-claims.py), fixed before the first live call in the commit above. In short:
  - A named claim and a claim in the reference data are matched if they share a sentence.
  - A direct link is right if a matched claim's direct estimates include it, and left out of the score if it is defensible but not needed, such as the bound of an interval. All other links are wrong.
  - An estimate counts as found if one of the places that print it is linked.
  - "Left without support" is the share of claims without any estimate for which the model named none. "Missing estimate found" is the share of claims with withheld targets for which it said where the paper reports the estimate.
- **Rule set beforehand:** claims are shown by default only if the means over the runs reach a sentence precision of 0.80, claim recall of 0.80, direct-link precision of 0.90, direct-link recall of 0.70 and an overlap of direct links between runs of 0.70.
- **Limit:** 10 calls, all used. One more call, on a sixth paper and before this run, checked that the script works; its result isn't used.

### Inputs

SHA-256 of what the script read for each paper. The target file of leprosy already leaves out the five withheld targets.

| Paper | Text | Targets |
| --- | --- | --- |
| yaws | `f7c8d7ab87ccc563ceeed7d32551412d82ac06ec270d6bdc9b72b1652b77f76c` | `3ba5be5ba76666154bfd485f8b99a3b0752c1ce3080d6a3214e22cc26b761eea` |
| leprosy | `51b69ec07b046c2ff1a0bffc5d235f0fde1410ca0f303a9ee7f8ea5260b16d0b` | `ac2ba4ea24d9013540d8a640daa21248f7a238511b3e889f968295ae5a14101b` |
| malaria | `23a5a67c753ccf4a7b12fda6aa032e3fb44574b320b97b070f765dffc97e0114` | `eac10d71648e464f90ba512e0d652e274b3158867790fc8ffa326a7ef055d051` |
| screens | `087262bcebe4c712d6527cd0c283c318072829141c9ada3b6a030735ee7a7c22` | `a057644d4f7c974e61b7d23dcad6487ef5feda12d0b2014793a9613509b36a10` |
| surgery | `e0264da6bf35492bc031de30222711cfa9b09565e71bbcc578d5677022d8dd16` | `34a2d3929187d931ad15aaa1c8ebd182ddaa175a6ed940a23b7d90838ad70fa4` |

### Command

[The script](https://github.com/forrtproject/reprocrowd-app/blob/3c1bf7e78cf9a3c14b998b0782bc08f6a0832c4d/benchmarks/2026-12-22-main-claims.py) at the commit that ran:

```sh
uv run --project backend python benchmarks/2026-12-22-main-claims.py --live --max-calls 10 --answer-key <key.json> --out <folder>
```

## Results

Brackets give the range: over the two runs, and for the overlaps over the five papers.

Answer key:

| Paper | Sentences in the paper | Targets | Needed claims (optional) | Their sentences | Direct estimates | Without support | Targets withheld for |
| --- | --- | --- | --- | --- | --- | --- | --- |
| yaws | 170 | 83 | 1 (1) | 6 | 2 | 0 | 0 |
| leprosy | 211 | 84 | 3 (1) | 5 | 7 | 0 | 1 |
| malaria | 147 | 45 | 2 (2) | 6 | 2 | 1 | 0 |
| screens | 161 | 84 | 4 (0) | 8 | 10 | 1 | 0 |
| surgery | 179 | 46 | 3 (1) | 6 | 13 | 0 | 0 |

All papers:

| Method | Runs | Sentence precision | Sentence recall | Claim precision | Claim recall | Direct-link precision | Direct-link recall | Left without support | Missing estimate found | Claims per paper | Overlap of sentences | Overlap of direct links | Tokens per paper | Seconds per paper |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Abstract sentences with a number | 1 | 0.48 (10/21) | 0.32 (10/31) | 0.48 (10/21) | 0.38 (5/13) | 0.22 (13/59) | 0.20 (2/10) | 0.00 (0/2) | 0.00 (0/1) | 4.6 | – | – | 0 | 0 |
| All abstract sentences but background and methods | 1 | 0.38 (21/55) | 0.68 (21/31) | 0.39 (22/56) | 1.00 (13/13) | 0.22 (13/59) | 0.20 (2/10) | 1.00 (2/2) | 0.00 (0/1) | 12.0 | – | – | 0 | 0 |
| Model | 2 | 0.94 [0.92–0.96] | 0.73 [0.71–0.74] | 0.94 [0.94–0.94] | 1.00 [1.00–1.00] | 0.96 [0.94–0.98] | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | 3.9 | 0.79 [0.57–1.00] | 0.81 [0.40–1.00] | 26562 | 42 |

Model, by paper:

| Paper | Sentence precision | Sentence recall | Claim precision | Claim recall | Direct-link precision | Direct-link recall | Left without support | Missing estimate found |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| yaws | 0.68 [0.60–0.75] | 0.50 [0.50–0.50] | 0.58 [0.50–0.67] | 1.00 [1.00–1.00] | 0.88 [0.75–1.00] | 1.00 [1.00–1.00] | – | – |
| leprosy | 1.00 [1.00–1.00] | 0.60 [0.60–0.60] | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | 0.86 [0.82–0.90] | 1.00 [1.00–1.00] | – | 1.00 [1.00–1.00] |
| malaria | 1.00 [1.00–1.00] | 0.83 [0.83–0.83] | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | – |
| screens | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | – |
| surgery | 1.00 [1.00–1.00] | 0.58 [0.50–0.67] | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | 1.00 [1.00–1.00] | – | – |

The bar set beforehand:

- sentence precision: 0.94, needed 0.80: reached
- claim recall: 1.00, needed 0.80: reached
- direct-link precision: 0.96, needed 0.90: reached
- direct-link recall: 1.00, needed 0.70: reached
- overlap of direct links: 0.81, needed 0.70: reached

Shown by default: yes

Failed calls: none

Calls not made: none

Calls made, failed ones included: 10

**Answer:** on these five papers, one call reached every value of the rule set beforehand, so the automated workflow may look for main claims by default. The rule was met with a lenient score for links, described next.

- **Many links are defensible rather than needed.** Of the 69 and 67 direct links in the two runs, 46 and 47 were right, 3 and 1 wrong, and 20 and 19 left out of the score. If those counted as wrong too, precision would be about 0.7, below the bar. They are mostly the groups' own values next to a difference or test between the groups. All come from the two claims that several outcomes didn't differ and from two optional claims.
- **Claims without support were recognised.** In both runs the model named no estimate for the two claims that the results don't cover: that the test's limits weaken malaria interventions, and that screens can protect people from disease.
- **The withheld estimate was reported as missing** in both runs, with the right sentences, instead of being replaced by another number. This is one case.
- **What was wrong:** a sentence about the advantages of oral treatment, named in both runs of yaws, isn't in the reference data. The wrong links are two figures and, once, a statement in words.
- **The abstract alone isn't enough.** Taking every abstract sentence with a number found 5 of 13 claims. Taking all abstract sentences outside background and methods found all of them, but 34 of 56 named claims were not main claims.

### Failures and exclusions

No call failed, and no paper was excluded. Optional claims, and links that are defensible but not needed, are left out of the scores as described under Metrics.

### Limitations

- Five papers with 13 claims, all from PLOS journals and about tropical diseases. Their abstracts are structured or state results plainly. The models may have seen the papers in training.
- One model wrote the prompt, the reference data and this text, so the reference data follows the same reading of "main claim" as the prompt. People may disagree with it, and nobody checked it.
- Sharing one sentence is enough for a match. Where one sentence states several claims, as in surgery and leprosy, naming one of them counts as finding all. Direct-link recall is the stricter measure there.
- Only two runs, so the overlap is one comparison per paper. In yaws it was 0.40, because one run named an optional claim that the other didn't.
- The targets come from another extraction recipe than today's default, and their descriptions affect how easily they can be linked.
- One model at one effort level.

### Evidence

None linked. The runs only looked for claims and made no package, so there is no release in [forrtproject/reprocrowd-pilots](https://github.com/forrtproject/reprocrowd-pilots). The raw answers, the reading of each link and the reference data are kept outside Git.
