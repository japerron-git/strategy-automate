#!/usr/bin/env python3
"""Record decisions on an assessment's findings. findings.json is the record; the workbook is another way to fill it in.

  decisions.py show   --dir <assessment folder>
  decisions.py decide --dir <assessment folder> --id F001 [--id F002 ...] --decision approve|decline|modify|undecided
                      [--note TEXT | --note-file FILE] [--role "data owner"]

show    lists the findings, their decisions, and which phases still wait for an answer.
decide  writes the decision with its date. Modify needs a note saying what to change. A finding whose change already
        reached the model (applied, verified) can't be decided again. undecided puts a finding back to proposed.

The decision and the note belong to the user: record what they said, in their words, and only after they said it.
--role is optional and stays as given: a role ("data owner", "finance lead"), never a person's name, because the
workbook carries it. It is never filled in for you.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from typing import Any, Iterable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import assess_model  # noqa: E402  (phases, and which findings block them)
import plain_output  # noqa: E402

DECISIONS = {"approve": "approved", "decline": "declined", "modify": "modified"}
STATUS_TO_DECISION = {"approved": "Approve", "declined": "Decline", "modified": "Modify"}
UNDECIDED = "undecided"
DONE = ("applied", "verified")   # the change is in the model: a new decision can't take it back
DECISION_KEYS = ("decided_on", "decided_in", "decided_by_role")
PROPOSAL_KEYS = ("title", "recommendation", "actions", "risks")   # what the user decides on


def load(folder: str, name: str) -> Any:
    path = os.path.join(folder, name)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save(folder: str, name: str, obj: Any) -> None:
    """Written beside the old file and moved over it, so an interrupted write never leaves half a record. Readable by
    this user only (0600, from mkstemp)."""
    fd, tmp = tempfile.mkstemp(dir=folder or ".", prefix=f".{name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, os.path.join(folder, name))
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def today() -> str:
    return time.strftime("%Y-%m-%d")


def same_text(a: Any, b: Any) -> bool:
    """Equal but for spacing: a spreadsheet changes line breaks and trailing blanks by itself."""
    return " ".join(str(a or "").split()) == " ".join(str(b or "").split())


def role_problem(role: str) -> str | None:
    if "@" in role:
        return "--role is a role such as 'data owner', not an address: the workbook carries it"
    return None


def apply_decision(f: dict, decision: str, note: str = "", *, via: str, role: str = "") -> str | None:
    """Write one decision into the finding. Returns why not (then nothing changed), or None."""
    fid = f.get("id")
    word = str(decision or "").strip().lower()
    if word not in DECISIONS and word != UNDECIDED:
        return f"{fid}: unknown decision '{decision}' (use {', '.join(DECISIONS)} or {UNDECIDED})"
    if f.get("status") in DONE:
        return f"{fid}: already {f.get('status')}; decision ignored"
    note = str(note or "").strip()
    if word == "modify" and not (note or str(f.get("decision_note") or "").strip()):
        return f"{fid}: Modify needs a note saying what to change"
    for key in DECISION_KEYS:
        f.pop(key, None)
    if note:
        f["decision_note"] = note
    if word == UNDECIDED:
        f["status"] = "proposed"
        return None
    f["status"] = DECISIONS[word]
    f["decided_on"], f["decided_in"] = today(), via
    if role.strip():
        f["decided_by_role"] = role.strip()
    return None


def decided_text(f: dict) -> str:
    """'2026-01-31, data owner, decide command', or '' for a decision made before this was recorded."""
    via = {"workbook": "workbook", "decide": "decide command"}.get(str(f.get("decided_in") or ""), "")
    return ", ".join(x for x in (f.get("decided_on"), f.get("decided_by_role"), via) if x)


def conflict(base: dict | None, now: dict, status: str, note: str) -> dict[str, Any] | None:
    """A decision read from a workbook (status, note) against the record. `base` is the finding as the workbook showed
    it, `now` as it is. None when they agree or only the workbook changed it; else both sides, for the user to choose."""
    if base is None or (now.get("status") == status and same_text(now.get("decision_note"), note)):
        return None
    out: dict[str, Any] = {}
    if now.get("status") != base.get("status") or not same_text(now.get("decision_note"), base.get("decision_note")):
        out["why"] = "decided in the workbook and in findings.json since the workbook was made"
    elif status in ("approved", "modified") and any(now.get(k) != base.get(k) for k in PROPOSAL_KEYS):
        out["why"] = "the proposal changed after the workbook was made: this decision is about the older text"
        out["proposal"] = {k: {"workbook": base.get(k), "saved": now.get(k)} for k in PROPOSAL_KEYS
                           if now.get(k) != base.get(k)}
    if not out:
        return None
    return {"id": now.get("id"), "title": now.get("title"), **out,
            "workbook": {"status": status, "note": note},
            "saved": {"status": now.get("status"), "note": now.get("decision_note") or "",
                      "decided": decided_text(now)}}


def waiting(findings: Iterable[dict]) -> dict[str, list[str]]:
    """Phase (as text) -> the findings nobody decided yet that its changes wait for."""
    return {str(n): ids for n, ids in sorted(assess_model.unanswered_by_phase(list(findings)).items())}


def counts(findings: list[dict]) -> dict[str, int]:
    return {s: sum(1 for f in findings if f.get("status") == s) for s in sorted({str(f.get("status")) for f in findings})}


def decide(folder: str, ids: list[str], decision: str, note: str = "", role: str = "") -> dict[str, Any]:
    """All the findings named get the decision, or none does."""
    doc = load(folder, "findings.json")
    if doc is None:
        raise SystemExit(f"{os.path.join(folder, 'findings.json')} not found")
    by_id = {f.get("id"): f for f in doc.get("findings") or []}
    problems = [p for p in [role_problem(role)] if p]
    problems += [f"{i}: not in findings.json" for i in ids if i not in by_id]
    changes = []
    for i in dict.fromkeys(ids):
        f = by_id.get(i)
        if f is None:
            continue
        before = f.get("status")
        why = apply_decision(f, decision, note, via="decide", role=role)
        if why:
            problems.append(why)
        else:
            changes.append({"id": i, "title": f.get("title"), "from": before, "to": f["status"],
                            "note": f.get("decision_note") or ""})
    if problems:
        return {"ok": False, "problems": problems, "note": "nothing was written"}
    save(folder, "findings.json", doc)
    out = {"ok": True, "changes": changes, "unanswered_by_phase": waiting(doc["findings"]), "counts": counts(doc["findings"])}
    if any(c["to"] == "modified" for c in changes):
        out["next"] = "rework the modified findings to match their notes, then plan again"
    elif os.path.exists(os.path.join(folder, "change_plan.json")):
        out["next"] = "plan again: change_plan.json was made before this decision"
    return out


def show(folder: str) -> dict[str, Any]:
    doc = load(folder, "findings.json")
    if doc is None:
        raise SystemExit(f"{os.path.join(folder, 'findings.json')} not found")
    fs = doc.get("findings") or []
    return {"findings": [{"id": f.get("id"), "title": f.get("title"), "impact": f.get("impact"), "status": f.get("status"),
                          **({"note": f["decision_note"]} if f.get("decision_note") else {}),
                          **({"decided": decided_text(f)} if decided_text(f) else {})} for f in fs],
            "unanswered_by_phase": waiting(fs), "counts": counts(fs)}


def main(argv: list[str] | None = None) -> int:
    plain_output.safe()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("show", help="findings, decisions and the phases still waiting")
    sp.add_argument("--dir", required=True, help="the assessment folder (holds findings.json)")
    sp = sub.add_parser("decide", help="record the user's decision on one or more findings")
    sp.add_argument("--dir", required=True, help="the assessment folder (holds findings.json)")
    sp.add_argument("--id", action="append", required=True, help="finding id; repeat it for several with one decision")
    sp.add_argument("--decision", required=True, choices=[*DECISIONS, UNDECIDED])
    sp.add_argument("--note", default="", help="the user's words; required for modify")
    sp.add_argument("--note-file", help="read the note from a file (UTF-8), for a long one or one with quotes")
    sp.add_argument("--role", default="", help="optional role of whoever decided, never a name")
    args = ap.parse_args(argv)
    if args.cmd == "show":
        print(json.dumps(show(args.dir), indent=2))
        return 0
    note = args.note
    if args.note_file:
        if note:
            ap.error("give --note or --note-file, not both")
        with open(args.note_file, encoding="utf-8-sig") as f:
            note = f.read()
    out = decide(args.dir, args.id, args.decision, note, args.role)
    print(json.dumps(out, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
