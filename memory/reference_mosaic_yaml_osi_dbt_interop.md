---
name: Mosaic YAML / OSI / dbt interchange
description: Feature matrix + caveats for moving Mosaic semantic models in/out of Strategy as native YAML, OSI YAML, or Git — and how that bridges to dbt's OSI support.
type: reference
---
Use when the user asks to import/export a Mosaic model as YAML, round-trip semantics with dbt, or interoperate via OSI (Open Semantic Interchange). Verify status against the live `whats_new.htm` before promising GA — these features move fast.

## Three distinct portability surfaces (do not conflate)

| Surface | Direction | Status (updated 2026-10-05) | Creates a NEW model? | Where |
| --- | --- | --- | --- | --- |
| **Native Mosaic YAML** | export + restore | GA (Mar 2026) | **No — restore-only.** Help text: "Creating new models or modifying objects directly from a YAML file is not supported." | Library → Data pane → right-click model / Info icon → **Export to YAML file** / **Restore from YAML File** |
| **Git save/restore** | save + restore | GA (Mar 2026) | No — same restore semantics, Git-backed | Mosaic model menu → Git. Public REST: `POST /api/git/{gitIntegrationId}/backup`, `…/restore`, `…/history/retrieve` (Git Service tag) |
| **OSI YAML** (`.osi.yaml`) | import + export | **Out of the box since Strategy (July 2026)**; preview in June 2026 (corrected 2026-10-05) | **Yes — import materializes external semantics** | Framed around Snowflake OSI data; preserves model info between Snowflake ↔ Strategy. OSI itself was renamed **Apache Ossie** on entering the Apache Incubator (July 2026). |

- Native-YAML restore upload cap defaults to 10 MB (`modelservice.yaml.max-size-mb` in `modelservice.conf`).

### What "import/restore a YAML" actually creates (the crux — separate 3 layers)
1. **Physical substrate** = datasource connection (database instance) + the warehouse tables. **NEVER created by any YAML path.** The YAML *references* these; they must already exist and be connected in the target tenant. True for native YAML, OSI import, and `build-from-config` alike.
2. **Semantic layer** = attributes, metrics, relationships, hierarchies. This is what a YAML can carry/recreate.
3. **Model object** = the Mosaic container.

Per-path behavior:
- **Native YAML restore**: model object (3) must ALREADY exist — you right-click an *existing* model → Restore from YAML; it reverts/overwrites the semantic layer (2). You cannot hand-author a YAML to make a new model ("Creating new models or modifying objects directly from a YAML file is not supported"). Meant for backup/rollback/version-control, but see "Restore and publishing" below. Help page is silent on (1) but architecture makes it mandatory.
- **OSI import (out of the box since July 2026; preview before)**: can bring in an external semantic layer (2) and stand up model content, but maps onto EXISTING schema/data (1) — messaging is "map to existing schema attributes," "preserve" semantics Snowflake↔Strategy. Not a warehouse/connection provisioner.
- **The real from-scratch builders are NOT a YAML import**: Mosaic Studio (AI-assisted, auto-generates attrs/hierarchies/metrics from data) or the REST API / this repo's `build_mosaic.py` `build`/`build-from-config`. `build-from-config` takes a YAML *recipe* but executes live REST creates against tables that must already exist — it is a build script, not a portable model file.
- **REST endpoints exist as of 2026-08-17 (a Strategy ONE Cloud tenant, verified working):** native YAML = `POST /api/model/dataModels/{id}/export` (documented in openapi.yaml; requires `X-MSTR-MS-Changeset` header — open a non-schemaEdit changeset first; returns `application/yaml` ONLY with an explicit `Accept: application/yaml` request header — a JSON-defaulting session gets the same model as JSON, verified 2026-08-20 DevOpsCo export; both endpoints honor the header, YAML bodies open with a `---` doc marker so the `version:` line is line 2). OSI = `POST /api/model/dataModels/{id}/osi/export` — found by probing after the UI grew an 'Export to OSI YAML File' action. Corrected 2026-10-05: not absent from the spec — the 2026 spec lists it as **internal** (tag Model Server) in the templated form `POST /api/{service}/dataModels/{dataModelId}/osi/export`, next to `POST /api/{service}/dataModels/osi/import` ("import data model from OSI"; it takes no model id, so it presumably stands up a new model — not exercised); `{service}` = `model` on the verified path. Internal = unsupported contract; re-check per release. Same changeset header; returns OSI **v0.1.1** (`semantic_model:` root — the dbt-ingestible version, NOT public OSI v1.0), byte-identical to the UI download, filename convention `<Model>-osi.yml`. Beware: `POST .../export?format=osi` silently returns NATIVE yaml (param ignored) — check the first line (`version: "1.1"` native vs `version: "0.1.1"` OSI). All five solutions-demo repo models exported both formats this way in one session. If automation is needed, run `openapi-search "yaml"` / `"osi"` / `"restore"` against the live tenant (needs creds) to find the model-service path, then wrap via `api-call`. The repo helper has **no** OSI/dbt/native-YAML command as of this writing — only `build-from-config` (its own private YAML schema, builds via live REST against warehouse tables, not a portable definition file).

## Restore and publishing (live, 2026-12-23)

**A model restored from its own YAML could not be published.** Two models, one Strategy ONE Cloud tenant:
- A `saveAs` copy published from Studio. Its YAML was exported, a metric added and a description changed, then the YAML restored (HTTP 204, committed). Both changes were undone. After that REST and Studio publish both failed with `-2147212544` ("Parallel mode report execution has stalled").
- A model restored two days earlier, by hand, can't be published either.
- **The only difference left in the JSON export:** the restore had put an empty `sparkDataType: {}` on every column of the database tables (76 columns of 11 tables). The YAML doesn't hold that key. File-based tables, whose types are filled in, were left alone. The second model has the same empty types.
- **Not proven:** that the empty types cause the failure. Sending the tables back without the key changed nothing: a table GET doesn't show it, and all 76 stayed. The same PATCH turned the data type of three fact metrics from integer to text, so don't repeat it.
- **Not tested:** filling the types in the YAML before the restore, a restore through Git, other tenants, a model with file-based tables only.
- **To check a restore**, compare JSON exports with empty objects and lists kept. A comparison that drops them reports "identical" here.
- **Way back that worked:** reverse each edit from a record of the old values (delete the metrics created, write the old names and descriptions back). 56 changed values came back and the export matched, but for the order of four attributes in one table's list. For anything larger, keep a `saveAs` copy that was seen to publish.

## dbt side of OSI (the bridge has a gap)

- OSI spec itself is **YAML** (`.osi.yaml`; the spec is JSON- and YAML-based); v1.0 finalized ~2026-01-27. Top-level: `semantic_model` (containers) → `datasets` (fact/dim) → `fields`/`dimensions`, `measures`/`metrics`, `relationships`. Original repo: github.com/open-semantic-interchange/OSI; since entering the Apache Incubator in July 2026 the project is **Apache Ossie** (github.com/apache/ossie) — same standard, new name. Strategy joined the OSI working group Dec 2025.
- **dbt currently CONSUMES OSI, as JSON not YAML**: docs say OSI documents are `.json` files, versions **0.1.0 / 0.1.1 only**, placed in an `OSI/` dir (or `osi-paths` in `dbt_project.yml`), parsed on `dbt compile`/`dbt run`. Dataset sources must resolve to dbt **models** (not sources/seeds/snapshots). Unsupported constructs → warning `I078`, parsing continues. Output lands in `semantic_manifest.json` / `osi_document.json`.
- **dbt does NOT document an OSI export** of its native (MetricFlow) semantic models. So a clean `dbt → OSI → Strategy` round-trip is not first-class: you either hand-author/convert the OSI doc, or go through Snowflake as the hub (Strategy's import is explicitly "Snowflake OSI data").
- **Version/format mismatch is the real trap**: public OSI is YAML v1.0; dbt ingests JSON v0.1.x. Expect to convert format AND down/up-level the version when bridging.

## Practical routing today

- **Strategy → dbt**: export OSI YAML from Strategy (out of the box since July 2026) → convert to OSI 0.1.x JSON if needed → drop in dbt `OSI/` → `dbt compile`.
- **dbt → Strategy**: no native dbt OSI export → author/convert an OSI YAML (commonly via Snowflake as hub) → import into Strategy (out of the box since July 2026; REST `POST /api/model/dataModels/osi/import` is internal).
- **Strategy ↔ Strategy backup/migration**: a `saveAs` copy is the way back that is known to publish; native YAML or Git restore only after a trial on a copy ("Restore and publishing" above) (GA; Git via the public `/api/git/{gitIntegrationId}/backup|restore` endpoints), not OSI.
- See `reference_strategy_design_transition.md` (YAML/Git lifecycle as a first-class success criterion) and `reference_strategy_openapi.md` for the endpoint-discovery path.
