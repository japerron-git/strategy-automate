"""The health check: what each of the assessment's checks shows becomes one finding per pattern, what is no defect is only noted,
low ones are capped, decisions survive a second run, and every proposed change can be planned. Retail names; nothing touches the
network.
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
import re
import sys
import tempfile
import unittest
import unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skills", "strategy-model-assessment", "scripts"))
sys.path.insert(0, os.path.join(ROOT, "skills", "build-mosaic-model", "scripts"))

import assess_model as am  # noqa: E402
import health  # noqa: E402

ZERO = "its formula (x): a constant times a blank reads 0: groups where the other side is blank read 0"


def _attr(name, distinct=5, typ="varchar", description="What it is.", values=None):
    return {"name": name, "type": typ, "description": description, "profile": {"distinct_values": float(distinct), "values": values or []}}


SCOPE = {"model": "Store Sales", "project": "retail", "anchor": {"metric": "orders"},
         "attributes": [_attr("store", 200), _attr("store name", 150), _attr("on sale", 2, "bigint", "Y when it is on sale, N otherwise.", ["0", "1"]),
                        _attr("order date", 300, "date"), _attr("ship date", 300), _attr("order month", 12, "bigint")],
         "metrics": [{"name": "return rate", "formula": "({Returned Units}/Units)*100", "description": "d"},
                     {"name": "net margin", "formula": "(({Sales}-{Cost})/{Sales})*100", "description": "d"},
                     {"name": "orders", "formula": "count(orders.id)", "description": "d"}],
         "notes": {}, "maturity": {}, "facts": [], "export_checks": {}}
EXPORT = {"model": {"attributes": [{"information": {"name": n}} for n in ("Store", "Store Name", "On Sale", "Order Date", "Ship Date", "Order Month")],
                    "metrics": [{"information": {"name": n}} for n in ("Return Rate", "Net Margin")],
                    "factMetrics": [{"information": {"name": "Orders"}}]}}


def _probes(**issues):
    return {"metrics": [{"name": n.replace("_", " "), "issues": v} for n, v in issues.items()], "attributes": [], "findings": [], "gaps": [],
            "notes": []}


def _all(scope=None, export=EXPORT, **results):
    return health.combine(copy.deepcopy(scope or SCOPE), {"probes": _probes(), **results}, export)


def _by_id(got):
    return {f["id"]: f for f in got["findings"]}


class ConversionTests(unittest.TestCase):
    def test_one_finding_for_the_same_defect_in_several_metrics(self):
        f = _by_id(_all(probes=_probes(return_rate=[ZERO], net_margin=[ZERO])))["M-blank-zero"]
        self.assertEqual([a["args"] for a in f["actions"]], [{"name": "Return Rate", "formula": "[Returned Units] / (ZeroToNull([Units]) / 100)",
                                                             "join": "outer", "replace": True}])
        self.assertIn("by hand, because the formula has more in it: net margin", f["recommendation"])
        self.assertTrue(f["title"].startswith("2 metrics"))

    def test_a_wrong_zero_that_was_read_is_told_apart_from_one_the_formula_allows(self):
        class Runner:
            asked: list = []

            def call(self, tool, args):
                self.asked.append(args["query"])
                body = "| g | r0 | b0 | r1 | b1 |\n| --- | --- | --- | --- | --- |\n| 0 | 0 |  | 5 | 9 |\n| 1 | 0 | 7 | 0 | 9 |"
                if len(self.asked) > 1:
                    body = "| g | r0 | b0 |\n| --- | --- | --- |\n| x | 5 | 9 |"
                return {"content": [{"type": "text", "text": body}]}
        scope = copy.deepcopy(SCOPE)
        scope["metrics"] += [{"name": "units", "formula": "sum(orders.units)"}, {"name": "sales", "formula": "sum(orders.sales)"}]
        probes = _probes(return_rate=[ZERO], net_margin=[ZERO])
        zeros = health.ratio_zeros(Runner(), "retail", scope, probes)
        self.assertEqual(zeros, {"return rate": {"attribute": "on sale", "over": "units", "groups": ["0"]}})       # 0 over 7 is a real 0
        f = _by_id(_all(scope, probes=probes, zeros=zeros))["M-blank-zero"]
        self.assertEqual(f["impact"], "medium")
        self.assertIn("(seen: return rate)", f["title"])
        self.assertIn("no wrong 0 seen: net margin", f["evidence"]["observed"])
        self.assertEqual(_by_id(_all(scope, probes=probes))["M-blank-zero"]["impact"], "low")

    def test_only_a_plain_ratio_is_rewritten(self):
        for text, want in (("({A b}/{C d})*100", ("A b", "C d")), ("100 * ({A b} / Units)", ("A b", "Units")), ("{A b}/({C d}*100)", None),
                           ("(({A b}-{C d})/{A b})*100", None), ("(Sum({A b})/Sum({C d}))*100", None), ("({A b}/{C d})*1000", None), ("", None)):
            self.assertEqual(health._ratio(text), want, text)

    def test_every_message_the_probe_writes_about_a_metric_has_a_place(self):
        source = ""
        for skill, name in (("strategy-model-assessment", "assess_model.py"), ("build-mosaic-model", "build_mosaic.py")):
            with open(os.path.join(ROOT, "skills", skill, "scripts", name), encoding="utf-8") as f:
                source += re.sub(r'"\s*\n\s*f?"', "", f.read())          # a message is written over several lines
        for words, _ in health.METRIC_ISSUES:
            self.assertTrue(words in source, f"no command says '{words}' any more")

    def test_a_remark_that_is_no_defect_is_noted_not_raised(self):
        got = _all(probes=_probes(orders=["wrapping changes its value: SUM gives 5, CAST(SUM(...)) gives 0", "something new"]),
                   roles={"candidates": [{"name": "on sale", "object": "metric", "role": "both", "reason": "a 0/1 flag"}]})
        self.assertFalse([f for f in got["findings"] if f["id"][0] in "MC"])
        self.assertEqual(len([n for n in got["noted"] if "'orders'" in n or "0/1 flag" in n]), 3)

    def test_roles_that_make_a_number_wrong_are_findings(self):
        got = _by_id(_all(roles={"candidates": [{"name": "unit price", "object": "metric", "role": "average", "reason": "an average",
                                                 "suggested_actions": [{"kind": "x", "args": {"name": "<a name>"}}]}]}))
        self.assertEqual((got["C-average"]["impact"], got["C-average"]["actions"]), ("high", []))       # placeholders never reach a plan

    def test_two_checks_raising_the_same_finding_give_one(self):
        same = am.integrity_finding("R-invalid-relationships", "t", "relationship", "o", "r", round_no=1, impact="medium", source="x")
        got = _all(probes=dict(_probes(), findings=[same]), join_paths={"findings": [copy.deepcopy(same)]})
        self.assertEqual([f["id"] for f in got["findings"]].count("R-invalid-relationships"), 1)

    def test_descriptions_that_say_y_and_names_that_repeat(self):
        got = _by_id(_all())
        self.assertEqual(got["D-yes-no"]["actions"][0]["args"]["items"][0]["description"], "1 when it is on sale, 0 otherwise.")
        item = got["D-same-name"]["actions"][0]["args"]["items"][0]
        self.assertEqual((item["current_name"], item["append"], item["description"]),
                         ("Store Name", True, "Not unique: use Store to tell them apart."))

    def test_dates_stored_as_text_or_numbers(self):
        def date(name, **more):
            return {"id": f"T-{name}", "kind": "time_attributes", "attribute": name, "reason": "", "intervals": ["year", "month"], **more}
        got = _by_id(_all(lookups={"lookups": [date("order date"), date("ship date", convert={"type": "date", "date_format": "yyyy-MM-dd"}),
                                               date("order month", convert={"type": "date", "date_format": "yyyyMM"})]}))
        self.assertEqual(got["T-text-dates"]["actions"][0]["args"], {"column": "Ship Date", "type": "date", "date_format": "yyyy-MM-dd"})
        self.assertEqual(got["T-number-dates"]["actions"][0]["args"]["column"], "Order Month")
        self.assertEqual(got["T-no-calendar"]["actions"][0]["args"]["attribute"], "Order Date")

    def test_codes_with_a_name_beside_them_are_no_finding(self):
        items = [{"id": "X", "kind": "code_lookup", "attribute": a, "reason": ""} for a in ("store", "channel")]
        got = _all(lookups={"lookups": items})
        self.assertIn("1 attribute(s)", _by_id(got)["L-codes"]["title"])
        self.assertIn("channel", _by_id(got)["L-codes"]["evidence"]["observed"])

    def test_low_ones_are_capped_and_counted(self):
        many = [am.integrity_finding(f"Z-{i}", "t", "x", "o", "r", round_no=1, impact="low", source="x") for i in range(9)]
        got = _all(probes=dict(_probes(), findings=many))
        self.assertEqual(len([f for f in got["findings"] if f["impact"] == "low"]), health.LOW_KEPT)
        self.assertEqual(len(got["left_out"]), 9 - health.LOW_KEPT)

    def test_everything_it_proposes_can_be_planned(self):
        got = _all(probes=_probes(return_rate=[ZERO]), lookups={"lookups": [
            {"kind": "time_attributes", "attribute": "ship date", "reason": "", "intervals": ["year"],
             "convert": {"type": "date", "date_format": "yyyy-MM-dd"}},
            {"kind": "time_attributes", "attribute": "order date", "reason": "", "intervals": ["year"]}]})
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "findings.json")
            am._write_json(path, {"version": 1, "model": "Store Sales", "findings": [dict(f, status="approved") for f in got["findings"]]})
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = am.main(["plan", "--findings", path, "--out", os.path.join(d, "plan.json"), "--bundle-dir", os.path.join(d, "b")])
            self.assertEqual((code, json.loads(out.getvalue())["problems"]), (0, []))


class RunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def _run(self, *more, stage=None, outputs=None):
        given = {"scope": SCOPE, "probes": _probes(return_rate=[ZERO]), **(outputs or {})}

        def write(argv, out, runner):
            runner.call("query", {"query": "SELECT 1"})
            am._write_json(out, given.get(os.path.basename(out)[:-5], {}))
        with unittest.mock.patch.object(health, "run_stage", stage or write), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = health.main(["--project", "retail", "--model", "Store Sales", "--dir", self.dir, "--no-export", "--no-workbook", *more],
                               runner_factory=lambda: unittest.mock.Mock(spec=["call"]))
        return code, out.getvalue(), err.getvalue()

    def _load(self, name):
        with open(os.path.join(self.dir, name), encoding="utf-8") as f:
            return json.load(f)

    def test_every_stage_is_a_command_the_engine_knows(self):
        for name, out, argv in health.stages("p", "m", self.dir, "e.json", "x = 1"):
            self.assertEqual(am.build_parser().parse_args([*argv, "--out", out]).cmd.replace("-", "_").rstrip("s"), name.rstrip("s"))

    def test_queries_are_counted_and_the_summary_says_what_was_not_checked(self):
        code, out, _ = self._run()
        self.assertEqual((code, self._load("health.json")["queries"]), (0, 6))
        self.assertIn("6 calls to the connector", out)
        self.assertIn("Not checked", out)
        self.assertEqual(self._load("meta.json")["depth"], "health")

    def test_a_second_run_keeps_decisions_and_drops_what_is_gone(self):
        self._run()
        doc = self._load("findings.json")
        kept = next(f for f in doc["findings"] if f["id"] == "M-blank-zero")
        kept.update(status="declined", decision_note="on purpose")
        am._write_json(os.path.join(self.dir, "findings.json"), doc)
        self._run(outputs={"scope": dict(SCOPE, attributes=[]), "probes": _probes()})
        after = {f["id"]: f for f in self._load("findings.json")["findings"]}
        self.assertEqual({k: (f["status"], f["decision_note"]) for k, f in after.items()}, {"M-blank-zero": ("declined", "on purpose")})

    def test_a_check_that_fails_stops_it_with_one_line(self):
        def fails(argv, out, runner):
            raise health.Halt(2, "the check 'scope' failed")
        code, _, err = self._run(stage=fails)
        self.assertEqual(code, 2)
        self.assertIn("the check 'scope' failed", err)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "findings.json")))

    def test_the_estimate_asks_nothing_after_the_scope(self):
        code, out, _ = self._run("--estimate")
        self.assertEqual((code, os.listdir(self.dir)), (0, ["scope.json"]))
        self.assertIn("The scope took 1 calls", out)
        self.assertRegex(out, r"at least [1-9]\d* more")

    def test_replay_mode_says_which_replies_are_missing(self):
        with tempfile.TemporaryDirectory() as replies, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code = health.main(["--project", "p", "--model", "m", "--dir", self.dir, "--replies", replies])
            self.assertTrue(os.path.exists(os.path.join(replies, "pending.json")))
        self.assertEqual(code, 3)
        self.assertIn("replies are missing", err.getvalue())


if __name__ == "__main__":
    unittest.main()
