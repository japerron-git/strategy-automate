#!/usr/bin/env python3
"""Run this first: can this machine reach the model, and what is its id?

  connect.py --project "<project>" --model "<model>" [--export export.json]

Tries the two sign-ins the assessment uses, changes nothing, and says what to do next:
- REST (strategy_auth.py): finds the model's object id, which a change plan needs, and with --export saves the model export
  (tables, relationships, formulas: it saves hundreds of queries).
- the Mosaic connector (strategy_mcp.py): checks that the model is listed, so certified.

Each sign-in may open the browser once and wait for the user to click Allow; later commands reuse it. Settings come from
the environment (MSTR_BASE and so on), as for every script here.

In a cloud session no browser can open for the user (CLAUDE_CODE_REMOTE, or MSTR_NO_BROWSER=1): it tries what needs none, a
saved sign-in, an API token or a password in the environment, and otherwise says how to work without a sign-in.

Exit code: 0 the connector shows the model, so every command runs without --replies; 1 not yet: do what `next` says.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import apply_core  # noqa: E402
import assess_model  # noqa: E402
import plain_output  # noqa: E402
from strategy_auth import NO_BROWSER, no_browser_here  # noqa: E402  (assess_model puts its folder on the path)
from strategy_mcp import REFUSED  # noqa: E402

DATA_MODEL = "779"          # object subtype of a Mosaic data model
WAIT = "100"                # seconds for the browser: an AI tool's shell often ends a command after two minutes


def _first_json(text: str) -> dict:
    """The JSON object a command printed, whatever stands before or after it."""
    for m in re.finditer(r"(?m)^\{", text):
        try:
            doc = json.JSONDecoder().raw_decode(text[m.start():])[0]
        except ValueError:
            continue
        return doc if isinstance(doc, dict) else {}
    return {}


def _reason(text: str) -> str:
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    return next((x for x in reversed(lines) if x.startswith("FATAL")), lines[-1] if lines else "no output")[:400]


def _run(argv: list[str]) -> tuple[int, str]:
    def show(line: str) -> None:
        if apply_core.waits_for_user(line):
            print(line, file=sys.stderr, flush=True)
    return apply_core.execute(["python", assess_model.BUILD_SCRIPT, *argv], apply_core.ROOT, show)


def check_rest(model: str, export: str = "") -> dict[str, Any]:
    code, text = _run(["search-objects", "--name", model, "--type", "3", "--limit", "200"])
    if code:
        return {"ok": False, "why": _reason(text)}
    hits = [o for o in _first_json(text).get("objects") or []
            if str(o.get("subtype")) == DATA_MODEL and str(o.get("name") or "").casefold() == model.casefold()]
    out: dict[str, Any] = {"ok": True, "model_id": hits[0].get("id") if len(hits) == 1 else None}
    if len(hits) != 1:
        out["why"] = f"{len(hits)} models are called '{model}' in this project"
        if hits:
            out["candidates"] = [o.get("id") for o in hits]
    elif export:
        path = os.path.abspath(export)
        code, text = _run(["export-model", "--model-id", str(out["model_id"]), "--out", path])
        out["export"] = export if code == 0 else None
        if code:
            out["why"] = "the export failed: " + _reason(text)
    return out


def check_connector(project: str, model: str) -> dict[str, Any]:
    import strategy_mcp as sm
    try:
        runner = assess_model.McpRunner()
        for tool in ("get_models", "get_mosaic_models"):       # the second is the older servers' name
            result = runner.call(tool, {"project": project})
            text = sm.tool_text(result)
            if not result.get("isError"):
                break
    except (sm.McpError, sm.sa.AuthError, *sm.NETWORK_ERRORS) as e:
        return {"ok": False, "why": str(e)[:400]}
    if result.get("isError"):
        return {"ok": False, "why": text[:400]}
    names = re.findall(r"Name:\s*`([^`]+)`", text)
    listed = model.casefold() in [n.casefold() for n in names] if names else model.casefold() in text.casefold()
    return {"ok": True, "model_listed": listed, **({} if listed else {"models": names[:20]})}


def without_a_browser(project: str, model: str) -> list[str]:
    """What to do in a session that nobody can sign in from."""
    return ["This is a cloud session: no browser can open here, so don't ask the user to sign in for it, nor for a server address. "
            "If this session has the Mosaic connector's own tools, work in replay mode (references/replay-mode.md): tell the user "
            "the number of calls first and wait for a yes. If it hasn't, the user connects the Mosaic connector to this tool.",
            "Ask for the model export: it saves most of the calls and comes with the model's id, which a plan needs. The user runs "
            "this in their own clone, with MSTR_BASE set, and gives you the file and the model_id it prints: python "
            f"skills/strategy-model-assessment/scripts/connect.py --project \"{project}\" --model \"{model}\" --export "
            f"ignore/exports/{assess_model._slug(model)}.json"]


def advice(rest: dict, connector: dict, project: str, model: str, export: str) -> list[str]:
    todo = []
    if NO_BROWSER in str(connector.get("why")):
        cloud = without_a_browser(project, model)
        todo += cloud[:1] if rest.get("export") else cloud
    elif REFUSED in str(connector.get("why")):
        todo.append("This server refuses the script's connector sign-in, and no user can change that by signing in again. An "
                    "administrator can allow the address. Until then: replay mode (references/replay-mode.md), after telling the user "
                    "the number of calls and hearing yes. Use the model export: it saves most of them.")
    elif not connector["ok"]:
        todo.append("The connector sign-in failed. Ask the user to run `python3 skills/strategy-platform/scripts/strategy_mcp.py "
                    "login` in a terminal of their own and to click Allow, then run connect.py again. Use replay mode only when that "
                    "can't work, and only after the user agrees to the number of calls (references/replay-mode.md).")
    elif not connector["model_listed"]:
        todo.append(f"The connector doesn't list '{model}' in '{project}': check both names with the user. A model that isn't "
                    f"certified isn't listed.")
    else:
        todo.append("The connector works: run every command as the instructions show it, without --replies.")
    if not rest["ok"] and no_browser_here():
        if NO_BROWSER not in str(connector.get("why")):
            todo.append(without_a_browser(project, model)[1])
    elif not rest["ok"]:
        todo.append("REST didn't work, so there is no model id and no export yet. Ask the user to run `python3 "
                    "skills/strategy-platform/scripts/strategy_auth.py login` in a terminal of their own, then run connect.py again.")
    elif rest.get("export"):
        todo.append(f"Pass --model-export {rest['export']} to scope and to every command that takes it.")
    elif rest.get("model_id") and not export:
        todo.append("Run connect.py again with --export export.json: scope and join paths then cost far fewer queries.")
    if rest.get("model_id"):
        todo.append(f"The change plan takes --model-id {rest['model_id']}.")
    elif rest.get("candidates"):
        todo.append("Several models have this name: ask the user which id is theirs (it is in the model's URL in Studio).")
    if os.environ.get("MSTR_PROJECT_NAME", "").casefold() != project.casefold() and not os.environ.get("MSTR_PROJECT_ID"):
        todo.append(f"Set MSTR_PROJECT_NAME to '{project}' in this shell and in the one that applies the changes.")
    return todo


def main(argv: list[str] | None = None) -> int:
    plain_output.safe()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--export", default="", help="save the model export to this file (keep it under ignore/)")
    args = ap.parse_args(argv)
    if not os.environ.get("MSTR_BASE") and no_browser_here():
        print(json.dumps({"ok": False, "why": NO_BROWSER, "next": without_a_browser(args.project, args.model)}, indent=2,
                         ensure_ascii=False))
        return 1
    if not os.environ.get("MSTR_BASE"):
        print(json.dumps({"ok": False, "why": "MSTR_BASE isn't set in this shell", "next": [
            "Ask the user for the address of their Strategy Library (https://<host>/MicroStrategyLibrary), set MSTR_BASE to it in "
            "this shell and run connect.py again. This says nothing about whether the user can sign in, so it is no reason for "
            "replay mode."]}, indent=2))
        return 1
    os.environ.setdefault("MSTR_SSO_TIMEOUT", WAIT)
    if not (os.environ.get("MSTR_PROJECT_ID") or os.environ.get("MSTR_PROJECT_NAME")):
        os.environ["MSTR_PROJECT_NAME"] = args.project      # for the commands started here
        named = False
    else:
        named = True
    print("Checking both sign-ins" + (", without a browser: none can open in a cloud session." if no_browser_here() else
          ". A browser window may open for each: the user signs in there and clicks Allow."), file=sys.stderr, flush=True)
    connector = check_connector(args.project, args.model)
    rest = check_rest(args.model, args.export)
    if not named:
        del os.environ["MSTR_PROJECT_NAME"]
    ok = bool(connector["ok"] and connector.get("model_listed"))
    print(json.dumps({"ok": ok, "connector": connector, "rest": rest,
                      "next": advice(rest, connector, args.project, args.model, args.export)}, indent=2, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
