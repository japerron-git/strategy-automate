"""Item 94: a model enabled for AI has its own, generated descriptions, and get_semantics shows those. The engine
detects them, writes the model's texts there and reads them back. Shapes as seen live 2026-12-23. Offline."""
import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(ROOT, "skills", "build-mosaic-model", "scripts"),
          os.path.join(ROOT, "skills", "strategy-model-assessment", "scripts"),
          os.path.join(ROOT, "skills", "strategy-platform", "scripts"), os.path.join(ROOT, "tests")):
    sys.path.insert(0, p)

import assess_model as am  # noqa: E402
import build_mosaic as bm  # noqa: E402
from test_build_mosaic_conditional_metric import _Resp  # noqa: E402

MODEL = {"attributes": [{"information": {"objectId": "A1", "name": "Region", "description": "Sales region, not the buyer's."},
                         "forms": [{"id": "F1"}, {"id": "F2", "description": "Region name."}],
                         "smartAttributes": [{"information": {"objectId": "S1", "name": "Region Month",
                                                              "description": "Month."}}]}],
         "factMetrics": [{"information": {"objectId": "M1", "name": "Orders", "description": "Orders, returns included."}},
                         {"information": {"objectId": "M2", "name": "Returns", "description": ""}}]}


def _ai():
    return {"id": "MID", "desc": "generated", "objects": [
        {"id": "A1", "name": "Region", "type": "attribute", "descType": "default",
         "forms": [{"id": "F1", "name": "ID", "desc": "Stores an identifier."}, {"id": "F2", "name": "Name", "desc": "Stores a name."}]},
        {"id": "M1", "name": "Orders", "type": "metric", "desc": "Represents the number of orders."},
        {"id": "M2", "name": "Returns", "type": "metric", "desc": "Represents the number of returns."}]}


class _Tenant:
    """Keeps the AI descriptions: a PATCH changes only what it names, unless `refuse` or `ignore`."""

    def __init__(self, ai=None, refuse=False, ignore=()):
        self.ai, self.refuse, self.ignore, self.patches = ai, refuse, ignore, []

    def login(self, **k):
        pass

    def post(self, path, **k):
        return _Resp(200, {"model": [MODEL]})

    def get(self, path, **k):
        assert path == "/api/cubes/MID/aiDescriptions", path
        return _Resp(200, json.loads(json.dumps(self.ai))) if self.ai else _Resp(404, {"message": "not enabled"})

    def patch(self, path, json=None, **k):
        assert path == "/api/cubes/MID/aiDescriptions", path
        self.patches.append(json)
        if self.refuse:
            return _Resp(500, {"message": "refused"})
        for new in json["objects"]:
            if new["name"] in self.ignore:
                continue
            old = next(o for o in self.ai["objects"] if o["id"] == new["id"])
            if "forms" in new:
                for f in new["forms"]:
                    next(x for x in old["forms"] if x["id"] == f["id"])["desc"] = f["desc"]
            else:
                old["desc"] = new["desc"]
        return _Resp(204)


def _run(tenant, **kw):
    args = types.SimpleNamespace(**{"model_id": "MID", "from_model": False, "restore": None, "object": [], "before_out": None,
                                    "out": None, "dry_run": False, **kw})
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        try:
            bm.cmd_ai_descriptions(tenant, args)
        except SystemExit as e:
            return {"exit": str(e), **(json.loads(out.getvalue()) if out.getvalue() else {})}
    return json.loads(out.getvalue())


class CommandTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.saved = os.path.join(d.name, "before.json")

    def test_the_models_own_texts_replace_the_generated_ones(self):
        t = _Tenant(_ai())
        got = _run(t, from_model=True, before_out=self.saved)
        self.assertEqual((got["ok"], got["written"], got["not_listed"]), (True, ["Region", "Orders"], ["Region Month"]))
        self.assertEqual([f["desc"] for f in t.ai["objects"][0]["forms"]],
                         ["Sales region, not the buyer's.", "Region name."])   # a form's own text wins
        self.assertEqual(t.ai["objects"][2]["desc"], "Represents the number of returns.")   # nothing of its own: kept
        again = _run(t, from_model=True, before_out=self.saved)
        self.assertEqual((again["written"], again["unchanged"], len(t.patches)), ([], 2, 1))
        t.ai["objects"][1]["desc"] = "Generated again."
        self.assertNotEqual(_run(t, from_model=True, before_out=self.saved)["before"], self.saved)
        with open(self.saved, encoding="utf-8") as f:
            self.assertEqual(json.load(f), _ai())                               # the first copy stays

    def test_the_saved_copy_puts_the_generated_texts_back(self):
        t = _Tenant(_ai())
        _run(t, from_model=True, before_out=self.saved)
        self.assertEqual(_run(t, restore=self.saved)["written"], ["Region", "Orders"])
        self.assertEqual(t.ai, _ai())

    def test_the_saved_copy_puts_a_blank_text_back_too(self):
        """A blank AI description is a text the service keeps (seen live 2026-12-30)."""
        was = _ai()
        was["objects"][0]["forms"][0]["desc"] = was["objects"][1]["desc"] = ""
        t = _Tenant(json.loads(json.dumps(was)))
        _run(t, from_model=True, before_out=self.saved)
        self.assertEqual(t.ai["objects"][1]["desc"], "Orders, returns included.")
        self.assertEqual(_run(t, restore=self.saved)["written"], ["Region", "Orders"])
        self.assertEqual(t.ai, was)
        self.assertEqual(_run(t, restore=self.saved)["unchanged"], 3)

    def test_a_description_set_to_blank_is_blank_in_both(self):
        for name, oid, kind in (("Orders", "M1", "fact_metric"), ("Region", "A1", "attribute")):
            wanted: dict = {}
            model = json.loads(json.dumps(MODEL))
            model["attributes"][0]["forms"][1].pop("description")
            bm.rename_describe_writes(model, "MID", [{"object_type": kind, "current_name": name, "new_name": None, "description": ""}], wanted)
            t = _Tenant(_ai())
            self.assertEqual(bm.write_ai_descriptions(t, "MID", wanted)["written"], [name])
            self.assertEqual(bm._ai_texts(next(o for o in t.ai["objects"] if o["id"] == oid)), [])

    def test_an_attribute_described_only_on_a_form_blanks_nothing(self):
        model = {"attributes": [{"information": {"objectId": "A1", "name": "Region", "description": ""},
                                 "forms": [{"id": "F1"}, {"id": "F2", "description": "Region name."}]}]}
        t = _Tenant(_ai())
        bm.write_ai_descriptions(t, "MID", bm.own_descriptions(model))
        self.assertEqual([f["desc"] for f in t.ai["objects"][0]["forms"]], ["Stores an identifier.", "Region name."])

    def test_one_object_a_dry_run_and_the_copy_it_asks_for(self):
        t = _Tenant(_ai())
        self.assertEqual(_run(t, from_model=True, dry_run=True, object=["orders"])["would_write"], ["Orders"])
        self.assertIn("exit", _run(t, from_model=True))                       # no --before-out
        self.assertIn("exit", _run(t, from_model=True, dry_run=True, object=["nope"]))
        self.assertEqual(t.patches, [])

    def test_a_write_that_does_not_land_is_reported(self):
        for t in (_Tenant(_ai(), refuse=True), _Tenant(_ai(), ignore=("Orders", "Region"))):
            got = _run(t, from_model=True, before_out=self.saved)
            self.assertEqual((got["ok"], got["failed"], got["written"]), (False, ["Region", "Orders"], []))
            self.assertIn("exit", got)

    def test_a_model_not_enabled_for_ai_has_nothing_to_write(self):
        blank = {"objects": [{"id": "M1", "name": "Orders", "type": "metric"}]}
        for ai in (None, blank):
            self.assertFalse(_run(_Tenant(ai), from_model=True, before_out=self.saved)["enabled"])
            self.assertFalse(_run(_Tenant(ai))["enabled"])
        self.assertEqual(_run(_Tenant(_ai()))["descriptions"]["Region"], "Stores an identifier.")

    def test_rename_describe_writes_both(self):
        spec = self.saved
        with open(spec, "w", encoding="utf-8") as f:
            json.dump({"items": [{"object_type": "fact_metric", "current_name": "Orders", "description": "Read with SUM() only."},
                                 {"object_type": "attribute", "current_name": "Region",
                                  "description": "Sales region, not the buyer's."}]}, f)
        done = []
        keep = bm._patch_in_changeset
        self.addCleanup(setattr, bm, "_patch_in_changeset", keep)
        bm._patch_in_changeset = lambda m, writes, label: done.append(len(writes))
        for refuse, dry in ((False, True), (True, False), (False, False)):
            t, out, err = _Tenant(_ai(), refuse=refuse), io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                bm.cmd_rename_describe(t, types.SimpleNamespace(model_id="MID", spec=spec, dry_run=dry))
            got = json.loads(out.getvalue())["ai_descriptions"]
            if dry:
                self.assertEqual((sorted(got["would_write"]), t.patches), (["Orders", "Region"], []))
            elif refuse:
                self.assertEqual((sorted(got["failed"]), "WARN" in err.getvalue()), (["Orders", "Region"], True))
            else:   # the unchanged attribute too: its generated text is still there
                self.assertEqual(sorted(got["written"]), ["Orders", "Region"])
        self.assertEqual(len(done), 2)


class DetectionTests(unittest.TestCase):
    ROWS = [{"Column": "orders", "Comment": json.dumps({"description": "Orders, returns included.\\ncount(ORDERS.ID)", "factMetric": True})},
            {"Column": "gap", "Comment": json.dumps({"description": "Orders over plan.\n{Orders} - {Plan}"})},
            {"Column": "plan", "Comment": json.dumps({"description": "sum(PLAN.ORDERS)", "factMetric": True})},
            {"Column": "region", "Comment": json.dumps({"description": "Sales region (EMEA, APAC).", "attributeName": "Region"})}]

    def test_the_comments_hold_the_text_and_the_formula(self):
        got = am.column_comments(self.ROWS)
        self.assertEqual(got["orders"], {"description": "Orders, returns included.", "formula": "count(ORDERS.ID)"})
        self.assertEqual(got["gap"], {"description": "Orders over plan.", "formula": "{Orders} - {Plan}"})
        self.assertEqual(got["plan"], {"description": "", "formula": "sum(PLAN.ORDERS)"})
        self.assertEqual(got["region"], {"description": "Sales region (EMEA, APAC).", "formula": ""})

    def _scope(self, formula):
        text = ("## Schema: Retail. Table: Orders\n### Attributes\n- **region** (varchar): Stores the region.\n### Metrics\n"
                f"- **orders** (bigint): Indicates whether an order was placed.\n{formula}")
        calls = []

        def call(tool, arguments):
            calls.append(arguments.get("query") or tool)
            if tool == "get_semantics":
                return {"content": [{"type": "text", "text": text}]}
            if arguments["query"].startswith("SHOW COLUMNS"):
                rows = "\n".join(f"| {r['Column']} | x |  | {r['Comment']} |" for r in self.ROWS)
                return {"content": [{"type": "text", "text": f"| Column | Type | Extra | Comment |\n| --- | --- | --- | --- |\n{rows}\n"}]}
            return {"isError": True, "content": [{"type": "text", "text": "no data"}]}
        return am.scope_model(types.SimpleNamespace(call=call), "P", "Orders", reach=False), calls

    def test_scope_without_an_export_finds_the_generated_texts_and_the_formulas(self):
        scope, _ = self._scope("")
        self.assertEqual((scope["metrics"][0]["formula"], scope["metrics"][0]["formula_source"]),
                         ("count(ORDERS.ID)", "show_columns"))
        self.assertNotIn("no_formulas", scope["notes"])
        got = scope["notes"]["semantics_descriptions"]
        self.assertEqual((got["compared"], got["verbatim"], got["described_as_flag"]), (2, 0, ["orders"]))
        self.assertTrue(am.rewrites_descriptions(scope))

    def test_a_model_that_shows_its_formulas_is_asked_nothing_more(self):
        scope, calls = self._scope("count(ORDERS.ID)\n")
        self.assertFalse([c for c in calls if c.startswith("SHOW COLUMNS")])
        self.assertNotIn("semantics_descriptions", scope["notes"])

    def test_a_flag_the_model_calls_a_flag_is_none(self):
        m = [{"name": "late", "formula": "sum(T.LATE)", "description": "Indicates whether the order is late."}]
        self.assertEqual(am.described_as_flags(m, {}), ["late"])
        self.assertEqual(am.described_as_flags(m, {"late": ["late flag, 1 or 0."]}), [])
        self.assertEqual(am.described_as_flags([{**m[0], "formula": "max(T.LATE)"}], {}), [])

    def test_what_an_object_is_for_is_no_caveat(self):
        for hint in ("Use for hires by month.", "Use this for revenue per order and for all totals."):
            self.assertEqual(am.caveat_sentences(hint), [], hint)
        for caveat in ("Use for totals only.", "Use AVG().", "Use Net Sales instead.", "Excludes returns."):
            self.assertEqual(am.caveat_sentences(caveat), [caveat])


class PlanTests(unittest.TestCase):
    def _plan(self, *actions):
        scope = {"metrics": [{"name": "orders", "formula": "count(ORDERS.ID)"}],
                 "notes": {"semantics_descriptions": {"compared": 10, "verbatim": 0}}}
        return am.build_plan({"model": "Retail", "findings": [
            {"id": f"F{i}", "title": "t", "category": "description", "status": "approved", "tests": ["Q001"],
             "impact": "high", "effort": "small", "actions": [a]}
            for i, a in enumerate(actions, 1)]}, model_id="MID", scope=scope)

    def test_the_action_runs_in_phase_6_with_a_copy_to_restore(self):
        plan = self._plan({"kind": "write_ai_descriptions", "args": {}},
                          {"kind": "write_ai_descriptions", "args": {"objects": ["Orders"]}})
        self.assertEqual(plan["problems"], [])
        ph = plan["phases"][0]
        self.assertEqual((ph["phase"], len(ph["steps"])), (6, 2))
        self.assertEqual(ph["steps"][0]["apply"]["argv"][2:6], ["ai-descriptions", "--model-id", "MID", "--from-model"])
        self.assertIn("--before-out", ph["steps"][0]["apply"]["argv"])
        self.assertEqual(ph["steps"][1]["dry_run"]["argv"][6:], ["--object", "Orders", "--dry-run"])
        self.assertFalse(any("Republish" in a["what"] for a in ph["after"]))
        self.assertEqual(am.planned_structural_actions(plan, [6]), [])

    def test_a_description_change_says_where_it_shows(self):
        change = {"kind": "rename_describe", "args": {"items": [
            {"object_type": "fact_metric", "current_name": "Orders", "description": "Excludes returns."}]}}
        warned = [w for w in self._plan(change)["warnings"] if "generated text" in w]
        self.assertEqual((len(warned), "write_ai_descriptions" in warned[0]), (1, True))
        both = [w for w in self._plan(change, {"kind": "write_ai_descriptions", "args": {}})["warnings"] if "generated text" in w]
        self.assertNotIn("write_ai_descriptions", both[0])


if __name__ == "__main__":
    unittest.main()
