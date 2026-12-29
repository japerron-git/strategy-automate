"""Tests for rename-describe: names and descriptions of attributes and fact metrics, by name, in one
changeset. The PATCH shape ({"information": {"name", "description"}}) matches runs that worked live."""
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
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(__file__))
sys.path.insert(0, os.path.join(ROOT, "skills", "build-mosaic-model", "scripts"))

import build_mosaic as bm  # noqa: E402
from test_build_mosaic_column_types import _Fake, MP  # noqa: E402
from test_build_mosaic_conditional_metric import _Resp  # noqa: E402

MODEL = {"attributes": [{"information": {"objectId": "A1", "name": "Region", "description": "old"}}],
         "factMetrics": [{"information": {"objectId": "F1", "name": "Amount", "description": ""}},
                         {"information": {"objectId": "F2", "name": "Amount (raw)", "description": ""}}]}


def _dies(fn, *a):
    with contextlib.redirect_stderr(io.StringIO()), unittest.TestCase().assertRaises(SystemExit):
        fn(*a)


class ItemTests(unittest.TestCase):
    def test_validation(self):
        ok = bm.rename_describe_items({"items": [{"object_type": "Attribute", "current_name": "Region",
                                                  "description": "d"}]})
        self.assertEqual(ok, [{"object_type": "attribute", "current_name": "Region", "new_name": None,
                               "description": "d"}])
        self.assertEqual(bm.rename_describe_items([{"object_type": "metric", "current_name": "x",
                                                     "description": "d"}])[0]["object_type"], "metric")
        _dies(bm.rename_describe_items, [{"object_type": "derived", "current_name": "x", "description": "d"}])
        _dies(bm.rename_describe_items, [{"object_type": "attribute", "current_name": "x", "description": "d" * 251}])
        _dies(bm.rename_describe_items, [{"object_type": "attribute", "current_name": "x"}])
        _dies(bm.rename_describe_items, {"items": []})


class AppendTests(unittest.TestCase):
    """A sentence added to what an object already says."""

    def _writes(self, model, *items):
        return bm.rename_describe_writes(model, "M1", bm.rename_describe_items(list(items)))

    def _add(self, text="Count it with Region Count.", **kw):
        return {"object_type": "attribute", "current_name": "region", "description": text, "append": True, **kw}

    def test_the_text_there_stays_and_a_rerun_adds_nothing(self):
        for old, new in (("Sales region", "Sales region. Count it with Region Count."), ("", "Count it with Region Count."),
                         ("Sales region.", "Sales region. Count it with Region Count.")):
            model = {"attributes": [{"information": {"objectId": "A1", "name": "Region", "description": old}}]}
            writes, _ = self._writes(model, self._add())
            self.assertEqual(writes[0][2]["information"]["description"], new)
            model["attributes"][0]["information"]["description"] = new
            self.assertEqual(self._writes(model, self._add())[0], [])

    def test_it_goes_after_a_new_description_of_the_same_object(self):
        writes, _ = self._writes(MODEL, self._add(), {"object_type": "attribute", "current_name": "Region", "description": "New."})
        self.assertEqual(writes[0][2]["information"]["description"], "New. Count it with Region Count.")

    def test_a_form_with_a_text_of_its_own_keeps_it(self):
        model = {"attributes": [{"information": {"objectId": "A1", "name": "Region", "description": "Sales region."}, "forms": [
            {"id": "K", "name": "ID", "description": "Region code."}, {"id": "D", "name": "DESC"}]}]}
        writes, notes = self._writes(model, self._add())
        self.assertEqual(writes[0][2]["_form_descriptions"], {"K": "Region code. Count it with Region Count."})
        self.assertTrue(any("added to theirs" in n for n in notes))

    def test_what_gets_too_long_is_refused(self):
        model = {"attributes": [{"information": {"objectId": "A1", "name": "Region", "description": "x" * 240}}]}
        _dies(self._writes, model, self._add())
        _dies(bm.rename_describe_items, [{"object_type": "model", "description": "d", "append": True}])
        _dies(bm.rename_describe_items, [self._add(text="", new_name="Area")])


class WriteTests(unittest.TestCase):
    def test_time_attributes_get_descriptions_and_object_ids_resolve(self):
        # seen 2026-11-18: the connector's month__id / quarter__id are Studio time attributes, smartAttributes of
        # the start date; a PATCH on the time attribute's own id with the description was verified live (probe 4)
        model = {"attributes": [{"information": {"objectId": "A1", "name": "Region", "description": ""}},
                                {"information": {"objectId": "D1", "name": "Start Date", "description": ""},
                                 "smartAttributes": [{"information": {"objectId": "S1", "name": "Month",
                                                                      "subType": "attribute_smart"},
                                                      "smartAttributeType": "month_interval"}]}],
                 "factMetrics": [], "metrics": []}
        for cur in ("month", "month__id", "month (id)", "s1"):
            writes, notes = bm.rename_describe_writes(model, "M1", bm.rename_describe_items(
                [{"object_type": "attribute", "current_name": cur, "description": "Promotion start month."}]))
            self.assertEqual([(w[1], w[2]) for w in writes],
                             [(f"{MP}/attributes/S1", {"information": {"description": "Promotion start month."}})])
            self.assertTrue(any("time attribute ('Month', objectId S1) of date attribute 'Start Date'" in n
                                for n in notes))
        report = bm.rename_describe_report(writes, notes + ["Region: unchanged"], False)
        self.assertEqual(report["skipped"], ["Region: unchanged"])           # only items not written
        self.assertTrue(report["notes"] and all("time attribute" in n for n in report["notes"]))
        self.assertEqual(report["changed"], [writes[0][0]])
        writes, notes = bm.rename_describe_writes(model, "M1", bm.rename_describe_items(   # verified 2026-12-01
            [{"object_type": "attribute", "current_name": "month", "new_name": "Start Month"}]))
        self.assertEqual(writes[0][1], f"{MP}/attributes/S1")
        self.assertEqual(writes[0][2]["information"]["name"], "Start Month")
        writes, _ = bm.rename_describe_writes(model, "M1", bm.rename_describe_items(
            [{"object_type": "attribute", "current_name": "a1", "description": "Sales region."}]))   # by objectId
        self.assertEqual(writes[0][1], f"{MP}/attributes/A1")

    def test_writes_skip_done_and_refuse_collisions(self):
        items = bm.rename_describe_items([
            {"object_type": "attribute", "current_name": "region", "new_name": "Sales Region"},
            {"object_type": "fact_metric", "current_name": "Amount", "description": "Total amount."},
            {"object_type": "fact_metric", "current_name": "Old name", "new_name": "Amount (raw)"},   # already done
            {"object_type": "attribute", "current_name": "Region", "description": "old"}])          # after rename
        writes, notes = bm.rename_describe_writes(MODEL, "M1", items)
        self.assertEqual(writes[0], ("attribute 'Region': rename -> 'Sales Region'", f"{MP}/attributes/A1",
                                     {"information": {"name": "Sales Region", "description": "old"}}))
        self.assertEqual(writes[1][2], {"information": {"name": "Amount", "description": "Total amount."}})
        self.assertEqual(len(writes), 2)
        self.assertIn("Old name: already renamed to 'Amount (raw)'", notes)
        _dies(bm.rename_describe_writes, MODEL, "M1", bm.rename_describe_items(
            [{"object_type": "fact_metric", "current_name": "Amount", "new_name": "Amount (raw)"}]))
        _dies(bm.rename_describe_writes, MODEL, "M1", bm.rename_describe_items(
            [{"object_type": "attribute", "current_name": "Nope", "description": "x"}]))

    def test_connector_form_names_describe_their_attribute(self):
        model = {"attributes": [{"information": {"objectId": "A1", "name": "Site", "description": ""}},
                                {"information": {"objectId": "A2", "name": "Status", "description": ""}}],
                 "factMetrics": [{"information": {"objectId": "F1", "name": "Amount", "description": ""}}]}
        writes, notes = bm.rename_describe_writes(model, "M1", bm.rename_describe_items([
            {"object_type": "attribute", "current_name": "site__latitude", "description": "Site: code, lat, long."},
            {"object_type": "attribute", "current_name": "Site (longitude)", "description": "Site: code, lat, long."},
            {"object_type": "attribute", "current_name": "status__code", "description": "Status code."}]))
        self.assertEqual([(w[1], w[2]["information"]["description"]) for w in writes],
                         [(f"{MP}/attributes/A1", "Site: code, lat, long."), (f"{MP}/attributes/A2", "Status code.")])
        self.assertTrue(any("form" in n and "'Site'" in n for n in notes))

    def test_all_problems_are_reported_before_any_write(self):
        model = {"attributes": [{"information": {"objectId": "A1", "name": "Site", "description": ""}}],
                 "factMetrics": [{"information": {"objectId": "F1", "name": "Amount", "description": ""}}]}
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            bm.rename_describe_writes(model, "M1", bm.rename_describe_items([
                {"object_type": "attribute", "current_name": "site__latitude", "new_name": "Lat"},     # form rename
                {"object_type": "attribute", "current_name": "Nope", "description": "x"},             # unknown
                {"object_type": "attribute", "current_name": "Amount", "description": "x"},           # wrong type
                {"object_type": "attribute", "current_name": "Site", "description": "a"},
                {"object_type": "attribute", "current_name": "site (code)", "description": "b"}]))    # conflict
        text = err.getvalue()
        self.assertIn("4 of 5 item(s)", text)
        for part in ("forms can't be renamed", "'Nope' not found", "set object_type to fact_metric",
                     "two different descriptions"):
            self.assertIn(part, text)

    def test_describe_by_new_name_after_rename_in_same_spec(self):
        writes, _ = bm.rename_describe_writes(MODEL, "M1", bm.rename_describe_items([
            {"object_type": "attribute", "current_name": "Region", "new_name": "Sales Region"},
            {"object_type": "attribute", "current_name": "Sales Region", "description": "Where it sold."}]))
        self.assertEqual(writes[0][2], {"information": {"name": "Sales Region", "description": "Where it sold."}})

    def test_flow_one_changeset_and_dry_run(self):
        d = tempfile.mkdtemp()
        spec = os.path.join(d, "spec.json")
        self.addCleanup(lambda: (os.remove(spec), os.rmdir(d)))
        with open(spec, "w", encoding="utf-8") as f:
            json.dump({"items": [{"object_type": "attribute", "current_name": "Region", "description": "new"}]}, f)
        routes = {("POST", f"{MP}/export"): _Resp(200, {"model": [MODEL]}),
                  ("PATCH", f"{MP}/attributes/A1"): _Resp(200, {}),
                  ("POST", "/api/model/changesets"): _Resp(201, {"id": "CS1"}),
                  ("POST", "/api/model/changesets/CS1/commit"): _Resp(204),
                  ("DELETE", "/api/model/changesets/CS1"): _Resp(204)}
        for dry in (True, False):
            fake = _Fake(routes)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                bm.cmd_rename_describe(fake, types.SimpleNamespace(model_id="M1", spec=spec, dry_run=dry))
            writes = [(m, p) for m, p, _, _ in fake.calls if m in ("PATCH", "DELETE") or "changesets" in p]
            self.assertEqual(writes, [] if dry else [("POST", "/api/model/changesets"), ("PATCH", f"{MP}/attributes/A1"),
                                                      ("POST", "/api/model/changesets/CS1/commit")])
            self.assertEqual(json.loads(out.getvalue())["changed"], ["attribute 'Region': description"])


class MetricSettingTests(unittest.TestCase):
    def test_settings_are_never_sent_back(self):
        """The server stores the settings it is sent as the metric's own, inherited or not (seen live 2026-12-23)."""
        body = bm._full_put_body({"information": {"name": "Rate"}, "expression": {"tokens": []}, "pushDownBehavior": "automatic",
                                  "advancedProperties": {"vldbProperties": {}}}, {"description": "d"})
        self.assertEqual(body, {"information": {"name": "Rate", "description": "d"}, "expression": {"tokens": []}})


class DerivedMetricTests(unittest.TestCase):
    """A derived metric's description: read with its expression as tokens, PUT back whole (verified live)."""

    def test_derived_metric_written_with_a_full_put(self):
        d = tempfile.mkdtemp()
        spec = os.path.join(d, "spec.json")
        self.addCleanup(lambda: (os.remove(spec), os.rmdir(d)))
        with open(spec, "w", encoding="utf-8") as f:
            json.dump({"items": [{"object_type": "metric", "current_name": "Order value (once per order)",
                                  "description": "new text"}]}, f)
        model = {**MODEL, "metrics": [{"information": {"objectId": "D1", "name": "Order value (once per order)",
                                                       "description": "old text"}}]}
        body = {"information": {"objectId": "D1", "name": "Order value (once per order)", "description": "old text",
                                "subType": "metric"},
                "expression": {"tokens": [{"value": "Sum"}], "text": "Sum(Max({x}))"}, "format": {"x": 1}}
        routes = {("POST", f"{MP}/export"): _Resp(200, {"model": [model]}),
                  ("GET", f"{MP}/metrics/D1"): _Resp(200, body),
                  ("PUT", f"{MP}/metrics/D1"): _Resp(200, {}),
                  ("POST", "/api/model/changesets"): _Resp(201, {"id": "CS1"}),
                  ("POST", "/api/model/changesets/CS1/commit"): _Resp(204),
                  ("DELETE", "/api/model/changesets/CS1"): _Resp(204)}
        fake = _Fake(routes)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            bm.cmd_rename_describe(fake, types.SimpleNamespace(model_id="M1", spec=spec, dry_run=False))
        calls = [(m, p) for m, p, _, _ in fake.calls if p.endswith("/metrics/D1")]
        self.assertEqual(calls, [("GET", f"{MP}/metrics/D1"), ("PUT", f"{MP}/metrics/D1")])
        get = next(c for c in fake.calls if c[0] == "GET" and c[1].endswith("/metrics/D1"))
        self.assertEqual(get[2]["params"], {"showExpressionAs": "tokens"})
        put_call = next(c for c in fake.calls if c[0] == "PUT")
        self.assertEqual(put_call[3], "CS1")                              # inside the changeset
        put = put_call[2]["json"]
        self.assertEqual(put["information"]["description"], "new text")
        self.assertEqual(put["expression"], body["expression"])          # the expression goes back unchanged
        self.assertEqual(put["format"], body["format"])
        self.assertNotIn("_full_put", json.dumps(put))


class ModelDescriptionTests(unittest.TestCase):
    """The model's own description: a PATCH of the data model (verified live)."""

    def test_model_item(self):
        items = bm.rename_describe_items([{"object_type": "model", "description": "Loan performance by month"},
                                          {"object_type": "attribute", "current_name": "Region", "description": "d"}])
        model = {**MODEL, "information": {"description": "old"}}
        writes, _ = bm.rename_describe_writes(model, "M1", items)
        self.assertEqual(writes[0], ("model: description", "/api/model/dataModels/M1",
                                     {"information": {"description": "Loan performance by month"}}))
        self.assertEqual(len(writes), 2)
        same = {**MODEL, "information": {"description": "Loan performance by month"}}
        w2, notes = bm.rename_describe_writes(same, "M1", items[:1])
        self.assertEqual((w2, notes), ([], ["model description: unchanged"]))
        _dies(bm.rename_describe_items, [{"object_type": "model", "new_name": "x", "description": "d"}])
        _dies(bm.rename_describe_items, [{"object_type": "model"}])


if __name__ == "__main__":
    unittest.main()
