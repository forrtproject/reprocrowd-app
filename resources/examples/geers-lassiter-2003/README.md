# Affective expectations and need for cognition

This Track B example recreates 44 numerical results from Röseler and colleagues’ replication of Geers and Lassiter (2003). A fresh Codex context (GPT-6.3 Astra) used the revised manuscript, questionnaire, variable definitions, raw responses and target names. It saw the published values in the paper. The project contains no original analysis scripts, prepared datasets or earlier results as inputs.

Run `Rscript analysis.R` from this folder with R, effectsize and jsonlite installed. We tested R 4.6.1 and effectsize 1.0.3. Results are in `outputs/results.json`. The report compares all 44 at printed precision. The identifiers retain their original numbers so that the selection is traceable.

## Findings

26 estimates matched at printed precision. The interaction remained small, F(2, 246) = 0.913, p = .403. The comparison of the two studies was sensitive to how the effect sizes were derived. Under the assumptions below, Q(1) = 1.305, p = .253.

## Decisions and limitations

- I treated blank cells and −9 as missing. I averaged available BK01 and NC01 items separately and required both means and a known RD01 condition (N = 252). All participants had three affect ratings. One had 15 valid NFC items and the rest had 16. The paper gives no item-level missingness rule. Requiring FINISHED in addition to these criteria would reduce the sample from 252 to 251. Using FINISHED alone would keep 252 but exchange one participant for another.
- I used the observed 1–9 affect scale and the 1–7 NFC scale. Despite negative wording, all NFC items correlated positively with the mean of the other 15 within each questionnaire version (range .237–.689), suggesting the export already accounts for direction. I applied no reversals. The coding key was unavailable.
- RD01 codes 1, 2 and 3 indicated positive, negative and no expectation. I used treatment contrasts with negative as reference, continuous uncentred NFC, and their interaction. I used sequential sums of squares with condition first, ordinary η² and two-sided 90% noncentral F intervals from effectsize. The paper leaves the interval procedure and sums of squares unclear. Subgroup regressions used separate residual variances as indicated by the reported slope degrees of freedom.
- The one-way tests used BK03_07 and mean affect respectively. I computed balanced three-group ANOVA power at f = .20 and α = .05. The attention key was false, true, false, true. Code 2 indicated checked, verified against IK01 counts. One missing check was excluded only from the restricted model.
- T115–116 are conditional on interpreting Tables 3–4 literally. I converted the earlier study's F(1, 154) = 6.40 and the newly fitted interaction F into partial η² via F × df1 / (F × df1 + df2), the quantity recoverable from F alone. I used Fisher z = atanh(√η²), approximate variances 1/(N − 3) for N = 160 and 252, and squared the z difference divided by its variance. The earlier test concerns one contrast while the replication tests two degrees of freedom. Both conversions discard sign and the correlation variance formula is approximate for these statistics. The paper gives no exact variance rule. Its study coefficient would imply a replication z near zero, whereas the raw-data interaction gives .0860. The reported moderator test cannot be recovered under these assumptions.
