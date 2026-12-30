# Names and descriptions only

The user wants the model easier to read and nothing else changed: "clean up the names", "write the descriptions", "AI tools pick
the wrong column". No metric, type or relationship is touched. What you find wrong on the way, tell the user; don't add it here.

## Steps

1. Set up and connect (`SKILL.md`). Take a folder of this batch's own and work there, so that no other job's `findings.json` is touched:
   ```bash
   python3 skills/strategy-model-assessment/scripts/batch_check.py folder --job texts --project "<project>" --model "<model>"
   ```
   Then read the model as it is now:
   ```bash
   python3 $S/assess_model.py scope --project "<project>" --model "<model>" --model-export export.json --out scope.json
   ```
2. Read `memory/feedback_mosaic_ship_bar.md` (what a good name and description are). Then every object in `scope.json`: name, type,
   description, formula, sample values. Undescribed objects are listed under `notes`.
3. **Descriptions first.** They break nothing. Say what one value is, its unit, and what to be careful with: "1 and 0", not "Y and
   N"; which date; "per wave: filter by Survey Wave". Up to 250 characters. Write only what the data, the formula or the user
   told you. What you can't tell, ask, in one list.
4. **Rename only what misleads,** has a generated name, or differs from what the users call it. A rename breaks saved queries, reports
   and question banks that use the old name: say so with each.
5. Write `findings.json` (format: `memory/reference_model_assessment.md`, "File formats"): one finding per pattern ("12 codes without a
   description"), not one per object; `category: description`, `phase: 6`, `status: proposed`, and one `rename_describe` action with
   all its `items`. To add a sentence to a description that is right, use `"append": true`. When `get_semantics` shows a generated
   text instead of the model's own (scope: `notes.semantics_descriptions`), add a `write_ai_descriptions` action.
6. Check it, and mend what it finds:
   ```bash
   python3 $S/batch_check.py texts --findings findings.json --scope scope.json
   ```
7. Show the user the old and the new text side by side. They decide. Then `references/review.md` makes the plan: one phase, and no
   republish.
