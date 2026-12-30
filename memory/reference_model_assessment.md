---
name: Model assessment — maturity, relationships, lookups, question levels, grading, defect checklist, change phases, file formats
description: Reference for skills/strategy-model-assessment — maturity levels, relationship review, lookup tables, replay mode, the 1-5 question levels, the grading rubric (correctness, answer path, discoverability), a defect checklist distilled from field assessments, the seven change phases, and the JSON formats for domain notes, question banks, results, findings and change plans.
type: reference
---

Companion to `skills/strategy-model-assessment/SKILL.md`, its `references/` (the four jobs) and its script
`skills/strategy-model-assessment/scripts/assess_model.py`. Domain-neutral: industry knowledge comes
from sourced research per assessment, never from this file.

## Maturity levels

`assess_model.py scope` estimates the level from names, descriptions, formulas and profiles; confirm it.

| Level | Typical signals | Emphasis |
|---|---|---|
| M0 Raw build | default names (`Total X (Table)`), every numeric summed, IDs or codes as metrics, no descriptions, no derived metrics | grain, aggregation, naming, lookups, relationships; group repeated defects into one finding per pattern; mostly level 1-2 questions |
| M1 Cleaned | business names, formats and aggregations fixed, some descriptions | snapshot semantics, codes, counts |
| M2 Decoded | lookups or forms decode codes; a few derived metrics | governed core measures, conditional metrics |
| M3 Governed | derived and conditional metrics for the main measures | edge semantics (per-group "latest", dropped rows, filters dropping level rules), discoverability |
| M4 Analyst-ready | helpers labeled, latest-period flag, descriptions throughout, certified | level 4-5 questions, cross-period analysis, performance |

## Relationship review

`assess_model.py relationships` tests functional dependencies in the data: child → parent holds when
`COUNT(DISTINCT child) = COUNT(DISTINCT child || parent)` (NULL kept as a value; with several facts on one fact's
rows, `CASE WHEN "<anchor>" IS NOT NULL`: attributes of different facts in one query change each other's counts).
A column on another table brings that table's join into the whole query and drops the rows it lacks, for every
count in it (live 2026-12-22: 134,250 events read 7,697 beside a column of a table with 6% of the keys). So a pair is
tested on a table that holds both when there is one, pairs share a query only when they need the same tables
(`scope.json` `attribute_tables`, from the export), and a query that reads fewer children than the fact is known to
hold is asked again pair by pair (`matched_only` when the pair alone still does).

| Result | Meaning | Typical recommendation |
|---|---|---|
| `many_to_one` | each child value has one parent | parent-child relationship / hierarchy if it makes business sense |
| `one_to_one` | the two attributes identify each other | make them forms of one attribute (code + description) or drop one |
| `entity_level` | fixed per entity | count or sum once per entity; entity-table candidate |
| `varies_within_entity` | changes across rows of one entity (periods) | belongs to the snapshot; needs period rules |
| `…_with_exceptions` | holds except ≤ 1% of values (50+ child values) | data-quality finding, or a relationship with dirty data |

Evidence is `weak` below 30 child values, `moderate` from 30 and `strong` from 100 — coincidental
dependencies are common in small samples. The entity tests run first; candidate pairs are then
tested only between attributes on the same side (both fixed per entity, or both varying), ranked
by name affinity and hierarchy families (geography, calendar, organization).
Relationships matter for drill paths, rollups across attributes, level metrics (the level attribute
must be an ancestor of the report rows, `reference_mosaic_derived_metrics.md` §0b) and lookup tables.

## Lookup tables

`assess_model.py lookups` first looks for the model's **existing lookup and mapping tables** — named by
a model export (`build_mosaic.py export-model`, then `lookups --model-export`), else inferred from the
probe (attributes listing values with no fact rows) and the relationships between them — and proposes
**extending** each one (`extend_lookup`: one CSV per table keyed on its most detailed code, starting
from the table's own rows and keeping every existing column, plus description columns) instead of a
new table and a second join. A replacement must keep every column its attributes read (`plan` refuses
one that drops a column: `add_lookup_table` with `extends_table` and `keep_columns`). It skips values
readable as they are (words such as "High", "Prepaid"; a missing definition there is a description
change; longer tokens such as deal names are identifiers, not codes), and reports rows the probe saw
lost through an attribute's lookup (`blank_key`, with the blank count), whether or not the attribute
gets a CSV; blank keys the probe saw kept are a note only. With the export it also writes the template
under the **table's own column names**, keeps **every physical column** (a form such as a bucket's sort
id reads a column the connector names differently), reads blanks as blanks (`CAST` alone turns a NULL
into 0, which a reload would write into the table), lists columns no attribute reads (copy them from
the source file), adds no description column for an attribute that already has a description or label
form, and reports **hidden forms** (`hidden_form`: forms the export has but get_semantics omits; they
answer as `"<attribute> (<form>)"`; make them visible instead of duplicating them). A hidden **key**
form is reported too, and is the worse case: nobody can filter or group on the codes. The connector may
list an attribute only through a form (`"<attribute>__code"`, `"<attribute> (id)"`); the export still
attaches it to its table, and a table's key is the attribute whose form reads the fact as well (the
join), queried by its connector name, so blank keys are counted on that join column. An attribute
belongs to every table its forms read, not only its lookup-table setting: the join attribute often has
the fact as its lookup table, and a description table may be set on no attribute. Each table's columns
are read through the form expression on that table (a period reads one column in the fact and
another in a calendar map). Hidden-form entries carry `key_form`. Without the export
the headers are connector names: don't replace a table from such a CSV. Time-attribute suggestions name
the table the column lives in (converting it changes the table for every model reading that file).
Then it recommends:
**code lookups** (coded text attributes with no description
form or attribute), **time attributes** for every date (a date stored as a number or text — yyyyMM,
yyyyMMdd, text yyyy-MM — is converted first; detected only when every sampled value and the min and max
are real dates of one pattern AND the name (date, period, month, as of, effective) or description says
so, an identifier-like name needing the description; calendar parents then come from year/quarter/month intervals, no CSV), a **period
lookup** for the latest-period flag only (when no flag exists; time attributes give no "latest"),
and, optionally, an **entity table** (many attributes fixed per entity). It writes CSV templates with
the key values from the data; description columns are filled only from cited sources (user documents,
provider dictionary), with the source named per row in the sources file, or left for the user.
Templates are written in the table's own load format (the export's import settings: separator,
quote character, header row, encoding; a new table uses the format most of the model's tables use),
with no `source` column: a column the table lacks breaks a reload. Sources go in the
`<file>_sources.csv` beside it, which is not loaded. With no quote character a value can't hold the
separator, a double quote or a line break (rephrase it; never switch separators on your own): verified
live, the loader splits on every separator when the table has no quote character.
`check-lookup --lookups lookups.json --id <id> --csv <file> --record` confirms a filled file is
load-ready (every line splits into the table's columns, the header matches exactly, the existing
columns are unchanged from the template row for row, blanks still blank); with `--project` after a
reload it also compares the reloaded table with the file. `--table <name> --scope ... --model-export ...`
checks a table no suggestion names (one already extended and reloaded) from the export's columns. Add a lookup by mapping its
key column to the **existing** attribute — replacing the attribute deletes the derived metrics that
filter on it (`feedback_mosaic_gotchas.md`). Then check the attribute's lookup table, republish and
re-certify.

## Replay mode

Where the script cannot sign in (`connect.py` says so; a cloud session with the Mosaic connector), pass `--replies <folder>`:
missing calls are listed in `<folder>/pending.json` (`tool`, `arguments`, `file`); the agent calls each
tool, saves the reply text to the file (`ERROR:` prefix for a failed call), and re-runs the command until
it exits 0 (3 = replies still needed). Query files are named by a hash of the SQL, so a reply can be
reused across runs. Save multi-block replies as one file (the connector can split a table across text
blocks; the parser joins them).

## Connector behaviors seen in assessments (verified 2026-11-01, Mosaic MCP `query`)

- Numbers come back formatted with thousands separators (`202,003`, `9,999`). Values that will be reused
  as keys (codes, YYYYMM periods) are read with `CAST(<col> AS VARCHAR)`, which returns plain digits.
- A NULL in a numeric column came back as `0` from `CAST(... AS VARCHAR)` in `SELECT DISTINCT`, while
  `MIN` and `COUNT(DISTINCT)` ignored it and `= 0` matched nothing — test with `IS NULL`. The lookup
  command drops such below-minimum values from numeric code CSVs and says so.
- `COUNT(DISTINCT …)` over no matching rows returned a blank cell, not 0.
- `UNION ALL` of `SELECT DISTINCT` branches works; the scripts batch value samples that way (and
  profiles as several `COUNT(DISTINCT)` / `MIN` / `MAX` columns per query), cutting connector calls about
  tenfold for agent-driven runs.
- Sentinels ("not available" written as a number, such as -1, 99 or a run of 9s) inside scores and ratios inflate averages; check the
  profile `max` against the documented range.
- **A compound metric with a numeric constant on a fact metric inside a ratio fails a plain query.**
  `(100 * {A}) / {B}` and `({A} * 100) / {B}` return MOSAIC_INTERNAL "Invalid node. Output column dependencies
  ([sum::[double]]) not in source plan output ([])" for `SELECT SUM("<metric>")` with no GROUP BY, on two
  tenants; grouped, `AVG(...)` and `CAST(SUM(...))` read it. `100 * [ratio metric]` and `100 * ({A} / {B})`
  work ungrouped and give the same values (verified 2026-11-18 on a scratch model, two tenants). Write the
  constant outside the ratio. `probe` now reports a metric whose plain SUM fails (issue + warning naming the
  error and the shapes that work), and probes it alone so the other metrics of its query aren't marked failed.
- **Form columns have two names.** `get_semantics` lists a form as `<attribute>__<form>` (`month__id`,
  `<date> (month)__id`, `<code>__description`); the engine's own column is `<attribute> (<form>)` (`month (id)`,
  `<date> (month) (id)`), which `SHOW COLUMNS FROM "<model>"` lists (through the `query` tool, with each
  column's attribute and form ids and its description) and which result headers show. The connector translates
  the `__` alias everywhere except in a GROUP BY written by name after its first item: there it fails with
  MOSAIC_SQL_COLUMN_NOT_FOUND, even when the column is first in the SELECT, and with two form columns the
  second always fails. The error's advice ("re-read get_semantics") gives back the same alias. The engine's
  name works in every place (SELECT, WHERE, any GROUP BY position; a time-shift metric grouped by it reads
  right), and so does `GROUP BY 1, 2`. Verified 2026-11-17/18 on two tenants, time and code forms. A blind
  analyst with only the connector failed on 3 of 3 first attempts that grouped an attribute and a form (or two
  forms), and found the engine names with SHOW COLUMNS. The engine's own SQL groups by position or by one
  column. `check --bank` warns, `run` flags (`sql_warnings`), and `best-answer` / `question-sql` refuse such
  SQL (`form_group_by_lint`); the time-shift check accepts both spellings of the period column.

### Which rows a query reads: anchor on a fact metric (verified 2026-11-11 on two unrelated models)

An aggregate over attributes only runs on the attributes' lookup tables — the explicit ones, or the
narrow virtual lookup Mosaic makes per attribute when the model has none — not on the fact rows.
Aggregates of fact metrics run on the fact. So:
- `SUM(CASE WHEN <attribute condition> THEN 1 ELSE 0 END)` counted lookup rows: 1 (one matching status)
  and 12 (one table's members) where the fact had 869 and 216 rows. `COUNT(*)` counted fact rows alone, but
  that table's rows (86) once a CASE on an attribute joined the query: never rely on it.
- `AVG`/`SUM` of a numeric attribute averages or sums the lookup's values (a mapping table's 01-35
  averaged to 18 where the per-entity answer was 9.6).
- Queries with attributes only list the lookup's members, including members with no fact rows, and a
  lookup that lacks a key drops those rows from any query that touches its attribute.
- Counts that held: `COUNT(<fact metric>)` with the condition in `WHERE`, and
  `COUNT(CASE WHEN <condition> THEN <fact metric> END)`; sums: `SUM(CASE WHEN <condition> THEN
  <fact metric> END)`. A condition on a metric (`CASE WHEN <metric> > 100 THEN 1`) also counted fact rows.
  The fact metric in that COUNT may itself be a Count: see "Count metrics" below for which form reads right.
- `COUNT(<metric>)` skips blanks: count rows with the **anchor metric** — a raw fact metric filled on
  every row (`scope` records the fullest one as `anchor`), or a governed count metric.
- `GROUP BY` an arithmetic or cast expression of an attribute (`CAST(<period> / 100 AS INTEGER)`)
  groups by the attribute itself, even when regrouped in an outer query: use a lookup with the parent
  (year, quarter). CASE ranges in `GROUP BY` were reported to work (not re-tested).
- Not reproduced on a model without mapping tables (treat as model-specific when seen): `COUNT(DISTINCT
  CASE …)` / `FILTER` dropping `WHERE`, a metric inside `CASE` inside `SUM`, `IN (subquery)`, form
  columns inside subqueries, `DATE_DIFF` on real date columns.
- **Wrapping a metric's aggregate can change its value** (seen on one model, 2026-11-11): for fact
  metrics whose own aggregation is not a sum (a Max on loss amounts, an average on a rate), plain
  `SUM("<metric>")` returned the governed value (the Max: one entity's amount; the rate's average), while
  `CAST(SUM("<metric>") AS VARCHAR)` returned the per-row sum ($25.0M against $653k). Not reproduced on a
  model whose averages and ratios are derived metrics. `1.0 * SUM("<metric>")` kept the governed average
  there (shown with 1 decimal); `ROUND` is untested. So: read governed values plain, as analysts write
  them (the connector's thousands separators are parsed by the engine), and never wrap a non-sum metric
  in `CAST`; use `CAST` around a metric only when a row-level value is meant.
- **Averages of an integer-typed metric are truncated** (same model): plain `SUM("<avg metric>")` read
  a score average of 746.87 as 746 and a percentage of 79.02 as 79 — truncated, not rounded — while `AVG("<avg metric>")` returned 3
  decimals. The metric's data type (integer) drops the fraction. Set the metric's type to a decimal; until
  then read it with `AVG(...)`. `probe` compares the two for every raw average metric. `probe` compares the two forms and
  flags a metric whose value changes (a Max or other non-sum aggregation as a warning; an average as a
  note, since that is expected; an empty column, NULL plain and 0 wrapped, as neither).
- **Number types, and how the connector shows them** (verified live 2026-11-19 on two models; standard Trino
  typing except where marked):
  - The connector shows a DOUBLE rounded to 3 decimals with trailing zeros dropped (0.06965 as `0.07`,
    69651.4737 as `69,651.474`) and a DECIMAL in full at its scale (`0.03375299014623370`). Governed metrics are
    usually DOUBLE, so they compare at the 3rd decimal (`grade` allows half of it: `within_display_rounding`).
    For a small ratio that is coarse: 0.0698 and 0.0702 both read `0.07`.
  - A decimal literal is a DECIMAL: `1.0` is DECIMAL(2,1). `1.0 * <integer>` keeps one decimal, and so does
    AVG of it: `AVG(1.0 * n)` read 69651.5 for 69651.474. `1.0 * SUM(a) / SUM(b)` over integer counts came back
    DECIMAL(38,17), full precision. `1.0 * <double>` stays DOUBLE.
  - Mosaic, not standard Trino: integer / integer returned a DOUBLE (69,651.474, where Trino truncates), and
    AVG of an integer returns a DOUBLE.
  - `CAST(SUM("<governed count or compound metric>") AS DOUBLE)` read the governed value: no bypass, unlike
    `CAST(... AS VARCHAR)` over the non-sum fact metrics above.
  - So, in SQL the engine checks: an average of a computed integer is `1.0 * SUM(n) / COUNT(n)` (full precision)
    or `AVG(n)` (3 decimals shown), never `AVG(1.0 * n)` (`check` warns, `run` flags); a ratio of summed
    integer or decimal metrics is `1.0 * SUM(a) / SUM(b)`. Arithmetic is safe around summed metrics only: for a
    non-sum metric, read each aggregate plain and divide afterwards.
- **Models with several fact tables** (verified live 2026-11-23 on one model with four facts; user guidance
  before that): a metric present in several facts can be steered to one fact by adding a hint metric from that
  fact to the query; count each fact with its own anchor.
  - An attribute with no join path to a fact shows in one of two ways when that fact's metric is grouped by it:
    the query fails with "The number of intermediate rows ... exceeds the maximum number of intermediate rows
    50000000" (a large fact), or every group returns the fact's full total with no error (a smaller fact: one
    count repeated in every month). A query that counts several facts at once fails as a whole when any of them
    can't reach the grouped attribute, so reach is tested one fact at a time.
  - An attribute that reaches a fact only through a shared parent (a many-to-many path) repeats its rows: the
    groups add up to several times the fact's total. `probe` reports both shapes ("a cross join", "rows repeat")
    and says when an attribute could not be checked against the anchor, and why.
  - A filter on a shared attribute, with metrics of several facts grouped by an entity, lists every entity the
    attribute's lookup has: the entities the filter leaves without data come back with blank metrics (178 of
    203 rows). `grade` leaves all-blank rows out; a ratio times a constant reads 0 there (§0f in
    `reference_mosaic_derived_metrics.md`).
  - A filter on a calendar attribute can be ignored with no error (a year filter returned both years' totals,
    on two facts) while grouping by it works: a relationship missing between it and the date the facts join
    through. `join-paths` tests this filter for every attribute; `probe` tests it for the calendar attributes
    (year, quarter, month, week, day, date, period: two queries each, against a fact the attribute reaches) and
    raises the same finding (`J-filter-<attribute>`), since join-paths is often skipped for cost.
  - **Which tables are facts** (`scope`, offline 2026-11-24): a table some raw metric reads is a fact unless it
    describes an entity: a larger metric table reaches it as a lookup (its key is an attribute the larger table
    has). Such a table's metrics (a store's floor area, a category's weight) are "dimension metrics": not
    anchors, and summed with a fact's rows they repeat the entity's value. The table keyed on the model's own entity
    is both when one of its metrics is a Sum or a Count (headcount on the employees' table, balances on the
    accounts'): it is listed under `facts` with `entity_table`, gets an anchor, a period and join-paths tests, and its
    attributes are probed on it; the join of each other fact through the entity's key is then tried once, on one of
    those attributes. With the export (`scope
    --model-export`), the lookup tables decide, offline. Without it: a metric table whose rows equal an
    attribute's distinct values is tested against each larger metric table (grouped by that attribute, real
    groups make it a dimension); a fact's own row id matches the first test too, but no larger fact reaches it.
    A header table carrying metrics (one row per order, lines in another fact) comes out as a dimension of the
    lines: its metrics read once per order, which is how Mosaic joins it.
  - **Reach** (`scope.json` `reach`: per attribute and fact, `reaches`, `not_reached`, `cross_join`,
    `many_to_many`, `no_path`). From the export: a fact reaches the lookup table of each attribute mapped on it,
    then on through those lookups (a snowflake), and from the fact itself into a table with no metric that
    shares one of the fact's own attributes (a period map keyed on the fact's period: one test model's
    latest-period flag lives there and filters work). Never from a lookup back into another fact through a
    shared key: that is the many-to-many path. Then the model's relationships (`hierarchy.relationships`): every
    parent, grandparent... of a reached attribute is reached (a status kept on a snapshot table keyed by the
    account reaches the shipments of that account; a month reaches orders through order date -> date ->
    month). A date's time attributes (Studio keeps them under the date's `smartAttributes`, with no table of
    their own) reach what the date reaches; probe warns when an attribute has no reach entry at all, since it
    then falls back to the model's anchor (seen 2026-11-24: three time attributes reported 9 false lost-row
    warnings and 3 false blank-key suggestions that way). A child is not reached, even when Mosaic returns groups because the data happens to be one
    to one (it may not stay so); a many-to-many parent is not reached. Without the export: one 'alone' query per fact and attribute
    (probe's one-row shape, so replies are shared), one fact at a time; `--no-reach` skips them. Checked live
    2026-11-24 on a model with 4 facts and 4 entity tables carrying metrics: export reach agreed with all 33 live
    checks (cross joins, repeated rows, failed queries and real groups alike), and the query fallback found the
    same facts and entity tables in 13 queries (replay asks one key test per table per pass: 3 passes). On a
    second model (4 facts; two entity tables carrying metrics, each the lookup of a larger fact) the lookup rule
    alone missed 2 of 6 live reaches; with the relationships all agree but the one child.
  - **Keys several tables hold** (verified live 2026-12-17, two tenants): `COUNT(DISTINCT key)` reads one table
    Mosaic picks (details and the right shapes: `reference_mcp_tools.md`). `scope` counts each such key on every
    metric table's rows (`COUNT(DISTINCT CASE WHEN "<anchor>" IS NOT NULL THEN key END)`, one query per table):
    `table_counts`, `undercounted_keys`; `distinct_values` becomes the most any table holds, the bare count stays
    as `distinct_alone`. From those counts: an entity table's key has one row per value (a category looked up on
    the customers' table doesn't make that table a dimension, nor lead to its customers); a row id has one value
    per row; the entity is the attribute that tells the most apart among those reaching more than half the facts
    (share of facts x log of values), so a five-value department that reaches all of them doesn't beat the
    customer. A period is the fact's own date, or one a calendar table keyed on it holds, never a date reached
    through an entity (a customer's signup date isn't an order's period).
  - **A declared parent with several values per child** (an order month declared above the customer):
    `several_parents`. It reads `many_to_many` on the child's other facts: each group is right, the groups
    overlap. Often meant, because the relationship is what makes a filter on it reach those facts, so it is
    reported, not proposed for removal. With the counts, reach agreed with 385 of 390 live groupings on one model
    with 8 metric tables (321 before).
  - **Filtering one fact by another's attribute:** an event's type doesn't filter another fact's metrics even when
    both hold the customer (the full total comes back), while grouping works. A `many_to_many` relationship to the
    shared key, on the attribute's own table, makes the filter keep the customers with any such row (right on two
    tenants; written by the command and published on one, 2026-12-17: ignored before, right after, equal to a join of the
    two lists, all totals unchanged, and ignored again once removed). `export_checks.filters_through_shared_key`; `probe` tries one per table and raises
    `J-through-key-<table>`. Time attributes on a date used this way stop its filter (one tenant).
  - **A CASE on such an attribute beside another metric** (`SUM(m), COUNT(DISTINCT CASE WHEN "<event date>" ...)`)
    repeated the metric on one tenant (8,682 for 6,840) and not on the other: `probe` tries it
    (`inflated_beside_case`).
  - **No formulas from the connector:** some models' `get_semantics` lists metrics without formulas, and then
    there is no anchor and no fact table. `scope --model-export` fills each missing formula from the export in the
    connector's shape (a fact metric `sum(TABLE.COLUMN)`; a derived one `Sum({Metric})`, `Count(Order (ID))`):
    identical to the connector's on all 34 metrics of a model that shows them. The connector names a metric
    `x_1` when an attribute is also `x`. Without the export, scope's notes say `no_formulas`.
  - **Per-fact scope:** `facts` (table, anchor, rows, metrics, the dates that reach it, its period, its row id),
    `dimension_tables` (each with its own anchor and period) and `entity` (see "Keys several tables hold"; never
    a row id, a date or a fraction). A fact's row id is an attribute
    with one value per row that reaches it, on its own table first: a header fact's id (an application) also
    reaches the facts that join to it. Its period prefers its own date (mapped on its table, or named like it
    without the export) over one it reaches through another table, after the period-name preference. `relationships` uses that entity
    and pairs only attributes that share a fact; the period test uses the anchor fact's row id when it has one
    (one period per row: an event table), since the model-wide entity repeats across periods in any fact.
    `probe` checks each attribute against the largest fact it reaches, or against its own fact when it exists for only some
    of the entities (a certificate's date: next to another fact it keeps those entities' rows, which its `notes` say once), groups and filters a fact's metrics only
    by attributes that reach it (its own period when the model's doesn't), and warns on a metric's table only
    when it describes an entity. `join-paths` uses one anchor per real fact, asks nothing scope already knows
    not to reach, and lists the attributes that reach only some facts in one finding (`J-partial-reach`), rated by what up to
    six queries show: the other fact's full total in every group, an error, or blanks.
  - **Writing SQL for several facts:** count each fact with its own anchor (`scope.json` `facts`); group a
    fact only by attributes that reach it; for a fact with no calendar link, use its own date: a subquery per
    row id with `date_trunc('month', MAX(<its date>)) AS m` and the fact's measures, then group the outer query
    by `m` (the pattern the 2026-11-23 run's best answers used). A failed query
    ("intermediate rows") or the same count in every group is the evidence of no join path, not a data
    defect.
  - **A fact metric can read several tables** (one column on a detail table and on a summary of it): Mosaic
    answers from a table that has the query's attributes, so `COUNT(<metric>)` gave 972 ungrouped and 3,500
    grouped by a detail attribute, with the same total (live 2026-11-24). The connector shows one table; the
    export lists all (`scope` sets `reads_tables`). Such a metric is never a table's row count: a table whose
    metrics all read several tables gets no `rows`, no anchor comparison in probe and no join-paths test, and
    its row id is the attribute keyed on it with the most values. Probe lists them in one low-impact finding
    (`M-several-tables`).
- **Filters Mosaic ignores, read from the export** (verified live 2026-11-30 on two models: 5 of 5 predicted
  ignored were ignored, 2 of 2 predicted applied were applied, and a second model predicted none and its 7
  calendar filter tests passed). An attribute on a lookup table reaches a fact through the table's join column,
  so grouping by it works; a WHERE on it is applied only through a parent-child relationship down to an
  attribute the fact has. Without one, `WHERE <it> = x` returns the fact's full total with no error, and, seen
  once, even `WHERE <it> IN (...) GROUP BY <it>` returned every group. So: count with a metric (the anchor), and
  give every attribute that may be filtered a relationship path down to the fact's key. `scope --model-export`
  lists such attributes (`export_checks.filter_path_gaps`, no query) with a proposed relationship: the attribute
  as parent of its own table's row key that the fact maps (the coarsest when it sits on several tables: a year on
  a daily and a monthly table goes to the month). Probe turns each into `J-filter-<attribute>` (join-paths' id);
  a calendar filter test that passes overrides the prediction and is reported. `check --bank` warns on a WHERE
  on such an attribute (two failed questions of the first model were exactly those), only when the query reads a
  metric of a fact the attribute can't filter (a saved bank of 285 questions: 35 warnings before, 1 after, the
  right one).
- **A proposed parent is tested before it is proposed** (a multi-fact model, live 2026-12-09 to 15). Being on the
  same table doesn't make an attribute a parent of its key: with several values per key, a one_to_many
  relationship makes the filter "work" and return every row of any key that has the value. More values than the
  child rules it out with no query; else probe asks the most parent values one child has (one query per child).
  The filter itself is then tried on each fact the export names: one that applies raises nothing (a country on a
  table joined one row per key filtered correctly with no declared relationship, live 2026-12-16). What has no
  possible parent is one low finding, `J-partial-filters` (`covers` lists the J-filter ids): the fact is stored at
  another grain, so describe it. A path through a many_to_many relationship only is a note to test (it applied in
  the one case tried).
- **Time attributes can stop a date's filter** (one tenant, live 2026-12-09, three dates; not seen or ruled out
  elsewhere). A date that is a declared parent of an entity, on a table with several rows per entity, filters other
  facts through that entity. After time attributes were added to it, `WHERE <date> ...` left the other facts'
  metrics unfiltered, with no error; removing them restored it, hiding them didn't. Dates on tables with one
  row per entity kept filtering. `scope --model-export` lists such dates
  (`export_checks.dates_filtering_through_an_entity`) and `plan --scope` warns on `add_time_attributes`.
- **Conditional metrics that ignore the report's filter** (verified live 2026-11-24 and 2026-11-30 on two
  models, 7 of 7 metrics): in the export a conditional metric's condition reads `<[%Filter 1%];+>` or
  `<[%Filter 1%]>`. With `;+` a WHERE on another attribute applied; without it the metric returned its
  whole-model value under any WHERE (grouping by that attribute still split it), so ratios on it read above
  100% under a filter. Probe raises `M-conditional-report-filter` from the export and names the cause on the
  metric's "ignores a filter" warning. `create-conditional-metric` writes the `;+` (4 of 4, 2026-12-01). A
  conditional count of an attribute several fact tables hold also needs its guide (`MetricID`, `--base-metric`):
  see reference_mosaic_derived_metrics.md; `plan --scope` and the dry run require one.
- **Count metrics: which form reads right** (live 2026-12-22, the same on two tenants; `count_metric_lint`). It
  depends on where the count is defined:

  | Shape | count of a table's column (fact metric) | derived count (conditional, guided, count of a metric) |
  |---|---|---|
  | flat, grouped or not | `SUM` and `COUNT` right | `SUM` right; `COUNT` reads 1 per group |
  | in a subquery (or WITH), summed again outside | `COUNT` right; `SUM` reads the number of groups (6 for 266) | `SUM` right; `COUNT` counts groups |
  | `<agg>(CASE WHEN ... THEN metric END)` | `COUNT` right; `SUM` sums the counted column (25,472 for 30; blank for a text key) | neither: `SUM` ignores the CASE's condition, `COUNT` reads 1 |
  | beside a filter `IN (SELECT ...)` | `COUNT` right; `SUM` reads the number of values | `SUM` right |
  | LAG over a subquery | `COUNT` right; `SUM` shifts the summed column (187,934 for 266) | `SUM` right |

  So: `COUNT("<metric>")` for a count of a column, `SUM("<metric>")` with the condition in WHERE for a derived count.
  Right with either: an outer query with a CASE in it (`SUM(CASE WHEN c = 1 THEN n END)` over the subquery, and any
  `SUM(n)` beside it: the CASE keeps the two aggregations apart), `MAX` / `AVG` over a subquery's `SUM`, a subquery only filtered or joined outside, a CAST around
  the aggregate, a window function in a flat query. Averages, minimums and maximums read inside CASE, CAST or a window
  query are warned separately (`wrapped_aggregate_lint`, live 2026-11-24): read them plain in a subquery.
- **A blank numerator reads 0:** a compound `{A} / ZeroToNull({B})` returns 0, not blank, where A is blank and B isn't
  (live 2026-12-22, two tenants). That is a real 0 when A counts something the group has none of, and no answer when A
  is broken. The two can't be told apart per group; probe names the compound that reads 0 on the whole model because an
  operand is blank everywhere.
- **Date-typed metrics** can't be summed or averaged ("Unexpected parameters (date) for function sum"); probe
  reads them with MIN and MAX only, and flags a Count typed as a date.
- **A listed column the connector can't query:** an attribute whose name ends in `_` is listed as
  `<name>___<form>`, which the connector reads as `<name> (_<form>)` and can't find; `"<name>_ (<form>)"` works
  (live 2026-11-24). Scope lists such columns (`notes.unqueryable_attributes`, with the spelling to try), probe
  raises `A-unqueryable-columns`, and `check --bank` warns on the alias. Studio renames time attributes.
- **A DATE attribute compared with a quoted text fails** ("Cannot apply operator: date = varchar(10)"): write
  `DATE 'yyyy-mm-dd'` (`TIMESTAMP '...'` for a timestamp). `probe` and `join-paths` write typed literals.
- **Window functions** (verified live 2026-11-23):
  - LAG / LEAD read a missing neighbouring row as 0, not blank, so `x / LAG(x) - 1` reads -1 for the first period
    (two models). Take the shifted value in a subquery and divide by `NULLIF(<it>, 0)` in the outer query (that
    read blank for the first period), or filter the first period out there.
  - In a grouped query filtered on an attribute it doesn't select (months grouped, a day range filtered), LAG
    brought back the months the filter removed, blank; the same query without LAG returned only the filtered
    months (one model; a filter on another attribute of a second model's same lookup did not show it). Group and
    shift in a subquery, filter its rows in the outer query.
  - `NTILE(n) OVER (ORDER BY a, b)` fails: "The NTILE function only supports ordering by one metric". Order by one
    column.
  - Seen once, not reproduced: a governed rate metric summed in a subquery under `ROW_NUMBER() OVER (PARTITION BY
    ...)` failed with "IMDB Partition Logic Exception: Invalid Index"; the same query with the rate's two counts
    divided outside ran.
  - `check --bank` warns on the divide, the filtered window and NTILE (`window_shift_lint`, `ntile_lint`).

**Replies don't outlive a model change.** A replay folder's replies answer the SQL as the model was when
they were saved; after a source rebuild or a reload the same SQL can give other rows. Use a new folder each
round, or `--fresh-since <time of the change>`, which asks again for every older reply. The probe's
`--changed-since` also counts an attribute whose profile changed (its number of values or its sampled
values) as changed, so a data change it can't see in names or formulas still gets probed.

**Saved SQL is checked for the no-regroup rule.** `question-sql` and `best-answer` refuse SQL that groups
by an expression instead of a plain column, at any level (an outer query over a subquery too), and
`check --bank` warns about any already in the bank. Seen live: a vintage grouped by
`CAST(date / 100 AS INTEGER)` returned each year several times (the comparison failed on duplicate
keys), and score bands grouped by a `CASE` timed out. Group by the attribute or its time attribute.
Number keys lose their thousands separators before comparison ("2,015" = "2015"). A query that times
out is graded `timeout`, not `error`: it says the query is slow (or wrongly shaped), not that the model
answered wrong. The maturity check for summed rates leaves out weighted-average parts (a numerator
`Sum(rate * weight)` or its denominator).

## Open items

None open.

Resolved:
- *The model's description:* a `rename_describe` item with `object_type: model` and a description
  (verified live: a PATCH of the data model set it; re-certify after).
- *Derived-metric descriptions:* `rename_describe` items with `object_type: metric` (verified live: the
  full-body PUT changed only the description, and the connector showed it with no republish; the
  model still needs re-certifying, as after any edit).
- *Showing hidden forms:* `show_forms` / `build_mosaic.py show-forms` adds forms to the attribute's report
  and browse displays. Verified by comparing two exports: the forms that became visible to the connector
  were exactly those added to both display lists (set in the UI); the build already sets displays
  through the same PATCH. Running it on a form already shown changes nothing.
- *Reloading a table:* no API replaces a model's file table in place (Push Data upload sessions are for
  datasets; publish reloads from the existing source), so the reload stays manual. In Studio it is a replacement: add the
  new table (from a file or a data source), map its columns to the attributes and metrics that read the old one, delete
  the old table, whose own relationships go with it. Told only to "add the CSV as a new table", a user ended with both tables and a second attribute,
  and nothing noticed (live 2026-12-29): `relationship-diff --replaced <table>` stops on that. The phase script
  exports the model before and after it (a lookup reload or the phase-1 source rebuild) and runs
  `relationship-diff`, which stops the script when a
  relationship was lost and lists the actions that restore it, or when one changed type
  (`--stop-on-type-change`). It also lists status changes (`relationshipStatus`: Mosaic marks a relationship
  `invalid` at the next Studio publish; an export taken right after a REST write has none), model settings that can
  change answers (outer joins, serve mode, sampling) and a pair declared on several tables that lost one of them.
- *Relationships Mosaic marks invalid* are in scope.json (`export_checks.invalid_relationships`, with
  `movable_lookups`: attributes whose lookup table Strategy picks itself, and `settings`) and become one finding,
  `R-invalid-relationships`, from `probe` or `join-paths`. It proposes many_to_many, never a removal: such a
  relationship (a date or a status over a customer) still carries filters to other tables (live 2026-12-09), and
  one retyped in Studio lost the flag at the next publish.
- *Which export and scope each output used:* `lookups`, `join-paths`, `probe` and `roles` record
  `sources` (file name and a short hash); the workbook shows them, warns when outputs were made from
  different exports, and marks a lookup "out of date" when its table is no longer in the model.
- *Questions out of approved findings:* `check --findings` warns about a manual step that is a question
  for someone; `plan` counts manual steps per phase.
- *Where apply files go:* `plan --bundle-dir` (default `ignore/apply/<model-slug>/`) writes every spec
  there and copies the lookup CSVs to its `lookups/`; `apply_plan.py run` puts `plan_id.txt`, its logs, results and
  `exports/` there and works from the repo root wherever it is started. `.gitignore` backstops the old
  root paths.
- *The same action from two findings:* `plan` writes a relationship once (the step names both findings);
  the same pair with another type, or in reverse, is a plan problem. A finding fixed by another's action
  takes `covered_by: <id>` and no actions: no step, verified by its own tests or checks.
- *Saved yyyyMM filters on a column that became a date:* `references` rewrites them to
  `"<date>" = DATE 'yyyy-MM-01'` (also `<`, `>`, `BETWEEN`, `IN`) while there is no month attribute, then
  to `"<date> (month)__id" = yyyyMM` once time attributes add it (reason kind `model_change`).
- *Bundle slug:* `plan` takes it from `slug` in the assessment's `meta.json`, else the assessment folder's
  name, so the bundle and the workbook match; the model's name is the last resort.
- *Phase logs:* each script writes `phase_N.log` beside itself (`Start-Transcript`, appended per run,
  stopped however the script ends), merges python's stderr into plain text (Windows PowerShell shows each
  stderr line as a red NativeCommandError otherwise) and reads output as UTF-8. Run it with no redirection.
- *Lost relationships:* an `L-` finding is resolved only when its relationship is in the current export (it
  is raised only in the round the relationship goes missing, so its absence from later rounds proves
  nothing).
- *Dependencies:* met when the dependency's actions reached the model (`applied_phases` covers their
  phases), whatever its status.
- *Type-change probes:* an attribute whose only change is its type and whose profile kept every value
  (same count, same range read as digits) is listed under `type_checks`, not probed value by value.
- *Script output on Windows PowerShell 5.1:* `[Console]::OutputEncoding` and `PYTHONIOENCODING` in the
  script did not stop stderr showing as a red NativeCommandError, nor "\u2713" and "à" in the log (UTF-16).
  The scripts now set `MOSAIC_PLAIN_OUTPUT=1`: the python commands merge stderr into stdout and write ASCII
  (`skills/strategy-platform/scripts/plain_output.py`).
- *A `"` inside an argument on Windows PowerShell 5.1 (seen live 2026-11-17):* PowerShell passed it to the
  native command line unescaped, so python split a description at the quote (`unrecognized arguments`). Its
  quoting also drops an empty argument and lets a trailing backslash escape the quote it adds. A phase script
  now passes such a step's arguments in a JSON file (`build_mosaic.py --argv-file <file>`, the
  whole argument list, nothing else on the line), so no text crosses PowerShell's quoting. Verified live on
  Windows PowerShell 5.1 (2026-11-17): a description holding `"`, an apostrophe, `%`, an em dash, a non-ASCII
  letter and backslashes arrived intact through the file, and the same quote passed inline failed as before.
- *Date tests inside CASE:* Mosaic refuses the month time attribute in a CASE that also reads another
  attribute ("Derived Attribute defined on multiple attributes including ... Smart attribute is not
  supported"); the DATE test works there, so `references` keeps it.
- *Blank dates:* time attributes read a blank date as 1899 (year 1899, month 1899-12); probe warns when a
  time attribute starts far before its date.
- *Blank groups read as 0 (verified 2026-11-18):* a constant times a blank operand evaluates as 0, so
  `100 * [ratio]` reads 0 where the ratio is blank. `probe` keeps each metric's grouped values (`groups`,
  by `--period` and by the partner, up to 60 each), reads the operands of a probed derived metric (`{Name}`
  in its formula) when the probe list left them out, and warns when the metric reads 0 in a group where
  every operand is blank. `--previous <last round's probes.json>` also warns when a group went from blank
  to 0 or back (an older probes.json has no `groups`: nothing to compare).
- *Types with parentheses (seen 2026-11-18):* get_semantics shows `timestamp(0)` and `decimal(18,2)`; an
  entry with such a type used to be dropped from scope.json (every time attribute's `__start`). The scope
  keeps the base type in `type` (`timestamp`) and the full one in `type_full`. A time attribute's `__start`
  is kept but not profiled, and probe skips it (its `__id` is probed).
- *Metric-only verify rounds:* when the applied phases (`--findings`, `--phases`) hold only derived-metric
  actions, publish/certify and description-only `rename_describe`, `scope --reuse-profiles
  <scope_round<N-1>.json>` keeps last round's profiles for attributes with the same name and type, and
  `join-paths --phases` carries the previous join_paths.json forward (`carried`) when no attribute it would
  test is new (`--always` re-runs); with none to carry it runs nothing and says so (`not_run`). Pass `--plan
  <the applied change_plan.json>` to both: its steps say what ran, where the findings also list declined ones,
  other rounds and renames the plan moved to another phase. A data reload between rounds isn't seen in such a
  round.
- *Renamed time attributes (seen 2026-11-18):* `month__id` with a timestamp `month__start` beside it is a
  Studio time attribute, not a date stored as a number, whatever its description says ("coded yyyyMM").
  It belongs to the date its description names, or to the model's only date. Maturity and the
  time-attribute suggestion read it that way.
- *A filter on a compound metric is wrong* (verified live 2026-11-20 on two tenants, a ratio blank in 37 of 38
  months): `WHERE r < 0.5` over a subquery's compound-metric column kept all 37 blank rows, `AND r IS NOT
  NULL` too, and `HAVING` alike; `> x` drops them. The filter is pushed down and evaluated with a blank read as
  0. Right: CASE buckets in the SELECT, or `ORDER BY ... LIMIT n` in the subquery (it stops the push-down; then
  `<` and `>` both read right). A conditional metric filtered the same way was right. `check --bank` warns
  (`compound_filter_lint`, compound metrics from scope.json formulas). Also seen (2026-11-20, not reproduced
  here): the same filter on a ratio of two conditional metrics failed with MOSAIC_INTERNAL "Binder Error:
  Referenced column ... not found in FROM clause" (the pushed SQL held `TRY_CAST(SUM(..)) / TRY_CAST(SUM(..))`);
  the CASE-bucket shape avoids it too.
- *An outer aggregate over a subquery that groups attributes alone misreads* (verified live 2026-11-21, both
  tenants): `SELECT COUNT(*) FROM (SELECT a FROM m GROUP BY 1) t` read 1 on one tenant and the fact's row count
  on the other (the attribute had 10 and 5 values); `COUNT(v)` in the same query was right on one and not the
  other. With `ORDER BY 1 LIMIT n` in the subquery both read right when the column is read as it is, as did a subquery with a metric in it
  (`... HAVING COUNT(<anchor>) > 0`, the probe's entity count) and `COUNT(DISTINCT a)` for an
  attribute one table holds (a key several tables hold counts one of them: "Keys several tables hold"). `check --bank` warns (`attribute_subquery_lint`). `probe` relies on the
  barrier: each attribute check is one row (groups, values with rows, rows kept) and the values are listed only
  when the counts show listed values without fact rows (item 32; same results as the stored lists on the
  other tenant's test model: 10 listed / 6 with rows / all rows kept, filtered and partner shapes too). Not yet
  seen on a model that loses rows: `probe --cross-check [N]` also asks the full lists of a sample (default 8:
  the attributes the one-row checks flag, lost rows or lookup-only values, first; then clean ones in probe
  order) and records agreement and the sample under `cross_check`. Run it at full depth until a run
  agrees, ideally on an attribute with lost rows.
- *An attribute computed on, with no metric beside it, is read from one table* (live 2026-12-17). `SELECT
  CAST(a AS VARCHAR) ... GROUP BY 1` (also DISTINCT, UPPER, `||`, and inside a subquery with ORDER BY ... LIMIT) listed
  347 of a date's 365 values and 972 of 1,495 keys on the GA tenant, with no error: the values of one table, as
  `COUNT(DISTINCT a)` does. The bare column and `CASE WHEN a IS NOT NULL THEN CAST(a AS VARCHAR) END` list all of them.
  On the beta tenant the CAST listed all, but counting over it failed for a time attribute's form ("Table with name
  ... does not exist"); the CASE worked there too. `attribute_text()` writes that CASE for every list the engine asks
  (scope's sample values, probe's lookup-only values). Before, probe could not see lookup-only values on the GA tenant.
- *Long lists stay out of the replies.* Probe names values without fact rows only for an attribute with at most
  `LISTED_VALUES_MAX` values; past that it gives the count (an entity key had 110,289, 2026-12-17). A fact's own period
  with more than `PERIOD_GROUPS_MAX` values isn't grouped by. Ask the beta tenant for a few queries at a time: 22 at once
  timed out on half, and each answered alone.
- *The connector lags a publish* (seen 2026-11-20): right after a publish or certify, a column get_semantics
  lists (new time attributes' `<date> (month)__id`, then `month__id`) failed with MOSAIC_SQL_COLUMN_NOT_FOUND
  for about a minute, then worked as a bare column, in WHERE and in GROUP BY. Re-ask such a query once after a
  minute before calling the name broken.
- *All-blank rows in grading:* a row whose measures are all blank says "no value here": `grade` leaves such
  rows out of the pairing on both sides and reports them under `blank_only_rows`. A blank where the reference
  has a value still fails.
- *Output aliases in `references`:* a name right after `AS` is the query's own label: never rewritten or
  flagged; when a query names an output alias like a removed metric, its bare uses are the alias. Questions
  whose own SQL was rewritten are listed under `carried`: they can't test that rename.
- *Distinct counts in the probe's filter check:* a count of an attribute's values is judged against how many
  of those values the filter keeps (one query, only when the warning would fire), not the share of fact rows.
- *Result columns in grading:* `grade` matches a key or measure named `<attribute>__<form>` to the
  connector's `<attribute> (<form>)` header (and ignores case, quotes and spacing). A key or measure a result
  doesn't have is an error that names the result's columns, not a blank key. "Duplicate keys" blames grouping
  by an expression only when that side's SQL does; otherwise it says the key doesn't identify one row.
  `check --bank` warns when the question SQL, best answer or expected SQL outputs no column named in `key` /
  `measures` (`output_columns`: aliases, else bare column names; `SELECT *` is not checked).
- *Snapshot period or event date:* `scope` records `period` for the guessed period attribute: distinct
  periods per entity on the fact (rows read through the anchor). At least 90% of entities with one period is
  an `event` date (an order, start or shipment date), at least 1.5 periods per entity on average a `snapshot`,
  else `mixed`; no entity or anchor is `unknown`. Without a row id on the fact, an average of 1.5 isn't enough: a
  snapshot has one row per entity and period, so more rows than that (`rows_per_entity_and_period`, 1.12 for a table
  of course completions) reads `mixed`: events, or a snapshot at a finer grain, and no latest-period flag is offered. Verified live 2026-11-19 on one model holding both: the
  reporting period averaged 33 periods per entity (none with one), a first-payment date 1 (all but 5 of 478k
  entities). `lookups` offers no latest-period lookup for an event date, and `probe` filters an event date
  on its busiest period. A metric-only verify round reuses the previous round's `period`.
- *Periods after the run date:* a period after the scope's `generated` date (a plan, forecast or scheduled
  date) is never "latest": `scope` lists them under `period.after_run_date`, the period lookup flags the
  latest one not after the run date (`latest_note` says so), and `probe` filters on that one. A data set
  whose as-of date is earlier than the run date can still hold planned periods between the two; the engine
  can't see an as-of date it isn't given.
- *Anchor ties:* when several raw fact metrics are filled on equally many rows, `scope` prefers one not
  described as empty, unused or deprecated, then the first holding a non-zero value (one `MAX(ABS(...))`
  query, only on a tie), and records why under `anchor.tie_break`. An all-zero column counts rows but reads
  nothing, and a reload that leaves it NULL would break every count built on it.
- *Summed rates:* the maturity check's word list no longer has "term" (a horizon in "long term spend", not a
  rate); a term stored on every row is still caught by "months" in its name or by the `roles` data check.
- *Probe list after new attributes:* forms of a probed attribute, time attributes other than (year), and
  numeric attributes with more than 50 values are listed under `not_probed` (`--probe-all-changed`).
- *Previewing a phase without the tenant:* `set-column-types`, `wire-relationships` and `rename-describe`
  take `--from-export <export.json>`: a dry run answered from the file, any write refused.

## Question levels

| Level | What it asks | Typical SQL | Default share |
|---|---|---|---|
| 1 | One governed metric: a total, or by one attribute | one metric, ≤1 `GROUP BY` | 20% |
| 2 | Two attributes, a filter, or a time split | metric + filter / two dims / `year(date)` | 25% |
| 3 | Ratios, shares, top-N, comparison inside one query | ratio metrics, `ORDER BY … LIMIT`, `CASE` in `GROUP BY` | 25% |
| 4 | Snapshot semantics: latest period, "ever in state", once-per-entity amounts, weighted averages | point-in-time metrics + latest-period filter, cohort by start period | 20% |
| 5 | Multi-step: prior-period denominators, transitions between states, cohorts over time, cross-entity comparisons | CTEs or self-joins over periods | 10% |

Write questions in the user's business language. Spread them over the use cases (weighted by
priority, at least one each) and business areas found in the domain research, and include some the
model probably cannot answer.

## Grading rubric (per question)

- **Verdict:** `pass` (matches the expected value within tolerance), `fail`, `error` (query
  failed), `empty` (no rows on either side), `ungraded` (no expected value). The connector shows a governed
  metric rounded to 3 decimals: when one side shows 1-3 decimals and the other more, they match within half
  the 3rd decimal (0.0005), whatever the relative tolerance (`within_display_rounding`; 68.473 vs
  68.4732590 match). Whole numbers are not loosened.
- **Expected-value strength:** `reference` (trusted source) > `recomputed` (independent extract) >
  `same_model` (raw columns of the same model — consistency only).
- **Answer path:** `governed_metric` (a metric answers it directly), `simple_sql` (metrics plus
  ordinary filters / grouping), `expert_sql` (needs CTEs, window logic, or knowledge the model does
  not expose), `not_answerable` (data or metric missing). Record the path expected when writing the
  question and the path actually needed after running it.
- **Discoverability:** `clear` (name and description lead to the right metric), `ambiguous` (two
  plausible metrics), `misleading` (the obvious choice gives a wrong answer).
- **Performance:** seconds per query; note time-outs.
- **Best answer:** an expert answer to every question, written during the assessment as SQL over the
  model's own columns (`question.best_answer`: sql or `not_answerable`, rationale, round), with whatever
  it takes to be right: once per entity, the latest period, sentinels excluded, distinct counts. It runs
  every round, including for questions the governed path can't answer. Ranking of what a question is
  graded against: an outside reference (`inline`, `reference_file`) > the best answer > a plain
  same-model check. Where an outside reference exists, the best answer is checked against it too
  (`best_vs_reference`). Set it with `assess_model.py best-answer --reason-kind initial`; change it only as
  an override with a recorded reason (`decision`: the user decided a definition; `definition`: the
  assessor chose one, for the user to confirm; `data_change`: the source changed; `sql_error`: the
  earlier SQL was wrong). The history keeps every version, and SQL identical to
  the question's own is refused. Grading flags `best_answer_moved` (same SQL, new result: the data or
  model changed under it), `best_answer_overridden`, and `suspicious_agreement` (the best answer moved
  and the question now passes: check that both didn't change for the same wrong reason). A best answer
  from the same model is the assessor's definition, not proof: prefer an outside reference when one exists.
- **Question SQL versions:** when a phase adds the object that answers a question (or its SQL was wrong,
  or a type change altered the values it filters on), rewrite it with `assess_model.py question-sql
  --reason-kind new_object|sql_error|type_change|decision --reason ...`; the earlier SQL and path stay in
  `sql_history`. Grading against the previous round reports `answerability`: questions that could not
  run before and now do (`newly_runnable`), paths that got simpler (`simpler_path`, e.g. expert SQL →
  governed metric) and the count answered by governed metrics before and after. Answerability gained is
  a better progress signal than the pass rate alone. `--key`, `--measures` and `--metrics` change the question's
  columns with its SQL; without `--metrics` the list becomes the model's metrics the new SQL reads.
- **Adding and rewording questions:** `question-add --from new.json --reason ...` appends questions (the next free id
  when one has none, the round and reason under `added`) and refuses all of them when one is wrong or already asked.
  `question-edit --id Q1 --text ...`, or `--edits edits.json` for several or for other fields (level, key, expected
  value...), with `--reason-kind wording|as_of|definition|decision|error` and a reason, keeps the earlier values in
  `question_history` and lists the SQL and best answers written for the old wording under `review`. In `grade
  --previous`, a verdict that moved with its question carries `edited`, so it isn't read as the model's doing.
- **Tests-only rounds:** `run --only Q1,Q2 --out results.json`, then `grade --results results.json --carry
  <last round's results.json>` (repeatable, newest first). Carried answers keep their verdict and say where they come
  from (`carried_from`), but count in no cost, change or regression of this round, and say nothing about a model that
  changed since; one whose SQL changed isn't carried (`not_run`). `summary.run` says what was run.
- **The answer path comes from the SQL** (`sql_path`): `governed_metric` reads the model's metrics as they are, grouped or
  not; a filter, CASE, arithmetic or row count makes it `simple_sql`; a subquery, CTE, join or window `expert_sql`.
  `question-sql` sets it when `--path` isn't given, `grade` adds it per question (`sql_path`) and counts coverage and
  answerability from it, `check --bank --scope` lists the labels that differ, and `question-edit --paths-from-sql` corrects
  them. On one bank 120 of 285 labels differed, which hid that new metrics took governed answers from 119 to 145 of 268.
- **What governed metrics cost and give:** `summary.coverage` holds the share of answerable questions a governed metric
  answers and the size of the model's description (every analyst session reads it), with the previous round's; with
  `grade --scope`, also how many of the model's metrics the questions read, those only other metrics use, and the
  unused ones.
- **Probes** (`assess_model.py probe`): automatic checks that compare query shapes, because the common
  defects only show in some (two live rounds on one model: a probe that tested each object alone and
  unfiltered, or filtered on the period value, or read metrics through CAST, missed the defects).
  Shapes: alone; filtered with the filter analysts use — a latest-period flag (two values, "latest" or
  "current" in its name) when the model has one, else the latest period, or `--filter "<attr>=<value>"` (with several
  facts, a fact the filter doesn't reach is filtered on its own period);
  grouped with a partner attribute (3-30 values, `--split`). Attributes: fact rows kept in each shape
  against the matching anchor count (a lookup missing a key drops rows once a filter or second attribute
  joins); values an attribute-only query lists that have no fact rows, named; a numeric attribute read
  from its lookup (COUNT over it far below the fact rows). Metrics, every kind, read plain: the CAST form
  differs from the plain one (an expression bypasses the metric's own aggregation); the filtered total
  differs from the filter's row in the grouped query; the filtered total equals the unfiltered one
  though the filter drops most **entities** (entity-level values can't change when every entity is kept,
  so rows are the wrong measure); the same value in every group of the period, and of the partner under
  the filter; summed metrics whose period groups don't add up; one period only without "latest" in the
  name or description; a raw metric reading a different table from the anchor's (a lookup or mapping
  table, unless it is another fact). Gaps: periods with no fact rows inside a partner value's range.
  The assessment probes every attribute with at most 200 values and every metric; verify-changes
  probes what the phase touched (`--changed-since <previous scope> --findings findings.json --phases N`).
  A warning is evidence, not a verdict.
- **Cost** per question and round: queries, SQL characters sent, reply characters received and an
  estimated token count (characters / 4), for the governed answer and the best answer separately,
  totalled per level in the summary. It covers connector I/O only: a chat can't see its own token counts,
  so Claude's reasoning is not included. A falling cost to reach the right answer is a maturity signal.
  `run` also measures the model description (the `get_semantics` reply, which every analyst session
  reads first) as `summary.cost.model_description`: it grows with each metric and description, so a
  round can make answers cheaper and every session's start dearer. In replay mode, `run` asks for the
  `get_semantics` reply too (`semantics.txt`).
- **Baseline** (ungraded questions only): a reviewed answer frozen with `assess_model.py baseline`
  (`question.baseline`: rows, round, note). Grading marks the question `same` or `changed` against it and
  lists `baseline_changes`; the verdict stays `ungraded`. A baseline says what the model answered when
  someone checked it, not that it was right, so a change is reviewed (an intended fix or a regression),
  never counted as a fail, and baselines never count as passes. Freeze only answers reviewed and judged
  right; refresh a baseline after a finding changes it on purpose. Prefer a real expected value whenever
  an outside reference exists.

Headline score: verdicts by level, and answer paths overall. A model is in good shape when level 1-3
questions pass through governed metrics and level 4 questions pass through governed metrics or
simple SQL.

## Defect checklist

Walk this list during step 5 even when questions passed. Details and fixes in the linked notes.

**Wrong numbers**
- Snapshot facts summed over time: balances or statuses repeated each period and added across
  periods or across repeated post-exit rows (`reference_mosaic_fact_metric_aggregation.md`).
- Once-per-entity values (amounts recorded on every snapshot row) summed per row instead of per entity
  (`reference_mosaic_derived_metrics.md` §0d rule 1).
- A filtered metric over a fact metric with a level rule: the rule is dropped (§0d rule 4).
- Distinct counts of an attribute ignoring a period level rule (§0d rule 3).
- "Latest period" resolving per group, not overall (§0d rule 9) — compare a status metric grouped
  without a period against the same metric filtered to the latest period.
- Nested level metrics that ignore filters (§0d rule 5).
- Ratios at total grain computed as ratio of totals when the business means average of ratios (or
  the reverse) — check the definition in the domain notes.

**Missing or dropped rows**
- Compound metrics whose groups vanish when an operand is blank (`formulaJoinType`, §0d rule 7).
- Groups with no rows for any metric on the query drop out — needs a base count metric on the query.

**Types, lookups, attributes**
- Formula attributes stored as dates (year, month counts) — fix the form `dataType`.
- Codes with no description lookup; descriptions that don't match the provider's dictionary.
- Period attributes with no lookup table or no latest-period flag.
- Attributes on a lookup table with no parent-child relationship down to the fact's key: their filters are
  ignored (`scope --model-export` lists them; no query needed). Conditional metrics whose condition doesn't
  apply the report's filter (no `;+` in the export).
- Attributes keyed on the wrong table; isolated attributes (`build_mosaic.py validate-topology`).
- Columns in the wrong role (`assess_model.py roles`): codes, flags and small counts read only as
  measures (users can't group or filter by them; summing a code means nothing), entity characteristics
  summed across a snapshot's rows (only a Sum fact metric on a fact table, with each metric's own rows per
  entity: an average, or a metric on a table that describes the entity, already reads it once; corrected
  2026-11-30 after two averages on an entity table were flagged), continuous values held only as attributes. A column can need both
  roles. Fix roles in phase 3, before metrics are built on them; add a question that groups by each
  confirmed column, so the fix is tested.

**Coverage and discoverability**
- Common questions that need expert SQL where a governed metric could exist.
- Metrics with no description, or descriptions that don't say the grain, the period rule or the
  correct filter.
- Helper metrics that look like answers (name them as helpers in the description).
- Raw versions of metrics left visible next to the correct ones without a warning.

**Change side effects** (`feedback_mosaic_gotchas.md` "Model edits with silent side effects")
- Replacing or removing an attribute deletes the derived metrics that filter on it.
- Edits drop certification; MCP cannot see the model until it is re-certified.
- Lookup-table auto-detection may keep the fact table as the lookup.

**Query patterns that change answers** (`reference_mcp_tools.md`): `COUNT(DISTINCT CASE …)` next to
metrics, filters inside subqueries, `COUNT(*)`. If analysts will write these, the model needs a
governed metric so they don't have to.

## Change phases

Apply approved findings in this order; within a phase, follow `depends_on`.

| Phase | Name | Typical categories | After the phase |
|---|---|---|---|
| 1 | Source data and tables | `source_data`, new mapping or lookup tables | republish, re-certify |
| 2 | Types and lookups | `data_type`, `lookup` | republish, re-certify |
| 3 | Attributes and relationships | `attribute`, `relationship` | republish, re-certify |
| 4 | Fixes to existing objects | `metric_defect` | re-certify |
| 5 | New objects | `missing_metric` | re-certify |
| 6 | Names, descriptions, formats | `description`, `format`, `discoverability` | re-certify |
| 7 | Publish, certify, permissions | `governance`, `performance` | — |

Before every phase: a backup copy of the model; before phase 3, list the derived metrics that
filter on any attribute being removed or replaced. After every phase: the phase's unit tests, then
the whole bank as regression.

**Answers are enforced per phase.** A finding still `proposed` blocks the phases of its actions, or its
own phase when it has none, wherever it came from (assessment, verification, a check): `plan` gives the
phase `blocked_by` and no script is generated for it until the finding is answered. `plan_id` marks a
plan; scripts made from an older plan refuse to run. It hashes what the scripts run (every phase's steps,
blocks included, the spec files and lookup copies), not every finding field: a change that alters no step
(a decision note, findings marked verified while other phases still run the same steps) keeps it; `plan`
says whether it changed and why (`plan_id_note`). The plan also records `engine_commit` (outside the id),
and every phase script stops before any step when its clone doesn't contain that commit
(`git merge-base --is-ancestor`), telling the user to `git pull` with no remote name (seen 2026-11-18: a clone
two commits behind refused what the plan needed; its remote was `fork`, not `origin`).

**Test outcomes every round, not edits.** Tables and attributes change in too many ways to predict, so
each round (assessment and every verification) tests two outcomes:
- *Names:* `references` compares this round's connector names with the last round's. A form added can
  rename `attr` to `attr__id`; a renamed object keeps its export id. Saved SQL (question, best answer,
  expected) is rewritten where exactly one name replaces the old one (reason kind `model_change`);
  anything else is a finding that needs an answer. A best answer that moves after such a rewrite needs
  the user's confirmation.
- *Join paths:* `join-paths` groups `COUNT(<anchor>)` by each attribute, per fact table. With no join
  path Mosaic cross-joins: every group equals the total, and metrics filtering on the attribute filter
  nothing. Grouping alone misses a filter that is ignored when the attribute isn't selected (seen live:
  a flag filter returning a count unrelated to its group), so each attribute is also filtered on its
  smallest value and the count compared with that value's group. Every attribute is tested, by its key
  form when it has several forms. When scope took reach from the export, only the filter tests are asked, not
  every join (`reach_from_export`). One mapped directly to a fact table can't cross-join it, but its filter
  is still tested. Verified live: a filter is dropped when the attribute has no parent-child
  relationship to the attribute its table joins the fact through (grouping still works through the
  shared column). Numbers come back with thousands separators ("201,812"), so filter values lose them.
  With the export, an ignored-filter finding proposes the missing relationship (the attribute → its table's
  row key that the fact maps, through that table), and with scope's export checks the filter test runs for
  the attributes the export predicts ignored plus a sample of the others (`--filter-sample`, default 8 per
  fact; an attribute on the fact's own table outside the sample isn't asked); `--estimate` prints the query
  count first; a lost relationship is proposed back
  with its table. Findings from checks carry `checks` instead of tests: the next run lists them under
  `earlier_findings.resolved` (verified) or `still_present` (failed), and `add-findings` updates an
  unanswered one's proposal but never an answered one. While replies are missing, neither join-paths nor probe
  lists earlier findings (one not raised yet would read as resolved), and join_paths.json says `incomplete`. A filter
  finding is resolved only when this run applied its filter on the facts it was raised for; join-paths tests the filters
  of all findings not declined whatever `--filter-sample` says, and lists the rest under `not_checked`. A raw fact
  metric names a table before its column; `Sum({Other Metric})` is derived and never an anchor. Exports
  keep fact-metric expressions under `fact` and relationships under `hierarchy.relationships`. With the export it also checks which tables each attribute reaches and compares the declared
  relationships with the last round (lost ones are findings). In a model with several fact tables an
  attribute can join one and not another, so each fact table is tested. Single-value attributes can't
  be tested.

## File formats (JSON)

`assess_model.py check` validates all of these.

**domain_notes.json**
```json
{"version": 1, "domain": "<industry / process>",
 "claims": [{"id": "D1", "claim": "<definition or convention>",
             "sources": [{"title": "<document>", "type": "user_document | provider | regulator | standard | industry | other",
                          "url": "<link, when public>", "location": "<section or page>"}],
             "applies_to": ["<attribute or metric>"],
             "verified_against_data": "yes | no | contradicted | not_applicable",
             "check": "<query or note>"}],
 "use_cases": [{"id": "U1", "description": "<decision or report the model must support>",
                "audience": "<who>", "priority": "high | medium | low",
                "source": "<user document and section, user statement, or claim id>"}],
 "assumptions": ["<unsourced belief, stated as such>"]}
```
Source order: user-supplied documents (the organization's own definitions and use cases) →
provider dictionary → regulator / standard → industry reference. A claim from a user document needs
a title and a location, not a URL; keep the documents themselves out of the repo.

**question_bank.json**
```json
{"version": 1, "project": "<project>", "model": "<model>",
 "target_mix": {"1": 20, "2": 25, "3": 25, "4": 20, "5": 10},
 "questions": [{"id": "Q001", "level": 1, "area": "<business area>",
                "question": "<plain-language question>",
                "sql": "SELECT … FROM {{MODEL}} … LIMIT 100",
                "expected_path": "governed_metric | simple_sql | expert_sql | not_answerable",
                "metrics": ["<metric names used>"], "key": ["<result columns that identify a row>"],
                "measures": ["<numeric result columns to compare>"],
                "expected": {"source": "inline | reference_file | same_model_sql | none",
                             "strength": "reference | recomputed | same_model",
                             "rows": [], "file": "<path>", "sql": "<same-model SQL>",
                             "tolerance": 1e-6},
                "use_case": "U1", "domain_claims": ["D1"]}]}
```
Written by the commands: `added`, `question_history`, `sql_history`, `best_answer.history`.
Result column names in `key` / `measures` must match the SQL aliases.
`check --bank` warns when a level's share is off `target_mix` by more than 5 points, or by more than one
question's share in a bank under 20 questions (a quick assessment can't round closer).

**results.json** (written by `run`): per question `id`, `sql`, `ok`, `error`, `columns`, `rows`,
`row_count`, `seconds`.

**graded.json** (written by `grade`): per question `id`, `level`, `use_case`, `verdict`, `comparison`
(the validator's result), plus a `summary` by level, expected path, expected-value strength and use case. Add `path_needed`,
`discoverability` and `notes` during review.

**findings.json**
```json
{"version": 1, "model": "<model>",
 "findings": [{"id": "F001", "title": "<short>", "category": "metric_defect",
               "phase": 4, "impact": "high | medium | low", "effort": "small | medium | large",
               "evidence": {"questions": ["Q012"], "observed": "<…>", "expected": "<…>"},
               "recommendation": "<what to change and why>",
               "actions": [{"kind": "create_conditional_metric", "args": {…}}],
               "risks": ["<side effects>"], "depends_on": [], "republish": false,
               "tests": ["Q012"],
               "status": "proposed | approved | modified | declined | applied | verified | failed",
               "applied_phases": [4], "decision_note": ""}]}
```
`applied_phases` lists the phases of a finding that reached the model. A finding can span phases (a
metric in phase 4, its description in phase 6): once it is `applied` or `verified`, `plan` still plans its
actions in phases not listed, so verifying the first part never drops the rest. Without the field, `plan`
warns when an applied or verified finding spans phases.
`phase` defaults from `category` (table above). Action kinds `plan` turns into commands:
`create_conditional_metric`, `create_compound_metric`, `create_level_metric`,
`create_weighted_average`, `delete_derived_metric`, `patch_model_object`, `patch_fact_metrics`, `publish`,
`certify`, `change_column_type`, `source_change` and `wire_relationships` (below), `add_lookup_table` (manual
steps: add the CSV, map it to the existing attribute, give its key column the attribute's type, create
`new_attributes` as attributes of their own and `new_forms` as forms, load the file with the table's
import settings, check the lookup; `plan` refuses a `source` column and a failed `check-lookup`); anything else is `manual` with `steps`. Lookup suggestions say which columns are forms
(descriptions) and which are attributes (flags, calendar parents); `plan` warns when a description, name or
label column is listed as an attribute that no metric filters on.

- **Fix it in the model first; change the source last.** Before proposing a `source_change`, check
  whether the model can make the fix itself: a column type or date format is `change_column_type`.
  Only a change the model cannot express (new data, values that must be rewritten) needs the source
  changed and reloaded.
- **Where a new column comes from, in order of preference:**
  1. **A lookup table** for anything that depends on one attribute's value: descriptions, groups and
     flags of a code (`code_lookup`), the latest-period flag (`period_lookup`). A lookup is fast at run
     time, and it can be replaced later without deleting the metrics built on it. Calendar parents of a
     date are **time attributes** (`add_time_attributes`, after `change_column_type` for a number stored
     as a date); lookups for them (`lookups --calendar-lookups`) only when the column can't be converted.
  2. **A derived metric** for any calculation over measures. Create these freely.
  3. **A derived (formula) attribute** (`create_formula_attribute`) only when the user asks for one:
     it costs at run time, and a derived metric that filters on it or counts it is deleted if the
     attribute is ever replaced. `plan` refuses one without `args.requested_by_user: true`, and warns
     when a derived metric in the plan is built on one.
  4. **A source change** when none of these can produce it, for example a row-level state that depends
     on a blank (a blank key matches no lookup row).
- **Change the type first, test, then decide on the source.** A column read with the wrong type often
  comes back right once the type changes (leading zeros, letter codes), because the source still holds the
  original text. `plan` reports a column that has both a `change_column_type` and a `source_change`: keep
  the type change, add a test of the values, and plan the source change only if that test fails.
- **An empty column is a finding, not something to fill.** Don't write values calculated from other
  columns into a provider field. Give it the right type so it is ready for full data, say in its
  description that it is empty in this data, and compute anything derived (a running total) in a metric.

- **Anything a metric filters on must be an attribute.** An embedded filter targets an attribute, not a
  form, so lookup columns such as a latest-period flag or an active flag go under `new_attributes`.
  `plan` rejects a conditional metric that filters on a column the plan adds under `new_forms`.
- **`change_column_type`** (`column`, `type`: text | integer | bigint | double | date | timestamp,
  `date_format` for dates, e.g. `yyyyMM`, optional `table`) changes a column's type inside the model, with
  no reload: `build_mosaic.py set-column-types` sets the type in the table and its pipeline, then lines up
  the attribute forms and fact metrics that read it. Use it for codes stored as numbers (lost leading
  zeros, lost letter codes), numbers stored as text, and integer dates. `plan` merges every
  `change_column_type` into **one** command per table at the start of phase 2; the data changes at that
  phase's republish, so give each finding a test of the values afterwards. `column` may be the attribute or
  fact metric name the connector shows: the command resolves it to the column it reads. Leave `table` out
  on a one-table model. Lookup and mapping tables already joined through the same attribute take the same
  type in the same command, so their joins keep working. After the type phase, questions that compare the
  column with numbers (`= 1`, `/ 100`) need text or date comparisons. Every command that takes an
  attribute name also accepts the connector's form names, `<attribute>__<form>` and `<attribute> (<form>)`.
- **`source_change`** (`table`, `column`, `change`) is a change the model cannot make: a new column from
  outside the model, sentinels to NULL, values rewritten (padding codes that the source stores without
  their zeros). `plan` gathers every `source_change` into **one** rebuild step at the start of phase 1,
  followed by one republish and re-certify. Each reload costs a re-map of attributes and fact metrics, so
  never plan several. `plan` reports a `source_change` whose text describes a type change.
- **`add_column_attribute`** (`name`, `column`: the column or the fact metric or attribute that reads it,
  `description`, `display_format`, `data_type`, `table`): an attribute that reads one existing column
  as-is, so a column read as a fact metric can also be grouped and filtered on. Not a calculation, so no
  `requested_by_user`; the fact metric stays. Phase 3 (category `attribute`), republish afterwards.
  The name must differ from every metric's (the command refuses a clash: the connector would show two
  columns with one name). `plan` refuses placeholders left from `roles.json` (`<...>`). Not yet run
  live: the body is the formula attribute's, verified, with a single column token.
- **`add_column_fact_metric`** (`name`, `column`: the column or the attribute or fact metric that reads it,
  `function` sum | avg | max | min | count, `format`, `description`, `table`): the reverse, a fact metric
  that reads one existing column as-is, so a number held only as an attribute (a duration, a price) can be
  added up, averaged or maxed. The attribute stays. **Always phase 3**, one step per action, whatever the
  finding's phase (a note in the finding's own phase): the republish after phase 3 comes before the
  derived metrics of phases 4-5 built on it. The name must differ from every attribute's and derived
  metric's; the command treats a fact metric of that name reading the same column with the same function as
  done (a rerun is harmless). Without `table`, the largest table that has the column is used; a column only
  on a lookup table is aggregated once per lookup row, and the dry run says so. Verified live (18 Nov, an
  in-memory model, a column an attribute already read): after the REST publish alone, with no Studio publish,
  the metric read right through the connector, so it adds no "publish from Studio" step. A column only on a
  lookup table is not yet run live. A derived metric that reads a fact metric the plan adds this way must be
  in phase 4 or later, so it's created after phase 3's republish: `check --findings` and `plan` refuse a
  finding in phases 1-3 that does this and say to set its `"phase": 4` (seen 2026-11-18).
- **Spec files held back:** a spec file (`specs/*.json`) that only blocked phases read is listed under
  `files_held` in the plan and isn't written into the bundle until those phases are answered.
- **`references` and approved renames:** with `--findings`, the `rename_describe` renames of findings that
  are approved, modified or applied count as replacements (no export needed), so the bank SQL is rewritten
  and no N- finding is raised for them. A rename meant to steer a question to another metric still needs the
  question's SQL rewritten by hand.
- **`rename_describe` and time attributes:** Studio's time attributes (`month__id`, `<date> (month)__id`) are
  `smartAttributes` of their date attribute, not top-level attributes. `rename-describe` finds them by name,
  form name or objectId and sets the description with `PATCH .../attributes/<time attribute id>`
  `{"information": {"description": ...}}` (verified live 2026-11-18, probe 4 on the scratch model: read back,
  and the connector showed it on the `__id`, `__start` and `__desc` columns with no republish; re-certify).
  A rename goes the same way, `{"information": {"name": ...}}` on its own id (verified live 2026-12-01, probe 10,
  both ways on a scratch copy: the connector's columns became `<new name> (id)` / `(start)` / `(desc)` and
  grouped the same counts, no republish; re-certify). Queries on the old column names stop working, so the
  bank's SQL needs `references`. `current_name` may also be an objectId; a connector name `<name>___id` (a
  name ending in `_`) resolves too.
- **Descriptions analysts see (item 92, live 2026-12-01).** An attribute's forms can carry their own
  description, and SHOW COLUMNS shows a form's text in place of the attribute's (9 of 10 described attributes
  kept their key form's older text). `rename-describe` writes an attribute's new description to every form
  that has other text too (the forms read as tokens and sent whole; verified live: SHOW COLUMNS then showed it,
  the forms otherwise unchanged).
- **Generated descriptions (live 2026-12-01/02, cause and fix 2026-12-23).** A model enabled for AI gets a second set
  of descriptions, generated from names and sample values, and `get_semantics` shows those in place of the model's
  own; it shows no metric formulas either. SHOW COLUMNS keeps both. The generated text drops caveats, and can be
  wrong (a count read as a yes/no flag, a word in a name read as a department); a copy of the same model not enabled
  for AI passes every description through. So it is detected per model: `scope` compares the two, from
  `--model-export` or, when no metric shows a formula, from one SHOW COLUMNS (`notes.semantics_descriptions`, with
  the `rewritten` names and the counts `described_as_flag`; formulas filled from it have `formula_source:
  show_columns`). What was tried on one model of 83 objects:
  - Editing the model's description and certifying leaves the generated text as it was. Enabling for AI again
    generates new text for the edited objects only.
  - No wording survives the generator: caveat alone, caveat first, "IMPORTANT:", `key: value`, "keep this word for
    word", the generator's own style and a plain sentence were all lost.
  - A text written to the AI descriptions (`GET` / `PATCH /api/cubes/{id}/aiDescriptions`, what Studio's AI
    Description dialog sends) shows word for word at once, and stays through later AI runs, even after the model's
    description changed. So the two must be written together from then on. The endpoint is internal in the spec.
    A blank text can be written too, and stays blank (seen live 2026-12-30).
  - The model's own description (`get_models`) and the names are never rewritten.
  `rename-describe` therefore writes both and reports `ai_descriptions`; the action `write_ai_descriptions`
  (`build_mosaic.py ai-descriptions --from-model`, phase 6; `args.objects` limits it) puts the model's own texts over
  the generated ones, keeping a copy that `--restore` puts back. Before proposing it, check that the model's own
  texts are right: the generated ones come from the data, and can be right where the model's are not. An object
  created after AI was enabled is `not_listed` until it is enabled again.
- **Carriers, for when that write is refused.** A caveat (how not to read the object: only, not, excludes, or a
  function to read it with; "Use for ..." isn't one) can also have a `carrier` on its `rename_describe` item, or a
  list of them: `{"kind": "name"}` (the item's name says it), `{"kind": "metric", "metric": "<name>"}` (a metric
  that is right however it is used) or `{"kind": "show_columns_only"}` (decided: only SHOW COLUMNS readers get
  it). `"caveat": "<part of the sentence>"` limits one to a sentence. `plan` lists every caveat under `caveats` and
  refuses a carrier that names no metric; `check-descriptions` reads the descriptions and the carriers back
  (`reached`, `missing`, `show_columns_only`) and lists a caveat that get_semantics lost with no carrier under
  `needs_carrier`.
- **Planning a finding again.** A reworked finding (approved or modified, with `applied_phases`) can hold actions
  that ran and new ones for the same phase, so the phase alone can't tell them apart. Pass `plan` a `--scope`
  read after the last applied phase: a create whose object the model has is left out, as is a rename whose new
  name it has (one that frees a name runs ahead of its phase; run again, it would rename the new object). What
  the model can't tell (a manual step, a patch, a stale or missing scope) is a problem, not a guess: mark the
  action, beside `kind`, `"applied": true` if it ran or `"reapply": true` to run it.
- **No change** (`actions: []`): a finding decided as "leave the model as it is" (ignore, assume correct).
  `plan` writes a note for it, not a manual step; a phase with nothing else to run gets no republish or
  re-certify, and its script only shows the notes and exits 0. A finding with no `actions` key at all still
  becomes a manual step built from its recommendation.
- **`create_formula_attribute`** (`name`, `formula` in Strategy syntax with `[COLUMNS]`, `description`,
  `display_format` text | number | date, `data_type`, `table`, `update`, `requested_by_user`,
  `unverified_ok`): verified live for functions, columns and integers (`AddMonths([PERIOD], -1)`,
  `Year([date])` typed integer, `MonthsBetween`). String literals and decimals are unconfirmed and need
  `unverified_ok`; `plan` warns on any other function. The dry run checks the columns only: the tenant
  checks the functions when the step is applied, inside a changeset that is discarded if refused.
  Republish afterwards.
- **`wire_relationships`** (`relationships`: a list of `{parent_attribute, child_attribute,
  relationship_table, type}`, type one_to_many | many_to_many | one_to_one; `relationship_table` is
  optional: the command uses the one table both attributes read, preferring the parent's lookup table, and
  says which it chose) declares parent-child
  relationships. `plan` merges them into one `build_mosaic.py wire-relationships` command in phase 3 and ships its
  hints file as `specs/relationships.json`. It runs after the findings' own steps of that phase, so a relationship
  can use an attribute, a column or a merge made there, or replace one removed there; time attributes come last.
  `retype_from` (the type declared now) changes the type of a relationship in place.
- **`merge_attributes`** (`remove`, `into`, `accept_loss`): folds a duplicate attribute into another
  (`build_mosaic.py merge-attributes --merge`): columns and relationships move, then it is deleted. Don't plan its
  relationships again. The dry run fails, and the script offers to skip, when something can't move. `plan` refuses
  another step that still names the removed attribute, and `references --findings` rewrites the bank to the kept one.
- **What a phase meant to change.** Every phase that changes attributes, relationships or lookups (steps by hand in
  phase 3 included) exports the model before its first such step and after its last, and compares the two with
  `relationship-diff --expected specs/expected_phase_<n>.json`: planned merges, removals, additions, new types and patched
  lookups are listed as planned; any other lost relationship or attribute, changed type or moved lookup table stops the
  script before the republish. A planned change the model doesn't show (a skipped step) is a note. The script offers
  the same comparison again after the Studio publish, because a save in Studio can move lookup tables silently.
- **`rename_describe`** (`items`: `{object_type: attribute | fact_metric, current_name, new_name,
  description}`, descriptions at most 250 characters): `plan` merges every item into one
  `build_mosaic.py rename-describe` command in phase 6 and ships its spec as `specs/rename_describe.json`.
  Takes effect at once, no republish (`plan` adds none for it; re-certify stays); derived metrics take their
  description when they are created.
  Use it for every rename and description change instead of a manual step. Name the attribute, not a
  connector form name (`<attribute>__<form>`): forms share the attribute's description, so write one
  description that covers them. `plan` warns on form names and refuses a form rename or two different
  descriptions for one attribute; the command checks every item before writing and reports all problems
  at once. A description that quotes codes quotes them as stored after any type change ('01', not 1).
- **Tests are not manual steps.** A manual step that only checks a result ("Test after republish:
  ...") becomes a `verify` note, checked when the phase is verified; it doesn't stop the phase. Write
  such checks as questions in the bank, linked through the finding's `tests`.
- **One lookup checklist per phase.** `plan` gathers a phase's `add_lookup_table` actions into one
  manual step (shared instructions once, one line per table). Adding a table from a file has no verified
  API yet, so this stays manual.
- **A lookup keyed on a retyped attribute gets a retype step.** When the plan changes a column's type
  and also adds a lookup keyed on it, `plan` follows the lookup step with `set-column-types --table <the
  CSV's name> --set <key> <type>`, so the lookup's key joins the retyped column.
- **Manual steps** may be a list; `plan` joins them into one numbered paragraph.
- **Spec files travel with the plan.** `change_plan.json` has a `files` map (relative path → JSON) that
  `plan` also writes next to it: the relationship hints, and the spec of any `patch_fact_metrics` action
  given inline as `args.metrics` (with optional `args.presets`) instead of `args.spec`.
- **Once-per-entity amounts and weighted averages** on a periodic-snapshot fact (one row per entity per
  period) are `create_level_metric` and `create_weighted_average`, not hand-written formulas: summing the
  raw fact counts an entity once per period, and a plain average weights by row count. Setting a fact
  metric's aggregation to Avg leaves that row weighting in place (an entity with more periods counts
  more), so propose the per-entity average with it: `create_level_metric` with `outer: Avg`
  (`Avg(Max([M]){~+,[Entity]+}){~+}`).
- **Counts by a status that can change read one period.** On a snapshot fact an entity's status (an exit
  code, a status tier) can change between periods, so "entities that ever had status X" picks up
  stale values. Count at the latest period (latest-period flag or level rule `last`) unless the question
  really asks for "ever". Check with the data: entities with more than one value of the status.

- **Percent formats follow the stored scale.** `percent` multiplies by 100, for values stored as 0-1
  fractions; values stored in points (a ratio of 76.01, a rate of 3.875) take `percent_0_100`, or `fixed2`
  where more decimals matter. Check the column's range before choosing: a derived metric's format can't be
  changed by these commands after it is created.

`add_lookup_table` with `source_table: {datasource, namespace, table}` (a lookup the user loaded into a data
source) runs `add-source-table` instead of joining the phase's CSV checklist: `key_attribute`, optional
`key_column`, `new_attributes` (matched to columns by letters and digits); no `new_forms`
yet. With `extends_table` it takes that table's place, a step by hand like any replacement. The key's type is checked by the command, so no retype step follows.
`args` use the CLI option names without dashes (`source_metric`, `count_attribute`, `base_metric`,
`attribute`, `elements`, `and` as a list of lists, `ranges` as a list of `[attribute, between, from, to]` or
`[attribute, ge | gt | le | lt | eq, value]`, `level_rule`, `level_attribute`, `formula`,
`join`, `format`, `description`, `replace`, `kind`, `object_id`, `json_file`, `spec`; for
`add_lookup_table`: `csv`, `key_attribute`, `new_attributes`, `new_forms`; for `replace_table` (any table, by hand, planned with
`--model-export`): `table` and `csv` or `source_table`; for `change_column_type`:
`column`, `type`, `date_format`, `table`; for `source_change`: `table`, `column`, `change`; for
`wire_relationships`: `relationships`; for `create_formula_attribute`: see above; for `rename_describe`: `items` (an item's `"append": true` adds its text to the object's own description); for `write_ai_descriptions`: `objects` (none: all); for `patch_fact_metrics`: `spec` or inline `metrics` / `presets`; for `create_level_metric`: `name`, `source_metric`, `entity_attribute`, `inner`, `outer`;
for `create_weighted_average`: `name`, exactly one of `value_attribute` / `value_metric`, `weight_metric`,
`entity_attribute`, `numerator_name`, `denominator_name`). `entity_attribute` takes a list when the value is stored
per combination (customer and survey). `patch_model_object` takes its request as `body`: `plan` writes it into the
bundle, copies in a `json_file` from elsewhere and refuses one that doesn't exist; `object_name` names the object at
the prompt. A re-plan without `--bundle-dir` stays in the previous plan's folder.
`replace: true` rewrites the derived metric of the same name in place, keeping its objectId. Only
`create_conditional_metric` and `create_compound_metric` take it (`plan` reports it as a problem on any other
kind); without it an existing name stops the step, dry run included.
`create_conditional_metric` without `attribute` and `elements` has no filter (the create alone, one changeset;
`and`, `level_rule` and `replace` need a filter; run live 2026-11-20, probe 7). With `count_attribute` alone it
counts the entity's table unless the query involves the fact; with `base_metric` (a fact metric filled on every
row, e.g. the scope's anchor) it counts the entities on that fact always: the default for "number of
customers / accounts / stores" questions, named like "active customers"
(`reference_mosaic_derived_metrics.md` §0d rule 3). `add_time_attributes` takes
`attribute`, `intervals` and optional `names` (`{"year": "Year"}`; default '<attribute> (Year)'): a name held by
another attribute or time attribute stops the command, dry run included, and an existing time attribute is never
renamed. **Names through the phases:** a `replace: true` keeps its object and needs no free name. `plan` moves a
`rename_describe` item that frees a name an earlier phase creates (a time attribute's name, a new metric's or attribute's `name`) into a rename step at the start of that
phase (`specs/rename_free_names_phase_<n>.json`), and reports a name created twice or renamed onto a created
name. Custom time-attribute names: verified live 2026-11-20 (probe 7): created under the given name, values after a
REST republish alone; a later Studio publish adds the date's other intervals, hidden, under default names.
`create_time_shift_metric` (`name`, `function` PreviousDay/Week/Month/Quarter/Year or Month/Quarter/
YearToDate, `time_attribute` = the base date attribute, `source_metric`, optional `periods` (Previous* only,
default 1), `aggregation` (default Sum), `description`, `format`, `replace`) runs `build_mosaic.py
create-time-shift-metric`; PreviousMonth, PreviousYear and YearToDate are verified live (`check` refuses the others).
`plan` attaches the reading rule (group and filter by the date's period attribute, not the base date; no
latest-period flag) as the step's risk; derived-metrics note §0e. A compound over it (a ratio such as this
period / previous period) reads right under the same rule.
A `create_compound_metric` `formula` writes operands as `[metric name]` (or an objectId), never `{name}`, the
form Mosaic displays and `get_semantics` prints: `[Revenue] - [Cost]`. Set `join: outer` unless dropping a row
whose operand is blank is intended (then `join: inner`); derived-metrics note §0d rule 7. `check --findings` and
`plan` read the formula with the command's own parser and report one it would refuse; both warn on a missing join.

**change_plan.json** (written by `plan`): phases in order, each with its steps (finding id, action,
dry-run command, apply command), `before`, `unit_tests`, `regression` and `after` lists.
