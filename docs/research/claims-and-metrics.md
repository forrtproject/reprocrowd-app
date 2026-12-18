# Claim extraction approaches and reproducibility metrics (#110, #97)

These are research notes, not policy. They cover the parts of #110 and #97 that published material and the current code can answer. No third-party code or model was run, and no live benchmark was attempted. The decisions on what to adopt, and the outreach to Rachel Heyard (#97), stay with the team.

## #110 Published approaches to quantity and claim extraction

ReproCrowd's target extraction (`curation.py` with `prompts/targets.md`) asks an LLM to propose reported results with their printed values and sentence references. People then review the targets. Precision handling (`numbers.py`) and comparison (`compare.py`) are deterministic. An outside method would therefore fit as a *candidate generator or cross-check* for targets, not as a replacement for review.

All ten DOIs in the issue resolve (Crossref or DataCite, checked 18 December 2026). Performance figures are as the abstracts state them (via OpenAlex), on each paper's own data.

| Method | Unit extracted | Reported performance | Code / models | Fit to ReproCrowd targets |
|---|---|---|---|---|
| Quinex, [10.1016/j.xinn.2026.101391](https://doi.org/10.1016/j.xinn.2026.101391) | Quantities with entity, property, qualifiers; unit normalisation | F1 > 98% quantities, 82% entities, 87% properties | [FZJ-IEK3-VSA/quinex](https://github.com/FZJ-IEK3-VSA/quinex), mostly MIT with listed exceptions; models on Hugging Face (quantity model Apache-2.0); last push June 2026 | Closest to targets (number plus what it measures). The README notes that the context model drops Greek letters (λ, ε, ∆), which affects statistics such as η², χ² and α. Not trained on statistical reporting. A possible offline cross-check of target recall, if someone runs it in a sandbox |
| CONCORD, [10.1007/s10844-024-00885-6](https://doi.org/10.1007/s10844-024-00885-6) | Sentences with numerical claims (COVID-19) | Weighted F1 0.932 | Dataset described; weak-supervision labelling functions | Sentence-level flag only, domain-specific. Little to add beyond the current LLM pass |
| Achakulvisut et al., [10.48550/arxiv.1907.00962](https://doi.org/10.48550/arxiv.1907.00962) | Claim sentences in biomedical abstracts | +14 points F1 over a baseline without transfer learning | Tool released (per abstract) | Abstracts only; claims, not results |
| SciClaims, [10.18653/v1/2025.emnlp-demos.11](https://doi.org/10.18653/v1/2025.emnlp-demos.11) | Claims plus PubMed evidence and verification | System demo; no headline score in abstract | Web demo | Verification against literature, not against data |
| NSF-SciFy, [10.18653/v1/2026.acl-long.2118](https://doi.org/10.18653/v1/2026.acl-long.2118) | Claims and proposals from award abstracts (2.8M) | Extracted claims: "high precision but lower recall" | Dataset | Grant abstracts, not results sections |
| ClaimFlow, [10.18653/2026.emnlp-main.67](https://doi.org/10.18653/2026.emnlp-main.67) | Claims and cross-paper relations (NLP papers) | 0.81 macro-F1 for claim relation classification | Manually annotated dataset | Cross-paper stance; out of scope |
| Entity-anchored claim extraction, [10.48550/arxiv.2610.40196](https://doi.org/10.48550/arxiv.2610.40196) | Structured claim records from full text | Gold standard α = 0.80; silver-trained encoders beat gold-trained | CC BY 4.0 preprint | Its method of building a silver standard from an LLM ensemble is relevant to #198; its domain (sentiment-analysis papers) is not |
| Echoes of Citations, [10.1609/aaaiss.v8i1.42589](https://doi.org/10.1609/aaaiss.v8i1.42589) | Core claims, supervised by citances | Up to 18% higher precision, 22% more coverage than baselines | — | Headline claims, not individual results |
| Context Selection, [10.1145/3805696.3846042](https://doi.org/10.1145/3805696.3846042) | Finding → hypothesis → statistical evidence in full text | Retrieval helps hypothesis extraction; statistical-evidence extraction stays "substantially harder", moderate even with oracle paragraphs | CC BY 4.0 paper | The closest task to ReproCrowd's (linking a claim to its statistical evidence). Its negative result supports keeping human review of targets |
| DrugCon, [10.64898/2026.11.11.26367856](https://doi.org/10.64898/2026.11.11.26367856) | RCT conclusions and contradictions | F1 0.744 for contradiction detection | CC BY 4.0 preprint; benchmark of 542 pairs | Out of scope |

**Feasibility.** Only Quinex is a runnable tool aimed at numbers in context. Testing it would mean installing and running third-party code with its models on sample papers, inside a sandbox. That needs explicit authorisation and was not done. ReproCrowd's offline fixtures (`backend/tests/fixtures/*.jats.xml`, `scenario.py`) are too small and synthetic to estimate recall. A fair comparison needs papers whose reported results have been inventoried by hand, such as reviewed target lists from completed packages. The #2 shortlist names candidate papers.

**Research recommendation.** No published method replaces the LLM target pass. If target recall becomes a concern, the cheapest test is to run Quinex's quantity-span model on the results sections of a few reviewed packages. Count the printed statistics it finds that the reviewed targets lack, and the reverse. This is a research step, not a product change.

## #97 Heyard et al.'s reproducibility metrics

Rachel Heyard and colleagues' [living table](http://rachelheyard.com/reproducibility_metrics/) lists 50 metrics from a scoping review (preregistered at [osf.io/j65wb](https://osf.io/j65wb)). The table comes from [github.com/rachelHey/reproducibility_metrics](https://github.com/rachelHey/reproducibility_metrics) (CC BY 4.0), and its data are in [`metrics_table.csv`](https://osf.io/sbcy3) on OSF. A metric can carry several tags. Most are for replication with new data: 46 of the 50 are tagged "different data – same analysis". 13 are tagged "same data – same analysis", the setting of Track A, which reruns the authors' code. 12 are tagged "same data – different analysis", closer to Track B, which recreates the analysis from the paper's methods on the published data.

How the relevant metrics relate to what ReproCrowd computes now:

| Metric (table name) | ReproCrowd today | Note |
|---|---|---|
| Subjective reproducibility assessment | The Track A verdict (`verdict.py`): eight tiers decide each claim's status (`verified`, `verified_within_rounding`, `different_specification`, `unverifiable_blocked`, `failed_verification`) and a package status (`reproduced_original` … `failed_reproduction`); Track B gives per-result comparison statuses | ReproCrowd's rule is explicit and deterministic, so it is not subjective. It answers the table's question per claim |
| Mean relative effect size / percentage difference | `deviation` (% per number and table cell) in `comparison.json`, with the `threshold` setting | Already computed per result; not summarised across a paper |
| Reproducibility scale of workflow execution (Tonkaz) | Track A run outcome and repairs, Track B recreation, verdict tiers | A similar four-level idea (fully reproduced → not reproduced), designed for bioinformatics |
| Presence/absence of elements ensuring reproducibility; RipetaScore; RepeAT | Inputs, licences and data availability are recorded per package, but not scored | Transparency proxies; scoring them is a separate product decision |
| Significance criterion | Not computed | Could be derived for targets that are p-values (same side of α). Test statistics would need degrees of freedom and test type, which targets do not record. It ignores magnitude, as the table notes |
| Correlation between effects; Bland–Altman plot; modified Brinley plot | Not computed | Cross-result summaries of printed vs reproduced values. Most useful across many packages (pilots), not inside one report |
| Equivalence testing, small telescopes, Bayes factors, prediction intervals, meta-analysis, sceptical p-value | Not applicable | They compare effect estimates and their uncertainty from independent studies. ReproCrowd compares printed values with recomputations on the same data |

**Research recommendation.** ReproCrowd already covers the computational-reproducibility metrics that fit its two tracks: per-result agreement with an explicit rule, % deviation, and an ordered outcome scale. Most of the 50 metrics measure replication with new data and do not apply. Two candidates would add information without touching the deterministic verdict, if the team wants them:

1. An across-package summary of printed vs reproduced values (correlation or Bland–Altman) for pilot or benchmark reports.
2. A significance-agreement flag for targets that are p-values.

Both are product and policy decisions. Contacting Rachel Heyard to align terminology (e.g. mapping verdict tiers onto the table's "type of reproducibility") is outreach for the team.
