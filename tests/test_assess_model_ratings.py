"""How bad is it, and is it bad at all: a metric that repeats its total in the groups of an attribute it isn't reached by is
rated by what a query shows, attributes that exist for some entities only aren't reported as losing rows, and a bank with few
expected values says so. Generic models (orders, returns, stores, members). Nothing touches the network.
"""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _hermetic  # noqa: E402,F401  (scrub MSTR_*/proxy env, private secret store)

import copy
import os
import re
import sys
import unittest
import unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skills", "strategy-model-assessment", "scripts"))
sys.path.insert(0, os.path.join(ROOT, "skills", "build-mosaic-model", "scripts"))

import assess_model as am  # noqa: E402
import test_assess_model_several_facts as retail  # noqa: E402


class RepeatedTotalTests(unittest.TestCase):
    def _finding(self, connector=retail._Connector, metrics=None):
        scope = copy.deepcopy(retail._structured("export")[0])
        if metrics is not None:
            scope["metrics"] = [m for m in scope["metrics"] if m["name"] not in metrics]
        runner = connector()
        out = am.check_join_paths(runner, "retail", scope)
        return next(f for f in out["findings"] if f["id"] == "J-partial-reach"), out, runner

    def test_a_total_repeated_under_a_metric_of_the_model_is_high(self):
        f, out, _ = self._finding()
        self.assertEqual(f["impact"], "high")
        self.assertTrue(f["title"].startswith("return rate: wrong, with no error, by some attributes"), f["title"])
        self.assertIn("every group shows its full total (1,000), with no error", f["evidence"]["observed"])
        self.assertIn("wrong in such a group: return rate", f["evidence"]["observed"])
        self.assertTrue(any(p["seen"] == "repeats" and p["anchor"] == "order lines" for p in out["repeated_totals"]))

    def test_without_such_a_metric_it_is_medium(self):
        self.assertEqual(self._finding(metrics=("return rate",))[0]["impact"], "medium")

    def test_a_query_that_fails_is_seen_by_whoever_asks_it(self):
        class Fails(retail._Connector):
            def answer(self, sql):
                m = re.match(r'SELECT "([^"]+)" AS v, COUNT\("([^"]+)"\) AS n', sql)
                if m and m.group(1) not in retail.REACH[retail.TABLE[m.group(2)]]:
                    return retail._error("Query failed: too many intermediate rows")
                return super().answer(sql)
        f, _, _ = self._finding(Fails)
        self.assertEqual(f["impact"], "low")
        self.assertIn("the query fails", f["evidence"]["observed"])

    def test_the_number_of_queries_is_capped_and_the_rest_is_said(self):
        with unittest.mock.patch.object(am, "REPEAT_TESTS", 1):
            f, out, _ = self._finding()
        self.assertEqual(len(out["repeated_totals"]), 1)
        self.assertEqual(out["repeated_totals"][0]["metrics"], ["return rate"])       # what the model combines comes first
        self.assertRegex(f["evidence"]["observed"], r"\d+ more pairs not read")

    def test_in_replay_mode_an_unanswered_pair_is_not_judged(self):
        class Waiting(retail._Connector):
            def answer(self, sql):
                m = re.match(r'SELECT "([^"]+)" AS v, COUNT\("([^"]+)"\) AS n', sql)
                if m and m.group(1) not in retail.REACH[retail.TABLE[m.group(2)]]:
                    raise am.PendingReply("waiting")
                return super().answer(sql)
        f, _, _ = self._finding(Waiting)
        self.assertEqual(f["impact"], "low")
        self.assertIn("Not read live", f["evidence"]["observed"])


class ExpectedLossTests(unittest.TestCase):
    """Orders by members and others; a memberships fact that lists members only, with a tier looked up in a table."""

    SCOPE = {"model": "m", "entity": {"attribute": "customer"}, "anchor": {"metric": "orders", "counts": {"orders": 1000.0}},
             "attributes": [{"name": n, "type": "varchar", "profile": {"distinct_values": float(d)}} for n, d in
                            (("customer", 200), ("tier", 3), ("tier name", 3), ("channel", 4))],
             "metrics": [{"name": "orders", "formula": "sum(orders.{N})"}, {"name": "memberships", "formula": "sum(members.{N})"}],
             "facts": [{"table": "orders", "anchor": "orders", "rows": 1000.0}, {"table": "members", "anchor": "memberships", "rows": 20.0}],
             "attribute_tables": {"customer": ["members", "orders"], "tier": ["members", "tiers"], "tier name": ["tiers"],
                                  "channel": ["orders"]},
             "table_counts": {"orders": {"customer": 200.0}, "members": {"customer": 20.0, "tier": 3.0}},
             "reach": {n: {"orders": {"verdict": "reaches"}, "members": {"verdict": "reaches"}} for n in ("customer", "tier", "tier name")}
             | {"channel": {"orders": {"verdict": "reaches"}, "members": {"verdict": "not_reached"}}}}

    def _probe(self, kept):
        class Runner:
            def call(self, tool, args):
                sql = args["query"]
                own = 'COUNT("memberships")' in sql
                if "AS groups" in sql:
                    tier = '"tier' in sql
                    return retail._table([["groups", "with_rows", "kept"], ["3", "3", str(kept if own else 100 if tier else 1000)]])
                if "AS listed" in sql:
                    return retail._table([["listed"], ["3"]])
                return retail._table([["n"], ["20" if own else "1000"]])
        return am.probe_objects(Runner(), "p", copy.deepcopy(self.SCOPE), attributes=["tier", "tier name", "channel"], metrics=[],
                                calendar_filters=False)

    def test_an_attribute_and_its_lookup_belong_to_the_fact_that_holds_the_key(self):
        self.assertEqual([[f["table"] for f in am.direct_facts(self.SCOPE, n)] for n in ("tier", "tier name", "channel", "customer")],
                         [["members"], ["members"], ["orders"], ["orders", "members"]])
        self.assertEqual(am.direct_facts({"facts": self.SCOPE["facts"]}, "tier"), [])

    def test_they_are_checked_there_and_named_in_one_note(self):
        out = self._probe(kept=20)
        self.assertEqual([a["issues"] for a in out["attributes"]], [[], [], []])
        self.assertEqual([a.get("anchor") for a in out["attributes"]], ["memberships", "memberships", None])
        self.assertEqual(out["narrower_tables"], [{"table": "members", "key": "customer", "keys": 20.0, "of": 200.0,
                                                   "attributes": ["tier", "tier name"]}])
        self.assertIn("2 attribute(s) of members exist for 20 of 200 'customer' values", out["notes"][0])

    def test_rows_lost_on_their_own_table_are_still_reported(self):
        out = self._probe(kept=17)
        self.assertTrue(any("keeps 17 of 20" in x for x in out["attributes"][0]["issues"]), out["attributes"][0])


    def test_a_name_that_ends_in_brackets_is_a_name(self):
        scope = copy.deepcopy(self.SCOPE)
        scope["attribute_tables"]["tier length (months)"] = ["tiers"]
        scope["reach"]["tier length (months)"] = scope["reach"]["tier"]
        self.assertEqual([f["table"] for f in am.direct_facts(scope, "tier length (months)")], ["members"])
        self.assertEqual(am.reach_of(scope, "tier length (months)", "orders"), "reaches")
        self.assertEqual(am.reach_of(scope, "tier (code)", "orders"), "reaches")            # a form is still its attribute's

    def test_a_list_of_some_entities_is_a_subset_only_next_to_a_full_list(self):
        scope = copy.deepcopy(self.SCOPE)
        members = scope["facts"][1]
        self.assertFalse(am.lists_a_subset(scope, members))         # nothing lists all customers: this one lacks some
        scope["facts"].append({"table": "customers", "anchor": "customers", "rows": 200.0, "row_id": "customer"})
        scope["table_counts"]["customers"] = {"customer": 200.0}
        self.assertTrue(am.lists_a_subset(scope, members))
        self.assertFalse(am.lists_a_subset(scope, scope["facts"][-1]))


class ExpectedValueTests(unittest.TestCase):
    def _warn(self, given, path="governed_metric"):
        qs = [{"id": f"Q{i}", "level": i % 5 + 1, "question": f"q{i}", "expected_path": path, "sql": 'SELECT "a" FROM {{MODEL}}',
               "expected": {"source": "inline", "rows": [{"n": 1}]} if i < given else {"source": "none"}} for i in range(9)]
        return [w for w in am.check_bank({"model": "m", "questions": qs})["warnings"] if "expected value" in w]

    def test_fewer_than_a_third_is_said(self):
        self.assertIn("2 of 9 answerable questions", self._warn(2)[0])
        self.assertIn("0 of 9", self._warn(0)[0])
        self.assertEqual(self._warn(3), [])

    def test_questions_with_no_answer_need_none(self):
        self.assertEqual(self._warn(0, "not_answerable"), [])


if __name__ == "__main__":
    unittest.main()
