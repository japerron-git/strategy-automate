# Refreshing findings before planning

A workbook can come from an earlier round, or from an earlier version of these rules. Approved findings
keep their intent and their status. Their actions are rewritten to follow the current rules before
`plan` runs. Record each rewrite in the finding's `rework_note` ("actions refreshed: padding dropped,
the type change restores it"). Never write `decision_note`: it is the user's text, read back from the sheet
every time the workbook is read.

## Where each change is made

| The finding asks to… | Action | Why |
|---|---|---|
| Read a column as text, a number or a date | `change_column_type` | Made in the model; no reload |
| Restore leading zeros or letter codes lost to a number type | `change_column_type` and a value test | The source usually still has them; change the source only if the test fails after the type phase |
| Turn YYYYMM integers into dates | `change_column_type` with `type: date`, `date_format: yyyyMM` (phase 2), then `add_time_attributes` (phase 3), and a `rename_describe` item for its description (phase 6) | Made in the model; the intervals need a date; a description that says "stored as YYYYMM" is wrong after the change |
| Add year, quarter or month parents | `add_time_attributes` on the date (convert a number stored as a date first) | Intervals group correctly and need no table; a lookup (`--calendar-lookups`) only if the column can't be converted |
| Give a new time attribute a plain name ('Year') | `add_time_attributes` with `names: {"year": "Year"}`; if another attribute holds the name, a `rename_describe` item renaming it (the plan runs that rename first) | Studio's default is '<date> (Year)'; renaming a time attribute later changes every connector column of its forms, so name it when it is created |
| Count distinct entities (customers, stores, accounts) in the data | `create_conditional_metric` with `count_attribute`, `base_metric` (a fact metric filled on every row, e.g. the scope's anchor) and no `attribute` / `elements`; name it like "active customers" | Counts the entities on that fact whatever the query; without `base_metric` an unfiltered count reads the entity's own table when the query involves no fact |
| Count every entity in its table (the master list) | the same without `base_metric` on a single-fact model; with several fact tables, `base_metric` = a fact metric on the entity's own table; say so in the description | Answers "how many exist", not "how many are in the data" |
| Count entities with a status (filtered count) | `count_attribute` with `attribute` / `elements`, and on a model with several fact tables `base_metric` (the entity's own table, as the other status counts use) | Without the guide Mosaic counts whichever table holds the attribute; a child table lacks some entities |
| Add a lookup that already sits in a data source (the user loaded the CSV there) | `add_lookup_table` with `key_attribute`, `new_attributes` and `source_table: {datasource, namespace, table}` as the data source names them; keep `csv` as the reviewed content | Runs as a command (`add-source-table`), not a checklist: the table joins the attribute's ID form, its key column is found by name and its type checked, each new attribute is related to the key; a REST republish loads it. Forms on the key aren't supported this way yet |
| A latest-period flag | `period_lookup` with just the period and the flag | Time attributes give no "latest" |
| Describe codes of a table the model already has | `add_lookup_table` with `extends_table`, `keep_columns`, `columns`: one CSV keyed on its most detailed code | No second table or join; a replacement that drops a column its attributes read is refused |
| "Replace table X with this file", or with a table of a data source (the user's decision) | The same, with X as `extends_table`; for a data source `source_table` in place of `csv` | Done by hand (the new table added, the same attributes and metrics mapped to it, X deleted) and checked afterwards. For a file, `plan` also checks that it keeps every column read from X |
| Replace a table that isn't a lookup (a fact table, say) | `replace_table` with `table` (the old one) and `csv` or `source_table` | The same step by hand and the same checks, with no key attribute. Plan with `--model-export`: it says what reads each column |
| Add a sentence to a description | `rename_describe` with `"append": true` on the item | Keeps what the object says, also when its forms carry the text, and adds nothing twice |
| Declare parent → child | `wire_relationships` | One command in phase 3; `plan` ships the hints file |
| Turn sentinels ("not available" written as a number) into blanks | `source_change` | The model has no command for value rewrites |
| Add a flag or group that depends on one attribute's value | A lookup on that attribute (`new_attributes` for what metrics filter on) | Fast, replaceable, filterable |
| Add a flag that depends on a blank (active = no exit code) | `source_change` | A blank key matches no lookup row |
| Compute something from columns at row level | A derived metric if it is a measure; a derived attribute (`create_formula_attribute`) only if the user asked for one | Replacing a derived attribute deletes the metrics built on it |
| Fill a column that is empty in the data | Nothing in the source | Retype it so it's ready for full data, say in the description that it's empty here, and compute anything derived in a metric |
| Set aggregation or formats on many fact metrics | `patch_fact_metrics` with `args.metrics` inline | `plan` writes the spec file |
| Rename an attribute or fact metric, or change its description | `rename_describe` items | One command in phase 6, no republish |
| Rename a time attribute (a trailing `_`, a Studio default) | A `rename_describe` item, `object_type: attribute`, `current_name` the time attribute or its connector column | Its connector columns follow (`<new name> (id)`); the bank's SQL on the old names needs `references`. No Studio step |
| A fact metric typed Big Integer that averages whole numbers (a plain SUM truncates) | `patch_fact_metrics` with `args.metrics: [{name, data_type: "float"}]` (Studio's "Double") | Re-certify; no republish. No Studio step |
| A caveat that analysts must see (read with SUM only, every row is X) | A `rename_describe` description | SHOW COLUMNS shows descriptions (the command also writes the attribute's forms that carry their own text). On a model enabled for AI get_semantics shows generated text (scope `notes.semantics_descriptions`): the command writes the new text there too, and `write_ai_descriptions` does it for descriptions the model already has. Both show at once. Verifying the phase reads them back |
| Group or filter by a numeric column read only as a measure (a code, a flag, a small count) | `add_column_attribute` on the column, named differently from every metric | Not a calculation, so not a derived attribute; the fact metric stays for totals. Remove the fact metric only if the user declines it as a measure and nothing depends on it |
| Add up, average or max a number held only as an attribute (a duration, a price) | `add_column_fact_metric` on the column (or the attribute), named differently from every attribute, with the `function` its meaning calls for | Runs in phase 3 whatever the finding's phase, so the republish comes before the derived metrics built on it. The attribute stays. A derived metric on it in the same finding needs the finding's `"phase": 4` (`check` refuses phases 1-3) |
| Leave the model as it is (ignore, assume correct) | `actions: []` | `plan` writes a note, not a manual step |
| Stop a once-per-entity value being summed across a snapshot's rows | `create_level_metric` (once per entity) | Replaces the summed reading without touching the fact |
| Describe a form (`<attribute>__<form>`, `<attribute> (<form>)`) | One `rename_describe` item for the attribute, covering its forms | Forms share the attribute's description; a form name can't be renamed |
| Keep a verified finding's later-phase actions (its description, after its metric was verified) | Nothing to rewrite: check `applied_phases` lists only the phases that reached the model | `plan` keeps actions in phases not listed |
| Change something an applied phase made | An action that replaces it, marked `"reapply": true` | `plan` leaves out the actions the model shows as applied: run again, they would create or rename over what they made |
| Count or total over a date or number range | `create_conditional_metric` with `args.ranges` | One command, no Studio step |
| A conditional metric over a count fact metric | `create_conditional_metric` with no `function`, or `Count` | Sum over a count reads blank, and a ratio over it reads 0 |
| A weighted average of a value stored per combination (customer and survey) | `create_weighted_average` with `entity_attribute` as a list of every attribute of that grain | With one left out, the average is wrong in any report that doesn't split by it; add a bank question that doesn't filter it |
| Check a result after a phase ("test that letter codes survive") | A question in the bank, in the finding's `tests` | Verifying the phase runs it; a manual "test" step would stop the phase to ask |

## Signs a finding needs a refresh

- A `source_change` whose column also has a `change_column_type`. `plan` reports it.
- A `source_change` whose text says "load as", "type", "text", "varchar", "double" or "date". `plan`
  reports it.
- A `source_change` that pads, zero-fills or restores codes.
- A `source_change` that writes calculated values into a provider column.
- A manual step that tells the user to run a command the plan can run (`wire-relationships`,
  `set-column-types`, `patch-fact-metrics`, `rename-describe`).
- A manual step that changes a name or description, or only tests a result.
- An `add_lookup_table` with a description, name or label under `new_attributes`. `plan` warns.
- A `source_change` that adds a column computed from one attribute's value (a year, a group, a flag of a
  code): that is a lookup.
- A `create_formula_attribute` the user didn't ask for. `plan` refuses it.
- A `date_lookup`, or a period lookup with year and quarter columns, for a date that can be converted: replace
  it with `change_column_type` + `add_time_attributes`, and keep only the latest-period flag in the lookup.
  Lookups and mappings keyed on the converted column get the date type too (`set-column-types` retypes
  joined keys); metrics whose filters name its yyyyMM values need the new form.
- A `create_formula_attribute` whose formula is a single column (`[COLUMN]`): that is `add_column_attribute`.
- A `manual` step or `source_change` that adds an attribute copy of a numeric column: `add_column_attribute`.
- A `manual` step that adds a fact metric on a column or an attribute ("duplicate the attribute and convert it
  to a fact metric" in Studio): `add_column_fact_metric`.
- A `manual` step whose text says to change nothing (from a "no change" decision): `actions: []`.
- Placeholder names left from `roles.json` (`<...>`). `plan` refuses them.
- A new `add_lookup_table` keyed on an attribute that an existing table already holds, or a second table
  for an attribute that the existing table's key determines: extend that table instead.
- A lookup whose only column besides the key repeats it, or that describes readable words: drop it (a
  missing definition is a description change).
- A `rename_describe` item named with a connector form name (`__` or `(form)` in the name). `plan` warns,
  and refuses a form rename or two descriptions for one attribute.
- A description that quotes codes or values a type change has changed (`1` stored as `01` after a text
  type). Quote them as stored after the change.
- An `applied` or `verified` finding with actions in a later phase and no `applied_phases`. `plan` warns;
  set `applied_phases` to the phases that reached the model.
