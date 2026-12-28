# Question count and mix by maturity

`scope` estimates the level from names, descriptions, formulas and profiles. Confirm it, then size the
question bank. The user's own count or mix always wins.

| Level | Default count | Quick count | Mix L1/L2/L3/L4/L5 | Emphasis |
|---|---|---|---|---|
| M0 raw build | 40 | 15 | 35/35/20/10/0 | Grain, aggregation, types, codes, relationships. Most findings are structural; group repeated defects into one finding per pattern. Many questions will be "not answerable" or "expert SQL": that's the evidence. |
| M1 cleaned | 60 | 20 | 25/30/25/15/5 | Snapshot semantics, once-per-entity amounts, counts, lookups. |
| M2 decoded | 80 | 25 | 20/25/25/20/10 | Governed core measures, conditional metrics, period rules. |
| M3 governed | 100 | 30 | 15/20/25/25/15 | Edge semantics (per-group "latest", dropped rows, filters dropping level rules), discoverability. |
| M4 analyst-ready | 100 | 30 | 10/15/25/30/20 | Level 4–5 analysis, cross-period comparisons, performance, blind-test discoverability. |

Every use case gets at least one question, and high-priority use cases get more (quick option: every
high-priority use case gets one; others may go uncovered and are listed in `meta.json`). Include
questions the model probably cannot answer.

Expected values, strongest first:
1. `reference`: a trusted source (user file, warehouse SQL, published report).
2. `recomputed`: computed outside Strategy from an extract the user provides.
3. `same_model`: raw-column SQL on the same model, for example once-per-entity recomputation
   (`SUM` of per-entity `MAX` of per-entity-per-period values). This checks consistency only.

Aim for expected values on at least a third of the bank. Grade the rest by review: answer path,
plausibility against profiles, and agreement between related questions.
