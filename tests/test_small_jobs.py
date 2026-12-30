"""The jobs that need no assessment: ask the questions again and compare, and check a batch of new metrics or of names and
descriptions before the user reads it. Each batch can be planned from its findings file alone. Retail names; no network.
"""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _hermetic  # noqa: E402,F401  (scrub MSTR_*/proxy env, private secret store)

import contextlib
import copy
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skills", "strategy-model-assessment", "scripts"))
sys.path.insert(0, os.path.join(ROOT, "skills", "build-mosaic-model", "scripts"))

import assess_model as am  # noqa: E402
import batch_check  # noqa: E402
import regression  # noqa: E402

SCOPE = {"model": "Store Sales", "attributes": [{"name": "Region", "type": "varchar", "description": "Sales region."},
                                                {"name": "Channel", "type": "varchar", "description": ""}],
         "metrics": [{"name": "Sales", "type": "double", "description": "Net of discounts.", "formula": "sum(orders.sales)"},
                     {"name": "Orders", "type": "bigint", "description": "", "formula": "count(orders.id)"},
                     {"name": "Average Order", "type": "double", "description": "d", "formula": "({Sales}/Orders)"}]}
CASE = {"who": "The buyers, every month", "decides": "which products to drop"}
THREE = {"questions": ["How much came back?", "Which stores get most returns?", "Is it getting worse?"]}


def _finding(fid="N1", kind="create_compound_metric", serves=THREE, **args):
    return {"id": fid, "title": "t", "category": "missing_metric", "impact": "medium", "effort": "small", "status": "approved",
            "evidence": {"observed": "o"}, "recommendation": "r", "checks": [{"command": "scope", "expect": "there"}], "serves": serves,
            "actions": [{"kind": kind, "args": args}]}


def _metric(name="Sales per Region", formula="[Sales] / [Regions]", **more):
    return _finding(name=name, formula=formula, description="Read it by region.", join="outer", **more)


def _texts(*items):
    return dict(_finding(kind="rename_describe", items=list(items)), category="description", phase=6)


def _plan(findings):
    with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()) as out:
        am._write_json(os.path.join(d, "findings.json"), {"version": 1, "model": "Store Sales", "findings": findings})
        code = am.main(["plan", "--findings", os.path.join(d, "findings.json"), "--out", os.path.join(d, "plan.json"),
                        "--bundle-dir", os.path.join(d, "b")])
    return code, json.loads(out.getvalue())


class MetricBatchTests(unittest.TestCase):
    def _check(self, *findings):
        return batch_check.check_metrics({"findings": list(findings)}, SCOPE)

    def _problems(self, *findings):
        return self._check(*findings)["problems"]

    def test_a_metric_that_earns_its_place(self):
        out = batch_check.check_metrics({"findings": [_metric()]}, SCOPE)
        self.assertEqual(out["problems"], [])
        self.assertGreater(out["adds"]["est_tokens"], 10)
        self.assertRegex(out["adds"]["share_of_description"], r"^\d+\.\d%$")

    def test_it_serves_three_different_questions_or_a_use_case(self):
        self.assertIn("serves 1 question(s)", self._problems(_metric(serves={"questions": ["a?", "A?", " a? "]}))[0])
        self.assertIn("serves 1 question(s)", self._problems(_metric(serves={"questions": "Which stores?"}))[0])
        self.assertIn("serves 0 question(s)", self._problems(_metric(serves=None))[0])
        self.assertEqual(self._problems(_metric(serves={"use_case": CASE})), [])

    def test_a_use_case_says_who_uses_it_and_what_they_decide(self):
        # seen live 2026-12-30: "<team> needs <thing>" passed as a use case
        got = self._problems(_metric(serves={"use_case": "Buying needs returns"}))
        self.assertIn("who uses it and what they decide with it ('Buying needs returns' doesn't)", got[0])
        for case in ({"who": "Buyers"}, {"who": " ", "decides": "what to drop"}, {}):
            self.assertEqual(len(self._problems(_metric(serves={"use_case": case}))), 1, case)

    def test_the_script_does_not_judge_what_was_written(self):
        out = self._check(_metric(serves={"use_case": {"who": "x", "decides": "y"}}))
        self.assertEqual(out["problems"], [])
        self.assertIn("  Used by: x. Decides with it: y", out["metrics"][0]["for_the_user"])

    def test_a_metric_shares_the_questions_of_one_it_is_built_on(self):
        # the shape of a real batch (2026-12-30): three questions between a count and the same count for a period
        count = _finding("N1", "add_column_fact_metric", {"questions": ["Up or down?"], "use_case": "Buying needs returns"},
                         name="Returns", column="return id", function="count", description="d")
        year = _finding("N2", "create_conditional_metric", {"questions": ["How many last year?", "Which stores have most?"]},
                        name="Returns (12m)", source_metric="returns", ranges=[["Order Date", "between", "2025-01-01", "2025-12-31"]], description="d")
        out = self._check(count, year)
        self.assertEqual(out["problems"], [])
        told = out["metrics"][0]["for_the_user"]
        self.assertIn("  Question: Up or down?", told)
        self.assertIn("  Question: How many last year? (of a metric in the same family)", told)
        self.assertTrue(any("Buying needs returns (not said: who" in x for x in told))
        rate = _metric("Return Rate", "{Returns (12m)} / Orders", serves=None)
        self.assertEqual(self._problems(count, year, dict(rate, id="N3")), [])
        alone = dict(_metric("Margin", serves={"questions": ["a?", "b?"]}), id="N4")
        self.assertEqual([p[:14] for p in self._problems(count, year, alone)], ["N4: 'Margin' s"])

    def test_an_unclear_term_keeps_the_question_and_the_answer(self):
        term = {"term": "returns", "asked": "Do exchanges count?", "answer": "no, money back only"}
        out = self._check(dict(_metric(), terms=[term]))
        self.assertEqual(out["problems"], [])
        self.assertIn("  Asked about 'returns': Do exchanges count? You said: no, money back only", out["metrics"][0]["for_the_user"])
        self.assertIn("  Unclear terms: you were asked about none.", self._check(_metric())["metrics"][0]["for_the_user"])
        self.assertIn("the term 'returns' has no answer", self._problems(dict(_metric(), terms=[{**term, "answer": ""}]))[0])
        self.assertIn("terms is a list", self._problems(dict(_metric(), terms="returns"))[0])

    def test_it_repeats_no_metric(self):
        self.assertIn("already has a metric called 'Sales'", self._problems(_metric(name="sales"))[0])
        self.assertIn("calculates what 'Average Order' does", self._problems(_metric(formula="([Sales] / [Orders])"))[0])
        self.assertIn("calculates what 'A' does", self._problems(_metric(name="A"), dict(_metric(name="B"), id="N2"))[0])

    def test_a_batch_has_ten_at_most_and_a_weighted_average_makes_three(self):
        many = [dict(_metric(name=f"M{i}", formula=f"[Sales] / [R{i}]"), id=f"N{i}") for i in range(11)]
        self.assertIn("11 metrics in one batch", self._problems(*many)[0])
        weighted = _finding("W", "create_weighted_average", name="W", description="d", numerator_name="Wn", denominator_name="Wd")
        self.assertIn("11 metrics in one batch", self._problems(*many[:8], weighted)[0])
        self.assertEqual(self._problems(*many[:7], weighted), [])

    def test_it_only_adds(self):
        self.assertTrue(any("rewrites" in p for p in self._problems(_metric(replace=True))))
        self.assertIn("adds no metric", self._problems(_finding(kind="change_column_type", column="x", type="date"))[0])

    def test_it_plans_from_the_findings_alone(self):
        code, out = _plan([_metric()])
        self.assertEqual((code, out["problems"], out["phases"]), (0, [], [5]))


class FolderTests(unittest.TestCase):
    """A second batch on the same model never overwrites the first, nor what its plan left under ignore/apply/."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def _folder(self, job="metrics"):
        with mock.patch.object(batch_check, "ROOT", self.root), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(batch_check.main(["folder", "--job", job, "--project", "Retail", "--model", "Store Sales"]), 0)
        return json.loads(out.getvalue())

    def test_a_second_batch_gets_a_folder_of_its_own(self):
        first = self._folder()
        self.assertEqual(os.path.basename(first["folder"]), "store-sales-metrics")
        self.assertEqual(self._folder()["folder"], first["folder"])        # nothing in it yet
        kept = os.path.join(first["folder"], "findings.json")
        am._write_json(kept, {"findings": [_metric()]})
        second = self._folder()
        self.assertEqual(os.path.basename(second["folder"]), "store-sales-metrics-2")
        self.assertIn("holds an earlier batch", second["note"])
        am._write_json(os.path.join(second["folder"], "findings.json"), {"findings": []})
        self.assertEqual(os.path.basename(self._folder()["folder"]), "store-sales-metrics-3")
        self.assertEqual(os.path.basename(self._folder("texts")["folder"]), "store-sales-texts")
        self.assertEqual(am._load_json(kept)["findings"][0]["id"], "N1")

    def test_their_plans_have_folders_of_their_own_too(self):
        bundles = []
        for _ in range(2):
            folder = self._folder()["folder"]
            am._write_json(os.path.join(folder, "findings.json"), {"version": 1, "model": "Store Sales", "findings": [_metric()]})
            with contextlib.redirect_stdout(io.StringIO()) as out:
                am.main(["plan", "--findings", os.path.join(folder, "findings.json"), "--out", os.path.join(folder, "change_plan.json")])
            bundles.append(json.loads(out.getvalue())["bundle_dir"])
        self.assertEqual(bundles, ["ignore/apply/store-sales-metrics", "ignore/apply/store-sales-metrics-2"])


class TextBatchTests(unittest.TestCase):
    def _problems(self, *items):
        return batch_check.check_texts({"findings": [_texts(*items)]}, SCOPE)["problems"]

    def test_names_and_descriptions(self):
        good = {"object_type": "attribute", "current_name": "channel", "new_name": "Sales Channel", "description": "Web, phone or store."}
        self.assertEqual(self._problems(good), [])
        code, out = _plan([_texts(good)])
        self.assertEqual((code, out["problems"], out["phases"]), (0, [], [6]))

    def test_two_objects_never_end_with_one_name(self):
        self.assertIn("would both be called 'region'", self._problems({"object_type": "attribute", "current_name": "Channel", "new_name": "Region"})[0])
        self.assertEqual(self._problems({"object_type": "attribute", "current_name": "Channel", "new_name": "Region"},
                                        {"object_type": "attribute", "current_name": "Region", "new_name": "Channel"}), [])

    def test_unknown_objects_double_changes_and_other_kinds(self):
        item = {"object_type": "metric", "current_name": "Profit", "description": "d"}
        self.assertIn("no metric called 'Profit'", self._problems(item)[0])
        twice = {"object_type": "metric", "current_name": "Orders", "description": "d"}
        self.assertIn("changed twice", self._problems(twice, twice)[0])
        self.assertIn("changes more than names", batch_check.check_texts({"findings": [_metric()]}, SCOPE)["problems"][0])

    def test_the_command_fails_on_an_empty_batch(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()) as out:
            for name, doc in (("f", {"findings": []}), ("s", SCOPE)):
                am._write_json(os.path.join(d, name), doc)
            self.assertEqual(batch_check.main(["texts", "--findings", os.path.join(d, "f"), "--scope", os.path.join(d, "s")]), 1)
        self.assertIn("nothing in it", out.getvalue())


class RegressionTests(unittest.TestCase):
    BANK = {"model": "Store Sales", "questions": [
        {"id": f"Q{i}", "level": 1, "area": "a", "question": f"Question {i}?", "expected_path": "governed_metric",
         "sql": f'SELECT SUM("m{i}") AS n FROM {{{{MODEL}}}}', "expected": {"source": "inline", "rows": [{"n": 10}]}} for i in (1, 2, 3)]}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        am._write_json(os.path.join(self.dir, "question_bank.json"), copy.deepcopy(self.BANK))

    def _run(self, values, *more):
        class Runner:
            def call(self, tool, args):
                n = next(v for i, v in values.items() if f'"m{i}"' in args["query"])
                return {"content": [{"type": "text", "text": f"| n |\n| --- |\n| {n} |"}]}
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = regression.main(["--project", "p", "--dir", self.dir, *more], runner_factory=Runner)
        return code, out.getvalue() + err.getvalue()

    def _before(self, **verdicts):
        am._write_json(os.path.join(self.dir, "graded.json"), {"model": "Store Sales", "questions": [
            {"id": i, "verdict": v} for i, v in verdicts.items()]})

    def test_what_got_worse_and_better(self):
        self._before(Q1="pass", Q2="fail", Q3="fail")
        code, text = self._run({1: 9, 2: 10, 3: 9})
        self.assertEqual(code, 1)
        self.assertIn("WORSE: 1 passed before", text)
        self.assertIn("Q1 (fail): Question 1?", text)
        self.assertIn("didn't before: Q2", text)
        self.assertIn("Still don't pass: Q3", text)

    def test_no_regression_and_the_round_stays_as_it_was(self):
        self._before(Q1="pass", Q2="pass", Q3="pass")
        with open(os.path.join(self.dir, "graded.json"), encoding="utf-8") as f:
            was = f.read()
        code, text = self._run({1: 10, 2: 10, 3: 10})
        self.assertEqual(code, 0, text)
        self.assertIn("No regression.", text)
        with open(os.path.join(self.dir, "graded.json"), encoding="utf-8") as f:
            self.assertEqual(f.read(), was)

    def test_questions_left_out_are_no_regression(self):
        self._before(Q1="pass", Q2="pass", Q3="pass")
        code, text = self._run({2: 10}, "--only", "Q2")
        self.assertEqual((code, "1 of 1 questions pass" in text), (0, True), text)

    def test_without_a_round_to_compare_with_it_says_so(self):
        code, text = self._run({1: 10})
        self.assertEqual(code, 2)
        self.assertIn("No graded round to compare with", text)

    def test_replay_mode_says_what_is_missing(self):
        self._before(Q1="pass")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code = regression.main(["--project", "p", "--dir", self.dir, "--replies", os.path.join(self.dir, "replies")])
        self.assertEqual(code, 3)
        self.assertIn("4 replies are missing", err.getvalue())


if __name__ == "__main__":
    unittest.main()
