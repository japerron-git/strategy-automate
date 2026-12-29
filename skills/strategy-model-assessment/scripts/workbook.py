#!/usr/bin/env python3
"""Build and read the "Suggested changes" Excel workbook for a Mosaic model assessment.

  workbook.py build   --dir <assessment folder> --out suggested_changes.xlsx [--round N] [--record-round [--note TEXT]]
  workbook.py read    --workbook suggested_changes.xlsx --dir <assessment folder> [--resolve F001=workbook|saved ...]
  workbook.py extract --workbook suggested_changes.xlsx --dir <folder to restore into>
  workbook.py blind-save --dir <assessment folder> --run <scored blind run.json> [--round N] [--variant ontology]

The assessment folder holds the JSON files written by assess_model.py (scope.json, relationships.json, lookups.json,
question_bank.json, graded.json, findings.json, change_plan.json) plus meta.json, history.json and blind_test.json.
Missing files are skipped.

build  — writes the workbook. Every JSON file is also stored, compressed, in a hidden sheet, so a later session can
         restore the whole assessment from the workbook alone (extract).
read   — copies the Decision / Your notes columns the user changed back into findings.json, the record of decisions:
         Approve → approved, Decline → declined, Modify → modified (notes required), blank → unchanged. A finding
         that was also decided elsewhere since the workbook was made (decisions.py), or whose proposal changed, is a
         conflict: both sides are shown and nothing is written until --resolve says which one counts.
extract— restores the JSON files from the hidden sheet.

Workbooks made by the mosaic-model-review plugin (0.1.84 and earlier) open the same way. The files name the model and
hold its data: keep them under ignore/, never in the repo.

Needs openpyxl (uv sync --extra workbook, or python3 -m pip install openpyxl).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import zlib
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "strategy-platform", "scripts"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import plain_output  # noqa: E402
import decisions  # noqa: E402
from assess_model import CATEGORY_PHASE, PHASED_KINDS, PHASES as PHASE_NAMES  # noqa: E402
from decisions import STATUS_TO_DECISION, load as _load, save as _save  # noqa: E402
from engine_version import described, engine_commit  # noqa: E402

try:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation
except ImportError:  # pragma: no cover - reported at run time
    openpyxl = None

STATE_FILES = ("meta.json", "scope.json", "relationships.json", "lookups.json", "question_bank.json",
               "graded.json", "findings.json", "change_plan.json", "history.json", "blind_test.json",
               "domain_notes.json", "roles.json", "probes.json", "join_paths.json", "references.json")
WORKBOOK_OMITS = ("repo_url",)   # meta.json keys never written into a workbook (an account name is in the URL)
CHANGE_COLUMNS = ["ID", "Phase", "Phase name", "Category", "Title", "Impact", "Effort", "Questions", "Observed",
                  "Expected", "Recommendation", "Proposed actions", "Risks", "Depends on", "Tests", "Republish",
                  "Status", "Decision", "Your notes", "Result", "Result details", "Applied phases",
                  "Answer before phase", "Decided"]
NEEDS_ANSWER_FILL = "FDBA74"
HEADER_FILL = "1F2937"
IMPACT_FILL = {"high": "FDE2E1", "medium": "FEF3C7", "low": "F3F4F6"}
STATE_SHEET = "_assessment_data"
CHUNK = 30000


def _need_openpyxl() -> None:
    if openpyxl is None:
        raise SystemExit("the workbook needs openpyxl: uv sync --extra workbook, or python3 -m pip install openpyxl")


SOURCE_OUTPUTS = ("lookups.json", "join_paths.json", "probes.json", "roles.json")


def incomplete_output(doc: Any) -> str | None:
    """Why an engine output can't be stored: it was written while replies were still missing."""
    if not isinstance(doc, dict):
        return None
    if doc.get("pending_queries"):
        return f"{doc['pending_queries']} queries have no reply yet"
    if doc.get("incomplete"):
        return str(doc["incomplete"])
    # join_paths.json of an older engine: a fact's total or a verdict still says "pending"
    facts = doc.get("facts")
    cells = [v for r in (doc.get("attributes") or {}).values() if isinstance(r, dict)
             for v in r.values() if isinstance(v, dict)] if isinstance(doc.get("attributes"), dict) else []
    if any(v.get("verdict") == "pending" for v in cells) or (
            isinstance(facts, dict) and any(v == "pending" for v in facts.values())):
        return "some tests are still pending"
    return None


def source_export(data: dict) -> tuple[str, str] | None:
    """The newest export an output names: join paths run every round, so theirs, else the lookups'."""
    for name in ("join_paths.json", "lookups.json"):
        e = ((data.get(name) or {}).get("sources") or {}).get("export") or {}
        if e.get("sha"):
            return name, e["sha"]
    return None


def sources_rows(data: dict) -> list[list[str]]:
    """Summary rows: which scope and export each output came from, and a warning when they differ."""
    seen: dict[str, dict] = {}
    for name in SOURCE_OUTPUTS:
        src = (data.get(name) or {}).get("sources")
        if src:
            seen[name] = src
    if not seen:
        return []
    text = "; ".join(f"{n}: " + ", ".join(f"{k} {v.get('file')} ({v.get('sha')})" for k, v in src.items())
                     for n, src in seen.items())
    rows = [["Made from", text]]
    for key in ("export", "scope"):
        shas = {(src.get(key) or {}).get("sha") for src in seen.values() if src.get(key)}
        if len(shas) > 1:
            rows.append([f"Warning: mixed {key}s", f"these outputs were made from different {key}s; re-run the "
                         f"older ones before deciding on their findings"])
    return rows


def answer_phases(f: dict) -> list[int]:
    """The phases whose script waits for this finding's answer (as assess_model.unanswered_by_phase): a
    proposed finding blocks the phases of its actions, else its own phase."""
    if (f.get("status") or "proposed") != "proposed":
        return []
    acts = {PHASED_KINDS.get(str(a.get("kind") or "")) or _phase(f) for a in f.get("actions") or []} - {None}
    return sorted(acts or ({_phase(f)} - {None}))


def _phase(f: dict) -> int | None:
    return f.get("phase") if f.get("phase") in PHASE_NAMES else CATEGORY_PHASE.get(str(f.get("category")))


def _cost_text(c: dict | None) -> str:
    """'3 q / ~1,240 tok': queries and estimated tokens of connector I/O."""
    if not c or not c.get("queries"):
        return ""
    return f"{c['queries']} q / ~{c.get('est_tokens') or 0:,} tok"


def _run_text(run: dict | None) -> str:
    """'full', or 'partial: 21 run, 264 carried from earlier rounds': what this round's verdicts rest on."""
    if not run:
        return ""
    if run.get("kind") != "partial":
        return "full"
    bits = [f"{run.get('questions_run', 0)} run"]
    if run.get("carried"):
        bits.append(f"{run['carried']} carried from earlier rounds (they say nothing about this round's model)")
    if run.get("not_run"):
        bits.append(f"{run['not_run']} not run")
    return "partial: " + ", ".join(bits)


def _coverage_rows(cov: dict) -> list[list[Any]]:
    """What the governed metrics give (questions they answer) and cost (the description every session reads)."""
    if not cov.get("answerable"):
        return []
    before = cov.get("before") or {}
    was = f" (was {before['governed_metric']} of {before.get('answerable')})" if before.get("governed_metric") is not None else ""
    rows: list[list[Any]] = [["Answered by governed metrics",
                              f"{cov.get('governed_metric', 0)} of {cov['answerable']} answerable questions{was}"]]
    now, then = cov.get("description_tokens"), before.get("description_tokens")
    if now and then:
        rows.append(["Model description size", f"~{now:,} tok (was ~{then:,})"])
    if cov.get("metrics"):
        unused = cov.get("unused") or []
        rows.append(["Metrics the questions read", f"{cov.get('read_by_questions', 0)} of {cov['metrics']}; "
                                                   f"{len(unused)} read by no question and no other metric"])
    return rows


def _best_text(g: dict) -> str:
    """How the question's best answer stands this round."""
    if g.get("best_answer"):
        return g["best_answer"]
    if not g.get("best_answer_version"):
        return ""
    bits = [f"v{g['best_answer_version']}"]
    if g.get("graded_against") == "best_answer":
        bits.append("graded against it")
    if g.get("best_vs_reference"):
        bits.append(f"vs reference: {g['best_vs_reference']}")
    if g.get("best_answer_error"):
        bits.append(f"ERROR: {str(g['best_answer_error'])[:60]}")
    for flag, label in (("moved", "MOVED"), ("overridden", "overridden"), ("suspicious", "SUSPICIOUS AGREEMENT")):
        if g.get(f"_{flag}"):
            bits.append(label)
    return "; ".join(bits)


def _blind_cost(blind: dict | None) -> int | None:
    """Estimated tokens the blind analyst's queries moved (it reports its own query and result sizes)."""
    answers = (blind or {}).get("answers") or []
    total = sum(int(a.get("est_tokens") or 0) for a in answers)
    return total or None


def _baseline_text(q: dict, g: dict) -> str:
    """'same since round 5', 'CHANGED (round 5)': an ungraded question's frozen, reviewed answer."""
    base = q.get("baseline") or {}
    if not base:
        return ""
    status = g.get("baseline")
    rnd = base.get("round")
    if status == "changed":
        return f"CHANGED (baseline round {rnd})"
    return f"same since round {rnd}" if status == "same" else f"frozen round {rnd}"


def _text(value) -> str:
    """A cell value: lists (manual steps written as a list) become one numbered paragraph."""
    if isinstance(value, (list, tuple)):
        return " ".join(f"{i}. {str(x).strip()}" for i, x in enumerate(value, 1) if str(x).strip())
    return "" if value is None else str(value)


def _actions_text(actions: list | None) -> str:
    if isinstance(actions, list) and not actions:
        return "No change: nothing is applied to the model."
    parts = []
    for a in actions or []:
        args = a.get("args") or {}
        if a.get("kind") == "manual":
            parts.append(f"Manual: {_text(a.get('steps') or args.get('steps'))}")
        else:
            label = _action_label(str(a.get("kind") or ""), args)
            parts.append((f"{a.get('kind')}:{label}" if label.startswith("\n") else f"{a.get('kind')}: {label}").strip())
    return "\n".join(parts)


def _action_label(kind: str, args: dict) -> str:
    """What the action does, in a line a reviewer can approve: the relationship, the column and its new type,
    the intervals, or the action's main arguments."""
    if kind == "wire_relationships":
        return "; ".join(
            f"{r.get('parent_attribute')} -> {r.get('child_attribute')} ("
            + (f"changed from {str(r['retype_from']).replace('_', ' ')} to " if r.get("retype_from") else "")
            + f"{str(r.get('type') or 'one_to_many').replace('_', ' ')})"
            + (f" through {r['relationship_table']}" if r.get("relationship_table") else "")
            for r in args.get("relationships") or [])
    if kind == "change_column_type":
        where = ".".join(str(x) for x in (args.get("table"), args.get("column")) if x)
        return f"{where} -> {args.get('type')}" + (f" (from {args['date_format']})" if args.get("date_format") else "")
    if kind == "add_time_attributes":
        return f"{args.get('attribute')}: {', '.join(str(i) for i in args.get('intervals') or [])}"
    if kind == "remove_relationships":
        return "remove " + "; ".join(f"{r.get('parent_attribute')} -> {r.get('child_attribute')}"
                                     for r in args.get("relationships") or [])
    if kind == "merge_attributes":
        return (f"'{args.get('remove')}' into '{args.get('into')}': its columns and relationships move, then "
                f"'{args.get('remove')}' is deleted" + (" (accepting the losses the dry run lists)" if args.get("accept_loss") else ""))
    if kind == "write_ai_descriptions":
        names = args.get("objects") or []
        return ("the model's own descriptions replace the ones AI generated"
                + (f" for {', '.join(str(n) for n in names)}" if names else "") + "; a copy is kept to restore")
    if kind == "show_forms":
        return f"{args.get('attribute')}: show {', '.join(str(x) for x in args.get('forms') or [])}"
    if kind == "add_column_fact_metric":
        return (f"{args.get('name')}: {args.get('function')} of {args.get('column')}"
                + (f" (table {args['table']})" if args.get("table") else "") + " (runs in phase 3)")
    if kind == "patch_fact_metrics":
        lines = []
        for m in args.get("metrics") or []:
            changes = ", ".join(f"{k} {v}" for k, v in m.items() if k not in ("name", "object_id") and v not in (None, ""))
            lines.append(f"'{m.get('name')}': {changes or 'see spec'}")
        return "\n  " + "\n  ".join(lines) if lines else str(args.get("spec") or "")
    if kind == "rename_describe":
        lines = []
        for it in args.get("items") or []:
            cur = it.get("current_name")
            bits = [f"'{cur}' -> '{it['new_name']}'" if it.get("new_name") else f"'{cur}'"]
            if it.get("description") is not None:
                d = str(it["description"])
                bits.append(("adds to the description: " if it.get("append") else "description: ") + (d[:80].rstrip() + "…" if len(d) > 80 else d))
            bits += [_carrier_text(c) for c in (it["carrier"] if isinstance(it.get("carrier"), list) else [it.get("carrier")])
                     if isinstance(c, dict)]
            lines.append(", ".join(bits))
        return "\n  " + "\n  ".join(lines) if lines else ""
    label = args.get("name") or args.get("csv") or args.get("object_name") or args.get("object_id")
    ranges = [" ".join(str(x) for x in r) for r in args.get("ranges") or [] if isinstance(r, list)]
    if label and ranges:
        label = f"{label} (where {' and '.join(ranges)})"
    if label and args.get("replace") and kind in ("create_conditional_metric", "create_compound_metric"):
        return f"{label} (rewrites the existing metric in place, keeping its id)"
    if label:
        return str(label)
    scalars = [f"{k}={v}" for k, v in args.items() if isinstance(v, (str, int, float, bool)) and str(v)]
    items = [f"{k}: {len(v)} item(s)" for k, v in args.items() if isinstance(v, list)]
    return "; ".join(scalars[:4] + items[:2])[:300]


def _carrier_text(carrier: dict) -> str:
    """How a caveat reaches readers of get_semantics on a model whose descriptions the connector rewrites."""
    kind = carrier.get("kind")
    return ("caveat carried by the name" if kind == "name" else
            f"caveat carried by the metric '{carrier.get('metric')}'" if kind == "metric" else
            "caveat reaches SHOW COLUMNS only" if kind == "show_columns_only" else f"caveat carrier: {kind}")


def _style_header(ws, ncols: int) -> None:
    for c in range(1, ncols + 1):
        cell = ws.cell(row=1, column=c)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=HEADER_FILL)
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    ws.freeze_panes = "A2"


def _table(ws, header: list[str], rows: list[list[Any]], widths: dict[int, int] | None = None) -> None:
    ws.append(header)
    for r in rows:
        ws.append(["" if v is None else v for v in r])
    _style_header(ws, len(header))
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(header))}{len(rows) + 1}"
    for c in range(1, len(header) + 1):
        ws.column_dimensions[get_column_letter(c)].width = (widths or {}).get(c, 16)
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if cell.data_type == "f":   # "= 300 expected": text, and Excel would call the file damaged
                cell.data_type = "s"


def _made_with(row: dict) -> str:
    """'engine 016fca3', or 'plugin 0.1.84, engine 016fca3' for a round recorded by the plugin."""
    return ", ".join(x for x in (f"plugin {row['plugin_version']}" if row.get("plugin_version") else "",
                                 f"engine {str(row['engine_commit'])[:7]}" if row.get("engine_commit") else "") if x)


def _summary_rows(data: dict) -> list[list[Any]]:
    meta = data.get("meta.json") or {}
    scope = data.get("scope.json") or {}
    graded = data.get("graded.json") or {}
    findings = (data.get("findings.json") or {}).get("findings") or []
    mat = scope.get("maturity") or {}
    rows: list[list[Any]] = [
        ["Model", meta.get("model") or scope.get("model")],
        ["Project", meta.get("project") or scope.get("project")],
        ["Round", meta.get("round", 1)],
        ["Generated", time.strftime("%Y-%m-%d %H:%M")],
        ["Made with", "strategy-automate engine " + described(engine_commit())],
        ["Assessed with", _made_with({"engine_commit": meta.get("repo_commit")}) or "not recorded"],
        ["Assessment depth", {"quick": "quick (smaller question bank; a first look)",
                              "health": "health check (structure and data only; no questions asked)"}.get(str(meta.get("depth")), "full")],
    ]
    if meta.get("uncovered_use_cases"):
        rows.append(["Use cases not covered", "; ".join(str(u) for u in meta["uncovered_use_cases"])])
    rows += [
        ["", ""],
        ["Maturity estimate", mat.get("estimated_level")],
        ["Descriptions present", mat.get("described_share")],
        ["Derived metrics", mat.get("derived_metrics")],
        ["Dates stored as numbers", ", ".join(mat.get("dates_stored_as_numbers") or [])],
        ["Dates stored as text", ", ".join(mat.get("dates_stored_as_text") or [])],
        ["Summed rates / scores / ages", ", ".join(mat.get("summed_rates_scores_or_ages") or [])],
        ["Latest-period flag", mat.get("latest_period_flag")],
        ["", ""],
    ]
    summ = graded.get("summary") or {}
    rows.append(["Questions graded", summ.get("total")])
    for verdict, n in sorted((summ.get("by_verdict") or {}).items()):
        rows.append([f"  {verdict}", n])
    for status, n in sorted((summ.get("baseline") or {}).items()):
        rows.append([f"  baseline {status}", n])
    if (summ.get("run") or {}).get("kind") == "partial":
        rows.append(["Questions run this round", _run_text(summ["run"])])
    rows += _coverage_rows(summ.get("coverage") or {})
    cost = summ.get("cost") or {}
    if cost:
        rows.append(["Cost this round (connector I/O, est. tokens)", ""])
        rows.append(["  answers", _cost_text(cost.get("answers"))])
        rows.append(["  best answers", _cost_text(cost.get("best_answers"))])
        md = cost.get("model_description") or {}
        if md:
            rows.append(["  model description", f"~{md.get('est_tokens', 0):,} tok ({md.get('chars', 0):,} characters), "
                                                 f"read by every analyst session before its first query"])
    for level, counts in sorted((summ.get("by_level") or {}).items()):
        rows.append([f"  Level {level}", ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))])
    ans = (data.get("graded.json") or {}).get("answerability") or {}
    if ans:
        rows.append(["Answerability this round",
                     f"{len(ans.get('newly_runnable') or [])} newly answerable, {len(ans.get('simpler_path') or [])} "
                     f"on a simpler path; governed metrics answer {ans.get('governed_now')} "
                     + (f"(was {ans['governed_before']})" if ans.get("governed_before") is not None
                        else "(not counted the same way in the round before)")])
    probes = data.get("probes.json") or {}
    if probes:
        objs = [o for o in (probes.get("attributes") or []) + (probes.get("metrics") or []) if o.get("issues")]
        rows.append(["Probe warnings", f"{len(probes.get('warnings') or [])} warnings on {len(objs)} objects "
                                       f"({len(probes.get('attributes') or [])} attributes and "
                                       f"{len(probes.get('metrics') or [])} metrics probed; see Findings)"])
    blind_doc = data.get("blind_test.json") or {}
    runs = list(blind_doc.get("previous_runs") or []) + ([blind_doc] if blind_doc.get("answers") else [])
    if runs:
        rows.append(["", ""])
        rows.append(["Blind tests", len(runs)])
        for r in runs:
            s = r.get("summary") or _blind_summary(r.get("answers") or [])
            rows.append([f"  round {r.get('round', '?')} ({r.get('date', '')})",
                         "; ".join(x for x in (", ".join(f"{k} {v}" for k, v in sorted((s.get("by_verdict") or {}).items())),
                                               ", ".join(f"{k} {v}" for k, v in sorted((s.get("by_discoverability") or {}).items())))
                                   if x)])
            if isinstance(r.get("isolation"), dict):
                rows.append(["    kept blind", _isolation_text(r["isolation"])])
        for r in blind_doc.get("variants") or []:
            s = r.get("summary") or _blind_summary(r.get("answers") or [])
            rows.append([f"  round {r.get('round', '?')}, with {r.get('variant')} ({r.get('date', '')})",
                         ", ".join(f"{k} {v}" for k, v in sorted((s.get("by_verdict") or {}).items()))])
    rows.append(["", ""])
    rows.append(["Findings", len(findings)])
    for impact in ("high", "medium", "low"):
        rows.append([f"  {impact} impact", sum(1 for f in findings if f.get("impact") == impact)])
    for status in ("proposed", "approved", "modified", "declined", "applied", "verified", "failed"):
        n = sum(1 for f in findings if f.get("status") == status)
        if n:
            rows.append([f"  {status}", n])
    rows += sources_rows(data)
    urgent = [f.get("id") for f in findings if f.get("needs_answer") and f.get("status") == "proposed"]
    if urgent:
        rows.append(["Raised by a check, need your answer", f"{len(urgent)}: {', '.join(urgent[:12])}"
                     + (" …" if len(urgent) > 12 else "")])
    rows += [["", ""], ["How to review",
             ("On 'Suggested changes', set Decision on each row (Approve, Decline or Modify). For Modify, say what "
              "to change in 'Your notes'. A phase's apply script is made only when every finding listed for it in "
              "'Answer before phase' has a decision. Save the file, then have the decisions read back: "
              "workbook.py read, or ask your AI tool to read the decisions from this workbook.")]]
    return rows


def build(folder: str, out: str, round_no: int | None = None, record_round: bool = False,
          note: str = "") -> dict[str, Any]:
    _need_openpyxl()
    data = {name: _load(folder, name) for name in STATE_FILES}
    csvs = {}
    csv_dir = os.path.join(folder, "lookups")
    if os.path.isdir(csv_dir):
        for fn in sorted(os.listdir(csv_dir)):
            if fn.endswith(".csv"):
                with open(os.path.join(csv_dir, fn), encoding="utf-8", newline="") as f:
                    csvs[f"lookups/{fn}"] = f.read()
    left_out = {name: why for name, why in ((n, incomplete_output(data.get(n))) for n in SOURCE_OUTPUTS) if why}
    for name in left_out:   # a run stopped half-way: stored, the next round would carry forward what nobody asked
        data[name] = None
    meta = data.get("meta.json") or {}
    if round_no is not None:
        meta["round"] = round_no
        data["meta.json"] = meta
        _save(folder, "meta.json", meta)
    findings = (data.get("findings.json") or {}).get("findings") or []
    if record_round:
        history = data.get("history.json") or {"rounds": []}
        summ = (data.get("graded.json") or {}).get("summary") or {}
        cost = summ.get("cost") or {}
        blind_cost = _blind_cost(data.get("blind_test.json"))
        row = {
            "cost": {"answers": (cost.get("answers") or {}).get("est_tokens"),
                     "answer_queries": (cost.get("answers") or {}).get("queries"),
                     "best_answers": (cost.get("best_answers") or {}).get("est_tokens"),
                     "model_description": (cost.get("model_description") or {}).get("est_tokens"),
                     "blind_test": blind_cost},
            "round": meta.get("round", len(history["rounds"]) + 1), "date": time.strftime("%Y-%m-%d %H:%M"),
            "maturity": ((data.get("scope.json") or {}).get("maturity") or {}).get("estimated_level"),
            "verdicts": summ.get("by_verdict") or {}, "scope": _run_text(summ.get("run")) or None,
            "findings": {s: sum(1 for f in findings if f.get("status") == s)
                         for s in sorted({f.get("status") for f in findings})},
            "regressions": (data.get("graded.json") or {}).get("regressions") or [],
            "newly_answerable": len(((data.get("graded.json") or {}).get("answerability") or {}).get("newly_runnable") or []),
            "governed": ((data.get("graded.json") or {}).get("answerability") or {}).get("governed_now"),
            "probe_warnings": len((data.get("probes.json") or {}).get("warnings") or []) if data.get("probes.json") else None,
            "engine_commit": meta.get("repo_commit") or engine_commit(),
            **({"note": note} if note else {})}
        # one row per round and note: building the same round again (a rerun after a fix) replaces its row; a
        # different note (a questions-only extension of the round) adds one
        same = [i for i, h in enumerate(history["rounds"])
                if h.get("round") == row["round"] and (h.get("note") or "") == (note or "")]
        if same:
            history["rounds"][same[-1]] = row
        else:
            history["rounds"].append(row)
        data["history.json"] = history
        _save(folder, "history.json", history)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Summary"
    for r in _summary_rows(data):
        ws.append(r)
    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 100
    for row in ws.iter_rows():
        row[0].font = Font(bold=bool(row[0].value) and not str(row[0].value).startswith("  "))
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)

    # Suggested changes
    ws = wb.create_sheet("Suggested changes")
    rows = []
    # findings a check raised that need an answer come first, then by phase
    for f in sorted(findings, key=lambda x: (0 if x.get("needs_answer") and x.get("status") == "proposed" else 1,
                                             _phase(x) or 9, x.get("id", ""))):
        ev = f.get("evidence") or {}
        rows.append([f.get("id"), _phase(f), PHASE_NAMES.get(_phase(f) or 0, ""), f.get("category"), f.get("title"),
                     f.get("impact"), f.get("effort"), ", ".join(ev.get("questions") or []), ev.get("observed"),
                     ev.get("expected"), f.get("recommendation"), _actions_text(f.get("actions")),
                     "\n".join(f.get("risks") or []), ", ".join(f.get("depends_on") or []),
                     ", ".join(f.get("tests") or []), "yes" if f.get("republish") else "",
                     f.get("status"), STATUS_TO_DECISION.get(f.get("status") or "", ""),
                     f.get("decision_note") or "", f.get("result") or "",
                     "\n".join(x for x in (f"Reworked: {f['rework_note']}" if f.get("rework_note") else "",
                                           f.get("result_details") or "") if x),
                     ", ".join(str(p) for p in f.get("applied_phases") or []),
                     ", ".join(str(p) for p in answer_phases(f)), decisions.decided_text(f)])
    widths = {1: 7, 2: 7, 3: 18, 4: 14, 5: 40, 6: 9, 7: 9, 8: 12, 9: 30, 10: 30, 11: 50, 12: 45, 13: 30,
              14: 10, 15: 12, 16: 9, 17: 11, 18: 12, 19: 40, 20: 11, 21: 35, 22: 10, 23: 12, 24: 24}
    _table(ws, CHANGE_COLUMNS, rows, widths)
    dv = DataValidation(type="list", formula1='"Approve,Decline,Modify"', allow_blank=True,
                        prompt="Approve, Decline or Modify (explain in Your notes)", promptTitle="Decision")
    ws.add_data_validation(dv)
    dec_col = get_column_letter(CHANGE_COLUMNS.index("Decision") + 1)
    if rows:
        dv.add(f"{dec_col}2:{dec_col}{len(rows) + 1}")
    impact_col = CHANGE_COLUMNS.index("Impact") + 1
    for r in range(2, len(rows) + 2):
        fill = IMPACT_FILL.get(str(ws.cell(row=r, column=impact_col).value))
        if fill:
            ws.cell(row=r, column=impact_col).fill = PatternFill("solid", fgColor=fill)
        urgent = ws.cell(row=r, column=CHANGE_COLUMNS.index("Answer before phase") + 1).value and \
            ws.cell(row=r, column=1).value in {f.get("id") for f in findings if f.get("needs_answer")}
        for name in ("Decision", "Your notes"):
            ws.cell(row=r, column=CHANGE_COLUMNS.index(name) + 1).fill = PatternFill(
                "solid", fgColor=NEEDS_ANSWER_FILL if urgent else "E0F2FE")

    # Questions
    ws = wb.create_sheet("Questions")
    bank = {q.get("id"): q for q in (data.get("question_bank.json") or {}).get("questions") or []}
    graded_doc = data.get("graded.json") or {}
    graded = {g.get("id"): g for g in graded_doc.get("questions") or []}
    for flag, key in (("moved", "best_answer_moved"), ("overridden", "best_answer_overridden"),
                      ("suspicious", "suspicious_agreement")):
        for qid in graded_doc.get(key) or []:
            graded.setdefault(qid, {})[f"_{flag}"] = True
    blind_doc = data.get("blind_test.json") or {}
    blind = {b.get("id"): b for b in blind_doc.get("answers") or []}
    prev_run = (blind_doc.get("previous_runs") or [{}])[-1]
    blind_before = {b.get("id"): f"{b.get('verdict')}, {b.get('discoverability')} (round {prev_run.get('round')})"
                    for b in prev_run.get("answers") or []}
    qrows = []
    for qid, q in bank.items():
        g, b = graded.get(qid, {}), blind.get(qid, {})
        path = q.get("expected_path") or ""
        if q.get("sql_history"):
            last = q["sql_history"][-1]
            path = f"{path} (was {last.get('expected_path')}, SQL v{len(q['sql_history']) + 1}: {last.get('reason_kind')})"
        qrows.append([qid, q.get("level"), q.get("area"), q.get("use_case"), q.get("question"), path,
                      g.get("verdict"), g.get("strength"),
                      _best_text(g) + ("; a definition nobody has confirmed yet: please confirm"
                                       if (q.get("best_answer") or {}).get("reason_kind") == "definition" else ""),
                      _baseline_text(q, g), g.get("path_needed"),
                      b.get("discoverability"), b.get("verdict"), blind_before.get(qid, ""), _cost_text(g.get("cost")),
                      _cost_text(g.get("best_cost")), _cost_text(b), g.get("seconds"), g.get("note") or g.get("notes")])
    _table(ws, ["ID", "Level", "Area", "Use case", "Question", "Expected path", "Verdict", "Expected-value strength",
                "Best answer", "Baseline", "Path needed", "Blind: discoverability", "Blind: verdict",
                "Blind: before", "Cost: answer", "Cost: best answer", "Cost: blind", "Seconds", "Notes"], qrows,
           {1: 7, 2: 6, 3: 14, 4: 9, 5: 60, 6: 16, 7: 10, 8: 14, 9: 28, 10: 16, 11: 14, 12: 16, 13: 12, 14: 26,
            15: 16, 16: 16, 17: 16, 18: 9, 19: 40})

    # Relationships
    ws = wb.create_sheet("Relationships")
    rel = data.get("relationships.json") or {}
    rrows = [[t.get("child"), t.get("parent"), t.get("kind"), t.get("verdict"), t.get("evidence"),
              t.get("child_values"), t.get("parent_values"), t.get("exceptions")]
             for t in rel.get("tests") or [] if t.get("verdict") not in ("no_dependency",)]
    _table(ws, ["Child", "Parent", "Test", "Result", "Evidence", "Child values", "Parent values", "Exceptions"], rrows,
           {1: 32, 2: 32, 3: 9, 4: 24, 5: 10})

    # Lookup tables
    ws = wb.create_sheet("Lookup tables")
    def _fmt(f):
        if not f:
            return ""
        sep = {"\t": "tab"}.get(f.get("separator"), repr(f.get("separator")))
        return (f"{sep}, " + (f"quote {f['quote']!r}" if f.get("quote") else "no quote") + ", "
                + ("header" if f.get("header", True) else "no header") + (" (assumed)" if f.get("assumed") else ""))

    def _check(c, csv_path=None):
        if not c:
            return "not checked: run check-lookup --record" if csv_path else ""
        return ("pass" if c.get("ok") else "fail: " + "; ".join(c.get("problems") or [])[:300]) + \
            (" (against the model)" if c.get("against_model") else "")

    lk_doc = data.get("lookups.json") or {}
    latest = source_export(data)
    lk_export = ((lk_doc.get("sources") or {}).get("export") or {}).get("sha")
    tables_now = {t.casefold() for t in ((data.get("join_paths.json") or {}).get("export") or {}).get("tables") or []}

    def _stale(x):
        """Why a lookup row may describe a model that has changed since, or ''."""
        t = str(x.get("table") or "")
        if x.get("kind") == "extend_lookup" and t and tables_now and t.casefold() not in tables_now:
            return f"out of date: '{t}' is no longer in the model"
        if lk_export and latest and lk_export != latest[1]:
            return f"out of date: made from another export than {latest[0]}"
        return ""
    lrows = []
    for x in lk_doc.get("lookups") or []:
        extend = x.get("kind") == "extend_lookup"
        keep = x.get("keep_columns") or []
        added = [c for c in x.get("columns") or [] if c not in keep and c != "source"] if extend else []
        lrows.append([x.get("attribute"), x.get("kind"),
                      {"extend_lookup": "extend", "time_attributes": "time attributes", "blank_key": "source fix",
                       "hidden_form": "make visible (key: the codes)" if x.get("key_form") else "make visible"}
                      .get(x.get("kind"), "new"),
                      (f"{x.get('table')} ({x.get('table_source')})" if extend else ""),
                      ", ".join(keep), ", ".join(added), x.get("reason"), x.get("csv"), x.get("rows"),
                      _fmt(x.get("load_format")) if x.get("csv") else "",
                      _stale(x) or _check(x.get("check"), x.get("csv")),
                      x.get("blank_key_fact_rows") or "",
                      "; ".join(t for t in (x.get("blank_key_warning"), x.get("blank_key_note"), x.get("note"),
                                            x.get("shared_table_note")) if t)
                      + ("; format problems: " + "; ".join(x["format_problems"][:5]) if x.get("format_problems") else "")])
    _table(ws, ["Attribute", "Kind", "Action", "Existing table", "Columns kept", "Columns added", "Why", "CSV file",
                "Rows", "Load format", "Check", "Fact rows with a blank key", "Note"], lrows,
           {1: 28, 3: 10, 4: 30, 5: 30, 6: 30, 7: 60, 8: 36, 10: 22, 11: 30, 12: 14, 13: 60})

    # Change plan
    ws = wb.create_sheet("Change plan")
    prows = []
    for ph in (data.get("change_plan.json") or {}).get("phases") or []:
        for b in ph.get("before") or []:
            prows.append([ph.get("phase"), ph.get("name"), "", "before", b, ""])
        for st in ph.get("steps") or []:
            prows.append([ph.get("phase"), ph.get("name"), st.get("finding"), st.get("kind"),
                          (st.get("dry_run") or {}).get("display") or _text(st.get("manual") or st.get("note")),
                          (st.get("apply") or {}).get("display") or ""])
        for a in ph.get("after") or []:
            prows.append([ph.get("phase"), ph.get("name"), "", "after", a.get("what"),
                          (a.get("command") or {}).get("display") or ""])
        if ph.get("unit_tests"):
            prows.append([ph.get("phase"), ph.get("name"), "", "unit tests", ", ".join(ph["unit_tests"]), ""])
    _table(ws, ["Phase", "Phase name", "Finding", "Step", "Dry run / instructions", "Apply"], prows,
           {1: 7, 2: 22, 3: 9, 4: 14, 5: 80, 6: 80})

    # History
    ws = wb.create_sheet("History")
    hrows = [[h.get("round"), h.get("date"), h.get("maturity"), json.dumps(h.get("verdicts")),
              json.dumps(h.get("findings")), ", ".join(h.get("regressions") or []),
              (h.get("cost") or {}).get("answer_queries"), (h.get("cost") or {}).get("answers"),
              (h.get("cost") or {}).get("best_answers"), (h.get("cost") or {}).get("blind_test"),
              (h.get("cost") or {}).get("model_description"), h.get("newly_answerable"), h.get("governed"),
              h.get("probe_warnings"), _made_with(h), h.get("scope") or "", h.get("note") or ""]
             for h in (data.get("history.json") or {}).get("rounds") or []]
    _table(ws, ["Round", "Date", "Maturity", "Verdicts", "Findings by status", "Regressions", "Answer queries",
                "Est. tokens: answers", "Est. tokens: best answers", "Est. tokens: blind test",
                "Est. tokens: model description", "Newly answerable", "Answered by governed metrics",
                "Probe warnings", "Made with", "Questions run", "Note"], hrows,
           {2: 18, 4: 40, 5: 50, 6: 30, 7: 12, 8: 16, 9: 18, 10: 18, 11: 20, 12: 12, 13: 14, 14: 12, 15: 28, 16: 30,
            17: 50})
    ws.cell(row=ws.max_row + 2, column=1).value = (
        "Est. tokens: connector I/O only (SQL sent plus results received, about 4 characters per token). "
        "The AI tool's own reasoning isn't visible here and is not included.")

    # Hidden state
    ws = wb.create_sheet(STATE_SHEET)
    ws.append(["file", "part", "data"])
    for name in STATE_FILES:
        obj = data.get(name)
        if obj is None:
            continue
        if name == "meta.json":   # a shared workbook carries no account names: the clone URL stays in the folder
            obj = {k: v for k, v in obj.items() if k not in WORKBOOK_OMITS}
        blob = base64.b64encode(zlib.compress(json.dumps(obj).encode("utf-8"), 9)).decode("ascii")
        for i in range(0, len(blob), CHUNK):
            ws.append([name, i // CHUNK, blob[i:i + CHUNK]])
    for name, text in csvs.items():
        blob = base64.b64encode(zlib.compress(text.encode("utf-8"), 9)).decode("ascii")
        for i in range(0, len(blob), CHUNK):
            ws.append([name, i // CHUNK, blob[i:i + CHUNK]])
    ws.sheet_state = "hidden"
    wb.active = 1
    wb.save(out)
    return {"out": out, "findings": len(findings), "questions": len(qrows),
            "stored_files": sorted(n for n in STATE_FILES if data.get(n) is not None) + sorted(csvs),
            **({"left_out": left_out, "warning": "an incomplete output is not stored or counted: finish its run, or "
                "restore the last complete file, and build again"} if left_out else {})}


def _stored(wb: Any) -> dict[str, str]:
    """The files of the hidden sheet: name -> text."""
    if STATE_SHEET not in wb.sheetnames:
        return {}
    parts: dict[str, dict[int, str]] = {}
    for name, part, blob in wb[STATE_SHEET].iter_rows(min_row=2, values_only=True):
        if name:
            parts.setdefault(str(name), {})[int(part)] = str(blob)
    return {name: zlib.decompress(base64.b64decode("".join(chunks[i] for i in sorted(chunks)))).decode("utf-8")
            for name, chunks in parts.items()}


def read_decisions(workbook: str, folder: str, resolve: dict[str, str] | None = None) -> dict[str, Any]:
    """The decisions the user made in the workbook, written into findings.json. Only a row that differs from what the
    workbook showed when it was made counts: an older workbook read again never undoes a later decision."""
    _need_openpyxl()
    wb = openpyxl.load_workbook(workbook, data_only=True)
    if "Suggested changes" not in wb.sheetnames:
        raise SystemExit("no 'Suggested changes' sheet in the workbook")
    ws = wb["Suggested changes"]
    header = [str(c.value or "").strip() for c in ws[1]]
    try:
        i_id, i_dec, i_note = header.index("ID"), header.index("Decision"), header.index("Your notes")
    except ValueError as e:
        raise SystemExit(f"missing column: {e}") from e
    doc = _load(folder, "findings.json")
    if doc is None:
        raise SystemExit("findings.json not found: run extract first")
    by_id = {f.get("id"): f for f in doc.get("findings") or []}
    shown_doc = json.loads(_stored(wb).get("findings.json") or "{}")
    shown = {f.get("id"): f for f in shown_doc.get("findings") or []}
    resolve = dict(resolve or {})
    changes, problems, modified, conflicts, kept = [], [], [], [], []
    for row in ws.iter_rows(min_row=2, values_only=True):
        fid = row[i_id]
        if not fid:
            continue
        f = by_id.get(fid)
        if f is None:
            problems.append(f"{fid}: not in findings.json")
            continue
        base = shown.get(fid)
        word = str(row[i_dec] or "").strip()
        note = str(row[i_note] or "").strip()
        if base is not None and word.lower() == STATUS_TO_DECISION.get(base.get("status") or "", "").lower() \
                and decisions.same_text(note, base.get("decision_note")):
            continue   # the row is as the workbook showed it: nothing was decided here
        if not word:   # a note without a decision, or a decision taken out
            if base is not None and STATUS_TO_DECISION.get(base.get("status") or ""):
                kept.append(f"{fid}: the decision was cleared in the workbook; it stays {f.get('status')}. To take it "
                            f"back: decisions.py decide --id {fid} --decision undecided")
            if note and not decisions.same_text(note, f.get("decision_note")):
                if base is not None and not decisions.same_text(f.get("decision_note"), base.get("decision_note")) \
                        and resolve.pop(fid, "") != "workbook":
                    conflicts.append({"id": fid, "title": f.get("title"), "why": "two different notes",
                                      "workbook": {"note": note}, "saved": {"note": f.get("decision_note") or ""}})
                    continue
                f["decision_note"] = note
            continue
        status = decisions.DECISIONS.get(word.lower())
        if status is None:
            problems.append(f"{fid}: unknown decision '{word}'")
            continue
        if status == "modified" and not note:
            problems.append(f"{fid}: Modify needs 'Your notes' saying what to change")
            continue
        clash = decisions.conflict(base, f, status, note or f.get("decision_note") or "") \
            if f.get("status") not in decisions.DONE else None
        if clash:
            side = resolve.pop(fid, "")
            if side == "saved":
                kept.append(f"{fid}: the saved decision stays ({f.get('status')})")
                continue
            if side != "workbook":
                conflicts.append(clash)
                continue
        before, old_note = f.get("status"), f.get("decision_note")
        if before == status and (not note or decisions.same_text(note, old_note)):
            if status == "modified":
                modified.append({"id": fid, "note": old_note, "title": f.get("title")})
            continue   # already recorded: keep its date
        why = decisions.apply_decision(f, word, note, via="workbook")
        if why:
            problems.append(why)
            continue
        changes.append({"id": fid, "from": before, "to": status, "note": note})
        if status == "modified":
            modified.append({"id": fid, "note": note, "title": f.get("title")})
    problems += [f"--resolve {fid}: no conflict on this finding" for fid in resolve]
    if conflicts:
        return {"ok": False, "conflicts": conflicts, "problems": problems,
                "note": "nothing was written. Show the user both sides of each conflict, then read again with --resolve "
                        "<id>=workbook or --resolve <id>=saved for each"}
    _save(folder, "findings.json", doc)
    return {"changes": changes, "modified_needing_rework": modified, "problems": problems, **({"kept": kept} if kept else {}),
            "unanswered_by_phase": decisions.waiting(doc["findings"]), "counts": decisions.counts(doc["findings"])}


BLIND_VERDICTS = ("correct", "partial", "wrong", "gave up")


def _blind_summary(answers: list[dict]) -> dict[str, Any]:
    out: dict[str, Any] = {"answers": len(answers), "by_verdict": {}, "by_discoverability": {},
                           "queries": sum(int(a.get("queries") or 0) for a in answers),
                           "est_tokens": sum(int(a.get("est_tokens") or 0) for a in answers)}
    for a in answers:
        for key, val in (("by_verdict", a.get("verdict")), ("by_discoverability", a.get("discoverability"))):
            if val:
                out[key][val] = out[key].get(val, 0) + 1
    return out


# How the analyst was kept to the connector, strongest first (references/blind-test.md)
BLIND_ISOLATION = {"separate_chat": "in a chat of its own that had only the connector",
                   "connector_only": "as an agent that was given only the connector's tools",
                   "asked_only": "as an agent that had other tools and was asked not to use them"}
_CONNECTOR_TOOLS = {"get_projects", "get_models", "get_mosaic_models", "get_semantics", "query"}
_ONTOLOGY_TOOLS = {"list_ontologies", "resolve_columns_using_ontology"}
_TOOL_LOADERS = {"toolsearch", "tool_search"}      # loads a tool's definition; reads nothing about the model


def blind_isolation(run: dict, variant: str = "") -> dict[str, Any]:
    """What shows that the analyst stayed blind: how it was started, and the tools it says it called. Calls outside the
    connector are named, never dropped; a run that lists none of its calls is 'not shown', not 'clean'."""
    how = str(run.get("isolation") or "")
    calls = run.get("tool_calls")
    names = [str((c.get("tool") or c.get("name") or "?") if isinstance(c, dict) else c) for c in calls] \
        if isinstance(calls, list) else []
    allowed = _CONNECTOR_TOOLS | _TOOL_LOADERS | (_ONTOLOGY_TOOLS if variant == "ontology" else set())
    outside: dict[str, int] = {}
    for n in names:
        if re.split(r"__|[./:]", n.strip())[-1].casefold() not in allowed:
            outside[n] = outside.get(n, 0) + 1
    warnings = []
    if how not in BLIND_ISOLATION:
        warnings.append(f"isolation is {how or 'not given'!r}: say how the analyst was started "
                        f"({', '.join(BLIND_ISOLATION)})")
    if not names:
        warnings.append("no tool_calls: nothing shows which tools the analyst used. Ask it for the list")
    if outside:
        warnings.append("the analyst used tools outside the connector: "
                        + ", ".join(f"{n} ({c}x)" for n, c in outside.items())
                        + ". Look at what they returned; if it told the analyst about the model, run the test again")
    return {"how": how if how in BLIND_ISOLATION else None, "calls": len(names), "outside": outside, "warnings": warnings}


def _isolation_text(iso: dict | None) -> str:
    if not iso:
        return ""
    calls = (f"used other tools: {', '.join(iso['outside'])}" if iso.get("outside") else
             f"{iso['calls']} tool calls, all on the connector" if iso.get("calls") else "tool calls not listed")
    return "; ".join(x for x in (BLIND_ISOLATION.get(str(iso.get("how"))) or "how it was started isn't recorded", calls) if x)


def _keep_blind_replies(folder: str, answers: list[dict], label: str) -> str | None:
    """Move each answer's `runs` (the SQL it sent and the replies it got, as the analyst returned them) into
    replies_blind_<label>/<question>.md, and count queries and characters from them instead of the analyst's estimate."""
    sub = f"replies_blind_{label}"
    kept = False
    for a in answers:
        runs = [r for r in a.pop("runs", None) or [] if isinstance(r, dict) and str(r.get("sql") or "").strip()]
        if not runs:
            continue
        os.makedirs(os.path.join(folder, sub), exist_ok=True)
        name = re.sub(r"[^\w.-]+", "_", str(a["id"])) + ".md"
        with open(os.path.join(folder, sub, name), "w", encoding="utf-8") as f:
            f.write(f"# {a['id']}: queries and replies as the blind analyst returned them\n")
            for i, r in enumerate(runs, 1):
                f.write(f"\n## Query {i}\n\n{str(r['sql']).strip()}\n\n{str(r.get('result') or '(no reply given)').strip()}\n")
        size = sum(len(str(r.get("result") or "")) for r in runs)
        a.update(queries=len(runs), result_chars=size, est_tokens=round((sum(len(str(r["sql"])) for r in runs) + size) / 4),
                 replies=f"{sub}/{name}")
        kept = True
    return sub if kept else None


def blind_save(folder: str, run_path: str, round_no: int | None = None, variant: str = "") -> dict[str, Any]:
    """Save a scored blind run as the current one in blind_test.json. An earlier run moves to `previous_runs`
    (never overwritten), and `changes` compares the two question by question, so a rerun after the
    description phase shows what the renames and descriptions fixed. A `variant` run (the analyst could also use the
    project's ontology) goes under `variants`, compared with the default run of the same questions, and never replaces it."""
    with open(run_path, encoding="utf-8") as f:
        run = json.load(f)
    answers = [a for a in run.get("answers") or [] if isinstance(a, dict) and a.get("id")]
    if not answers:
        raise SystemExit(f"{run_path}: no answers with ids")
    problems = [f"{a['id']}: verdict '{a.get('verdict')}' is not one of {', '.join(BLIND_VERDICTS)}"
                for a in answers if a.get("verdict") not in BLIND_VERDICTS]
    meta = _load(folder, "meta.json") or {}
    old = _load(folder, "blind_test.json") or {}
    date = str(run.get("date") or time.strftime("%Y-%m-%d"))
    number = round_no if round_no is not None else run.get("round", meta.get("round", 1))
    isolation = blind_isolation(run, variant)
    label = "_".join([f"round{number}", re.sub(r"[^\w-]+", "-", date), *([re.sub(r"[^\w-]+", "-", variant)] if variant else [])])
    replies = _keep_blind_replies(folder, answers, label)
    if variant:
        if not old.get("answers"):
            raise SystemExit("save the default run first: a variant is compared with it")
        base = {a.get("id"): a for a in old["answers"]}
        doc = {**{k: v for k, v in run.items() if k != "answers"}, "variant": variant, "round": number, "date": date,
               "answers": answers, "summary": _blind_summary(answers), "isolation": isolation,
               **({"replies": replies} if replies else {}),
               "against_default": [{"id": a["id"], "default": base[a["id"]].get("verdict"), variant: a.get("verdict")}
                                   for a in answers if a["id"] in base]}
        old.setdefault("variants", []).append(doc)
        _save(folder, "blind_test.json", old)
        return {"saved": "blind_test.json", "variant": variant, "round": number, "summary": doc["summary"],
                "against_default": doc["against_default"], "isolation": isolation, "problems": problems}
    history = list(old.get("previous_runs") or [])
    if old.get("answers"):
        history.append({k: v for k, v in old.items() if k not in ("previous_runs", "changes", "variants")})
    last = history[-1] if history else {}
    before = {a.get("id"): a for a in last.get("answers") or []}
    ids = [a["id"] for a in answers]
    changes = [{"id": a["id"], "before": (before.get(a["id"]) or {}).get("verdict"), "after": a.get("verdict"),
                "discoverability_before": (before.get(a["id"]) or {}).get("discoverability"),
                "discoverability_after": a.get("discoverability")} for a in answers if a["id"] in before]
    doc = {**{k: v for k, v in run.items() if k not in ("previous_runs", "changes")},
           "version": 1, "round": number, "date": date, "sample": ids, "answers": answers,
           "summary": _blind_summary(answers), "isolation": isolation, "previous_runs": history, **({"replies": replies} if replies else {}),
           **({"variants": old["variants"]} if old.get("variants") else {}),
           "changes": {"against_round": last.get("round"), "questions": changes,
                       "new": [i for i in ids if before and i not in before],
                       "dropped": [i for i in before if i not in ids]} if history else None}
    _save(folder, "blind_test.json", doc)
    return {"saved": "blind_test.json", "round": doc["round"], "summary": doc["summary"],
            "previous_runs": len(history), "changes": doc["changes"], "isolation": isolation, "problems": problems,
            "reuse_next_time": ids}


def extract(workbook: str, folder: str) -> dict[str, Any]:
    _need_openpyxl()
    wb = openpyxl.load_workbook(workbook, data_only=True)
    if STATE_SHEET not in wb.sheetnames:
        raise SystemExit("this workbook has no stored assessment data (built by an older version?)")
    os.makedirs(folder, exist_ok=True)
    restored = []
    for name, raw in _stored(wb).items():
        if name in STATE_FILES:
            obj = json.loads(raw)
            if name == "meta.json":   # keep the folder's own clone URL (never stored in the workbook)
                local = _load(folder, name) or {}
                obj = {**{k: v for k, v in local.items() if k in WORKBOOK_OMITS}, **obj}
            _save(folder, name, obj)
        elif name.startswith("lookups/") and name.endswith(".csv") and "/" not in name[8:] and ".." not in name:
            os.makedirs(os.path.join(folder, "lookups"), exist_ok=True)
            with open(os.path.join(folder, name), "w", encoding="utf-8", newline="") as f:
                f.write(raw)
        else:
            continue
        restored.append(name)
    return {"restored": sorted(restored), "folder": folder}


def main(argv: list[str] | None = None) -> int:
    plain_output.safe()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("build", help="write the workbook from the assessment folder")
    sp.add_argument("--dir", required=True)
    sp.add_argument("--out", required=True)
    sp.add_argument("--round", type=int)
    sp.add_argument("--record-round", action="store_true",
                    help="record this round in history.json (replaces the round's row with the same note)")
    sp.add_argument("--note", default="", help="note for the History row (e.g. a questions-only update)")
    sp = sub.add_parser("read", help="copy the decisions made in the workbook into findings.json")
    sp.add_argument("--workbook", required=True)
    sp.add_argument("--dir", required=True)
    sp.add_argument("--resolve", action="append", default=[], metavar="ID=workbook|saved",
                    help="for a finding decided in both places: which decision counts, as the user said")
    sp = sub.add_parser("extract", help="restore the assessment folder from a workbook")
    sp.add_argument("--workbook", required=True)
    sp.add_argument("--dir", required=True)
    sp = sub.add_parser("blind-save", help="save a scored blind run, keeping earlier runs")
    sp.add_argument("--dir", required=True)
    sp.add_argument("--run", required=True, help="JSON with the scored answers of this run")
    sp.add_argument("--round", type=int)
    sp.add_argument("--variant", default="", help="name of an extra run kept beside the default one, e.g. ontology")
    args = ap.parse_args(argv)
    if args.cmd == "build":
        out = build(args.dir, args.out, args.round, args.record_round, args.note)
    elif args.cmd == "read":
        sides = dict(x.partition("=")[::2] for x in args.resolve)
        if any(v not in ("workbook", "saved") for v in sides.values()):
            ap.error("--resolve takes <finding id>=workbook or <finding id>=saved")
        out = read_decisions(args.workbook, args.dir, sides)
    elif args.cmd == "blind-save":
        out = blind_save(args.dir, args.run, args.round, args.variant)
    else:
        out = extract(args.workbook, args.dir)
    print(json.dumps(out, indent=2))
    return 1 if out.get("problems") or out.get("conflicts") else 0


if __name__ == "__main__":
    sys.exit(main())
