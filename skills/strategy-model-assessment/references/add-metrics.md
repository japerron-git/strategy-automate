# Add metrics

The user wants more metrics in a model, not an assessment: "add the metrics my team needs", "what KPIs are missing". It ends
like an assessment does, with findings the user decides and a plan they apply, but takes no question bank and no full run.

A metric isn't free. Every session with the model reads its name, description and formula before the first question, and each
one makes the right one harder to find. So each has to earn its place:

- it serves **about three questions** people really ask, or **one use case the user named**;
- it doesn't repeat a metric of the model, under another name either;
- **no more than ten in a batch.** Better five that get used. Say what you left out, and why.

## Steps

1. Set up and connect (`SKILL.md`), then read the model as it is now:
   ```bash
   python3 $S/assess_model.py scope --project "<project>" --model "<model>" --model-export export.json --out scope.json
   ```
2. **Ask what it is for** when the user hasn't said: who asks, and what. Their words are the questions in `serves`; never make
   up a question to reach three. With a question bank or a dashboard of theirs, take them from there.
3. Read every metric in `scope.json` with its formula. For a question that one of them already answers, name that metric to
   the user and propose nothing.
4. Read `memory/reference_mosaic_derived_metrics.md` before you write a formula: blanks, joins, levels and the last period behave in
   ways a formula doesn't show.
5. **Try each one first,** as SQL over the model's own metrics, in one query with its parts, and read the number. A definition
   the user has to choose (what counts as active, which date) is a question to them, not a guess.
6. Write `findings.json` (format: `memory/reference_model_assessment.md`, "File formats"). One finding per metric, or per small
   family with one purpose; `category: missing_metric`, `status: proposed`. The number you read goes into `evidence.observed`. Add:
   ```json
   "serves": {"questions": ["How many orders came back last month?", "Which stores get most returns?", "Is it getting worse?"], "use_case": ""}
   ```
7. Check the batch, and mend what it finds:
   ```bash
   python3 $S/batch_check.py metrics --findings findings.json --scope scope.json
   ```
8. Show the user each metric: name, what it calculates, the number you read, what it serves, and **what it adds to the model's
   description** (`est_tokens`, and `share_of_description` for the batch). They decide. Then `references/review.md` makes the plan.

After the change, `regression.py` shows whether an older answer moved, when the model has a question bank.
