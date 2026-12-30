"""Which metrics could go, and what stands in the way: the dependents check (found, none, unknown) and the prune command. The
replies have the shapes seen live on 2026-12-30. Retail names; no network."""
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
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skills", "strategy-model-assessment", "scripts"))
sys.path.insert(0, os.path.join(ROOT, "skills", "build-mosaic-model", "scripts"))

import assess_model as am  # noqa: E402
import batch_check  # noqa: E402
import dependents  # noqa: E402
import prune  # noqa: E402

MID, GRAPH = "A" * 32, "F" * 32
NOTHING = {"state": "none", "found": [], "problems": []}


def _says(text, **more):
    return {"content": [{"type": "text", "text": text}], **more}


class Resp:
    def __init__(self, body):
        self._body, self.status_code, self.text = body, 200, json.dumps(body)

    def json(self):
        return self._body


def _client(*answers, quick=()):
    """The real search client: canned replies to the metadata search, and the quick search's rows (None: it fails)."""
    client = dependents.mine.MSTR("https://tenant.invalid/MicroStrategyLibrary", "u", "p", 1, "Retail")
    pages = iter(answers)

    def reply(method, path, **kw):
        if path == "/api/searches/results":
            return None if quick is None else Resp({"result": list(quick)})
        return next(pages, None)
    client.try_request = reply
    return client


def _row(n, name, kind, sub):
    return {"id": f"{n:032d}", "name": name, "type": kind, "subtype": sub}


class Connector:
    NO_GRAPH = _says("No committed ontology graphs are available. An ontology is built and committed per project outside this server.")
    ONE = _says(f"Committed ontology graphs (1), newest first:\n- Shop - project `Retail` | graph {GRAPH} | 5 concepts")
    NO_COLUMN = _says("Concepts: none\n\nColumns (0): nothing in this graph matched the question.", structuredContent={"columns": []})

    def __init__(self, listed, *answers):
        self.listed, self.answers, self.asked = listed, list(answers), []

    def call(self, tool, args):
        self.asked.append((tool, args))
        got = self.listed if tool == "list_ontologies" else self.answers.pop(0)
        if isinstance(got, Exception):
            raise got
        return got


class DependentsTests(unittest.TestCase):
    CLEAN = Resp({"id": "S1", "totalItems": 0})

    def _check(self, client, connector, names=("Margin",)):
        return dependents.check(client, connector, "Retail", "Store Sales", MID, names)

    def test_nothing_uses_it(self):
        self.assertEqual(self._check(_client(self.CLEAN), Connector(Connector.NO_GRAPH)), NOTHING)

    def test_what_the_recursive_search_finds_is_named_by_kind(self):
        rows = [_row(1, "Weekly", 55, 14081), _row(2, "Helper", 55, 14087), {"id": MID, "name": "itself", "type": 3, "subtype": 779}]
        got = self._check(_client(Resp({"id": "S1", "totalItems": 3}), Resp(rows), quick=rows[:1]), Connector(Connector.NO_GRAPH))
        self.assertEqual((got["state"], dependents.told(got)), ("found", "agent: Helper; dashboard or document: Weekly"))

    def test_a_failed_or_short_search_is_unknown_and_never_none(self):
        for client in (_client(None), _client(self.CLEAN, quick=None), _client(Resp({"message": "x"}))):
            self.assertEqual(self._check(client, Connector(Connector.NO_GRAPH))["state"], "unknown")
        short = _client(Resp({"id": "S1", "totalItems": 3}), Resp([]))
        self.assertIn("returned 0 of 3", dependents.told(self._check(short, Connector(Connector.NO_GRAPH))))

    def test_an_ontology_that_covers_the_model_is_a_dependent_and_another_models_is_not(self):
        covers = Connector(Connector.ONE, Connector.NO_COLUMN, _says("Columns (2)", structuredContent={"columns": [{"id": "x"}, {"id": "y"}]}))
        got = self._check(_client(self.CLEAN), covers, [f"m{i}" for i in range(7)])
        self.assertEqual((got["state"], got["found"][0]["kind"]), ("found", "ontology"))
        self.assertEqual([a["question"] for t, a in covers.asked if t != "list_ontologies"], ["m0, m1, m2, m3, m4", "m5, m6"])
        self.assertEqual(covers.asked[1][1]["models"], ["Store Sales"])
        self.assertEqual(self._check(_client(self.CLEAN), Connector(Connector.ONE, Connector.NO_COLUMN)), NOTHING)
        text_only = Connector(Connector.ONE, _says("Columns (3) - stable order\n- Margin"))
        self.assertEqual(self._check(_client(self.CLEAN), text_only)["state"], "found")

    def test_an_ontology_that_cannot_be_read_is_unknown(self):
        refused = {"isError": True, "content": [{"type": "text", "text": "MOSAIC_MODEL_NOT_FOUND: Model 'Store Sales' was not found"}]}
        for connector in (Connector(RuntimeError("no such tool")), Connector(Connector.ONE, refused), Connector(Connector.ONE, _says("?")),
                          Connector(_says("[]")), None):
            self.assertEqual(self._check(_client(self.CLEAN), connector)["state"], "unknown")
        self.assertEqual(self._check(None, Connector(Connector.NO_GRAPH))["state"], "unknown")

    def test_without_any_sign_in_the_command_says_unknown(self):
        def no_connector():
            raise RuntimeError("no browser here")
        with mock.patch.object(dependents, "client_from_args", side_effect=RuntimeError("sign in first")):
            got = dependents.look("Retail", "Store Sales", MID, ["Margin"], no_connector)
        self.assertEqual(got["state"], "unknown")
        self.assertIn("sign in first", dependents.told(got))
        self.assertIn("no browser here", dependents.told(got))


def _object(n, name, text):
    return {"information": {"objectId": f"{n:032d}", "name": name}, "expression": {"text": text}}


EXPORT = {"model": [{"information": {"objectId": MID, "name": "Store Sales"},
                     "factMetrics": [_object(1, "Sales", "sum(orders.sales)"), _object(2, "Cost", "sum(orders.cost)"),
                                     _object(3, "Returns", "sum(orders.returns)")],
                     "metrics": [_object(4, "Margin", "[Sales]-Cost"), _object(5, "Margin Share", "[Margin]/Sales*100"),
                                 _object(6, "Return Rate", "Returns/Sales")]}]}
BANK = {"model": "Store Sales", "questions": [
    {"id": "Q1", "sql": "SELECT region, SUM(sales) FROM {{MODEL}} GROUP BY 1"},
    {"id": "Q2", "sql": 'SELECT SUM("sales") FROM {{MODEL}}'}, {"id": "Q3", "question": "Not answerable"}]}


class PruneTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.dir = os.path.join(self.root, "ignore", "assessments", "store-sales")
        os.makedirs(self.dir)
        self.asked = []

    def _run(self, uses=NOTHING, bank=BANK, depth="full", scope=None):
        for name, doc in (("question_bank.json", bank), ("meta.json", {"depth": depth} if depth else {}), ("scope.json", scope), ("export.json", EXPORT)):
            if doc is not None:
                am._write_json(os.path.join(self.dir, name), doc)

        def look(*args):
            self.asked.append(args)
            return uses
        with mock.patch.object(batch_check, "ROOT", self.root), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(prune.main(["--project", "Retail", "--model", "store sales", "--dir", self.dir, "--model-export",
                                         os.path.join(self.dir, "export.json")], look), 0)
        path = os.path.join(self.root, "ignore", "assessments", "store-sales-prune", "findings.json")
        return out.getvalue(), am._load_json(path) if os.path.exists(path) else None

    def test_every_unused_metric_is_listed_with_what_stands_in_the_way(self):
        text, doc = self._run()
        self.assertIn("Question bank: 3 questions, 2 of them with SQL, from a full assessment.", text)
        self.assertIn("5 of the 6 metrics of 'Store Sales' are read by no question", text)
        self.assertIn("Cost: can't be deleted. it is a fact metric, part of its table: this job deletes derived metrics only; another metric reads it: Margin", text)
        self.assertIn("Margin: can't be deleted. another metric reads it: Margin Share", text)
        for name in ("Margin Share", "Return Rate"):
            self.assertIn(f"{name}: can be deleted", text)
        self.assertEqual(self.asked, [("Retail", "Store Sales", MID, ["Margin Share", "Return Rate"])])
        self.assertEqual([(f["status"], f["actions"][0]["args"]) for f in doc["findings"]],
                         [("proposed", {"name": "Margin Share"}), ("proposed", {"name": "Return Rate"})])
        self.assertEqual(am.check_findings(doc), {"problems": [], "warnings": []})

    def _approved(self, folder, status, name, model="Store Sales", *more):
        path = os.path.join(os.path.dirname(self.dir), folder, "findings.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        am._write_json(path, {"model": model, "findings": [
            {"id": "F007", "status": status, "actions": [{"kind": "create_compound_metric", "args": {"name": name}}]}, *more]})

    def test_a_metric_the_user_approved_is_listed_and_never_proposed(self):
        for folder in ("store-sales", "store-sales-metrics"):              # the assessment itself, or a batch of new metrics
            for status in ("approved", "modified", "applied", "verified", "failed"):
                self._approved(folder, status, "return rate")
                text, doc = self._run()
                self.assertIn(f"Return Rate: can't be deleted. you approved it earlier (F007 in {folder})\n", text)
                self.assertEqual([f["actions"][0]["args"]["name"] for f in doc["findings"]], ["Margin Share"])
                os.remove(os.path.join(self.root, "ignore", "assessments", "store-sales-prune", "findings.json"))
            os.remove(os.path.join(os.path.dirname(self.dir), folder, "findings.json"))

    def test_one_that_was_renamed_since_is_still_the_approved_one(self):
        rename = {"id": "F008", "status": "applied", "actions": [{"kind": "rename_describe", "args": {"items": [
            {"object_type": "metric", "current_name": "returned %", "new_name": "Return Rate"}]}}]}
        self._approved("store-sales", "verified", "Returned %", "Store Sales", rename)
        self.assertIn("Return Rate: can't be deleted. you approved it earlier (F007 in store-sales)", self._run()[0])

    def test_a_declined_or_open_one_and_another_models_are_not_approved(self):
        for status, model in (("declined", "Store Sales"), ("proposed", "Store Sales"), ("verified", "Web Shop")):
            self._approved("web-shop" if model == "Web Shop" else "store-sales-metrics", status, "Return Rate", model)
            self.assertIn("Return Rate: can be deleted\n", self._run()[0])

    def test_dependents_found_or_unknown_stop_every_deletion(self):
        for uses, words in (({"state": "found", "found": [{"kind": "agent", "name": "Helper"}], "problems": []}, "Dependents of the model, found: agent: Helper. Which metrics they read isn't checked"),
                            ({"state": "unknown", "found": [], "problems": ["quick search failed"]}, "Dependents of the model, unknown: quick search failed.")):
            text, doc = self._run(uses)
            self.assertIn(f"Return Rate: can't be deleted. dependents {uses['state']}\n", text)
            self.assertEqual(text.count(words), 1)
            self.assertIsNone(doc)

    def test_a_quick_bank_lists_and_proposes_nothing(self):
        for depth, words in (("quick", "from a quick assessment"), ("", "doesn't say that this is a full")):
            text, doc = self._run(depth=depth)
            self.assertIn(words, text)
            self.assertIn("Return Rate: nothing found in the way, but not proposed", text)
            self.assertIsNone(doc)

    def test_without_a_bank_nothing_is_called_unused(self):
        text, doc = self._run(bank=None)
        self.assertIn("there is no question bank", text)
        self.assertNotIn("Return Rate", text)
        self.assertEqual((doc, self.asked), (None, []))

    def test_a_bank_older_than_a_rename_or_of_another_model_proposes_nothing(self):
        old = {"questions": [*BANK["questions"], {"id": "Q4", "sql": 'SELECT MAX("returned %") FROM {{MODEL}}'}]}
        text, doc = self._run(bank=old, scope={"metrics": [{"name": "sales"}, {"name": "returned %"}]})
        self.assertIn("(returned %): bring the bank up to date", text)
        self.assertIsNone(doc)
        self.assertIn("of another model ('Web Shop')", self._run(bank={**BANK, "model": "Web Shop"})[0])

    def test_a_name_the_connector_numbered_is_in_use(self):
        bank = {**BANK, "questions": [*BANK["questions"], {"id": "Q4", "sql": 'SELECT MAX("return rate_1") FROM {{MODEL}}'}]}
        self.assertNotIn("  Return Rate:", self._run(bank=bank)[0])

    def test_the_plan_deletes_only_what_was_approved(self):
        _, doc = self._run()
        doc["findings"][1]["status"] = "approved"
        doc["findings"][0].update(status="declined", decision_note="finance reads it")
        plan = am.build_plan(doc, model_id=MID, export=EXPORT)
        self.assertEqual((plan["problems"], [p["phase"] for p in plan["phases"]]), ([], [4]))
        steps = [st["apply"]["argv"][2:] for st in plan["phases"][0]["steps"] if st.get("apply")]
        self.assertEqual(steps, [["delete-derived-metric", "--model-id", MID, "--name", "Return Rate", "--yes"]])


if __name__ == "__main__":
    unittest.main()
