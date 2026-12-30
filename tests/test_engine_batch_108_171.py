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
import shutil
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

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

    def locked(self, f, owner="U1", foreign=""):
        """The server as seen live: a committed schemaEdit changeset keeps the schema lock. -> its state"""
        state = {"lock": foreign, "n": 0, "opened": 0}

        def opened(c):
            if "schemaEdit=true" not in c.path:
                return Resp(201, {"id": "CSREL"})
            state["opened"] += 1
            if state["lock"]:
                return Resp(400, {"errors": [{"code": "8004cc41", "message": "in use by another user", "additionalProperties": {
                    "existingLock": {"ownerId": owner, "comment": f"<LOCKID>{state['lock']}</LOCKID>"}}}]})
            state["n"] += 1
            state["lock"] = f"AB{state['n']}"
            return Resp(201, {"id": state["lock"]})

        def freed(c):
            state["lock"] = ""
            return Resp(204)
        f.m.s.routes = [*{
            ("POST", r"/api/model/changesets(\?schemaEdit=true)?"): opened,
            ("POST", r"/api/model/changesets/\w+/commit"): Resp(200, {}),
            ("DELETE", r"/api/model/changesets/\w+"): Resp(500, {"code": "8004cb15"}),
            ("GET", r"/api/sessions/userInfo"): Resp(200, {"id": "U1"}),
            ("GET", r"/api/model/schema/lock"): lambda c: Resp(200, {"ownerId": owner, "comment": f"<LOCKID>{state['lock']}</LOCKID>"}),
            ("DELETE", r"/api/model/schema/lock"): freed}.items(), *f.m.s.routes]
        return state

    def test_the_lock_its_own_commit_leaves_does_not_stop_the_delete(self):
        f = self.model()
        state = self.locked(f)
        code, text = f.merge("Region (1) -> Region")
        self.assertEqual(code, 0, text)
        self.assertNotIn("A_REGION2", f.attrs)
        self.assertEqual(state["opened"], 3)     # columns, refused, delete

    def test_someone_elses_lock_leaves_it_half_done_and_a_rerun_finishes(self):
        f = self.model()
        state = self.locked(f, owner="U2")       # the lock is another user's when the delete starts
        code, text = f.merge("Region (1) -> Region")
        self.assertNotEqual(code, 0)
        self.assertIn("HALF DONE: 2 column(s) and 2 relationship(s) are written, and 'Region (1)' still to be deleted", text)
        self.assertEqual(calls(f.m, "DELETE", r"/api/model/schema/lock"), [])
        state["lock"], state["opened"] = "", 0
        code, text = f.merge("Region (1) -> Region")
        self.assertEqual(code, 0, text)
        self.assertEqual((state["opened"], "A_REGION2" in f.attrs), (1, False))   # nothing left to move: the delete only
        self.assertEqual(f.pairs(), [("A_REGION", "A_STORE", "TARGETS"), ("A_YEAR", "A_REGION", "BUDGET")])

    def test_a_lock_this_run_did_not_leave_needs_the_option(self):
        f = self.model()
        self.locked(f, foreign="FF9")            # the same account, but another job's
        code, text = f.merge("Region (1) -> Region")
        self.assertNotEqual(code, 0)
        self.assertIn("release-locks", text)
        self.assertEqual(calls(f.m, "DELETE", r"/api/model/schema/lock") + calls(f.m, "PATCH"), [])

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

    def test_a_planned_new_relationship_is_planned_or_missing_never_a_surprise(self):
        want = {"added": [{"parent": "Year", "child": "Region"}]}
        after = copy.deepcopy(export(self.ATTRS, [("3", "2", "budget", "one_to_many"), ("3", "4", "orders", "one_to_many"),
                                                  ("1", "4", "orders", "one_to_many"), ("1", "4", "returns", "one_to_many"),
                                                  ("3", "1", "budget", "one_to_many"), ("2", "4", "orders", "one_to_many")]))
        res = am.relationship_diff(self.BEFORE, after, want)
        self.assertEqual([(x["parent"], x["child"]) for x in res["planned"]["added"]], [("year", "region")])
        self.assertEqual([(x["parent"], x["child"]) for x in res["added"]], [("region (1)", "order")])    # nobody planned it
        self.assertEqual(res["not_applied"], [])
        self.assertEqual(am.relationship_diff(self.BEFORE, self.BEFORE, want)["not_applied"],
                         ["year -> region is not declared (the plan adds it)"])
        rels = [{"parent_attribute": "Year", "child_attribute": "Region", "type": "one_to_many"}]
        self.assertEqual(am.expected_changes([], 3, rels), want)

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


def question(qid, sql, **k):
    return {"id": qid, "level": 2, "area": "Sales", "question": f"text of {qid}", "sql": sql, "expected_path": "simple_sql",
            "key": ["region"], "measures": ["s"], "expected": {"source": "none"}, **k}


def scope_of(*attributes, metrics=("sales",)):
    return {"attributes": [{"name": a, "type": "varchar"} for a in attributes],
            "metrics": [{"name": m, "formula": f} for m, f in (x if isinstance(x, tuple) else (x, "") for x in metrics)]}


MERGED = am.reference_changes(scope_of("region", "region (1)"), scope_of("region"), renames=am.approved_renames(
    {"findings": [finding("F2", "attribute", [MERGE])]}))


class ReferencesTests(unittest.TestCase):
    """Item 133: the question's key, its result columns and its saved rows follow the name, not only its SQL."""

    OLD_SQL = 'SELECT "region (1)", SUM("sales") AS s FROM {{MODEL}} GROUP BY 1'

    def test_a_merge_is_told_from_a_dropped_form(self):
        (c,) = MERGED
        self.assertEqual((c["replacement"], c["how"], c["joined"]),
                         ("region", "the attribute it was merged into (F2, findings.json)", True))

    def test_key_aliases_and_rows_follow(self):
        q = question("Q1", self.OLD_SQL, key=["region (1)"], expected={"source": "inline", "rows": [{"region (1)": "N", "s": 1}]},
                     best_answer={"sql": 'SELECT r AS "region (1)", SUM(x) AS s FROM (SELECT "store region" AS r, "sales" AS x '
                                         'FROM {{MODEL}}) t GROUP BY 1'})
        bank = {"model": "m", "questions": [q]}
        out = am.apply_reference_changes(bank, MERGED, round_no=2, apply=True)
        self.assertEqual(out["unresolved"], [])
        self.assertEqual(q["key"], ["region"])
        self.assertEqual(q["expected"]["rows"], [{"region": "N", "s": 1}])
        self.assertIn('r AS "region"', q["best_answer"]["sql"])
        self.assertEqual(am.bank_column_lint(q), [])
        (h,) = q["question_history"]
        self.assertEqual((h["key"], h["until_round"], h["reason_kind"]), (["region (1)"], 2, "model_change"))
        self.assertEqual([c["question"] for c in out["carried"]], ["Q1"])

    def test_a_best_answer_that_became_the_question_needs_a_person(self):
        q = question("Q1", self.OLD_SQL, key=["region (1)"], best_answer={
            "sql": 'SELECT "region" AS "region (1)", SUM("sales") AS s FROM {{MODEL}} GROUP BY 1'})
        out = am.apply_reference_changes({"model": "m", "questions": [q]}, MERGED, apply=True)
        (u,) = out["unresolved"]
        self.assertEqual((u["where"], u["name"]), ("best_answer", "region (1)"))
        self.assertIn("independent of the question's own SQL", u["why"])
        self.assertEqual(q["key"], ["region"])

    def test_sql_that_used_both_names_is_flagged(self):
        q = question("Q1", 'SELECT "region", SUM("sales") AS s FROM {{MODEL}} WHERE "region (1)" = \'N\' GROUP BY 1')
        out = am.apply_reference_changes({"model": "m", "questions": [q]}, MERGED)
        self.assertIn("the two are one attribute now", out["unresolved"][0]["why"])
        plain = am.reference_changes(scope_of("region"), scope_of("sales region"), renames={"region": ("sales region", "F1")})
        self.assertNotIn("joined", plain[0])

    def test_an_alias_the_key_does_not_name_stays(self):
        q = question("Q1", 'SELECT "area" AS "region (1)", SUM("sales") AS s FROM {{MODEL}} GROUP BY 1', key=["x"])
        am.apply_reference_changes({"model": "m", "questions": [q]}, MERGED, apply=True)
        self.assertIn('AS "region (1)"', q["sql"])

    def test_bare_aliases_follow_once(self):
        sql = 'SELECT "area" AS region, SUM("sales") AS s FROM {{MODEL}} GROUP BY region ORDER BY region'
        out, done, left = am.replace_identifier(sql, "region", "territory", aliases=True)
        self.assertEqual((out.count('"territory"'), done, left), (3, 3, 0))
        self.assertEqual(am.replace_identifier(sql, "region", "my region name", aliases=True)[1], 3)
        # the word inside another quoted name is neither a mention nor rewritten
        self.assertEqual(am.replace_identifier('SELECT SUM("all region sales") FROM t', "region", "x"),
                         ('SELECT SUM("all region sales") FROM t', 0, 0))


class QuestionCommandTests(unittest.TestCase):
    """Items 110, 136, 133: the bank is added to and edited by command, with the earlier text and the reason kept."""

    def setUp(self):
        self.bank = {"model": "m", "questions": [question("Q009", 'SELECT "region", SUM("sales") AS s FROM {{MODEL}} GROUP BY 1',
                                                          best_answer={"sql": "SELECT 1"})]}

    def test_add_numbers_records_and_warns(self):
        new = [{k: v for k, v in question("x", 'SELECT "region", SUM("sales") AS s FROM {{MODEL}} WHERE "year" = %d GROUP BY 1' % i,
                                          question=f"another {i}").items() if k != "id"} for i in (1, 2)]
        out = am.add_questions(self.bank, new, reason="no question without a filter", round_no=2)
        self.assertEqual((out["ok"], out["added"], out["questions"]), (True, ["Q010", "Q011"], 3))
        self.assertEqual(self.bank["questions"][1]["added"], {"round": 2, "reason": "no question without a filter"})
        self.assertIn("no best answer and no expected value", out["warnings"][-1])

    def test_add_refuses_all_when_one_is_wrong(self):
        good = {**question("Q1", "SELECT 1 FROM {{MODEL}}"), "question": "new"}
        for bad, why in (({**good, "id": "Q009"}, "already in the bank"), ({**good, "level": 9}, "level must be 1-5"),
                         ({**good, "question": " Text of  Q009 "}, "already asks this (Q009)")):
            out = am.add_questions(self.bank, [good, {**bad, "id": bad["id"] if bad["id"] != "Q1" else "Q2"}], reason="r")
            self.assertFalse(out["ok"])
            self.assertIn(why, " ".join(out["problems"]))
            self.assertEqual(len(self.bank["questions"]), 1)
        self.assertFalse(am.add_questions(self.bank, good, reason=" ")["ok"])

    def test_edit_keeps_the_old_text_and_says_what_to_review(self):
        out = am.edit_questions(self.bank, {"Q009": "sales by region as of 31 October"}, reason_kind="as_of",
                                reason="the data date", round_no=1)
        self.assertEqual(out["review"], {"Q009": ["sql", "best_answer"]})
        (h,) = self.bank["questions"][0]["question_history"]
        self.assertEqual((h["question"], h["until_round"], h["reason"]), ("text of Q009", 1, "the data date"))
        out = am.edit_questions(self.bank, {"Q009": {"level": 3}}, reason_kind="wording", reason="r")
        self.assertNotIn("review", out)

    def test_edit_refuses(self):
        for edits, why in (({"Q1": "x"}, "unknown question Q1"), ({"Q009": {"sql": "x"}}, "can't set sql here"),
                           ({"Q009": "text of Q009"}, "nothing changes"), ({"Q009": {"level": 7}}, "level must be 1-5"), ({}, "no edits")):
            out = am.edit_questions(self.bank, edits, reason_kind="wording", reason="r")
            self.assertIn(why, " ".join(out["problems"]))
        self.assertNotIn("question_history", self.bank["questions"][0])

    def test_question_sql_takes_the_columns_and_finds_the_metrics(self):
        out = am.set_question_sql(self.bank, "Q009", sql='SELECT "store", SUM("net sales") AS s FROM {{MODEL}} GROUP BY 1',
                                  reason_kind="new_object", reason="net sales added", model_metrics=["sales", "Net Sales"])
        q = self.bank["questions"][0]
        self.assertEqual(q["metrics"], ["Net Sales"])
        self.assertIn("outputs no column 'region'", out["warnings"][0])
        out = am.set_question_sql(self.bank, "Q009", sql='SELECT "store", SUM("net sales") AS n FROM {{MODEL}} GROUP BY 1',
                                  reason_kind="decision", reason="r", columns={"key": ["store"], "measures": ["n"]})
        self.assertFalse([w for w in out["warnings"] if w.startswith("sql:")])      # the best answer still has the old ones
        self.assertEqual((q["key"], q["measures"]), (["store"], ["n"]))

    def test_the_commands_write_the_bank_only_when_they_succeed(self):
        with tempfile.TemporaryDirectory() as d:
            bank, new = os.path.join(d, "bank.json"), os.path.join(d, "new.json")
            for path, doc in ((bank, self.bank), (new, {"questions": [{**question("", "SELECT 1 FROM {{MODEL}}"),
                                                                      "id": "Q020"}]})):
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(doc, f)

            def run(*argv):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    return am.main([*argv, "--bank", bank])
            self.assertEqual(run("question-add", "--from", new, "--reason", "r"), 0)
            self.assertEqual(run("question-add", "--from", new, "--reason", "r"), 2)
            self.assertEqual(run("question-edit", "--id", "Q020", "--text", "t", "--reason-kind", "wording", "--reason", "r"), 0)
            self.assertEqual(run("question-edit", "--id", "Q020", "--reason-kind", "wording", "--reason", "r"), 2)
            with open(bank, encoding="utf-8") as f:
                self.assertEqual([q["question"] for q in json.load(f)["questions"]], ["text of Q009", "t"])


class PartialRunTests(unittest.TestCase):
    """Items 171 and 169 (c): a tests-only round carries the rest, and its cost and changes are its own."""

    def result(self, q, value, queries=1):
        return {"id": q["id"], "ok": True, "sql": am.svm.inject_model(q["sql"], "m"), "rows": [{"region": "N", "s": value}],
                "cost": {"queries": queries, "sql_chars": 4, "reply_chars": 4, "est_tokens": 2}}

    def setUp(self):
        sql = 'SELECT "region", SUM("sales") AS s FROM {{MODEL}} GROUP BY 1'
        rows = {"source": "inline", "rows": [{"region": "N", "s": 1}]}
        self.bank = {"model": "m", "questions": [question(i, sql, expected=dict(rows)) for i in ("Q1", "Q2", "Q3")]}
        self.q = self.bank["questions"]
        self.old = {"generated": "2026-01-01 10:00", "semantics_cost": {"est_tokens": 100},
                    "results": [self.result(q, v) for q, v in zip(self.q, (2, 1, 2))]}
        self.before = am.grade_bank(self.bank, self.old)

    def test_carried_answers_count_in_verdicts_only(self):
        new = {"semantics_cost": {"est_tokens": 150}, "results": [self.result(self.q[0], 1)]}
        out = am.grade_bank(self.bank, am.carry_results(self.bank, new, [self.old]), previous=self.before,
                            scope=scope_of("region", metrics=("sales", "margin", ("margin %", "[net] / [sales]"), "net")))
        s = out["summary"]
        self.assertEqual((s["by_verdict"], s["cost"]["answers"]["queries"]), ({"pass": 2, "fail": 1}, 1))
        self.assertEqual({k: s["run"][k] for k in ("kind", "questions_run", "carried", "not_run")},
                         {"kind": "partial", "questions_run": 1, "carried": 2, "not_run": 0})
        self.assertEqual([c["id"] for c in out["changes"]], ["Q1"])
        self.assertEqual(out["questions"][1]["carried_from"], "2026-01-01 10:00")
        cov = s["coverage"]
        self.assertEqual((cov["description_tokens"], cov["before"]["description_tokens"]), (150, 100))
        self.assertEqual((cov["read_by_questions"], cov["only_inside_other_metrics"], cov["unused"]),
                         (1, ["net"], ["margin", "margin %"]))

    def test_a_metric_named_without_quotes_is_read(self):
        scope = scope_of("region", metrics=("sales", "margin", "returns", "men's sales", "cost"))
        sqls = ["SELECT region, SUM(Sales) AS n FROM m GROUP BY 1",
                """SELECT SUM("men's sales"), MAX(margin) FROM m WHERE region = 'returns' -- cost comes later"""]
        cov = am.metrics_in_bank({"questions": [{"id": "Q", "sql": s} for s in sqls]}, scope)
        self.assertEqual((cov["read_by_questions"], cov["unused"]), (3, ["returns", "cost"]))

    def test_an_answer_to_earlier_sql_is_not_carried(self):
        self.q[2]["sql"] += " ORDER BY 1"
        out = am.grade_bank(self.bank, am.carry_results(self.bank, {"results": []}, [self.old]))
        self.assertEqual([g["verdict"] for g in out["questions"]], ["fail", "pass", "not_run"])

    def test_the_newest_run_wins_and_its_origin_is_kept(self):
        newer = am.carry_results(self.bank, {"generated": "later", "results": [self.result(self.q[0], 1)]}, [self.old])
        merged = am.carry_results(self.bank, {"results": []}, [newer, self.old])
        self.assertEqual([r["carried_from"] for r in merged["results"]], ["later", "2026-01-01 10:00", "2026-01-01 10:00"])

    def test_a_verdict_that_moved_with_its_question_says_so(self):
        am.edit_questions(self.bank, {"Q2": {"expected": {"source": "inline", "rows": [{"region": "N", "s": 5}]}}},
                          reason_kind="error", reason="r")
        out = am.grade_bank(self.bank, self.old, previous=self.before)
        self.assertEqual(out["changes"], [{"id": "Q2", "before": "pass", "after": "fail", "edited": ["question"]}])
        self.assertEqual(out["summary"]["run"]["kind"], "full")


class AttributeTextTests(unittest.TestCase):
    """Item 130, and what it led to: text of an attribute with no metric beside it is read through a CASE."""

    def test_every_attribute_only_list_uses_it(self):
        text = am.attribute_text('"region"')
        self.assertTrue(text.startswith("CASE WHEN"))
        self.assertIn(text, am.sample_sql("m", "region", 5))
        self.assertIn(text, am.sample_batch_sql("m", ["region", "store"], 5))

    def test_a_limit_does_not_save_a_computed_column(self):
        sql = 'SELECT COUNT(*) FROM (SELECT {} AS v FROM {{{{MODEL}}}} GROUP BY 1 ORDER BY 1 LIMIT 1000) t'
        self.assertIn("read the attribute there as it is", am.attribute_subquery_lint(sql.format('CAST("loan" AS VARCHAR)'))[0])
        for fine in ('"loan"', am.attribute_text('"loan"')):
            self.assertEqual(am.attribute_subquery_lint(sql.format(fine)), [])
        self.assertEqual(am.attribute_subquery_lint(sql.format('"loan" AS l, SUM("amount")')), [])


class TimeFormTests(unittest.TestCase):
    """Item 129: '<date> (month) (id)' is the same time attribute as '<date> (month)__id' wherever dates are judged."""

    def test_both_spellings(self):
        for seps in (("__id", "__start", "__desc"), (" (id)", " (start)", " (desc)")):
            attrs = [{"name": "order date", "type": "date"}] + [
                {"name": f"order date (month){s}", "type": t, "profile": {"min": "202401", "max": "202412", "distinct_values": 12,
                                                                          "values": ["202401"]}}
                for s, t in zip(seps, ("bigint", "timestamp", "varchar"))]
            self.assertEqual(list(am.time_attribute_columns(attrs)), ["order date (month)"])
            self.assertTrue(am.has_time_attributes("order date", attrs))
            m = am.maturity_signals({"attributes": attrs, "metrics": []})
            self.assertEqual([m[k] for k in ("dates_stored_as_numbers", "dates_stored_as_text", "numeric_attributes",
                                             "dates_without_time_attributes")], [[]] * 4)
            self.assertFalse(m["decoded_codes"])


class ReachQueryTests(unittest.TestCase):
    """Items 147 and 131 (a): reach comes from the export; many queries are sent for it only on request."""

    SCOPE = {"model": "m", "attributes": [{"name": f"a{i}", "type": "varchar", "profile": {"distinct_values": 5}} for i in range(40)],
             "metrics": [{"name": "sales", "formula": "sum(ORDERS.X)"}, {"name": "returned", "formula": "sum(RETURNS.X)"}]}

    def test_a_large_reach_stage_waits_for_the_export(self):
        asked = []

        def ask(sql):
            asked.append(sql)
            return {"ok": True, "rows": [{"groups": "5", "with_rows": "5", "kept": "10"}]}
        tables = {"orders": {"table": "ORDERS", "anchor": "sales", "rows": 10.0}, "returns": {"table": "RETURNS", "anchor": "returned", "rows": 8.0}}
        with mock.patch.object(am, "metric_tables", lambda scope: copy.deepcopy(tables)):
            out = am.tables_by_query(ask, self.SCOPE)
            self.assertEqual((out["not_asked"], out["reach"], asked), (80, {}, []))
            out = am.tables_by_query(ask, self.SCOPE, ask_reach=True)
            self.assertEqual((len(out["reach"]), len(asked)), (40, 80))
            few = {**self.SCOPE, "attributes": self.SCOPE["attributes"][:5]}
            self.assertEqual(len(am.tables_by_query(ask, few)["reach"]), 5)

    def test_join_paths_asks_only_filters_when_the_export_gave_reach(self):
        facts = [{"table": "orders", "anchor": "sales", "rows": 10}, {"table": "returns", "anchor": "returned", "rows": 8}]
        scope = {**self.SCOPE, "facts": facts, "export_checks": {}, "fact_source": "export",
                 "reach": {f"a{i}": {t: {"verdict": "reaches"} for t in ("orders", "returns")} for i in range(40)}}
        plan = am.join_path_plan(scope, None, filter_sample=3)
        self.assertEqual((plan["queries"], plan["reach_from_export"]), (14, {"orders": 37, "returns": 37}))
        asked = am.join_path_plan({**scope, "fact_source": "query"}, None, filter_sample=3)
        self.assertEqual(asked["queries"], 2 * (1 + 40 + 3))


class SqlPathTests(unittest.TestCase):
    """Item 169 (b): the answer path comes from the SQL, not from a label someone typed."""
    METRICS = ["Sales", "margin %", "size (cm)"]

    def test_paths(self):
        for sql, want in (
                ('SELECT "region", SUM("sales") AS s FROM {{MODEL}} GROUP BY 1 ORDER BY 2 DESC LIMIT 5', "governed_metric"),
                ('SELECT AVG("margin %") AS "sales" FROM {{MODEL}}', "governed_metric"),
                ('SELECT "region", "sales", MAX("size (cm)") FROM {{MODEL}} GROUP BY 1, 2', "governed_metric"),
                ("SELECT SUM(\"sales\") AS s FROM {{MODEL}} WHERE \"region\" = 'N'", "simple_sql"),
                ('SELECT 1.0 * SUM("sales") / SUM("size (cm)") AS r FROM {{MODEL}}', "simple_sql"),
                ('SELECT COUNT("sales") AS n FROM {{MODEL}}', "simple_sql"),
                ('SELECT COUNT(DISTINCT "region") AS n FROM {{MODEL}}', "simple_sql"),
                ('SELECT SUM("sales") AS s, MAX("order date") AS d FROM {{MODEL}}', "simple_sql"),
                ('SELECT AVG(s) AS a FROM (SELECT "region", SUM("sales") AS s FROM {{MODEL}} GROUP BY 1) t', "expert_sql"),
                ('SELECT "region", SUM(SUM("sales")) OVER () AS t FROM {{MODEL}} GROUP BY 1', "expert_sql"),
                ("", "")):
            self.assertEqual(am.sql_path(sql, self.METRICS), want, sql)
        self.assertEqual(am.sql_path('SELECT SUM("sales") FROM m', []), "")      # the model's metrics aren't known

    def bank(self):
        plain, filtered = 'SELECT SUM("sales") AS s FROM {{MODEL}}', "SELECT SUM(\"sales\") AS s FROM {{MODEL}} WHERE \"region\" = 'N'"
        return {"model": "m", "questions": [question("Q1", plain, expected_path="simple_sql"),
                                            question("Q2", filtered, expected_path="governed_metric"),
                                            question("Q3", plain, expected_path="governed_metric")]}

    def test_new_sql_sets_the_path_unless_it_is_given(self):
        bank = self.bank()
        new = 'SELECT "region", SUM("margin %") AS s FROM {{MODEL}} GROUP BY 1'
        kw = {"reason_kind": "new_object", "reason": "r", "model_metrics": self.METRICS}
        self.assertEqual(am.set_question_sql(bank, "Q1", sql=new, **kw)["expected_path"], "governed_metric")
        self.assertEqual(am.set_question_sql(bank, "Q2", sql=new, path="simple_sql", **kw)["expected_path"], "simple_sql")

    def test_coverage_counts_the_sql_and_labels_can_be_corrected(self):
        bank = self.bank()
        self.assertEqual(am.path_mismatches(bank, self.METRICS), {"Q1": "governed_metric", "Q2": "simple_sql"})
        scope = scope_of("region", metrics=("sales",))
        labels_only = {"questions": [{"id": q["id"], "verdict": "ungraded", "expected_path": q["expected_path"]} for q in bank["questions"]]}
        out = am.grade_bank(bank, {"results": []}, scope=scope, previous=labels_only)
        self.assertEqual(out["summary"]["coverage"]["governed_metric"], 2)
        self.assertIsNone(out["summary"]["coverage"]["before"]["governed_metric"])   # labels don't compare with the SQL
        again = am.grade_bank(bank, {"results": []}, scope=scope, previous=out)
        self.assertEqual((again["summary"]["coverage"]["before"]["governed_metric"], again["answerability"]["simpler_path"]), (2, []))
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        for name, doc in (("bank.json", bank), ("scope.json", scope)):
            Path(d, name).write_text(json.dumps(doc), encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            code = am.main(["question-edit", "--bank", os.path.join(d, "bank.json"), "--paths-from-sql", "--reason-kind", "error",
                            "--reason", "labels from the SQL"])
        fixed = json.loads(Path(d, "bank.json").read_text(encoding="utf-8"))
        self.assertEqual((code, [q["expected_path"] for q in fixed["questions"]]), (0, ["governed_metric", "simple_sql", "governed_metric"]))


class QuotedNameTests(unittest.TestCase):
    """A keyword, comma or parenthesis inside a quoted name isn't SQL."""

    def test_output_columns(self):
        sql = 'SELECT "from store" AS v, "size, (cm" , COUNT("select count") AS n FROM "m" GROUP BY 1, 2'
        self.assertEqual(am.output_columns(sql), ["v", "size, (cm", "n"])

    def test_group_by_items(self):
        sql = 'SELECT "from store", "group by rule, old" AS r, SUM("sales") AS s FROM "m" GROUP BY 1, r ORDER BY 3'
        self.assertEqual(am.group_by_items(sql), ['"from store"', '"group by rule, old"'])

    def test_a_form_in_a_limited_subquery_is_no_function_call(self):
        sql = 'SELECT COUNT(*) AS n FROM (SELECT {} AS v FROM "m" GROUP BY 1 ORDER BY 1 LIMIT 1000) t'
        self.assertEqual(am.attribute_subquery_lint(sql.format('"order date (month) (id)"')), [])
        self.assertEqual(len(am.attribute_subquery_lint(sql.format('CAST("order date (month) (id)" AS VARCHAR)'))), 1)

class ExportKeptTests(unittest.TestCase):
    def test_an_earlier_export_is_set_aside(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "before_phase3.json")
        self.assertEqual(bm._set_aside(path), "")
        kept = []
        for text in ("one", "two"):
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            os.utime(path, (1_700_000_000, 1_700_000_000))
            kept.append(bm._set_aside(path))
        self.assertFalse(os.path.exists(path))
        self.assertEqual([Path(k).read_text(encoding="utf-8") for k in kept], ["one", "two"])


if __name__ == "__main__":
    unittest.main()
