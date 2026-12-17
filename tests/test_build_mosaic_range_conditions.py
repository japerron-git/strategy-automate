"""Range conditions, counts over count metrics and several entity attributes in derived metrics, and patch bodies
whose column expressions come as text. A fake client stands in for MSTR; nothing touches the network.
"""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _hermetic  # noqa: E402,F401  (scrub MSTR_*/proxy env, private secret store)

import contextlib
import io
import json
import unittest

import test_build_mosaic_conditional_metric as cond  # noqa: E402

bm = cond.bm
DATE = {"objectId": "1" * 32, "subType": "attribute", "name": "Order Date"}
WAVE = {"objectId": "2" * 32, "subType": "attribute", "name": "Survey"}


def _form(kind, form_id=None):
    return {"forms": [{"id": form_id or bm._ID_FORM, "name": "Order Date ID", "category": "ID",
                       "dataType": {"type": kind}}]}


def _run(args, fact=None, date_type="date"):
    routes = cond._routes()
    routes[("GET", f"{cond.MP}/attributes")] = cond._Resp(200, {"attributes": [
        {"information": {"objectId": a["objectId"], "name": a["name"]}} for a in (cond.ATTR, DATE, WAVE)]})
    routes[("GET", f"{cond.MP}/attributes/{DATE['objectId']}")] = cond._Resp(200, _form(date_type))
    if fact:
        routes[("GET", f"{cond.MP}/factMetrics/{cond.SOURCE['objectId']}")] = cond._Resp(200, fact)
    fake, out, err = cond._FakeMSTR(routes), io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            bm.cmd_create_conditional_metric(fake, args)
        except SystemExit:
            return fake, None, err.getvalue()
    return fake, json.loads(out.getvalue()), err.getvalue()


class RangeConditionTests(unittest.TestCase):
    def test_a_between_is_anded_with_the_list_as_studio_saves_it(self):
        _, out, _ = _run(cond._args(ranges=[["Order Date", "between", "2026-01-01", "2026-12-31"]], dry_run=True))
        tree = next(p for p in out["plan"] if p["step"] == "embed filter")["body"]["qualification"]["tree"]
        self.assertEqual((tree["type"], tree["function"]), ("operator", "and"))
        self.assertEqual([c["type"] for c in tree["children"]],
                         ["predicate_element_list", "predicate_form_qualification"])
        pred = tree["children"][1]["predicateTree"]
        self.assertEqual(pred["function"], "between")
        self.assertEqual(pred["attribute"], DATE)
        self.assertEqual(pred["form"], {"objectId": bm._ID_FORM, "subType": "attribute_form_system",
                                        "name": "Order Date ID"})
        self.assertEqual([p["constant"] for p in pred["parameters"]],
                         [{"type": "date", "value": "2026-01-01"}, {"type": "date", "value": "2026-12-31"}])
        self.assertNotIn("not_yet_verified_live", out)

    def test_a_one_sided_range_alone_is_the_whole_filter(self):
        fake, out, _ = _run(cond._args(attribute=None, elements=None, ranges=[["order date", ">=", "2026-10-31"]]))
        self.assertTrue(out["ok"])
        body = next(kw["json"] for m, p, kw, _ in fake.calls if p.endswith("/embeddedObjects"))
        self.assertEqual(body["qualification"]["tree"]["predicateTree"]["function"], "greater_equal")
        bound = next(kw["json"] for m, p, kw, _ in fake.calls if m == "PUT")
        self.assertFalse(bound["conditionality"]["removeElements"])

    def test_number_ranges_are_typed_and_marked_unverified(self):
        _, out, _ = _run(cond._args(attribute=None, elements=None, dry_run=True,
                                    ranges=[["Order Date", "lt", "202601"]]), date_type="integer")
        pred = next(p for p in out["plan"] if p["step"] == "embed filter")["body"]["qualification"]["tree"]
        self.assertEqual(pred["predicateTree"]["parameters"][0]["constant"], {"type": "int32", "value": "202601"})
        self.assertEqual(out["not_yet_verified_live"], ["Order Date less (int32)"])

    def test_a_range_that_does_not_fit_stops_before_any_write(self):
        for rng, kind, says in ((["Order Date", "between", "2026-12-31", "2026-01-01"], "date", "is after"),
                                (["Order Date", "ge", "31/10/2026"], "date", "yyyy-mm-dd"),
                                (["Order Date", "ge", "2026-02-30"], "date", "range on"),
                                (["Order Date", "between", "2026-01-01"], "date", "takes 2 values"),
                                (["Order Date", "near", "2026-01-01"], "date", "unknown operator"),
                                (["Order Date", "ge", "EU"], "utf8_char", "--elements"),
                                (["Order Date", "ge", "x"], "int64", "not a number")):
            with self.subTest(rng=rng, kind=kind):
                fake, out, err = _run(cond._args(ranges=[rng]), date_type=kind)
                self.assertIsNone(out)
                self.assertIn(says, err)
                self.assertEqual(cond._writes(fake), [])

    def test_the_cli_takes_repeated_ranges(self):
        args = bm.build_parser().parse_args(
            ["create-conditional-metric", "--model-id", "M1", "--name", "N", "--source-metric", "Revenue",
             "--range", "Order Date", "ge", "2026-01-01", "--range", "Order Date", "lt", "2027-01-01"])
        self.assertEqual(args.ranges, [["Order Date", "ge", "2026-01-01"], ["Order Date", "lt", "2027-01-01"]])


class CountSourceTests(unittest.TestCase):
    """Sum over a fact metric whose function is count sums its key column and reads blank (seen live 2026-12-15)."""
    COUNT = {"function": "count", "functionProperties": [], "format": {"values": cond.FMT_VALUES}}

    def test_count_is_the_default_over_a_count_metric(self):
        fake, out, _ = _run(cond._args(function=None), fact=self.COUNT)
        body = next(kw["json"] for m, p, kw, _ in fake.calls if m == "POST" and p == f"{cond.MP}/metrics")
        self.assertEqual(body["expression"]["text"], "Count({Revenue})")
        self.assertIn("counted", out["note"])

    def test_sum_over_a_count_is_refused_and_a_sum_source_is_untouched(self):
        fake, out, err = _run(cond._args(function="Sum"), fact=self.COUNT)
        self.assertIsNone(out)
        self.assertIn("--function Count", err)
        self.assertEqual(cond._writes(fake), [])
        fake, out, _ = _run(cond._args(function=None), fact={"function": "sum", "format": {"values": []}})
        body = next(kw["json"] for m, p, kw, _ in fake.calls if m == "POST" and p == f"{cond.MP}/metrics")
        self.assertEqual(body["expression"]["text"], "Sum({Revenue})")

    def test_a_distinct_count_points_to_the_entity(self):
        fact = dict(self.COUNT, functionProperties=[{"name": "Distinct", "value": {"type": "boolean", "value": "true"}}])
        _, out, err = _run(cond._args(function=None), fact=fact)
        self.assertIsNone(out)
        self.assertIn("--count-attribute", err)


class SeveralEntityAttributesTests(unittest.TestCase):
    """A value stored per customer and survey needs both in the level (verified live 2026-12-10)."""

    def test_each_attribute_gets_its_level_unit(self):
        num, den = bm.weighted_average_tokens(cond.SOURCE, cond.SOURCE, [cond.ATTR, WAVE])
        for tokens in (num, den):
            text = "".join(t["value"] for t in tokens)
            self.assertIn("{~+,[Region]+,[Survey]+}", text)
            self.assertNotIn("{~+,[Region]+}", text)
        one = "".join(t["value"] for t in bm.level_metric_tokens(cond.SOURCE, cond.ATTR))
        self.assertEqual(one, "Sum(Max([Revenue]){~+,[Region]+}){~+}")

    def test_the_attributes_the_entity_does_not_determine_are_named(self):
        def att(a, tables):
            return {"information": a, "forms": [{"expressions": [{"tables": [{"name": t} for t in tables]}]}]}

        country = {"objectId": "3" * 32, "name": "Country"}
        exported = {"factMetrics": [{"information": {"name": "Score"}, "fact": {"expressions": [
            {"tables": [{"name": "SURVEYS"}]}]}}],
            "attributes": [att(cond.ATTR, ["SURVEYS"]), att(WAVE, ["SURVEYS"]), att(country, ["SURVEYS"]),
                           att(DATE, ["ORDERS"])],
            "hierarchy": {"relationships": [{"parent": country, "child": cond.ATTR,
                                             "relationshipType": "one_to_many"}]}}
        self.assertEqual(bm.grain_gaps(exported, "score", [cond.ATTR]), ["Survey"])
        self.assertEqual(bm.grain_gaps(exported, "score", [cond.ATTR, WAVE]), [])
        self.assertEqual(bm.grain_gaps(exported, "unknown", [cond.ATTR]), [])


class PatchBodyTests(unittest.TestCase):
    """An attribute PATCH refuses `{"text": "COUNTRY"}` (8004ccde, seen live 2026-12-09)."""

    def test_a_column_given_as_text_becomes_a_token(self):
        body = {"forms": [{"expressions": [{"expression": {"text": "COUNTRY"}, "tables": []},
                                           {"expression": {"text": "x", "tokens": [{"type": "t"}]}}]}]}
        self.assertEqual(bm.tokenize_columns("attribute", body), (["COUNTRY"], []))
        exps = body["forms"][0]["expressions"]
        self.assertEqual(exps[0]["expression"], {"tokens": [{"type": "column_reference", "value": "COUNTRY"}]})
        self.assertEqual(exps[1]["expression"]["tokens"], [{"type": "t"}])

    def test_a_formula_as_text_is_left_and_named(self):
        body = {"fact": {"expressions": [{"expression": {"text": "PRICE * QTY"}}]}}
        self.assertEqual(bm.tokenize_columns("fact_metric", body), ([], ["PRICE * QTY"]))

    def test_other_kinds_are_not_touched(self):
        body = {"expression": {"text": "COUNTRY"}}
        self.assertEqual(bm.tokenize_columns("metric", body), ([], []))
        self.assertEqual(body, {"expression": {"text": "COUNTRY"}})


if __name__ == "__main__":
    unittest.main()
