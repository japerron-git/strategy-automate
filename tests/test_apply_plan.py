"""The apply command (apply_core.py, apply_plan.py): plans made by the real planner, run against a stand-in model."""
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
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "skills", "strategy-model-assessment", "scripts")
sys.path.insert(0, SCRIPTS)

import apply_core as core
import test_table_replacement as trt
import apply_plan as cli
import assess_model as am
import object_ids

MID = "0123456789ABCDEF0123456789ABCDEF"
TABLE, OTHER_TABLE = "A" * 32, "B" * 32


def finding(fid, actions, category="missing_metric", **kw):
    return {"id": fid, "title": f"Finding {fid}", "category": category, "impact": "medium", "effort": "small",
            "evidence": {"questions": ["Q1"]}, "recommendation": "r", "actions": actions, "risks": [], "depends_on": [],
            "tests": ["Q1"], "status": "approved", **kw}


def conditional(name, source="sales", **kw):
    return {"kind": "create_conditional_metric", "args": {"name": name, "source_metric": source, "attribute": "region",
                                                          "elements": ["North"], **kw}}


def compound(name, formula, **kw):
    return {"kind": "create_compound_metric", "args": {"name": name, "formula": formula, "join": "outer", **kw}}


class Model:
    """Stands for the tenant: keeps names, answers the plan's commands as build_mosaic.py would, counts what was written."""

    def __init__(self, root):
        self.root = root
        self.metrics = {"sales", "returns", "orders"}
        self.attributes = {"region": "a1", "region (1)": "a2", "customer": "c1", "order date": "d1"}
        self.relationships = {("order date", "customer"): ["one_to_many", ""]}
        self.used_by: dict = {}      # metric -> the metrics that read it
        self.fail_apply, self.lose_on, self.invalid_after_publish = set(), "", False
        self.calls, self.writes = [], []

    def export(self):
        def info(name, oid):
            return {"information": {"name": name, "objectId": oid}}
        attrs = []
        for n, oid in self.attributes.items():
            a = info(n, oid.upper().ljust(32, "0"))
            a["relationships"] = [{"parent": info(p, "")["information"], "child": info(c, "")["information"],
                                   "relationshipTable": {"name": "orders"}, "relationshipType": t, "relationshipStatus": s}
                                  for (p, c), (t, s) in self.relationships.items() if p == n]
            attrs.append(a)
        return {"model": [{**info("Store Sales", MID), "tables": [info("orders", TABLE)], "attributes": attrs,
                           "factMetrics": [], "metrics": [info(m, "") for m in sorted(self.metrics)]}]}

    def __call__(self, argv, root, show):
        self.calls.append(argv[2:])
        out = io.StringIO()
        if argv[1] == am.ASSESS_SCRIPT:
            here = os.getcwd()
            os.chdir(root)
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    code = am.main(argv[2:])
            finally:
                os.chdir(here)
        else:
            code, text = self.build(argv[2:])
            out.write(text)
        for line in out.getvalue().splitlines():
            show(line)
        return code, out.getvalue()

    def build(self, a):
        def flag(f):
            return a[a.index(f) + 1] if f in a else ""
        cmd, dry, name = a[0], "--dry-run" in a, flag("--name").lower()
        if cmd == "export-model":
            path = os.path.join(self.root, flag("--out"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self.export(), f)
            return 0, '{"ok": true}'
        if cmd == "publish":
            if self.invalid_after_publish:
                for v in self.relationships.values():
                    v[1] = "invalid"
            return 0, "  ! publish NOT CONFIRMED: publishStatus has listed no table"
        if cmd == "certify":
            return 0, "OK certified"
        if not dry and cmd in self.fail_apply | {n for n in self.fail_apply if n == name}:
            return 1, "FATAL: the server refused it"
        if not dry and name in self.fail_apply:
            return 1, "FATAL: the server refused it"
        if cmd in ("create-conditional-metric", "create-compound-metric"):
            used = [flag("--source-metric").lower()] if cmd == "create-conditional-metric" else \
                [x.lower() for x in re.findall(r"\[([^\]]+)\]", flag("--formula"))]
            gone = [u for u in used if u not in self.metrics]
            if gone:
                return 1, f"FATAL: formula: no fact or derived metric matches [{gone[0]}]"
            if name in self.metrics and "--replace" not in a:
                return 1, f"FATAL: a derived metric named '{name}' already exists"
            if not dry:
                self.metrics.add(name)
                self.writes.append(name)
            return 0, json.dumps({"ok": True, "dry_run": dry, "warnings": ["a constant in the formula"] if "100" in flag("--formula") else []})
        if cmd == "delete-derived-metric":
            users = sorted(self.used_by.get(name, set()) & self.metrics)
            if users:
                return 1, json.dumps({"ok": False, "dependents": [{"name": u} for u in users]}) + f"\nFATAL: '{name}' is used by {users}"
            if not dry:
                self.metrics.discard(name)
                self.writes.append(f"-{name}")
            return 0, "{}"
        if cmd == "rename-describe":
            with open(os.path.join(self.root, flag("--spec")), encoding="utf-8") as f:
                items = json.load(f)["items"]
            for it in items:
                if it["current_name"].lower() not in self.metrics:
                    return 1, f"FATAL: no object named '{it['current_name']}'"
                if not dry and it.get("new_name"):
                    self.metrics.discard(it["current_name"].lower())
                    self.metrics.add(it["new_name"].lower())
                    self.writes.append(it["new_name"].lower())
            return 0, "{}"
        if cmd == "merge-attributes":
            gone, into = (x.lower() for x in flag("--merge").split(" -> "))
            if not dry:
                self.attributes.pop(gone)
                self.writes.append(f"merge {gone}")
                if self.lose_on == "merge":
                    self.relationships.clear()
            return 0, f"would merge {gone} into {into}"
        if cmd == "wire-relationships":
            if not dry:
                self.relationships[("order date", "customer")] = ["many_to_many", ""]
                self.writes.append("wire")
            return 0, "OK would change order date->customer"
        return 0, "{}"


class ApplyCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="apply-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.model = Model(self.root)
        self.screen, self.asked = [], []

    def plan(self, *findings, **kw):
        plan = am.build_plan({"version": 1, "model": "Store Sales", "findings": list(findings)}, model_id=MID,
                             bundle_dir="ignore/apply/store-sales", **kw)
        self.assertEqual(plan["problems"], [])
        return json.loads(json.dumps(plan))

    def run_phase(self, plan, phase, answers="", default="y"):
        """answers: one letter per question, then `default`. Returns (exit code, text of the stop)."""
        given = iter(answers)

        def ask(q):
            a = next(given, default)
            self.asked.append((q.kind, [s.n for s in q.steps], a))
            return a
        ph = core.phase_of(plan, phase)
        self.assertEqual(core.install(plan, ph, self.root, self.root), [])
        log = core.Log(core.bundle_of(plan, self.root), phase, self.screen.append)
        self.phase_run = core.PhaseRun(plan, phase, root=self.root, ask=ask, log=log, run=self.model)
        try:
            self.phase_run.run_all("Store Sales")
            return 0, ""
        except core.Stop as e:
            return e.code, e.text
        finally:
            for line in self.phase_run.summary():
                log.say(line)
            log.close()

    def statuses(self):
        return {int(n): r["status"] for n, r in self.phase_run.results["steps"].items()}

    def text(self):
        return "\n".join(self.screen)

    def bundle(self, *parts):
        return os.path.join(self.root, "ignore", "apply", "store-sales", *parts)


class OrderTests(ApplyCase):
    def groups(self, plan, phase=5):
        steps = [core.read_step(i, st, plan["files"]) for i, st in enumerate(core.phase_of(plan, phase)["steps"], 1)
                 if st.get("apply") or st.get("manual")]
        return [[s.n for s in g] for g in core.group_steps(steps)]

    def test_steps_that_build_on_others_come_after_them_and_the_rest_share_a_question(self):
        plan = self.plan(finding("F1", [conditional("north"), compound("north share", "[north] / [sales]")]),
                         finding("F2", [conditional("north returns", "returns"), compound("return share", "[north returns] / [north]")]),
                         finding("F3", [compound("net", "[sales] - [returns]")]))
        self.assertEqual(self.groups(plan), [[1, 3, 5], [2, 4]])

    def test_a_rename_that_frees_a_name_goes_before_the_step_that_takes_it(self):
        plan = self.plan(finding("F1", [{"kind": "rename_describe", "args": {"items": [
            {"object_type": "metric", "current_name": "sales", "new_name": "sales (all)"}]}}, conditional("sales", "sales (all)"),
            compound("net", "[sales] - [returns]")]))
        self.assertEqual([len(g) for g in self.groups(plan)], [1, 1, 1])
        self.assertEqual(self.run_phase(plan, 5)[0], 0)
        self.assertEqual(self.model.writes, ["sales (all)", "sales", "net"])

    def test_nothing_moves_across_a_step_done_by_hand_or_asked_alone(self):
        plan = self.plan(finding("F1", [conditional("a"), {"kind": "manual", "steps": "Set the condition of 'a' in Studio"},
                                        conditional("b"), {"kind": "delete_derived_metric", "args": {"name": "orders"}},
                                        conditional("c")]))
        self.assertEqual(self.groups(plan), [[1], [2], [3], [4], [5]])

    def test_a_description_that_names_another_metric_is_no_dependency(self):
        plan = self.plan(finding("F1", [conditional("a"), conditional("b", description="[a] is the other half")]))
        self.assertEqual(self.groups(plan), [[1, 2]])

    def test_a_step_that_reads_a_name_before_it_is_replaced_stays_before(self):
        plan = self.plan(finding("F1", [compound("net", "[sales] - [returns]"), conditional("sales", "orders", replace=True)]))
        self.assertEqual(self.groups(plan), [[1], [2]])

    def test_the_helpers_of_a_weighted_average_are_known_by_their_default_names(self):
        plan = self.plan(finding("F1", [
            {"kind": "create_weighted_average", "args": {"name": "avg price", "value_metric": "sales", "weight_metric": "orders",
                                                         "entity_attribute": "customer"}},
            compound("x", "[avg price numerator] / [orders]")]))
        self.assertEqual(self.groups(plan), [[1], [2]])

    def test_a_filter_value_is_not_an_object(self):
        plan = self.plan(finding("F1", [conditional("north"), conditional("big north", "orders", **{"and": [["customer", "north"]]})]))
        self.assertEqual(self.groups(plan), [[1, 2]])       # 'North' is a region here, not the metric 'north'

    def test_an_unknown_kind_is_asked_alone(self):
        st = {"kind": "something_new", "dry_run": {"argv": ["p", am.BUILD_SCRIPT, "x"]}, "apply": {"argv": ["p", am.BUILD_SCRIPT, "x"]}}
        self.assertTrue(core.read_step(1, st, {}).alone)


class RunTests(ApplyCase):
    def test_a_phase_with_dependent_steps_asks_twice_and_applies_all(self):
        plan = self.plan(finding("F1", [conditional("north"), compound("north share", "[north] / ([sales] / 100)"), conditional("south")]))
        self.assertEqual(self.run_phase(plan, 5), (0, ""))
        self.assertEqual(self.asked, [("begin", [], "y"), ("group", [1, 3], "y"), ("step", [2], "y"), ("command", [], "y")])
        self.assertEqual(self.model.writes, ["north", "south", "north share"])
        self.assertIn("! a constant in the formula", self.text())
        self.assertEqual(self.model.calls[-1][0], "certify")

    def test_every_write_has_its_dry_run_and_an_answer_first(self):
        plan = self.plan(finding("F1", [conditional("north"), conditional("south")]))
        self.run_phase(plan, 5, "yo" + "yn")
        self.assertEqual(self.model.writes, ["north"])
        cmds = [("dry" if "--dry-run" in c else "write") for c in self.model.calls]
        self.assertEqual(cmds, ["dry", "dry", "write"])
        self.assertEqual(self.statuses(), {1: "applied"})

    def test_a_skipped_step_skips_what_builds_on_it_and_both_are_listed(self):
        plan = self.plan(finding("F1", [conditional("north"), compound("north share", "[north] / [sales]"), conditional("south")]))
        code, _ = self.run_phase(plan, 5, "yo" + "sy")
        self.assertEqual((code, self.statuses()), (0, {1: "skipped", 2: "skipped", 3: "applied"}))
        self.assertIn("builds on step 1", self.phase_run.results["steps"]["2"]["why"])
        self.assertIn("Skipped:", self.text())
        self.assertEqual(self.model.writes, ["south"])

    def test_a_failed_change_stops_the_phase_and_a_rerun_goes_on_from_it(self):
        plan = self.plan(finding("F1", [conditional("a"), conditional("b"), conditional("c"), compound("d", "[c] - [a]")]))
        self.model.fail_apply = {"b"}
        code, why = self.run_phase(plan, 5)
        self.assertEqual((code, self.statuses()), (1, {1: "applied", 2: "failed"}))
        self.assertIn("Step 2 failed", why)
        self.assertIn("Not reached: 3, 4", self.text())
        self.assertNotIn("certify", [c[0] for c in self.model.calls])
        self.model.fail_apply = set()
        self.assertEqual(self.run_phase(plan, 5)[0], 0)
        self.assertEqual(self.model.writes, ["a", "b", "c", "d"])          # a was not written twice
        self.assertIn("1 of 4 steps are done", self.text())

    def test_a_dry_run_that_fails_is_tried_again_after_its_group(self):
        # the plan can't tell that step 1 needs step 2: only the dry run does
        plan = self.plan(finding("F1", [conditional("a"), conditional("b")]))
        real = self.model.build
        self.model.build = lambda a: (1, "FATAL: needs b first") if "a" in a and "b" not in self.model.metrics and a[0] != "export-model" else real(a)
        self.assertEqual(self.run_phase(plan, 5)[0], 0)
        self.assertEqual(self.model.writes, ["b", "a"])

    def test_a_dry_run_that_keeps_failing_is_the_users_call(self):
        plan = self.plan(finding("F1", [conditional("a"), conditional("sales"), compound("z", "[sales] - [a]")]))
        code, _ = self.run_phase(plan, 5, "y" + "y" + "d")                    # 'sales' exists: said to be done already
        self.assertEqual((code, self.statuses()), (0, {1: "applied", 2: "by_hand", 3: "applied"}))
        self.assertEqual([a[0] for a in self.asked][:3], ["begin", "step", "failed"])
        self.assertIn("already exists", self.text())

    def test_a_stop_keeps_what_was_done_and_says_so(self):
        plan = self.plan(finding("F1", [conditional("a"), compound("b", "[a] - [sales]")]))
        code, why = self.run_phase(plan, 5, "yyn")
        self.assertEqual((code, self.model.writes), (3, ["a"]))
        self.assertIn("Stopped by you", why)
        with open(self.bundle("phase_5_results.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["steps"]["1"]["status"], "applied")

    def test_no_at_the_first_question_changes_nothing(self):
        plan = self.plan(finding("F1", [conditional("a")]))
        self.assertEqual((self.run_phase(plan, 5, "n")[0], self.model.calls), (3, []))

    def test_an_interrupted_step_is_not_taken_for_done(self):
        plan = self.plan(finding("F1", [conditional("a"), conditional("b")]))
        real = self.model.build

        def cut(a):
            if "b" in a and "--dry-run" not in a:
                raise KeyboardInterrupt
            return real(a)
        self.model.build = cut
        with self.assertRaises(KeyboardInterrupt):
            self.run_phase(plan, 5)
        self.model.build = real
        self.run_phase(plan, 5)
        self.assertIn("cut off while this step was being applied: 2.", self.text())
        self.assertEqual(self.model.writes, ["a", "b"])

    def test_a_step_by_hand_can_be_left_undone(self):
        plan = self.plan(finding("F1", [conditional("a"), {"kind": "manual", "steps": ["Open 'a'", "Set its condition"]}]))
        self.run_phase(plan, 5, "yss")
        self.assertEqual(self.statuses(), {1: "skipped", 2: "skipped"})
        self.assertIn("names something step 1 would have made", self.text())
        self.assertIn("Nothing was applied", self.text())

    def test_a_step_that_deletes_is_named_as_such(self):
        plan = self.plan(finding("F1", [{"kind": "delete_derived_metric", "args": {"name": "orders"}}]))
        self.run_phase(plan, 5)
        self.assertIn("DELETE the metric orders", self.text())

    def test_a_metric_another_one_reads_is_never_offered_for_deletion(self):
        self.model.used_by = {"orders": {"sales"}}
        plan = self.plan(finding("F1", [{"kind": "delete_derived_metric", "args": {"name": "orders"}}]))
        self.run_phase(plan, 5, "ys")
        self.assertEqual([a[0] for a in self.asked][:2], ["begin", "failed"])
        self.assertIn("'orders' is used by ['sales']", self.text())
        self.assertIn("orders", self.model.metrics)

    def test_a_preview_knows_that_an_earlier_step_deletes_the_reader(self):
        self.model.used_by = {"orders": {"sales"}}
        drop = [{"kind": "delete_derived_metric", "args": {"name": n}} for n in ("sales", "orders")]
        for steps, failed in ((drop, 0), (drop[::-1], 1)):
            plan = self.plan(finding("F1", steps))
            self.assertEqual(core.install(plan, core.phase_of(plan, 5), self.root, self.root), [])
            log = core.Log(core.bundle_of(plan, self.root), 5, self.screen.append, "preview")
            run = core.PhaseRun(plan, 5, root=self.root, ask=lambda q: "n", log=log, run=self.model)
            self.assertEqual(run.preview(), failed)
            log.close()
            shutil.rmtree(self.bundle())
        self.assertIn("only after step 1: it is used there", self.text())
        self.assertEqual(self.model.writes, [])


class StructureTests(ApplyCase):
    """Phase 3: exports around the steps, the comparison, the publish from Studio."""

    def structure(self):
        return self.plan(
            finding("F1", [{"kind": "merge_attributes", "args": {"remove": "region (1)", "into": "region"}}], "attribute"),
            finding("F2", [{"kind": "wire_relationships", "args": {"relationships": [
                {"parent_attribute": "order date", "child_attribute": "customer", "type": "many_to_many",
                 "retype_from": "one_to_many", "relationship_table": "orders"}]}}], "relationship"))

    def test_a_merge_and_a_retype_are_asked_one_by_one_and_compared(self):
        code, why = self.run_phase(self.structure(), 3)
        self.assertEqual((code, why), (0, ""))
        self.assertEqual([a[0] for a in self.asked], ["begin", "step", "step", "command", "studio", "command"])
        self.assertEqual([c[0] for c in self.model.calls],
                         ["export-model", "merge-attributes", "merge-attributes", "wire-relationships", "wire-relationships",
                          "export-model", "relationship-diff", "publish", "certify", "export-model", "relationship-diff"])
        self.assertIn("(the first one is deleted)", self.text())
        self.assertIn("The publish was not confirmed", self.text())
        self.assertTrue(os.path.isfile(self.bundle("exports", "before_phase3.json")))

    def test_a_lost_relationship_stops_before_the_publish(self):
        self.model.lose_on = "merge"
        real = self.model.build
        self.model.build = lambda a: (0, "{}") if a[0] == "wire-relationships" else real(a)
        code, why = self.run_phase(self.structure(), 3)
        self.assertEqual(code, 1)
        self.assertIn("the comparison found something to put right", why)
        self.assertEqual(self.text().count("STOP: "), 1)                      # said once, without the raw output around it
        self.assertNotIn('"lost": [', self.text())
        self.assertIn("run the same command again", self.text())
        self.assertIn("STOP: 1 relationship(s) lost", self.text())
        self.assertNotIn("publish", [c[0] for c in self.model.calls])

    def test_a_relationship_invalid_after_the_publish_is_named_twice(self):
        self.model.invalid_after_publish = True
        code, _ = self.run_phase(self.structure(), 3)
        self.assertEqual(code, 0)
        hits = [x for x in self.screen if "order date -> customer is now marked invalid" in x]
        self.assertEqual(len(hits), 2)
        self.assertIn("this plan changed it", hits[0])

    def test_a_rerun_compares_with_the_first_export(self):
        self.model.fail_apply = {"wire-relationships"}
        plan = self.structure()
        self.assertEqual(self.run_phase(plan, 3)[0], 1)
        self.model.fail_apply = set()
        self.assertEqual(self.run_phase(plan, 3)[0], 0)
        exports = [c[c.index("--out") + 1].rsplit("/", 1)[1] for c in self.model.calls if c[0] == "export-model"]
        self.assertEqual(exports.count("before_phase3.json"), 1)
        self.assertEqual(self.model.writes, ["merge region (1)", "wire"])


class ReplacedTableTests(ApplyCase):
    """A column type, then a table replaced by hand: each comparison looks only at what came before it, also on a rerun."""

    def setUp(self):
        super().setUp()
        self.now = trt.BEFORE
        head = {"information": {"name": "Store Sales", "objectId": MID}, "metrics": []}
        self.model.export = lambda: {"model": {**self.now["model"], **head}}
        self.made = self.plan(
            finding("F1", [{"kind": "change_column_type", "args": {"column": "AMOUNT", "type": "double"}}], "data_type"),
            finding("F2", [{"kind": "add_lookup_table", "args": {
                "csv": "status_map_2.csv", "key_attribute": "Status", "extends_table": "status_map.csv",
                "keep_columns": ["STATUS", "status_group"], "columns": ["STATUS", "status_group"]}}], "lookup"))
        with open(os.path.join(self.root, "status_map_2.csv"), "w", encoding="utf-8") as f:
            f.write("STATUS,status_group\nA,Open\n")

    def diffs(self):
        return [c[c.index("--after") + 1].rsplit("/", 1)[1] for c in self.model.calls if c[0] == "relationship-diff"]

    def in_studio(self, doc):
        def ask(q):
            self.asked.append(q.kind)
            if q.kind == "manual":
                self.now = doc
            return "y"
        ph = core.phase_of(self.made, 2)
        self.assertEqual(core.install(self.made, ph, self.root, self.root), [])
        log = core.Log(core.bundle_of(self.made, self.root), 2, self.screen.append)
        run = core.PhaseRun(self.made, 2, root=self.root, ask=ask, log=log, run=self.model)
        try:
            run.run_all("Store Sales")
            return ""
        except core.Stop as e:
            return e.text
        finally:
            log.close()

    def test_it_stops_until_the_replacement_is_whole_and_then_goes_on(self):
        half = trt.changed(trt.DONE, lambda m: m["tables"].append(trt.table(trt.OLD, "STATUS", "status_group")))
        self.assertIn("Stopped around step 2: the comparison found something to put right", self.in_studio(half))
        self.assertIn("the old table 'status_map.csv' is still in the model", self.text())
        self.now = trt.changed(trt.DONE, lambda m: m["hierarchy"].update(relationships=[]))
        self.assertIn("around step 2", self.in_studio(None))
        self.assertIn("STOP: 1 relationship(s) lost: status group -> status", self.text())
        self.now = trt.DONE
        self.assertEqual(self.in_studio(None), "")
        self.assertEqual(self.asked.count("manual"), 1)
        self.assertEqual(self.diffs().count("after_types_main.json"), 1)      # passed once; the replacement came after it
        self.assertEqual([c[0] for c in self.model.calls].count("publish"), 1)

    def test_a_step_done_later_is_compared_again(self):
        os.makedirs(core.bundle_of(self.made, self.root))
        run = core.PhaseRun(self.made, 2, root=self.root, ask=lambda q: "y", log=core.Log(
            core.bundle_of(self.made, self.root), 2, self.screen.append), run=self.model)
        self.addCleanup(run.log.close)
        run.results["compared"] = [1, 2]
        run.record(run.steps[1], "skipped", "not done by hand")
        self.assertEqual(run.results["compared"], [1, 2])
        run.record(run.steps[1], "applied", "by hand")
        self.assertEqual(run.results["compared"], [1])


class SkippedAndDoneLaterTests(ApplyCase):
    """A table replacement skipped at first, a merge after it in the same phase, and the replacement done on a rerun."""

    LATER = {"objectId": "A5", "name": "Status (1)"}

    def setUp(self):
        super().setUp()
        self.replaced, self.merged, self.lost = "", False, False
        owner = trt.link(trt.ORDERS) | {"parent": {"objectId": "A7", "name": "Region"}, "child": {"objectId": "A1", "name": "Status"}}

        def now():
            doc = {"": trt.BEFORE, "whole": trt.DONE, "half": trt.changed(
                trt.DONE, lambda m: m["tables"].append(trt.table(trt.OLD, "STATUS", "status_group")))}[self.replaced]

            def edit(m):
                m.update(information={"name": "Store Sales", "objectId": MID}, metrics=[])
                m["attributes"].append(trt.attribute("A7", "Region", "REGION", trt.ORDERS, trt.ORDERS))
                if not self.merged:
                    m["attributes"].append(trt.attribute("A5", "Status (1)", "STATUS", trt.ORDERS, trt.ORDERS))
                if not self.lost:
                    m["hierarchy"]["relationships"].append(owner)
            return trt.changed(doc, edit)
        self.model.export = now
        build = self.model.build

        def merge(a):
            if a[0] == "merge-attributes" and "--dry-run" not in a:
                self.merged, self.lost = True, self.loses
                return 0, "merged"
            return (0, "would merge") if a[0] == "merge-attributes" else build(a)
        self.model.build, self.loses = merge, False
        with open(os.path.join(self.root, "status_map_2.csv"), "w", encoding="utf-8") as f:
            f.write("STATUS,status_group\nA,Open\n")
        self.made = self.plan(
            finding("F2", [{"kind": "add_lookup_table", "args": {
                "csv": "status_map_2.csv", "key_attribute": "Status", "extends_table": "status_map.csv",
                "keep_columns": ["STATUS", "status_group"], "columns": ["STATUS", "status_group"]}}], "lookup"),
            finding("F3", [{"kind": "merge_attributes", "args": {"remove": "Status (1)", "into": "Status"}}], "lookup"))

    def go(self, by_hand, does=""):
        """One run: the answer to the step by hand, and what is done in Studio before it is given."""
        def ask(q):
            if q.kind == "manual":
                self.replaced = does or self.replaced
                return by_hand
            return "y"
        self.assertEqual(core.install(self.made, core.phase_of(self.made, 2), self.root, self.root), [])
        log = core.Log(core.bundle_of(self.made, self.root), 2, self.screen.append)
        run = core.PhaseRun(self.made, 2, root=self.root, ask=ask, log=log, run=self.model)
        try:
            run.run_all("Store Sales")
            return ""
        except core.Stop as e:
            return e.text
        finally:
            log.close()

    def exported(self, name):
        return [c[c.index("--out") + 1].rsplit("/", 1)[1] for c in self.model.calls if c[0] == "export-model"].count(name)

    def test_the_other_steps_changes_dont_stop_it(self):
        self.assertEqual(self.go("s"), "")
        self.assertEqual(self.go("y", "whole"), "", self.text())
        self.assertEqual((self.exported("before_phase2_reload.json"), self.exported("before_phase2.json")), (2, 1))
        self.assertIn("Step 1 was skipped and the model has changed since", self.text())
        self.assertNotIn("nothing in its place", self.text())               # skipped: that it is still there is no news

    def test_work_begun_in_studio_before_the_rerun_is_seen(self):
        self.assertEqual(self.go("s"), "")
        self.replaced = "half"                                              # done first, then the same command
        self.assertIn("around step 1", self.go("y"))
        self.assertIn("the old table 'status_map.csv' is still in the model", self.text())
        self.replaced = "whole"
        self.assertEqual(self.go("y"), "", self.text())

    def test_a_run_cut_off_after_the_skip_is_caught_up_on(self):
        with mock.patch.object(core.PhaseRun, "save_for_skipped"):          # the window was closed before that
            self.assertEqual(self.go("s"), "")
        self.assertEqual(self.go("y", "whole"), "", self.text())
        self.assertEqual(self.exported("before_phase2_reload.json"), 2)

    def test_skipped_twice_and_done_the_third_time(self):
        self.assertEqual([self.go("s"), self.go("s"), self.go("y", "whole")], ["", "", ""], self.text())
        self.assertEqual((self.exported("before_phase2_reload.json"), self.exported("before_phase2.json")), (2, 1))

    def test_a_relationship_a_later_step_lost_still_stops_the_phase(self):
        self.loses = True
        self.assertIn("the comparison found something to put right", self.go("s"))
        self.screen.clear()
        why = self.go("y", "whole")
        self.assertIn("Stopped around step 2: the comparison found something to put right", why)      # not step 1's own
        self.assertIn("STOP: 1 relationship(s) lost: region -> status", self.text())
        self.assertEqual(self.exported("before_phase2.json"), 1)            # the phase's own export is never taken again
        self.assertNotIn("publish", [c[0] for c in self.model.calls])

    def test_the_export_is_taken_again_once_not_after_work_in_studio_began(self):
        self.assertEqual(self.go("s"), "")
        self.assertIn("Stopped by you", self.go("n", "half"))               # begun, then stopped
        self.assertIn("around step 1", self.go("y"))
        self.assertIn("the old table 'status_map.csv' is still in the model", self.text())
        self.assertEqual(self.exported("before_phase2_reload.json"), 2)

    def test_a_skip_that_left_half_the_work_keeps_the_first_export(self):
        self.assertIn("around step 1", self.go("s", "half"))
        self.assertIn("around step 1", self.go("s"))
        self.assertEqual(self.exported("before_phase2_reload.json"), 1)


class RefusalTests(ApplyCase):
    def check(self, plan, findings=None, phase=5):
        return core.check_plan(plan, core.phase_of(plan, phase), self.root, findings)

    def doc(self, **kw):
        return {"version": 1, "model": "Store Sales", "findings": [finding("F1", [conditional("a")], **kw)]}

    def test_a_good_plan_passes(self):
        self.assertEqual(self.check(self.plan(finding("F1", [conditional("a")])), self.doc())[0], [])

    def test_an_edited_plan(self):
        plan = self.plan(finding("F1", [conditional("a")]))
        plan["phases"][0]["steps"][0]["apply"]["argv"][-1] = "South"
        self.assertIn("edited after it was made", self.check(plan)[0][0])

    def test_an_older_engine(self):
        plan = self.plan(finding("F1", [conditional("a")]))
        plan["engine_commit"] = "f" * 40
        with mock.patch.object(core.engine_version, "has_commit", return_value=False):
            self.assertIn("git pull", self.check(plan)[0][0])
        with mock.patch.object(core.engine_version, "has_commit", return_value=None):
            bad, notes = self.check(plan, self.doc())
        self.assertEqual((bad, len(notes)), ([], 1))

    def test_a_finding_decided_again_after_the_plan(self):
        plan = self.plan(finding("F1", [conditional("a")]))
        self.assertIn("approved -> declined", self.check(plan, self.doc(status="declined"))[0][0])
        self.assertIn("decided again", self.check(plan, self.doc(decision_note="only the north"))[0][0])
        self.assertEqual(self.check(plan, self.doc(status="applied"))[0], [])

    def test_a_phase_that_waits_for_an_answer(self):
        plan = self.plan(finding("F1", [conditional("a")]), finding("F2", [conditional("b")], status="proposed"))
        self.assertIn("F2", self.check(plan)[0][0])

    def test_a_command_that_is_not_the_engines(self):
        plan = self.plan(finding("F1", [conditional("a")]))
        plan["phases"][0]["steps"][0]["apply"]["argv"][1] = "/tmp/other.py"
        self.assertTrue(any("something other than this engine's scripts" in b for b in self.check(plan)[0]))

    def altered(self, change, *actions, phase=5, category="missing_metric"):
        """What a plan says when its file was changed and its id recomputed, as someone who sends one could."""
        plan = self.plan(finding("F1", list(actions) or [conditional("a")], category))
        change(core.phase_of(plan, phase))
        plan["plan_id"] = am.plan_digest(plan)
        return " | ".join(self.check(plan, phase=phase)[0])

    def test_a_plan_file_cannot_change_the_model_without_an_answer(self):
        delete = ["python3", am.BUILD_SCRIPT, "delete-model", "--model-id", MID, "--yes"]

        def step(**kw):
            return lambda ph: ph["steps"][0].update(kw)
        self.assertIn("its dry run runs delete-model", self.altered(step(dry_run={"argv": delete})))
        self.assertIn("without a question runs delete-model", self.altered(step(guard_before=[{"argv": delete}])))
        self.assertIn("runs delete-model", self.altered(step(apply={"argv": delete})))
        self.assertIn("end of the phase runs delete-model", self.altered(lambda ph: ph["after"].append({"command": {"argv": delete}})))
        self.assertIn("runs --argv-file", self.altered(step(dry_run={"argv": ["python3", am.BUILD_SCRIPT, "--argv-file", "x"]})))
        self.assertIn("it has no --dry-run", self.altered(lambda ph: ph["steps"][0]["dry_run"]["argv"].remove("--dry-run")))

    def test_a_step_applies_what_its_dry_run_showed(self):
        def other_name(ph):
            argv = ph["steps"][0]["apply"]["argv"]
            argv[argv.index("--name") + 1] = "b"
        self.assertIn("shows something other than what it applies", self.altered(other_name))

        def deletes(ph):       # called a new metric, so it would share a question with others
            for k in ("dry_run", "apply"):
                ph["steps"][0][k]["argv"][2:] = ["delete-derived-metric", "--model-id", MID, "--name", "sales",
                                                 *(["--dry-run"] if k == "dry_run" else [])]
        self.assertIn("is called create_conditional_metric and runs delete-derived-metric", self.altered(deletes))

    def test_every_command_is_about_the_plans_model_and_writes_under_ignore(self):
        def model(*flags):
            def change(ph):
                for k in ("dry_run", "apply"):
                    argv = ph["steps"][0][k]["argv"]
                    i = argv.index("--model-id")
                    argv[i:i + 2] = flags
            return change
        for flags in (["--model-id", TABLE], [f"--model-id={TABLE}"], ["--model", TABLE], ["--model-id", MID, "--mod", TABLE], []):
            with self.subTest(flags=flags):
                self.assertIn("names another model", self.altered(model(*flags)))

        def certify(ph):
            ph["after"][-1]["command"]["argv"][-1] = TABLE
        self.assertIn("certify", self.altered(certify))
        body = {"kind": "patch_model_object", "object_id": OTHER_TABLE, "object_name": "x", "args": {
            "kind": "metric", "object_id": OTHER_TABLE, "body": {"information": {"name": "x"}}}}

        def outside(ph):
            argv = ph["steps"][0]["dry_run"]["argv"]
            argv[argv.index("--out") + 1] = "ignore/../AGENTS.md"
        plan = self.plan(finding("F1", [body], "metric_defect"))
        number = plan["phases"][0]["phase"]
        self.assertEqual(core.check_commands(plan["phases"][0], MID), [])
        self.assertIn("writes outside ignore/", self.altered(outside, body, phase=number, category="metric_defect"))

    def test_the_planners_own_commands_all_pass(self):
        """Every command the planner can write is known here: a new kind must be added to CHANGES, or its plans are refused."""
        with open(am.__file__, encoding="utf-8") as f:
            source = f.read()
        written = set(re.findall(r'(?:base \+ \[|BUILD_SCRIPT, )"([a-z-]+)"', source)) - {"export-model", "get-model-object"}
        self.assertGreater(len(written), 15)
        self.assertEqual(sorted(written), sorted(core.CHANGES))

    def test_a_preview_runs_with_questions_open_and_a_run_does_not(self):
        waiting = {**finding("F2", [conditional("b")]), "status": "proposed"}
        plan = self.plan(finding("F1", [conditional("a")]), waiting)
        ph = core.phase_of(plan, 5)
        self.assertEqual(ph["blocked_by"], ["F2"])
        self.assertIn("need an answer first: F2", " ".join(core.check_plan(plan, ph, self.root, None)[0]))
        bad, notes = core.check_plan(plan, ph, self.root, None, preview=True)
        self.assertEqual(bad, [])
        self.assertIn("to apply this phase, these findings need an answer first: F2", " ".join(notes))

    def test_earlier_phases_that_are_not_finished_are_named(self):
        rename = {"kind": "rename_describe", "args": {"items": [{"object_type": "metric", "current_name": "returns", "new_name": "sent back"}]}}
        plan = self.plan(finding("F1", [conditional("a"), conditional("b")]), finding("F2", [rename], "description"))
        notes = " ".join(self.check(plan, phase=6)[1])
        self.assertIn("5 (not run)", notes)
        self.assertEqual(self.check(plan, phase=6)[0], [])             # said, not refused
        self.run_phase(plan, 5, "yoyn")
        self.assertIn("5 (stopped part-way)", " ".join(self.check(plan, phase=6)[1]))
        self.run_phase(plan, 5)
        self.assertNotIn("earlier phases", " ".join(self.check(plan, phase=6)[1]))
        self.assertNotIn("earlier phases", " ".join(self.check(plan, phase=5)[1]))

    def test_a_folder_outside_ignore(self):
        plan = self.plan(finding("F1", [conditional("a")]))
        for where in ("apply/x", "ignore/../x", ""):
            with self.assertRaises(core.Stop):
                core.bundle_of({**plan, "bundle_dir": where}, self.root)

    def test_an_older_plan_than_the_folders(self):
        old = self.plan(finding("F1", [conditional("a")]))
        new = self.plan(finding("F1", [conditional("b")]))
        old["made_at"], new["made_at"] = "2026-01-30T10:00:00Z", "2026-01-31T10:00:00Z"

        def install(p):
            return core.install(p, core.phase_of(p, 5), self.root, self.root)
        self.assertEqual(install(old), [])
        self.assertEqual(install(new), [])
        self.assertIn("this one (" + old["plan_id"] + ") is not newer", install(old)[0])
        with open(self.bundle("plan_id.txt"), encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), new["plan_id"])           # the PowerShell scripts check the same file

    def test_a_folder_the_powershell_writer_filled(self):
        plan = self.plan(finding("F1", [conditional("a")]))
        os.makedirs(self.bundle())
        with open(self.bundle("plan_id.txt"), "w", encoding="utf-8") as f:
            f.write("0123456789ab\n")
        with open(self.bundle("plan_made_at.txt"), "w", encoding="utf-8") as f:     # left by a plan before that one
            f.write("ffffffffffff 2020-01-01T00:00:00Z\n")
        plan["made_at"] = "2026-01-31T10:00:00Z"                                       # older than the file just written
        self.assertIn("is not newer", core.install(plan, core.phase_of(plan, 5), self.root, self.root)[0])
        plan["made_at"] = "2999-01-31T10:00:00Z"
        self.assertEqual(core.install(plan, core.phase_of(plan, 5), self.root, self.root), [])

    def test_a_spec_edited_by_hand(self):
        plan = self.plan(finding("F1", [{"kind": "rename_describe", "args": {"items": [
            {"object_type": "metric", "current_name": "sales", "description": "Net sales."}]}}], "description"))
        ph = core.phase_of(plan, 6)
        self.assertEqual(core.install(plan, ph, self.root, self.root), [])
        self.assertEqual(core.install(plan, ph, self.root, self.root), [])
        with open(self.bundle("specs", "rename_describe.json"), "w", encoding="utf-8") as f:
            json.dump({"items": []}, f)
        self.assertIn("was changed after the plan was installed", core.install(plan, ph, self.root, self.root)[0])

    def test_a_missing_lookup_file(self):
        plan = self.plan(finding("F1", [conditional("a")]))
        plan["copies"] = {"ignore/apply/store-sales/lookups/x.csv": "lookups/x.csv"}
        plan["phases"][0]["steps"][0]["manual"] = "Load x.csv"
        self.assertIn("is missing", core.install(plan, core.phase_of(plan, 5), self.root, self.root)[0])
        os.makedirs(os.path.join(self.root, "lookups"))
        with open(os.path.join(self.root, "lookups", "x.csv"), "w", encoding="utf-8") as f:
            f.write("a\n")
        self.assertEqual(core.install(plan, core.phase_of(plan, 5), self.root, self.root), [])
        self.assertTrue(os.path.isfile(self.bundle("lookups", "x.csv")))


class IdTests(ApplyCase):
    BODY = {"attributeLookupTable": {"objectId": OTHER_TABLE, "subType": "logical_table", "name": "orders"},
            "forms": [{"id": "C" * 32, "name": "Code", "expressions": [{"tables": [
                {"objectId": OTHER_TABLE, "subType": "logical_table", "name": "orders"}]}]}]}

    def patch(self, body):
        return finding("F1", [{"kind": "patch_model_object", "args": {"kind": "attribute", "object_name": "region",
                                                                      "object_id": "A1".ljust(32, "0"), "body": body}}], "attribute", phase=3)

    def test_plan_takes_ids_inside_a_body_from_the_export_by_name(self):
        plan = self.plan(self.patch(copy.deepcopy(self.BODY)), export=self.model.export())
        text = json.dumps(plan["files"])
        self.assertNotIn(OTHER_TABLE, text)
        self.assertEqual(text.count(TABLE), 2)
        self.assertTrue(any("written for another copy" in w for w in plan["warnings"]))
        self.assertTrue(any("'Code' has an id" in w for w in plan["warnings"]))        # a form's id may be new: only noted

    def test_plan_refuses_an_id_it_cannot_place(self):
        body = copy.deepcopy(self.BODY)
        body["attributeLookupTable"]["name"] = "invoices"
        plan = am.build_plan({"version": 1, "model": "Store Sales", "findings": [self.patch(body)]}, model_id=MID,
                             export=self.model.export())
        self.assertTrue(any("no tables here with that name" in p for p in plan["problems"]), plan["problems"])

    def test_the_run_refuses_what_the_plan_did_not_check(self):
        plan = self.plan(self.patch(copy.deepcopy(self.BODY)))                         # no export: nothing checked
        steps = [core.read_step(i, st, plan["files"]) for i, st in enumerate(plan["phases"][0]["steps"], 1)]
        bad, _ = core.check_ids(plan, steps, self.model.export())
        self.assertEqual(len(bad), 1)
        self.assertIn("logical table 'orders'", bad[0])
        fixed = self.plan(self.patch(copy.deepcopy(self.BODY)), export=self.model.export())
        steps = [core.read_step(i, st, fixed["files"]) for i, st in enumerate(fixed["phases"][0]["steps"], 1)]
        self.assertEqual(core.check_ids(fixed, steps, self.model.export())[0], [])

    def test_a_function_is_the_same_everywhere(self):
        body = {"expression": {"tree": {"objectId": "D" * 32, "subType": "function", "name": "Sum"}}}
        self.assertEqual(object_ids.check_body(body, object_ids.ModelIds(self.model.export())), ([], [], []))


class LogTests(ApplyCase):
    def test_questions_answers_and_times_are_logged_and_the_shared_copy_names_nobody(self):
        env = {"USERNAME": "jdoe77", "USERDOMAIN": "CORP", "COMPUTERNAME": "PC-1234", "MSTR_BASE": "https://bi.example.com/Library"}
        plan = self.plan(finding("F1", [conditional("a")]))
        real = self.model.build
        self.model.build = lambda a: (real(a)[0], real(a)[1] + "\nC:\\home\\jdoe77\\x at https://bi.example.com/Library, jdoe@example.com")
        with mock.patch.dict(os.environ, env):
            self.run_phase(plan, 5)
        with open(self.bundle("phase_5.log"), encoding="utf-8") as f:
            full = f.read()
        with open(self.bundle("phase_5_share.log"), encoding="utf-8") as f:
            share = f.read()
        self.assertRegex(share, r"\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] Question \(step\): Apply step 1\?")
        self.assertRegex(share, r"\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] Answer: y = apply it")
        self.assertIn("jdoe77", full)
        for name in ("jdoe77", "PC-1234", "bi.example.com", "jdoe@"):
            self.assertNotIn(name, share)

    def test_a_sign_in_that_waits_for_the_user_shows_on_the_screen(self):
        real = self.model.build
        self.model.build = lambda a: (real(a)[0], "[auth] Click Allow in your browser\nother output\n" + real(a)[1])
        self.run_phase(self.plan(finding("F1", [conditional("a"), conditional("b")])), 5, "yn")
        self.assertIn("Click Allow in your browser", self.text())
        self.assertNotIn("other output", self.text())

    def test_a_powershell_transcript_in_the_folder_is_kept_apart(self):
        os.makedirs(self.bundle())
        with open(self.bundle("phase_5.log"), "w", encoding="utf-16") as f:
            f.write("old run")
        self.run_phase(self.plan(finding("F1", [conditional("a")])), 5)
        with open(self.bundle("phase_5.powershell.log"), encoding="utf-16") as f:
            self.assertEqual(f.read(), "old run")

    def test_windows_names_are_masked_in_every_spelling(self):
        names = core.private_names({"USERNAME": "jdoe", "USERPROFILE": "D:\\people\\jdoe"})
        got = core.masked('D:\\people\\jdoe\\a D:/people/jdoe/b "D:\\\\people\\\\jdoe" jdoes', names)
        self.assertNotRegex(got, r"jdoe\b|people")
        self.assertIn("jdoes", got)


class Stream(io.StringIO):
    def __init__(self, terminal):
        super().__init__()
        self.terminal = terminal

    def isatty(self):
        return self.terminal


class CommandLineTests(ApplyCase):
    def write(self, plan, findings=None):
        path = os.path.join(self.root, "change_plan.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(plan, f)
        if findings:
            with open(os.path.join(self.root, "findings.json"), "w", encoding="utf-8") as f:
                json.dump({"findings": findings}, f)
        return path

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(core, "ROOT", self.root), mock.patch.object(core.PhaseRun.__init__, "__kwdefaults__",
                {**core.PhaseRun.__init__.__kwdefaults__, "run": self.model}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_the_terminal_check(self):
        yes, no = Stream(True), Stream(False)
        self.assertIsNone(cli.terminal_problem(yes, yes, {}))
        self.assertIn("input is not a terminal", cli.terminal_problem(no, yes, {}))
        self.assertIn("output is not a terminal", cli.terminal_problem(yes, no, {}))
        self.assertIn("winpty", cli.terminal_problem(no, no, {"MSYSTEM": "MINGW64"}))

    def test_run_refuses_piped_answers_before_it_reads_the_plan(self):
        r = subprocess.run([sys.executable, os.path.join(SCRIPTS, "apply_plan.py"), "run", "--plan", "none.json", "--phase", "5"],
                           input="y\ny\ny\n", capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2)
        self.assertIn("not a terminal", r.stderr)

    def test_there_is_no_way_to_answer_in_advance(self):
        for flag in ("--yes", "-y", "--force", "--no-input"):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                cli.main(["run", "--plan", "x", "--phase", "5", flag])

    def test_show_needs_no_sign_in(self):
        path = self.write(self.plan(finding("F1", [conditional("a"), compound("b", "[a] - [sales]")])))
        code, out, _ = self.main("show", "--plan", path)
        self.assertEqual((code, self.model.calls), (0, []))
        self.assertIn("2 steps, 2 questions", out)
        self.assertIn("metric 'a' = sales where region is North", out)

    def test_preview_changes_nothing_and_says_what_has_to_wait(self):
        path = self.write(self.plan(finding("F1", [conditional("a"), compound("b", "[a] - [sales]"), compound("c", "[nothing]")])))
        code, out, _ = self.main("preview", "--plan", path, "--phase", "5")
        self.assertEqual((code, self.model.writes), (1, []))
        self.assertIn("can be dry-run only after step 1", out)
        self.assertIn("FAILED: 3.", out)
        self.assertTrue(all("--dry-run" in c or c[0] == "export-model" for c in self.model.calls))
        self.assertFalse(os.path.exists(self.bundle("phase_5_results.json")))

    def test_a_decision_changed_after_the_plan_is_found_beside_it(self):
        path = self.write(self.plan(finding("F1", [conditional("a")])), [finding("F1", [conditional("a")], status="declined")])
        code, _, err = self.main("preview", "--plan", path, "--phase", "5")
        self.assertEqual((code, self.model.calls), (2, []))
        self.assertIn("plan again", err)

    def test_foreign_ids_are_refused_before_any_dry_run(self):
        path = self.write(self.plan(finding("F1", [{"kind": "patch_model_object", "args": {
            "kind": "attribute", "object_name": "region", "object_id": "E" * 32, "body": {"information": {"name": "region"}}}}],
            "attribute", phase=3)))
        code, _, err = self.main("preview", "--plan", path, "--phase", "3")
        self.assertEqual((code, [c[0] for c in self.model.calls]), (2, ["export-model"]))
        self.assertIn("Plan again with --model-export", err)

    def test_a_phase_the_plan_does_not_have(self):
        path = self.write(self.plan(finding("F1", [conditional("a")])))
        self.assertIn("no phase 4 (it has 5)", self.main("preview", "--plan", path, "--phase", "4")[2])

    def test_wrong_answers_are_asked_again_and_a_number_shows_the_dry_run(self):
        q = core.Question("step", "Apply?", {"y": "apply it", "n": "stop"}, details={"3": "the whole dry run"})
        out = io.StringIO()
        with mock.patch("builtins.input", side_effect=["maybe", "", "3", "YES"]), contextlib.redirect_stdout(out):
            self.assertEqual(cli.ask_at_keyboard(q), "y")
        self.assertIn("the whole dry run", out.getvalue())
        with mock.patch("builtins.input", side_effect=EOFError), contextlib.redirect_stdout(out), self.assertRaises(core.Stop):
            cli.ask_at_keyboard(q)

    def test_commands_run_with_this_python_and_their_exit_code_comes_back(self):
        script = os.path.join(self.root, "x.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write("import sys\nprint('Größe', sys.argv[1:], sys.stdin.read() == '')\nprint('bad', file=sys.stderr)\nsys.exit(3)\n")
        seen = []
        code, out = core.execute(["python-that-does-not-exist", "x.py", 'a "quoted" text', ""], self.root, seen.append)
        self.assertEqual((code, seen), (3, ["Größe ['a \"quoted\" text', ''] True", "bad"]))
        self.assertEqual(out, "\n".join(seen))


@unittest.skipUnless(os.name == "posix", "needs a pseudo-terminal")
class RealTerminalTests(ApplyCase):
    """The whole command in a pseudo-terminal, with stand-in engine scripts run as real processes."""

    def test_run_from_first_question_to_last(self):
        import pty
        plan = self.plan(finding("F1", [conditional("a"), compound("b", "[a] - [sales]")]))
        path = os.path.join(self.root, "change_plan.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(plan, f)
        stub = os.path.join(self.root, am.BUILD_SCRIPT)
        os.makedirs(os.path.dirname(stub))
        with open(stub, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(f"""
                import json, os, sys
                a = sys.argv[1:]
                if a[0] == "export-model":
                    os.makedirs(os.path.dirname(a[a.index("--out") + 1]), exist_ok=True)
                    json.dump({{"model": {{"information": {{"name": "Store Sales", "objectId": "{MID}"}}}}}}, open(a[a.index("--out") + 1], "w"))
                open("calls.txt", "a").write(json.dumps(a) + "\\n")
                print("ran", a[0])
            """))
        driver = (f"import sys; sys.path.insert(0, {SCRIPTS!r}); import apply_core, apply_plan; apply_core.ROOT = {self.root!r}; "
                  f"sys.exit(apply_plan.main(['run', '--plan', {path!r}, '--phase', '5']))")
        pid, fd = pty.fork()
        if pid == 0:
            os.execv(sys.executable, [sys.executable, "-c", driver])
        seen, answered, deadline = "", 0, time.time() + 60
        while time.time() < deadline:
            try:
                chunk = os.read(fd, 4096).decode("utf-8", "replace")
            except OSError:
                break
            if not chunk:
                break
            seen += chunk
            if seen.count("] ") and len(re.findall(r"\[y = [^\]]*\] ", seen)) > answered:
                answered += 1
                os.write(fd, b"y\n")
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0, seen)
        self.assertEqual(answered, 4, seen)                       # begin, step 1, step 2, certify
        self.assertIn("Phase 5 is done.", seen)
        with open(os.path.join(self.root, "calls.txt"), encoding="utf-8") as f:
            calls = [json.loads(x) for x in f]
        self.assertEqual([(c[0], "--dry-run" in c) for c in calls],
                         [("export-model", False), ("create-conditional-metric", True), ("create-conditional-metric", False),
                          ("create-compound-metric", True), ("create-compound-metric", False), ("certify", False)])


if __name__ == "__main__":
    unittest.main()
