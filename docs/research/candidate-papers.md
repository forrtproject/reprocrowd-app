# Candidate papers for pipeline test runs (#2)

These are research notes, not policy. Using a paper as a committed test fixture, or redistributing its text, data or code, needs a separate team decision (see [Redistribution](#redistribution)).

Checked on 18 December 2026 against primary public records only:

- article licence from [Crossref](https://api.crossref.org)
- PMCID from the [PMC ID converter](https://pmc.ncbi.nlm.nih.gov/tools/idconv/)
- full-text JATS from Europe PMC's `fullTextXML` and from PLOS's own JATS endpoint (`journals.plos.org/…/article/file?type=manuscript`), the two sources `openalex.py` tries
- data and code from each article's Data Availability statement, then the repository's public file listing (OSF, Zenodo and GitHub APIs)

No data or code was downloaded or run. Counts of tables, figures and display formulas come from the JATS.

Every article below is CC BY 4.0 according to Crossref. PLOS served JATS for all of them. Europe PMC's full-text service returned HTTP 503 for about half the requests that day. Those papers are marked "PMCID only": PMC lists them, but their Europe PMC XML could not be confirmed.

## Shortlist

### Data and analysis code public (Track A and Track B)

| Paper | PMCID / Europe PMC XML | Tables / figures | Repository and contents | Repository licence | Why it is useful |
|---|---|---|---|---|---|
| Kuper et al. (2021), [10.1371/journal.pone.0245719](https://doi.org/10.1371/journal.pone.0245719) ¹ | PMC7880467 / PMCID only | 6 / 3 | [osf.io/buvp2](https://osf.io/buvp2): 7 R scripts (incl. `tables.R`, robustness scripts), 6 CSV, 17 XLSX output tables | none set | Scripts are organised per table, so targets map directly to code; robustness analyses test the descriptive check's `code_only` list. |
| Vieira et al. (2023), [10.1371/journal.pone.0287404](https://doi.org/10.1371/journal.pone.0287404) | PMC10321650 / confirmed | 4 / 6, 1 formula | [osf.io/j9th2](https://osf.io/j9th2): 8 R scripts (main script, helpers in `funs/`), `Data.csv` with codebook | CC BY 4.0 | Moderation model with a codebook; clear licence; helper functions spread across files. |
| Marx et al. (2024), [10.1371/journal.pone.0302890](https://doi.org/10.1371/journal.pone.0302890) | PMC11093349 / confirmed | 6 / 0 | [osf.io/jfxk4](https://osf.io/jfxk4): one R script and one CSV per study, variable documentation, preregistration | CC BY 4.0 | Two studies with a preregistration, so the paper, the plan and the code can be compared; table-heavy. |
| Upshaw et al. (2022), [10.1371/journal.pone.0277220](https://doi.org/10.1371/journal.pone.0277220) | PMC9671478 / PMCID only | 10 / 7 | [osf.io/bj7zf](https://osf.io/bj7zf): 2 R scripts (136 KB and 104 KB), 2 CSV (behavioural 22 MB, EEG 66 KB) | CC0 1.0 | Many tables and long scripts: a stress test for target coverage and descriptive-check budgets. |
| Wahn et al. (2023), [10.1371/journal.pone.0286102](https://doi.org/10.1371/journal.pone.0286102) | PMC10198496 / confirmed | 0 / 6 | [osf.io/qbgm3](https://osf.io/qbgm3): 1 R script, 20 CSV (experiment files and per-participant raw files) | none set | Results reported in text and figures only; raw per-participant files test data assembly. |
| Charles et al. (2021), [10.1371/journal.pone.0242546](https://doi.org/10.1371/journal.pone.0242546) | PMC7840012 / PMCID only | 3 / 3 | [osf.io/npdzm](https://osf.io/npdzm): 1 R script (48 KB), 5 CSV in long and wide formats | none set | Small, self-contained; long/wide data versions test variable mapping. |
| Swami et al. (2022), [10.1371/journal.pone.0269629](https://doi.org/10.1371/journal.pone.0269629) | PMC9258883 / PMCID only | 1 / 1 | [osf.io/amz7v](https://osf.io/amz7v): 2 R scripts, 2 SPSS `.sav` data files, SPSS syntax | none set | Experience-sampling multilevel models; data in SPSS format read from R. |

### Data public, no analysis code (Track B only)

| Paper | PMCID / Europe PMC XML | Tables / figures | Repository and contents | Repository licence | Why it is useful |
|---|---|---|---|---|---|
| Marcon et al. (2026), [10.1371/journal.pdig.0001440](https://doi.org/10.1371/journal.pdig.0001440) ¹ | PMC13278394 / confirmed | 2 / 2 | [osf.io/a594r](https://osf.io/a594r): one CSV (dataset and coding) | none set | One coded content-analysis file; simple recreation case. |
| Vinas et al. (2026), [10.1371/journal.pdig.0001490](https://doi.org/10.1371/journal.pdig.0001490) ¹ | PMC13349150 / PMCID only | 0 / 2 | [osf.io/6nkrm](https://osf.io/6nkrm): 2 CSV (one per experiment), instructions and a data notebook as PDF | none set | Two experiments, results in text and figures only; the PDF notebook documents variables but is not code. |
| Vitro et al. (2022), [10.1371/journal.pone.0271954](https://doi.org/10.1371/journal.pone.0271954) | PMC9328541 / PMCID only | 4 / 4 | [osf.io/c9n4v](https://osf.io/c9n4v): one CSV, one DOCX | none set | Repeated survey waves with trend analyses; four tables to recreate. |

### Edge cases (code in formats Track A cannot run)

| Paper | PMCID / Europe PMC XML | Tables / figures | Repository and contents | Repository licence | Why it is useful |
|---|---|---|---|---|---|
| Bocian et al. (2024), [10.1371/journal.pone.0298293](https://doi.org/10.1371/journal.pone.0298293) | PMC10868870 / confirmed | 1 / 6 | [osf.io/aq4tg](https://osf.io/aq4tg): SPSS `.sav` data and `.sps` syntax in one component | none set | SPSS syntax only: tests the descriptive check without a run, as `contracts.md` allows for proprietary runtimes. |
| Otten et al. (2023), [10.1371/journal.pone.0283257](https://doi.org/10.1371/journal.pone.0283257) | PMC10075405 / PMCID only | 6 / 6 | [osf.io/dfbva](https://osf.io/dfbva) and four components: 5 JASP files, 5 CSV, 4 XLSX | none set | Analyses saved as JASP files rather than scripts: shows what `inputs/` discovery does with them. |

¹ Suggested in the #2 comments.

## Checked and not shortlisted

| Paper | Reason |
|---|---|
| [10.1371/journal.pdig.0001493](https://doi.org/10.1371/journal.pdig.0001493) ¹ | Zenodo [10.5281/zenodo.19883140](https://doi.org/10.5281/zenodo.19883140) (CC BY 4.0) holds screening and extraction spreadsheets for a descriptive quality appraisal; no analysis code, and few computed results to recreate. |
| [10.1371/journal.pcsy.0000125](https://doi.org/10.1371/journal.pcsy.0000125) ¹ | Not in PMC (the ID converter has no record), so no Europe PMC JATS; PLOS JATS is available. The code ([github.com/jecarica/TopoGNN](https://github.com/jecarica/TopoGNN)) has no licence, and the analyses train graph neural networks on external benchmark datasets, which is heavy to rerun. |
| [10.1371/journal.pone.0270399](https://doi.org/10.1371/journal.pone.0270399) | The OSF project named in the Data Availability statement returns HTTP 410 (gone). |
| [10.1371/journal.pone.0246065](https://doi.org/10.1371/journal.pone.0246065) | One `.dat` file, no code. |
| [10.1371/journal.pone.0289403](https://doi.org/10.1371/journal.pone.0289403) | SPSS data file only. |
| [10.1371/journal.pone.0281779](https://doi.org/10.1371/journal.pone.0281779) | The OSF project lists an R script and PDFs but no data files. |
| [10.1371/journal.pone.0257728](https://doi.org/10.1371/journal.pone.0257728) | SPSS data and syntax only, linked through view-only URLs. |
| [10.1371/journal.pone.0245460](https://doi.org/10.1371/journal.pone.0245460) | Data not shared (IRB restriction). |

Candidates came from the #2 comments and from a [PLOS search API](https://api.plos.org) query: research articles from 2021–2025 in the Psychology subject area that mention `osf.io` and an "R script", sorted by views. The shortlist is therefore PLOS-only and psychology-heavy. A Europe PMC query across other open-access journals (eLife, Royal Society Open Science, PeerJ) would broaden it, but the search service was unavailable that day.

## Repeat the sentence parser check

The parser test uses João Vieira, São Luís Castro and Alessandra S. Souza (2023), [Psychological barriers moderate the attitude-behavior gap for climate change](https://doi.org/10.1371/journal.pone.0287404), *PLOS ONE*, 18(7), e0287404. The publisher's [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) manuscript XML retrieved on 27 December 2026 uses JATS 1.1d3. The [test](../../backend/tests/test_sentence_ids.py) pins the exact file by SHA-256 and checks sentence IDs in the abstract, methods, results and conclusions, including the captions of Table 4 and Figure 6.

Run from the project root. The command removes the temporary download when it finishes. Without the environment variable the offline suite skips this case and still checks the synthetic fixture.

```sh
(
  paper_dir=$(mktemp -d) || exit 1
  trap 'rm -rf -- "$paper_dir"' EXIT
  curl -fsSL 'https://journals.plos.org/plosone/article/file?id=10.1371/journal.pone.0287404&type=manuscript' -o "$paper_dir/vieira.jats.xml" &&
  REPROCROWD_VIEIRA_JATS="$paper_dir/vieira.jats.xml" uv run --project backend pytest backend/tests/test_sentence_ids.py -k vieira
)
```

## Redistribution

The article text is CC BY 4.0, which permits redistribution with attribution. Three repositories carry an explicit licence: CC BY 4.0 (Vieira, Marx) and CC0 1.0 (Upshaw). The other OSF projects set no licence. Without a licence, even local test runs rely on the authors' sharing statement or an applicable legal basis, such as a text-and-data-mining or research exception. Their data and code should not be copied into this repository or into published packages unless the authors grant a licence.

`contracts.md` ties some sharing to the recorded `redistribution_allowed` value. The descriptive check's code quotes are shown only when it is `yes`. Zenodo deposits and pilots leave out `inputs`, and database submission is refused, only when it is `no` or `restricted`; `unknown` does not by itself keep inputs out. Committing a real article as a fixture (#5's last criterion) needs a team decision: whether CC BY XML may be committed with an attribution file.
