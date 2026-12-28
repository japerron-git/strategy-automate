# Data checks before a plan is applied

Run these through the Mosaic connector `query` tool against the model as it is now. Column names come from `get_semantics`.
These checks read row-level values, so they wrap results in `CAST(... AS VARCHAR)` (the connector adds thousands separators
to numbers). On some models wrapping bypasses a metric's own aggregation (a Max metric returns the per-row sum when
wrapped), which is what a row-level check wants; to read a metric's governed value, read it plain. `CAST` shows a NULL as 0,
so count non-blank values with `COUNT(column)` rather than reading the value. Replace `<...>` with the model's names.

**Count fact rows with a fact metric.** An aggregate over attributes only reads the attributes' lookups,
not the fact: `COUNT(*)` and `SUM(CASE WHEN <attribute condition> THEN 1 ...)` can return lookup rows
(1 where the fact has 869). Count with `COUNT(<anchor>)` (the anchor metric in `scope.json`) or
`COUNT(CASE WHEN <condition> THEN <anchor> END)`, and sum a fact metric. Don't `GROUP BY` an arithmetic
or cast expression of an attribute: it groups by the attribute itself.

**Count distinct keys on one fact's rows.** `COUNT(DISTINCT <key>)` of a key several tables hold counts one table the
server picks, often far too few. Write `COUNT(DISTINCT CASE WHEN <anchor> IS NOT NULL THEN <key> END)` in a query of its
own, or read a governed count.

## Leftover values (metrics read at one period)

Use this for every new metric read at the latest, first or an as-of period, on a fact with one row per
entity per period.

```sql
SELECT CASE WHEN <exit marker> IS NULL THEN 'still in' ELSE 'exited' END AS grp,
       CAST(COUNT(<anchor>) AS VARCHAR)          AS fact_rows,
       CAST(COUNT(<metric column>) AS VARCHAR)   AS non_blank,
       CAST(SUM(<metric column>) AS VARCHAR)     AS total,
       CAST(MIN(<metric column>) AS VARCHAR)     AS lo,
       CAST(MAX(<metric column>) AS VARCHAR)     AS hi
FROM <model> WHERE <period column> = <the period the metric reads>
GROUP BY 1
```

(One row per entity per period, so `fact_rows` counts entities.) `<exit marker>` is whatever says the entity has left: an
exit or closure code, a close date, or the active flag if the model already has one. How to read the result:

- **Exited rows are blank or zero** (non_blank = 0, or total = 0 for an amount): no filter needed. A sum
  is unaffected. Check that an average or a count doesn't still count those rows.
- **Exited rows carry values** (a frozen rate, score or status): a metric meant for the current
  population needs the active filter. Add it as an `and` condition on the active-flag attribute. If the
  metric is meant to include exited entities, say so in its description.

## Duplicates

When two new metrics read the same column with filters that look different, compare them on this data:

```sql
SELECT CAST(SUM(CASE WHEN <filter of metric A> THEN <column> END) AS VARCHAR) AS a,
       CAST(SUM(CASE WHEN <filter of metric B> THEN <column> END) AS VARCHAR) AS b
FROM <model>
```

If they are equal, and the reason holds beyond this data (for example, exited rows are always zero),
keep one metric. Otherwise, name and describe both so that a user can tell which to pick.

## Filter elements exist

For each new metric with an element filter, list the values the filter column actually has:

```sql
SELECT CAST(<filter column> AS VARCHAR) AS value, CAST(COUNT(<anchor>) AS VARCHAR) AS fact_rows
FROM <model> GROUP BY 1 ORDER BY 1
```

A value with no fact rows (blank or 0 in `fact_rows`) exists only in the lookup: a filter on it returns
nothing. If the plan changes the column's type (`change_column_type`), the values change only after that phase's
republish. Write the elements in their new form (`01`, not `1`), and add a test after the type phase
that checks the values. A filter element missing from the data is fine only when the finding says why,
for example a code expected in fuller data.

## Already done (source changes)

Before planning a source rebuild, check whether each change is already in the data. For sentinels:

```sql
SELECT CAST(COUNT(CASE WHEN <column> >= <sentinel> THEN <anchor> END) AS VARCHAR) AS sentinel_rows,
       CAST(COUNT(<column>) AS VARCHAR) AS non_blank
FROM <model>
```

`sentinel_rows = 0` means the change is done. A new column is done when `get_semantics` lists it. Drop
the action and record it in the finding; keep the tests, which still check the result.

## Formats (percent)

For every new metric formatted `percent`, check the scale of what it reads:

```sql
SELECT CAST(MIN(<column>) AS VARCHAR) AS lo, CAST(MAX(<column>) AS VARCHAR) AS hi FROM <model>
```

A maximum above about 1.5 means the values are in points (76.01 for 76%): use `percent_0_100`, or `fixed2`
for rates that need more decimals. `percent` would show 7601%.

## Status that changes over time

For every new count filtered on a status (an exit code, a bucket), check whether entities change status:

```sql
SELECT CAST(COUNT(*) AS VARCHAR) AS entities_with_several_values FROM (
  SELECT <entity> FROM <model> WHERE <status> IS NOT NULL GROUP BY <entity>
  HAVING COUNT(DISTINCT CASE WHEN <anchor> IS NOT NULL THEN <status> END) > 1 AND COUNT(<anchor>) > 0) t
```

More than zero means a count across all periods picks up replaced values: filter the count to the latest
period. (`COUNT(<anchor>) > 0` keeps the test on fact rows; the outer `COUNT(*)` counts entities, which
is what it should.)

