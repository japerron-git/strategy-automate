"""Tests for skills/strategy-model-assessment/scripts/assess_model.py: parsing what the Mosaic MCP
tools return, scope / run / grade against a fake MCP runner, the change-plan ordering and commands,
and the file checks. Nothing touches the network.
"""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _hermetic  # noqa: E402,F401  (scrub MSTR_*/proxy env, private secret store)

import argparse
import contextlib
import copy
import csv
import io
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import unittest
import unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL = os.path.join(ROOT, "skills", "strategy-model-assessment")
sys.path.insert(0, os.path.join(SKILL, "scripts"))

import assess_model as am  # noqa: E402

EXAMPLES = os.path.join(SKILL, "examples")

SEMANTICS = """## Schema: retail. Table: Store Sales
### Attributes(Dimensions)
- **region** (varchar): Sales region.
- **snapshot month** (date): Month of the snapshot (YYYY-MM-01).
- **months active** (bigint)
### Metrics(Measures)
- **net sales** (double): Sales after discounts and returns.
sum(sales.csv.{NET SALES})
- **active customers** (bigint): Distinct customers with a purchase in the period.
Count(Customer)
"""


def _md(columns, rows):
    lines = ["| " + " | ".join(columns) + " |", "| " + " | ".join("---" for _ in columns) + " |"]
    lines += ["| " + " | ".join("" if v is None else str(v) for v in r) + " |" for r in rows]
    return "\n".join(lines) + f"\n\n*Query returned {len(rows)} rows*"


def _text(t, error=False):
    out = {"content": [{"type": "text", "text": t}]}
    if error:
        out["isError"] = True
    return out


class FakeRunner:
    """Answers get_semantics with SEMANTICS and queries from a {fragment: reply} table."""

    def __init__(self, replies=None):
        self.replies = replies or {}
        self.calls = []

    def call(self, tool, arguments):
        self.calls.append((tool, arguments))
        if tool == "get_semantics":
            return _text(SEMANTICS)
        sql = arguments["query"]
        for fragment, reply in self.replies.items():
            if fragment in sql:
                return reply(sql) if callable(reply) else reply
        return _text("Query failed: unknown column", error=True)


# ── parsing ─────────────────────────────────────────────────────────────────────────────────

class ParsingTests(unittest.TestCase):
    def test_markdown_table_with_escaped_pipe_and_blank_cell(self):
        cols, rows = am.parse_markdown_table("| a | b |\n| --- | --- |\n| x | 1 |\n| y\\|z |  |\n\n*2 rows*")

        self.assertEqual(cols, ["a", "b"])
        self.assertEqual(rows, [{"a": "x", "b": "1"}, {"a": "y|z", "b": None}])

    def test_table_split_across_text_blocks(self):
        reply = {"content": [{"type": "text", "text": "| v |\n| --- |\n| a |\n| b |\n"},
                             {"type": "text", "text": "\n| c |\n"}, {"type": "text", "text": "\n*Query returned 3 rows*"}]}
        self.assertEqual([r["v"] for r in am.parse_query_result(reply)["rows"]], ["a", "b", "c"])

    def test_query_result_shapes(self):
        md = am.parse_query_result(_text(_md(["region", "sales"], [["East", 10]])))
        self.assertEqual((md["ok"], md["rows"]), (True, [{"region": "East", "sales": "10"}]))

        structured = am.parse_query_result({"structuredContent": {"columns": ["r", "n"], "rows": [["W", 2]]}})
        self.assertEqual(structured["rows"], [{"r": "W", "n": 2}])

        as_json = am.parse_query_result(_text(json.dumps([{"r": "N", "n": 3}])))
        self.assertEqual(as_json["columns"], ["r", "n"])

        err = am.parse_query_result(_text("MOSAIC_SQL_ERROR: column not found", error=True))
        self.assertFalse(err["ok"])
        self.assertIn("column not found", err["error"])

        empty = am.parse_query_result(_text("*Query returned 0 rows*"))
        self.assertEqual((empty["ok"], empty["rows"]), (True, []))

        junk = am.parse_query_result(_text("something unexpected"))
        self.assertFalse(junk["ok"])

    def test_semantics_attributes_metrics_and_formulas(self):
        sem = am.parse_semantics(SEMANTICS)

        self.assertEqual([a["name"] for a in sem["attributes"]], ["region", "snapshot month", "months active"])
        self.assertEqual(sem["attributes"][2], {"name": "months active", "type": "bigint", "description": ""})
        self.assertEqual(sem["metrics"][0]["formula"], "sum(sales.csv.{NET SALES})")
        self.assertEqual(sem["metrics"][1]["type"], "bigint")

    def test_types_with_parentheses_are_kept(self):
        # seen 2026-11-18: '- **month__start** (timestamp(0)): ...' did not match and the column was dropped
        sem = am.parse_semantics("### Attributes(Dimensions)\n"
                                 "- **month__id** (bigint): Calendar month of the start date, coded yyyyMM.\n"
                                 "- **month__start** (timestamp(0)): Calendar month (Jan = 1).\n"
                                 "- **rate** (decimal(18,2))\n"
                                 "- **order start date** (date)\n")
        by = {a["name"]: a for a in sem["attributes"]}
        self.assertEqual(by["month__start"], {"name": "month__start", "type": "timestamp", "type_full": "timestamp(0)",
                                              "description": "Calendar month (Jan = 1)."})
        self.assertEqual(by["rate"]["type"], "decimal")
        m = am.maturity_signals({"attributes": sem["attributes"], "metrics": []})
        self.assertEqual((m["dates_stored_as_numbers"], m["dates_without_time_attributes"]), ([], []))


# ── scope / run ─────────────────────────────────────────────────────────────────────────────

class ScopeTests(unittest.TestCase):
    def test_profiles_each_attribute_and_samples_low_cardinality_ones(self):
        runner = FakeRunner({
            'COUNT(DISTINCT "region")': _text(_md(["distinct_values", "min_value", "max_value"], [[3, "East", "West"]])),
            'SELECT DISTINCT CASE WHEN "region" IS NOT NULL': _text(_md(["value"], [["East"], ["North"], ["West"]])),
            'COUNT(DISTINCT "snapshot month")': _text(_md(["distinct_values", "min_value", "max_value"],
                                                          [[38, "2023-01-01", "2026-02-01"]])),
        })
        out = am.scope_model(runner, "retail", "Store Sales", sample_max=5, where="\"region\" <> 'Test'",
                             profile_batch=1)

        region, month, active = out["attributes"]
        self.assertEqual(region["profile"], {"distinct_values": 3.0, "min": "East", "max": "West",
                                             "values": ["East", "North", "West"]})
        self.assertNotIn("values", month["profile"])                    # 38 > sample_max
        self.assertIn("error", active["profile"])                       # the query failed; recorded, not fatal
        self.assertEqual(out["notes"]["undescribed_attributes"], ["months active"])
        sqls = [a["query"] for t, a in runner.calls if t == "query"]
        self.assertTrue(all('FROM "store sales" WHERE "region" <> \'Test\'' in s for s in sqls))

    def test_time_attribute_starts_are_kept_but_not_profiled(self):
        text = ("## Schema: retail. Table: Store Sales\n### Attributes(Dimensions)\n- **region** (varchar)\n"
                "- **month__id** (bigint)\n- **month__start** (timestamp(0))\n### Metrics(Measures)\n"
                "- **net sales** (double)\nsum(sales.csv.{NET SALES})\n")

        class Sem(FakeRunner):
            def call(self, tool, arguments):
                return _text(text) if tool == "get_semantics" else super().call(tool, arguments)
        runner = Sem()
        out = am.scope_model(runner, "retail", "Store Sales", profile_batch=1)
        by = {a["name"]: a for a in out["attributes"]}
        self.assertIn("skipped", by["month__start"]["profile"])
        self.assertFalse(any('"month__start"' in a["query"] for t, a in runner.calls if t == "query"))
        self.assertEqual(am.trim_probe_list(["month__start", "month__id"], out)[1],
                         {"month__start": "a form of 'month': its id form is probed"})

    def test_reused_profiles_are_not_queried_again(self):
        runner = FakeRunner()
        old = {"attributes": [{"name": "region", "type": "varchar", "profile": {"distinct_values": 3.0}},
                              {"name": "snapshot month", "type": "date", "profile": {"distinct_values": 38.0}}]}
        out = am.scope_model(runner, "retail", "Store Sales", profile_batch=1, reuse_from=old)
        self.assertEqual(out["notes"]["profiles_reused"], 2)
        profiled = [a["query"] for t, a in runner.calls if t == "query" and "DISTINCT" in a["query"]]
        self.assertTrue(profiled and all('"months active"' in q for q in profiled))

    def test_no_profile_and_empty_semantics(self):
        runner = FakeRunner()
        out = am.scope_model(runner, "retail", "Store Sales", profile=False)
        self.assertEqual([t for t, _ in runner.calls], ["get_semantics", "query"])   # semantics + the anchor
        self.assertEqual(len(out["metrics"]), 2)

        class Empty(FakeRunner):
            def call(self, tool, arguments):
                return _text("## Schema: retail")
        with self.assertRaises(SystemExit):
            am.scope_model(Empty(), "retail", "Store Sales")


def _bank():
    return {"version": 1, "project": "retail", "model": "Store Sales", "questions": [
        {"id": "Q1", "level": 1, "question": "Sales by region?", "expected_path": "governed_metric",
         "sql": "SELECT region, SUM(\"Net Sales\") AS sales FROM {{MODEL}} GROUP BY region",
         "key": ["region"], "measures": ["sales"],
         "expected": {"source": "inline", "strength": "reference",
                      "rows": [{"region": "East", "sales": 100}, {"region": "West", "sales": 50}]}},
        {"id": "Q2", "level": 2, "question": "Sales in the latest month?", "expected_path": "simple_sql",
         "sql": "SELECT SUM(\"Net Sales\") AS sales FROM {{MODEL}} WHERE latest = 'Y'", "measures": ["sales"],
         "expected": {"source": "same_model_sql", "sql": "SELECT SUM(raw_sales) AS sales FROM {{MODEL}} WHERE m = 1"}},
        {"id": "Q3", "level": 3, "question": "Top region?", "expected_path": "simple_sql",
         "sql": "SELECT broken FROM {{MODEL}}", "expected": {"source": "none"}},
        {"id": "Q4", "level": 5, "question": "Retention?", "expected_path": "not_answerable", "sql": "",
         "expected": {"source": "none"}},
        {"id": "Q5", "level": 4, "question": "Balance by region?", "expected_path": "simple_sql",
         "sql": "SELECT region, SUM(bal) AS balance FROM {{MODEL}} GROUP BY region", "key": ["region"],
         "measures": ["balance"], "expected": {"source": "reference_file", "file": "q5.csv"}},
    ]}


def _replies():
    return {
        'SUM("Net Sales") AS sales FROM "store sales" GROUP BY': _text(_md(["region", "sales"],
                                                                         [["East", 100], ["West", 50]])),
        "WHERE latest = 'Y'": _text(_md(["sales"], [[150]])),
        "SUM(raw_sales)": _text(_md(["sales"], [[149]])),
        "SUM(bal)": _text(_md(["region", "balance"], [["East", 7], ["West", 3]])),
    }



# A model like the scratch one the time-shift rule was seen on live (2026-11-17), with generic names: "order date"
# is the shifted date, "ship month" a parent date of it (an attribute relationship), "latest flag" a parent flag.
TS_SEMANTICS = """## Schema: retail. Table: Orders
### Attributes(Dimensions)
- **order date** (date): Order month.
- **ship month** (date): Shipping month, a parent of order date.
- **latest flag** (varchar): Y on the latest month.
- **order date (month)__id** (bigint)
- **order date (quarter)__id** (bigint)
- **order date (year)__id** (bigint)
### Metrics(Measures)
- **sales** (bigint)
- **sales (previous month)** (bigint): Sales one month back.
Sum(PreviousMonth({Order Date} (ID),1,Sales))
- **sales over previous month** (double): This month over last month.
Sales / {sales (previous month)}
- **sales growth pct** (double): Built on the ratio.
({sales over previous month} - 1) * 100
- **sales mtd** (bigint): Month to date.
Sum(MonthToDate({Order Date} (ID),Sales))
"""
TS_FROM = 'FROM {{MODEL}}'
MONTH = '"order date (month)__id"'


class TimeShiftSqlTests(unittest.TestCase):
    def setUp(self):
        self.shifted = am.time_shift_metrics(am.parse_semantics(TS_SEMANTICS)["metrics"])

    def lint(self, sql):
        return am.time_shift_sql_lint(sql, self.shifted)

    def test_finds_time_shift_metrics_and_those_built_on_them(self):
        self.assertEqual(sorted(self.shifted), sorted(["sales (previous month)", "sales over previous month",
                                                       "sales growth pct", "sales mtd"]))
        self.assertEqual(self.shifted["sales (previous month)"],
                         {"name": "sales (previous month)", "function": "PreviousMonth", "attribute": "Order Date",
                          "period": "month"})
        self.assertEqual(self.shifted["sales growth pct"]["via"], "sales (previous month)")
        self.assertEqual(self.shifted["sales mtd"]["function"], "MonthToDate")
        self.assertNotIn("sales", self.shifted)

    def test_live_outcomes(self):
        prev = '"sales (previous month)"'
        cases = [   # (sql, problems expected) — each outcome as read live through the connector
            (f"SELECT {MONTH}, SUM({prev}) {TS_FROM} GROUP BY 1", 0),                                  # right
            (f"SELECT {MONTH} AS m, SUM({prev}) {TS_FROM} WHERE {MONTH} BETWEEN 202001 AND 202003 GROUP BY m", 0),
            (f'SELECT "order date (year)__id", {MONTH}, SUM({prev}) {TS_FROM} GROUP BY 1, 2', 0),       # right
            (f"SELECT SUM(x) FROM (SELECT {MONTH}, SUM({prev}) AS x {TS_FROM} GROUP BY {MONTH}) t", 0),
            # the engine's own name for the month form (SHOW COLUMNS), seen live to read right in any GROUP BY place
            (f'SELECT "region", "order date (month) (id)", SUM({prev}) {TS_FROM} '
             f'GROUP BY "region", "order date (month) (id)"', 0),
            (f"SELECT SUM({prev}) {TS_FROM}", 1),                                       # unshifted total, no error
            (f'SELECT "ship month", SUM({prev}) {TS_FROM} GROUP BY 1', 1),                # parent date: unshifted
            (f'SELECT "order date (year)__id", SUM({prev}) {TS_FROM} GROUP BY 1', 1),     # coarser period: blank
            (f"SELECT SUM({prev}) {TS_FROM} WHERE {MONTH} = 202001", 1),                  # one month, ungrouped: blank
            (f'SELECT "latest flag", SUM({prev}) {TS_FROM} GROUP BY 1', 1),               # parent flag: unshifted
            (f'SELECT "region", SUM({prev}) {TS_FROM} WHERE "latest flag" = \'Y\' GROUP BY 1', 1),  # unshifted
            (f'SELECT SUM({prev}) {TS_FROM} WHERE "latest flag" = \'Y\'', 1),             # unshifted (ratio 1)
            # month grouped + latest flag reads blank; nothing marks an attribute as the latest flag: not caught
            (f'SELECT {MONTH}, SUM({prev}) {TS_FROM} WHERE "latest flag" = \'Y\' GROUP BY 1', 0),
            (f'SELECT {MONTH}, SUM({prev}) {TS_FROM} WHERE "order date" >= DATE \'2020-01-01\' GROUP BY 1', 1),
            (f'SELECT "order date", SUM({prev}) {TS_FROM} GROUP BY 1', 2),               # base date
            (f'SELECT SUM("sales over previous month") {TS_FROM}', 1),                   # a ratio over it
            (f'SELECT {MONTH}, SUM("sales") {TS_FROM} GROUP BY 1', 0),                  # no time-shift metric
        ]
        for sql, expected in cases:
            self.assertEqual(len(self.lint(sql)), expected, sql)

    def test_messages_name_the_column_and_the_base_date(self):
        (missing,) = self.lint('SELECT SUM("sales growth pct") FROM {{MODEL}}')
        self.assertIn("built on 'sales (previous month)'", missing)
        self.assertIn('"order date (month)__id"', missing)
        self.assertIn("unshifted values with no error", missing)
        self.assertIn("even with a latest-period flag", missing)
        base = self.lint('SELECT "order date", SUM("sales (previous month)") FROM {{MODEL}} GROUP BY 1')
        self.assertTrue(any('base date "order date"' in p for p in base))
        self.assertEqual(self.lint("SELECT 'sales (previous month)' FROM {{MODEL}}"), [])   # a string, not a column

    def test_previous_year_reads_right_by_quarter_and_month_too(self):
        shifted = am.time_shift_metrics([{"name": "sales (previous year)",
                                          "formula": "Sum(PreviousYear({Order Date} (ID),1,Sales))"}])
        for col in ("year", "quarter", "month"):   # each read right live on the scratch model, 17 Nov
            sql = f'SELECT "order date ({col})__id", SUM("sales (previous year)") FROM {{{{MODEL}}}} GROUP BY 1'
            self.assertEqual(am.time_shift_sql_lint(sql, shifted), [], col)
        risk = am.time_shift_risk({"function": "PreviousYear", "time_attribute": "order date"})
        self.assertIn("(its (year) attribute or a finer one: quarter, month)", risk)

    def test_to_date_allows_finer_periods_only(self):
        self.assertEqual(self.lint(f'SELECT {MONTH}, SUM("sales mtd") {TS_FROM} GROUP BY 1'), [])
        self.assertEqual(len(self.lint(f'SELECT "order date (quarter)__id", SUM("sales mtd") {TS_FROM} GROUP BY 1')), 1)

    def test_bare_one_word_names(self):
        shifted = am.time_shift_metrics([{"name": "prevsales", "formula": "Sum(PreviousMonth({d} (ID),1,s))"}])
        self.assertEqual(len(am.time_shift_sql_lint("SELECT SUM(prevsales) FROM {{MODEL}}", shifted)), 1)
        self.assertEqual(am.time_shift_sql_lint('SELECT SUM("prevsales_x") FROM {{MODEL}}', shifted), [])

    def test_best_answer_and_question_sql_refuse_and_check_warns(self):
        bank = {"model": "Orders", "questions": [
            {"id": "Q1", "level": 2, "question": "Sales vs last month?", "expected_path": "governed",
             "sql": f'SELECT {MONTH}, SUM("sales over previous month") {TS_FROM} GROUP BY 1'}]}
        bad = 'SELECT SUM("sales over previous month") FROM {{MODEL}}'
        out = am.set_best_answer(bank, "Q1", sql=bad, reason_kind="initial", rationale="r", time_shift=self.shifted)
        self.assertFalse(out["ok"])
        self.assertTrue(any("without grouping by" in p for p in out["problems"]))
        ok = am.set_best_answer(bank, "Q1", sql=f'SELECT {MONTH}, SUM("sales") / SUM("sales (previous month)") '
                                                f'{TS_FROM} GROUP BY 1', reason_kind="initial", rationale="r",
                                time_shift=self.shifted)
        self.assertTrue(ok["ok"], ok)
        self.assertFalse(am.set_question_sql(bank, "Q1", sql=bad, reason_kind="sql_error", reason="r",
                                             time_shift=self.shifted)["ok"])
        bank["questions"][0]["sql"] = bad
        warns = am.check_bank(bank, self.shifted)["warnings"]
        self.assertTrue(any(w.startswith("Q1: sql: it reads time-shift metric") for w in warns), warns)
        self.assertFalse(any("time-shift" in w for w in am.check_bank(bank)["warnings"]))   # no scope: skipped

    def test_cli_reads_the_scope_beside_the_bank(self):
        d = tempfile.mkdtemp(prefix="ts-cli-")
        self.addCleanup(shutil.rmtree, d, True)
        bank_path = os.path.join(d, "bank.json")
        with open(bank_path, "w", encoding="utf-8") as f:
            json.dump({"model": "Orders", "questions": [
                {"id": "Q1", "level": 2, "question": "q", "expected_path": "governed",
                 "sql": f'SELECT {MONTH}, SUM("sales") {TS_FROM} GROUP BY 1'}]}, f)
        with open(os.path.join(d, "scope.json"), "w", encoding="utf-8") as f:
            json.dump({"metrics": am.parse_semantics(TS_SEMANTICS)["metrics"]}, f)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = am.main(["best-answer", "--bank", bank_path, "--id", "Q1", "--reason-kind", "initial",
                            "--rationale", "r", "--sql", 'SELECT SUM("sales (previous month)") FROM {{MODEL}}'])
        self.assertEqual(code, 2)
        self.assertIn("without grouping by", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            am.main(["check", "--bank", bank_path])
        self.assertIn("time-shift SQL check was skipped", out.getvalue())

    def test_run_flags_questions_from_the_live_semantics_and_grade_keeps_it(self):
        class Runner(FakeRunner):
            def call(self, tool, arguments):
                if tool == "get_semantics":
                    return _text(TS_SEMANTICS)
                return _text(_md(["x"], [[1]]))
        bank = {"model": "Orders", "questions": [
            {"id": "Q1", "level": 2, "question": "q", "expected_path": "governed",
             "sql": 'SELECT SUM("sales (previous month)") FROM {{MODEL}}'},
            {"id": "Q2", "level": 2, "question": "q", "expected_path": "governed",
             "sql": f'SELECT {MONTH}, SUM("sales (previous month)") {TS_FROM} GROUP BY 1'}]}
        results = am.run_bank(Runner(), "retail", bank)
        by_id = {r["id"]: r for r in results["results"]}
        self.assertEqual(len(by_id["Q1"]["sql_warnings"]), 1)
        self.assertNotIn("sql_warnings", by_id["Q2"])
        graded = {g["id"]: g for g in am.grade_bank(bank, results)["questions"]}
        self.assertTrue(graded["Q1"]["sql_warnings"][0].startswith("sql: it reads time-shift metric"))
        late = {"model": "Orders", "questions": [
            {"id": "Q3", "level": 2, "question": "q", "expected_path": "governed",
             "sql": 'SELECT "region", "order date (month)__id", SUM("sales") FROM {{MODEL}} '
                    'GROUP BY "region", "order date (month)__id"'}]}
        (r3,) = am.run_bank(Runner(), "retail", late)["results"]
        self.assertIn("MOSAIC_SQL_COLUMN_NOT_FOUND", r3["sql_warnings"][0])

class RunTests(unittest.TestCase):
    def test_runs_questions_and_same_model_expected_sql(self):
        runner = FakeRunner(_replies())
        out = am.run_bank(runner, "retail", _bank())

        by_id = {r["id"]: r for r in out["results"]}
        self.assertEqual(by_id["Q1"]["rows"], [{"region": "East", "sales": "100"}, {"region": "West", "sales": "50"}])
        self.assertIn('FROM "store sales"', by_id["Q1"]["sql"])
        self.assertEqual(by_id["Q2"]["expected_run"]["rows"], [{"sales": "149"}])
        self.assertFalse(by_id["Q3"]["ok"])
        self.assertTrue(by_id["Q4"]["skipped"])
        self.assertEqual(out["summary"], {"questions": 5, "ok": 3, "errors": 2})
        self.assertTrue(all(a["project"] == "retail" for t, a in runner.calls))

    def test_filters_and_row_cap(self):
        runner = FakeRunner(_replies())
        out = am.run_bank(runner, "retail", _bank(), levels="1,4", max_rows=1)

        self.assertEqual([r["id"] for r in out["results"]], ["Q1", "Q5"])
        self.assertEqual((out["results"][0]["row_count"], len(out["results"][0]["rows"]),
                          out["results"][0]["truncated"]), (2, 1, True))
        self.assertEqual([r["id"] for r in am.run_bank(runner, "retail", _bank(), only="Q2")["results"]], ["Q2"])

    def test_runner_exceptions_are_recorded(self):
        class Broken(FakeRunner):
            def call(self, tool, arguments):
                raise ConnectionError("network down")
        out = am.run_bank(Broken(), "retail", _bank(), only="Q1")
        self.assertIn("network down", out["results"][0]["error"])


# ── grade ───────────────────────────────────────────────────────────────────────────────────

class GradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="assess-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        with open(os.path.join(self.tmp, "q5.csv"), "w", encoding="utf-8") as f:
            f.write("region,balance\nEast,7\nWest,4\n")
        self.results = am.run_bank(FakeRunner(_replies()), "retail", _bank())

    def test_verdicts_and_summary(self):
        out = am.grade_bank(_bank(), self.results, bank_dir=self.tmp)

        v = {g["id"]: g["verdict"] for g in out["questions"]}
        self.assertEqual(v, {"Q1": "pass", "Q2": "fail", "Q3": "error", "Q4": "ungraded", "Q5": "fail"})
        q2 = next(g for g in out["questions"] if g["id"] == "Q2")
        self.assertEqual(q2["strength"], "same_model")
        self.assertEqual(out["summary"]["by_verdict"], {"pass": 1, "fail": 2, "error": 1, "ungraded": 1})
        self.assertEqual(out["summary"]["by_level"]["1"], {"pass": 1})
        self.assertEqual(out["summary"]["by_expected_path"]["simple_sql"], {"fail": 2, "error": 1})

    def test_tolerance_turns_a_near_miss_into_a_pass(self):
        out = am.grade_bank(_bank(), self.results, bank_dir=self.tmp, tolerance=0.01)
        self.assertEqual({g["id"]: g["verdict"] for g in out["questions"]}["Q2"], "pass")

    def test_missing_reference_file_and_not_run_question(self):
        os.remove(os.path.join(self.tmp, "q5.csv"))
        results = copy.deepcopy(self.results)
        results["results"] = [r for r in results["results"] if r["id"] != "Q1"]
        out = am.grade_bank(_bank(), results, bank_dir=self.tmp)

        v = {g["id"]: g for g in out["questions"]}
        self.assertEqual(v["Q1"]["verdict"], "not_run")
        self.assertEqual(v["Q5"]["verdict"], "error")

    def test_duplicate_keys_are_an_error_not_a_crash(self):
        results = copy.deepcopy(self.results)
        q1 = next(r for r in results["results"] if r["id"] == "Q1")
        q1["rows"] = [{"region": "East", "sales": "1"}, {"region": "East", "sales": "2"}]
        out = am.grade_bank(_bank(), results, bank_dir=self.tmp)
        self.assertEqual({g["id"]: g["verdict"] for g in out["questions"]}["Q1"], "error")

    def test_previous_run_reports_regressions(self):
        previous = {"questions": [{"id": "Q1", "verdict": "fail"}, {"id": "Q2", "verdict": "pass"},
                                  {"id": "Q3", "verdict": "error"}]}
        out = am.grade_bank(_bank(), self.results, bank_dir=self.tmp, previous=previous)

        self.assertEqual(out["regressions"], ["Q2"])
        self.assertEqual({c["id"] for c in out["changes"]}, {"Q1", "Q2"})


# ── plan ────────────────────────────────────────────────────────────────────────────────────

def _finding(fid, category, status="approved", actions=None, **kw):
    base = {"id": fid, "title": f"title {fid}", "category": category, "impact": "high", "effort": "small",
            "status": status, "tests": [f"Q-{fid}"], "actions": actions if actions is not None else
            [{"kind": "manual", "steps": "do it"}]}
    base.update(kw)
    return base


class PlanTests(unittest.TestCase):
    def test_phase_order_dependencies_and_status_filter(self):
        doc = {"model": "Store Sales", "findings": [
            _finding("F5", "missing_metric", depends_on=["F4"]),
            _finding("F4", "missing_metric"),
            _finding("F1", "metric_defect"),
            _finding("F2", "data_type"),
            _finding("F3", "description", status="declined", decision_note="not needed"),
            _finding("F6", "metric_defect", status="modified", decision_note="narrower filter"),
        ]}
        plan = am.build_plan(doc, model_id="MID")

        self.assertEqual(plan["problems"], [])
        self.assertEqual([(p["phase"], p["findings"]) for p in plan["phases"]],
                         [(2, ["F2"]), (4, ["F1", "F6"]), (5, ["F4", "F5"])])
        self.assertEqual(plan["not_planned"], [{"id": "F3", "status": "declined"}])
        phase2 = plan["phases"][0]
        self.assertIn("publish", [c["command"]["argv"][2] for c in phase2["after"]])
        self.assertNotIn("publish", [c["command"]["argv"][2] for c in plan["phases"][1]["after"]])
        self.assertEqual(plan["phases"][1]["after"][-1]["command"]["argv"][2:], ["certify", "--object-id", "MID"])
        self.assertEqual(plan["phases"][2]["unit_tests"], ["Q-F4", "Q-F5"])
        self.assertIn("results_after_phase_5.json", plan["phases"][2]["regression"][0]["argv"])

    def test_dependency_on_a_later_phase_or_unapproved_finding(self):
        doc = {"findings": [_finding("F1", "metric_defect", depends_on=["F2"]), _finding("F2", "missing_metric"),
                            _finding("F3", "description", depends_on=["F4"]),
                            _finding("F4", "missing_metric", status="proposed")]}
        plan = am.build_plan(doc, model_id="MID")

        self.assertTrue(any("later phase" in p for p in plan["problems"]))
        self.assertTrue(any("F3 depends on F4, which is proposed" in w for w in plan["warnings"]))

    def test_compound_formula_and_join_are_checked_before_a_script_is_made(self):
        def compound(**args):
            return {"kind": "create_compound_metric", "args": dict({"name": "Margin"}, **args)}
        bad_join = am.check_findings({"findings": [_finding("C0", "metric_defect",
                                                            actions=[compound(formula="[A] - [B]", join="left")])]})
        self.assertTrue(any("join must be outer or inner" in p for p in bad_join["problems"]))

        doc = {"findings": [_finding("C1", "metric_defect", actions=[compound(formula="{Revenue} - {Cost}")]),
                            _finding("C2", "metric_defect", actions=[compound(formula="[Revenue] - [Cost]")]),
                            _finding("C3", "metric_defect", actions=[compound(formula="[A] - [B]", join="inner")])]}
        report = am.check_findings(doc)
        self.assertEqual([p.split(":")[0] for p in report["problems"]], ["C1"])
        joins = [w.split(":")[0] for w in report["warnings"] if "has no join" in w]
        self.assertEqual(joins, ["C1", "C2"])
        plan = am.build_plan(doc, model_id="M")
        self.assertEqual([p.split(":")[0] for p in plan["problems"] if "[name]" in p], ["C1"])   # reported once
        self.assertEqual([w.split(":")[0] for w in plan["warnings"] if "has no join" in w], ["C1", "C2"])

    def test_constants_mosaic_reads_badly_are_warned(self):
        # probes 5-6 (18 Nov): a constant on a metric inside a ratio fails an ungrouped SUM; a constant times a
        # blank reads 0; [A] / (ZeroToNull([B]) / 100) does neither
        def compound(fid, formula):
            return _finding(fid, "metric_defect", actions=[{"kind": "create_compound_metric",
                                                            "args": {"name": fid, "formula": formula, "join": "outer"}}])
        report = am.check_findings({"findings": [compound("K1", "(100 * [A]) / [B]"), compound("K2", "[A] / ([B] / 100)"),
                                                 compound("K3", "100 * [margin pct]"),
                                                 compound("K4", "[A] / (ZeroToNull([B]) / 100)"),
                                                 compound("K5", "1 - [A] / [B]")]})
        self.assertEqual(report["problems"], [])
        by = {w.split(":")[0]: w for w in report["warnings"] if "constant" in w}
        self.assertIn("fails SELECT SUM(...) with no GROUP BY", by["K1"])
        self.assertIn("fails SELECT SUM(...) with no GROUP BY", by["K2"])
        self.assertIn("a constant times a blank reads 0", by["K3"])
        self.assertNotIn("K4", by)
        self.assertNotIn("K5", by)

    def test_time_shift_metric_is_planned_with_its_reading_rule(self):
        args = {"name": "Revenue (previous month)", "function": "PreviousMonth", "time_attribute": "order date",
                "periods": 1, "source_metric": "Revenue", "description": "Group by order date (month)."}
        c = am.action_commands({"kind": "create_time_shift_metric", "args": dict(args, replace=True)}, "MID")
        self.assertEqual(c["problems"], [])
        self.assertEqual(c["apply"][c["apply"].index("create-time-shift-metric"):], [
            "create-time-shift-metric", "--model-id", "MID", "--name", "Revenue (previous month)",
            "--function", "PreviousMonth", "--time-attribute", "order date", "--source-metric", "Revenue",
            "--periods", "1", "--description", "Group by order date (month).", "--replace"])
        self.assertEqual(c["dry_run"][-1], "--dry-run")
        missing = am.action_commands({"kind": "create_time_shift_metric", "args": {"name": "X"}}, "MID")
        self.assertEqual(sorted(p.split("args.")[1] for p in missing["problems"]),
                         ["function", "source_metric", "time_attribute"])

        plan = am.build_plan({"findings": [_finding("T1", "missing_metric", actions=[
            {"kind": "create_time_shift_metric", "args": args}])]}, model_id="M")
        self.assertEqual(plan["problems"], [])
        (step,) = plan["phases"][0]["steps"]
        (risk,) = [r for r in step["risks"] if "order date" in r]
        self.assertIn("grouped AND filtered by the month of 'order date'", risk)
        self.assertIn("not by the base date", risk)
        self.assertIn("UNSHIFTED values with no error", risk)
        self.assertIn("even with a latest-period flag", risk)

    def test_time_shift_args_are_checked(self):
        def report(**args):
            base = {"name": "S", "function": "PreviousMonth", "time_attribute": "d", "source_metric": "m",
                    "description": "read by month"}
            return am.check_findings({"findings": [_finding("T1", "missing_metric", actions=[
                {"kind": "create_time_shift_metric", "args": {**base, **args}}])]})
        self.assertEqual(report()["problems"], [])
        self.assertEqual(report(periods=2)["problems"], [])
        self.assertIn("function must be one of", report(function="LastMonth")["problems"][0])
        self.assertTrue(any("Previous* functions only" in p for p in report(function="MonthToDate", periods=1)["problems"]))
        self.assertEqual(report(function="PreviousYear")["problems"], [])            # verified live 17 Nov
        self.assertEqual(report(function="YearToDate")["problems"], [])
        self.assertIn("not yet verified live", report(function="PreviousQuarter")["problems"][0])
        self.assertEqual(am.time_shift_groupings("PreviousYear"), ["year", "quarter", "month"])
        self.assertEqual(am.time_shift_groupings("PreviousMonth"), ["month"])
        self.assertEqual(am.time_shift_groupings("YearToDate"), ["year", "quarter", "month", "week", "day"])
        for bad in (0, -1, "1", True, 1.5):
            self.assertIn("whole number", report(periods=bad)["problems"][0], bad)
        self.assertIn("aggregation must be", report(aggregation="Median")["problems"][0])
        self.assertTrue(any("no description" in w for w in report(description="")["warnings"]))
        self.assertEqual(am.time_shift_period("QuarterToDate"), "quarter")
        self.assertEqual(am.time_shift_period("PreviousYear"), "year")

    def test_mix_tolerance_is_one_question_for_a_small_bank(self):
        def bank(levels):
            return {"model": "M", "questions": [
                {"id": f"Q{i}", "level": lv, "question": "q", "expected_path": "not_answerable"}
                for i, lv in enumerate(levels)]}
        # 15 questions against 20/25/25/20/10: the nearest split (3/4/4/3/1) is off by under one question each
        small = am.check_bank(bank([1] * 3 + [2] * 4 + [3] * 4 + [4] * 3 + [5] * 1))
        self.assertFalse([w for w in small["warnings"] if w.startswith("level ")], small["warnings"])
        skewed = am.check_bank(bank([1] * 6 + [2] * 4 + [3] * 3 + [4] * 2))   # level 5 missing, level 1 doubled
        self.assertTrue(any(w.startswith("level 1:") for w in skewed["warnings"]))
        big = am.check_bank(bank([1] * 30 + [2] * 25 + [3] * 25 + [4] * 15 + [5] * 5))   # 100: 5% still applies
        self.assertTrue(any(w.startswith("level 1:") for w in big["warnings"]))

    def test_replace_reaches_the_conditional_metric_command(self):
        cond = am.action_commands({"kind": "create_conditional_metric", "args": {
            "name": "Closed Count", "source_metric": "Rows", "function": "Count", "attribute": "Status",
            "elements": ["C"], "replace": True}}, "MID")
        self.assertEqual(cond["problems"], [])
        self.assertEqual(cond["apply"][-1], "--replace")
        self.assertEqual(cond["dry_run"][-2:], ["--replace", "--dry-run"])

    def test_mode_args_on_a_kind_that_cannot_take_them_are_problems(self):
        level = am.action_commands({"kind": "create_level_metric", "args": {
            "name": "Balance Once", "source_metric": "Balance", "entity_attribute": "Account", "replace": True}}, "MID")
        self.assertTrue(any("args.replace is not supported" in p for p in level["problems"]))
        self.assertNotIn("--replace", level["apply"])
        cond = am.action_commands({"kind": "create_conditional_metric", "args": {
            "name": "East", "source_metric": "Sales", "attribute": "Region", "elements": ["E"], "update": True}},
            "MID")
        self.assertTrue(any("args.update is not supported" in p for p in cond["problems"]))
        attr = am.action_commands({"kind": "create_formula_attribute", "args": {
            "name": "Band", "formula": "x", "requested_by_user": True, "update": True}}, "MID")
        self.assertEqual(attr["problems"], [])

    def test_commands_for_each_action_kind(self):
        mid = "MID"
        cond = am.action_commands({"kind": "create_conditional_metric", "args": {
            "name": "Active Balance", "source_metric": "Balance", "attribute": "Status", "elements": ["A", "B"],
            "and": [["Channel", "Web"]], "level_rule": "last", "level_attribute": "Snapshot Month",
            "format": "currency"}}, mid)
        self.assertEqual(cond["problems"], [])
        self.assertEqual(cond["apply"][2:], [
            "create-conditional-metric", "--model-id", mid, "--name", "Active Balance", "--source-metric", "Balance",
            "--attribute", "Status", "--elements", "A", "B", "--and", "Channel", "Web", "--level-rule", "last",
            "--level-attribute", "Snapshot Month", "--format", "currency"])
        self.assertEqual(cond["dry_run"], cond["apply"] + ["--dry-run"])

        comp = am.action_commands({"kind": "create_compound_metric", "args": {
            "name": "Margin", "formula": "[A] - [B]", "join": "outer", "replace": True}}, mid)
        self.assertEqual(comp["apply"][2:], ["create-compound-metric", "--model-id", mid, "--name", "Margin",
                                             "--formula", "[A] - [B]", "--join", "outer", "--replace"])

        dele = am.action_commands({"kind": "delete_derived_metric", "args": {"name": "Old", "force": True}}, mid)
        self.assertEqual(dele["apply"][-2:], ["--force", "--yes"])
        self.assertEqual(dele["dry_run"][-2:], ["--force", "--dry-run"])

        patch = am.action_commands({"kind": "patch_model_object", "args": {
            "kind": "attribute", "object_id": "AID", "json_file": "form_type.json"}}, mid)
        self.assertEqual(patch["dry_run"][2], "get-model-object")
        before = "ignore/exports/before_AID.json"      # tenant data: never the repo root the scripts run in
        self.assertEqual(patch["dry_run"][-2:], ["--out", before])
        self.assertEqual(patch["apply"][-5:], ["--json-file", "form_type.json", "--before-out", before, "--yes"])
        whole = am.action_commands({"kind": "patch_model_object", "args": {"kind": "model", "json_file": "m.json"}}, mid)
        self.assertEqual(whole["dry_run"][-1], "ignore/exports/before_model.json")
        own = am.action_commands({"kind": "patch_model_object", "args": {
            "kind": "attribute", "object_id": "AID", "json_file": "f.json", "before_out": "keep/b.json"}}, mid)
        self.assertEqual(own["dry_run"][-1], "keep/b.json")   # an explicit before_out is kept as given

        facts = am.action_commands({"kind": "patch_fact_metrics", "args": {"spec": "spec.yaml"}}, mid)
        self.assertEqual(facts["dry_run"][-1], "--dry-run")
        self.assertEqual(am.action_commands({"kind": "publish"}, mid)["apply"][2:],
                         ["publish", "--model-id", mid, "--poll-seconds", "1800"])   # large models publish slowly
        self.assertIsNone(am.action_commands({"kind": "certify"}, mid)["dry_run"])

    def test_level_metric_and_weighted_average_commands(self):
        lvl = am.action_commands({"kind": "create_level_metric", "args": {
            "name": "Original Amount", "source_metric": "Original Amount (raw)", "entity_attribute": "Account",
            "format": "currency"}}, "MID")
        self.assertEqual(lvl["apply"][2:], ["create-level-metric", "--model-id", "MID", "--name", "Original Amount",
                                            "--source-metric", "Original Amount (raw)", "--entity-attribute",
                                            "Account", "--format", "currency"])
        wa = am.action_commands({"kind": "create_weighted_average", "args": {
            "name": "Weighted Avg Score", "value_attribute": "Score", "weight_metric": "Original Amount (raw)",
            "entity_attribute": "Account"}}, "MID")
        self.assertEqual(wa["problems"], [])
        self.assertEqual(wa["dry_run"][-1], "--dry-run")
        self.assertIn("--value-attribute", wa["apply"])
        both = am.action_commands({"kind": "create_weighted_average", "args": {
            "name": "x", "value_attribute": "a", "value_metric": "b", "weight_metric": "w", "entity_attribute": "e"}},
            "MID")
        self.assertTrue(any("exactly one" in p for p in both["problems"]))

    def test_bad_actions_are_problems(self):
        bad = [
            ({"kind": "create_conditional_metric", "args": {"name": "x", "attribute": "a", "elements": ["1"]}},
             "exactly one"),
            ({"kind": "create_conditional_metric", "args": {"name": "x", "attribute": "a", "elements": ["1"],
                                                            "count_attribute": "c", "and": [["only"]]}}, "args.and"),
            ({"kind": "create_compound_metric", "args": {"name": "x"}}, "args.formula"),
            ({"kind": "delete_derived_metric", "args": {}}, "args.name or args.object_id"),
            ({"kind": "manual"}, "missing steps"),
            ({"kind": "teleport"}, "unknown action kind"),
        ]
        for action, text in bad:
            with self.subTest(action=action):
                self.assertTrue(any(text in p for p in am.action_commands(action, "MID")["problems"]))

    def test_powershell_and_posix_quoting(self):
        argv = ["python", "x.py", "--name", "Ending Balance (Active)", "--formula", "[A] - [B]", "--desc", "it's"]
        self.assertEqual(am.render(argv, "powershell"),
                         "python x.py --name 'Ending Balance (Active)' --formula '[A] - [B]' --desc 'it''s'")
        self.assertEqual(am.render(argv), "python x.py --name 'Ending Balance (Active)' --formula '[A] - [B]' "
                                          "--desc 'it'\"'\"'s'")
        self.assertIsNone(am.render(None))

    def test_missing_model_id_uses_a_placeholder_and_warns(self):
        plan = am.build_plan({"findings": [_finding("F1", "metric_defect")]})
        self.assertTrue(any("placeholder" in w for w in plan["warnings"]))
        self.assertIn("<MODEL_ID>", plan["phases"][0]["after"][0]["command"]["argv"])


# ── check ───────────────────────────────────────────────────────────────────────────────────

class CheckTests(unittest.TestCase):
    def test_examples_are_valid(self):
        for flag, name in (("--bank", "question_bank.example.json"), ("--findings", "findings.example.json"),
                           ("--domain", "domain_notes.example.json")):
            with self.subTest(name=name), contextlib.redirect_stdout(io.StringIO()) as out:
                code = am.main(["check", flag, os.path.join(EXAMPLES, name)])
            self.assertEqual(code, 0, out.getvalue())

    def test_bank_problems(self):
        bank = _bank()
        bank["questions"] += [{"id": "Q1", "level": 7, "question": "", "expected_path": "guess", "sql": "",
                               "key": "region", "expected": {"source": "inline"}},
                              {"id": "Q9", "level": 1, "question": "q", "expected_path": "simple_sql",
                               "sql": "SELECT 1 FROM x", "expected": {"source": "same_model_sql", "sql": "s",
                                                                       "strength": "reference"}}]
        report = am.check_bank(bank)
        text = " ".join(report["problems"])
        for fragment in ("duplicate ids", "level must be 1-5", "missing question text", "expected_path must be",
                         "missing sql", "key must be a list", "inline expected needs rows",
                         "same-model SQL can only be strength same_model"):
            self.assertIn(fragment, text)
        self.assertTrue(any("placeholder" in w for w in report["warnings"]))
        self.assertEqual(report["mix"]["1"]["count"], 2)

    def test_findings_problems_and_cycles(self):
        doc = {"findings": [
            _finding("F1", "metric_defect", depends_on=["F2"]),
            _finding("F2", "missing_metric", depends_on=["F1"]),
            _finding("F3", "mystery"),
            _finding("F4", "mystery", phase=6),
            _finding("F5", "format", depends_on=["F99"], impact="huge", actions=[{"kind": "teleport"}]),
            _finding("F6", "format", status="declined"),
        ]}
        report = am.check_findings(doc)
        text = " ".join(report["problems"])
        for fragment in ("dependency cycle", "unknown category 'mystery'", "unknown finding F99",
                         "impact must be one of", "unknown action kind"):
            self.assertIn(fragment, text)
        self.assertNotIn("F4: unknown category", text)
        self.assertTrue(any("F6: declined without a decision_note" in w for w in report["warnings"]))

    def test_domain_claims_need_sources(self):
        doc = {"claims": [{"id": "D1", "claim": "A definition", "sources": [], "verified_against_data": "yes"},
                          {"id": "D2", "claim": "Another", "sources": [{"title": "Provider guide"}],
                           "verified_against_data": "contradicted"},
                          {"id": "D3", "claim": "", "sources": [{"url": "https://example.com/guide"}],
                           "verified_against_data": "maybe"}]}
        report = am.check_domain(doc)
        text = " ".join(report["problems"])
        self.assertIn("D1: no source", text)
        self.assertIn("D3: missing claim text", text)
        self.assertIn("D3: verified_against_data must be", text)
        self.assertNotIn("D2:", text)
        self.assertTrue(any("D2: contradicted" in w for w in report["warnings"]))


class UseCaseAndDocumentTests(unittest.TestCase):
    DOMAIN = {"claims": [
        {"id": "D1", "claim": "Org definition of churn", "verified_against_data": "yes",
         "sources": [{"title": "Internal KPI definitions", "type": "user_document", "location": "section 2.1"}]},
        {"id": "D2", "claim": "Provider code list", "verified_against_data": "not_applicable",
         "sources": [{"title": "Provider guide", "type": "user_document"}, {"url": "https://example.com/g", "type": "blog"}]}],
        "use_cases": [{"id": "U1", "description": "Monthly churn report", "audience": "management",
                       "priority": "high", "source": "Internal KPI definitions, section 1"},
                      {"id": "U2", "description": "Store comparisons", "audience": "analysts", "priority": "medium",
                       "source": "user statement"},
                      {"id": "U3", "description": "", "priority": "urgent"}]}

    def test_domain_lists_user_documents_and_checks_use_cases(self):
        report = am.check_domain(self.DOMAIN)

        self.assertEqual(report["user_documents"], ["Internal KPI definitions", "Provider guide"])
        self.assertEqual(report["use_cases"], 3)
        text = " ".join(report["problems"])
        self.assertIn("U3: missing use-case description", text)
        self.assertIn("U3: priority must be one of", text)
        warnings = " ".join(report["warnings"])
        self.assertIn("'Provider guide' cited without a section or page", warnings)
        self.assertIn("source type 'blog'", warnings)
        self.assertIn("U3: no source", warnings)
        self.assertNotIn("Internal KPI definitions' cited without", warnings)

    def test_no_use_cases_is_a_warning(self):
        report = am.check_domain({"claims": []})
        self.assertTrue(any("no use_cases" in w for w in report["warnings"]))

    def test_coverage_against_the_bank(self):
        bank = {"model": "M", "questions": [
            {"id": "Q1", "use_case": "U2", "domain_claims": ["D1"]},
            {"id": "Q2", "use_case": "U2", "domain_claims": ["D9"]},
            {"id": "Q3", "use_case": "U7"},
            {"id": "Q4"}]}
        report = am.check_coverage(bank, self.DOMAIN)

        text = " ".join(report["problems"])
        self.assertIn("Q2: cites unknown domain claim D9", text)
        self.assertIn("Q3: unknown use case U7", text)
        self.assertIn("use case U1 has no questions", text)
        self.assertIn("use case U3 has no questions", text)
        self.assertEqual(report["questions_per_use_case"], {"U1": 0, "U2": 2, "U3": 0})
        self.assertTrue(any("Q4: no use_case" in w for w in report["warnings"]))

    def test_a_quick_assessment_may_list_uncovered_use_cases(self):
        domain = {"claims": [], "use_cases": [
            {"id": "U1", "description": "a", "priority": "high", "source": "s"},
            {"id": "U2", "description": "b", "priority": "medium", "source": "s"},
            {"id": "U3", "name": "Store comparisons", "description": "c", "priority": "low", "source": "s"},
            {"id": "U4", "description": "d", "priority": "low", "source": "s"}]}
        bank = {"questions": [{"id": "Q1", "use_case": "U2"}]}
        quick = {"depth": "quick", "uncovered_use_cases": ["U1", "store comparisons"]}
        report = am.check_coverage(bank, domain, quick)
        problems = " ".join(report["problems"])
        self.assertIn("use case U1 has no questions: it is high priority", problems)     # still a problem
        self.assertIn("use case U4 has no questions (a quick assessment may list it", problems)
        self.assertNotIn("U3", problems)
        self.assertEqual(report["notes"], ["use case U3 has no questions: listed as uncovered in meta.json "
                                           "(quick assessment)"])
        full = am.check_coverage(bank, domain, {"depth": "full", "uncovered_use_cases": ["U3"]})
        self.assertIn("use case U3 has no questions", " ".join(full["problems"]))       # only a quick run may skip
        self.assertNotIn("notes", full)

    def test_check_cli_reads_meta_beside_the_bank(self):
        d = tempfile.mkdtemp(prefix="cov-meta-")
        self.addCleanup(shutil.rmtree, d, True)
        domain = {"claims": [], "use_cases": [{"id": "U1", "description": "a", "priority": "high", "source": "s"},
                                              {"id": "U2", "description": "b", "priority": "low", "source": "s"}]}
        for name, doc in (("question_bank.json", {"model": "M", "questions": [
                {"id": "Q1", "level": 1, "question": "q", "use_case": "U1", "expected_path": "governed_metric",
                 "sql": "SELECT 1 FROM {{MODEL}}"}]}),
                          ("domain_notes.json", domain),
                          ("meta.json", {"depth": "quick", "uncovered_use_cases": ["U2"]})):
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                json.dump(doc, f)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = am.main(["check", "--bank", os.path.join(d, "question_bank.json"),
                            "--domain", os.path.join(d, "domain_notes.json")])
        report = json.loads(out.getvalue())
        self.assertEqual(report["coverage"]["problems"], [])
        self.assertEqual(len(report["coverage"]["notes"]), 1)
        self.assertEqual(code, 0)

    def test_high_priority_use_case_with_a_thin_share_is_flagged(self):
        domain = {"claims": [], "use_cases": [{"id": "U1", "description": "a", "priority": "high", "source": "s"},
                                              {"id": "U2", "description": "b", "priority": "low", "source": "s"}]}
        bank = {"questions": [{"id": "Q1", "use_case": "U1"}] + [{"id": f"Q{i}", "use_case": "U2"} for i in range(2, 6)]}
        report = am.check_coverage(bank, domain)
        self.assertTrue(any("U1 is high priority" in w for w in report["warnings"]))

    def test_grade_summarizes_by_use_case(self):
        bank = _bank()
        bank["questions"][0]["use_case"] = "U1"
        bank["questions"][1]["use_case"] = "U1"
        results = am.run_bank(FakeRunner(_replies()), "retail", bank, levels="1,2")
        out = am.grade_bank(bank, results)
        self.assertEqual(out["summary"]["by_use_case"]["U1"], {"pass": 1, "fail": 1})
        self.assertEqual(out["questions"][0]["use_case"], "U1")

    def test_check_cli_adds_coverage_when_bank_and_domain_are_given(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = am.main(["check", "--bank", os.path.join(EXAMPLES, "question_bank.example.json"),
                            "--domain", os.path.join(EXAMPLES, "domain_notes.example.json")])
        report = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(report["coverage"]["questions_per_use_case"], {"U1": 1, "U2": 1, "U3": 1})


# ── replay mode, maturity, relationships, lookups ──────────────────────────────────────────

class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="assess-replay-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def _save(self, name, text):
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
            f.write(text)

    def test_scope_collects_pending_calls_then_completes(self):
        out_path = os.path.join(self.dir, "scope.json")
        argv = ["--replies", self.dir, "scope", "--project", "retail", "--model", "Store Sales", "--out", out_path,
                "--sample-max", "5", "--profile-batch", "1"]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(am.main(argv), 3)                             # nothing saved yet
        with open(os.path.join(self.dir, "pending.json"), encoding="utf-8") as f:
            self.assertEqual([c["tool"] for c in json.load(f)["calls"]], ["get_semantics"])

        self._save("semantics.txt", SEMANTICS)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(am.main(argv), 3)                             # now the profiling queries
        with open(os.path.join(self.dir, "pending.json"), encoding="utf-8") as f:
            calls = json.load(f)["calls"]
        self.assertEqual(len(calls), 4)                                    # 3 profiles + the anchor
        for c in calls:
            sql = c["arguments"]["query"]
            self.assertEqual(c["file"], am.query_id(sql) + ".txt")
            if 'COUNT("net sales")' in sql:
                self._save(c["file"], _md(["c0"], [["1,200"]]))
            elif '"region"' in sql:
                self._save(c["file"], _md(["distinct_values", "min_value", "max_value"], [[2, "East", "West"]]))
            elif '"months active"' in sql:
                self._save(c["file"], "ERROR: column cannot be profiled")
            else:
                self._save(c["file"], json.dumps({"content": [{"type": "text", "text": _md(
                    ["distinct_values", "min_value", "max_value"], [[38, "2023-01-01", "2026-02-01"]])}]}))
        with contextlib.redirect_stdout(io.StringIO()) as printed, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(am.main(argv), 3)                             # the region sample query
        self.assertNotIn('"ok": true', printed.getvalue())
        with open(os.path.join(self.dir, "pending.json"), encoding="utf-8") as f:
            (sample,) = json.load(f)["calls"]
        self.assertIn('SELECT DISTINCT ' + am.attribute_text('"region"'), sample["arguments"]["query"])
        self._save(sample["file"], _md(["value"], [["East"], ["West"]]))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(am.main(argv), 0)
        with open(out_path, encoding="utf-8") as f:
            scope = json.load(f)
        prof = {a["name"]: a["profile"] for a in scope["attributes"]}
        self.assertEqual(prof["region"]["values"], ["East", "West"])
        self.assertEqual(prof["snapshot month"]["distinct_values"], 38.0)
        self.assertIn("cannot be profiled", prof["months active"]["error"])
        self.assertEqual((scope["anchor"]["metric"], scope["anchor"]["non_blank"]), ("net sales", 1200.0))

    def test_run_marks_unanswered_questions_pending(self):
        runner = am.ReplayRunner(self.dir)
        out = am.run_bank(runner, "retail", _bank(), only="Q1")
        self.assertTrue(out["results"][0]["pending"])
        self.assertEqual(sorted(runner.pending)[-1], "semantics")       # the model description is measured too
        self.assertEqual(len(runner.pending), 2)
        self.assertIsNone(out["semantics_cost"])


class MaturityTests(unittest.TestCase):
    def test_raw_build_is_m0(self):
        scope = {"attributes": [{"name": "CUSTOMER_ID", "type": "bigint", "description": ""},
                                {"name": "region", "type": "varchar", "description": "",
                                 "profile": {"distinct_values": 1}}],
                 "metrics": [{"name": "Total NET_SALES (sales)", "type": "double", "description": "",
                              "formula": "sum(sales.csv.{NET_SALES})"},
                             {"name": "Total STORE_ID (sales)", "type": "double", "description": "",
                              "formula": "sum(sales.csv.{STORE_ID})"}]}
        m = am.maturity_signals(scope)
        self.assertEqual(m["estimated_level"], "M0")
        self.assertEqual(m["derived_metrics"], 0)
        self.assertIn("Total STORE_ID (sales)", m["metrics_that_look_like_attributes"])
        self.assertEqual(m["single_value_attributes"], ["region"])
        self.assertIn("CUSTOMER_ID", m["numeric_attributes"])

    def test_governed_model_is_m3_or_m4(self):
        attrs = [{"name": "status__code", "type": "varchar", "description": "d"},
                 {"name": "status__description", "type": "varchar", "description": "d"},
                 {"name": "latest period flag", "type": "varchar", "description": "d"}]
        metrics = [{"name": f"m{i}", "type": "double", "description": "d", "formula": "{A} / {B}"} for i in range(6)]
        self.assertEqual(am.maturity_signals({"attributes": attrs, "metrics": metrics})["estimated_level"], "M4")
        attrs[2]["name"] = "snapshot month"
        self.assertEqual(am.maturity_signals({"attributes": attrs, "metrics": metrics})["estimated_level"], "M3")
        self.assertEqual(am.maturity_signals({"attributes": attrs, "metrics": metrics[:2]})["estimated_level"], "M2")
        # many governed metrics on top of structural defects stay at M2; helper metrics don't count
        flawed = metrics + [{"name": f"{n} score", "type": "bigint", "formula": f"sum(t.{{{n}}})"} for n in "abc"]
        self.assertEqual(am.maturity_signals({"attributes": attrs, "metrics": flawed})["estimated_level"], "M2")
        helpers = [{"name": f"WA x {k}", "type": "double", "formula": "Sum(Max([a]){~+,[b]+})"}
                   for k in ("numerator", "denominator")]
        self.assertEqual(am.maturity_signals({"attributes": attrs, "metrics": metrics[:2] + helpers})["derived_metrics"],
                         am.maturity_signals({"attributes": attrs, "metrics": metrics[:2]})["derived_metrics"])

    def test_numeric_dates_are_reported_even_with_calendar_parents(self):
        date = lambda n: {"name": n, "type": "bigint", "profile": {"distinct_values": 30, "min": "201901",  # noqa: E731
                                                                    "max": "202201"}}
        calendar = am.maturity_signals({"attributes": [date("reporting period"), date("close date"),
                                                       {"name": "year", "type": "bigint"},
                                                       {"name": "latest period flag", "type": "varchar"},
                                                       {"name": "close date year", "type": "bigint"}], "metrics": []})
        self.assertEqual(calendar["dates_stored_as_numbers"], ["reporting period", "close date"])
        self.assertEqual(calendar["dates_without_time_attributes"], ["reporting period", "close date"])
        converted = am.maturity_signals({"attributes": [
            {"name": "month date", "type": "date"}, {"name": "month date (year)__id", "type": "bigint"},
            {"name": "month date (month)__id", "type": "bigint"}], "metrics": []})
        self.assertEqual((converted["dates_stored_as_numbers"], converted["dates_without_time_attributes"]), ([], []))

    def test_renamed_time_attributes_are_not_numeric_dates(self):
        # seen 2026-11-18: Studio time attributes renamed 'month' / 'quarter', described "coded yyyyMM"
        def ta(base, what):
            desc = f"Calendar {base} of the order START date, coded {what}"
            return [{"name": f"{base}__id", "type": "bigint", "description": desc,
                     "profile": {"values": ["202512", "202601", "202602"] if base == "month" else ["202504", "202601"]}},
                    {"name": f"{base}__start", "type": "timestamp(0)", "description": desc}]
        attrs = ([{"name": "order start date", "type": "date"},
                  {"name": "order end date", "type": "date"}]
                 + ta("month", "yyyyMM (202601 = Jan 2026)") + ta("quarter", "yyyy0Q (202504 = 2025 Q4)"))
        m = am.maturity_signals({"attributes": attrs, "metrics": []})
        self.assertEqual(m["dates_stored_as_numbers"], [])
        self.assertEqual(m["dates_without_time_attributes"], ["order end date"])
        # without descriptions they belong to the only date of the model
        bare = [dict(x, description="") for x in attrs if "end date" not in x["name"]]
        self.assertTrue(am.has_time_attributes("order start date", bare))
        self.assertFalse(am.has_time_attributes("order end date",
                                                [dict(x, description="") for x in attrs]))
        # a plain yyyyMM number with no __start beside it is still a numeric date
        self.assertEqual(am.maturity_signals({"attributes": [attrs[2]], "metrics": []})["dates_stored_as_numbers"],
                         ["month__id"])

    def test_stored_dates_need_valid_values_and_a_second_signal(self):
        def a(name, values, typ="bigint", desc=""):
            return {"name": name, "type": typ, "description": desc,
                    "profile": {"values": values, "min": min(values) if values else None,
                                "max": max(values) if values else None}}
        p = am.stored_date_pattern
        self.assertEqual(p(a("reporting period", ["201,901", "202,112", "202,201"])), "yyyyMM")
        self.assertEqual(p(a("close date", ["20190131", "20220228"])), "yyyyMMdd")
        self.assertEqual(p(a("first payment month", ["201901", "0", "202201"])), "yyyyMM")       # NULL as 0 ignored
        # values alone are not enough: an identifier, or a name with no date meaning
        self.assertEqual(p(a("account id", ["200001", "201212"])), "")
        self.assertEqual(p(a("batch", ["200001", "201212"])), "")
        self.assertEqual(p(a("period key", ["200001", "201212"], desc="Reporting month as YYYYMM.")), "yyyyMM")
        # every value must be a real date, not only the extremes
        self.assertEqual(p(a("reporting period", ["201901", "201913", "202201"])), "")
        self.assertEqual(p(a("close date", ["20120131", "20123456"])), "")                     # day 34
        # text
        self.assertEqual(p(a("activity month", ["202112", "202201"], typ="varchar")), "yyyyMM")
        self.assertEqual(p(a("as of", ["2021-12", "2022-01"], typ="varchar")), "yyyy-MM")
        self.assertEqual(p(a("status", ["202112", "202201"], typ="varchar")), "")
        # a description alone, with no values profiled
        self.assertEqual(p({"name": "activity month key", "type": "bigint",
                            "description": "Reporting month, stored as YYYYMM integer."}), "yyyyMM")
        self.assertEqual(am.date_pattern(a("close date", ["20190131", "20220228"])), "yyyyMMdd")
        m = am.maturity_signals({"attributes": [a("activity month", ["202112", "202201"], typ="varchar"),
                                                a("reporting period", ["202112", "202201"])], "metrics": []})
        self.assertEqual((m["dates_stored_as_numbers"], m["dates_stored_as_text"]), (["reporting period"], ["activity month"]))


def _snapshot_rows():
    rows = []
    for cid in range(40):
        store = f"S{cid % 8}"
        region = ["North", "South", "West"][(cid % 8) % 3]
        for month in (1, 2, 3):
            rows.append({"customer": f"C{cid:02d}", "store": store, "region": region,
                         "region code": region[0], "segment": "ABC"[(cid + month) % 3],
                         "snapshot month": f"2026-0{month}-01", "balance": cid * 10.0 + month})
    return rows


def _table_scope(rows):
    types = {"balance": "double", "snapshot month": "date"}
    attrs = []
    for name in rows[0]:
        attrs.append({"name": name, "type": types.get(name, "varchar"), "description": "",
                      "profile": {"distinct_values": float(len({r[name] for r in rows}))}})
    return {"model": "Store Sales", "attributes": attrs, "metrics": []}


class TableRunner:
    """Evaluates the COUNT(DISTINCT …) relationship queries and DISTINCT samples on in-memory rows."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def call(self, tool, arguments):
        self.calls += 1
        sql = arguments["query"]
        sample = re.match(r'SELECT DISTINCT CASE WHEN "([^"]+)" IS NOT NULL THEN .* END AS value', sql)
        if sample:
            values = sorted({str(r[sample.group(1)]) for r in self.rows})
            return _text(_md(["value"], [[v] for v in values]))
        if " UNION ALL " in sql or sql.startswith("SELECT DISTINCT '"):
            out = []
            for label, name in re.findall(r"SELECT DISTINCT '([^']+)' AS attribute, CASE WHEN \"([^\"]+)\" IS NOT NULL", sql):
                out += [[label, v] for v in sorted({str(r[name]) for r in self.rows})]
            return _text(_md(["attribute", "value"], out))
        cols, row = [], []
        for fn, name, alias in re.findall(r'(COUNT\(DISTINCT |MIN\(|MAX\()"([^"]+)"\) AS (d\d+|n\d+|x\d+|'
                                          r'distinct_values|min_value|max_value)', sql):
            vals = [r[name] for r in self.rows if r[name] is not None]
            cols.append(alias)
            row.append(len(set(vals)) if fn.startswith("COUNT") else (min(vals) if fn == "MIN(" else max(vals)))
        for expr, alias in re.findall(r"COUNT\(DISTINCT (.+?)\) AS ([ap]\d+)", sql):
            names = re.findall(r'CAST\("([^"]+)" AS VARCHAR\)', expr)
            keys = {tuple("<null>" if r[n] is None else str(r[n]) for n in names) for r in self.rows}
            cols.append(alias)
            row.append(len(keys))
        return _text(_md(cols, [row]))


class RelationshipTests(unittest.TestCase):
    def setUp(self):
        self.rows = _snapshot_rows()
        self.scope = _table_scope(self.rows)

    def test_entity_guess_and_pairs(self):
        self.assertEqual(am.guess_entity(self.scope), "customer")
        pairs = am.relationship_pairs(self.scope)
        entity = [p for p in pairs if p["kind"] == "entity"]
        self.assertEqual({p["parent"] for p in entity}, {"store", "region", "region code", "segment",
                                                         "snapshot month", "balance"})
        others = [p for p in pairs if p["kind"] == "pair"]
        self.assertIn({"child": "store", "parent": "region", "kind": "pair"}, others)
        self.assertFalse(any("balance" in (p["child"], p["parent"]) for p in others))   # measure-like doubles skipped
        self.assertEqual(len(am.relationship_pairs(self.scope, max_pairs=2)), len(entity) + 2)

    def test_queries_are_batched_and_quoted(self):
        pairs = am.relationship_pairs(self.scope)
        queries = am.relationship_queries("Store Sales", pairs, batch=4, where="\"region\" <> 'X'")
        self.assertEqual(len(queries), -(-len(pairs) // 4))
        self.assertIn("COUNT(DISTINCT COALESCE(CAST(\"customer\" AS VARCHAR), '<null>') || '|' || "
                      "COALESCE(CAST(\"store\" AS VARCHAR), '<null>')) AS p0", queries[0]["sql"])
        self.assertTrue(queries[0]["sql"].endswith("FROM \"store sales\" WHERE \"region\" <> 'X'"))

    def test_review_classifies_and_reduces(self):
        declared = [{"child": "store", "parent": "region"}, {"child": "segment", "parent": "snapshot month"},
                    {"child": "nothing", "parent": "else"}]
        out = am.review_relationships(TableRunner(self.rows), "retail", self.scope, batch=5, declared=declared)
        sug = out["suggestions"]
        self.assertEqual(out["entity"], "customer")
        self.assertEqual(set(sug["entity_level_attributes"]), {"store", "region", "region code"})
        self.assertEqual(set(sug["attributes_varying_within_entity"]), {"segment", "snapshot month", "balance"})
        self.assertIn({"child": "store", "parent": "region", "evidence": "weak"}, sug["parent_child"])
        self.assertIn(("region", "region code"), {tuple(sorted((o["a"], o["b"]))) for o in sug["same_entity_one_to_one"]})
        checks = {(c["child"], c["parent"]): c["data"] for c in out["declared"]["checks"]}
        self.assertEqual(checks[("store", "region")], "many_to_one")
        self.assertEqual(checks[("segment", "snapshot month")], "no_dependency")
        self.assertEqual(checks[("nothing", "else")], "not_tested")
        self.assertEqual([c["child"] for c in out["declared"]["contradicted"]], ["segment"])

    def test_scope_profiles_in_batches_and_falls_back_on_a_failed_batch(self):
        class Semantics(TableRunner):
            def call(self, tool, arguments):
                if tool == "get_semantics":
                    lines = ["### Attributes(Dimensions)"] + [f"- **{n}** (varchar): x" for n in self.rows[0]]
                    return _text("\n".join(lines))
                return super().call(tool, arguments)

        runner = Semantics(self.rows)
        out = am.scope_model(runner, "retail", "Store Sales", profile_batch=4, sample_max=3)
        prof = {a["name"]: a["profile"] for a in out["attributes"]}
        self.assertEqual(prof["store"]["distinct_values"], 8.0)
        self.assertEqual(prof["region"]["values"], ["North", "South", "West"])
        self.assertEqual(prof["snapshot month"]["min"], "2026-01-01")
        self.assertEqual(runner.calls, 2 + 1)              # 2 profile batches + 1 UNION ALL sample batch (4 attributes)

        class FailingBatch(Semantics):
            def call(self, tool, arguments):
                if tool == "query" and " AS d1" in arguments["query"]:
                    return _text("Query failed", error=True)
                return super().call(tool, arguments)

        runner = FailingBatch(self.rows)
        out = am.scope_model(runner, "retail", "Store Sales", profile_batch=4, sample_max=3)
        self.assertEqual({a["name"]: a["profile"]["distinct_values"] for a in out["attributes"]}["segment"], 3.0)
        self.assertEqual(runner.calls, 7 + 1)              # both batches fail (not counted), 7 single queries + 1 sample batch

    def test_classify_and_reduce_helpers(self):
        self.assertEqual(am.classify_pair(100, 10, 101, "pair")["verdict"], "many_to_one_with_exceptions")
        self.assertEqual(am.classify_pair(100, 10, 150, "pair")["verdict"], "no_dependency")
        self.assertEqual(am.classify_pair(10, 10, 10, "pair")["verdict"], "one_to_one")
        self.assertEqual(am.classify_pair(500, 5, 500, "entity")["evidence"], "strong")
        self.assertEqual(am.classify_pair(40, 5, 40, "pair")["evidence"], "moderate")
        self.assertEqual(am.classify_pair(6, 3, 8, "pair")["verdict"], "no_dependency")    # 2 of 6 is not "near"
        self.assertEqual(sorted(am._reduce([("a", "b"), ("b", "c"), ("a", "c")])), [("a", "b"), ("b", "c")])

    def test_pending_replies_are_counted(self):
        runner = am.ReplayRunner(tempfile.mkdtemp(prefix="assess-rel-"))
        self.addCleanup(shutil.rmtree, runner.folder, True)
        out = am.review_relationships(runner, "retail", self.scope, batch=100)
        self.assertEqual((out["pending_queries"], len(runner.pending)), (1, 1))


class EarlyStageSignalTests(unittest.TestCase):
    SCOPE = {"model": "Store Sales", "attributes": [
        {"name": "reporting period", "type": "bigint", "description": "Period as YYYYMM integer",
         "profile": {"distinct_values": 37, "min": "201,901", "max": "202,201"}},
        {"name": "close date", "type": "bigint", "description": "",
         "profile": {"distinct_values": 14, "min": "20200301", "max": "20211201"}},
        {"name": "status code", "type": "bigint", "description": "", "profile": {"distinct_values": 4,
                                                                                "values": ["1", "2", "3", "9"]}},
        {"name": "units", "type": "bigint", "description": "", "profile": {"distinct_values": 3}}],
        "metrics": [{"name": "interest rate", "type": "double", "description": "", "formula": "sum(t.{RATE})"},
                    {"name": "customer age", "type": "bigint", "description": "", "formula": "sum(t.{AGE})"},
                    {"name": "net sales", "type": "double", "description": "", "formula": "sum(t.{SALES})"},
                    {"name": "cumulative costs", "type": "varchar", "description": "", "formula": "max(t.{COSTS})"}]}

    def test_signals(self):
        m = am.maturity_signals(self.SCOPE)
        self.assertEqual(m["dates_stored_as_numbers"], ["reporting period", "close date"])
        self.assertEqual(m["summed_rates_scores_or_ages"], ["interest rate", "customer age"])
        self.assertEqual(m["metrics_stored_as_text"], ["cumulative costs"])

    def test_summed_ratio_names_count_stored_columns_only(self):
        """item 79: a compound ratio carries its own arithmetic and reads right; a stored "per" value summed doesn't."""
        scope = dict(self.SCOPE, metrics=[
            {"name": "margin ratio", "type": "double", "formula": "Sum({Margin}) / Sum({Sales})"},
            {"name": "lines per order", "type": "double", "formula": "sum(orders.{LINES_PER_ORDER})"},
            {"name": "avg order value", "type": "double", "formula": "Sum({Sales}) / Count(Order (ID))"}])
        self.assertEqual(am.maturity_signals(scope)["summed_rates_scores_or_ages"], ["lines per order"])

    def test_numeric_codes_and_integer_periods_get_lookups(self):
        sugg = {}
        for x in am.lookup_suggestions(self.SCOPE):
            sugg.setdefault(x["attribute"], []).append(x["kind"])
        self.assertEqual(sugg, {"status code": ["code_lookup"], "reporting period": ["time_attributes", "period_lookup"],
                                "close date": ["time_attributes"]})
        period = next(x for x in am.lookup_suggestions(self.SCOPE)
                      if x["kind"] == "time_attributes" and x["attribute"] == "reporting period")
        self.assertEqual((period["convert"], period["intervals"]),
                         ({"type": "date", "date_format": "yyyyMM"}, ["year", "quarter", "month"]))
        fallback = {x["attribute"]: x["kind"] for x in am.lookup_suggestions(self.SCOPE, time_attributes=False)}
        self.assertEqual(fallback["close date"], "date_lookup")
        self.assertEqual(am._period_parts("201,912"), ("2019", "2019-Q4", "12"))
        self.assertEqual(am._period_parts("20200301"), ("2020", "2020-Q1", "03"))


    def test_date_lookup_gives_calendar_parents_as_attributes(self):
        (sug,) = [x for x in am.lookup_suggestions(self.SCOPE, time_attributes=False) if x["kind"] == "date_lookup"]
        self.assertEqual(sug["columns"], ["close date", "close date year", "close date quarter"])
        self.assertEqual((sug["new_attributes"], sug["new_forms"]), (["close date year", "close date quarter"], []))
        self.assertIn("preferred to a derived attribute", sug["reason"])
        scope = {"model": "Store Sales", "attributes": [{**self.SCOPE["attributes"][1], "profile": {
            "distinct_values": 2, "min": "20200301", "max": "20211201", "values": ["20200301", "20211201"]}}]}
        d = tempfile.mkdtemp(prefix="assess-datelookup-")
        self.addCleanup(shutil.rmtree, d, True)
        (done,) = am.build_lookups(None, "p", scope, [sug], d)
        with open(done["csv"], encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows, [["close date", "close date year", "close date quarter"],
                                ["20200301", "2020", "2020-Q1"], ["20211201", "2021", "2021-Q4"]])
        named = {**self.SCOPE, "attributes": self.SCOPE["attributes"] + [{"name": "close date year", "type": "bigint"}]}
        self.assertNotIn("date_lookup", [x["kind"] for x in am.lookup_suggestions(named, time_attributes=False)])


def _table_reply(rows):
    head = "| " + " | ".join(rows[0]) + " |\n| " + " | ".join("---" for _ in rows[0]) + " |\n"
    return _text(head + "".join("| " + " | ".join(str(c) for c in r) + " |\n" for r in rows[1:]))


class BestAnswerAndCostTests(unittest.TestCase):
    """An expert answer per question, re-run every round; per-question connector cost."""

    def _bank(self):
        return {"model": "Store Sales", "questions": [
            {"id": "Q1", "level": 1, "sql": "SELECT region, SUM(\"sales\") AS n FROM [[MODEL]] GROUP BY 1",
             "key": ["region"], "measures": ["n"], "expected": {"source": "none"}},
            {"id": "Q2", "level": 4, "sql": "", "expected_path": "not_answerable", "expected": {"source": "none"}},
            {"id": "Q3", "level": 2, "sql": "SELECT region, SUM(\"sales\") AS n FROM [[MODEL]] WHERE x GROUP BY 1",
             "key": ["region"], "measures": ["n"],
             "expected": {"source": "inline", "rows": [{"region": "N", "n": 5}]}}]}

    def _runner(self, governed, best):
        return FakeRunner({"WHERE x": _table_reply([["region", "n"], ["N", 5]]),
                           "/* B1 */": _table_reply([["region", "n"], ["N", best]]),
                           "/* BX */": _table_reply([["region", "n"], ["N", 5]]),
                           "SUM(\"sales\")": _table_reply([["region", "n"], ["N", governed]])})

    def _set(self, bank):
        for qid, sql in (("Q1", "SELECT region, SUM(x) AS n /* B1 */ FROM [[MODEL]] GROUP BY 1"),
                         ("Q2", "SELECT 'N' AS region, 1 AS n /* BX */ FROM [[MODEL]]"),
                         ("Q3", "SELECT region, 5 AS n /* BX */ FROM [[MODEL]] GROUP BY 1")):
            self.assertTrue(am.set_best_answer(bank, qid, sql=sql, reason_kind="initial", rationale="r", round_no=1)["ok"])

    def test_model_description_size_is_tracked(self):
        bank = self._bank()
        res = am.run_bank(self._runner(4, 4), "retail", bank)
        self.assertGreater(res["semantics_cost"]["chars"], 0)
        graded = am.grade_bank(bank, res)
        self.assertEqual(graded["summary"]["cost"]["model_description"], res["semantics_cost"])

    def test_cost_is_measured_per_query(self):
        c = am.query_cost("SELECT 1", "x" * 92)
        self.assertEqual(c, {"queries": 1, "sql_chars": 8, "reply_chars": 92, "est_tokens": 25})
        self.assertEqual(am.add_costs(c, c, None)["queries"], 2)

    def test_best_answer_grades_ungraded_questions_and_is_checked_by_references(self):
        bank = self._bank()
        self._set(bank)
        res = am.run_bank(self._runner(4, 4), "retail", bank)
        self.assertIn("best_run", next(r for r in res["results"] if r["id"] == "Q2"))   # runs even with no governed SQL
        graded = am.grade_bank(bank, res)
        by = {g["id"]: g for g in graded["questions"]}
        self.assertEqual((by["Q1"]["verdict"], by["Q1"]["strength"]), ("pass", "best_answer"))
        self.assertEqual((by["Q3"]["verdict"], by["Q3"]["best_vs_reference"]), ("pass", "pass"))
        self.assertEqual(by["Q1"]["cost"]["queries"], 1)
        self.assertEqual(by["Q1"]["best_cost"]["queries"], 1)
        self.assertGreater(graded["summary"]["cost"]["answers"]["est_tokens"], 0)
        self.assertIn("1", graded["summary"]["cost"]["by_level"])
        self.assertIn("reasoning is not included", graded["summary"]["cost"]["note"])

    def test_drift_override_and_suspicious_agreement(self):
        bank = self._bank()
        self._set(bank)
        r1 = am.grade_bank(bank, am.run_bank(self._runner(3, 4), "retail", bank))     # governed 3, best 4: fail
        self.assertEqual(next(g for g in r1["questions"] if g["id"] == "Q1")["verdict"], "fail")
        r2 = am.grade_bank(bank, am.run_bank(self._runner(7, 7), "retail", bank), previous=r1)
        self.assertEqual(r2["best_answer_moved"], ["Q1"])          # same SQL, new result: data changed under it
        self.assertEqual(r2["suspicious_agreement"], ["Q1"])       # both moved and now agree
        self.assertTrue(am.set_best_answer(bank, "Q1", sql="SELECT region, 9 AS n /* B1 */ FROM [[MODEL]]",
                                           reason_kind="decision", reason="user: count REO", round_no=3)["ok"])
        r3 = am.grade_bank(bank, am.run_bank(self._runner(7, 9), "retail", bank), previous=r2)
        self.assertEqual((r3["best_answer_overridden"], r3["best_answer_moved"]), (["Q1"], []))
        self.assertEqual(len(bank["questions"][0]["best_answer"]["history"]), 1)

    def test_override_rules(self):
        bank = self._bank()
        self._set(bank)
        bad = lambda **kw: am.set_best_answer(bank, "Q1", **kw)["problems"]  # noqa: E731
        self.assertIn("has a best answer", " ".join(bad(sql="SELECT 2", reason_kind="initial", reason="")))
        self.assertIn("needs --reason", " ".join(bad(sql="SELECT 2", reason_kind="sql_error", reason="")))
        self.assertIn("independent of the question's own SQL",
                      " ".join(bad(sql=bank["questions"][0]["sql"], reason_kind="sql_error", reason="x")))
        self.assertIn("not both", " ".join(bad(sql="SELECT 2", not_answerable="x", reason_kind="sql_error", reason="x")))
        ok = am.set_best_answer(bank, "Q2", not_answerable="no loss amounts in this model", reason_kind="data_change",
                                reason="column dropped", round_no=4)
        self.assertEqual(ok["version"], 2)
        graded = am.grade_bank(bank, {"results": [{"id": "Q2", "skipped": True, "error": "no sql"}]})
        self.assertTrue(next(g for g in graded["questions"] if g["id"] == "Q2")["best_answer"].startswith("not answerable"))


class BaselineTests(unittest.TestCase):
    """Reviewed answers of ungraded questions, frozen: a later change is reported for review, never graded."""

    BANK = {"questions": [
        {"id": "Q1", "level": 2, "key": ["region"], "measures": ["n"], "expected": {"source": "none"}},
        {"id": "Q2", "level": 2, "key": ["region"], "measures": ["n"],
         "expected": {"source": "inline", "rows": [{"region": "N", "n": 5}]}},
        {"id": "Q3", "level": 3, "expected": {"source": "none"}}]}

    def _results(self, n):
        return {"results": [{"id": "Q1", "ok": True, "rows": [{"region": "N", "n": n}, {"region": "S", "n": 2}]},
                            {"id": "Q2", "ok": True, "rows": [{"region": "N", "n": 5}]},
                            {"id": "Q3", "ok": False, "error": "boom"}]}

    def test_freeze_then_grade_same_and_changed(self):
        bank = json.loads(json.dumps(self.BANK))
        out = am.freeze_baselines(bank, self._results(4), ["Q1", "Q2", "Q3", "Q9"], round_no=5, note="reviewed")
        self.assertEqual(out["frozen"], ["Q1"])
        self.assertEqual([x["id"] for x in out["skipped"]], ["Q2", "Q3"])     # graded already; no result
        self.assertEqual(out["unknown"], ["Q9"])
        self.assertEqual(bank["questions"][0]["baseline"]["round"], 5)

        same = am.grade_bank(bank, self._results(4))
        q1 = next(g for g in same["questions"] if g["id"] == "Q1")
        self.assertEqual((q1["verdict"], q1["baseline"]), ("ungraded", "same"))   # still ungraded, not a pass
        self.assertEqual(same["summary"]["by_verdict"].get("pass"), 1)            # only Q2 passes
        self.assertEqual(same["baseline_changes"], [])

        changed = am.grade_bank(bank, self._results(7))
        self.assertEqual(changed["baseline_changes"], ["Q1"])
        self.assertEqual(changed["summary"]["baseline"], {"changed": 1})

    def test_cli_freezes_into_the_bank(self):
        d = tempfile.mkdtemp(prefix="assess-baseline-")
        self.addCleanup(shutil.rmtree, d, True)
        bp, rp = os.path.join(d, "bank.json"), os.path.join(d, "results.json")
        with open(bp, "w", encoding="utf-8") as f:
            json.dump(self.BANK, f)
        with open(rp, "w", encoding="utf-8") as f:
            json.dump(self._results(4), f)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(am.main(["baseline", "--bank", bp, "--results", rp, "--ids", "Q1", "--round", "5"]), 0)
        with open(bp, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["questions"][0]["baseline"]["rows"][1], {"region": "S", "n": 2})


class SourceChangeAndLookupStepTests(unittest.TestCase):
    def test_lookup_steps_make_filtered_columns_attributes(self):
        text = am.lookup_steps({"csv": "period.csv", "key_attribute": "snapshot month",
                                "new_attributes": ["latest period flag", "year"], "new_forms": ["month name"]})
        self.assertIn("New attributes of their own (not forms), each related to 'snapshot month': latest period flag, year", text)
        self.assertIn("New forms of 'snapshot month' (shown only, never filtered on): month name", text)
        self.assertIn("EXISTING attribute 'snapshot month'", text)
        self.assertIn("attributes of their own if a metric will filter on them",
                      am.lookup_steps({"csv": "c.csv", "key_attribute": "k"}))

    def test_plan_rejects_a_filter_on_a_column_added_as_a_form(self):
        doc = {"findings": [
            _finding("F1", "lookup", actions=[{"kind": "add_lookup_table", "args": {
                "csv": "p.csv", "key_attribute": "snapshot month", "new_forms": ["Latest Period Flag"]}}]),
            _finding("F2", "missing_metric", depends_on=["F1"], actions=[{"kind": "create_conditional_metric", "args": {
                "name": "Ending Balance", "source_metric": "Balance", "attribute": "region", "elements": ["East"],
                "and": [["latest period flag", "Y"]]}}])]}
        plan = am.build_plan(doc, model_id="MID")
        self.assertTrue(any("adds as a form" in p for p in plan["problems"]))

    def test_source_changes_are_consolidated_into_one_phase_1_step(self):
        doc = {"findings": [
            _finding("F1", "source_data", actions=[{"kind": "source_change", "args": {
                "table": "sales.csv", "column": "ACTIVE FLAG", "change": "add: Y while open"}}]),
            _finding("F2", "data_type", actions=[{"kind": "source_change", "args": {
                "table": "sales.csv", "column": "STATUS", "change": "pad to 2 digits (1 -> 01)"}}]),
            _finding("F3", "metric_defect", actions=[
                {"kind": "source_change", "args": {"table": "sales.csv", "column": "COSTS", "change": "-1 to NULL"}},
                {"kind": "create_compound_metric", "args": {"name": "Net", "formula": "[A] - [B]"}}]),
            _finding("F4", "data_type", actions=[{"kind": "source_change", "args": {"column": "X"}}], status="proposed")]}
        plan = am.build_plan(doc, model_id="MID")
        self.assertEqual(plan["problems"], [])
        p1, p2, p4 = plan["phases"]
        self.assertEqual([p["phase"] for p in plan["phases"]], [1, 2, 4])
        rebuild = p1["steps"][0]
        self.assertEqual((rebuild["kind"], rebuild["finding"]), ("source_change", "F1, F2, F3"))
        self.assertEqual(sum(1 for st in p1["steps"] if st["kind"] == "source_change"), 1)
        for col in ("ACTIVE FLAG", "STATUS", "COSTS"):
            self.assertIn(col, rebuild["manual"])
        self.assertEqual(p1["findings"][:3], ["F1", "F2", "F3"])
        self.assertEqual(set(p1["unit_tests"]), {"Q-F1", "Q-F2", "Q-F3"})
        self.assertEqual([st["kind"] for st in p2["steps"]], ["note"])
        self.assertNotIn("publish", [a["command"]["argv"][2] for a in p2["after"]])     # nothing left to republish
        self.assertEqual([st["kind"] for st in p4["steps"]], ["note", "create_compound_metric"])

    def test_column_type_changes_merge_into_one_phase_2_command(self):
        doc = {"findings": [
            _finding("F1", "data_type", actions=[
                {"kind": "change_column_type", "args": {"column": "STATUS CODE", "type": "text"}},
                {"kind": "change_column_type", "args": {"column": "PERIOD", "type": "date", "date_format": "yyyyMM"}}]),
            _finding("F2", "metric_defect", actions=[
                {"kind": "change_column_type", "args": {"column": "COSTS", "type": "double"}},
                {"kind": "change_column_type", "args": {"column": "COSTS2", "type": "double"}},
                {"kind": "create_compound_metric", "args": {"name": "Net", "formula": "[A] - [B]"}}]),
            _finding("F3", "lookup", actions=[{"kind": "change_column_type", "args": {
                "column": "CODE", "type": "text", "table": "codes lookup"}}])]}
        plan = am.build_plan(doc, model_id="MID")
        self.assertEqual(plan["problems"], [])
        p2, p4 = plan["phases"]
        main, lookup = p2["steps"][:2]
        self.assertEqual(main["apply"]["argv"][2:], ["set-column-types", "--model-id", "MID", "--set", "STATUS CODE",
                                                     "text", "--set", "PERIOD", "date", "yyyyMM", "--set", "COSTS",
                                                     "double", "--set", "COSTS2", "double"])
        self.assertEqual(main["dry_run"]["argv"][-1], "--dry-run")
        self.assertEqual(main["finding"], "F1, F2")
        self.assertEqual(lookup["apply"]["argv"][-2:], ["--table", "codes lookup"])
        self.assertEqual(len(p2["steps"]), 2)                       # F1 and F3 need nothing else
        self.assertIn("publish", [a["command"]["argv"][2] for a in p2["after"]])
        self.assertEqual(set(p2["unit_tests"]), {"Q-F1", "Q-F2", "Q-F3"})
        notes = [st for st in p4["steps"] if st["kind"] == "note"]
        self.assertEqual(len(notes), 1)                              # one note per finding, not per action
        self.assertIn("phase 2", notes[0]["note"])

    def test_column_type_validation_and_type_change_hint(self):
        plan = am.build_plan({"findings": [
            _finding("F1", "data_type", actions=[{"kind": "change_column_type", "args": {"column": "D", "type": "date"}},
                                                 {"kind": "change_column_type", "args": {"column": "X", "type": "varchar"}}]),
            _finding("F2", "data_type", actions=[{"kind": "change_column_type", "args": {"column": "d", "type": "text"}}]),
            _finding("F3", "source_data", actions=[{"kind": "source_change", "args": {
                "column": "CODE", "change": "Load as VARCHAR so RA survives"}}])]}, model_id="MID")
        text = " | ".join(plan["problems"])
        self.assertIn("needs args.date_format", text)
        self.assertIn("'varchar' is not one of", text)
        self.assertIn("changed twice", text)
        self.assertIn("looks like a column type change", text)
        ok = am.build_plan({"findings": [_finding("F1", "source_data", actions=[{"kind": "source_change", "args": {
            "column": "FLAG", "change": "new column: Y while the account is open"}}])]}, model_id="MID")
        self.assertEqual(ok["problems"], [])

    def test_source_change_on_a_retyped_column_is_a_problem(self):
        plan = am.build_plan({"findings": [_finding("F1", "data_type", actions=[
            {"kind": "change_column_type", "args": {"column": "STATUS CODE", "type": "text"}},
            {"kind": "source_change", "args": {"column": "status code, REGION", "change": "pad to 2 digits"}}])]},
            model_id="MID")
        self.assertTrue(any("'status code' has a source change and a type change" in p for p in plan["problems"]))
        self.assertFalse(any("REGION" in p for p in plan["problems"]))

    def test_relationships_ship_their_hints_file(self):
        doc = {"findings": [
            _finding("F1", "relationship", actions=[{"kind": "wire_relationships", "args": {"relationships": [
                {"parent_attribute": "region", "child_attribute": "store", "relationship_table": "sales",
                 "type": "one_to_many"}]}}]),
            _finding("F2", "attribute", actions=[{"kind": "wire_relationships", "args": {"relationships": [
                {"parent_attribute": "year", "child_attribute": "month", "relationship_table": "calendar"}]}}])]}
        plan = am.build_plan(doc, model_id="MID")
        self.assertEqual(plan["problems"], [])
        (p3,) = plan["phases"]
        (step,) = p3["steps"]
        self.assertEqual(step["apply"]["argv"][2:], ["wire-relationships", "--model-id", "MID", "--hints",
                                                     "ignore/apply/model/specs/relationships.json"])
        self.assertEqual(step["dry_run"]["argv"][-1], "--dry-run")
        self.assertEqual([r["child_attribute"] for r in plan["files"]["ignore/apply/model/specs/relationships.json"]["relationships"]],
                         ["store", "month"])
        bad = am.build_plan({"findings": [_finding("F1", "relationship", actions=[{"kind": "wire_relationships",
            "args": {"relationships": [{"child_attribute": "b", "type": "many"}]}}])]}, model_id="MID")
        text = " | ".join(bad["problems"])
        self.assertIn("missing ['parent_attribute']", text)
        self.assertIn("'many' is not one of", text)
        ok = am.build_plan({"findings": [_finding("F1", "relationship", actions=[{"kind": "wire_relationships",
            "args": {"relationships": [{"parent_attribute": "a", "child_attribute": "b"}]}}])]}, model_id="MID")
        self.assertEqual(ok["problems"], [])                       # the table is optional

    def test_notes_name_their_kind_and_risks_show_once(self):
        doc = {"findings": [_finding("F5", "data_type", risks=["watch the dates"], actions=[
            {"kind": "change_column_type", "args": {"column": "D", "type": "date", "date_format": "yyyyMM"}},
            {"kind": "wire_relationships", "args": {"relationships": [{"parent_attribute": "y", "child_attribute": "d"}]}},
            {"kind": "manual", "steps": "one"}, {"kind": "manual", "steps": "two"}])]}
        plan = am.build_plan(doc, model_id="MID")
        p2 = plan["phases"][0]
        notes = [st["note"] for st in p2["steps"] if st["kind"] == "note"]
        self.assertEqual(notes, ["Relationships declared in phase 3 (wire-relationships); nothing to do here."])
        manual = [st for st in p2["steps"] if st["kind"] == "manual"]
        self.assertEqual([st["risks"] for st in manual], [["watch the dates"], []])

    def test_inline_fact_metric_spec_becomes_a_bundle_file(self):
        doc = {"findings": [_finding("F7", "metric_defect", actions=[{"kind": "patch_fact_metrics", "args": {
            "metrics": [{"name": "rate", "function": "avg"}]}}])]}
        plan = am.build_plan(doc, model_id="MID")
        (step,) = plan["phases"][0]["steps"]
        self.assertEqual(step["apply"]["argv"][-2:], ["--spec", "ignore/apply/model/specs/F7_fact_metrics.json"])
        self.assertEqual(plan["files"]["ignore/apply/model/specs/F7_fact_metrics.json"], {"metrics": [{"name": "rate", "function": "avg"}]})
        self.assertNotIn("spec", doc["findings"][0]["actions"][0]["args"])       # the input is left alone

    def test_display_column_as_attribute_is_a_warning(self):
        lk = {"kind": "add_lookup_table", "args": {"csv": "c.csv", "key_attribute": "status",
                                                    "new_attributes": ["status description", "group"]}}
        plan = am.build_plan({"findings": [_finding("F1", "lookup", actions=[lk])]}, model_id="MID")
        self.assertEqual([w for w in plan["warnings"] if "display column" in w],
                         ["F1: 'status description' looks like a display column; list it under new_forms unless a "
                          "metric will filter on it"])
        self.assertIn("Its sources are in a separate file. Don't load that one.", plan["phases"][0]["steps"][0]["manual"])

    def test_plan_cli_writes_spec_files(self):
        d = tempfile.mkdtemp(prefix="assess-plan-")
        self.addCleanup(shutil.rmtree, d, True)
        fp = os.path.join(d, "findings.json")
        with open(fp, "w", encoding="utf-8") as f:
            json.dump({"findings": [_finding("F7", "metric_defect", actions=[{"kind": "patch_fact_metrics", "args": {
                "metrics": [{"name": "rate", "function": "avg"}]}}])]}, f)
        with contextlib.redirect_stdout(io.StringIO()):
            am.main(["plan", "--findings", fp, "--model-id", "MID", "--out", os.path.join(d, "change_plan.json")])
        with open(os.path.join(d, "ignore", "apply", "model", "specs", "F7_fact_metrics.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["metrics"][0]["function"], "avg")

    def test_formula_attribute_needs_the_users_request_and_warns_dependents(self):
        fa = {"kind": "create_formula_attribute", "args": {"name": "close year", "formula": "Year([CLOSE DATE])",
                                                         "data_type": "integer"}}
        cm = {"kind": "create_conditional_metric", "args": {"name": "Closed 2021", "count_attribute": "account",
                                                            "attribute": "close year", "elements": ["2021"]}}
        plan = am.build_plan({"findings": [_finding("F1", "attribute", actions=[fa]),
                                           _finding("F2", "missing_metric", actions=[cm])]}, model_id="MID")
        self.assertTrue(any("Prefer a lookup table" in p and "requested_by_user" in p for p in plan["problems"]))
        self.assertTrue(any("built on 'close year', a derived attribute" in w for w in plan["warnings"]))
        fa["args"].update(requested_by_user=True)
        plan = am.build_plan({"findings": [_finding("F1", "attribute", actions=[fa])]}, model_id="MID")
        self.assertEqual(plan["problems"], [])
        (step,) = plan["phases"][0]["steps"]
        self.assertEqual(step["apply"]["argv"][2:], ["create-formula-attribute", "--model-id", "MID", "--name",
                                                     "close year", "--formula", "Year([CLOSE DATE])",
                                                     "--data-type", "integer"])
        fa["args"].update(formula="CaseV([CODE], '01', 'Y', 'N')")
        plan = am.build_plan({"findings": [_finding("F1", "attribute", actions=[fa])]}, model_id="MID")
        self.assertTrue(any("string literal" in w for w in plan["warnings"]))

    def test_manual_steps_given_as_a_list_read_as_one_paragraph(self):
        plan = am.build_plan({"findings": [_finding("F1", "description", actions=[
            {"kind": "manual", "steps": ["Rename the metric", "Describe it."]}])]}, model_id="MID")
        self.assertEqual(plan["phases"][0]["steps"][0]["manual"], "1. Rename the metric. 2. Describe it.")

    def test_lookup_key_gets_the_type_of_a_retyped_attribute(self):
        doc = {"findings": [
            _finding("F1", "data_type", actions=[{"kind": "change_column_type", "args": {
                "column": "close date", "type": "date", "date_format": "yyyyMM"}}]),
            _finding("F2", "lookup", actions=[{"kind": "add_lookup_table", "args": {
                "csv": "lookups/close_date_lookup.csv", "key_attribute": "close date",
                "new_attributes": ["close date year"]}}])]}
        plan = am.build_plan(doc, model_id="MID")
        kinds = [(st["kind"], st["finding"]) for st in plan["phases"][0]["steps"]]
        self.assertEqual(kinds, [("change_column_type", "F1"), ("add_lookup_table", "F2"), ("change_column_type", "F2")])
        retype = plan["phases"][0]["steps"][2]
        self.assertEqual(retype["apply"]["argv"][2:], ["set-column-types", "--model-id", "MID", "--table",
                                                       "close_date_lookup", "--set", "close date", "date", "yyyyMM"])

    def test_unconfirmed_formula_functions_are_a_warning(self):
        fa = {"kind": "create_formula_attribute", "args": {"name": "open flag", "requested_by_user": True,
                                                         "formula": "If(IsNull([CLOSE CODE]), 1, 0)"}}
        plan = am.build_plan({"findings": [_finding("F1", "attribute", actions=[fa])]}, model_id="MID")
        self.assertTrue(any("uses If, IsNull, not yet confirmed live" in w and "checks columns only" in w
                            for w in plan["warnings"]))
        fa["args"]["formula"] = "Year([CLOSE DATE])"
        plan = am.build_plan({"findings": [_finding("F1", "attribute", actions=[fa])]}, model_id="MID")
        self.assertFalse(any("not yet confirmed live" in w for w in plan["warnings"]))
        fa["args"]["formula"] = "Sign([BALANCE])"
        plan = am.build_plan({"findings": [_finding("F1", "attribute", actions=[fa])]}, model_id="MID")
        self.assertTrue(any("refused as an unknown function" in w for w in plan["warnings"]))

    def test_lookups_of_a_phase_become_one_checklist_step(self):
        lk = lambda csv, key, **kw: {"kind": "add_lookup_table", "args": {"csv": csv, "key_attribute": key, **kw}}  # noqa: E731
        doc = {"findings": [
            _finding("F1", "data_type", actions=[{"kind": "change_column_type", "args": {"column": "status", "type": "text"}}]),
            _finding("F2", "lookup", risks=["map to the existing attribute"], actions=[
                lk("lookups/status_lookup.csv", "status", new_attributes=["status group"], new_forms=["status description"]),
                lk("lookups/region_lookup.csv", "region", new_forms=["region name"])]),
            _finding("F3", "lookup", actions=[lk("lookups/close_date_lookup.csv", "close date",
                                                 new_attributes=["close date year"])])]}
        plan = am.build_plan(doc, model_id="MID")
        steps = plan["phases"][0]["steps"]
        self.assertEqual([st["kind"] for st in steps], ["change_column_type", "add_lookup_table", "change_column_type"])
        merged = steps[1]
        self.assertEqual((merged["finding"], merged["title"]), ("F2, F3", "Add 3 lookup tables"))
        status, region, _ = merged["manual"].split("\n\n")[:3]                 # one block each, its details in it
        for block, parts in ((status, ("Table 1 of 3.", "lookups/status_lookup.csv", "status -> the EXISTING attribute 'status'",
                                       "status group", "(shown only, never filtered on): status description",
                                       "the commands right after this step set the key's")),
                             (region, ("Table 2 of 3.", "lookups/region_lookup.csv", "region -> the EXISTING attribute 'region'",
                                       "region name", "the key column like 'region'"))):
            for part in parts:
                self.assertIn(part, block)
        self.assertEqual(merged["risks"], ["map to the existing attribute"])
        self.assertEqual(steps[2]["apply"]["argv"][-5:], ["--table", "status_lookup", "--set", "status", "text"])

    def test_a_finding_that_only_changes_texts_needs_no_question(self):
        # assess.md says its test is the read-back; check asked for one all the same (2026-12-28)
        texts = _finding("F1", "description", actions=[{"kind": "rename_describe", "args": {"items": [
            {"object_type": "metric", "current_name": "sales", "new_name": "sales", "description": "All sales."}]}}])
        metric = _finding("F2", "missing_metric", actions=[{"kind": "create_compound_metric", "args": {
            "name": "gross", "formula": "[A] + [B]", "join": "outer"}}])
        warned = [w for w in am.check_findings({"findings": [{**f, "tests": []} for f in (texts, metric)]})["warnings"] if "no tests" in w]
        self.assertEqual(warned, ["F2: no tests named"])

    def test_a_declined_finding_does_not_hold_back_the_approved_ones(self):
        # seen 2026-12-28: a declined finding with a malformed formula made the whole plan refuse to run
        bad = _finding("F2", "missing_metric", actions=[{"kind": "create_compound_metric", "args": {
            "name": "net", "formula": "{A} - {B}", "join": "outer"}}])
        good = _finding("F1", "missing_metric", actions=[{"kind": "create_compound_metric", "args": {
            "name": "gross", "formula": "[A] + [B]", "join": "outer"}}])
        blocked = am.build_plan({"findings": [good, bad]}, model_id="MID")
        self.assertTrue(any(p.startswith("F2:") for p in blocked["problems"]))
        plan = am.build_plan({"findings": [good, {**bad, "status": "declined"}]}, model_id="MID")
        self.assertEqual(plan["problems"], [])
        self.assertTrue(any(w.startswith("F2:") and "not planned" in w for w in plan["warnings"]))
        self.assertEqual([s["finding"] for ph in plan["phases"] for s in ph["steps"]], ["F1"])

    def test_test_steps_do_not_stop_the_script(self):
        doc = {"findings": [_finding("F4", "data_type", actions=[{"kind": "manual", "steps": [
            "Remove the latitude form from the region attribute", "Test after republish: region values '041' appear"]},
            {"kind": "manual", "steps": "1. After republish, test: codes include 'RA'. 2. Check the flag is never blank."}])]}
        plan = am.build_plan(doc, model_id="MID")
        steps = plan["phases"][0]["steps"]
        self.assertEqual([st["kind"] for st in steps], ["verify", "manual", "verify"])
        self.assertEqual(steps[1]["manual"], "1. Remove the latitude form from the region attribute.")
        self.assertTrue(steps[0]["note"].startswith("Checked when this phase is verified: Test after republish"))
        self.assertIsNone(steps[2]["manual"])

    def test_names_and_descriptions_merge_into_one_command(self):
        doc = {"findings": [
            _finding("F14", "data_type", actions=[{"kind": "rename_describe", "args": {"items": [
                {"object_type": "fact_metric", "current_name": "costs", "description": "Empty in this data."}]}}]),
            _finding("F16", "description", actions=[{"kind": "rename_describe", "args": {"items": [
                {"object_type": "attribute", "current_name": "region", "new_name": "Sales Region"}]}}])]}
        plan = am.build_plan(doc, model_id="MID")
        self.assertEqual(plan["problems"], [])
        p2, p6 = plan["phases"]
        self.assertEqual([st["kind"] for st in p2["steps"]], ["note"])
        (step,) = p6["steps"]
        self.assertEqual(step["apply"]["argv"][2:], ["rename-describe", "--model-id", "MID", "--spec",
                                                     "ignore/apply/model/specs/rename_describe.json"])
        self.assertEqual([i["current_name"] for i in plan["files"]["ignore/apply/model/specs/rename_describe.json"]["items"]],
                         ["costs", "region"])
        bad = am.build_plan({"findings": [_finding("F1", "description", actions=[{"kind": "rename_describe", "args": {
            "items": [{"object_type": "derived", "current_name": "x", "description": "y" * 251}]}}])]}, model_id="MID")
        text = " | ".join(bad["problems"])
        self.assertIn("object_type must be attribute, fact_metric, metric (a derived metric) or model", text)
        self.assertIn("is 251 characters, over 250", text)

    def test_description_length_is_checked_for_every_action(self):
        # open item 24 (17 Nov): a 254-character description passed check; the command refused it at its dry run
        long, ok = "d" * 254, "d" * 250
        findings = {"findings": [
            _finding("F1", "description", actions=[{"kind": "rename_describe", "args": {"items": [
                {"object_type": "attribute", "current_name": "region", "description": long},
                {"object_type": "attribute", "current_name": "city", "description": ok}]}}]),
            _finding("F2", "metric_defect", actions=[{"kind": "create_compound_metric", "args": {
                "name": "margin", "formula": "[a] / [b]", "join": "outer", "description": long}}]),
            _finding("F3", "metric_defect", actions=[{"kind": "create_time_shift_metric", "args": {
                "name": "s", "function": "PreviousMonth", "time_attribute": "d", "source_metric": "m",
                "description": ok}}])]}
        problems = [p for p in am.check_findings(findings)["problems"] if "characters, over" in p]
        self.assertEqual(problems, [
            "F1: rename_describe: the description of 'region' is 254 characters, over 250",
            "F2: create_compound_metric: the description of 'margin' is 254 characters, over 250"])
        plan = am.build_plan(findings, model_id="M")
        self.assertEqual([p for p in plan["problems"] if "characters, over" in p], problems)   # reported once

    def test_connector_form_names_in_rename_describe(self):
        def plan_for(items):
            return am.build_plan({"findings": [_finding("F1", "description", actions=[
                {"kind": "rename_describe", "args": {"items": items}}])]}, model_id="MID")
        ok = plan_for([{"object_type": "attribute", "current_name": "site__latitude", "description": "Site, lat, long."}])
        self.assertEqual(ok["problems"], [])
        self.assertTrue(any("connector form name" in w and "'site'" in w for w in ok["warnings"]))
        bad = plan_for([{"object_type": "attribute", "current_name": "site (code)", "new_name": "Site code"},
                        {"object_type": "attribute", "current_name": "status__code", "description": "a"},
                        {"object_type": "attribute", "current_name": "Status", "description": "b"}])
        text = " | ".join(bad["problems"])
        self.assertIn("forms can't be renamed", text)
        self.assertIn("attribute 'status' gets 2 different descriptions", text)

    def test_verified_finding_keeps_its_later_phase_actions(self):
        describe = {"kind": "rename_describe", "args": {"items": [
            {"object_type": "attribute", "current_name": "latest flag", "description": "1 = latest period."}]}}
        lookup = {"kind": "manual", "steps": "add the lookup"}
        f1 = _finding("F1", "missing_metric", status="verified", actions=[lookup, describe], applied_phases=[1, 2, 5])
        plan = am.build_plan({"findings": [f1]}, model_id="MID")
        self.assertEqual(plan["problems"], [])
        self.assertEqual([p["phase"] for p in plan["phases"]], [6])                  # only the part still to do
        self.assertEqual(plan["files"]["ignore/apply/model/specs/rename_describe.json"]["items"][0]["current_name"], "latest flag")
        self.assertEqual(plan["not_planned"], [])
        self.assertTrue(any("still planned" in w for w in plan["warnings"]))
        done = am.build_plan({"findings": [dict(f1, applied_phases=[5, 6])]}, model_id="MID")
        self.assertEqual(done["phases"], [])
        self.assertEqual(done["not_planned"], [{"id": "F1", "status": "verified"}])
        unknown = am.build_plan({"findings": [dict(f1, applied_phases=None)]}, model_id="MID")
        self.assertTrue(any("no applied_phases" in w for w in unknown["warnings"]))
        self.assertTrue(any("applied_phases must be" in p for p in
                            am.check_findings({"findings": [dict(f1, applied_phases=[9])]})["problems"]))

    def test_a_later_phase_left_over_does_not_inherit_the_applied_part(self):
        # seen 16 Nov: a type-change finding with republish: true, verified for phases 2-3 with one description
        # left, gave phase 6 a republish, its type-change risks and its tests
        describe = {"kind": "rename_describe", "args": {"items": [
            {"object_type": "attribute", "current_name": "order date", "description": "Date the order was placed."}]}}
        retype = {"kind": "change_column_type", "args": {"table": "orders", "column": "order_date", "type": "date"}}
        f1 = _finding("F1", "data_type", status="verified", republish=True, actions=[retype, describe],
                      applied_phases=[2], tests=["T-type"], risks=["Values read blank until the republish."])
        f2 = _finding("F2", "description", actions=[{"kind": "rename_describe", "args": {"items": [
            {"object_type": "attribute", "current_name": "region", "description": "Sales area."}]}}],
            tests=["T-desc"])
        plan = am.build_plan({"findings": [f1, f2]}, model_id="M")
        (ph,) = plan["phases"]
        self.assertEqual(ph["phase"], 6)
        self.assertEqual([a["what"].split(" ")[0] for a in ph["after"]], ["Re-certify"])
        self.assertEqual(ph["unit_tests"], ["T-desc"])
        self.assertFalse(any("blank until the republish" in r for st in ph["steps"] for r in st.get("risks") or []))
        # applied but not verified: its tests still run; a remaining action that needs a republish keeps it
        applied = am.build_plan({"findings": [dict(f1, status="applied"), f2]}, model_id="M")
        self.assertEqual(applied["phases"][0]["unit_tests"], ["T-desc", "T-type"])
        level = {"kind": "create_level_metric", "args": {"name": "Orders Once", "source_metric": "Orders",
                                                         "entity_attribute": "Order"}}
        f3 = _finding("F3", "metric_defect", status="verified", republish=True, actions=[retype, level],
                      applied_phases=[2])
        (ph4,) = am.build_plan({"findings": [f3]}, model_id="M")["phases"]
        self.assertEqual(ph4["phase"], 4)
        self.assertEqual(ph4["after"][0]["what"].split(" ")[0], "Republish")

    def test_source_change_needs_a_change(self):
        plan = am.build_plan({"findings": [_finding("F1", "source_data", actions=[
            {"kind": "source_change", "args": {"column": "X"}}])]}, model_id="MID")
        self.assertTrue(any("missing args.change" in p for p in plan["problems"]))


class LookupTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="assess-lookups-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.scope = {"model": "Store Sales", "attributes": [
            {"name": "status code", "type": "varchar", "description": "Account status: 01 = open, 09 = closed",
             "profile": {"distinct_values": 4, "values": ["01", "02", "03", "09"]}},
            {"name": "channel", "type": "varchar", "description": "", "profile": {"distinct_values": 3}},
            {"name": "channel description", "type": "varchar", "description": "", "profile": {"distinct_values": 3}},
            {"name": "active flag", "type": "varchar", "description": "",
             "profile": {"distinct_values": 2, "values": ["N", "Y"]}},
            {"name": "event__code", "type": "varchar", "description": "", "profile": {"distinct_values": 5}},
            {"name": "customer", "type": "varchar", "description": "", "profile": {"distinct_values": 4000}},
            {"name": "snapshot month", "type": "date", "description": "", "profile": {"distinct_values": 3}}],
            "metrics": []}

    def test_suggestions(self):
        sugg = {s["attribute"]: s for s in am.lookup_suggestions(self.scope) if s["kind"] != "time_attributes"}
        self.assertEqual(set(sugg), {"status code", "snapshot month"})
        self.assertIn("explained only in the description", sugg["status code"]["reason"])
        self.assertEqual(sugg["snapshot month"]["kind"], "period_lookup")
        self.assertEqual((sugg["status code"]["new_forms"], sugg["status code"]["new_attributes"]),
                         (["status code description"], []))                  # descriptions are display forms
        self.assertIn("latest period flag", sugg["snapshot month"]["new_attributes"])   # filtered on

        self.scope["attributes"].append({"name": "latest period flag", "type": "varchar", "description": "",
                                         "profile": {"distinct_values": 2, "values": ["N", "Y"]}})
        self.assertNotIn("snapshot month", {s["attribute"] for s in am.lookup_suggestions(self.scope)
                                            if s["kind"] != "time_attributes"})
        self.scope["attributes"].append({"name": "snapshot month (year)__id", "type": "bigint"})
        self.assertNotIn("time_attributes", [s["kind"] for s in am.lookup_suggestions(self.scope)])
        rel = {"entity": "customer", "suggestions": {"entity_level_attributes": list("abcdef")}}
        kinds = [s["kind"] for s in am.lookup_suggestions(self.scope, relationships=rel)]
        self.assertIn("entity_table", kinds)

    def test_csv_templates(self):
        rows = [{"status code": c, "snapshot month": m} for c in ("01", "02", "09") for m in
                ("2025-12-01", "2026-01-01", "2026-02-01")]
        sugg = am.lookup_suggestions(self.scope) + [{"id": "L-entity", "kind": "entity_table", "attribute": "customer",
                                                     "columns": ["customer"]}]
        runner = TableRunner(rows)
        built = {b["attribute"]: b for b in am.build_lookups(runner, "retail", self.scope, sugg, self.dir)}

        # status code reuses the scope's complete sample (4 values); only the period is queried
        self.assertEqual(runner.calls, 1)
        with open(built["status code"]["csv"], encoding="utf-8", newline="") as f:
            self.assertEqual(list(csv.reader(f)), [["status code", "status code description"],
                                                   ["01", ""], ["02", ""], ["03", ""], ["09", ""]])
        with open(built["snapshot month"]["csv"], encoding="utf-8", newline="") as f:
            period = list(csv.reader(f))
        self.assertEqual(period, [["snapshot month", "latest period flag"], ["2025-12-01", "N"], ["2026-01-01", "N"],
                                  ["2026-02-01", "Y"]])          # the calendar comes from time attributes
        self.assertIsNone(built["customer"]["csv"])
        # fallback: the calendar from the lookup CSV
        sugg = am.lookup_suggestions(self.scope, time_attributes=False)
        built = {b["attribute"]: b for b in am.build_lookups(TableRunner(rows), "retail", self.scope, sugg, self.dir)}
        with open(built["snapshot month"]["csv"], encoding="utf-8", newline="") as f:
            period = list(csv.reader(f))
        self.assertEqual(period[0], ["snapshot month", "year", "quarter", "month", "latest period flag"])
        self.assertEqual(period[-1], ["2026-02-01", "2026", "2026-Q1", "02", "Y"])

    def test_null_rendered_as_zero_is_dropped_from_numeric_code_lookups(self):
        scope = {"model": "Store Sales", "attributes": [
            {"name": "exit code", "type": "bigint", "description": "",
             "profile": {"distinct_values": 3, "min": "1", "max": "9", "values": ["0", "1", "2", "9"]}}], "metrics": []}
        sugg = am.lookup_suggestions(scope)
        built = am.build_lookups(TableRunner([{"exit code": 1}]), "retail", scope, sugg, self.dir)
        with open(built[0]["csv"], encoding="utf-8", newline="") as f:
            self.assertEqual([r[0] for r in csv.reader(f)][1:], ["1", "2", "9"])
        self.assertIn("dropped ['0']", built[0]["note"])

    def test_plan_turns_add_lookup_table_into_manual_steps(self):
        ok = am.action_commands({"kind": "add_lookup_table", "args": {"csv": "status_code_lookup.csv",
                                                                     "key_attribute": "status code",
                                                                     "new_attributes": ["status description"]}}, "MID")
        self.assertEqual(ok["problems"], [])
        self.assertIn("EXISTING attribute 'status code'", ok["manual"])
        self.assertIn("status description", ok["manual"])
        bad = am.action_commands({"kind": "add_lookup_table", "args": {}}, "MID")
        self.assertEqual(len(bad["problems"]), 2)


# ── CLI ─────────────────────────────────────────────────────────────────────────────────────

class CliTests(unittest.TestCase):
    def test_scope_run_grade_plan_end_to_end_with_private_outputs(self):
        tmp = tempfile.mkdtemp(prefix="assess-cli-")
        self.addCleanup(shutil.rmtree, tmp, True)
        bank_path = os.path.join(tmp, "bank.json")
        bank = _bank()
        bank["questions"] = bank["questions"][:2]
        with open(bank_path, "w", encoding="utf-8") as f:
            json.dump(bank, f)
        factory = lambda args: FakeRunner(_replies())  # noqa: E731
        paths = {k: os.path.join(tmp, f"{k}.json") for k in ("scope", "results", "graded", "plan")}
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(am.main(["scope", "--project", "retail", "--model", "Store Sales", "--no-profile",
                                      "--out", paths["scope"]], runner_factory=factory), 0)
            self.assertEqual(am.main(["run", "--project", "retail", "--bank", bank_path, "--out", paths["results"]],
                                     runner_factory=factory), 0)
            self.assertEqual(am.main(["grade", "--bank", bank_path, "--results", paths["results"],
                                      "--out", paths["graded"]]), 0)
            self.assertEqual(am.main(["plan", "--findings", os.path.join(EXAMPLES, "findings.example.json"),
                                      "--model-id", "MID", "--quoting", "powershell", "--out", paths["plan"]]), 0)
        with open(paths["graded"], encoding="utf-8") as f:
            graded = json.load(f)
        self.assertEqual(graded["summary"]["by_verdict"], {"pass": 1, "fail": 1})
        if os.name == "posix":
            for p in paths.values():
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)

    def test_run_refuses_an_invalid_bank(self):
        tmp = tempfile.mkdtemp(prefix="assess-cli-")
        self.addCleanup(shutil.rmtree, tmp, True)
        bank_path = os.path.join(tmp, "bank.json")
        with open(bank_path, "w", encoding="utf-8") as f:
            json.dump({"model": "M", "questions": [{"id": "Q1", "level": 9}]}, f)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = am.main(["run", "--project", "p", "--bank", bank_path, "--out", os.path.join(tmp, "r.json")],
                           runner_factory=lambda a: self.fail("runner must not be created"))
        self.assertEqual(code, 2)
        self.assertIn("level must be 1-5", out.getvalue())

    def test_sign_in_failure_is_one_line_not_a_traceback(self):
        class McpError(RuntimeError):
            pass

        def factory(args):
            raise McpError("sign-in was not completed")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = am.main(["scope", "--project", "p", "--model", "m", "--out", os.devnull], runner_factory=factory)
        self.assertEqual(code, 2)
        self.assertIn("FATAL: McpError: sign-in was not completed", err.getvalue())

    def test_check_needs_a_file_and_plan_rejects_unknown_status(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(am.main(["check"]), 2)
            self.assertEqual(am.main(["plan", "--findings", os.path.join(EXAMPLES, "findings.example.json"),
                                      "--out", os.devnull, "--status", "approved,maybe"]), 2)


if __name__ == "__main__":
    unittest.main()


class RoleTests(unittest.TestCase):
    """Numeric columns read as the wrong kind of object, from the data rather than the names alone."""

    SCOPE = {"model": "Store Sales", "attributes": [
        {"name": "store id", "type": "bigint", "profile": {"distinct_values": 5000}},
        {"name": "unit price", "type": "double", "profile": {"distinct_values": 4200, "min": "0.5", "max": "99"}},
        {"name": "region code", "type": "integer", "profile": {"distinct_values": 9}}],
        "metrics": [{"name": m, "type": t, "formula": f"sum(sales.csv.{{{m}}})"} for m, t in (
            ("number of units", "bigint"), ("status code", "integer"), ("returned flag", "integer"),
            ("opening size", "double"), ("net sales", "double"), ("level", "integer"))]}

    def _profiles(self):
        return {"number of units": {"min": "1", "max": "6", "non_blank": "900", "non_integer": "0"},
                "status code": {"min": "0", "max": "12", "non_blank": "900", "non_integer": "0"},
                "returned flag": {"min": "0", "max": "1", "non_blank": "900", "non_integer": "0"},
                "opening size": {"min": "100.5", "max": "9,500.25", "non_blank": "900", "non_integer": "850"},
                "net sales": {"min": "-50.0", "max": "4,000.75", "non_blank": "900", "non_integer": "880"},
                "level": {"min": "1", "max": "7", "non_blank": "900", "non_integer": "0"}}

    def test_classification(self):
        variation = {"entities": 100, "row_count": 900, "varying": {
            "number of units": 0, "status code": 60, "returned flag": 40, "opening size": 0, "net sales": 95, "level": 50}}
        out = {c["name"]: c for c in am.classify_roles(self.SCOPE, self._profiles(), variation, entity="store id")}
        self.assertEqual(out["status code"]["role"], "attribute")
        self.assertEqual(out["returned flag"]["role"], "both")
        self.assertEqual(out["level"]["role"], "review")
        self.assertEqual(out["opening size"]["role"], "entity_characteristic")
        self.assertEqual([a["kind"] for a in out["opening size"]["suggested_actions"]], ["create_level_metric"])
        units = out["number of units"]                                         # a small count, constant per entity
        self.assertEqual(units["role"], "both")
        self.assertEqual([a["kind"] for a in units["suggested_actions"]], ["add_column_attribute", "create_level_metric"])
        self.assertNotIn("net sales", out)                                      # a real measure
        self.assertEqual(out["unit price"]["role"], "measure")                  # continuous, only an attribute
        self.assertNotIn("store id", out)                                       # the entity key
        self.assertNotIn("region code", out)                                    # a code attribute is fine

    def test_a_count_with_fractions_is_an_average(self):
        """item 79: a per-row mean of a count (1 to 1.8 lines per order) summed adds up averages; a quantity can be
        fractional and is left alone."""
        scope = {"model": "Orders", "attributes": [], "metrics": [
            {"name": m, "type": "double", "formula": f"sum(orders.{{{m}}})"} for m in ("lines per order", "weight quantity")]}
        profiles = {"lines per order": {"min": "1", "max": "1.8", "non_blank": "900", "non_integer": "600"},
                    "weight quantity": {"min": "0.5", "max": "40.25", "non_blank": "900", "non_integer": "700"}}
        out = {c["name"]: c for c in am.classify_roles(scope, profiles, None)}
        self.assertEqual(out["lines per order"]["role"], "average")
        self.assertEqual([a["kind"] for a in out["lines per order"]["suggested_actions"]], ["patch_fact_metrics"])
        self.assertNotIn("weight quantity", out)

    def test_one_row_per_entity_skips_the_constancy_rule(self):
        variation = {"entities": 900, "row_count": 900, "varying": {"opening size": 0}}
        out = am.classify_roles(self.SCOPE, {"opening size": self._profiles()["opening size"]}, variation)
        self.assertEqual([c["name"] for c in out if c["object"] == "metric"], [])

    def test_review_roles_runs_batched_queries(self):
        prof = [["n0", "x0", "c0", "f0", "n1", "x1", "c1", "f1"], ["0", "1", "900", "0", "1", "6", "900", "0"]]
        var = [["entities", "row_count", "v0", "v1"], ["100", "900", "40", "0"]]
        scope = {"model": "Store Sales", "attributes": self.SCOPE["attributes"],
                 "metrics": self.SCOPE["metrics"][2:3] + self.SCOPE["metrics"][:1]}    # returned flag, number of units
        runner = FakeRunner({"FLOOR(": _table_reply(prof), "GROUP BY 1) t": _table_reply(var)})
        out = am.review_roles(runner, "retail", scope, entity="store id")
        self.assertEqual(out["rows_per_entity"], 9.0)
        self.assertEqual({c["name"]: c["role"] for c in out["candidates"] if c["object"] == "metric"},
                         {"returned flag": "both", "number of units": "both"})
        self.assertEqual(len([c for c in runner.calls if c[0] == "query"]), 2)

    def test_plan_turns_an_attribute_role_into_a_command(self):
        act = {"kind": "add_column_attribute", "args": {"column": "status code", "name": "Status"}}
        plan = am.build_plan({"findings": [_finding("F1", "attribute", actions=[act])]}, model_id="MID")
        self.assertEqual(plan["problems"], [])
        (ph,) = plan["phases"]
        self.assertEqual(ph["phase"], 3)
        self.assertEqual(ph["steps"][0]["apply"]["argv"][2:], ["add-column-attribute", "--model-id", "MID", "--name",
                                                                "Status", "--column", "status code"])
        bad = am.build_plan({"findings": [_finding("F1", "attribute", actions=[
            {"kind": "add_column_attribute", "args": {"column": "status code", "name": "<status code as an attribute>"}}])]},
            model_id="MID")
        self.assertTrue(any("placeholder" in p for p in bad["problems"]))

    def test_a_column_with_one_value_is_constant_not_a_flag_or_characteristic(self):
        profiles = {"unused amount": {"min": "0", "max": "0", "non_blank": "900", "non_integer": None},
                    "fixed rate": {"min": "4.5", "max": "4.5", "non_blank": "900", "non_integer": "900"},
                    "returned flag": {"min": "0", "max": "1", "non_blank": "900", "non_integer": "0"}}
        variation = {"entities": 100, "row_count": 900, "varying": {"unused amount": 0, "fixed rate": 0,
                                                                     "returned flag": 40}}
        out = {c["name"]: c for c in am.classify_roles(self.SCOPE, profiles, variation, entity="store id")}
        self.assertEqual(out["unused amount"]["role"], "constant")
        self.assertIn("every non-blank row is 0", out["unused amount"]["reason"])
        (act,) = out["unused amount"]["suggested_actions"]
        self.assertEqual(act["kind"], "rename_describe")
        self.assertEqual(act["args"]["items"][0]["object_type"], "fact_metric")
        self.assertIn("4.5 on every row", out["fixed rate"]["suggested_actions"][0]["args"]["items"][0]["description"])
        self.assertEqual(out["returned flag"]["role"], "both")                      # a real 0/1 flag is unchanged

    def test_a_measure_held_as_an_attribute_suggests_a_fact_metric(self):
        out = {c["name"]: c for c in am.classify_roles(self.SCOPE, self._profiles(), None)}
        (act,) = out["unit price"]["suggested_actions"]
        self.assertEqual((act["kind"], act["args"]["column"]), ("add_column_fact_metric", "unit price"))
        plan = am.build_plan({"findings": [_finding("F1", "metric_defect", actions=[act])]}, model_id="MID")
        self.assertTrue(any("placeholder" in p for p in plan["problems"]))           # name to fill in
        self.assertTrue(any("function must be one of" in p for p in plan["problems"]))   # and the aggregation

    def test_fact_metric_runs_in_phase_3_before_the_metrics_built_on_it(self):
        fm = {"kind": "add_column_fact_metric", "args": {"column": "promotion duration", "name": "duration days",
                                                         "function": "max", "format": "integer"}}
        lvl = {"kind": "create_level_metric", "args": {"name": "longest promotion", "source_metric": "duration days",
                                                       "entity_attribute": "promo offer"}}
        plan = am.build_plan({"findings": [_finding("F6", "metric_defect", actions=[fm, lvl], tests=["t"])]},
                             model_id="MID")
        self.assertEqual(plan["problems"], [])
        by = {ph["phase"]: ph for ph in plan["phases"]}
        self.assertEqual(sorted(by), [3, 4])
        (step,) = by[3]["steps"]
        self.assertEqual(step["kind"], "add_column_fact_metric")
        self.assertEqual(step["apply"]["argv"][2:], ["add-column-fact-metric", "--model-id", "MID", "--name",
                                                     "duration days", "--column", "promotion duration",
                                                     "--function", "max", "--format", "integer"])
        self.assertEqual(step["dry_run"]["argv"][-1], "--dry-run")
        self.assertIn("lookup table", step["risks"][0])
        self.assertTrue(by[3]["after"][0]["what"].startswith("Republish"))
        self.assertFalse(any("Studio" in a["what"] for a in by[3]["after"]))     # seen live: the REST publish is enough
        self.assertEqual(by[3]["unit_tests"], ["t"])
        self.assertEqual([s["kind"] for s in by[4]["steps"]], ["note", "create_level_metric"])
        self.assertIn("phase 3", by[4]["steps"][0]["note"])
        self.assertEqual(am.action_phase(_finding("F6", "metric_defect"), fm), 3)

    def test_no_change_findings_are_notes_and_their_phase_runs_nothing(self):
        doc = {"findings": [
            _finding("F9", "source_data", actions=[], recommendation="Ignore metrics where source data is not available."),
            _finding("F12", "table", status="modified", actions=[], recommendation="Assume data is correct as stored."),
            _finding("F3", "attribute")]}                                       # a manual step, in phase 3
        plan = am.build_plan(doc, model_id="MID")
        self.assertEqual(plan["problems"], [])
        by = {ph["phase"]: ph for ph in plan["phases"]}
        p1 = by[1]
        self.assertTrue(p1["nothing_to_apply"])
        self.assertEqual(sorted((s["kind"], s["finding"]) for s in p1["steps"]), [("note", "F12"), ("note", "F9")])
        self.assertEqual(next(s for s in p1["steps"] if s["finding"] == "F9")["note"],
                         "No model change: Ignore metrics where source data is not available.")
        self.assertEqual((p1["after"], p1["before"], p1["manual_steps"]), ([], [], 0))
        self.assertFalse(any(w.startswith("phase 1:") for w in plan["warnings"]))
        self.assertNotIn("nothing_to_apply", by[3])                          # a real step: republish, re-certify
        self.assertEqual(len(by[3]["after"]), 2)
        # no actions key at all: still a manual step from the recommendation (unchanged)
        legacy = _finding("F1", "source_data", recommendation="Reload the table.")
        del legacy["actions"]
        (ph,) = am.build_plan({"findings": [legacy]}, model_id="MID")["phases"]
        self.assertEqual(ph["steps"][0]["manual"], "Reload the table.")
        self.assertNotIn("nothing_to_apply", ph)
        # a no-change finding next to a real one: the phase still runs
        (ph,) = am.build_plan({"findings": [_finding("F9", "source_data", actions=[]),
                                            _finding("F2", "source_data")]}, model_id="MID")["phases"]
        self.assertNotIn("nothing_to_apply", ph)
        self.assertEqual(sorted(s["kind"] for s in ph["steps"]), ["manual", "note"])
        # still unanswered: it blocks its phase as before
        blocked = am.build_plan({"findings": [_finding("F9", "source_data", status="proposed", actions=[])]},
                                model_id="MID", statuses=("approved", "modified", "proposed"))
        self.assertEqual(blocked["unanswered"], {"1": ["F9"]})

    def test_a_derived_metric_on_a_new_fact_metric_must_follow_phase_3(self):
        # seen 2026-11-18: two new fact metrics and a compound on them, all in an attribute finding (phase 3)
        fm = lambda n: {"kind": "add_column_fact_metric", "args": {"name": n, "column": n, "function": "avg"}}
        comp = {"kind": "create_compound_metric", "args": {"name": "avg discount depth",
                                                           "formula": "1 - [Promo Price Amount] / [list price amount]"}}
        f8 = _finding("F8", "attribute", actions=[fm("promo price amount"), fm("list price amount"), comp])
        problems = am.check_findings({"findings": [f8]})["problems"]
        self.assertEqual(len(problems), 1)
        self.assertIn("['list price amount', 'promo price amount']", problems[0])
        self.assertIn('Set the finding\'s "phase": 4', problems[0])
        self.assertTrue(any("phase 3's republish" in p for p in am.build_plan({"findings": [f8]}, model_id="M")["problems"]))
        f8["phase"] = 4                                                  # the fix: the compound now runs in phase 4
        self.assertEqual(am.check_findings({"findings": [f8]})["problems"], [])
        by = {ph["phase"]: [s["kind"] for s in ph["steps"]] for ph in am.build_plan({"findings": [f8]}, model_id="M")["phases"]}
        self.assertEqual(by[3], ["add_column_fact_metric", "add_column_fact_metric"])
        self.assertEqual(by[4], ["note", "create_compound_metric"])
        # another finding's new fact metric counts too; a name that only contains it does not
        other = _finding("F2", "attribute", actions=[{"kind": "create_level_metric", "args": {
            "name": "max promo price amount by store", "source_metric": "sales", "entity_attribute": "store"}}])
        self.assertEqual(am.check_findings({"findings": [f8, other]})["problems"], [])
        other["actions"][0]["args"]["source_metric"] = "promo price amount"
        self.assertIn("F2:", am.check_findings({"findings": [f8, other]})["problems"][0])

    def test_fact_metric_args_are_checked(self):
        bad = {"kind": "add_column_fact_metric", "args": {"column": "price", "name": "avg price", "function": "median"}}
        plan = am.build_plan({"findings": [_finding("F1", "metric_defect", actions=[bad])]}, model_id="MID")
        self.assertTrue(any("function must be one of" in p for p in plan["problems"]))
        miss = {"kind": "add_column_fact_metric", "args": {"column": "price", "name": "avg price"}}
        self.assertTrue(any("missing args.function" in p for p in am.build_plan(
            {"findings": [_finding("F1", "metric_defect", actions=[miss])]}, model_id="MID")["problems"]))
        self.assertEqual(am.check_findings({"findings": [_finding("F1", "metric_defect", actions=[
            {"kind": "add_column_fact_metric", "args": {"column": "p", "name": "n", "function": "avg"}}])]})["problems"],
            [])


class CommandRoutingTests(unittest.TestCase):
    """Every command that takes --project queries the model, so it must go through the live path (the roles
    command once fell through to the offline path and crashed)."""

    def test_every_project_command_is_live(self):
        ap = am.build_parser()
        subs = next(a for a in ap._actions if isinstance(a, argparse._SubParsersAction))
        needs_model = {name for name, sp in subs.choices.items()
                       if any("--project" in a.option_strings for a in sp._actions)}
        # plan only names the project; check-lookup queries the model only when given one
        self.assertEqual(needs_model - {"plan", "check-lookup"}, set(am.LIVE_COMMANDS))

    def test_roles_runs_from_the_command_line_in_replay_mode(self):
        d = tempfile.mkdtemp(prefix="roles-cli-")
        self.addCleanup(shutil.rmtree, d, True)
        scope = {"model": "M", "attributes": [{"name": "store id", "type": "varchar", "profile": {"distinct_values": "1,234"}},
                                              {"name": "price", "type": "double", "profile": {"distinct_values": "error"}}],
                 "metrics": [{"name": "units", "type": "bigint", "formula": "sum(t.csv.{UNITS})"}]}
        for name, obj in (("scope.json", scope), ("rel.json", {"entity": "store id"})):
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                json.dump(obj, f)
        argv = ["--replies", os.path.join(d, "replies"), "roles", "--project", "P", "--scope",
                os.path.join(d, "scope.json"), "--relationships", os.path.join(d, "rel.json"),
                "--out", os.path.join(d, "roles.json")]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(am.main(argv), 3)                       # replies pending, no crash
        with open(os.path.join(d, "replies", "pending.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["count"], 2)               # profile + variation queries


class AnchorTests(unittest.TestCase):
    """Fact rows are counted with a fact metric: aggregates over attributes only read their lookups."""

    def test_the_fullest_raw_fact_metric_is_the_anchor(self):
        metrics = [{"name": "net sales", "type": "double", "formula": "sum(t.csv.{NET SALES})"},
                   {"name": "units", "type": "bigint", "formula": "sum(t.csv.{UNITS})"},
                   {"name": "margin pct", "type": "double", "formula": "net sales / units"}]   # not raw
        self.assertEqual(am.raw_fact_metrics(metrics), ["net sales", "units"])
        runner = FakeRunner({'COUNT("net sales")': _table_reply([["c0", "c1"], ["900", "1,000"]])})
        anchor = am.choose_anchor(runner, "retail", "Store Sales", metrics)
        self.assertEqual((anchor["metric"], anchor["non_blank"]), ("units", 1000.0))
        self.assertIsNone(am.choose_anchor(FakeRunner({}), "retail", "Store Sales", metrics[2:]))

    def test_role_queries_count_with_metrics_not_constants(self):
        prof = am.roles_profile_sql("M", ["units"])
        self.assertIn('COUNT(CASE WHEN "units" <> FLOOR("units") THEN "units" END)', prof)
        self.assertNotIn("THEN 1", prof)
        var = am.roles_variation_sql("M", "store id", ["units"], anchor="net sales")
        self.assertIn('COUNT("net sales") AS rows_', var)
        self.assertNotIn("COUNT(*) AS rows_", var)


_ONE_ROW = re.compile(r"^SELECT (?P<outer>.+?) FROM \((?P<inner>SELECT .+) ORDER BY [\d, ]+ LIMIT \d+\) t$", re.S)


def _aggregating(answer):
    """probe's one-row checks (an outer COUNT / SUM over a grouped subquery behind an ORDER BY ... LIMIT barrier),
    answered from the inner query's rows as the test answers it: the tests keep describing the data as lists."""
    def wrapped(sql):
        # an attribute-only list reads its text through a CASE (attribute_text): the same values here
        sql = re.sub(r'CASE WHEN ("[^"]+") IS NOT NULL THEN (CAST\(\1 AS VARCHAR\)) END', r"\2", sql)
        m = _ONE_ROW.match(sql)
        if not m:
            return answer(sql)
        flag = am._value_and_flag("@@").split("@@ AS VARCHAR) AS v, ")[1]   # the 1/0 flag column, worked out below
        kept = re.sub(re.escape(flag).replace("@@", r'"[^"]+"') + ", ", "", m["inner"])
        inner = kept if kept == m["inner"] else kept.replace(" GROUP BY 1, 2", " GROUP BY 1")
        inner = re.sub(r", COUNT\((\"[^\"]+\")\) AS n", r", CAST(COUNT(\1) AS VARCHAR) AS n", inner)
        table = answer(inner)
        if isinstance(table, str):   # an error reply (_ErrRunner)
            return table
        rows = [dict(zip(table[0], r)) for r in table[1:]]
        nonblank = [r for r in rows if not am._blank(r.get("v"))]
        if " AS listed" in m["outer"]:
            return [["listed"], [str(len(nonblank))]]
        n = [am._num(r.get("n")) or 0 for r in rows]
        out = {"groups": str(len(rows)), "kept": str(sum(n)),
               "with_rows": str(sum(1 for r in nonblank if (am._num(r.get("n")) or 0) > 0))}
        cols = [c for c in ("groups", "with_rows", "kept") if f" AS {c}" in m["outer"]]
        return [cols, [out[c] for c in cols]]
    return wrapped


class _SqlRunner:
    """Answers each query from a function of its SQL (the probe issues many shapes of query)."""

    def __init__(self, answer):
        self.answer, self.calls = _aggregating(answer), []

    def call(self, tool, args):
        self.calls.append((tool, args))
        return _table_reply(self.answer(args["query"]))


class ProbeTests(unittest.TestCase):
    """Defects that show in some query shapes only, reproduced from a live run: the probe compares shapes,
    reads metrics plain (as analysts write them), filters on the latest-period flag, measures what a filter
    keeps in entities, and looks for gaps."""

    SCOPE = {"model": "Store Sales", "anchor": {"metric": "net sales"},
             "attributes": [{"name": "store id", "type": "bigint", "profile": {"distinct_values": 100}},
                            {"name": "period", "type": "varchar", "profile": {"distinct_values": 3}},
                            {"name": "latest flag", "type": "varchar", "profile": {"distinct_values": 2}},
                            {"name": "region", "type": "varchar", "profile": {"distinct_values": 3}},
                            {"name": "exit type", "type": "varchar", "profile": {"distinct_values": 4}},
                            {"name": "promo flag", "type": "varchar", "profile": {"distinct_values": 3}},
                            {"name": "months open", "type": "bigint", "profile": {"distinct_values": 40}},
                            {"name": "term months", "type": "bigint", "profile": {"distinct_values": 5}}],
             "metrics": [{"name": "net sales", "type": "double", "formula": "sum(t.csv.{NET SALES})"},
                         {"name": "largest proceeds", "type": "double", "formula": "max(t.csv.{PROCEEDS})"},
                         {"name": "days overdue", "type": "double", "formula": "avg(map.csv.{MONTHS})"},
                         {"name": "weighted score", "type": "double", "formula": "score x / score w"},
                         {"name": "active count", "type": "bigint", "formula": "Count(store){~, period}",
                          "description": "Stores open."}]}

    @staticmethod
    def answer(sql):
        flt = "\"latest flag\" = 'Y'" in sql
        if sql.startswith('SELECT CAST(COUNT("net sales") AS VARCHAR) AS n FROM'):
            return [["n"], ["400" if flt else "1000"]]
        if sql.startswith("SELECT CAST(COUNT(*) AS VARCHAR) AS n FROM (SELECT"):
            return [["n"], ["100"]]                                      # every store is in the latest period
        if 'COUNT("months open")' in sql:
            return [["n"], ["40"]]
        if 'COUNT("term months")' in sql:
            return [["n"], ["1000"]]
        if sql.startswith('SELECT CAST("latest flag" AS VARCHAR) AS v, CAST(COUNT'):
            return [["v", "n"], ["N", "600"], ["Y", "400"]]
        if sql.startswith('SELECT CAST("region" AS VARCHAR) AS v, CAST(COUNT'):
            return [["v", "n"], ["a", "500"], ["b", "300"], ["c", "200"]]
        if 'CAST("region" AS VARCHAR) AS p, CAST("period" AS VARCHAR) AS t' in sql:
            return [["p", "t", "n"], ["a", "202401", "200"], ["a", "202403", "300"], ["b", "202401", "100"],
                    ["b", "202402", "300"], ["c", "202403", "100"]]          # a lacks 202402
        for attr, values in (("exit type", ["sold", "paid", "closed", "transfer"]), ("promo flag", ["Y", "N", "Unknown"]),
                             ("months open", ["1", "2"]), ("term months", ["360"])):
            q = f'CAST("{attr}" AS VARCHAR) AS v'
            if sql.startswith(f"SELECT {q} FROM"):
                return [["v"]] + [[v] for v in values]
            if f'CAST("region" AS VARCHAR) AS p, {q}' in sql:
                return [["p", "v", "n"], ["a", values[0], "1000"]]
            if sql.startswith(f"SELECT {q}, CAST(COUNT"):
                if attr == "exit type" and flt:
                    return [["v", "n"], ["sold", "250"]]                 # the latest-flag filter drops blank keys
                if attr == "promo flag":
                    return [["v", "n"], ["Y", "400" if flt else "600"], ["N", "0" if flt else "400"]]
                return [["v", "n"], [values[0], "400" if flt else "1000"]]
        cols = ["m0", "m1", "m2", "m3", "m4"]
        if sql.startswith('SELECT CAST("period" AS VARCHAR) AS g'):
            return [["g"] + cols, ["202401", "300", "653", "18", "738", ""], ["202402", "300", "653", "19", "741", ""],
                    ["202403", "400", "653", "20", "740", "42"]]
        if sql.startswith('SELECT CAST("latest flag" AS VARCHAR) AS g'):
            return [["g"] + cols, ["N", "600", "653", "19", "739", ""], ["Y", "400", "653", "20", "740", "42"]]
        if sql.startswith('SELECT CAST("region" AS VARCHAR) AS g'):
            return [["g"] + cols, ["a", "200", "653", "21", "735", "20"], ["b", "100", "653", "20", "742", "12"],
                    ["c", "100", "653", "19", "744", "10"]]
        if sql.startswith("SELECT AVG("):
            return [["m2"], ["49.5"]]
        if sql.startswith("SELECT CAST(SUM("):                              # wrapped: bypasses Max
            return [cols, ["1,000", "25,047,440.54", "49.5", "740", "42"]]
        if sql.startswith("SELECT SUM("):
            return [cols, ["400", "653", "20", "740", "42"]] if flt else [cols, ["1,000", "653", "49.5", "740", "42"]]
        raise AssertionError(sql)

    def _run(self):
        return am.probe_objects(_SqlRunner(self.answer), "retail", self.SCOPE, period="period",
                                attributes=["exit type", "promo flag", "months open", "term months"])

    def test_filter_partner_entities_and_gaps(self):
        out = self._run()
        self.assertEqual((out["filter"]["attribute"], out["filter"]["value"]), ("latest flag", "Y"))
        self.assertEqual((out["filter"]["rows"], out["filter"]["entities"], out["entities"]), (400.0, 100.0, 100.0))
        self.assertEqual(out["partner"], "region")
        self.assertEqual(out["gaps"], [{"partner": "a", "missing": ["202402"]}])

    def test_attribute_checks(self):
        attrs = {a["name"]: a for a in self._run()["attributes"]}
        self.assertTrue(any("filtered to latest flag = Y: keeps 250 of 400" in x for x in attrs["exit type"]["issues"]))
        self.assertEqual(attrs["promo flag"]["lookup_only_values"], ["Unknown"])
        self.assertTrue(any("read from its lookup" in x for x in attrs["months open"]["issues"]))
        self.assertEqual(attrs["term months"]["issues"], [])

    def test_attribute_checks_are_one_row_replies(self):
        """item 32: a replayed probe saves one-row replies; a value list is asked only when the counts say a listed
        value has no fact rows (promo flag here), and every outer aggregate sits behind the barrier."""
        runner = _SqlRunner(self.answer)
        am.probe_objects(runner, "retail", self.SCOPE, period="period",
                         attributes=["exit type", "promo flag", "months open", "term months"])
        sqls = [a["query"] for _, a in runner.calls]
        listed = {m[1] for q in sqls
                  if (m := re.match(r'SELECT CAST\("(exit type|promo flag|months open|term months)" AS VARCHAR\) AS v', q))}
        self.assertEqual(listed, {"exit type", "promo flag", "months open"})   # term months: every value has rows
        for q in sqls:
            if " FROM (SELECT " in q and "HAVING" not in q:
                self.assertRegex(q, r"ORDER BY [\d, ]+ LIMIT \d+\) t$")

    def test_a_long_value_list_is_counted_and_not_fetched(self):
        runner = _SqlRunner(self.answer)
        with unittest.mock.patch.object(am, "LISTED_VALUES_MAX", 2):
            out = am.probe_objects(runner, "retail", self.SCOPE, period="period", attributes=["promo flag"], cross_check=True)
        flag = out["attributes"][0]
        self.assertEqual(flag["lookup_only_values"], ["(1 of 3 values: too many to list)"])
        self.assertTrue(any(x.startswith("1 value(s) only in its lookup") for x in flag["issues"]))
        self.assertFalse(any(a["query"].startswith('SELECT CAST("promo flag" AS VARCHAR) AS v') for _, a in runner.calls))

    def test_cross_check_agrees_and_counts_lost_rows(self):
        out = am.probe_objects(_SqlRunner(self.answer), "retail", self.SCOPE, period="period",
                               attributes=["exit type", "promo flag", "term months"], cross_check=True)
        summary = {k: v for k, v in out["cross_check"].items() if k != "note"}
        self.assertEqual(summary, {"attributes": 3, "agree": 3, "with_lost_rows": 1, "with_lookup_only_values": 2,
                                   "sample_size": 8, "sampled": ["exit type", "promo flag", "term months"]})
        exit_type = next(a for a in out["attributes"] if a["name"] == "exit type")["cross_check"]
        self.assertEqual(exit_type["lists"]["kept"]["filtered"], 250.0)
        self.assertFalse(any("cross-check" in w for w in out["warnings"]))
        self.assertNotIn("cross_check", am.probe_objects(_SqlRunner(self.answer), "retail", self.SCOPE,
                                                         period="period", attributes=["term months"]))

    def test_cross_check_samples_flagged_attributes_first(self):
        """item 75: a sample, not every attribute: those the one-row checks flag (lost rows, lookup-only values)
        come first, in probe order; a clean one only when the sample has room. Unsampled ones ask no list."""
        runner = _SqlRunner(self.answer)
        out = am.probe_objects(runner, "retail", self.SCOPE, period="period",
                               attributes=["term months", "exit type", "promo flag"], cross_check=2)
        self.assertEqual(out["cross_check"]["sampled"], ["exit type", "promo flag"])
        self.assertNotIn("cross_check", next(a for a in out["attributes"] if a["name"] == "term months"))
        self.assertFalse(any(re.match(r'SELECT CAST\("term months" AS VARCHAR\) AS v FROM', a["query"])
                             for _, a in runner.calls))

    def test_cross_check_reports_a_disagreement(self):
        runner = _SqlRunner(self.answer)
        plain = runner.answer

        def answer(sql):   # the one-row check misses the filtered loss the lists show
            if sql.startswith("SELECT CAST(COUNT(*) AS VARCHAR) AS groups, CAST(SUM(n)") and '"exit type"' in sql \
                    and "\"latest flag\" = 'Y'" in sql:
                return [["groups", "kept"], ["1", "400"]]
            return plain(sql)
        runner.answer = answer
        out = am.probe_objects(runner, "retail", self.SCOPE, period="period", attributes=["exit type"],
                               cross_check=True)
        cc = out["attributes"][0]["cross_check"]
        self.assertFalse(cc["agree"])
        self.assertIn("rows kept filtered: one-row 400.0 vs lists 250.0", cc["differences"])
        self.assertTrue(any("cross-check" in w and "dev chat" in w for w in out["warnings"]))

    # item 73: a date filter is a DATE literal; item 71: unchecked shapes and repeated rows are said
    DATED = {"model": "Orders", "anchor": {"metric": "order count"},
             "attributes": [{"name": "order id", "type": "bigint", "profile": {"distinct_values": 1000}},
                            {"name": "month start", "type": "date", "profile": {"distinct_values": 2}},
                            {"name": "region", "type": "varchar", "profile": {"distinct_values": 3}},
                            {"name": "status", "type": "varchar", "profile": {"distinct_values": 2}},
                            {"name": "channel", "type": "varchar", "profile": {"distinct_values": 3}}],
             "metrics": [{"name": "order count", "type": "bigint", "formula": "sum(orders.{N})"}]}

    @staticmethod
    def dated_answer(sql):
        if "'2025-02-01'" in sql and "DATE '2025-02-01'" not in sql:
            return "Cannot apply operator: date = varchar(10)"
        flt = "DATE '2025-02-01'" in sql
        if sql.startswith('SELECT CAST(COUNT("order count") AS VARCHAR) AS n FROM'):
            return [["n"], ["400" if flt else "1000"]]
        if sql.startswith('SELECT CAST("month start" AS VARCHAR) AS v, CAST(COUNT'):
            return [["v", "n"], ["2025-01-01", "600"], ["2025-02-01", "400"]]
        if sql.startswith('SELECT CAST("region" AS VARCHAR) AS v, CAST(COUNT'):
            return [["v", "n"], ["a", "200" if flt else "500"], ["b", "100" if flt else "300"],
                                ["c", "100" if flt else "200"]]
        if sql.startswith('SELECT CAST("region" AS VARCHAR) AS v FROM'):
            return [["v"], ["a"], ["b"], ["c"]]
        if sql.startswith("SELECT CAST(COUNT(*) AS VARCHAR) AS n FROM (SELECT"):
            return [["n"], ["100"]]
        if 'AS p, CAST("month start" AS VARCHAR) AS t' in sql:
            return [["p", "t", "n"], ["a", "2025-01-01", "300"], ["a", "2025-02-01", "200"]]
        if '"status"' in sql and "COUNT(" in sql and "GROUP BY" in sql:   # reaches another fact only
            return "The number of intermediate rows 50111512 exceeds the maximum number of intermediate rows"
        if 'CAST("status" AS VARCHAR) AS v FROM' in sql:
            return [["v"], ["open"], ["closed"]]
        if 'CAST("channel" AS VARCHAR) AS v' in sql:
            if "COUNT(" not in sql:
                return [["v"], ["web"], ["store"], ["phone"]]
            n = "400" if flt else "1000"                                      # a cross join: each value, all rows
            if 'AS p, CAST("channel"' in sql:
                return [["p", "v", "n"]] + [[p, v, "999"] for p in "abc" for v in ("web", "store", "phone")]
            return [["v", "n"], ["web", n], ["store", n], ["phone", n]]
        if sql.startswith('SELECT CAST("month start" AS VARCHAR) AS g') or sql.startswith('SELECT CAST("region" AS VARCHAR) AS g'):
            return [["g", "m0"], ["x", "1"]]
        if sql.startswith("SELECT CAST(SUM(") or sql.startswith("SELECT SUM("):
            return [["m0"], ["1000"]]
        raise AssertionError(sql)

    def _dated(self, attributes):
        runner = _ErrRunner(self.dated_answer)
        return am.probe_objects(runner, "shop", self.DATED, period="month start", attributes=attributes), runner

    def test_a_date_filter_is_a_date_literal(self):
        out, runner = self._dated(["region"])
        self.assertEqual(out["filter"]["sent"], "DATE '2025-02-01'")
        self.assertEqual(out["filter"]["rows"], 400.0)
        self.assertNotIn("error", out["filter"])
        self.assertIn("filtered to month start = 2025-02-01", out["attributes"][0]["shapes"])
        self.assertEqual(out["attributes"][0]["issues"], [])

    def test_a_failing_filter_is_said_once_and_not_retried_per_attribute(self):
        def answer(sql):   # the filter itself fails, whatever the literal
            if "DATE '2025-02-01'" in sql:
                return "Cannot apply operator"
            return self.dated_answer(sql)
        out = am.probe_objects(_ErrRunner(answer), "shop", self.DATED, period="month start", attributes=["region"])
        self.assertIn("Cannot apply operator", out["filter"]["error"])
        self.assertTrue(any("the filtered checks of every attribute and metric were not run" in w for w in out["warnings"]))
        self.assertNotIn("filtered to month start = 2025-02-01", out["attributes"][0]["shapes"])

    def test_a_shape_that_errors_is_said_not_skipped(self):
        out, _ = self._dated(["status"])
        status = out["attributes"][0]
        self.assertIn("alone", status["not_checked"])
        self.assertTrue(any("attribute 'status': alone: not checked against 'order count'" in w
                            and "no join path" in w for w in out["warnings"]), out["warnings"])

    def test_rows_that_multiply_are_an_issue(self):
        out, _ = self._dated(["channel"])
        issues = out["attributes"][0]["issues"]
        self.assertTrue(any("alone: each of its 3 values gets all 1,000 fact rows" in i and "cross join" in i
                            for i in issues), issues)
        self.assertTrue(any("grouped with region: its groups hold 8,991 rows for 1,000" in i and "many-to-many" in i
                            for i in issues), issues)

    def test_too_many_groups_is_said_not_judged(self):
        runner = _SqlRunner(self.answer)
        plain = runner.answer

        def answer(sql):
            if sql.startswith("SELECT CAST(COUNT(*) AS VARCHAR) AS groups") and '"exit type"' in sql:
                return [["groups", "with_rows", "kept"], [str(am.PROBE_GROUP_LIMIT), "4", "10"]]
            return plain(sql)
        runner.answer = answer
        out = am.probe_objects(runner, "retail", self.SCOPE, period="period", attributes=["exit type"])
        issues = out["attributes"][0]["issues"]
        self.assertTrue(any("too many to check" in i for i in issues), issues)
        self.assertFalse(any("alone: keeps" in i for i in issues), issues)

    def test_metric_checks(self):
        mets = {m["name"]: m for m in self._run()["metrics"]}
        self.assertEqual(mets["net sales"]["issues"], [])
        largest = " | ".join(mets["largest proceeds"]["issues"])
        self.assertIn("wrapping changes its value: SUM gives 653.0, CAST(SUM(...)) gives 25047440.54", largest)
        self.assertIn("same value (653.00) in every group of 'region' when filtered to latest flag = Y", largest)
        self.assertNotIn("ignores a filter", largest)                    # the filter keeps every store
        self.assertTrue(any("reads table 'map.csv'" in x for x in mets["days overdue"]["issues"]))
        self.assertEqual(mets["weighted score"]["issues"], [])            # entity-level value, all entities kept: fine
        self.assertTrue(any("one period only" in x for x in mets["active count"]["issues"]))

    def test_wrapping_an_average_is_a_note_and_an_empty_column_is_not_a_bypass(self):
        scope = dict(self.SCOPE, metrics=[{"name": "net sales", "type": "double", "formula": "sum(t.csv.{NET SALES})"},
                                          {"name": "avg rate", "type": "double", "formula": "avg(t.csv.{RATE})"},
                                          {"name": "empty cost", "type": "double", "formula": "sum(t.csv.{COST})"}])

        def answer(sql):
            if sql.startswith("SELECT CAST(SUM("):
                return [["m0", "m1", "m2"], ["1000", "4,800", "0"]]
            if sql.startswith("SELECT SUM("):
                return [["m0", "m1", "m2"], ["1000", "4.8", ""]]
            if sql.startswith("SELECT AVG("):
                return [["m1"], ["4.82"]]
            if sql.startswith('SELECT CAST("') and "AS g" in sql:
                return [["g", "m0", "m1", "m2"]]
            return self.answer(sql)
        out = am.probe_objects(_SqlRunner(answer), "retail", scope, period="period", attributes=[])
        mets = {m["name"]: m for m in out["metrics"]}
        self.assertEqual(mets["avg rate"]["issues"], [])
        self.assertTrue(any("Expected for an average" in x for x in mets["avg rate"]["notes"]))
        self.assertEqual(mets["empty cost"]["issues"], [])

    def test_truncated_average(self):
        scope = dict(self.SCOPE, metrics=[{"name": "net sales", "type": "double", "formula": "sum(t.csv.{NET SALES})"},
                                          {"name": "avg score", "type": "bigint", "formula": "avg(t.csv.{SCORE})"}])

        def answer(sql):
            if sql.startswith("SELECT CAST(SUM("):
                return [["m0", "m1"], ["1000", "746"]]
            if sql.startswith("SELECT SUM("):
                return [["m0", "m1"], ["1000", "746"]]
            if sql.startswith("SELECT AVG("):
                return [["m1"], ["746.868"]]
            if sql.startswith('SELECT CAST("') and "AS g" in sql:
                return [["g", "m0", "m1"]]
            return self.answer(sql)
        out = am.probe_objects(_SqlRunner(answer), "retail", scope, period="period", attributes=[])
        issues = {m["name"]: m["issues"] for m in out["metrics"]}
        self.assertTrue(any("truncated (746 for 746.868)" in x and "(bigint)" in x for x in issues["avg score"]))
        self.assertEqual(issues["net sales"], [])

    def test_an_average_that_moves_a_little_with_the_filter_does_not_ignore_it(self):
        # seen 2026-11-18: an average metric at 0.672 unfiltered vs 0.669 filtered was called "same value"
        scope = dict(self.SCOPE, metrics=[{"name": "net sales", "type": "double", "formula": "sum(t.csv.{NET SALES})"},
                                          {"name": "avg rate", "type": "double", "formula": "avg(t.csv.{RATE})"}])

        def run(filtered_rate):
            def answer(sql):
                flt = "\"latest flag\" = 'Y'" in sql
                if sql.startswith("SELECT CAST(COUNT(*) AS VARCHAR) AS n FROM (SELECT"):
                    return [["n"], ["40" if flt else "100"]]                # the filter keeps 40% of stores
                if sql.startswith("SELECT SUM(") or sql.startswith("SELECT CAST(SUM("):
                    return [["m0", "m1"], ["400", filtered_rate] if flt else ["1000", "0.672"]]
                if sql.startswith("SELECT AVG("):
                    return [["m1"], [filtered_rate if flt else "0.672"]]
                if sql.startswith('SELECT CAST("latest flag" AS VARCHAR) AS g, SUM('):
                    return [["g", "m0", "m1"], ["N", "600", "0.70"], ["Y", "400", filtered_rate]]
                if sql.startswith('SELECT CAST("') and "AS g" in sql and "SUM(" in sql:
                    return [["g", "m0", "m1"]]
                return self.answer(sql)
            out = am.probe_objects(_SqlRunner(answer), "retail", scope, period="period", attributes=[])
            return " | ".join({m["name"]: m for m in out["metrics"]}["avg rate"]["issues"])
        self.assertNotIn("ignores a filter", run("0.669"))
        self.assertIn("ignores a filter that keeps 40%", run("0.672"))       # the identical value: still caught

    def test_a_metric_whose_plain_sum_fails_is_isolated_and_reported(self):
        # seen 2026-11-18: a compound with a constant failed SELECT SUM(...) with no GROUP BY (MOSAIC_INTERNAL "Invalid
        # node...") while grouped, CAST(SUM) and AVG worked; it took the other metrics of its query down with it
        scope = dict(self.SCOPE, metrics=[{"name": "net sales", "type": "double", "formula": "sum(t.csv.{NET SALES})"},
                                          {"name": "margin points", "type": "double", "formula": "(100 * {a}) / {b}"},
                                          {"name": "units", "type": "double", "formula": "sum(t.csv.{UNITS})"}])
        err = 'MOSAIC_INTERNAL: Invalid node. Output column dependencies ([sum::[double]]) not in source plan output ([])'

        def answer(sql):
            if sql.startswith("SELECT SUM(") and '"margin points"' in sql and "GROUP BY" not in sql:
                return err
            if sql.startswith("SELECT SUM("):
                cols = re.findall(r"AS (m\d+)", sql)
                return [cols, ["1000"] * len(cols)]
            if sql.startswith("SELECT CAST(SUM("):
                cols = re.findall(r"AS (m\d+)", sql)
                return [cols, ["1000"] * len(cols)]
            if sql.startswith("SELECT AVG("):
                return [["m0"], ["4.5"]]
            if sql.startswith('SELECT CAST("') and "AS g" in sql:
                cols = re.findall(r"AS (m\d+)", sql)
                return [["g"] + cols]
            return self.answer(sql)
        out = am.probe_objects(_ErrRunner(answer), "retail", scope, period="period", attributes=[])
        mets = {m["name"]: m for m in out["metrics"]}
        self.assertNotIn("error", mets["net sales"])                       # no longer taken down by its neighbour
        self.assertNotIn("error", mets["units"])
        pts = mets["margin points"]
        self.assertTrue(pts["error"])
        self.assertIn("Invalid node", pts["error_text"])
        self.assertEqual(pts["works"], ["CAST(SUM(...))", "grouped by 'period'", "AVG(...)"])
        self.assertTrue(any(w.startswith("metric 'margin points': a plain SUM(...) with no GROUP BY fails")
                            and "These work: CAST(SUM(...)), grouped by 'period', AVG(...)" in w for w in out["warnings"]))

    def test_a_constant_times_a_blank_operand_reading_0_is_a_warning(self):
        # seen 2026-11-18 (a verify round): a points metric = 100 * {Margin PCT} read 0 for groups where
        # 'margin pct' is blank; the probe listed only the rewritten metric, so its operand is read for the check
        scope = dict(self.SCOPE, metrics=[{"name": "net sales", "type": "double", "formula": "sum(t.csv.{NET SALES})"},
                                          {"name": "margin pct", "type": "double", "formula": "{A} / ZeroToNull({B})"},
                                          {"name": "margin points", "type": "double", "formula": "100 * {Margin PCT}"}])
        grouped = {"margin pct": [["2024", "0.5"], ["2025", ""]], "margin points": [["2024", "50"], ["2025", "0"]],
                   "net sales": [["2024", "10"], ["2025", "12"]]}

        def answer(sql):
            names = re.findall(r'SUM\("([^"]+)"\) AS (m\d+)', sql)
            if sql.startswith('SELECT CAST("period" AS VARCHAR) AS g'):
                rows = [[g] + [dict(grouped[n])[g] for n, _ in names] for g in ("2024", "2025")]
                return [["g"] + [m for _, m in names]] + rows
            if sql.startswith("SELECT SUM(") or sql.startswith("SELECT CAST(SUM("):
                cols = re.findall(r"AS (m\d+)", sql)
                return [cols, ["50"] * len(cols)]
            if sql.startswith('SELECT CAST("') and "AS g" in sql:
                return [["g"] + re.findall(r"AS (m\d+)", sql)]
            return self.answer(sql)
        runner = _SqlRunner(answer)
        out = am.probe_objects(runner, "retail", scope, period="period", attributes=[], metrics=["margin points"])
        item = out["metrics"][0]
        self.assertEqual(item["groups"]["period"], [["2024", 50.0], ["2025", 0.0]])
        self.assertTrue(any(x.startswith("reads 0 in 1 group(s) of 'period' where 'margin pct' is blank (2025)")
                            for x in item["issues"]))
        self.assertTrue(any('SUM("margin pct")' in c[1]["query"] and "GROUP BY" in c[1]["query"] for c in runner.calls))
        # against the previous round's probe: blank became 0
        prev = {"metrics": [{"name": "margin points", "groups": {"period": [["2024", 50.0], ["2025", None]]}}]}
        out = am.probe_objects(_SqlRunner(answer), "retail", scope, period="period", attributes=[],
                               metrics=["margin points"], previous=prev)
        self.assertTrue(any("blank and 0 changed places since the previous probe (by 'period' 2025: blank -> 0)" in w
                            for w in out["warnings"]))
        self.assertEqual(am.blank_zero_changes({"period": [["a", None], ["b", 1.0]]},
                                               {"period": [["a", 0.0], ["b", None], ["c", None]]}),
                         {"period": ["a: 0 -> blank"]})

    def test_metric_only_phases_reuse_profiles_and_join_paths(self):
        # seen 2026-11-18: ~120 identical queries re-run after a phase that rewrote one derived metric
        def f(fid, phase, *actions):
            return {"id": fid, "phase": phase, "actions": list(actions)}
        doc = {"findings": [f("F1", 4, {"kind": "create_compound_metric", "args": {"name": "x"}}),
                            f("F2", 6, {"kind": "rename_describe", "args": {"items": [{"current_name": "a",
                                                                                       "description": "d"}]}}),
                            f("F3", 3, {"kind": "add_column_attribute", "args": {"name": "y"}}),
                            f("F4", 6, {"kind": "rename_describe", "args": {"items": [{"current_name": "a",
                                                                                       "new_name": "b"}]}})]}
        self.assertEqual(am.structural_actions(doc, [4]), [])
        self.assertEqual(am.structural_actions(dict(findings=doc["findings"][:2]), [4, 6]), [])
        self.assertEqual(am.structural_actions(doc, [3, 4, 6]), ["F3: add_column_attribute", "F4: rename_describe"])
        self.assertIsNone(am.structural_actions(doc, []))
        new = {"attributes": [{"name": "region", "type": "varchar"}, {"name": "units", "type": "double"}]}
        old = {"attributes": [{"name": "region", "type": "varchar", "profile": {"distinct_values": 3}},
                              {"name": "units", "type": "bigint", "profile": {"distinct_values": 9}}]}
        self.assertEqual(am.reuse_profiles(new, old), 1)                      # a changed type is profiled again
        self.assertNotIn("profile", new["attributes"][1])

        with tempfile.TemporaryDirectory() as d:
            def put(name, obj):
                path = os.path.join(d, name)
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump(obj, fh)
                return path
            scope = put("scope.json", {"model": "Store Sales", "attributes": [{"name": "region", "type": "varchar"}],
                                       "metrics": []})
            prev = put("prev.json", {"version": 2, "attributes": {"region": {"units": {"verdict": "ok"}}},
                                     "findings": [], "unjoined": [], "filter_problems": {}})
            findings = put("findings.json", doc)
            out = os.path.join(d, "jp.json")
            with contextlib.redirect_stdout(io.StringIO()):
                code = am.main(["join-paths", "--project", "retail", "--scope", scope, "--previous", prev,
                                "--findings", findings, "--phases", "4", "--round", "4", "--out", out])
            self.assertEqual(code, 0)
            with open(out, encoding="utf-8") as fh:
                carried = json.load(fh)
            self.assertEqual(carried["attributes"], {"region": {"units": {"verdict": "ok"}}})
            self.assertIn("changed only derived metrics", carried["carried"]["reason"])
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = am.main(["join-paths", "--project", "retail", "--scope", scope, "--previous", prev,
                                "--findings", findings, "--phases", "4,6", "--round", "4", "--out", out])
            self.assertNotEqual(code, 0)                                   # F4 renames: re-run (no tenant here)

    def test_needs_an_anchor(self):
        with self.assertRaises(SystemExit):
            am.probe_objects(_SqlRunner(self.answer), "retail", dict(self.SCOPE, anchor=None))

    def test_changed_objects(self):
        old = {"attributes": [{"name": "region", "type": "varchar"}],
               "metrics": [{"name": "net sales", "type": "double", "formula": "sum(x)"}]}
        new = {"attributes": [{"name": "region", "type": "varchar"}, {"name": "region group", "type": "varchar"}],
               "metrics": [{"name": "net sales", "type": "double", "formula": "max(x)"},
                           {"name": "units", "type": "bigint", "formula": "sum(u)"}]}
        findings = {"findings": [_finding("F1", "description", actions=[
            {"kind": "rename_describe", "args": {"items": []}}]), _finding("F2", "attribute", actions=[
            {"kind": "add_column_attribute", "args": {"name": "region", "column": "x"}}])]}
        out = am.changed_objects(old, new, findings, [3])
        self.assertEqual(out["attributes"], ["region group", "region"])          # new, then named by a phase-3 action
        self.assertEqual(out["metrics"], ["net sales", "units"])                 # formula changed, new


class QuestionSqlTests(unittest.TestCase):
    def test_rewrite_keeps_history_and_tracks_answerability(self):
        bank = {"questions": [{"id": "Q1", "sql": "", "expected_path": "not_answerable",
                               "best_answer": {"sql": "SELECT 2"}}]}
        bad = am.set_question_sql(bank, "Q1", sql="SELECT 2", reason_kind="new_object", reason="x")
        self.assertIn("can't be its best answer", " ".join(bad["problems"]))
        self.assertFalse(am.set_question_sql(bank, "Q1", sql="SELECT 1", reason_kind="new_object", reason="")["ok"])
        ok = am.set_question_sql(bank, "Q1", sql="SELECT 1", reason_kind="new_object", reason="metric M added",
                                 round_no=2)
        self.assertEqual((ok["ok"], ok["expected_path"]), (True, "governed_metric"))
        self.assertEqual(bank["questions"][0]["sql_history"][0]["expected_path"], "not_answerable")
        previous = {"questions": [{"id": "Q1", "verdict": "ungraded", "no_sql": True, "expected_path": "not_answerable"}]}
        graded = am.grade_bank(bank, {"results": [{"id": "Q1", "ok": True, "rows": [["1"]], "columns": ["x"]}]},
                               previous=previous)
        self.assertEqual(graded["answerability"]["newly_runnable"], ["Q1"])
        self.assertEqual(graded["answerability"]["simpler_path"],
                         [{"id": "Q1", "before": "not_answerable", "after": "governed_metric"}])

    def test_definition_is_a_reason_kind(self):
        bank = {"questions": [{"id": "Q1", "sql": "SELECT 1", "best_answer": {"sql": "SELECT 3"}}]}
        out = am.set_best_answer(bank, "Q1", sql="SELECT 4", reason_kind="definition", reason="balance-weighted")
        self.assertTrue(out["ok"])


class TimeAttributePlanTests(unittest.TestCase):
    def test_type_change_then_time_attributes_in_phase_3(self):
        f = _finding("F1", "data_type", actions=[
            {"kind": "change_column_type", "args": {"column": "reporting period", "type": "date",
                                                    "date_format": "yyyyMM"}},
            {"kind": "add_time_attributes", "args": {"attribute": "reporting period",
                                                     "intervals": ["year", "quarter", "month"]}}])
        plan = am.build_plan({"findings": [f]}, model_id="MID")
        self.assertEqual(plan["problems"], [])
        steps = {p["phase"]: [s["kind"] for s in p["steps"] if s["kind"] != "note"] for p in plan["phases"]}
        self.assertEqual(steps[2], ["change_column_type"])
        self.assertIn("add_time_attributes", steps[3])
        self.assertEqual(plan["files"]["ignore/apply/model/specs/time_attributes.json"],
                         {"items": [{"attribute": "reporting period", "intervals": ["year", "quarter", "month"]}]})
        bad = am.build_plan({"findings": [_finding("F1", "data_type", actions=[
            {"kind": "add_time_attributes", "args": {"attribute": "x", "intervals": ["fortnight"]}}])]}, model_id="MID")
        self.assertTrue(any("unknown" in p for p in bad["problems"]))


class ExistingTableTests(unittest.TestCase):
    """Lookups on a model that already has mapping tables: extend them, keyed on the most detailed code."""

    SCOPE = {"model": "Store Sales", "anchor": {"metric": "net sales"}, "attributes": [
        {"name": "store id", "type": "bigint", "profile": {"distinct_values": 100}},
        {"name": "status code", "type": "varchar", "profile": {"distinct_values": 12, "values": ["00", "01", "02", "XX"]}},
        {"name": "status bucket", "type": "varchar", "profile": {"distinct_values": 4, "values": ["0", "1", "2", "9"]}},
        {"name": "late flag", "type": "varchar", "profile": {"distinct_values": 2, "values": ["Y", "N"]}},
        {"name": "risk level", "type": "varchar", "profile": {"distinct_values": 2, "values": ["High", "Low"]}},
        {"name": "exit type", "type": "varchar", "profile": {"distinct_values": 3,
                                                             "values": ["Prepaid", "REO sale", "Note sale"]}},
        {"name": "channel code", "type": "varchar", "profile": {"distinct_values": 3, "values": ["R", "B", "C"]}}],
        "metrics": []}
    REL = {"suggestions": {"parent_child": [{"child": "status code", "parent": "status bucket"},
                                            {"child": "status code", "parent": "late flag"}]}}
    PROBES = {"attributes": [{"name": "status bucket", "lookup_only_values": ["9"]},
                             {"name": "status code", "lookup_only_values": ["XX"]}]}

    def test_readable_values_need_no_lookup(self):
        self.assertTrue(am.looks_like_codes(["00", "01", "XX"]))
        self.assertFalse(am.looks_like_codes(["PREPAID", "REO_SALE"]))      # upper-case words read as they are
        self.assertFalse(am.looks_like_codes(["19DNA1", "19HQA2"]))          # identifiers analysts already use
        self.assertTrue(am.looks_like_codes(["RA", "XX", "01", "P"]))
        self.assertFalse(am.looks_like_codes(["High", "Low"]))
        self.assertFalse(am.looks_like_codes(["Prepaid", "REO sale"]))
        self.assertTrue(am.looks_like_codes(["Alpha", "Beta"], "Alpha = first lien, Beta = second lien"))
        kinds = {s["attribute"]: s["kind"] for s in am.lookup_suggestions(self.SCOPE, time_attributes=False)}
        self.assertNotIn("risk level", kinds)
        self.assertNotIn("exit type", kinds)
        self.assertEqual(kinds["channel code"], "code_lookup")

    def test_inferred_table_is_extended_once_keyed_on_the_most_detailed_code(self):
        tables = am.existing_lookup_tables(self.SCOPE, relationships=self.REL, probes=self.PROBES)
        (t,) = tables.values()
        self.assertEqual((t["key"], sorted(t["determined"]), t["source"]), ("status code", ["late flag", "status bucket"],
                                                                            "inferred"))
        sugg = am.lookup_suggestions(self.SCOPE, relationships=self.REL, probes=self.PROBES, time_attributes=False)
        ext = [s for s in sugg if s["kind"] == "extend_lookup"]
        self.assertEqual(len(ext), 1)
        self.assertEqual(ext[0]["keep_columns"], ["status code", "late flag", "status bucket"])
        self.assertEqual(ext[0]["new_forms"], ["status code description", "status bucket description"])
        self.assertIn("export the model", ext[0]["reason"])
        self.assertEqual(ext[0]["headers"], "connector names")
        self.assertNotIn("status bucket", [s["attribute"] for s in sugg if s["kind"] == "code_lookup"])

    def test_model_export_names_the_table(self):
        export = {"model": [{"tables": [{"information": {"name": "facts.csv"}},
                                        {"information": {"name": "status_map.csv"},
                                         "physicalTable": {"columns": [{"columnName": "STATUS"}, {"columnName": "BUCKET"}]}}],
                             "factMetrics": [{"expressions": [{"tables": [{"name": "facts.csv"}]}]}],
                             "attributes": [{"information": {"name": "Store ID"}, "attributeLookupTable": {"name": "facts.csv"}},
                                            {"information": {"name": "Status Code"}, "attributeLookupTable": {"name": "status_map.csv"}},
                                            {"information": {"name": "Status Bucket"}, "attributeLookupTable": {"name": "status_map.csv"}}]}]}
        tables = am.existing_lookup_tables(self.SCOPE, relationships=self.REL, export=export)
        self.assertEqual(list(tables), ["status_map.csv"])
        self.assertEqual((tables["status_map.csv"]["key"], tables["status_map.csv"]["columns"]),
                         ("status code", ["STATUS", "BUCKET"]))

    def test_template_from_the_table_and_blank_keys(self):
        d = tempfile.mkdtemp(prefix="extend-")
        self.addCleanup(shutil.rmtree, d, True)
        sugg = [s for s in am.lookup_suggestions(self.SCOPE, relationships=self.REL, probes=self.PROBES,
                                                 time_attributes=False) if s["kind"] == "extend_lookup"]

        def answer(sql):
            if "IS NULL OR CAST" in sql:
                return [["n"], ["136,699"]]
            if "GROUP BY 1, 2, 3" in sql:
                self.assertNotIn("ELSE", sql)   # a CASE with an ELSE lists one table's rows only (test_assess_model_batch_174_195)
                return [["c0", "c1", "c2"], ["01", "N", "1"], ["00", "N", "0"], ["XX", "", "9"]]
            raise AssertionError(sql)
        (built,) = am.build_lookups(_SqlRunner(answer), "retail", self.SCOPE, sugg, d)
        with open(built["csv"], encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0], ["status code", "late flag", "status bucket", "status code description",
                                   "status bucket description"])
        self.assertEqual(rows[1], ["00", "N", "0", "", ""])
        self.assertEqual(rows[3], ["XX", "", "9", "", ""])
        self.assertEqual(built["blank_key_fact_rows"], 136699.0)
        self.assertIn("kept them", built["blank_key_note"])                  # no probe evidence of loss: a note

    EXPORT = {"model": [{"tables": [
        {"information": {"name": "facts.csv"}},
        {"information": {"name": "status_map.csv"}, "physicalTable": {"columns": [
            {"columnName": "STATUS"}, {"columnName": "BUCKET SORT"}, {"columnName": "BUCKET"},
            {"columnName": "MONTHS LATE"}, {"columnName": "UNUSED"}]}}],
        "factMetrics": [{"expressions": [{"tables": [{"name": "facts.csv"}]}]}],
        "attributes": [
            {"information": {"name": "Store ID"}, "attributeLookupTable": {"name": "facts.csv"}},
            {"information": {"name": "Status Code"}, "attributeLookupTable": {"name": "status_map.csv"},
             "keyForm": {"id": "K"}, "forms": [{"id": "K", "name": "ID", "category": "ID",
                                                "expressions": [{"expression": {"text": "[STATUS]"}}]}]},
            {"information": {"name": "Status Bucket"}, "attributeLookupTable": {"name": "status_map.csv"},
             "keyForm": {"id": "K"}, "forms": [
                 {"id": "K", "name": "ID", "category": "ID", "expressions": [{"expression": {"text": "[BUCKET SORT]"}}]},
                 {"id": "L", "name": "Status Bucket", "category": "Bucket Sort Order None",
                  "expressions": [{"expression": {"text": "[BUCKET]"}}]},
                 {"id": "D", "name": "DESC", "category": "DESC", "expressions": [{"expression": {"text": "[BUCKET]"}}]}]},
            {"information": {"name": "Late Flag"}, "attributeLookupTable": {"name": "status_map.csv"},
             "keyForm": {"id": "K"}, "forms": [{"id": "K", "name": "ID", "category": "ID",
                                                "expressions": [{"expression": {"text": "[MONTHS LATE]"}}]}]}]}]}

    def test_with_the_export_headers_are_the_tables_and_every_column_is_kept(self):
        scope = dict(self.SCOPE, attributes=self.SCOPE["attributes"] + [{"name": "status bucket__desc", "type": "varchar"}])
        sugg = am.lookup_suggestions(scope, relationships=self.REL, export=self.EXPORT, time_attributes=False)
        (ext,) = [s for s in sugg if s["kind"] == "extend_lookup"]
        self.assertEqual(ext["keep_columns"], ["STATUS", "BUCKET SORT", "BUCKET", "MONTHS LATE", "UNUSED"])
        self.assertEqual(ext["new_forms"], ["status code description"])        # the bucket already has a label
        self.assertEqual(ext["read_as"]["BUCKET"], "status bucket__desc")
        self.assertEqual(ext["headers"], "table columns")
        hidden = [s for s in sugg if s["kind"] == "hidden_form"]
        self.assertEqual([(h["attribute"], h["form"], h["query_as"]) for h in hidden],
                         [("status bucket", "Status Bucket", "status bucket (status bucket)")])

        def answer(sql):
            if "IS NULL OR CAST" in sql:
                return [["n"], ["0"]]
            return [["c0", "c1", "c2", "c3"], ["01", "1", "30-59 days", "1"], ["RA", "5", "180+ days", ""]]
        d = tempfile.mkdtemp(prefix="extend-x-")
        self.addCleanup(shutil.rmtree, d, True)
        built = next(b for b in am.build_lookups(_SqlRunner(answer), "retail", scope, [ext], d))
        with open(built["csv"], encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0], ["STATUS", "BUCKET SORT", "BUCKET", "MONTHS LATE", "UNUSED",
                                   "status code description"])
        self.assertEqual(rows[2], ["RA", "5", "180+ days", "", "", ""])   # a blank stays blank, not 0
        self.assertEqual(built["unreadable_columns"], ["UNUSED"])

    def test_rows_lost_through_a_described_attribute_still_reported(self):
        probes = {"attributes": [{"name": "late flag", "issues": [
            "filtered to latest flag = Y: keeps 341,684 of 478,383 fact rows (136,699 lost: ...)"]}]}
        sugg = am.lookup_suggestions(self.SCOPE, probes=probes, time_attributes=False)
        (b,) = [s for s in sugg if s["kind"] == "blank_key"]
        self.assertEqual(b["attribute"], "late flag")

        def answer(sql):
            return [["n"], ["9,771,371"]]
        d = tempfile.mkdtemp(prefix="blank-")
        self.addCleanup(shutil.rmtree, d, True)
        (built,) = am.build_lookups(_SqlRunner(answer), "retail", self.SCOPE, [b], d)
        self.assertIn("probe saw rows lost", built["blank_key_warning"])

    def test_plan_refuses_a_replacement_that_drops_a_column(self):
        def plan(cols):
            return am.build_plan({"findings": [_finding("F1", "lookup", actions=[
                {"kind": "add_lookup_table", "args": {"csv": "lookups/status_code_lookup.csv", "key_attribute": "status code",
                                                      "extends_table": "status_map.csv",
                                                      "keep_columns": ["status code", "late flag"], "columns": cols,
                                                      "new_forms": ["status code description"]}}])]}, model_id="MID")
        self.assertTrue(any("drops ['late flag']" in p for p in plan(["status code", "status code description"])["problems"]))
        ok = plan(["status code", "late flag", "status code description"])
        self.assertEqual(ok["problems"], [])
        self.assertIn("Replace the table 'status_map.csv'", json.dumps(ok))


class RelationshipErrorTests(unittest.TestCase):
    def test_a_failed_query_does_not_crash_the_summary(self):
        class R:
            def call(self, tool, args):
                return {"content": [{"type": "text", "text": "Query failed: per-job memory limit"}], "isError": True}
        scope = {"model": "S", "attributes": [{"name": "store id", "type": "bigint", "profile": {"distinct_values": 100}},
                                              {"name": "region", "type": "varchar", "profile": {"distinct_values": 3}},
                                              {"name": "city", "type": "varchar", "profile": {"distinct_values": 10}}],
                 "metrics": []}
        out = am.review_relationships(R(), "p", scope, entity="store id")
        self.assertEqual(out["failed_queries"], ["Query failed: per-job memory limit"])


class FormListingTests(unittest.TestCase):
    """The connector can list an attribute only through its forms ('<attribute> (id)'): the export's forms
    are still matched, so hidden forms and the columns they read are found."""

    def test_attribute_listed_only_as_its_id_form(self):
        T = ExistingTableTests
        scope = dict(T.SCOPE, attributes=[a for a in T.SCOPE["attributes"] if a["name"] != "status bucket"]
                     + [{"name": "status bucket (id)", "type": "varchar"}])
        forms = am.export_forms(scope, T.EXPORT)
        self.assertIn("status bucket", forms)
        key = next(f for f in forms["status bucket"]["forms"] if f["key"])
        self.assertEqual((key["visible"], key["query_as"]), (True, "status bucket (id)"))
        hidden = am.hidden_forms(scope, T.EXPORT)
        self.assertEqual(sorted(h["form"] for h in hidden), ["DESC", "Status Bucket"])
        tables = am.existing_lookup_tables(scope, relationships=T.REL, export=T.EXPORT)
        self.assertEqual(tables["status_map.csv"]["read_as"]["BUCKET SORT"], "status bucket (id)")
        self.assertEqual(tables["status_map.csv"]["read_as"]["BUCKET"], "status bucket (status bucket)")

    def test_blank_keys_counted_on_the_tables_key_and_time_attributes_name_every_table(self):
        T = ExistingTableTests
        probes = {"attributes": [{"name": "late flag", "issues": ["filtered to x = Y: keeps 10 of 20 fact rows (10 lost)"]}]}
        sugg = am.lookup_suggestions(T.SCOPE, relationships=T.REL, probes=probes, export=T.EXPORT, time_attributes=False)
        (b,) = [x for x in sugg if x["kind"] == "blank_key"]
        self.assertEqual(b["count_on"], "status code")                        # the column that joins the fact
        export = {"model": [{"tables": [], "attributes": [
            {"information": {"name": "Reporting Period"}, "attributeLookupTable": {"name": "facts.csv"},
             "keyForm": {"id": "K"}, "forms": [{"id": "K", "name": "ID", "expressions": [
                 {"expression": {"text": "[PERIOD]"}, "tables": [{"name": "facts.csv"}]},
                 {"expression": {"text": "[Calendar Month]"}, "tables": [{"name": "Month_Map.csv"}]}]}]}]}]}
        scope = {"model": "M", "attributes": [{"name": "reporting period", "type": "bigint", "description": "YYYYMM",
                                               "profile": {"distinct_values": 30, "values": ["201901", "202201"]}}]}
        (t,) = [x for x in am.lookup_suggestions(scope, export=export) if x["kind"] == "time_attributes"]
        self.assertEqual(t["tables"], ["facts.csv", "Month_Map.csv"])
        self.assertIn("each of these tables", t["shared_table_note"])

    # an attribute the connector lists only as "<attribute>__code" still keys its table, and a hidden key form
    # is reported
    MAP_EXPORT = {"model": [{"tables": [
        {"information": {"name": "facts.csv"}},
        {"information": {"name": "exit_map.csv"}, "physicalTable": {"columns": [
            {"columnName": "ZB CODE"}, {"columnName": "EXIT"}, {"columnName": "CREDIT EVENT"}]}}],
        "factMetrics": [{"expressions": [{"tables": [{"name": "facts.csv"}]}]}],
        "attributes": [
            {"information": {"name": "Exit Code"}, "attributeLookupTable": {"name": "exit_map.csv"},
             "keyForm": {"id": "K"}, "forms": [{"id": "K", "name": "code", "category": "ID", "expressions": [
                 {"expression": {"text": "[ZB CODE]"}, "tables": [{"name": "exit_map.csv"}, {"name": "facts.csv"}]}]}]},
            {"information": {"name": "Exit Type"}, "attributeLookupTable": {"name": "exit_map.csv"},
             "keyForm": {"id": "K"}, "forms": [{"id": "K", "name": "ID", "category": "ID", "expressions": [
                 {"expression": {"text": "[EXIT]"}, "tables": [{"name": "exit_map.csv"}]}]}]},
            {"information": {"name": "Credit Event"}, "attributeLookupTable": {"name": "exit_map.csv"},
             "keyForm": {"id": "K"}, "forms": [{"id": "K", "name": "ID", "category": "ID", "expressions": [
                 {"expression": {"text": "[CREDIT EVENT]"}, "tables": [{"name": "exit_map.csv"}]}]}]},
            {"information": {"name": "Channel"}, "attributeLookupTable": {"name": "facts.csv"},
             "keyForm": {"id": "K"}, "forms": [
                 {"id": "K", "name": "ID", "category": "ID", "expressions": [{"expression": {"text": "[CH]"}}]},
                 {"id": "D", "name": "description", "category": "DESC",
                  "expressions": [{"expression": {"text": "[CH DESC]"}}]}]}]}]}
    MAP_SCOPE = {"model": "M", "anchor": {"metric": "balance"}, "attributes": [
        {"name": "exit code__code", "type": "varchar", "profile": {"distinct_values": 9}},
        {"name": "exit type", "type": "varchar", "profile": {"distinct_values": 12}},
        {"name": "credit event", "type": "varchar", "profile": {"distinct_values": 2}},
        {"name": "channel__description", "type": "varchar", "profile": {"distinct_values": 3}}]}

    def test_table_keyed_on_an_attribute_listed_only_through_a_form(self):
        tables = am.existing_lookup_tables(self.MAP_SCOPE, export=self.MAP_EXPORT)
        g = tables["exit_map.csv"]
        self.assertEqual(sorted(g["attributes"]), ["credit event", "exit code", "exit type"])
        self.assertEqual(g["key"], "exit code")          # it joins the fact, though exit type has more values
        self.assertEqual(g["connector_names"]["exit code"], "exit code__code")
        probes = {"attributes": [{"name": n, "issues": ["filtered to x = Y: keeps 10 of 20 fact rows (10 lost)"]}
                                 for n in ("exit type", "credit event")]}
        sugg = am.lookup_suggestions(self.MAP_SCOPE, probes=probes, export=self.MAP_EXPORT, time_attributes=False)
        self.assertEqual({b["attribute"]: b["count_on"] for b in sugg if b["kind"] == "blank_key"},
                         {"exit type": "exit code__code", "credit event": "exit code__code"})

    def test_hidden_key_form_is_reported(self):
        hidden = am.hidden_forms(self.MAP_SCOPE, self.MAP_EXPORT)
        self.assertIn(("channel", "ID", True, "channel (id)"),
                      [(h["attribute"], h["form"], h["key"], h["query_as"]) for h in hidden])
        sugg = am.lookup_suggestions(self.MAP_SCOPE, export=self.MAP_EXPORT, time_attributes=False)
        (h,) = [s for s in sugg if s["kind"] == "hidden_form" and s["attribute"] == "channel"]
        self.assertIn("key form", h["reason"])
        self.assertIn("filter or group on the codes", h["reason"])

    def test_tables_found_through_the_tables_forms_read(self):
        def attr(name, lookup, forms):
            out = {"information": {"name": name}, "keyForm": {"id": forms[0][0]},
                   "forms": [{"id": i, "name": fn, "category": cat,
                              "expressions": [{"expression": {"text": f"[{c}]"}, "tables": [{"name": t}]} for c, t in ex]}
                             for i, fn, cat, ex in forms]}
            if lookup:
                out["attributeLookupTable"] = {"name": lookup}
            return out
        export = {"model": [{"tables": [
            {"information": {"name": "facts.csv"}},
            {"information": {"name": "seller_lookup.csv"}, "physicalTable": {"columns": [
                {"columnName": "SELLER"}, {"columnName": "SELLER GROUP"}]}},
            {"information": {"name": "Month_Map.csv"}, "physicalTable": {"columns": [
                {"columnName": "Calendar Month"}, {"columnName": "Activity Month"}]}},
            {"information": {"name": "ptype_lookup.csv"}, "physicalTable": {"columns": [
                {"columnName": "PT"}, {"columnName": "PT DESC"}]}}],
            "factMetrics": [{"expressions": [{"tables": [{"name": "facts.csv"}]}]}],
            "attributes": [
                attr("Seller Name", "facts.csv", [("K", "ID", "ID", [("SELLER", "seller_lookup.csv"),
                                                                     ("SELLER", "facts.csv")])]),
                attr("Seller Group", "seller_lookup.csv", [("K", "ID", "ID", [("SELLER GROUP", "seller_lookup.csv")])]),
                attr("Reporting Period", "facts.csv", [("K", "ID", "ID", [("PERIOD", "facts.csv"),
                                                                          ("Calendar Month", "Month_Map.csv")])]),
                attr("Activity Month", "Month_Map.csv", [("K", "ID", "ID", [("Activity Month", "Month_Map.csv")])]),
                attr("Property Type", None, [("K", "ID", "ID", [("PT", "ptype_lookup.csv"), ("PT", "facts.csv")]),
                                             ("D", "DESC", "DESC", [("PT DESC", "ptype_lookup.csv")])])]}]}
        scope = {"model": "M", "attributes": [
            {"name": "seller name", "type": "varchar", "profile": {"distinct_values": 40}},
            {"name": "seller group", "type": "varchar", "profile": {"distinct_values": 300}},
            {"name": "reporting period", "type": "bigint", "profile": {"distinct_values": 30}},
            {"name": "activity month", "type": "varchar", "profile": {"distinct_values": 400}},
            {"name": "property type", "type": "varchar", "profile": {"distinct_values": 5}},
            {"name": "property type__desc", "type": "varchar", "profile": {"distinct_values": 5}}]}
        tables = am.existing_lookup_tables(scope, export=export)
        self.assertEqual({t: g["key"] for t, g in tables.items()},
                         {"seller_lookup.csv": "seller name", "Month_Map.csv": "reporting period",
                          "ptype_lookup.csv": "property type"})   # the join, though the other attribute has more values
        self.assertEqual(tables["Month_Map.csv"]["read_as"]["Calendar Month"], "reporting period")
        self.assertNotIn("PERIOD", tables["Month_Map.csv"]["read_as"])      # that column is the fact's
        self.assertEqual(tables["ptype_lookup.csv"]["read_as"]["PT DESC"], "property type__desc")
        self.assertEqual(tables["seller_lookup.csv"]["declared"], ["seller group"])

    def test_hidden_form_suggestion_flags_a_key_form(self):
        sugg = am.lookup_suggestions(self.MAP_SCOPE, export=self.MAP_EXPORT, time_attributes=False)
        self.assertEqual({(s["attribute"], s["form"]): s["key_form"] for s in sugg if s["kind"] == "hidden_form"}
                         [("channel", "ID")], True)

    def test_no_blank_rows_on_an_exported_key_points_elsewhere(self):
        sug = {"kind": "blank_key", "attribute": "exit type", "count_on": "exit code__code",
               "count_on_source": "model export", "rows_lost": ["keeps 10 of 20"]}
        d = tempfile.mkdtemp(prefix="blank-")
        self.addCleanup(shutil.rmtree, d, True)

        def answer(sql):
            self.assertIn('"exit code__code" IS NULL', sql)
            return [["n"], ["0"]]
        (out,) = am.build_lookups(_SqlRunner(answer), "P", self.MAP_SCOPE, [sug], d)
        self.assertIn("a key value with no row in the table", out["blank_key_note"])
        self.assertNotIn("with a model export", out["blank_key_note"])


class LookupFormatTests(unittest.TestCase):
    """Templates are written in the table's own load format (the export's import settings), sources stay out of
    the load file, and check-lookup confirms a filled file is load-ready."""

    EXPORT = {"model": [{
        "tables": [{"information": {"name": "facts.csv"}},
                   {"information": {"name": "status_map.csv"}, "physicalTable": {"columns": [
                       {"columnName": "STATUS"}, {"columnName": "BUCKET"}]}}],
        "factMetrics": [{"expressions": [{"tables": [{"name": "facts.csv"}]}]}],
        "attributes": [
            {"information": {"name": "Status Code"}, "attributeLookupTable": {"name": "status_map.csv"},
             "keyForm": {"id": "K"}, "forms": [{"id": "K", "name": "ID", "category": "ID", "expressions": [
                 {"expression": {"text": "[STATUS]"}, "tables": [{"name": "status_map.csv"}, {"name": "facts.csv"}]}]}]},
            {"information": {"name": "Status Bucket"}, "attributeLookupTable": {"name": "status_map.csv"},
             "keyForm": {"id": "K"}, "forms": [{"id": "K", "name": "ID", "category": "ID", "expressions": [
                 {"expression": {"text": "[BUCKET]"}, "tables": [{"name": "status_map.csv"}]}]}]}],
        "pipeline": {"rootTable": {"children": [
            {"name": "status_map", "importSource": {"dataOptions": {"separator": ";", "quote": "", "header": True,
                                                                     "encoding": "UTF-8"}}},
            {"name": "facts", "importSource": {"dataOptions": {"separator": ",", "quote": "", "header": "true",
                                                                "encoding": "UTF-8"}}}]}}}]}
    SCOPE = {"model": "Store Sales", "anchor": {"metric": "net sales"}, "attributes": [
        {"name": "status code", "type": "varchar", "profile": {"distinct_values": 3, "values": ["00", "01", "XX"]}},
        {"name": "status bucket", "type": "varchar", "profile": {"distinct_values": 2, "values": ["0", "1"]}}],
        "metrics": []}

    def _build(self, rows):
        d = tempfile.mkdtemp(prefix="fmt-")
        self.addCleanup(shutil.rmtree, d, True)
        sugg = [s for s in am.lookup_suggestions(self.SCOPE, export=self.EXPORT, time_attributes=False)
                if s["kind"] == "extend_lookup"]

        def answer(sql):
            if "IS NULL OR CAST" in sql:
                return [["n"], ["0"]]
            return [["c0", "c1"]] + rows
        (built,) = am.build_lookups(_SqlRunner(answer), "P", self.SCOPE, sugg, d, export=self.EXPORT)
        return built, d

    def test_load_formats_from_the_export(self):
        f = am.load_formats(self.EXPORT)
        self.assertEqual((f["status_map"]["separator"], f["status_map"]["quote"], f["status_map"]["header"]),
                         (";", "", True))
        self.assertTrue(f["facts"]["header"])                                  # "true" read as true
        (x,) = [s for s in am.lookup_suggestions(self.SCOPE, export=self.EXPORT, time_attributes=False)
                if s["kind"] == "extend_lookup"]
        self.assertEqual(x["load_format"]["separator"], ";")
        self.assertNotIn("source", x["columns"])
        self.assertEqual(x["key_column"], "STATUS")

    def test_template_in_the_tables_format_with_a_sources_file(self):
        built, _ = self._build([["00", "0"], ["01", "1"], ["XX", ""]])
        with open(built["csv"], encoding="utf-8", newline="") as f:
            text = f.read()
        self.assertEqual(text.splitlines()[0], "STATUS;BUCKET;status code description")
        self.assertIn("XX;;", text)                                         # a blank stays blank
        self.assertNotIn('"', text)                                          # nothing quoted
        with open(built["sources_csv"], encoding="utf-8", newline="") as f:
            self.assertEqual(next(csv.reader(f)), ["STATUS", "status code description source"])
        self.assertEqual(built["template"]["fixed_columns"], ["STATUS", "BUCKET"])
        self.assertNotIn("format_problems", built)

    def test_a_value_holding_the_separator_is_reported_not_quoted(self):
        built, _ = self._build([["00", "0;1"], ["01", "1"]])
        self.assertTrue(any("separator" in p for p in built["format_problems"]))

    def _filled(self, built, d, lines):
        path = os.path.join(d, "filled.csv")
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("\n".join(lines) + "\n")
        return path

    def test_check_passes_a_load_ready_file(self):
        built, d = self._build([["00", "0"], ["01", "1"], ["XX", ""]])
        path = self._filled(built, d, ["STATUS;BUCKET;status code description",
                                       "00;0;Current", "01;1;30 to 59 days late", "XX;;Unknown"])
        res = am.check_lookup_csv(built, path)
        self.assertTrue(res["ok"], res["problems"])
        self.assertEqual(res["descriptions_filled"], 3)
        self.assertIn("sources file names no source", " ".join(res["warnings"]))

    def test_check_catches_shifted_columns_sources_and_changed_rows(self):
        built, d = self._build([["00", "0"], ["01", "1"], ["XX", ""]])
        path = self._filled(built, d, ["STATUS;BUCKET;status code description;source",
                                       "00;0;Current; per glossary;glossary", "01;2;Late \"30\";glossary",
                                       "XX;0;Unknown;glossary"])
        res = am.check_lookup_csv(built, path)
        text = " | ".join(res["problems"])
        self.assertFalse(res["ok"])
        self.assertIn("sources go in the sources file", text)
        self.assertIn("don't split into 3 fields", text)
        self.assertIn("double quote", text)
        self.assertIn("change the table's existing columns", text)
        self.assertIn("blank value(s) filled", text)

    def test_check_against_the_reloaded_table(self):
        built, d = self._build([["00", "0"], ["01", "1"]])
        path = self._filled(built, d, ["STATUS;BUCKET;status code description", "00;0;Current", "01;1;Late"])
        ok = am.check_lookup_csv(built, path, live_rows=[["00", "0"], ["01", "1"]])
        self.assertTrue(ok["ok"], ok["problems"])
        bad = am.check_lookup_csv(built, path, live_rows=[["00", "0"], ["01", ""]])
        self.assertIn("doesn't match the file", " ".join(bad["problems"]))

    def test_check_lookup_command_records_the_result(self):
        built, d = self._build([["00", "0"]])
        lk = os.path.join(d, "lookups.json")
        with open(lk, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "model": "Store Sales", "lookups": [built]}, f)
        path = self._filled(built, d, ["STATUS;BUCKET;status code description", "00;0;Current, on time"])
        with contextlib.redirect_stdout(io.StringIO()):
            code = am.main(["check-lookup", "--lookups", lk, "--id", built["id"], "--csv", path, "--record"])
        self.assertEqual(code, 0)            # a comma is fine in a table that splits on ';'
        with open(lk, encoding="utf-8") as f:
            self.assertTrue(json.load(f)["lookups"][0]["check"]["ok"])

    def test_new_tables_use_the_models_usual_format(self):
        fmt = am._model_load_format(self.EXPORT)
        self.assertEqual(fmt["quote"], "")
        self.assertTrue(am._model_load_format(None)["assumed"])


class LookupPlanCheckTests(unittest.TestCase):
    def test_source_column_and_failed_check_are_plan_problems(self):
        d = tempfile.mkdtemp(prefix="plan-src-")
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "t.csv")
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("CODE;LABEL;source\n01;x;y\n")
        fmt = {"separator": ";", "quote": "", "header": True, "encoding": "UTF-8"}
        out = am.action_commands({"kind": "add_lookup_table", "args": {
            "csv": path, "key_attribute": "code", "load_format": fmt,
            "check": {"ok": False, "problems": ["line 3 has 4 fields"]}}}, "MID")
        text = " | ".join(out["problems"])
        self.assertIn("source column", text)
        self.assertIn("check-lookup failed", text)
        self.assertIn("separator ';', no quote character", out["manual"])


class ReferenceChangeTests(unittest.TestCase):
    """Names saved SQL uses that the model no longer has, and their rewrite."""

    OLD = {"model": "M", "attributes": [{"name": "status code"}, {"name": "region"}, {"name": "channel__id"},
                                        {"name": "channel__desc"}, {"name": "open date"}, {"name": "promo"}],
           "metrics": [{"name": "net sales"}, {"name": "units"}]}
    NEW = {"model": "M", "attributes": [{"name": "status code__id"}, {"name": "status code__desc"},
                                        {"name": "region"}, {"name": "channel"},
                                        {"name": "open date (month)__id"}, {"name": "promo__a"}, {"name": "promo__b"}],
           "metrics": [{"name": "net sales"}, {"name": "unit count"}]}

    def test_replacements(self):
        ch = {c["name"]: c for c in am.reference_changes(self.OLD, self.NEW)}
        self.assertEqual(ch["status code"]["replacement"], "status code__id")      # a form was added
        self.assertEqual(ch["channel__id"]["replacement"], "channel")               # forms dropped
        self.assertIsNone(ch["open date"]["replacement"])                           # time intervals don't count
        self.assertEqual(ch["promo"]["candidates"], ["promo__a", "promo__b"])       # ambiguous
        self.assertIsNone(ch["promo"]["replacement"])
        self.assertIsNone(ch["units"]["replacement"])
        self.assertNotIn("region", ch)

    def test_renamed_object_found_by_id(self):
        old_x = {"model": [{"factMetrics": [{"information": {"objectId": "M1", "name": "Units"}}]}]}
        new_x = {"model": [{"factMetrics": [{"information": {"objectId": "M1", "name": "Unit Count"}}]}]}
        ch = {c["name"]: c for c in am.reference_changes(self.OLD, self.NEW, export=new_x, old_export=old_x)}
        self.assertEqual(ch["units"]["replacement"], "unit count")

    def test_replace_identifier_leaves_literals_and_counts_bare_mentions(self):
        sql, done, left = am.replace_identifier(
            """SELECT "Status Code", COUNT("net sales") FROM t WHERE x = '"status code"' AND status_x = 1""",
            "status code", "status code__id")
        self.assertIn('"status code__id"', sql)
        self.assertIn("'\"status code\"'", sql)          # inside a literal: untouched
        self.assertEqual((done, left), (1, 0))
        _, _, left = am.replace_identifier("SELECT promo, units FROM t", "units", "unit count")
        self.assertEqual(left, 1)

    def test_rewrite_saved_sql_with_history_and_findings(self):
        bank = {"model": "M", "questions": [
            {"id": "Q1", "sql": 'SELECT "status code", COUNT("net sales") AS n FROM [[MODEL]] GROUP BY 1',
             "best_answer": {"sql": 'SELECT "status code", SUM(CASE WHEN "net sales" IS NULL THEN 0 ELSE 1 END) '
                                    'FROM [[MODEL]] GROUP BY 1', "reason_kind": "initial"},
             "expected": {"source": "same_model_sql", "sql": 'SELECT "status code" FROM [[MODEL]]'}},
            {"id": "Q2", "sql": 'SELECT "promo", SUM("units") FROM [[MODEL]] GROUP BY 1'}]}
        changes = am.reference_changes(self.OLD, self.NEW)
        res = am.apply_reference_changes(bank, changes, round_no=3, apply=True)
        q1, q2 = bank["questions"]
        self.assertIn('"status code__id"', q1["sql"])
        self.assertEqual(q1["sql_history"][-1]["reason_kind"], "model_change")
        self.assertEqual(q1["best_answer"]["reason_kind"], "model_change")
        self.assertIn('"status code__id"', q1["best_answer"]["sql"])
        self.assertIn('"status code__id"', q1["expected"]["sql"])
        self.assertEqual(q2["sql"], 'SELECT "promo", SUM("units") FROM [[MODEL]] GROUP BY 1')   # unresolved: kept
        self.assertEqual({u["name"] for u in res["unresolved"]}, {"promo", "units"})
        fs = am.reference_findings(changes, res, 3)
        self.assertEqual({f["id"] for f in fs}, {"N-promo", "N-units"})
        self.assertTrue(all(f["needs_answer"] and f["status"] == "proposed" and f["introduced_in_round"] == 3
                            for f in fs))

    def test_references_command(self):
        d = tempfile.mkdtemp(prefix="refs-")
        self.addCleanup(shutil.rmtree, d, True)
        paths = {}
        for name, obj in (("old", self.OLD), ("new", self.NEW), ("bank", {"model": "M", "questions": [
                {"id": "Q1", "sql": 'SELECT "status code" FROM [[MODEL]]'}]})):
            paths[name] = os.path.join(d, name + ".json")
            with open(paths[name], "w", encoding="utf-8") as f:
                json.dump(obj, f)
        out = os.path.join(d, "references.json")
        with contextlib.redirect_stdout(io.StringIO()):
            am.main(["references", "--old-scope", paths["old"], "--scope", paths["new"], "--bank", paths["bank"],
                     "--apply", "--round", "2", "--out", out])
        with open(paths["bank"], encoding="utf-8") as f:
            self.assertIn("status code__id", json.load(f)["questions"][0]["sql"])

    def test_approved_renames_are_replacements_without_an_export(self):
        # seen 2026-11-18: two approved F004 renames were reported "no replacement found" and raised N- findings
        old = {"model": "M", "attributes": [], "metrics": [{"name": "planned units"}, {"name": "sales"}]}
        new = {"model": "M", "attributes": [], "metrics": [{"name": "planned units shipped"}, {"name": "sales"}]}
        findings = {"findings": [
            {"id": "F004", "status": "approved", "applied_phases": [6], "actions": [{"kind": "rename_describe", "args": {
                "items": [{"object_type": "fact_metric", "current_name": "planned units",
                           "new_name": "planned units shipped"}]}}]},
            {"id": "F009", "status": "declined", "actions": [{"kind": "rename_describe", "args": {
                "items": [{"object_type": "fact_metric", "current_name": "sales", "new_name": "gross sales"}]}}]}]}
        renames = am.approved_renames(findings)
        self.assertEqual(renames, {"planned units": ("planned units shipped", "F004")})   # declined: no
        (c,) = am.reference_changes(old, new, renames=renames)
        self.assertEqual((c["replacement"], c["how"]), ("planned units shipped",
                                                        "an approved rename (F004, findings.json)"))
        bank = {"model": "M", "questions": [{"id": "Q3", "question": "q", "level": 1,
                                             "sql": 'SELECT SUM("planned units") FROM {{MODEL}}'}]}
        usage = am.apply_reference_changes(bank, [c], round_no=2, apply=True)
        self.assertEqual(usage["unresolved"], [])
        self.assertIn('"planned units shipped"', bank["questions"][0]["sql"])
        self.assertEqual(am.reference_findings([c], usage, 2), [])                 # no N- finding to answer
        (bare,) = am.reference_changes(old, new)
        self.assertIsNone(bare["replacement"])                                       # without findings: as before


class _ErrRunner(_SqlRunner):
    def call(self, tool, args):
        self.calls.append((tool, args))
        rows = self.answer(args["query"])
        if isinstance(rows, str):
            return _text(rows, error=True)
        return _table_reply(rows)


class JoinPathTests(unittest.TestCase):
    SCOPE = {"model": "Store Sales", "anchor": {"metric": "net sales", "counts": {"net sales": 100}},
             "attributes": [{"name": "region", "type": "varchar", "profile": {"distinct_values": 3}},
                            {"name": "store", "type": "varchar", "profile": {"distinct_values": 40}},
                            {"name": "flag", "type": "varchar", "profile": {"distinct_values": 2}},
                            {"name": "one", "type": "varchar", "profile": {"distinct_values": 1}},
                            {"name": "status__id", "type": "varchar"}, {"name": "status__desc", "type": "varchar"},
                            {"name": "open date", "type": "date"},
                            {"name": "open date (month)__id", "type": "bigint"}],
             "metrics": [{"name": "net sales", "type": "double", "formula": "sum(t.csv.{NET SALES})"},
                         {"name": "latest sales", "type": "double", "formula": "Sum({Net Sales}) {~+}"},
                         {"name": "regional sales", "type": "double", "formula": "Sum({net sales}) where ({region} = 'a')"},
                         {"name": "store age", "type": "double", "formula": "Avg(t.csv.{Store Age})"}]}

    def _answer(self, sql):
        if sql.startswith('SELECT COUNT("net sales") AS n FROM "store sales"') and "WHERE" not in sql:
            return [["n"], ["100"]]
        if 'GROUP BY "region"' in sql:
            return [["v", "n"], ["a", "100"], ["b", "100"]]
        if 'GROUP BY "store"' in sql:
            return [["v", "n"], ["s1", "1"], ["s2", "2"]]
        if 'GROUP BY "flag"' in sql:
            return "Query failed: no join path between the tables"
        if 'GROUP BY "one"' in sql:
            return [["v", "n"], ["", "97"], ["Y", "3"]]            # a blank and one value: two groups
        if 'GROUP BY "status__id"' in sql:
            return [["v", "n"], ["01", "4"], ["02", "96"]]
        if 'GROUP BY "open date"' in sql:
            return [["v", "n"], ["2026-01-05", "1"], ["2026-01-08", "1"]]
        if "WHERE \"store\" = 's1'" in sql:
            return [["n"], ["1"]]
        if "WHERE \"one\" = 'Y'" in sql:
            return [["n"], ["100"]]                                  # the filter is ignored
        if "WHERE \"status__id\" = '01'" in sql:
            return [["n"], ["4"]]
        if "WHERE \"open date\" = DATE '2026-01-05'" in sql:
            return [["n"], ["1"]]
        raise AssertionError(sql)

    def test_verdicts_filters_and_whole_name_matches(self):
        runner = _ErrRunner(self._answer)
        out = am.check_join_paths(runner, "P", self.SCOPE, round_no=2)
        # one fact table; "latest sales" is built on a metric, so it is not a fact
        self.assertEqual([f["anchor"] for f in out["facts"]], ["net sales"])
        v = {n: r["net sales"]["verdict"] for n, r in out["attributes"].items()}
        self.assertEqual(v, {"region": "cross_join", "store": "joined", "flag": "join_error", "one": "joined",
                             "status__id": "joined", "open date": "joined"})        # key form; no intervals
        self.assertEqual(out["attributes"]["one"]["net sales"]["filter"]["verdict"], "ignored")
        self.assertEqual(out["attributes"]["store"]["net sales"]["filter"]["verdict"], "ok")
        self.assertEqual(set(out["unjoined"]), {"region", "flag"})
        self.assertEqual(set(out["filter_problems"]), {"one"})
        self.assertEqual(out["metrics_filtering_flagged"], [{"metric": "regional sales", "attribute": "region"}])
        ids = {f["id"]: f for f in out["findings"]}
        self.assertEqual(set(ids), {"J-region", "J-flag", "J-filter-one"})
        self.assertIn("filter is ignored", ids["J-filter-one"]["evidence"]["observed"])

    def test_whole_names_only(self):
        scope = {**self.SCOPE, "metrics": [
            {"name": "net sales", "type": "double", "formula": "sum(t.csv.{NET SALES})"},
            {"name": "orders", "type": "double", "formula": "Count(Order)"},
            {"name": "age", "type": "double", "formula": "Avg({Loan Age})"}],
            "attributes": [{"name": "order", "type": "varchar"}]}
        runner = _ErrRunner(lambda sql: [["n"], ["100"]] if "GROUP BY" not in sql else
                            [["v", "n"], ["L1", "100"], ["L2", "100"]])
        out = am.check_join_paths(runner, "P", scope)
        self.assertEqual(out["metrics_filtering_flagged"], [{"metric": "orders", "attribute": "order"}])

    EXPORT = {"model": [{
        "factMetrics": [{"information": {"objectId": "FM", "name": "Net Sales"},
                         "fact": {"expressions": [{"tables": [{"name": "facts.csv"}]}]}}],
        "hierarchy": {"relationships": [{"parent": {"objectId": "A2"}, "child": {"objectId": "A1"},
                                         "relationshipType": "one_to_many"}]},
        "attributes": [
            {"information": {"objectId": "A1", "name": "Store"}, "attributeLookupTable": {"name": "stores.csv"},
             "forms": [{"expressions": [{"tables": [{"name": "stores.csv"}, {"name": "facts.csv"}]}]}]},
            {"information": {"objectId": "A2", "name": "Region"}, "attributeLookupTable": {"name": "stores.csv"},
             "forms": [{"expressions": [{"tables": [{"name": "stores.csv"}]}]}]},
            {"information": {"objectId": "A3", "name": "Promo"}, "attributeLookupTable": {"name": "promos.csv"},
             "forms": [{"expressions": [{"tables": [{"name": "promos.csv"}]}]}]}]}]}

    def test_export_graph_fact_under_fact_and_hierarchy_relationships(self):
        g = am.export_join_graph(self.EXPORT)
        self.assertEqual(g["fact_tables"], ["facts.csv"])
        self.assertEqual([u["attribute"] for u in g["unreachable"]], ["promo"])
        self.assertEqual(g["relationships"], [{"parent": "region", "child": "store", "type": "one_to_many"}])
        prev = {"relationships": [{"parent": "region", "child": "store"}, {"parent": "country", "child": "region"}]}
        out = am.check_join_paths(None, "P", self.SCOPE, export=self.EXPORT, previous=prev, round_no=3)
        self.assertEqual(out["relationship_changes"]["lost"], [{"parent": "country", "child": "region"}])
        self.assertIn("L-country-region", {f["id"] for f in out["findings"]})
        self.assertIn("J-promo", {f["id"] for f in out["findings"]})
        empty = am.check_join_paths(None, "P", self.SCOPE, export=self.EXPORT, previous={"relationships": []})
        self.assertIn("not compared", empty["relationship_changes"]["note"])

    def test_attributes_mapped_to_the_fact_are_skipped_the_rest_each_tested(self):
        scope = {"model": "Store Sales", "anchor": {"metric": "net sales"},
                 "metrics": [{"name": "net sales", "type": "double", "formula": "sum(facts.csv.{NET SALES})"}],
                 "attributes": [{"name": "store", "type": "varchar"}, {"name": "region", "type": "varchar"}]}
        runner = _ErrRunner(lambda sql: [["n"], ["100"]] if "GROUP BY" not in sql and "WHERE" not in sql else
                            [["n"], ["30"]] if "WHERE" in sql else [["v", "n"], ["r1", "30"], ["r2", "70"]])
        out = am.check_join_paths(runner, "P", scope, export=self.EXPORT)
        self.assertEqual(out["mapped_to_fact"], {"net sales": ["store"]})
        self.assertEqual(out["attributes"]["store"]["net sales"]["filter"]["verdict"], "ok")   # still tested
        self.assertEqual(out["attributes"]["region"]["net sales"]["verdict"], "joined")
        self.assertEqual(out["attributes"]["region"]["net sales"]["filter"]["verdict"], "ok")

    def test_ignored_filter_names_the_missing_relationship(self):
        scope = {"model": "Store Sales", "anchor": {"metric": "net sales"},
                 "metrics": [{"name": "net sales", "type": "double", "formula": "sum(facts.csv.{NET SALES})"}],
                 "attributes": [{"name": "promo", "type": "varchar"}, {"name": "region", "type": "varchar"}]}

        def answer(sql):
            if "GROUP BY" in sql:
                return [["v", "n"], ["x", "30"], ["y", "70"]]
            return [["n"], ["100"]]          # the total, and every filter: ignored
        out = am.check_join_paths(_ErrRunner(answer), "P", scope, export=self.EXPORT)
        f = {x["id"]: x for x in out["findings"]}
        self.assertIn("declares no relationship", f["J-filter-promo"]["evidence"]["observed"])
        self.assertIn("region -> store", f["J-filter-region"]["evidence"]["observed"])

    REL_EXPORT = {"model": [{
        "factMetrics": [{"fact": {"expressions": [{"tables": [{"name": "facts.csv"}]}]}}],
        "hierarchy": {"relationships": []},
        "attributes": [
            {"information": {"objectId": "S", "name": "Status Code"}, "attributeLookupTable": {"name": "status_map.csv"},
             "forms": [{"expressions": [{"tables": [{"name": "status_map.csv"}, {"name": "facts.csv"}]}]}]},
            {"information": {"objectId": "B", "name": "Status Bucket"}, "attributeLookupTable": {"name": "status_map.csv"},
             "forms": [{"expressions": [{"tables": [{"name": "status_map.csv"}]}]}]}]}]}

    def test_ignored_filter_proposes_the_relationship_and_a_check(self):
        scope = {"model": "Store Sales", "anchor": {"metric": "net sales"},
                 "metrics": [{"name": "net sales", "type": "double", "formula": "sum(facts.csv.{NET SALES})"}],
                 "attributes": [{"name": "status bucket", "type": "integer"}, {"name": "status code", "type": "varchar"}]}

        def answer(sql):
            if 'GROUP BY "status bucket"' in sql:
                return [["v", "n"], ["5", "822"], ["4", "900"]]
            if 'GROUP BY' in sql:
                return [["v", "n"], ["01", "3"], ["02", "5"]]
            if '"status code" =' in sql:
                return [["n"], ["3"]]
            return [["n"], ["15,878,654"]]
        out = am.check_join_paths(_ErrRunner(answer), "P", scope, export=self.REL_EXPORT, round_no=1)
        (f,) = out["findings"]
        self.assertEqual(f["id"], "J-filter-status_bucket")
        self.assertIn("status bucket = 5 counts", f["evidence"]["observed"])          # the literal sent, unquoted
        self.assertEqual(f["actions"], [{"kind": "wire_relationships", "args": {"relationships": [
            {"parent_attribute": "Status Bucket", "child_attribute": "Status Code", "type": "one_to_many",
             "relationship_table": "status_map.csv"}]}}])
        self.assertEqual(f["checks"], [{"command": "join-paths", "attribute": "status bucket", "expect": "filter ok",
                                        "anchors": ["net sales"]}])
        self.assertEqual(am.check_findings({"findings": [f]})["warnings"], [])        # a check stands in for tests
        doc = {"findings": [{"id": f["id"], "status": "proposed", "actions": [], "source": "join-paths"}]}
        am.merge_findings(doc, [f])
        self.assertEqual(doc["findings"][0]["actions"], f["actions"])               # unanswered: takes the proposal
        self.assertEqual(am.resolved_findings(doc, []), {"resolved": [f["id"]], "still_present": []})
        plan = am.build_plan({"findings": [{**f, "status": "approved"}]}, model_id="MID")
        self.assertEqual(plan["problems"], [])
        self.assertEqual(plan["phases"][0]["phase"], 3)

    def test_numeric_filter_values_lose_thousands_separators(self):
        self.assertEqual(am._typed_literal("201,812", "bigint"), "201812")
        self.assertEqual(am._typed_literal("5", "integer"), "5")
        self.assertEqual(am._typed_literal("1,234.5", "double"), "1234.5")
        self.assertEqual(am._typed_literal("201,812", "varchar"), "'201,812'")
        self.assertEqual(am._sql_literal("201,812", "bigint"), "201812")      # the probe's filters too

    def test_merge_findings_keeps_answers(self):
        doc = {"findings": [{"id": "J-region", "status": "declined", "evidence": {"observed": "old"}}]}
        new = [am.integrity_finding("J-region", "t", "relationship", "new", "r", round_no=4),
               am.integrity_finding("J-flag", "t", "relationship", "x", "r", round_no=4)]
        res = am.merge_findings(doc, new)
        self.assertEqual(res["added"], ["J-flag"])
        self.assertEqual(doc["findings"][0]["status"], "declined")
        self.assertEqual(doc["findings"][0]["evidence"]["observed"], "new")


class PhaseGateTests(unittest.TestCase):
    def _doc(self, f2_status="proposed"):
        act = {"kind": "patch_model_object", "args": {"kind": "metric", "object_id": "X", "json": {}}}
        return {"model": "M", "findings": [
            {"id": "F1", "category": "metric_defect", "impact": "high", "effort": "small", "status": "approved",
             "actions": [act], "tests": ["Q1"]},
            {"id": "F2", "category": "metric_defect", "impact": "low", "effort": "small", "status": f2_status,
             "actions": [act], "tests": ["Q2"]},
            {"id": "J-x", "category": "relationship", "impact": "high", "effort": "small", "status": "proposed",
             "actions": [], "needs_answer": True}]}

    def test_a_spec_only_a_blocked_phase_reads_is_held_back(self):
        # seen 2026-11-18: specs/rename_describe.json was written while phase 6, its only reader, was blocked
        rd = {"kind": "rename_describe", "args": {"items": [
            {"object_type": "attribute", "current_name": "region", "description": "Sales region."}]}}
        doc = {"model": "M", "findings": [
            _finding("F7", "description", actions=[rd]),
            {"id": "F13", "category": "description", "impact": "low", "effort": "small", "status": "proposed",
             "actions": [], "needs_answer": True}]}
        plan = am.build_plan(doc, model_id="MID", bundle_dir="ignore/apply/m")
        self.assertEqual(plan["files_held"], ["ignore/apply/m/specs/rename_describe.json"])
        d = tempfile.mkdtemp(prefix="held-")
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "findings.json"), "w", encoding="utf-8") as f:
            json.dump(doc, f)
        with contextlib.redirect_stdout(io.StringIO()):
            am.main(["plan", "--findings", os.path.join(d, "findings.json"), "--model-id", "MID",
                     "--out", os.path.join(d, "change_plan.json"), "--bundle-dir", "ignore/apply/m"])
        self.assertFalse(os.path.exists(os.path.join(d, "ignore", "apply", "m", "specs", "rename_describe.json")))
        doc["findings"][1]["status"] = "declined"                          # answered: the spec is written
        plan = am.build_plan(doc, model_id="MID", bundle_dir="ignore/apply/m")
        self.assertNotIn("files_held", plan)

    def test_the_plan_id_follows_the_steps_not_every_finding_field(self):
        # seen 2026-11-18: plan after verify-changes changed the id though no script changed
        doc = self._doc()
        plan = am.build_plan(doc, model_id="MID")
        doc["findings"][0]["decision_note"] = "approved after review"           # no step changes
        self.assertEqual(am.build_plan(doc, model_id="MID")["plan_id"], plan["plan_id"])
        doc["findings"][0]["actions"][0]["args"]["object_id"] = "Y"                # a step changes
        self.assertNotEqual(am.build_plan(doc, model_id="MID")["plan_id"], plan["plan_id"])
        d = tempfile.mkdtemp(prefix="planid-")
        self.addCleanup(shutil.rmtree, d, True)
        fpath, out = os.path.join(d, "findings.json"), os.path.join(d, "change_plan.json")
        with open(fpath, "w", encoding="utf-8") as f:
            json.dump(doc, f)
        notes = []
        for _ in range(2):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                am.main(["plan", "--findings", fpath, "--model-id", "MID", "--out", out, "--bundle-dir", "b"])
            notes.append(json.loads(buf.getvalue())["plan_id_note"])
        self.assertEqual(notes, ["new plan", "plan_id unchanged: scripts already delivered for this plan still run"])
        for f in doc["findings"]:                                                  # every phase applied and verified
            f["status"] = "verified"
        with open(fpath, "w", encoding="utf-8") as f:
            json.dump(doc, f)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            am.main(["plan", "--findings", fpath, "--model-id", "MID", "--out", out, "--bundle-dir", "b"])
        self.assertIn("nothing is left to run", json.loads(buf.getvalue())["plan_id_note"])

    def test_probe_takes_phases_as_a_comma_or_space_list(self):
        # seen 2026-11-18: verify-changes' text showed "--phases 3 4 6"; the engine took only "3,4,6"
        parser = am.build_parser()
        for argv in (["3,4,6"], ["3", "4", "6"], ["3,", "4", "6"]):
            args = parser.parse_args(["probe", "--project", "p", "--scope", "s.json", "--out", "o.json", "--phases"] + argv)
            self.assertEqual([int(p) for p in re.split(r"[,\s]+", " ".join(args.phases)) if p.strip().isdigit()],
                             [3, 4, 6])

    def test_the_plan_records_the_engine_commit_outside_its_id(self):
        sha = "a" * 40
        with unittest.mock.patch.object(am, "engine_commit", return_value=sha):
            plan = am.build_plan(self._doc(), model_id="MID")
        self.assertEqual(plan["engine_commit"], sha)
        with unittest.mock.patch.object(am, "engine_commit", return_value=None):
            other = am.build_plan(self._doc(), model_id="MID")
        self.assertNotIn("engine_commit", other)
        self.assertEqual(other["plan_id"], plan["plan_id"])        # a new engine commit alone doesn't retire scripts
        self.assertRegex(am.engine_commit() or "a" * 40, r"^[0-9a-f]{40}$")

    def test_unanswered_findings_block_their_phase(self):
        plan = am.build_plan(self._doc(), model_id="MID")
        ph4 = next(p for p in plan["phases"] if p["phase"] == 4)
        self.assertEqual(ph4["blocked_by"], ["F2"])
        self.assertEqual(plan["unanswered"], {"3": ["J-x"], "4": ["F2"]})
        answered = am.build_plan(self._doc("declined"), model_id="MID")
        self.assertNotIn("blocked_by", next(p for p in answered["phases"] if p["phase"] == 4))
        self.assertNotEqual(plan["plan_id"], answered["plan_id"])     # a newer plan has another id
        again = am.build_plan(self._doc(), model_id="MID")
        self.assertEqual(again["plan_id"], plan["plan_id"])              # same inputs, same id
        other = am.build_plan(self._doc(), model_id="MID", python="py")   # same findings, other steps
        self.assertNotEqual(other["plan_id"], plan["plan_id"])


class UnbracedFormulaTests(unittest.TestCase):
    """A column with no space appears without braces in the formula (seen live)."""

    def test_raw_metric_and_table(self):
        metrics = [{"name": "order quantity", "type": "bigint", "formula": "sum(retail_orders.xlsx.Quantity)"},
                   {"name": "latest upb", "type": "double", "formula": "Sum({Current Actual UPB Amount})"},
                   {"name": "total", "type": "double", "formula": "sum(retail_orders.xlsx.{Order Total})"},
                   {"name": "ratio", "type": "double", "formula": "total / order quantity"}]
        self.assertEqual(am.raw_fact_metrics(metrics), ["order quantity", "total"])
        self.assertEqual(am._metric_table(metrics[0]), "retail_orders.xlsx")
        self.assertEqual(am._metric_table(metrics[2]), "retail_orders.xlsx")


class SqlLintTests(unittest.TestCase):
    CASES = {
        'SELECT CAST("open date" / 100 AS INTEGER) AS y, SUM("x") FROM t GROUP BY 1 ORDER BY 1': 1,
        'SELECT "region", SUM("x") AS s FROM t GROUP BY 1 ORDER BY 2': 0,
        'SELECT "region", SUM("x") FROM t GROUP BY "region" HAVING SUM("x") > 1': 0,
        'SELECT v, SUM(n) FROM (SELECT "a" AS v, COUNT("m") AS n FROM t GROUP BY "a") GROUP BY v': 0,
        "SELECT CASE WHEN v > 5 THEN 'hi' ELSE 'lo' END AS b, SUM(n) FROM "
        '(SELECT "a" AS v, COUNT("m") AS n FROM t GROUP BY "a") GROUP BY 1': 1,          # outer query too
        'SELECT "a" / 100 AS yr, SUM("x") FROM t GROUP BY yr': 1,
        'SELECT t."a", "b", SUM("x") FROM t GROUP BY 1, 2': 0,
        'SELECT SUM("x") FROM t WHERE "a" = \'GROUP BY x\'': 0,
        'SELECT "open date (year)__id" AS y, SUM("x") FROM t GROUP BY 1': 0,
    }

    def test_grouped_expressions(self):
        for sql, n in self.CASES.items():
            self.assertEqual(len(am.grouped_expressions(sql)), n, sql)

    def test_refused_when_saved_and_warned_in_check(self):
        bad = 'SELECT CAST("open date" / 100 AS INTEGER) AS y, SUM("x") FROM {{MODEL}} GROUP BY 1'
        bank = {"model": "M", "questions": [{"id": "Q1", "level": 1, "question": "q", "sql": 'SELECT 1 FROM {{MODEL}}'}]}
        res = am.set_question_sql(bank, "Q1", sql=bad, reason_kind="sql_error", reason="x")
        self.assertFalse(res["ok"])
        self.assertIn("doesn't regroup", " ".join(res["problems"]))
        bank["questions"][0]["sql"] = bad
        self.assertTrue(any("doesn't regroup" in w for w in am.check_bank(bank)["warnings"]))

    # Seen live (two tenants): a form column after another column in a GROUP BY written by name fails with
    # MOSAIC_SQL_COLUMN_NOT_FOUND; by position, or a form first, it runs. Names generic.
    FORM_CASES = {
        'SELECT "status", "month__id", SUM("x") FROM t GROUP BY "status", "month__id"': ["month__id"],
        'SELECT "status", "month__id", SUM("x") FROM t GROUP BY "month__id", "status"': [],
        'SELECT "status", "month__id", SUM("x") FROM t GROUP BY 1, 2': [],
        'SELECT "month__id", "status", "year", SUM("x") FROM t GROUP BY "status", "month__id", "year"': ["month__id"],
        'SELECT "d (year)__id", "d (month)__id", SUM("x") FROM t GROUP BY "d (year)__id", "d (month)__id"':
            ["d (month)__id"],                                            # two forms: the second fails
        'SELECT "flag", "purpose__code", SUM("x") FROM t GROUP BY "flag", "purpose__code"': ["purpose__code"],
        'SELECT "status", "year", SUM("x") FROM t GROUP BY "status", "year"': [],
        'SELECT "d (month)__id", "flag", SUM("x") FROM t WHERE "d (year)__id" = 2021 GROUP BY "d (month)__id", "flag"': [],
        'SELECT v, SUM(n) FROM (SELECT "a", "m__id" AS v, COUNT("x") AS n FROM t GROUP BY "a", "m__id") '
        'GROUP BY v': ["m__id"],                                          # a subquery's GROUP BY too
        'SELECT "deal", "d (month) (id)", SUM("x") FROM t GROUP BY "deal", "d (month) (id)"': [],   # engine's name
    }

    def test_form_columns_late_in_group_by(self):
        for sql, late in self.FORM_CASES.items():
            got = am.form_group_by_lint(sql)
            self.assertEqual(len(got), 1 if late else 0, sql)
            for name in late:
                self.assertIn(repr(name), got[0])
        self.assertIn("'d (month) (id)', as SHOW COLUMNS", am.form_group_by_lint(
            'SELECT "y", "d (month)__id" FROM t GROUP BY "y", "d (month)__id"')[0])
        bad = 'SELECT "status", "month__id", SUM("x") FROM {{MODEL}} GROUP BY "status", "month__id"'
        bank = {"model": "M", "questions": [{"id": "Q1", "level": 1, "question": "q", "sql": 'SELECT 1 FROM {{MODEL}}'}]}
        res = am.set_question_sql(bank, "Q1", sql=bad, reason_kind="sql_error", reason="x")
        self.assertFalse(res["ok"])
        self.assertIn("GROUP BY 1, 2", " ".join(res["problems"]))
        bank["questions"][0]["sql"] = bad
        self.assertTrue(any("MOSAIC_SQL_COLUMN_NOT_FOUND" in w for w in am.check_bank(bank)["warnings"]))

    def test_weighted_average_parts_are_not_summed_rates(self):
        metrics = [{"name": "wa rate numerator", "formula": "Sum(Max({Rate}) * Max({Balance}))"},
                   {"name": "wa rate denominator", "formula": "Sum((Max({Balance}) * Max({Rate})) / Max({Rate}))"},
                   {"name": "interest rate", "formula": "Sum(t.csv.{Rate})"}]
        self.assertEqual([m["name"] for m in metrics if not am._weighted_part(m)], ["interest rate"])

    def test_timeout_has_its_own_verdict(self):
        bank = {"model": "M", "questions": [{"id": "Q1", "level": 1, "question": "q", "sql": "SELECT 1",
                                             "expected": {"source": "none"}}]}
        results = {"results": [{"id": "Q1", "ok": False, "error": 'tool "query" timed out after 230s'}]}
        g = am.grade_bank(bank, results)
        self.assertEqual(g["questions"][0]["verdict"], "timeout")


class OpenItemTests(unittest.TestCase):
    """Show hidden forms, guard hand reloads, sources of each output, questions out of approved findings."""

    def test_show_forms_action_and_hidden_form_proposal(self):
        c = am.action_commands({"kind": "show_forms", "args": {"attribute": "Channel", "forms": ["ID"]}}, "MID")
        self.assertEqual(c["apply"][-6:], ["--model-id", "MID", "--attribute", "Channel", "--forms", "ID"])
        self.assertEqual(c["dry_run"][-1], "--dry-run")
        sugg = am.lookup_suggestions(FormListingTests.MAP_SCOPE, export=FormListingTests.MAP_EXPORT,
                                     time_attributes=False)
        (h,) = [s for s in sugg if s["kind"] == "hidden_form" and s["attribute"] == "channel"]
        self.assertEqual(h["action"], {"kind": "show_forms", "args": {"attribute": "channel", "forms": ["ID"]}})

    def _export(self, rels):
        return {"model": [{"hierarchy": {"relationships": [
            {"parent": {"objectId": p}, "child": {"objectId": c}, "relationshipType": "one_to_many"} for p, c in rels]},
            "factMetrics": [{"fact": {"expressions": [{"tables": [{"name": "facts.csv"}]}]}}],
            "attributes": [
                {"information": {"objectId": "S", "name": "Status"}, "attributeLookupTable": {"name": "map.csv"},
                 "forms": [{"expressions": [{"tables": [{"name": "map.csv"}, {"name": "facts.csv"}]}]}]},
                {"information": {"objectId": "B", "name": "Bucket"}, "attributeLookupTable": {"name": "map.csv"},
                 "forms": [{"expressions": [{"tables": [{"name": "map.csv"}]}]}]}]}]}

    def test_relationship_diff_and_its_exit_code(self):
        before, after = self._export([("B", "S")]), self._export([])
        res = am.relationship_diff(before, after)
        self.assertEqual([(r["parent"], r["child"]) for r in res["lost"]], [("bucket", "status")])
        self.assertEqual(res["restore_actions"][0]["args"]["relationships"][0]["relationship_table"], "map.csv")
        d = tempfile.mkdtemp(prefix="reldiff-")
        self.addCleanup(shutil.rmtree, d, True)
        paths = []
        for i, x in enumerate((before, after, before)):
            paths.append(os.path.join(d, f"{i}.json"))
            with open(paths[-1], "w", encoding="utf-8") as f:
                json.dump(x, f)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(am.main(["relationship-diff", "--before", paths[0], "--after", paths[1]]), 1)
            self.assertEqual(am.main(["relationship-diff", "--before", paths[0], "--after", paths[2]]), 0)

    def test_hand_reload_is_guarded_in_the_plan(self):
        d = tempfile.mkdtemp(prefix="guard-")
        self.addCleanup(shutil.rmtree, d, True)
        csvp = os.path.join(d, "map.csv")
        with open(csvp, "w", encoding="utf-8") as f:
            f.write("STATUS,BUCKET,desc\n01,1,x\n")
        doc = {"model": "M", "findings": [{"id": "F1", "category": "lookup", "status": "approved", "tests": ["Q1"],
                                           "actions": [{"kind": "add_lookup_table", "args": {
                                               "csv": csvp, "key_attribute": "status", "extends_table": "map.csv",
                                               "keep_columns": ["STATUS", "BUCKET"]}}]}]}
        plan = am.build_plan(doc, model_id="MID")
        (step,) = [s for p in plan["phases"] for s in p["steps"] if s["kind"] == "add_lookup_table"]
        self.assertIn("export-model", step["guard_before"][0]["argv"])
        self.assertIn("relationship-diff", step["guard_after"][1]["argv"])
        self.assertTrue(all("ignore/apply/m/exports/" in " ".join(g["argv"]) for g in step["guard_before"] + step["guard_after"]))
        self.assertTrue(any("manual step" in w for w in plan["warnings"]))

    def test_source_rebuild_is_guarded_too(self):
        doc = {"model": "M", "findings": [{"id": "F1", "category": "source_data", "status": "approved", "tests": ["Q1"],
                                           "actions": [{"kind": "source_change", "args": {"change": "Map blank codes"}}]}]}
        plan = am.build_plan(doc, model_id="MID")
        (step,) = [s for p in plan["phases"] for s in p["steps"] if s["kind"] == "source_change"]
        self.assertIn("ignore/apply/m/exports/before_phase1_source.json", step["guard_before"][0]["argv"])
        self.assertIn("relationship-diff", step["guard_after"][1]["argv"])

    def test_questions_in_manual_steps_are_flagged(self):
        f = {"id": "F1", "category": "metric_defect", "status": "proposed", "tests": ["Q1"], "actions": [
            {"kind": "manual", "steps": ["Design SMM/CPR with the data owner", "Edit the model description"]}]}
        w = am.check_findings({"findings": [f]})["warnings"]
        self.assertEqual(len([x for x in w if "question for someone" in x]), 1)

    def test_source_info(self):
        d = tempfile.mkdtemp(prefix="src-")
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "export.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write("{}")
        info = am.source_info(scope=None, export=p)
        self.assertEqual(info["export"]["file"], "export.json")
        self.assertEqual(len(info["export"]["sha"]), 12)
        self.assertNotIn("scope", info)


class CheckExistingTableTests(unittest.TestCase):
    """check-lookup --table: a table already extended and reloaded, which no suggestion names."""

    def test_table_entry_and_command(self):
        exp, scope = LookupFormatTests.EXPORT, LookupFormatTests.SCOPE
        e = am.table_entry(scope, exp, "status_map")                       # with or without .csv
        self.assertEqual((e["table"], e["columns"], e["load_format"]["separator"]), ("status_map.csv",
                                                                                     ["STATUS", "BUCKET"], ";"))
        self.assertTrue(all(not k.startswith("_v_") for k in e["read_as"]))
        d = tempfile.mkdtemp(prefix="tbl-")
        self.addCleanup(shutil.rmtree, d, True)
        paths = {}
        for name, obj in (("scope", scope), ("export", exp), ("lookups", {"version": 1, "lookups": []})):
            paths[name] = os.path.join(d, name + ".json")
            with open(paths[name], "w", encoding="utf-8") as f:
                json.dump(obj, f)
        csvp = os.path.join(d, "status_map.csv")
        with open(csvp, "w", encoding="utf-8", newline="") as f:
            f.write("STATUS;BUCKET\n00;0\n01;1\n")
        with contextlib.redirect_stdout(io.StringIO()):
            code = am.main(["check-lookup", "--table", "status_map.csv", "--scope", paths["scope"], "--model-export",
                            paths["export"], "--csv", csvp, "--lookups", paths["lookups"], "--record"])
        self.assertEqual(code, 0)
        with open(paths["lookups"], encoding="utf-8") as f:
            (x,) = json.load(f)["lookups"]
        self.assertEqual((x["kind"], x["check"]["ok"]), ("existing_table", True))

    def test_declined_question_steps_dont_warn(self):
        f = {"id": "F1", "category": "metric_defect", "status": "declined", "decision_note": "no", "tests": ["Q1"],
             "actions": [{"kind": "manual", "steps": ["Review the rows with the data owner"]}]}
        self.assertEqual(am.check_findings({"findings": [f]})["warnings"], [])


class FreshRepliesTests(unittest.TestCase):
    """Replies saved before a model change are asked again, and the probe sees data changes."""

    def test_stale_reply_is_asked_again(self):
        d = tempfile.mkdtemp(prefix="fresh-")
        self.addCleanup(shutil.rmtree, d, True)
        sql = "SELECT 1"
        path = os.path.join(d, am.query_id(sql) + ".txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("| x |\n| --- |\n| 1 |\n")
        os.utime(path, (1_000_000, 1_000_000))                          # saved long ago
        self.assertIsNotNone(am.ReplayRunner(d).call("query", {"query": sql}))
        r = am.ReplayRunner(d, fresh_since=2_000_000)
        with self.assertRaises(am.PendingReply):
            r.call("query", {"query": sql})
        self.assertEqual(r.stale, [os.path.basename(path)])
        self.assertIsNotNone(am._moment("2026-11-14T16:00"))
        self.assertEqual(am._moment(path), 1_000_000)

    def test_data_change_counts_as_changed(self):
        old = {"attributes": [{"name": "exit type", "type": "varchar",
                               "profile": {"distinct_values": 5, "values": ["Prepaid", "REO"]}},
                              {"name": "region", "type": "varchar", "profile": {"distinct_values": 3, "values": ["a"]}}],
               "metrics": []}
        new = {"attributes": [{"name": "exit type", "type": "varchar",
                               "profile": {"distinct_values": 6, "values": ["Active", "Prepaid", "REO"]}},
                              {"name": "region", "type": "varchar", "profile": {"distinct_values": 3, "values": ["a"]}}],
               "metrics": []}
        self.assertEqual(am.changed_objects(old, new)["attributes"], ["exit type"])
        unprofiled = {"attributes": [{"name": "exit type", "type": "varchar"}, {"name": "region", "type": "varchar"}],
                      "metrics": []}
        self.assertEqual(am.changed_objects(unprofiled, new)["attributes"], [])   # nothing to compare


class TypeChangeGuardTests(unittest.TestCase):
    def _export(self, lookup, rels=(), status=""):
        r = [{"parent": {"objectId": p}, "child": {"objectId": c}, "relationshipType": "one_to_many",
              **({"relationshipStatus": status} if status else {})} for p, c in rels]
        return {"model": [{"hierarchy": {"relationships": r},
                           "factMetrics": [{"fact": {"expressions": [{"tables": [{"name": "facts.csv"}]}]}}],
                           "attributes": [
                               {"information": {"objectId": "P", "name": "Period"},
                                "attributeLookupTable": {"name": lookup},
                                "forms": [{"expressions": [{"tables": [{"name": "facts.csv"}, {"name": "map.csv"}]}]}]},
                               {"information": {"objectId": "L", "name": "Loan"},
                                "attributeLookupTable": {"name": "facts.csv"},
                                "forms": [{"expressions": [{"tables": [{"name": "facts.csv"}]}]}]}]}]}

    def test_lookup_change_reported_and_stops_with_the_flag(self):
        res = am.relationship_diff(self._export("facts.csv"), self._export("map.csv"))
        self.assertEqual(res["lookup_changed"], [{"attribute": "period", "before": "facts.csv", "after": "map.csv"}])
        d = tempfile.mkdtemp(prefix="lk-")
        self.addCleanup(shutil.rmtree, d, True)
        a, b = os.path.join(d, "a.json"), os.path.join(d, "b.json")
        for p, x in ((a, self._export("facts.csv")), (b, self._export("map.csv"))):
            with open(p, "w", encoding="utf-8") as f:
                json.dump(x, f)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(am.main(["relationship-diff", "--before", a, "--after", b]), 0)
            self.assertEqual(am.main(["relationship-diff", "--before", a, "--after", b, "--stop-on-lookup-change"]), 1)

    def test_type_change_step_is_guarded(self):
        doc = {"model": "M", "findings": [{"id": "F5", "category": "data_type", "status": "approved", "tests": ["Q1"],
                                           "actions": [{"kind": "change_column_type",
                                                        "args": {"column": "PERIOD", "type": "date",
                                                                 "date_format": "yyyyMM"}}]}]}
        plan = am.build_plan(doc, model_id="MID")
        (st,) = [s for p in plan["phases"] for s in p["steps"] if s["kind"] == "change_column_type"]
        self.assertIn("--stop-on-lookup-change", st["guard_after"][1]["argv"])

    def test_invalid_relationships_are_a_finding(self):
        out = am.check_join_paths(None, "P", {"model": "M", "attributes": [], "metrics": []},
                                  export=self._export("facts.csv", rels=[("P", "L")], status="invalid"))
        f = next(x for x in out["findings"] if x["id"] == "R-invalid-relationships")
        # not a removal: the filter reaches other tables through it, invalid or not (seen live)
        self.assertEqual(f["actions"][0]["kind"], "wire_relationships")
        (r,) = f["actions"][0]["args"]["relationships"]
        self.assertEqual((r["parent_attribute"], r["child_attribute"], r["type"], r["retype_from"]),
                         ("Period", "Loan", "many_to_many", "one_to_many"))
        self.assertEqual(am.action_commands(f["actions"][0], "MID")["problems"], [])

    def test_dates_shown_as_text_filter_as_dates(self):
        self.assertEqual(am._typed_literal("2018-12-01", "bigint"), "DATE '2018-12-01'")   # an older scope's type
        self.assertEqual(am._typed_literal("2018-12-01", "varchar"), "'2018-12-01'")


class BundleDirTests(unittest.TestCase):
    def test_specs_and_lookup_csvs_go_under_ignore(self):
        d = tempfile.mkdtemp(prefix="bundle-")
        self.addCleanup(shutil.rmtree, d, True)
        src = os.path.join(d, "lookups", "status.csv")
        os.makedirs(os.path.dirname(src))
        with open(src, "w", encoding="utf-8") as f:
            f.write("CODE,LABEL\n01,a\n")
        doc = {"model": "Store Sales", "findings": [
            {"id": "F1", "category": "lookup", "status": "approved", "tests": ["Q1"], "actions": [
                {"kind": "add_lookup_table", "args": {"csv": src, "key_attribute": "status"}}]},
            {"id": "F2", "category": "description", "status": "approved", "tests": ["Q1"], "actions": [
                {"kind": "rename_describe", "args": {"items": [{"object_type": "attribute", "current_name": "x",
                                                                "description": "d"}]}}]}]}
        fp = os.path.join(d, "findings.json")
        with open(fp, "w", encoding="utf-8") as f:
            json.dump(doc, f)
        with contextlib.redirect_stdout(io.StringIO()):
            am.main(["plan", "--findings", fp, "--model-id", "MID", "--out", os.path.join(d, "change_plan.json")])
        with open(os.path.join(d, "change_plan.json"), encoding="utf-8") as f:
            plan = json.load(f)
        self.assertEqual(plan["bundle_dir"], "ignore/apply/store-sales")
        self.assertTrue(os.path.exists(os.path.join(d, "ignore", "apply", "store-sales", "lookups", "status.csv")))
        self.assertTrue(os.path.exists(os.path.join(d, "ignore", "apply", "store-sales", "specs", "rename_describe.json")))
        text = json.dumps(plan["phases"])
        self.assertIn("ignore/apply/store-sales/lookups/status.csv", text)
        self.assertNotIn('"specs/', text)


class DateFilterRewriteTests(unittest.TestCase):
    OLD = {"attributes": [{"name": "reporting period", "type": "bigint"}, {"name": "region", "type": "varchar"}]}
    MID = {"attributes": [{"name": "reporting period", "type": "date"}, {"name": "region", "type": "varchar"}]}
    NEW = {"attributes": [{"name": "reporting period", "type": "date"}, {"name": "region", "type": "varchar"},
                          {"name": "reporting period (month)__id", "type": "bigint"}]}
    SQL = ('SELECT COUNT("x") FROM [[MODEL]] WHERE "reporting period" = 202201 AND "region" = \'202201\' '
           'AND "reporting period" BETWEEN 202101 AND 202112 OR "reporting period" IN (202111, 202112)')

    def test_interim_then_month_id(self):
        (c,) = am.date_filter_changes(self.OLD, self.MID)
        self.assertEqual((c["change"], c["month_id"]), ("became_date", None))
        sql, n = am.rewrite_date_filters(self.SQL, c)
        self.assertEqual(n, 3)
        self.assertIn('"reporting period" = DATE \'2022-01-01\'', sql)
        self.assertIn("BETWEEN DATE '2021-01-01' AND DATE '2021-12-01'", sql)
        self.assertIn("IN (DATE '2021-11-01', DATE '2021-12-01')", sql)
        self.assertIn('"region" = \'202201\'', sql)                        # another attribute, a literal: kept
        (c2,) = am.date_filter_changes(self.MID, self.NEW)
        self.assertEqual(c2["change"], "gained_month")
        sql2, n2 = am.rewrite_date_filters('WHERE "reporting period" = DATE \'2022-01-01\'', c2)
        self.assertEqual((sql2, n2), ('WHERE "reporting period (month)__id" = 202201', 1))

    def test_straight_to_month_id_when_both_arrive(self):
        (c,) = am.date_filter_changes(self.OLD, self.NEW)
        sql, _ = am.rewrite_date_filters('WHERE "reporting period" >= 202101', c)
        self.assertEqual(sql, 'WHERE "reporting period (month)__id" >= 202101')

    def test_bank_rewrite_with_history(self):
        bank = {"model": "M", "questions": [{"id": "Q1", "level": 1, "question": "q",
                                             "sql": 'SELECT 1 FROM {{MODEL}} WHERE "reporting period" = 202201'}]}
        done = am.apply_date_filter_changes(bank, am.date_filter_changes(self.OLD, self.MID), round_no=2, apply=True)
        self.assertEqual(len(done), 1)
        self.assertEqual(bank["questions"][0]["sql_history"][-1]["reason_kind"], "type_change")


class PlanMergeTests(unittest.TestCase):
    REL = {"parent_attribute": "Flag", "child_attribute": "Period", "relationship_table": "facts",
           "type": "one_to_many"}

    def _plan(self, *findings):
        return am.build_plan({"findings": list(findings)}, model_id="MID")

    def _wire(self, fid, *rels):
        return _finding(fid, "relationship", actions=[{"kind": "wire_relationships",
                                                       "args": {"relationships": [dict(r) for r in rels]}}])

    def test_the_same_relationship_from_two_findings_is_written_once(self):
        plan = self._plan(self._wire("J1", self.REL), self._wire("L1", dict(self.REL, parent_attribute="flag")))
        self.assertEqual(plan["problems"], [])
        rels = plan["files"]["ignore/apply/model/specs/relationships.json"]["relationships"]
        self.assertEqual(len(rels), 1)
        (step,) = [st for ph in plan["phases"] for st in ph["steps"] if st["kind"] == "wire_relationships"]
        self.assertEqual(step["finding"], "J1, L1")

    def test_a_different_type_or_direction_is_a_problem(self):
        plan = self._plan(self._wire("J1", self.REL), self._wire("L1", dict(self.REL, type="many_to_many")))
        self.assertTrue(any("keep one" in p for p in plan["problems"]))
        rev = dict(self.REL, parent_attribute="Period", child_attribute="Flag")
        plan = self._plan(self._wire("J1", self.REL), self._wire("L1", rev))
        self.assertTrue(any("reverse" in p for p in plan["problems"]))

    def test_a_covered_finding_emits_no_step(self):
        plan = self._plan(self._wire("J1", self.REL), _finding("L1", "relationship", actions=[], covered_by="J1"))
        kinds = [st["kind"] for ph in plan["phases"] for st in ph["steps"]]
        self.assertNotIn("manual", kinds)
        self.assertEqual(kinds.count("wire_relationships"), 1)

    def test_check_findings_validates_covered_by(self):
        doc = {"findings": [self._wire("J1", self.REL),
                            _finding("L1", "relationship", actions=[], covered_by="NOPE"),
                            _finding("L2", "relationship", covered_by="J1"),
                            _finding("D1", "relationship", status="declined"),
                            _finding("L3", "relationship", actions=[], covered_by="D1")]}
        res = am.check_findings(doc)
        self.assertTrue(any("L1" in p and "isn't a finding" in p for p in res["problems"]))
        self.assertTrue(any("L2" in w and "actions of its own" in w for w in res["warnings"]))
        self.assertTrue(any("L3" in w and "declined" in w for w in res["warnings"]))


class DevOpenItemTests(unittest.TestCase):
    def test_the_bundle_slug_comes_from_the_assessment(self):
        with tempfile.TemporaryDirectory() as d:
            folder = os.path.join(d, "assessments", "sales-c")
            os.makedirs(folder)
            fp = os.path.join(folder, "findings.json")
            self.assertEqual(am.assessment_slug(fp), "sales-c")
            with open(os.path.join(folder, "meta.json"), "w") as f:
                json.dump({"model": "Sales Model C", "slug": "sales-model-c"}, f)
            self.assertEqual(am.assessment_slug(fp), "sales-model-c")
            self.assertIsNone(am.assessment_slug(os.path.join(d, "findings.json")))

    def test_a_lost_relationship_is_resolved_only_when_it_is_back(self):
        lost = {"id": "L-a-b", "source": "join-paths",
                "checks": [{"command": "join-paths", "relationship": ["A", "B"], "expect": "present"}]}
        other = {"id": "J-filter-x", "source": "join-paths", "checks": []}
        doc = {"findings": [lost, other]}
        self.assertEqual(am.resolved_findings(doc, [], [{"parent": "X", "child": "Y"}]),
                         {"resolved": ["J-filter-x"], "still_present": ["L-a-b"]})
        self.assertEqual(am.resolved_findings(doc, [], [{"parent": "a", "child": "b"}])["resolved"],
                         ["L-a-b", "J-filter-x"])
        self.assertEqual(am.resolved_findings(doc, [])["not_checked"], ["L-a-b"])

    def test_a_dependency_whose_change_is_in_the_model_is_met(self):
        dep = _finding("F4", "data_type", status="failed", applied_phases=[2],
                       actions=[{"kind": "change_column_type", "args": {}}])
        self.assertTrue(am._dependency_in_model(dep))
        self.assertFalse(am._dependency_in_model(dict(dep, applied_phases=[])))
        plan = am.build_plan({"findings": [dep, _finding("F6", "data_type", depends_on=["F4"])]}, model_id="M")
        self.assertFalse(any("depends on F4" in w for w in plan["warnings"]))

    def test_the_lint_suggests_computing_the_expression_in_the_subquery(self):
        outer = ('SELECT YEAR(fpd), COUNT(*) FROM (SELECT "customer", MAX("first order date") AS fpd FROM m '
                 'GROUP BY "customer") t GROUP BY 1')
        self.assertIn("subquery's SELECT", am._sql_lint(outer)[0])
        inner = ('SELECT vintage, COUNT(*) FROM (SELECT "customer", YEAR(MAX("first order date")) AS vintage FROM m '
                 'GROUP BY "customer") t GROUP BY vintage')
        self.assertEqual(am._sql_lint(inner), [])

    def test_a_type_change_that_kept_every_value_is_not_probed_value_by_value(self):
        old = {"attributes": [{"name": "Month", "type": "integer", "formula": "f",
                               "profile": {"distinct_values": 12, "min": "202201", "max": "202212"}},
                              {"name": "Code", "type": "integer", "formula": "g",
                               "profile": {"distinct_values": 5, "min": "1", "max": "9"}},
                              {"name": "Same", "type": "text", "formula": "h", "profile": {"distinct_values": 3}}]}
        new = {"attributes": [{"name": "Month", "type": "date", "formula": "f",
                               "profile": {"distinct_values": 12, "min": "2022-01-01", "max": "2022-12-01"}},
                              {"name": "Code", "type": "text", "formula": "g",
                               "profile": {"distinct_values": 6, "min": "01", "max": "09"}},
                              {"name": "Same", "type": "text", "formula": "h", "profile": {"distinct_values": 3}}]}
        out = am.type_only_changes(old, new)
        self.assertEqual(set(out), {"Month", "Code"})
        self.assertEqual(out["Month"]["verdict"], "values kept")
        self.assertNotEqual(out["Code"]["verdict"], "values kept")


class DevOpenItems8To12Tests(unittest.TestCase):
    NEW = DateFilterRewriteTests.NEW
    MID = DateFilterRewriteTests.MID

    def test_a_date_test_in_a_case_with_another_attribute_stays_a_date(self):
        (c,) = am.date_filter_changes(self.MID, self.NEW)
        sql = ('SELECT SUM(CASE WHEN "reporting period" = DATE \'2021-12-01\' AND "region" = \'N\' THEN 1 ELSE 0 END), '
               'SUM(CASE WHEN "reporting period" = DATE \'2021-11-01\' THEN 1 END) FROM m '
               'WHERE "reporting period" = DATE \'2021-12-01\'')
        out, n = am.rewrite_date_filters(sql, c)
        self.assertEqual(n, 2)
        self.assertIn('WHEN "reporting period" = DATE \'2021-12-01\' AND "region"', out)
        self.assertIn('WHEN "reporting period (month)__id" = 202111 THEN', out)
        self.assertTrue(out.endswith('WHERE "reporting period (month)__id" = 202112'))
        (c0,) = am.date_filter_changes(DateFilterRewriteTests.OLD, self.NEW)     # both at once
        out, _ = am.rewrite_date_filters('SUM(CASE WHEN "reporting period" = 202112 AND "region" = \'N\' THEN 1 END)',
                                         c0)
        self.assertIn('"reporting period" = DATE \'2021-12-01\'', out)

    def test_a_modified_lost_relationship_is_checked_as_wired(self):
        f = {"id": "L-a-b", "source": "join-paths",
             "checks": [{"command": "join-paths", "relationship": ["A", "B"], "expect": "present"}],
             "actions": [{"kind": "wire_relationships", "args": {"relationships": [
                 {"parent_attribute": "B", "child_attribute": "A", "type": "one_to_one"}]}}]}
        doc = {"findings": [f]}
        self.assertEqual(am.resolved_findings(doc, [], [{"parent": "b", "child": "a"}])["resolved"], ["L-a-b"])
        self.assertEqual(am.resolved_findings(doc, [], [{"parent": "a", "child": "b"}])["still_present"], ["L-a-b"])

    def test_blank_dates_in_time_attributes_are_reported(self):
        scope = {"attributes": [{"name": "Exit Date", "type": "date", "profile": {"min": "2018-03-01"}},
                                {"name": "Exit Date (year)", "type": "integer", "profile": {"min": "1899"}},
                                {"name": "Exit Date (month)__id", "type": "integer", "profile": {"min": "189912"}},
                                {"name": "Start Date", "type": "date", "profile": {"min": "2018-01-01"}},
                                {"name": "Start Date (year)", "type": "integer", "profile": {"min": "2018"}}]}
        (w,) = am.time_attribute_floor(scope)
        self.assertIn("Exit Date (year)", w)
        self.assertIn("1899", w)

    def test_the_changed_list_is_trimmed_before_probing(self):
        scope = {"attributes": [{"name": "Exit Date", "type": "date"},
                                {"name": "Score", "type": "integer", "profile": {"distinct_values": 420}},
                                {"name": "Band", "type": "integer", "profile": {"distinct_values": 6}}]}
        names = ["Exit Date (year)", "Exit Date (year)__desc", "Exit Date (month)", "Exit Date (month)__id",
                 "Score", "Band", "Band__desc"]
        kept, skipped = am.trim_probe_list(names, scope)
        self.assertEqual(kept, ["Exit Date (year)", "Band"])
        self.assertIn("continuous", skipped["Score"])
        self.assertIn("(year)", skipped["Exit Date (month)"])

    def test_a_phase_of_names_and_descriptions_asks_for_no_republish(self):
        rd = {"kind": "rename_describe", "args": {"items": [
            {"object_type": "attribute", "current_name": "region", "new_name": "Region", "description": "Sales area"},
            {"object_type": "model", "description": "Orders and customers"}]}}
        plan = am.build_plan({"findings": [_finding("D1", "description", actions=[rd])]}, model_id="M")
        (ph,) = [p for p in plan["phases"] if p["phase"] == 6]
        self.assertEqual([a["what"].split(" ")[0] for a in ph["after"]], ["Re-certify"])
        # still republished when the phase has its own reason to
        plan = am.build_plan({"findings": [_finding("D1", "description", republish=True, actions=[rd])]},
                             model_id="M")
        (ph,) = [p for p in plan["phases"] if p["phase"] == 6]
        self.assertEqual([a["what"].split(" ")[0] for a in ph["after"]], ["Republish", "Re-certify"])

    def test_a_patch_to_an_attribute_or_table_asks_for_a_studio_publish(self):
        def after_for(object_kind):
            plan = am.build_plan({"findings": [_finding("P1", "metric_defect", republish=True, actions=[
                {"kind": "patch_model_object", "args": {"kind": object_kind, "object_id": "OID",
                                                        "json_file": "patch.json"}}])]}, model_id="M")
            (ph,) = [p for p in plan["phases"] if any(st["kind"] == "patch_model_object" for st in p["steps"])]
            (step,) = [st for st in ph["steps"] if st["kind"] == "patch_model_object"]
            self.assertEqual(step["object_kind"], object_kind)
            return [a["what"] for a in ph["after"]]

        for object_kind in ("attribute", "table"):
            whats = after_for(object_kind)
            self.assertTrue(whats[0].startswith("Republish"), object_kind)
            self.assertTrue(whats[1].startswith("Publish the model from Studio"), object_kind)
        for object_kind in ("metric", "fact_metric"):
            self.assertFalse(any(w.startswith("Publish the model from Studio") for w in after_for(object_kind)),
                             object_kind)

    def test_a_phase_that_adds_attributes_asks_for_a_studio_publish(self):
        rel = {"parent_attribute": "A", "child_attribute": "B", "relationship_table": "t", "type": "one_to_many"}
        plan = am.build_plan({"findings": [_finding("J1", "relationship", actions=[
            {"kind": "wire_relationships", "args": {"relationships": [rel]}}])]}, model_id="M")
        (ph,) = [p for p in plan["phases"] if any(st["kind"] == "wire_relationships" for st in p["steps"])]
        whats = [a["what"] for a in ph["after"]]
        self.assertTrue(whats[0].startswith("Republish"))
        self.assertTrue(whats[1].startswith("Publish the model from Studio"))
        self.assertTrue(whats[2].startswith("Re-certify"))
        self.assertTrue(ph["after"][1]["confirm"])
