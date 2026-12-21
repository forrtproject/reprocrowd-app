Extract the quantitative and categorical RESULTS reported in the following excerpts of a scholarly paper. They are reproduction targets for a computational reproducibility check.

Every sentence, figure and table has an id in square brackets. Each result must cite the id(s) it comes from in "refs".

Guidelines:
- Group the results into bundles. A bundle is one finding: an estimate or test with everything the paper prints about it. Its "numbers" are those printed numbers, each with a "role": the point value ("point"), the bounds of its interval ("interval_lower", "interval_upper"; "label" names the interval, e.g. "95% CI"), "se", "sd", "min", "max", the sample size ("n"), "count", "percent", the test statistic ("statistic"; "label" names it: t, F, chi2, z), the degrees of freedom ("df"), the p-value ("p_value"), and "other" for any other number, which "label" then names. The bounds of an estimate's interval and its test are numbers of the same bundle, not bundles of their own. Skip numbers that are not results (years, citations, section numbers, parameter settings).
- Use "parent" to nest bundles where the paper does: a comparison above the group summaries it compares, a model above its coefficients, a sample description above the descriptive statistics of each variable, a frequency distribution above its categories. A bundle that only groups others may have no numbers.
- Every number that is a result appears exactly once, in one bundle. When two numbers of a bundle have the same role, "label" tells them apart. A number needs "refs" only where they differ from its bundle's. Numbers have no "description" of their own: the guideline on "description" below is for the bundle's, and each number's is made from it, its role and its label.
- Checkable qualitative findings go in the "findings" of the bundle they are about, or of a bundle of their own.
- Tables go in "tables" and figures in "figures", not in bundles. Give a table or figure the "bundle" key of the finding it belongs to; leave it null for one that stands on its own.
- "categorical": checkable qualitative findings. "expected" is REQUIRED: the finding as a short string (e.g. "significant", "not significant", "positive"). "options" lists every answer the claim chooses among: 2 to 8 short, mutually exclusive strings worded alike (e.g. "favors M1" / "favors M2" / "no difference"; "significant positive" / "not significant" / "significant negative"). The options must include the finding you gave in "expected", word for word; never add the word "expected" as an option. A reproduction is labelled with one of them without seeing which one the paper reports. Leave "options" null for other types.
- "table": each table you are asked about becomes exactly ONE item. "expected" is the rows of cell strings exactly as printed, header row(s) included. Tables are listed one row per line, cells separated by tabs; a cell that spans several columns or rows is listed once, in the first slot it covers, and the other slots are empty. Keep every row's empty cells as "" so all rows have the same length and columns stay aligned. Cite the table id.
- "figure": only for figures whose content can be re-plotted. "expected" is null. Cite the figure id.
- "number": "expected" is a STRING exactly as printed, preserving trailing zeros and scientific notation ("76" with unit "%" for 76%). Use "comparator" for bounds ("p < .001" → "<" with ".001"). Leave "decimals" null for strings: the server derives precision from the exact printed token.
- Hedged numbers ("about", "approximately", "roughly", "around", "nearly", "almost", "~", "≈") take comparator "~", never "=" or null. "expected" is still the printed token alone, with no decimals added ("about 40 minutes" → "40", unit "minutes", comparator "~").
- "description" names the quantity the number literally is in its sentence: what was counted, measured or estimated, and in which group or condition. Do not describe a quantity inferred from the authors' reasoning around it; a derived quantity becomes an item only where the paper states it as a number of its own.
- Keep the paper's scale and unit. Never convert between counts, percentages and proportions, or between units: "unit" is the unit printed with the number or stated for it in the text or table ("%" only for a printed percentage).
$instructions
Output ONLY one JSON object, with no commentary and no code fences, that validates against this JSON Schema:

$schema

EXCERPTS:

$document
