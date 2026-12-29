---
name: build-mosaic-model
description: Build a Strategy Mosaic (MicroStrategy) semantic model from scratch against live warehouse tables. Use when the user asks to "build a mosaic model", "create a semantic model in Strategy", or provides a DB instance + schema + tables and wants a model wired up. Handles auth, warehouse-table discovery, model/table/attribute/metric creation, relationships, ACL, security filters, publish, and post-build edits via `scripts/build_mosaic.py` against the Strategy REST API. Kimball-first — expects star / snowflake / galaxy topology with conformed dimensions.
---

This is a pointer. The skill itself is in `skills/build-mosaic-model/SKILL.md`, from the root of this repo.

1. Read `AGENTS.md` at the root first: its routing says which skill comes before which, and its rules apply to all of them.
2. Then read `skills/build-mosaic-model/SKILL.md` and follow it. Its paths start at the root of the repo.
