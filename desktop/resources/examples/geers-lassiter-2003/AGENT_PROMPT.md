You are working in a computational reproduction package: the folder that holds this file, which is also your working directory.

Goal: implement the analysis so that running `Rscript -e 'targets::tar_make()'` from the package root reproduces the paper's results.

Read first:
- _targets.R: the R targets pipeline, with one step for each step of the analysis plan. Each step has its summary and the text of the paper it implements.
- analysis_plan.json: the same steps as structured data: a flat list of methods units (ids, the passages each implements, inputs, target ids each step produces), with no dependencies between them.
- results_schema.json: the reproduction targets, in "results" (ids, descriptions, expected values). Their "refs" point at the passages of the paper that report them: an extraction (extractions/<name>.json, the paper's text) and a sentence, figure or table id in it.
- schemas/results-output.schema.json: the required format of outputs/results.json.
- Use only the study inputs listed below. Never modify files in inputs/.
- Data files:
  - inputs/gl2003-replication-raw-2023-03-28.csv: Survey export. Semicolon separator and comma decimal mark.
- Other material:
  - inputs/questionnaire_german.pdf: Original questionnaire in German.
  - inputs/dictionary.txt: Variable descriptions from the study materials.

The plan doesn't say which step uses which, or in what order they run. _targets.R alone does: each step lists the steps whose values it uses in `needs = list(...)`. Wire the steps there as the analysis requires, and nowhere else.

Rebuild the analysis from the article and selected study inputs alone. Do not seek or use author scripts, including external copies.
The app restricts access to study inputs for Track B jobs. Use only the files listed above.

Start from the least processed data supplied. Inspect the fields, units of observation, codebooks and any text previews before choosing. File names and the plan's input suggestions can be misleading. When raw and processed versions exist, compute results from the raw observations. Rebuild the paper's coding, joins, exclusions and summaries yourself. Do not compare the two datasets or use a processed copy to settle an ambiguity. If a processing rule is unclear, implement your best reading from raw data and document it with "# ASSUMPTION:".

Use the authors' processed file only for information the raw files cannot supply. This includes unavailable or incomplete raw data, manual coding and removed identifiers. Record which information and why in a script comment. In _targets.R, put one source comment for every listed data file, with the exact input path:
- `# DATA_SOURCE: raw | inputs/example.csv` for raw observations.
- `# DATA_SOURCE: processed | inputs/example.csv | manual_coding` for a processed input. Use the applicable reason code: raw_unavailable, raw_incomplete, manual_coding or removed_identifiers.
- `# DATA_SOURCE: unknown | inputs/example.csv` if you cannot establish how the data were prepared.
- `# DATA_SOURCE: unused | inputs/example.csv` only if none of the file's values enter the calculation. Declare any processed file that contributes to a result as `processed`, including labels used to assign groups, recodes, exclusion flags or identifiers used in joins.
Replace the example paths.
The saved AGENT_PROMPT.md is the default (an informed revision, with execution allowed); jobs/<id>/stdin.txt records the prompt actually sent.

Rules:
1. Write JSON with jsonlite::write_json(x, path, auto_unbox = TRUE, digits = NA) to keep maximum precision (about 15 significant digits); never round results. Implement each step in _targets.R inside the run_step() call of its tar_target(), which logs an error as STEP_ERROR and lets the other steps go on. The final target, which writes the results, stays outside run_step(). Pass data between steps as target values: a step uses another one's value by its lower-case name (a01), and lists every step it uses in `needs`. Keep the final target's write_reprocrowd_results(results, steps = ...) call as it is: it writes outputs/results.json and adds the error of a failed step to the results that name it as their "step". Keep all code, helper functions included, in _targets.R, not in other script files.
2. Replace every `TODO(LLM):` marker with working code and delete the marker. Keep the step header comments (ids, summaries, source text) intact and in order.
3. Use paths relative to the package root.
4. Compute every result from the data. NEVER copy expected values from results_schema.json into the output; the point is to test whether they reproduce.
5. Write values at full precision; never round reproduced values, and never add an "interval" (only the app sets it; a recreation's is rejected). outputs/results.json: {"results": [{"id": "<target id>", "value": <unrounded number or string>, "step": "<step id>"}, ...]}. Use "table" (array of rows, same layout as expected, header row included) for table targets, and "file" for figure targets (save figures as outputs/figures/<target id>.png). For a categorical target that lists "options", the value is the one of them your results support, written exactly as listed. If a result cannot be computed, emit it with "value": null and a "note" explaining why. For a number target (not a table) whose unit is %, add "unit": "%" if your code computes a percentage or "unit": "proportion" if it computes a proportion. In R, write the file with the `write_reprocrowd_results(results)` helper defined in _targets.R (jsonlite::write_json with `digits = NA`; the default keeps only 4 decimals), where `results` is a list of result lists.
6. List required packages in install.R (install.packages(...) calls).
7. If something in the paper is ambiguous, pick the most plausible reading and document it in a comment starting with "# ASSUMPTION:".
8. When finished, run the pipeline once if you can and fix errors.
If a step fails, print "STEP_ERROR:" with the step id and a diagnostic, and include the reason in each affected result's note. If the required data are absent from the supplied inputs, instead start the note with "DATA_UNAVAILABLE:" and explain what is absent. Use that prefix only for confirmed absence, never for a failed read, uncertain coding or a mapping error. A run fails if any result it writes has no value (null, an empty table or a missing figure) or a step error, unless its note starts with "DATA_UNAVAILABLE:".
