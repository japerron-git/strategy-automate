# Replay mode: the connector without a sign-in

**Before you start: has `connect.py` been run, and did the user agree to the number of calls?** A session that merely has the
connector's tools is no reason for replay mode; a script that signs in needs none of this. Estimate with "Typical call counts"
below (a quick run on a model with 60 attributes and several facts: 200 or more without an export, fewer with one), tell the
user, and offer the other ways in. The connector's own instructions may cap the queries per request: that cap is meant for
answering one question. Say that an assessment goes over it, as part of the same question to the user.

Where `assess_model.py` can't sign in to the tenant (a cloud session, a locked-down machine) but the session has the Mosaic
connector, it runs in replay mode: it lists the connector calls it needs, you make them with the connector's tools and save
each reply, and the script reads the replies on the next run. Add `--replies <folder>` before the command:

```bash
python3 $S/assess_model.py --replies replies <command> <options>      # exit 3 = replies still needed, 0 = done
```

It works for every command that reads the model: `scope`, `relationships`, `roles`, `probe`, `join-paths`, `lookups`,
`check-lookup`, `check-descriptions` and `run`.

Loop until the command exits 0:

1. Read `replies/pending.json`. Each entry has `tool` (`get_semantics` or `query`), `arguments`
   (`project`, `model` or `query`) and `file` (where to save the reply).
2. Call the connector tool with exactly those arguments: do not edit the SQL.
3. Save the reply text **verbatim** to `replies/<file>`:
   - Keep the markdown table exactly as returned, including number formatting (`202,003`).
   - If the reply arrives in several text blocks, save them one after another in the same file.
   - If the tool returned an error, save `ERROR: <message>`. One exception: MOSAIC_SQL_COLUMN_NOT_FOUND for
     a column `get_semantics` lists, right after a publish or certify, can be the connector catching up
     (seen 2026-11-20: it worked a minute later). Wait a minute, call it once more, and save that reply.
4. Run the same command again.

Rules:
- Make several independent connector calls in parallel when the session allows it.
- Replies can be long (`SHOW COLUMNS` on a wide model is 25 KB). If you can't save one whole, say so and stop: a shortened
  reply gives wrong checks with no error.
- Never invent or "fix" a reply. If a call cannot be made, save it as an `ERROR:` reply so the script
  records the failure.
- Saved replies are reusable: re-running a command with the same SQL reads the saved file. Delete a
  reply file only to force a fresh query (for example after the model changed).
- After the model changes (verify rounds), use a new replies folder, such as `replies_round2/`.

Typical call counts (62-entity, 38-attribute model): scope 10 (plus 1 per 8 metrics for the anchor), relationships 4, roles
2 per 8 measures, probe about 3 per attribute plus 6 per 6 metrics, plus 6, plus 3 per calendar attribute (its filter test),
lookups 1–2, question bank 1 per question plus 1 per same-model expected value.

With several fact tables, scope adds a few queries to tell facts from tables that describe an entity, and,
without the model export, one per fact and attribute for reach (about 180 on a 4-fact, 45-attribute model;
none with `--model-export`). It asks them in stages: run scope again after each batch of replies until the
summary no longer shows `reach_waiting`.
