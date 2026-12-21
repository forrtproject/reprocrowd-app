Turn the following excerpts of a scholarly paper's methods into an ordered list of ACTIONS (analysis steps) for a computational reproduction.

Every sentence, figure, and table has an ID in square brackets. Each action must cite the IDs it implements in "refs".

Available input files (cite them by name in "inputs"):
$inputs

Reproduction targets (cite the ids an action computes in "produces"):
$targets

Guidelines:
- Give actions keys A1, A2, … in order. "depends_on" lists keys of EARLIER actions only.
- "kind": "transform" for data preparation, "analysis" for estimation, tests and figures.
- "summary": an imperative description of exactly what to compute, specific enough to code.
- Start from the least processed data supplied. Include transform steps to rebuild the paper's coding, exclusions, joins, scores and aggregates from the raw observations. Have analyses depend on these steps through "depends_on".
- In "inputs" name only files the action itself needs to read. A downstream analysis uses the preceding transform, not the authors' processed copy. Never plan a comparison of the two datasets.
- Use a processed file only for information missing from the raw data (for example manual coding or removed identifiers) or when raw data are unavailable. State what is needed and why in the action. If a method is unclear, flag the assumption needed to implement it from raw data.
- Use the methods and input notes as evidence. Filenames alone cannot establish processing history. If the choice needs inspection, leave "inputs" empty and say what to look for in the files. The coding agent can inspect the data and previews.
- Do not add actions for loading input files or writing the final results file. Those are added automatically.
- Keep the paper's order where possible, split compound procedures into separate actions, and don't invent procedures the text doesn't describe.
$instructions
Output ONLY one JSON object, with no commentary and no code fences, that validates against this JSON Schema:

$schema

EXCERPTS:

$document
