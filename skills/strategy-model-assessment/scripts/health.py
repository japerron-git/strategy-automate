#!/usr/bin/env python3
"""A health check of a model in one command, with no AI: what the structure and the data show by themselves.

  health.py --project "<project>" --model "<model>"            signs in, saves the model export, runs the checks, writes findings
  health.py --project ... --model ... --estimate               reads the scope, then says how many more calls it would make

It runs the assessment's own checks (scope, relationships, column roles, join paths, probe, lookups), turns what they show into
findings in the usual format, and writes a workbook. It only reads. The findings can be decided and planned like any others
(references/review.md).

What it can't see: whether a metric means what its name says, what the users ask, what the business calls things. It asks no
business question, so it gives no score. An assessment (references/assess.md) does.

Files go to ignore/health/<model>/: findings.json, health.json (queries, what was noted but is no finding), the workbook, and each
check's own output. A second run keeps the decisions made in findings.json.

Exit code: 0 done; 2 a check failed; 3 replies are missing (replay mode: --replies <folder>, references/replay-mode.md).
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import time
from typing import Any, Callable, Iterable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import apply_core  # noqa: E402
import assess_model as am  # noqa: E402
import connect  # noqa: E402
import plain_output  # noqa: E402

ZERO_TESTS = 12         # attributes tried to see a ratio read 0 where it has no data
LOW_KEPT = 5            # low-impact findings kept, the ones with an action first; the rest are only counted
NAMES_SHOWN = 12
MAX_VALUES, MAX_PAIRS, FILTER_SAMPLE = 30, 40, 2      # smaller than an assessment's: a first look

Finding = dict[str, Any]


def _names(names: Iterable[str]) -> str:
    names = list(names)
    return ", ".join(names[:NAMES_SHOWN]) + (f" and {len(names) - NAMES_SHOWN} more" if len(names) > NAMES_SHOWN else "")


def _finding(fid: str, title: str, category: str, impact: str, observed: str, recommendation: str,
             actions: list[dict] | None = None, command: str = "probe") -> Finding:
    return am.integrity_finding(fid, title, category, observed, recommendation, round_no=1, impact=impact, source="health",
                                actions=actions, checks=[{"command": command, "expect": "not raised again"}])


# ── what each check shows, as findings ───────────────────────────────────────────────────────

_METRIC = r"(?:\{([^{}]+)\}|([A-Za-z_]\w*))"          # the connector shows a one-word name without braces
_RATIOS = (re.compile(rf"\(*{_METRIC}\s*/\s*{_METRIC}\)*\s*\*\s*100(?:\.0+)?\)*"),                    # (A / B) * 100
           re.compile(rf"\(*100(?:\.0+)?\s*\*\s*\(*{_METRIC}\)*\s*/\s*{_METRIC}\)*"))                    # 100 * (A / B)


def _ratio(formula: str) -> tuple[str, str] | None:
    """(A, B) of a formula that is 100 times A / B and nothing else, as the connector shows it. A / (B * 100) isn't one."""
    m = next((m for r in _RATIOS if (m := r.fullmatch((formula or "").strip()))), None)
    return ((m.group(1) or m.group(2)).strip(), (m.group(3) or m.group(4)).strip()) if m else None


# What probe says about a metric -> the finding it belongs to: (words of the message, id, title, impact, advice). None: noted only.
METRIC_ISSUES: tuple[tuple[str, tuple[str, str, str, str] | None], ...] = (
    ("with no GROUP BY fails", ("M-fails", "can't be read the way people write it first", "high",
                                "A plain SUM of it returns an error. Change its formula or its type, or say in its description how to read it.")),
    ("depends on the query's shape", ("M-shape", "gives another number when the query is written another way", "high",
                                      "The same rows give two values. Find out which is right before anyone uses it.")),
    ("ignores a filter that keeps", ("M-ignores-filter", "ignores filters", "high",
                                     "It returns its whole value under a filter. If that is meant, say so in its description.")),
    ("add up to", ("M-groups", "doesn't add up: its groups differ from its total", "high",
                   "Check its aggregation and the joins behind it.")),
    ("as a whole number, truncated", ("M-type", "has a data type that spoils it", "high", "Set a decimal type.")),
    ("it counts rows but its type is", ("M-type", "has a data type that spoils it", "high", "Set a whole-number type.")),
    ("MIN and MAX over it fail", ("M-type", "has a data type that spoils it", "high", "Check its type.")),
    ("on the whole model because", ("M-empty", "reads 0 because what it is built on is empty", "high",
                                    "Fix the metric it reads first.")),
    ("returns the same value", ("M-same", "gives the same value in every group", "medium",
                                "Right for a total on purpose, wrong for anything else. If it is meant, say so in its description.")),
    ("for one period only", ("M-latest", "has a value for one period only and doesn't say so", "medium",
                             "Say in its name or description that it is the latest period's.")),
    ("a constant times a blank reads 0", ("M-blank-zero", "can show 0 where there is no data", "low", "")),
    ("where", None),                                             # reads 0 in n groups where ... are blank: the formula says it above
    ("+ and - read a blank operand as 0", ("M-blank-side", "adds or subtracts a side that can be blank", "low",
                                           "Where one side has no data the result shows the other side alone. No formula fixes it: say in "
                                           "the description which groups to read it by.")),
    ("one row per", None), ("wrapping changes its value", None), ("not the fact table of the anchor", None),
    ("blank and 0 changed places", None),
)


def metric_findings(scope: dict, probes: dict, zeros: dict[str, dict] | None = None) -> tuple[list[Finding], list[str]]:
    formulas = {str(m.get("name")): str(m.get("formula") or "") for m in scope.get("metrics") or []}
    groups: dict[str, dict[str, Any]] = {}
    noted = []
    for item in probes.get("metrics") or []:
        for text in item.get("issues") or []:
            rule = next((r for words, r in METRIC_ISSUES if words in text), None)
            if rule is None:
                noted.append(f"metric '{item['name']}': {text}")
                continue
            fid, title, impact, advice = rule
            g = groups.setdefault(fid, {"title": title, "impact": impact, "advice": advice, "seen": {}})
            g["seen"].setdefault(item["name"], text)
    out = []
    for fid, g in groups.items():
        names, actions = list(g["seen"]), []
        advice = g["advice"]
        if fid == "M-blank-zero":
            ratios = {n: r for n in names if (r := _ratio(formulas.get(n, "")))}
            actions = [{"kind": "create_compound_metric", "args": {
                "name": n, "formula": f"[{a}] / (ZeroToNull([{b}]) / 100)", "join": "outer", "replace": True}} for n, (a, b) in ratios.items()]
            rest = [n for n in names if n not in ratios]
            advice = ("Dividing by a hundredth instead of multiplying by 100 keeps groups with no data blank and real zeros 0. "
                      + (f"Proposed for {_names(ratios)}. " if ratios else "")
                      + (f"To rewrite by hand, because the formula has more in it: {_names(rest)}. " if rest else ""))
            names.sort(key=lambda n: n not in (zeros or {}))
            seen = {n: z for n, z in (zeros or {}).items() if n in names}
            if seen:
                g["title"], g["impact"] = g["title"] + f" (seen: {_names(seen)})", "medium"
            live = [f"{n} reads 0 by '{z['attribute']}' for {_names(z['groups'])}, where '{z['over']}' is blank or 0" for n, z in seen.items()]
            rest = [n for n in names if n not in seen]
            told = ("Read live: " + "; ".join(live) if live else "No wrong 0 was seen in the groups tried") + (
                f". Only the formula says so, no wrong 0 seen: {_names(rest)}" if rest else "") + ". A constant times a blank reads 0 in Mosaic"
        else:
            told = ("; ".join(f"{n}: {t[:220]}" for n, t in list(g["seen"].items())[:6])
                    + (f"; also {_names(names[6:])}" if len(names) > 6 else ""))
        one = len(names) == 1
        out.append(_finding(fid, f"'{names[0]}' {g['title']}" if one else f"{len(names)} metrics: each {g['title']}",
                            "metric_defect", g["impact"], told,
                            advice.strip() + " Approve, Modify, or Decline.", actions))
    return out, noted


def _over(formula: str, names: list[str]) -> str:
    """The metric a formula divides by last ('' when it isn't one metric)."""
    m = re.search(rf"/\s*{_METRIC}[^/]*$", formula or "")
    name = ((m.group(1) or m.group(2)) if m else "").strip().casefold()
    return next((n for n in names if n.casefold() == name), "")


def ratio_zeros(runner: Any, project: str, scope: dict, probes: dict, where: str = "") -> dict[str, dict]:
    """Where a ratio the probe warned about really reads 0 with nothing to divide by: {metric: {attribute, over, groups}}. It
    groups by attributes with few values, up to ZERO_TESTS of them, and stops when every ratio was seen."""
    metrics = {m["name"]: m for m in scope.get("metrics") or []}
    wanted = {}
    for item in probes.get("metrics") or []:
        over = _over(metrics.get(item["name"], {}).get("formula") or "", list(metrics))
        if over and any("a constant times a blank reads 0" in x for x in item.get("issues") or []):
            wanted[item["name"]] = over
    few = sorted((a for a in scope.get("attributes") or [] if "__" not in a["name"] and 2 <= (am._distinct(a) or 0) <= MAX_VALUES),
                 key=lambda a: am._distinct(a) or 0)
    seen: dict[str, dict] = {}
    waiting, asked = False, 0
    for a in few:
        def reaches(over: str, attribute: str = a["name"]) -> bool:
            table = am._metric_table(metrics[over])
            return not table or am.reach_of(scope, attribute, table) in (None, "reaches")
        left = [(n, o) for n, o in wanted.items() if n not in seen and reaches(o)]
        if asked >= ZERO_TESTS or not left:
            continue
        asked += 1
        cols = ", ".join(f"SUM({am.quote_ident(n)}) AS r{i}, SUM({am.quote_ident(o)}) AS b{i}" for i, (n, o) in enumerate(left))
        sql = (f"SELECT CAST({am.quote_ident(a['name'])} AS VARCHAR) AS g, {cols} FROM {am.quote_model(scope['model'])}"  # nosec B608
               + (f" WHERE {where}" if where else "") + " GROUP BY 1")
        try:
            got = am.parse_query_result(runner.call("query", {"project": project, "query": sql}))
        except am.PendingReply:
            waiting = True
            continue
        for i, (n, o) in enumerate(left):
            groups = [str(r.get("g") or "(blank)") for r in got["rows"] if am._num(r.get(f"r{i}")) == 0 and not am._num(r.get(f"b{i}"))]
            if groups:
                seen[n] = {"attribute": a["name"], "over": o, "groups": groups}
    if waiting:
        raise Halt(3, f"replies are missing: make the calls listed in {runner.write_pending()}, save them, and run the same command again")
    return seen


def attribute_notes(probes: dict) -> list[str]:
    return [f"attribute '{a['name']}': {t}" for a in probes.get("attributes") or [] for t in a.get("issues") or []]


def role_findings(roles: dict) -> tuple[list[Finding], list[str]]:
    """Only roles that make a number wrong or hide one. A 0/1 flag that is summed is how flags are counted: noted."""
    rules = {
        "average": ("C-average", "a stored average or ratio that is added up", "high",
                    "Adding averages gives a number that means nothing. Average it, or rebuild it from its parts."),
        "entity_characteristic": ("C-repeated", "one value per entity, added up once for every row", "high",
                                  "Read it once per entity (a level metric), or say in its description that it can't be added up."),
        "attribute": ("C-code", "a code that is added up", "medium",
                      "Its total means nothing, and nobody can group by it. Give the column an attribute with a business name."),
        "measure": ("C-measure", "an amount held only as an attribute", "medium",
                    "People can group by it but not add it up. Add a fact metric on the column."),
        "constant": ("C-constant", "the same value on every row", "low", "Say in its description that this data holds nothing else.")}
    groups: dict[str, list[dict]] = {}
    noted = []
    for c in roles.get("candidates") or []:
        if c.get("role") in rules:
            groups.setdefault(c["role"], []).append(c)
        else:
            noted.append(f"{c.get('object')} '{c['name']}': {c['reason']}")
    out = []
    for role, cs in groups.items():
        fid, title, impact, advice = rules[role]
        out.append(_finding(fid, f"{len(cs)} column(s): {title}", "attribute" if role in ("attribute", "measure") else "metric_defect",
                            impact, "; ".join(f"{c['name']}: {c['reason']}" for c in cs[:6])
                            + (f"; also {_names([c['name'] for c in cs[6:]])}" if len(cs) > 6 else ""),
                            f"{advice} Modify to name the ones it is true for, or Decline.", command="roles"))
    return out, noted


def _readable_beside(scope: dict, relationships: dict, name: str) -> bool:
    """Does another attribute already say in words what this code means: one named after it, or one with one value per code?"""
    stem = re.sub(r"\W*(id|code|key)$", "", am._base_name(name))
    named = re.compile(rf"^{re.escape(stem)}\W+(name|title|description|desc|label)$", re.I)
    if any(named.match(am._base_name(a["name"])) for a in scope.get("attributes") or []):
        return True
    pairs = (relationships.get("suggestions") or {}).get("same_entity_one_to_one") or []
    return any(name in (p["a"], p["b"]) for p in pairs)


def lookup_findings(scope: dict, relationships: dict, lookups: dict) -> tuple[list[Finding], list[str]]:
    out: list[Finding] = []
    noted: list[str] = []
    items = lookups.get("lookups") or []
    codes = []
    for x in items:
        if x["kind"] not in ("code_lookup", "extend_lookup"):
            continue
        if _readable_beside(scope, relationships, x["attribute"]):
            noted.append(f"'{x['attribute']}' holds codes, and another attribute says what they mean")
        else:
            codes.append(x)
    if codes:
        out.append(_finding("L-codes", f"{len(codes)} attribute(s) hold codes nobody explains", "lookup", "medium",
                            f"{_names([x['attribute'] for x in codes])}: short codes with no description beside them",
                            "Add a lookup table with a description per code. The files in lookups/ hold the codes and wait for the "
                            "descriptions. Modify to name the ones worth it, or Decline.", command="lookups"))
    some = {n for t in am.narrower_tables(scope, [x["attribute"] for x in items if x["kind"] == "blank_key"]) for n in t["attributes"]}
    lost = [x for x in items if x["kind"] == "blank_key" and x["attribute"] not in some]
    noted += [f"'{n}' exists for some entities only, so totals by it cover those" for n in sorted(some)]
    if lost:
        out.append(_finding("B-lost-rows", f"Grouping by {len(lost)} attribute(s) loses rows", "source_data", "high",
                            "; ".join(f"{x['attribute']}: {(x.get('rows_lost') or [''])[0]}" for x in lost[:6]),
                            "Rows whose key is blank or missing in the lookup disappear from every total by this attribute. Give those "
                            "rows a code in the source and the code a row in the lookup.", command="probe"))
    hidden = [x for x in items if x["kind"] == "hidden_form"]
    if hidden:
        out.append(_finding("H-hidden-forms", f"{len(hidden)} form(s) the connector doesn't show", "discoverability", "low",
                            _names([f"{x['attribute']} ({x['form']})" for x in hidden]), "Show them, or decline if they are hidden on purpose.",
                            [x["action"] for x in hidden if x.get("action")], command="lookups"))
    dates = [x for x in items if x["kind"] == "time_attributes"]
    types = {a["name"]: str(a.get("type") or "").lower() for a in scope.get("attributes") or []}
    for fid, what, wanted in (("T-text-dates", "text", True), ("T-number-dates", "numbers", False)):
        some = [x for x in dates if x.get("convert") and (types.get(x["attribute"]) in am._TEXT_TYPES) == wanted]
        if some:
            out.append(_finding(fid, f"{len(some)} date(s) stored as {what}", "data_type", "low",
                                "; ".join(f"{x['attribute']} ({x['convert']['date_format']})" for x in some[:NAMES_SHOWN]),
                                "Make them dates in the model: ranges, sorting and time comparisons then work. Saved queries that compare "
                                "them as they are now need a change. Approve, Modify to name some, or Decline to keep them.",
                                [{"kind": "change_column_type", "args": {"column": x["attribute"], **x["convert"]}} for x in some], command="lookups"))
    parents = {p["child"] for p in (relationships.get("suggestions") or {}).get("parent_child") or []
               if am._CALENDAR_NAME.search(am._words(p["parent"]))}
    risky = {str(d.get("date")).casefold() for d in (scope.get("export_checks") or {}).get("dates_filtering_through_an_entity") or []}
    bare = [x for x in dates if not x.get("convert") and x["attribute"] not in parents and x["attribute"].casefold() not in risky]
    if bare:
        out.append(_finding("T-no-calendar", f"{len(bare)} date(s) with no month or year to group by", "attribute", "low",
                            _names([x["attribute"] for x in bare]), "Add year, quarter and month to each. Approve, Modify, or Decline.",
                            [{"kind": "add_time_attributes", "args": {"attribute": x["attribute"], "intervals": x["intervals"]}} for x in bare],
                            command="lookups"))
    noted += [f"{x['attribute']}: {x['reason']}" for x in items if x["kind"] in ("entity_table", "period_lookup", "date_lookup")]
    return out, noted


def scope_findings(scope: dict, export: dict | None = None, spelled: dict[str, str] | None = None) -> list[Finding]:
    """What names, types, descriptions and counts say, with no query of their own."""
    out: list[Finding] = []
    notes, signals = scope.get("notes") or {}, scope.get("maturity") or {}
    attrs = scope.get("attributes") or []
    total = len(attrs) + len(scope.get("metrics") or [])
    silent = [*(notes.get("undescribed_attributes") or []), *(notes.get("undescribed_metrics") or [])]
    if silent:
        out.append(_finding("D-undescribed", f"{len(silent)} of {total} objects have no description", "description",
                            "medium" if 2 * len(silent) > total else "low", _names(silent),
                            "People and AI tools have only the name to go by. Write one sentence for each.", command="scope"))
    if signals.get("default_named_objects"):
        out.append(_finding("D-default-names", f"{len(signals['default_named_objects'])} object(s) still have a generated name", "description",
                            "medium", _names(signals["default_named_objects"]), "Give each a business name.", command="scope"))
    if signals.get("metrics_stored_as_text"):
        out.append(_finding("M-text", f"{len(signals['metrics_stored_as_text'])} metric(s) are stored as text", "data_type", "high",
                            _names(signals["metrics_stored_as_text"]), "Set a number type: text can't be added up.", command="scope"))
    if signals.get("summed_rates_scores_or_ages"):
        out.append(_finding("M-summed-rates", f"{len(signals['summed_rates_scores_or_ages'])} rate(s), score(s) or age(s) are added up",
                            "metric_defect", "medium", _names(signals["summed_rates_scores_or_ages"]) + " (read from the names)",
                            "A sum of rates means nothing. Average them, or weight them by what they are a rate of. Modify to leave out those "
                            "whose name misleads, or Decline.", command="scope"))
    rewritten = (notes.get("semantics_descriptions") or {}).get("rewritten") or []
    if rewritten:
        out.append(_finding("D-ai-texts", "AI tools see other descriptions than the model's", "description", "medium",
                            f"get_semantics shows a generated text for {_names([str(x) for x in rewritten])}",
                            "Write the model's own descriptions there. Approve or Decline.",
                            [{"kind": "write_ai_descriptions", "args": {}}], command="scope"))
    says_yes = re.compile(r"(?<![\w'])['\"]?(Y|Yes)['\"]?(?=\s+(when|if|for|where|=|means)\b)")
    flags = [a for a in attrs if "__" not in a["name"] and says_yes.search(a.get("description") or "")
             and {str(v) for v in (a.get("profile") or {}).get("values") or [] if v is not None} in ({"0", "1"}, {"0"}, {"1"})]
    if flags:
        out.append(_finding("D-yes-no", f"{len(flags)} description(s) say Y, the data holds 1 and 0", "description", "medium",
                            "; ".join(f"{a['name']}: \"{a['description'][:80]}\"" for a in flags[:6]),
                            "A filter written from the description finds nothing. Say 1 and 0 in it.",
                            [{"kind": "rename_describe", "args": {"items": [{"object_type": "attribute", "current_name": a["name"], "description":
                              re.sub(r"(?<![\w'])['\"]?(N|No)['\"]?(?=\s+(when|if|for|where|=|means|otherwise)\b)", "0",
                                     says_yes.sub("1", a["description"]))} for a in flags]}}], command="scope"))
    by = {am._base_name(a["name"]): a for a in attrs if am._distinct(a)}
    twice = []
    for n, a in by.items():
        m = re.match(r"^(.+?)\W+(name|title)$", n)
        key = next((by[k] for k in (m.group(1), f"{m.group(1)} id", f"{m.group(1)} code", f"{m.group(1)} key") if k in by), None) if m else None
        if key and (am._distinct(a) or 0) < 0.95 * (am._distinct(key) or 0):
            twice.append((a["name"], int(am._distinct(a) or 0), key["name"], int(am._distinct(key) or 0)))
    if twice:
        out.append(_finding("D-same-name", f"{len(twice)} name(s) stand for more than one thing", "description", "medium",
                            "; ".join(f"{n}: {d:,} names for {k:,} values of {key}" for n, d, key, k in twice),
                            "Grouping by the name merges the ones that share it. Say so in its description.",
                            [{"kind": "rename_describe", "args": {"items": [{
                                "object_type": "attribute", "current_name": n, "append": True,
                                "description": f"Not unique: use {(spelled or {}).get(key.casefold(), key)} to tell them apart."} for n, _, key, _ in twice]}}], command="scope"))
    invalid = {(r["parent"].casefold(), r["child"].casefold()) for r in (scope.get("export_checks") or {}).get("invalid_relationships") or []}
    loose = {(r["parent"], r["child"]) for r in am._export_relationships(am._export_model(export) or {}, export)
             if "many_to_many" in str(r.get("type") or "").lower()} if export else set()
    wrong = [r for r in scope.get("several_parents") or []
             if not {(am._base_name(r["parent"]), am._base_name(r["child"]))} & (invalid | loose)]
    if wrong:
        out.append(_finding("R-several-parents", f"{len(wrong)} relationship(s) the data contradicts", "relationship", "medium",
                            "; ".join(f"{r['parent']} -> {r['child']}: {r['pairs']:,.0f} pairs for {r['values']:,.0f} values" for r in wrong[:8]),
                            "Declared one to many, but a child has several parents, so groups by the parent overlap. Declare it many to "
                            "many if people filter by it, or remove it.", command="scope"))
    return out


def table_findings(probes: dict) -> list[Finding]:
    gaps = probes.get("gaps") or []
    if not gaps:
        return []
    return [_finding("G-missing-periods", f"{len(gaps)} value(s) with periods missing in between", "source_data", "medium",
                     "; ".join(f"{g['partner']}: {', '.join(g['missing'][:6])}" for g in gaps[:8]),
                     "Either nothing happened then or a load is missing. Check with whoever loads the data.")]


def _spelled(export: dict | None) -> dict[str, str]:
    """{name as the connector lowers it: name as the model spells it}."""
    model = am._export_model(export) or {}
    names = [str((o.get("information") or {}).get("name") or "") for k in ("attributes", "factMetrics", "metrics") for o in model.get(k) or []]
    return {n.casefold(): n for n in names if n}


def _spell(findings: list[Finding], names: dict[str, str]) -> None:
    for f in findings:
        for args in (a.get("args") or {} for a in f.get("actions") or []):
            for item in [args, *(args.get("items") or [])]:
                for k in ("name", "attribute", "column", "current_name"):
                    if isinstance(item.get(k), str):
                        item[k] = names.get(item[k].casefold(), item[k])


def combine(scope: dict, results: dict[str, dict], export: dict | None = None) -> dict[str, Any]:
    """Every check's output -> {"findings", "noted", "left_out"}. One finding per pattern, most serious first; the engine's own
    findings (joins, filters, keys) as they are; no more than LOW_KEPT low ones."""
    probes, roles = results.get("probes") or {}, results.get("roles") or {}
    rel, lookups, paths = (results.get(k) or {} for k in ("relationships", "lookups", "join_paths"))
    doc: dict[str, Any] = {"findings": []}
    spelled = _spelled(export)
    am.merge_findings(doc, [*(probes.get("findings") or []), *(paths.get("findings") or [])])
    own = [f["id"] for f in doc["findings"]]
    metrics, noted_m = metric_findings(scope, probes, results.get("zeros"))
    if "M-conditional-report-filter" in own:                       # the export says why: one finding for it
        metrics = [f for f in metrics if f["id"] != "M-ignores-filter"]
    kinds, noted_r = role_findings(roles)
    tables, noted_l = lookup_findings(scope, rel, lookups)
    mine = [*metrics, *kinds, *tables, *table_findings(probes), *scope_findings(scope, export, spelled)]
    _spell(mine, spelled)
    am.merge_findings(doc, mine)
    links = (rel.get("suggestions") or {}).get("parent_child") or []
    noted = [*noted_m, *attribute_notes(probes), *noted_r, *noted_l, *(x for x in probes.get("notes") or [] if "That is expected" in x),
             *([f"{len(links)} dependencies between attributes hold in the data (relationships.json). Whether one is worth declaring is a "
                f"question of meaning"] if links else [])]
    rank = {"high": 0, "medium": 1, "low": 2}
    ordered = sorted(doc["findings"], key=lambda f: (rank.get(f["impact"], 3), not f.get("actions")))
    low = [f for f in ordered if f["impact"] == "low"]
    left = {f["id"] for f in low[LOW_KEPT:]}
    for f in ordered:
        f["introduced_in_round"] = 1
    return {"findings": [f for f in ordered if f["id"] not in left], "noted": noted,
            "left_out": [{"id": f["id"], "title": f["title"]} for f in low if f["id"] in left]}


# ── running it ───────────────────────────────────────────────────────────────────────────────

class Counted:
    """The connection every check shares, with the calls counted by check."""

    def __init__(self, runner: Any):
        self.runner, self.calls, self.stage = runner, {}, ""      # type: ignore[var-annotated]

    def call(self, tool: str, arguments: dict) -> dict:
        self.calls[self.stage] = self.calls.get(self.stage, 0) + 1
        return self.runner.call(tool, arguments)

    def __getattr__(self, name: str) -> Any:        # the replay runner's pending replies
        return getattr(self.runner, name)


class Halt(Exception):
    def __init__(self, code: int, text: str):
        super().__init__(text)
        self.code, self.text = code, text


def stages(project: str, model: str, folder: str, export: str, where: str) -> list[tuple[str, str, list[str]]]:
    """(name, output file, arguments of assess_model.py), in order: each reads what the ones before it wrote."""
    def at(name: str) -> str:
        return os.path.join(folder, name)
    exp, only = ["--model-export", export] if export else [], ["--where", where] if where else []
    scope = ["--project", project, "--scope", at("scope.json")]
    return [
        ("scope", at("scope.json"), ["scope", "--project", project, "--model", model, *exp, *only]),
        ("relationships", at("relationships.json"), ["relationships", *scope, "--max-pairs", str(MAX_PAIRS), *only]),
        ("roles", at("roles.json"), ["roles", *scope, "--relationships", at("relationships.json"), *only]),
        ("join_paths", at("join_paths.json"), ["join-paths", *scope, "--round", "1", *exp, *only,
                                               *(["--filter-sample", str(FILTER_SAMPLE)] if export else [])]),
        ("probes", at("probes.json"), ["probe", *scope, "--round", "1", "--max-values", str(MAX_VALUES), *only]),
        ("lookups", at("lookups.json"), ["lookups", *scope, "--relationships", at("relationships.json"), "--probes", at("probes.json"),
                                         "--csv-dir", at("lookups"), *exp, *only])]


def _load(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _say(text: str) -> None:
    print(f"[health] {text}", file=sys.stderr, flush=True)


def run_command(argv: list[str], runner_factory: Any) -> tuple[int, str]:
    """(exit code, what it printed) of one of the assessment's commands."""
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        code = am.main(argv, runner_factory=runner_factory)
    return code, printed.getvalue()


def run_stage(argv: list[str], out: str, runner: Counted) -> None:
    code, printed = run_command([*argv, "--out", out], lambda _: runner)
    if code == 3:
        doc = connect._first_json(printed)
        raise Halt(3, f"{doc.get('pending', 'Some')} replies are missing: make the calls listed in {doc.get('pending_file', 'pending.json')}, "
                      f"save them, and run the same command again")
    if code:
        raise Halt(2, f"the check '{argv[0]}' failed" + (f": {printed.strip()[-300:]}" if printed.strip() else ""))


def dry_count(todo: list[tuple[str, str, list[str]]], folder: str) -> int:
    """How many calls the checks would make first, asking nothing: replay mode without a reply. Files go to a temporary folder."""
    total = 0
    with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stderr(io.StringIO()):
        for name, out, argv in todo:
            if name not in ("relationships", "roles", "join_paths", "probes"):      # lookups needs what the others found: a few calls
                continue
            runner = am.ReplayRunner(os.path.join(tmp, name))
            argv = [os.path.join(tmp, os.path.basename(x)) if x.startswith(folder) and not os.path.exists(x) else x for x in argv]
            if name == "roles":                                                # it reads the relationships
                am._write_json(os.path.join(tmp, "relationships.json"), {})
                argv = [os.path.join(tmp, "relationships.json") if x.endswith("relationships.json") else x for x in argv]
            run_command([*argv, "--out", os.path.join(tmp, os.path.basename(out))], lambda _, r=runner: r)
            total += len(runner.pending)
    return total


def get_export(project: str, model: str, path: str) -> tuple[str, str]:
    """(the export's path, "") or ("", why there is none). It saves most of the queries, but the checks work without it."""
    os.environ.setdefault("MSTR_SSO_TIMEOUT", connect.WAIT)
    named = os.environ.get("MSTR_PROJECT_ID") or os.environ.get("MSTR_PROJECT_NAME")
    if not named:
        os.environ["MSTR_PROJECT_NAME"] = project
    try:
        rest = connect.check_rest(model, path)
    finally:
        if not named:
            del os.environ["MSTR_PROJECT_NAME"]
    return (path, "") if rest.get("export") else ("", str(rest.get("why") or "no export"))


def summary(doc: dict, health: dict) -> str:
    by = {i: [f for f in doc["findings"] if f["impact"] == i] for i in ("high", "medium", "low")}
    lines = [f"Health check of {health['model']}: {len(doc['findings'])} findings ({', '.join(f'{len(v)} {k}' for k, v in by.items())}), "
             f"{health['queries']} calls to the connector.", ""]
    for word, fs in by.items():
        lines += [f"{word.upper()}", *(f"  {f['id']}: {f['title']}" for f in fs), ""] if fs else []
    if health["left_out"]:
        lines += [f"{len(health['left_out'])} more low ones were left out (health.json)."]
    lines += [f"{len(health['noted'])} remarks that are no findings are in health.json.",
              "Not checked: whether metrics mean what their names say, and what your users ask. An assessment does that."]
    return "\n".join(lines)


def main(argv: list[str] | None = None, runner_factory: Callable[[], Any] | None = None) -> int:
    plain_output.safe()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--dir", default="", help="where the files go (default: ignore/health/<model>)")
    ap.add_argument("--model-export", default="", help="an export made earlier (default: it makes one)")
    ap.add_argument("--no-export", action="store_true", help="don't sign in to REST for the export: more queries, fewer findings")
    ap.add_argument("--where", default="", help="only these rows: a SQL condition, for a large model")
    ap.add_argument("--replies", default="", help="replay mode: the folder with the connector's saved replies")
    ap.add_argument("--no-workbook", action="store_true")
    ap.add_argument("--estimate", action="store_true", help="stop after the scope and say how many calls the rest would make")
    args = ap.parse_args(argv)
    folder = args.dir or os.path.join(apply_core.ROOT, "ignore", "health", am._slug(args.model))
    os.makedirs(folder, exist_ok=True)
    started = time.monotonic()
    export, why = args.model_export, ""
    if not export and not args.no_export and not args.replies:
        _say("Saving the model export (read only). A browser window may open: sign in there and click Allow.")
        export, why = get_export(args.project, args.model, os.path.join(folder, "export.json"))
        if why:
            _say(f"No model export ({why}). Going on without: more queries, and nothing about filters and relationships.")
    try:
        runner = Counted(runner_factory() if runner_factory else am.ReplayRunner(args.replies) if args.replies else am.McpRunner())
        for name, out, stage in stages(args.project, args.model, folder, export, args.where):
            runner.stage = name
            _say(f"{name.replace('_', ' ')} ...")
            run_stage(stage, out, runner)
            if args.estimate:
                count = dry_count(stages(args.project, args.model, folder, export, args.where)[1:], folder)
                print(f"The scope took {runner.calls.get('scope', 0)} calls. The other checks make at least {count} more, and follow up on "
                      f"what they find: expect 1.5 to 2 times that.")
                return 0
        runner.stage = "zeros"
        zeros = ratio_zeros(runner, args.project, _load(os.path.join(folder, "scope.json")), _load(os.path.join(folder, "probes.json")), args.where)
    except Halt as e:
        _say(e.text)
        return e.code
    except Exception as e:      # a sign-in or the network: one line
        if type(e).__name__ not in ("McpError", "AuthError") and not isinstance(e, OSError):
            raise
        _say(f"{type(e).__name__}: {e}")
        return 2
    results = {name: _load(out) for name, out, _ in stages(args.project, args.model, folder, export, args.where)}
    results["zeros"] = zeros
    got = combine(results["scope"], results, _load(export) if export else None)
    path = os.path.join(folder, "findings.json")
    doc = _load(path) if os.path.exists(path) else {"version": 1, "model": args.model, "findings": []}
    now = {f["id"] for f in got["findings"]}
    doc["findings"] = [f for f in doc["findings"] if f["id"] in now or (f.get("status") or "proposed") != "proposed"]    # decided ones stay
    am.merge_findings(doc, got["findings"])
    am._write_json(path, doc)
    commit = am.engine_commit()
    health = {"model": args.model, "queries": sum(runner.calls.values()), "queries_by_check": runner.calls,
              "seconds": round(time.monotonic() - started), "export": bool(export), **({"no_export_because": why} if why else {}),
              "left_out": got["left_out"], "noted": got["noted"]}
    am._write_json(os.path.join(folder, "health.json"), health)
    am._write_json(os.path.join(folder, "meta.json"), {"project": args.project, "model": args.model, "slug": am._slug(args.model),
                                                       "repo_commit": (commit or "")[:7], "round": 1, "depth": "health"})
    print(summary({"findings": got["findings"]}, health))
    if not args.no_workbook:
        import workbook
        book = os.path.join(folder, f"{am._slug(args.model)}_health.xlsx")
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                workbook.main(["build", "--dir", folder, "--round", "1", "--out", book])
            print(f"\nWorkbook: {book}")
        except SystemExit as e:
            print(f"\nNo workbook ({e}). The findings are in {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
