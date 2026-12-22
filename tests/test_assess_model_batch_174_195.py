"""The re-test batch (items 167, 174-178, 181, 182, 184-187, 189-193, 195): count metrics read in the form that keeps
their aggregation, the entity's own table as a fact, relationship tests that share a query only when they need the same
tables, period kinds without a row id, lookup rows with no fact, and checks that no longer pass what they didn't test.
Generic models (customers, orders, tickets). Nothing touches the network.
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
import unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skills", "strategy-model-assessment", "scripts"))
sys.path.insert(0, os.path.join(ROOT, "skills", "build-mosaic-model", "scripts"))

import assess_model as am  # noqa: E402
import test_assess_model_batch_95_138 as service  # noqa: E402

COUNTS = {"orders": "count", "open orders": am.DERIVED_COUNT, "avg price": "avg"}
SUB = '(SELECT "region" AS r, "channel" AS c, {} AS n FROM m GROUP BY 1, 2) t'


class CountMetricLintTests(unittest.TestCase):
    """Each shape was read live on two tenants (2026-12-22): quiet where the numbers were right, a warning where not."""

    def _lint(self, sql):
        text = " ".join(am.count_metric_lint(sql, COUNTS))
        return ("sums a count metric" in text, "derived count" in text)

    def test_a_count_of_a_column_is_right_with_count_everywhere(self):
        for sql in ('SELECT "region", COUNT("orders") FROM m GROUP BY 1',
                    "SELECT r, SUM(n) FROM " + SUB.format('COUNT("orders")') + " GROUP BY 1",
                    "SELECT r, LAG(n) OVER (ORDER BY r) FROM " + SUB.format('COUNT("orders")'),
                    'SELECT COUNT(CASE WHEN "end date" = 1 THEN "orders" END) FROM m',
                    'SELECT COUNT("orders") FROM m WHERE "region" IN (SELECT "region" FROM m GROUP BY 1)'):
            self.assertEqual(self._lint(sql), (False, False), sql)

    def test_its_sum_is_right_flat_and_wrong_when_aggregated_again(self):
        for sql in ('SELECT "region", SUM("orders") FROM m GROUP BY 1',
                    "SELECT r, n FROM " + SUB.format('SUM("orders")') + " WHERE r <> 'x'",
                    "SELECT r, MAX(n) FROM " + SUB.format('SUM("orders")') + " GROUP BY 1",
                    "SELECT r, SUM(CASE WHEN c = 1 THEN n END), SUM(n) FROM " + SUB.format('SUM("orders")') + " GROUP BY 1",
                    'SELECT CASE WHEN SUM("orders") > 1 THEN SUM("orders") ELSE 0 END FROM m',
                    'SELECT SUM(CASE WHEN "orders" > 1 THEN 1 END) FROM m',
                    'SELECT "region", LAG(SUM("orders")) OVER (ORDER BY "region") FROM m GROUP BY 1',
                    "SELECT a.n, b.n FROM " + SUB.format('SUM("orders")')[:-2] + " a JOIN "
                    + SUB.format('SUM("sales")')[:-2] + " b ON a.r = b.r"):
            self.assertEqual(self._lint(sql), (False, False), sql)
        for sql in ("SELECT r, SUM(n) FROM " + SUB.format('SUM("orders")') + " GROUP BY 1",
                    "SELECT r, SUM(n) FROM (SELECT r, c, n FROM " + SUB.format('SUM("orders")') + ") u GROUP BY 1",
                    'WITH x AS (SELECT "region" AS r, SUM("orders") AS n FROM m GROUP BY 1) SELECT SUM(n) FROM x',
                    "SELECT r, LAG(n) OVER (ORDER BY r) FROM " + SUB.format('SUM("orders")'),
                    'SELECT SUM(CASE WHEN "end date" = 1 THEN "orders" END) FROM m',
                    'SELECT SUM("orders") FROM m WHERE "region" IN (SELECT "region" FROM m GROUP BY 1)'):
            self.assertEqual(self._lint(sql), (True, False), sql)

    def test_a_derived_count_is_the_other_way_round(self):
        for sql in ('SELECT "region", SUM("open orders") FROM m GROUP BY 1',
                    "SELECT r, SUM(n) FROM " + SUB.format('SUM("open orders")') + " GROUP BY 1",
                    'SELECT COUNT(DISTINCT CASE WHEN "open orders" IS NOT NULL THEN "customer" END) FROM m'):
            self.assertEqual(self._lint(sql), (False, False), sql)
        for sql in ('SELECT "region", COUNT("open orders") FROM m GROUP BY 1',
                    'SELECT COUNT(CASE WHEN "region" = 1 THEN "open orders" END) FROM m',
                    'SELECT SUM(CASE WHEN "region" = 1 THEN "open orders" END) FROM m'):
            self.assertEqual(self._lint(sql), (False, True), sql)

    def test_best_answer_refuses_the_wrong_shape(self):
        bank = {"model": "m", "questions": [{"id": "Q1", "sql": 'SELECT SUM("orders") FROM {{MODEL}}'}]}
        out = am.set_best_answer(bank, "Q1", sql="SELECT SUM(n) FROM " + SUB.format('SUM("orders")'),
                                 reason_kind="initial", time_shift={am.AGGREGATES_KEY: COUNTS})
        self.assertFalse(out["ok"])


class FactTests(unittest.TestCase):
    def test_only_a_table_of_the_entity_with_an_additive_metric_is_promoted(self):
        scope = {"metrics": [{"name": "balance", "formula": "sum(customers.{BALANCE})"},
                             {"name": "avg age", "formula": "avg(customers.{AGE})"}]}
        dim = {"table": "customers", "key": "customer", "anchor": "balance", "metrics": ["balance", "avg age"]}
        self.assertEqual(am.entity_facts(scope, [dim], "customer"), [dim])
        self.assertEqual(am.entity_facts(scope, [dim], "region"), [])
        self.assertEqual(am.entity_facts(scope, [{**dim, "metrics": ["avg age"]}], "customer"), [])

    def test_a_count_metric_reads_the_table_that_holds_what_it_counts(self):
        scope, _ = service._structured(customer_lookup="CUSTOMERS")
        self.assertEqual(am.held_on(scope, "segment"), ["customers"])
        self.assertEqual(am.home_table(scope, "customer")["table"], "customers")   # its key, the most of its values
        mets = {"open customers": {"name": "open customers", "formula": "Count(Customer ({Customer ID}))"},
                "big spenders": {"name": "big spenders", "formula": "{open customers} / ZeroToNull({orders})"},
                "orders": scope["metrics"][1]}
        attrs = {a["name"]: a for a in scope["attributes"]}
        self.assertEqual(am._metric_fact_key("open customers", mets, attrs, scope), "customers")
        self.assertEqual(am._metric_fact_keys("big spenders", mets, attrs, scope), {"customers", "orders"})

    def test_period_kind_without_a_row_id(self):
        def kind(rows):
            scope = {"model": "m", "generated": "2026-03-01", "entity": {"attribute": "customer"},
                     "anchor": {"metric": "orders", "counts": {"orders": rows}},
                     "attributes": [{"name": "customer", "type": "varchar", "profile": {"distinct_values": 100.0}},
                                    {"name": "order month", "type": "date", "profile": {
                                        "distinct_values": 12.0, "values": ["2026-01-01"], "max": "2026-01-01"}}]}

            class Runner:
                def call(self, tool, args):
                    return service._table(["entities", "one_period", "avg_periods"], [100, 0, 4])
            out = am.period_profile(Runner(), "p", "m", scope)
            return scope | {"period": out}
        self.assertEqual(kind(400.0)["period"]["kind"], "snapshot")          # one row per customer and month
        events = kind(520.0)
        self.assertEqual((events["period"]["kind"], events["period"]["rows_per_entity_and_period"]), ("mixed", 1.3))
        for time_attributes in (True, False):
            self.assertNotIn("period_lookup", [s["kind"] for s in am.lookup_suggestions(events, time_attributes=time_attributes)])
        self.assertIn("period_lookup", [s["kind"] for s in am.lookup_suggestions(kind(400.0))])


class RelationshipBatchTests(unittest.TestCase):
    def test_a_pair_is_tested_where_both_sit_and_batched_by_the_joins_it_needs(self):
        scope, _ = service._structured(customer_lookup="CUSTOMERS")
        pairs = [{"child": "customer", "parent": p, "kind": "entity"} for p in ("segment", "ticket type", "region")]
        queries = am.relationship_queries("m", pairs, scope=scope)
        self.assertEqual({q["fact"]: [p["parent"] for p in q["pairs"]] for q in queries},
                         {"customers": ["segment", "region"], "tickets": ["ticket type"]})
        scope["attribute_tables"]["segment"] = ["segment_map"]                 # both on lookups of their own
        scope["attribute_tables"]["region"] = ["region_map"]
        self.assertEqual(len(am.relationship_queries("m", [pairs[0], pairs[2]], scope=scope)), 2)

    def test_a_batch_that_lost_children_is_asked_again_pair_by_pair(self):
        scope, _ = service._structured(customer_lookup="CUSTOMERS")
        scope["attribute_tables"] = {}                                         # no export: the joins aren't known
        asked = []

        class Runner:
            def call(self, tool, args):
                sql = args["query"]
                n = sql.count(" AS p")
                asked.append(n)
                cols = [c.split()[0].strip(",") for c in sql.split(" AS ")[1:] if c[0] in "ap" and c[1].isdigit()]
                low = n > 1 or '"channel"' in sql                              # a joined table lacks most customers
                return service._table(cols, [(600 if low else 10000) if c != "a1" else 4 for c in cols])
        old = am.entity_pairs
        try:
            am.entity_pairs = lambda s, e: [{"child": "customer", "parent": p, "kind": "entity"} for p in ("segment", "channel")]
            scope["reach"]["channel"]["customers"] = {"verdict": "reaches"}
            out = am.review_relationships(Runner(), "p", scope, entity="customer", max_pairs=0)
        finally:
            am.entity_pairs = old
        self.assertEqual(asked, [2, 1, 1])
        by = {t["parent"]: t for t in out["tests"]}
        self.assertEqual(by["segment"]["child_values"], 10000)
        self.assertNotIn("matched_only", by["segment"])
        self.assertIn("600 of", by["channel"]["matched_only"])


class LookupRowsTests(unittest.TestCase):
    def test_the_tables_rows_are_read_with_the_shape_that_lists_them_all(self):
        seen = []

        class Runner:
            def call(self, tool, args):
                seen.append(args["query"])
                return service._table(["c0", "c1"], ["B", "x"], ["A", ""])
        rows, err = am._read_table_rows(Runner(), "p", "m", {"CODE": "status", "NAME": "status name"}, ["CODE", "NAME", "SPARE"])
        self.assertIsNone(err)
        self.assertEqual(rows, [["A", "", ""], ["B", "x", ""]])
        self.assertIn('CASE WHEN "status" IS NOT NULL THEN CAST("status" AS VARCHAR) END AS c0', seen[0])
        self.assertNotIn("ELSE", seen[0])


class ProbeTests(unittest.TestCase):
    def test_a_compound_over_a_metric_that_is_blank_everywhere(self):
        scope = {"model": "m", "anchor": {"metric": "orders"}, "attributes": [
            {"name": "region", "type": "varchar", "profile": {"distinct_values": 4.0}}],
            "metrics": [{"name": "orders", "formula": "count(orders.{ID})"},
                        {"name": "late orders", "formula": "Sum({Orders})"},
                        {"name": "late rate", "formula": "{late orders} / ZeroToNull(orders)"}]}

        class Runner:
            def call(self, tool, args):
                sql = args["query"]
                if sql.startswith('SELECT SUM("late orders") AS m0'):
                    return service._table(["m0", "m1"], ["", 10])
                if "AS m0" in sql:
                    return service._table(["g", "m0"], ["a", 0], ["b", 0]) if " AS g" in sql else service._table(["m0"], [0])
                return service._table(["n"], [10])
        out = am.probe_objects(Runner(), "p", scope, attributes=[], metrics=["late rate"], calendar_filters=False)
        self.assertTrue(any("'late orders' is blank everywhere" in i for i in out["metrics"][0]["issues"]))

    def test_each_fact_is_filtered_on_its_own_period(self):
        import test_assess_model_several_facts as retail
        scope, _ = retail._structured("export")

        class Connector(retail._Connector):
            def answer(self, sql):
                if sql.startswith('SELECT CAST("return date" AS VARCHAR) AS v') or \
                        sql.startswith('SELECT CAST("order date" AS VARCHAR) AS v'):
                    return retail._table([["v", "n"], ["2026-01-01", "40"], ["2026-01-02", "60"]])
                return super().answer(sql)
        with unittest.mock.patch.object(am, "PERIOD_GROUPS_MAX", 400):
            out = am.probe_objects(Connector(), "retail", scope, attributes=["return reason"],
                                   metrics=["returned units", "return rate"], calendar_filters=False)
        self.assertEqual(out["filter"]["attribute"], "order date")             # the anchor fact's own period
        shapes = out["attributes"][0]["shapes"]
        self.assertTrue(any(k.startswith("filtered to return date") for k in shapes), shapes)
        mets = {m["name"]: m for m in out["metrics"]}
        self.assertTrue(mets["returned units"]["filter"].startswith("return date = "))
        self.assertIn("isn't known to reach them all", mets["return rate"]["not_checked"]["period"])
        self.assertIsNone(mets["return rate"]["filter"])

    def test_the_entity_tables_attributes_are_checked_there_and_its_join_once_per_fact(self):
        import test_assess_model_several_facts as retail
        scope, _ = retail._structured("export")
        scope["attribute_tables"]["region"] = ["stores"]
        out = am.probe_objects(retail._Connector(), "retail", scope, period="order date", attributes=["region"], metrics=[],
                               calendar_filters=False)
        item = out["attributes"][0]
        self.assertEqual(item["anchor"], "floor area")
        self.assertEqual({k for k in item["shapes"] if k.startswith("alone, with")},
                         {"alone, with 'order lines'", "alone, with 'returned units'"})

    def test_objects_of_a_merge_and_of_a_relationship_change_are_probed(self):
        scope = {"attributes": [{"name": n, "type": "varchar"} for n in ("region", "customer", "order month", "channel")],
                 "metrics": []}
        findings = {"findings": [{"id": "F1", "actions": [
            {"kind": "merge_attributes", "args": {"remove": "Region (1)", "into": "Region"}}]},
            {"id": "F2", "actions": [{"kind": "wire_relationships", "args": {"relationships": [
                {"parent_attribute": "Order Month", "child_attribute": "Customer", "type": "many_to_many"}]}}]}]}
        self.assertEqual(sorted(am.changed_objects(scope, scope, findings)["attributes"]), ["customer", "order month", "region"])

    def test_time_forms_with_a_name_of_their_own(self):
        attrs = [{"name": "order month (id)", "type": "bigint", "profile": {
                     "distinct_values": 12.0, "values": ["202601", "202602"], "min": "202601", "max": "202612"}},
                 {"name": "order month (start)", "type": "timestamp"},
                 {"name": "order month (desc)", "type": "varchar", "profile": {
                     "distinct_values": 12.0, "values": ["2026-01", "2026-02"], "min": "2026-01", "max": "2026-12"}},
                 {"name": "product (id)", "type": "bigint", "profile": {"distinct_values": 9.0}},
                 {"name": "product (name)", "type": "varchar"}]
        scope = {"attributes": attrs, "metrics": []}
        self.assertEqual(am.trim_probe_list([a["name"] for a in attrs], scope)[0],
                         ["order month (id)", "product (id)", "product (name)"])
        self.assertEqual(am.maturity_signals(scope)["dates_stored_as_text"], [])
        self.assertEqual(am.guess_period(scope), "order month (id)")

    def test_a_dates_rows_are_compared_with_the_entities_on_its_own_table(self):
        scope, _ = service._structured(customer_lookup="CUSTOMERS")
        scope["facts"] = [dict(f, rows=9000.0) if f["table"] == "orders" else f for f in scope["facts"]]
        export = service._export(customer_lookup="CUSTOMERS")
        for a in export["model"]["attributes"]:
            a["forms"][0]["dataType"] = {"type": "date" if a["information"]["name"] == "Order Month" else "utf8_char"}
        found = am.dates_filtering_through_an_entity(scope, export)
        self.assertEqual([(d["date"], d["entities"]) for d in found], [("Order Month", 8000)])   # 10,000 in the model


class EarlierFindingTests(unittest.TestCase):
    def _finding(self, name, status="approved", **check):
        return {"id": f"J-filter-{name}", "source": "join-paths", "status": status, "checks": [
            {"command": "join-paths", "attribute": name, "expect": "filter ok", **check}]}

    def test_only_a_repeated_test_resolves_a_filter_finding(self):
        doc = {"findings": [self._finding("region"), self._finding("channel"),
                            self._finding("segment", anchors=["orders", "tickets"])]}
        ok = {"verdict": "joined", "filter": {"verdict": "ok"}}
        tested = am.join_paths_tested({"region": {"orders": ok}, "channel": {"orders": {"verdict": "joined"}},
                                       "segment": {"orders": ok, "tickets": {"verdict": "joined"}}})
        self.assertEqual(am.resolved_findings(doc, [], tested=tested),
                         {"resolved": ["J-filter-region"], "still_present": [], "not_checked": ["J-filter-channel",
                                                                                                "J-filter-segment"]})

    def test_filters_of_findings_not_declined_are_always_tested(self):
        doc = {"findings": [self._finding("Channel"), self._finding("segment", status="declined")]}
        self.assertEqual(am.filters_to_retest(doc), {"channel"})
        scope, _ = service._structured()
        scope["export_checks"] = {"filter_path_gaps": []}
        plan = am.join_path_plan(scope, service._export(), filter_sample=1, retest=am.filters_to_retest(doc))["plan"]
        self.assertTrue(plan["orders"]["channel"]["filter"])


class BankTests(unittest.TestCase):
    BANK = {"model": "Sales", "questions": [
        {"id": "Q1", "level": 1, "question": "Sales by region?", "expected_path": "governed_metric", "key": ["region"],
         "measures": ["n"], "metrics": [], "expected": {"source": "none"},
         "sql": 'SELECT "region", SUM("net sales") AS n FROM {{MODEL}} WHERE "status" = \'Open\' GROUP BY 1'}]}

    def test_the_same_sql_under_another_wording_is_refused(self):
        new = {**self.BANK["questions"][0], "question": "What did each region sell?"}
        del new["id"]
        new["sql"] = 'select "region",  sum( "net sales" ) as n\nfrom {{MODEL}} where "status" = \'Open\' group by 1;'
        out = am.add_questions(copy.deepcopy(self.BANK), new, reason="r")
        self.assertIn("the same SQL as Q1", out["problems"][0])
        new["sql"] = new["sql"].replace("'Open'", "'open'")            # another value, another question
        self.assertTrue(am.add_questions(copy.deepcopy(self.BANK), new, reason="r")["ok"])

    def test_carry_says_why_a_question_was_left(self):
        sql = am.svm.inject_model(self.BANK["questions"][0]["sql"], "Sales Copy")
        early = {"model": "Sales Copy", "results": [{"id": "Q1", "sql": sql, "ok": True}]}
        out = am.carry_results(self.BANK, {"results": []}, [early])
        self.assertEqual(out["results"], [])
        self.assertIn("another model ('Sales Copy'", next(iter(out["not_carried"])))
        graded = am.grade_bank(self.BANK, out)
        self.assertEqual(graded["summary"]["run"]["not_carried"], out["not_carried"])
        early = {"model": "Sales", "results": [{"id": "Q1", "sql": "SELECT 1", "ok": True}]}
        self.assertIn("its SQL has changed", next(iter(am.carry_results(self.BANK, {"results": []}, [early])["not_carried"])))

    def test_grade_reads_the_scope_beside_the_bank(self):
        results = {"results": [{"id": "Q1", "ok": True, "rows": []}]}
        bank = copy.deepcopy(self.BANK)
        bank["questions"][0]["sql"] = 'SELECT "region", SUM("net sales") AS n FROM {{MODEL}} GROUP BY 1'
        bank["questions"][0]["expected_path"] = "simple_sql"           # the label, used only when the SQL can't tell
        for model, governed, note in (("Sales", 1, None), ("Other", 0, "of another model"), (None, 0, "no scope.json")):
            with tempfile.TemporaryDirectory() as d:
                files = {"question_bank.json": bank, "results.json": results}
                if model:
                    files["scope.json"] = {"model": model, "attributes": [], "metrics": [{"name": "net sales", "formula": "x"}]}
                for name, doc in files.items():
                    with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                        json.dump(doc, f)
                with contextlib.redirect_stdout(io.StringIO()) as printed:
                    am.main(["grade", "--bank", os.path.join(d, "question_bank.json"), "--results",
                             os.path.join(d, "results.json"), "--out", os.path.join(d, "graded.json")])
                with open(os.path.join(d, "graded.json"), encoding="utf-8") as f:
                    coverage = json.load(f)["summary"]["coverage"]
                self.assertEqual(coverage["governed_metric"], governed, model)
                self.assertEqual(note is None, "note" not in json.loads(printed.getvalue()))
                self.assertIn(note or "", coverage.get("note", ""))

    def test_both_sides_empty_points_to_the_banks_own_option(self):
        verdict, cmp, _ = am._compare({"id": "Q1", "key": ["region"], "measures": ["n"]}, [], [], 1e-6)
        self.assertEqual(verdict, "empty")
        self.assertIn("zero_is_blank", cmp["note"])
        self.assertNotIn("--allow-empty", cmp["note"])

    def test_a_dry_run_refuses_what_apply_refuses(self):
        bank = {"model": "m", "questions": [{
            "id": "Q1", "sql": 'SELECT "area", SUM("sales") FROM {{MODEL}} GROUP BY 1', "key": [], "measures": [],
            "best_answer": {"sql": 'SELECT "region", SUM("sales") FROM {{MODEL}} GROUP BY 1'}}]}
        changes = [{"name": "area", "replacement": "region", "candidates": ["region"], "how": "merged"}]
        before = copy.deepcopy(bank)
        dry = am.apply_reference_changes(bank, changes)
        self.assertEqual(bank, before)
        wet = am.apply_reference_changes(bank, changes, apply=True)
        self.assertEqual((dry["rewritten"], dry["unresolved"]), (wet["rewritten"], wet["unresolved"]))
        self.assertEqual((dry["applied"], wet["applied"]), (False, True))

    def test_a_refused_rewrite_asks_for_a_new_best_answer(self):
        bank = {"model": "m", "questions": [{
            "id": "Q1", "sql": 'SELECT "region", SUM("sales") FROM {{MODEL}} GROUP BY 1', "key": [], "measures": [],
            "best_answer": {"sql": 'SELECT "area", SUM("sales") FROM {{MODEL}} GROUP BY 1'}}]}
        changes = [{"name": "area", "replacement": "region", "candidates": ["region"], "how": "merged"}]
        usage = am.apply_reference_changes(bank, changes)
        self.assertEqual(usage["rewritten"], [])
        (f,) = am.reference_findings(changes, usage, 2)
        self.assertIn("Write a new best answer", f["recommendation"])


class FindingTests(unittest.TestCase):
    F = {"id": "F1", "category": "description", "impact": "low", "effort": "small", "status": "approved", "title": "t"}

    def test_a_text_where_a_list_belongs_is_refused(self):
        out = am.check_findings({"findings": [{**self.F, "risks": "breaks reports", "tests": "Q1"}]})
        self.assertEqual(out["problems"], ["F1: risks must be a list, not str", "F1: tests must be a list, not str"])

    EXPORT = {"model": {"attributes": [{"information": {"objectId": "NEW1", "name": "Region"}}],
                        "metrics": [{"information": {"objectId": "NEW2", "name": "Sales"}}]}}

    def _doc(self, **args):
        return {"model": "m", "findings": [{**self.F, "phase": 6, "actions": [
            {"kind": "patch_model_object", "args": {"kind": "attribute", "body": {}, **args}}]}]}

    def test_object_ids_follow_the_copy_by_name(self):
        doc = self._doc(object_id="OLD1", object_name="region")
        problems, warnings = am.objects_by_name(doc, self.EXPORT, ("approved",))
        self.assertEqual((problems, doc["findings"][0]["actions"][0]["args"]["object_id"]), ([], "NEW1"))
        self.assertIn("another object id", warnings[0])
        self.assertEqual(am.objects_by_name(self._doc(object_id="NEW1"), self.EXPORT, ("approved",)), ([], []))
        for args in ({"object_id": "OLD1"}, {"object_id": "OLD1", "object_name": "Sales"}):    # a metric, not an attribute
            self.assertEqual(len(am.objects_by_name(self._doc(**args), self.EXPORT, ("approved",))[0]), 1)
        self.assertTrue(any("no object_name" in w for w in am.check_findings(self._doc(object_id="OLD1"))["warnings"]))


class CommandTests(unittest.TestCase):
    """The options that reach the functions above, through the command line."""

    def _run(self, docs, argv, runner=None):
        with tempfile.TemporaryDirectory() as d:
            for name, doc in docs.items():
                with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                    json.dump(doc, f)
            argv = [os.path.join(d, a[1:]) if a.startswith("@") else a for a in argv]
            with contextlib.redirect_stdout(io.StringIO()) as printed, contextlib.redirect_stderr(io.StringIO()):
                code = am.main(argv, **({"runner_factory": lambda a: runner} if runner else {}))
            out = os.path.join(d, "out.json")
            saved = None
            if os.path.exists(out):
                with open(out, encoding="utf-8") as f:
                    saved = json.load(f)
            return code, json.loads(printed.getvalue()), saved

    def test_plan_takes_object_ids_from_the_export_it_is_given(self):
        doc = FindingTests()._doc(object_id="OLD1", object_name="Region", body={"information": {"name": "Area"}})
        argv = ["plan", "--findings", "@findings.json", "--model-id", "MID", "--out", "@out.json"]
        _, _, before = self._run({"findings.json": doc}, argv)
        self.assertIn("OLD1", json.dumps(before["phases"]))
        code, printed, after = self._run({"findings.json": doc, "export.json": FindingTests.EXPORT},
                                         argv + ["--model-export", "@export.json"])
        self.assertEqual((code, printed["problems"]), (0, []))
        self.assertIn("NEW1", json.dumps(after["phases"]))
        self.assertNotIn("OLD1", json.dumps(after["phases"]))
        lost = FindingTests()._doc(object_id="OLD1", object_name="Gone", body={"information": {"name": "Area"}})
        code, printed, _ = self._run({"findings.json": lost, "export.json": FindingTests.EXPORT},
                                     argv + ["--model-export", "@export.json"])
        self.assertEqual(code, 1)
        self.assertIn("isn't in the export", " ".join(printed["problems"]))

    def test_join_paths_repeats_the_filters_of_its_findings(self):
        import test_assess_model_several_facts as retail
        scope, _ = retail._structured("export")
        scope["export_checks"] = {"filter_path_gaps": []}

        def finding(name, status):
            return {"id": f"J-filter-{name}", "source": "join-paths", "status": status, "checks": [
                {"command": "join-paths", "attribute": name, "expect": "filter ok", "anchors": ["order lines"]}]}
        docs = {"scope.json": scope, "export.json": retail._export(),
                "findings.json": {"findings": [finding("channel", "approved"), finding("order line", "declined")]}}
        argv = ["join-paths", "--project", "retail", "--scope", "@scope.json", "--model-export", "@export.json",
                "--filter-sample", "1", "--out", "@out.json"]
        _, _, without = self._run(docs, argv, retail._Connector())
        self.assertNotIn("filter", without["attributes"].get("channel", {}).get("order lines", {}))
        code, _, out = self._run(docs, argv + ["--findings", "@findings.json"], retail._Connector())
        self.assertEqual(code, 0)
        self.assertEqual(out["attributes"]["channel"]["order lines"]["filter"]["verdict"], "ok")
        self.assertEqual(out["earlier_findings"], {"resolved": ["J-filter-channel"], "still_present": [],
                                                   "not_checked": ["J-filter-order line"]})


if __name__ == "__main__":
    unittest.main()
