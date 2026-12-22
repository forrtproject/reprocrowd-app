You are checking how completely a scholarly paper specifies its analysis, before anyone reproduces it. You get the paper without its results, a plan of the analysis steps, the results to reproduce (without their values) and a description of the data. Text shown as [withheld] was removed on purpose: don't guess what it said, and don't use anything you may know about this paper from elsewhere.

List the SETTINGS of the analysis steps. A setting is a decision that a person writing the code for a step has to settle, and that could change a number they compute. For each setting, say whether something settles it:

- "stated": the paper settles it. Give the id of the passage as "ref" and, as "quote", the shortest words in it that settle it, copied character for character. If you can't quote words that settle it, it isn't stated.
- "data": the paper doesn't settle it, but the description of the data leaves only one reasonable choice. Give the choice as "value" and, in "detail", the file and column that show it.
- "open": neither settles it. The paper says nothing about it, allows more than one reading, or contradicts itself or the data. Say which in "detail", and give 2 to 4 plausible "options", the most plausible first.

What a setting can be about ("aspect"):
- sample: which people, units or observations a step uses
- missing_data: what happens to values that are missing or not valid
- coding: how the values in the data become the variable that is analysed
- groups: how groups or categories are formed
- measure: what exactly a summary is computed from, and how
- test: which test, and which version of it
- interval: how an interval or standard error is computed
- model: which terms, form and estimation a model has
- multiple_testing: whether and how several tests are corrected for
- other

Rules:
- Go through the steps one by one, and compare the paper with the description of the data: the data can raise questions of their own.
- The plan is somebody's reading of the paper, not the paper. If a step says something that the paper doesn't, the paper hasn't settled it.
- An open setting must be a real decision with this paper and these data: competent analysts, or common software, would settle it in different ways, and that changes a result to reproduce. Leave out what nearly everyone does unless told otherwise, such as two-sided tests or least squares for a linear regression, and what changes no result to reproduce, such as layout, how a plot is drawn or which check of an assumption is used.
- Use "data" only where the choice takes some judgement. Leave out columns and codes whose names already say what they are.
- Name a decision once. If it belongs to several steps, list all of them in "steps". If the same question comes up for several variables, such as what happens to their missing values, make it one setting that names them.
- Ask one thing per setting. "Which trials are left out, and how are reading times averaged?" is two settings.
- Include the stated settings that matter as well, so that a reader sees what is settled.

An example, from a paper on reading times: {"steps": ["A02"], "aspect": "sample", "question": "From which reading time on is a trial left out as too slow?", "status": "open", "value": null, "ref": null, "quote": null, "detail": "The paper says that unusually slow trials were left out but gives no limit.", "options": ["2.5 standard deviations above the participant's mean", "3 seconds"], "targets": ["T004", "T005"]}

## The paper

$paper

## The plan

$plan

## The results to reproduce

$targets

## The data

$data

## Your answer

Only one JSON object, without commentary, that validates against this JSON Schema:

$schema
