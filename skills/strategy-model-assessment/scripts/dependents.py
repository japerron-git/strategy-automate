#!/usr/bin/env python3
"""What uses a Mosaic model? Read only. The answer is found, none or unknown: a search that failed or was cut short is unknown.

  dependents.py --project "<project>" --model "<model>" --model-export export.json

Two places are asked, because neither knows the other's:
- the metadata search, direct and through other objects: dashboards, reports, other models, AI data collections and agents;
- the project's ontology, through the connector: no metadata search lists it. It names the model of each column it holds.

Not covered, whatever the answer: people who query the model with SQL or a BI tool, other projects, and what this account can't
see. Only the model's owner knows about those.

Exit code: 0 nothing found; 1 something uses it; 2 unknown.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any, Iterable

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import assess_model as am  # noqa: E402
import object_ids  # noqa: E402
import plain_output  # noqa: E402
sys.path.insert(0, os.path.join(HERE, *[os.pardir] * 2, "build-mosaic-model", "scripts"))
import strategy_semantic_mine as mine  # noqa: E402
from _client import add_auth_args, client_from_args, oid, oname  # noqa: E402
from strategy_mcp import tool_text  # noqa: E402

FOUND, NONE, UNKNOWN = "found", "none", "unknown"
MODEL, DOCUMENT = 3, 55                                  # object types
KINDS = {(MODEL, 779): "model", (MODEL, 776): "cube", (DOCUMENT, 14081): "dashboard or document", (DOCUMENT, 14088): "AI data collection",
         **{(DOCUMENT, n): "agent" for n in (14084, 14087, 14091)}}
NAMES_AT_ONCE = 5                                        # metric names in one question to the ontology (five were all found, live)
_GRAPH = re.compile(r"\b[0-9A-F]{32}\b", re.I)
_COLUMNS = re.compile(r"\bColumns \((\d+)\)")


def _kind(row: dict) -> str:
    return KINDS.get((row.get("type"), row.get("subtype")), {MODEL: "report", DOCUMENT: "document"}.get(row.get("type") or 0, "object"))


def in_metadata(client: Any, model_id: str) -> tuple[list[dict], list[str]]:
    """(what uses the model, which searches failed or were cut short). Agents show only in the recursive search."""
    start = len(client.search_problems)
    rows = client.metadata_search({"usesObject": f"{model_id};{MODEL}", "usesRecursive": "true", "domain": 2})
    rows = [*rows, *client.quick_dependents(model_id)]
    seen = {str(oid(r)).upper(): {"kind": _kind(r), "name": oname(r)} for r in rows if str(oid(r)).upper() != model_id.upper()}
    return list(seen.values()), client.search_problems[start:]


def in_ontology(runner: Any, project: str, model: str, names: Iterable[str]) -> tuple[list[dict], list[str]]:
    """(the ontology, when it holds columns of this model; why that couldn't be told). It is asked for the model's metrics by name:
    one that covers the model returns them, one that covers another model returns no column."""
    def ask(tool: str, args: dict) -> dict:
        reply = runner.call(tool, args)
        if reply.get("isError"):
            raise RuntimeError(tool_text(reply)[:200])
        return reply
    def text(reply: dict) -> str:
        return "\n".join([tool_text(reply), *(c.get("text", "") for c in reply.get("content") or [])])
    names = list(names)
    try:
        listed = text(ask("list_ontologies", {"project": project}))
        if not _GRAPH.search(listed):
            return [], [] if "ontolog" in listed.casefold() else ["the list of ontologies couldn't be read"]
        if not names:
            return [], ["the project has an ontology, and there is no metric name to ask it about"]
        for i in range(0, len(names), NAMES_AT_ONCE):
            reply = ask("resolve_columns_using_ontology", {"project": project, "models": [model], "question": ", ".join(names[i:i + NAMES_AT_ONCE])})
            data = reply.get("structuredContent")
            told = _COLUMNS.search(text(reply))
            if isinstance(data, dict) and isinstance(data.get("columns"), list):
                count = len(data["columns"])
            elif told:
                count = int(told.group(1))
            else:
                return [], ["the ontology's answer couldn't be read"]
            if count:
                return [{"kind": "ontology", "name": f"the ontology of project {project}"}], []
    except Exception as e:      # a sign-in, the network, a server without these tools, a model that isn't certified: not known
        return [], [f"the ontology couldn't be asked: {str(e)[:200]}"]
    return [], []


def check(client: Any, runner: Any, project: str, model: str, model_id: str, names: Iterable[str]) -> dict[str, Any]:
    """{"state", "found", "problems"}. `client` or `runner` None: that place wasn't asked, so the answer is unknown at best."""
    found: list[dict] = []
    problems: list[str] = []
    for part, missing in ((client and (lambda: in_metadata(client, model_id)), "the metadata search needs a sign-in to REST"),
                          (runner and (lambda: in_ontology(runner, project, model, names)), "the ontology needs the connector's sign-in")):
        got, wrong = part() if part else ([], [missing])
        found, problems = [*found, *got], [*problems, *wrong]
    return {"state": FOUND if found else UNKNOWN if problems else NONE, "found": found, "problems": problems}


def signed_in(project: str) -> tuple[Any, str]:
    """(a REST client in the project, "") or (None, why not)."""
    try:
        client = client_from_args(add_auth_args(argparse.ArgumentParser()).parse_args([]), mine.MSTR)
        client.project_name = project
        client.login()
        client.resolve_project()
        return client, ""
    except Exception as e:
        return None, str(e)[:200]


def look(project: str, model: str, model_id: str, names: Iterable[str], runner_factory: Any = None) -> dict[str, Any]:
    """check(), with sign-ins of its own. A place it can't sign in to makes the answer unknown."""
    client, why = signed_in(project)
    runner, no_runner = None, ""
    try:
        runner = (runner_factory or am.McpRunner)()
    except Exception as e:
        no_runner = str(e)[:200]
    try:
        out = check(client, runner, project, model, model_id, names)
    finally:
        if client:
            client.logout()
    out["problems"] += [x for x in (why, no_runner) if x]
    return out


def told(got: dict) -> str:
    """The answer in a few words."""
    if got["state"] == FOUND:
        by: dict[str, list[str]] = {}
        for x in got["found"]:
            by.setdefault(x["kind"], []).append(x["name"])
        return "; ".join(f"{k}: {', '.join(sorted(v))}" for k, v in sorted(by.items()))
    return "; ".join(got["problems"]) if got["state"] == UNKNOWN else "nothing found"


def main(argv: list[str] | None = None) -> int:
    plain_output.safe()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--model-export", required=True, help="the model as it is now (connect.py --export): its id and its metrics' names")
    args = ap.parse_args(argv)
    doc = object_ids.model_of(am._load_json(args.model_export))
    names = [oname(o) for k in ("metrics", "factMetrics") for o in doc.get(k) or []]
    got = look(args.project, args.model, str(oid(doc) or ""), names)
    print(json.dumps(got, indent=2, ensure_ascii=False))
    return {NONE: 0, FOUND: 1}.get(got["state"], 2)


if __name__ == "__main__":
    sys.exit(main())
