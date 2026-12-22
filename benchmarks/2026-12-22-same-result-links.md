# Linking the numbers that report the same result

- Supervision: Fully autonomous
- Status: preliminary
- Date run: 2026-12-22

| Part | Done by | Checked by a person |
| --- | --- | --- |
| Reference data | model (Claude Opus 5.6) | no |
| Adjudication | script's rules | no, none needed |
| Final write-up | model (Claude Opus 5.6) | no |

## Goal

- **Question:** how precisely, and how completely, can code or a model find the numbers in a paper's text and tables that report the same result?
- **Decision it informs:** whether ReproCrowd may link such numbers by itself, so that the analysis computes each result once, or may only suggest links for a person to confirm (issue #289).

A wrong link can hide a result from the reproduction, and a missed one only costs extra work. So a method had to reach a precision of 0.95 first, and recall came second.

### Earlier benchmarks

- **Related:** none found. Searched: `benchmarks/` on `main`, and the open PRs that change it.
- **What this one adds:** a first measurement, small enough to be a pilot. It also tests the design in issue #289, which shortlists numbers by their value, against matching by meaning with the values hidden.

## Setup

- **Papers:** three open-access papers (CC BY) with many results in both text and tables. Two were chosen because an earlier list of their targets existed, the third as one that hadn't been used while designing the method. None has a version number.
  - noma: [10.1371/journal.pgph.0001995](https://doi.org/10.1371/journal.pgph.0001995)
  - strongyloides: [10.1371/journal.pntd.0004150](https://doi.org/10.1371/journal.pntd.0004150)
  - scabies: [10.1371/journal.pmed.1003849](https://doi.org/10.1371/journal.pmed.1003849)
- **Models and effort:** requested `gpt-6.2-sol` at effort high, through codex-cli 0.177.4 with a ChatGPT sign-in. The CLI doesn't report which model answered.
- **Recipes:** none. The prompt is in the script.
- **Repeats:** three runs per paper with the values hidden, two with the values shown. The methods in code give the same result every time.
- **App commit:** [`1b00e8532566f3967b4d458384fec396a7afabbf`](https://github.com/forrtproject/reprocrowd-app/commit/1b00e8532566f3967b4d458384fec396a7afabbf)
- **Reference data:** the numbers in the text with a short description each, and the groups of numbers (text and table cells) that report the same result: 258 pairs, 9 of them with values that contradict each other. Claude Opus 5.6 wrote it from the papers before any model output existed. **Nobody checked it.** SHA-256 `61364d1d641b5cb311fa2889c7830123a409c170b0aab6cf867cc3da58c8a10b`. Ask for it on issue #289.
- **Paper texts:** ReproCrowd's extraction format, SHA-256 noma `fecf0b679458d346895122d4dacec5c58e4c14c37d57d30f9d573d88ecd17c3e`, strongyloides `1f1df57578c24d0ee8ff00b0e3731e6d14359730bb6000933c3d2036c46eb6d2`, scabies `ede4a3b1db7175a58555985cb6628b753e14e4981d30af6eb9096afa67b66600`.
- **Metrics:** precision and recall over pairs of numbers, all three papers pooled, fixed in [commit `1b00e853`](https://github.com/forrtproject/reprocrowd-app/blob/1b00e8532566f3967b4d458384fec396a7afabbf/benchmarks/2026-12-22-same-result-links.py) before the first live call. Fifteen pairs that the paper leaves open were marked in the reference data beforehand and aren't scored. Pairs that a model calls uncertain count as not linked. A link is right if the reference data has it, whatever the values. Values only tell which of the pairs contradict each other.
- **Limit:** 15 calls, all used.

| Method | How it links |
| --- | --- |
| Exact value | the same printed value |
| Rounded value | the same value at the precision of the coarser one |
| Descriptors, in code | similar words in the descriptions, row labels and headings; values not used |
| Model, values hidden | one call per paper. Each of the paper's results in the reference data and the table cells is replaced by a numbered marker, and the model groups the markers by meaning. Elsewhere in the text, a number equal to a hidden value is shown as `#`, unless it is a whole number below 100 or a year |
| Model, values hidden, two runs agree | only the pairs that both of two such runs link |
| Model, values shown | the same call with the values in place |

### Command

[The script](https://github.com/forrtproject/reprocrowd-app/blob/1b00e8532566f3967b4d458384fec396a7afabbf/benchmarks/2026-12-22-same-result-links.py) at the commit that ran:

```sh
uv run --project backend python benchmarks/2026-12-22-same-result-links.py --live --max-calls 15 --answer-key <key.json> --out <folder>
```

## Results

Brackets give the range over the runs.

Answer key:

| Paper | Numbers in the text | Numbers in tables | Groups | text–text pairs | text–table pairs | table–table pairs | Conflicting pairs | Pairs left out |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| noma | 67 | 91 | 51 | 19 | 32 | 24 | 0 | 13 |
| strongyloides | 140 | 223 | 107 | 10 | 117 | 0 | 9 | 0 |
| scabies | 98 | 246 | 32 | 13 | 25 | 18 | 0 | 2 |

Pooled over the papers:

| Method | Runs | text–text: precision, recall | text–table: precision, recall | table–table: precision, recall | all: precision, recall | Conflicts found | Uncertain pairs (right) | Tokens per paper | Seconds per paper |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Exact value | 1 | 0.31 (40/130), 0.95 (40/42) | 0.41 (162/392), 0.93 (162/174) | 0.17 (42/252), 1.00 (42/42) | 0.32 (244/774), 0.95 (244/258) | 0.0 of 9 | 0.0 (0.0) | 0 | 0 |
| Rounded value | 1 | 0.23 (41/177), 0.98 (41/42) | 0.26 (166/644), 0.95 (166/174) | 0.09 (42/475), 1.00 (42/42) | 0.19 (249/1296), 0.97 (249/258) | 0.0 of 9 | 0.0 (0.0) | 0 | 0 |
| Descriptors, in code | 1 | 0.16 (15/96), 0.36 (15/42) | 0.53 (8/15), 0.05 (8/174) | 0.00 (0/126), 0.00 (0/42) | 0.10 (23/237), 0.09 (23/258) | 0.0 of 9 | 0.0 (0.0) | 0 | 0 |
| Model, values hidden | 3 | 1.00 [1.00–1.00], 0.90 [0.90–0.90] | 1.00 [1.00–1.00], 0.98 [0.98–0.98] | 0.90 [0.88–0.91], 0.90 [0.71–1.00] | 0.98 [0.98–0.98], 0.95 [0.92–0.97] | 6.0 of 9 | 12.7 (7.3) | 22751 | 76 |
| Model, values hidden, two runs agree | 3 | 1.00 [1.00–1.00], 0.90 [0.90–0.90] | 1.00 [1.00–1.00], 0.98 [0.98–0.98] | 0.89 [0.88–0.91], 0.81 [0.71–1.00] | 0.98 [0.98–0.98], 0.94 [0.92–0.97] | 6.0 of 9 | 20.3 (14.7) | 45503 | 151 |
| Model, values shown | 2 | 1.00 [1.00–1.00], 0.98 [0.98–0.98] | 1.00 [1.00–1.00], 0.99 [0.99–0.99] | 0.91 [0.91–0.91], 1.00 [1.00–1.00] | 0.98 [0.98–0.98], 0.99 [0.99–0.99] | 7.0 of 9 | 2.0 (2.0) | 23757 | 71 |

By paper:

| Method | noma: precision, recall | strongyloides: precision, recall | scabies: precision, recall |
| --- | --- | --- | --- |
| Exact value | 0.51 (70/136), 0.93 (70/75) | 0.26 (118/456), 0.93 (118/127) | 0.31 (56/182), 1.00 (56/56) |
| Rounded value | 0.32 (75/234), 1.00 (75/75) | 0.16 (118/755), 0.93 (118/127) | 0.18 (56/307), 1.00 (56/56) |
| Descriptors, in code | 0.22 (8/37), 0.11 (8/75) | 0.02 (2/85), 0.02 (2/127) | 0.11 (13/115), 0.23 (13/56) |
| Model, values hidden | 1.00 [1.00–1.00], 1.00 [1.00–1.00] | 0.97 [0.97–0.97], 0.94 [0.94–0.94] | 1.00 [1.00–1.00], 0.93 [0.79–1.00] |
| Model, values hidden, two runs agree | 1.00 [1.00–1.00], 1.00 [1.00–1.00] | 0.97 [0.97–0.97], 0.94 [0.94–0.94] | 1.00 [1.00–1.00], 0.86 [0.79–1.00] |
| Model, values shown | 1.00 [1.00–1.00], 1.00 [1.00–1.00] | 0.97 [0.97–0.97], 0.98 [0.98–0.98] | 1.00 [1.00–1.00], 1.00 [1.00–1.00] |

Precision of at least 0.95: Model, values shown (recall 0.99); Model, values hidden (recall 0.95); Model, values hidden, two runs agree (recall 0.94).

Conflicting pairs in the answer key:

- strongyloides: T002 1.3 and T038 1.1; linked in 0 of 3 runs with hidden values
- strongyloides: T002 1.3 and tab7[3,1]#1 1.1; linked in 0 of 3 runs with hidden values
- strongyloides: T004 2.7 and tab7[3,3]#1 3.3; linked in 0 of 3 runs with hidden values
- strongyloides: T059 2.7 and tab7[3,3]#1 3.3; linked in 3 of 3 runs with hidden values
- strongyloides: T073 16.9 and tab1[4,2] 18.6; linked in 3 of 3 runs with hidden values
- strongyloides: T074 26.8 and tab1[4,5] 21.4; linked in 3 of 3 runs with hidden values
- strongyloides: T075 18.6 and tab1[3,2] 16.9; linked in 3 of 3 runs with hidden values
- strongyloides: T076 21.4 and tab1[3,5] 26.8; linked in 3 of 3 runs with hidden values
- strongyloides: T116 48.2 and tab6[2,8]#2 8.2; linked in 3 of 3 runs with hidden values

Failed calls: none

Calls not made: none

Calls made, failed ones included: 15

**Answer:** on these three papers, one call with the values hidden was precise enough to link by itself under the rule set beforehand: precision 0.98, recall 0.95 [0.92–0.97]. Linking by value was not: two of three links by exact value were wrong.

- **Not equally good everywhere.** Links between table cells reached a precision of only 0.90 [0.88–0.91], below 0.95. Links that involve the text had none wrong.
- **The wrong links are the same four pairs in every run,** all within one frequency table: a first or last row where the percentage and the cumulative percentage are the same number by construction. The reference data doesn't list them as the same result. That is debatable, but they still count as wrong here.
- **Hidden values let contradictions be found.** Six of the nine contradicting pairs were linked in every run. Both value methods miss all nine, because they link only values that agree. The other three pairs come from an abstract that doesn't say which of two definitions its prevalence uses. The model never linked them, and called them uncertain in some runs.
- **Showing the values** raised recall to 0.99 at the same precision, and is the best method by the rule above. We still hide them: a link should say that two numbers mean the same, whether or not they agree, and this test is too small to tell whether seeing the values makes a model pass over contradictions.
- **Requiring two runs to agree** doubled the cost without raising precision.

### Failures and exclusions

No call failed. Fifteen pairs were left out of the scores: 13 in noma and 2 in scabies.

### Limitations

- Three papers, all from PLOS journals and about public health. The models may have seen them in training.
- A model wrote the reference data, and nobody checked it. Its errors may resemble those of the model that was tested.
- The descriptions of the numbers in the text were also written for the reference data. Descriptions from ReproCrowd's own extraction may be less clear, which would make linking harder.
- The rules that tell values from labels in tables, and the hint about shifted headings, were written while looking at these papers.
- A result printed five times counts as ten pairs, so large groups weigh more. strongyloides holds half of all pairs.
- The matching by descriptors in code is a simple baseline that wasn't tuned.
- One model at one effort level.
- Hiding isn't perfect. Whole numbers below 100 stay visible where they aren't a result themselves, such as the 12 of "12 months". A `#` says that the number equals some hidden value, but not which one.
- The script is kept as it ran. Three weaknesses found in review can't have changed these results, because correcting them leaves all three prompts with hidden values unchanged: it ignores a number's sign when looking it up in a sentence, skips table cells that spell out "95% CI" beside values, and reads the hyphen in "1.2 - 3.4" as a minus. A fourth slightly affects the rounded-value method only: a value below a printed bound (0.0004 and <0.001) counts as a contradiction. Correcting that gives 249 right of 1301 links instead of 1296.

### Evidence

None linked. The runs only linked numbers and made no package, so there is no release in [forrtproject/reprocrowd-pilots](https://github.com/forrtproject/reprocrowd-pilots). The raw answers, the wrong and missed pairs for each run and the reference data are kept outside Git.
