# Job 3: verify applied changes

The user applied one or more phases. This job asks the changed model the same questions again, compares with the round
before, marks findings verified or failed and raises new ones for regressions.

## Inputs

- The assessment folder, or the latest workbook to restore it from.
- Which phase or phases were applied, and confirmation that the model was republished (if the phase said so) and
  **re-certified**. An uncertified model is invisible to the connector.
- What ran, from `ignore/apply/<model-slug>/`: `phase_<N>_results.json` (each step applied, skipped or failed, and why),
  `phase_<N>_share.log` (every question, answer, time and output, without the names of the user, the computer and the
  server; a rerun appends, so read the last run) and `exports/`. If they are on another machine, ask for the first two.
- Steps that were skipped or held back: their findings keep their status and get the result "skipped"; don't count their
  tests as failures. A step that is one command for several findings (names and descriptions, column types, relationships)
  skips all of them: list every finding it covered.
- Any step the user did differently from the plan (another formula, a manual fix, a command run by hand). Ask when the phase
  stopped partway, or when a step was answered "already in the model". Update the finding's action to what was actually
  applied and say so in its `rework_note`, so the assessment describes the model as it is. Never report a planned value
  (a formula, a name) as applied without that confirmation.

## Tests-only rounds

A full round runs the whole bank. When the user wants only the applied findings' tests run ("just check the tests", a small
phase, a tight budget), or a full run stopped partway, run those questions and carry the rest:
```bash
python3 $S/assess_model.py run --project P --bank question_bank.json --only Q007,Q031 --out results_round<N>_partial.json
python3 $S/assess_model.py grade --bank question_bank.json --results results_round<N>_partial.json --carry results_round<N-1>.json \
  --previous graded_round<N-1>.json --scope scope.json --out graded.json
```
- Keep every round's results file under its own name. `--carry` is repeatable, newest first; never merge results by hand.
- A carried verdict says where it comes from (`carried_from`) and counts in no cost, change or regression of this round. It
  says nothing about the model as it is now. A question whose SQL changed since, or that ran on another copy of the model,
  isn't carried (`summary.run.not_carried` says which and why): run it, or it is `not_run`.
- A finding is `verified` only on tests that ran this round. One whose tests were carried is `applied`, with "not re-tested".
- All other steps stay (scope, references, join paths, probe). Say in the reply "tests only: <k> run, <m> carried", and that
  a full round is due before the model is called ready. The workbook's Summary and History show it.

## Steps

1. **Set up** as in `../SKILL.md`. Set `N` = the round in `meta.json` + 1. Keep copies of
   the current `graded.json` as `graded_round<N-1>.json`, `scope.json` as `scope_round<N-1>.json`,
   `probes.json` (if present) as `probes_round<N-1>.json` and
   `join_paths.json` (if present) as `join_paths_round<N-1>.json`. Keep the previous round's model export
   as `export_round<N-1>.json` in the folder, never in the workbook (it holds tenant ids).
   In replay mode, use a fresh replies folder for the round (`--replies replies_round<N>`) in every command below.
2. **Confirm the model is visible.** Use `get_models`, then `get_semantics`. List the objects that are new
   or changed since `scope.json`, such as new metrics and lookup attributes.
   **Check what reached the model**, step by step, against `get_semantics`: new metrics and attributes
   exist, renames show, new descriptions show their new text.
   - If nothing from the applied phases reached the model (every step skipped or failed), say so plainly.
     Don't run the bank, don't advance or record a round, and leave statuses as they are with the result
     "not applied". Say what stopped each step and that the findings can be fixed and planned again (`review.md`).
   - Names and descriptions show without a republish once the model is re-certified (seen live more than once). If
     `get_semantics` still shows the old text, check the model was re-certified; if it was, ask the user to republish and
     re-certify, check again, and record in `result_details` that the text showed only after a republish.
3. **Re-scope.**
   ```bash
   python3 $S/assess_model.py scope --project P --model M --reuse-profiles scope_round<N-1>.json \
     --plan change_plan.json --phases <applied phases: 3,4,6> --out scope.json
   ```
   `--plan` is the plan that was applied, before any re-plan: its steps say what changed. Add `--where` on large models,
   and run `relationships`, `roles` or `lookups` if a phase changed what they read. When the applied phases
   changed only derived metrics (and descriptions), attributes keep last round's profiles instead of being
   queried again; otherwise every attribute is profiled, and the scope's notes say why. Update
   the maturity estimate. The scope also re-picks the anchor metric. Add `--model-export export.json` (this
   round's export) whenever you have one: reach (several fact tables) and the export checks (ignored filters,
   conditional metrics, unqueryable columns) are read again from it at no query cost. Without it, after
   metric-only phases the scope keeps last round's facts and reach (`fact_source` says "reused") and has no
   export checks.
3a. **Names and join paths, whatever changed.** Tables and attributes change in many ways, so test the
   outcome every round, not only after lookup phases. When the applied phases changed only derived metrics
   and no attribute is new, join-paths carries last round's results forward (`carried` in its output) instead
   of re-running them, or, with no complete earlier result, runs nothing (`not_run`: record it as not run, and
   leave `join_paths.json` out of the next commands); `--always` runs them. Never store a result marked
   `incomplete` or with `pending_queries`: `workbook.py build` leaves it out and says so:
   ```bash
   python3 $S/assess_model.py references --old-scope scope_round<N-1>.json --scope scope.json --bank question_bank.json \
     --model-export export.json --old-model-export export_round<N-1>.json --findings findings.json \
     --apply --round <N> --out references.json
   python3 $S/assess_model.py join-paths --project P --scope scope.json --model-export export.json \
     --previous join_paths_round<N-1>.json --findings findings.json --plan change_plan.json \
     --phases <applied phases> --round <N> \
     --out join_paths.json
   python3 $S/assess_model.py add-findings --findings findings.json --from references.json --from join_paths.json
   ```
   (leave out the export options you don't have). `references` finds the names saved SQL uses that the model no longer has
   (a form added renames `attr` to `attr__id`; a renamed object keeps its export id), rewrites yyyyMM filters on columns
   that became dates (step 5), and rewrites question, best-answer and expected SQL where exactly one name replaces it, with
   reason kind `model_change` and the history kept (keys, output aliases and saved expected rows change with the name).
   Names with no single replacement, and unquoted mentions, become findings that need the user's answer. `join-paths`
   re-tests every attribute against each fact table and compares the declared relationships with the previous round: an
   attribute with no join path and a lost relationship each become a finding that needs an answer. These findings are
   `proposed`; their phase can't be applied until the user answers them (`review.md`). A best answer rewritten with
   `model_change` whose value then moves (`best_answer_moved` in step 6) also needs the user's answer: add a finding for it,
   `needs_answer: true`, never override it yourself. **If a phase stopped at its comparison** (`relationship-diff`), read
   its output in the log before anything else. It compares the exports before and after with
   `specs/expected_phase_<n>.json`, so what the plan meant to change is listed as `planned`; what is left is not: a
   relationship or attribute lost, a lookup table moved, a type or setting changed, or a planned change `not_applied`. The
   apply command compares again after the publish from Studio, because a save there can move lookup tables without saying
   so. A relationship under `turned_invalid` (a WARNING in the log) became invalid at that publish: test a filter through it
   (join-paths does) before anything else relies on it. If a phase stopped after a table reload (`relationship-diff` found
   relationships lost), the `join-paths` comparison reports them as `L-…` findings with the action that restores each one.
3b. **Compare reloaded tables with their files.** For each lookup table a phase added or reloaded, run
   `python3 $S/assess_model.py check-lookup --project P --lookups lookups.json --id <id> --csv
   lookups/<file> --record` (a table that took the place of another has its own name, a file the name of the file; add `--read-as "<column>=<connector name>"` for a new description form). It
   reads the table through the connector, attribute by attribute, and compares its rows with the file's: a
   shifted column or a cut value fails its finding before the question bank runs. A table that no
   suggestion in `lookups.json` names (already extended, reloaded by hand) is checked with `--table <name>
   --scope scope.json --model-export export.json` instead of `--id`; with `--record` it joins
   `lookups.json`. Never copy entries into `lookups.json` by hand.
4. **Probe what the phases touched.** A question finds only what it exercises; the probe exercises every
   object a phase added or changed, plus every object named by the applied actions:
   ```bash
   python3 $S/assess_model.py probe --project P --scope scope.json --changed-since scope_round<N-1>.json \
     --findings findings.json --phases <applied phases, comma-separated: 3,4,6> --period "<period attribute>" --split "<segment>" \
     --previous probes_round<N-1>.json --out probes.json
   ```
   (Leave out `--previous` when there is no `probes_round<N-1>.json`.) A changed calendar attribute (year,
   month, date...) is also filter-tested; an ignored filter is a `J-filter-<attribute>` finding in
   `probes.json`: merge it with `add-findings --findings findings.json --from probes.json`. When scope ran with
   this round's export, probe also re-reads the export checks (filters ignored for want of a relationship,
   conditional metrics without the report filter, listed columns that can't be queried) and lists the earlier
   ones it no longer raises under `earlier_findings.resolved`. After a phase rewrote a conditional metric, check
   it is no longer listed under `export_checks.conditional_metrics.ignores_report_filter`.
   It compares query shapes (alone, filtered the way analysts filter, grouped with a second attribute,
   metrics plain and wrapped), because a lookup missing a key or a Max metric looks fine in some shapes
   and wrong in others. Pass the same `--period`, `--split` and `--filter` as the assessment.
   An attribute whose only change is its type, with the same number of values and the same range in both
   scopes (202201 and 2022-01-01 agree), is not probed value by value: it is listed under `type_checks`
   with the counts and ranges, and join-paths (step 3a) tests its filter. One whose values changed is
   probed. `--probe-type-changes` probes them all. The changed list is also trimmed (`not_probed` says
   why): forms (`__desc`, `__id`) of a probed attribute, a new date's time attributes other than (year),
   and numeric attributes with more than 50 values (profile only); `--probe-all-changed` probes them all.
   A time attribute whose earliest year is far before its date's (blank dates read as 1899) is a warning.
   So is a derived metric that reads 0 in a group where its operands are blank (a constant times a blank
   reads 0: `100 * [ratio]`), and, with `--previous`, a group that went from blank to 0 or back.
   Confirm each warning with a query before acting on it. A confirmed warning on an object a finding
   meant to fix fails that finding; any other confirmed warning is a defect the phase introduced: add a
   finding with status `proposed`, `introduced_in_round: <N>`, the probe result as evidence, and a test.
   A metric that repeats its value by design (a deliberate level rule) is fine if its description says so.
5. **Re-answer what the phases made answerable.** For every finding applied this round, take the
   questions in its evidence and tests that ran with expert SQL, errored, or were not answerable, and
   rewrite each to use the new object:
   ```bash
   python3 $S/assess_model.py question-sql --bank question_bank.json --id <Q> --sql-file <f> --reason-kind new_object \
     --reason "<object> added in phase <n>" --round <N>
   ```
   After a type change, fix SQL that compares a retyped column the old way (`= 1` becomes `= '01'`; a yyyyMM divided by 100
   becomes `"<date> (year)__id"`) with `--reason-kind type_change`. Step 3a's `references` already rewrites yyyyMM filters
   on a column that became a date (`date_filters_rewritten`): to `"<date>" = DATE 'yyyy-MM-01'` while the date has no month
   attribute, then to `"<date> (month)__id" = yyyyMM` once the time attributes phase adds it, except inside a CASE that also
   reads another attribute, where Mosaic refuses the month attribute and the DATE test stays. Check its list rather than
   redoing those by hand. Never give a question its best answer's SQL (the command refuses). The answer path follows the new
   SQL; give `--path` only to overrule it. Leave expected values unchanged: they're the standard the change must meet. A
   best answer marked not answerable gets SQL once a phase adds the field it lacked (`best-answer --reason-kind
   data_change`).
5a. **Descriptions.** When an applied phase wrote descriptions (`rename_describe`), read them back. (A
   `write_ai_descriptions` action is verified by the new scope: `notes.semantics_descriptions` lists none of its
   objects under `rewritten`.)
   ```bash
   python3 $S/assess_model.py check-descriptions --project P --model M \
     --spec <the phase's specs/rename_describe.json> --out descriptions_round<N>.json
   ```
   Two calls. For each object: SHOW COLUMNS `verbatim`, `form_text` (a form shows its own older text) or `missing`;
   get_semantics `verbatim` or `paraphrased`, with each sentence it lost, what is missing from it and `lost: likely` or
   `possible`. While replies are pending it prints only the pending notice (exit 3) and writes no file: answer them and
   rerun. A description finding is `verified` only when SHOW COLUMNS and get_semantics both show it verbatim for every
   object it named; otherwise `failed`, naming the forms, or the objects whose generated text is still there (the phase
   log's `ai_descriptions` says why). For an item with a `carrier`, check the carrier too: `reached` (the name or metric is
   listed word for word), `show_columns_only` (as the user accepted) or `missing` (the finding is `failed`). `needs_carrier`
   lists caveats the connector dropped that nothing else says: rerun the AI description write (`build_mosaic.py
   ai-descriptions --from-model`) or raise them as findings. A finding that only changes descriptions is judged by this
   read-back, never by a question's SQL result: no description changes what a query returns (list such a question in
   `result_details`, don't fail the finding on it).
6. **Run and grade.** In replay mode, with the round's fresh replies folder (the model changed, so old replies are stale):
   never reuse an earlier round's replies as answers: a source rebuild or a reload changes rows under the same
   SQL, and spot checks can't show that the rest still hold. To reuse a folder, pass `--fresh-since <the
   time the phase was applied>` (an ISO time, or a file written after the change): every older reply is
   asked again, and `pending.json` counts them under `stale_asked_again`.
   ```bash
   python3 $S/assess_model.py run --project P --bank question_bank.json --out results_round<N>.json
   python3 $S/assess_model.py grade --bank question_bank.json --results results_round<N>.json \
     --previous graded_round<N-1>.json --scope scope.json --out graded.json
   ```
   `graded.json` reports
   `answerability`: questions newly answerable and paths that got simpler, and `summary.coverage`: the share governed
   metrics answer, the size of the model's description, and metrics no question reads. A changed verdict with `edited`
   moved with its question, not with the model.
7. **Update the findings.** For each finding in the applied phases:
   - all of its tests pass and the probe found nothing on its objects → `status: verified`
   - any test fails, or a confirmed probe warning on its objects → `status: failed`
   - a finding with `checks` (raised by `join-paths`, `references` or probe's export checks) and no tests:
     `verified` when this round's run of the command its check names lists it under `earlier_findings.resolved`,
     `failed` when under `still_present`. Under `not_checked` this run didn't repeat its test: `applied`, "not
     re-tested" (`join-paths --findings` repeats the filter test of every finding not declined, so this is rare). Name
     the check and its result in `result_details` (for example "join-paths: filter on status bucket = 5
     counts 822, as grouped")
   - no tests and no checks → `status: applied`, with the result "applied, not tested"
   - a test question listed under `carried` in `references.json` (its SQL was rewritten to a renamed object
     this round) doesn't test that rename: it reads the new name by construction. Leave it out of that
     finding's tests; with no other test, the rename is `applied` (suggest a blind test to check that the
     new name is found)
   - a test that fails only from a connector defect already logged (a note in the
     workbook naming it) doesn't fail the finding: judge it on its other tests, and name the defect and the
     question in `result_details` ("Q081 fails from the connector's filter on compound metrics, logged")
   - a model row whose measures are all blank counts as absent: `grade` leaves such rows out of the pairing
     on both sides and reports how many under `blank_only_rows`

   Add the phase number to the finding's `applied_phases` for every phase whose actions for it reached
   the model (not a skipped step). A finding can span phases (a metric in phase 4, its description in
   phase 6): `plan` keeps its actions in phases not listed, even after it is verified. Once an action
   marked `reapply` has run, remove the mark. Say which findings
   still have actions in later phases.

   Fill `result` and `result_details` (what changed: verdicts, values). For each regression (a question
   that passed before and fails now), add a new finding with status `proposed`, linked to the phase that
   caused it.

   Review the best-answer flags in `graded.json`:
   - `best_answer_moved` (same best-answer SQL, new result): the data or model changed under it. Say
     why (a source change, a type change, a new lookup). If the best answer is now wrong, override it.
   - `suspicious_agreement` (the best answer moved and the question now passes): check that the two
     didn't change for the same wrong reason before marking a finding verified.
   - `best_answer_overridden`: say what changed and why.
   - `sql_warnings`: the question or best-answer SQL reads a time-shift metric (or a ratio over one)
     without grouping by its period attribute, so its result is unshifted or blank whatever the verdict.
     Fix it (`question-sql` or `best-answer --reason-kind sql_error`) and re-run before trusting the grade.
   Override only with `python3 $S/assess_model.py best-answer --bank question_bank.json --id <id> --sql-file <f>
   --reason-kind decision|definition|data_change|sql_error --reason "<what>" --round <N>`: the user
   decided a definition (`decision`), you chose one for the user to confirm (`definition`), the source
   data changed, or the earlier SQL was wrong. Never override a best answer to match the governed answer,
   and list every override in the reply.

   Review every question in `baseline_changes` (an ungraded question whose answer differs from its frozen baseline): if an
   applied finding meant to change it, say which, and refresh the baseline with `python3 $S/assess_model.py baseline --bank
   question_bank.json --results results_round<N>.json --ids <id> --round <N>`; if not, treat it as a regression. Never count
   a baseline as a pass.
8. **Freeze reviewed answers**, unless the user said not to (`meta.json` `"freeze_baselines": false`; record it there when
   they say so, and say "baselines not frozen, as you asked" instead). For ungraded questions you reviewed and judged right
   this round (not those with known problems), run `python3 $S/assess_model.py baseline --bank question_bank.json --results
   results_round<N>.json --ids <ids> --round <N> --note "<what the review checked>"`, so a later phase that changes them
   shows up. Say which you froze. An outside reference, when one exists, is better.
9. **Workbook** (if the user works with one). `python3 $S/workbook.py build --dir . --round <N> --record-round --out
   <model-slug>_suggested_changes_round<N>.xlsx`.
10. **Deliver.** Give the user the workbook. Reply with:
   - findings verified, failed and applied
   - regressions, and defects the probe found in what the phases touched
   - names that changed: SQL rewritten (how many questions, which names) and names left for the user;
     attributes with no join path, and relationships lost or added
   - answerability: questions newly answerable, paths that got simpler, and how many questions governed
     metrics answer now against before, next to what they cost: the description's size, and metrics no question reads
   - the score change by level
   - the cost trend: queries and estimated tokens of connector I/O for governed answers this round
     against the last, by level, the best answers' cost, and the model description's size
     (`summary.cost.model_description`, read by every analyst session first). Connector I/O only, not
     reasoning
   - best answers overridden, with reasons
   - the next phase to apply, or what to fix first
   - after the phase that sets names and descriptions is verified: suggest a blind test (`blind-test.md`; it reuses the
     first run's questions and compares)

## Rules

- Question and best-answer SQL count fact rows with the anchor metric (`scope.json`), never with
  `COUNT(*)`, `SUM(CASE ... THEN 1)` or an aggregate of an attribute. Fix one you find with
  `--reason-kind sql_error`, and say so.
- Never mark a finding verified without a passing test, or without an explicit check that you name in
  `result_details`.
- Compare against the same expected values as before. Never move the target to match the new answer.
- A user's stated choice (not freezing baselines, a definition decided) outranks a default step of this
  job. Follow it, and say so if the default would differ.
