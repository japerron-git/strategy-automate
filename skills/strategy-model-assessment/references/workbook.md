# The "Suggested changes" workbook

Built by `python3 $S/workbook.py build --dir . --out <file>.xlsx` (needs openpyxl). It is one of two ways to collect
decisions; the other is the conversation (`review.md`, step 2). Both end in `findings.json`, the record.

| Tab | Content |
|---|---|
| Summary | Model, round, the engine commits it was made and assessed with, assessment depth (full or quick, with the use cases a quick run left uncovered), maturity estimate and signals, which questions ran (a partial round), verdicts by level, blind tests and how they were kept blind, questions governed metrics answer, the model description's size, findings by impact and status, review instructions |
| Suggested changes | One row per finding, ordered by phase: ID, phase, category, title, impact, effort, evidence (questions, observed, expected), recommendation, proposed actions, risks, dependencies, tests, republish, status, **Decision** (drop-down: Approve / Decline / Modify), **Your notes**, result, result details, applied phases, when it was decided |
| Questions | The question bank with verdict, expected-value strength, path needed, blind-test discoverability and verdict |
| Relationships | Dependency tests that hold or nearly hold (entity tests and parent-child pairs) with evidence levels |
| Lookup tables | Recommended lookups: action, existing table, columns kept and added, why, CSV file, rows, load format (the table's separator, quote and header), check (`check-lookup`: pass or fail), blank keys, notes |
| Change plan | After review: phases with before / steps (dry run, apply) / after / unit tests |
| History | One row per round: verdicts, findings by status, regressions, cost, questions run (full, or how many were carried from earlier rounds) |
| (hidden) `_assessment_data` | All assessment JSON files, compressed, so a new session can restore the assessment from the workbook alone (`workbook.py extract`) |

The user edits only **Decision** and **Your notes** (shaded blue). `workbook.py read` copies them into
`findings.json`:
- Approve → `approved`
- Decline → `declined`
- Modify → `modified` (a note is required)
- blank → unchanged

Findings already `applied` or `verified` keep their status. A finding also decided with `decisions.py` since the workbook was
made, or whose proposal changed, is a conflict: `read` shows both sides and writes nothing until `--resolve` says which counts.

Name the file `<model-slug>_suggested_changes_round<N>.xlsx`. It names the model and carries its data: keep it under `ignore/`.
