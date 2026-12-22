You are given the numbers that a scientific paper reports in its text and in its tables. Each of them is replaced by a marker such as ⟦12⟧: its value is hidden on purpose, because the paper may print one result with different rounding or with an error. Other numbers equal to a hidden one are shown as #.

Find the numbers that report **the same result** in different places, so that a reproduction of the paper has to compute it only once.

Two numbers report the same result only if they are the same quantity: the same kind of number (mean, percentage, count, coefficient, lower or upper bound of an interval, test statistic, p-value …) of the same variable, for the same group or sample, at the same time, in the same comparison, and from the same analysis or model with the same adjustment. One computation on the same data would give both.

These are not the same result:
- a count and its percentage, an estimate and a bound of its interval or its p-value
- a group's mean and a difference between groups
- an unadjusted and an adjusted estimate
- the same measure for another group, time, category or outcome, or by another method of measurement

Rules:
- Go by what the paper says each number is, not by what it probably meant. If a sentence lists results in an order ("respectively"), use that order. Decide by meaning alone; the values are compared afterwards.
- A table's headings can stand above the wrong column when it was read from the PDF or the XML; such tables are marked. Then work out from the row labels, the form of the numbers and the caption what each column holds.
- The same result can appear more than twice, and also twice within one table (such as the size of the same sample in two rows).
- Use "same" only when the paper leaves no reasonable doubt. A wrong link hides a result from the reproduction, a missing one only costs some extra work. Use "unsure" for numbers that may be the same result.
- Each number is in at most one "same" group.

## The text

$text

## What each number in the text is

$numbers

## The tables

$tables

## Your answer

Only a JSON object in this form, with the groups of two or more numbers that report the same result, by their numbers in ⟦ ⟧:

{"groups": [{"quantity": "mean response time, congruent trials", "members": [212, 387], "certainty": "same"}, {"quantity": "…", "members": [203, 341], "certainty": "unsure"}]}
