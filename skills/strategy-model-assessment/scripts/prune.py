#!/usr/bin/env python3
"""Metrics that no question reads: which of them could go, and what stands in the way of the others. It only reads the model.

  prune.py --project "<project>" --model "<model>" --dir <the model's assessment folder>

The folder's question bank says which metrics are in use, so without a bank there is nothing to say, and from a quick assessment's
bank, which is small on purpose, no deletion is proposed. Every unused metric is listed. One can be deleted only when it is a
derived metric (a fact metric belongs to its table), no other metric reads it, the user didn't approve it earlier (in this
assessment or in a batch of new metrics beside it), and nothing was found to use the model: dashboards, reports, agents and an
ontology (dependents.py). A search that failed counts as in the way.

For those it writes findings.json in a new folder, one finding per metric with status proposed. The user decides on each, and the
plan's own dry run refuses a metric that another one reads. A deleted metric doesn't come back: made again, it has another id.

Exit code: 0 done, with or without proposals; 2 it could not run.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import assess_model as am  # noqa: E402
import batch_check  # noqa: E402
import dependents  # noqa: E402
import object_ids  # noqa: E402
import plain_output  # noqa: E402
from health import get_export  # noqa: E402

FACT = "it is a fact metric, part of its table: this job deletes derived metrics only"


def _info(o: dict) -> tuple[str, str]:
    info = o.get("information") or {}
    return str(info.get("name") or ""), str(info.get("objectId") or "")


def unused(bank: dict, model: dict) -> list[dict[str, Any]]:
    """The model's metrics that no question reads: name, whether it is a fact metric, and the metrics that read it."""
    # the connector adds _1 to a metric that shares its name with another object
    used = {x for n in am.names_in_bank(bank) for x in (n, re.sub(r"_\d+$", "", n))}
    facts = [_info(o)[0] for o in model.get("factMetrics") or []]
    derived = model.get("metrics") or []
    names = [*facts, *(_info(o)[0] for o in derived)]
    ids = {_info(o)[0]: _info(o)[1] for o in [*(model.get("factMetrics") or []), *derived]}

    def reads(o: dict, name: str) -> bool:
        text = re.sub(r"\[([^\[\]]+)\]", r"{\1}", str((o.get("expression") or {}).get("text") or ""))
        return name in am.formula_operands(text, names) or bool(ids[name]) and ids[name].upper() in json.dumps(o).upper()
    return [{"name": n, "fact": n in facts, "read_by": [_info(o)[0] for o in derived if _info(o)[0] != n and reads(o, n)]}
            for n in names if n.casefold() not in used]


def approved(folder: str, model: str) -> dict[str, str]:
    """Metric (lower case) -> the finding with which the user approved it: in this assessment, or in another folder beside it that
    is about the same model (a batch of new metrics). Seen on a real assessment: no question read 20 metrics that had just been
    approved in it, because the questions went on computing the same numbers themselves."""
    here = os.path.abspath(folder)
    out: dict[str, str] = {}
    renames: list[tuple[str, str]] = []
    for path in sorted(glob.glob(os.path.join(glob.escape(os.path.dirname(here)), "*", "findings.json"))):
        doc = am._load_json(path) or {}
        if os.path.dirname(path) != here and str(doc.get("model") or "").casefold() != model.casefold():
            continue
        for f in doc.get("findings") or []:
            for a in f.get("actions") or [] if (f.get("status") or "proposed") not in ("proposed", "declined") else []:
                args = a.get("args") or {}
                if a.get("kind") in batch_check.METRIC_KINDS:
                    out.setdefault(str(args.get("name")).casefold(), f"{f.get('id')} in {os.path.basename(os.path.dirname(path))}")
                elif a.get("kind") == "rename_describe":
                    renames += [(str(i.get("current_name")).casefold(), str(i["new_name"]).casefold()) for i in args.get("items") or [] if i.get("new_name")]
    for _ in renames:      # one may have been renamed more than once
        out.update({new: out[was] for was, new in renames if was in out and new not in out})
    return out


def bank_problem(bank: dict | None, meta: dict, model: dict, scope: dict | None) -> str:
    """Why this bank can't carry a deletion, or ''."""
    name = _info(model)[0]
    if bank is None or not am.names_in_bank(bank):
        return "there is no question bank with SQL in this folder, so nothing shows which metrics are in use"
    if str(bank.get("model") or name).casefold() != name.casefold():
        return f"the question bank is of another model ('{bank['model']}')"
    now = {_info(o)[0].casefold() for k in ("metrics", "factMetrics") for o in model.get(k) or []}
    gone = sorted(n for m in (scope or {}).get("metrics") or [] if (n := str(m.get("name")).casefold()) in am.names_in_bank(bank)
                  and not {n, re.sub(r"_\d+$", "", n)} & now)
    if gone:
        return (f"the questions read metrics that the model no longer has under that name ({', '.join(gone)}): bring the bank up to date "
                f"first (assess_model.py references), or a renamed metric looks unused")
    if meta.get("depth") == "quick":
        return "the question bank is from a quick assessment: it is small on purpose, and a metric it leaves out may well be in use"
    if meta.get("depth") != "full":
        return "meta.json doesn't say that this is a full assessment's question bank (\"depth\": \"full\")"
    return ""


def in_the_way(m: dict, uses: dict | None) -> list[str]:
    """Why this unused metric can't be deleted."""
    out = [FACT] if m["fact"] else []
    if m["read_by"]:
        out.append(f"another metric reads it: {', '.join(m['read_by'])}")
    if m.get("approved"):
        out.append(f"you approved it earlier ({m['approved']})")
    if uses and uses["state"] != dependents.NONE:
        out.append(f"dependents {uses['state']}")
    return out


def finding(n: int, m: dict, questions: int) -> dict[str, Any]:
    return {"id": f"P{n:03d}", "title": f"No question reads the metric '{m['name']}'", "category": "metric_defect", "impact": "low", "effort": "small",
            "evidence": {"questions": [], "observed": f"None of the {questions} questions with SQL reads it, and no other metric does. No dashboard, "
                                                      f"report, agent or ontology was found that uses the model.",
                         "expected": "Every metric in the model's description is one that somebody uses"},
            "recommendation": f"Delete '{m['name']}', if you know of nobody who uses it. Each session with the model reads every metric before its first question.",
            "actions": [{"kind": "delete_derived_metric", "args": {"name": m["name"]}}],
            "risks": ["It can't be undone: made again, the metric has another id.",
                      "Not searched: SQL and BI-tool users, other projects, and what this account can't see."],
            "depends_on": [], "tests": [], "checks": [{"command": "regression", "expect": "no answer got worse"}], "status": "proposed", "decision_note": ""}


def report(name: str, bank: dict | None, meta: dict, rows: list[dict], problem: str, uses: dict | None, total: int) -> str:
    qs = (bank or {}).get("questions") or []
    lines = [f"Question bank: {len(qs)} questions, {sum(bool(am.names_in_bank({'questions': [q]})) for q in qs)} of them with SQL"
             + (f", from a {meta['depth']} assessment." if meta.get("depth") else ".")]
    if problem:
        lines.append(f"No deletion is proposed: {problem}.")
    if not am.names_in_bank(bank or {}):
        return "\n".join(lines)
    lines += ["", f"{len(rows)} of the {total} metrics of '{name}' are read by no question" + (":" if rows else ".")]
    for m in rows:
        why = in_the_way(m, uses)
        lines += [f"  {m['name']}: " + (f"can't be deleted. {'; '.join(why)}" if why else
                                        "nothing found in the way, but not proposed (see above)" if problem else "can be deleted")]
    if uses:
        lines.append(f"Dependents of the model, {uses['state']}: {dependents.told(uses)}." + (
            " Which metrics they read isn't checked, so none is proposed." if uses["state"] == dependents.FOUND else ""))
    elif rows:
        lines.append("Dependents of the model weren't searched: none of these could be deleted anyway.")
    return "\n".join(lines)


def main(argv: list[str] | None = None, look: Any = None) -> int:
    plain_output.safe()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--dir", default=".", help="the model's assessment folder: question_bank.json, meta.json (default: this one)")
    ap.add_argument("--model-export", default="", help="an export of the model as it is now (default: it makes one)")
    args = ap.parse_args(argv)

    def beside(name: str) -> Any:
        path = os.path.join(args.dir, name)
        return am._load_json(path) if os.path.isfile(path) else None
    export = args.model_export
    if not export:
        print("Saving the model export (read only). A browser window may open: sign in there and click Allow.", file=sys.stderr, flush=True)
        export, why = get_export(args.project, args.model, os.path.join(args.dir, "prune_export.json"))
        if why:
            print(f"The model can't be read: {why}", file=sys.stderr)
            return 2
    model = object_ids.model_of(am._load_json(export))
    name, model_id = _info(model)
    if name.casefold() != args.model.casefold():
        print(f"The export is of '{name}', not of '{args.model}'", file=sys.stderr)
        return 2
    bank, meta = beside("question_bank.json"), beside("meta.json") or {}
    problem = bank_problem(bank, meta, model, beside("scope.json"))
    known = approved(args.dir, name)
    rows = [{**m, "approved": known.get(m["name"].casefold(), "")} for m in unused(bank or {}, model)] if am.names_in_bank(bank or {}) else []
    free = [m for m in rows if not in_the_way(m, None)]
    uses = (look or dependents.look)(args.project, name, model_id, [m["name"] for m in free]) if free else None
    print(report(name, bank, meta, rows, problem, uses, len(model.get("metrics") or []) + len(model.get("factMetrics") or [])))
    chosen = [] if problem else [m for m in free if not in_the_way(m, uses)]
    if chosen:
        folder = batch_check.new_folder(batch_check.ROOT, args.project, name, "prune")
        asked = sum(bool(am.names_in_bank({"questions": [q]})) for q in (bank or {}).get("questions") or [])
        am._write_json(os.path.join(folder, "findings.json"), {"version": 1, "model": name, "findings": [
            finding(i, m, asked) for i, m in enumerate(chosen, 1)]})
        print(f"\nTo decide, one by one: {os.path.join(folder, 'findings.json')}\nThe plan takes --model-id {model_id} --model-export {os.path.abspath(export)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
