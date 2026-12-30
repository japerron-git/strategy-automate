---
name: Mosaic MCP tools and how they relate to the REST helpers
description: The tenant's two MCP servers (Mosaic, Agents), the Mosaic tools over certified content (Mosaic models plus classic cubes/reports/datasets), calling them from scripts with the same single sign-on, and where REST takes over.
type: reference
---
**Two MCP servers per tenant** (verified 2026-10-05): the **Mosaic** MCP server at `{host}/collaboration/mcp/mosaic` (the tools below) and the **Agent** MCP server at `{host}/collaboration/mcp/agent` (Strategy AI agents). Both sign in through OAuth at `{host}/collaboration`; each token is scoped to one server. The host-root `/.well-known/oauth-protected-resource` names only the Agent server — discover the Mosaic one from its own 401 challenge or `{host}/collaboration/.well-known/oauth-protected-resource/mcp/mosaic`.

**Mosaic MCP server:** tools appear under a per-user prefix (`mcp__<server>__`); read-only over **certified** content — published is not enough (corrected 2026-10-05).
- `get_projects` — list Strategy projects the user can access.
- `get_models` (older servers: `get_mosaic_models`) — lists **certified** content only, typed `Mosaic Model` or `Other Model`. `Other Model` = governed classic content — Intelligent Cubes, reports and datasets from classic projects (verified 2026-10-05: a classic tutorial project lists only `Other Model` rows, and `get_semantics` + `query` work on them). `only_mosaic_models=true` filters to Mosaic. A published but uncertified model is missing from the list; classic cubes also need AI enablement (`POST /api/cubes/dumpcubes`, status `POST /api/v2/bots/cubes/status`).
- `get_semantics {project, model}` — attribute + metric list for one model (the shape the benchmark scripts embed in system prompts). On a model enabled for AI it shows generated descriptions and no metric formulas; `SHOW COLUMNS FROM "<model>"` has the model's own of both (live 2026-12-23). Lookup is by model name and fails until the model is certified. To make a fresh build visible to MCP, run `build_mosaic.py certify --object-id <modelId>` (or `--certify` at build) after publish; until then use REST (`/api/model/dataModels/{id}/attributes` + `/factMetrics`) and direct Trino.
- `query {project, query}` — read-only Trino-compatible SQL; write/DDL is rejected with `MOSAIC_SQL_WRITE_REJECTED`. Include a `LIMIT` when exploring, never `SELECT *`, and wrap metrics in an aggregate when grouping. Avoid whole-model `COUNT(*)` probes on big models: the query can hit the job time limit (see `reference_strategy_sql_visibility.md`).
- **SQL shapes that change metric answers** (verified 2026-10-30/31 on an in-memory model; same question,
  different SQL, different numbers):
  - `COUNT(DISTINCT CASE WHEN … THEN <attr> END)` in the same query as metrics makes the engine evaluate every
    metric in that query over raw rows: level rules (`last_in_fact`, nested once-per-entity metrics) are lost and
    amounts inflate. Use governed count metrics (conditional `Count<Distinct=True>([Entity])`) instead of CASE.
    `CASE` in `GROUP BY` and `year(<date>)` in `GROUP BY` were fine.
  - Filters inside a subquery can be dropped silently; select the filter columns inside the subquery and filter
    in the outer `WHERE`. A join of two filtered subqueries returned too few rows with no error.
  - A group with no rows for any metric on the query is absent from the result (add an entity-count metric).
  - A count metric reads right with `COUNT("<metric>")` when it counts a table's column and with `SUM("<metric>")` when
    it is derived; the other form can read 1 per group, the number of groups, or the summed ids (table in
    reference_model_assessment.md, "Count metrics").
  - Newer servers may add `list_ontologies` and `resolve_columns_using_ontology`: a project's committed map from business
    concepts to columns. Optional: many tenants and projects have none, and a graph can cover other models than the one
    in hand (each column names its model). Its rule lines are filters someone wrote: test them against a governed metric
    before trusting either.
    **Which models a graph covers** (live, 2026-12-30): `list_ontologies` doesn't say. `resolve_columns_using_ontology` does: every
    column carries its model's name and object id, and asked with `models: ["<model>"]` for metrics by name it returned all five of
    a covered model and `Columns (0)` for copies of it that the graph doesn't cover. A model that isn't listed is refused
    (`MOSAIC_MODEL_NOT_FOUND`); a project without a graph gets a sentence instead of columns.
  - `COUNT(*)` gave wrong values with some groupings; use a governed count metric.
  - **`COUNT(DISTINCT <key>)` counts the key in one table Mosaic picks** when several tables hold it (verified
    2026-12-17 on two tenants: 972 of 1,495 and 6,840 of 110,289, no error). The key's lookup table doesn't decide
    it, and a metric beside it, a filter on the key's own attributes or a GROUP BY don't change it; a filter on an
    attribute only another fact holds does. Use a governed count guided by a fact metric (`create-conditional-metric
    --count-attribute <key> --base-metric <metric>`), or name the fact in the query: `COUNT(DISTINCT CASE WHEN
    "<a fact metric>" IS NOT NULL THEN "<key>" END)` (right on both, several per query). A key one table holds counts
    right. On one tenant listing it through a function (`CAST`, `UPPER`, `||`) with no metric beside it does the same:
    select the bare column, or `CASE WHEN "<key>" IS NOT NULL THEN CAST("<key>" AS VARCHAR) END` (2026-12-17).
- **Form column names** (verified 2026-11-17/18, two tenants): `get_semantics` lists `<attribute>__<form>`, an
  alias the connector translates to the engine's `<attribute> (<form>)` everywhere except a GROUP BY written by name
  after its first item (MOSAIC_SQL_COLUMN_NOT_FOUND). `SHOW COLUMNS FROM "<model>"` through `query` lists the
  engine names with ids and descriptions; use them, or `GROUP BY 1, 2`. Details:
  `reference_model_assessment.md` "Connector behaviors".

**From scripts:** `skills/strategy-platform/scripts/strategy_mcp.py` signs in exactly like the MCP connector (OAuth 2.1 + PKCE through the tenant's single sign-on, dynamic client registration, refresh tokens in the OS secret store) and exposes `login`, `tools`, `call <tool> --args JSON` and `query --project P --sql S` (`--server mosaic` by default, `--server agent` for the Agent server). The token is scoped to the MCP server — REST ignores it — so REST scripts sign in with `strategy_auth.py` (`--auth-method sso` for the same SSO). See `reference_strategy_authentication.md`.

**Strategy REST:** no first-class MCP; every write and admin task goes through `$REPO/skills/strategy-platform/scripts/strategy_api.py` and the domain skills (Mosaic builds through `$REPO/skills/build-mosaic-model/scripts/build_mosaic.py`), signing in through `strategy_auth.py` with configuration from env vars (never stored credentials).

**Browser-automation MCPs** (Claude Preview, Claude in Chrome): useful to confirm something in the Library UI, never a substitute for REST — and never used to type a user's credentials.
