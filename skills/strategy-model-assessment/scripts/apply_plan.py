#!/usr/bin/env python3
"""Apply a change plan to a Mosaic model, one phase at a time, with a dry run and your answer before every change.

  apply_plan.py show     --plan change_plan.json [--phase N]   the order, and what you will be asked (no sign-in)
  apply_plan.py preview  --plan change_plan.json --phase N     the checks and the dry runs (changes nothing)
  apply_plan.py run      --plan change_plan.json --phase N     applies the phase, in a terminal
  apply_plan.py terminal                                       checks that this terminal can take your answers

Works on Windows, macOS and Linux. Sign-in comes from your environment (MSTR_* variables or single sign-on), as for every
script here. Files go under the plan's folder in ignore/, which git never commits: the logs phase_N.log (everything) and
phase_N_share.log (without the names of the user, the computer and the server), phase_N_results.json (what ran, for a rerun
and for the verification) and exports/.

At each question: y = yes, o = ask for each step, s = skip, n = stop; a step's number shows its full dry run. After a stop
or a failure, the same command goes on where it ended.

run needs a person at the keyboard: it has no option to answer for them, and refuses when its input or output is not a
terminal. An AI tool may run show and preview; run is for the user.

Exit code: 0 done, 1 a step or a check failed, 2 refused before any change, 3 stopped by the user.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import apply_core as core  # noqa: E402
import assess_model  # noqa: E402
import plain_output  # noqa: E402
import object_ids  # noqa: E402


def terminal_problem(stdin: Any = None, stdout: Any = None, environ: Any = None) -> str | None:
    """Why questions can't be asked here, or None. Both ends must be a terminal: with piped input the answers would come
    from a program, with piped output nobody would see the questions."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    env = os.environ if environ is None else environ
    ends = [name for name, end in (("input", stdin), ("output", stdout)) if not (end and end.isatty())]
    if not ends:
        return None
    text = (f"run asks you before every change, and its {' and '.join(ends)} {'are' if len(ends) > 1 else 'is'} not a terminal. "
            f"Run it yourself in a terminal window, without redirecting it")
    if env.get("MSYSTEM"):      # Git Bash: its window isn't a Windows console, unless ConPTY support is on
        text += ". In Git Bash, put winpty in front (winpty python ...), or use PowerShell"
    return text


def say(text: str = "") -> None:
    try:
        print(text, flush=True)
    except UnicodeEncodeError:      # a redirected preview on an old code page
        enc = sys.stdout.encoding or "ascii"
        print(text.encode(enc, "backslashreplace").decode(enc), flush=True)


def ask_at_keyboard(q: core.Question) -> str:
    """The person at the terminal answers. Anything else than one of the choices is asked again."""
    keys = "; ".join(f"{k} = {v}" for k, v in q.choices.items())
    if q.details:
        keys += "; a step's number = its full dry run"
    while True:
        say()
        try:
            answer = input(f"{q.text}\n  [{keys}] ").strip().lower()
        except EOFError:
            raise core.Stop(core.EXIT_STOPPED, "Stopped: the terminal was closed.") from None
        answer = {"yes": "y", "no": "n", "skip": "s", "stop": "n"}.get(answer, answer)
        if answer in q.choices:
            return answer
        if answer in q.details:
            say(q.details[answer] or "(no output)")
        else:
            say(f"  Please answer with one of: {', '.join(q.choices)}")


def _load(path: str, what: str) -> dict:
    try:
        with open(path, encoding="utf-8-sig") as f:
            doc = json.load(f)
    except (OSError, ValueError) as e:
        raise core.Stop(core.EXIT_REFUSED, f"can't read {what} {path}: {e}") from e
    if not isinstance(doc, dict):
        raise core.Stop(core.EXIT_REFUSED, f"{path} isn't {what}")
    return doc


def show(plan: dict, number: int | None) -> None:
    files = plan.get("files") or {}
    phases = [core.phase_of(plan, number)] if number else plan.get("phases") or []
    say(f"Plan {plan.get('plan_id')} for '{plan.get('model')}', made {plan.get('made_at') or plan.get('generated')}")
    if not plan.get("model_id"):
        say("! This plan has no model id, so preview and run refuse it. Find the id (connect.py), then plan again with --model-id.")
    if not phases:
        say("Nothing is left to apply.")
    for ph in phases:
        steps = [core.read_step(i, st, files) for i, st in enumerate(ph.get("steps") or [], 1) if st.get("apply") or st.get("manual")]
        groups = core.group_steps(steps)
        say()
        say(f"Phase {ph.get('phase')}: {ph.get('name')} - " + (f"{len(steps)} step{'s' if len(steps) != 1 else ''}, "
            f"{len(groups)} question{'s' if len(groups) != 1 else ''} before the end of the phase" if steps else "nothing to apply"))
        if ph.get("blocked_by"):
            say(f"  Can't run yet: {', '.join(ph['blocked_by'])} need an answer")
        for i, g in enumerate(groups, 1):
            say(f"  Question {i}:")
            for s in g:
                say(f"    {s.label}")
                for x in core.spec_lines(s, files):
                    say(f"         {x}")
        for i, st in enumerate(ph.get("steps") or [], 1):
            if not (st.get("apply") or st.get("manual")) and st.get("note"):
                say(f"  {i}. {st.get('finding')}: nothing to apply. {st['note']}")
        for a in ph.get("after") or [] if steps else []:
            argv = (a.get("command") or {}).get("argv") or ["", "", ""]
            say(f"  After: {a.get('what')}" + ("" if argv[2] in core.READ_ONLY else " (asked)"))


def open_phase(args: argparse.Namespace, word: str) -> tuple[core.PhaseRun, str]:
    """Every check, then the phase ready to go and the model's name. Raises Stop when it may not run."""
    plan = _load(args.plan, "a change plan")
    ph = core.phase_of(plan, args.phase)
    plan_dir = os.path.dirname(os.path.abspath(args.plan))
    beside = os.path.join(plan_dir, "findings.json")
    findings = _load(args.findings, "findings") if args.findings else _load(beside, "findings") if os.path.isfile(beside) else None
    bad, notes = core.check_plan(plan, ph, core.ROOT, findings, preview=word == "preview")
    bad = bad or core.install(plan, ph, core.ROOT, plan_dir)
    if bad:
        raise core.Stop(core.EXIT_REFUSED, "Refused, nothing was run:\n" + "\n".join(f"- {b}" for b in dict.fromkeys(bad)))
    bundle = core.bundle_of(plan, core.ROOT)
    results = os.path.join(bundle, f"phase_{args.phase}_results.json")
    if getattr(args, "start_over", False) and os.path.exists(results):
        os.replace(results, results.replace(".json", f".{core.clock().replace(':', '').replace(' ', '_')}.json"))
    log = core.Log(bundle, args.phase, say, word)
    run = core.PhaseRun(plan, args.phase, root=core.ROOT, ask=ask_at_keyboard, log=log)
    try:
        for n in notes:
            log.say(f"Note: {n}")
        name = ""
        if run.steps:
            log.say("Reading the model (read only) ...")
            rel = f"{plan['bundle_dir'].rstrip('/')}/exports/start_phase{args.phase}.json"
            code, out = run.command(["python", assess_model.BUILD_SCRIPT, "export-model", "--model-id", str(plan["model_id"]), "--out", rel],
                                    loud=False)
            if code:
                raise core.Stop(core.EXIT_REFUSED, "Refused, nothing was changed: the model can't be read.\n"
                                + "\n".join(out.splitlines()[-8:]))
            export = _load(os.path.join(core.ROOT, *rel.split("/")), "a model export")
            name = str((object_ids.model_of(export).get("information") or {}).get("name") or "")
            bad, id_notes = core.check_ids(plan, [s for s in run.steps if run.status(s) not in core.DONE], export)
            if bad:
                raise core.Stop(core.EXIT_REFUSED, "Refused, nothing was changed. The plan carries object ids this model doesn't "
                                "have:\n" + "\n".join(f"- {b}" for b in bad) + "\nPlan again with --model-export "
                                "and an export of this model: it takes the ids by name.")
            for n in id_notes:
                log.say(f"Note: {n}")
            if name and plan.get("model") and name.casefold() != str(plan["model"]).casefold():
                log.say(f"Note: the plan was made for '{plan['model']}'; the model with this id is called '{name}'.")
    except core.Stop as e:
        log.say(e.text)
        log.close()
        raise
    return run, name


def run_phase(args: argparse.Namespace) -> int:
    problem = terminal_problem()
    if problem:
        raise core.Stop(core.EXIT_REFUSED, problem)
    run, name = open_phase(args, "phase")
    log, code = run.log, core.EXIT_DONE
    try:
        run.run_all(name)
        log.say()
        log.say(f"Phase {args.phase} is done.")
    except core.Stop as e:
        code = e.code
        log.say()
        log.say(e.text)
    except KeyboardInterrupt:
        code = core.EXIT_STOPPED
        log.say()
        log.say("Stopped with Ctrl+C.")
    finally:
        for line in run.summary():
            log.say(line)
        applied = any(run.status(s) in core.DONE for s in run.steps)
        if code and applied:
            log.say("The model holds the applied steps and may be uncertified: the connector can't see it until it is certified again.")
        if code == core.EXIT_DONE and applied:
            tests = ", ".join(run.ph.get("unit_tests") or []) or "the whole question bank"
            log.say(f"Next: verify phase {args.phase} with the question bank (tests: {tests}). Results: {run.results_path}")
        log.close()
        say(f"Log: {log.path}")
        say(f"To share: {log.share}")
    return code


def preview(args: argparse.Namespace) -> int:
    run, _ = open_phase(args, "preview")
    try:
        failed = run.preview()
        run.log.say()
        run.log.say("Nothing was changed." + (f" {failed} dry run{'s' if failed != 1 else ''} failed." if failed else ""))
    finally:
        run.log.close()
    say(f"Log: {run.log.path}")
    return core.EXIT_FAILED if failed else core.EXIT_DONE


def check_terminal() -> int:
    say(f"Input is a terminal: {sys.stdin.isatty()}; output is a terminal: {sys.stdout.isatty()}; Python {sys.version.split()[0]}; "
        f"{sys.platform}; {os.environ.get('MSYSTEM') or os.environ.get('TERM_PROGRAM') or 'no terminal name'}")
    problem = terminal_problem()
    if problem:
        say("Refused, as run would: " + problem)
        return core.EXIT_REFUSED
    a = ask_at_keyboard(core.Question("step", "Type a wrong answer first, then y.", {"y": "it works", "n": "stop"}))
    say(f"Answer read: {a}. run can be used in this window.")
    return core.EXIT_DONE


def main(argv: list[str] | None = None) -> int:
    plain_output.safe()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd, text in (("show", "the order of the steps and the questions (no sign-in)"),
                      ("preview", "the checks and the dry runs; changes nothing"), ("run", "apply one phase, in a terminal")):
        sp = sub.add_parser(cmd, help=text)
        sp.add_argument("--plan", required=True, help="change_plan.json, from assess_model.py plan")
        sp.add_argument("--phase", type=int, required=cmd != "show")
        if cmd != "show":
            sp.add_argument("--findings", help="findings.json, to see decisions made after the plan (default: beside the plan)")
        if cmd == "run":
            sp.add_argument("--start-over", action="store_true", help="forget what an earlier run of this phase applied (after the "
                            "model was put back); the earlier results are kept under another name")
    sub.add_parser("terminal", help="check that this terminal can take your answers")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "show":
            show(_load(args.plan, "a change plan"), args.phase)
            return core.EXIT_DONE
        return {"preview": preview, "run": run_phase}[args.cmd](args) if args.cmd != "terminal" else check_terminal()
    except core.Stop as e:
        print(e.text, file=sys.stderr)
        return e.code


if __name__ == "__main__":
    sys.exit(main())
