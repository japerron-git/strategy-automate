# Job 4: blind test

Can a newcomer answer the questions? An analyst with no context answers a sample of the assessment's questions with
nothing but the Mosaic connector. The score says how discoverable the right metrics are, which the graded question bank
can't: whoever wrote the bank knows the model.

## Inputs

- The current assessment: its folder, or the workbook to restore it from (`../SKILL.md`, "Set up").
- Sample size: default 15, spread across levels, with at least one question per use case and some the model answered
  correctly.

## When to run

- After the assessment and before the user decides on the findings, so its findings are decided with the rest.
- Again after the phase that sets names and descriptions is verified (it also sees the new metrics of the phase before).
  Phases that change data, types or relationships rarely change which metric a newcomer picks: don't rerun after each.

## Steps

1. **Sample.** If `blind_test.json` exists, reuse its `sample` (the same question ids), adding questions only for use
   cases added since: a new sample would make the comparison noise. Otherwise pick from `question_bank.json`.
2. **Write the request:** the text of `blind-analyst.md` below its line, then the project, the model and each question's id
   and plain-language text, worded as in the first run. **Nothing else**: no SQL, expected values, findings, domain notes,
   earlier blind answers, repo or file paths, and no word that this is a test of the model.
3. **Start the analyst** in the strongest of these ways the session allows, and note which one it was:

   | `isolation` | How |
   |---|---|
   | `separate_chat` | The user opens a new chat that has only the Mosaic connector: no project, no attachments, no repo or folder, memory and past chats off where the tool has that setting. They paste the request and bring the answer back |
   | `connector_only` | A subagent whose tool list holds only the connector's tools (and the tool that loads them, where there is one) |
   | `asked_only` | A subagent that has the session's other tools and is asked not to use them |

   A prompt alone keeps nobody blind. A subagent can be shown the main chat's messages, a memory snapshot or the names of
   installed skills, and can work out from them what is being tested (seen live). So run `asked_only` from a chat that has no
   attachment or message describing the assessment's results, and prefer `separate_chat` when the result will decide something.

   Say in the reply whether the connector offers an ontology (`list_ontologies` among its tools and a graph for the project).
   The default run never uses it, so runs compare across tenants. Where there is one, offer a second run "with the ontology"
   on the same sample, by a new analyst: that is the path the connector's instructions send other agents on.
4. **Check what it used.** The analyst returns `tool_calls`, every call it made in order. Where your tool shows a subagent's
   calls, compare the two lists. A call outside the connector that returned anything about the model (a file, a note, an
   earlier chat) spoils the run: say so and run it again, better isolated.
5. **Score** each answer with `blind-rubric.md`, against `graded.json`, the expected values and the model's governed answers.
   If a phase was applied after the round `graded.json` belongs to, its values no longer hold: run the sample's best-answer
   SQL through the connector first, and say which expected values are live and which are from that round. Record the verdict,
   the path (set it from the analyst's final SQL with the rubric, whatever label it gave), the discoverability, the metric
   it picked and the one it should have picked.
6. **Save** the scored run to `blind_run.json`:
   ```json
   {"date": "...", "ontology_offered": false, "isolation": "separate_chat", "tool_calls": ["get_semantics", "query"],
    "answers": [{"id": "Q007", "answer": "...", "sql": "...", "metrics": ["..."], "verdict": "correct",
                 "path": "governed_metric", "discoverability": "clear", "should_have_used": "", "notes": "", "runs": []}]}
   ```
   with the analyst's `runs` and `tool_calls` copied unchanged, then
   ```bash
   python3 $S/workbook.py blind-save --dir . --run blind_run.json --round <N>
   ```
   (`N` = the round in `meta.json`.) Never write `blind_test.json` by hand: `blind-save` keeps every earlier run in
   `previous_runs`, fills the summary, compares with the last run (`changes`) and names calls outside the connector
   (`isolation`). It moves the `runs` to `replies_blind_round<N>_<date>/<question>.md` and counts queries and tokens from
   them. Save a run with the ontology with `--variant ontology`: it is kept beside the default run and compared with it.

   The replies are the analyst's copies. For each answer scored wrong or partial, send its final SQL yourself and compare: if
   the numbers differ, the verdict says so, and the reply names the question.
7. **Findings.** Turn misleading and ambiguous patterns into findings (category `discoverability` or `description`), with the
   evidence questions and status `proposed`. Typical fixes: rename the metric, rewrite its description to state grain,
   period rule and filters, or label helper metrics as helpers.
8. **Workbook** (if the user works with one). `python3 $S/workbook.py build --dir . --out
   <model-slug>_suggested_changes_round<N>.xlsx`, same round. The Questions tab shows the blind results and, on a rerun, the
   earlier result per question; the Summary tab lists every run and how it was kept blind.
9. **Report** the counts of correct, partial, wrong and gave up, the discoverability split, the worst traps (the names or
   descriptions that led the analyst wrong), how it was kept blind, and the cost (queries and estimated tokens) against the
   governed answers' cost for the same questions. On a rerun, lead with the comparison: questions that improved, got worse or
   stayed wrong, the shift in discoverability, and which findings' renames or descriptions explain each change. A question
   still misleading after its description changed is a new finding.

## Rules

- Keep the analyst blind. Don't answer its follow-up questions with assessment details.
- Score honestly. A right number reached through a wrong metric by coincidence is "partial", with a note.
- Never call a run blind that wasn't shown to be: "asked only" and "tool calls not listed" go in the report.
