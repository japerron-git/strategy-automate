"""Models with several fact tables, second pass (items 95-98, 100, 103, 104a, 112, 117, 120, 138, 152): keys
counted on each table's rows, the main entity, row ids and periods taken from those counts, relationships tested on
one fact at a time, filters that could travel through a shared key. A generic model: a customer table with a
balance, orders, tickets and a plan per region. Nothing touches the network.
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

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skills", "strategy-model-assessment", "scripts"))
sys.path.insert(0, os.path.join(ROOT, "skills", "build-mosaic-model", "scripts"))

import assess_model as am  # noqa: E402


def _table(header, *rows):
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |"]
    return {"content": [{"type": "text", "text": "\n".join(lines + ["| " + " | ".join(map(str, r)) + " |" for r in rows])}]}


ROWS = {"balance": 10000, "orders": 90000, "tickets": 3000, "planned sales": 40}
HOME = {"balance": "customers", "orders": "orders", "tickets": "tickets", "planned sales": "plan"}
# distinct values on each table's rows; a pair is (child, parent)
ON = {"customers": {"customer": 10000, "region": 40, "segment": 4},
      "orders": {"customer": 8000, ("customer", "order month"): 60000},
      "tickets": {"customer": 2500, ("customer", "ticket type"): 2900},
      "plan": {"region": 40}}
BARE = {"customer": 2500, "region": 40, "segment": 4, "signup date": 900, "order number": 90000, "order month": 24,
        "order date": 700, "ticket": 3000, "ticket type": 5, "opened date": 600, "channel": 3}   # tickets' customers


def _attr(name, typ="varchar"):
    return {"name": name, "type": typ, "description": "", "profile": {"distinct_values": float(BARE[name])}}


def _scope():
    return {"model": "Service Model", "generated": "2026-01-15", "attributes": [
        _attr("customer"), _attr("region"), _attr("segment"), _attr("signup date", "date"), _attr("order number"),
        _attr("order month", "date"), _attr("order date", "date"), _attr("ticket"), _attr("ticket type"),
        _attr("opened date", "date"), _attr("channel")],
        "metrics": [{"name": "balance", "type": "double", "formula": "sum(customers.{BALANCE})"},
                    {"name": "orders", "type": "bigint", "formula": "count(orders.{ORDER_NUMBER})"},
                    {"name": "tickets", "type": "bigint", "formula": "count(tickets.{TICKET})"},
                    {"name": "planned sales", "type": "double", "formula": "sum(plan.{PLANNED})"}],
        "anchor": {"metric": "orders", "counts": {k: float(v) for k, v in ROWS.items()}}}


def _export(customer_lookup="TICKETS", extra=()):
    def att(name, tables, lookup):
        return {"information": {"name": name}, "attributeLookupTable": {"name": lookup}, "keyForm": {"id": "k"},
                "forms": [{"id": "k", "name": "ID", "expressions": [
                    {"expression": {"text": name.upper().replace(" ", "_")}, "tables": [{"name": t} for t in tables]}]}]}

    def fm(name, table):
        return {"information": {"name": name},
                "fact": {"expressions": [{"expression": {"text": "x"}, "tables": [{"name": table}]}]}}

    def rel(p, c, table, kind="one_to_many"):
        return {"parent": {"name": p}, "child": {"name": c}, "relationshipType": kind, "relationshipTable": {"name": table}}
    return {"model": {
        "tables": [{"information": {"name": t}} for t in ("CUSTOMERS", "ORDERS", "TICKETS", "PLAN")],
        "attributes": [att("Customer", ["CUSTOMERS", "ORDERS", "TICKETS"], customer_lookup),
                       att("Region", ["CUSTOMERS", "PLAN"], "CUSTOMERS"),   # looked up on a table with 10,000 rows
                       att("Segment", ["CUSTOMERS"], "CUSTOMERS"), att("Signup Date", ["CUSTOMERS"], "CUSTOMERS"),
                       att("Order Number", ["ORDERS"], "ORDERS"), att("Order Month", ["ORDERS"], "ORDERS"),
                       att("Order Date", ["ORDERS"], "ORDERS"), att("Channel", ["ORDERS"], "ORDERS"),
                       att("Ticket", ["TICKETS"], "TICKETS"), att("Ticket Type", ["TICKETS"], "TICKETS"),
                       att("Opened Date", ["TICKETS"], "TICKETS")],
        "hierarchy": {"relationships": [rel("Region", "Customer", "CUSTOMERS"), rel("Segment", "Customer", "CUSTOMERS"),
                                        rel("Signup Date", "Customer", "CUSTOMERS"),
                                        rel("Order Month", "Customer", "ORDERS"),   # 60,000 pairs for 8,000 customers
                                        rel("Customer", "Order Number", "ORDERS"), *(rel(*e) for e in extra)]},
        "factMetrics": [fm("Balance", "CUSTOMERS"), fm("Orders", "ORDERS"), fm("Tickets", "TICKETS"),
                        fm("Planned Sales", "PLAN")]}}


class _Connector:
    def __init__(self, ignored=(), inflate=False):
        self.calls, self.ignored, self.inflate = [], set(ignored), inflate

    def call(self, tool, args):
        sql = args["query"]
        self.calls.append(sql)
        cols = re.findall(r'COUNT\(DISTINCT CASE WHEN "([^"]+)" IS NOT NULL THEN (.+?) END\) AS (\w+)', sql)
        if cols and "SUM(" not in sql:
            vals = []
            for anchor, expr, _ in cols:
                names = tuple(dict.fromkeys(re.findall(r'"([^"]+)"', expr)))
                on = ON[HOME[anchor]]
                vals.append(on.get(names[0] if len(names) == 1 else names, BARE.get(names[0], 1)))
            return _table([c[2] for c in cols], vals)
        m = re.match(r'SELECT SUM\("([^"]+)"\) AS n(, COUNT\(DISTINCT CASE)?', sql)
        if m:
            n = ROWS[m.group(1)] * (3 if m.group(2) and self.inflate else 1)
            return _table(["n", "k"], [n, 5]) if m.group(2) else _table(["n"], [n])
        m = re.match(r'SELECT "([^"]+)" AS v, COUNT\("([^"]+)"\) AS n', sql)
        if m:
            return _table(["v", "n"], ["a", 100], ["b", 200])
        m = re.match(r'SELECT COUNT\("([^"]+)"\) AS n FROM "[^"]+"(?: WHERE "([^"]+)" = )?', sql)
        if m:
            return _table(["n"], [100 if m.group(2) and m.group(2) not in self.ignored else ROWS[m.group(1)]])
        return _table(["x"], [1])


def _structured(**kw):
    scope, runner = _scope(), _Connector()
    scope.update(am.fact_structure(runner, "service", scope, export=_export(**kw)))
    return scope, runner


class CountsPerTableTests(unittest.TestCase):
    def test_a_key_several_tables_hold_is_counted_on_each(self):
        scope, runner = _structured()
        self.assertEqual({t: v["customer"] for t, v in scope["table_counts"].items() if "customer" in v},
                         {"customers": 10000, "orders": 8000, "tickets": 2500})
        prof = next(a["profile"] for a in scope["attributes"] if a["name"] == "customer")
        self.assertEqual((prof["distinct_alone"], prof["distinct_values"]), (2500, 10000))
        self.assertEqual([(k["attribute"], k["table"]) for k in scope["undercounted_keys"]], [("customer", "customers")])
        # a child with one row per value has one parent by construction: its pairs aren't asked
        self.assertFalse(any('"segment"' in q and "'|'" in q for q in runner.calls))

    def test_the_entity_table_is_a_fact_when_its_lookup_key_is_not_its_own(self):
        scope, _ = _structured()                       # customer is looked up on tickets, region on customers
        self.assertIn("customers", [f["table"] for f in scope["facts"]])
        scope, _ = _structured(customer_lookup="CUSTOMERS")
        # other facts join through it, but it is keyed on the model's entity and its balance adds up: a fact as well
        fact = next(f for f in scope["facts"] if f["table"] == "customers")
        self.assertEqual((fact["row_id"], fact["anchor"], fact["period"], fact["entity_table"], fact["reached_by"]),
                         ("customer", "balance", "signup date", True, "orders"))
        self.assertEqual(scope["dimension_tables"], [])

    def test_entity_row_ids_and_periods_come_from_the_facts_own_rows(self):
        scope, _ = _structured()
        f = {x["table"]: x for x in scope["facts"]}
        self.assertEqual(scope["entity"]["attribute"], "customer")       # region reaches all four facts, 40 values
        self.assertEqual({t: x["row_id"] for t, x in f.items()},
                         {"orders": "order number", "customers": "customer", "tickets": "ticket", "plan": "region"})
        self.assertEqual({t: x["period"] for t, x in f.items()},
                         {"orders": "order month", "customers": "signup date", "tickets": "opened date", "plan": ""})

    def test_a_parent_the_data_contradicts_does_not_carry_the_childs_other_facts(self):
        scope, _ = _structured()
        self.assertEqual([(c["child"], c["parent"], c["table"]) for c in scope["several_parents"]],
                         [("customer", "order month", "orders")])
        self.assertEqual(am.reach_of(scope, "order month", "customers"), "many_to_many")
        self.assertEqual(am.reach_of(scope, "order month", "orders"), "reaches")       # its own table
        self.assertEqual(am.reach_of(scope, "segment", "orders"), "reaches")           # a true parent of the customer
        self.assertNotEqual(am.reach_of(scope, "customer", "plan"), "reaches")         # region has many customers

    def test_a_replay_waits_for_the_counts(self):
        class Waiting(_Connector):
            def call(self, tool, args):
                raise am.PendingReply("q")
        scope = _scope()
        out = am.fact_structure(Waiting(), "service", scope, export=_export())
        self.assertIn("counts per table", out["reach_waiting"])
        self.assertNotIn("table_counts", out)

    def test_a_failed_count_is_kept_as_an_error(self):
        class Failing(_Connector):
            def call(self, tool, args):
                return {"isError": True, "content": [{"type": "text", "text": "boom"}]}
        out = am.fact_structure(Failing(), "service", _scope(), export=_export())
        self.assertEqual(len(out["table_count_errors"]), 4)
        self.assertEqual(len(out["facts"]) + len(out["dimension_tables"]), 4)

    def test_without_an_export_only_large_attributes_reaching_two_tables_are_counted(self):
        reach = {"customer": {t: {"verdict": "reaches"} for t in ("orders", "tickets")},
                 "region": {t: {"verdict": "reaches"} for t in ("orders", "tickets")},
                 "ticket": {"tickets": {"verdict": "reaches"}}}
        scope = _scope()
        scope["attributes"][1]["profile"]["distinct_values"] = 12.0
        plan = am.table_count_plan(scope, None, am.metric_tables(scope), reach)
        self.assertEqual(plan, {t: {"attributes": ["customer"], "pairs": []} for t in ("orders", "tickets")})


class RelationshipsPerFactTests(unittest.TestCase):
    def test_pairs_are_tested_on_one_facts_rows(self):
        scope, _ = _structured()
        pairs = [{"child": "customer", "parent": "segment"}, {"child": "ticket", "parent": "ticket type"}]
        qs = am.relationship_queries("Service Model", pairs, scope=scope)
        self.assertEqual([q["fact"] for q in qs], ["customers", "tickets"])
        self.assertIn('CASE WHEN "balance" IS NOT NULL', qs[0]["sql"])
        self.assertNotIn("ticket", qs[0]["sql"])

    def test_one_fact_keeps_the_plain_shape(self):
        qs = am.relationship_queries("M", [{"child": "a", "parent": "b"}], scope={"attributes": [], "facts": []})
        self.assertNotIn("CASE WHEN", qs[0]["sql"])

    def test_a_declared_parent_that_varies_per_entity_is_contradicted(self):
        class Runner:
            def call(self, tool, args):
                cols = re.findall(r" AS ([ap]\d+)", args["query"])
                return _table(cols, [100 if c[0] == "a" else 900 for c in cols])
        scope = {"model": "M", "attributes": [_attr("customer"), _attr("order month")], "metrics": []}
        out = am.review_relationships(Runner(), "p", scope, entity="customer",
                                      declared=[{"child": "Customer", "parent": "Order Month"}])
        self.assertEqual([c["parent"] for c in out["declared"]["contradicted"]], ["Order Month"])


class FilterThroughKeyTests(unittest.TestCase):
    def test_attributes_of_a_fact_that_nothing_relates_to_the_shared_key(self):
        scope, _ = _structured()
        got = {g["table"]: g for g in am.filters_through_shared_key(scope, _export())}
        self.assertEqual(got["tickets"]["attributes"], ["Opened Date", "Ticket Type"])
        self.assertEqual((got["tickets"]["key"], got["tickets"]["facts"]), ("Customer", ["orders", "customers"]))
        self.assertEqual(got["orders"]["attributes"], ["Channel", "Order Date"])   # the month is related already
        related = _export(extra=[("Ticket Type", "Customer", "TICKETS", "many_to_many"),
                                 ("Opened Date", "Customer", "TICKETS", "many_to_many")])
        self.assertNotIn("tickets", {g["table"] for g in am.filters_through_shared_key(scope, related)})

    def test_the_finding_wires_them_many_to_many_and_probe_tries_one(self):
        scope, _ = _structured()
        scope["export_checks"] = am.export_checks(scope, _export())
        scope["export_checks"]["filter_path_gaps"] = []
        out = am.probe_objects(_Connector(ignored={"opened date", "channel"}, inflate=True), "service", scope,
                               attributes=[], metrics=[], calendar_filters=False)
        ids = {f["id"]: f for f in out["findings"]}
        rels = ids["J-through-key-tickets"]["actions"][0]["args"]["relationships"]
        self.assertEqual({(r["child_attribute"], r["type"], r["relationship_table"]) for r in rels},
                         {("Customer", "many_to_many", "tickets")})
        self.assertIn("Seen live: opened date", ids["J-through-key-tickets"]["evidence"]["observed"])
        count = ids["K-distinct-customer"]["actions"][0]["args"]
        self.assertEqual((count["count_attribute"], count["base_metric"]), ("customer", "balance"))
        self.assertEqual(out["inflated_beside_case"][0]["beside_case"], 30000)
        applied = am.probe_objects(_Connector(), "service", scope, attributes=[], metrics=[], calendar_filters=False)
        self.assertNotIn("J-through-key-tickets", {f["id"] for f in applied["findings"]})   # the live filter works
        self.assertNotIn("inflated_beside_case", applied)

    def test_the_count_finding_names_the_metric_and_says_so_on_the_attribute(self):
        scope, _ = _structured()
        key = dict(scope["undercounted_keys"][0], display="Customer ID")
        make, tell = am.undercounted_finding(key, scope, 1)["actions"]
        self.assertEqual(make["args"]["name"], "Distinct Customer ID Count")
        self.assertNotIn(key["table"].casefold(), make["args"]["description"].casefold().replace("customer id", ""))   # no table
        item = tell["args"]["items"][0]
        self.assertEqual((item["append"], item["current_name"]), (True, "customer"))
        self.assertIn("Distinct Customer ID Count", item["description"])
        next(a for a in scope["attributes"] if a["name"] == key["attribute"])["description"] = "x" * 190
        short = am.undercounted_finding(key, scope, 1)["actions"][1]["args"]["items"][0]["description"]
        self.assertEqual(short, "Count it with Distinct Customer ID Count.")
        plain = am.undercounted_finding({**key, "display": None, "attribute": "order id"}, scope, 1)
        self.assertEqual(plain["actions"][0]["args"]["name"], "Distinct Order ID Count")

    def test_the_plan_refuses_a_sentence_that_makes_a_description_too_long(self):
        scope, _ = _structured()
        f = {**am.undercounted_finding(scope["undercounted_keys"][0], scope, 1), "status": "approved"}
        export = _export()
        for size, ok in ((60, True), (200, False)):
            for a in export["model"]["attributes"]:
                a["information"].update(objectId=a["information"]["name"], description="x" * size)
            plan = am.build_plan({"version": 1, "findings": [f]}, model_id="M", scope=scope, export=export)
            self.assertEqual(not [p for p in plan["problems"] if "whole new description" in p], ok, plan["problems"])

    def test_the_count_finding_plans(self):
        scope, _ = _structured()
        f = am.undercounted_finding(scope["undercounted_keys"][0], scope, 1)
        f["status"] = "approved"
        plan = am.build_plan({"version": 1, "findings": [f]}, model_id="M", scope=scope)
        self.assertEqual(plan["problems"], [])
        self.assertTrue(any("--base-metric" in s["apply"]["argv"] for p in plan["phases"] for s in p["steps"] if s.get("apply")))


class DistinctLintTests(unittest.TestCase):
    def setUp(self):
        scope, _ = _structured()
        self.keys = am.undercounted_for_lint(scope)

    def lint(self, sql):
        return am.undercounted_key_lint(sql, self.keys)

    def test_wrong_shapes_are_named(self):
        for sql in ('SELECT COUNT(DISTINCT "customer") FROM {{MODEL}}', "SELECT COUNT(DISTINCT customer) FROM {{MODEL}}",
                    'SELECT "region", COUNT(DISTINCT "customer") FROM {{MODEL}} GROUP BY 1',
                    'SELECT COUNT(DISTINCT "customer") FROM {{MODEL}} WHERE "segment" = \'a\''):
            self.assertEqual(len(self.lint(sql)), 1, sql)
        self.assertIn("2,500", self.lint('SELECT COUNT(DISTINCT "customer") FROM m')[0])

    def test_right_shapes_are_quiet(self):
        for sql in ('SELECT COUNT(DISTINCT CASE WHEN "balance" IS NOT NULL THEN "customer" END) FROM {{MODEL}}',
                    'SELECT COUNT(DISTINCT "customer") FROM {{MODEL}} WHERE "channel" = \'web\'',   # moves it to orders
                    'SELECT COUNT(DISTINCT "region") FROM {{MODEL}}'):
            self.assertEqual(self.lint(sql), [], sql)

    def test_the_old_lint_no_longer_recommends_it(self):
        text = am.attribute_subquery_lint("SELECT COUNT(*) FROM (SELECT a FROM m GROUP BY 1) t")[0]
        self.assertIn("only for an attribute one table holds", text)


class SmallerFixTests(unittest.TestCase):
    def test_one_word_operands_have_no_braces(self):
        names = ["open posts", "posts", "filled"]
        self.assertEqual(am.formula_operands("{Open Posts} / (ZeroToNull(posts) / 100)", names), ["open posts", "posts"])
        self.assertEqual(am.formula_operands("sum(POSTS.FILLED)", names), [])          # a table and its column
        self.assertEqual(am.formula_operands("Sum({Posts}){~+}", names), ["posts"])

    def test_bare_column_names_map_to_their_attribute(self):
        self.assertEqual([am._plain_column(x) for x in ("[Region Code]", "REGION_CODE", "[A] || [B]", "Upper(X)", "")],
                         ["Region Code", "REGION_CODE", "", "", ""])
        forms = am.export_forms(_scope(), _export())
        self.assertEqual(forms["segment"]["forms"][0]["columns_by_table"], {"CUSTOMERS": "SEGMENT"})

    def test_a_flag_that_is_always_one_is_a_row_count(self):
        scope = {"metrics": [{"name": "vip customers", "formula": "sum(vips.{FLAG})"}], "attributes": []}
        prof = {"vip customers": {"min": 1, "max": 1, "non_blank": 50, "non_integer": 0}}
        got = am.classify_roles(scope, prof, None)[0]
        self.assertEqual((got["role"], got["suggested_actions"]), ("row_count", []))
        prof["vip customers"].update(min="0", max="0")
        self.assertEqual(am.classify_roles(scope, prof, None)[0]["role"], "constant")

    def test_rows_per_entity_need_a_fact_the_entity_reaches(self):
        scope, _ = _structured()
        prof = {"planned sales": {"min": 10, "max": 9000, "non_blank": 40, "non_integer": 0}}
        var = {"entities": 8000, "row_count": 90000, "varying": {"planned sales": 0},
               "rows_per_entity": {"planned sales": 3.0}, "entities_with_rows": {"planned sales": 8000}}
        self.assertEqual(am.classify_roles(scope, prof, var, entity="customer"), [])
        near = copy.deepcopy(scope)
        near["reach"]["customer"]["plan"] = {"verdict": "reaches"}
        self.assertEqual(am.classify_roles(near, prof, var, entity="customer")[0]["role"], "entity_characteristic")

    def test_split_alone_stays_the_partner(self):
        scope = {"attributes": [{"name": n, "type": "varchar", "profile": {"distinct_values": 5}}
                                for n in ("customer id", "channel", "region")]}
        filt, _, partner = am._companion_attributes(scope, "", "region")
        self.assertEqual((filt, partner), ("channel", "region"))


if __name__ == "__main__":
    unittest.main()
