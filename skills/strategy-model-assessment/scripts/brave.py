#!/usr/bin/env python3
"""Brave mode, so far only its check: which of an assessment's new metrics could be added without asking about each. Offline, changes nothing.

  brave.py check --dir <assessment folder> --model-export export.json [--proofs proofs.json] [--out brave_check.json]

It reads findings.json and question_bank.json in the folder (--findings and --bank name other files). Without an export, --scope
scope.json gives the model's names. Neither certification nor dependents are looked up here.

A metric is taken when nothing about it is open (declined, sent back, waiting for an answer), it is new, everything it reads is
there, and it has a proof. A question that is merely linked to a finding is none: the metric has to name the ONE question that
measures exactly the same thing, in its action:
  "proof": {"question": "Q012", "measure": "rate"}        measure: the column of its SQL, when it has several
or in a --proofs file: {"<metric>": {"question": ...}}, for findings that must stay as they are. The proof is then
  (a) an expected answer that was in the bank before the metric was proposed and doesn't repeat the question's own SQL, or
  (b) agreement with the question's best answer, as SQL that doesn't read the metric. That shows agreement, not that it is right.
Both need the total and one grouping. The missing one is derived from the best answer, when that is a single SELECT. No proof means
skipped, never wrong.

It takes no more than ten metrics, and counts the decisions and prompts the normal route needs for the same ones.

Exit code: 0 there is something to add; 1 nothing; 2 refused.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import copy
import io
import os
import re
import sys
import tempfile
from typing import Any, Iterable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import apply_core as core  # noqa: E402
import assess_model as am  # noqa: E402
import batch_check  # noqa: E402
import decisions  # noqa: E402
import object_ids  # noqa: E402
import plain_output  # noqa: E402

KINDS = tuple(k for k in batch_check.METRIC_KINDS if k != "add_column_fact_metric")
IN_THE_MODEL = "already in the model"
SAME_MODEL = "same_model_sql"            # an expected value that is SQL over the same model: the best answer again
_AGGREGATE = re.compile(r"\b(sum|count|avg|min|max)\s*\(", re.I)


class Refused(Exception):
    pass


# ── a question's best answer, taken apart: only a single SELECT ───────────────────────────────

def _masked(sql: str) -> str:
    """The SQL in lower case with every quoted name and text blanked out: what is left holds only its structure."""
    return re.sub(r"'(?:[^']|'')*'|\"[^\"]*\"", lambda m: m.group(0)[0] + "_" * (len(m.group(0)) - 2) + m.group(0)[-1], sql).lower()


def _top_level(mask: str) -> str:
    """The masked SQL with everything inside parentheses blanked out."""
    out, depth = [], 0
    for c in mask:
        depth -= c == ")"
        out.append(" " if depth > 0 else c)
        depth += c == "("
    return "".join(out)


def _items(text: str) -> list[str]:
    flat = _top_level(_masked(text))
    cuts = [-1, *(i for i, c in enumerate(flat) if c == ","), len(flat)]
    return [text[a + 1:b].strip() for a, b in zip(cuts, cuts[1:])]


def take_apart(sql: str) -> dict[str, Any] | str:
    """{"items": [(expression, column)], "keys": [items it groups by], "from", "where"}, or why it can't be read safely."""
    sql = " ".join(sql.replace("{{MODEL}}", '"{{MODEL}}"').split()).rstrip("; ")
    mask = _masked(sql)
    if len(re.findall(r"\bselect\b", mask)) != 1:
        return "its best answer is nested SQL"
    odd = re.search(r"\b(with|join|union|having|over|filter|grouping|cube|rollup)\b|^select distinct\b", mask)
    if odd:
        return f"its best answer uses {odd.group(0).upper()}"
    flat = _top_level(mask)
    parts = re.match(r"select (?P<items>.+?) from (?P<source>.+?)(?: where (?P<where>.+?))?(?: group by (?P<keys>.+?))?"
                     r"(?: order by .+?)?(?: limit \d+)?$", flat)
    if not parts or "," in parts.group("source"):
        return "its best answer couldn't be read"
    def text(name: str) -> str:
        return sql[parts.start(name):parts.end(name)] if parts.group(name) else ""
    items = []
    for item in _items(text("items")):
        named = re.search(r" as (\S+|\"[^\"]*\")$", _top_level(_masked(item)))
        items.append((item[:named.start()], item[named.start(1):].strip('"')) if named else (item, item.strip('"')))
    keys = []
    for key in _items(text("keys")) if parts.group("keys") else []:
        hit = [int(key) - 1] if key.isdigit() else [i for i, (e, c) in enumerate(items) if key.strip('"').casefold() in (e.strip('"').casefold(), c.casefold())]
        if len(hit) != 1 or hit[0] >= len(items):
            return "its best answer groups by something it doesn't show"
        keys += hit
    return {"items": items, "keys": keys, "from": text("source"), "where": text("where")}


def put_together(parts: dict, measure: tuple[str, str], keys: Iterable[tuple[str, str]]) -> str:
    keys = list(keys)
    cols = [*(e if e.strip('"').casefold() == c.casefold() else f'{e} AS "{c}"' for e, c in keys), f'{measure[0]} AS "{measure[1]}"']
    sql = f"SELECT {', '.join(cols)} FROM {parts['from']}" + (f" WHERE {parts['where']}" if parts["where"] else "")  # nosec B608  # the bank's own SQL, for the read-only connector
    if keys:
        sql += " GROUP BY " + ", ".join(str(i) for i in range(1, len(keys) + 1))
    return sql.replace('"{{MODEL}}"', "{{MODEL}}")


def columns(sql: str) -> set[str]:
    return {c.casefold() for c in re.findall(r'"([^"]+)"', re.sub(r"'(?:[^']|'')*'", "''", sql))}


def values(sql: str) -> set[str]:
    """What the SQL compares its columns with: texts, dates, and numbers after a comparison or in a list."""
    numbers = re.sub(r"'(?:[^']|'')*'", "''", sql)
    return {v.replace("''", "'").casefold() for v in re.findall(r"'((?:[^']|'')*)'", sql)} | {
        n for part in re.findall(r"(?:[=<>]|\bbetween\b|\band\b)\s*(\d+(?:\.\d+)?)\b|\bin\s*\(([\d\s,.]+)\)", numbers, re.I)
        for n in re.findall(r"\d+(?:\.\d+)?", " ".join(part))}


# ── one metric and its question ───────────────────────────────────────────────────────────────

def own_values(args: dict) -> set[str]:
    """The values a metric's own conditions name."""
    conditions = [*(args.get("and") or []), *([r[0], *r[2:]] for r in args.get("ranges") or [])]
    return {str(v).casefold() for v in [*(args.get("elements") or []), *(v for c in conditions for v in c[1:])]}


def says(value: str, among: Iterable[str]) -> bool:
    """Is it one of them? A year is also said by a date in it."""
    return any(value == x or (re.fullmatch(r"\d{4}", value) and x.startswith(f"{value}-")) for x in among)


def early_answer(question: dict, finding: dict) -> list[dict]:
    """The expected rows that were there before the finding was made and weren't read from this model: proof (a)."""
    expected = question.get("expected") or {}
    made = int(finding.get("introduced_in_round") or 1)
    changed = [int(h.get("round") or made) for h in question.get("expected_history") or [] if isinstance(h, dict)]
    if expected.get("source") in (None, "none", SAME_MODEL) or not isinstance(expected.get("rows"), list) or \
            max([int(question.get("added_round") or 1), *changed]) >= made:
        return []
    return [r for r in expected["rows"] if isinstance(r, dict)]


def grouping_for(measure: str, bank: dict) -> str:
    """A column to split a total by: the one the bank's own best answers group these columns by most often."""
    reads, seen = columns(measure), collections.Counter()
    for q in bank.get("questions") or []:
        parts = take_apart(str((q.get("best_answer") or {}).get("sql") or ""))
        if isinstance(parts, dict) and len(parts["keys"]) == 1:
            key = parts["items"][parts["keys"][0]][0]
            if re.fullmatch(r'"[^"]+"', key) and key.strip('"').casefold() not in reads and \
                    any(reads <= columns(e) for i, (e, _) in enumerate(parts["items"]) if i not in parts["keys"]):
                seen[key] += 1
    return min(seen, key=lambda k: (-seen[k], k)) if seen else ""


def prove(name: str, args: dict, finding: dict, named: dict | None, bank: dict, new: set[str], own: set[str], reads: list[str]) -> dict[str, Any] | str:
    """The proof the metric will get once it is in the model, or why there is none. `new`: every metric of the batch, `own`: the values
    in its conditions, those of the metrics it is built on included; `reads`: the model's metrics whose own conditions it takes over."""
    if not named or not named.get("question"):
        return "no proof: it names no question that measures exactly the same thing"
    qid = str(named["question"])
    question = next((q for q in bank.get("questions") or [] if q.get("id") == qid), None)
    if question is None:
        return f"no proof: the bank has no question {qid}"
    sql = str((question.get("best_answer") or {}).get("sql") or "")
    if not sql:
        return f"no proof: {qid} has no best answer"
    if columns(sql) & new:
        return f"no proof: the best answer of {qid} reads {', '.join(sorted(columns(sql) & new))}, which this batch adds"
    parts = take_apart(sql)
    if isinstance(parts, str):
        return f"no proof: {qid} can't give both a total and a grouping, because {parts}"
    figures = [parts["items"][i] for i in range(len(parts["items"])) if i not in parts["keys"]]
    wanted = str(named.get("measure") or "").casefold()
    figures = [f for f in figures if f[1].casefold() == wanted] if wanted else figures
    if len(figures) != 1 or not _AGGREGATE.search(_masked(figures[0][0])):
        return f"no proof: which figure of {qid} it is isn't clear; name its column in `measure`"
    divides = "/" in _masked(figures[0][0]) or bool(re.search(r"\bavg\s*\(", _masked(figures[0][0])))
    if ("/" in str(args.get("formula") or "") or args.get("value_metric")) and not divides:
        return f"no proof: {qid} doesn't measure the same, the metric is a ratio and its SQL isn't"
    if divides and not args.get("formula") and not args.get("value_metric") and args.get("function") != "Avg":
        return f"no proof: {qid} doesn't measure the same, its SQL is a ratio and the metric isn't"
    said = values(f"{figures[0][0]} WHERE {parts['where']}")
    missing = sorted(v for v in own if not says(v, said))
    if missing:
        return f"no proof: {qid} doesn't measure the same, its SQL never says {', '.join(missing)}"
    extra = sorted(v for v in said if not any(says(o, [v]) for o in own))
    if extra and not reads:
        return f"no proof: {qid} counts only {', '.join(extra)}, and the metric has no such condition"
    keys = [parts["items"][i] for i in parts["keys"]]
    if not keys:
        by = grouping_for(figures[0][0], bank)
        if not by:
            return f"no proof: {qid} gives only a total, and no question shows what these columns can be grouped by"
        keys = [(by, by.strip('"'))]
    rows, label = early_answer(question, finding), {c.casefold() for _, c in keys}
    shapes = {"a grouping" if label & {k.casefold() for k in r} else "the total" for r in rows}
    column = name.casefold().replace('"', '""')
    reference = {"total": put_together(parts, figures[0], []), "grouped": put_together(parts, figures[0], keys)}
    mine = (f'SUM("{column}")', figures[0][1])
    plain = {"from": parts["from"], "where": ""}
    return {"question": qid, "asks": question.get("question"), "way": "a" if len(shapes) == 2 else "b",
            **({"expected_for": sorted(shapes)} if shapes else {}), "derived": "the total" if parts["keys"] else "the grouping",
            "grouped_by": [c for _, c in keys], "reference": reference,
            "metric": {"total": put_together(plain, mine, []), "grouped": put_together(plain, mine, keys)},
            **({"to_judge": {"values": extra, "metrics": reads}} if extra else {})}


# ── the batch ─────────────────────────────────────────────────────────────────────────────────

def model_names(export: dict | None, scope: dict | None) -> set[str]:
    if export is not None:
        model = object_ids.model_of(export)
        names = {str((o.get("information") or {}).get("name")).casefold() for k in ("metrics", "factMetrics") for o in model.get(k) or []}
        if not names or not (model.get("information") or {}).get("objectId"):
            raise Refused("the model export can't be read: it holds no model with metrics")
        return names
    return {str(m.get("name")).casefold() for m in (scope or {}).get("metrics") or []}


def open_question(f: dict, a: dict, have: set[str], batch: set[str], by_id: dict[str, dict]) -> str:
    """Why this metric can't be taken, whatever its proof; "" when nothing stands in the way."""
    args, status = a.get("args") or {}, f.get("status") or "proposed"
    name = str(args.get("name") or "")
    if status == "declined":
        return "you declined it"
    if status in decisions.DONE:
        return IN_THE_MODEL
    if status == "modified":
        return "you asked for a change to it, which has to be worked in first"
    if status not in ("proposed", "approved"):
        return f"its finding is '{status}'"
    if f.get("needs_answer") and status == "proposed":
        return "it waits for your answer"
    if a.get("kind") == "add_column_fact_metric":
        return "a metric on a column (a fact metric): not in this version, it needs a publish"
    if args.get("replace"):
        return "it rewrites a metric the model has"
    if name.casefold() in have:
        return "the model already has a metric with this name"
    if not str(args.get("description") or "").strip():
        return "it has no description"
    formula = str(args.get("formula") or "")
    read = [*(str(args[k]) for k in batch_check.BUILT_ON if args.get(k)), *(x.split(":", 1)[-1] for x in re.findall(r"\[([^\[\]]+)\]", formula))]
    gone = [x for x in read if x.strip().casefold() not in have | batch]
    if gone:
        return f"it reads {', '.join(gone)}, which the model doesn't have"
    for dep in f.get("depends_on") or []:
        d = by_id.get(dep) or {}
        kinds = {x.get("kind") for x in d.get("actions") or []}
        if d.get("status") not in decisions.DONE and (not kinds <= set(KINDS) or any((x.get("args") or {}).get("replace") for x in d.get("actions") or [])):
            return f"it waits for {dep}, which brave mode can't apply"
    return ""


def judge(doc: dict, bank: dict, have: set[str], proofs: dict[str, dict]) -> list[dict[str, Any]]:
    """Every new metric of the findings, in their order: {"metric", "finding", "state": add | later | skip, "why" or "proof"}."""
    found = doc.get("findings") or []
    by_id = {str(f.get("id")): f for f in found}
    every = [(f, a, a.get("args") or {}) for f in found for a in f.get("actions") or [] if a.get("kind") in batch_check.METRIC_KINDS]
    names = {str(args.get("name")).casefold(): str(args.get("name")) for _, _, args in every}
    args_of = {str(args.get("name")).casefold(): args for _, _, args in every}
    parents = {n: batch_check.built_on(args, names) for n, args in args_of.items()}
    proofs = {k.casefold(): v for k, v in proofs.items()}
    unknown = sorted(proofs.keys() - names.keys())
    if unknown:
        raise Refused(f"the proofs name metrics these findings don't add: {', '.join(unknown)}")

    def family(n: str, seen: frozenset = frozenset()) -> set[str]:
        return {n}.union(*(family(p, seen | {n}) for p in parents[n] - seen - {n}))
    rows = []
    for f, a, args in every:
        n = str(args.get("name")).casefold()
        members = family(n)
        taken = [x for m in members for x in [*(str(args_of[m][k]) for k in ("source_metric", "value_metric", "weight_metric") if args_of[m].get(k)),
                                              *(y.split(":", 1)[-1] for y in re.findall(r"\[([^\[\]]+)\]", str(args_of[m].get("formula") or "")))]]
        reads = sorted({x for x in taken if x.casefold() not in names})
        got: dict[str, Any] = {"metric": args.get("name"), "finding": f.get("id"), "makes": 1 + sum(bool(args.get(k)) for k in ("numerator_name", "denominator_name")),
                               "state": "skip", "why": open_question(f, a, have, set(names), by_id)}
        if not got["why"]:
            proof = prove(str(args.get("name")), args, f, a.get("proof") or proofs.get(n), bank, set(names), set().union(*(own_values(args_of[m]) for m in members)), reads)
            got.update({"why": proof} if isinstance(proof, str) else {"state": "add", "why": "", "proof": proof})
        rows.append(got)
    state = {str(r["metric"]).casefold(): r for r in rows}
    while True:       # what is built on a skipped one is skipped too
        late = [(r, p) for r in rows if r["state"] == "add" for p in sorted(parents[str(r["metric"]).casefold()]) if state[p]["state"] == "skip"]
        if not late:
            break
        for r, p in late:
            r.update({"state": "skip", "why": f"it is built on {names[p]}, which is skipped"})
            r.pop("proof", None)
    room, chosen = batch_check.BATCH, set()
    for r in rows:
        want = [x for x in family(str(r["metric"]).casefold()) if x not in chosen] if r["state"] == "add" else []
        cost = sum(state[x]["makes"] for x in want)
        if want and cost <= room:
            chosen, room = chosen | set(want), room - cost
    for n, r in state.items():
        if r["state"] == "add" and n not in chosen:
            r.update({"state": "later", "why": f"qualifies, but a batch holds {batch_check.BATCH} metrics"})
    return rows


# ── descriptions: is there anything to fill or add? ───────────────────────────────────────────

def _sentences(text: str) -> list[str]:
    return [s.strip(" .").casefold() for s in re.split(r"(?<=[.!?])\s+", " ".join(text.split())) if s.strip(" .")]


def texts(doc: dict, export: dict | None, scope: dict | None) -> dict[str, Any]:
    """What the proposed descriptions would do to those that are there, and how many are blank."""
    now: dict[tuple[bool, str], str] = {}
    if export is not None:
        model = object_ids.model_of(export)
        for kind in ("attributes", "factMetrics", "metrics"):
            for o in model.get(kind) or []:
                for x in [o, *(s for s in o.get("smartAttributes") or [] if not (s.get("information") or {}).get("hidden"))]:
                    info = x.get("information") or {}
                    own = str(info.get("description") or "").strip() or next((str(f["description"]) for f in x.get("forms") or [] if f.get("description")), "")
                    now[kind == "attributes", str(info.get("name")).casefold()] = own
    else:
        for kind in ("attributes", "metrics"):
            for o in (scope or {}).get(kind) or []:
                name, text = str(o.get("name")).casefold(), str(o.get("description") or "").strip()
                now[kind == "attributes", name] = text
                if kind == "attributes" and "__" in name:      # the connector lists an attribute once per form
                    now.setdefault((True, name.split("__")[0]), text)
    counts: collections.Counter = collections.Counter()
    listed: dict[str, list[str]] = {"fills": [], "adds": []}
    for f in doc.get("findings") or []:
        if f.get("status") in ("declined", *decisions.DONE):
            continue
        for a in f.get("actions") or []:
            for it in (a.get("args") or {}).get("items") or [] if a.get("kind") == "rename_describe" else []:
                new, name = str(it.get("description") or "").strip(), str(it.get("current_name") or "model")
                if not new:
                    continue
                attribute = it.get("object_type") == "attribute"
                old = next((now[attribute, n] for n in (name.casefold(), name.casefold().split("__")[0]) if (attribute, n) in now), None)
                if it.get("object_type") == "model" or old is None:
                    counts["unknown"] += 1
                    continue
                kind = "fills" if not old else "adds" if it.get("append") or set(_sentences(old)) < set(_sentences(new)) else \
                    "same" if _sentences(old) == _sentences(new) else "replaces"
                counts[kind] += 1
                if kind in listed:
                    listed[kind].append(name)
    return {"blank_in_the_model": sorted(n for (_, n), t in now.items() if not t), "objects": len(now),
            "read_from": "the export" if export is not None else "the connector: on a model enabled for AI a blank one shows a generated text",
            **{k: counts[k] for k in ("fills", "adds", "replaces", "same", "unknown")}, "named": listed}


# ── the normal route, for the same metrics ────────────────────────────────────────────────────

def normal_route(doc: dict, picked: set[str], scope: dict | None, export: dict | None) -> dict[str, Any]:
    """Decisions, prompts and commands the normal route asks of the user for these metrics: a plan with only them is made and
    walked through with every answer y. No command runs."""
    if not picked:
        return {"decisions": 0, "prompts": 0, "commands": 0, "questions": []}
    doc = copy.deepcopy(doc)
    kept = []
    for f in doc.get("findings") or []:
        f["actions"] = [a for a in f.get("actions") or [] if a.get("kind") in KINDS and str((a.get("args") or {}).get("name")).casefold() in picked]
        for a in f["actions"]:
            a.pop("proof", None)
        if f["actions"]:
            f.update({"status": "approved", "phase": f.get("phase") or 5, "depends_on": [d for d in f.get("depends_on") or []]})
            kept.append(f)
    ids = {f.get("id") for f in kept}
    for f in kept:
        f["depends_on"] = [d for d in f["depends_on"] if d in ids]
    doc["findings"] = kept
    model_id = str((object_ids.model_of(export).get("information") or {}).get("objectId") or "") if export else ""
    asked: list[str] = []
    phases = 0
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        plan = am.build_plan(doc, model_id=model_id or "0" * 32, scope=scope, export=export)
    if plan.get("problems"):
        return {"decisions": len(kept), "problems": plan["problems"]}

    def answer(q: core.Question) -> str:
        asked.append(q.text.split(" (id ")[0])
        return "y"
    with tempfile.TemporaryDirectory() as root:
        for ph in plan["phases"]:
            os.makedirs(core.bundle_of(plan, root), exist_ok=True)
            log = core.Log(core.bundle_of(plan, root), ph["phase"], lambda _: None)
            run = core.PhaseRun(plan, ph["phase"], root=root, ask=answer, log=log, run=lambda argv, where, show: (0, ""))
            try:
                run.run_all(str(doc.get("model") or ""))
            finally:
                log.close()
            phases += bool(run.steps)
    return {"decisions": len(kept), "prompts": len(asked), "commands": phases, "questions": asked}


# ── the report ────────────────────────────────────────────────────────────────────────────────

def _n(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def report(out: dict[str, Any]) -> str:
    there = [r for r in out["metrics"] if r["why"] == IN_THE_MODEL]
    rows = [r for r in out["metrics"] if r["why"] != IN_THE_MODEL]
    by = {s: [r for r in rows if r["state"] == s] for s in ("add", "later", "skip")}
    lines = [f"{out['model']}: {_n(out['findings'], 'finding')}, {_n(out['questions'], 'question')}, {_n(len(rows), 'metric')} to look at"
             + (f" ({len(there)} more already in the model)" if there else ""), "",
             f"WOULD BE ADDED: {len(by['add'])}"]
    for r in by["add"]:
        p = r["proof"]
        lines += [f"  {r['metric']} ({r['finding']})", f"      proof {p['way']}, {p['question']}: {p['asks']}",
                  f"      compared as a total and by {', '.join(p['grouped_by'])}; {p['derived']} is derived from the question's SQL"]
        if p.get("to_judge"):
            lines.append(f"      for you to judge: the question also says {', '.join(p['to_judge']['values'])}; is that what "
                         f"{', '.join(p['to_judge']['metrics'])} already mean{'s' if len(p['to_judge']['metrics']) == 1 else ''}?")
    if by["later"]:
        lines += ["", f"QUALIFY TOO, FOR A NEXT BATCH: {len(by['later'])}", *(f"  {r['metric']} ({r['finding']})" for r in by["later"])]
    lines += ["", f"SKIPPED: {len(by['skip'])}"]
    for why in dict.fromkeys(r["why"] for r in by["skip"]):
        same = [f"{r['metric']} ({r['finding']})" for r in by["skip"] if r["why"] == why]
        lines += [f"  {why}:" if len(same) > 1 else f"  {same[0]}: {why}", *(f"      {x}" for x in same if len(same) > 1)]
    if any(r["proof"]["way"] == "b" for r in by["add"]):
        lines += ["", "Proof b is agreement with other SQL over the same model. It shows that the two agree, not that the number is right."]
    t = out["descriptions"]
    lines += ["", f"DESCRIPTIONS: {t['fills']} would fill a blank one, {t['adds']} would add a sentence, {t['replaces']} would replace a text"
              + (f", {t['unknown']} couldn't be compared" if t["unknown"] else "") + f". Blank in the model: {len(t['blank_in_the_model'])} of {t['objects']}"
              + (f" (read from {t['read_from']})" if "connector" in t["read_from"] else "") + "."]
    way = out["normal_route"]
    if way.get("problems"):
        lines += ["", f"NORMAL ROUTE for the same metrics: {_n(way['decisions'], 'decision')}; the plan has a problem: {way['problems'][0]}"]
    elif by["add"]:
        lines += ["", f"NORMAL ROUTE for the same metrics: {_n(way['decisions'], 'decision')} (one a finding), {_n(way['prompts'], 'prompt')} in the terminal, "
                  f"{_n(way['commands'], 'command')}. Brave mode: no decisions, 1 prompt, 1 command."]
    return "\n".join([*lines, "", "Not looked up here: whether the model is certified, and what uses it. Nothing was changed."])


def no_bank(path: str, model: str, model_id: str) -> str:
    mid = model_id or "<model id>"
    build = am.BUILD_SCRIPT
    return (f"There is no question bank at {path}. An AI session makes one: ask it to \"make a small question bank for {model or 'the model'}, before any "
            f"metric is proposed\" (references/assess.md).\nIt reads the model through the connector, which only lists certified models. If this one isn't "
            f"certified, run these yourself first; the first one only when it was never published:\n"
            f"  python {build} publish --model-id {mid}\n  python {build} certify --object-id {mid}")


def _doc(path: str, what: str) -> dict:
    try:
        doc = am._load_json(path)
    except (OSError, ValueError) as e:
        raise Refused(f"{what} {path} can't be read: {e}") from None
    if not isinstance(doc, dict):
        raise Refused(f"{path} isn't {what}")
    return doc


def check(args: argparse.Namespace) -> int:
    def path(name: str) -> str:
        return os.path.join(args.dir, name)
    export = _doc(args.model_export, "the model export") if args.model_export else None
    scope = _doc(args.scope or path("scope.json"), "the scope") if args.scope or os.path.isfile(path("scope.json")) else None
    if export is None and scope is None:
        raise Refused("give the model as it is now: --model-export export.json (or --scope scope.json)")
    have = model_names(export, scope)
    doc = _doc(args.findings or path("findings.json"), "the findings")
    model = str(doc.get("model") or (scope or {}).get("model") or "")
    info = object_ids.model_of(export).get("information") or {}
    bank_path = args.bank or path("question_bank.json")
    if not os.path.isfile(bank_path):
        raise Refused(no_bank(bank_path, model, str(info.get("objectId") or "")))
    bank = _doc(bank_path, "the question bank")
    rows = judge(doc, bank, have, _doc(args.proofs, "the proofs") if args.proofs else {})
    picked = {str(r["metric"]).casefold() for r in rows if r["state"] == "add"}
    out = {"model": model or info.get("name"), "findings": len(doc.get("findings") or []), "questions": len(bank.get("questions") or []), "metrics": rows,
           "descriptions": texts(doc, export, scope), "normal_route": normal_route(doc, picked, scope, export)}
    if args.out:
        am._write_json(args.out, out)
    print(report(out))
    return 0 if picked else 1


def main(argv: list[str] | None = None) -> int:
    plain_output.safe()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("check", help="what it would add, what it would skip and why; changes nothing")
    sp.add_argument("--dir", default=".", help="the assessment folder (default: this one)")
    sp.add_argument("--model-export", default="", help="the model as it is now (build_mosaic.py export-model)")
    sp.add_argument("--scope", default="", help="default: scope.json in the folder")
    sp.add_argument("--findings", default="", help="default: findings.json in the folder")
    sp.add_argument("--bank", default="", help="default: question_bank.json in the folder")
    sp.add_argument("--proofs", default="", help='{"<metric>": {"question": "Q012", "measure": "rate"}}, for findings that must stay as they are')
    sp.add_argument("--out", default="", help="also write everything, the SQL to compare included, as JSON")
    args = ap.parse_args(argv)
    try:
        return check(args)
    except Refused as e:
        print(e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
