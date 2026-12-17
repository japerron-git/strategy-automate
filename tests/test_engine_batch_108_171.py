"""Items 108-171: planning and applying changes. merge-attributes moves everything an attribute holds before deleting
it; relationships can change type; a phase's steps run in an order that lets them work; what a phase did is compared
with what it meant to do; questions can be added and edited."""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _hermetic  # noqa: E402,F401  (scrub MSTR_*/proxy env, private secret store)

import copy
import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skills", "build-mosaic-model", "scripts"))
sys.path.insert(0, os.path.join(ROOT, "skills", "strategy-model-assessment", "scripts"))

import assess_model as am  # noqa: E402
import build_mosaic as bm  # noqa: E402
from test_build_mosaic_round2 import Resp, calls, make_m  # noqa: E402

ID = bm.ID_FORM
MODEL = "/api/model/dataModels/M"


def attribute(oid, name, columns, *, forms=(), smart=(), kind="utf8_char"):
    """An attribute whose key form reads `columns`: [(column, [table ids])]."""
    return {"information": {"objectId": oid, "name": name, "subType": "attribute"},
            "keyForm": {"id": ID, "name": "ID"},
            "forms": [{"id": ID, "name": "ID", "category": "ID", "dataType": {"type": kind}, "expressions": [
                {"expression": {"text": c, "tokens": [{"type": "column_reference", "value": c}]},
                 "tables": [{"objectId": t, "subType": "logical_table", "name": t.lower()} for t in ts]}
                for c, ts in columns]}] + [{"id": f, "name": f, "category": f, "expressions": []} for f in forms],
            **({"smartAttributes": [{"information": {"name": s}} for s in smart]} if smart else {})}


def rel(parent, child, table, kind="one_to_many"):
    return {"parent": {"objectId": parent}, "child": {"objectId": child}, "relationshipType": kind,
            "relationshipTable": {"objectId": table}}


class FakeModel:
    """Attributes, relationships and metrics behind a routed session; writes change them."""

    def __init__(self, attributes, rels, metrics=(), filters=(), patch_error=None, put_error=False):
        self.attrs = {a["information"]["objectId"]: copy.deepcopy(a) for a in attributes}
        self.rels, self.patch_error, self.put_error = list(rels), patch_error, put_error
        self.metrics = {f"MET{i}": m for i, m in enumerate(metrics)}
        self.filters = {f"SF{i}": m for i, m in enumerate(filters)}
        tables = sorted({t["objectId"] for a in attributes for f in a["forms"] for e in f["expressions"] for t in e["tables"]})
        info = lambda oid, name: {"information": {"objectId": oid, "name": name}}  # noqa: E731
        self.m = make_m({
            ("POST", r"/api/model/changesets"): lambda c: Resp(201, {"id": "CS"}),
            ("POST", r"/api/model/changesets/CS/commit"): Resp(200, {}),
            ("DELETE", r"/api/model/changesets/CS"): Resp(204),
            ("GET", MODEL + "/attributes"): lambda c: Resp(200, {"attributes": list(self.attrs.values())}),
            ("GET", MODEL + r"/attributes/\w+"): self.read,
            ("PATCH", MODEL + r"/attributes/\w+"): self.patch,
            ("PUT", MODEL + r"/attributes/\w+/relationships"): self.put,
            ("DELETE", MODEL + r"/attributes/\w+"): self.delete,
            ("GET", MODEL + "/tables"): Resp(200, {"tables": [info(t, t.lower()) for t in tables]}),
            ("GET", MODEL + "/factMetrics"): Resp(200, {"factMetrics": []}),
            ("GET", MODEL + "/metrics"): Resp(200, {"metrics": [info(i, f"metric {i}") for i in self.metrics]}),
            ("GET", MODEL + r"/metrics/\w+"): lambda c: Resp(200, self.metrics[c.path.split("?")[0].rsplit("/", 1)[1]]),
            ("GET", MODEL + "/securityFilters"): Resp(200, {"securityFilters": [info(i, i) for i in self.filters]}),
            ("GET", MODEL + r"/securityFilters/\w+"): lambda c: Resp(200, self.filters[c.path.split("?")[0].rsplit("/", 1)[1]]),
        })
        self.m.login = lambda **k: None

    def _id(self, c, at=-1):
        return c.path.split("?")[0].split("/")[at]

    def read(self, c):
        a = self.attrs.get(self._id(c))
        if a is None:
            return Resp(404, {"message": "gone"})
        oid = self._id(c)
        return Resp(200, {**copy.deepcopy(a), "relationships": [copy.deepcopy(r) for r in self.rels
                                                                if oid in (r["parent"]["objectId"], r["child"]["objectId"])]})

    def patch(self, c):
        if self.patch_error:
            return Resp(400, {"code": self.patch_error, "message": "refused"})
        self.attrs[self._id(c)]["forms"] = c.kw["json"]["forms"]
        return Resp(200, {})

    def put(self, c):
        if self.put_error:
            return Resp(400, {"code": "8004ccc7", "message": "refused"})
        oid = self._id(c, -2)
        self.rels = [r for r in self.rels if oid not in (r["parent"]["objectId"], r["child"]["objectId"])] + \
            c.kw["json"]["relationships"]
        return Resp(200, {})

    def delete(self, c):
        oid = self._id(c)
        self.attrs.pop(oid)
        self.rels = [r for r in self.rels if oid not in (r["parent"]["objectId"], r["child"]["objectId"])]
        return Resp(204)

    def pairs(self):
        return sorted((r["parent"]["objectId"], r["child"]["objectId"], r["relationshipTable"]["objectId"]) for r in self.rels)

    def merge(self, *named, hints=None, dry_run=False, keep_children=False, accept_loss=False):
        """-> (exit code, stderr text)"""
        path = ""
        if hints:
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
                json.dump(hints, f)
            path = f.name
        err, code = io.StringIO(), 0
        try:
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                bm.cmd_merge_attributes(self.m, types.SimpleNamespace(
                    model_id="M", hints=path, merge=list(named), dry_run=dry_run, keep_children=keep_children,
                    release_locks=False, accept_loss=accept_loss))
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
            err.write(str(e.code))
        finally:
            if path:
                os.remove(path)
        return code, err.getvalue()


def columns_of(a):
    return sorted((bm._expression_column(e), t["objectId"]) for e in bm._key_form(a)["expressions"] for t in e["tables"])


class MergeAttributesTests(unittest.TestCase):
    REGION = attribute("A_REGION", "Region", [("REGION_ID", ["STORES", "ORDERS"])])
    REGION2 = attribute("A_REGION2", "Region (1)", [("SALES_REGION", ["BUDGET"]), ("REG", ["TARGETS"])])
    YEAR = attribute("A_YEAR", "Year", [("YEAR", ["BUDGET"])])
    STORE = attribute("A_STORE", "Store", [("STORE_ID", ["STORES", "TARGETS"])])

    def model(self, extra=(), **k):
        rels = [rel("A_YEAR", "A_REGION2", "BUDGET"), rel("A_REGION2", "A_STORE", "TARGETS"), *extra]
        return FakeModel([self.REGION, self.REGION2, self.YEAR, self.STORE], rels, **k)

    def test_every_column_and_relationship_moves_before_the_delete(self):
        f = self.model()
        code, text = f.merge("Region (1) -> Region")
        self.assertEqual(code, 0, text)
        self.assertNotIn("A_REGION2", f.attrs)
        self.assertEqual(columns_of(f.attrs["A_REGION"]), [("REG", "TARGETS"), ("REGION_ID", "ORDERS"),
                                                           ("REGION_ID", "STORES"), ("SALES_REGION", "BUDGET")])
        self.assertEqual(f.pairs(), [("A_REGION", "A_STORE", "TARGETS"), ("A_YEAR", "A_REGION", "BUDGET")])
        self.assertIn("2 column(s) moved, 2 relationship(s) carried over, 1/1", text)

    def test_a_hint_naming_one_column_still_moves_the_others(self):
        # before: only the hinted column moved, and the delete took the attribute's other columns with it
        f = self.model()
        code, text = f.merge(hints={"budget.SALES_REGION": "stores.REGION_ID"})
        self.assertEqual(code, 0, text)
        self.assertIn(("REG", "TARGETS"), columns_of(f.attrs["A_REGION"]))

    def test_two_hints_for_one_child_delete_it_once(self):
        # before: the second delete got a 404 and the command failed after committing
        f = self.model()
        code, text = f.merge(hints={"budget.SALES_REGION": "stores.REGION_ID", "targets.REG": "stores.REGION_ID"})
        self.assertEqual(code, 0, text)
        self.assertEqual(len([c for c in calls(f.m, "DELETE") if "/attributes/" in c.path]), 1)

    def test_a_dry_run_lists_what_moves_and_writes_nothing(self):
        f = self.model()
        code, text = f.merge("region (1) -> region", dry_run=True)
        self.assertEqual(code, 0, text)
        for part in ("gains budget.SALES_REGION; targets.REG", "Year -> Region via budget [one_to_many]",
                     "Region -> Store via targets [one_to_many]"):
            self.assertIn(part, text)
        self.assertEqual(calls(f.m, "PATCH") + calls(f.m, "PUT") + calls(f.m, "POST"), [])

    def test_what_cannot_move_stops_it_until_accepted(self):
        uses = {"expression": {"text": "Sum({Sales})"}, "conditionality": {"filter": {"attribute": {"objectId": "A_REGION2"}}}}
        for more in ({"metrics": [uses]}, {"filters": [uses]}):
            f = self.model(**more)
            code, text = f.merge("Region (1) -> Region")
            self.assertNotEqual(code, 0)
            self.assertIn("uses 'Region (1)'", text)
            self.assertIn("A_REGION2", f.attrs)
            self.assertEqual(calls(f.m, "PATCH"), [])
            self.assertEqual(f.merge("Region (1) -> Region", accept_loss=True)[0], 0)
        extra = attribute("A_REGION2", "Region (1)", [("REG", ["TARGETS"])], forms=("DESC",), smart=("Region (year)",))
        f = FakeModel([self.REGION, extra], [])
        code, text = f.merge("Region (1) -> Region", dry_run=True)
        self.assertNotEqual(code, 0)                 # a dry run says no too: the script then offers to skip the step
        self.assertIn("form 'DESC' of 'Region (1)'", text)
        self.assertIn("time attribute 'Region (year)'", text)

    def test_the_link_between_the_two_goes_and_a_contradiction_is_listed(self):
        f = self.model(extra=[rel("A_REGION", "A_REGION2", "TARGETS"), rel("A_STORE", "A_REGION", "STORES")])
        code, text = f.merge("Region (1) -> Region")
        self.assertNotEqual(code, 0)
        self.assertIn("Region (1) -> Store via targets [one_to_many]: the kept attribute already has the reverse", text)
        self.assertNotIn("Region -> Region (1)", text)

    def test_an_attribute_whose_columns_or_relationships_did_not_move_is_kept(self):
        f = self.model(patch_error="8004cc77")    # role-playing: expected, not a failure
        code, text = f.merge("Region (1) -> Region")
        self.assertEqual(code, 0, text)
        self.assertIn("A_REGION2", f.attrs)
        self.assertIn("'Region (1)' was kept", text)
        f = self.model(put_error=True)
        code, text = f.merge("Region (1) -> Region")
        self.assertNotEqual(code, 0)
        self.assertIn("A_REGION2", f.attrs)
        self.assertEqual(f.pairs(), [("A_REGION2", "A_STORE", "TARGETS"), ("A_YEAR", "A_REGION2", "BUDGET")])

    def test_keep_children_adds_the_hinted_column_only(self):
        f = self.model()
        code, text = f.merge(hints={"budget.SALES_REGION": "stores.REGION_ID"}, keep_children=True)
        self.assertEqual(code, 0, text)
        self.assertIn("A_REGION2", f.attrs)
        self.assertEqual(columns_of(f.attrs["A_REGION"]), [("REGION_ID", "ORDERS"), ("REGION_ID", "STORES"),
                                                           ("SALES_REGION", "BUDGET")])
        self.assertEqual(calls(f.m, "PUT"), [])

    def test_a_column_with_no_attribute_is_added(self):
        f = FakeModel([self.REGION, self.YEAR], [])
        code, text = f.merge(hints={"budget.REGION_CODE": "stores.REGION_ID"})
        self.assertEqual(code, 0, text)
        self.assertIn(("REGION_CODE", "BUDGET"), columns_of(f.attrs["A_REGION"]))
        self.assertIn("child never existed", text)

    def test_names_that_do_not_work(self):
        f = self.model()
        for pair, why in (("Nope -> Region", "attribute not found (Nope)"), ("Region -> region", "the same attribute")):
            code, text = f.merge(pair)
            self.assertNotEqual(code, 0)
            self.assertIn(why, text)
        code, text = f.merge("Region (1) -> Region", "Region -> Store", dry_run=True)
        self.assertIn("the kept attribute is itself removed by another merge", text)


class RetypeTests(unittest.TestCase):
    def put(self, retype_from):
        f = FakeModel([attribute("P", "Date", [("D", ["T"])]), attribute("C", "Order", [("O", ["T"])])],
                      [{**rel("P", "C", "T"), "relationshipStatus": "invalid"}])
        out = bm.put_relationships_merged(f.m, "M", "C", [rel("P", "C", "T", "many_to_many")], "CS",
                                          retype_from=retype_from)
        return f, out

    def test_a_type_changes_only_from_the_type_the_hint_names(self):
        f, (ok, added, total, _err) = self.put({("P", "C", "T"): "one_to_many"})
        self.assertEqual((ok, added, total), (True, 1, 1))
        self.assertEqual([r["relationshipType"] for r in f.rels], ["many_to_many"])
        self.assertNotIn("relationshipStatus", f.rels[0])
        for other in (None, {("P", "C", "T"): "one_to_one"}):
            f, (ok, *_rest, err) = self.put(other)
            self.assertFalse(ok)
            self.assertIn("retype_from", err)
            self.assertEqual(calls(f.m, "PUT"), [])

    def test_two_children_of_one_parent_can_both_be_retyped(self):
        attrs = [attribute("P", "Date", [("D", ["T"])]), attribute("C", "Order", [("O", ["T"])]),
                 attribute("C2", "Customer", [("C", ["T"])])]
        f = FakeModel(attrs, [rel("P", "C", "T"), rel("P", "C2", "T")])
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as h:
            json.dump([{"parent_attribute": "Date", "child_attribute": c, "relationship_table": "t",
                        "type": "many_to_many", "retype_from": "one_to_many"} for c in ("Order", "Customer")], h)
        self.addCleanup(os.remove, h.name)
        for dry in (True, False):
            err = io.StringIO()
            with redirect_stderr(err):
                bm.cmd_wire_relationships(f.m, types.SimpleNamespace(model_id="M", hints=h.name, dry_run=dry, replace=False))
            if dry:
                self.assertIn("would change Date→Order via t [one_to_many -> many_to_many]", err.getvalue())
                self.assertIn("2 new or changed of 2", err.getvalue())
        self.assertEqual({r["relationshipType"] for r in f.rels}, {"many_to_many"})


def finding(fid, category, actions, **k):
    return {"id": fid, "title": f"{fid} title", "category": category, "impact": "high", "effort": "small",
            "evidence": {"questions": [], "observed": "seen"}, "recommendation": "do it", "actions": actions,
            "status": "approved", "tests": ["Q1"], **k}


def wire(*rels):
    return {"kind": "wire_relationships", "args": {"relationships": [
        {"parent_attribute": p, "child_attribute": c, **more} for p, c, more in rels]}}


MERGE = {"kind": "merge_attributes", "args": {"remove": "Region (1)", "into": "Region"}}


class PhaseOrderTests(unittest.TestCase):
    def plan(self, *findings, **k):
        return am.build_plan({"model": "m", "findings": list(findings)}, model_id="MID", **k)

    def phase(self, plan, n):
        return next(p for p in plan["phases"] if p["phase"] == n)

    def test_relationships_follow_the_steps_they_need_and_time_attributes_close(self):
        plan = self.plan(
            finding("F1", "relationship", [wire(("Year", "Region", {})),
                                           {"kind": "add_time_attributes", "args": {"attribute": "Date", "intervals": ["year"]}}]),
            finding("F2", "attribute", [MERGE, {"kind": "remove_relationships", "args": {"relationships": [
                {"parent_attribute": "Date", "child_attribute": "Order"}]}}]),
            finding("F3", "attribute", [{"kind": "add_column_attribute", "args": {"name": "Country", "column": "C", "table": "t"}}]))
        self.assertEqual(plan["problems"], [])
        self.assertEqual([s["kind"] for s in self.phase(plan, 3)["steps"] if s.get("apply")],
                         ["merge_attributes", "remove_relationships", "add_column_attribute", "wire_relationships",
                          "add_time_attributes"])

    def test_merge_command_and_its_risk(self):
        plan = self.plan(finding("F2", "attribute", [{**MERGE, "args": {**MERGE["args"], "accept_loss": True}}]))
        (step,) = self.phase(plan, 3)["steps"]
        self.assertEqual(step["apply"]["argv"][2:], ["merge-attributes", "--model-id", "MID", "--merge",
                                                     "Region (1) -> Region", "--accept-loss"])
        self.assertEqual(step["dry_run"]["argv"][-1], "--dry-run")
        self.assertIn("use 'Region (1)' break", step["risks"][-1])

    def test_a_step_naming_a_merged_attribute_is_a_problem(self):
        plan = self.plan(finding("F2", "attribute", [MERGE]),
                         finding("F3", "relationship", [wire(("Year", "region (1)", {}))]),
                         finding("F4", "missing_metric", [{"kind": "create_conditional_metric", "args": {
                             "name": "x", "source_metric": "sales", "attribute": "Status", "elements": ["a"],
                             "and": [["Region (1)", "b"]]}}]),
                         finding("F5", "description", [{"kind": "rename_describe", "args": {"items": [
                             {"object_type": "attribute", "current_name": "Region (1)", "description": "d"}]}}]))
        text = " | ".join(plan["problems"])
        for fid in ("F3", "F4", "F5"):
            self.assertIn(f"{fid}: ", text)
        self.assertIn("name 'Region'", text)
        early = self.plan(finding("F2", "attribute", [MERGE]), finding("F1", "data_type", [
            {"kind": "manual", "steps": "look at Region (1)"}]))
        self.assertEqual(early["problems"], [])

    def test_retype_is_checked_and_shipped(self):
        ok = self.plan(finding("F1", "relationship", [wire(("Date", "Order", {"type": "many_to_many",
                                                                             "retype_from": "one_to_many"}))]))
        self.assertEqual(ok["problems"], [])
        self.assertEqual(ok["files"]["ignore/apply/m/specs/relationships.json"]["relationships"][0]["retype_from"], "one_to_many")
        bad = self.plan(finding("F1", "relationship", [wire(("Date", "Order", {"retype_from": "one_to_many"}))]))
        self.assertTrue(any("retype_from is the type the relationship has now" in p for p in bad["problems"]))

    def test_every_phase_that_changes_attributes_is_compared_with_what_it_meant(self):
        plan = self.plan(
            finding("F1", "relationship", [wire(("Date", "Order", {"type": "many_to_many"}))]),
            finding("F2", "attribute", [MERGE, {"kind": "remove_relationships", "args": {"relationships": [
                {"parent_attribute": "Date", "child_attribute": "Order"},
                {"parent_attribute": "Month", "child_attribute": "Order"}]}}]),
            finding("F3", "lookup", [{"kind": "patch_model_object", "args": {
                "kind": "attribute", "object_id": "A1", "object_name": "Store", "body": {"autoDetectLookupTable": False}}}]))
        two, three = self.phase(plan, 2), self.phase(plan, 3)
        self.assertEqual(plan["files"]["ignore/apply/m/specs/expected_phase_2.json"], {"lookups": ["Store"]})
        self.assertEqual(plan["files"]["ignore/apply/m/specs/expected_phase_3.json"], {
            "merged": [{"removed": "Region (1)", "into": "Region"}], "removed": [{"parent": "Month", "child": "Order"}],
            "retyped": [{"parent": "Date", "child": "Order", "type": "many_to_many"}]})
        for ph in (two, three):
            done = [s for s in ph["steps"] if s.get("apply")]
            self.assertIn("export-model", done[0]["guard_before"][0]["argv"])
            diff = done[-1]["guard_after"][-1]["argv"]
            self.assertIn("--expected", diff)
            self.assertIn("--stop-on-lookup-change", diff)
            self.assertIn("relationship-diff", ph["after"][-1]["command"]["argv"])   # once more, after Studio's publish
        metrics = self.plan(finding("F9", "missing_metric", [{"kind": "create_compound_metric", "args": {
            "name": "x", "formula": "{a} / {b}"}}]))
        self.assertFalse([f for f in metrics["files"] if "expected" in f])

    def test_steps_by_hand_are_guarded_too_but_their_lookup_changes_only_listed(self):
        plan = self.plan(finding("F1", "attribute", [{"kind": "manual", "steps": "merge two attributes in Studio"}]))
        (step,) = self.phase(plan, 3)["steps"]
        self.assertNotIn("--stop-on-lookup-change", step["guard_after"][-1]["argv"])

    def test_a_merge_that_ran_is_not_planned_again(self):
        done = finding("F2", "attribute", [MERGE], status="modified", applied_phases=[3])
        scope = {"attributes": [{"name": "region"}], "metrics": []}
        self.assertEqual(self.plan(done, scope=scope)["phases"], [])
        scope["attributes"].append({"name": "region (1)"})
        self.assertEqual(len(self.plan(done, scope=scope)["phases"]), 1)


def export(attributes, rels):
    """attributes: {id: (name, lookup table)}; rels: [(parent id, child id, table, type)]"""
    return {"model": [{"attributes": [{"information": {"objectId": i, "name": n}, "attributeLookupTable": {"name": t}}
                                      for i, (n, t) in attributes.items()],
                       "hierarchy": {"relationships": [
                           {"parent": {"objectId": p}, "child": {"objectId": c}, "relationshipType": k,
                            "relationshipTable": {"name": t}} for p, c, t, k in rels]}}]}


class RelationshipDiffTests(unittest.TestCase):
    ATTRS = {"1": ("Region", "stores"), "2": ("Region (1)", "budget"), "3": ("Year", "budget"), "4": ("Order", "orders")}
    BEFORE = export(ATTRS, [("3", "2", "budget", "one_to_many"), ("3", "4", "orders", "one_to_many"),
                            ("1", "4", "orders", "one_to_many"), ("1", "4", "returns", "one_to_many")])

    def test_planned_changes_are_not_losses(self):
        after = export({k: v for k, v in self.ATTRS.items() if k != "2"}, [
            ("3", "1", "budget", "one_to_many"), ("1", "4", "orders", "many_to_many"), ("1", "4", "returns", "many_to_many")])
        res = am.relationship_diff(self.BEFORE, after, {
            "merged": [{"removed": "Region (1)", "into": "Region"}], "removed": [{"parent": "Year", "child": "Order"}],
            "retyped": [{"parent": "Region", "child": "Order", "type": "many_to_many"}]})
        self.assertEqual([res[k] for k in ("lost", "type_changed", "attributes_lost", "not_applied", "added")], [[]] * 5)
        self.assertEqual(res["planned"]["carried"], [{"parent": "year", "child": "region (1)", "now": "year -> region"}])
        bare = am.relationship_diff(self.BEFORE, after)
        self.assertEqual({(r["parent"], r["child"]) for r in bare["lost"]}, {("year", "region (1)"), ("year", "order")})
        self.assertEqual(bare["attributes_lost"], ["region (1)"])

    def test_a_merge_that_dropped_a_relationship_is_a_loss(self):
        after = export({k: v for k, v in self.ATTRS.items() if k != "2"}, [
            ("3", "4", "orders", "one_to_many"), ("1", "4", "orders", "one_to_many"), ("1", "4", "returns", "one_to_many")])
        res = am.relationship_diff(self.BEFORE, after, {"merged": [{"removed": "Region (1)", "into": "Region"}]})
        self.assertEqual([(r["parent"], r["child"]) for r in res["lost"]], [("year", "region (1)")])
        self.assertEqual(res["restore_actions"][0]["args"]["relationships"][0], {
            "parent_attribute": "Year", "child_attribute": "Region", "type": "one_to_many", "relationship_table": "budget"})

    def test_a_planned_change_that_did_not_happen_is_named(self):
        res = am.relationship_diff(self.BEFORE, self.BEFORE, {
            "merged": [{"removed": "Region (1)", "into": "Region"}], "removed": [{"parent": "Year", "child": "Order"}],
            "retyped": [{"parent": "Region", "child": "Order", "type": "many_to_many"}]})
        self.assertEqual(len(res["not_applied"]), 3)
        self.assertEqual(res["lost"], [])

    def test_a_pair_lost_on_one_of_its_tables_is_a_loss_a_moved_one_is_not(self):
        rows = [("3", "2", "budget", "one_to_many"), ("3", "4", "orders", "one_to_many"), ("1", "4", "orders", "one_to_many")]
        res = am.relationship_diff(self.BEFORE, export(self.ATTRS, rows))
        self.assertEqual([r["table"] for r in res["lost"]], ["returns"])
        res = am.relationship_diff(self.BEFORE, export(self.ATTRS, rows + [("1", "4", "returns (1)", "one_to_many")]))
        self.assertEqual((res["lost"], res["added"], res["table_changed"][0]["after"]), ([], [], "returns (1)"))

    def test_settings_that_change_answers_are_listed(self):
        a, b = copy.deepcopy(self.BEFORE), copy.deepcopy(self.BEFORE)
        a["model"][0]["attributeOuterJoinBehavior"] = "matched_records_only"
        self.assertEqual(am.relationship_diff(b, a)["settings_changed"], [
            {"setting": "attributeOuterJoinBehavior", "before": None, "after": "matched_records_only"}])
        self.assertNotIn("settings_changed", am.relationship_diff(a, a))

    def test_a_rename_loses_nothing_and_a_planned_lookup_change_is_listed_apart(self):
        attrs = {**self.ATTRS, "1": ("Sales Region", "orders"), "3": ("Year", "calendar")}
        after = export(attrs, [("3", "2", "budget", "one_to_many"), ("3", "4", "orders", "one_to_many"),
                               ("1", "4", "orders", "one_to_many"), ("1", "4", "returns", "one_to_many")])
        res = am.relationship_diff(self.BEFORE, after, {"lookups": ["1"]})     # by object id
        self.assertEqual((res["lost"], res["attributes_lost"]), ([], []))
        self.assertEqual([x["attribute"] for x in res["lookup_changed"]], ["year"])
        self.assertEqual([x["attribute"] for x in res["planned"]["lookup_changed"]], ["sales region"])


class ExportStatusTests(unittest.TestCase):
    """Items 125 and 139: what the export says of the model's own state reaches scope and probe."""

    def setUp(self):
        self.export = export({"1": ("Order Date", "orders"), "2": ("Customer", "customers"), "3": ("Status", "orders")},
                             [("1", "2", "orders", "one_to_many"), ("3", "2", "orders", "many_to_many")])
        m = self.export["model"][0]
        for r in m["hierarchy"]["relationships"]:
            r["relationshipStatus"] = "invalid"
        m["dataServeMode"] = "in_memory"
        for a, tables in zip(m["attributes"], (["orders"], ["orders", "customers"], ["orders", "returns"])):
            a["autoDetectLookupTable"] = a["information"]["name"] != "Status"
            a["forms"] = [{"id": ID, "expressions": [{"expression": {"text": "C"}, "tables": [{"name": t} for t in tables]}]}]

    def test_scope_records_status_movable_lookups_and_settings(self):
        checks = am.export_checks({"attributes": [], "metrics": [], "facts": []}, self.export)
        self.assertEqual([(r["parent"], r["type"]) for r in checks["invalid_relationships"]],
                         [("Order Date", "one_to_many"), ("Status", "many_to_many")])
        self.assertEqual(checks["movable_lookups"], ["Customer"])      # several tables, and Strategy picks
        self.assertEqual(checks["settings"], {"dataServeMode": "in_memory"})

    def test_the_finding_retypes_and_never_removes(self):
        f = am.invalid_relationship_finding(am.invalid_relationships(self.export), 1, "probe")
        (a,) = f["actions"]
        self.assertEqual(a["kind"], "wire_relationships")
        self.assertEqual([r["parent_attribute"] for r in a["args"]["relationships"]], ["Order Date"])
        self.assertEqual({c["command"] for c in f["checks"]}, {"probe", "join-paths"})
        doc = {"findings": [f]}
        self.assertEqual(am.resolved_findings(doc, [], None)["not_checked"], [f["id"]])     # no export: can't tell
        self.assertEqual(am.resolved_findings(doc, [], [])["resolved"], [f["id"]])


if __name__ == "__main__":
    unittest.main()
