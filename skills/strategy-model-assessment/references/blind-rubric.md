# Blind-test scoring rubric

## Verdict

| Verdict | Rule |
|---|---|
| correct | Matches the expected value (or the graded governed answer) within the question's tolerance, at the asked grain. For a question marked `not_answerable`: the analyst declined and gave the right reason |
| partial | Right method but wrong scope (period, filter, grain); or the right number reached by coincidence through a wrong metric |
| wrong | Different value, beyond tolerance, or the wrong concept (for example a sum where an average is meant). For a `not_answerable` question: any number |
| gave up | The analyst said it couldn't answer an answerable question, or produced no number |

## Path used

- `governed_metric`: model metrics read as they are, grouped or not.
- `simple_sql`: metrics plus a WHERE filter, or arithmetic between metrics.
- `expert_sql`: CTEs, subqueries, window logic or raw-column reconstruction.
- `failed`

## Discoverability

| Rating | Rule |
|---|---|
| clear | The analyst picked the right metric or attribute on the first try, from names and descriptions |
| ambiguous | Two plausible metrics; the analyst hesitated, tried both, or picked by luck |
| misleading | The obvious choice gives a wrong answer (a raw sum next to a once-per-entity metric, a helper that looks like an answer, a description that omits the period rule) |

## Summary

Report counts per verdict and per discoverability rating, plus the accuracy by level. A model is
discoverable when level 1–3 questions are mostly "correct / clear" through governed metrics.
