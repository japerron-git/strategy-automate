"""The assessment workbook (workbook.py) and the decide command (decisions.py), on synthetic data only."""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _hermetic  # noqa: E402,F401  (scrub MSTR_*/proxy env, private secret store)

import csv
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skills", "strategy-model-assessment", "scripts"))

import decisions
import workbook as wbk

try:
    import openpyxl
except ImportError:
    openpyxl = None

FINDINGS = {"version": 1, "model": "Store Sales", "findings": [
    {"id": "F1", "title": "Balances summed over months", "category": "metric_defect", "impact": "high",
     "effort": "small", "evidence": {"questions": ["Q1"], "observed": "900", "expected": "300"},
     "recommendation": "Add a latest-period rule", "actions": [{"kind": "create_conditional_metric",
                                                                  "args": {"name": "Ending Balance"}}],
     "risks": [], "depends_on": [], "tests": ["Q1"], "status": "proposed"},
    {"id": "F2", "title": "Status codes not decoded", "category": "table", "impact": "medium", "effort": "small",
     "evidence": {"questions": [], "observed": "codes", "expected": "names"}, "recommendation": "Add a lookup",
     "actions": [{"kind": "add_lookup_table", "args": {"csv": "lookups/status_lookup.csv",
                                                        "key_attribute": "status"}}],
     "risks": [], "depends_on": [], "tests": [], "status": "approved"},
    {"id": "F3", "title": "Helper metric looks like an answer", "category": "description", "impact": "low",
     "effort": "small", "evidence": {}, "recommendation": "Label it", "actions": [], "risks": [],
     "depends_on": [], "tests": [], "status": "proposed"}]}

needs_openpyxl = unittest.skipUnless(openpyxl, "openpyxl is optional (uv sync --extra workbook)")


@needs_openpyxl
class WorkbookTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="wb-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        with open(os.path.join(self.dir, "findings.json"), "w", encoding="utf-8") as f:
            json.dump(FINDINGS, f)
        with open(os.path.join(self.dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump({"project": "retail", "model": "Store Sales", "round": 1}, f)
        os.makedirs(os.path.join(self.dir, "lookups"))
        with open(os.path.join(self.dir, "lookups", "status_lookup.csv"), "w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows([["status", "status description", "source"], ["A", "", ""]])
        self.out = os.path.join(self.dir, "sc.xlsx")

    def test_build_has_tabs_dropdown_and_prefilled_decisions(self):
        res = wbk.build(self.dir, self.out, record_round=True)
        self.assertIn("lookups/status_lookup.csv", res["stored_files"])
        wb = openpyxl.load_workbook(self.out)
        self.assertEqual(wb.sheetnames[:7], ["Summary", "Suggested changes", "Questions", "Relationships",
                                             "Lookup tables", "Change plan", "History"])
        self.assertEqual(wb["_assessment_data"].sheet_state, "hidden")
        ws = wb["Suggested changes"]
        header = [c.value for c in ws[1]]
        shown = {ws.cell(r, 1).value: ws.cell(r, header.index("Decision") + 1).value for r in range(2, 5)}
        self.assertEqual(shown, {"F2": "Approve", "F1": None, "F3": None})   # sorted by phase: F2 (1), F1 (4), F3 (6)
        self.assertEqual(len(ws.data_validations.dataValidation), 1)
        hist = wb["History"]
        self.assertEqual(hist.cell(2, 1).value, 1)                                   # one round recorded
        self.assertIsNone(hist.cell(3, 1).value)
        self.assertIn("connector I/O only", hist.cell(hist.max_row, 1).value)       # the cost footnote

    def test_questions_only_round_keeps_both_history_rows_with_note(self):
        wbk.build(self.dir, self.out, record_round=True)
        wbk.build(self.dir, self.out, record_round=True, note="questions only: best answers written")
        hist = openpyxl.load_workbook(self.out)["History"]
        header = [c.value for c in hist[1]]
        self.assertEqual([hist.cell(r, 1).value for r in (2, 3)], [1, 1])            # same round, two rows
        self.assertEqual(hist.cell(2, header.index("Note") + 1).value, None)
        self.assertEqual(hist.cell(3, header.index("Note") + 1).value, "questions only: best answers written")

    def test_building_a_round_again_replaces_its_history_row(self):
        wbk.build(self.dir, self.out, record_round=True)
        wbk.build(self.dir, self.out, record_round=True)                             # a rerun after a fix
        wbk.build(self.dir, self.out, record_round=True, note="questions only")
        wbk.build(self.dir, self.out, record_round=True, note="questions only")      # and that one again
        with open(os.path.join(self.dir, "history.json"), encoding="utf-8") as f:
            rounds = json.load(f)["rounds"]
        self.assertEqual([(r["round"], r.get("note")) for r in rounds], [(1, None), (1, "questions only")])
        wbk.build(self.dir, self.out, round_no=2, record_round=True)                 # the next round adds a row
        with open(os.path.join(self.dir, "history.json"), encoding="utf-8") as f:
            self.assertEqual([r["round"] for r in json.load(f)["rounds"]], [1, 1, 2])

    def test_read_decisions_and_extract(self):
        wbk.build(self.dir, self.out)
        wb = openpyxl.load_workbook(self.out)
        ws = wb["Suggested changes"]
        header = [c.value for c in ws[1]]
        col = {n: header.index(n) + 1 for n in ("ID", "Decision", "Your notes")}
        for r in range(2, ws.max_row + 1):
            fid = ws.cell(r, col["ID"]).value
            if fid == "F1":
                ws.cell(r, col["Decision"]).value = "Modify"
                ws.cell(r, col["Your notes"]).value = "use first period instead"
            if fid == "F3":
                ws.cell(r, col["Decision"]).value = "decline"
        wb.save(self.out)
        res = wbk.read_decisions(self.out, self.dir)
        self.assertEqual(res["problems"], [])
        self.assertEqual([m["id"] for m in res["modified_needing_rework"]], ["F1"])
        with open(os.path.join(self.dir, "findings.json"), encoding="utf-8") as f:
            status = {x["id"]: x["status"] for x in json.load(f)["findings"]}
        self.assertEqual(status, {"F1": "modified", "F2": "approved", "F3": "declined"})

        restored = os.path.join(self.dir, "restored")
        res = wbk.extract(self.out, restored)
        self.assertIn("lookups/status_lookup.csv", res["restored"])
        with open(os.path.join(restored, "lookups", "status_lookup.csv"), encoding="utf-8", newline="") as f:
            self.assertEqual(f.read(), "status,status description,source\r\nA,,\r\n")

    def test_modify_without_notes_is_a_problem(self):
        wbk.build(self.dir, self.out)
        wb = openpyxl.load_workbook(self.out)
        ws = wb["Suggested changes"]
        header = [c.value for c in ws[1]]
        ws.cell(2, header.index("Decision") + 1).value = "Modify"
        ws.cell(2, header.index("Your notes") + 1).value = None
        wb.save(self.out)
        self.assertTrue(any("needs 'Your notes'" in p for p in wbk.read_decisions(self.out, self.dir)["problems"]))


@needs_openpyxl
class BestAnswerAndCostColumnTests(unittest.TestCase):
    def test_texts(self):
        self.assertEqual(wbk._cost_text({"queries": 3, "est_tokens": 1240}), "3 q / ~1,240 tok")
        self.assertEqual(wbk._cost_text(None), "")
        g = {"best_answer_version": 2, "graded_against": "best_answer", "_moved": True}
        self.assertEqual(wbk._best_text(g), "v2; graded against it; MOVED")
        self.assertEqual(wbk._best_text({"best_answer": "not answerable: no loss data"}), "not answerable: no loss data")
        self.assertEqual(wbk._blind_cost({"answers": [{"est_tokens": 100}, {"est_tokens": 50}]}), 150)


@needs_openpyxl
class BaselineColumnTests(unittest.TestCase):
    def test_baseline_text(self):
        q = {"baseline": {"rows": [], "round": 5}}
        self.assertEqual(wbk._baseline_text(q, {"baseline": "changed"}), "CHANGED (baseline round 5)")
        self.assertEqual(wbk._baseline_text(q, {"baseline": "same"}), "same since round 5")
        self.assertEqual(wbk._baseline_text({}, {}), "")


@needs_openpyxl
class ModelDescriptionCostTests(unittest.TestCase):
    def test_summary_history_and_applied_phases(self):
        d = tempfile.mkdtemp(prefix="wb-md-")
        self.addCleanup(shutil.rmtree, d, True)
        for name, obj in (("meta.json", {"project": "p", "model": "m", "round": 2}),
                          ("graded.json", {"summary": {"by_verdict": {"pass": 1}, "cost": {
                              "answers": {"queries": 1, "est_tokens": 10},
                              "model_description": {"chars": 4000, "est_tokens": 1000}}}, "questions": []}),
                          ("findings.json", {"findings": [{"id": "F1", "title": "t", "category": "description",
                                                           "status": "verified", "applied_phases": [4, 6]}]})):
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                json.dump(obj, f)
        out = os.path.join(d, "w.xlsx")
        wbk.build(d, out, record_round=True)
        wb = openpyxl.load_workbook(out)
        summary = {r[0].value: r[1].value for r in wb["Summary"].iter_rows() if r[0].value}
        self.assertIn("~1,000 tok", summary["  model description"])
        hist = wb["History"]
        header = [c.value for c in hist[1]]
        self.assertEqual(hist.cell(2, header.index("Est. tokens: model description") + 1).value, 1000)
        ws = wb["Suggested changes"]
        header = [c.value for c in ws[1]]
        self.assertEqual(ws.cell(2, header.index("Applied phases") + 1).value, "4, 6")


@needs_openpyxl
class PartialRoundTests(unittest.TestCase):
    SUMMARY = {"by_verdict": {"pass": 5}, "run": {"kind": "partial", "questions_run": 2, "carried": 3, "not_run": 1},
               "coverage": {"governed_metric": 4, "answerable": 5, "description_tokens": 1200, "metrics": 9,
                            "read_by_questions": 6, "unused": ["a", "b"],
                            "before": {"governed_metric": 2, "answerable": 5, "description_tokens": 1000}}}

    def test_summary_and_history_say_what_ran_and_what_metrics_give(self):
        d = tempfile.mkdtemp(prefix="wb-part-")
        self.addCleanup(shutil.rmtree, d, True)
        for name, obj in (("meta.json", {"project": "p", "model": "m", "round": 3}),
                          ("graded.json", {"summary": self.SUMMARY, "questions": []}), ("findings.json", {"findings": []})):
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                json.dump(obj, f)
        out = os.path.join(d, "w.xlsx")
        wbk.build(d, out, record_round=True)
        wb = openpyxl.load_workbook(out)
        rows = {r[0].value: r[1].value for r in wb["Summary"].iter_rows() if r[0].value}
        self.assertTrue(rows["Questions run this round"].startswith("partial: 2 run, 3 carried"))
        self.assertIn("1 not run", rows["Questions run this round"])
        self.assertEqual(rows["Answered by governed metrics"], "4 of 5 answerable questions (was 2 of 5)")
        self.assertEqual(rows["Model description size"], "~1,200 tok (was ~1,000)")
        self.assertEqual(rows["Metrics the questions read"], "6 of 9; 2 read by no question and no other metric")
        hist = wb["History"]
        header = [c.value for c in hist[1]]
        self.assertTrue(hist.cell(2, header.index("Questions run") + 1).value.startswith("partial"))

    def test_a_full_run_and_older_files_add_no_rows(self):
        self.assertEqual(wbk._run_text({"kind": "full", "questions_run": 5}), "full")
        self.assertEqual((wbk._run_text(None), wbk._coverage_rows({})), ("", []))


@needs_openpyxl
class BlindRunTests(unittest.TestCase):
    def _run(self, d, name, answers):
        path = os.path.join(d, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"answers": answers}, f)
        return path

    def test_a_run_says_how_it_was_kept_blind(self):
        d = tempfile.mkdtemp(prefix="wb-blind-")
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
            json.dump({"project": "p", "model": "m", "round": 1}, f)

        def save(variant="", **extra):
            with open(os.path.join(d, "r.json"), "w", encoding="utf-8") as f:
                json.dump({"answers": [{"id": "Q1", "verdict": "correct"}], **extra}, f)
            return wbk.blind_save(d, os.path.join(d, "r.json"), 1, variant)["isolation"]

        def summary():
            wbk.build(d, os.path.join(d, "w.xlsx"))
            ws = openpyxl.load_workbook(os.path.join(d, "w.xlsx"))["Summary"]
            return [r[1].value for r in ws.iter_rows() if r[0].value and "kept blind" in str(r[0].value)][-1]

        silent = save()                                    # item 196: a run that shows nothing is never called clean
        self.assertEqual((silent["how"], silent["calls"], len(silent["warnings"])), (None, 0, 2))
        self.assertIn("tool calls not listed", summary())
        clean = save(isolation="separate_chat", tool_calls=["mcp__x__get_semantics", "mcp__x__query", "ToolSearch"])
        self.assertEqual((clean["calls"], clean["outside"], clean["warnings"]), (3, {}, []))
        self.assertIn("in a chat of its own", summary())
        leaky = save(isolation="asked_only", tool_calls=[{"tool": "Read"}, {"tool": "Read"}, "mcp__x__query"])
        self.assertEqual(leaky["outside"], {"Read": 2})
        self.assertIn("Read (2x)", leaky["warnings"][0])
        self.assertIn("used other tools: Read", summary())
        self.assertEqual(save(isolation="connector_only", tool_calls=["list_ontologies"])["outside"], {"list_ontologies": 1})
        self.assertEqual(save("ontology", isolation="connector_only", tool_calls=["list_ontologies"])["outside"], {})

    def test_a_rerun_keeps_the_first_run_and_compares(self):
        d = tempfile.mkdtemp(prefix="wb-blind-")
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
            json.dump({"project": "p", "model": "m", "round": 1}, f)
        with open(os.path.join(d, "question_bank.json"), "w", encoding="utf-8") as f:
            json.dump({"questions": [{"id": "Q1", "question": "a"}, {"id": "Q2", "question": "b"}]}, f)
        first = wbk.blind_save(d, self._run(d, "r1.json", [
            {"id": "Q1", "verdict": "wrong", "discoverability": "misleading", "est_tokens": 100, "queries": 3},
            {"id": "Q2", "verdict": "correct", "discoverability": "clear"}]), 1)
        self.assertEqual((first["previous_runs"], first["changes"], first["reuse_next_time"]), (0, None, ["Q1", "Q2"]))
        second = wbk.blind_save(d, self._run(d, "r2.json", [
            {"id": "Q1", "verdict": "correct", "discoverability": "clear"},
            {"id": "Q3", "verdict": "maybe", "discoverability": "clear"}]), 3)
        self.assertEqual(second["previous_runs"], 1)
        self.assertEqual(second["changes"]["questions"], [{"id": "Q1", "before": "wrong", "after": "correct",
                                                           "discoverability_before": "misleading",
                                                           "discoverability_after": "clear"}])
        self.assertEqual((second["changes"]["new"], second["changes"]["dropped"]), (["Q3"], ["Q2"]))
        self.assertTrue(any("Q3: verdict 'maybe'" in p for p in second["problems"]))
        third = wbk.blind_save(d, self._run(d, "r3.json", [{"id": "Q1", "verdict": "correct", "est_tokens": 9, "runs": [
            {"sql": "SELECT 1", "result": "| n |\n| 1 |"}, {"sql": "SELECT 22", "result": "x" * 23}]}]), 4)
        with open(os.path.join(d, "blind_test.json"), encoding="utf-8") as f:
            saved = json.load(f)
        (a,) = saved["answers"]
        self.assertNotIn("runs", a)                                       # the replies sit beside the workbook, not in it
        self.assertEqual((a["queries"], a["result_chars"], a["est_tokens"]), (2, 34, 13))     # counted, not the estimate
        with open(os.path.join(d, a["replies"]), encoding="utf-8") as f:
            text = f.read()
        self.assertLess(text.index("SELECT 1"), text.index("SELECT 22"))
        extra = wbk.blind_save(d, self._run(d, "r4.json", [{"id": "Q1", "verdict": "wrong"}]), 4, "ontology")
        self.assertEqual(extra["against_default"], [{"id": "Q1", "default": "correct", "ontology": "wrong"}])
        with open(os.path.join(d, "blind_test.json"), encoding="utf-8") as f:
            both = json.load(f)
        self.assertEqual((both["answers"], len(both["previous_runs"])), (saved["answers"], 2))   # the default run stays
        self.assertEqual(third["previous_runs"], 2)                       # nothing is ever overwritten
        out = os.path.join(d, "w.xlsx")
        wbk.build(d, out)
        wb = openpyxl.load_workbook(out)
        ws = wb["Questions"]
        header = [c.value for c in ws[1]]
        row = {ws.cell(r, 1).value: ws.cell(r, header.index("Blind: before") + 1).value for r in range(2, ws.max_row + 1)}
        self.assertEqual(row["Q1"], "correct, clear (round 3)")
        summary = [r[0].value for r in wb["Summary"].iter_rows() if r[0].value]
        self.assertEqual(sum(1 for x in summary if str(x).startswith("  round ")), 4)
        self.assertTrue(any("with ontology" in str(x) for x in summary))


@needs_openpyxl
class AnswerabilityAndProbeTests(unittest.TestCase):
    def test_workbook_shows_them(self):
        d = tempfile.mkdtemp(prefix="wb-ans-")
        self.addCleanup(shutil.rmtree, d, True)
        docs = {"meta.json": {"project": "p", "model": "m", "round": 2},
                "question_bank.json": {"questions": [
                    {"id": "Q1", "question": "a", "expected_path": "governed_metric",
                     "sql_history": [{"expected_path": "expert_sql", "reason_kind": "new_object"}],
                     "best_answer": {"sql": "x", "reason_kind": "definition"}}]},
                "graded.json": {"summary": {"by_verdict": {"pass": 1}}, "questions": [
                    {"id": "Q1", "verdict": "pass", "best_answer_version": 2}],
                    "answerability": {"newly_runnable": ["Q1"], "simpler_path": [{"id": "Q1"}],
                                      "governed_now": 5, "governed_before": 3}},
                "probes.json": {"warnings": ["attribute 'a': rows lost"], "attributes": [{}], "metrics": []}}
        for name, obj in docs.items():
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                json.dump(obj, f)
        out = os.path.join(d, "w.xlsx")
        wbk.build(d, out, record_round=True)
        wb = openpyxl.load_workbook(out)
        summary = {r[0].value: r[1].value for r in wb["Summary"].iter_rows() if r[0].value}
        self.assertIn("1 newly answerable", summary["Answerability this round"])
        self.assertIn("answer 5 (was 3)", summary["Answerability this round"])
        self.assertTrue(str(summary["Probe warnings"]).startswith("1 "))
        ws = wb["Questions"]
        header = [c.value for c in ws[1]]
        self.assertIn("was expert_sql", ws.cell(2, header.index("Expected path") + 1).value)
        self.assertIn("please confirm", ws.cell(2, header.index("Best answer") + 1).value)
        hist = wb["History"]
        header = [c.value for c in hist[1]]
        self.assertEqual(hist.cell(2, header.index("Newly answerable") + 1).value, 1)
        self.assertEqual(hist.cell(2, header.index("Probe warnings") + 1).value, 1)


@needs_openpyxl
class LookupTabTests(unittest.TestCase):
    def test_extend_rows_show_the_table_and_columns(self):
        d = tempfile.mkdtemp(prefix="wb-lk-")
        self.addCleanup(shutil.rmtree, d, True)
        docs = {"meta.json": {"project": "p", "model": "m", "round": 1},
                "lookups.json": {"lookups": [
                    {"attribute": "status code", "kind": "extend_lookup", "table": "status_map.csv",
                     "table_source": "inferred", "keep_columns": ["status code", "status bucket"],
                     "columns": ["status code", "status bucket", "status code description", "source"],
                     "blank_key_fact_rows": 136699.0, "blank_key_warning": "blank keys drop out", "csv": "x.csv",
                     "load_format": {"separator": ";", "quote": "", "header": True, "encoding": "UTF-8"},
                     "check": {"ok": False, "problems": ["line 4 has 4 fields"]}},
                    {"attribute": "channel code", "kind": "code_lookup", "columns": ["channel code", "d", "source"]}]}}
        for name, obj in docs.items():
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                json.dump(obj, f)
        out = os.path.join(d, "w.xlsx")
        wbk.build(d, out)
        ws = openpyxl.load_workbook(out)["Lookup tables"]
        header = [c.value for c in ws[1]]
        row = {h: ws.cell(2, i + 1).value for i, h in enumerate(header)}
        self.assertEqual((row["Action"], row["Existing table"], row["Columns kept"], row["Columns added"]),
                         ("extend", "status_map.csv (inferred)", "status code, status bucket", "status code description"))
        self.assertEqual(row["Fact rows with a blank key"], 136699)
        self.assertEqual(row["Load format"], "';', no quote, header")
        self.assertEqual(row["Check"], "fail: line 4 has 4 fields")
        self.assertEqual(ws.cell(3, header.index("Action") + 1).value, "new")


@needs_openpyxl
class AnswerGateTests(unittest.TestCase):
    def test_workbook_answer_column_order_and_read_summary(self):
        d = tempfile.mkdtemp(prefix="wb-gate-")
        self.addCleanup(shutil.rmtree, d, True)
        docs = {"meta.json": {"project": "p", "model": "m", "round": 2},
                "findings.json": {"findings": [
                    {"id": "F1", "category": "metric_defect", "status": "approved", "title": "a",
                     "actions": [{"kind": "patch_model_object"}]},
                    {"id": "F2", "category": "description", "status": "proposed", "title": "b",
                     "actions": [{"kind": "rename_describe"}]},
                    {"id": "J-region", "category": "relationship", "status": "proposed", "title": "c",
                     "actions": [], "needs_answer": True, "introduced_in_round": 2}]}}
        for name, obj in docs.items():
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                json.dump(obj, f)
        out = os.path.join(d, "w.xlsx")
        wbk.build(d, out)
        ws = openpyxl.load_workbook(out)["Suggested changes"]
        header = [c.value for c in ws[1]]
        col = header.index("Answer before phase") + 1
        self.assertEqual(ws.cell(2, 1).value, "J-region")               # raised by a check: first
        self.assertEqual(str(ws.cell(2, col).value), "3")
        values = {ws.cell(r, 1).value: ws.cell(r, col).value for r in range(2, 5)}
        self.assertEqual((values["F1"], str(values["F2"])), (None, "6"))
        res = wbk.read_decisions(out, d)
        self.assertEqual(res["unanswered_by_phase"], {"3": ["J-region"], "6": ["F2"]})


@needs_openpyxl
class ActionTextTests(unittest.TestCase):
    def test_actions_say_what_they_do(self):
        text = wbk._actions_text([
            {"kind": "wire_relationships", "args": {"relationships": [
                {"parent_attribute": "Status Bucket", "child_attribute": "Status Code", "type": "one_to_many",
                 "relationship_table": "status_map.csv"}]}},
            {"kind": "change_column_type", "args": {"table": "facts.csv", "column": "PERIOD", "type": "date",
                                                    "date_format": "yyyyMM"}},
            {"kind": "add_time_attributes", "args": {"attribute": "Reporting Period", "intervals": ["month", "year"]}},
            {"kind": "patch_fact_metrics", "args": {"metrics": [{"name": "shipping costs", "function": "sum"}]}},
            {"kind": "rename_describe", "args": {"items": [
                {"object_type": "attribute", "current_name": "PERIOD", "new_name": "Reporting Period"},
                {"object_type": "fact_metric", "current_name": "net_amt", "description": "Net order amount at the end of the "
                 "month, in dollars, after discounts and returns for the customer in that order period"}]}}])
        self.assertEqual(text.splitlines(), [
            "wire_relationships: Status Bucket -> Status Code (one to many) through status_map.csv",
            "change_column_type: facts.csv.PERIOD -> date (from yyyyMM)",
            "add_time_attributes: Reporting Period: month, year",
            "patch_fact_metrics:",
            "  'shipping costs': function sum",
            "rename_describe:",
            "  'PERIOD' -> 'Reporting Period'",
            "  'net_amt', description: Net order amount at the end of the month, in dollars, after discounts and return…"])


    def test_a_merge_and_a_changed_relationship_type(self):
        text = wbk._actions_text([
            {"kind": "merge_attributes", "args": {"remove": "Region (1)", "into": "Region"}},
            {"kind": "wire_relationships", "args": {"relationships": [
                {"parent_attribute": "Order Date", "child_attribute": "Customer", "type": "many_to_many",
                 "retype_from": "one_to_many", "relationship_table": "orders"}]}}])
        self.assertEqual(text.splitlines(), [
            "merge_attributes: 'Region (1)' into 'Region': its columns and relationships move, then 'Region (1)' is deleted",
            "wire_relationships: Order Date -> Customer (changed from one to many to many to many) through orders"])

    def test_a_replace_says_it_rewrites_in_place(self):
        text = wbk._actions_text([
            {"kind": "create_conditional_metric", "args": {"name": "open orders", "replace": True}},
            {"kind": "create_compound_metric", "args": {"name": "margin"}}])
        self.assertEqual(text.splitlines(), [
            "create_conditional_metric: open orders (rewrites the existing metric in place, keeping its id)",
            "create_compound_metric: margin"])


@needs_openpyxl
class CarrierAndIncompleteTests(unittest.TestCase):
    def test_the_reviewer_sees_what_carries_a_caveat_and_a_range(self):
        def text(carrier):
            return wbk._actions_text([{"kind": "rename_describe", "args": {"items": [
                {"current_name": "revenue", "description": "Read with SUM() only.", "carrier": carrier}]}}])
        self.assertIn("caveat reaches SHOW COLUMNS only", text({"kind": "show_columns_only"}))
        self.assertIn("carried by the metric 'net revenue'", text([{"kind": "metric", "metric": "net revenue"}]))
        self.assertNotIn("caveat", text(None))
        self.assertIn("orders 2026 (where order date between 2026-01-01 2026-12-31)", wbk._actions_text([
            {"kind": "create_conditional_metric", "args": {"name": "orders 2026", "ranges": [
                ["order date", "between", "2026-01-01", "2026-12-31"]]}}]))

    def test_a_half_run_output_is_neither_stored_nor_counted(self):
        self.assertIsNone(wbk.incomplete_output({"pending_queries": 0, "warnings": []}))
        self.assertIsNone(wbk.incomplete_output({"facts": {"units": 100.0}, "attributes": {"region": {
            "units": {"verdict": "ok"}}}}))
        self.assertTrue(wbk.incomplete_output({"facts": {"units": "pending"}}))
        with tempfile.TemporaryDirectory() as d:
            for name, body in (("findings.json", {"findings": []}), ("meta.json", {"model": "Retail", "round": 2}),
                               ("probes.json", {"pending_queries": 169, "warnings": ["a", "b"]}),
                               ("join_paths.json", {"incomplete": "replies are missing"})):
                with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                    json.dump(body, f)
            res = wbk.build(d, os.path.join(d, "out.xlsx"), record_round=True)
            self.assertEqual(sorted(res["left_out"]), ["join_paths.json", "probes.json"])
            self.assertNotIn("probes.json", res["stored_files"])
            with open(os.path.join(d, "history.json"), encoding="utf-8") as f:
                self.assertIsNone(json.load(f)["rounds"][-1]["probe_warnings"])


@needs_openpyxl
class QuickOptionTests(unittest.TestCase):
    def test_summary_shows_the_depth_and_the_uncovered_use_cases(self):
        rows = dict((r[0], r[1]) for r in wbk._summary_rows({"meta.json": {"model": "M"}}) if r and r[0])
        self.assertEqual(rows["Assessment depth"], "full")
        self.assertNotIn("Use cases not covered", rows)
        rows = dict((r[0], r[1]) for r in wbk._summary_rows({"meta.json": {
            "model": "M", "depth": "quick", "uncovered_use_cases": ["Seller scorecards", "Vintage curves"]}}) if r and r[0])
        self.assertTrue(rows["Assessment depth"].startswith("quick"))
        self.assertEqual(rows["Use cases not covered"], "Seller scorecards; Vintage curves")


@needs_openpyxl
class SourceTests(unittest.TestCase):
    def test_sources_rows_warn_on_mixed_exports(self):
        data = {"lookups.json": {"sources": {"export": {"file": "x.json", "sha": "aaa"}}},
                "join_paths.json": {"sources": {"export": {"file": "y.json", "sha": "bbb"}},
                                    "export": {"tables": ["facts.csv"]}}}
        rows = wbk.sources_rows(data)
        self.assertIn("mixed exports", rows[1][0])
        self.assertEqual(wbk.source_export(data), ("join_paths.json", "bbb"))


@needs_openpyxl
class ReworkNoteTests(unittest.TestCase):
    def test_rework_note_survives_a_read_and_shows(self):
        d = tempfile.mkdtemp(prefix="rw-")
        self.addCleanup(shutil.rmtree, d, True)
        docs = {"meta.json": {"project": "p", "model": "m", "round": 1},
                "findings.json": {"findings": [{"id": "F1", "category": "description", "status": "modified",
                                                "title": "t", "decision_note": "do this by script",
                                                "rework_note": "now one rename_describe item", "actions": []}]}}
        for name, obj in docs.items():
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                json.dump(obj, f)
        out = os.path.join(d, "w.xlsx")
        wbk.build(d, out)
        ws = openpyxl.load_workbook(out)["Suggested changes"]
        h = [c.value for c in ws[1]]
        self.assertIn("Reworked: now one rename_describe item", ws.cell(2, h.index("Result details") + 1).value)
        wbk.read_decisions(out, d)
        with open(os.path.join(d, "findings.json"), encoding="utf-8") as f:
            f1 = json.load(f)["findings"][0]
        self.assertEqual(f1["rework_note"], "now one rename_describe item")


@needs_openpyxl
class NoChangeTests(unittest.TestCase):
    def test_workbook_labels_no_change_and_fact_metric_actions(self):
        self.assertEqual(wbk._actions_text([]), "No change: nothing is applied to the model.")
        whole, one = (wbk._actions_text([{"kind": "write_ai_descriptions", "args": a}]) for a in ({}, {"objects": ["Orders"]}))
        self.assertIn("replace the ones AI generated; a copy is kept", whole)
        self.assertIn("for Orders", one)
        self.assertEqual(wbk._actions_text(None), "")
        text = wbk._actions_text([{"kind": "add_column_fact_metric",
                                   "args": {"name": "duration days", "function": "max", "column": "promotion duration"}}])
        self.assertEqual(text, "add_column_fact_metric: duration days: max of promotion duration (runs in phase 3)")
        self.assertEqual(wbk.PHASED_KINDS["add_column_fact_metric"], 3)


@needs_openpyxl
class VersionTrailTests(unittest.TestCase):
    """Which engine made a workbook is easy to find, and no account name is shared."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ver-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.meta = {"project": "retail", "model": "Store Sales", "round": 1, "repo_url": "https://example.com/someone/engine",
                     "repo_branch": "main", "repo_commit": "0123456789abcdef0123456789abcdef01234567"}
        for name, obj in (("findings.json", FINDINGS), ("meta.json", self.meta)):
            with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
                json.dump(obj, f)
        self.out = os.path.join(self.dir, "sc.xlsx")

    def test_workbook_shows_the_engine_commit_and_no_repo_url(self):
        wbk.build(self.dir, self.out, record_round=True)
        wb = openpyxl.load_workbook(self.out)
        summary = {r[0]: r[1] for r in wb["Summary"].iter_rows(values_only=True) if r and r[0]}
        self.assertNotIn("Repo", summary)
        self.assertEqual(summary["Assessed with"], "engine 0123456")
        self.assertIn(wbk.described(wbk.engine_commit()), summary["Made with"])
        hist = list(wb["History"].iter_rows(values_only=True))
        self.assertEqual(hist[1][hist[0].index("Made with")], "engine 0123456")
        everything = json.dumps([[c for c in r] for ws in wb for r in ws.iter_rows(values_only=True)], default=str)
        self.assertNotIn("example.com", everything)
        with open(os.path.join(self.dir, "history.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["rounds"][0]["engine_commit"], self.meta["repo_commit"])

    def test_hidden_state_keeps_the_commit_not_the_url_and_restoring_keeps_the_local_url(self):
        wbk.build(self.dir, self.out)
        other = tempfile.mkdtemp(prefix="ver-x-")
        self.addCleanup(shutil.rmtree, other, True)
        wbk.extract(self.out, other)                                       # someone else's folder: no URL
        with open(os.path.join(other, "meta.json"), encoding="utf-8") as f:
            restored = json.load(f)
        self.assertNotIn("repo_url", restored)
        self.assertEqual(restored["repo_commit"], self.meta["repo_commit"])
        wbk.extract(self.out, self.dir)                                    # the same folder: its URL stays
        with open(os.path.join(self.dir, "meta.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["repo_url"], self.meta["repo_url"])

    def test_a_round_the_plugin_recorded_keeps_its_version(self):
        with open(os.path.join(self.dir, "history.json"), "w", encoding="utf-8") as f:
            json.dump({"rounds": [{"round": 1, "date": "2026-01-31 10:00", "plugin_version": "0.1.84",
                                   "engine_commit": "89abcdef0123"}]}, f)
        wbk.build(self.dir, self.out, round_no=2, record_round=True)
        hist = list(openpyxl.load_workbook(self.out)["History"].iter_rows(values_only=True))
        col = hist[0].index("Made with")
        self.assertEqual((hist[1][col], hist[2][col]), ("plugin 0.1.84, engine 89abcde", "engine 0123456"))

    def test_without_a_git_clone_the_workbook_says_so(self):
        with mock.patch.object(wbk, "engine_commit", return_value=None):
            wbk.build(self.dir, self.out)
        summary = {r[0]: r[1] for r in openpyxl.load_workbook(self.out)["Summary"].iter_rows(values_only=True) if r and r[0]}
        self.assertIn("not a git clone", summary["Made with"])


class DecisionCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="dec-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        decisions.save(self.dir, "findings.json", FINDINGS)
        self.out = os.path.join(self.dir, "sc.xlsx")

    def finding(self, fid):
        return next(f for f in decisions.load(self.dir, "findings.json")["findings"] if f["id"] == fid)

    def fill(self, **rows):
        """Set Decision (and Your notes) of findings in the workbook, as a reviewer would."""
        wb = openpyxl.load_workbook(self.out)
        ws = wb["Suggested changes"]
        col = {c.value: c.column for c in ws[1]}
        for r in range(2, ws.max_row + 1):
            if ws.cell(r, col["ID"]).value in rows:
                word, note = rows[ws.cell(r, col["ID"]).value]
                ws.cell(r, col["Decision"]).value, ws.cell(r, col["Your notes"]).value = word, note
        wb.save(self.out)


class DecideTests(DecisionCase):
    def test_a_decision_is_recorded_with_its_date_and_role(self):
        res = decisions.decide(self.dir, ["F1", "F3"], "approve", role="data owner")
        self.assertEqual([(c["id"], c["from"], c["to"]) for c in res["changes"]],
                         [("F1", "proposed", "approved"), ("F3", "proposed", "approved")])
        f = self.finding("F1")
        self.assertEqual((f["decided_on"], f["decided_in"], f["decided_by_role"]), (decisions.today(), "decide", "data owner"))
        self.assertEqual(res["unanswered_by_phase"], {})
        self.assertTrue(decisions.decided_text(f).endswith("data owner, decide command"))

    def test_nobody_is_named_unless_the_user_gives_a_role(self):
        decisions.decide(self.dir, ["F1"], "decline", "not worth it")
        f = self.finding("F1")
        self.assertNotIn("decided_by_role", f)
        self.assertEqual(f["decision_note"], "not worth it")
        res = decisions.decide(self.dir, ["F3"], "approve", role="someone@example.com")
        self.assertEqual((res["ok"], self.finding("F3")["status"]), (False, "proposed"))

    def test_modify_needs_a_note_and_one_problem_stops_them_all(self):
        res = decisions.decide(self.dir, ["F1", "F3"], "modify")
        self.assertEqual(len(res["problems"]), 2)
        res = decisions.decide(self.dir, ["F1", "F9"], "approve")
        self.assertIn("F9: not in findings.json", res["problems"])
        self.assertEqual(self.finding("F1")["status"], "proposed")

    def test_a_change_already_in_the_model_is_not_decided_again(self):
        doc = decisions.load(self.dir, "findings.json")
        doc["findings"][0]["status"] = "applied"
        decisions.save(self.dir, "findings.json", doc)
        self.assertIn("already applied", decisions.decide(self.dir, ["F1"], "decline", "x")["problems"][0])

    def test_undecided_takes_a_decision_back(self):
        decisions.decide(self.dir, ["F2"], "undecided")
        f = self.finding("F2")
        self.assertEqual((f["status"], [k for k in decisions.DECISION_KEYS if k in f]), ("proposed", []))

    def test_the_answer_says_to_plan_again_when_a_plan_exists(self):
        self.assertNotIn("next", decisions.decide(self.dir, ["F1"], "approve"))
        decisions.save(self.dir, "change_plan.json", {})
        self.assertIn("plan again", decisions.decide(self.dir, ["F1"], "decline", "no")["next"])

    @unittest.skipUnless(os.name == "posix", "file modes")
    def test_the_record_is_private_and_leaves_no_temporary_file(self):
        decisions.decide(self.dir, ["F1"], "approve")
        self.assertEqual(os.stat(os.path.join(self.dir, "findings.json")).st_mode & 0o777, 0o600)
        self.assertEqual(os.listdir(self.dir), ["findings.json"])


@needs_openpyxl
class TwoPlacesTests(DecisionCase):
    """The same findings decided in the workbook and with the decide command."""

    def test_an_old_workbook_never_undoes_a_later_decision(self):
        wbk.build(self.dir, self.out)                     # shows F2 as approved
        decisions.decide(self.dir, ["F2"], "decline", "the codes go away next year")
        self.fill(F1=("Approve", None))
        res = wbk.read_decisions(self.out, self.dir)
        self.assertEqual([c["id"] for c in res["changes"]], ["F1"])
        self.assertEqual((self.finding("F2")["status"], self.finding("F1")["decided_in"]), ("declined", "workbook"))

    def test_both_changed_stops_and_shows_both(self):
        wbk.build(self.dir, self.out)
        decisions.decide(self.dir, ["F1"], "decline", "not needed", "data owner")
        self.fill(F1=("Approve", "go ahead"), F3=("Approve", None))
        res = wbk.read_decisions(self.out, self.dir)
        self.assertEqual([c["id"] for c in res["conflicts"]], ["F1"])
        self.assertEqual((res["conflicts"][0]["workbook"], res["conflicts"][0]["saved"]["status"]),
                         ({"status": "approved", "note": "go ahead"}, "declined"))
        self.assertEqual(self.finding("F3")["status"], "proposed")          # nothing was written, F3 included
        res = wbk.read_decisions(self.out, self.dir, {"F1": "saved"})
        self.assertEqual((self.finding("F1")["status"], self.finding("F3")["status"]), ("declined", "approved"))
        res = wbk.read_decisions(self.out, self.dir, {"F1": "workbook"})
        self.assertEqual((res["problems"], self.finding("F1")["status"], self.finding("F1")["decision_note"]),
                         ([], "approved", "go ahead"))

    def test_the_same_decision_in_both_places_is_no_conflict(self):
        wbk.build(self.dir, self.out)
        decisions.decide(self.dir, ["F1"], "modify", "use the first period")
        self.fill(F1=("Modify", "use the  first period\n"))
        res = wbk.read_decisions(self.out, self.dir)
        self.assertNotIn("conflicts", res)
        self.assertEqual((res["changes"], [m["id"] for m in res["modified_needing_rework"]]), ([], ["F1"]))
        self.assertEqual(self.finding("F1")["decided_in"], "decide")

    def test_a_proposal_that_changed_is_not_approved_from_the_older_text(self):
        wbk.build(self.dir, self.out)
        doc = decisions.load(self.dir, "findings.json")
        doc["findings"][0]["recommendation"] = "Delete the metric"
        decisions.save(self.dir, "findings.json", doc)
        self.fill(F1=("Approve", None))
        res = wbk.read_decisions(self.out, self.dir)
        self.assertEqual(list(res["conflicts"][0]["proposal"]), ["recommendation"])
        self.assertEqual(self.finding("F1")["status"], "proposed")

    def test_reading_a_workbook_twice_changes_nothing_the_second_time(self):
        wbk.build(self.dir, self.out)
        self.fill(F1=("Modify", "use the first period"), F2=("Decline", None))
        wbk.read_decisions(self.out, self.dir)
        doc = decisions.load(self.dir, "findings.json")
        doc["findings"][0].update(recommendation="Add a first-period rule", rework_note="first period, as asked")
        decisions.save(self.dir, "findings.json", doc)
        res = wbk.read_decisions(self.out, self.dir)
        self.assertEqual((res["changes"], res["problems"]), ([], []))
        self.assertEqual(decisions.load(self.dir, "findings.json"), doc)

    def test_two_notes_without_a_decision_are_a_conflict_too(self):
        wbk.build(self.dir, self.out)
        doc = decisions.load(self.dir, "findings.json")
        doc["findings"][0]["decision_note"] = "ask finance"
        decisions.save(self.dir, "findings.json", doc)
        self.fill(F1=(None, "ask sales"))
        self.assertEqual(wbk.read_decisions(self.out, self.dir)["conflicts"][0]["why"], "two different notes")

    def test_a_cleared_decision_stays_and_is_named(self):
        wbk.build(self.dir, self.out)
        self.fill(F2=(None, None))
        res = wbk.read_decisions(self.out, self.dir)
        self.assertEqual(self.finding("F2")["status"], "approved")
        self.assertIn("--decision undecided", res["kept"][0])

    def test_a_workbook_with_no_stored_state_is_read_as_before(self):
        wbk.build(self.dir, self.out)
        self.fill(F1=("Approve", None))
        wb = openpyxl.load_workbook(self.out)
        del wb[wbk.STATE_SHEET]
        wb.save(self.out)
        self.assertEqual([c["id"] for c in wbk.read_decisions(self.out, self.dir)["changes"]], ["F1"])

    def test_a_text_that_starts_with_an_equals_sign_stays_text(self):
        doc = decisions.load(self.dir, "findings.json")
        doc["findings"][0]["evidence"]["expected"] = "= the total by region"
        decisions.save(self.dir, "findings.json", doc)
        wbk.build(self.dir, self.out)
        ws = openpyxl.load_workbook(self.out)["Suggested changes"]
        cells = [c for row in ws.iter_rows() for c in row if c.value == "= the total by region"]
        self.assertEqual([c.data_type for c in cells], ["s"])


if __name__ == "__main__":
    unittest.main()
