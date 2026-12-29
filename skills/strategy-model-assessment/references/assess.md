# Job 1: assess a model

Assess one Mosaic model end to end and give the user an Excel workbook of suggested changes to approve, decline or
modify. This job is read-only: it never changes the model. Setup, folders and the two ways to reach the connector are in
`../SKILL.md`; what each command measures and why is in `commands.md`; levels, rubric, defect checklist and file formats
are in `memory/reference_model_assessment.md`.

## Inputs

Collect these in one short question if the request doesn't give them. Proceed with defaults otherwise.
- **Project and model** (required). Confirm with `get_projects` and `get_models`; the model must be certified.
- **Purpose and audience**, if the user knows them: who asks what, for which decisions.
- **Documents** with industry or use-case knowledge (data dictionary or glossary, KPI and metric definitions, report or
  dashboard specifications, requirements, policies, the data provider's guide): optional; ask for them and read them
  first. They outrank public sources for how *this* organization defines and uses things.
- **Question count and mix**: optional; defaults depend on maturity (`question-mix.md`).
- **Depth**: `full` (default) or `quick`, when the user asks for a quick, light or fast assessment, a first
  look. See "Quick option" below.
- **Trusted references** for expected values (source extract, warehouse results, another model, a published report):
  optional. Without one, grading shows consistency only: say so up front.

## Setup

1. Follow "Set up" in `../SKILL.md`: the working folder, the connector, the engine's commit.
2. Write `meta.json` in the folder: `{"project", "model", "slug", "repo_commit", "round": 1, "depth": "full"}` (`"quick"`
   for the quick option). `slug` is the folder's name: the workbook, the plan's bundle folder
   (`ignore/apply/<model-slug>/`) and the user's files all use it, so choose it once here.
3. If your tool keeps a task list, use these stages: setup, scope, domain, relationships, existing mapping tables and
   lookups, questions, grading, findings, workbook, check.

## Quick option

For a first look, a model expected to be raw, or a time-boxed check. The structural checks carry a quick
run; the saving is in the question bank and in every later verify round, which re-runs the whole bank. Only these change:
- **Question count:** the Quick column of `question-mix.md`, with the same mix. The user's own
  count or mix still wins.
- **Use cases:** every high-priority use case gets at least one question; others may go uncovered. List
  them in `meta.json` as `"uncovered_use_cases": [...]` (ids or names): the workbook's Summary shows them,
  and `check --bank --domain` reads them from the `meta.json` beside the bank and reports them as notes, not
  problems. A high-priority use case left without a question stays a problem.
- **Domain research (step 2):** the user's documents and the data provider's published dictionary and
  user guide only. Skip regulators, standards bodies and industry sources; anything else stays an
  assumption.
- **Blind test:** don't suggest one yet; it samples a bank too small to say much.
- **Probe:** pass `--max-values 30` (attributes with more values are profiled, not probed): fewer
  replies, which matters most in replay mode. Each probe reply is one row; an attribute's values are asked
  for only when some listed value has no fact rows.

**"Quick" makes the bank smaller; it doesn't replace the commands with queries of your own** (`../SKILL.md`,
Rules). Scope, relationships, join paths, column roles, lookup tables, findings, the workbook and the review,
plan and verify steps run as in a full assessment. On an M3 or M4 model, say in the reply that a quick run finds
most structural defects but few edge-semantics ones (period edge cases, "latest" rules, dropped rows): a first
look, not a readiness verdict. To go full later, extend the bank to the full count in questions-only mode below,
then set `"depth": "full"` in `meta.json`.

## Questions-only mode (an existing assessment)

Use this when the user wants questions added or best answers written for a model that was already
assessed. The value of the questions comes from the assessment's domain notes and model knowledge, so this mode needs its
folder or its workbook. Without either, run the full assessment.

1. **Restore.** If the assessment folder isn't on this machine, restore it from the workbook (`../SKILL.md`, "Set up"). Read
   `domain_notes.json`, `scope.json`, `relationships.json`, `roles.json`, `lookups.json` and `question_bank.json` before
   writing anything. Set `N` = the round in `meta.json` (unchanged: no model change is being tested). Keep a copy of
   `graded.json` as `graded_round<N>_before_questions.json`.
2. **Check that the model hasn't changed** since the last graded round: compare `get_semantics` with
   `scope.json`. If phases were applied but not verified, stop and say they must be verified first (`verify.md`),
   so that model changes and question changes don't land in the same comparison.
3. **Research what's new.** For a use case or area the domain notes don't cover, do step 2 for that area
   only and add to `domain_notes.json` with sources. Don't write questions from general knowledge.
4. **Write.** Follow step 4: new questions (same format and level mix), added with `question-add --bank
   question_bank.json --from new_questions.json --reason "<what the bank doesn't test>" --round <N>` (it gives the next free
   ids and refuses a question already asked), and best
   answers for every question that lacks one (`--reason-kind initial --round <N>`). Keep existing
   questions' SQL, expected values and best answers; a wrong existing best answer is overridden with
   `--reason-kind sql_error` and a reason. Change a question's wording, key or level only with `question-edit` (it keeps
   the earlier text and lists the SQL to review), never by editing the file.
5. **Run and grade the whole bank** (in replay mode with a fresh folder, `replies_questions_round<N>`) into
   `results_round<N>.json` and `graded.json`, without `--previous`. Then compare with the saved copy and
   list every existing question whose verdict changed: these moved because they are now graded against a
   best answer, not because the model changed. Freeze baselines only for new ungraded questions you
   reviewed and judged right.
6. **Findings.** A new failure that no existing finding covers becomes a new finding (step 5 rules,
   `status: proposed`). Add the new questions to the `tests` of findings they check.
7. **Workbook.** `python3 $S/workbook.py build --dir . --round <N> --record-round --note "questions only: <k> added,
   <m> best answers written" --out <model-slug>_suggested_changes_round<N>_questions.xlsx`. The History
   tab keeps the earlier row for round N, so the change in counts is visible and explained.
8. **Deliver.** Give the user the workbook. Reply with the questions added (by use case and level), the best
   answers written and any overridden, the questions marked not answerable and why, the verdicts that
   changed because of new best answers, new findings, and the cost of the new best answers.

## 1. Scope and triage

Run `scope --project P --model M --out scope.json`, adding `--model-export export.json` when you have the
model export. Read the attributes, metrics, profiles and the `maturity` block. Write down the fact grain,
entity key, period attribute, snapshot vs transaction behavior, status and exit fields, and any metrics that
look additive but aren't. Confirm or adjust the maturity level (M0–M4), then set the emphasis and the
question count and mix from `question-mix.md`. When the scope's summary lists `fact_tables` (two
or more) or `dimension_tables_with_metrics`, read "Several fact tables" below before going on. When its notes
say `no_formulas` (the connector shows none and scope couldn't read them from SHOW COLUMNS either: then there is
no anchor and no fact table), ask the user for the model export and run scope again with `--model-export`: it
fills each formula from the export (`notes.formulas_from_export` lists them). When `notes.semantics_descriptions`
names `rewritten` objects, the model is enabled for AI and analysts read generated text in place of its
descriptions: raise it as a finding (category `description`) with a `write_ai_descriptions` action, naming the
caveats the generated text loses and the counts it calls flags (`described_as_flag`).

### Several fact tables

A model can hold several facts (sales, claims, tickets), and a table that describes an entity can carry a
metric too (a store's floor area, a category's weight; or an accounts table that orders join to, with each
account's credit limit). `scope.json` then has:
- `facts`: one entry per real fact, with its own anchor, rows, the dates that reach it, its `period` (its own
  date first) and its `row_id`; `dimension_tables`: tables with one row per key that a larger fact joins
  through (their metrics are read per key; not anchors);
- `reach`: per attribute and fact, `reaches`, `not_reached`, `cross_join`, `many_to_many` or `no_path`;
- `entity`: an attribute that reaches the most facts (never one fact's row id). `relationships` and `roles`
  use it.
- `table_counts`, `undercounted_keys`: distinct values of each shared key per table, and the keys a plain
  `COUNT(DISTINCT)` counts too low; `several_parents`: declared parents that have several values per child (an order
  date over a customer). Reach doesn't pass through those.

The table keyed on the model's own entity (employees, accounts, customers) is listed under `facts`, marked `entity_table`,
when a metric on it adds up: headcount or balances are what most questions read, though larger facts join through it.

Get reach from the model export: run `build_mosaic.py export-model --model-id <id> --out export.json`, or ask the user to
where you can't sign in (read-only REST; the file holds tenant ids and stays out of the workbook and repos), then run scope
again with `--model-export export.json`: replayed replies are reused and reach costs no queries. Without the export, scope
asks one query per fact and attribute, but only when they are few. Otherwise it sends none and says how many it would take
(`notes.reach_not_asked`): ask the user for the export first. Only if they can't give one, tell them the count and run again
with `--ask-reach` (`--no-reach` skips them, and later checks then use one anchor). In replay mode scope asks in stages
(anchor counts, then which tables are facts, then reach): run it again after each batch of replies.

Then, for every step:
- Count each fact with its own anchor (`facts[].anchor`), never one fact's anchor for another's rows.
- Group or filter a fact only by attributes that reach it. A query that fails with "too many intermediate
  rows", or returns the same count in every group, is the evidence of no join path: not a data defect.
- A fact with no calendar link: use its own date. For a month, a subquery per row id with
  `date_trunc('month', MAX(<its date>)) AS m` and the measures, then group the outer query by `m`.
- Questions that combine facts group by an attribute that reaches all of them (`entity`, or a parent of it).
  With a filter on a shared attribute, the result lists every entity the attribute's lookup has, blank where
  the filter left no data: `grade` leaves all-blank rows out.
- Findings: attributes that reach only some facts are one `J-partial-reach` finding (describe which facts
  each serves, or map its key on a fact it should serve). `join-paths` reads up to six such pairs live and rates it by what
  they show: `medium` when a fact's full total repeats in every group with no error, `high` when a metric of the model
  combines the two facts (actual against plan), else `low`. The metrics of a `dimension_tables` table are one
  description finding per table (read per its key; next to the larger fact's metrics they repeat), unless
  one should move to a fact.
- Reach follows the model's relationships: an attribute reaches a fact through its parents. An attribute that
  is a child of the fact's key (a shipment for an orders fact) doesn't reach it, even when a query returns
  groups because the data happens to be one to one: answer such a question from the child's own fact. A
  date's time attributes reach what the date reaches.
- A fact metric can read the same column from several tables (a detail table and a summary of it): which
  table answers, and so how many rows it counts, depends on the query. `scope.json` marks it (`reads_tables`);
  it is never a row count, and a fact whose metrics all do so has no `rows` (probe and join-paths skip its row
  checks and say so). Count that fact's rows with its `row_id`, or a single-table metric.

## 2. Industry and use-case research → `domain_notes.json`

Read the user's documents first. Then research the data provider's published dictionary and user guide, then regulators and
standards bodies, then industry references. Record every domain claim with its source (title, plus URL or section/page) and
its `type`: `user_document | provider | regulator | standard | industry`. Check claims against the data where possible: do
the documented code lists match the codes present? Does the documented lag match the period fields? Record use cases with
audience, priority (high, medium, low) and source: from the user's documents first, then from what the user says, then from
the research. The question bank is built against them. Where the organization's definition differs from the industry's, keep
both claims and say which one the model should follow: the difference is often a finding, and so is a contradiction between
the dictionary and the data. Never state industry definitions from memory as fact; mark unsourced beliefs as assumptions.
Supplied documents may be confidential: cite them by name and section, and quote no more than a definition needs. Run `check
--domain domain_notes.json`.

Model facts (what this model holds) need no citation: the scope is their source.

**Where the connector offers an ontology** (optional: `list_ontologies` among its tools, and a graph for this project;
without one skip this, nothing else depends on it). Ask it two or three of the domain's main questions
(`resolve_columns_using_ontology`, without `models`) and read the concepts and "Definitions" as one more source:
- Cite a concept as a claim of type `other` with the graph's name and version, and mark it "project ontology". It says what
  someone in the project meant, never what a figure is, and its column texts are generated: no evidence of anything.
- Each column names its model. A graph often covers another model than the one assessed (an original, say); asked about
  the copy alone it answers "nothing matched". Match its columns to this model by name, and say so.
- Test each rule ("Member when ...") whose columns this model has against the governed metric of the same meaning: count
  the concept with the rule as `WHERE`, next to the metric. Agents apply those rules as filters, so a rule with no bound
  (`has an expiry date` for "due within 30 days") makes them count everything. Write the disagreements to
  `ontology_notes.md` for the user, with both figures: never as a finding, a workbook action or an apply step, and never
  change the ontology.

## 3. Relationships, column roles and lookup tables

- Run `relationships --project P --scope scope.json --out relationships.json` (add `--entity` if the
  guess is wrong). Keep only relationships that also make business sense per the domain notes. Weak
  evidence in small samples is often coincidence.
- **Join paths.** First run it with `--estimate` (no query) and tell the user how many queries it will ask.
  Then run `join-paths --project P --scope scope.json --round 1 --out join_paths.json`, adding
  `--model-export export.json` when you have the export (the export itself holds tenant ids and never
  goes in the workbook; `join_paths.json` keeps only names). When scope ran with the export, the filter test
  covers the attributes the export predicts ignored plus a sample of the others (`--filter-sample N`, default
  8 per fact; 0 tests every attribute). For each fact table's anchor, it groups
  the anchor's row count by each attribute: when the smallest groups all equal the total, the attribute
  has no join path to that fact and Mosaic cross-joins it, so its every value gets the full total and
  metrics filtering on it filter nothing. It also filters on each attribute's smallest value alone: a
  count that differs from that value's group means the filter isn't applied when the attribute isn't
  selected. With the export it also lists the attributes whose tables
  reach no fact table and records the declared relationships for the next round. Merge its findings with
  `add-findings --findings findings.json --from join_paths.json` once `findings.json` exists (step 5):
  they need the user's answer and are listed first in the workbook. An attribute with one value can't
  be tested.
- Run `roles --project P --scope scope.json --relationships relationships.json --out roles.json`. It names numeric columns
  whose role the data contradicts: codes, flags and small counts read only as measures (users can't group or filter by
  them), entity characteristics summed across a snapshot's rows (Sum metrics on a fact only), averages stored per row and
  summed (a count with fractions, such as lines per order: `patch_fact_metrics` to average it, or a weighted average from
  its parts), and continuous values held only as attributes. Confirm each against the domain notes and the dictionary; the
  role the business uses decides, and a column can need both. Each confirmed one becomes a finding in phase 3 (category
  `attribute`, action `add_column_attribute` with a business name that differs from every metric's; or `create_level_metric`
  for an entity characteristic), so metrics are built on the right role. A measure held only as an attribute (a duration, a
  price) gets `add_column_fact_metric` (a name that differs from every attribute's, and the `function` its meaning calls
  for); `plan` runs it in phase 3 whatever the finding's phase, before the derived metrics built on it. Add a question that
  groups or filters by each confirmed column as its test. Several confirmed role defects are structural: cap the maturity at
  M2.
- Run `probe --project P --scope scope.json --period "<period attribute>" --split "<a segment attribute>" --out
  probes.json`. It checks every attribute with at most 200 values and every metric in several query shapes — alone, filtered
  the way analysts filter (a latest-period flag when the model has one, else the latest period not after the run date, or
  the busiest period when `scope.json`'s `period.kind` is `event`; `--filter "<attr>=<value>"` to choose), grouped with the
  segment attribute — and compares them, because the common defects show only in some shapes: rows lost once a filter or a
  second attribute joins (a lookup missing a key, often the blank one), values only in a lookup, numeric attributes read
  from their lookup, metrics whose value changes when wrapped in CAST (their own aggregation isn't a sum), averages
  truncated to whole numbers by an integer type, depends on the query's shape, or ignores a filter that drops most entities,
  one value in every group, summed metrics whose groups don't add up, metrics on a lookup table, periods missing inside a
  segment's range, latest-only metrics that don't say so, rows that repeat (a cross join or a many-to-many path), and
  compound metrics whose formula multiplies or adds over a value that can be blank (read from the formula). A shape it
  couldn't check is a warning that says why: "too many intermediate rows" usually means the attribute doesn't reach the
  anchor's fact (a model with several fact tables), so check it against a fact it reaches. Confirm each warning with a
  query; each confirmed one is a finding with the probe result as evidence and a test question written in the shape that
  shows it.
- With `--model-export`, scope also reads what the export alone says (`export_checks`, no query), and probe
  turns it into findings in `probes.json`:
  - `J-filter-<attribute>`: an attribute on a lookup table with no parent-child relationship down to an
    attribute the fact has. Grouping by it works; a WHERE on it is ignored and returns the full totals. The
    finding proposes the relationship (the attribute as parent of its table's row key that the fact maps).
  - `M-conditional-report-filter`: conditional metrics whose condition doesn't apply the report's filter (no
    `;+` in the export): under any WHERE on another attribute they return their whole-model value.
  - `R-invalid-relationships`: relationships Strategy itself marks invalid, declared one to many although a child has
    several parent values. The finding proposes many to many (`retype_from`). Never propose removing one: a filter on the
    parent reaches the other facts through it.
  - `M-several-tables` (low): fact metrics reading several tables. `A-unqueryable-columns`: listed columns the
    connector can't query (a name ending in `_`).
  - `K-distinct-<key>`: a key `COUNT(DISTINCT)` counts too low. The fix is a governed count guided by a fact metric, and a
    line in the key's description (both are in the finding's actions; a new name goes in both); another lookup table doesn't help.
  - `J-through-key-<table>`: attributes of one fact that don't filter the other facts sharing its key. They can, when each
    is declared many to many with the key on that table. Approve it only for attributes people filter other facts by
    ("orders of the customers with a claim of type X"); groups by such an attribute overlap.
  `export_checks` also has `movable_lookups` (attributes whose lookup table Strategy picks itself: a save in Studio can move
  it) and `settings` (data mode, sampling, automatic joins): say in the findings' risks when a change depends on one.
  A live filter test that passes on every fact the export predicted otherwise for is a warning: report it to the
  repo (a wrong prediction). Merge with `add-findings --findings findings.json --from probes.json`.
- Date-typed metrics are read with MIN and MAX only; a Count typed as a date is an issue (set a number type).
- Probe also filters each calendar attribute (year, quarter, month, week, day, date, period) on one value and
  compares the count with that value's group (two queries each). A filter that is ignored or gives another
  count is a finding in `probes.json` with join-paths' id (`J-filter-<attribute>`): merge it with
  `add-findings --findings findings.json --from probes.json`. `--no-calendar-filters` skips it.
- **Review the existing mapping tables first.** Run `lookups --project P --scope scope.json --relationships
  relationships.json --probes probes.json --csv-dir lookups --out lookups.json`, adding `--model-export
  export.json` when REST can run (`build_mosaic.py export-model --model-id <id> --out export.json`, kept
  out of repos). It extends the tables the model already has (`extend_lookup`: one CSV per table, keyed on
  its most detailed code, starting from the table's own rows with every existing column) instead of
  adding a second table. Without an export the table names are inferred from values with no fact rows
  and the relationships: say which tables the model appears to have and ask the user to confirm them.
  Present each suggestion as new, extend or replace. It offers no lookup for readable values (a missing
  definition there is a description change), and never a file whose only column repeats the key.
- `blank_key` entries are rows the probe saw lost through an attribute's lookup: make each a finding
  (a code for blank in the source, then a lookup row for it). A blank key the probe saw kept is a note.
- `hidden_form` entries are forms the model has but the connector doesn't list (a label analysts never
  see): the finding makes the form visible with the entry's `action` (`show_forms`: it adds the form to
  the attribute's report and browse displays, which is what the connector lists, and changes nothing if
  it is already shown); never add a column that duplicates it. A hidden key form (`"key": true`) hides
  the codes themselves, so nobody can filter on them: rank it above a hidden label.
- A `blank_key` entry's `count_on` is the column that joins the table to the fact. With the export, "no
  blank rows" on it means the rows are lost another way (a fact value with no row in the table): compare
  the fact's values with the table's.
- Replace an existing table only from a CSV built with `--model-export`: its headers are the table's
  column names and it keeps every column. Copy columns listed in `unreadable_columns` from the source
  file first. Without the export the headers are connector names and a reload would not map back.
- A time-attribute suggestion names the table the column lives in: ask whether other models read that
  file before converting it.
- Offer to fill the CSV description columns. Fill a value only from a cited source (the user's documents
  or the provider dictionary), name the source in the template's `_sources.csv` file (never in the load
  file: the table has no such column), and leave the rest blank. Each template is written in its table's
  load format (`load_format`: separator, quote character, header, encoding, from the export). When the
  table has no quote character, a value can't hold the separator, a double quote or a line break:
  rephrase it ("30 to 59 days", not "30-59 days, late"), never quote it or switch separators.
- Before offering filled files, run for each one
  `python3 $S/assess_model.py check-lookup --lookups lookups.json --id <id> --csv <file> --record`. Fix every problem it
  reports; the workbook shows the result. A
  description worked out from the table itself (a bucket's members) is sourced "model data"; where it
  differs from the documents, record a domain contradiction.

## 4. Question bank, run and grade

Write `question_bank.json` (format in the memory note, example in `../examples/`) at the count and mix from step 1:
questions a real analyst, manager or regulator in this domain would ask. Each one records the question in plain words, its
SQL, the expected answer path, the columns that key the result, the source of its expected value, its use case and the
domain claims it relies on. Cover every use case and include questions the model probably cannot answer. Prefer governed
metrics in the SQL, and use `{{MODEL}}` for the model name. Give at least a third of the questions expected values
(strongest available source).

Where the model has several fact tables, always ask one ratio or gap that combines two of them (actual against plan, say) by
an attribute that only one of the two tables holds. Its groups can repeat the other table's total with no error: use the
question as evidence for `J-partial-reach`.

In every SQL you write (questions, best answers, checks), count fact rows with the anchor metric from
`scope.json` (`COUNT(<anchor>)`, `COUNT(CASE WHEN <condition> THEN <anchor> END)`) and sum fact metrics.
Never measure facts with `COUNT(*)`, `SUM(CASE ... THEN 1)` or an aggregate of an attribute: those read
the attributes' lookups, not the fact rows. Read a governed metric plain, as analysts write it: `SUM`
for sums and Max-type metrics, `AVG` for averages (plain `SUM` over an average whose data type is an
integer truncates the fraction). Never wrap a non-sum metric in `CAST`: on some models it bypasses the
metric's own aggregation (a Max metric then returns the per-row sum). The engine parses the connector's
thousands separators. Number types: the connector shows a DOUBLE rounded to 3 decimals and a DECIMAL in full,
and the literal `1.0` is a one-decimal DECIMAL. So for a ratio of summed metrics write
`1.0 * SUM(a) / SUM(b)`; for the average of a computed integer (a subquery's count) write
`1.0 * SUM(n) / COUNT(n)` or `AVG(n)`, never `AVG(1.0 * n)`, which keeps one decimal (`check` warns); for
metrics whose aggregation isn't a sum, read each plain and divide afterwards: never put an Avg, Min or
Max fact metric inside CASE or CAST, or in a query with a window function (LAG over a subquery included): the
outer function then aggregates its raw column (`check --bank` warns).
**Count metrics have one right form each**, and it depends on the formula `get_semantics` shows. A count of a table's
column (`count(ORDERS.ORDER_ID)`): always `COUNT("<metric>")`, also inside a CASE, in a subquery and beside a filter on a
subquery; `SUM` is right only in a flat query. A derived count (`Count(Order (ID))`, `Count({Orders})`): always
`SUM("<metric>")`, with its condition in `WHERE`, never in a CASE. The wrong form returns 1 per group, the number of
groups or the summed ids, with no error (`check --bank` and `best-answer` name the metric and the form to use). Never
filter on an attribute scope's export checks list as ignored (`check --bank` warns): filter on an attribute
that has a relationship down to the fact, or group by it and pick its rows in an outer query. Group by attributes or lookup
parents, not by an expression computed from an attribute (it groups by the attribute itself). In a model with
several fact tables, add a metric from the intended fact as a hint when a metric exists in more than one,
and follow "Several fact tables" in step 1 (each fact's own anchor; only attributes that reach it).
Name each query's output columns exactly as the question's `key` and `measures` (the same alias in the
question SQL and the best answer); a form column can keep its `<attribute>__<form>` name, which `grade` matches
to the connector's `<attribute> (<form>)` header. `check --bank` warns about a key or measure a query doesn't
output.

`expected_path` says how the question's SQL answers it: `governed_metric` reads the model's metrics as they are, grouped or
not; a filter, CASE or arithmetic is `simple_sql`; subqueries, CTEs and windows are `expert_sql`. `check --bank --scope`
lists labels that don't match the SQL, and `question-edit --bank question_bank.json --paths-from-sql --reason-kind error
--reason "labels from the SQL"` corrects them all.

Then write a **best answer** for every question: expert SQL over the model's own columns that gets it
right whatever it takes (once per entity, the latest period, sentinels excluded, distinct counts, joins
to mapping tables), written independently of the question's SQL, with a one-line rationale stating the
definition used. Develop it with exploratory queries, then record it. Where the definition is
your own call between reasonable ones (balance- or count-weighted, latest or largest value), say so in
the rationale; after the first round, a change of definition is `--reason-kind definition`, which the
workbook flags for the user to confirm (`decision` is only for the user's own decisions). If no SQL over this model can
answer the question, record why instead (`--not-answerable "<reason>"`):

```bash
python3 $S/assess_model.py best-answer --bank question_bank.json --id Q007 --sql-file best/Q007.sql \
  --reason-kind initial --rationale "<definition used>" --round 1
```

`grade` runs every best answer. A question without an outside reference is graded against its best
answer; one with an outside reference is graded against that, and the best answer is checked against it
too. A best answer is your definition, not proof: where the definition is a judgment call, say so in
the finding. Then:

```bash
python3 $S/assess_model.py check --bank question_bank.json --domain domain_notes.json --scope scope.json
python3 $S/assess_model.py run --project P --bank question_bank.json --out results.json
python3 $S/assess_model.py grade --bank question_bank.json --results results.json --out graded.json
```

A query that reads a time-shift metric (PreviousMonth and the like), or a metric built on one, without
grouping by its date's period attribute returns unshifted or blank values with no error. `best-answer`
and `question-sql` refuse such SQL (they read the `scope.json` beside the bank), `check --scope` warns,
and `run` flags it per question as `sql_warnings` in `graded.json`. Fix the SQL; never grade against it.

`check` warns about SQL that groups by an expression of an attribute (it doesn't regroup in Mosaic: the
same group comes back several times, or the query times out). Rewrite it to group by the attribute or its
time attribute before running. It also warns about a form column (`<attribute>__<form>`, a time form
included) after another column in a GROUP BY written by name: the connector fails with
MOSAIC_SQL_COLUMN_NOT_FOUND there. Use the engine's own name, `<attribute> (<form>)` (`"<date> (month) (id)"`;
`SHOW COLUMNS FROM "<model>"` lists them), or group by position (`GROUP BY 1, 2`); `best-answer` and
`question-sql` refuse the `__` name in that place. A `timeout` verdict means the query is slow or wrongly shaped, not that
the model answered wrong: look at its SQL first.

`check` also warns about a WHERE or HAVING on a compound metric (a ratio, a difference), or on a subquery
column computed from one: Mosaic evaluates such a filter with a blank read as 0, so `< x` keeps blank rows
and `> x` drops them, `IS NOT NULL` included. Count with CASE buckets in the SELECT, or put
`ORDER BY ... LIMIT` in the subquery so the filter runs on its result. A conditional metric filters right.
It warns too about an aggregate over a subquery that groups attributes alone (`SELECT COUNT(*) FROM (SELECT
"status" FROM ... GROUP BY 1) t`): Mosaic miscounts it. Put `ORDER BY ... LIMIT` in the subquery and read the
attribute there as it is: one wrapped in `CAST` or another function is miscounted all the same.

**Counting distinct keys.** `COUNT(DISTINCT <key>)` is right only for an attribute one table holds. A key several
tables hold (a customer on orders and on claims) is counted in one table the server picks, so the result can be far
too low, with or without a filter or a metric beside it. `scope.json` lists the keys where that shows
(`undercounted_keys`: what the plain count gives, and the count per table) and `check --bank --scope` warns. Use a
governed count metric when the model has one. Otherwise count the key on one fact's rows, in a query of its own:
`COUNT(DISTINCT CASE WHEN <anchor of that fact> IS NOT NULL THEN <key> END)`. A question must say which
population it means (all customers, or those with an order).

Review every question and add `path_needed`, `discoverability` and `notes` to its entry in `graded.json`.
Where a best answer disagrees with an outside reference (`best_vs_reference: fail`) or failed to run
(`best_answer_error`), fix it (`--reason-kind sql_error --reason "<what was wrong>"`) or explain the
difference. Report the cost summary from `graded.json` (queries and estimated tokens of connector I/O,
by level, for governed answers and best answers, and the model description's size), and say it excludes
your own reasoning. In replay mode, `run` also asks for the `get_semantics` reply (`semantics.txt`).
For ungraded questions whose answers you reviewed and judged right, freeze them as baselines
(`python3 $S/assess_model.py baseline --bank question_bank.json --results results.json --ids <ids> --round 1 --note
"<what you checked>"`), so a later change shows up. A baseline is never a pass. If the user says not to
freeze baselines, set `"freeze_baselines": false` in `meta.json` and skip this.
Look at speed too: note slow queries and time-outs. Suggest a blind test (`blind-test.md`) for an unbiased read of
discoverability.

## 5. Findings → `findings.json`

Combine the structural evidence (maturity signals, relationships, lookups, domain contradictions) with
the question results. Walk the defect checklist in the memory note even for passing questions. Group
repeated defects into one finding per pattern.

**Metrics worth adding.** Group the questions the bank answers only with SQL (`sql_path` in `graded.json` is `simple_sql` or
`expert_sql`) by what they compute: the same metrics under the same condition, the same ratio, the same period count. A
pattern that three or more questions share, or that a use case names as a standing figure, becomes a finding proposing one
governed metric for it (category `missing_metric`, the questions as its tests). Questions that count the same thing under
different conditions (orders returned, orders cancelled) share a pattern too: what the model lacks is the base count, and
one governed count serves them all with a filter. Say what it gives and costs, with two figures: how many questions it
serves, and how many of those become `governed_metric` (with a base count they still filter, so often none: then the gain is
one agreed count, not coverage), and that its name and description are read by every analyst session (about 70 tokens a
metric on one model; compare with `summary.coverage`). Propose one metric per pattern, not one per question, and none that
only repeats an existing metric grouped or filtered another way. Below three questions, mention the pattern in the reply and
propose nothing. The user decides.

**Stop before any finding that proposes or rewrites a metric: read `memory/reference_mosaic_derived_metrics.md` first,** and
`memory/feedback_mosaic_ship_bar.md` before any name, description or format. A metric proposed without them is a guess.

Give each finding:
- impact (high: wrong numbers, or a core question can't be answered; medium: right only with expert SQL, or easy to
  misuse; low: naming, formatting, convenience), effort and evidence (question ids, observed against expected)
- a recommendation
- actions, using the kinds `plan` understands (`create_conditional_metric`, `create_compound_metric`,
  `create_level_metric`, `create_weighted_average`, `delete_derived_metric`, `patch_model_object`,
  `patch_fact_metrics`, `add_lookup_table`, `change_column_type`, `source_change`, `wire_relationships`,
  `rename_describe`, `add_column_attribute`, `add_column_fact_metric`, `merge_attributes`,
  `replace_table`, `manual`). Args are listed in the memory note. Give `patch_fact_metrics` its spec inline (`args.metrics`) and
  `patch_model_object` its request (`args.body`): `plan` writes the files. An `object_id` always comes with the object's
  name (`object_name`).
  - Two attributes that mean the same thing (one per table) are one `merge_attributes` (`remove`, `into`): the kept one gets
    the other's columns and relationships, and the other is deleted. The dry run lists what can't move and stops; set
    `accept_loss: true` only when the user accepted that list.
  - A relationship declared with the wrong type is `wire_relationships` with `retype_from` beside `type`.
  - A condition on a date or number range is `args.ranges` of `create_conditional_metric` (`["<date>", "between",
    "<from>", "<to>"]`, `["<date>", "ge", "<value>"]`), not a manual step.
  - A question about a count whose right answer can be zero gets `"zero_is_blank": true`: a 0, a blank and no
    row then grade as equal. Leave it off where a blank means "unknown".
  - The test of a finding that only changes descriptions is the read-back when the phase is verified, and a blind test, not a
    question: don't list question ids in its `tests`.
  - A `create_compound_metric` formula writes operands as `[metric name]`, not `{name}` (how Mosaic and
    `get_semantics` display formulas): `[Revenue] - [Cost]`. Give it `join: outer` unless dropping rows
    whose operand is blank is intended.
  - A percentage in points (100 x a ratio) is `[A] / (ZeroToNull([B]) / 100)`. `100 * [ratio]` turns
    groups with no data (blank) into 0, and `(100 * [A]) / [B]` fails a plain SUM with no GROUP BY
    (`check` warns on both). `ZeroToNull(...)` and `NullToZero(...)` can be used in formulas.
  - `+` and `-` read a blank operand as 0: `1 - [ratio]` reads 1 for groups with no data. Write a
    complement to divide last, `(ZeroToNull([B]) - [A]) / ZeroToNull([B])`: blank where `[B]` is blank,
    equal to `1 - [A] / [B]` elsewhere. A difference of two metrics that can each be blank has no
    arithmetic fix; say in the description which groups read the other side (`check` warns on both).
  - A previous-period or to-date metric (last month's balance for a month-over-month ratio, the same month last year, year
    to date) is `create_time_shift_metric`: `function` (PreviousMonth, PreviousYear and YearToDate are verified; `check`
    refuses the others), `time_attribute` = the base date attribute, `source_metric` = a simple Sum/Count/Min/Max/Avg
    metric, `periods` (default 1). A ratio over it is a `create_compound_metric` with `join: outer`. Both read right only
    grouped AND filtered by the date's period attribute (`<date> (month)__id`; PreviousYear also by quarter or month, a
    to-date metric at or below its period), never the base date, another date or a coarser period. Without the month in
    GROUP BY they return unshifted values with no error: no grouping, by deal alone, by a parent date, even filtered to the
    latest period (a ratio then reads a plausible 1 or 0). With the month grouped, a latest-period filter reads blank. Say
    that in the description, and write their best-answer SQL that way.
  - Fix things in the model first; change the source last. A wrong column type or an integer date is a
    `change_column_type` (made in the model, no reload; `plan` merges them into one command per table).
    A value derived from other columns can be an attribute form or a metric formula.
  - Only what the model cannot do (new data, sentinels to NULL, values rewritten) is a `source_change`;
    `plan` merges them into one rebuild, so the source is reloaded once. Say in the finding why the model
    can't make the change.
  - A date stored as a number or text (yyyyMM, yyyyMMdd, yyyy-MM) is always a finding, even when lookups already give it a
    year. The scope flags it only when every value is a real date and the name or description says it's one; confirm against
    the domain notes before proposing it: convert it (`change_column_type`, `type: date`, `date_format` from
    `lookups.json`'s `time_attributes` entry), then `add_time_attributes` (year, quarter, month), plus a `rename_describe`
    item rewriting a description that says how it was stored. Its intervals group correctly and enable time-intelligence
    metrics; analysts' yyyyMM filters move to `"<date> (month)__id"`, which holds the same values. A period lookup then
    carries only the latest-period flag. Calendar lookups (`lookups --calendar-lookups`) only when it can't be converted.
  - A latest-period flag only means something for a snapshot period (each entity repeats across periods).
    `scope.json` `period.kind` says which the period is; for an `event` date (an order, start or shipment
    date: one period per entity) `lookups` offers no flag and says why under `notes`. Periods after the run
    date (plans, forecasts) are listed under `period.after_run_date` and never flagged latest; say so in the
    finding and confirm the data's as-of date with the user or the domain notes.
  - A new column comes from, in order: a lookup table (descriptions, groups and flags of a code), a
    derived metric (any calculation over measures), a
    derived attribute only when the user asks for one, and a source change only when none of these can
    produce it. Lookups are faster and can be replaced without deleting the metrics built on them.
  - Keep the phases short. Every rename and description change is one `rename_describe` item
    (`object_type` attribute, fact_metric, metric for an existing derived metric, or model for the
    model's own description; a new derived metric takes its description from its create action). Never a
    manual step for a description.
    Checks of a result ("after the republish, letter codes survive") are questions in the bank, linked
    through the finding's `tests`, not manual steps. Manual steps are for what no command can do.
  - A question for someone (design SMM/CPR with the data owner, review rows with them) is never a step
    of a finding being approved: make it a finding of its own with `needs_answer: true` and no action,
    so an approved finding holds only steps that run. `check --findings` warns about one it finds.
  - On a snapshot fact, an average over a fact metric weights each entity by its number of periods. When
    you set a fact metric to Avg, also propose the per-entity average (`create_level_metric` with
    `outer: Avg`).
  - Count entities by a status that can change (an exit code, a status tier) at the latest period,
    unless the question asks for "ever": an earlier value can be replaced later.
  - Choose percent formats from the stored scale: `percent` only for 0-1 fractions; values stored in
    points (76.01 for 76%) take `percent_0_100`, or `fixed2` when more decimals matter. A derived metric's
    format can't be changed afterwards by these commands.
  - Name columns the way the connector shows them: `change_column_type` takes the attribute or fact metric
    name and the command finds the column behind it. Leave `table` out on a one-table model, and
    `relationship_table` out of `wire_relationships` there too.
  - Change a column's type before rewriting its values. Codes that lost leading zeros or letters to a
    number type usually come back with the type change, because the source still has them. Propose the
    type change with a test of the values, not a source rewrite.
  - A column that is empty in the data is a finding to describe, not to fill: retype it, say in its
    description that it's empty here, and compute anything derived in a metric.
  - Relationships are `wire_relationships` (one command, with its hints file shipped by `plan`), not a
    manual step.
  - Extending an existing table is `add_lookup_table` with `extends_table`, `keep_columns` (the existing
    columns its attributes read) and `columns`: `plan` refuses a CSV that drops one of them. Add tests for
    the metrics that filter on that table's attributes.
  - In `add_lookup_table`, put anything a metric will filter on (a latest-period flag, an active flag)
    under `new_attributes`, and descriptions, names and labels under `new_forms`: filters target
    attributes, not forms. Copy the split from the lookup suggestions in `lookups.json`.
  - Once-per-entity amounts and weighted averages on snapshot facts are `create_level_metric` and
    `create_weighted_average`, not hand-written formulas.
- risks, dependencies and tests

Set `status: proposed` on every finding. The user decides; propose, don't approve. Run
`check --findings findings.json`.

## 6. Workbook

```bash
python3 $S/workbook.py build --dir . --round 1 --record-round --out <model-slug>_suggested_changes_round1.xlsx
```

Layout: `workbook.md`. Open the workbook and check the Summary and Suggested changes tabs. Without openpyxl, go through the
findings in the conversation instead and record each answer with `decisions.py` (`review.md`, step 2).

## 7. Check and deliver

Check the work before sending it:
- re-run any failed engine command
- confirm the counts in the Summary match `graded.json` and `findings.json`
- spot-check two findings against their evidence

Give the user the workbook and the lookup CSVs: say where they are, or attach them where your tool can. Reply briefly with:
- the depth; for a quick run, the use cases not covered and, on M3 or M4, that it is a first look
- the maturity estimate
- the score by level and answer path
- the top findings by impact
- the lookups offered
- how to review: either set Decision on each row of the workbook (notes are required for Modify) and hand it back, or go
  through the findings here, one by one. Both end in `review.md`

## Rules

- Read-only. Changes happen only through approved plans, applied by the user (`review.md`).
- Never invent connector replies or expected values. Label same-model expected values as consistency checks.
- Avoid SQL shapes that change answers: `COUNT(DISTINCT <key>)` of a key several tables hold,
  `COUNT(DISTINCT CASE …)` next to metrics, filters inside subqueries, `COUNT(*)` (memory note `reference_mcp_tools.md`).
- Keep model data out of every repo: working files stay under `ignore/`.
- Cite every industry claim, putting the user's documents first.
