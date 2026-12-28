"""Re-planning a finding that is partly applied, patch bodies that travel with the plan, caveat carriers for models
whose get_semantics rewrites descriptions, and the probe / lint / grade fixes of the same batch. A generic retail
model; nothing touches the network.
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
import tempfile
import unittest

import test_assess_model_batch_80_88 as retail  # noqa: E402

am = retail.am


def _finding(fid, category, actions, **kw):
    return {"id": fid, "title": f"title {fid}", "category": category, "impact": "high", "effort": "small",
            "status": "approved", "actions": actions, "tests": ["Q1"], **kw}


def _cond(name, source="Revenue", **kw):
    return {"kind": "create_conditional_metric", "args": {"name": name, "source_metric": source, "attribute": "Segment",
                                                           "elements": ["A"], **kw}}


def _rename(*items):
    return {"kind": "rename_describe", "args": {"items": [dict(i) for i in items]}}


def _steps(plan):
    return [(p["phase"], s["kind"], s["finding"]) for p in plan["phases"] for s in p["steps"] if s["apply"]]


def _main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = am.main(argv)
    return code, json.loads(out.getvalue()), err.getvalue()


class ReplanTests(unittest.TestCase):
    """A reworked finding keeps its applied actions: only what is left runs."""
    FREE = {"object_type": "fact_metric", "current_name": "Buyers", "new_name": "Buyers (all)"}

    def _doc(self, **kw):
        return {"model": "Retail", "findings": [_finding("F1", "missing_metric", [
            _rename(self.FREE), _cond("Buyers", "Buyers"), {"kind": "create_compound_metric", "args": {
                "name": "Orders per Buyer", "formula": "[Orders] / [Buyers]"}, "phase": 5}], **kw)]}

    def test_the_first_plan_renames_ahead_and_says_where(self):
        plan = am.build_plan(self._doc(), model_id="M")
        self.assertEqual([k for _, k, _ in _steps(plan)],
                         ["rename_describe", "create_conditional_metric", "create_compound_metric"])
        (note,) = [s["note"] for p in plan["phases"] for s in p["steps"] if s.get("note")]
        self.assertIn("this phase's first step", note)
        self.assertNotIn("phase 6", note)

    AFTER = {"attributes": [], "metrics": [{"name": n} for n in ("buyers", "buyers (all)", "orders per buyer", "orders")]}

    def test_a_modified_finding_does_not_run_its_applied_phase_again(self):
        for status in ("modified", "approved"):
            doc = self._doc(status=status, applied_phases=[5])
            doc["findings"][0]["actions"].append(_cond("Repeat Buyers", "Buyers (all)"))   # the rework, same phase
            plan = am.build_plan(doc, model_id="M", scope=self.AFTER)
            with self.subTest(status=status):
                self.assertEqual(_steps(plan), [(5, "create_conditional_metric", "F1")])
                self.assertIn("Repeat Buyers", json.dumps(plan["phases"]))
                self.assertEqual((plan["files"], plan["problems"]), ({}, []))   # the rename isn't run on the new 'Buyers'
                self.assertTrue(any("left out phase 5" in w and "reapply" in w for w in plan["warnings"]))
                self.assertTrue(any("already ran ahead" in w for w in plan["warnings"]))

    def test_what_cannot_be_told_blocks_instead_of_being_dropped_or_rerun(self):
        doc = self._doc(status="modified", applied_phases=[5])
        doc["findings"][0]["actions"].append({"kind": "manual", "args": {"steps": "In Studio, ..."}, "phase": 5})
        plan = am.build_plan(doc, model_id="M", scope=self.AFTER)
        self.assertTrue(any("phase 5 manual" in p and '"applied": true' in p for p in plan["problems"]))
        doc["findings"][0]["actions"][-1]["applied"] = True
        self.assertEqual(am.build_plan(doc, model_id="M", scope=self.AFTER)["problems"], [])
        doc["findings"][0]["actions"][-1] = {**doc["findings"][0]["actions"][-1], "applied": False, "reapply": True}
        self.assertEqual([s["kind"] for p in am.build_plan(doc, model_id="M", scope=self.AFTER)["phases"]
                          for s in p["steps"]], ["manual"])
        # no scope: the creates and the rename they need can't be told either
        bare = am.build_plan(self._doc(status="modified", applied_phases=[5]), model_id="M")["problems"]
        self.assertTrue(any("create_compound_metric" in p and "--scope" in p for p in bare))
        self.assertTrue(any("'Buyers' -> 'Buyers (all)'" in p for p in bare))

    def test_a_scope_read_before_the_phase_blocks_the_rename(self):
        before = {"attributes": [], "metrics": [{"name": "buyers"}, {"name": "orders"}]}
        plan = am.build_plan(self._doc(status="modified", applied_phases=[5]), model_id="M", scope=before)
        self.assertTrue(any("renames the new object" in p for p in plan["problems"]))

    def test_a_rework_adds_to_a_phase_that_ran(self):
        doc = {"model": "Retail", "findings": [_finding("F1", "description", [
            _rename({"object_type": "attribute", "current_name": "Region", "description": "Sales region, all levels."}),
            _cond("Regions with Orders", "Orders")], status="modified", phase=6, applied_phases=[6])]}
        plan = am.build_plan(doc, model_id="M", scope=self.AFTER)
        self.assertEqual([k for _, k, _ in _steps(plan)], ["rename_describe", "create_conditional_metric"])
        self.assertEqual(plan["problems"], [])

    def test_a_longer_name_is_not_the_object(self):
        names = am.scope_names({"attributes": [{"name": "region__code"}], "metrics": [{"name": "Orders (2026)"}]})
        self.assertEqual(names, {"region", "orders (2026)"})

    def test_nothing_left_plans_nothing(self):
        plan = am.build_plan(self._doc(status="modified", applied_phases=[5]), model_id="M", scope=self.AFTER)
        self.assertEqual((plan["phases"], plan["problems"]), ([], []))

    def test_a_later_finding_may_rename_what_the_first_one_created(self):
        doc = self._doc(status="verified", applied_phases=[5])
        doc["findings"].append(_finding("F2", "description", [_rename(
            {"object_type": "metric", "current_name": "Buyers", "new_name": "Current Buyers"})]))
        plan = am.build_plan(doc, model_id="M")
        self.assertEqual(plan["files"][next(iter(plan["files"]))]["items"][0]["new_name"], "Current Buyers")

    def test_status_proposed_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "findings.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self._doc(), fh)
            code, out, _ = _main(["plan", "--findings", path, "--out", os.path.join(d, "p.json"), "--status", "proposed"])
        self.assertEqual(code, 2)
        self.assertIn("blocks its phases", out["problems"][0])


class BundleTests(unittest.TestCase):
    """The scripts read nothing another run left behind."""

    def _patch(self, **args):
        return {"model": "Retail", "findings": [_finding("F1", "lookup", [
            {"kind": "patch_model_object", "args": {"kind": "attribute", "object_id": "A1", **args}}])]}

    def test_an_inline_body_is_written_into_the_bundle(self):
        body = {"information": {"name": "Customer"}, "forms": [{"expressions": [{"expression": {"text": "CUST"}}]}]}
        plan = am.build_plan(self._patch(body=body), model_id="M", bundle_dir="ignore/apply/retail")
        path = "ignore/apply/retail/specs/F1_1_customer.json"
        self.assertEqual(plan["files"][path], body)
        self.assertIn(path, plan["phases"][0]["steps"][0]["apply"]["argv"])
        self.assertEqual(plan["problems"], [])

    def test_a_missing_spec_is_a_problem_now_and_another_runs_spec_is_copied(self):
        plan = am.build_plan(self._patch(json_file="ignore/gone/x.json"), model_id="M", bundle_dir="b")
        self.assertTrue(any("doesn't exist" in p for p in plan["problems"]))
        self.assertTrue(any("args.body" in p for p in am.build_plan(self._patch(), model_id="M")["problems"]))
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "old.json")
            with open(src, "w", encoding="utf-8") as fh:
                fh.write("{}")
            plan = am.build_plan(self._patch(json_file=src), model_id="M", bundle_dir="b")
        self.assertEqual(plan["copies"], {"b/specs/F1_1_old.json": src.replace("\\", "/")})
        self.assertTrue(any("object ids belong to this model" in w for w in plan["warnings"]))

    def test_a_formula_as_text_is_refused(self):
        body = {"forms": [{"expressions": [{"expression": {"text": "UPPER(CUST)"}}]}]}
        plan = am.build_plan(self._patch(body=body), model_id="M", bundle_dir="b")
        self.assertTrue(any("needs tokens" in p for p in plan["problems"]))

    def test_several_steps_of_a_kind_name_their_object(self):
        doc = self._patch(body={"a": 1}, object_name="Customer")
        doc["findings"][0]["actions"].append({"kind": "patch_model_object", "args": {
            "kind": "attribute", "object_id": "A2", "object_name": "Region", "body": {"a": 1}}})
        titles = [s["title"] for s in am.build_plan(doc, model_id="M")["phases"][0]["steps"]]
        self.assertEqual(titles, ["title F1 (attribute 'Customer')", "title F1 (attribute 'Region')"])

    def test_a_replan_stays_in_the_previous_plans_folder(self):
        with tempfile.TemporaryDirectory() as d:
            here = os.getcwd()
            os.chdir(d)
            try:
                with open("findings.json", "w", encoding="utf-8") as fh:
                    json.dump({"model": "Retail", "findings": [_finding("F1", "missing_metric", [_cond("X")])]}, fh)
                plan = ["plan", "--findings", "findings.json", "--out", "change_plan.json", "--model-id"]
                first = _main(plan + ["M", "--bundle-dir", "ignore/run1/apply"])[1]
                again = _main(plan + ["M"])[1]
                other = _main(plan + ["OTHER"])[1]
            finally:
                os.chdir(here)
        self.assertEqual((first["bundle_dir"], again["bundle_dir"]), ("ignore/run1/apply",) * 2)
        self.assertEqual(again["bundle_dir_from"], "the previous plan")
        self.assertNotEqual(other["bundle_dir"], "ignore/run1/apply")


class StructuralActionTests(unittest.TestCase):
    def test_the_applied_plan_decides(self):
        doc = {"model": "Retail", "findings": [
            _finding("F1", "missing_metric", [_cond("X")]),
            _finding("F2", "description", [_rename({"object_type": "attribute", "current_name": "Region",
                                                    "description": "Sales region."})]),
            _finding("F3", "relationship", [{"kind": "wire_relationships", "args": {"relationships": []}}],
                     status="declined")]}
        plan = am.build_plan(doc, model_id="M")
        self.assertEqual(am.structural_actions(doc, [3, 5, 6], plan), [])
        self.assertEqual(am.structural_actions(doc, [3, 5, 6]), [])   # a declined finding never reached the model
        doc["findings"][1]["actions"][0]["args"]["items"][0]["new_name"] = "Sales Region"
        self.assertEqual(am.structural_actions(None, [6], am.build_plan(doc, model_id="M")), ["F2: rename_describe"])
        self.assertIsNone(am.structural_actions(None, [6]))


class CarrierTests(unittest.TestCase):
    """get_semantics rewrites one model's descriptions and passes another's through, in the same project."""
    ITEM = {"object_type": "fact_metric", "current_name": "revenue",
            "description": "Order revenue. Read with SUM() only: in a window it adds ids."}

    def _plan(self, item, verbatim):
        scope = {"metrics": [{"name": "revenue", "formula": "sum(ORDERS.REVENUE)"}], "notes": {}}
        if verbatim is not None:
            scope["notes"]["semantics_descriptions"] = {"compared": 10, "verbatim": verbatim}
        return am.build_plan({"model": "Retail", "findings": [_finding("F1", "description", [_rename(item)])]},
                             model_id="M", scope=scope)

    def test_a_bare_caveat_is_reported_only_where_descriptions_are_rewritten(self):
        plan = self._plan(self.ITEM, 0)
        self.assertEqual(plan["caveats"]["items"][0]["without_carrier"],
                         ["Read with SUM() only: in a window it adds ids."])
        self.assertTrue(any("generated text" in w for w in plan["warnings"]))
        self.assertFalse(any("generated text" in w for w in self._plan(self.ITEM, 10)["warnings"]))
        self.assertTrue(any("not checked" in w for w in self._plan(self.ITEM, None)["warnings"]))
        plain = dict(self.ITEM, description="Order revenue in dollars.")
        self.assertNotIn("caveats", self._plan(plain, 0))

    def test_a_carrier_covers_it_and_a_wrong_one_is_a_problem(self):
        for carrier in ({"kind": "name"}, {"kind": "show_columns_only"}, {"kind": "metric", "metric": "Revenue"},
                        [{"kind": "name", "caveat": "Read with SUM() only"}]):
            plan = self._plan(dict(self.ITEM, carrier=carrier), 0)
            self.assertEqual((plan["problems"], plan["caveats"]["items"][0]["without_carrier"]), ([], []), carrier)
        for carrier, says in (({"kind": "hint"}, "kind must be"), ({"kind": "metric"}, "needs `metric`"),
                              ({"kind": "metric", "metric": "Nope"}, "no metric named"),
                              ({"kind": "name", "caveat": "never said"}, "isn't a sentence")):
            self.assertTrue(any(says in p for p in self._plan(dict(self.ITEM, carrier=carrier), 0)["problems"]), says)

    def test_scope_names_the_rewritten_objects_and_reads_form_texts(self):
        export = {"model": [{"attributes": [{"information": {"name": "Region", "description": "Old text."},
                                             "forms": [{"description": "Sales region."}]}],
                             "factMetrics": [{"information": {"name": "Revenue", "description": "Order revenue."}}]}]}
        sem = {"attributes": [{"name": "region", "description": "Sales region."}],
               "metrics": [{"name": "revenue", "description": "Contains amounts."}]}
        got = am.semantics_descriptions(sem, export)
        self.assertEqual((got["compared"], got["verbatim"], got["rewritten"]), (2, 1, ["revenue"]))
        self.assertTrue(am.rewrites_descriptions({"notes": {"semantics_descriptions": got}}))
        self.assertIsNone(am.rewrites_descriptions({"notes": {}}))

    def test_an_object_with_a_bracketed_name_does_not_stand_in_for_another(self):
        # the longer name is listed first; both descriptions arrive word for word
        export = {"model": [{"attributes": [{"information": {"name": "Region", "description": "Sales region."}}],
                             "factMetrics": [{"information": {"name": "Orders (all)", "description": "Every order."}},
                                             {"information": {"name": "Orders", "description": "Open orders."}},
                                             {"information": {"name": "Region", "description": "Regions counted."}}],
                             "metrics": [{"information": {"name": "Returns", "description": "Hidden from the connector."}},
                                         {"information": {"name": "Returns (all)", "description": ""}}]}]}
        sem = {"attributes": [{"name": "region (code)", "description": "Sales region."}],
               "metrics": [{"name": "orders (all)", "description": "Every order."},
                           {"name": "orders", "description": "Open orders."},
                           {"name": "region_1", "description": "Regions counted."},
                           {"name": "returns (all)", "description": "Some other text."}]}
        got = am.semantics_descriptions(sem, export)
        self.assertEqual((got["compared"], got["verbatim"]), (3, 3))   # 'returns' isn't listed: not compared
        self.assertNotIn("rewritten", got)
        columns = {"orders (all)": {"description": "Every order.", "formula": ""},
                   "orders": {"description": "Open orders.", "formula": ""}}
        self.assertNotIn("rewritten", am.semantics_descriptions(sem, None, columns))

    def test_the_read_back_checks_the_carrier(self):
        sem = {"attributes": [], "metrics": [{"name": "revenue", "description": "Contains revenue amounts."},
                                              {"name": "revenue by order", "description": ""}]}
        show = [{"Column": "revenue", "Comment": json.dumps({"description": self.ITEM["description"]})}]

        def read(carrier=None):
            return am.description_readback([dict(self.ITEM, **({"carrier": carrier} if carrier else {}))], show, sem)[0]
        self.assertEqual(read()["needs_carrier"], ["Read with SUM() only: in a window it adds ids."])
        self.assertEqual(read({"kind": "name"})["carriers"], [{"kind": "name", "name": "revenue", "status": "reached"}])
        self.assertNotIn("needs_carrier", read({"kind": "name"}))
        self.assertEqual(read({"kind": "metric", "metric": "Revenue by Order"})["carriers"][0]["status"], "reached")
        self.assertEqual(read({"kind": "metric", "metric": "gone"})["carriers"][0]["status"], "missing")
        self.assertEqual(read({"kind": "show_columns_only"})["carriers"][0]["status"], "show_columns_only")


class FilterGapTests(unittest.TestCase):
    def _probe(self, runner, scope=None):
        return am.probe_objects(runner, "retail", scope or retail._scope(), attributes=[], calendar_filters=False,
                                round_no=1)

    def test_a_parent_the_data_contradicts_is_not_proposed(self):
        runner = retail._AnyRunner()
        runner.parents = "6"
        out = self._probe(runner)
        (f,) = [f for f in out["findings"] if f["id"].startswith("J-")]
        self.assertEqual((f["id"], f["impact"], f["actions"]), ("J-partial-filters", "low", []))
        self.assertIn("up to 6 Year values", f["evidence"]["observed"])
        doc = {"findings": [{"id": "J-filter-year", "checks": [{"command": "probe"}]}]}
        self.assertEqual(am.resolved_findings(doc, out["findings"], command="probe")["still_present"], ["J-filter-year"])
        mine = {"findings": [{"id": i, "source": "probe", "checks": [{"command": "join-paths"}]}
                             for i in ("J-filter-year", "J-filter-gone")]}
        self.assertEqual(am.resolved_findings(mine, out["findings"], command="probe"),
                         {"resolved": [], "still_present": ["J-filter-year"], "not_checked": ["J-filter-gone"]})
        asked = [q for q in runner.calls if "COUNT(DISTINCT" in q and " AS m0" in q or "MAX(n0)" in q]
        self.assertTrue(asked and all("ORDER BY 1 LIMIT" in q for q in asked))

    def test_more_values_than_its_child_needs_no_query(self):
        with_more = dict(retail.DISTINCT, year=40)
        old, retail.DISTINCT = retail.DISTINCT, with_more
        try:
            gaps = {g["attribute"]: g for g in retail._scope()["export_checks"]["filter_path_gaps"]}
        finally:
            retail.DISTINCT = old
        self.assertNotIn("proposal", gaps["Year"])
        self.assertIn("40 values", gaps["Year"]["not_a_parent"])

    def test_a_many_to_many_path_is_a_note_not_a_finding(self):
        export = retail._export()
        export = copy.deepcopy(export)
        export["model"]["hierarchy"]["relationships"].append(
            dict(retail._rel("Year", "Month Start"), relationshipType="many_to_many"))
        scope = retail._scope()
        scope["export_checks"] = am.export_checks(scope, export)
        out = self._probe(retail._AnyRunner(), scope)
        self.assertNotIn("J-filter-year", {f["id"] for f in out["findings"]})
        self.assertTrue(any("many_to_many relationship only" in w for w in out["warnings"]))

    def test_the_filter_lint_looks_at_the_fact_the_query_reads(self):
        facts = {"revenue": ["orders"], "visits": ["visits"], "mystery": None}
        sql = 'SELECT SUM("{}") FROM m WHERE "year" = 2025'
        ignored = {"year": "orders"}
        self.assertTrue(am.ignored_filter_lint(sql.format("revenue"), ignored, facts))
        self.assertFalse(am.ignored_filter_lint(sql.format("visits"), ignored, facts))
        self.assertTrue(am.ignored_filter_lint(sql.format("mystery"), ignored, facts))
        self.assertTrue(am.ignored_filter_lint(sql.format("visits"), ignored))

    def test_metric_facts_follow_formulas_and_counted_attributes(self):
        scope = {"facts": [{"table": "ORDERS"}, {"table": "VISITS"}],
                 "reach": {"visit": {"ORDERS": {"verdict": "not_reached"}, "VISITS": {"verdict": "reaches"}}},
                 "metrics": [{"name": "revenue", "formula": "sum(ORDERS.REVENUE)"},
                             {"name": "net", "formula": "sum(ORDERS.PRICE * QTY)"},
                             {"name": "visit count", "formula": "Count({Visit} (ID))"},
                             {"name": "revenue per visit", "formula": "{Revenue} / {Visit Count}"},
                             {"name": "odd", "formula": ""}]}
        self.assertEqual(am.metric_facts(scope), {"revenue": ["orders"], "net": ["orders"], "visit count": ["visits"],
                                                  "revenue per visit": ["orders", "visits"], "odd": None})


class TimeAttributeTests(unittest.TestCase):
    def test_a_date_that_filters_through_an_entity_is_flagged(self):
        scope, export = retail._scope(), copy.deepcopy(retail._export())
        for a in export["model"]["attributes"]:
            if a["information"]["name"] == "Order Date":
                a["forms"][0]["dataType"] = {"type": "date"}
        export["model"]["hierarchy"]["relationships"].append(retail._rel("Order Date", "Customer"))
        (d,) = am.dates_filtering_through_an_entity(scope, export)
        self.assertEqual((d["date"], d["entity"], d["rows"], d["entities"]), ("Order Date", "customer", 1000.0, 200.0))
        scope["export_checks"]["dates_filtering_through_an_entity"] = [d]
        doc = {"model": "Retail", "findings": [_finding("F1", "attribute", [
            {"kind": "add_time_attributes", "args": {"attribute": "Order Date", "intervals": ["month"]}}])]}
        self.assertTrue(any("several rows per customer" in w
                            for w in am.build_plan(doc, model_id="M", scope=scope)["warnings"]))

    def test_both_spellings_of_a_time_attributes_forms(self):
        self.assertEqual(am.time_form_alias("order date (month) (id)"), "order date (month)__id")
        self.assertEqual(am.time_form_alias("customer (id)"), "customer (id)")
        scope = {"attributes": [{"name": "order date", "type": "date"}]}
        names = [f"order date ({p}) ({f})" for p in ("month", "year") for f in ("id", "start", "desc")]
        kept, skipped = am.trim_probe_list(names, scope)
        self.assertEqual(kept, ["order date (year) (id)"])
        self.assertEqual(len(skipped), 5)


class DiffGradeLintTests(unittest.TestCase):
    def test_a_retype_and_a_status_change_show(self):
        def export(typ, status=None):
            return {"model": {"hierarchy": {"relationships": [dict(
                retail._rel("Order Date", "Customer"), relationshipType=typ,
                **({"relationshipStatus": status} if status else {}))]}}}
        res = am.relationship_diff(export("one_to_many"), export("many_to_many", "invalid"))
        self.assertEqual(res["type_changed"], [{"parent": "order date", "child": "customer", "before": "one_to_many",
                                                "after": "many_to_many"}])
        self.assertEqual(res["status_changed"][0]["after"], "invalid")
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for i, e in enumerate((export("one_to_many"), export("many_to_many"))):
                paths.append(os.path.join(d, f"{i}.json"))
                with open(paths[-1], "w", encoding="utf-8") as fh:
                    json.dump(e, fh)
            argv = ["relationship-diff", "--before", paths[0], "--after", paths[1]]
            self.assertEqual(_main(argv)[0], 0)
            code, _, err = _main(argv + ["--stop-on-type-change"])
        self.assertEqual(code, 1)
        self.assertIn("STOP: 1 relationship(s) changed type", err)

    def test_zero_blank_and_absent_agree_only_when_asked(self):
        q = {"id": "Q1", "key": ["region"], "measures": ["n"]}
        rows, ref = [{"region": "a", "n": "3"}, {"region": "b", "n": ""}], [{"region": "a", "n": "3"}, {"region": "c", "n": "0"}]
        self.assertNotEqual(am._compare(q, rows, ref, 0.0)[0], "pass")
        q["zero_is_blank"] = True
        self.assertEqual(am._compare(q, rows, ref, 0.0)[0], "pass")
        self.assertEqual(am._compare(q, [{"region": "a", "n": ""}], [], 0.0)[0], "pass")
        self.assertEqual(am._compare(q, [{"region": "a", "n": "4"}], ref, 0.0)[0], "fail")

    def test_a_derived_count_is_linted_and_gets_the_count_advice(self):
        metrics = [{"name": "open orders", "formula": "Count(Order (ID))"}, {"name": "ratio", "formula": "Count(A (ID)) / 2"},
                   {"name": "avg price", "formula": "avg(ORDERS.PRICE)"}]
        self.assertEqual(am.non_sum_fact_metrics(metrics), {"open orders": am.DERIVED_COUNT, "avg price": "avg"})
        (w,) = am.count_metric_lint('SELECT SUM(CASE WHEN "region" = 1 THEN "open orders" END) FROM m',
                                    {"open orders": am.DERIVED_COUNT})
        self.assertIn("put the condition in WHERE", w)

    def test_a_constant_measure_is_linted_on_the_model_only(self):
        bad = 'SELECT "region", SUM(CASE WHEN "year" = 1 THEN 1 ELSE 0 END) AS n FROM m GROUP BY 1'
        self.assertTrue(am.constant_measure_lint(bad))
        self.assertTrue(am.constant_measure_lint("SELECT COUNT(*) FROM m"))
        self.assertTrue(am.constant_measure_lint(f"SELECT COUNT(r) FROM ({bad}) t"))
        self.assertFalse(am.constant_measure_lint(
            'SELECT COUNT(*), SUM(CASE WHEN n > 1 THEN 1 ELSE 0 END) FROM (SELECT "region", SUM("revenue") AS n FROM m '
            'GROUP BY 1) t'))
        self.assertFalse(am.constant_measure_lint('SELECT SUM(CASE WHEN "year" = 1 THEN "revenue" END) FROM m'))

    def test_the_period_check_never_takes_a_date_as_the_entity(self):
        seen = []

        class Runner:
            def call(self, tool, args):
                seen.append(args["query"])
                return retail._table([["entities", "one_period", "avg_periods"], ["10", "1", "9"]])

        scope = {"model": "Retail", "generated": "2026-01-15", "anchor": {"metric": "units"},
                 "attributes": [{"name": "month", "type": "integer", "profile": {"distinct_values": 12}},
                                {"name": "shipped on", "type": "date", "profile": {"distinct_values": 300}},
                                {"name": "customer id", "type": "integer", "profile": {"distinct_values": 900}}],
                 "metrics": [{"name": "units", "formula": "sum(ORDERS.UNITS)"}],
                 "facts": [{"table": "ORDERS", "metrics": ["units"], "row_id": "shipped on", "period": "month"},
                           {"table": "VISITS", "metrics": ["visits"]}], "reach": {"month": {}}}
        out = am.period_profile(Runner(), "retail", "Retail", scope)
        self.assertEqual(out["attribute"], "month")
        self.assertTrue(seen and not any('"shipped on"' in q for q in seen))


class JoinPathCostTests(unittest.TestCase):
    def test_a_metric_only_phase_with_no_earlier_result_is_not_run(self):
        doc = {"model": "Retail", "findings": [_finding("F1", "missing_metric", [_cond("X")])]}
        with tempfile.TemporaryDirectory() as d:
            paths = {}
            for name, body in (("scope", retail._scope()), ("findings", doc), ("plan", am.build_plan(doc, model_id="M"))):
                paths[name] = os.path.join(d, name + ".json")
                with open(paths[name], "w", encoding="utf-8") as fh:
                    json.dump(body, fh)
            target = os.path.join(d, "join_paths.json")
            code, out, _ = _main(["join-paths", "--project", "p", "--scope", paths["scope"], "--plan", paths["plan"],
                                  "--phases", "5", "--out", target])
            self.assertFalse(os.path.exists(target))
        self.assertEqual(code, 0)
        self.assertIn("only derived metrics", out["not_run"])


if __name__ == "__main__":
    unittest.main()
