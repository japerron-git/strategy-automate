# What each command does

The commands of `assess_model.py` in the order an assessment uses them: what each one measures, and how to read it. When to
run them, and what to do with the result, is in `assess.md`, `review.md` and `verify.md`. `--help` on a command lists its
options.

## scope → `scope.json`

```bash
python3 $S/assess_model.py scope \
  --project "<project>" --model "<model>" [--model-export export.json] --out scope.json
```

Records every attribute and metric (type, description, formula) from `get_semantics`, and profiles
each attribute with bounded queries: distinct count, min / max, sample values for low-cardinality
columns. On large models pass `--where` to scope profiling, or `--no-profile`. For the declared
relationships, lookup tables and derived-metric definitions, add the REST view where it can run:
`build_mosaic.py get-model-object --kind data_model --model-id <id>` and `validate-topology`.

It also picks the **anchor metric**: the raw fact metric filled on the most rows. An aggregate over
attributes only reads the attributes' lookups (real or virtual), not the fact rows, so every query
that counts or conditions on fact rows — data checks, best answers, question SQL — counts with
`COUNT(<anchor>)` or `COUNT(CASE WHEN <condition> THEN <anchor> END)` and sums a fact metric (one that is itself a
count of a column: always `COUNT("<metric>")`; a derived count: `SUM("<metric>")` with its condition in WHERE), never
`COUNT(*)`, `SUM(CASE ... THEN 1)` or an aggregate of an attribute
(`memory/reference_model_assessment.md`, "Which rows a query reads").

With **several fact tables**, `scope` also writes `facts` (one per real fact: its anchor, rows, the dates that reach it, its
period, its row id), `dimension_tables` (tables that carry a metric but describe an entity: not anchors; the entity's own
table is a fact when its metrics add up: `entity_table`), `reach` (per attribute and fact: reaches, not_reached, cross_join,
many_to_many, no_path) and `entity` (an attribute that reaches the most facts, never a row id). Reach comes from the model
export (`--model-export`, offline) or, without it, from one query per fact and attribute (`--no-reach` skips them; more than
60 wait for the export, or for `--ask-reach`: `notes.reach_not_asked`). `relationships`, `roles`, `probe` and `join-paths`
read them: each attribute and metric is checked against a fact it reaches. Keys several tables hold are counted on each
table (`table_counts`; a few queries, in replay one or two more passes): `undercounted_keys` lists those `COUNT(DISTINCT
...)` reads low, `several_parents` the declared parents with several values per child. See "Models with several fact tables"
in the memory note.

`scope` also writes a **maturity estimate** (M0 raw build → M4 analyst-ready) from names,
descriptions, formulas and profiles: default names, metrics that look like attributes (IDs or codes
summed), numeric attributes, decoded codes, a latest-period flag, constant attributes. Confirm it,
then set the emphasis: an M0-M1 model needs grain, aggregation, naming, lookups and relationships
first (group repeated defects into one finding per pattern); an M3-M4 model needs edge semantics,
discoverability and level 4-5 questions.

## relationships → `relationships.json`

```bash
python3 $S/assess_model.py relationships --project "<project>" --scope scope.json --out relationships.json \
  [--entity "<entity key>"] [--declared declared.json]
```

Tests, in the data, whether each child value maps to exactly one parent value. The entity key is
tested against every attribute (**fixed per entity** vs **varies within the entity** — e.g. over
periods); other pairs are ranked by name affinity and cardinality and tested in batches. Results:
- **parent-child** candidates (direct parents only), for drill paths, hierarchies and level metrics
  (a level attribute must be an ancestor of the report rows);
- **one-to-one** pairs — usually a code and its description that should be forms of one attribute,
  or a redundant attribute;
- **entity-level** attributes — candidates for an entity table, and the attributes that must be
  counted or summed once per entity.

With `--declared` (a list of the model's relationships as `[{child, parent}]`, from the REST view),
it reports declared relationships the data contradicts and supported ones not declared. A dependency
in the data is evidence, not proof: recommend a relationship only when the domain notes say it makes
business sense — "weak" evidence (fewer than 30 child values) is often coincidence in small samples.

## roles → `roles.json`

```bash
python3 $S/assess_model.py roles --project "<project>" --scope scope.json --relationships relationships.json \
  --out roles.json
```

An automated build turns every numeric column into a fact metric. This checks each raw fact metric in
the data (integer or not, range, non-blank count, and how many entities hold more than one value) and
each numeric attribute, and names the role the evidence points to:
- **attribute** — an integer code, band or calendar part read as a measure (adding it up means nothing,
  and users can't group or filter by it);
- **both** — a 0/1 flag or a small count per row: an attribute to group and filter by, and a measure to
  add up (`add_column_attribute` keeps the fact metric and adds an attribute on the same column);
- **entity_characteristic** — one value per entity, repeated on every row of a multi-row fact: a Sum
  across rows multiplies it, so read it once per entity (`create_level_metric`);
- **measure** — continuous values held only as an attribute (`add_column_fact_metric` adds a fact metric on
  the same column, in phase 3);
- **review** — a small integer range the names don't explain: check the dictionary.
- **average** — a count with fractions (for example 1.4 lines per order on each row), summed: an average or a
  ratio stored per row, so the Sum adds up averages. Average it (`patch_fact_metrics`), or rebuild it from its
  parts as a weighted average.
- **constant** — one value on every non-blank row (most often all zero): no role can be read from it in this
  data; say so in its description (`rename_describe`), and whether the source fills it elsewhere.

Evidence, not a verdict: confirm each against the domain notes. Fix roles early (phase 3), before
metrics are built on these columns.

## probe → `probes.json`

```bash
python3 $S/assess_model.py probe --project "<project>" --scope scope.json --period "<period attribute>" \
  --out probes.json
```

Checks every attribute with at most 200 values and every metric in several query shapes — alone,
filtered the way analysts filter (a latest-period flag when the model has one, else the latest period;
`--filter` to choose), grouped with a second attribute (`--split`) — and compares them, because the
common defects show only in some shapes: rows lost once a filter or second attribute joins, values only
in a lookup, numeric attributes read from their lookup, metrics whose value changes when wrapped in
CAST, depends on the query's shape, or ignores a filter that drops most entities, one value in every
group, summed metrics whose groups don't add up, metrics on a lookup table, gaps in a partner's periods,
latest-only metrics that don't say so, rows that repeat (each value gets the fact's full total: a cross join;
or the groups add up to a multiple of it: a many-to-many path), and compound metrics whose formula multiplies
or adds over a value that can be blank (read from the formula, no query). A shape it could not check (an
error, often "too many intermediate rows" when the attribute doesn't reach the anchor's fact) is a warning that
says why, and a filter that fails (a date compared with text) is reported once. Each calendar attribute
(year, quarter, month, week, day, date, period) is also filtered on one value and compared with that value's
group: an ignored filter is a finding with join-paths' id (`J-filter-<attribute>`; `--no-calendar-filters`
skips it). `--cross-check [N]` asks the full value lists of a sample (default 8, flagged attributes first) to
compare with the one-row checks. Attributes that can't filter a fact and that no relationship would fix are one low
finding (`J-partial-filters`). Each confirmed warning is a finding. After a phase, probe only what it touched:
`--changed-since <previous scope.json> --findings findings.json --phases <N>`.

## join-paths → `join_paths.json`, and references

```bash
python3 $S/assess_model.py join-paths --project "<project>" --scope scope.json [--model-export export.json] \
  [--previous join_paths_round<N-1>.json] --round <N> --out join_paths.json
```

With no join path between an attribute's table and a fact table, Mosaic cross-joins: every value of the
attribute gets the fact's full total, and a metric filtering on it filters nothing. For each fact table's
anchor, the command groups `COUNT(<anchor>)` by each attribute (two smallest groups): both equal to the
total is a cross join; an error naming a join is the same verdict. It then filters on the smallest
non-blank value alone (`WHERE attr = v`): the count must equal that value's group; the full total means
the filter is ignored when the attribute isn't selected, any other count is a mismatch. Every attribute
is tested by its own connector name (a multi-form attribute by its key form; time intervals left out;
one value plus blanks is two groups); one mapped directly to a fact table can't cross-join it, but its
filter is still tested. An ignored filter usually means a missing parent-child relationship.
Only metrics that read a table's column count as facts (`Sum({Other Metric})` is derived). With the
export it also says which tables each attribute reaches and records the declared relationships
(`hierarchy.relationships`), so the next round reports those lost; no comparison when either round has
none. Its findings need the user's answer
(`needs_answer`); merge them with `add-findings --findings findings.json --from join_paths.json`.

After any change to the model, also run `references --old-scope <previous scope.json> --scope scope.json
--bank question_bank.json [--model-export ...] [--old-model-export ...] --apply --round <N>`: it finds
names saved SQL uses that the model no longer has (a form added makes `attr` answer as `attr__id`; a
renamed object keeps its export id; a merged attribute became another, with `--findings`), rewrites question,
best-answer and expected SQL where one name replaces it (reason kind `model_change`, history kept), with the
question's key, result columns and saved rows, and proposes a finding for the rest.

## lookups → `lookups.json` and CSV templates

Run it after the probe, with `--probes probes.json` and, when REST can run, `--model-export` (from
`build_mosaic.py export-model`): it then extends the tables the model already has instead of adding
new ones. In replay mode without an export, the table names are inferred: ask the user to confirm them.

```bash
python3 $S/assess_model.py lookups --project "<project>" --scope scope.json \
  --relationships relationships.json --csv-dir lookups/ --out lookups.json
```

Recommends lookup tables where the model needs them: coded attributes with no description form (codes explained only in a
description, or not at all), time attributes for every date (converting a number stored as a date first — it is always a
finding, whatever parents it has), a period table with just a latest-period flag when there is none (point-in-time metrics
otherwise resolve "latest" per group), and an optional entity table. **Offer the user the CSVs**: the script writes a
template per lookup with the key values taken from the data; fill the description columns only from cited sources (the
user's documents or the provider's dictionary) and name the source in the template's `_sources.csv` file — or leave them
blank for the user. Use no separator, quote or line break in a value (rephrase instead), and run `check-lookup ... --record`
on each filled file before offering it. A lookup becomes a finding with an `add_lookup_table` action; the change plan turns
it into the steps to add and map the table (map it to the **existing** attribute: replacing an attribute deletes the derived
metrics that filter on it). List lookup columns that metrics will filter on (flags) under `new_attributes`: a filter can
target an attribute but not a form.

## The question bank → `question_bank.json`: question-add, question-edit, best-answer, check

What a good bank covers is in `assess.md`, step 4; the count and mix are in `question-mix.md`.

Expected values, strongest first:
1. **Trusted reference** — rows from a source extract, warehouse SQL, another model or a published
   report (`expected.source: reference_file | inline`).
2. **Independent recomputation** — compute from an extract of the source data outside Strategy.
3. **Raw-column SQL on the same model** (`expected.source: same_model_sql`) — checks consistency
   only (a governed metric vs its own columns); never call it proof of correctness.

Add or reword questions later with `question-add` and `question-edit` (they keep the reason and the earlier wording),
never by editing the file.

`check --bank question_bank.json` validates ids, levels, paths, and reports the
level mix against the target.

## run and grade → `results.json`, `graded.json`

```bash
python3 $S/assess_model.py run   --project "<project>" --bank question_bank.json --out results.json
python3 $S/assess_model.py grade --bank question_bank.json --results results.json --out graded.json
```

`run` executes every question through the MCP `query` tool and records rows, timing and errors.
`grade` compares rows with expected values (the comparison engine of
`skills/build-mosaic-model/scripts/strategy_validate_models.py`) and summarizes by level, path and
use case, with coverage counted from the metrics of the scope.json beside the bank (or `--scope`). To re-run some
questions only: `run --only <ids>`, then `grade --carry <earlier results.json>`; `summary.run.not_carried` says which
earlier answers were left and why.
Then review each question by hand for the parts a script cannot judge:

- **Correct?** — pass / fail / error / ungraded (no expected value).
- **Answer path actually needed** — governed metric, simple SQL, expert SQL, or not answerable.
  A question that needed expert SQL where a metric could exist is an enhancement.
- **Discoverable?** — would an analyst (or an AI agent reading `get_semantics`) pick the right
  metric from its name and description? Wrong-metric risk is a finding.
- **Fast enough?** — note slow queries and time-outs.

For an unbiased read of discoverability, have a fresh client with no context answer a sample of the
questions using only the connector, and compare its answers with the graded ones.

## plan → `change_plan.json`

```bash
python3 $S/assess_model.py plan --findings findings.json --model-id <modelId> --out change_plan.json
```

An action that carries an `object_id` names the object too (`object_name`): with `--model-export`, `plan` checks the ids
against the model it changes and takes the id of the same-named object when the finding comes from another copy.

Orders approved findings into the seven phases (source data → types and lookups → attributes and relationships → fixes to
existing objects → new objects → names, descriptions, formats → publish, certify, permissions), respecting `depends_on`. Fix
things in the model first: a column type or date format is a `change_column_type` action (made in the model, no reload;
`plan` merges them into one `set-column-types` command per table at the start of phase 2). Only changes the model cannot
make (new data, rewritten values, sentinels) are `source_change` actions: `plan` merges them all into one rebuild at the
start of phase 1, so the source is reloaded once. A new column comes from a lookup table first (codes, calendar parents of
dates), a derived metric for calculations, and a derived attribute only when the user asks for one. Change a column's type
before rewriting its values: `plan` reports a column with both. An empty column is described, not filled. Relationships are
a `wire_relationships` action (one command in phase 3, after the phase's removals, merges and new attributes; `retype_from`
changes the type of a declared one), a duplicate attribute a `merge_attributes` action (`remove`, `into`). `plan` writes the
spec files its commands read (`files` in change_plan.json). Once-per-entity amounts and weighted averages on snapshot facts
are `create_level_metric` and `create_weighted_average` actions. It writes `build_mosaic.py` commands for each action it
knows (a `--dry-run` command and an apply command), manual steps otherwise. Each phase lists:

- **Before:** a backup copy of the model; for any attribute removal or replacement, the derived
  metrics that filter on it (they are deleted with it).
- **Unit tests:** the questions named in each finding's `tests`.
- **Regression tests:** the whole bank (`run` + `grade`), compared with the previous `graded.json`.
- **Answers first:** a finding still `proposed` blocks the phases of its actions (or its own phase when it
  has none), whoever raised it: the phase gets `blocked_by` and can't be applied until it is answered.
  `unanswered` lists them by phase. Each plan has a `plan_id`; the apply command refuses an edited plan, and
  one that a newer plan replaced.
- **After:** republish when a phase changed tables, attributes or fact metrics; re-certify after any
  edit (edits drop certification, and MCP cannot see an uncertified model).
