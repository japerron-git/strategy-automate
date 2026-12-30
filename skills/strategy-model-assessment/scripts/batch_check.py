#!/usr/bin/env python3
"""Check a batch of proposed metrics, or of names and descriptions, before the user reads it. Offline.

  batch_check.py folder  --job metrics --project "<project>" --model "<model>"    first: a folder that no earlier batch uses
  batch_check.py metrics --findings findings.json --scope scope.json      new metrics: does each earn its place?
  batch_check.py texts   --findings findings.json --scope scope.json      names and descriptions, and nothing else

Folder (--job metrics, texts or prune): makes ignore/assessments/<model>-<job> with its meta.json, or <model>-<job>-2 and so on when
that one already holds findings: a batch never overwrites another one, nor its plan.
Metrics (references/add-metrics.md): each finding says what it is for, in `serves`: {"questions": [...], "use_case": {"who": "who
uses it", "decides": "what they decide with it"}}. It takes three questions or one use case; metrics of the batch that are built on
each other share theirs. `terms` keeps what was asked about an unclear word, and the answer. None repeats a metric of the model or
of the batch. No more than 10 in a batch. `for_the_user` is what to show for each: they judge what the script can't, whether a
question or a use case is a good one.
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

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), *[os.pardir] * 3))
BATCH = 10
QUESTIONS = 3
METRIC_KINDS = ("create_conditional_metric", "create_compound_metric", "create_level_metric", "create_weighted_average",
                "create_time_shift_metric", "add_column_fact_metric")
TEXT_KINDS = ("rename_describe", "write_ai_descriptions")
JOBS = ("metrics", "texts", "prune")
BUILT_ON = ("source_metric", "base_metric", "value_metric", "weight_metric")      # args that name another metric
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


def new_folder(root: str, project: str, model: str, job: str) -> str:
    """Makes the folder for one batch and returns it. One that holds findings, or any other work, is left alone: the next number is taken.
    Its meta.json carries the folder's name as slug, so the plan's own folder under ignore/apply/ is another one too."""
    base = os.path.join(root, "ignore", "assessments")
    name = f"{am._slug(model).replace('_', '-')}-{job}"
    n = 1
    while os.path.exists(folder := os.path.join(base, slug := name if n == 1 else f"{name}-{n}")) and set(os.listdir(folder)) - {"meta.json"}:
        n += 1
    os.makedirs(folder, exist_ok=True)
    am._write_json(os.path.join(folder, "meta.json"), {"project": project, "model": model, "slug": slug,
                                                       "repo_commit": (am.engine_commit() or "")[:7], "round": 1})
    return folder


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


def built_on(args: dict, names: dict[str, str]) -> set[str]:
    """The metrics of the batch (`names`: lower case -> as written) that this one reads."""
    formula = re.sub(r"\[([^\[\]]+)\]", r"{\1}", str(args.get("formula") or ""))
    read = {_text(args.get(k)).casefold() for k in BUILT_ON} | {n.casefold() for n in am.formula_operands(formula, list(names.values()))}
    return read & (names.keys() - {_text(args.get("name")).casefold()})


def families(doc: dict) -> dict[str, list[dict]]:
    """Metric (lower case) -> the findings of its family: those of every metric it is built on or that is built on it."""
    new = [(f, a, args) for f, a, args in actions(doc) if a.get("kind") in METRIC_KINDS]
    names = {_text(n).casefold(): _text(n) for _, _, args in new for n in (args.get("name"), args.get("numerator_name"), args.get("denominator_name")) if n}
    groups: list[tuple[set[str], list[dict]]] = []
    for f, _, args in new:
        mine = {_text(args.get(k)).casefold() for k in ("name", "numerator_name", "denominator_name")} - {""} | built_on(args, names)
        findings = [f]
        for g in [g for g in groups if g[0] & mine or f in g[1]]:
            groups.remove(g)
            mine, findings = mine | g[0], [*g[1], *(x for x in findings if x not in g[1])]
        groups.append((mine, findings))
    return {n: fs for members, fs in groups for n in members}


def serves(family: list[dict]) -> tuple[list[str], list[dict], list[str]]:
    """(the family's questions, its use cases with both parts filled in, what is written as a use case and isn't one)."""
    questions: dict[str, str] = {}
    cases, loose = [], []
    for f in family:
        s = f["serves"] if isinstance(f.get("serves"), dict) else {}
        asked = s.get("questions") or []
        for q in [asked] if isinstance(asked, str) else asked:
            if _text(q):
                questions.setdefault(_text(q).casefold(), _text(q))
        case = s.get("use_case")
        if isinstance(case, dict) and _text(case.get("who")) and _text(case.get("decides")):
            cases += [case] if case not in cases else []
        elif isinstance(case, dict) and any(_text(v) for v in case.values()):
            loose.append("; ".join(f"{k}: {_text(v)}" for k, v in case.items() if _text(v)))
        elif not isinstance(case, dict) and _text(case):
            loose.append(_text(case))
    return list(questions.values()), cases, list(dict.fromkeys(loose))


def term_problems(f: dict) -> list[str]:
    terms = f.get("terms") or []
    if not isinstance(terms, list) or any(not isinstance(t, dict) for t in terms):
        return [f"{f.get('id')}: terms is a list of {{\"term\", \"asked\", \"answer\"}}"]
    return [f"{f.get('id')}: the term '{_text(t.get('term')) or '?'}' has no {' and no '.join(gaps)}: ask the user, and keep both as they were said"
            for t in terms if (gaps := [k for k in ("term", "asked", "answer") if not _text(t.get(k))])]


def for_the_user(name: str, f: dict, a: dict, args: dict, family: list[dict], tokens: int) -> list[str]:
    """What the user reads before deciding on one metric. The script can't tell a good question or answer from a poor one."""
    questions, cases, loose = serves(family)
    own = {q.casefold() for q in serves([f])[0]}
    terms = [t for x in family for t in x.get("terms") or [] if isinstance(t, dict)]
    observed = _text((f.get("evidence") or {}).get("observed"))
    lines = [f"{name}: {_text(args.get('description'))}", f"  Calculated as: {a['kind'].replace('_', ' ')}, " + ", ".join(
        f"{k.replace('_', ' ')} {v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}" for k, v in args.items() if k not in _WORDING and v)]
    lines += [f"  Read from the data: {observed}"] if observed else []
    lines += [f"  Question: {q}" + ("" if q.casefold() in own else " (of a metric in the same family)") for q in questions]
    lines += [f"  Used by: {_text(c['who'])}. Decides with it: {_text(c['decides'])}" for c in cases]
    lines += [f"  Use case as written: {x} (not said: who uses it and what they decide with it)" for x in loose]
    lines += [f"  Asked about '{_text(t.get('term'))}': {_text(t.get('asked'))} You said: {_text(t.get('answer'))}" for t in terms]
    lines += [] if terms else ["  Unclear terms: you were asked about none."]
    return [*lines, f"  Adds about {tokens} tokens to the description every session reads."]


def check_metrics(doc: dict, scope: dict) -> dict[str, Any]:
    problems: list[str] = [p for f in doc.get("findings") or [] if f.get("status") != "declined" for p in term_problems(f)]
    have = {str(m["name"]).casefold(): m for m in scope.get("metrics") or []}
    formulas = {_formula(m["formula"]): m["name"] for m in scope.get("metrics") or [] if m.get("formula")}
    names: dict[str, str] = {}
    meanings: dict[str, str] = {}
    rows = []
    whole, family_of = model_size(scope), families(doc)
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
        family = family_of.get(_text(name).casefold()) or [f]
        questions, cases, loose = serves(family)
        if len(questions) < QUESTIONS and not cases:
            problems.append(f"{fid}: '{name}'{' and its family serve' if len(family) > 1 else ' serves'} {len(questions)} question(s); it needs "
                            f"{QUESTIONS}, or a use case that says who uses it and what they decide with it"
                            + (f" ('{loose[0]}' doesn't)" if loose else "") + ". Ask the user")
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
        tokens = -(-added // am.CHARS_PER_TOKEN)
        rows.append({"finding": fid, "metric": name, "characters": added, "est_tokens": tokens, **({"also_creates": parts} if parts else {}),
                     "for_the_user": for_the_user(name, f, a, args, family, tokens)})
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
    sub = ap.add_subparsers(dest="what", required=True)
    sp = sub.add_parser("folder", help="make a folder for this batch that no earlier one uses")
    sp.add_argument("--job", required=True, choices=JOBS)
    sp.add_argument("--project", required=True)
    sp.add_argument("--model", required=True)
    for what, text in (("metrics", "new metrics: does each earn its place?"), ("texts", "names and descriptions, and nothing else")):
        sp = sub.add_parser(what, help=text)
        sp.add_argument("--findings", required=True)
        sp.add_argument("--scope", required=True, help="the model as it is now (assess_model.py scope)")
    args = ap.parse_args(argv)
    if args.what == "folder":
        folder = new_folder(ROOT, args.project, args.model, args.job)
        first = f"{am._slug(args.model).replace('_', '-')}-{args.job}"
        print(json.dumps({"ok": True, "folder": folder, **({} if os.path.basename(folder) == first else {
            "note": f"{first} holds an earlier batch: tell the user this one is separate"})}, indent=2, ensure_ascii=False))
        return 0
    doc, scope = am._load_json(args.findings), am._load_json(args.scope)
    out = (check_metrics if args.what == "metrics" else check_texts)(doc, scope)
    out["problems"] = am.check_findings(doc)["problems"] + out["problems"]
    if not any(True for _ in actions(doc)):
        out["problems"].append("there is nothing in it: no finding has an action")
    print(json.dumps({"ok": not out["problems"], **out}, indent=2, ensure_ascii=False))
    return 1 if out["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
