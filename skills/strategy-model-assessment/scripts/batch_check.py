#!/usr/bin/env python3
"""Check a batch of proposed metrics, or of names and descriptions, before the user reads it. Offline.

  batch_check.py metrics --findings findings.json --scope scope.json      new metrics: does each earn its place?
  batch_check.py texts   --findings findings.json --scope scope.json      names and descriptions, and nothing else

Metrics (references/add-metrics.md): each finding says what it is for, in `serves`: {"questions": [three or more], "use_case": "a
named one"} (either). None repeats a metric of the model or of the batch. No more than 10 in a batch. The output says what each adds
to the description that every session with the model reads.
Texts (references/names.md): only renames, descriptions and AI descriptions; every object exists; no two end up with one name.

Exit code: 0 good to show; 1 there are problems.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any, Iterator

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import assess_model as am  # noqa: E402
import plain_output  # noqa: E402

BATCH = 10
QUESTIONS = 3
METRIC_KINDS = ("create_conditional_metric", "create_compound_metric", "create_level_metric", "create_weighted_average",
                "create_time_shift_metric", "add_column_fact_metric")
TEXT_KINDS = ("rename_describe", "write_ai_descriptions")
_WORDING = ("name", "description", "format", "replace", "unverified_ok")      # args that don't change what a metric calculates


def actions(doc: dict) -> Iterator[tuple[dict, dict, dict]]:
    for f in doc.get("findings") or []:
        if f.get("status") != "declined":
            for a in f.get("actions") or []:
                yield f, a, a.get("args") or {}


def _formula(text: str) -> str:
    """A formula without spaces, brackets' style and outer parentheses, to compare two."""
    text = re.sub(r"[\[{]([^\[\]{}]+)[\]}]", lambda m: f"<{m.group(1).strip()}>", am.compound_from_display(text) or text)
    text = re.sub(r"\s+", "", text).casefold()
    while text.startswith("(") and text.endswith(")") and _closes_last(text):
        text = text[1:-1]
    return text


def _closes_last(text: str) -> bool:
    depth = 0
    for i, c in enumerate(text):
        depth += (c == "(") - (c == ")")
        if not depth:
            return i == len(text) - 1
    return False


def size(name: str, description: str, formula: str) -> int:
    """Characters one metric takes in get_semantics: its line and its formula's."""
    return len(f"- **{name}** (double): {description}\n  {formula}\n")


def model_size(scope: dict) -> int:
    return sum(size(o.get("name") or "", o.get("description") or "", o.get("formula") or "")
               for o in [*(scope.get("attributes") or []), *(scope.get("metrics") or [])])


def check_metrics(doc: dict, scope: dict) -> dict[str, Any]:
    problems: list[str] = []
    have = {str(m["name"]).casefold(): m for m in scope.get("metrics") or []}
    formulas = {_formula(m["formula"]): m["name"] for m in scope.get("metrics") or [] if m.get("formula")}
    names: dict[str, str] = {}
    meanings: dict[str, str] = {}
    rows = []
    whole = model_size(scope)
    for f, a, args in actions(doc):
        fid = f.get("id")
        if a.get("kind") not in METRIC_KINDS:
            if a.get("kind") not in TEXT_KINDS:
                problems.append(f"{fid}: '{a.get('kind')}' adds no metric; it belongs in an assessment's findings")
            continue
        name = str(args.get("name") or "")
        key = name.casefold()
        if args.get("replace"):
            problems.append(f"{fid}: '{name}' rewrites a metric; this job only adds")
        if not str(args.get("description") or "").strip():
            problems.append(f"{fid}: '{name}' has no description")
        serves = f.get("serves") or {}
        questions = [q for q in dict.fromkeys(str(q).strip() for q in serves.get("questions") or []) if q]
        if len(questions) < QUESTIONS and not str(serves.get("use_case") or "").strip():
            problems.append(f"{fid}: '{name}' serves {len(questions)} question(s) and no named use case; it needs {QUESTIONS} questions or a use case")
        if key in have:
            problems.append(f"{fid}: the model already has a metric called '{have[key]['name']}'")
        elif key in names:
            problems.append(f"{fid}: '{name}' is proposed twice ({names[key]})")
        names.setdefault(key, str(fid))
        formula = _formula(str(args.get("formula") or ""))
        if formula and formula in formulas:
            problems.append(f"{fid}: '{name}' calculates what '{formulas[formula]}' does")
        meaning = json.dumps([a["kind"], {k: v for k, v in args.items() if k not in _WORDING}], sort_keys=True).casefold()
        if meaning in meanings:
            problems.append(f"{fid}: '{name}' calculates what '{meanings[meaning]}' does")
        meanings.setdefault(meaning, name)
        added = size(name, str(args.get("description") or ""), str(args.get("formula") or args.get("base_metric") or args.get("source_metric") or ""))
        parts = [str(args[k]) for k in ("numerator_name", "denominator_name") if args.get(k)]        # a weighted average makes three
        added += sum(size(n, "", "") for n in parts)
        rows.append({"finding": fid, "metric": name, "characters": added, "est_tokens": -(-added // am.CHARS_PER_TOKEN),
                     "serves": questions or [str(serves.get("use_case") or "")], **({"also_creates": parts} if parts else {})})
    count = sum(1 + len(r.get("also_creates") or []) for r in rows)
    if count > BATCH:
        problems.append(f"{count} metrics in one batch; no more than {BATCH}. Keep the ones that serve most, and say what you left out")
    total = sum(r["characters"] for r in rows)
    return {"problems": problems, "metrics": rows, "adds": {"est_tokens": -(-total // am.CHARS_PER_TOKEN),
                                                           "share_of_description": f"{100 * total / whole:.1f}%" if whole else None}}


def check_texts(doc: dict, scope: dict) -> dict[str, Any]:
    problems: list[str] = []
    names = {kind: {str(o["name"]).casefold() for o in scope.get(key) or [] if "__" not in str(o["name"])}
             for kind, key in (("attribute", "attributes"), ("metric", "metrics"))}
    after = {(k, n): n for k, ns in names.items() for n in ns}
    changed: dict[tuple[str, str], Any] = {}
    renamed = described = 0
    for f, a, args in actions(doc):
        fid = f.get("id")
        if a.get("kind") not in TEXT_KINDS:
            problems.append(f"{fid}: '{a.get('kind')}' changes more than names and descriptions; leave it to an assessment")
        for it in args.get("items") or [] if a.get("kind") == "rename_describe" else []:
            now, new = str(it.get("current_name") or ""), str(it.get("new_name") or it.get("current_name") or "")
            kind = "attribute" if it.get("object_type") == "attribute" else "metric"
            key = (kind, now.casefold())
            if key not in after:
                problems.append(f"{fid}: the model has no {kind} called '{now}'")
                continue
            if key in changed:
                problems.append(f"{fid}: '{now}' is changed twice ({changed[key]})")
            changed[key] = fid
            after[key] = new.casefold()
            renamed += new != now
            described += bool(str(it.get("description") or "").strip())
    seen: dict[str, str] = {}
    for (_, was), new in after.items():
        if new in seen and (was != new or seen[new] != new):
            problems.append(f"'{was}' and '{seen[new]}' would both be called '{new}'")
        seen.setdefault(new, was)
    return {"problems": problems, "renamed": renamed, "described": described}


def main(argv: list[str] | None = None) -> int:
    plain_output.safe()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=("metrics", "texts"))
    ap.add_argument("--findings", required=True)
    ap.add_argument("--scope", required=True, help="the model as it is now (assess_model.py scope)")
    args = ap.parse_args(argv)
    doc, scope = am._load_json(args.findings), am._load_json(args.scope)
    out = (check_metrics if args.what == "metrics" else check_texts)(doc, scope)
    out["problems"] = am.check_findings(doc)["problems"] + out["problems"]
    if not any(True for _ in actions(doc)):
        out["problems"].append("there is nothing in it: no finding has an action")
    print(json.dumps({"ok": not out["problems"], **out}, indent=2, ensure_ascii=False))
    return 1 if out["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
