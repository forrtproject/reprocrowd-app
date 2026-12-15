# Descriptive reproducibility example

Jamie Cummins, Malte Elson & Nicholas J. DeVito (2026) present a worked example
in §5 and Table 2 of their preprint
[*Descriptive Reproducibility*](https://doi.org/10.31222/osf.io/5439n_v1).
The fixtures adapt that example. The vaccination study described in
`paper.jats.xml` and its results are fictional.

In both `paper.jats.xml` and `analysis.R`, material from the preprint retains
its [CC BY 4.0 licence](https://creativecommons.org/licenses/by/4.0/).
ReproCrowd’s contributions to both files are covered by the repository’s
[MIT licence](../../../../LICENSE).

The fixture retains the omitted region covariate and the conflicting significance
thresholds. It rewrites the analysis in base R, changes the missing-data rule,
adds a reported length-of-stay model and adds an older-adult subgroup fit to
the script.
