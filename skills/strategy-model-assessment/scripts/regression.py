#!/usr/bin/env python3
"""Ask the question bank again and compare with the last graded round: did a change break an answer?

  regression.py --project "<project>"          in the assessment folder (question_bank.json, graded.json, scope.json)

It only reads the model, and writes regression_results.json and regression_graded.json: the round's own files, findings and
workbook stay as they are. It doesn't verify findings (references/verify.md does).

Exit code: 0 every answer that passed still passes; 1 something got worse or a frozen answer changed; 2 it could not run;
3 replies are missing (replay mode: --replies <folder>).
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import Any, Callable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import assess_model as am  # noqa: E402
import connect  # noqa: E402
import plain_output  # noqa: E402
from health import run_command  # noqa: E402


def compare(graded: dict, previous: dict, bank: dict) -> dict[str, Any]:
    """What to tell: worse (passed, now doesn't), changed (a frozen answer), better, the same."""
    before = {q["id"]: q.get("verdict") for q in previous.get("questions") or []}
    now = {q["id"]: q.get("verdict") for q in graded.get("questions") or []}
    text = {q.get("id"): str(q.get("question") or "") for q in bank.get("questions") or []}
    worse = [i for i in now if before.get(i) == "pass" and now[i] != "pass"]
    return {"worse": [{"id": i, "now": now[i], "question": text.get(i, "")} for i in worse],
            "changed": [i for i in graded.get("baseline_changes") or [] if i not in worse],
            "better": [i for i in now if before.get(i) not in (None, "pass") and now[i] == "pass"],
            "still_not_passing": [i for i in now if before.get(i) not in (None, "pass") and now[i] != "pass"],
            "new": [i for i in now if i not in before],
            "passing": sum(v == "pass" for v in now.values()), "asked": len(now)}


def report(got: dict) -> str:
    lines = [f"{got['passing']} of {got['asked']} questions pass."]
    if got["worse"]:
        lines += ["", f"WORSE: {len(got['worse'])} passed before and don't now", *(f"  {q['id']} ({q['now']}): {q['question'][:110]}" for q in got["worse"])]
    for key, words in (("changed", "Answer differs from the frozen one (intended, or a regression?)"), ("better", "Pass now and didn't before"),
                       ("still_not_passing", "Still don't pass"), ("new", "Not in the last round, so not compared")):
        if got[key]:
            lines.append(f"{words}: {', '.join(got[key])}")
    if not got["worse"] and not got["changed"]:
        lines.append("No regression.")
    return "\n".join(lines)


def main(argv: list[str] | None = None, runner_factory: Callable[[], Any] | None = None) -> int:
    plain_output.safe()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", required=True)
    ap.add_argument("--dir", default=".", help="the assessment folder (default: this one)")
    ap.add_argument("--bank", default="", help="default: question_bank.json in the folder")
    ap.add_argument("--previous", default="", help="the graded round to compare with (default: graded.json in the folder)")
    ap.add_argument("--only", default="", help="comma-separated question ids; the others aren't compared")
    ap.add_argument("--replies", default="", help="replay mode: a new folder with the connector's saved replies")
    args = ap.parse_args(argv)
    bank_path, before_path = args.bank or os.path.join(args.dir, "question_bank.json"), args.previous or os.path.join(args.dir, "graded.json")
    for path, what in ((bank_path, "question bank"), (before_path, "graded round to compare with")):
        if not os.path.isfile(path):
            print(f"No {what} at {path}. This command repeats an assessment's questions: run it in that assessment's folder.", file=sys.stderr)
            return 2
    results, graded = (os.path.join(args.dir, f"regression_{n}.json") for n in ("results", "graded"))
    factory = runner_factory or (lambda: am.ReplayRunner(args.replies) if args.replies else am.McpRunner())
    ask = ["run", "--project", args.project, "--bank", bank_path, "--out", results, *(["--only", args.only] if args.only else [])]
    code, printed = run_command(ask, lambda _: factory())
    if code == 3:
        doc = connect._first_json(printed)
        print(f"{doc.get('pending', 'Some')} replies are missing: make the calls listed in {doc.get('pending_file', 'pending.json')}, save them, "
              f"and run the same command again", file=sys.stderr)
        return 3
    if not code:
        scope = os.path.join(args.dir, "scope.json")
        code, printed = run_command(["grade", "--bank", bank_path, "--results", results, "--previous", before_path, "--out", graded,
                                     *(["--scope", scope] if os.path.isfile(scope) else [])], None)
    if code:
        print(f"It could not run{': ' + printed.strip()[-400:] if printed.strip() else ''}", file=sys.stderr)
        return 2
    bank, now = am._load_json(bank_path), am._load_json(graded)
    if args.only:
        now["questions"] = [q for q in now["questions"] if q["verdict"] != "not_run"]
    got = compare(now, am._load_json(before_path), bank)
    print(report(got))
    print(f"\nDetails: {graded}")
    return 1 if got["worse"] or got["changed"] else 0


if __name__ == "__main__":
    sys.exit(main())
