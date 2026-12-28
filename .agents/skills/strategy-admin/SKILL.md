---
name: strategy-admin
description: Administer a Strategy (formerly MicroStrategy) environment over REST — users and user groups, security roles, privileges, SCIM provisioning, per-user API tokens, multi-tenant (tenant partitioning), license audit and compliance, vault connections, project settings and load status, and Intelligence Server / Library server settings (CORS and trusted origins, cookies, auth modes). Use it for "create users", "duplicate a user", "add user to group", "disable a user", "offboard", "assign security role", "grant privilege", "revoke privilege", "who has this role", "enable SCIM", "SCIM token", "API token for a service account", "tenant", "license audit", "compliance", "server settings", "project settings", "CORS", "allowed origins", "vault". Every call goes through the spec-validated strategy_api.py — reads first, writes are dry runs until --yes.
---

This is a pointer. The skill itself is in `skills/strategy-admin/SKILL.md`, from the root of this repo.

1. Read `AGENTS.md` at the root first: its routing says which skill comes before which, and its rules apply to all of them.
2. Then read `skills/strategy-admin/SKILL.md` and follow it. Its paths start at the root of the repo.
