EXCERPTS:

$document

Extract the quantitative and categorical RESULTS reported in the excerpts above of a scholarly paper. They are reproduction targets for a computational reproducibility check.

Every sentence, figure and table has an id in square brackets. Each result must cite the id(s) it comes from in "refs".

Guidelines:
- One item per distinct reported number: estimates, confidence-interval bounds (as separate items), test statistics, p-values, percentages, sample sizes, means, SDs. Skip numbers that are not results (years, citations, section numbers, parameter settings).
- Exclude explanatory diagrams, illustrative examples, and PRISMA or other process flowcharts. Skip their hypothetical values and screening counts even when repeated in prose, captions or tables. Keep the analysed sample size (e.g. studies contributing to a pooled estimate) and any actual findings reported alongside them.
- "categorical": checkable qualitative findings. "expected" is REQUIRED: the finding as a short string (e.g. "significant", "not significant", "positive"). "options" lists every answer the claim chooses among: 2 to 8 short, mutually exclusive strings worded alike (e.g. "favors M1" / "favors M2" / "no difference"; "significant positive" / "not significant" / "significant negative"). The options must include the finding you gave in "expected", word for word; never add the word "expected" as an option. A reproduction is labelled with one of them without seeing which one the paper reports. Leave "options" null for other types.
- "table": create exactly ONE item for each results table except the mixed tables described below. Set "expected" to null — do NOT transcribe the table rows; the server populates the table cells deterministically from the cited table id. Cite the table id (e.g. "tab1") in "refs" and write a clear "description".
- If a table mixes results with screening counts or illustrative examples, omit the whole-table target. Extract only its actual findings as individual "number" or "categorical" items citing the table id.
- "figure": only for plots of results that can be regenerated from the study data and analysis, such as a forest plot of estimated effects. "expected" is null. Cite the figure id.
- "number": "expected" is a STRING exactly as printed, preserving trailing zeros and scientific notation ("76" with unit "%" for 76%). Use "comparator" for bounds ("p < .001" → "<" with ".001"). Leave "decimals" null for strings: the server derives precision from the exact printed token.
- Hedged numbers ("about", "approximately", "roughly", "around", "nearly", "almost", "~", "≈") take comparator "~", never "=" or null. "expected" is still the printed token alone, with no decimals added ("about 40 minutes" → "40", unit "minutes", comparator "~").
- "description" names the quantity the number literally is in its sentence: what was counted, measured or estimated, and in which group or condition. Do not describe a quantity inferred from the authors' reasoning around it; a derived quantity becomes an item only where the paper states it as a number of its own.
- Keep the paper's scale and unit. Never convert between counts, percentages and proportions, or between units: "unit" is the unit printed with the number or stated for it in the text or table ("%" only for a printed percentage).
$instructions
Output ONLY one JSON object, with no commentary and no code fences, that validates against this JSON Schema:

$schema
