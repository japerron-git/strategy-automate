---
name: Mosaic derived metrics (compound, conditional, level) — verified UI shapes + write paths
description: Exact REST bodies for compound / conditional / level metrics. UI captures (ratio, filter-scoped, level) plus the verified scripted WRITE paths — tree compounds, level tokens with filtering semantics, one-changeset conditional metrics via embeddedObjects — and the verified number_category format enum. Supersedes the earlier tokens-only guess in the build skill.
type: reference
---

Sections 1–3 are real Studio UI saves (read-back shapes). Sections 0, 0b and 0c are the verified scripted WRITE paths — start there when automating. The `/api/model/dataModels/{mid}/metrics` endpoint (**not** `/factMetrics`) is used for derived metrics. Fact metrics keep their `/factMetrics` endpoint.

## Endpoint

```
POST   /api/model/dataModels/{mid}/metrics?showAdvancedProperties=true
PUT    /api/model/dataModels/{mid}/metrics/{metricId}?showAdvancedProperties=true    (full body; PATCH is not a route → 404, see §0)
POST   /api/model/dataModels/{mid}/metrics/{metricId}/embeddedObjects                  (embedded filter of a conditional metric, §0c)
GET    /api/model/dataModels/{mid}/metrics/{metricId}?showExpressionAs=tokens&showAdvancedProperties=true
```

`showAdvancedProperties=true` returns the full `advancedProperties` block (VLDB overrides, dimty, conditionality) — our helpers should always pass this.

## 0. Tree format — RECOMMENDED for scripted writes (verified 2026-07-21)

For programmatic creation, build **`expression.tree`** (a nested node object), NOT `expression.text` and NOT hand-rolled `tokens`. **`text` is `readOnly` — the service ignores it on input** (POSTing only `text` → `8004d717 "metric expression is empty"`). The tree is far simpler than tokens: no `{~+}` markers, no operator objectIds, no `<UseLookupForAttributes>` wrapper tokens.

Node shapes (discriminator = `type`):
- **Operator**: `{"type":"operator","function":"<EnumFunction>","children":[<node>,...]}` — functions are by NAME: arithmetic = `plus`/`minus`/`times`/`divide`/`unary_minus`; aggregates = `sum`/`avg`/`count`/`min`/`max`.
- **Object reference** (inlines another metric WITH its own aggregation): `{"type":"object_reference","target":{"objectId":"<metricId>","subType":"fact_metric","name":"..."}}`.
- **Constant**: `{"type":"constant","variant":{"type":"int64","value":"100000000"}}` (EnumVariantType: int32/int64/date/time/boolean).

Rules that bit us:
- **`dimty` must be `null`** for a compound expression (anything not a bare aggMetric object-reference) → else `8004d711 "...dimty should be null"`. Bare fact/aggMetrics DO take the `report_base_level` dimty.
- Changeset goes in the **`X-MSTR-MS-Changeset` header**, not `?changesetId=` (→ `8004cc03`).
- No top-level `function` on a compound metric. identity-token OFF on a Strategy ONE Cloud tenant (`feedback_mosaic_identity_token_privilege_downgrade.md`).

Worked example — cross-source ratio `MktCap / ((OutputSat/1e8) * Close)`:
```json
{"information":{"name":"NVT Ratio","subType":"metric"},
 "expression":{"tree":{"type":"operator","function":"divide","children":[
   {"type":"object_reference","target":{"objectId":"<mktcap>","subType":"fact_metric","name":"Market Capitalization USD"}},
   {"type":"operator","function":"times","children":[
     {"type":"operator","function":"divide","children":[
       {"type":"object_reference","target":{"objectId":"<outsat>","subType":"fact_metric","name":"Output Value Satoshis"}},
       {"type":"constant","variant":{"type":"int64","value":"100000000"}}]},
     {"type":"object_reference","target":{"objectId":"<close>","subType":"fact_metric","name":"Closing Price USD"}}]}]}},
 "dimty": null,
 "format": {"header":[],"values":[{"type":"number_category","value":"0"},{"type":"number_format","value":"#,##0.0"},{"type":"number_decimal_places","value":"1"}]}}
```
On GET, the service round-trips `expression.text`, e.g. `{Market Capitalization USD} / (({Output Value Satoshis} / 100000000) * {Closing Price USD})`. `build_mosaic.py create-compound-metric` posts this shape (`--formula '[A] / ([B] * [C])'`, names or objectIds; `--join outer`, §0d rule 7; `--replace` for the full-body PUT below). It replaced an earlier `{type:operator/metric_reference}` guess on `/factMetrics`.

**Updating a compound metric (verified 2026-07-21):** `PATCH /metrics/{id}` is NOT a registered route (404 8004cc04), and the helper's `patch-model-object --kind metric` used to route to `/factMetrics/{id}` (500 8004d706 subtype mismatch; fixed 2026-10-05: `--kind metric` is now the derived metric's `/metrics/{id}` with PUT, `--kind fact_metric` the fact metric). Use **PUT `/api/model/dataModels/{id}/metrics/{mid}`** with a FULL body `{information, expression:{tree}, dimty: null, format}` in a changeset. GET returns the expression as read-only `text` only — you must supply the `tree` again on PUT (rebuild it; stripping text and sending an empty expression → 400 8004d718 "expression could not be set to empty").

**Format rendering gotcha (verified in dashboard KPI grid):** the `number_currency_symbol` field does NOT render in dashboard grids — only the `number_format` PATTERN does (percent `%` in the pattern renders fine). Put the `$` in the pattern as a quoted literal and keep the category/symbol fields set: category `1` + `"$"#,##0.00;"$"-#,##0.00` + symbol `$` renders everywhere (verified 2026-09-29; see "Format tokens" for the category enum — `2` is Date, not Currency).

**Compound metrics at total grain:** with no attribute on a template, compounds evaluate as ratio-of-total-aggregates — NVT collapses to ~0.07, turnover inflates to ~960%, and SUM×AVG cross-terms shift products (year on-chain USD $23.90T at total vs $23.65T summed daily). Expected engine behavior, not a defect: put Date on the template or filter to a single day; for total-level KPI cards define separate day-level-scoped average variants.

## 0b. LEVEL metrics — verified WRITE path (2026-08-19, cross-store level-ratio build)

Section 3 below is a UI *capture*; writing level metrics programmatically hit five
gotchas before a fully validated recipe emerged (65/65 + 111/111 anchor values tied to
source; runnable end-to-end in `captures/20260819-devops-costs-impact/create_level_metrics.py`
+ `validate_level_metrics.py`):

1. **Tokens only — the tree format cannot express levels.** A tree whose root is a bare
   `object_reference` + non-null `dimty` → `8004d711` (the service does not classify a
   tree bare-reference as an "aggMetric reference"). Any operator root also requires
   `dimty: null`. So: compounds → tree; level metrics → tokens.
2. **EVERY token needs a `value` key — `end_of_text` included** (`{"type":"end_of_text",
   "value":""}`). Omitting it → `8004cb04` "Missing attribute v in element tkn" (gateway
   XML layer), a bodyless-looking 500 unless you print the errors array.
3. **Level pinning that actually pins: attribute-ONLY dimty + `{[Attr]+}` cluster.**
   The UI-captured shape (dimty `[report_base_level, attribute]`, cluster `{~+, [Attr]+}`)
   POSTs fine but evaluates at REPORT grain whenever the report is finer than the pin —
   values vary per child row (verified on a Team×Application grid). Dropping
   `report_base_level` from dimty AND the `~ +` from the cluster gives the true
   fixed-level benchmark (constant across child rows).
4. **`Sum()` over a count-function fact metric evaluates to NULL silently** (2xx create,
   null at query time). Re-aggregate counts as **`Count({attribute})`** instead — element
   count of the grain-anchor attribute == row count when it is the table PK. A bare
   metric-ref + level cluster without a function wrapper is rejected (`8004cd15` Invalid
   Expression), so the function wrapper is mandatory.
5. **Fact metrics cannot carry level dimty**: an `attribute` dimtyUnit on `/factMetrics`
   accepts only semi-additive aggregations (`DssAggregationFirstInFact/LastInFact/
   FirstInRelationship/LastInRelationship`) → `8004d716` for `normal`. Level pinning is a
   derived-metric (`/metrics`) concept only.

Composition that works: level intermediates via tokens (attr-only dimty), then a final
**tree `divide` of the two derived intermediates** (`object_reference` with
`subType:"metric"`, `dimty:null`) — derived-over-derived nesting evaluates fine, and the
finals are pure query-time formulas (no republish; only new FACT metrics need one).

**Filtering on the level unit (verified 2026-09-29).** For an attribute-only level metric pinned
at a parent attribute and used as a share-of-parent denominator — e.g. `Sum(Total Cost)` at
Customer Segment, with Customer on the report rows — the level unit's `filtering` decides what
report filters do to the parent total:

- `"apply"` — shrinks the parent total to the filtered children: a customer filter makes the
  segment total equal those customers' total (their shares then sum to 100%). Not a benchmark.
- `"absolute"` — keeps the whole parent, but ALSO drops a filter in another hierarchy: a month
  filter no longer restricts the denominator, so a one-month numerator is divided by an
  all-months parent.
- `"ignore"` — keeps the whole parent AND honors the month filter. **The correct choice for
  benchmarks** (share-of-parent, index-vs-peers).

```json
{"dimtyUnitType": "attribute",
 "target": {"objectId": "<parent attr id>", "subType": "attribute", "name": "<Parent Attribute>"},
 "aggregation": "normal", "filtering": "ignore", "groupBy": true}
```

Precondition: the level attribute must be a true **ancestor** of the report rows in the model's
relationship graph (parent → … → row attribute, e.g. Customer Segment → Customer). Check the
chain before trusting a benchmark — `get_attribute_relationships()` in
`skills/build-mosaic-model/scripts/build_mosaic.py` reads an attribute's `relationships`.

Engine behavior worth knowing: a level metric is NULL for parent elements with no rows at
its source (correct sparse semantics — no fabricated zeros), and its presence on a v2
cube-instance grid drops those parents' rows entirely (inner-ish metric join), including
co-requested fact metrics — validate counts on a clean grid.

**`Count` function objectId: `8107C31CDD9911D3B98100C04F2233EA`** (platform constant;
discovered via Quick Search `/api/searches/results?name=Count&type=11`, fits the
`8107C31x` family below).

## 0c. Conditional metrics — verified WRITE path (2026-09-29)

Verified against a live Strategy ONE Cloud tenant with two conditional metrics (e.g. a Burst
Cost metric filtered by a Workload Type attribute): values tied exactly to hand-filtered
totals via MCP `query`, and the metric is NULL (not 0) on non-qualifying elements. This
supersedes the separate-`/filters` note in section 2 and the old `create-conditional-metric`
shape (`/factMetrics`, `?changesetId=`, an invented `conditionality` block). Runnable as
`build_mosaic.py create-conditional-metric` (`cmd_create_conditional_metric()` in
`skills/build-mosaic-model/scripts/build_mosaic.py`).

All three writes go in **ONE changeset** (it rides the `X-MSTR-MS-Changeset` header). The verified
run had the identity token ON (build_mosaic's default for changeset pipelines) — if Modeling writes 403
with `8004cb09`, drop it (`feedback_mosaic_identity_token_privilege_downgrade.md`).

**(a) Create the unfiltered metric** — `POST /api/model/dataModels/{mid}/metrics?showAdvancedProperties=true`,
tokens for `Sum<UseLookupForAttributes=False>([Fact Metric]){~+}` and a `report_base_level`
dimty. Every token carries a `value`, `end_of_text` included (0b rule 2):

```json
{"information": {"name": "<metric name>", "subType": "metric"},
 "expression": {"tokens": [
   {"type": "function", "value": "Sum", "target": {"objectId": "8107C31BDD9911D3B98100C04F2233EA", "subType": "function", "name": "Sum"}},
   {"type": "character", "value": "<"}, {"type": "identifier", "value": "UseLookupForAttributes"},
   {"type": "function", "value": "="}, {"type": "boolean", "value": "False"}, {"type": "character", "value": ">"},
   {"type": "character", "value": "("},
   {"type": "object_reference", "value": "[<Fact Metric>]", "target": {"objectId": "<fact metric id>", "subType": "fact_metric", "name": "<Fact Metric>"}},
   {"type": "character", "value": ")"},
   {"type": "character", "value": "{"}, {"type": "character", "value": "~"},
   {"type": "character", "value": "+"}, {"type": "character", "value": "}"},
   {"type": "end_of_text", "value": ""}]},
 "dimty": {"dimtyUnits": [{"dimtyUnitType": "report_base_level", "aggregation": "normal", "filtering": "apply", "groupBy": true}],
           "excludeAttribute": false, "allowAddingUnit": true},
 "format": {"header": [], "values": [/* see "Format tokens" below */]}}
```

**(b) Embed the filter in that metric** — `POST /api/model/dataModels/{mid}/metrics/{metricId}/embeddedObjects`
(the verified run also passed `?showExpressionAs=tree`). The response `id` is the embedded filter id:

```json
{"subType": "filter",
 "qualification": {"tree": {"type": "predicate_element_list", "predicateTree": {
   "attribute": {"objectId": "<attribute id>", "subType": "attribute", "name": "<Attribute>"},
   "elements": [{"elementId": "h<ID form value>;<attribute id>", "display": "<value>"}],
   "function": "in"}}}}
```

The element id carries the `;<attribute id>` suffix — unlike the bare `h<value>` of the
security-filter Shape B in `reference_mosaic_security_filter.md`.

**(c) Bind it** — `PUT /api/model/dataModels/{mid}/metrics/{metricId}?showAdvancedProperties=true`
with the full body from (a), its tokens extended by `<`, the embedded-filter reference and `>`
just before `end_of_text`, plus a top-level `conditionality` block:

```json
{"type": "character", "value": "<"},
{"type": "object_reference", "value": "", "target": {"objectId": "<embedded id>", "subType": "filter", "isEmbedded": true}},
{"type": "character", "value": ">"},
{"type": "end_of_text", "value": ""}
```

```json
"conditionality": {"filter": {"objectId": "<embedded id>", "subType": "filter", "isEmbedded": true},
                   "embedMethod": "report_into_metric_filter", "removeElements": true}
```

Then **commit**. On any failure, discard the changeset — the half-built metric and its embedded
filter go with it. The conditional metric composes like any derived metric: a tree `divide` of it
over its unfiltered source (a filtered share of the total) evaluated correctly in the same run.

**The report's filter: `;+` in the condition (verified live on two models, 2026-11-24 and 2026-11-30).** In
an export, a conditional metric's expression ends `<[%Filter 1%];+>` or `<[%Filter 1%]>`. Studio-built
metrics of both kinds were checked with a WHERE on another attribute: the `;+` ones applied it; the others
returned their whole-model value (7 of 7), though grouping by the same attribute split them.
`create-conditional-metric` (and `--replace`) writes the `+`: the `conditionality` block above
(`embedMethod: report_into_metric_filter`, `removeElements: false`) gave `<[%Filter 1%];+>` on 4 of 4 rewritten
metrics, and a WHERE on another attribute then equalled the grouped row (live, 2026-12-01).
`assess_model.py scope --model-export` lists the metrics without it (`export_checks.conditional_metrics`).

**Which table a distinct count reads: the guide (verified live 2026-12-01).** A count of an attribute that sits
on several tables carrying fact metrics reads whichever Mosaic picks unless the expression names one:
`Count<Distinct=True,UseLookupForAttributes=False,MetricID=[<fact metric>]>(<Attribute>@ID){~+}<[%Filter 1%];+>`
(Studio's form) counts the attribute's ids on that fact metric's table. A rewrite without `MetricID` counted a
child table that lacks some entities (253 of 266). `create-conditional-metric --count-attribute` takes
`--base-metric` with or without a filter, stops when the attribute sits on several fact tables and no guide is
given (naming the fact metrics on the attribute's own lookup table, which counts every entity), and `--replace`
keeps the current guide and name. The entity's own table is the usual choice; a fact's table counts only the
entities with rows there. The filtered guided create was verified live 2026-12-01 (a `--replace`: 266 counted, as
before the unguided rewrite; filters still applied; the export shows `MetricID`, `@ID` and `;+`). Studio's own
filtered guided counts also carry `Null=False` among the parameters; the engine's filtered form doesn't (its
unfiltered form does). Counts matched on a model with no blank ids; what `Null=False` changes where the entity
id is blank isn't known yet.

**Rewriting a conditional metric in place (verified live, 2026-11-16).** A POST with an existing derived
metric's name fails with `8004e409` ("object name ... is duplicated"), so a corrected definition must rewrite
the metric. `create-conditional-metric --replace` does it in ONE changeset: `POST
.../metrics/{id}/embeddedObjects` (a new filter in the existing metric) → `PUT .../metrics/{id}` with the full
filter-bound body → commit. Live on 9 metrics: each kept its objectId and, after certification, returned the expected
values; 8 of them had no embedded filter before (`previous_embedded_filter_id` null) and took one. The old filter
goes (scratch model, 2026-11-17): after a replace of a filtered metric (latest flag Y → N) the metric's read-back
(`get-model-object --show-expression-as tokens tree`) lists only the agg_metric and the NEW filter among its
embedded objects, and the values follow the new filter. (A model export lists no embedded filter ids at all.)

## 0d. Periodic-snapshot facts — once-per-entity, filtered and point-in-time metrics (verified 2026-10-30/31)

Verified on a Strategy ONE Cloud tenant, in-memory Mosaic model from an uploaded file: one snapshot fact
table (one row per `<Entity>` per `<Period>`; rows keep repeating after the entity exits, carrying a frozen
status and exit code) plus lookup tables. Every value below was tied to an independent recomputation from
the source file. Field notes: `captures/2026-10-31-snapshot-fact-metric-behaviors/`. Notation: `[Entity]` =
the entity key attribute, `[Period]` = the snapshot period attribute, `[M]` = a fact metric.

**1. Once-per-entity amounts (origination-type values repeated on every snapshot row).**
`Sum(Max([M]) {~+, [attribute:Entity]+}) {~+}` as tokens with a `report_base_level` dimty: the inner
`Max` takes the value per entity at report grain, the outer `Sum` adds entities. Correct at every grouping
(by pool, by period, by any entity characteristic, no grouping). A fact metric with `first_in_fact` on
`[Period]` is NOT a substitute: it is right only when every group contains whole pools that start in the
same period (`reference_mosaic_fact_metric_aggregation.md`). The single-level form
`Max([M]) {~+, [Entity]+}` with `[Entity]` in dimty returns the largest single entity per group, not a total.

**2. Weighted averages straight from attributes** (no extra fact metrics). `Max()` of an attribute is
accepted inside a level cluster:
- numerator `Sum(Max([attribute:A]) {~+, [attribute:Entity]+} * Max([W]) {~+, [attribute:Entity]+}) {~+}`
- denominator `Sum(Max([W]) {~+,[attribute:Entity]+} * Max([attribute:A]) {~+,[attribute:Entity]+} / Max([attribute:A]) {~+,[attribute:Entity]+}) {~+}`
  — `A/A` is NULL for entities with no `A`, so they drop out of the denominator (the product is computed
  in SQL, where NULL propagates). This avoids integer constants in tokens (token type not verified).
- the average = tree `divide` of the two (§0) with `formulaJoinType: "outer"` (rule 7).

**3. Counting entities.** `Count<Distinct=True, UseLookupForAttributes=False>([attribute:Entity]) {~+}` counts
distinct entities, with or without an embedded filter. **Which entities depends on the query** (verified live
2026-11-20, an entity table of 514 members, 2 of them on the fact): without a filter it counts the fact's
entities only when the query groups or filters by an attribute reached through the fact (2 per status); with
no grouping, or grouped by the entity's own parents, it counts the entity's table (514). Both are right
answers to different questions ("customers in the data" vs "customers in the master list"), so name and
describe each. **To count the entities on a fact whatever the query, guide it with a base metric**:
`Count<Distinct=True, MetricID=[<fact metric>], Null=False>([Entity]@[<its ID form>]) {~+}` (built in Studio,
read back token for token: `MetricID` is an `other` token, the fact metric an `object_reference`, the entity an
`object_at_form` with `attributeForm` = the ID form). It read 2 with no grouping, by status, by the entity's
parent and per entity (1 each). `create-conditional-metric --count-attribute <entity> --base-metric <fact
metric>` writes it (verified live 2026-11-20, probe 7b: the engine-written metric read the same as Studio's in
every shape above). Choose a base metric filled on every fact row (the scope's
anchor). **`Count` of an attribute ignores an attribute dimty
unit on `[Period]`** (both `Distinct=True` and `False`) unless the counted attribute is related to the period
attribute. **`Count` of a fact metric keeps it**: `Count<UseLookupForAttributes=False>([M]) {~+}` plus a
`[Period]` unit counts the snapshot rows in the selected period, which equals entities per period.

**3b. `+` and `-` read a blank operand as 0; only a division keeps a blank** (seen live 2026-11-20):
`1 - ([A] / ZeroToNull([B]))` read 1 where B is 0, and `[A] - [C]` read [A] where the conditional metric C
had no rows; `[A] / [C]` stayed blank. For `1 - [A] / [B]`, divide last:
`(ZeroToNull([B]) - [A]) / ZeroToNull([B])` — **verified live 2026-11-21 (scratch probe 9)**: over 907 groups,
`1 - [ratio]` read 1 on all 852 where the ratio was blank, while the divide-last form stayed blank there and
equalled `1 - [ratio]` exactly on the other 55; the same held by a parent attribute (groups with no data blank,
others equal) and with no GROUP BY. A difference of two metrics that can each be blank has no arithmetic fix:
describe which groups read the other side. The warning (`compound_constant_warnings`) shows in the plan check
and in `create-compound-metric`'s output (`warnings`); a `+` / `-` that is the numerator of a division by one
of its own operands (the divide-last form) is not warned.

**4. A filter drops the referenced fact metric's level rule.** A conditional metric (§0c) over a fact metric
that carries `last_in_fact` on `[Period]` evaluates over every qualifying row: repeated post-exit rows were
summed (4× and 8× the true amount). Fix: put the period unit on the conditional metric itself —
`dimty.dimtyUnits = [report_base_level, {"dimtyUnitType":"attribute","target":{<Period ref>},"aggregation":"last_in_fact","filtering":"apply","groupBy":true}]`
in both the create (a) and the bind (c) bodies. Query-time; no republish.

**5. Nested level metrics ignore conditional filters — do not combine them.** An embedded filter on
`Sum(Max([M]) {~+,[Entity]+}) {~+}` was ignored (the unfiltered total came back). Nesting over a conditional
metric, `Sum(Max([Conditional]) {~+,[Entity]+}) {~+}`, returned the conditional metric's own report-level
value (no per-entity aggregation). Use rule 4 instead.

**6. Multi-condition embedded filters work.** `qualification.tree =
{"type":"operator","function":"and","children":[<predicate_element_list>, <predicate_element_list>, ...]}`
(verified with 2 and 3 children; each child is the §0c (b) element-list predicate).

**6b. Range conditions.** A child (or the whole tree) can be a range on the attribute's ID form, as Studio saves it
(read back 2026-12-12 and 2026-12-14; the metrics' values checked live):
`{"type":"predicate_form_qualification","predicateTree":{"function":"between","attribute":{...},
"form":{"objectId":"45C11FA478E745FEA08D781CEA190FE5","subType":"attribute_form_system"},
"parameters":[{"parameterType":"constant","constant":{"type":"date","value":"2026-01-01"}}, {... "2026-12-31"}]}}`;
`greater_equal` takes one parameter. `create-conditional-metric --range <attribute> between <from> <to>` (or ge, gt,
le, lt, eq) writes it. Verified live (2026-12-15, one tenant: created through REST, equal to a WHERE in SQL, shown
without a republish): between, ge, gt and le on dates; between and eq on integers; two ranges ANDed; a range with an
element list; and a range on an attribute of another table, which filters through the entity both tables share. The
dry run lists any other pair under `not_yet_verified_live`.

**6c. Don't Sum a count.** A fact metric whose own function is count (over a key column) must be counted again:
`Sum({Count Metric})` reads blank in every group, and a ratio over it reads 0, which looks like an answer (live
2026-12-15; with Count the same metric matched SQL). `create-conditional-metric` uses Count by default over
such a source and refuses Sum or Avg. In SQL it is the other way round for a derived count (a conditional or
distinct count): `SUM("<metric>")` per group reads right and `COUNT("<metric>")` reads 1 per group, flat or in a
subquery; over a count fact metric both read right (live 2026-12-15, one tenant; the fact metric on two). One
assessment saw SUM of a count fact metric read 1 per group inside a filtered subquery: compare with a flat query.

**6d. A level must hold the value's whole grain.** With a value stored per customer and survey, `Max(...)
{~+,[Customer]+}` takes the largest value and the largest weight across surveys separately, so a weighted average is
wrong in any report that doesn't split by survey (live 2026-12-10: 86.3 against 83.3 in SQL; per survey both were
right, so tests that filter one survey pass). `{~+,[Customer]+,[Survey]+}` matched SQL in every shape, also when
written by `create-weighted-average` with two `--entity-attribute` (2026-12-15).

**7. Compound join type.** Tree compounds accept `"formulaJoinType": "outer"` in the POST/PUT body (read-back
shows `formulaJoinType`; the default is `default`). With the default, a row whose operand has no data
disappears from the result unless a plain metric is also on the query (a pool with no events vanished from a
loss-by-pool query). In compound arithmetic a blank operand evaluates as 0 (`A − blank = A`; `X / blank`
stays blank). A group with no rows for ANY metric on the query still drops — keep a base count (entity count)
on comparison queries.

**8. Delete.** `DELETE /api/model/dataModels/{mid}/metrics/{metricId}` inside a changeset deletes a derived
metric (verified, including conditional metrics with embedded filters). Delete dependents first.

**9. "Latest period" for point-in-time metrics (in-memory models).** `last_in_fact` AND `last_in_relationship`
on `[Period]` both resolved "latest" per report group among the rows that pass the metric's filter — even
after the period attribute was given a separate lookup table (`attributeLookupTable` = the period table,
`autoDetectLookupTable: false`; read-back confirmed `{~+,>[Period]+}` for lookup vs `{~+,>|[Period]+}` for
fact). A status metric (e.g. "entities in status S") with no period on the query therefore shows, per group,
the last period in which that group had an S row — silently wrong. Workaround: a latest-period flag column on
the period lookup table (`Y` on the newest period, refreshed with the data) and descriptions that tell
consumers to filter on it. A metric that should always read the latest period can embed `flag = Y` in its own
filter (rule 6), e.g. `Avg<UseLookupForAttributes=False>([attribute:<numeric attribute>]) {~+}` filtered to
`<event flag> = Y AND <latest flag> = Y` averages once per entity. Possible engine defect: classic ending-lookup
semantics would return the period table's last period for every group.

**Runnable** (`skills/build-mosaic-model/scripts/build_mosaic.py`): `create-conditional-metric --count-attribute <Entity>`
(rule 3, distinct count), `--source-metric <M> --function Count` (rule 3, counts rows and keeps a level rule),
`--level-rule last|first --level-attribute <Period>` (rule 4), repeatable `--and <attribute> <values...>` (rules 6
and 9); `create-compound-metric --join outer` (rule 7); `delete-derived-metric` (rule 8; lists the derived
metrics that refer to the target and refuses unless `--force`); `create-level-metric --source-metric <M>
--entity-attribute <Entity>` (rule 1, once-per-entity amount; `--inner`/`--outer` default `Max`/`Sum`, format
defaults to the fact metric's); `create-weighted-average --value-attribute <A> | --value-metric <V>
--weight-metric <W> --entity-attribute <Entity>` (repeat `--entity-attribute` for rule 6d; the dry run names the
attributes on the value's table that the given ones don't determine) (rule 2: creates the numerator and denominator helpers, then
their ratio with an outer join, one changeset each, and names any helpers already created if a later step
fails). Each takes `--dry-run`.

## 0e. Time-shift metrics (Mosaic time transformations): how they read (verified live 2026-11-17)
Mosaic's "previous period" and "period to date" metrics are DERIVED metrics whose formula calls a time
transformation function over a date attribute that has time attributes: `PreviousDay | PreviousWeek |
PreviousMonth | PreviousQuarter | PreviousYear (<date attribute>, <periods>, <metric>)` and `MonthToDate |
QuarterToDate | YearToDate (<date attribute>, <metric>)` (Strategy One Dec 2025 - Mar 2026). They are NOT the
classic project-level transformation object (`/api/model/transformations`) that `create-transformation` /
`attach-transformation` build; those stay classic-only and unverified. Studio writes, for example,
`Sum(PreviousMonth({Order Date} (ID),1,Sales))`: the base date attribute's ID form (not the interval
attribute), the period count, the base metric, wrapped in an outer Sum. The service shows that form under its own name: an
ID form called "Order Date ID" reads back as `({Order Date ID})` (seen live 2026-12-30; the metric is the same).

Read live through the connector on a scratch model (in-memory) whose date attribute had only REST-added
month/quarter/year time attributes (no day or 15-minute interval), with a Studio-built PreviousMonth metric:
- Grouped by the date's `(month)__id`: each month returns the previous month's value, across year ends, also
  for a month range (the first month reads the month before the range), for one month filtered AND grouped,
  and with the date's (year) added beside the month.
- **Silently wrong:** with no grouping it returns the UNSHIFTED total. Grouped by ANOTHER date attribute
  instead of its own (one mapped 1:1 to it by an attribute relationship) it returns each row's UNSHIFTED value.
  In the re-check the other date was a PARENT of the shifted date (attribute relationships: the shifted date is
  the child of two other month keys and a latest-month flag); grouping by a parent leaves the metric unshifted.
- The base date attribute itself: with no attribute relationships in the model it repeated one wrong constant on
  every row; after relationships were added it returned the right previous-month values, but a filter on the
  month (or on the base date) then also restricts the shifted month: grouped by the base date and filtered to
  202001-202002, 202001 read blank, where grouped by (month) it read 201912's value. Group AND filter by the
  period attribute, never the base date (Strategy's docs say the same).
- **Without the month in GROUP BY** it is UNSHIFTED (no error) unless the query narrows the date itself: no
  grouping, grouped only by other attributes (a deal), by a parent date, and a latest-period flag (= Y) with no
  month grouped all return the current period's value (a ratio over it reads a plausible 1, or 0 for a
  difference). It reads BLANK instead when grouped by a coarser period of the same date (year, quarter) or with
  that month filtered but not grouped. (Latest flag without the month: re-checked on the scratch model and
  reported on a test model, 2026-11-17.)
- **With the month in GROUP BY** it is right, except BLANK with a filter only the current month satisfies (a
  latest-period flag = Y) or grouped with another attribute whose value changes from month to month (the shifted
  month keeps that attribute's value, so finds no rows); a base-date filter blanks a range's first month.
- Ratios in SQL over it (`SUM(x) / SUM(prev)`) work row by row, and so does a GOVERNED compound over it
  (`[Sales] / [prev metric]`, `join: outer`, built by `create-compound-metric`): right by month, 1 (unshifted)
  with no grouping or grouped by a parent date, blank where the time-shift metric is blank.
So a time-shift metric's description must say: group (and filter) by the date's month (or the function's
period); never read it as a total or by deal alone, which return unshifted values; no latest-period filter.
`plan` attaches this as the step's risk, and the bank SQL check refuses a query that doesn't group by the period.
**How Studio stores it (captured 2026-11-17).** Tokens: `Sum` `<UseLookupForAttributes=False>` `(`
`PreviousMonth` (function objectId `B73B646EAF134F989008DFBC7272EDB4`) `(` the date as an `object_at_form` token
(`[Date]@ID`, target the base attribute, `attributeForm` the system ID form `45C11FA4...`) `,` `1` (integer)
`,` the metric (`object_reference`) `)` `{~+}` `)` `{~+}` end_of_text; dimty `report_base_level`. The tree
nests three embedded objects (Sum agg_metric → report-level metric → `previous_month` operator with a
`form_shortcut`, an int32 constant and the metric). When the metric was created, the date attribute gained
hidden Day and Week time attributes (dates given time attributes by a Studio publish have them too; `add-time-attributes`
never adds them). `build_mosaic.py create-time-shift-metric` posts exactly these tokens (checked token for token
against the capture) and requires the date's Day interval and the function's own interval.

**REST create verified live (2026-11-17, in-memory scratch model):** `create-time-shift-metric` (one POST with these
tokens in a changeset, then commit and re-certify) built a metric whose read-back formula and connector values
matched the Studio-built one in every case above (38 months, edge cases identical). No republish needed.
The read-back text braces a metric name that isn't one word (`...,1,{net sales (cumulative)}))`) and leaves a
one-word name bare (`...,1,Sales))`); the command compares without braces (a test model's multi-word source first
failed this check after a good create, 2026-11-17).
A time shift over a CONDITIONAL (filtered) source metric read right grouped by month on a test model
(2026-11-17, checked by the test chat: each month equal to its source's previous month).
**More functions and `--replace` (verified live 2026-11-17, scratch model; data where each month's value is
month x 10,000 + year, so every expected value is exact):**
- `PreviousYear` and `YearToDate`, created through REST with NO function objectId in their tokens (the service
  resolves the name), read back as `Sum(PreviousYear({Date} (ID),1,M))` / `Sum(YearToDate({Date} (ID),M))`.
- PreviousYear is right grouped by month (the same month a year before), by quarter and by year (the year
  before's totals). YearToDate is right by month (running sum restarting each January), by quarter (the year's
  running total) and by year (the full year), and reaches past a month filter (a range starting in March still
  sums from January). With no grouping both return the plain total, like PreviousMonth.
- `--replace` on a time-shift metric (2 → 3 periods back) kept the objectId; values moved to 3 months back.
So the bank check accepts a Previous<P> metric grouped by its period or a calendar period nested in it (year:
quarter, month; quarter: month), and a <P>ToDate metric by its period or any finer one.
Not yet verified: PreviousDay / Week / Quarter and Month / QuarterToDate (`check` refuses them; the command needs
`--unverified-ok`), live (not in-memory) models, and a time shift over other derived sources (compound or level
metrics; Strategy documents simple aggregates only, and unsupported cases can return null or partial values with
no error). The command warns when the source is derived.

## 0f. Constants in compound metrics (verified live 2026-11-18, two tenants)

A numeric constant multiplying a fact metric inside a ratio breaks the plain ungrouped read:
`(100 * {A}) / {B}` and `({A} * 100) / {B}` fail `SELECT SUM("<metric>") FROM <model>` (no GROUP BY) with
MOSAIC_INTERNAL "Invalid node. Output column dependencies ([sum::[double]]) not in source plan output ([])".
Grouped queries, `AVG(...)` and `CAST(SUM(...))` read it. `100 * [ratio metric]` and `100 * ({A} / {B})` work
ungrouped and return the same values grouped. A constant in a subtraction over compounds (`1 - (...)`, an annualized rate)
works. Reported to the user as a Mosaic planner defect (probe 5, 2026-11-18, scratch model, two tenants; first seen
on a percentage-points metric).

**But a constant times a blank reads 0** (probe 6, 2026-11-18, scratch model, 25 metrics; first seen in a verify round).
`100 * [ratio]` and `100 * ({A} / ZeroToNull({B}))` read 0 in groups where the ratio is blank (B = 0),
with join outer, inner or default alike: the join type doesn't change it. On the model where it was seen, groups with a zero
denominator read 0 instead of blank.

| Form (A, B fact or compound metrics) | Zero-denominator group | Real 0 (A = 0) | Ungrouped SUM |
|---|---|---|---|
| `{A} / ZeroToNull({B})` (no constant) | blank | 0 | works |
| `(100 * {A}) / {B}`, `({A} * 100) / {B}` | blank | 0 | **fails** (probe 5) |
| `100 * [ratio]`, `100 * ({A} / ZeroToNull({B}))` | **0** | 0 | works |
| `{A} / ({B} / 100)` | blank | 0 | **fails** |
| `ZeroToNull(100 * [ratio])` | blank | **blank** | works |
| **`{A} / (ZeroToNull({B}) / 100)`** | blank | 0 | works |

Use `[A] / (ZeroToNull([B]) / 100)` for a percentage in points: the only form that keeps blank groups
blank and real zeros 0 and reads ungrouped. Its values equal `100 * [ratio]` everywhere else (by year:
191.804, 659.101, ...; total 2,169.099). The failing shapes have a constant applied straight to a metric
inside a ratio; wrapping that metric in ZeroToNull avoids the defect. `create-compound-metric` takes
`ZeroToNull(...)` and `NullToZero(...)` (tree function `zero_to_null`, verified: read back as
`ZeroToNull({...})`), and `check --findings` warns on the other shapes.

Seen again 2026-11-23 on a third, unrelated model (a ratio of two sums times 100, a multi-fact query grouped by
an entity under a filter): every entity the filter left without data read 0, not blank, while the same ratio
without the constant read blank. `probe` now applies these rules (and rule 3b's `+` / `-`) to the model's own
compound metrics, from their formulas as `get_semantics` shows them (`compound_from_display`), with no query.

## 1. Compound metric — ratio of two metrics

User example: `Avg({Competitor Lowest Price USD}) / Avg({Market Average Price USD})`.

Shape:
- No `fact` block, no top-level `function`.
- `expression.text` is the human formula; `expression.tokens` is the parsed tree.
- Every aggregate wraps its argument with an inline VLDB property `<UseLookupForAttributes=False>` — the UI injects this automatically. Our helpers currently don't.
- Dimty has the `{~+}` report-base-level marker only; no extra dimensions.
- `function` is `null` at the metric level — aggregation is inside the tokenized expression.

Key token sequence:
```
function:"Avg" → character:"<" → identifier:"UseLookupForAttributes" → function:"=" → boolean:"False" → character:">" →
character:"(" → object_reference:{Competitor Lowest Price USD, subType:"fact_metric"} → character:")" →
character:"{" character:"~" character:"+" character:"}"   ← the "report base level" end-of-metric marker
→ character:"/"   ← operator
→ function:"Avg" → ... → object_reference:{Market Average Price USD} → ... → "{~+}"
→ end_of_text
```

Full body (abbreviated):
```json
{
  "information": {"name": "Competitor to Market Price Ratio", "subType": "metric"},
  "expression": {
    "text": "Avg({Competitor Lowest Price USD}) / Avg({Market Average Price USD})",
    "tokens": [
      {"type": "function", "value": "Avg", "target": {"objectId": "8107C31DDD9911D3B98100C04F2233EA", "subType": "function", "name": "Avg"}},
      {"type": "character", "value": "<"},
      {"type": "identifier", "value": "UseLookupForAttributes"},
      {"type": "function", "value": "="},
      {"type": "boolean", "value": "False"},
      {"type": "character", "value": ">"},
      {"type": "character", "value": "("},
      {"type": "object_reference", "value": "[Competitor Lowest Price USD]", "target": {"objectId": "<metric id>", "subType": "fact_metric"}},
      {"type": "character", "value": ")"},
      {"type": "character", "value": "{"}, {"type": "character", "value": "~"},
      {"type": "character", "value": "+"}, {"type": "character", "value": "}"},
      {"type": "character", "value": "/", "target": {"objectId": "8107C313DD9911D3B98100C04F2233EA", "subType": "function", "name": "/"}},
      {"type": "function", "value": "Avg", "target": {"...": "..."}},
      {"type": "character", "value": "("},
      {"type": "object_reference", "value": "[Market Average Price USD]", "target": {"objectId": "<metric id>", "subType": "fact_metric"}},
      {"type": "character", "value": ")"},
      {"type": "character", "value": "{"}, {"type": "character", "value": "~"},
      {"type": "character", "value": "+"}, {"type": "character", "value": "}"},
      {"type": "end_of_text", "value": ""}
    ]
  },
  "dimty": {"dimtyUnits": [{"dimtyUnitType": "report_base_level", "aggregation": "normal", "filtering": "apply", "groupBy": true}], "excludeAttribute": false, "allowAddingUnit": true},
  "format": {"values": [
    {"type": "number_category", "value": "0"},
    {"type": "number_format", "value": "#,##0.0000;(#,##0.0000)"},
    {"type": "number_currency_position", "value": "0"},
    {"type": "number_currency_symbol", "value": "$"},
    {"type": "number_decimal_places", "value": "4"},
    {"type": "number_negative_numbers", "value": "3"},
    {"type": "number_thousand_separator", "value": "true"}
  ]}
}
```

### Well-known function objectIds (useful for building tokens)

| Function | objectId (verified) |
|---|---|
| Sum | `8107C31BDD9911D3B98100C04F2233EA` |
| Count | `8107C31CDD9911D3B98100C04F2233EA` |
| Avg | `8107C31DDD9911D3B98100C04F2233EA` |
| `/` | `8107C313DD9911D3B98100C04F2233EA` |
| Concat | `6F7DF5FF449111D5BEA300B0D01A55EF` |
| ApplySimple | `8107C340DD9911D3B98100C04F2233EA` |

These are platform-wide constants (same across tenants, verified earlier in the tutorial env).

## 2. Conditional metric — fact metric with embedded filter

User example: `Sum({ESG Score})` scoped to `Product Category IN (Region A, Region B, Region C)`.

Shape:
- `expression.text` = just the unfiltered aggregate (`Sum({ESG Score})`).
- The filter lives in a separate `conditionality` block AND is inlined into the expression tokens as an `object_reference` with `isEmbedded:true`.
- `expression.tokens` appends `< <embedded-filter-ref> >` at the end to show the filter binding.

```json
{
  "information": {"name": "ESG Score (Region A)", "subType": "metric"},
  "expression": {
    "text": "Sum({ESG Score})",
    "tokens": [
      {"type": "function", "value": "Sum", "target": {"objectId": "8107C31BDD9911D3B98100C04F2233EA", "subType": "function"}},
      /* <UseLookupForAttributes=False> property tokens */
      {"type": "character", "value": "("},
      {"type": "object_reference", "value": "[ESG Score]", "target": {"objectId": "<fact metric id>", "subType": "fact_metric"}},
      {"type": "character", "value": ")"},
      /* {~+} report-base-level marker */
      {"type": "character", "value": "<"},
      {"type": "object_reference", "value": "", "target": {"objectId": "<embedded-filter-id>", "subType": "filter", "isEmbedded": true}},
      {"type": "character", "value": ">"},
      {"type": "end_of_text"}
    ]
  },
  "dimty": {"dimtyUnits": [{"dimtyUnitType": "report_base_level", ...}]},
  "conditionality": {
    "filter": {"objectId": "<embedded-filter-id>", "subType": "filter", "isEmbedded": true},
    "embedMethod": "report_into_metric_filter",
    "removeElements": true
  },
  "format": {"values": [...]}
}
```

- `conditionality.filter.isEmbedded:true` means the filter is scoped to this metric only (not a reusable top-level filter object).
- `embedMethod:"report_into_metric_filter"` is the UI default. The spec enum (`ms-Conditionality.embedMethod`) is exactly `both_filters_together` / `report_into_metric_filter` / `metric_into_report_filter` (corrected 2026-10-05; the `report_intersect_metric_filter` / `replace` values listed here before do not exist).
- `removeElements:true` means "ignore attribute qualifications from the report context when this filter applies" — removes outer report filters on the qualified attribute.

**Building the embedded filter:** superseded by §0c. The filter is created under the metric itself (`POST .../metrics/{metricId}/embeddedObjects`), not through the model's `/filters` endpoint, and create → embed → bind fits in ONE changeset. Do not follow the earlier note here (separate `/filters` POST, then the metric in a second changeset) — it is not the verified path.

## 3. Level metric — aggregate at a specific attribute level

User example: `Sum({Patent Count})` aggregated at Product Category level (total patents per category, independent of the report grain).

Shape:
- `expression.text` is the aggregate (`Sum({Patent Count})`).
- The level attribute appears INSIDE the `{~, <attr>+}` marker in the tokens — not as a separate dimty entry.
- `dimty.dimtyUnits[]` has TWO entries: `report_base_level` PLUS an `attribute` unit pointing at Product Category.

```json
{
  "information": {"name": "Product Category Patent Count", "subType": "metric"},
  "expression": {
    "text": "Sum({Patent Count})",
    "tokens": [
      {"type": "function", "value": "Sum", "target": {"...Sum..."}},
      /* <UseLookupForAttributes=False> */
      {"type": "character", "value": "("},
      {"type": "object_reference", "value": "[Patent Count]", "target": {"objectId": "<fact metric id>", "subType": "fact_metric"}},
      {"type": "character", "value": ")"},
      {"type": "character", "value": "{"},
      {"type": "character", "value": "~"},
      {"type": "character", "value": "+"},
      {"type": "character", "value": ","},
      {"type": "object_reference", "value": "[Product Category]", "target": {"objectId": "<attr id>", "subType": "attribute"}},
      {"type": "character", "value": "+"},
      {"type": "character", "value": "}"},
      {"type": "end_of_text"}
    ]
  },
  "dimty": {
    "dimtyUnits": [
      {"dimtyUnitType": "report_base_level", "aggregation": "normal", "filtering": "apply", "groupBy": true},
      {"dimtyUnitType": "attribute",
       "target": {"objectId": "<attr id>", "subType": "attribute", "name": "Product Category"},
       "aggregation": "normal", "filtering": "apply", "groupBy": true}
    ],
    "excludeAttribute": false,
    "allowAddingUnit": true
  }
}
```

- The `+` marker on the Product Category unit means "group by this attribute level".
- `aggregation:"normal"` is the default "aggregate rows at this level". The spec enum (`ms-DimtyUnit.aggregation`) is `normal` / `first_in_fact` / `last_in_fact` / `first_in_relationship` / `last_in_relationship` (the semi-additive choices). Grouping is the separate boolean `groupBy`, not an aggregation value (corrected 2026-10-05; earlier text listed `group_by` / `none`).
- `filtering: "apply" | "absolute" | "ignore" | "none"` (spec `ms-DimtyUnit.filtering`; there is no `ignore_warehouse` — corrected 2026-10-05) controls whether report filters restrict this metric's scope; semantics verified in §0b.

## The `{~+}` "report-base-level" token sequence

Every derived metric ends with a 4-char marker: `{` `~` `+` `}` (as four separate `character` tokens). This is the internal representation of "apply at report base level". Our helpers must emit this after the metric's main expression or the server rejects the tokens as incomplete.

Level metrics extend the sequence with `,` + attribute_ref + `+` before the closing `}`.

Transformation metrics would add a transformation_ref via the same pattern (to be captured).

## VLDB property inline marker: `<UseLookupForAttributes=False>`

The UI automatically wraps every aggregate function call (Sum, Avg, etc.) with this VLDB override. It tells the SQL engine "don't join through the attribute's lookup table just to aggregate this fact". For warehouse-efficient SQL this should usually be `False`.

Token sequence: `<` → `identifier:UseLookupForAttributes` → `function:=` → `boolean:False` → `>`. Six tokens, always in this order. Skipping this is probably fine for simple automation but will produce suboptimal SQL.

## Format tokens (fuller than the earlier memory)

**`number_category` enum (Modeling service, verified 2026-09-29 against a live tenant):**
`0`=Fixed, `1`=Currency, `2`=Date, `3`=Time, `4`=Percentage, `5`=Fraction, `6`=Scientific,
`7`=Custom, `8`=Special, `9`=General (7/8 per the official format samples; corrected 2026-10-05). An earlier version of this file said `2` = Currency and
`5` = Percentage — wrong: writing `2` for money makes the UI render the amounts as dates.

Verified recipes (the currency one renders everywhere, dashboard grids included):

| Kind | `number_category` | `number_format` | Also set |
|---|---|---|---|
| Currency | `1` | `"$"#,##0.00;"$"-#,##0.00` | `number_currency_symbol` = `$`, `number_decimal_places` = `2` |
| Percent (0–1 scale) | `4` | `0.0%` | `number_decimal_places` = `1` |

Currency exactly as the verified run wrote it:

```json
[
  {"type": "number_category", "value": "1"},
  {"type": "number_format", "value": "\"$\"#,##0.00;\"$\"-#,##0.00"},
  {"type": "number_currency_position", "value": "0"},
  {"type": "number_currency_symbol", "value": "$"},
  {"type": "number_decimal_places", "value": "2"},
  {"type": "number_negative_numbers", "value": "1"},
  {"type": "number_thousand_separator", "value": "true"}
]
```

Captured UI example — a ratio saved with category `0` (Fixed) plus the currency fields:

```json
[
  {"type": "number_category", "value": "0"},
  {"type": "number_format", "value": "#,##0.0000;(#,##0.0000)"},
  {"type": "number_currency_position", "value": "0"},
  {"type": "number_currency_symbol", "value": "$"},
  {"type": "number_decimal_places", "value": "4"},
  {"type": "number_negative_numbers", "value": "3"},
  {"type": "number_thousand_separator", "value": "true"}
]
```

Additional format fields observed beyond the earlier memory:
- `number_currency_position` (0 = prefix, 1 = suffix)
- `number_currency_symbol` (the symbol string)
- `number_negative_numbers` (enum: 1 = minus sign, 2 = red, 3 = parens, 4 = red parens)
- `number_thousand_separator` (`"true"`/`"false"`)

When building by script, take the category from the enum above — money written as `2` renders as dates. Plain counts and fixed decimals use `0` (Fixed), percentages `4`, currency `1`, scientific `6`.

## Takeaways for the build helpers

1. Use `/metrics` for compound/conditional/level metrics; keep `/factMetrics` for plain aggregates.
2. Always POST with `?showAdvancedProperties=true`.
3. Emit the `{~+}` trailer on every report-level token list (a level metric pinned at an attribute uses `{[Attr]+}` instead — §0b rule 3).
4. Wrap every aggregate with `<UseLookupForAttributes=False>` unless you know you want lookup-table joins.
5. For conditional metrics, follow §0c: create the metric, `POST .../embeddedObjects` for the filter, `PUT` the metric with the filter-bound tokens + `conditionality` — all in ONE changeset.
6. For level metrics, use an attribute-ONLY dimty plus the `{[Attr]+}` cluster (§0b rule 3); the UI's `report_base_level` + `{~+, [Attr]+}` shape evaluates at report grain. Use `filtering: "ignore"` for benchmarks (§0b).
7. Match the format.values fields to the metric's semantic category (money, percent, fixed decimal, etc.) with the verified `number_category` enum above.
8. On periodic-snapshot facts (§0d): once-per-entity amounts as `Sum(Max([M]){~+,[Entity]+}){~+}`; count entities with `Count<Distinct=True>([Entity])`, but count a FACT metric when a period level rule must apply; give a conditional metric its own period unit; never put a filter on, or nest over, a nested level metric.
9. Send `"formulaJoinType": "outer"` on every tree compound unless dropping rows with a blank operand is intended.
10. Before removing or replacing an attribute, list the derived metrics whose embedded filters reference it — they are deleted with it (`feedback_mosaic_gotchas.md`).
