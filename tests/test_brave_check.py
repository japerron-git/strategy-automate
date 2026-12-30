"""brave.py check: which new metrics could be added without asking, and why the others are skipped. Retail names; no network."""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _hermetic  # noqa: E402,F401  (scrub MSTR_*/proxy env, private secret store)

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skills", "strategy-model-assessment", "scripts"))

import brave  # noqa: E402

MID = "A" * 32
MODEL = {"information": {"objectId": MID, "name": "Retail"},
         "attributes": [{"information": {"objectId": "B" * 32, "name": "Store", "description": "A shop."}, "forms": []},
                        {"information": {"objectId": "C" * 32, "name": "Return Reason", "description": ""}, "forms": []}],
         "factMetrics": [{"information": {"objectId": f"{i:032d}", "name": n, "description": "Known."}} for i, n in enumerate(("Orders", "Sales", "Units"), 1)],
         "metrics": []}
HAVE = {"orders", "sales", "units"}


def _q(qid, sql, **more):
    return {"id": qid, "question": f"Question {qid}?", "best_answer": {"sql": sql}, "expected": {"source": "none"}, **more}


BY_STORE = 'SELECT "store", 1.0 * COUNT("sales") / COUNT("orders") AS rate FROM {{MODEL}} GROUP BY 1 ORDER BY 2 DESC LIMIT 1'
BANK = {"questions": [
    _q("Q001", BY_STORE),
    _q("Q002", 'SELECT "store", COUNT(DISTINCT "stock movement") AS returns FROM {{MODEL}} WHERE "movement type" = \'Return\' '
               'AND "movement date" BETWEEN DATE \'2026-01-01\' AND DATE \'2026-12-31\' GROUP BY 1 ORDER BY 1 LIMIT 100'),
    _q("Q003", 'SELECT "movement type", COUNT(DISTINCT "stock movement") AS movements FROM {{MODEL}} GROUP BY 1'),
    _q("Q004", 'SELECT s AS "store", SUM(n) AS big FROM (SELECT "store" AS s, SUM("sales") AS n FROM {{MODEL}} GROUP BY 1) t GROUP BY 1'),
    _q("Q005", 'SELECT COUNT("orders") AS online FROM {{MODEL}} WHERE "channel" = \'Online\''),
    _q("Q006", 'SELECT SUM("units") AS u FROM {{MODEL}}'),
    _q("Q007", 'SELECT "store", SUM("sales") AS s, SUM("units") AS u FROM {{MODEL}} GROUP BY "store"')]}


def _f(fid, *actions, **more):
    return {"id": fid, "title": "t", "category": "missing_metric", "phase": 5, "status": "proposed", "impact": "low", "effort": "small",
            "recommendation": "r", "evidence": {"observed": "o"}, "actions": list(actions), **more}


def _a(kind, name, proof=None, **args):
    return {"kind": f"create_{kind}_metric", "args": {"name": name, "description": "What it is.", **args}, **({"proof": proof} if proof else {})}


def _count(name, proof=None, **args):
    return _a("conditional", name, proof, count_attribute="Stock Movement", base_metric="Orders", **args)


def _ratio(name="Sales per Order", qid="Q001", **args):
    return _a("compound", name, {"question": qid}, **{"formula": "[Sales] / ZeroToNull([Orders])", **args})


def _judge(*findings, bank=None, have=HAVE, proofs=None):
    return {r["metric"]: r for r in brave.judge({"findings": list(findings)}, bank or BANK, have, proofs or {})}


class ProofTests(unittest.TestCase):
    def test_a_linked_question_that_asks_for_less_is_no_proof_and_never_wrong(self):
        """The metric counts every stock movement, the question linked to it only the returns of one year. Compared with it, a good
        metric would look wrong and be taken out again."""
        linked = {"tests": ["Q002"], "evidence": {"questions": ["Q002"]}}
        for action in (_count("Stock Movements"), _count("Stock Movements", {"question": "Q002"})):
            got = _judge(_f("F1", action, **linked))["Stock Movements"]
            self.assertEqual(got["state"], "skip")
            self.assertTrue(got["why"].startswith("no proof: "), got["why"])
            self.assertNotIn("wrong", got["why"])
        self.assertIn("counts only 2026-01-01, 2026-12-31, return", got["why"])
        self.assertEqual(_judge(_f("F1", _count("Stock Movements", {"question": "Q003"}), **linked))["Stock Movements"]["state"], "add")

    def test_a_question_that_asks_for_more_is_no_proof_either(self):
        got = _judge(_f("F1", _count("Returns", {"question": "Q003"}, attribute="Movement Type", elements=["Return"])))["Returns"]
        self.assertEqual((got["state"], got["why"]), ("skip", "no proof: Q003 doesn't measure the same, its SQL never says return"))
        same = _judge(_f("F1", _count("Returns 2026", {"question": "Q002"}, attribute="Movement Type", elements=["Return"],
                                      ranges=[["Movement Date", "between", "2026-01-01", "2026-12-31"]])))["Returns 2026"]
        self.assertEqual(same["state"], "add")

    def test_a_ratio_is_not_proven_by_a_count_nor_a_count_by_a_ratio(self):
        for action in (_ratio(qid="Q003"), _count("Stock Movements", {"question": "Q001"})):
            got = next(iter(_judge(_f("F1", action)).values()))
            self.assertEqual(got["state"], "skip")
            self.assertIn("a ratio and", got["why"])

    def test_the_missing_total_or_grouping_is_derived(self):
        proof = _judge(_f("F1", _ratio()))["Sales per Order"]["proof"]
        self.assertEqual(proof["reference"], {
            "total": 'SELECT 1.0 * COUNT("sales") / COUNT("orders") AS "rate" FROM {{MODEL}}',
            "grouped": 'SELECT "store", 1.0 * COUNT("sales") / COUNT("orders") AS "rate" FROM {{MODEL}} GROUP BY 1'})      # all stores, not the first
        self.assertEqual(proof["metric"]["grouped"], 'SELECT "store", SUM("sales per order") AS "rate" FROM {{MODEL}} GROUP BY 1')
        self.assertEqual((proof["way"], proof["derived"]), ("b", "the total"))
        online = _count("Online Orders", {"question": "Q005"}, attribute="Channel", elements=["Online"])
        proof = _judge(_f("F1", online))["Online Orders"]["proof"]
        self.assertEqual((proof["derived"], proof["grouped_by"]), ("the grouping", ["store"]))      # as the bank groups orders
        self.assertEqual(proof["reference"]["grouped"], 'SELECT "store", COUNT("orders") AS "online" FROM {{MODEL}} WHERE "channel" = \'Online\' GROUP BY 1')
        self.assertEqual(proof["metric"]["total"], 'SELECT SUM("online orders") AS "online" FROM {{MODEL}}')      # the metric has the condition itself

    def test_what_cannot_be_derived_safely_is_no_proof(self):
        lonely = {"questions": [_q("Q006", 'SELECT SUM("units") AS u FROM {{MODEL}}')]}
        for bank, qid, part in ((BANK, "Q004", "nested SQL"), (BANK, "Q099", "no question Q099"), (BANK, "Q007", "which figure"),
                                (lonely, "Q006", "only a total"), ({"questions": [_q("Q008", BY_STORE + " HAVING 1 = 1")]}, "Q008", "HAVING"),
                                ({"questions": [_q("Q009", 'SELECT "store", SUM("sales") OVER () AS x FROM {{MODEL}} GROUP BY 1')]}, "Q009", "OVER"),
                                ({"questions": [{"id": "Q010", "question": "?"}]}, "Q010", "no best answer"),
                                ({"questions": [_q("Q011", 'SELECT "store", "sales" AS x FROM {{MODEL}} GROUP BY 1')]}, "Q011", "which figure"),
                                ({"questions": [_q("Q012", 'SELECT SUM("sales") AS x FROM {{MODEL}} GROUP BY "store"')]}, "Q012", "doesn't show")):
            got = _judge(_f("F1", _ratio(qid=qid, formula="[Units] + [Sales]")), bank=bank)["Sales per Order"]
            self.assertEqual(got["state"], "skip", qid)
            self.assertIn(part, got["why"])
        named = _a("compound", "Sales per Order", {"question": "Q007", "measure": "u"}, formula="[Units] + [Sales]")
        self.assertIn('SUM("units") AS "u"', _judge(_f("F1", named))["Sales per Order"]["proof"]["reference"]["total"])

    def test_a_best_answer_that_reads_the_new_metric_proves_nothing(self):
        bank = {"questions": [_q("Q001", 'SELECT "store", SUM("sales per order") AS rate FROM {{MODEL}} GROUP BY 1')]}
        self.assertIn("which this batch adds", _judge(_f("F1", _ratio()), bank=bank)["Sales per Order"]["why"])

    def test_an_expected_answer_counts_only_when_it_is_older_and_not_the_same_sql(self):
        rows = [{"rate": 2.0}, {"store": "North", "rate": 1.5}]
        def way(finding=(), **question):
            bank = {"questions": [{**BANK["questions"][0], **question}]}
            return _judge(_f("F1", _ratio(), **dict(finding)), bank=bank)["Sales per Order"]["proof"]
        inline = {"source": "inline", "rows": rows}
        later = {"introduced_in_round": 2}
        self.assertEqual(way(later, expected=inline)["way"], "a")
        self.assertEqual(way(later, expected={"source": "inline", "rows": rows[:1]})["way"], "b")                # only a total
        self.assertEqual(way(expected=inline)["way"], "b")                                                       # same round: can't tell
        self.assertEqual(way(later, expected=inline, expected_history=[{"round": 2}])["way"], "b")               # set with the batch
        self.assertEqual(way(later, expected={"source": "same_model_sql", "sql": BY_STORE, "rows": rows})["way"], "b")

    def test_what_the_question_says_beyond_the_metric_is_shown_for_a_metric_with_a_source(self):
        """The source can hold the condition itself ('Sales' may leave out returns): nobody can read that offline."""
        proof = _judge(_f("F1", _a("conditional", "Online Sales", {"question": "Q013"}, source_metric="Sales", attribute="Channel", elements=["Online"])), bank={
            "questions": [_q("Q013", 'SELECT "store", SUM(CASE WHEN "channel" = \'Online\' AND "returned" = 0 THEN "sales" END) AS s FROM {{MODEL}} GROUP BY 1')]})
        self.assertEqual(proof["Online Sales"]["proof"]["to_judge"], {"values": ["0"], "metrics": ["Sales"]})

    def test_proofs_can_come_from_a_file(self):
        self.assertEqual(_judge(_f("F1", _count("Stock Movements")), proofs={"stock movements": {"question": "Q003"}})["Stock Movements"]["state"], "add")
        with self.assertRaises(brave.Refused):
            _judge(_f("F1", _count("Stock Movements")), proofs={"nothing": {"question": "Q003"}})


class BatchTests(unittest.TestCase):
    def test_what_is_open_or_not_a_new_metric_is_skipped(self):
        for more, args, part in (({"status": "declined"}, {}, "you declined it"), ({"status": "verified"}, {}, "already in the model"),
                                 ({"status": "modified"}, {}, "you asked for a change"), ({"needs_answer": True}, {}, "waits for your answer"),
                                 ({}, {"replace": True}, "rewrites a metric"), ({}, {"name": "Orders"}, "already has a metric"),
                                 ({}, {"description": ""}, "no description"), ({}, {"formula": "[Sales] / [Visits]"}, "reads Visits"),
                                 ({"status": "failed"}, {}, "'failed'")):
            got = next(iter(_judge(_f("F1", _ratio(**args), **more)).values()))
            self.assertEqual(got["state"], "skip")
            self.assertIn(part, got["why"])
        answered = _judge(_f("F1", _ratio(), status="approved", needs_answer=True))["Sales per Order"]
        self.assertEqual(answered["state"], "add")      # it was answered
        fact = {"kind": "add_column_fact_metric", "args": {"name": "Visits", "description": "d"}}
        self.assertIn("fact metric", _judge(_f("F1", fact))["Visits"]["why"])
        retype = _f("F0", {"kind": "change_column_type", "args": {}})
        self.assertIn("waits for F0", _judge(retype, _f("F1", _ratio(), depends_on=["F0"]))["Sales per Order"]["why"])
        self.assertEqual(_judge({**retype, "status": "applied"}, _f("F1", _ratio(), depends_on=["F0"]))["Sales per Order"]["state"], "add")

    def test_a_metric_built_on_a_skipped_one_is_skipped(self):
        got = _judge(_f("F1", _count("Stock Movements")), _f("F2", _ratio("Movements per Order", formula="[Stock Movements] / ZeroToNull([Orders])")))
        self.assertEqual(got["Movements per Order"]["why"], "it is built on Stock Movements, which is skipped")
        self.assertNotIn("proof", got["Movements per Order"])

    def test_ten_metrics_at_most_and_a_weighted_average_makes_three(self):
        many = [_f(f"F{i:02d}", _ratio(f"Ratio {i}")) for i in range(9)]
        weighted = _f("F20", {"kind": "create_weighted_average", "proof": {"question": "Q001"}, "args": {
            "name": "Weighted", "description": "d", "value_metric": "Sales", "weight_metric": "Orders", "numerator_name": "Top", "denominator_name": "Bottom"}})
        got = _judge(*many, weighted, _f("F21", _ratio("Last")), _f("F22", _ratio("One more")))
        self.assertEqual([n for n, r in got.items() if r["state"] == "later"], ["Weighted", "One more"])
        self.assertEqual(sum(r["makes"] for r in got.values() if r["state"] == "add"), 10)
        base = _f("F00", _count("Stock Movements", {"question": "Q003"}))
        after = _f("F01", _a("compound", "Twice", {"question": "Q003"}, formula="[Stock Movements] * 2"))
        self.assertEqual([r["state"] for r in _judge(after, base).values()], ["add", "add"])


class CommandTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        self.write("export.json", {"model": [MODEL]})
        self.write("question_bank.json", BANK)

    def write(self, name, doc):
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
            json.dump(doc, f)

    def files(self):
        out = {}
        for n in os.listdir(self.dir):
            with open(os.path.join(self.dir, n), encoding="utf-8") as f:
                out[n] = f.read()
        return out

    def run_it(self, *findings, extra=()):
        self.write("findings.json", {"model": "Retail", "findings": list(findings)})
        before = self.files()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = brave.main(["check", "--dir", self.dir, "--model-export", os.path.join(self.dir, "export.json"), *extra])
        after = self.files()
        self.assertEqual({n: after[n] for n in before}, before)
        return code, out.getvalue() + err.getvalue()

    def test_the_report_and_what_the_normal_route_would_ask(self):
        where = os.path.join(self.dir, "brave_check.json")
        code, text = self.run_it(_f("F1", _ratio(), _count("Stock Movements", {"question": "Q003"})), _f("F2", _count("Returns")),
                                 _f("F3", _a("compound", "Movements Twice", {"question": "Q003"}, formula="[Stock Movements] * 2")),
                                 _f("F4", _ratio("Old"), status="verified"), extra=["--out", where])
        self.assertEqual(code, 0)
        for part in ("4 metrics to look at (1 more already in the model)", "WOULD BE ADDED: 3", "SKIPPED: 1", "  Returns (F2): no proof", "not that the number is right"):
            self.assertIn(part, text)
        # one decision a finding; begin, the two that stand alone, the one built on them, certify
        self.assertIn("2 decisions (one a finding), 4 prompts in the terminal, 1 command. Brave mode: no decisions, 1 prompt", text)
        with open(where, encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)["normal_route"]["questions"]), 4)
        self.assertEqual(self.run_it(_f("F2", _count("Returns")))[0], 1)

    def test_descriptions_are_counted_against_the_text_that_is_there(self):
        items = [{"object_type": "attribute", "current_name": "return reason", "description": "Why it came back."},
                 {"object_type": "attribute", "current_name": "Store", "description": "A shop. Closed ones included."},
                 {"object_type": "fact_metric", "current_name": "Orders", "description": "Something else."},
                 {"object_type": "fact_metric", "current_name": "Sales", "description": "Gross.", "append": True},
                 {"object_type": "fact_metric", "current_name": "Nowhere", "description": "x"},
                 {"object_type": "fact_metric", "current_name": "Units", "new_name": "Pieces"}]
        code, text = self.run_it(_f("F1", {"kind": "rename_describe", "args": {"items": items}}),
                                 _f("F2", {"kind": "rename_describe", "args": {"items": items}}, status="declined"))
        self.assertEqual(code, 1)
        self.assertIn("1 would fill a blank one, 2 would add a sentence, 1 would replace a text, 1 couldn't be compared. Blank in the model: 1 of 5", text)

    def test_without_a_bank_it_says_what_to_run(self):
        os.remove(os.path.join(self.dir, "question_bank.json"))
        code, text = self.run_it(_f("F1", _ratio()))
        self.assertEqual(code, 2)
        for part in ("make a small question bank for Retail", f"publish --model-id {MID}", f"certify --object-id {MID}"):
            self.assertIn(part, text)

    def test_a_model_it_cannot_read_is_refused(self):
        for doc in ({"model": []}, {"model": [{"information": {"name": "Retail"}}]}):
            self.write("export.json", doc)
            code, text = self.run_it(_f("F1", _ratio()))
            self.assertEqual((code, "can't be read" in text), (2, True))


if __name__ == "__main__":
    unittest.main()
