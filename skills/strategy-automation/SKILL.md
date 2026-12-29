---
name: strategy-automation
description: Automate Strategy (formerly MicroStrategy) environments from natural-language requests. Use for any Strategy REST, Mosaic semantic model, datasource/catalog, project/folder/object, report/dashboard/document, cube/cache, security/governance, user/group, subscription, migration, monitoring, AI agent, MCP or mstrio-py task. Classifies the request and routes it to the owning domain skill (admin, distribution, content, migration, ops, AI, modeling, validation) or to the spec-validated API tool that reaches every REST operation.
---

# Strategy Automation

Use this skill when the user asks to automate, inspect, build, modify, secure, publish, query, migrate, monitor, or administer anything in Strategy / MicroStrategy. The coverage goal is platform-wide automation wherever Strategy exposes an API, SDK, MCP, CLI, or reproducible hook; when no hook is verified, state the gap instead of improvising.

## First Move

Domain first: if the request plainly belongs to one skill in the tree below (admin, distribution, content, migration, ops, AI), open that skill now — `strategy_api.py describe <operationId>` also names the owner. The steps below are for modeling, ambiguous or broad requests.

1. Read `$REPO/memory/MEMORY.md`.
2. Identify the task family in `$REPO/memory/reference_strategy_automation_playbook.md`.
3. Read `$REPO/memory/reference_strategy_automation_coverage.md` for broad or audit-style requests, then classify coverage as wrapped helper, skill workflow, generic REST hook, specialized hook, captured fallback, or known gap.
4. Decide the product surface before choosing endpoints: classic project semantic layer/admin, Mosaic data model, runtime analytics, Push Data dataset, cube family, platform admin, or AI/agents. Read `reference_strategy_surface_matrix.md` for ambiguous attributes, metrics, prompts, filters, ACLs/object security, security filters, cubes, datasets, reports, dashboards, documents, users/groups, agents, or project-level requests.
5. When endpoint details matter, ask the tenant's own spec: `python3 skills/strategy-platform/scripts/strategy_api.py ops --tag <area> --search "<words>"` and `describe <operationId>` (it caches `{Library}/api/openapi.json?visibility=all`). `memory/reference_strategy_api_surface.md` maps every API area to its owning skill.
6. Sign in through `strategy_auth.py` (`--auth-method`, default `auto`; `sso` needs no password). Never write secrets to memory, skills, config, logs or command lines.

## Skill precedence (one-way — no loops)

This skill is the **NLQ classifier**. After classifying the surface, it hands off downward and does NOT take back control:

```
strategy-automation (this skill — classify)
  ├─► strategy-data-modeling (plan, Kimball-first)    ← all modeling work routes here
  │     └─► skills/build-mosaic-model/SKILL.md (build-mosaic-model)
  │           └─► strategy-validation (verify)
  ├─► skills/build-mosaic-model/SKILL.md directly     ← post-build edits on known-good plans; classic schema objects; datasources
  ├─► strategy-validation directly                    ← data-correctness checks, Test Center comparisons
  ├─► strategy-model-assessment ← how good is this model, what to fix, plan the approved changes, re-test a phase
  ├─► strategy-admin         ← users, groups, security roles, privileges, SCIM, tenants, license, settings
  ├─► strategy-distribution  ← subscriptions, schedules, events, contacts, history list
  ├─► strategy-content       ← reports, dashboards, documents, objects, folders, search, cubes, datasets, Library
  ├─► strategy-dashboard     ← build or rebuild a dashboard's pages and visualizations from a spec / screenshot
  ├─► strategy-migration     ← packages, migrations, project duplication, Git
  ├─► strategy-ops           ← monitors, jobs, caches, connections, telemetry, change journal, server scripts
  ├─► strategy-ai            ← agents, bots, questions, MCP readiness, Explorer, ontology
  ├─► create-unstructured-data ← documents/decks as agent knowledge
  └─► strategy-platform      ← sign-in, MCP client, and any single operation no skill wraps (strategy_api.py)
```

`strategy-data-modeling` does NOT route back here. Once a modeling task is classified, planning owns the handoff to build/validate.

## Tool Router

- **Domain first.** If the request belongs to one of the domain skills above, route there — each lists its workflows with exact `strategy_api.py call` commands, safety rules and field notes. Unsure which owns an endpoint? `strategy_api.py describe <operationId>` prints the owning skill.
- **Any semantic-model design / review / migration / cleanup:** route to `skills/strategy-data-modeling/SKILL.md`. That skill is Kimball-first and produces the model plan before any REST write. Do not re-implement modeling decisions in this skill.
- **Legacy-to-Mosaic migration:** `skills/strategy-data-modeling/SKILL.md` owns the plan. It will use `strategy_semantic_inventory.py` or `strategy_semantic_mine.py` for discovery, then hand off to `skills/build-mosaic-model/SKILL.md` for the build. Do not treat migration as a greenfield shared-column inference job unless no legacy semantic source exists.
- **Brand-new Mosaic model:** same — `skills/strategy-data-modeling/SKILL.md` plans, `skills/build-mosaic-model/SKILL.md` builds, `skills/strategy-validation/SKILL.md` verifies.
- **Direct post-build edits on a known-good model (rename, ACL change, single-metric format fix):** `skills/build-mosaic-model/SKILL.md` (build-mosaic-model) accepts those directly without re-planning.
- **Classic-to-modern modeling judgment:** read `reference_strategy_design_transition.md` before translating legacy project schema concepts into Mosaic/USL/AI-ready models.
- **Classic/project semantic-layer or admin workflows:** read `reference_strategy_legacy_semantic_admin.md` and the "Classic schema objects" section of `skills/build-mosaic-model/SKILL.md` (which owns these API areas); use top-level `/api/model/...` changeset endpoints for legacy objects and `/api/users`, `/api/securityFilters`, `/api/usergroups`, `/api/objects` for admin/member operations.
- **Deep classic semantic inspection:** read `reference_strategy_tutorial_semantic_field_study.md`; use `skills/build-mosaic-model/scripts/strategy_semantic_inventory.py` to inventory attributes, facts, metrics, filters, prompts, system hierarchy, user hierarchies, fact extensions, metric dimensionality/conditionality, and prompt/filter internals before cloning or modernizing.
- **Deep Mosaic semantic inspection / legacy↔Mosaic bridge:** read `reference_strategy_mosaic_field_study.md`; use `skills/build-mosaic-model/scripts/strategy_mosaic_inventory.py` to inventory every subtype-779 model (Mosaic models are the ones with extType 448) — tables, attributes, factMetrics, custom metrics, hierarchy, security filters, externalDataModels — and reference the classic→Mosaic translation matrix for object-by-object mapping. Use `/usr/bin/python3` where an Anaconda Python's older OpenSSL hangs on the tenant's TLS handshake.
- **Legacy-to-Mosaic discovery:** read `reference_strategy_legacy_to_mosaic_mining.md`; use `skills/build-mosaic-model/scripts/strategy_semantic_mine.py` to mine reports/documents into candidate tables or reverse from tables into attributes/facts/metrics/reports before building a Mosaic model.
- **Classic schema objects → Mosaic model (shortcut):** if the user says "build a Mosaic model from these attributes/facts/metrics", "port these schema objects to Mosaic", or supplies a list of Strategy object IDs (32-hex UUIDs) with object-type context, route to `skills/build-mosaic-model/scripts/build_mosaic.py build-from-schema-objects`. See `reference_mosaic_schema_object_import.md` for flags, changeset sequencing, batch behavior, and known limitations (ApplySimple, conditional filters, level metrics). Prerequisite: the user must supply attribute/fact/metric object IDs; run `strategy_semantic_mine.py` first if only report or table names are known.
- **Defensive wiring helpers — required reading for any custom relationship-wiring script:** `reference_mosaic_safety_helpers.md` indexes `mosaic_safety.py` (stateless: error-code parsing, expression builders, attributeLookupTable bulk-response readers, role-playing detection) and the stateful companions in `build_mosaic.py` (merge-aware `put_relationships_merged` backed by `mosaic_safety`, the `wire-relationships --dry-run` pre-flight validation, `post_build_validate_topology`, typed `open_cs`). Always close wiring scripts with `validate-topology --strict`. The relationship PUT is destructive — see the Relationships section of `reference_mosaic_rest_gotchas.md` before issuing one directly. Multi-FK-to-same-dim patterns: `feedback_mosaic_role_playing_dimensions.md`.
- **Security filters:** if no Mosaic data-model ID is in the request, treat it as a classic project security filter: create definition with `/api/model/securityFilters`, assign users/groups with `/api/securityFilters/{id}/members`. Use `/api/model/dataModels/{id}/securityFilters` only for Mosaic data-model security filters.
- **Attributes and metrics:** route by container. Classic/project objects use `/api/model/attributes|metrics`; Mosaic-contained objects use `/api/model/dataModels/{id}/attributes|metrics|factMetrics`; Push Data dataset attributes/metrics live in `/api/datasets` definitions.
- **ACL/object security:** classic object ACL uses `GET/PUT /api/objects/{id}?type=...`; Mosaic-contained object ACL uses `/api/model/dataModels/{id}/objects/{objectId}/acl`; security roles/privileges are separate from ACL and security filters.
- **Cubes/datasets:** read `reference_strategy_surface_matrix.md` ("Cubes and datasets"); Intelligent/OLAP cubes, Super Cube/MTDI Push Data datasets, DDA/MDX runtime cubes, and Mosaic models use different endpoint families.
- **Legacy-vs-Mosaic surface guard (must-read before any publish/refresh/execute write):** read `reference_mosaic_vs_legacy_surfaces.md`. **Hard rule:** before hitting `/api/cubes/...` or `/api/dataModels/{id}/publish`, classify the target via `GET /api/objects/{id}?type=3` → `subtype` + `extType`. 779 + extType 448 → Mosaic data model (publish per `reference_mosaic_publish_path.md` — ONE trigger per run, then poll `/publishStatus` to `completed` or Trino-probe before declaring success); 779 with another extType → data-import cube. 776 → classic Intelligent Cube (use `/api/cubes/...`). Never treat an unconfirmed 2xx as evidence a Mosaic model is published. `build_mosaic.py publish` routes by subtype + extType (`classify_object_surface()`); do not bypass it with ad-hoc `/api/cubes/*` calls.
- **Building a dashboard's content (pages, charts, KPIs, grids, filters, layout), or rebuilding one from a screenshot:** route to `skills/strategy-dashboard/SKILL.md` (`dashboard.py profile | check | build`). It needs a screenshot or the HTML behind an existing dashboard, not a markdown description alone.
- **Reports/dashboards/documents runtime:** read `reference_strategy_runtime_analytics.md`; create instances, answer prompts, apply runtime filters, then fetch/export results.
- **Library publications (who has which dashboard/document/report/agent, publish/unpublish, replay into a duplicated project):** read `reference_strategy_library_publications.md`; use `skills/build-mosaic-model/scripts/strategy_library_publications.py export` (read-only inventory, one row per object × user/group) and `replicate` (dry run unless `--apply`; additive, never unpublishes).
- **Platform admin:** `skills/strategy-admin/SKILL.md` (users, security, settings), `skills/strategy-distribution/SKILL.md` (subscriptions and schedules), `skills/strategy-migration/SKILL.md` (packages, migrations), `skills/strategy-ops/SKILL.md` (monitors, caches, project load/unload). Background: `reference_strategy_admin_platform.md`.
- **AI/Agent/Bot:** `skills/strategy-ai/SKILL.md`; background `reference_strategy_ai_agents.md`. The documented agent API is `/api/questions`; v2 bot management is internal in the spec.
- **Unstructured data / document upload for AI grounding:** route to `skills/create-unstructured-data/SKILL.md` — converts PPTX decks to Markdown (stdlib extractor) and creates nuggets via `POST /api/nuggets?type=unstructuredData` with status polling; also documents the delete path (`DELETE /api/objects/{id}?type=90`).
- **Validation/testing:** read `reference_strategy_validation_workflows.md`; do not run live write tests until the user signs off on the numbered workflows and cleanup behavior.
- **Assessing a live model ("how good is this model", "what should we fix", "plan the approved changes", "I applied phase 2", "blind test"):** route to `skills/strategy-model-assessment/SKILL.md`. It asks the model business questions, records the user's decisions, writes a plan the user applies phase by phase, and re-tests it.
- **Data-correctness validation (post-build, pre-ship):** route through `skills/strategy-validation/SKILL.md` and `reference_strategy_data_validation.md` (covers both the design-time 10-check suite and the runnable 5-query paired-query suite). Reference can be another Mosaic model, legacy/classic report, flat file, direct warehouse SQL, or a saved REST fixture — NOT Mosaic-to-Mosaic only. Required after every build per `feedback_mosaic_ship_bar.md` checklist item 8.
- **Drop-in ERDs, dictionaries, rosters, or legacy update briefs:** read `reference_strategy_intake_patterns.md`, normalize files to supported JSON/YAML/CSV/DBML/Mermaid/SQL formats, then resolve IDs before writing.
- **Any REST operation no skill wraps:** use the spec-validated tool (checks parameters and body, fills project / changeset / `Prefer` headers, gates writes behind `--yes`):
  ```bash
  cd "$REPO"
  python3 skills/strategy-platform/scripts/strategy_api.py ops --search "<words>"
  python3 skills/strategy-platform/scripts/strategy_api.py describe <operationId>
  python3 skills/strategy-platform/scripts/strategy_api.py call <operationId> -p name=value [--body @f.json] [--yes]
  ```
  Multipart operations take `--file FIELD=PATH` / `--form NAME=VALUE`. `build_mosaic.py api-call` is a raw probe only: it gates `DELETE` behind `--yes` but sends POST/PUT/PATCH at once, so use `call` for writes. A single validated call is still not a tested workflow — say so, and record a repeatable one in the owning skill.
- **Users and access targets:** use `resolve-users` before ACL/security/user writes; use `create-users` for roster dry-runs and `--yes` only when the user clearly wants creation.
- **Existing or legacy schema objects:** use `search-objects`, then `get-model-object --show-expression-as tokens|tree`, then `patch-model-object --before-out ... --yes` after reviewing the payload.
- **Certified-model semantic inspection/query:** use the Mosaic MCP tools when available (`get_projects`, `get_models`, `get_semantics`, `query`). They list and resolve certified content only — Mosaic models and governed classic cubes / reports / datasets (`Other Model`); for published-but-uncertified models use REST + direct Trino. Scripts reach the same server with single sign-on through `strategy_mcp.py`.
- **Sign-in / SSO / API tokens / "no password":** `strategy_auth.py` (`methods`, `login`, `status`, `logout`) and `memory/reference_strategy_authentication.md`.
- **Admin/read workflows with stable wrappers:** mstrio-py is acceptable for users/groups, security roles, schedules/subscriptions, caches, object search, and settings. Capture the equivalent REST path if it becomes a reusable workflow.
- **Unknown modeling payload:** `GET` a working object, clone/remap IDs, then `POST`/`PATCH` through Modeling Service.

## Operating Rules

- Prefer tenant-verified gotchas over public docs when they conflict.
- For classic/project workflows, do not automatically add `X-MSTR-IdentityToken`; `a verified Strategy Cloud tenant` showed it can break top-level Modeling Service reads with a false project error. Use identity token only when the selected surface/reference says it is required.
- For destructive operations, enumerate the target object IDs and ask once if the user did not explicitly request deletion/removal.
- Use changesets for Modeling Service writes, commit only after all referenced objects exist, and discard failed changesets.
- For schema/model writes, print or return the object URL, object IDs, and any skipped/failed operations.
- Keep durable lessons in `$REPO/memory/feedback_mosaic_gotchas.md` or a specific reference file.
- For platform coverage audits, update `$REPO/memory/reference_strategy_automation_coverage.md` and `$REPO/memory/reference_strategy_task_catalog.md` with any new wrapped helper, generic hook, specialized hook, captured fallback, or known gap.

## Memory Map

- Error-code index (grep first on any 4xx/5xx): `reference_strategy_error_codes.md`
- Kimball modeling foundations: `reference_data_modeling_foundations.md`
- Strategy schema object map: `reference_data_modeling_foundations.md` → Strategy schema objects
- Attribute design: `reference_data_modeling_foundations.md` → Attribute design
- Fact and metric design: `reference_data_modeling_foundations.md` → Fact and metric design
- Relationship design: `reference_data_modeling_foundations.md` → Relationship design
- Hierarchy design: `reference_data_modeling_foundations.md` → Hierarchy design
- Time modeling: `reference_data_modeling_foundations.md` → Time modeling
- Mosaic modeling pre-build playbook (sequence, changesets, publish gates): `checklist_strategy_automation_modeling_playbook.md`
- Model + data validation: `reference_strategy_data_validation.md`
- Environment and credentials: `reference_strategy_env.md`
- Raw REST spec usage: `reference_strategy_openapi.md`
- Every API area → owning skill, with coverage: `reference_strategy_api_surface.md` (generated)
- Sign-in methods, SSO, API tokens, MCP OAuth: `reference_strategy_authentication.md`
- Broad task routing: `reference_strategy_automation_playbook.md`
- Automation coverage contract: `reference_strategy_automation_coverage.md`
- Task-to-endpoint catalog: `reference_strategy_task_catalog.md`
- Drop-in ERD/dictionary/user-list/legacy-update intake: `reference_strategy_intake_patterns.md`
- Surface routing matrix: `reference_strategy_surface_matrix.md`
- Legacy/project semantic-layer and admin workflows: `reference_strategy_legacy_semantic_admin.md`
- Legacy-to-Mosaic mining + classic inventory / migration mapping: `reference_strategy_legacy_to_mosaic_mining.md`
- Tutorial semantic anatomy + legacy→Mosaic translation: `reference_strategy_tutorial_semantic_field_study.md`
- Mosaic portfolio inventory rules + legacy↔Mosaic bridge: `reference_strategy_mosaic_field_study.md`
- Classic-to-modern design transition: `reference_strategy_design_transition.md`
- Cube and dataset families: `reference_strategy_surface_matrix.md` ("Cubes and datasets")
- Runtime analytics/prompts/filters/exports: `reference_strategy_runtime_analytics.md`
- Platform administration: `reference_strategy_admin_platform.md`
- AI agents/bots/chats: `reference_strategy_ai_agents.md`
- Live validation suite: `reference_strategy_validation_workflows.md`
- Mosaic modeling payloads: `reference_mosaic_modeling_concepts.md`
- Mosaic build CLI: `reference_mosaic_build_skill.md`
- mstrio-py role: `reference_mstrio_py.md`
