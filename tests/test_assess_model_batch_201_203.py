"""The batch of items 201-203 and what was found with them: a filter finding closes only when every fact it names was
tested, a derived metric's zeros are compared under its own grouping and filter, parts of two dates of different tables
aren't paired, a calendar filter tested on one fact says nothing about another, and which metrics the bank reads.
Generic models (orders, returns, customers). Nothing touches the network.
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


def _scope_with_gap(attribute="month", facts=("orders", "returns"), **kw):
    """The retail scope with one filter the export predicts ignored on `facts`."""
    scope = copy.deepcopy(retail._structured("export")[0])
    for f in facts:
        scope["reach"].setdefault(attribute, {})[f] = {"verdict": "reaches"}
    scope["export_checks"] = {"filter_path_gaps": [{
        "attribute": attribute.title(), "facts": list(facts),
        "proposal": {"parent": attribute.title(), "child": "Order Date", "table": "CALENDAR"}, **kw}]}
    return scope


class Connector(retail._Connector):
    """Filters on `month` hold on the facts named in `applies` and are ignored on the others."""

    def __init__(self, applies=()):
        super().__init__()
        self.applies = {a for a, t in retail.TABLE.items() if t in applies}

    def answer(self, sql):
        m = re.match(r'SELECT "month" AS v, COUNT\("([^"]+)"\) AS n', sql)
        if m:
            n = retail.ROWS[m.group(1)]
            return retail._table([["v", "n"], ["1", str(n / 10)], ["2", str(n / 5)]])
        m = re.match(r'SELECT COUNT\("([^"]+)"\) AS n FROM "[^"]+" WHERE "month" = ', sql)
        if m:
            n = retail.ROWS[m.group(1)]
            return retail._table([["n"], [str(n / 10 if m.group(1) in self.applies else n)]])
        if sql.startswith("SELECT MAX(n0)"):                 # one month per order date: the proposal fits
            return retail._table([["m0"], ["1"]])
        return super().answer(sql)


def _probe(scope, connector, **kw):
    out = am.probe_objects(connector, "retail", scope, attributes=["month"], metrics=[], round_no=1, **kw)
    return out, {f["id"]: f for f in out["findings"]}


class FilterFindingTests(unittest.TestCase):
    OK = {"verdict": "joined", "filter": {"verdict": "ok"}}
    BAD = {"verdict": "joined", "filter": {"verdict": "ignored"}}

    def _close(self, finding, scope, **per_anchor):
        names = {"orders": "order lines", "returns": "returned units"}
        tested = am.join_paths_tested({"month": {names[k]: v for k, v in per_anchor.items()}}, scope)
        return am.resolved_findings({"findings": [finding]}, [], tested=tested)

    def test_a_finding_of_the_export_alone_names_the_facts_it_is_about(self):
        scope = _scope_with_gap()
        with unittest.mock.patch.object(am, "EXPORT_FILTER_TESTS", 0):      # past the cap: predicted, not asked
            _, found = _probe(scope, Connector(), calendar_filters=False)
        self.assertEqual(found["J-filter-month"]["checks"][0]["anchors"], ["order lines", "returned units"])

    def test_it_closes_only_when_the_filter_holds_on_every_one_of_them(self):
        scope = _scope_with_gap()
        for checks in ({"anchors": ["order lines", "returned units"]}, {}):       # {}: a finding of an earlier engine
            f = {"id": "J-filter-month", "source": "probe", "status": "approved", "checks": [
                {"command": "join-paths", "attribute": "month", "expect": "filter ok", **checks}]}
            self.assertEqual(self._close(f, scope, orders=self.OK)["not_checked"], ["J-filter-month"], checks)
            self.assertEqual(self._close(f, scope, orders=self.OK, returns=self.BAD)["not_checked"], ["J-filter-month"])
            # tested everywhere and right: closed, though the export still predicts the gap
            self.assertEqual(self._close(f, scope, orders=self.OK, returns=self.OK)["resolved"], ["J-filter-month"])

    def test_a_fact_left_out_of_this_scope_keeps_an_earlier_finding_open(self):
        scope = _scope_with_gap()
        scope["facts"] = [f for f in scope["facts"] if f["table"] == "orders"]
        f = {"id": "J-filter-month", "source": "probe", "status": "approved",
             "checks": [{"command": "join-paths", "attribute": "month", "expect": "filter ok"}]}
        self.assertEqual(self._close(f, scope, orders=self.OK)["not_checked"], ["J-filter-month"])


class CalendarFilterTests(unittest.TestCase):
    def test_a_test_on_one_fact_says_nothing_about_another(self):
        scope = _scope_with_gap(facts=("returns",))
        scope["reach"]["month"]["orders"] = {"verdict": "reaches"}
        out, found = _probe(scope, Connector(applies=("orders",)))
        self.assertEqual((out["calendar_filters"]["month"]["anchor"], out["calendar_filters"]["month"]["verdict"]),
                         ("order lines", "ok"))
        self.assertIn("J-filter-month", found)
        self.assertEqual(found["J-filter-month"]["checks"][0]["anchors"], ["returned units"])
        self.assertIn("with returned units", found["J-filter-month"]["evidence"]["observed"])

    def test_the_facts_it_wasnt_tried_on_are_asked_too(self):
        _, found = _probe(_scope_with_gap(), Connector(applies=("orders",)))
        self.assertEqual(found["J-filter-month"]["checks"][0]["anchors"], ["returned units"])
        out, found = _probe(_scope_with_gap(), Connector(applies=("orders", "returns")))
        self.assertEqual(found, {})
        self.assertTrue(any("live filter test applied it" in w for w in out["warnings"]))

    def test_an_ignored_calendar_filter_keeps_the_relationship_the_export_proposes(self):
        _, found = _probe(_scope_with_gap(), Connector())
        self.assertEqual([a["kind"] for a in found["J-filter-month"]["actions"]], ["wire_relationships"])
        self.assertEqual(found["J-filter-month"]["checks"][0]["anchors"], ["order lines", "returned units"])


class OperandGroupTests(unittest.TestCase):
    """A derived metric of the returns fact, whose operand isn't in the probe list."""

    def _run(self, blank_for_operand=()):
        scope = copy.deepcopy(retail._structured("export")[0])
        scope["metrics"].append({"name": "damaged share", "type": "double",
                                 "formula": "{damaged units} / ZeroToNull({returned units})"})
        scope["metrics"].append({"name": "damaged units", "type": "double", "formula": "sum(returns.{DAMAGED})"})
        for a in scope["attributes"]:
            if a["name"] == "return date":
                a["profile"]["distinct_values"] = 3.0

        class Returns(retail._Connector):
            def answer(self, sql):
                if " AS g, " in sql:
                    cols = re.findall(r'SUM\("([^"]+)"\) AS (m\d+)', sql)
                    days = ["2026-01-01", "2026-01-02", "2026-01-03"] if '"return date" AS VARCHAR) AS g' in sql else ["North"]
                    value = {"damaged share": "0", "damaged units": "0", "returned units": "50"}
                    return retail._table([["g"] + [c for _, c in cols]] + [
                        [d] + ["" if (d, n) in blank_for_operand else value.get(n, "1") for n, _ in cols] for d in days])
                if sql.startswith('SELECT CAST("return date" AS VARCHAR) AS v'):
                    return retail._table([["v", "n"], ["2026-01-01", "40"], ["2026-01-02", "60"]])
                if sql.startswith('SELECT CAST("region" AS VARCHAR) AS v'):
                    return retail._table([["v", "n"], ["North", "1000"]])
                return super().answer(sql)
        runner = Returns()
        out = am.probe_objects(runner, "retail", scope, period="order date", split="region", attributes=[],
                               metrics=["damaged share"], calendar_filters=False)
        return out["metrics"][0], runner.calls

    def test_the_operands_are_asked_by_the_metrics_own_period_and_filter(self):
        item, calls = self._run()
        self.assertEqual(item["grouped_by"], {"period": "return date", "partner": "region"})
        asked = [q for q in calls if 'SUM("damaged units")' in q and " AS g, " in q]
        self.assertEqual(len(asked), 2)
        self.assertTrue(asked[0].startswith('SELECT CAST("return date" AS VARCHAR) AS g'), asked)
        self.assertIn('WHERE "return date" = ', asked[1])             # by the partner: with the metric's own filter
        self.assertFalse(any("reads 0 in" in x for x in item["issues"]), item["issues"])   # real zeros

    def test_a_blank_operand_in_the_same_group_is_still_found(self):
        day = "2026-01-02"
        item, _ = self._run(blank_for_operand={(day, "damaged units"), (day, "returned units")})
        self.assertTrue(any("reads 0 in 1 group(s) of 'return date'" in x and day in x for x in item["issues"]), item["issues"])


class ScopedZeroTests(unittest.TestCase):
    def _issue(self, where):
        scope = {"model": "m", "anchor": {"metric": "orders", "counts": {"orders": 10.0}}, "attributes": [
            {"name": "region", "type": "varchar", "profile": {"distinct_values": 4.0}}],
            "metrics": [{"name": "orders", "formula": "count(orders.{ID})"}, {"name": "late orders", "formula": "Sum({Orders})"},
                        {"name": "late rate", "formula": "{late orders} / ZeroToNull(orders)"}]}

        class Runner:
            def call(self, tool, args):
                sql = args["query"]
                if sql.startswith('SELECT SUM("late orders") AS m0'):
                    return retail._table([["m0", "m1"], ["", "10"]])
                return retail._table([["g", "m0"], ["a", "0"], ["b", "0"]] if " AS g" in sql else
                                     [["m0"], ["0"]] if "AS m0" in sql else [["n"], ["10"]])
        out = am.probe_objects(Runner(), "p", scope, attributes=[], metrics=["late rate"], calendar_filters=False, where=where)
        return next(x for x in out["metrics"][0]["issues"] if "'late orders'" in x and "blank" in x)

    def test_a_probe_of_some_rows_doesnt_speak_of_the_whole_model(self):
        self.assertIn("reads 0 on the whole model", self._issue(""))
        some = self._issue("\"region\" = 'North'")
        self.assertNotIn("whole model", some)
        self.assertNotIn("not a real 0", some)
        self.assertIn("without --where", some)


class DatePairTests(unittest.TestCase):
    def _pairs(self, tables):
        def att(n, d):
            return {"name": n, "type": "varchar", "profile": {"distinct_values": float(d)}}
        scope = {"attributes": [att("order date (quarter) (desc)", 20), att("return date (quarter) (desc)", 12),
                                att("order date (year) (desc)", 5), att("customer", 100)],
                 "facts": [{"table": "RETURNS", "anchor": "r", "rows": 50}, {"table": "ORDERS", "anchor": "o", "rows": 90}],
                 "attribute_tables": tables,
                 "reach": {k: {"RETURNS": {"verdict": "reaches"}, "ORDERS": {"verdict": "reaches"}}
                           for k in ("order date", "return date", "customer")}}
        return {(p["child"], p["parent"]) for p in am.candidate_pairs(scope, entity="customer")}

    def test_parts_of_dates_no_table_holds_together_arent_paired(self):
        apart = self._pairs({"order date": ["orders"], "return date": ["returns"]})
        self.assertEqual(apart, {("order date (quarter) (desc)", "order date (year) (desc)")})   # one date's own parts are

    def test_they_are_when_a_table_holds_both_or_nobody_knows(self):
        pair = ("order date (quarter) (desc)", "return date (quarter) (desc)")
        self.assertIn(pair, self._pairs({"order date": ["orders"], "return date": ["orders", "returns"]}))
        self.assertIn(pair, self._pairs({}))


class MetricsReadTests(unittest.TestCase):
    SCOPE = {"metrics": [{"name": "sales", "formula": "sum(T.{SALES})"}, {"name": "net sales", "formula": "sum(T.{NET})"},
                         {"name": "cost", "formula": "sum(T.{COST})"}, {"name": "margin", "formula": "{Net Sales} - cost"},
                         {"name": "units", "formula": "sum(T.{UNITS})"}, {"name": "orders", "formula": "count(T.{ID})"},
                         {"name": "late orders", "formula": "Count<Distinct=True>([Orders])"}]}

    def _read(self, *questions):
        return am.metrics_in_bank({"questions": list(questions)}, self.SCOPE)

    def test_part_of_another_name_is_no_use(self):
        out = self._read()
        self.assertEqual(out["only_inside_other_metrics"], ["net sales", "cost", "orders"])
        self.assertEqual(out["unused"], ["sales", "margin", "units", "late orders"])

    def test_a_metric_only_a_best_answer_reads_is_read(self):
        out = self._read({"id": "Q1", "sql": 'SELECT SUM("sales") FROM {{MODEL}}',
                          "best_answer": {"sql": 'SELECT SUM("units") FROM {{MODEL}} WHERE "region" = \'"margin"\''}})
        self.assertEqual(out["read_by_questions"], 2)
        self.assertEqual(out["unused"], ["margin", "late orders"])


if __name__ == "__main__":
    unittest.main()
