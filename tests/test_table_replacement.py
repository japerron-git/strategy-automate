"""A table that takes the place of another in a model, by hand in Studio: the instruction names what the new table takes over, and
the comparison stops the phase while that is only half done. Seen live 2026-12-29: the step said "add the CSV as a new table",
the old table and a second attribute stayed, and the phase ended as done."""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _hermetic  # noqa: E402,F401  (scrub MSTR_*/proxy env, private secret store)

import contextlib
import copy
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "skills", "strategy-model-assessment", "scripts"))
import assess_model as am  # noqa: E402

ORDERS, OLD, NEW = ({"objectId": i, "name": n} for i, n in (("T1", "ORDERS"), ("T2", "status_map.csv"), ("T3", "status_map_2.csv")))


def table(ref, *columns):
    return {"information": ref, "physicalTable": {"columns": [{"information": {"name": c}, "columnName": c} for c in columns]}}


def attribute(oid, name, column, lookup, *tables):
    return {"information": {"objectId": oid, "name": name}, "attributeLookupTable": lookup,
            "forms": [{"name": "ID", "expressions": [{"expression": {"text": column}, "tables": [t]} for t in tables]}]}


def link(on):
    return {"parent": {"objectId": "A2", "name": "Status Group"}, "child": {"objectId": "A1", "name": "Status"},
            "relationshipTable": on, "relationshipType": "one_to_many"}


def model(tables, attributes, relationships):
    return {"model": {"tables": tables, "attributes": attributes, "factMetrics": [], "hierarchy": {"relationships": relationships}}}


BEFORE = model([table(ORDERS, "STATUS", "AMOUNT"), table(OLD, "STATUS", "status_group")],
               [attribute("A1", "Status", "STATUS", ORDERS, ORDERS, OLD), attribute("A2", "Status Group", "[status_group]", OLD, OLD)],
               [link(OLD)])
DONE = model([table(ORDERS, "STATUS", "AMOUNT"), table(NEW, "STATUS", "status_group", "status_note")],
             [attribute("A1", "Status", "STATUS", NEW, ORDERS, NEW), attribute("A2", "Status Group", "[status_group]", NEW, NEW),
              attribute("A9", "Status Note", "status_note", NEW, NEW)],
             [link(NEW)])


def changed(doc, edit):
    doc = copy.deepcopy(doc)
    edit(doc["model"])
    return doc


class ReplacedTableTests(unittest.TestCase):
    def diff(self, after, *more):
        folder = tempfile.mkdtemp(prefix="repl-")
        self.addCleanup(shutil.rmtree, folder, True)
        paths = []
        for name, doc in (("b.json", BEFORE), ("a.json", after)):
            paths.append(os.path.join(folder, name))
            with open(paths[-1], "w", encoding="utf-8") as f:
                json.dump(doc, f)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = am.main(["relationship-diff", "--before", paths[0], "--after", paths[1], "--stop-on-type-change", *more])
        return code, json.loads(out.getvalue()), err.getvalue()

    def test_a_whole_replacement_passes(self):
        code, out, err = self.diff(DONE, "--replaced", "status_map")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out["replaced"], [{"table": "status_map.csv", "by": ["status_map_2.csv"], "problems": []}])
        self.assertEqual([x["after"] for x in out["table_changed"]], ["status_map_2.csv"])       # moved, not lost
        self.assertEqual([x["attribute"] for x in out["planned"]["lookup_changed"]], ["status group"])

    def test_the_old_table_beside_the_new_one_stops(self):
        def both(m):
            m["tables"].append(table(OLD, "STATUS", "status_group"))
        code, _, err = self.diff(changed(DONE, both), "--replaced", "status_map.csv")
        self.assertEqual(code, 1)
        self.assertIn("the old table 'status_map.csv' is still in the model", err)

    def test_a_second_attribute_for_a_replaced_column_stops(self):
        def second(m):
            m["attributes"][1] = attribute("A2", "Status Group", "[status_group]", OLD, OLD)
            m["attributes"].append(attribute("A8", "Status Group (1)", "status_group", NEW, NEW))
        code, _, err = self.diff(changed(DONE, second), "--replaced", "status_map.csv")
        self.assertEqual(code, 1)
        self.assertIn("attribute 'Status Group' read status_group from the old table and nothing from the new one", err)
        self.assertIn("delete 'Status Group (1)'", err)
        self.assertNotIn("Status Note", err)                    # a column the old table didn't have may get an attribute

    def test_a_table_whose_columns_have_other_names_passes(self):
        other = {"objectId": "T7", "name": "DIM_STATUS"}

        def from_a_source(m):
            m["tables"][1] = table(other, "STATUS_CD", "GROUP_NM")
            m["attributes"] = [attribute("A1", "Status", "STATUS", other, ORDERS), attribute("A2", "Status Group", "GROUP_NM", other, other)]
            m["attributes"][0]["forms"][0]["expressions"].append({"expression": {"text": "STATUS_CD"}, "tables": [other]})
            m["hierarchy"]["relationships"] = [link(other)]
        code, out, err = self.diff(changed(DONE, from_a_source), "--replaced", "status_map.csv")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out["replaced"][0]["by"], ["DIM_STATUS"])

    def test_a_table_the_model_already_had_can_take_over(self):
        def merged(m):
            m["tables"] = [table(ORDERS, "STATUS", "AMOUNT", "status_group")]
            m["attributes"] = [attribute("A1", "Status", "STATUS", ORDERS, ORDERS), attribute("A2", "Status Group", "status_group", ORDERS, ORDERS)]
            m["hierarchy"]["relationships"] = [link(ORDERS)]
        code, out, err = self.diff(changed(DONE, merged), "--replaced", "status_map.csv")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out["replaced"][0]["by"], ["ORDERS"])

    def test_a_fact_metric_left_on_the_old_table_stops(self):
        def fact(on):
            return {"information": {"objectId": "F1", "name": "Weight"}, "fact": {"expressions": [
                {"expression": {"text": "weight"}, "tables": [on]}]}}
        before, after = (changed(d, lambda m, on=on: m["factMetrics"].append(fact(on))) for d, on in ((BEFORE, OLD), (DONE, ORDERS)))
        out = am.replaced_table(before, after, "status_map.csv")
        self.assertEqual(out["problems"], ["fact metric 'Weight' read weight from the old table and nothing from the new one"])

    def test_a_relationship_that_went_with_the_old_table_stops(self):
        code, out, err = self.diff(changed(DONE, lambda m: m["hierarchy"].update(relationships=[])), "--replaced", "status_map.csv")
        self.assertEqual(code, 1)
        self.assertIn("STOP: 1 relationship(s) lost: status group -> status", err)
        self.assertEqual(out["replaced"][0]["problems"], [])

    def test_a_deleted_table_with_nothing_in_its_place_stops(self):
        def gone(m):
            m["tables"].pop()
            m["attributes"].pop(1)
        code, _, err = self.diff(changed(BEFORE, gone), "--replaced", "status_map.csv")
        self.assertEqual(code, 1)
        self.assertIn("attribute 'Status Group' read status_group from the old table and nothing from the new one", err)
        self.assertIn("STOP: 1 attribute(s) gone", err)

    def test_the_same_table_without_a_new_one_is_said_not_judged(self):
        code, _, err = self.diff(BEFORE, "--replaced", "status_map.csv")
        self.assertEqual(code, 0)
        self.assertIn("NOTE: table 'status_map.csv'", err)

    def test_the_comparison_at_the_end_of_the_phase_accepts_it_too(self):
        out = am.relationship_diff(BEFORE, DONE, {"lookups": ["Status"], "replaced": ["status_map.csv"]})
        self.assertEqual((out["lost"], out["lookup_changed"], out["not_applied"]), ([], [], []))


class ReplacementPlanTests(unittest.TestCase):
    def plan(self, export=None, extends="status_map.csv", more=()):
        args = {"csv": "lookups/status_map_2.csv", "key_attribute": "Status", "extends_table": extends,
                "keep_columns": ["STATUS", "status_group"], "columns": ["STATUS", "status_group", "status_note"],
                "new_attributes": ["status_group", "status_note"]}
        actions = [{"kind": "add_lookup_table", "args": a} for a in (args, *more)]
        plan = am.build_plan({"model": "Sales", "findings": [{"id": "F1", "title": "t", "category": "lookup", "status": "approved",
                                                              "impact": "low", "effort": "small",
                                                              "tests": ["Q1"], "actions": actions}]}, model_id="MID", export=export)
        (step,) = [s for p in plan["phases"] for s in p["steps"] if s["kind"] == "add_lookup_table"]
        return plan, step

    def test_the_instruction_names_attributes_relationships_and_the_deletion(self):
        plan, step = self.plan(BEFORE)
        self.assertEqual(plan["problems"], [])
        self.assertEqual(step["title"], "Replace 1 lookup table")
        for part in ("Replace the table 'status_map.csv'", "STATUS -> attribute 'Status'", "status_group -> attribute 'Status Group'",
                     "Status Group -> Status (one to many)", "Delete the old table, 'status_map.csv'",
                     "each related to 'Status': status_note\n"):          # the column that is kept is no new attribute
            self.assertIn(part, step["manual"])
        self.assertNotIn("Add a lookup table", step["manual"])
        self.assertEqual(plan["files"]["ignore/apply/sales/specs/expected_phase_2.json"]["replaced"], ["status_map.csv"])
        self.assertEqual(step["guard_after"][1]["argv"][-2:], ["--replaced", "status_map.csv"])

    def test_a_table_of_a_data_source_takes_the_place_of_one(self):
        action = {"kind": "add_lookup_table", "args": {"key_attribute": "Status", "extends_table": "status_map.csv",
                                                       "source_table": {"datasource": "DW", "namespace": "SALES", "table": "DIM_STATUS"}}}
        plan = am.build_plan({"model": "Sales", "findings": [{"id": "F1", "title": "t", "category": "lookup", "status": "approved",
                                                              "impact": "low", "effort": "small", "tests": ["Q1"],
                                                              "actions": [action]}]}, model_id="MID", export=BEFORE)
        self.assertEqual(plan["problems"], [])
        (step,) = [s for p in plan["phases"] for s in p["steps"] if s["kind"] == "add_lookup_table"]
        self.assertIsNone(step["apply"])
        self.assertIn("Add the new table: 'DIM_STATUS' (SALES, data source DW)", step["manual"])
        self.assertNotRegex(step["manual"], r"(?i)\bfile\b|import settings|<csv")
        self.assertEqual(step["guard_after"][1]["argv"][-2:], ["--replaced", "status_map.csv"])

    def test_without_an_export_it_says_what_to_look_up(self):
        _, step = self.plan()
        self.assertIn("STATUS, status_group -> the attributes and metrics that read them from 'status_map.csv' now", step["manual"])

    def test_a_table_the_model_does_not_have_is_a_problem(self):
        plan, _ = self.plan(BEFORE, extends="other.csv")
        self.assertIn("extends_table names 'other.csv'", " ".join(plan["problems"]))

    def test_new_and_replaced_tables_in_one_step(self):
        _, step = self.plan(BEFORE, more=[{"csv": "lookups/region.csv", "key_attribute": "Region", "new_forms": ["region name"]}])
        self.assertEqual(step["title"], "Add 1 and replace 1 lookup tables")
        self.assertLess(step["manual"].index("Add a lookup table"), step["manual"].index("Replace the table"))
        self.assertEqual(step["manual"].count("lookups/region.csv"), 1)


class AnyTableTests(unittest.TestCase):
    """replace_table: a table that is nobody's lookup, here one with a fact metric."""

    TARGETS, NEWER = ({"objectId": i, "name": n} for i, n in (("T8", "targets.csv"), ("T9", "targets_2.csv")))

    def export(self, on):
        def edit(m):
            m["information"] = {"name": "Store Sales", "objectId": "M"}
            m["tables"].append(table(on, "STATUS", "TARGET"))
            m["attributes"][0]["forms"][0]["expressions"].append({"expression": {"text": "STATUS"}, "tables": [on]})
            m["factMetrics"].append({"information": {"objectId": "F1", "name": "Target"}, "fact": {"expressions": [
                {"expression": {"text": "TARGET"}, "tables": [on]}]}})
        return changed(BEFORE, edit)

    def plan(self, export=True, **args):
        with contextlib.redirect_stderr(io.StringIO()):
            return am.build_plan({"version": 1, "model": "Store Sales", "findings": [{
                "id": "F1", "title": "Newer targets", "category": "table", "impact": "medium", "effort": "small", "status": "approved",
                "evidence": {"questions": []}, "recommendation": "r", "tests": ["Q1"],
                "actions": [{"kind": "replace_table", "args": {"table": "targets.csv", **args}}]}]}, model_id="M",
                export=self.export(self.TARGETS) if export else None)

    def test_it_is_a_step_by_hand_that_names_what_reads_the_table(self):
        plan = self.plan(csv="targets_2.csv", columns=["STATUS", "TARGET"])
        self.assertEqual(plan["problems"], [])
        (step,) = [s for p in plan["phases"] for s in p["steps"]]
        self.assertEqual((plan["phases"][0]["phase"], step["title"]), (1, "Replace 1 table"))
        self.assertEqual(step["manual"].splitlines(), [
            "Replace the table 'targets.csv':",
            "  a. Add the new table: ignore/apply/store-sales/lookups/targets_2.csv",
            "     Column types: as in the old table.",
            "  b. Map its columns to what reads the old table now:",
            "     STATUS -> attribute 'Status'",
            "     TARGET -> fact metric 'Target'",
            "     Studio may make new attributes or metrics for the mapped columns: delete those.",
            "  c. Delete the old table, 'targets.csv', from the model. Never delete an attribute the model had before: the metrics that filter on it go with it.",
            "  d. Save.", "", "Don't publish yet: the phase asks for that once, at the end."])
        for word in ("<key", "None", "key column", "lookup", "sources file", "import settings"):
            self.assertNotIn(word, step["manual"].replace("/lookups/", "/"))       # the folder its file goes to
        self.assertTrue(any("--replaced" in g["argv"] for g in step["guard_after"]))

    def test_it_can_come_from_a_data_source(self):
        plan = self.plan(source_table={"datasource": "WH", "namespace": "S", "table": "TARGETS_2027"})
        self.assertEqual(plan["problems"], [])
        self.assertIn("'TARGETS_2027' (S, data source WH)", plan["phases"][0]["steps"][0]["manual"])

    def test_what_is_missing_is_a_problem(self):
        self.assertTrue(any("--model-export" in p for p in self.plan(export=False, csv="t.csv")["problems"]))
        self.assertTrue(any("either csv or source_table" in p for p in self.plan()["problems"]))
        self.assertTrue(any("drops ['TARGET']" in p for p in self.plan(csv="t.csv", columns=["STATUS"])["problems"]))
        self.assertTrue(any("no such table" in p for p in self.plan(csv="t.csv", table="other")["problems"]))

    def test_a_metric_left_on_the_old_table_stops_the_phase(self):
        before = self.export(self.TARGETS)
        beside = changed(before, lambda m: m["tables"].append(table(self.NEWER, "STATUS", "TARGET")))
        self.assertTrue(am.relationship_diff(before, beside, {"replaced": ["targets.csv"]})["replaced"][0]["problems"])
        whole = am.relationship_diff(before, self.export(self.NEWER), {"replaced": ["targets.csv"]})
        self.assertEqual(whole["replaced"][0]["problems"], [])


if __name__ == "__main__":
    unittest.main()
