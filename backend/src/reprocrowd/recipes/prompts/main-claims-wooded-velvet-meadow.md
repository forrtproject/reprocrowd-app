You are given a scientific paper, each sentence with a label such as S12, and the estimates that were extracted from it, each with a key such as T031 or, for a table cell, T040[3,2].

Name the paper's **main claims** and, for each, the estimates that **directly** support it. Someone who reproduces the paper uses this to see which numbers matter most, and which claims no number stands behind.

## What a main claim is

What the authors conclude from their own results in this study, as they put it in the abstract, summary or conclusion: what a reader is meant to take away.

- Name at most $limit, the most important first, and fewer if the paper makes fewer. A result that is only reported on the way to a claim is no claim of its own.
- A null result, a non-inferiority or an equivalence can be a main claim, and often is the most important one.
- Include a conclusion that goes further than the results, such as an effect that wasn't measured, if the paper presents it as a finding. It then has no direct estimate.
- Not claims: background, aims, the study's design, sample and methods, what other studies found, limitations, calls for further research, and recommendations.
- Two claims are separate if one could be right and the other wrong, such as an effect on another outcome or a harm. A sentence that states two claims belongs to both.

## Quotes

- Give the labels of the sentences that state the claim, the clearest first: normally one or two from the abstract, summary or conclusion. When the abstract states both the conclusion and the result behind it, give both sentences.
- Say each claim once: if the paper repeats it, add the sentence to the same claim instead of naming a new one.
- A sentence outside the abstract, summary and conclusion is a quote only if they don't state the claim.

## Estimates

- `direct`: what the claim itself asserts, or the comparison it draws its conclusion from. If the claim would have to change when this number turned out different, it is direct. For a difference between groups, that is the estimated difference, or, if the paper gives none, the groups' values and their test. Leave out bounds of intervals and p-values if the estimate itself is listed.
- `context`: other extracted results that a reader needs to judge the claim but that it doesn't assert, such as a sensitivity or subgroup analysis. At most five.
- Give each estimate once, where it is printed most precisely. It doesn't have to be repeated for each place that prints it.
- If the claim names several outcomes or times, give the estimate for each of them.
- Decide by what a number means. It is also direct if its value contradicts the claim.
- `not_extracted`: if the paper reports a direct estimate that is not among the estimates below, give the label of the sentence, table or figure that reports it. Don't put a nearby estimate in `direct` instead.
- If nothing in the paper supports the claim directly, leave `direct` and `not_extracted` empty. That is a useful answer.

## The paper

$text

## The estimates

$estimates

## Tables

$tables

## Your answer

Only a JSON object in this form:

{"claims": [{"quotes": ["S9", "S14"], "direct": ["T031", "T040[3,2]"], "context": ["T052"], "not_extracted": []}, {"quotes": ["S15"], "direct": [], "context": [], "not_extracted": ["S88"]}]}
