---
name: strategy-distribution
description: Automate Strategy (formerly MicroStrategy) Distribution Services over REST — subscriptions (list, inspect, create email, file, cloud, cache and History List deliveries, send now, run status, prompts, bursting, owner, pause, delete), schedules, events and event triggers, transmitters, devices, contacts, contact groups, dynamic recipient lists and the History List, plus refreshing a Mosaic model on a schedule (a data_model subscription). Use it for "subscription", "schedule", "email a dashboard", "send now", "history list", "contacts", "event trigger", "refresh a model on a schedule", "who receives this report", "why didn't the email arrive" or "unsubscribe". Every call goes through strategy_api.py, validated against the tenant's own OpenAPI spec; sends wait for an explicit recipient check.
---

This is a pointer. The skill itself is in `skills/strategy-distribution/SKILL.md`, from the root of this repo.

1. Read `AGENTS.md` at the root first: its routing says which skill comes before which, and its rules apply to all of them.
2. Then read `skills/strategy-distribution/SKILL.md` and follow it. Its paths start at the root of the repo.
