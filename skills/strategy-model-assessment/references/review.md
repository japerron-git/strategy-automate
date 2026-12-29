# Job 2: turn the user's decisions into a change plan, and have it applied

The user has gone through the findings, in the workbook or in the conversation. This job records the decisions, reworks
the findings the user modified, writes the ordered change plan and hands the user one command per phase.

## Inputs

- The decisions: the edited workbook, or the user's answers in the conversation.
- The model's **object id** (`plan` needs it). `connect.py` finds it. Where it can't, ask the user: it's in the model's URL in
  Strategy Studio. The ids the connector shows beside columns are not the model's. A plan made without it can only be read.
- The model export, when REST can run (`build_mosaic.py export-model`): `plan` checks object ids and names against it.

## Steps

1. **Set up** as in `../SKILL.md`. If the assessment folder isn't on this machine, restore it from the workbook.
2. **Record the decisions** in `findings.json`, the record of decisions. Nothing is planned without one.
   - **In the conversation:** go through the findings in order of impact, those with `needs_answer` first, and record each
     answer as it is given:
     ```bash
     python3 $S/decisions.py show   --dir .
     python3 $S/decisions.py decide --dir . --id F003 --decision modify --note "latest period only"
     ```
     `--decision` is `approve`, `decline`, `modify` (needs a note) or `undecided`. `--note` holds what the user said, in
     their words, never yours. `--role` only when the user gives a role ("data owner"); never a name, and never one you
     filled in yourself.
   - **From the workbook:** `python3 $S/workbook.py read --workbook <file> --dir .`. Resolve every problem it reports with
     the user: a Modify with no note, an unknown decision.
   - A finding decided in both places since the workbook was made, or whose proposal changed after it, is a conflict:
     `read` writes nothing and shows both sides. Show them to the user, then read again with `--resolve <id>=workbook` or
     `--resolve <id>=saved`, as they say.
   - Never set a decision for the user, and never take silence as an approval. "Plan changes for 1-3" or "fix the first two" is
     an approval of those findings: record it with those words as the note, and say so. The others stay `proposed`.
   - A phase is applied only when every finding that bears on it has an answer; a decline is one. After planning, tell the
     user which undecided findings hold back an approved one (`unanswered`), and ask about those first.
3. **Rework modified findings.** For each finding decided `modify` (`modified_needing_rework` in `read`'s output), rewrite
   the finding's recommendation and actions to match the user's note. Say how you reworked it in `rework_note`, never in
   `decision_note`: that is the user's text. The workbook shows `rework_note` under Result details. Keep the status
   `modified`. When the user's decision is to change nothing in the model ("ignore", "assume it's correct", "leave it"), set
   `actions: []`: `plan` writes a note, not a manual step. If a note is ambiguous, ask once and offer the two most likely
   readings. When a note depends on the data ("if it appears", "only where there are any"), query the data, follow the note
   on what you find, and record the result in the finding (for example "code 15: no rows in this data, left out").
   A finding the user approved without an assessment behind it (a hand check, a remark) needs the same parts before it is
   planned: evidence, a category, actions, and a question in `question_bank.json` with its SQL as its test. Without one nothing
   can show that the change worked. `checks` is for the commands to fill in, not for you.
   Its category decides the phase: a fix of a wrong metric is `metric_defect` (phase 4) even when the fix is a new metric.
   `replace` finds the existing metric whatever the case of its name and then writes the name as you give it: take the exact
   name from the model export, since the connector shows every name in lowercase.
4. **Refresh every planned finding against the current rules.** Approved findings keep their intent, but
   their actions may have been written by an earlier version of these rules. For every approved or modified
   finding (rules in `refresh-rules.md`):
   - A `source_change` the model can make itself becomes a model change: a type or an integer date → `change_column_type`; a
     relationship → `wire_relationships`; a column that depends on one attribute's value (a group or flag of a code) → a
     lookup table; a year or quarter of a date → time attributes. Use a derived attribute only if the user asked for one. If
     a needed lookup isn't in `lookups.json` (workbooks from early versions have no `date_lookup`), run the `lookups`
     command (`assess.md`, step 3) with `--csv-dir lookups_new --out lookups_new.json`, then copy only the new entries and
     their CSVs into `lookups.json` and `lookups/`. Running it on `lookups/` would overwrite the descriptions already
     filled.
   - A `source_change` that rewrites values of a column the plan also retypes (padding codes, restoring
     letter codes) is dropped: keep the type change and add a test of the values. Plan the source change
     only after that test fails.
   - A `source_change` that fills an empty column with calculated values is dropped: retype the column,
     describe it as empty in this data, and compute anything derived in a metric.
   - Lookup columns: descriptions, names and labels are `new_forms`; flags, groups and calendar parents
     that a metric filters on are `new_attributes`. The lookup suggestions in `lookups.json` already say
     which is which.
   - Copy the suggestion's `load_format`, and the `check` that `check-lookup --record` saved in
     `lookups.json`, into each `add_lookup_table` action's args. Run the check on every CSV the plan
     reloads, after its last edit:
     `python3 $S/assess_model.py check-lookup --lookups lookups.json --id <id> --csv lookups/<file> --record`. A failed
     check stops the plan (`plan` reports it as a problem): a shifted column in a mapping table shows up
     later as wrong buckets and flags, not as an error. Fix the file, never the check.
   - A step that deletes one of two attributes that mean the same thing becomes `merge_attributes` (`remove`, `into`): a delete
     loses the other columns and the relationships. Other steps of the plan must name the kept attribute; `plan` says when
     one still names the removed one.
   - Never plan the removal of a relationship Strategy marks invalid unless the user asked for exactly that and knows its
     filter then stops reaching the other facts. Change its type instead (`wire_relationships` with `retype_from`).
   - To rebuild a metric a plan created (a wrong level, another weight), put `delete_derived_metric` for the metric first, then
     for its helper metrics (a weighted average has a numerator and a denominator), then the create under the same name, in that
     order in one finding. Where the kind takes `replace`, use that instead: it keeps the metric's id.
   - Spec-driven actions carry their spec inline (`patch_fact_metrics` with `args.metrics`,
     `patch_model_object` with `args.body`, plus `object_name` for the prompt), so `plan` writes the file into
     the bundle. Don't write spec files by hand: `plan` copies in a file from elsewhere (check its object ids
     belong to this model) and refuses one that doesn't exist. In a body, a plain column may be given as
     `{"text": "COLUMN"}`; a formula needs the tokens from `get-model-object --show-expression-as tokens`.
   - **A finding already partly applied** (`applied_phases` isn't empty): keep its applied actions as they
     are and add the new ones, also to a phase that ran. `plan` tells them apart by the model, so give it a
     `--scope` read after the last applied phase (verifying a phase writes one); it names in a warning what it
     left out. What the model can't tell (a manual step, a patch) is a problem: mark that action, beside
     `kind`, `"applied": true` if it ran, or `"reapply": true` to run it. Check in the log or with the user
     which it is; never guess. To change something an applied phase made, add an action that replaces it,
     marked `reapply`. Never clear `applied_phases` to get an action planned again.
   - A date or number condition ("in 2026", "expires on or after ...") goes in `args.ranges` of
     `create_conditional_metric`: `["<attribute>", "between", "<from>", "<to>"]` or `["<attribute>", "ge", "<value>"]`
     (also `gt`, `le`, `lt`, `eq`; dates as yyyy-mm-dd). No Studio step. A fixed date goes stale: say it in the name
     or the description.
   - **Generated descriptions.** A model enabled for AI shows analysts text generated by AI in place of its own
     descriptions (scope's `notes.semantics_descriptions`: `rewritten`, and `described_as_flag` for counts it calls
     yes/no flags). `rename_describe` writes both, so a planned description needs nothing more. For the other
     objects propose a `write_ai_descriptions` action (`args.objects` limits it; none means all): the model's own
     texts replace the generated ones, and a copy is kept to restore. First read the model's own texts against the
     profiles: a generated text comes from the data and can be right where the model's is wrong (a flag described as
     Y that holds 1). Fix those with `rename_describe` in the same phase. Rewording a caveat for the generator
     doesn't work. A `carrier` (`{"kind": "name"}`, `{"kind": "metric", "metric": "<name>"}` or
     `{"kind": "show_columns_only"}`, which only the user accepts) is for a tenant where that write is refused.
   Keep the finding's status. Tell the user in one line per finding what changed and why.
5. **Plan.**
   ```bash
   python3 $S/assess_model.py check --findings findings.json
   python3 $S/assess_model.py plan --findings findings.json --model-id <id> --project <project> --bank question_bank.json \
     --scope scope.json --model-export export.json --out change_plan.json
   python3 $S/apply_plan.py show --plan change_plan.json
   ```
   Run `plan` from the assessment folder: it finds the lookup CSVs from there. Leave out `--model-export` when there is no
   export. `show` signs in to nothing: it lists each phase's steps in the order they will run and what the user is asked.
   With `--scope` on a model with several facts, a `create_conditional_metric` that counts an attribute
   several fact tables hold (`count_attribute`) needs `args.base_metric`: the fact metric whose table's rows
   it counts. Usually a fact metric on the attribute's own table (one row per entity, so every entity
   counts); a fact's metric counts only the entities with rows there. Without one, Mosaic picks the table and
   the count can quietly lose entities, and the dry run stops and names the candidates. A `replace` keeps the
   metric's current guide (and its name): name one only when it has none.
   Every phase enforces answers: a finding still `proposed` blocks the phases of its actions, or its own
   phase when it has none, wherever it came from (the assessment, a verify round, a join-path or name
   check). `plan` marks such a phase `blocked_by` those findings, `unanswered` lists them by phase, and the apply
   command refuses it. Tell the user which phases are blocked and by which findings, and ask for those
   answers; never set a decision for them. Phases whose findings are all answered go ahead. A finding a
   check raised may carry a proposed action (a relationship to create, with its table): Approve plans it
   as is, Modify reworks it from the user's notes, Decline drops it.
   `plan` counts each phase's manual steps (`manual_steps`, and a warning): tell the user how many each phase will stop for.
   When a phase reloads tables by hand (a source rebuild, or a table that takes the place of another: no API does that), the apply command exports the model before and after and runs `relationship-diff`: if a relationship was lost,
   it stops and names it; the user declares it again in Studio and runs the same command again. **Replacing a table** means: add the new one (from a file or a data source), map its columns to the
   attributes and metrics that read the old one, carry its relationships over, delete the old table. Plan with `--model-export`: the step then names
   the attribute of every column and the relationships. The command stops while the old table is still there or a column got
   a second attribute; finish it in Studio and run the same command again. Phases that write attributes or relationships do the same around their steps and again after the publish from
   Studio, against what the plan expects to change: a STOP there means changes nobody planned, to bring back before going on.
   A re-plan stays in the folder of the assessment's last plan unless `--bundle-dir` says otherwise (`bundle_dir`,
   `bundle_dir_from` in its output). `plan` also leaves a copy of the specs in
   an `ignore/apply/` inside the assessment folder: ignore it. The apply command takes what it needs from the plan itself and
   works in the clone's own `ignore/apply/<model-slug>/`.
   If `plan` reports a problem, fix the findings and plan again. Typical problems: a dependency on a
   later phase, a `source_change` that is really a type change, or a column with both a type change and a
   source change (step 4). Resolve each warning too, or say why it stands. Explain each fix to the user in
   one line.
6. **Check the plan against the data.** Through the connector, before the user applies anything (SQL templates
   in `data-checks.md`):
   - **Leftover values.** For every new metric read at one period (latest, first, as-of), check whether
     entities that have left (closed, removed, cancelled) still have rows in that period with a value in
     the metric's column. If they do, and the metric means the current population, add the active filter
     (`and` condition on the active flag) or say in the description that exited entities are included.
     Values that drop to zero or blank on exit need no filter.
   - **Duplicates.** If two new metrics would return the same numbers (same column, filters equivalent
     on this data), keep one and drop the other, or tell them apart in name and description. Two governed
     metrics with one answer make the model harder to use.
   - **Filter elements exist.** Every element a new metric filters on appears in the data, after the type
     changes the plan makes. An element that does not appear yet is fine only if the finding says so.
   - **Already done.** For every `source_change`, check whether the data already shows it: sentinels
     gone (no sentinel value left), a new column present in `get_semantics`. The user may have changed the source
     since the assessment. If it's done, drop the action, record "already in the data (date)" in the
     finding, and keep its tests.
   - **Status that changes.** Counts filtered on a status read the latest period when entities change
     status over time (data-checks.md).
   - **Percent formats.** Check the range of every metric formatted `percent` (data-checks.md).
   - **Formula functions.** The dry run of `create-formula-attribute` checks columns only, not
     functions; the tenant checks them when the step is applied. Don't tell the user a dry run will
     catch a rejected function.
   - **Names exist.** Every `current_name` in a `rename_describe` item is an attribute or fact metric
     name in `get_semantics` (or a name an earlier phase of this plan creates), not a form column
     (`<attribute>__<form>`). Describe a form through its attribute, in one description. A metric the
     connector lists as `<name>_1` shares its name with an attribute: `rename-describe` takes either spelling.
   - **Preview offline.** With a current model export (`export-model`, kept under `ignore/exports/`),
     run the plan's `set-column-types`, `wire-relationships` and `rename-describe` steps with
     `--from-export <export.json>` in place of signing in: they dry-run against the file and refuse any
     write. Use it to check a phase you can't reach the tenant for. The export must be newer than the last
     change to the model, or the preview describes a model that no longer exists.
   - **Covered findings.** A finding fixed by another finding's action (the same relationship, say) gets
     `covered_by: <that finding's id>` and no actions: `plan` writes no step for it, and verifying the phase
     checks it with its own tests or checks. `plan` writes a relationship two findings ask for once.
   - **Dry runs.** Where this machine can sign in, `python3 $S/apply_plan.py preview --plan change_plan.json --phase
     <N>` runs the phase's checks and dry runs and changes nothing. It needs a sign-in and a model id; "preview the
     first phase" means this command. Where it can't run, show the user `apply_plan.py show` and say that nothing was
     tried against the model. It also works for a phase whose findings aren't all decided. A step that builds on another
     one of the phase can only be tried after that one is applied; the preview says which.
   Change the findings for what you find, plan again, and list the changes for the user.
7. **Workbook** (if the user works with one). `python3 $S/workbook.py build --dir . --out
   <model-slug>_suggested_changes_round<N>.xlsx`, keeping the same round. The Change plan tab is now filled.
8. **Hand over.** Applying is the user's: one phase at a time, in order (it names earlier phases that aren't finished), in a
   terminal, from the root of the clone:
   ```bash
   python3 skills/strategy-model-assessment/scripts/apply_plan.py run --plan ignore/assessments/<model-slug>/change_plan.json --phase 1
   ```
   (`python` instead of `python3` on Windows.) Tell the user:
   - Before the first phase, save a backup copy of the model (`saveAs`, or Save As in Studio). A YAML export is no backup: a
     model restored from one couldn't be published any more. Before an attribute is removed or replaced, list the derived
     metrics that filter on it, because they are deleted with it.
   - Every change is shown by a dry run and asked for first: `y` applies, `o` asks for each step of a group, `s` skips, `n`
     stops, and a step's number shows its full dry run. Steps that build on a skipped or failed one are held back.
   - After a stop or a failure, the same command goes on where it ended. A failed step stops the phase: bring the error back,
     so the finding is fixed and planned again. After a new plan, use the new plan file; the old one is refused.
   - It asks for the manual steps and, where a phase adds attributes, time attributes or relationships, for a publish from
     Studio after its own: the REST publish reported every table loaded, yet those objects read blank (and filters were
     ignored) until a Studio publish. Then it re-certifies.
   - `apply_plan.py terminal` checks that a terminal can take the answers (Git Bash on Windows may need `winpty` in front).
   - A WARNING about a relationship now marked invalid: a filter through it may stop working. Verify the phase before the next.
   - If you fix a step another way (another formula, a change in Studio), say what was really done when the phase is verified.
   - After each phase, verify it (`verify.md`). The files that takes are in `ignore/apply/<model-slug>/`:
     `phase_<N>_results.json` (what ran, was skipped or failed), `phase_<N>_share.log` (the log without the names of the
     user, the computer and the server) and `exports/`.

   If the user works on another machine than this one, they need the assessment folder's `change_plan.json`, its
   `findings.json` and its `lookups/` in the same place of their own clone, on the same engine commit.

## Moving an assessment to another copy of the model

When the model is copied or restored and the work goes on there, no command moves the assessment. In a copy of its folder:
1. Set the new model name (and project) in `meta.json`, `question_bank.json` and `findings.json`. Question SQL uses
   `{{MODEL}}` and needs no change. Give `meta.json` a new `slug`, so plan and workbook don't overwrite the old ones.
2. Export the new copy and run `scope --model-export` on it, then `references --old-scope <old scope> --scope scope.json` to
   see which names differ.
3. A finding applied only on the old copy goes back to `approved` with empty `applied_phases`. One the new copy already holds
   stays as it is: check each against the new scope, never from memory. One whose input exists only on the old copy (it
   merges or changes an object someone added there) can't run here: ask the user to decline it for this copy
   (reason in `rework_note`), and don't set it back to approved.
4. Object ids belong to one copy. Every action with an `object_id` also names its object (`object_name`): fill in the missing
   ones from the export of the copy the id came from (`check --findings` lists them).
5. Plan with the new `--model-id`, its `--model-export` and a new `--bundle-dir`: `plan` takes each id from that export by
   name, says which it replaced, and refuses one it can't find. Start a new round (in replay mode with a fresh replies
   folder): earlier results and baselines describe the old copy.

## Rules

- Plan only approved and modified findings. Declined findings stay in the workbook for the record.
- Never run `apply_plan.py run` for the user, and never answer its questions: it refuses without a person at a terminal, and
  that is on purpose. `show` and `preview` are yours to run.
- Never edit `change_plan.json`, a spec or a lookup file of the bundle by hand: change the finding and plan again. An edited
  plan is refused, and so is one whose commands go beyond what the planner writes: a dry run that isn't one, a step on another
  model, a comparison that would change something.
- Keep sign-in out of every file. The commands rely on the user's environment (MSTR_* variables or single sign-on).
