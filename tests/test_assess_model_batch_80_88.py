"""Items 80-88 and the filter-path checks: time attributes take their date's reach, fact metrics that read
several tables, date-typed metrics, listed columns the connector can't query, roles on averages and entity
tables, non-sum fact metrics read outside their aggregation, the key a lost row joins on, join-paths' cost, and
what the export alone says about filters (an attribute with no relationship down to the fact's key; a
conditional metric that ignores the report's filter). A generic retail model; nothing touches the network.
"""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _hermetic  # noqa: E402,F401  (scrub MSTR_*/proxy env, private secret store)

import contextlib
import copy
import io
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skills", "strategy-model-assessment", "scripts"))

import assess_model as am  # noqa: E402
import test_assess_model_several_facts as several  # noqa: E402


def _table(rows):
    header, body = rows[0], rows[1:]
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |"]
    lines += ["| " + " | ".join(r) + " |" for r in body]
    return {"content": [{"type": "text", "text": "\n".join(lines)}]}


def _att(name, tables, lookup, smart=()):
    a = {"information": {"name": name}, "attributeLookupTable": {"name": lookup},
         "forms": [{"id": "k", "name": "ID", "expressions": [
             {"expression": {"text": name.upper()}, "tables": [{"name": t} for t in tables]}]}]}
    if smart:
        a["smartAttributes"] = [{"information": {"name": s}, "smartAttributeType": "month_interval"} for s in smart]
    return a


def _fm(name, tables, function="sum"):
    return {"information": {"name": name}, "function": function,
            "fact": {"expressions": [{"expression": {"text": name.upper()}, "tables": [{"name": t}]} for t in tables]}}


def _rel(parent, child):
    return {"parent": {"name": parent}, "child": {"name": child}, "relationshipType": "one_to_many"}


def _export():
    return {"model": {
        "tables": [{"information": {"name": t}} for t in ("ORDERS", "ORDER_SUMMARY", "CUSTOMERS", "DAYS", "MONTHS")],
        "attributes": [
            _att("Order", ["ORDERS"], "ORDERS"),
            _att("Customer", ["ORDERS", "CUSTOMERS"], "CUSTOMERS"),
            _att("Segment", ["CUSTOMERS"], "CUSTOMERS"),
            _att("Customer City", ["CUSTOMERS"], "CUSTOMERS"),
            _att("Order Date", ["ORDERS", "DAYS"], "DAYS", smart=("Order Date (Month)",)),
            _att("Month Start", ["ORDERS", "DAYS", "MONTHS"], "MONTHS"),
            _att("Year", ["DAYS", "MONTHS"], "MONTHS"),
            _att("Weekday", ["DAYS"], "DAYS"),
            _att("Is Weekend", ["DAYS"], "DAYS")],
        "factMetrics": [_fm("Revenue", ["ORDERS"]), _fm("Units", ["ORDERS", "ORDER_SUMMARY"]),
                        _fm("Orders Counted", ["ORDERS"], "count"), _fm("Last Order Day", ["ORDERS"], "max")],
        "metrics": [{"information": {"name": "Online Revenue"},
                     "expression": {"text": "Sum<UseLookupForAttributes=False>([Revenue]){~+}<[%Filter 1%]>"}},
                    {"information": {"name": "Store Revenue"},
                     "expression": {"text": "Sum<UseLookupForAttributes=False>([Revenue]){~+}<[%Filter 1%];+>"}},
                    {"information": {"name": "Revenue per Unit"},
                     "expression": {"text": "Sum([Revenue]){~+}/ Sum([Units]){~+}"}}],
        "hierarchy": {"relationships": [_rel("Segment", "Customer"), _rel("Is Weekend", "Order Date")]}}}


DISTINCT = {"order": 1000, "customer": 200, "segment": 4, "customer city": 50, "order date": 365,
            "month start": 12, "year": 2, "weekday": 7, "is weekend": 2, "order date (month) (id)": 12}


def _scope():
    attrs = [{"name": n, "type": "date" if n == "order date" else "varchar", "description": "",
              "profile": {"distinct_values": float(d)}} for n, d in DISTINCT.items()]
    metrics = [{"name": "revenue", "type": "double", "formula": "sum(ORDERS.REVENUE)"},
               {"name": "units", "type": "double", "formula": "sum(ORDERS.UNITS)"},
               {"name": "orders counted", "type": "bigint", "formula": "count(ORDERS.ORDER_ID)"},
               {"name": "last order day", "type": "date", "formula": "max(ORDERS.ORDER_DAY)"},
               {"name": "online revenue", "type": "double", "formula": "Sum({Revenue})"},
               {"name": "store revenue", "type": "double", "formula": "Sum({Revenue})"}]
    scope = {"model": "Retail Model", "generated": "2026-01-15", "attributes": attrs, "metrics": metrics,
             "anchor": {"metric": "units", "counts": {"revenue": 1000.0, "units": 1000.0, "orders counted": 1000.0}}}
    am.mark_multi_table_metrics(scope["metrics"], _export())
    scope.update(am.fact_structure(None, "retail", scope, export=_export()))
    scope["export_checks"] = am.export_checks(scope, _export())
    return scope


class _AnyRunner:
    """Answers any query with one plausible row (three for a grouped one): enough for probe to run end to end.
    Records the SQL."""

    parents = "1"   # how many values of a proposed parent one child value has
    ignored = False   # True: a WHERE changes nothing (the filtered count is the total)

    def __init__(self):
        self.calls = []

    def call(self, tool, args):
        sql = args["query"]
        self.calls.append(sql)
        outer = sql.split(" FROM ")[0]
        cols = re.findall(r" AS (\w+)", outer) or ["n"]
        if re.search(r'SELECT "[^"]+" AS v, COUNT', sql):
            return _table([["v", "n"], ["a", "10"], ["b", "20"]])
        if self.ignored and re.match(r'SELECT COUNT\("[^"]+"\) AS n FROM', sql):
            return _table([["n"], ["30"]])
        if " AS g," in outer:
            return _table([cols, ["a"] + ["1"] * (len(cols) - 1), ["b"] + ["2"] * (len(cols) - 1),
                           ["c"] + ["3"] * (len(cols) - 1)])
        return _table([cols, [self.parents if re.fullmatch(r"m\d+", c) else "10" for c in cols]])


class ExportFilterPathTests(unittest.TestCase):
    def test_attributes_without_a_relationship_down_to_the_facts_key_are_predicted_ignored(self):
        gaps = {g["attribute"]: g for g in _scope()["export_checks"]["filter_path_gaps"]}
        self.assertEqual(sorted(gaps), ["Customer City", "Weekday", "Year"])   # related or on the fact: safe
        self.assertEqual(gaps["Year"]["proposal"], {"parent": "Year", "child": "Month Start", "table": "MONTHS"})
        self.assertEqual(gaps["Weekday"]["proposal"], {"parent": "Weekday", "child": "Order Date", "table": "DAYS"})
        self.assertEqual(gaps["Customer City"]["proposal"]["child"], "Customer")
        self.assertEqual(gaps["Year"]["facts"], ["orders"])

    def test_conditional_metrics_by_whether_they_apply_the_report_filter(self):
        self.assertEqual(am.conditional_report_filters(_export()),
                         {"applies_report_filter": ["Store Revenue"], "ignores_report_filter": ["Online Revenue"]})

    def test_probe_turns_the_export_checks_into_findings(self):
        scope = _scope()
        runner = _AnyRunner()
        runner.ignored = True
        out = am.probe_objects(runner, "retail", scope, attributes=[], calendar_filters=False, round_no=1)
        ids = {f["id"] for f in out["findings"]}
        self.assertTrue({"J-filter-year", "J-filter-weekday", "J-filter-customer_city", "M-conditional-report-filter",
                         "M-several-tables"} <= ids, ids)
        year = next(f for f in out["findings"] if f["id"] == "J-filter-year")
        self.assertEqual(year["actions"][0]["args"]["relationships"][0],
                         {"parent_attribute": "Year", "child_attribute": "Month Start", "type": "one_to_many",
                          "relationship_table": "MONTHS"})
        self.assertIn("From the model export", year["evidence"]["observed"])
        self.assertTrue(any('WHERE "year" = ' in q for q in runner.calls))   # tried live, on the fact it names

    def test_a_predicted_filter_that_works_live_raises_nothing(self):
        out = am.probe_objects(_AnyRunner(), "retail", _scope(), attributes=[], calendar_filters=False, round_no=1)
        self.assertFalse([f["id"] for f in out["findings"] if f["id"].startswith("J-")])
        self.assertEqual(sum("a live filter test applied it" in w for w in out["warnings"]), 3)

    def test_a_calendar_filter_test_that_passes_overrides_the_prediction(self):
        out = am.probe_objects(_AnyRunner(), "retail", _scope(), attributes=["year"], metrics=[], round_no=1)
        self.assertEqual(out["calendar_filters"]["year"]["verdict"], "ok")
        self.assertNotIn("J-filter-year", {f["id"] for f in out["findings"]})
        self.assertTrue(any("live filter test applied it" in w for w in out["warnings"]))

    def test_earlier_probe_findings_resolve_when_the_export_no_longer_raises_them(self):
        doc = {"findings": [{"id": "M-conditional-report-filter", "source": "probe",
                             "checks": [{"command": "probe"}]},
                            {"id": "J-x", "source": "join-paths", "checks": [{"command": "join-paths"}]}]}
        self.assertEqual(am.resolved_findings(doc, [], command="probe"),
                         {"resolved": ["M-conditional-report-filter"], "still_present": []})


class SeveralTablesTests(unittest.TestCase):
    def test_a_metric_reading_several_tables_is_marked_and_never_counts_rows(self):
        scope = _scope()
        units = next(m for m in scope["metrics"] if m["name"] == "units")
        self.assertEqual(units["reads_tables"], ["ORDERS", "ORDER_SUMMARY"])
        tables = am.metric_tables(scope)
        self.assertEqual(tables["orders"]["anchor"], "revenue")   # not the model's anchor: it reads two tables
        self.assertEqual(scope["export_checks"]["multi_table_metrics"], {"units": ["ORDERS", "ORDER_SUMMARY"]})

    def test_a_table_whose_metrics_all_read_several_tables_has_no_row_count(self):
        scope = {"metrics": [{"name": "paid", "type": "double", "formula": "sum(DETAIL.PAID)",
                              "reads_tables": ["DETAIL", "SUMMARY"]}],
                 "anchor": {"metric": "paid", "counts": {"paid": 50.0}}}
        e = am.metric_tables(scope)["detail"]
        self.assertIsNone(e["rows"])
        self.assertTrue(e["anchor_reads_several_tables"])

    def test_probe_doesnt_compare_rows_against_such_an_anchor(self):
        scope = copy.deepcopy(several._structured("export")[0])
        facts = {f["table"]: f for f in scope["facts"]}
        facts["returns"]["anchor_reads_several_tables"] = True
        out = am.probe_objects(several._Connector(), "retail", scope, attributes=["return reason"], metrics=[],
                               calendar_filters=False)
        item = out["attributes"][0]
        self.assertIn("rows", item["not_checked"])
        self.assertEqual(item["issues"], [])
        self.assertTrue(any("reads several tables" in w for w in out["warnings"]))

    def test_choose_anchor_prefers_a_single_table_metric_on_a_tie(self):
        metrics = [{"name": "units", "type": "double", "formula": "sum(T.U)", "reads_tables": ["T", "S"]},
                   {"name": "revenue", "type": "double", "formula": "sum(T.R)"}]

        class Runner:
            def call(self, tool, args):
                sql = args["query"]
                if " AS c0" in sql:
                    return _table([["c0", "c1"], ["10", "10"]])
                return _table([["z0", "z1"], ["5", "5"]])
        self.assertEqual(am.choose_anchor(Runner(), "p", "m", metrics)["metric"], "revenue")


class TimeAttributeReachTests(unittest.TestCase):
    def test_a_dates_time_attribute_reaches_what_the_date_reaches(self):
        export = several._export()
        cal = next(a for a in export["model"]["attributes"] if a["information"]["name"] == "Order Date")
        cal["smartAttributes"] = [{"information": {"name": "Order Date (Week)"}}]
        scope = dict(several.SCOPE, attributes=[dict(a) for a in several.SCOPE["attributes"]])
        scope.update(am.fact_structure(None, "retail", scope, export=export))
        self.assertEqual(am.reach_of(scope, "order date (week) (id)", "orders"), "reaches")
        self.assertEqual(am.reach_of(scope, "order date (week) (id)", "returns"), "not_reached")

    def test_without_an_entry_a_time_attribute_uses_its_dates(self):
        scope = {"reach": {"order date": {"orders": {"verdict": "reaches"}}}}
        self.assertEqual(am.reach_of(scope, "order date (quarter)__id", "orders"), "reaches")

    def test_probe_warns_when_an_attributes_reach_is_unknown(self):
        scope, _ = several._structured("export")
        scope = copy.deepcopy(scope)
        scope["attributes"].append({"name": "promo", "type": "varchar", "profile": {"distinct_values": 3.0}})
        several.DISTINCT["promo"] = 3
        several.REACH["orders"].add("promo")
        try:
            out = am.probe_objects(several._Connector(), "retail", scope, attributes=["promo"], metrics=[],
                                   calendar_filters=False)
        finally:
            del several.DISTINCT["promo"]
            several.REACH["orders"].discard("promo")
        self.assertEqual(out["attributes"][0]["reach"], "unknown")
        self.assertTrue(any("have no reach in scope.json" in w for w in out["warnings"]))

    def test_a_table_with_an_unknown_count_makes_no_other_table_a_dimension(self):
        scope = {"metrics": [{"name": "paid", "type": "double", "formula": "sum(PAYMENTS.PAID)",
                              "reads_tables": ["PAYMENTS", "SUMMARY"]},
                             {"name": "orders", "type": "double", "formula": "sum(ORDERS.AMOUNT)"}],
                 "attributes": [], "anchor": {"metric": "orders", "counts": {"orders": 100.0, "paid": 40.0}}}
        export = {"model": {"attributes": [_att("Order", ["ORDERS", "PAYMENTS"], "ORDERS"),
                                           _att("Payment", ["PAYMENTS"], "PAYMENTS")],
                            "factMetrics": [_fm("Paid", ["PAYMENTS", "SUMMARY"]), _fm("Orders", ["ORDERS"])]}}
        res = am.tables_from_export(scope, export)
        self.assertEqual(res["dimensions"], {})


class DateMetricTests(unittest.TestCase):
    def test_a_date_metric_is_read_with_min_and_max_only(self):
        runner = _AnyRunner()
        scope = _scope()
        scope["metrics"].append({"name": "days counted", "type": "date", "formula": "count(DAYS.DAY)"})
        out = am.probe_objects(runner, "retail", scope, attributes=[], metrics=["last order day", "days counted"],
                               calendar_filters=False)
        self.assertFalse([q for q in runner.calls if 'SUM("last order day")' in q or 'AVG("last order day")' in q])
        by = {m["name"]: m for m in out["metrics"]}
        self.assertEqual(by["last order day"]["max"], "10")
        self.assertEqual(by["last order day"]["issues"], [])
        self.assertIn("counts rows but its type is date", by["days counted"]["issues"][0])


class UnqueryableTests(unittest.TestCase):
    def test_a_name_ending_in_underscore_has_another_spelling(self):
        self.assertEqual(am.connector_spelling("billing month___id"), "billing month_ (id)")
        self.assertIsNone(am.connector_spelling("billing month__id"))
        bad = am.unqueryable_attributes([
            {"name": "billing month___id",
             "profile": {"error": "MOSAIC_SQL_COLUMN_NOT_FOUND: Column 'billing month (_id)' does not exist"}},
            {"name": "region", "profile": {"error": "timeout"}}])
        self.assertEqual(bad, [{"name": "billing month___id", "error": bad[0]["error"], "try_as": "billing month_ (id)"}])

    def test_check_bank_warns_on_such_an_alias(self):
        self.assertTrue(am.unqueryable_alias_lint('SELECT "billing month___id", SUM("sales") FROM m GROUP BY 1'))
        self.assertEqual(am.unqueryable_alias_lint('SELECT "billing month__id" FROM m'), [])


class WrappedAggregateLintTests(unittest.TestCase):
    AGG = {"orders counted": "count", "revenue per row": "avg"}

    def test_a_non_sum_fact_metric_in_case_cast_or_a_window_is_warned(self):
        case = ('SELECT "region", 1.0 * SUM(CASE WHEN "status" = \'Open\' THEN "orders counted" END) / '
                'SUM("orders counted") FROM m GROUP BY 1')
        window = ('SELECT m, n, LAG(n) OVER (ORDER BY m) FROM (SELECT "month" AS m, SUM("orders counted") AS n '
                  'FROM x GROUP BY 1) t')
        self.assertIn("inside CASE", am.wrapped_aggregate_lint(case, self.AGG)[0])
        self.assertIn("window function", am.wrapped_aggregate_lint(window, self.AGG)[0])
        self.assertIn("inside CAST", am.wrapped_aggregate_lint('SELECT CAST(SUM("revenue per row") AS VARCHAR) FROM m',
                                                               self.AGG)[0])
        self.assertEqual(am.wrapped_aggregate_lint('SELECT "region", SUM("orders counted") FROM m GROUP BY 1', self.AGG), [])

    def test_the_scope_mapping_carries_them_into_check_bank(self):
        metrics = [{"name": "orders counted", "formula": "count(ORDERS.ORDER_ID)"},
                   {"name": "revenue", "formula": "sum(ORDERS.REVENUE)"}]
        self.assertEqual(am.non_sum_fact_metrics(metrics), {"orders counted": "count"})
        bank = {"model": "m", "questions": [{"id": "Q1", "level": 1, "question": "q", "expected_path": "simple_sql",
                                             "sql": 'SELECT SUM(CASE WHEN "x" = 1 THEN "orders counted" END) FROM {{MODEL}}'}]}
        res = am.check_bank(bank, {am.AGGREGATES_KEY: am.non_sum_fact_metrics(metrics)})
        self.assertTrue(any("isn't a sum" in w for w in res["warnings"]))


class RolesTests(unittest.TestCase):
    def test_only_a_sum_on_a_fact_is_an_entity_characteristic(self):
        scope = {"metrics": [{"name": "income", "formula": "avg(CUSTOMERS.INCOME)"},
                             {"name": "credit limit", "formula": "sum(CUSTOMERS.LIMIT)"},
                             {"name": "list price", "formula": "sum(ORDERS.LIST_PRICE)"}],
                 "attributes": [], "dimension_tables": [{"table": "customers"}]}
        prof = {n: {"min": "100", "max": "90000", "non_blank": "500", "non_integer": "3"}
                for n in ("income", "credit limit", "list price")}
        variation = {"entities": 200.0, "row_count": 1000.0, "varying": {n: 0.0 for n in prof},
                     "rows_per_entity": {"income": 5.0, "credit limit": 5.0, "list price": 5.0}}
        roles = {c["name"]: c["role"] for c in am.classify_roles(scope, prof, variation, entity="customer")}
        self.assertEqual(roles, {"list price": "entity_characteristic"})

    def test_rows_per_entity_is_each_metrics_own(self):
        scope = {"metrics": [{"name": "list price", "formula": "sum(ORDERS.LIST_PRICE)"}], "attributes": []}
        prof = {"list price": {"min": "1", "max": "90000", "non_blank": "200", "non_integer": "3"}}
        variation = {"entities": 200.0, "row_count": 5000.0, "varying": {"list price": 0.0},
                     "rows_per_entity": {"list price": 1.0}}   # its own fact has one row per entity
        self.assertEqual(am.classify_roles(scope, prof, variation, entity="customer"), [])


class LookupKeyTests(unittest.TestCase):
    def test_the_export_names_the_key_a_lost_row_joins_on(self):
        scope = _scope()
        scope["attributes"].append({"name": "loyalty tier", "type": "varchar", "profile": {"distinct_values": 3.0}})
        export = _export()
        export["model"]["attributes"].append(_att("Loyalty Tier", ["CUSTOMERS"], "CUSTOMERS"))
        self.assertEqual(am.export_join_key(export, scope, "loyalty tier", "orders"), "customer")
        probes = {"attributes": [{"name": "loyalty tier", "anchor": "revenue",
                                  "issues": ["alone: keeps 900 of 1,000 fact rows (100 lost)"]}]}
        sug = next(s for s in am.lookup_suggestions(scope, probes=probes, export=export) if s["kind"] == "blank_key")
        self.assertEqual((sug["count_on"], sug["count_on_source"], sug["anchor"]), ("customer", "model export", "revenue"))


class JoinPathPlanTests(unittest.TestCase):
    def test_filter_tests_go_to_predicted_gaps_and_a_sample(self):
        scope = _scope()
        plan = am.join_path_plan(scope, _export(), filter_sample=1)
        per = plan["plan"]["revenue"]
        filtered = sorted(n for n, x in per.items() if x["filter"])
        self.assertIn("year", filtered)
        self.assertIn("weekday", filtered)
        self.assertEqual(sum(1 for n, x in per.items() if x["filter"] and not x["predicted_ignored"]), 1)
        everything = am.join_path_plan(scope, _export(), filter_sample=0)
        self.assertGreater(everything["queries"], plan["queries"])

    def test_without_export_checks_every_attribute_gets_both_tests(self):
        scope = _scope()
        del scope["export_checks"]
        plan = am.join_path_plan(scope, _export())
        self.assertTrue(all(x["filter"] for x in plan["plan"]["revenue"].values()))

    def test_a_fact_whose_anchor_reads_several_tables_isnt_tested(self):
        scope, _ = several._structured("export")
        scope = copy.deepcopy(scope)
        scope["facts"][1]["anchor_reads_several_tables"] = True
        plan = am.join_path_plan(scope, several._export())
        self.assertEqual(list(plan["facts_not_tested"]), ["returns"])
        self.assertNotIn("returned units", plan["plan"])


if __name__ == "__main__":
    unittest.main()


class IgnoredFilterLintTests(unittest.TestCase):
    def test_a_where_on_a_predicted_ignored_attribute_is_warned(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "scope.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(_scope(), fh)
            mapping = am.time_shift_from_scope(path)
        self.assertEqual(mapping[am.IGNORED_FILTERS_KEY], {"customer city": "orders", "year": "orders", "weekday": "orders"})
        warned = am.ignored_filter_lint('SELECT SUM("revenue") FROM m WHERE "year" = 2025', mapping[am.IGNORED_FILTERS_KEY])
        self.assertIn("ignores that filter", warned[0])
        self.assertEqual(am.ignored_filter_lint('SELECT "year", SUM("revenue") FROM m GROUP BY 1',
                                                mapping[am.IGNORED_FILTERS_KEY]), [])


class CountTablePlanTests(unittest.TestCase):
    """Item 91: a count of an attribute several fact tables hold names its table; item 89: the type-change risk."""

    def _plan(self, **args):
        scope, _ = several._structured("export")
        cm = {"kind": "create_conditional_metric",
              "args": {"name": "east stores", "count_attribute": "store id", "attribute": "region",
                       "elements": ["East"], **args}}
        return am.build_plan({"model": "m", "findings": [{"id": "F1", "category": "missing_metric", "status": "approved",
                                                          "impact": "high", "effort": "small", "title": "t",
                                                          "actions": [cm]}]},
                             model_id="MID", scope=scope)

    def test_a_count_on_several_fact_tables_needs_a_base_metric(self):
        self.assertTrue(any("set args.base_metric" in p for p in self._plan()["problems"]))
        self.assertEqual(self._plan(base_metric="ordered units")["problems"], [])
        replaced = self._plan(replace=True)
        self.assertEqual(replaced["problems"], [])
        self.assertTrue(any("keeps the current one" in w for w in replaced["warnings"]))

    def test_the_type_change_risk_only_with_a_type_change(self):
        ta = {"kind": "add_time_attributes", "args": {"attribute": "order date", "intervals": ["month"]}}
        doc = {"model": "m", "findings": [{"id": "F1", "category": "attribute", "status": "approved", "title": "t",
                                           "impact": "high", "effort": "small", "actions": [ta]}]}
        step = next(s for ph in am.build_plan(doc, model_id="MID")["phases"] for s in ph["steps"]
                    if s["kind"] == "add_time_attributes")
        self.assertEqual(step["risks"], [])
        doc["findings"].append({"id": "F2", "category": "attribute", "status": "approved", "title": "t",
                                "impact": "high", "effort": "small", "actions": [
            {"kind": "change_column_type", "args": {"column": "order date", "type": "date", "date_format": "yyyyMMdd"}}]})
        step = next(s for ph in am.build_plan(doc, model_id="MID")["phases"] for s in ph["steps"]
                    if s["kind"] == "add_time_attributes")
        self.assertIn("phase 2 type change", step["risks"][0])


class ConnectorSuffixRenameTests(unittest.TestCase):
    def test_a_metric_named_like_an_attribute_resolves_from_its_connector_name(self):
        sys.path.insert(0, os.path.join(ROOT, "skills", "build-mosaic-model", "scripts"))
        import build_mosaic as bm
        model = {"attributes": [{"information": {"objectId": "A1", "name": "Credit Score"}}],
                 "factMetrics": [{"information": {"objectId": "F1", "name": "Credit Score", "description": ""}}]}
        items = bm.rename_describe_items({"items": [{"object_type": "fact_metric", "current_name": "credit score_1",
                                                     "new_name": "Avg Credit Score"}]})
        writes, notes = bm.rename_describe_writes(model, "MID", items)
        self.assertEqual(writes[0][1], "/api/model/dataModels/MID/factMetrics/F1")
        self.assertEqual(writes[0][2]["information"]["name"], "Avg Credit Score")
        self.assertTrue(any("connector's name" in n for n in notes))


class ScratchWriteTests(unittest.TestCase):
    """Item 92 and the phase-6 manual steps: form descriptions, a time attribute's rename, a fact metric's type."""

    def setUp(self):
        sys.path.insert(0, os.path.join(ROOT, "skills", "build-mosaic-model", "scripts"))
        import build_mosaic
        self.bm = build_mosaic
        self.model = {"attributes": [
            {"information": {"objectId": "A1", "name": "Rate Type", "description": "Old text."},
             "forms": [{"id": "f1", "name": "ID", "description": "Old text."}, {"id": "f2", "name": "DESC"}]},
            {"information": {"objectId": "A2", "name": "Order Date"},
             "smartAttributes": [{"information": {"objectId": "S1", "name": "Order Month_"},
                                  "forms": [{"id": "g1", "name": "ID"}]}]}]}

    def _writes(self, items):
        return self.bm.rename_describe_writes(self.model, "MID", self.bm.rename_describe_items({"items": items}))

    def test_a_form_with_its_own_text_gets_the_description_too(self):
        item = [{"object_type": "attribute", "current_name": "rate type", "description": "New text."}]
        writes, notes = self._writes(item)
        self.assertEqual(writes[0][2]["_form_descriptions"], {"f1": "New text."})
        self.assertTrue(any("carried their own description" in n for n in notes))

    def test_an_applied_description_still_writes_its_shadowing_forms(self):
        self.model["attributes"][0]["information"]["description"] = "New text."
        item = [{"object_type": "attribute", "current_name": "rate type", "description": "New text."}]
        self.assertIn("form description", self._writes(item)[0][0][0])

    def test_a_time_attribute_rename_goes_on_its_own_id(self):
        item = [{"object_type": "attribute", "current_name": "order month___id", "new_name": "Order Month"}]
        writes, notes = self._writes(item)
        self.assertEqual(writes[0][1], "/api/model/dataModels/MID/attributes/S1")
        self.assertEqual(writes[0][2]["information"]["name"], "Order Month")
        self.assertTrue(any("renames its connector columns" in n for n in notes))

    def test_fact_data_types(self):
        self.assertEqual(self.bm.fact_data_type("Double"), {"type": "double", "precision": 0, "scale": 0})
        self.assertEqual(self.bm.fact_data_type("bigint")["type"], "int64")
        self.assertEqual(self.bm.fact_data_type("float")["type"], "float")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.bm.fact_data_type("text")


class DescriptionReadbackTests(unittest.TestCase):
    """Item 92: what analysts see of a written description."""

    ITEMS = [{"object_type": "attribute", "current_name": "Rate Type", "description": "Fixed or variable. Every row is Fixed."},
             {"object_type": "fact_metric", "current_name": "orders", "description": "Number of orders. Read with SUM() only."},
             {"object_type": "attribute", "current_name": "Region", "description": "Sales region."}]
    ROWS = [{"Column": "rate type", "Comment": '{"description":"Older form text.","keyForm":true,"attributeName":"Rate Type","form":"ID"}'},
            {"Column": "orders", "Comment": '{"description":"Number of orders. Read with SUM() only.\\ncount(T.ID)","factMetric":true}'}]
    SEM = {"attributes": [{"name": "rate type", "description": "Identifies the rate structure."}],
           "metrics": [{"name": "orders", "description": "Contains a count of orders placed."}]}

    def test_verdicts(self):
        by = {r["name"]: r for r in am.description_readback(self.ITEMS, self.ROWS, self.SEM)}
        self.assertEqual((by["Rate Type"]["show_columns"], by["Rate Type"]["get_semantics"]), ("form_text", "paraphrased"))
        self.assertEqual(by["Rate Type"]["shown_instead"], {"rate type": "Older form text."})
        self.assertEqual(by["orders"]["show_columns"], "verbatim")
        self.assertEqual([x["sentence"] for x in by["orders"]["lost_in_get_semantics"]], ["Read with SUM() only."])
        self.assertIn("sum()", by["orders"]["lost_in_get_semantics"][0]["missing"])
        self.assertEqual((by["Region"]["show_columns"], by["Region"]["get_semantics"]), ("missing", "not_listed"))

    def test_a_caveat_is_judged_against_one_generated_sentence(self):
        got = ("Identifies the type of interest rate for a product (e.g., fixed vs. variable). Average credit score "
               "of borrowers. Read with care.")
        lost = am._missing_sentences("Fixed or variable rate. In this data every product is Fixed.", got)
        self.assertEqual([(x["sentence"], x["missing"], x["lost"]) for x in lost],
                         [("In this data every product is Fixed.", ["caveat: every"], "likely")])
        self.assertEqual(am._missing_sentences("Read with AVG().", got)[0]["missing"], ["avg()", "avg"])
        cut = am._missing_sentences("Denominator of the % ... loans share metrics. Second one.", "x")
        self.assertEqual(cut[0]["sentence"], "Denominator of the % ... loans share metrics.")
        kept = am._missing_sentences("Use Payment Month for cash.", "For cash, use payment month.", ["payment month"])
        self.assertEqual(kept, [])

    def test_scope_notes_whether_get_semantics_passes_descriptions(self):
        export = {"model": {"attributes": [{"information": {"name": "Rate Type", "description": "Fixed or variable."}}],
                            "factMetrics": [{"information": {"name": "Orders", "description": "Number of orders."}}]}}
        sem = {"attributes": [{"name": "rate type", "description": "Fixed or variable."}],
               "metrics": [{"name": "orders", "description": "Contains a count."}]}
        self.assertEqual(am.semantics_descriptions(sem, export)["verbatim"], 1)
        self.assertIn("own text", am.semantics_descriptions(sem, export)["note"])


class ByteOrderMarkTests(unittest.TestCase):
    def test_spec_files_with_a_bom_load(self):
        import tempfile
        sys.path.insert(0, os.path.join(ROOT, "skills", "build-mosaic-model", "scripts"))
        import build_mosaic as bm
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "spec.json")
            with open(path, "w", encoding="utf-8-sig") as fh:
                fh.write('{"metrics": []}')
            self.assertEqual(bm._load_json_arg(None, path), {"metrics": []})
            self.assertEqual(am._load_json(path), {"metrics": []})


class FormDescriptionWriteTests(unittest.TestCase):
    def test_forms_are_read_as_tokens_and_written_whole(self):
        sys.path.insert(0, os.path.join(ROOT, "skills", "build-mosaic-model", "scripts"))
        import build_mosaic as bm
        from test_build_mosaic_conditional_metric import _FakeMSTR, _Resp
        path = "/api/model/dataModels/MID/attributes/A1"
        forms = [{"id": "f1", "name": "ID", "description": "Old.", "expressions": [{"expression": {"tokens": [1]}}]},
                 {"id": "f2", "name": "DESC"}]
        fake = _FakeMSTR({("GET", path): _Resp(200, {"forms": forms}), ("PATCH", path): _Resp(200, {}),
                          ("POST", "/api/model/changesets"): _Resp(201, {"id": "CS1"}),
                          ("POST", "/api/model/changesets/CS1/commit"): _Resp(204)})
        fake.patch = lambda p, **kw: fake._call("PATCH", p, **kw)
        bm._patch_in_changeset(fake, [("attribute 'X'", path, {"information": {"name": "X", "description": "New."},
                                                                "_form_descriptions": {"f1": "New."}})], "t")
        get = next(kw for method, p, kw, _ in fake.calls if method == "GET" and p == path)
        self.assertEqual(get["params"], {"showExpressionAs": "tokens"})
        sent = next(kw for method, p, kw, _ in fake.calls if method == "PATCH")["json"]
        self.assertEqual([f.get("description") for f in sent["forms"]], ["New.", None])
        self.assertEqual(sent["forms"][0]["expressions"], forms[0]["expressions"])
        self.assertNotIn("_form_descriptions", sent)
