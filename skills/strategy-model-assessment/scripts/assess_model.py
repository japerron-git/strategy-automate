#!/usr/bin/env python3
"""Assess a Mosaic model with business questions: scope it, run a question bank through the
Mosaic MCP connector, grade the answers, and turn approved findings into an ordered change plan.

  assess_model.py scope --project P --model M --out scope.json        # inventory + bounded profiling
  assess_model.py relationships --project P --scope scope.json --out relationships.json
  assess_model.py lookups --project P --scope scope.json --csv-dir lookups/ --out lookups.json
  assess_model.py run   --project P --bank question_bank.json --out results.json
  assess_model.py grade --bank question_bank.json --results results.json --out graded.json
  assess_model.py plan  --findings findings.json --model-id <id> --out change_plan.json
  assess_model.py check --bank question_bank.json --findings findings.json --domain domain_notes.json

scope and run sign in to the tenant's Mosaic MCP server the way the MCP connector does
(skills/strategy-platform/scripts/strategy_mcp.py: browser single sign-on, tokens in the OS secret
store). Where the script cannot sign in (a cloud session with the Mosaic connector attached), add
--replies <folder>: the agent calls the connector tools itself, saves each reply in the folder, and
the script reads them (missing replies are listed in <folder>/pending.json). grade, plan and check
work offline on the JSON files. File formats, levels and phases:
memory/reference_model_assessment.md. Workflow: skills/strategy-model-assessment/SKILL.md.

Output files hold tenant data (rows, names); they are written owner-only and belong outside the
repo. Nothing here writes to the model: plan only prints build_mosaic.py commands for review.
"""
from __future__ import annotations

import argparse
import codecs
import copy
import csv
import hashlib
import datetime
import io
import json
import math
import os
import re
import shutil
import shlex
import sys
import time
from typing import Any, Callable, Iterable

_HERE = os.path.dirname(os.path.abspath(__file__))
_SKILLS = os.path.normpath(os.path.join(_HERE, os.pardir, os.pardir))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.join(_SKILLS, "build-mosaic-model", "scripts"))
sys.path.insert(0, os.path.join(_SKILLS, "strategy-platform", "scripts"))
import strategy_validate_models as svm  # noqa: E402  (comparison engine, model-name injection)
import object_ids  # noqa: E402
from engine_version import engine_commit  # noqa: E402

BUILD_SCRIPT = "skills/build-mosaic-model/scripts/build_mosaic.py"
ASSESS_SCRIPT = "skills/strategy-model-assessment/scripts/assess_model.py"

LEVELS = (1, 2, 3, 4, 5)
DEFAULT_MIX = {"1": 20, "2": 25, "3": 25, "4": 20, "5": 10}
PATHS = ("governed_metric", "simple_sql", "expert_sql", "not_answerable")
EXPECTED_SOURCES = ("inline", "reference_file", "same_model_sql", "none")
STRENGTHS = ("reference", "recomputed", "same_model")
IMPACTS = ("high", "medium", "low")
EFFORTS = ("small", "medium", "large")
STATUSES = ("proposed", "approved", "modified", "declined", "applied", "verified", "failed")
PLANNED_STATUSES = ("approved", "modified")
VERIFIED_VALUES = ("yes", "no", "contradicted", "not_applicable")
# Source kinds, strongest first for "how this organization defines it": the user's own documents.
SOURCE_TYPES = ("user_document", "provider", "regulator", "standard", "industry", "other")
PRIORITIES = ("high", "medium", "low")

# Change phases (memory/reference_model_assessment.md "Change phases") and the default phase per category.
PHASES = {1: "Source data and tables", 2: "Types and lookups", 3: "Attributes and relationships",
          4: "Fixes to existing objects", 5: "New objects", 6: "Names, descriptions, formats",
          7: "Publish, certify, permissions"}
CATEGORY_PHASE = {"source_data": 1, "table": 1, "data_type": 2, "lookup": 2, "attribute": 3,
                  "relationship": 3, "metric_defect": 4, "metric": 4, "missing_metric": 5, "description": 6,
                  "format": 6, "discoverability": 6, "governance": 7, "performance": 7}
REPUBLISH_PHASES = (1, 2, 3)
ACTION_KINDS = ("create_conditional_metric", "create_compound_metric", "delete_derived_metric",
                "create_level_metric", "create_weighted_average", "patch_model_object", "patch_fact_metrics",
                "add_lookup_table", "change_column_type", "source_change", "wire_relationships",
                "create_formula_attribute", "add_column_attribute", "add_time_attributes", "rename_describe",
                "show_forms", "remove_relationships", "publish", "certify", "manual", "create_time_shift_metric",
                "add_column_fact_metric", "merge_attributes", "write_ai_descriptions", "replace_table")
# Mosaic time transformation functions (Strategy One, Dec 2025 - Mar 2026): a derived metric over a date attribute
TIME_SHIFT_FUNCTIONS = ("PreviousDay", "PreviousWeek", "PreviousMonth", "PreviousQuarter", "PreviousYear",
                        "MonthToDate", "QuarterToDate", "YearToDate")
TIME_SHIFT_AGGREGATIONS = ("Sum", "Min", "Max", "Count", "Avg")
# verified live through REST and the connector (2026-11-17); the others need a live check first
TIME_SHIFT_VERIFIED = ("PreviousMonth", "PreviousYear", "YearToDate")
# args that switch a step from create to rewrite, and the kinds whose build_mosaic.py command takes them
MODE_ARGS = {"replace": ("create_conditional_metric", "create_compound_metric", "create_time_shift_metric"),
             "update": ("create_formula_attribute",)}
COLUMN_TYPES = ("text", "integer", "bigint", "double", "date", "timestamp")   # build_mosaic.py set-column-types
# Changes made once for the whole plan, in one phase; other phases get a note. They open their phase, except those in
# CLOSING_KINDS: a relationship may need an attribute, a column or a merge that another step of the phase makes, or the
# removal of the one it replaces, so relationships come after the findings' own steps, and time attributes last.
MERGED_KINDS = {"source_change": 1, "change_column_type": 2, "wire_relationships": 3, "add_time_attributes": 3,
                "rename_describe": 6}
CLOSING_KINDS = ("wire_relationships", "add_time_attributes")
# Kinds that always run in one phase, one step per action (not merged): a new fact metric goes in phase 3, so the
# republish after it comes before the derived metrics of phases 4-5 that are built on it.
FIXED_PHASE_KINDS = {"add_column_fact_metric": 3}
PHASED_KINDS = {**MERGED_KINDS, **FIXED_PHASE_KINDS}   # every kind that runs outside its finding's phase
FACT_METRIC_FUNCTIONS = ("sum", "avg", "max", "min", "count")   # build_mosaic.py add-column-fact-metric
FACT_METRIC_RISK = ("Republish after this phase for the metric to hold data. A column on a lookup table (the dry run "
                    "names the table) is aggregated once per lookup row, not once per fact row; that case is not yet "
                    "run live.")
NO_REPUBLISH_MERGED = ("rename_describe",)   # merged steps whose change shows without a republish
MERGED_NOTES = {"source_change": "Source change done in the phase {phase} rebuild",
                "change_column_type": "Column type change done in phase {phase} (set-column-types)",
                "wire_relationships": "Relationships declared in phase {phase} (wire-relationships)",
                "add_time_attributes": "Time attributes added in phase {phase} (add-time-attributes)",
                "rename_describe": "Names and descriptions set in phase {phase} (rename-describe)",
                "add_column_fact_metric": "Fact metric added in phase {phase} (add-column-fact-metric), before the "
                                          "derived metrics built on it"}
TIME_ATTRIBUTES_SPEC = "specs/time_attributes.json"     # under the plan's bundle dir (see bundle_path)
RENAME_DESCRIBE_SPEC = "specs/rename_describe.json"
FREE_NAMES_SPEC = "specs/rename_free_names_phase_{phase}.json"   # renames moved ahead of a step that needs the name
# kinds that create an object named args.name (the attributes and metrics a plan adds)
NAMED_CREATE_KINDS = ("create_conditional_metric", "create_compound_metric", "create_level_metric",
                      "create_weighted_average", "create_formula_attribute", "add_column_attribute",
                      "create_time_shift_metric", "add_column_fact_metric")
# A republish of a large model runs well past publish's 180 s default; the wait ends as soon as every table is done.
PUBLISH_WAIT = ["--poll-seconds", "1800"]
DESCRIPTION_LIMIT = 250
_TEST_STEP = re.compile(r"^\s*(after (the )?(republish|reload|type change)\w*,?\s*)?(re-?)?(test|check|verify|confirm)\b", re.I)
RELATIONSHIP_TYPES = ("one_to_many", "many_to_many", "one_to_one")
EXPECTED_SPEC = "specs/expected_phase_{phase}.json"   # what a phase means to change; relationship-diff --expected reads it
RELATIONSHIP_HINTS = "specs/relationships.json"   # written into the bundle by plan; scripts run from the repo root
# The apply bundle (scripts, specs, lookup CSVs) lives under ignore/, which git never commits: specs carry the
# model's object id and CSVs carry model data. Paths in commands are relative to the repo root.
BUNDLE_ROOT = "ignore/apply"


def assessment_slug(findings_path: str) -> str | None:
    """The model's slug as the assessment chose it: `slug` in meta.json beside the findings, else the name of
    the folder under assessments/ that holds them. The workbook and the bundle use the same one."""
    folder = os.path.dirname(os.path.abspath(findings_path))
    try:
        with open(os.path.join(folder, "meta.json"), encoding="utf-8") as f:
            slug = (json.load(f) or {}).get("slug")
        if slug:
            return str(slug)
    except (OSError, ValueError, AttributeError):
        pass
    if os.path.basename(os.path.dirname(folder)) == "assessments":
        return os.path.basename(folder)
    return None


def plan_bundle_dir(args: argparse.Namespace, earlier: dict) -> tuple[str | None, str]:
    """(bundle dir, where it came from). A re-plan without --bundle-dir stays where the assessment's last plan put
    its bundle: the delivered scripts are there. `earlier` is the plan at --out; else the one beside the findings."""
    if args.bundle_dir:
        return args.bundle_dir, "--bundle-dir"
    beside = os.path.join(os.path.dirname(os.path.abspath(args.findings)), "change_plan.json")
    if not earlier and os.path.isfile(beside):
        earlier = _load_json(beside) or {}
    same_model = not (args.model_id and earlier.get("model_id")) or args.model_id == earlier["model_id"]
    if earlier.get("bundle_dir") and same_model:
        return str(earlier["bundle_dir"]), "the previous plan"
    slug = assessment_slug(args.findings)
    return (f"{BUNDLE_ROOT}/{slug}" if slug else None), "default"


def default_bundle_dir(model: str) -> str:
    return f"{BUNDLE_ROOT}/{_slug(model or 'model').replace('_', '-')}"


def bundle_path(bundle: str, rel: str) -> str:
    return f"{bundle.rstrip('/')}/{rel}" if bundle else rel
VERIFIED_FORMULA_FUNCTIONS = {"addmonths", "year", "monthsbetween", "case"}   # create-formula-attribute, accepted live
MISSING_FORMULA_FUNCTIONS = {"sign"}      # refused on a tenant ("Searching for '<name>' resulted in no matches")
_DISPLAY_COLUMN = re.compile(r"\b(description|desc|name|label|title|text)$", re.I)
# A source_change whose text describes a type change: that is change_column_type, done in the model.
_TYPE_CHANGE_TEXT = re.compile(r"\b(data ?type|column type|varchar|utf8|retype)\b|\b(load|reload|re-load|read|cast|"
                               r"convert|change|store)\w*\b[^.;]*\b(as|to|into)\s+(a\s+)?(text|string|varchar|double|"
                               r"integer|int|bigint|number|numeric|date|timestamp)\b", re.I)


# ── small helpers ─────────────────────────────────────────────────────────────────────────────

def _load_json(path: str) -> Any:
    try:
        with open(path, encoding="utf-8-sig") as f:   # a BOM from Windows PowerShell 5 is read past
            return json.load(f)
    except OSError as e:
        raise SystemExit(f"{path}: {e}") from e
    except ValueError as e:
        raise SystemExit(f"{path}: not valid JSON ({e})") from e


def _write_json(path: str, obj: Any) -> None:
    """Owner-only file (the content is tenant data)."""
    if os.path.dirname(path):   # an --out folder that doesn't exist yet (ignore/exports/)
        os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.write("\n")


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def quote_model(name: str) -> str:
    return svm.inject_model("{{MODEL}}", name)


# ── parsing what the Mosaic MCP tools return ─────────────────────────────────────────────────

_NULLS = {"", "NULL", "null"}


def _split_md_row(line: str) -> list[str]:
    body = line.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|") and not body.endswith("\\|"):
        body = body[:-1]
    cells, cur, i = [], [], 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body) and body[i + 1] == "|":
            cur.append("|")
            i += 2
            continue
        if ch == "|":
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    cells.append("".join(cur).strip())
    return cells


def parse_markdown_table(text: str) -> tuple[list[str], list[dict[str, Any]]]:
    """The first markdown table in text → (columns, rows). Empty cells and NULL become None."""
    lines = [ln for ln in text.splitlines()]
    start = next((i for i, ln in enumerate(lines) if ln.strip().startswith("|")), None)
    if start is None:
        return [], []
    columns = _split_md_row(lines[start])
    rows: list[dict[str, Any]] = []
    rest = lines[start + 1:]
    for k, ln in enumerate(rest):
        if not ln.strip():
            nxt = next((x for x in rest[k + 1:] if x.strip()), "")
            if nxt.strip().startswith("|"):
                continue   # the connector can split one table across several text blocks
            break
        if not ln.strip().startswith("|"):
            break
        cells = _split_md_row(ln)
        if all(re.fullmatch(r":?-{3,}:?", c) for c in cells if c):
            continue
        cells += [""] * (len(columns) - len(cells))
        rows.append({c: (None if v in _NULLS else v) for c, v in zip(columns, cells)})
    return columns, rows


def _rows_from_json(payload: Any) -> tuple[list[str], list[dict[str, Any]]] | None:
    if isinstance(payload, dict):
        for key in ("rows", "data", "items", "results", "result"):
            if key in payload:
                inner = payload[key]
                cols = payload.get("columns")
                if isinstance(inner, list) and inner and isinstance(inner[0], list) and isinstance(cols, list):
                    names = [c.get("name") if isinstance(c, dict) else str(c) for c in cols]
                    return names, [dict(zip(names, r)) for r in inner]
                return _rows_from_json(inner)
        return None
    if isinstance(payload, list) and all(isinstance(r, dict) for r in payload):
        cols: list[str] = []
        for r in payload:
            cols += [k for k in r if k not in cols]
        return cols, list(payload)
    return None


def tool_text(result: dict) -> str:
    if result.get("structuredContent") is not None:
        return json.dumps(result["structuredContent"])
    return "\n".join(c.get("text", "") for c in result.get("content", []) or [] if c.get("type") == "text")


def parse_query_result(result: dict) -> dict[str, Any]:
    """MCP `query` tool result → {"ok", "columns", "rows", "error", "note"}. The tool answers with a
    markdown table plus a row-count line; structured JSON is accepted too."""
    text = tool_text(result)
    if result.get("isError"):
        return {"ok": False, "columns": [], "rows": [], "error": text.strip()[:2000]}
    if result.get("structuredContent") is not None:
        parsed = _rows_from_json(result["structuredContent"])
        if parsed is not None:
            return {"ok": True, "columns": parsed[0], "rows": parsed[1], "error": None}
    stripped = text.strip()
    if stripped[:1] in "[{":
        try:
            parsed = _rows_from_json(json.loads(stripped))
        except ValueError:
            parsed = None
        if parsed is not None:
            return {"ok": True, "columns": parsed[0], "rows": parsed[1], "error": None}
    columns, rows = parse_markdown_table(text)
    if columns:
        return {"ok": True, "columns": columns, "rows": rows, "error": None}
    if re.search(r"returned 0 rows|no rows", text, re.I):
        return {"ok": True, "columns": [], "rows": [], "error": None}
    return {"ok": False, "columns": [], "rows": [], "error": f"no result table in reply: {stripped[:300]}"}


# the type may hold its own parentheses: timestamp(0), decimal(18,2) (seen 2026-11-18: a "(timestamp(0))" line was dropped)
_SEM_LINE = re.compile(r"^- \*\*(?P<name>.+?)\*\* \((?P<type>[^()]*(?:\([^()]*\)[^()]*)*)\)(?::\s*(?P<desc>.*))?$")


def parse_semantics(text: str) -> dict[str, list[dict[str, Any]]]:
    """MCP `get_semantics` markdown → {"attributes": [...], "metrics": [...]}; a metric's formula is
    the line that follows its entry."""
    out: dict[str, list[dict[str, Any]]] = {"attributes": [], "metrics": []}
    section = None
    last: dict[str, Any] | None = None
    for raw in text.splitlines():
        line = raw.rstrip()
        low = line.lower()
        if low.startswith("### "):
            section = "attributes" if "attribute" in low or "dimension" in low else (
                "metrics" if "metric" in low or "measure" in low else None)
            last = None
            continue
        m = _SEM_LINE.match(line.strip())
        if m and section:
            typ = m.group("type").strip()
            base = re.sub(r"\(.*\)$", "", typ).strip()   # the checks compare base types (timestamp, decimal)
            last = {"name": m.group("name"), "type": base, "description": (m.group("desc") or "").strip()}
            if base != typ:
                last["type_full"] = typ
            out[section].append(last)
            continue
        if section == "metrics" and last is not None and line.strip() and "formula" not in last \
                and not line.lstrip().startswith(("#", "- **")):
            last["formula"] = line.strip()
    return out


# ── MCP access ───────────────────────────────────────────────────────────────────────────────

class McpRunner:
    """Calls the tenant's Mosaic MCP server through strategy_mcp.py (same sign-on as the connector)."""

    def __init__(self, base: str = "", mcp_url: str = "", server: str = "mosaic"):
        import strategy_auth as sa
        import strategy_mcp as sm
        self._sm = sm
        http = sa.SafeSession()
        cfg = sa.AuthConfig.from_env(base=base)
        meta = sm.discover(http, mcp_url, cfg.base, server)
        self.client = sm.McpClient(http, meta, cfg)
        self.client.start()

    def call(self, tool: str, arguments: dict) -> dict:
        return self.client.call(tool, arguments)


Runner = Any   # anything with call(tool, arguments) -> MCP tools/call result


class PendingReply(Exception):
    """Replay mode: the reply to this call has not been saved yet."""


def query_id(sql: str) -> str:
    """Stable file name stem for a query's saved reply."""
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()[:12]


def _moment(value: str) -> float | None:
    """A point in time from an ISO date-time (local time) or a file's modification time."""
    if not value:
        return None
    if os.path.exists(value):
        return os.path.getmtime(value)
    try:
        return datetime.datetime.fromisoformat(value).timestamp()
    except ValueError:
        raise SystemExit(f"--fresh-since: '{value}' is neither a file nor an ISO date-time")


class ReplayRunner:
    """Answers MCP calls from replies an agent saved after calling the connector tools itself — for
    sessions where this script cannot sign in (a cloud workspace with the Mosaic connector attached).

    Folder layout: `semantics.txt` holds the get_semantics reply; `<query id>.txt` holds each query
    reply, as the tool returned it (start the file with `ERROR:` when the tool reported an error).
    Calls with no saved reply are collected in `pending` and written to `pending.json`; save those
    replies and run the same command again until nothing is pending."""

    def __init__(self, folder: str, fresh_since: float | None = None):
        self.folder = folder
        self.pending: dict[str, dict[str, Any]] = {}
        # replies saved before this moment (a model change) are stale: ask again instead of reusing them
        self.fresh_since = fresh_since
        self.stale: list[str] = []

    def _read(self, name: str) -> dict | None:
        path = os.path.join(self.folder, name)
        if not os.path.exists(path):
            return None
        if self.fresh_since is not None and os.path.getmtime(path) < self.fresh_since:
            self.stale.append(name)
            return None
        with open(path, encoding="utf-8") as f:
            text = f.read()
        stripped = text.strip()
        if stripped.startswith("{"):
            try:
                payload = json.loads(stripped)
            except ValueError:
                payload = None
            if isinstance(payload, dict) and ({"content", "structuredContent", "isError"} & set(payload)):
                return payload
        if stripped.upper().startswith("ERROR:"):
            return {"isError": True, "content": [{"type": "text", "text": stripped[6:].strip()}]}
        return {"content": [{"type": "text", "text": text}]}

    def call(self, tool: str, arguments: dict) -> dict:
        key = "semantics" if tool == "get_semantics" else query_id(str(arguments.get("query", "")))
        name = f"{key}.txt"
        reply = self._read(name)
        if reply is None:
            self.pending[key] = {"id": key, "file": name, "tool": tool, "arguments": arguments}
            raise PendingReply(key)
        return reply

    def write_pending(self) -> str:
        os.makedirs(self.folder, exist_ok=True)   # a first run into a new replies folder
        path = os.path.join(self.folder, "pending.json")
        _write_json(path, {"folder": self.folder, "count": len(self.pending),
                           "stale_asked_again": len(set(self.stale)),
                           "instructions": "Call each tool with its arguments; save the reply text to "
                                           "<folder>/<file> (start it with ERROR: if the tool failed); "
                                           "then run the same command again.",
                           "calls": list(self.pending.values())})
        return path


# ── scope ────────────────────────────────────────────────────────────────────────────────────

def profile_sql(model: str, attribute: str, where: str = "") -> str:
    col = quote_ident(attribute)
    clause = f" WHERE {where}" if where else ""
    return (f"SELECT COUNT(DISTINCT {col}) AS distinct_values, MIN({col}) AS min_value, "  # nosec B608  # identifiers are quoted; the connector is read-only
            f"MAX({col}) AS max_value FROM {quote_model(model)}{clause}")


def attribute_text(col: str) -> str:
    """An attribute's value as text, for a query that reads attributes only (no metric in it). A bare CAST, like any
    simple expression and like COUNT(DISTINCT), is worked out on one table Mosaic picks, so an attribute several tables
    hold lists that table's values only (GA tenant: 347 of 365 dates, 972 of 1,495 loans), with no error, also inside
    a subquery with ORDER BY ... LIMIT; on the beta tenant it fails outright for a time attribute's form in such a
    subquery. Inside a CASE the whole list comes back (both tenants, live 2026-12-17)."""
    return f"CASE WHEN {col} IS NOT NULL THEN CAST({col} AS VARCHAR) END"


def sample_sql(model: str, attribute: str, limit: int, where: str = "") -> str:
    """Distinct values as text: the CAST keeps the connector from formatting numbers (202,003)."""
    col = quote_ident(attribute)
    clause = f" WHERE {where}" if where else ""
    return (f"SELECT DISTINCT {attribute_text(col)} AS value FROM {quote_model(model)}{clause} "  # nosec B608  # identifiers are quoted; the connector is read-only
            f"ORDER BY 1 LIMIT {int(limit)}")


def sample_batch_sql(model: str, attributes: list[str], limit: int, where: str = "") -> str:
    clause = f" WHERE {where}" if where else ""
    parts = [f"SELECT DISTINCT '{a.replace(chr(39), chr(39) * 2)}' AS attribute, "  # nosec B608  # literal escaped, identifiers quoted
             f"{attribute_text(quote_ident(a))} AS value FROM {quote_model(model)}{clause}" for a in attributes]
    return " UNION ALL ".join(parts) + f" ORDER BY 1, 2 LIMIT {int(limit)}"  # nosec B608  # identifiers are quoted; the connector is read-only


def _sample_values(runner: Runner, project: str, model: str, wanted: dict[str, float], where: str,
                   batch: int) -> dict[str, Any]:
    """name → list of values | "pending" | None (failed). Batches attributes with UNION ALL; a failed
    batch, or one its LIMIT cut, falls back to one query per attribute."""
    out: dict[str, Any] = {}
    names = list(wanted)
    for start in range(0, len(names), max(batch, 1)):
        chunk = names[start:start + max(batch, 1)]
        if len(chunk) > 1:
            limit = int(sum(wanted[n] for n in chunk)) + len(chunk) + 10
            try:
                parsed = parse_query_result(runner.call("query", {"project": project,
                                                                  "query": sample_batch_sql(model, chunk, limit, where)}))
            except PendingReply:
                out.update({n: "pending" for n in chunk})
                continue
            if parsed["ok"] and len(parsed["rows"]) < limit:   # else cut: the distinct counts it comes from can be low
                for n in chunk:
                    out[n] = [r.get("value") for r in parsed["rows"] if r.get("attribute") == n]
                continue
        for n in chunk:
            try:
                parsed = parse_query_result(runner.call("query", {"project": project,
                                                                  "query": sample_sql(
                    model, n, 4 * int(wanted[n]) + 50, where)}))
            except PendingReply:
                out[n] = "pending"
                continue
            out[n] = [r.get("value") for r in parsed["rows"]] if parsed["ok"] else None
    return out


def profile_batch_sql(model: str, attributes: list[str], where: str = "") -> str:
    cols = []
    for i, a in enumerate(attributes):
        c = quote_ident(a)
        cols += [f"COUNT(DISTINCT {c}) AS d{i}", f"MIN({c}) AS n{i}", f"MAX({c}) AS x{i}"]
    clause = f" WHERE {where}" if where else ""
    return f"SELECT {', '.join(cols)} FROM {quote_model(model)}{clause}"  # nosec B608  # identifiers are quoted; the connector is read-only


def _profile_rows(runner: Runner, project: str, model: str, names: list[str], where: str,
                  batch: int) -> dict[str, dict[str, Any]]:
    """name → {"distinct_values", "min", "max"} | {"error"} | {"pending"}. Batches several attributes
    per query; a failed batch falls back to one query per attribute."""
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(names), max(batch, 1)):
        chunk = names[start:start + max(batch, 1)]
        if len(chunk) > 1:
            try:
                parsed = parse_query_result(runner.call("query", {"project": project,
                                                                  "query": profile_batch_sql(model, chunk, where)}))
            except PendingReply:
                out.update({n: {"pending": True} for n in chunk})
                continue
            if parsed["ok"] and parsed["rows"]:
                row = parsed["rows"][0]
                for i, n in enumerate(chunk):
                    out[n] = {"distinct_values": svm.number(row.get(f"d{i}")), "min": row.get(f"n{i}"),
                              "max": row.get(f"x{i}")}
                continue
        for n in chunk:
            try:
                parsed = parse_query_result(runner.call("query", {"project": project,
                                                                  "query": profile_sql(model, n, where)}))
            except PendingReply:
                out[n] = {"pending": True}
                continue
            if not parsed["ok"] or not parsed["rows"]:
                out[n] = {"error": parsed["error"] or "no rows"}
                continue
            row = parsed["rows"][0]
            out[n] = {"distinct_values": svm.number(row.get("distinct_values")), "min": row.get("min_value"),
                      "max": row.get("max_value")}
    return out


def scope_model(runner: Runner, project: str, model: str, *, profile: bool = True, where: str = "",
                sample_max: int = 30, max_attributes: int = 200, profile_batch: int = 8,
                reuse_from: dict | None = None, export: dict | None = None, reach: bool = True, ask_reach: bool = False,
                log: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    sem_result = runner.call("get_semantics", {"project": project, "model": model})
    if sem_result.get("isError"):
        raise SystemExit(f"get_semantics: {tool_text(sem_result)[:300]}")
    semantics = parse_semantics(tool_text(sem_result))
    if not semantics["attributes"] and not semantics["metrics"]:
        raise SystemExit("get_semantics returned no attributes or metrics (is the model certified?)")
    from_export = formulas_from_export(semantics["metrics"], export)
    columns: dict[str, dict[str, str]] = {}
    if not export and semantics["metrics"] and not any(m.get("formula") for m in semantics["metrics"]):
        # a model enabled for AI: get_semantics shows neither its formulas nor its descriptions, SHOW COLUMNS both
        shown = _execute(runner, project, f'SHOW COLUMNS FROM "{model}"', 5000)
        columns = column_comments(shown["rows"]) if shown["ok"] else {}
        for m in semantics["metrics"]:
            formula = (columns.get(m["name"].casefold()) or {}).get("formula")
            if formula:
                m["formula"], m["formula_source"] = formula, "show_columns"
    mark_multi_table_metrics(semantics["metrics"], export)
    out: dict[str, Any] = {"version": 1, "project": project, "model": model,
                           "generated": time.strftime("%Y-%m-%d"), "profile_where": where or None,
                           "attributes": semantics["attributes"], "metrics": semantics["metrics"],
                           "notes": {"undescribed_attributes": [a["name"] for a in semantics["attributes"]
                                                                if not a["description"]],
                                     "undescribed_metrics": [m["name"] for m in semantics["metrics"]
                                                             if not m["description"]]}}
    no_formula = [m["name"] for m in semantics["metrics"] if not m.get("formula")]
    if from_export:
        out["notes"]["formulas_from_export"] = from_export
    if no_formula and len(no_formula) == len(semantics["metrics"]):
        out["notes"]["no_formulas"] = ("the connector shows no metric formulas: the anchor, the fact tables and "
                                       "the metric checks need them; run scope with --model-export")
    elif no_formula:
        out["notes"]["metrics_without_formula"] = no_formula
    if not profile:   # no attribute profiles, but still the anchor (one cheap COUNT query per eight metrics)
        out["anchor"] = choose_anchor(runner, project, model, semantics["metrics"], where, profile_batch)
        out.update(fact_structure(runner, project, out, export=export, where=where, reach=reach and bool(export),
                                  log=log))
        if export:
            out["export_checks"] = export_checks(out, export)
        out["maturity"] = maturity_signals(out)
        return out
    # a time attribute's __start timestamp holds the same periods as its __id: not profiled (saves replay queries)
    starts = {c["name"] for cols in time_attribute_columns(semantics["attributes"]).values() for c in cols
              if form_alias(c["name"].lower()).endswith("__start")}
    for a in semantics["attributes"]:
        if a["name"] in starts:
            a["profile"] = {"skipped": "a time attribute's start timestamp: same periods as its __id"}
    todo = [a for a in semantics["attributes"] if a["name"] not in starts][:max_attributes]
    if reuse_from:   # verify-changes after metric-only phases: same name and type -> the previous round's profile
        out["notes"]["profiles_reused"] = reuse_profiles(out, reuse_from)
        todo = [a for a in todo if not a.get("profile")]
    log(f"profile {len(todo)} attributes, {profile_batch} per query")
    profiles = _profile_rows(runner, project, model, [a["name"] for a in todo], where, profile_batch)
    wanted = {a["name"]: (profiles.get(a["name"]) or {}).get("distinct_values") for a in todo}
    wanted = {n: d for n, d in wanted.items() if d is not None and 0 < d <= sample_max}
    samples = _sample_values(runner, project, model, wanted, where, profile_batch)
    for attr in todo:
        prof = profiles.get(attr["name"]) or {"error": "not profiled"}
        if attr["name"] in samples:
            if samples[attr["name"]] == "pending":
                prof["values_pending"] = True
            else:
                prof["values"] = samples[attr["name"]]
        attr["profile"] = prof
    skipped = len(semantics["attributes"]) - len(starts) - max_attributes
    if skipped > 0:
        out["notes"]["unprofiled_attributes"] = skipped
    bad = unqueryable_attributes(semantics["attributes"])
    if bad:
        out["notes"]["unqueryable_attributes"] = bad
    passed = semantics_descriptions(semantics, export, columns)
    if passed:
        out["notes"]["semantics_descriptions"] = passed
    out["anchor"] = choose_anchor(runner, project, model, semantics["metrics"], where, profile_batch)
    reused = reuse_fact_structure(out, reuse_from) if reuse_from and not export else None
    out.update(reused or fact_structure(runner, project, out, export=export, where=where, reach=reach,
                                        ask_reach=ask_reach, log=log))
    if out.get("reach_not_asked"):
        out["notes"]["reach_not_asked"] = (
            f"which attribute reaches which fact table was not asked: it would take {out['reach_not_asked']} queries. The "
            f"model export answers it with none: run build_mosaic.py export-model and scope again with --model-export "
            f"(or --ask-reach to send the queries). Until then later checks use the model's one anchor")
    if export:
        out["export_checks"] = export_checks(out, export)
    if out.get("reach_waiting"):   # replay: the period test needs the entity, which needs reach
        out["maturity"] = maturity_signals(out)
        return out
    prev = (reuse_from or {}).get("period") if isinstance(reuse_from, dict) else None
    if prev and prev.get("kind") in ("snapshot", "event", "mixed") and prev.get("attribute") == guess_period(out):
        period = {**prev, "reused": True}   # a metric-only round doesn't change which periods each entity has
    else:
        period = period_profile(runner, project, model, out, where)
    if period:
        out["period"] = period
    out["maturity"] = maturity_signals(out)
    return out


_DEDUP_SUFFIX = re.compile(r"_\d+$")
_COLUMN_NOT_FOUND = re.compile(r"COLUMN_NOT_FOUND|column .{0,80}(cannot be resolved|not found)", re.I)


def connector_spelling(name: str) -> str | None:
    """Another spelling of a listed form column: get_semantics lists '<attribute>__<form>', and queries take
    that alias, except when the attribute's own name ends in '_' ('month_' listed as 'month___id': the alias
    is then read as 'month (_id)', seen 2026-11-24); its plain form '<attribute> (<form>)' works."""
    m = re.match(r"^(?P<base>.*_)__(?P<form>[^_]\w*)$", name)
    return f"{m.group('base')} ({m.group('form')})" if m else None


def column_comments(rows: list[dict] | None) -> dict[str, dict[str, str]]:
    """SHOW COLUMNS rows -> {column (lowercase): {"description", "formula"}}. Its comments hold the model's own text; a
    metric's is the description, a line break (sent as a backslash and an n) and the formula."""
    out = {}
    for r in rows or []:
        raw = str(r.get("Comment") or r.get("comment") or "").strip()
        try:
            c = json.loads(raw) if raw.startswith("{") else {"description": raw}
        except ValueError:
            c = {"description": raw}
        text, formula = str(c.get("description") or ""), ""
        if "attributeName" not in c:
            *head, last = re.split(r"\\n|\n", text)
            if (head and re.search(r"[({]", last)) or re.match(r"\s*(\w+\s*)?\(.*\)", last):
                text, formula = "\n".join(head), last.strip()
        out[str(r.get("Column") or r.get("column") or "").casefold()] = {"description": text.strip(), "formula": formula}
    return out


_READ_AS_FLAG = re.compile(r"^\s*(indicates|represents|shows|captures|specifies|denotes|identifies)\s+(whether|if)\b", re.I)


def described_as_flags(metrics: list[dict], own: dict[str, list[str]]) -> list[str]:
    """Metrics that sum or count something and whose generated text says they tell whether something holds: the
    text took the column behind the metric for the metric (seen live 2026-12-23). Not when the model says so too."""
    return [m["name"] for m in metrics
            if re.match(r"\s*(sum|count)\s*\(", str(m.get("formula") or ""), re.I)
            and _READ_AS_FLAG.match(str(m.get("description") or ""))
            and not any(re.search(r"\bwhether\b|\bflag\b", t) for t in own.get(m["name"].casefold()) or [])]


def semantics_descriptions(semantics: dict, export: dict | None,
                           columns: dict[str, dict[str, str]] | None = None) -> dict[str, Any] | None:
    """How many of the model's own descriptions (from the export, else from SHOW COLUMNS) get_semantics shows
    verbatim. On a model enabled for AI it shows generated text instead (seen 2026-12-01: 0 of 20; 2026-12-23: 0 of 83)."""
    model = _export_model(export)
    if not model and not columns:
        return None
    own: dict[str, list[str]] = {n: [_norm_text(c["description"])] for n, c in (columns or {}).items()
                                 if c["description"]} if not model else {}
    names = set(columns or {}) if not model else set()   # every object, described or not
    model = model or {}
    for kind in ("attributes", "factMetrics", "metrics"):
        for o in model.get(kind) or []:
            info = o.get("information") or {}
            names.add(str(info.get("name") or "").casefold())
            # an attribute's form can carry its own text, and the connector then shows that one
            texts = [_norm_text(t) for t in [info.get("description")] + [f.get("description") for f in o.get("forms") or []]
                     if str(t or "").strip()]
            if texts:   # a metric can share its name with an attribute: get_semantics then lists it as '<name>_1'
                own.setdefault(str(info.get("name") or "").casefold(), []).extend(texts)
    entries = [(e["name"], _norm_text(e.get("description") or "")) for sec in ("attributes", "metrics")
               for e in semantics.get(sec) or []]
    listed: dict[str, str] = {}
    for name, text in entries:
        listed.setdefault(name.casefold(), text)
    # 'region (code)' stands for region, and 'sales_1' for sales, only when no object has that exact name: a metric
    # 'orders (all)' is an object of its own and says nothing about 'orders'
    for name, text in entries:
        if name.casefold() not in names:
            listed.setdefault(_base_name(name), text)
            listed.setdefault(_DEDUP_SUFFIX.sub("", name.casefold()), text)
    both = [n for n in own if n in listed]
    if not both:
        return None
    rewritten = sorted(n for n in both if not any(t in listed[n] for t in own[n]))
    verbatim = len(both) - len(rewritten)
    flags = described_as_flags(semantics.get("metrics") or [], own)
    return {"compared": len(both), "verbatim": verbatim, **({"rewritten": rewritten} if rewritten else {}),
            **({"described_as_flag": flags} if flags else {}),
            "note": ("get_semantics shows the model's descriptions" if verbatim >= 0.8 * len(both) else
                     "get_semantics shows its own text for most descriptions (the model is enabled for AI): what the "
                     "model's descriptions say doesn't reach analysts there. A write_ai_descriptions action puts the "
                     "model's own texts in place of the generated ones; rename_describe writes both")}


def rewrites_descriptions(scope: dict | None) -> bool | None:
    """True when this model's get_semantics serves generated text in place of the author's descriptions, False when
    it passes them through, None when scope couldn't compare (it needs the model export). It differs by model,
    even inside one project (seen live 2026-12-02), so it is never assumed from the tenant."""
    passed = ((scope or {}).get("notes") or {}).get("semantics_descriptions") or {}
    if not passed.get("compared"):
        return None
    return passed.get("verbatim", 0) < 0.8 * passed["compared"]


CARRIER_KINDS = ("name", "metric", "show_columns_only")
_USAGE_HINT = re.compile(r"^\s*use\s+(this\s+|it\s+)?(for|to)\b", re.I)   # "Use for hires by month.": where to look


def caveat_sentences(description: str) -> list[str]:
    """The sentences of a description that tell the analyst how (not) to use the object: they hold a caveat marker
    (only, not, excludes, use ...) or a function to read it with. The ones a rewrite must not lose. A sentence that
    only says what the object is for ("Use for hires by month.") isn't one."""
    out = []
    for sent in _SENTENCE_SPLIT.split(str(description or "").strip()):
        t = _sentence_tokens(sent)
        markers = t["markers"] - ({"use", "each", "all", "every", "do"} if _USAGE_HINT.match(sent) else set())
        if sent.strip() and (markers or t["functions"]):
            out.append(sent.strip())
    return out


def item_carriers(item: dict) -> list[dict]:
    """A rename_describe item's `carrier`: one object or a list of them."""
    c = item.get("carrier")
    return [x for x in (c if isinstance(c, list) else [c]) if isinstance(x, dict)]


def uncovered_caveats(item: dict) -> list[str]:
    """The item's caveats no carrier names. A carrier with no `caveat` stands for all of them."""
    carriers = item_carriers(item)
    return [s for s in caveat_sentences(item.get("description") or "")
            if not any(not c.get("caveat") or _norm_text(c["caveat"]) in _norm_text(s) for c in carriers)]


def caveat_report(items: list[dict], scope: dict | None, created: Iterable[str]) -> tuple[list[dict], list[str]]:
    """(what carries each planned description's caveats, problems). items: rename_describe items with `finding`.
    `carrier.kind`: "name" (the item's new or current name says it), "metric" (`metric` is right however it is
    used), "show_columns_only" (decided: only readers of SHOW COLUMNS get it)."""
    known = {str(m.get("name") or "").casefold() for m in (scope or {}).get("metrics") or []}
    known |= {_DEDUP_SUFFIX.sub("", n) for n in known} | {str(n).casefold() for n in created}
    report, problems = [], []
    for it in items:
        obj = str(it.get("new_name") or it.get("current_name") or "")
        for c in item_carriers(it):
            if c.get("kind") not in CARRIER_KINDS:
                problems.append(f"{it.get('finding')}: carrier of '{obj}': kind must be one of {', '.join(CARRIER_KINDS)}")
            elif c["kind"] == "metric" and not c.get("metric"):
                problems.append(f"{it.get('finding')}: carrier of '{obj}': kind metric needs `metric`, its name")
            elif c["kind"] == "metric" and scope and str(c["metric"]).casefold() not in known:
                problems.append(f"{it.get('finding')}: carrier of '{obj}': no metric named '{c['metric']}' in the model "
                                f"or the plan")
            if c.get("caveat") and not any(_norm_text(c["caveat"]) in _norm_text(s)
                                           for s in caveat_sentences(it.get("description") or "")):
                problems.append(f"{it.get('finding')}: carrier of '{obj}': its caveat isn't a sentence of the "
                                f"description: '{str(c['caveat'])[:80]}'")
        caveats = caveat_sentences(it.get("description") or "")
        if caveats:
            report.append({"finding": it.get("finding"), "object": obj, "caveats": caveats,
                           "carriers": item_carriers(it), "without_carrier": uncovered_caveats(it)})
    return report, problems


def unqueryable_attributes(attrs: list[dict]) -> list[dict[str, Any]]:
    """Listed attribute columns whose profile query failed because the connector can't find the column it
    lists: analysts and agents can't use them under the listed name."""
    out = []
    for a in attrs:
        err = str((a.get("profile") or {}).get("error") or "")
        if err and _COLUMN_NOT_FOUND.search(err):
            out.append({"name": a["name"], "error": err[:200],
                        **({"try_as": connector_spelling(a["name"])} if connector_spelling(a["name"]) else {})})
    return out


def connector_formula(text: str) -> str:
    """An export metric expression in the connector's shape: 'Sum<UseLookupForAttributes=False>([Sales]){~+}'
    is 'Sum({Sales})', 'Count<Distinct=True>(Order@ID){~+}<[%Filter 1%]>' is 'Count(Order (ID))'."""
    t = re.sub(r"<\[[^\]]*\][^<>]*>", "", text)           # a condition ('<[%Filter 1%];+>'): the connector shows none
    t = re.sub(r"\{~[^{}]*\}", "", t)                       # the level ('{~+}', '{~+,![Status]+}')
    t = re.sub(r"(\w)<[^<>]*>\s*\(", r"\1(", t)              # function parameters
    t = re.sub(r"\[([^\[\]]+)\]", r"{\1}", t)                # metric references
    t = re.sub(r"([A-Za-z][\w ]*?)@(\w+)", r"\1 (\2)", t)     # attribute form
    return re.sub(r"\s+", " ", t).strip()


def formulas_from_export(metrics: list[dict], export: dict | None) -> list[str]:
    """Some models' connector shows no metric formulas (seen 2026-11-24): fill each missing one from the
    export, in the connector's own shape: a fact metric as '<function>(<TABLE>.<column>)', a derived metric as
    its expression. The connector names a metric 'x_1' when an attribute is also called 'x'. Returns the names
    filled."""
    model = _export_model(export)
    if not model:
        return []
    found: dict[str, str] = {}
    for fm in model.get("factMetrics") or []:
        name = str((fm.get("information") or {}).get("name") or "").casefold()
        exprs = ((fm.get("fact") or {}).get("expressions") or []) + (fm.get("expressions") or [])
        hit = next(((str((e.get("expression") or {}).get("text") or ""), str(t.get("name")))
                    for e in exprs for t in e.get("tables") or [] if t.get("name")), None)
        if name and hit and hit[0]:
            found[name] = f"{fm.get('function') or 'sum'}({hit[1]}.{hit[0]})"
    for mm in model.get("metrics") or []:
        name = str((mm.get("information") or {}).get("name") or "").casefold()
        text = str((mm.get("expression") or {}).get("text") or "")
        if name and text:
            found.setdefault(name, connector_formula(text))
    filled = []
    for m in metrics:
        if m.get("formula"):
            continue
        key = m["name"].casefold()
        formula = found.get(key) or found.get(_DEDUP_SUFFIX.sub("", key))
        if formula:
            m["formula"], m["formula_source"] = formula, "export"
            filled.append(m["name"])
    return filled


def _fact_metric_tables(model: dict) -> dict[str, list[str]]:
    """Per fact metric (lowercase name): the tables its expressions read, in export order."""
    out: dict[str, list[str]] = {}
    for fm in model.get("factMetrics") or []:
        name = str((fm.get("information") or {}).get("name") or "").casefold()
        exprs = ((fm.get("fact") or {}).get("expressions") or []) + (fm.get("expressions") or [])
        tabs = [str(t.get("name")) for e in exprs for t in e.get("tables") or [] if t.get("name")]
        if name and tabs:
            out[name] = list(dict.fromkeys(tabs))
    return out


def mark_multi_table_metrics(metrics: list[dict], export: dict | None) -> list[str]:
    """A fact metric can read one column on several tables (a detail table and a summary of it): Mosaic answers
    from whichever table has the query's attributes, so its row count depends on the query (seen 2026-11-24:
    972 rows ungrouped, 3,500 grouped by a detail attribute; same total). The connector shows one table. Sets
    `reads_tables` on such metrics, from the export; returns their names."""
    model = _export_model(export)
    if not model:
        return []
    tabs = _fact_metric_tables(model)
    out = []
    for m in metrics:
        key = m["name"].casefold()
        t = tabs.get(key) or tabs.get(_DEDUP_SUFFIX.sub("", key))
        if t and len(t) > 1:
            m["reads_tables"] = t
            out.append(m["name"])
    return out


def raw_fact_metrics(metrics: list[dict]) -> list[str]:
    """Raw numeric fact metrics (one column, one aggregation): the ones that read fact rows directly."""
    return [m["name"] for m in metrics if m.get("formula") and _RAW_METRIC.match(m["formula"].strip())
            and (m.get("type") or "").lower() in _NUMERIC]


def anchor_sql(model: str, metrics: list[str], where: str = "") -> str:
    cols = ", ".join(f"CAST(COUNT({quote_ident(n)}) AS VARCHAR) AS c{i}" for i, n in enumerate(metrics))
    clause = f" WHERE {where}" if where else ""
    return f"SELECT {cols} FROM {quote_model(model)}{clause}"  # nosec B608  # identifiers are quoted; the connector is read-only


def choose_anchor(runner: Runner, project: str, model: str, metrics: list[dict], where: str = "",
                  batch: int = 8) -> dict[str, Any] | None:
    """The fullest raw fact metric, to count fact rows with. An aggregate over attributes only runs on the
    attributes' lookups (real or virtual), not on the fact, so row counts and conditions in generated SQL
    use COUNT(<anchor>) / COUNT(CASE WHEN ... THEN <anchor> END). COUNT skips blanks, hence the fullest."""
    names = raw_fact_metrics(metrics)
    counts: dict[str, float] = {}
    for start in range(0, len(names), max(batch, 1)):
        chunk = names[start:start + max(batch, 1)]
        try:
            parsed = parse_query_result(runner.call("query", {"project": project,
                                                              "query": anchor_sql(model, chunk, where)}))
        except PendingReply:
            continue
        if parsed["ok"] and parsed["rows"]:
            row = parsed["rows"][0]
            for i, n in enumerate(chunk):
                v = _num(row.get(f"c{i}"))
                if v is not None:
                    counts[n] = v
    if not counts:
        return None
    best = max(counts.values())
    several = {m["name"] for m in metrics if len(m.get("reads_tables") or []) > 1}
    tied = sorted((n for n in names if counts.get(n) == best), key=lambda n: n in several)   # the fullest, in model
    # order; a metric reading several tables last: its row count depends on the query (which table answers)
    name, tie_note = tied[0], None
    if len(tied) > 1:
        name, tie_note = _anchor_tie_break(runner, project, model, tied, metrics, where, batch)
    out = {"metric": name, "non_blank": best,
            "counts": dict(sorted(counts.items(), key=lambda kv: -kv[1])),
            "note": "Count fact rows with COUNT(<anchor>), and conditions with COUNT(CASE WHEN ... THEN <anchor> "
                    "END). Aggregates over attributes only read the attributes' lookups, not the fact. A model "
                    "with several fact tables needs one anchor per fact."}
    if tie_note:
        out["tie_break"] = tie_note
    return out


_EMPTY_DESCRIPTION = re.compile(r"\b(empty|unused|deprecated|obsolete|do not use|don't use|not populated|not loaded|"
                                r"no data|placeholder)\b", re.I)


def _anchor_tie_break(runner: Runner, project: str, model: str, tied: list[str], metrics: list[dict],
                      where: str = "", batch: int = 8) -> tuple[str, str]:
    """Among metrics filled on equally many rows, prefer one that holds values: not described as empty or
    unused, and not 0 on every row. A column that is all 0 counts rows today but reads nothing, and a later load
    that leaves it NULL would break every count built on it. One query (MAX(ABS(...))), only on a tie."""
    desc = {m["name"]: m.get("description") or "" for m in metrics}
    ordered = sorted(tied, key=lambda n: bool(_EMPTY_DESCRIPTION.search(desc.get(n, ""))))   # stable: model order
    clause = f" WHERE {where}" if where else ""
    for start in range(0, len(ordered), max(batch, 1)):
        chunk = ordered[start:start + max(batch, 1)]
        parts = ", ".join(f"CAST(MAX(ABS({quote_ident(n)})) AS VARCHAR) AS z{i}" for i, n in enumerate(chunk))
        sql = f"SELECT {parts} FROM {quote_model(model)}{clause}"  # nosec B608  # identifiers are quoted; the connector is read-only
        try:
            parsed = parse_query_result(runner.call("query", {"project": project, "query": sql}))
        except PendingReply:
            break
        row = (parsed.get("rows") or [{}])[0] if parsed.get("ok") else {}
        for i, n in enumerate(chunk):
            if (_num(row.get(f"z{i}")) or 0) > 0:
                return n, (f"{len(tied)} metrics tie on non-blank rows; '{n}' is the first that holds non-zero values"
                           + (" and isn't described as empty" if ordered[0] == n and n != tied[0] else ""))
        if not parsed.get("ok"):
            break
    first = ordered[0]
    return first, (f"{len(tied)} metrics tie on non-blank rows; no non-zero check was possible, so '{first}' is the "
                   f"first not described as empty" if first != tied[0] else
                   f"{len(tied)} metrics tie on non-blank rows and none showed a non-zero value; '{first}' is first")


# one aggregation of one column: "sum(table.csv.{Net Sales})", or with no braces when the column has no space
# ("sum(retail_orders.xlsx.Quantity)")
# a table must come before the column: "Sum({Other Metric})" is a metric built on a metric, not a fact
_RAW_METRIC = re.compile(r"^(sum|avg|min|max|count)\(\s*[^(){}]+\.(\{[^{}]+\}|[A-Za-z_]\w*)\s*\)$", re.I)
_DEFAULT_NAME = re.compile(r"^(total|sum of|average|avg|count of|count)\b.*\(.*\)$|^[a-z0-9]+(_[a-z0-9]+)+$", re.I)
_ATTRIBUTE_LIKE = re.compile(r"\b(id|code|key|number|zip|postal|year|month|flag|indicator|status|type)\b", re.I)
_NUMERIC = ("bigint", "integer", "int", "double", "decimal", "real", "float", "smallint", "tinyint")
def _weighted_part(m: dict) -> bool:
    """A weighted average's numerator (Sum(rate * weight)) or denominator is meant to be summed."""
    return bool(re.search(r"\b(numerator|denominator|weight|weighted)\b", _words(m.get("name") or ""))
                or "*" in (m.get("formula") or ""))


# words naming a value that doesn't add up across rows; not 'term', which also names a horizon ('long term spend')
_SUMMED_NONADDITIVE = re.compile(r"\b(rate|ratio|score|percent|percentage|pct|age|months|price|index|per|"
                                 r"average|avg|mean|latitude|longitude)\b", re.I)


def _plain_number(value: Any) -> str:
    return str(value or "").replace(",", "").strip()


_TEXT_TYPES = ("varchar", "char", "string", "text")
_DATE_NAME = re.compile(r"\b(date|period|month|day|as of|asof|effective|yyyymm|dt|yearmonth|year month)\b", re.I)
_ID_NAME = re.compile(r"\b(id|key|number|no|nbr|num|code|sequence|seq)\b", re.I)
_DATE_TEXT = re.compile(r"\b(date|month|period|YYYY-?MM(-?DD)?)\b", re.I)


def _value_pattern(value: str, numeric: bool) -> str:
    """The date pattern one value follows, checked as a real calendar date; '' when it isn't one."""
    v = _plain_number(value) if numeric else str(value).strip()
    if numeric and re.fullmatch(r"\d+\.0+", v):
        v = v.split(".")[0]
    for pattern, rx, fmt in (("yyyyMM", r"\d{6}", "%Y%m"), ("yyyyMMdd", r"\d{8}", "%Y%m%d"),
                             ("yyyy-MM", r"\d{4}-\d{2}", "%Y-%m"), ("yyyy-MM-dd", r"\d{4}-\d{2}-\d{2}", "%Y-%m-%d")):
        if numeric and "-" in pattern:
            continue
        if re.fullmatch(rx, v):
            try:
                d = datetime.datetime.strptime(v, fmt)
            except ValueError:
                return ""
            return pattern if 1900 <= d.year <= 2199 else ""
    return ""


def stored_date_pattern(attr: dict) -> str:
    """The pattern of a date stored as a number or as text (yyyyMM, yyyyMMdd; text also yyyy-MM, yyyy-MM-dd),
    or ''. Every sampled value and the min and max must be valid dates of one pattern (a 6- or 8-digit code
    can match at its extremes only by chance), and a second signal is needed: a date-like name (date,
    period, month, as of, effective), or a description that says it is a date. A name that reads as an
    identifier (id, key, number, code, sequence) needs the description."""
    typ = (attr.get("type") or "").lower()
    numeric, text = typ in _NUMERIC, typ in _TEXT_TYPES
    if not (numeric or text):
        return ""
    desc = attr.get("description") or ""
    words = _words(attr.get("name") or "")
    described = bool(_DATE_TEXT.search(desc))
    named = bool(_DATE_NAME.search(words)) and not _ID_NAME.search(words)
    prof = attr.get("profile") or {}
    values = [v for v in list(prof.get("values") or []) + [prof.get("min"), prof.get("max")]
              if v not in (None, "") and str(v).strip().lower() not in ("null", "none")]
    if numeric:   # a NULL rendered as 0 by CAST is not a value
        values = [v for v in values if _plain_number(v) not in ("0", "0.0")]
    patterns = {_value_pattern(v, numeric) for v in values}
    if values and len(patterns) == 1 and "" not in patterns and len({str(v) for v in values}) >= 2:
        return next(iter(patterns)) if (named or described) else ""
    hit = re.search(r"\bYYYY-?MM(-?DD)?\b", desc)
    if not values and hit and (named or described):
        return ("yyyyMMdd" if hit.group(1) else "yyyyMM") if numeric else ("yyyy-MM-dd" if hit.group(1) and "-" in hit.group(0)
                                                                          else "yyyyMMdd" if hit.group(1) else
                                                                          "yyyy-MM" if "-" in hit.group(0) else "yyyyMM")
    return ""


def looks_like_integer_date(attr: dict) -> bool:
    """A number stored as a date (see stored_date_pattern)."""
    return (attr.get("type") or "").lower() in _NUMERIC and bool(stored_date_pattern(attr))


def looks_like_stored_date(attr: dict) -> bool:
    """A date stored as a number or as text."""
    return bool(stored_date_pattern(attr))


_HELPER_METRIC = re.compile(r"\b(numerator|denominator|helper)\s*$", re.I)
TIME_INTERVALS = ("year", "quarter", "month", "week", "day")


def time_attribute_columns(attrs: list) -> dict[str, list[dict]]:
    """Studio time attributes by name: '<t>__id' with a timestamp '<t>__start' beside it (and often '<t>__desc'), in
    either spelling ('<date> (month)__id', '<date> (month) (id)', 'order month (id)').
    Their __id is a yyyyMM-style number by design, not a date stored as a number. Takes attribute dicts; a list
    of names finds none (no types)."""
    by = {form_alias((a.get("name") or "").lower()): a for a in attrs if isinstance(a, dict)}
    out: dict[str, list[dict]] = {}
    for n, a in by.items():
        if not n.endswith("__id"):
            continue
        base = n[:-len("__id")]
        start = by.get(base + "__start")
        if start and (start.get("type") or "").lower().startswith(("timestamp", "date")):
            out[base] = [x for x in (a, start, by.get(base + "__desc")) if x]
    return out


def has_time_attributes(name: str, all_names: list) -> bool:
    """Studio's time attributes show on the connector as '<date> (<interval>)__id / __start / __desc'. Renamed ones
    ('month__id') belong to the date their descriptions name, or to the only date when the model has one.
    all_names: attribute names, or attribute dicts (needed for renamed time attributes)."""
    names = [time_form_alias((n.get("name") or "") if isinstance(n, dict) else n) for n in all_names]
    pre = name.lower() + " ("
    if any(n.lower().startswith(pre) and n.lower().endswith(")__id")
           and n.lower()[len(pre):-len(")__id")] in TIME_INTERVALS for n in names):
        return True
    renamed = {b: cols for b, cols in time_attribute_columns(all_names).items()
               if not re.search(r" \((" + "|".join(TIME_INTERVALS) + r")\)$", b)}
    if not renamed:
        return False
    texts = [" ".join((c.get("description") or "") for c in cols).lower() for cols in renamed.values()]
    if any(name.lower() in t for t in texts):
        return True
    dates = [a for a in all_names if isinstance(a, dict) and "__" not in (a.get("name") or "")
             and (a.get("type") or "").lower() in ("date", "timestamp")]
    named_elsewhere = [d for d in dates if any((d.get("name") or "").lower() in t for t in texts)]
    return len(dates) == 1 and dates[0].get("name", "").lower() == name.lower() and not named_elsewhere


def date_pattern(attr: dict) -> str:
    """The pattern a date stored as a number or text follows (for set-column-types ... date <pattern>)."""
    return stored_date_pattern(attr)


def maturity_signals(scope: dict) -> dict[str, Any]:
    """Signals from the scope and an estimated maturity level (memory/reference_model_assessment.md
    "Maturity levels"). An estimate to confirm during the assessment, not a grade."""
    attrs = scope.get("attributes") or []
    metrics = scope.get("metrics") or []
    time_cols = {c["name"].lower() for cols in time_attribute_columns(attrs).values() for c in cols}
    names = [a["name"].lower() for a in attrs if a["name"].lower() not in time_cols]   # they decode no code
    described = sum(1 for o in attrs + metrics if (o.get("description") or "").strip())
    total = len(attrs) + len(metrics) or 1
    derived = [m["name"] for m in metrics if m.get("formula") and not _RAW_METRIC.match(m["formula"].strip())
               and not _HELPER_METRIC.search(m["name"])]   # a weighted average's helpers are one metric, not three
    default_named = [o["name"] for o in attrs + metrics if _DEFAULT_NAME.match(o["name"].strip())]
    attribute_like_metrics = [m["name"] for m in metrics if _ATTRIBUTE_LIKE.search(_words(m["name"]))
                              and m.get("formula") and _RAW_METRIC.match(m["formula"].strip())]
    numeric_attributes = [a["name"] for a in attrs if a.get("type", "").lower() in _NUMERIC
                          and a["name"].lower() not in time_cols]
    decoded = any(re.search(r"(__|\b)(description|desc|label)\b", n) for n in names)
    latest_flag = any(("latest" in n or "current period" in n or "is current" in n) for n in names)
    names = names + [n.split("__", 1)[0] for n in names if "__" in n]
    constants = [a["name"] for a in attrs if (a.get("profile") or {}).get("distinct_values") == 1]
    # A date stored as a number (yyyyMM, yyyyMMdd) is a defect whatever parents it has: converted to a date it
    # takes time attributes (year, quarter, month intervals) that group correctly and enable time-intelligence
    # metrics; lookups for its parents are the fallback when it can't be converted.
    integer_dates = [a["name"] for a in attrs if looks_like_integer_date(a) and a["name"].lower() not in time_cols]
    text_dates = [a["name"] for a in attrs if (a.get("type") or "").lower() in _TEXT_TYPES and looks_like_stored_date(a)
                  and a["name"].lower() not in time_cols]
    # a stored column summed (a compound metric's formula carries its own arithmetic: Sum({a}) / Sum({b}) is a
    # ratio read right, seen 2026-11-23); "per" names a value already divided on each row
    summed_nonadditive = [m["name"] for m in metrics if m.get("formula") and
                          _RAW_METRIC.match(m["formula"].strip()) and re.match(r"^sum\(", m["formula"].strip(), re.I)
                          and _SUMMED_NONADDITIVE.search(_words(m["name"])) and not _weighted_part(m)]
    text_metrics = [m["name"] for m in metrics if m.get("type", "").lower() in ("varchar", "char", "string", "text")]
    share = round(described / total, 3)
    structural = len(summed_nonadditive) >= 3 or len(integer_dates) + len(text_dates) >= 2 or bool(text_metrics)
    if not derived:
        level = "M0" if share < 0.5 or structural else "M1"
    elif len(derived) < 5:
        level = "M2" if decoded else "M1"
    else:
        level = "M4" if (share >= 0.9 and latest_flag and decoded) else "M3"
    if structural and level in ("M3", "M4"):
        level = "M2"   # governed metrics on top of structural defects (summed scores, numeric dates, text amounts)
    return {"estimated_level": level, "described_share": share, "derived_metrics": len(derived),
            "raw_metrics": len(metrics) - len(derived), "default_named_objects": default_named,
            "metrics_that_look_like_attributes": attribute_like_metrics,
            "numeric_attributes": numeric_attributes, "decoded_codes": decoded,
            "latest_period_flag": latest_flag, "single_value_attributes": constants,
            "dates_stored_as_numbers": integer_dates, "dates_stored_as_text": text_dates,
            "dates_without_time_attributes": [a["name"] for a in attrs if "__" not in a["name"] and a["name"].lower() not in time_cols
                                              and (a.get("type", "").lower() in ("date", "timestamp")
                                                   or looks_like_stored_date(a))
                                              and not has_time_attributes(a["name"], attrs)],
            "summed_rates_scores_or_ages": summed_nonadditive,
            "metrics_stored_as_text": text_metrics,
            "note": "estimate from names, descriptions and formulas; confirm during the assessment"}


# ── roles: columns read as the wrong kind of object ─────────────────────────────────────────
# A numeric column becomes a fact metric in an automated build. Some of those are attributes (codes, flags, small
# counts a user groups by), some are entity characteristics (one value per entity, repeated on every row of a
# snapshot, so a Sum across rows multiplies them), and some continuous values sit only in an attribute. The
# checks read the data, not just the names: integer range, share of non-integer values, and variation within
# the entity.

ROLE_LOW_SPAN = 30            # an integer measure spanning at most this many values may be a code, a band or a count
ROLE_CONSTANT_SHARE = 0.01    # at most this share of entities with more than one value = one value per entity
ROLE_MEASURE_DISTINCT = 1000  # a numeric attribute with at least this many values may be a measure
_COUNT_LIKE = re.compile(r"\b(number of|count|num of|units|unit count|qty|quantity|items|lines)\b", re.I)
# whole things counted: a fraction in one is an average or a ratio stored on each row (a quantity or units of
# measure may be fractional, so they are not here); "per" names a ratio
_WHOLE_COUNT = re.compile(r"\b(number of|count|num of|items|lines|per)\b", re.I)
_CODE_LIKE = re.compile(r"\b(id|code|key|zip|postal|flag|indicator|status|type|class|category|band|bucket|"
                        r"tier|grade|year|month|quarter|week|day|number)\b", re.I)


def roles_profile_sql(model: str, metrics: list[str], where: str = "") -> str:
    parts = []
    for i, name in enumerate(metrics):
        col = quote_ident(name)
        parts += [f"CAST(MIN({col}) AS VARCHAR) AS n{i}", f"CAST(MAX({col}) AS VARCHAR) AS x{i}",
                  f"CAST(COUNT({col}) AS VARCHAR) AS c{i}",
                  f"CAST(COUNT(CASE WHEN {col} <> FLOOR({col}) THEN {col} END) AS VARCHAR) AS f{i}"]
    clause = f" WHERE {where}" if where else ""
    return f"SELECT {', '.join(parts)} FROM {quote_model(model)}{clause}"  # nosec B608  # identifiers are quoted; the connector is read-only


def roles_variation_sql(model: str, entity: str, metrics: list[str], where: str = "", anchor: str = "") -> str:
    """Entities, fact rows (counted with the anchor metric), and per metric the entities whose rows hold more
    than one value."""
    inner = ", ".join(f"MAX({quote_ident(n)}) - MIN({quote_ident(n)}) AS v{i}, COUNT({quote_ident(n)}) AS c{i}"
                      for i, n in enumerate(metrics))
    outer = ", ".join(f"CAST(SUM(CASE WHEN v{i} > 0 THEN 1 ELSE 0 END) AS VARCHAR) AS v{i}, "
                      f"CAST(SUM(c{i}) AS VARCHAR) AS r{i}, CAST(COUNT(CASE WHEN c{i} > 0 THEN 1 END) AS VARCHAR) AS e{i}"
                      for i in range(len(metrics)))
    clause = f" WHERE {where}" if where else ""
    return (f"SELECT CAST(COUNT(*) AS VARCHAR) AS entities, CAST(SUM(rows_) AS VARCHAR) AS row_count, {outer} "  # nosec B608  # identifiers are quoted; the connector is read-only
            f"FROM (SELECT {quote_ident(entity)} AS e_, COUNT({quote_ident(anchor or metrics[0])}) AS rows_, {inner} "
            f"FROM {quote_model(model)}{clause} "
            f"GROUP BY 1) t")


def _num(v: Any) -> float | None:
    try:
        return float(_plain_number(v))
    except (TypeError, ValueError):
        return None


def classify_roles(scope: dict, profiles: dict[str, dict], variation: dict[str, Any] | None, *,
                   entity: str = "", low_span: int = ROLE_LOW_SPAN) -> list[dict[str, Any]]:
    """-> candidates [{name, object, role, reason, evidence, suggested_actions}]. Pure: the queries are run by
    review_roles. Roles: attribute (a code or flag read as a measure), both (a small count or a 0/1 flag: group
    by it and add it up), entity_characteristic (one value per entity on a multi-row fact), measure (continuous
    values held only as an attribute), review (a small integer range the names don't explain), constant (one value
    on every row: no data to read in this extract, whatever its role would be)."""
    out: list[dict[str, Any]] = []
    rows_per_entity = None
    if variation and variation.get("entities"):
        rows_per_entity = (variation.get("row_count") or 0) / variation["entities"]
    metric_names = {m["name"].lower() for m in scope.get("metrics") or []}
    formulas = {m["name"]: (m.get("formula") or "").strip() for m in scope.get("metrics") or []}
    dim_tables = {str(d.get("table") or "").casefold() for d in scope.get("dimension_tables") or []}
    own_rpe = (variation or {}).get("rows_per_entity") or {}
    for name, p in profiles.items():
        if p.get("error") or p.get("pending"):
            continue
        lo, hi, n, frac = _num(p.get("min")), _num(p.get("max")), _num(p.get("non_blank")), _num(p.get("non_integer"))
        if lo is None or hi is None or not n:
            continue
        integer, span = frac == 0, hi - lo
        words = _words(name)
        varying = ((variation or {}).get("varying") or {}).get(name)
        rpe = own_rpe.get(name, rows_per_entity)   # its own fact's rows per entity when known
        ents = ((variation or {}).get("entities_with_rows") or {}).get(name) or (variation or {}).get("entities") or 0
        agg = (re.match(r"^\s*(\w+)\(", formulas.get(name, "")) or [None, ""])[1].lower()
        # one value per entity is a problem only when rows add it up: a Sum over the entity's several rows. An
        # Avg, Max or Min of a repeated value reads it right, and a dimension table is read once per key already
        # (seen 2026-11-24: two averages on an entity table were called "summed across rows")
        constant = (rpe is not None and rpe >= 1.5 and varying is not None and varying <= ROLE_CONSTANT_SHARE * ents
                    and agg == "sum" and _metric_table({"formula": formulas.get(name, "")}).casefold() not in dim_tables)
        ev = {"min": lo, "max": hi, "non_blank": n, "integer": integer,
              "entities_with_several_values": varying, "rows_per_entity": round(rpe, 2) if rpe else None}
        role, reason, acts = None, "", []
        table = _metric_table({"formula": formulas.get(name, "")})
        if entity and table and reach_of(scope, entity, table) not in (None, "reaches"):
            constant = False   # the entity reaches this fact many to many (or not at all): its rows per entity are noise
        if span == 0:   # all zero (or all one value): no role can be read from it; say so in its description
            value = int(lo) if float(lo).is_integer() else lo
            if value == 1 and agg == "sum":   # a flag on a table that holds only flagged rows: its sum is their count
                out.append({"name": name, "object": "metric", "role": "row_count",
                            "reason": f"1 on every row, so its sum counts the rows of {table or 'its table'}: right when "
                                      f"that table holds only the rows it names. Nothing to change",
                            "evidence": ev, "suggested_actions": []})
                continue
            out.append({"name": name, "object": "metric", "role": "constant",
                        "reason": f"every non-blank row is {value} in this data: nothing to add up, group or filter "
                                  f"by here. Say so in its description (and whether the source fills it elsewhere)",
                        "evidence": ev, "suggested_actions": [{"kind": "rename_describe", "args": {"items": [
                            {"object_type": "fact_metric", "current_name": name,
                             "description": f"<what it means; {value} on every row in this data>"}]}}]})
            continue
        attr_act = {"kind": "add_column_attribute",
                    "args": {"column": name, "name": f"<{name} as an attribute: a business name, not the metric's>"}}
        level_act = {"kind": "create_level_metric",
                     "args": {"name": f"<{name}, once per entity>", "source_metric": name, "entity_attribute": entity,
                              "inner": "Max", "outer": "Sum"}}
        if integer and span <= 1:
            role, reason = "both", ("a 0/1 flag read as a measure: an attribute to filter on, and its sum counts the "
                                    "rows flagged")
            acts = [attr_act]
        elif integer and span <= low_span:
            if _COUNT_LIKE.search(words):
                role, reason = "both", ("a small count per row: group and filter by it as an attribute, add it up or "
                                        "average it as a measure")
                acts = [attr_act]
            elif _CODE_LIKE.search(words):
                role, reason = "attribute", ("an integer code, band or calendar part read as a measure: adding it up "
                                             "means nothing, and users can't group or filter by it")
                acts = [attr_act]
            else:
                role, reason = "review", (f"integers spanning {int(span) + 1} values: possibly a code, a band or a "
                                          f"small count. Check the data dictionary")
                acts = [attr_act]
        elif not integer and frac and _WHOLE_COUNT.search(words) and re.match(r"^sum\(", formulas.get(name, ""), re.I):
            # a count with fractions (1.4 lines per order on each row): Sum adds up averages (seen 2026-11-23, a
            # per-row mean summed to 90,000 times its value); the names alone missed it
            role, reason = "average", (f"a count with fractions ({frac:,.0f} of {n:,.0f} rows, {lo:g} to {hi:g}): an "
                                       f"average or a ratio stored on each row, so its Sum adds up averages. Average "
                                       f"it, or rebuild it from its parts as a weighted average")
            acts = [{"kind": "patch_fact_metrics", "args": {"metrics": [
                {"name": name, "function": "<avg, or keep sum and say in its description what the total means>"}]}}]
        if constant:
            note = ("one value per entity, repeated on each of its rows: a Sum across rows multiplies it by the "
                    "rows per entity. Read it once per entity")
            if role:
                reason = f"{reason}; also {note}"
                acts = acts + [level_act]
            else:
                role, reason, acts = "entity_characteristic", note, [level_act]
        if role:
            out.append({"name": name, "object": "metric", "role": role, "reason": reason, "evidence": ev,
                        "suggested_actions": acts})
    for a in scope.get("attributes") or []:
        prof = a.get("profile") or {}
        name, typ = a["name"], (a.get("type") or "").lower()
        distinct = _num(prof.get("distinct_values"))   # a number, a "1,234" string, or an error text
        if typ not in _NUMERIC or name == entity or "__" in name or looks_like_integer_date(a):
            continue
        if _CODE_LIKE.search(_words(name)) or any(name.lower() in m for m in metric_names):
            continue
        decimal_type = typ in ("double", "decimal", "real", "float")
        if (decimal_type or (distinct or 0) >= ROLE_MEASURE_DISTINCT) and (distinct or 0) >= 50:
            out.append({"name": name, "object": "attribute", "role": "measure",
                        "reason": "continuous values held only as an attribute: users can group by them but not add "
                                  "them up or average them",
                        "evidence": {"type": typ, "distinct_values": distinct, "min": prof.get("min"),
                                     "max": prof.get("max")},
                        "suggested_actions": [{"kind": "add_column_fact_metric", "args": {
                            "column": name, "name": f"<{name} as a measure: a business name, not the attribute's>",
                            "function": "<sum | avg | max | min: the aggregation its meaning calls for>"}}]})
    return out


def review_roles(runner: Runner, project: str, scope: dict, *, entity: str = "", where: str = "", batch: int = 8,
                 low_span: int = ROLE_LOW_SPAN, log: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    model = scope["model"]
    entity = entity or guess_entity(scope)
    names = raw_fact_metrics(scope.get("metrics") or [])
    anchor = ((scope.get("anchor") or {}).get("metric")) or ""
    profiles: dict[str, dict[str, Any]] = {}
    variation: dict[str, Any] = {"varying": {}}
    pending = 0
    for start in range(0, len(names), max(batch, 1)):
        chunk = names[start:start + max(batch, 1)]
        log(f"roles: profile {len(chunk)} measures")
        for kind, sql in (("profile", roles_profile_sql(model, chunk, where)),
                          ("variation", roles_variation_sql(model, entity, chunk, where, anchor) if entity else "")):
            if not sql:
                continue
            try:
                parsed = parse_query_result(runner.call("query", {"project": project, "query": sql}))
            except PendingReply:
                pending += 1
                if kind == "profile":
                    profiles.update({n: {"pending": True} for n in chunk})
                continue
            row = parsed["rows"][0] if parsed["ok"] and parsed["rows"] else None
            if row is None:
                if kind == "profile":
                    profiles.update({n: {"error": parsed["error"] or "no rows"} for n in chunk})
                continue
            if kind == "profile":
                for i, n in enumerate(chunk):
                    profiles[n] = {"min": row.get(f"n{i}"), "max": row.get(f"x{i}"), "non_blank": row.get(f"c{i}"),
                                   "non_integer": row.get(f"f{i}")}
            else:
                variation["entities"] = _num(row.get("entities"))
                variation["row_count"] = _num(row.get("row_count"))
                for i, n in enumerate(chunk):
                    variation["varying"][n] = _num(row.get(f"v{i}"))
                    rows_i, ents_i = _num(row.get(f"r{i}")), _num(row.get(f"e{i}"))
                    if rows_i is not None and ents_i:   # its own rows per entity (several facts: not the anchor's)
                        variation.setdefault("rows_per_entity", {})[n] = rows_i / ents_i
                        variation.setdefault("entities_with_rows", {})[n] = ents_i
    candidates = classify_roles(scope, profiles, variation if variation.get("entities") else None,
                                entity=entity, low_span=low_span)
    return {"version": 1, "model": model, "entity": entity, "generated": time.strftime("%Y-%m-%d"),
            "measures_checked": len(names), "pending_queries": pending,
            "rows_per_entity": (round(variation["row_count"] / variation["entities"], 2)
                                if variation.get("entities") and variation.get("row_count") else None),
            "profiles": profiles, "candidates": candidates,
            "notes": ["Evidence from the data, not a verdict: the business meaning decides. A column can need both "
                      "roles (an attribute to group by and a measure to add up).",
                      "add_column_attribute keeps the fact metric and adds an attribute on the same column; give the "
                      "attribute a name that differs from every metric, or the connector shows two columns with "
                      "one name. add_column_fact_metric is the reverse (a measure held only as an attribute); "
                      "its name must differ from every attribute's.",
                      "Fix roles before building metrics on these columns: a metric built on the wrong role is "
                      "rebuilt later."]}


# ── probe: automatic checks on attributes and metrics ───────────────────────────────────────
# Questions only find defects they happen to exercise. The probe exercises each chosen object in several query
# shapes and compares them, because the common defects only show in some shapes: a lookup missing a key drops
# rows once a filter or a second attribute joins the query; a Max metric looks additive when grouped and returns
# one entity's value once filtered; a metric on a mapping table ignores filters on the fact. Fact rows are
# counted with the anchor metric (an aggregate over attributes only reads lookups). Shapes:
#   filter  = WHERE <filter attribute> = <its latest or largest value>   (the period, when given)
#   partner = a second attribute with 3-30 values, grouped together with the object
# Checks:
#   attribute: rows kept alone / with the filter / with the partner (each against the matching anchor count);
#              values listed by an attribute-only query but with no fact rows (named, not counted);
#              a numeric attribute that is read from its lookup (COUNT over it far below the fact rows)
#   metric:    the filtered total differs from the filter's row in the grouped query (shape-dependent);
#              the filtered total equals the unfiltered one though the filter drops most rows (ignores filters);
#              the same value in every group, grouped and filtered; summed metrics whose groups don't add up;
#              a value for one period only without "latest" in its name or description

PROBE_MAX_VALUES = 200
# the connector's error when a query needs more joined rows than it allows; across fact tables it is the sign of no
# join path between the attribute and the fact (seen 2026-11-23: a 4-fact model, attributes of one fact)
_NO_PATH_ERROR = re.compile(r"intermediate rows", re.I)
PROBE_CROSS_CHECK_SAMPLE = 8   # attributes probe --cross-check asks the full value lists of (item 32 / 75)
PROBE_GROUP_LIMIT = 1_000_000   # the ORDER BY ... LIMIT barrier in probe's one-row checks; reaching it = too many groups
LISTED_VALUES_MAX = 5000   # an attribute with more values than this isn't listed to name those without fact rows
PERIOD_GROUPS_MAX = 400   # a fact's own period with more values than this isn't grouped by (--period still is)
_NONBLANK_V = "v IS NOT NULL AND TRIM(v) <> '' AND LOWER(TRIM(v)) NOT IN ('null', 'none')"   # _blank, in SQL


def _value_and_flag(col: str) -> str:
    """`v, ok` for a grouped subquery (GROUP BY 1, 2): the attribute as text, and 1 when it holds a value. The string
    test sits inside because one tenant refuses it in an outer aggregate next to a count ("Formula contains an
    unsupported function or object"); in here it gives the same counts on both tenants (verified live 2026-12-15)."""
    v = f"CAST({col} AS VARCHAR)"
    return (f"{v} AS v, CASE WHEN {col} IS NULL OR TRIM({v}) = '' OR LOWER(TRIM({v})) IN ('null', 'none') "
            f"THEN 0 ELSE 1 END AS ok")
_LATEST_WORDS = re.compile(r"\b(latest|current period|as of|point in time|most recent)\b", re.I)


def _profile_sig(o: dict) -> tuple | None:
    """What a data change shows in a scope profile: the number of values and the sampled values."""
    p = o.get("profile") or {}
    if not p:
        return None
    vals = p.get("values") or p.get("sample_values") or []
    return (_num(p.get("distinct_values")), tuple(sorted(str(v) for v in vals)[:50]))


def changed_objects(old_scope: dict | None, new_scope: dict, findings: dict | None = None,
                    phases: list[int] | None = None) -> dict[str, list[str]]:
    """Attributes and metrics added or changed since the old scope, plus objects named by the actions of findings
    applied in `phases`: what a phase touched, for verify-changes to probe."""
    def index(scope, key):
        return {o["name"]: (o.get("type"), o.get("formula"), o.get("description"), _profile_sig(o))
                for o in (scope or {}).get(key) or []}
    out: dict[str, list[str]] = {}
    for key in ("attributes", "metrics"):
        old, new = index(old_scope, key), index(new_scope, key)
        # changed: a new object, a new type or formula, or (data changed under it, as a source rebuild or a
        # reloaded lookup does) a different profile when both rounds profiled it
        out[key] = [n for n, sig in new.items() if old_scope is None or n not in old or old[n][:2] != sig[:2]
                    or (old[n][3] is not None and sig[3] is not None and old[n][3] != sig[3])]
    names = {"attributes": {a["name"].lower(): a["name"] for a in new_scope.get("attributes") or []},
             "metrics": {m["name"].lower(): m["name"] for m in new_scope.get("metrics") or []}}
    for f in (findings or {}).get("findings") or []:
        for a in f.get("actions") or []:
            if phases and action_phase(f, a) not in phases:
                continue
            args = a.get("args") or {}
            vals = [args.get(k) for k in ("name", "attribute", "column", "source_metric", "new_name")]
            vals += [n.get("name") if isinstance(n, dict) else n for n in args.get("new_attributes") or []]
            vals.append(args.get("into"))              # a merge: the attribute that took the other's columns
            rels = args.get("relationships")            # both ends of each relationship added, retyped or removed
            vals += [r.get(k) for r in (rels if isinstance(rels, list) else []) if isinstance(r, dict)
                     for k in ("parent_attribute", "child_attribute", "parent", "child")]
            for v in vals:
                for key in ("attributes", "metrics"):
                    hit = names[key].get(str(v or "").lower())
                    if hit and hit not in out[key]:
                        out[key].append(hit)
    return out


def type_only_changes(old_scope: dict | None, new_scope: dict) -> dict[str, dict[str, Any]]:
    """Attributes whose type changed and nothing else (same formula), compared from the two scopes' profiles
    with no query: the number of values, and the range read as digits (202201 and 2022-01-01 agree). "values
    kept" needs both to agree; anything else, or a profile missing, is left to the full probe."""
    def digits(v: Any) -> str:
        return re.sub(r"\D", "", str(v or ""))

    def same_range(a: Any, b: Any) -> bool:
        x, y = digits(a), digits(b)
        return bool(x and y) and (x.startswith(y) or y.startswith(x))
    old = {a["name"]: a for a in (old_scope or {}).get("attributes") or []}
    out: dict[str, dict[str, Any]] = {}
    for a in new_scope.get("attributes") or []:
        o = old.get(a["name"])
        if not o or o.get("type") == a.get("type") or o.get("formula") != a.get("formula"):
            continue
        po, pn = o.get("profile") or {}, a.get("profile") or {}
        d0, d1 = _num(po.get("distinct_values")), _num(pn.get("distinct_values"))
        kept = (bool(po and pn) and d0 is not None and d0 == d1
                and all(same_range(po.get(k), pn.get(k)) or (_blank(po.get(k)) and _blank(pn.get(k)))
                        for k in ("min", "max")))
        out[a["name"]] = {"from": o.get("type"), "to": a.get("type"), "distinct_values": [d0, d1],
                          "min": [po.get("min"), pn.get("min")], "max": [po.get("max"), pn.get("max")],
                          "verdict": "values kept" if kept else "values changed or not profiled: probed"}
    return out


_TIME_FORM = re.compile(r"^(.*) \((day|week|month|quarter|year)\)(?:__\w+| \((?:id|start|desc)\))?$", re.I)
_TIME_FORM_SPACED = re.compile(r"(\((?:day|week|month|quarter|year)\)) \((id|start|desc)\)$", re.I)


def time_form_alias(name: str) -> str:
    """'<date> (month) (id)' -> '<date> (month)__id': some connectors list a time attribute's forms the first way
    (seen 2026-12-11), others the second. Any other name is returned as it is."""
    return _TIME_FORM_SPACED.sub(r"\1__\2", str(name or ""))
CONTINUOUS_VALUES = 50


def form_alias(name: str) -> str:
    """Any '<attribute> (id | start | desc | description)' in the '__' spelling: for lists known to hold the matching
    '(id)' (a time attribute may have a name of its own: 'order month (start)'). '(description)' reads as __desc."""
    return re.sub(r" \((id|start|desc|description)\)$", lambda m: "__" + m.group(1).lower().replace("description", "desc"),
                  str(name or ""), flags=re.I)


def trim_probe_list(names: list[str], scope: dict) -> tuple[list[str], dict[str, str]]:
    """The changed attributes worth probing value by value, and why the rest are not: a form of an attribute
    (`<a>__desc`, `<a>__id`) when the attribute itself is in the scope or the list; a new date's time attributes other
    than (year), which share its join; a numeric attribute with more than CONTINUOUS_VALUES values (its
    profile shows whether the values are right; join-paths tests its filter)."""
    attrs = {a["name"].casefold(): a for a in scope.get("attributes") or []}
    kept, skipped = [], {}
    listed = {x.casefold() for x in names}
    spelled = {form_alias(x).casefold() for x in list(attrs) + names}
    for n in names:
        alias = form_alias(n)
        bare = n.split("__", 1)[0]
        t = _TIME_FORM.match(n)
        a = attrs.get(n.casefold()) or {}
        if "__" in n and (bare.casefold() in attrs or bare.casefold() in listed):
            skipped[n] = f"a form of '{bare}'"
        elif re.search(r"__(start|desc)$", alias, re.I) and \
                re.sub(r"__(start|desc)$", "__id", alias, flags=re.I).casefold() in spelled:
            skipped[n] = f"a form of '{alias.rsplit('__', 1)[0]}': its id form is probed"
        elif t and str((attrs.get(t.group(1).casefold()) or {}).get("type") or "").lower().startswith("date") \
                and t.group(2).lower() != "year":
            skipped[n] = f"time attribute of '{t.group(1)}': its (year) is probed"
        elif str(a.get("type") or "").lower().split("(")[0].strip() in _NUMERIC and \
                (_num((a.get("profile") or {}).get("distinct_values")) or 0) > CONTINUOUS_VALUES:
            p = a.get("profile") or {}
            skipped[n] = (f"continuous ({_num(p.get('distinct_values')):.0f} values, {p.get('min')} to "
                          f"{p.get('max')}): profile only")
        else:
            kept.append(n)
    return kept, skipped


def time_attribute_floor(scope: dict) -> list[str]:
    """A time attribute whose earliest year is far before its date's: blank dates read as 1899-12-30 in time
    attributes, so a filter or group on the (year) or (month) form shows a year 1899 group of blank dates."""
    attrs = {a["name"].casefold(): a for a in scope.get("attributes") or []}
    out, seen = [], set()
    for a in scope.get("attributes") or []:
        t = _TIME_FORM.match(a["name"])
        base = attrs.get(t.group(1).casefold()) if t else None
        if not base or t.group(1).casefold() in seen:
            continue
        y_form = re.sub(r"\D", "", str((a.get("profile") or {}).get("min") or ""))[:4]
        y_base = re.sub(r"\D", "", str((base.get("profile") or {}).get("min") or ""))[:4]
        if len(y_form) == 4 and len(y_base) == 4 and int(y_form) < int(y_base) - 1:
            seen.add(t.group(1).casefold())
            out.append(f"attribute '{a['name']}': its earliest value is in {y_form}, its date '{base['name']}' "
                       f"starts in {y_base}: blank dates read as {y_form} in the time attributes (filter them "
                       f"out, or count the blank dates on the date itself)")
    return out


_LATEST_FLAG = re.compile(r"\b(latest|current|most recent|last)\b", re.I)
_TRUE_VALUES = ("y", "yes", "1", "true", "t")
_TABLE_OF = re.compile(r"\(\s*([^(){}]*?)\.\{")


def _companion_attributes(scope: dict, period: str = "", split: str = "",
                          filter_spec: str = "") -> tuple[str, str | None, str]:
    """(filter attribute, filter value or None to choose from the data, partner attribute).
    Filter: --filter "<attribute>=<value>" if given; else a latest-period flag (two values, "latest" or
    "current" in its name), the filter analysts of a snapshot use and the one that exposes lookups missing
    keys; else the period (its latest value). Partner: --split, else another attribute with 3-30 values."""
    entity = guess_entity(scope)
    attrs = [a for a in scope.get("attributes") or [] if "__" not in a["name"] and a["name"] != entity]
    small = [a["name"] for a in attrs if 3 <= (_num((a.get("profile") or {}).get("distinct_values")) or 0) <= 30]
    value = None
    if filter_spec and "=" in filter_spec:
        filt, value = (x.strip() for x in filter_spec.split("=", 1))
    else:
        flag = next((a["name"] for a in attrs if _LATEST_FLAG.search(_words(a["name"]))
                     and _num((a.get("profile") or {}).get("distinct_values")) == 2), "")
        filt = flag or period or split or (small[0] if small else "")
    if split and filt == split and not filter_spec:   # --split names the partner, so it can't be the filter as well
        filt = next((n for n in small if n not in (split, period)), "")
    partner = split if split and split != filt else next((n for n in small if n not in (filt, period)), "")
    return filt, value, partner


def _close(a: float | None, b: float | None) -> bool:
    """Equal within the connector's display rounding (plain values show about 3 decimals)."""
    if a is None or b is None:
        return a == b
    return abs(a - b) <= max(5e-4 * max(abs(a), abs(b)), 0.005)


def _sql_literal(value: Any, typ: str = "") -> str:
    """A literal for a value read back as text: unquoted only for a numeric column (a varchar holding digits
    compared with a number is a type error)."""
    text = str(value)
    if (typ or "").lower() in _NUMERIC and re.fullmatch(r"-?\d{1,3}(,\d{3})+(\.\d+)?|-?\d+(\.\d+)?", text.strip()):
        return text.strip().replace(",", "")   # the connector shows thousands separators ("201,812")
    return "'" + text.replace("'", "''") + "'"


def _counted_attribute(formula: str, attrs_by: dict[str, dict]) -> str:
    """The connector column of the attribute a Count(...) metric counts ('Count({Customer ID})',
    'Count<Distinct=True, ...>([Customer ID]@...)'), or '' when it counts something else or it isn't listed."""
    m = re.match(r"^\s*count\s*(?:<[^>]*>)?\s*\(\s*[{\[]([^}\]]+)[}\]]", formula or "", re.I)
    if not m:
        return ""
    name = m.group(1).strip().casefold()
    hits = [a for a in attrs_by if a.casefold() == name or a.casefold().startswith(name + " (")]
    return hits[0] if len(hits) == 1 else (name if name in {a.casefold() for a in attrs_by} else "")


def _blank(v: Any) -> bool:
    return v is None or str(v).strip().lower() in ("", "null", "none")


_TABLE_OF_BARE = re.compile(r"^\w+\(\s*([^(){}]+)\.[A-Za-z_]\w*\s*\)$")


def _metric_table(m: dict) -> str:
    f = (m.get("formula") or "").strip()
    hit = _TABLE_OF.search(f) or _TABLE_OF_BARE.match(f)
    return hit.group(1).strip().lower() if hit else ""


PROBE_GROUPS_KEPT = 60   # grouped values kept per metric and grouping, for the blank-to-0 checks
_OPERAND = re.compile(r"\{([^{}~+]+)\}")
_OPERAND_OR_WORD = re.compile(r"\{([^{}~+]+)\}|\{[^{}]*\}|(?<![\w.{\[])([A-Za-z_]\w*)(?![\w.}\]]|\s*\()")


def formula_operands(formula: str, metric_names: list[str]) -> list[str]:
    """Metrics a derived metric's formula reads ({Net Margin} -> 'net margin'), by the model's own names, in
    order. The connector shows a one-word name without braces ("{Vacant Posts} / ZeroToNull(posts)")."""
    by = {n.casefold(): n for n in metric_names}
    found = [m.group(1) or m.group(2) or "" for m in _OPERAND_OR_WORD.finditer(formula or "")]
    return list(dict.fromkeys(by[x.strip().casefold()] for x in found if x.strip().casefold() in by))


def blank_zero_changes(groups: dict[str, list], previous: dict[str, list]) -> dict[str, list[str]]:
    """Groups whose value went from blank to 0 or from 0 to blank between two probes of one metric."""
    out: dict[str, list[str]] = {}
    for dim, rows in (groups or {}).items():
        before = {str(g): v for g, v in (previous or {}).get(dim) or []}
        for g, v in rows:
            if str(g) not in before:
                continue
            was = before[str(g)]
            if (was is None and v == 0) or (was == 0 and v is None):
                out.setdefault(dim, []).append(f"{g}: {'blank' if was is None else '0'} -> {'blank' if v is None else '0'}")
    return out


def _probe_cross_check(ask, rows_of, M: str, N: str, A: str, base: str, fcond: str, partner: str, n: str,
                       filt: str, item: dict, listed: float | None, with_rows: float | None) -> dict[str, Any]:
    """item 32's check: the same attribute asked the old way (full value lists, summed here) next to the one-row
    checks, so a full assessment shows whether they agree on its model. Only with probe --cross-check."""
    def total(sql: str) -> float | None:
        r = rows_of(ask(sql))
        return None if r is None else sum(_num(x.get("n")) or 0 for x in r)
    v = f"CAST({N} AS VARCHAR) AS v"
    listing = rows_of(ask(f"SELECT {attribute_text(N)} AS v FROM {M}{base} GROUP BY 1"))  # nosec B608  # identifiers are quoted
    alone = rows_of(ask(f"SELECT {v}, CAST(COUNT({A}) AS VARCHAR) AS n FROM {M}{base} GROUP BY 1"))  # nosec B608
    lists: dict[str, Any] = {"listed": None, "with_rows": None, "kept": {}, "lost_rows": False, "lookup_only": []}
    if listing is not None and alone is not None:
        with_data = {str(r.get("v")) for r in alone if (_num(r.get("n")) or 0) > 0 and not _blank(r.get("v"))}
        names = {str(r.get("v")) for r in listing if not _blank(r.get("v"))}
        lists.update(listed=float(len(names)), with_rows=float(len(with_data)),
                     lookup_only=sorted(names - with_data))
        lists["kept"]["alone"] = sum(_num(r.get("n")) or 0 for r in alone)
    if fcond and n != filt:
        lists["kept"]["filtered"] = total(f"SELECT {v}, CAST(COUNT({A}) AS VARCHAR) AS n FROM {M}{fcond} GROUP BY 1")  # nosec B608
    if partner and n != partner:
        P = quote_ident(partner)
        lists["kept"]["partner"] = total(f"SELECT CAST({P} AS VARCHAR) AS p, {v}, CAST(COUNT({A}) AS VARCHAR) AS n "  # nosec B608
                                         f"FROM {M}{base} GROUP BY 1, 2")
    one_row = {"listed": listed, "with_rows": with_rows,
               "kept": {k: (item["shapes"].get(label) or {}).get("rows") for k, label in
                        (("alone", "alone"), ("filtered", next((x for x in item["shapes"] if x.startswith("filtered")), "")),
                         ("partner", next((x for x in item["shapes"] if x.startswith("grouped with")), "")))
                        if k in lists["kept"]}}
    shapes = {k: (item["shapes"].get(lbl) or {}).get("expected") for k, lbl in
              (("alone", "alone"), ("filtered", next((x for x in item["shapes"] if x.startswith("filtered")), "")),
               ("partner", next((x for x in item["shapes"] if x.startswith("grouped with")), "")))}
    lists["lost_rows"] = any(kv is not None and shapes.get(k) is not None and kv < shapes[k] - 0.5
                             for k, kv in lists["kept"].items())
    diffs = [f"{k}: one-row {one_row[k]} vs lists {lists[k]}" for k in ("listed", "with_rows")
             if one_row[k] is not None and lists[k] is not None and abs(one_row[k] - lists[k]) > 0.5]
    diffs += [f"rows kept {k}: one-row {one_row['kept'].get(k)} vs lists {lists['kept'][k]}"
              for k in lists["kept"] if one_row["kept"].get(k) is None or lists["kept"][k] is None
              or abs(one_row["kept"][k] - lists["kept"][k]) > 0.5]
    if sorted(item.get("lookup_only_values") or []) != lists["lookup_only"] and not any(
            str(x).startswith("(") for x in item.get("lookup_only_values") or []):
        diffs.append(f"lookup-only values: one-row {item.get('lookup_only_values')} vs lists {lists['lookup_only']}")
    return {"agree": not diffs, "differences": diffs, "one_row": one_row, "lists": lists}


_COUNT_REF = re.compile(r"count\s*(?:<[^>]*>)?\s*\(\s*(?:[{\[]([^}\]]+)[}\]]|([^(){}\[\]]+?)\s*(?:\(([^()]*)\))?\s*\))", re.I)


def _metric_fact_key(name: str, mets_by: dict[str, dict], attrs_by: dict[str, dict], scope: dict,
                     depth: int = 0) -> str | None:
    """The table (casefolded) a metric's rows come from: its own for a raw metric; for a derived one, the one
    table its operands read, else the largest fact the attribute it counts reaches ('Count(Order (ID))').
    None when that isn't one table."""
    keys = _metric_fact_keys(name, mets_by, attrs_by, scope, depth)
    return next(iter(keys)) if len(keys) == 1 else None


def _metric_fact_keys(name: str, mets_by: dict[str, dict], attrs_by: dict[str, dict], scope: dict,
                      depth: int = 0) -> set[str | None]:
    """Every table (casefolded) a metric's rows come from; None stands for an operand whose table can't be told."""
    m = mets_by.get(name) or {}
    t = _metric_table(m)
    if t:
        return {t.casefold()}
    formula = m.get("formula") or ""
    keys: set[str | None] = set()
    for o in formula_operands(formula, list(mets_by)) if depth < 4 else []:
        if o != name:
            keys |= _metric_fact_keys(o, mets_by, attrs_by, scope, depth + 1) or {None}
    for hit in _COUNT_REF.finditer(formula):
        ref = (hit.group(1) or hit.group(2) or "").strip().casefold()
        if ref in {n.casefold() for n in mets_by}:
            continue                                # a count of a metric: read as an operand above
        names = [a for a in attrs_by if _base_name(a) == ref or a.casefold() == ref]
        home = home_table(scope, names[0]) if names else None     # the table that holds what it counts
        reached = [home] if home else (reached_facts(scope, names[0]) if names else None)
        keys.add(str(reached[0]["table"]).casefold() if reached else None)
    return keys


def narrower_tables(scope: dict, names: list[str]) -> list[dict[str, Any]]:
    """Attributes that exist only for some entities: they belong to facts that list fewer of the entity's keys than the
    fullest table does. Next to another fact's metric they keep those keys' rows only, which is right and worth saying
    once. [{table, key, keys, of, attributes}]"""
    key = guess_entity(scope)
    held = {str(t.get("table")): values_on(scope, key, str(t.get("table"))) or 0.0
            for t in [*(scope.get("facts") or []), *(scope.get("dimension_tables") or [])]}
    most = max(held.values(), default=0.0)
    out: dict[str, dict[str, Any]] = {}
    for n in names:
        own = [f["table"] for f in direct_facts(scope, n)]
        t = max(own, key=lambda x: held.get(x) or 0.0, default="")
        if own and held.get(t) and held[t] < 0.99 * most:
            out.setdefault(t, {"table": t, "key": key, "keys": held[t], "of": most, "attributes": []})["attributes"].append(n)
    return list(out.values())


def lists_a_subset(scope: dict, table: dict) -> bool:
    """Does an entity's table hold some of the entities on purpose? Yes when another table with one row per entity holds
    (nearly) all of them: certified people next to all people. When none does, it is the list, and what it lacks is missing."""
    key = guess_entity(scope)
    held = {str(f.get("table")): values_on(scope, key, str(f.get("table"))) or 0.0
            for f in [*(scope.get("facts") or []), *(scope.get("dimension_tables") or [])]}
    most = max(held.values(), default=0.0)
    if (held.get(str(table.get("table"))) or 0.0) >= 0.99 * most:
        return False
    return any(held[str(f.get("table"))] >= 0.99 * most and _base_name(str(f.get("row_id") or f.get("key") or "")) == _base_name(key)
               for f in [*(scope.get("facts") or []), *(scope.get("dimension_tables") or [])])


def probe_objects(runner: Runner, project: str, scope: dict, *, attributes: list[str] | None = None,
                  metrics: list[str] | None = None, period: str = "", split: str = "", filter_spec: str = "",
                  where: str = "", max_values: int = PROBE_MAX_VALUES, batch: int = 6,
                  previous: dict | None = None, cross_check: int = 0, calendar_filters: bool = True,
                  round_no: int | None = None, log: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    model = scope["model"]
    anchor = (scope.get("anchor") or {}).get("metric")
    asked_attributes = attributes is not None
    cross_check = PROBE_CROSS_CHECK_SAMPLE if cross_check is True else int(cross_check or 0)
    if not anchor:
        raise SystemExit("probe: scope.json has no anchor metric; run scope again (it picks one)")
    entity = guess_entity(scope)
    attrs_by = {a["name"]: a for a in scope.get("attributes") or []}
    mets_by = {m["name"]: m for m in scope.get("metrics") or []}
    if attributes is None:
        attributes = [n for n, a in attrs_by.items()
                      if "__" not in n and n != entity and
                      0 < (_num((a.get("profile") or {}).get("distinct_values")) or 0) <= max_values]
    if metrics is None:
        metrics = list(mets_by)
    M, A = quote_model(model), quote_ident(anchor)
    base = f" WHERE {where}" if where else ""

    def cond(extra: str) -> str:
        return f" WHERE {where} AND {extra}" if where else f" WHERE {extra}"

    pending = 0
    warnings: list[str] = []
    asked: dict[str, dict] = {}

    def ask(sql: str) -> dict | None:   # one answer per query in a run (several facts share checks)
        nonlocal pending
        if sql in asked:
            return asked[sql]
        try:
            parsed = parse_query_result(runner.call("query", {"project": project, "query": sql}))
        except PendingReply:
            pending += 1
            return None
        asked[sql] = parsed
        return parsed

    def rows_of(res: dict | None) -> list[dict] | None:
        return res["rows"] if res and res["ok"] else None

    def entities(where_sql: str, attribute: str = "", anchor_q: str = "") -> float | None:   # entities with fact rows
        if not (attribute or entity):
            return None
        E = quote_ident(attribute or entity)
        sql = f"SELECT CAST(COUNT(*) AS VARCHAR) AS n FROM (SELECT {E} AS e_ FROM {M}{where_sql} GROUP BY 1 HAVING COUNT({anchor_q or A}) > 0) t"  # nosec B608  # identifiers are quoted; the connector is read-only
        r = rows_of(ask(sql))
        return _num(r[0].get("n")) if r else None

    several_facts = len(scope.get("facts") or []) > 1 and bool(scope.get("reach"))
    if several_facts and not period and not filter_spec:   # the anchor fact's own period, not any small attribute
        own = guess_period(scope)
        period = own if 2 <= (_distinct(attrs_by.get(own) or {}) or 0) <= PERIOD_GROUPS_MAX else ""
    filt, filt_value, partner = _companion_attributes(scope, period, split, filter_spec)
    total_r = rows_of(ask(f"SELECT CAST(COUNT({A}) AS VARCHAR) AS n FROM {M}{base}"))  # nosec B608
    total = _num(total_r[0].get("n")) if total_r else None
    filt_rows = None
    if filt and filt_value is None:
        fr = rows_of(ask(f"SELECT CAST({quote_ident(filt)} AS VARCHAR) AS v, CAST(COUNT({A}) AS VARCHAR) AS n "  # nosec B608
                         f"FROM {M}{base} GROUP BY 1"))
        filled = [(str(r.get("v")), _num(r.get("n")) or 0) for r in fr or []
                  if not _blank(r.get("v")) and _num(r.get("n"))]
        if filled:
            truthy = [v for v, _ in filled if v.strip().lower() in _TRUE_VALUES]
            if len(filled) <= 2 and truthy:          # a flag: its "yes" value
                filt_value = truthy[0]
            elif filt == period and period_kind(scope, period) != "event":   # the latest observed period
                filt_value = latest_observed([v for v, _ in filled], scope)[0] or max(filled, key=lambda x: x[1])[0]
            else:                                    # the largest group
                filt_value = max(filled, key=lambda x: x[1])[0]
    filt_type = (attrs_by.get(filt) or {}).get("type") or ""
    # a literal of the attribute's type: a date compared with a quoted text fails in Trino ("Cannot apply operator:
    # date = varchar(10)", seen 2026-11-23), and every filtered check then errors
    filt_sql = _typed_literal(filt_value, filt_type) if filt_value is not None else ""
    fcond = cond(f"{quote_ident(filt)} = {filt_sql}") if filt_value is not None else ""
    filter_error = ""
    if fcond:   # what the filter keeps, counted directly: fact rows and entities
        fres = ask(f"SELECT CAST(COUNT({A}) AS VARCHAR) AS n FROM {M}{fcond}")  # nosec B608
        fr = rows_of(fres)
        filt_rows = _num(fr[0].get("n")) if fr else None
        if fres is not None and fr is None:
            filter_error = str(fres.get("error") or "no rows")
            warnings.append(f"the filter {filt} = {filt_sql} fails ({filter_error[:160]}): the filtered checks of "
                            f"every attribute and metric were not run")
    ent_total, ent_filtered = (entities(base), entities(fcond)) if fcond else (None, None)
    if partner and total:   # a partner that drops rows itself would blame every attribute grouped with it
        pr = rows_of(ask(f"SELECT CAST({quote_ident(partner)} AS VARCHAR) AS v, CAST(COUNT({A}) AS VARCHAR) AS n "  # nosec B608
                         f"FROM {M}{base} GROUP BY 1"))
        if pr is not None and sum(_num(r.get("n")) or 0 for r in pr) < total - 0.5:
            warnings.append(f"attribute '{partner}': grouping by it alone loses fact rows; not used as a partner")
            partner = ""

    # Several facts (scope.json `facts` and `reach`): each attribute is checked against the largest fact it reaches,
    # and the filter and partner are used only where they reach that fact (item 71). One fact: the model's anchor.
    facts = scope.get("facts") or []
    multi = several_facts
    fact_by_table = {str(f["table"]).casefold(): f for f in facts}
    dim_by_table = {str(d["table"]).casefold(): d for d in scope.get("dimension_tables") or []}

    def total_of(anchor_name: str, _total: float | None = total) -> float | None:
        if anchor_name == anchor:
            return _total
        r = rows_of(ask(f"SELECT CAST(COUNT({quote_ident(anchor_name)}) AS VARCHAR) AS n FROM {M}{base}"))  # nosec B608
        return _num(r[0].get("n")) if r else None

    def filtered_rows(anchor_name: str, where_sql: str, _fcond: str = fcond, _rows: float | None = filt_rows) -> float | None:
        if anchor_name == anchor and where_sql == _fcond:
            return _rows
        r = rows_of(ask(f"SELECT CAST(COUNT({quote_ident(anchor_name)}) AS VARCHAR) AS n FROM {M}{where_sql}"))  # nosec B608
        return _num(r[0].get("n")) if r else None

    def fits(attribute: str, table: str, *, strict: bool = False) -> bool:   # may the attribute group this table?
        if not attribute or not multi:
            return bool(attribute)
        verdict = reach_of(scope, attribute, table)
        return verdict == "reaches" or (verdict is None and not strict)

    def fact_of_attribute(n: str) -> dict | None:
        """The entity's own table for what it holds, else the largest fact it reaches, but one it belongs to: next to
        another fact, joined through a key they share, it keeps only the keys its own fact lists (as it should)."""
        reached = reached_facts(scope, n) if multi else None
        if not reached:
            return None
        home = home_table(scope, n, facts_only=True)
        if home and home.get("entity_table"):
            return home
        own = [f for f in direct_facts(scope, n) if not f.get("anchor_reads_several_tables")
               and any(f["table"] == x["table"] for x in reached)]
        return reached[0] if not own or any(f["table"] == reached[0]["table"] for f in own) else own[0]

    own_filters: dict[str, tuple[str, str | None, str]] = {}

    def filter_for(table: str, anchor_name: str, own_period: str, *, strict: bool = False,
                   _probe: tuple[str, str | None, str] = (filt, filt_value, fcond)) -> tuple[str, str | None, str]:
        """(attribute, value, WHERE) of the filtered checks on one table: the probe's filter where it reaches the
        table; else, unless a filter was asked for, the table's own period at its latest value (the largest group of an
        event date). ('', None, '') when it has none."""
        if _probe[2] and fits(_probe[0], table, strict=strict):
            return _probe
        if filter_spec or not own_period or not 2 <= (_distinct(attrs_by.get(own_period) or {}) or 0) <= PERIOD_GROUPS_MAX:
            return "", None, ""
        if table not in own_filters:
            got = rows_of(ask(f"SELECT CAST({quote_ident(own_period)} AS VARCHAR) AS v, CAST(COUNT({quote_ident(anchor_name)}) "  # nosec B608  # identifiers are quoted; the connector is read-only
                              f"AS VARCHAR) AS n FROM {M}{base} GROUP BY 1"))
            held = [(str(r.get("v")), _num(r.get("n")) or 0) for r in got or [] if not _blank(r.get("v")) and _num(r.get("n"))]
            top = max(held, key=lambda x: x[1])[0] if held else None
            value = (latest_observed([v for v, _ in held], scope)[0] or top) if period_kind(scope, own_period) == "snapshot" else top
            own_filters[table] = ("", None, "") if value is None else (own_period, value, cond(
                f"{quote_ident(own_period)} = {_typed_literal(value, str((attrs_by.get(own_period) or {}).get('type') or ''))}"))
        return own_filters[table]

    # gaps: periods with no fact rows inside a partner value's range (a deal-month missing from the data)
    gaps: list[dict[str, Any]] = []
    if partner and period and partner != period:
        P, T = quote_ident(partner), quote_ident(period)
        sql = f"SELECT CAST({P} AS VARCHAR) AS p, CAST({T} AS VARCHAR) AS t, CAST(COUNT({A}) AS VARCHAR) AS n FROM {M}{base} GROUP BY 1, 2"  # nosec B608  # identifiers are quoted; the connector is read-only
        gr = rows_of(ask(sql))
        if gr:
            periods = sorted({str(r.get("t")) for r in gr if not _blank(r.get("t"))})
            have: dict[str, set[str]] = {}
            for r in gr:
                if not _blank(r.get("p")) and not _blank(r.get("t")) and (_num(r.get("n")) or 0) > 0:
                    have.setdefault(str(r.get("p")), set()).add(str(r.get("t")))
            for pv, ts in sorted(have.items()):
                lo, hi = periods.index(min(ts)), periods.index(max(ts))
                missing = [t for t in periods[lo:hi + 1] if t not in ts]
                if missing:
                    gaps.append({"partner": pv, "missing": missing})
                    warnings.append(f"'{partner}' = {pv}: no fact rows for {period} {', '.join(missing[:6])}"
                                    f"{' …' if len(missing) > 6 else ''}, inside its range (missing data, or a load gap)")

    attr_out = []
    later: dict[str, tuple] = {}
    unknown_reach: list[str] = []
    several: dict[str, str] = {}   # fact table -> its anchor, when that anchor reads several tables
    # a partner that exists for some entities only drops the other facts' rows, whatever attribute stands beside it
    partner_only_in = [f["table"] for f in direct_facts(scope, partner)] if multi and partner and narrower_tables(scope, [partner]) else []
    for n in [x for x in attributes if x in attrs_by]:
        log(f"probe attribute {n}")
        a, N = attrs_by[n], quote_ident(n)
        item: dict[str, Any] = {"name": n, "issues": [], "shapes": {}}
        fact = fact_of_attribute(n)
        if multi and fact is None and reached_facts(scope, n) == []:   # scope's reach: no fact to check it against
            item["not_checked"] = {"all": "reaches none of the fact tables (scope.json reach)"}
            warnings.append(f"attribute '{n}': reaches none of the fact tables (scope.json reach): not checked")
            attr_out.append(item)
            continue
        if multi and fact is None:   # scope's reach has no entry for it: checked against the model's anchor
            item["reach"] = "unknown"
            unknown_reach.append(n)
        anchor_n = fact["anchor"] if fact else anchor
        A_n = quote_ident(anchor_n)
        total_n = total_of(anchor_n)
        if fact and fact.get("anchor_reads_several_tables"):   # its count depends on the query: no expected rows
            total_n = None
            item.setdefault("not_checked", {})["rows"] = (f"'{anchor_n}' reads several tables, so the rows it counts "
                                                          f"depend on the query: rows kept or repeated not compared")
            several.setdefault(fact["table"], anchor_n)
        if fact and anchor_n != anchor:
            item["anchor"] = anchor_n
        p_few = bool(partner_only_in and fact and fact["table"] not in partner_only_in)
        p_ok = bool(partner) and (fact is None or fits(partner, fact["table"])) and not p_few
        filt_n, value_n, fcond_n = (filter_for(fact["table"], anchor_n, str(fact.get("period") or "")) if fact else
                                    (filt, filt_value, fcond))
        f_ok = bool(fcond_n)
        partner_n = partner if p_ok else ""
        for label, wanted, ok in (("filtered", filt, f_ok), ("grouped with", partner, p_ok)):
            if wanted and not ok and n != wanted:
                item.setdefault("not_asked", {})[label] = (
                    f"'{wanted}' exists only for some of the rows of {fact['table']}" if fact and p_few and wanted == partner else
                    f"'{wanted}' doesn't reach {fact['table'] if fact else 'its fact'}")
        # Each check is one row: the connector sums and counts the groups, so a replayed reply is never a long value
        # list (item 32). The ORDER BY ... LIMIT barrier is needed: without it an outer aggregate over an
        # attribute-only GROUP BY is pushed down and misreads (COUNT(*) read 1 on one tenant and the fact's row count
        # on the other; verified live 2026-11-21). The list with no metric beside it needs attribute_text. The values are listed only when the counts say some are missing.
        V = "CAST({col} AS VARCHAR) AS v"
        listed_r = rows_of(ask(f"SELECT CAST(COUNT(CASE WHEN {_NONBLANK_V} THEN 1 END) AS VARCHAR) AS listed FROM "  # nosec B608
                               f"(SELECT {attribute_text(N)} AS v FROM {M}{base} GROUP BY 1 ORDER BY 1 LIMIT {PROBE_GROUP_LIMIT}) t"))
        alone_res = ask(_alone_sql(M, N, A_n, base))
        alone_r = rows_of(alone_res)
        shapes = [("alone", alone_res, total_n)]
        if fcond_n and n != filt_n and not (filter_error and fcond_n == fcond):
            sql = (f"SELECT CAST(COUNT(*) AS VARCHAR) AS groups, CAST(SUM(n) AS VARCHAR) AS kept FROM (SELECT "  # nosec B608
                   f"{V.format(col=N)}, COUNT({A_n}) AS n FROM {M}{fcond_n} GROUP BY 1 ORDER BY 1 LIMIT {PROBE_GROUP_LIMIT}) t")
            shapes.append((f"filtered to {filt_n} = {value_n}", ask(sql),
                           filtered_rows(anchor_n, fcond_n) if total_n is not None else None))
        if partner_n and n != partner:
            P = quote_ident(partner)
            sql = (f"SELECT CAST(COUNT(*) AS VARCHAR) AS groups, CAST(SUM(n) AS VARCHAR) AS kept FROM (SELECT "  # nosec B608
                   f"CAST({P} AS VARCHAR) AS p, {V.format(col=N)}, COUNT({A_n}) AS n FROM {M}{base} GROUP BY 1, 2 "
                   f"ORDER BY 1, 2 LIMIT {PROBE_GROUP_LIMIT}) t")
            shapes.append((f"grouped with {partner}", ask(sql), total_n))
        def not_checked(label: str, res: dict) -> None:   # nothing was checked in this shape: say so, and why
            err = str(res.get("error") or "no rows")
            item.setdefault("not_checked", {})[label] = err[:300]
            text = (f"{label}: not checked against '{anchor_n}' ({err[:120]})"
                    + ("; too many intermediate rows usually means no join path from this attribute to the anchor's "
                       "fact table: check it against a fact it reaches" if _NO_PATH_ERROR.search(err) else ""))
            warnings.append(f"attribute '{n}': {text}")
        if alone_r is None and listed_r is None:
            item["pending" if pending else "error"] = True
            if alone_res is not None:
                not_checked("alone", alone_res)
            attr_out.append(item)
            continue
        for label, res, expected in shapes:
            if res is None:
                continue   # pending
            rows = rows_of(res)
            if not rows:   # an error, or no reply row (item 71: seven attributes were silently skipped)
                not_checked(label, res)
                continue
            if expected is None:
                continue
            groups = _num(rows[0].get("groups")) or 0
            if groups >= PROBE_GROUP_LIMIT:
                item["issues"].append(f"{label}: {groups:,.0f} or more groups, too many to check")
                continue
            kept = _num(rows[0].get("kept")) or 0
            item["shapes"][label] = {"rows": kept, "expected": expected}
            if kept < expected - 0.5:
                item["issues"].append(f"{label}: keeps {kept:,.0f} of {expected:,.0f} fact rows ({expected - kept:,.0f} "
                                      f"lost: a key its lookup lacks, often the blank one)")
            elif expected and kept > expected + 0.5:
                times = kept / expected
                filled = _num(rows[0].get("with_rows")) or groups
                if filled >= 2 and abs(times - round(times)) < 1e-9 and round(times) == round(filled):
                    item["issues"].append(f"{label}: each of its {filled:,.0f} values gets all {expected:,.0f} fact rows "
                                          f"({kept:,.0f} in all): a cross join, no join path from it to the fact table "
                                          f"of '{anchor_n}'. Its metrics repeat the full total in every group")
                else:
                    item["issues"].append(f"{label}: its groups hold {kept:,.0f} rows for {expected:,.0f} fact rows "
                                          f"({times:.1f}x): the fact of '{anchor_n}' reaches it through a many-to-many "
                                          f"path, so a fact row sits in every group it has a value in. Each group is "
                                          f"right on its own; the groups overlap and don't add up to the total")
        listed = _num(listed_r[0].get("listed")) if listed_r else None
        with_rows = _num(alone_r[0].get("with_rows")) if alone_r else None
        if listed is not None and with_rows is not None:
            only_lookup: list[str] = []
            if listed > with_rows and listed > LISTED_VALUES_MAX:   # a key: the reply would be the whole list
                only_lookup = [f"({listed - with_rows:,.0f} of {listed:,.0f} values: too many to list)"]
            elif listed > with_rows:   # some listed values have no fact rows: list both to name them
                listing = rows_of(ask(f"SELECT {attribute_text(N)} AS v FROM {M}{base} GROUP BY 1"))  # nosec B608  # attribute only: the lookup
                alone = rows_of(ask(f"SELECT {V.format(col=N)}, CAST(COUNT({A_n}) AS VARCHAR) AS n FROM {M}{base} GROUP BY 1"))  # nosec B608
                if listing is not None and alone is not None:
                    with_data = {str(r.get("v")) for r in alone if (_num(r.get("n")) or 0) > 0 and not _blank(r.get("v"))}
                    only_lookup = sorted({str(r.get("v")) for r in listing if not _blank(r.get("v"))} - with_data)
                else:
                    only_lookup = [f"({listed - with_rows:,.0f} values; listing pending)"]
            item["lookup_only_values"] = only_lookup
            if only_lookup:
                shown = ", ".join(only_lookup[:12]) + (f" and {len(only_lookup) - 12} more" if len(only_lookup) > 12 else "")
                count = len(only_lookup) if listed_r and not only_lookup[0].startswith("(") else listed - with_rows
                item["issues"].append(f"{count:,.0f} value(s) only in its lookup (listed, but no fact rows"
                                      + (f" of '{anchor_n}'; another fact table may hold them" if multi else "") + f"): {shown}")
        if cross_check and (listed or 0) <= LISTED_VALUES_MAX:   # asked after the loop, for a sample: flagged attributes first
            later[n] = (N, A_n, fcond_n, partner_n, listed, with_rows, filt_n)
        if (a.get("type") or "").lower() in _NUMERIC and not _CODE_LIKE.search(_words(n)) \
                and not looks_like_integer_date(a) and total_n:
            cr = rows_of(ask(f"SELECT CAST(COUNT({N}) AS VARCHAR) AS n FROM {M}{base}"))  # nosec B608
            counted = _num(cr[0].get("n")) if cr else None
            item["count_over_attribute"] = counted
            if counted is not None and counted < 0.5 * total_n:
                item["issues"].append(f"numeric attribute read from its lookup: COUNT over it gives {counted:,.0f}, the "
                                      f"fact has {total_n:,.0f} rows, so AVG or SUM over it averages the lookup's values")
        warnings += [f"attribute '{n}': {x}" for x in item["issues"]]
        attr_out.append(item)

    # What the entity's own table holds is checked on that table, where nothing can be lost. The other facts join it
    # through the entity's key, the same join for all its attributes: one of them is tried per fact.
    for ent in [f for f in facts if f.get("entity_table") and not lists_a_subset(scope, f)] if multi else []:
        mine = [it for it in attr_out if it.get("shapes", {}).get("alone") and it.get("anchor", anchor) == ent["anchor"]
                and str(ent["table"]).casefold() in (held_on(scope, it["name"]) or [])]
        it = min(mine, key=lambda x: _distinct(attrs_by[x["name"]]) or 0, default=None)
        for f in facts if it else []:
            if f is ent or f.get("anchor_reads_several_tables") or reach_of(scope, it["name"], f["table"]) != "reaches":
                continue
            r = rows_of(ask(_alone_sql(M, quote_ident(it["name"]), quote_ident(f["anchor"]), base)))
            kept, expected = (_num(r[0].get("kept")) or 0 if r else None), total_of(f["anchor"])
            if kept is None or expected is None:
                continue
            it["shapes"][f"alone, with '{f['anchor']}'"] = {"rows": kept, "expected": expected}
            if kept < expected - 0.5:
                it["issues"].append(f"alone, with '{f['anchor']}': keeps {kept:,.0f} of {expected:,.0f} fact rows "
                                    f"({expected - kept:,.0f} lost: keys '{ent['table']}' lacks, often the blank one; the "
                                    f"same for every attribute of that table)")
                it.setdefault("lost_anchor", f["anchor"])
                warnings.append(f"attribute '{it['name']}': {it['issues'][-1]}")

    narrower = narrower_tables(scope, [it["name"] for it in attr_out if it.get("shapes")]) if multi else []
    if unknown_reach:
        warnings.append(f"{len(unknown_reach)} attribute(s) have no reach in scope.json, so they were checked against the "
                        f"model's anchor '{anchor}', which may not be their fact: rows lost or repeated there can be "
                        f"noise ({', '.join(unknown_reach[:10])}{' …' if len(unknown_reach) > 10 else ''}). Run scope "
                        f"again (with --model-export when you have one)")
    for tab, anc in several.items():
        warnings.append(f"fact table '{tab}': its anchor '{anc}' reads several tables (scope.json `reads_tables`), so "
                        f"attributes reaching only this fact were not checked for lost or repeated rows")

    # item 32 / 75: the full value lists (the old way) for a sample, next to the one-row checks. Attributes the
    # one-row checks flagged (lookup-only values, lost rows) first, then clean ones, in the probe's order.
    sampled: list[str] = []
    if cross_check:
        def flagged(it: dict) -> bool:
            return bool(it.get("lookup_only_values")) or any("lost" in x for x in it["issues"])
        order = [it for it in attr_out if it["name"] in later]
        sample = ([it for it in order if flagged(it)] + [it for it in order if not flagged(it)])[:max(cross_check, 0)]
        for it in sample:
            N_s, A_s, fcond_s, partner_s, listed_s, with_rows_s, filt_s = later[it["name"]]
            it["cross_check"] = _probe_cross_check(ask, rows_of, M, N_s, A_s, base, fcond_s, partner_s, it["name"],
                                                   filt_s, it, listed_s, with_rows_s)
            sampled.append(it["name"])
            if not it["cross_check"]["agree"]:
                warnings.append(f"attribute '{it['name']}': cross-check: the one-row checks and the full lists disagree "
                                f"({'; '.join(it['cross_check']['differences'])}): send probes.json to the dev chat")

    # item 74: a calendar attribute whose filter is ignored (WHERE year = 2025 returned both years, seen
    # 2026-11-23) is caught only by a filter test; join-paths has one, but it is often skipped for cost. Here each
    # calendar attribute (year, quarter, month, week, day, date, period) is filtered on one value against a fact
    # it reaches (two queries). An ignored filter is join-paths' finding, same id.
    calendar: dict[str, Any] = {}
    findings: list[dict] = []
    if calendar_filters:
        wanted = {_base_name(x) for x in attributes} if asked_attributes else None
        for t in _testable_attributes(scope, None):
            if not _CALENDAR_NAME.search(_words(t["attribute"])) or (wanted is not None and t["attribute"] not in wanted):
                continue
            if (_distinct(attrs_by.get(t["name"]) or {}) or 0) < 2 or form_alias(t["name"].casefold()).endswith("__start"):
                continue
            fact = fact_of_attribute(t["name"])
            if multi and fact is None and reached_facts(scope, t["name"]) == []:
                continue
            anchor_c = fact["anchor"] if fact else anchor
            log(f"probe calendar filter {t['name']}")
            res = filter_check(ask, model, t["name"], t["type"], anchor_c, where)
            if res is None:
                continue
            calendar[t["name"]] = res
            if res.get("verdict") in ("ignored", "mismatch"):
                findings.append(filter_finding(t["name"], [res], round_no=round_no, source="probe"))
                warnings.append(f"attribute '{t['name']}': a filter on it alone "
                                f"{'is ignored' if res['verdict'] == 'ignored' else 'gives another count'}: "
                                f"= {res.get('sent')} counts {res.get('filtered')} rows of '{anchor_c}', its group "
                                f"holds {res.get('grouped')} (finding {findings[-1]['id']})")

    # What the export alone says (scope.json `export_checks`, no query): attributes whose filter Mosaic ignores for
    # want of a relationship to the fact's key, conditional metrics that ignore the report's filter, fact metrics
    # that read several tables, and listed columns the connector can't query. A live filter test overrides the prediction
    # for the fact it was made on, and for that one only.
    checks = scope.get("export_checks") or {}
    testable = {t["attribute"]: t["name"] for t in _testable_attributes(scope, None)}
    have = {f["id"] for f in findings}
    if checks.get("invalid_relationships") and "R-invalid-relationships" not in have:
        findings.append(invalid_relationship_finding(checks["invalid_relationships"], round_no, "probe"))
        have.add("R-invalid-relationships")
    export_gaps = checks.get("filter_path_gaps") or []
    several_parents = parent_counts(ask, M, base, export_gaps, testable)
    partial: list[dict] = []
    export_filters: dict[str, list[dict]] = {}
    fact_anchor = {str(f.get("table")).casefold(): f["anchor"] for f in fact_anchors(scope)}
    for g in export_gaps:
        n = testable.get(g["attribute"].casefold(), g["attribute"])
        about = gap_anchors(scope, g)      # the facts it is about -> the metric that counts each one's rows
        live = calendar.get(n)
        elsewhere = live if live and live.get("anchor") not in about.values() else None   # tried on a fact it isn't about
        if elsewhere:
            live = None
        worst = several_parents.get(g["attribute"])
        refuted = g.get("not_a_parent") or (
            f"a {g['proposal']['child']} has up to {worst:,.0f} {g['attribute']} values" if worst and worst > 1 else "")
        if g.get("via_many_to_many") and not (live and live.get("verdict") in ("ignored", "mismatch")):
            warnings.append(f"attribute '{n}': it reaches {', '.join(g['facts'])} through a many_to_many relationship "
                            f"only. A filter through one applied in the one case tested live: test yours before relying "
                            f"on it")
            continue
        if not (live and live.get("verdict") in ("ok", "ignored", "mismatch")) and \
                (refuted or (multi and not g.get("proposal"))):
            partial.append({**g, "why": refuted or "no key of its table determines it"})
            continue
        if refuted:
            g = {**g, "proposal": None}
        tests = [live] if live else []
        rest = [a for t, a in about.items() if t.casefold() in fact_anchor and not (live and a == live.get("anchor"))]
        if rest and len(export_filters) < EXPORT_FILTER_TESTS:   # the export only predicts: ask each fact it names
            tests += [r for r in (filter_check(ask, model, n, str((attrs_by.get(n) or {}).get("type") or ""), a, where)
                                  for a in rest) if r]
            export_filters[n] = tests
        holds = {r["anchor"] for r in tests if r.get("verdict") == "ok"}
        if holds and all(a in holds for t, a in about.items() if t.casefold() in fact_anchor):
            warnings.append(f"attribute '{n}': the export predicts its filter is ignored (no relationship down to the "
                            f"key of {', '.join(g['facts'])}), but a live filter test applied it: no finding")
            continue
        bad = [r for r in [*tests, *([elsewhere] if elsewhere else [])] if r.get("verdict") in ("ignored", "mismatch")]
        live = bad[0] if bad else None
        g = {**g, "facts": [t for t, a in about.items() if a not in holds]}      # where the filter holds live, no finding
        f = filter_finding(n, bad, untested=[about[t] for t in g["facts"]],
                           rel_note=(". From the model export: " if live else "From the model export, no query: ")
                           + f"'{g['attribute']}' reaches {', '.join(g['facts'])} through its table's join column but "
                             f"has no parent-child relationship down to an attribute those facts have, so a WHERE on "
                             f"it returns the facts' full totals (grouping by it still works)",
                           proposal=g.get("proposal"), round_no=round_no, source="probe")
        if refuted:
            f["recommendation"] = (f"No one_to_many relationship fits: {refuted}. Added anyway, the filter would return "
                                   f"every {', '.join(g['facts'])} row of any key that has the value. Say in the "
                                   f"attribute's description which facts it can filter, or decline.")
        if f["id"] in have:      # the calendar test above raised it, with no relationship to propose: this one says more
            findings[next(i for i, x in enumerate(findings) if x["id"] == f["id"])] = f
            continue
        findings.append(f)
        have.add(f["id"])
        warnings.append(f"attribute '{n}': {'its filter is ignored' if live else 'its filter will be ignored (export)'}: "
                        f"no relationship down to the key of {', '.join(g['facts'])} (finding {f['id']})")
    if partial:
        findings.append(partial_reach_finding(partial, testable, round_no))
        warnings.append(f"{len(partial)} attribute(s) can't filter every fact: no relationship fits the data (finding "
                        f"{findings[-1]['id']}, low)")
    for k in scope.get("undercounted_keys") or []:
        findings.append(undercounted_finding(k, scope, round_no))
        warnings.append(f"attribute '{k['attribute']}': COUNT(DISTINCT) reads {k['alone']:,.0f} of {k['most']:,.0f} "
                        f"(finding {findings[-1]['id']})")
    for g in checks.get("filters_through_shared_key") or []:   # one attribute tried per table, on one other fact
        seen_live = None
        names_g = [testable[a.casefold()] for a in g["attributes"] if a.casefold() in testable]
        other = next((fact_anchor[t.casefold()] for t in g["facts"] if t.casefold() in fact_anchor), None)
        for n in names_g[:3] if other else []:
            r = filter_check(ask, model, n, str((attrs_by.get(n) or {}).get("type") or ""), other, where)
            if r and r.get("verdict") in ("ok", "ignored", "mismatch"):
                seen_live = {**r, "attribute": n}
                break
        if seen_live and seen_live["verdict"] == "ok":
            warnings.append(f"attributes of {g['table']}: a filter on '{seen_live['attribute']}' does reach "
                            f"'{seen_live['anchor']}', though the export shows no relationship: no finding")
            continue
        findings.append(shared_key_finding(g, seen_live, round_no))
        warnings.append(f"{len(g['attributes'])} attribute(s) of {g['table']} don't filter the other facts that hold "
                        f"{g['key']} (finding {findings[-1]['id']}, medium)")
    inflated = []
    for c in (scope.get("several_parents") or [])[:CASE_FANOUT_TESTS]:   # item 112: seen on one tenant of two
        f = next((x for x in scope.get("facts") or [] if x["table"] != c["table"] and x.get("anchor")
                  and not x.get("anchor_reads_several_tables") and values_on(scope, c["child"], x["table"])), None)
        if not f:
            continue
        S, K, Q = quote_ident(f["anchor"]), quote_ident(c["child"]), quote_ident(c["parent"])
        one = rows_of(ask(f"SELECT SUM({S}) AS n FROM {M}{base}"))  # nosec B608
        two = rows_of(ask(f"SELECT SUM({S}) AS n, COUNT(DISTINCT CASE WHEN {Q} IS NOT NULL THEN {K} END) AS k FROM {M}{base}"))  # nosec B608
        x, y = (_num(one[0].get("n")) if one else None), (_num(two[0].get("n")) if two else None)
        if x is not None and y is not None and not _close(x, y):
            inflated.append({"metric": f["anchor"], "attribute": c["parent"], "alone": x, "beside_case": y})
            warnings.append(f"metric '{f['anchor']}': {x:,.0f} alone but {y:,.0f} beside COUNT(DISTINCT CASE ... "
                            f"\"{c['parent']}\" ...): an attribute with several values per {c['child']} inside a CASE "
                            f"repeats the other metrics of the query. Ask for the two in separate queries")
    ignores = set((checks.get("conditional_metrics") or {}).get("ignores_report_filter") or [])
    applies = (checks.get("conditional_metrics") or {}).get("applies_report_filter") or []

    # Metrics are read plain, as analysts write them: wrapping an aggregate (CAST, ROUND, arithmetic) can bypass a
    # fact metric's own aggregation. The connector's thousands separators are parsed.
    anchor_table = _metric_table(mets_by.get(anchor) or {})
    met_out = []
    mnames = [n for n in metrics if n in mets_by]
    # A date-typed metric can't be summed or averaged (Trino: "Unexpected parameters (date) for function sum"; seen
    # 2026-11-24, 13 failing queries): it is read with MIN and MAX only. A count typed as a date is a type defect.
    dated = [n for n in mnames if (mets_by[n].get("type") or "").lower().startswith(("date", "timestamp"))]
    mnames = [n for n in mnames if n not in dated]
    for n in dated:
        item = {"name": n, "issues": [], "type": mets_by[n].get("type")}
        agg = (re.match(r"^\s*(\w+)\(", mets_by[n].get("formula") or "") or [None, ""])[1].lower()
        if agg == "count":
            item["issues"].append(f"it counts rows but its type is {mets_by[n].get('type')}: SUM, AVG and arithmetic "
                                  f"over it fail. Set a whole-number type")
        r = ask(f"SELECT CAST(MIN({quote_ident(n)}) AS VARCHAR) AS lo, CAST(MAX({quote_ident(n)}) AS VARCHAR) AS hi "  # nosec B608
                f"FROM {M}{base}")
        rows = rows_of(r)
        if rows:
            item["min"], item["max"] = rows[0].get("lo"), rows[0].get("hi")
        elif r is not None:
            item["error_text"] = str(r.get("error") or "no rows")[:300]
            item["issues"].append(f"MIN and MAX over it fail: {item['error_text'][:160]}")
        else:
            item["pending"] = True
        item["notes"] = ["a date: read with MIN or MAX only (SUM, AVG and CAST(SUM(...)) are not tried)"]
        warnings += [f"metric '{n}': {x}" for x in item["issues"]]
        met_out.append(item)
    # Several facts: each metric is checked with its own fact's anchor, and grouped or filtered only by attributes
    # that reach its table (a fact's metric grouped by another fact's period repeats one value in every group). A
    # query mixing two facts' metrics fails as a whole when one can't reach the grouping, so chunks keep one table.
    every = {n: _metric_fact_keys(n, mets_by, attrs_by, scope) if multi else set() for n in mnames}
    keys: dict[str, Any] = {n: next(iter(ks)) if len(ks) == 1 else tuple(sorted(str(k or "") for k in ks)) if multi else None
                            for n, ks in every.items()}
    by_key: dict[Any, list[str]] = {}
    for n in mnames:
        by_key.setdefault(keys[n], []).append(n)
    queue = [names[i:i + max(batch, 1)] for names in by_key.values() for i in range(0, len(names), max(batch, 1))]
    shapes: dict[str, tuple[str, str, str]] = {}   # metric -> the period, partner and filter its groups were read with
    model_wide = (period, filt, fcond, partner, filt_rows, ent_total, ent_filtered, total, filt_value)
    while queue:
        chunk = queue.pop(0)
        log(f"probe {len(chunk)} metrics")
        period, filt, fcond, partner, filt_rows, ent_total, ent_filtered, total, filt_value = model_wide
        A_c, mkey = A, keys[chunk[0]]
        left_out: dict[str, str] = {}
        if multi and (mkey is None or isinstance(mkey, tuple)):
            # several tables, or one that can't be told: grouped and filtered only by what reaches them all (by one
            # fact's period, another's metric reads blank or 0 in every group)
            tabs = [t for t in mkey or ()]
            why = "the table it reads can't be told" if not tabs or "" in tabs else f"it reads {', '.join(tabs)}"
            for label, name in (("period", period), ("filter", filt), ("partner", partner)):
                if name and (not tabs or "" in tabs or not all(fits(name, t, strict=True) for t in tabs)):
                    left_out[label] = f"'{name}' not used: {why}, and it isn't known to reach " + ("it" if len(tabs) < 2 else "them all")
            period, partner = ("" if "period" in left_out else period), ("" if "partner" in left_out else partner)
            if "filter" in left_out:
                fcond, filt, filt_rows, ent_total, ent_filtered = "", "", None, None, None
            mkey = None
        elif mkey:
            mfact, mdim = fact_by_table.get(mkey), dim_by_table.get(mkey)
            tab = str((mfact or mdim or {}).get("table") or mkey)
            strict = mfact is None   # a dimension table (or one scope doesn't know): only what is known to reach it
            home = mfact or (mdim if (mdim or {}).get("anchor") else None) or {}
            own_period = str(home.get("period") or "")
            if (_distinct(attrs_by.get(own_period) or {}) or 0) > PERIOD_GROUPS_MAX:
                own_period = ""      # a day-level date over decades: thousands of groups in one reply
            new_period = period if fits(period, tab, strict=strict) else own_period
            anchor_c = home.get("anchor") or anchor
            A_c = quote_ident(anchor_c)
            filt, filt_value, fcond = filter_for(tab, anchor_c, own_period, strict=strict)
            if not fcond:
                filt_rows, ent_total, ent_filtered = None, None, None
            elif anchor_c != anchor or fcond != model_wide[2]:
                filt_rows = filtered_rows(anchor_c, fcond)
                ent_total, ent_filtered = entities(base, "", A_c), entities(fcond, "", A_c)
            if partner and not fits(partner, tab, strict=strict):
                partner = ""
            total = total_of(anchor_c)
            period = new_period
        plain = ", ".join(f"SUM({quote_ident(n)}) AS m{i}" for i, n in enumerate(chunk))
        wrapped = ", ".join(f"CAST(SUM({quote_ident(n)}) AS VARCHAR) AS m{i}" for i, n in enumerate(chunk))
        tot_res = ask(f"SELECT {plain} FROM {M}{base}")  # nosec B608
        tot = rows_of(tot_res)
        if tot is None and tot_res is not None and len(chunk) > 1:
            # one metric's error fails the whole query: probe each alone so only the failing one is marked (seen
            # 2026-11-18: a compound with a constant failed a plain SUM and took five other metrics down with it)
            queue = [[n] for n in chunk] + queue
            continue
        tot_w = rows_of(ask(f"SELECT {wrapped} FROM {M}{base}"))  # nosec B608
        averages = [(i, n) for i, n in enumerate(chunk)
                    if (re.match(r"^\s*(\w+)\(", mets_by[n].get("formula") or "") or [None, ""])[1].lower()
                    in ("avg", "average", "mean")]
        tot_a = rows_of(ask("SELECT " + ", ".join(f"AVG({quote_ident(n)}) AS m{i}" for i, n in averages)  # nosec B608
                            + f" FROM {M}{base}")) if averages else None
        by_t = rows_of(ask(f"SELECT CAST({quote_ident(period)} AS VARCHAR) AS g, {plain} FROM {M}{base} GROUP BY 1")) if period else None  # nosec B608
        by_f = (by_t if filt == period else
                rows_of(ask(f"SELECT CAST({quote_ident(filt)} AS VARCHAR) AS g, {plain} FROM {M}{base} GROUP BY 1"))) if fcond else None  # nosec B608
        ftot = rows_of(ask(f"SELECT {plain} FROM {M}{fcond}")) if fcond else None  # nosec B608
        by_p = rows_of(ask(f"SELECT CAST({quote_ident(partner)} AS VARCHAR) AS g, {plain} FROM {M}{fcond or base} "  # nosec B608
                           f"GROUP BY 1")) if partner else None
        for i, n in enumerate(chunk):
            m = mets_by[n]
            key = f"m{i}"
            shapes[n] = (period, partner, fcond)
            item = {"name": n, "issues": [], "filter": f"{filt} = {filt_value}" if fcond else None, "partner": partner or None}
            if mkey:
                item.update(fact=mkey, grouped_by={"period": period or None, "partner": partner or None},
                            **({"anchor": anchor_c} if anchor_c != anchor else {}))
            if left_out:
                item["not_checked"] = dict(left_out)
            if tot is None:
                item["pending" if tot_res is None else "error"] = True
                if tot_res is not None:   # the plain read analysts write first fails: say so, and what works instead
                    err = str(tot_res.get("error") or "no rows")
                    item["error_text"] = err
                    works = [label for label, ok in (
                        ("CAST(SUM(...))", tot_w is not None),
                        (f"grouped by '{period}'", by_t is not None),
                        ("AVG(...)", rows_of(ask(f"SELECT AVG({quote_ident(n)}) AS m0 FROM {M}{base}")) is not None),  # nosec B608
                    ) if ok]
                    item["works"] = works
                    item["issues"].append(f"a plain SUM(...) with no GROUP BY fails: {err[:160]}"
                                          + (f". These work: {', '.join(works)}" if works else ". No other shape tried "
                                             "worked either")
                                          + ". Analysts write the plain form first: fix the metric, or say in its "
                                            "description how to read it")
                    warnings += [f"metric '{n}': {x}" for x in item["issues"]]
                met_out.append(item)
                continue
            t = _num(tot[0].get(key)) if tot else None
            t_w = _num(tot_w[0].get(key)) if tot_w else None
            item["total"], item["total_wrapped"] = t, t_w
            item["notes"] = []
            agg = (re.match(r"^\s*(\w+)\(", m.get("formula") or "") or [None, ""])[1].lower()
            if tot_w is not None and not _close(t or 0, t_w or 0):   # an empty column: NULL plain, 0 wrapped
                text = (f"wrapping changes its value: SUM gives {t}, CAST(SUM(...)) gives {t_w}; an expression "
                        f"around it bypasses its own aggregation ({agg or 'not a sum'})")
                if agg in ("avg", "average", "mean"):   # an average: expected; analysts must read it plain
                    item["notes"].append(text + ". Expected for an average: read it plain")
                else:
                    item["issues"].append(text + ". If a total is meant, the aggregation is wrong; if not, say "
                                                 "what it returns in its description")
            if tot_a is not None and agg in ("avg", "average", "mean"):
                t_avg = _num(tot_a[0].get(key))
                item["total_avg"] = t_avg
                if t is not None and t_avg is not None and abs(t - t_avg) >= 0.05 and float(t).is_integer() \
                        and int(t) == int(t_avg):
                    item["issues"].append(f"plain SUM reads it as a whole number, truncated ({t:g} for {t_avg}): its "
                                          f"data type ({m.get('type') or '?'}) drops the fraction. Set the metric's "
                                          f"type to a decimal, or read it with AVG(...) until then")
            groups_t = [(r.get("g"), _num(r.get(key))) for r in by_t or []]
            grouped = {d: [[g, _num(r.get(key))] for r in rows[:PROBE_GROUPS_KEPT] for g in [r.get("g")]]
                       for d, rows in (("period", by_t), ("partner", by_p)) if rows}
            if grouped:
                item["groups"] = grouped
            filled_t = [v for _, v in groups_t if v not in (None, 0)]
            groups_f = [(r.get("g"), _num(r.get(key))) for r in by_f or []]
            f_total = _num(ftot[0].get(key)) if ftot else None
            item["filtered_total"] = f_total
            in_grouped = next((v for g, v in groups_f if str(g) == str(filt_value)), None)
            item["filter_row_in_grouped"] = in_grouped
            if fcond and ftot is not None and by_f is not None and f_total is not None and in_grouped is not None \
                    and not _close(f_total, in_grouped):
                item["issues"].append(f"depends on the query's shape: {f_total} when filtered to {filt} = {filt_value}, "
                                      f"{in_grouped} in that row of the query grouped by {filt}")
            filled_f = [v for _, v in groups_f if v not in (None, 0)]
            kept_share = (ent_filtered / ent_total) if ent_total and ent_filtered is not None else \
                         ((filt_rows / total) if total and filt_rows is not None else None)
            # exactly the value shown: _close's display allowance (0.005) called an average that moved from 0.672 to
            # 0.669 "the same" (seen 2026-11-18); a metric that ignores the filter returns the identical value
            counted = _counted_attribute(m.get("formula") or "", attrs_by)   # a count of an attribute's values:
            if fcond and t and f_total is not None and f_total == t and kept_share is not None \
                    and kept_share < 0.9 and len(filled_f) >= 2 and counted:   # its own share decides (seen live
                c_all, c_kept = entities(base, counted, A_c), entities(fcond, counted, A_c)   # 2026-11-20: 2 kept
                if c_all and c_kept is not None:                                    # by a filter keeping 11% of
                    kept_share = c_kept / c_all                                     # the promotions)
                    item["notes"].append(f"counts '{counted}': the filter keeps {c_kept:g} of its {c_all:g} values")
            if fcond and t and f_total is not None and f_total == t and kept_share is not None \
                    and kept_share < 0.9 and len(filled_f) >= 2:   # one filled group = that group only, not this
                cause = (" Its condition doesn't apply the report's filter (export: '<[...]>' with no ';+')"
                         if n.casefold() in {x.casefold() for x in ignores} else
                         " (reads a lookup, or a level rule that ignores the filter)")
                item["issues"].append(f"ignores a filter that keeps {kept_share:.0%} of "
                                      f"{'entities' if ent_total else 'fact rows'}: same value ({t}) with and without "
                                      f"{filt} = {filt_value}.{cause}")
            additive = bool(m.get("formula") and re.match(r"^\s*sum\(", m["formula"], re.I)
                            and _RAW_METRIC.match(m["formula"].strip()))
            if additive and t is not None and filled_t and not _close(sum(filled_t), t):
                item["issues"].append(f"the groups by '{period}' add up to {sum(filled_t):,.2f}, not the total {t:,.2f}")
            if len(filled_t) >= 3 and len(set(filled_t)) == 1:
                item["issues"].append(f"returns the same value ({filled_t[0]:,.2f}) in every group of '{period}'")
            p_filled = [v for v in (_num(r.get(key)) for r in by_p or []) if v not in (None, 0)]
            if len(p_filled) >= 3 and len(set(p_filled)) == 1:
                item["issues"].append(f"returns the same value ({p_filled[0]:,.2f}) in every group of '{partner}'"
                                      + (f" when filtered to {filt} = {filt_value}" if fcond else "")
                                      + " (a Max where a Sum was meant, or a level rule that ignores the split)")
            if period and len(groups_t) >= 3 and len(filled_t) == 1 \
                    and not _LATEST_WORDS.search(f"{n} {m.get('description') or ''}"):
                item["issues"].append("returns a value for one period only, and neither its name nor its description "
                                      "says it is a latest-period metric")
            table = _metric_table(m)
            dim = dim_by_table.get(table.casefold()) if table else None
            if facts and dim:   # scope told facts from tables that describe an entity: only those are warned
                key_n = dim.get("key") or "its key"
                item["issues"].append(f"reads '{table}', one row per '{key_n}', which is also the lookup '{dim.get('reached_by')}' "
                                      f"joins through: it is read per {key_n}, and next to '{dim.get('reached_by')}' "
                                      f"metrics or grouped finer than {key_n} it repeats each {key_n}'s value. Say so in "
                                      f"its description (one finding for the table's metrics)")
            elif (fact_by_table.get(table.casefold()) or {}).get("entity_table") and fact_by_table[table.casefold()].get("reached_by"):
                ent = fact_by_table[table.casefold()]
                item["notes"].append(f"reads '{table}', one row per '{ent['row_id']}': next to metrics of '{ent['reached_by']}' "
                                     f"grouped finer than {ent['row_id']}, it repeats each {ent['row_id']}'s value")
            elif not facts and table and anchor_table and table != anchor_table:
                item["issues"].append(f"reads table '{table}', not the fact table of the anchor ('{anchor_table}'): if "
                                      f"it is a lookup or mapping table, aggregating it reads that table's rows, not "
                                      f"the facts (fine if it is another fact table)")
            warnings += [f"metric '{n}': {x}" for x in item["issues"]]
            met_out.append(item)

    period, filt, fcond, partner, filt_rows, ent_total, ent_filtered, total, filt_value = model_wide

    if ignores:
        seen = [it["name"] for it in met_out if it["name"].casefold() in {x.casefold() for x in ignores}
                and any(x.startswith("ignores a filter") for x in it["issues"])]
        findings.append(integrity_finding(
            "M-conditional-report-filter", f"{len(ignores)} conditional metric(s) ignore the report's filter",
            "metric",
            f"From the model export: {', '.join(sorted(ignores))} carry a condition that doesn't apply the report's "
            f"filter ('<[...]>' with no ';+')"
            + (f"; {', '.join(applies)} apply it ('<[...];+>')" if applies else "")
            + (f". The probe saw it: {', '.join(seen)} kept the whole-model value under {model_wide[1]} = {filt_value}"
               if seen else "") + ". Under any WHERE on another attribute they return their whole-model value, and "
               "ratios built on them read above 100%",
            "Rebuild each so that its own condition and the report's filter both apply (as the metrics listed as applying "
            "it do). After the change, the export shows ';+' in the condition and the probe's filtered total matches the "
            "grouped one. Approve, Modify, or Decline if a metric is meant to ignore report filters (then say so in its "
            "description).", round_no=round_no, source="probe",
            checks=[{"command": "probe", "expect": "conditional metrics apply the report filter"}]))
    several_metrics = checks.get("multi_table_metrics") or {}
    if several_metrics:
        findings.append(integrity_finding(
            "M-several-tables", f"{len(several_metrics)} fact metric(s) read the same measure from several tables",
            "metric",
            "; ".join(f"'{k}': {', '.join(v)}" for k, v in sorted(several_metrics.items()))
            + ". Mosaic answers from a table that has the query's attributes, so how many rows such a metric counts "
              "(and which table's values it adds) depends on the query",
            "Fine when one table summarizes the other (check that their totals agree). Say in each metric's description "
            "which table answers at which level, and count rows with a metric that reads one table. Approve the "
            "descriptions, or Decline.", round_no=round_no, impact="low", source="probe"))
    bad_names = (scope.get("notes") or {}).get("unqueryable_attributes") or []
    if bad_names:
        findings.append(integrity_finding(
            "A-unqueryable-columns", f"{len(bad_names)} listed attribute column(s) can't be queried by their listed name",
            "attribute",
            "; ".join(f"'{b['name']}': {b['error'][:100]}" + (f" (\"{b['try_as']}\" may work)" if b.get("try_as") else "")
                      for b in bad_names),
            "Analysts and agents use the names get_semantics lists, and these fail. Rename the attribute so its "
            "listed name works (a name ending in '_' breaks the '__<form>' alias; Studio renames time attributes). "
            "Approve, or Decline.", round_no=round_no, impact="medium", source="probe",
            checks=[{"command": "probe", "expect": "every listed column queries (scope notes)"}]))

    # The model's own compound metrics, read offline: the constant and blank rules the plan check applies to new
    # ones (memory §0f, rule 3b). A ratio times 100 read 0 on every group with no data (seen 2026-11-23).
    for it in met_out:
        f = (mets_by[it["name"]].get("formula") or "").strip()
        if not f or _RAW_METRIC.match(f):
            continue
        for w in dict.fromkeys(compound_constant_warnings(compound_from_display(f))):
            it["issues"].append(f"its formula ({f[:120]}): {w}")
            warnings.append(f"metric '{it['name']}': {it['issues'][-1]}")

    # Blank groups read as 0 (seen 2026-11-18): a constant times a blank operand evaluates as 0 in Mosaic, so
    # 100 * [ratio] reads 0 where the ratio is blank. Compare each derived metric's groups with its operands'
    # (read here when the probe list left them out), and with the previous round's probe of the same metric.
    # Both sides are read with the same grouping and filter, the derived metric's own: with several facts these differ by
    # metric, and one fact's months say nothing about another's.
    probed = {it["name"]: it for it in met_out if it.get("groups")}
    operands = {n: formula_operands(mets_by[n].get("formula") or "", list(mets_by)) for n in probed}
    ref_groups: dict[tuple[str, tuple[str, str, str]], dict[str, list]] = {(n, shapes[n]): probed[n]["groups"] for n in probed}
    wanted_ops: dict[tuple[str, str, str], list[str]] = {}
    for n, ops in operands.items():
        for o in ops:
            if (o, shapes[n]) not in ref_groups and o not in wanted_ops.setdefault(shapes[n], []):
                wanted_ops[shapes[n]].append(o)
    for shape, missing in wanted_ops.items():
        op_period, op_partner, op_fcond = shape
        for chunk in [missing[i:i + max(batch, 1)] for i in range(0, len(missing), max(batch, 1))]:
            plain = ", ".join(f"SUM({quote_ident(n)}) AS m{i}" for i, n in enumerate(chunk))
            rows_by = {"period": rows_of(ask(f"SELECT CAST({quote_ident(op_period)} AS VARCHAR) AS g, {plain} FROM {M}{base} "  # nosec B608
                                             f"GROUP BY 1")) if op_period else None,
                       "partner": rows_of(ask(f"SELECT CAST({quote_ident(op_partner)} AS VARCHAR) AS g, {plain} "  # nosec B608
                                              f"FROM {M}{op_fcond or base} GROUP BY 1")) if op_partner else None}
            for i, n in enumerate(chunk):
                ref_groups[(n, shape)] = {d: [[r.get("g"), _num(r.get(f"m{i}"))] for r in rows[:PROBE_GROUPS_KEPT]]
                                          for d, rows in rows_by.items() if rows}
    # An operand that is blank on the whole model: a compound over it reads 0 everywhere, which looks like an answer
    # (Mosaic reads a blank numerator over a filled denominator as 0; live 2026-12-22 on two tenants)
    totals = {it["name"]: it["total"] for it in met_out if "total" in it}
    zero = [it for it in met_out if it.get("total") == 0 and formula_operands(mets_by[it["name"]].get("formula") or "", list(mets_by))]
    unread = list(dict.fromkeys(o for it in zero for o in formula_operands(mets_by[it["name"]]["formula"], list(mets_by)) if o not in totals))
    for chunk in [unread[i:i + max(batch, 1)] for i in range(0, len(unread), max(batch, 1))]:
        r = rows_of(ask("SELECT " + ", ".join(f"SUM({quote_ident(o)}) AS m{i}" for i, o in enumerate(chunk)) + f" FROM {M}{base}"))  # nosec B608
        if r:
            totals.update({o: _num(r[0].get(f"m{i}")) for i, o in enumerate(chunk)})
    for it in zero:
        empty = [o for o in formula_operands(mets_by[it["name"]]["formula"], list(mets_by)) if o in totals and totals[o] is None]
        if empty:
            named = f"{', '.join(repr(o) for o in empty)} {'is' if len(empty) == 1 else 'are'} blank"
            it["issues"].append(f"reads 0 on the rows read (--where {where}) because {named} on them: there may be nothing to "
                                f"count there. Probe it without --where before calling it a defect" if where else
                                f"reads 0 on the whole model because {named} everywhere: not a real 0. Fix that metric first "
                                f"(its aggregation or its condition)")
            warnings.append(f"metric '{it['name']}': {it['issues'][-1]}")
    prev_items = {m.get("name"): m for m in (previous or {}).get("metrics") or []}
    for n, it in probed.items():
        ops = operands.get(n) or []
        dims = {"period": shapes[n][0], "partner": shapes[n][1]}
        for dim, rows in it["groups"].items():
            op_groups = [(ref_groups.get((o, shapes[n])) or {}).get(dim) for o in ops]
            op_vals = [{str(g): v for g, v in groups or []} for groups in op_groups]
            if not ops or not all(op_groups):
                continue
            hit = [str(g) for g, v in rows if v == 0 and all(ov.get(str(g)) is None for ov in op_vals)]
            if hit:
                label = dims[dim]
                scaled = bool(compound_constant_warnings(compound_from_display(mets_by[n].get("formula") or "")))
                cause = ("a constant times a blank operand reads 0 in Mosaic. Rebuild it so those groups stay blank, or "
                         "say in its description that 0 means no data" if scaled else
                         "no constant multiplies an operand, so the 0 comes from how Mosaic combines blanks here. If "
                         "there is nothing to measure in those groups, say in its description that 0 means no data")
                it["issues"].append(f"reads 0 in {len(hit)} group(s) of '{label}' where {', '.join(repr(o) for o in ops)} "
                                    f"{'is' if len(ops) == 1 else 'are'} blank ({', '.join(hit[:5])}"
                                    f"{', ...' if len(hit) > 5 else ''}): {cause}")
                warnings.append(f"metric '{n}': {it['issues'][-1]}")
        changes = blank_zero_changes(it["groups"], (prev_items.get(n) or {}).get("groups") or {})
        if changes:
            text = "; ".join(f"by '{dims[d]}' {', '.join(c[:5])}{', ...' if len(c) > 5 else ''}" for d, c in changes.items())
            it["issues"].append(f"blank and 0 changed places since the previous probe ({text}): a rewritten formula "
                                f"changed how groups with no data read")
            warnings.append(f"metric '{n}': {it['issues'][-1]}")
    if cross_check:
        checked = [a for a in attr_out if "cross_check" in a]
        cc_summary = {"attributes": len(checked), "agree": sum(1 for a in checked if a["cross_check"]["agree"]),
                      "with_lost_rows": sum(1 for a in checked if a["cross_check"]["lists"]["lost_rows"]),
                      "with_lookup_only_values": sum(1 for a in checked if a["cross_check"]["lists"]["lookup_only"]),
                      "sample_size": cross_check, "sampled": sampled,
                      "note": "attributes the one-row checks flagged (lookup-only values, lost rows) first, then clean "
                              "ones in probe order"}
    return {"version": 5, "model": model, "generated": time.strftime("%Y-%m-%d"), "anchor": anchor,
            **({"cross_check": cc_summary} if cross_check else {}),
            "total_rows": total, "entities": ent_total,
            "filter": {"attribute": filt or None, "value": filt_value, "sent": filt_sql or None, "rows": filt_rows,
                       "entities": ent_filtered, **({"error": filter_error[:300]} if filter_error else {})},
            "partner": partner or None, "gaps": gaps, "pending_queries": pending,
            **({"facts": [{"table": f["table"], "anchor": f["anchor"], "rows": total_of(f["anchor"])} for f in facts]}
               if multi else {}),
            **({"inflated_beside_case": inflated} if inflated else {}),
            **({"calendar_filters": calendar} if calendar else {}), "findings": findings,
            **({"narrower_tables": narrower} if narrower else {}),
            "attributes": attr_out, "metrics": met_out, "warnings": warnings,
            "notes": [*(f"{len(x['attributes'])} attribute(s) of {x['table']} exist for {x['keys']:,.0f} of {x['of']:,.0f} "
                        f"'{x['key']}' values ({', '.join(x['attributes'][:12])}{', ...' if len(x['attributes']) > 12 else ''}): "
                        f"next to another table's metric they keep only those values' rows. That is expected, not lost rows; "
                        f"they were checked on their own table" for x in narrower),
                      "Each object is checked in several query shapes (alone, filtered, with a second attribute) "
                      "because the common defects only show in some of them.",
                      "Metrics are read plain, as analysts write them; the CAST variant is compared, not used.",
                      "Fact rows are counted with the anchor metric; attribute-only queries read lookups.",
                      "A warning is evidence to confirm, not a verdict: a metric with a deliberate level rule repeats "
                      "its value or ignores a filter by design (say so in its description)."]}


# ── run ──────────────────────────────────────────────────────────────────────────────────────

def _select(questions: list[dict], only: str = "", levels: str = "") -> list[dict]:
    ids = {s.strip() for s in only.split(",") if s.strip()}
    lv = {int(s) for s in levels.split(",") if s.strip()}
    return [q for q in questions if (not ids or q.get("id") in ids) and (not lv or q.get("level") in lv)]


CHARS_PER_TOKEN = 4   # rough English/SQL average; costs are estimates of connector I/O, not billed tokens


def query_cost(sql: str, reply_text: str) -> dict[str, int]:
    """What one connector query moved: the SQL sent and the reply received, with an estimated token count.
    Claude's own reasoning around the query is not included (a chat can't see its token counts)."""
    sent, received = len(sql or ""), len(reply_text or "")
    return {"queries": 1, "sql_chars": sent, "reply_chars": received,
            "est_tokens": -(-(sent + received) // CHARS_PER_TOKEN)}


def add_costs(*costs: dict | None) -> dict[str, int]:
    out = {"queries": 0, "sql_chars": 0, "reply_chars": 0, "est_tokens": 0}
    for c in costs:
        for k in out:
            out[k] += int((c or {}).get(k) or 0)
    return out


def _execute(runner: Runner, project: str, sql: str, max_rows: int) -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        reply = runner.call("query", {"project": project, "query": sql})
        parsed = parse_query_result(reply)
        parsed["cost"] = query_cost(sql, tool_text(reply) or json.dumps(reply.get("structuredContent") or ""))
    except PendingReply:
        return {"ok": False, "pending": True, "error": "reply not saved yet", "columns": [], "rows": [],
                "row_count": 0, "truncated": False, "seconds": None}
    except Exception as e:  # network or MCP errors: record and keep going
        parsed = {"ok": False, "columns": [], "rows": [], "error": f"{type(e).__name__}: {e}"}
    rows = parsed["rows"]
    return {"ok": parsed["ok"], "error": parsed["error"], "columns": parsed["columns"],
            "rows": rows[:max_rows], "row_count": len(rows), "truncated": len(rows) > max_rows,
            "seconds": round(time.monotonic() - t0, 3), "cost": parsed.get("cost") or query_cost(sql, "")}


def _semantics_text(runner: Runner, project: str, model: str) -> str | None:
    try:
        reply = runner.call("get_semantics", {"project": project, "model": model})
    except PendingReply:
        return None
    except Exception:  # network or MCP errors: the questions still run
        return None
    if reply.get("isError"):
        return None
    return tool_text(reply)


def _norm_text(t: str) -> str:
    return re.sub(r"\s+", " ", str(t or "").replace("\u2019", "'")).strip().casefold()


_SENTENCE_SPLIT = re.compile(r"(?<=[.;!?])\s+(?=[A-Z0-9'\"(])")   # not inside "e.g., x" or "% ... loans"
_CAVEAT_MARKERS = {"every", "all", "only", "never", "not", "no", "none", "excludes", "excluding", "excluded",
                   "without", "each", "blank", "ignore", "ignores", "ignoring", "drop", "drops", "unweighted",
                   "instead", "do", "don't", "use", "included", "includes", "including"}
_COMMON_WORDS = {"the", "a", "an", "of", "and", "or", "for", "in", "on", "to", "by", "with", "is", "are", "it", "its",
                 "this", "that", "as", "at", "be", "from", "data", "value", "values", "column", "record", "records",
                 "when", "which", "these", "those", "their", "there", "into", "than", "then", "also", "may", "can"}


def _sentence_tokens(sentence: str, objects: Iterable[str] = ()) -> dict[str, set[str]]:
    """The parts of a description sentence a rewrite must keep for its meaning to survive: function calls,
    numbers, quoted literals, capitalised values or names (not the first word), names of other model objects, and
    caveat markers (every, only, not, excludes...)."""
    low = _norm_text(sentence)
    first = (re.match(r"\s*([A-Za-z]+)", sentence) or [None, ""])[1]
    caps = {w.casefold() for w in re.findall(r"\b[A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+)*", sentence)
            if w != first and len(w) > 2}
    return {"functions": {f.casefold() for f in re.findall(r"\b([A-Za-z_]+)\s*\(\s*\)", sentence)},
            "numbers": set(re.findall(r"\d+(?:[.,]\d+)*%?", sentence)),
            "quoted": {q.casefold() for q in re.findall(r"'([^']{2,})'|\"([^\"]{2,})\"", sentence) for q in q if q},
            "capitals": caps,
            # names of two or more words: one-word names (loans, date) are ordinary words too
            "objects": {o for o in (x.casefold() for x in objects) if " " in o.strip() and re.search(rf"\b{re.escape(o)}\b", low)},
            "markers": {w for w in re.findall(r"[a-z']+", low) if w in _CAVEAT_MARKERS},
            "words": {w for w in re.findall(r"[a-z0-9]{3,}", low) if w not in _COMMON_WORDS and w not in _CAVEAT_MARKERS}}


def _missing_sentences(want: str, got: str, objects: Iterable[str] = ()) -> list[dict[str, Any]]:
    """Sentences of a description that the generated text possibly lost (item 93). Each is compared with the one
    generated sentence closest to it, not with the whole text (common words are always somewhere in it): its
    function calls (AVG()), numbers, quoted values, capitalised values and names of other model objects must
    appear there, and when it states a caveat (every, only, not, excludes...) one of those markers too; else at
    least half its other words. Doubtful ones are reported, with what is missing."""
    generated = [_norm_text(x) for x in _SENTENCE_SPLIT.split(str(got or "")) if x.strip()] or [""]
    out = []
    for sent in _SENTENCE_SPLIT.split(str(want or "").strip()):
        if not sent.strip():
            continue
        t = _sentence_tokens(sent, objects)
        best = max(generated, key=lambda g: len(t["words"] & set(re.findall(r"[a-z0-9]{3,}", g))))
        best_words = set(re.findall(r"[a-z0-9]{3,}", best))
        missing = sorted(f"{f}()" for f in t["functions"] if not re.search(rf"\b{re.escape(f)}\s*\(", best))
        missing += sorted(n for n in t["numbers"] if n not in best)
        missing += sorted(x for x in t["quoted"] | t["capitals"] | t["objects"]
                          if not re.search(rf"\b{re.escape(x)}\b", best))
        if t["markers"] and not t["markers"] & set(re.findall(r"[a-z']+", best)):
            missing.append("caveat: " + "/".join(sorted(t["markers"])))
        if t["words"] and len(t["words"] & best_words) < 0.5 * len(t["words"]):
            missing.append("most words")
        if missing:   # "likely": a distinctive part or the caveat is gone; "possible": only its wording is
            out.append({"sentence": sent.strip(), "missing": missing,
                        "lost": "possible" if missing == ["most words"] else "likely"})
    return out


def description_readback(items: list[dict], show_rows: list[dict] | None, semantics: dict | None) -> list[dict]:
    """What analysts see of each description a change wrote (item 92). SHOW COLUMNS: "verbatim" when every
    column of the object shows it, "form_text" when a form shows its own text instead (an attribute's forms can
    carry one), "missing" when no column shows it. get_semantics: "verbatim", or "paraphrased" with the
    sentences whose words it lost (seen 2026-12-01: 0 of 20 descriptions verbatim; caveats dropped, two reversed).
    items: [{object_type, name, description}] (rename_describe items: the new name when there is one)."""
    comments = []
    for r in show_rows or []:
        raw = r.get("Comment") or r.get("comment") or ""
        try:
            c = json.loads(raw) if str(raw).strip().startswith("{") else {"description": raw}
        except ValueError:
            c = {"description": raw}
        comments.append({"column": str(r.get("Column") or r.get("column") or ""), **c})
    sem = {}
    for sec in ("attributes", "metrics"):
        for e in (semantics or {}).get(sec) or []:
            sem.setdefault(_base_name(e["name"]), e.get("description") or "")
            sem.setdefault(e["name"].casefold(), e.get("description") or "")
    out = []
    for it in items:
        if it.get("description") is None:
            continue
        name = str(it.get("new_name") or it.get("current_name") or it.get("name") or "")
        want = _norm_text(it["description"])
        if it.get("object_type") == "attribute":
            cols = [c for c in comments if str(c.get("attributeName") or "").casefold() == name.casefold()
                    or _base_name(c["column"]) == name.casefold()]
        else:
            cols = [c for c in comments if c["column"].casefold() == name.casefold()]
        shown = {c["column"]: c.get("description") or "" for c in cols}
        # a metric's comment is its description, a newline, its formula: contained, not equal
        other = {k: v for k, v in shown.items() if want not in _norm_text(v)}
        verdict = "missing" if not shown else "verbatim" if not other else "form_text"
        sd = sem.get(name.casefold(), sem.get(_base_name(name)))
        entry = {"object_type": it.get("object_type"), "name": name, "show_columns": verdict}
        if other:
            entry["shown_instead"] = {k: v[:160] for k, v in list(other.items())[:4]}
        if sd is None:
            entry["get_semantics"] = "not_listed"
        elif want and want in _norm_text(sd):
            entry["get_semantics"] = "verbatim"
        else:
            entry["get_semantics"] = "paraphrased"
            entry["lost_in_get_semantics"] = _missing_sentences(
                it["description"], sd, [n for n in sem if n not in (name.casefold(), _base_name(name))])
        carriers = [carrier_readback(c, name, verdict, sem) for c in item_carriers(it)]
        if carriers:
            entry["carriers"] = carriers
        lost = {_norm_text(x["sentence"]) for x in entry.get("lost_in_get_semantics") or [] if x["lost"] == "likely"}
        bare = [x for x in uncovered_caveats(it) if _norm_text(x) in lost]
        if bare:   # a caveat the rewrite dropped, and nothing else says it
            entry["needs_carrier"] = bare
        out.append(entry)
    return out


def carrier_readback(carrier: dict, name: str, show_columns: str, sem: dict[str, str]) -> dict[str, Any]:
    """Does the carrier of a caveat reach get_semantics readers? Names do, word for word: the object's own name or
    the metric's must be listed. show_columns_only is as good as the description's own read-back."""
    kind = carrier.get("kind")
    if kind == "show_columns_only":
        return {"kind": kind, "status": "show_columns_only" if show_columns == "verbatim" else "missing"}
    want = str(carrier.get("metric") or "") if kind == "metric" else name
    return {"kind": kind, "name": want, "status": "reached" if want.casefold() in sem or _base_name(want) in sem
            else "missing"}


def check_descriptions(runner: Runner, project: str, model: str, items: list[dict]) -> dict[str, Any]:
    """Two calls: SHOW COLUMNS and get_semantics; description_readback() of each item."""
    res = _execute(runner, project, f'SHOW COLUMNS FROM "{model}"', 5000)
    text = _semantics_text(runner, project, model)
    rows = res.get("rows") if res.get("ok") else None
    checked = description_readback(items, rows, parse_semantics(text) if text else None)
    counts: dict[str, dict[str, int]] = {"show_columns": {}, "get_semantics": {}}
    for c in checked:
        for k in counts:
            counts[k][c[k]] = counts[k].get(c[k], 0) + 1
    tally: dict[str, int] = {}
    for c in checked:
        for x in c.get("carriers") or []:
            tally[x["status"]] = tally.get(x["status"], 0) + 1
        if c.get("needs_carrier"):
            tally["needs_carrier"] = tally.get("needs_carrier", 0) + 1
    if tally:
        counts["carriers"] = tally
    pending = bool(res.get("pending")) or text is None
    return {"version": 1, "model": model, "checked": checked, "counts": counts, "pending": pending,
            **({"error": str(res.get("error") or "")[:300]} if not res.get("ok") and not res.get("pending") else {})}


def model_description_cost(runner: Runner, project: str, model: str, text: str | None = None) -> dict[str, int] | None:
    """Size of the get_semantics reply: what every analyst session reads before its first query. It grows with
    each metric and description added, so it is tracked per round next to the answer costs."""
    text = _semantics_text(runner, project, model) if text is None else text
    if text is None:
        return None
    return {"chars": len(text), "est_tokens": -(-len(text) // CHARS_PER_TOKEN)}


def run_bank(runner: Runner, project: str, bank: dict, *, only: str = "", levels: str = "",
             max_rows: int = 1000, log: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    model = bank["model"]
    results = []
    sem_text = _semantics_text(runner, project, model)
    semantics_cost = model_description_cost(runner, project, model, sem_text) if sem_text is not None else None
    shifted = time_shift_metrics(parse_semantics(sem_text)["metrics"]) if sem_text else {}
    questions = _select(bank.get("questions") or [], only, levels)
    for i, q in enumerate(questions):
        log(f"run {i + 1}/{len(questions)}: {q.get('id')}")
        entry: dict[str, Any] = {"id": q.get("id"), "level": q.get("level")}
        best = q.get("best_answer") or {}
        sql_warnings = [f"{where}: {w}" for where, text in (("sql", q.get("sql") or ""),
                                                            ("best answer", best.get("sql") or ""))
                        for w in form_group_by_lint(text) + time_shift_sql_lint(text, shifted)]
        if sql_warnings:   # the model's current time-shift metrics, read live; form columns late in GROUP BY
            entry["sql_warnings"] = sql_warnings
        if (best.get("sql") or "").strip():   # also for questions the governed path can't answer
            best_sql = svm.inject_model(best["sql"], model)
            entry["best_run"] = {"sql": best_sql, **_execute(runner, project, best_sql, max_rows)}
        if not (q.get("sql") or "").strip():
            entry.update({"ok": False, "error": "no sql (expected_path not_answerable?)", "skipped": True})
            results.append(entry)
            continue
        entry["sql"] = svm.inject_model(q["sql"], model)
        entry.update(_execute(runner, project, entry["sql"], max_rows))
        exp = q.get("expected") or {}
        if exp.get("source") == "same_model_sql" and (exp.get("sql") or "").strip():
            ref_sql = svm.inject_model(exp["sql"], model)
            ref = _execute(runner, project, ref_sql, max_rows)
            entry["expected_run"] = {"sql": ref_sql, **ref}
        results.append(entry)
    ok = sum(1 for r in results if r.get("ok"))
    return {"version": 1, "project": project, "model": model, "generated": time.strftime("%Y-%m-%d %H:%M"),
            "summary": {"questions": len(results), "ok": ok, "errors": len(results) - ok},
            "semantics_cost": semantics_cost, "results": results}


# ── relationships ────────────────────────────────────────────────────────────────────────────
# A child attribute determines a parent when every child value occurs with exactly one parent value:
# COUNT(DISTINCT child) = COUNT(DISTINCT child || parent). NULL is kept as its own value. Several
# pairs share one query (one COUNT(DISTINCT …) per attribute and per pair).

_STOP = {"of", "the", "a", "an", "at", "to", "in", "on", "for", "and", "or", "by", "id", "code"}
_PARENT_HINT = re.compile(r"\b(group|type|category|class|bucket|segment|region|state|country|year|quarter|"
                          r"description|name|channel|program|flag|tier|level|family|division|brand)\b", re.I)
_CHILD_HINT = re.compile(r"\b(code|id|zip|postal|city|county|date|month|week|day|number|key|sku|item)\b", re.I)
_ENTITY_HINT = re.compile(r"\b(id|identifier|number|key|account|customer|patient|member|policy|order|item|"
                          r"product|store|device|entity)\b", re.I)
_SKIP_TYPES = ("double", "real", "float")
# Name hints only order the candidates (which pairs to test first, which attribute to try as the entity); the data
# decides. Keep them to words any industry uses: domain words from one test model bias every other model.
# Hierarchy families: a child and parent from the same family are worth testing first.
_FAMILIES = {
    "geography": (re.compile(r"\b(postal|zip|metro\w*|city|county|store|branch|site|address)\b", re.I),
                  re.compile(r"\b(state|region|country|territory|district|province|market|area|zone)\b", re.I)),
    "calendar": (re.compile(r"\b(date|day|week|month|period|timestamp)\b", re.I),
                 re.compile(r"\b(year|quarter|month|season|fiscal|half)\b", re.I)),
    "organization": (re.compile(r"\b(account|contract|customer|patient|member|policy|order|item|sku|product|employee|"
                                r"device|seller|provider|vendor|supplier)\b", re.I),
                     re.compile(r"\b(portfolio|group|segment|category|family|brand|division|department|"
                                r"plan|program|network|tier|class)\b", re.I)),
}


def _key_expr(attribute: str) -> str:
    return f"COALESCE(CAST({quote_ident(attribute)} AS VARCHAR), '<null>')"


def _words(name: str) -> str:
    """Name with underscores and punctuation as spaces, so word patterns match 'state__id'."""
    return re.sub(r"[_\W]+", " ", name).strip()


def _tokens(name: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", name.lower()) if t and t not in _STOP}


def _form_base(name: str) -> str:
    return name.split("__", 1)[0] if "__" in name else name


def _distinct(attr: dict) -> float | None:
    return (attr.get("profile") or {}).get("distinct_values")


def guess_entity(scope: dict) -> str:
    """The attribute most likely to be the entity key: the most distinct values, preferring names
    or descriptions that look like an identifier. With several facts, scope's `entity` (one that reaches
    them all, never a fact's row id)."""
    if (scope.get("entity") or {}).get("attribute"):
        return str(scope["entity"]["attribute"])
    attrs = [a for a in scope.get("attributes") or [] if _distinct(a)]
    if not attrs:
        return ""
    def rank(a):
        hint = bool(_ENTITY_HINT.search(_words(a["name"]))) or "identifier" in (a.get("description") or "").lower()
        return (hint and a.get("type", "").lower() not in _SKIP_TYPES, _distinct(a) or 0)
    return max(attrs, key=rank)["name"]


def share_a_fact(scope: dict, a: str, b: str) -> bool:
    """With several facts, do two attributes reach a common one? A pair that doesn't is a cross join, not a
    dependency (seen 2026-11-23). True when the scope doesn't say."""
    ra, rb = reached_facts(scope, a), reached_facts(scope, b)
    if ra is None or rb is None:
        return True
    return bool({f["table"] for f in ra} & {f["table"] for f in rb})


def entity_pairs(scope: dict, entity: str) -> list[dict[str, Any]]:
    attrs = [a["name"] for a in scope.get("attributes") or [] if (_distinct(a) or 0) >= 2]
    return [{"child": entity, "parent": n, "kind": "entity"} for n in attrs
            if n != entity and share_a_fact(scope, entity, n)] if entity in attrs else []


def _dates_apart(scope: dict, a: str, b: str) -> bool:
    """Are the two the time attributes of different dates that no table holds together (an order's quarter, a
    certificate's)? Calendar words score such a pair high, but nothing relates the two dates."""
    da, db = _TIME_FORM.match(a), _TIME_FORM.match(b)
    ta, tb = held_on(scope, a), held_on(scope, b)
    return bool(da and db and da.group(1).casefold() != db.group(1).casefold() and ta and tb and not set(ta) & set(tb))


def candidate_pairs(scope: dict, *, entity: str = "", levels: dict[str, str] | None = None, max_pairs: int = 120,
                    max_parent_values: int = 1000) -> list[dict[str, Any]]:
    """child → parent candidates, ranked by name affinity. With `levels` (attribute → "entity" or
    "varying", from the entity tests), only attributes on the same side are paired: a dependency
    between a per-entity attribute and a per-period one is almost always coincidence."""
    attrs = {a["name"]: a for a in scope.get("attributes") or [] if (_distinct(a) or 0) >= 2}
    names = [n for n in attrs if n != entity and attrs[n].get("type", "").lower() not in _SKIP_TYPES]
    scored = []
    for child in names:
        for parent in names:
            if child == parent or _form_base(child) == _form_base(parent):
                continue
            if levels and levels.get(child) and levels.get(parent) and levels[child] != levels[parent]:
                continue
            if not share_a_fact(scope, child, parent) or _dates_apart(scope, child, parent):
                continue
            dc, dp = _distinct(attrs[child]) or 0, _distinct(attrs[parent]) or 0
            if dp > dc or dp > max_parent_values or (dp == dc and child > parent):
                continue
            overlap = len(_tokens(child) & _tokens(parent)) / max(len(_tokens(child) | _tokens(parent)), 1)
            if dp < 3 and not overlap:
                continue   # two-value flags as parents are coincidence unless the names relate
            cw, pw = _words(child), _words(parent)
            family = sum(2.0 for c_re, p_re in _FAMILIES.values() if c_re.search(cw) and p_re.search(pw))
            time_child = bool(_FAMILIES["calendar"][0].search(cw))
            time_parent = bool(_FAMILIES["calendar"][1].search(pw) or _FAMILIES["calendar"][0].search(pw))
            score = 3.0 * overlap + family + (0.5 if _PARENT_HINT.search(pw) else 0.0) + \
                (0.25 if _CHILD_HINT.search(cw) else 0.0) - (1.5 if time_child and not time_parent else 0.0)
            scored.append((score, child, parent))
    scored.sort(key=lambda t: (-t[0], t[1], t[2]))
    return [{"child": c, "parent": p, "kind": "pair"} for _, c, p in scored[:max(max_pairs, 0)]]


def relationship_pairs(scope: dict, *, entity: str = "", levels: dict[str, str] | None = None,
                       max_pairs: int = 120, max_parent_values: int = 1000) -> list[dict[str, Any]]:
    """Entity tests (the entity key against every attribute), then ranked child → parent candidates."""
    entity = entity or guess_entity(scope)
    return entity_pairs(scope, entity) + candidate_pairs(scope, entity=entity, levels=levels, max_pairs=max_pairs,
                                                         max_parent_values=max_parent_values)


def pair_fact(scope: dict, child: str, parent: str) -> dict[str, Any] | None:
    """The table whose rows a pair is tested on, with several facts: one that holds both (no join: a join to a table
    with fewer keys drops the other rows, and both counts with them), else one that both reach; then where the child
    has the most values (its counted ones, else the table's rows). None with one fact, or when the scope doesn't say."""
    if reached_facts(scope, child) is None or reached_facts(scope, parent) is None:
        return None
    tables = [t for t in [*(scope.get("facts") or []), *(scope.get("dimension_tables") or [])]
              if t.get("anchor") and not t.get("anchor_reads_several_tables")
              and reach_of(scope, child, t["table"]) == reach_of(scope, parent, t["table"]) == "reaches"]
    both = set(held_on(scope, child) or ()) & set(held_on(scope, parent) or ())
    return max(tables, key=lambda t: (t["table"].casefold() in both, values_on(scope, child, t["table"]) or 0,
                                      t.get("rows") or 0), default=None)


def relationship_queries(model: str, pairs: list[dict], *, where: str = "", batch: int = 10,
                         scope: dict | None = None) -> list[dict[str, Any]]:
    """Distinct children, parents and pairs, several pairs per query. With several facts (`scope`) each query reads
    one fact's rows: attributes of different facts in one attribute-only query change each other's counts (seen
    2026-12-08: 134,250 events read 109,954 and 7,697 beside other columns), and made pairs look dependent. An
    attribute on another table brings that table's join into the whole query, so only pairs that need the same
    tables share one (live 2026-12-22: 134,250 events beside columns of the fact's own table and of a table with
    every key, 7,697 beside a column of a table with 6% of the keys)."""
    clause = f" WHERE {where}" if where else ""
    by_fact: dict[tuple[str, tuple[str, ...]], tuple[dict | None, list[dict]]] = {}
    for pr in pairs:
        fact = pair_fact(scope, pr["child"], pr["parent"]) if scope else None
        table = str((fact or {}).get("table") or "")
        joined = {"/".join(ts) for n in (pr["child"], pr["parent"]) for ts in [held_on(scope, n) or []]
                  if ts and table.casefold() not in ts} if scope and fact else set()
        by_fact.setdefault((table, tuple(sorted(joined))), (fact, []))[1].append(pr)
    queries = []
    for fact, chunk in [(f, ps[i:i + max(batch, 1)]) for f, ps in by_fact.values() for i in range(0, len(ps), max(batch, 1))]:
        def count(expr: str, _fact: dict | None = fact) -> str:
            return distinct_on_rows(_fact["anchor"], expr) if _fact else f"COUNT(DISTINCT {expr})"
        attrs: list[str] = []
        for pr in chunk:
            for n in (pr["child"], pr["parent"]):
                if n not in attrs:
                    attrs.append(n)
        cols = [f"{count(_key_expr(n))} AS a{i}" for i, n in enumerate(attrs)]
        both = [f"{_key_expr(pr['child'])} || '|' || {_key_expr(pr['parent'])}" for pr in chunk]
        cols += [f"{count(x)} AS p{j}" for j, x in enumerate(both)]
        sql = f"SELECT {', '.join(cols)} FROM {quote_model(model)}{clause}"  # nosec B608  # identifiers are quoted; the connector is read-only
        queries.append({"sql": sql, "attributes": attrs, "pairs": chunk, "fact": fact["table"] if fact else None})
    return queries


def classify_pair(child_values: float, parent_values: float, pair_values: float, kind: str) -> dict[str, Any]:
    exceptions = int(pair_values - child_values)
    holds = exceptions == 0
    near = not holds and child_values >= 50 and exceptions <= 0.01 * child_values
    if kind == "entity":
        verdict = "entity_level" if holds else ("entity_level_with_exceptions" if near else "varies_within_entity")
    elif holds:
        verdict = "one_to_one" if child_values == parent_values else "many_to_one"
    else:
        verdict = "many_to_one_with_exceptions" if near else "no_dependency"
    return {"verdict": verdict, "child_values": child_values, "parent_values": parent_values,
            "pairs": pair_values, "exceptions": max(exceptions, 0),
            "evidence": "strong" if child_values >= 100 else ("moderate" if child_values >= 30 else "weak")}


def _reduce(edges: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Drop a→c when a→b and b→c are also present (keep direct parents only)."""
    s = set(edges)
    return [(a, c) for a, c in edges if not any((a, b) in s and (b, c) in s for b in {x for _, x in edges} if b not in (a, c))]


def review_relationships(runner: Runner, project: str, scope: dict, *, entity: str = "", where: str = "",
                         max_pairs: int = 120, batch: int = 10, declared: list[dict] | None = None,
                         log: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    model = scope["model"]
    entity = entity or guess_entity(scope)
    tests: list[dict[str, Any]] = []
    pending = 0

    def run(pairs: list[dict], size: int = batch) -> None:
        nonlocal pending
        queries = relationship_queries(model, pairs, where=where, batch=size, scope=scope)
        again: list[dict] = []
        for i, q in enumerate(queries):
            log(f"relationships {i + 1}/{len(queries)}")
            try:
                parsed = parse_query_result(runner.call("query", {"project": project, "query": q["sql"]}))
            except PendingReply:
                pending += 1
                continue
            if not parsed["ok"] or not parsed["rows"]:
                tests.extend({**pr, "verdict": "error", "error": parsed["error"] or "no rows"} for pr in q["pairs"])
                continue
            row = parsed["rows"][0]
            counts = {n: svm.number(row.get(f"a{k}")) for k, n in enumerate(q["attributes"])}
            for j, pr in enumerate(q["pairs"]):
                pv = svm.number(row.get(f"p{j}"))
                # fewer children than the fact is known to hold: a column of this query joined a table that lacks some
                known = values_on(scope, pr["child"], q["fact"]) if q["fact"] and not where else None
                short = known is not None and (counts.get(pr["child"]) or 0) < 0.99 * known
                if short and len(q["pairs"]) > 1:
                    again.append(pr)
                    continue
                if counts.get(pr["child"]) is None or pv is None:
                    tests.append({**pr, "verdict": "error", "error": "missing counts in reply"})
                    continue
                tests.append({**pr, **classify_pair(counts[pr["child"]], counts[pr["parent"]] or 0, pv, pr["kind"]),
                              **({"fact": q["fact"]} if q["fact"] else {}),
                              **({"matched_only": f"{counts[pr['child']]:,.0f} of {known:,.0f} values: the parent's table "
                                                  f"lacks the rest"} if short else {})})
        if again:
            run(again, 1)

    # Phase 1: the entity key against every attribute; phase 2: same-level candidate pairs.
    run(entity_pairs(scope, entity))
    pairs_tested = len(tests)
    if not pending:
        levels = {t["parent"]: ("entity" if t["verdict"].startswith("entity_level") else "varying")
                  for t in tests if t["kind"] == "entity" and t["verdict"] != "error"}
        candidates = candidate_pairs(scope, entity=entity, levels=levels, max_pairs=max_pairs)
        run(candidates)
        pairs_tested += len(candidates)

    entity_level = [t["parent"] for t in tests if t["kind"] == "entity" and t["verdict"].startswith("entity_level")]
    varying = [t["parent"] for t in tests if t["kind"] == "entity" and t["verdict"] == "varies_within_entity"]
    one_to_one = [{"a": t["child"], "b": t["parent"], "evidence": t.get("evidence")} for t in tests
                  if t["kind"] == "pair" and t["verdict"] == "one_to_one"]
    m2o = [(t["child"], t["parent"]) for t in tests if t["kind"] == "pair" and t["verdict"] == "many_to_one"]
    evidence = {(t["child"], t["parent"]): t.get("evidence") for t in tests   # a failed query has none
                if t["kind"] == "pair" and t.get("verdict") != "error"}
    direct = [{"child": c, "parent": p, "evidence": evidence[(c, p)]} for c, p in _reduce(m2o)]
    out: dict[str, Any] = {"version": 1, "model": model, "entity": entity, "generated": time.strftime("%Y-%m-%d"),
                           "tested_pairs": pairs_tested, "pending_queries": pending, "tests": tests,
                           "failed_queries": sorted({t.get("error") or "" for t in tests if t.get("verdict") == "error"}),
                           "suggestions": {"parent_child": direct, "same_entity_one_to_one": one_to_one,
                                           "entity_level_attributes": entity_level,
                                           "attributes_varying_within_entity": varying},
                           "notes": ["A dependency in the data is evidence, not proof: recommend a relationship "
                                     "only when it also makes business sense (domain notes). Evidence: 'weak' "
                                     "below 30 child values (often coincidence in small samples), 'moderate' "
                                     "30-99, 'strong' from 100.",
                                     "One-to-one pairs are usually forms of one attribute (code + description) or "
                                     "a redundant attribute."]}
    if declared is not None:
        found = {(t["child"].lower(), t["parent"].lower()): t["verdict"] for t in tests}
        checks = []
        for d in declared:
            key = (str(d.get("child", "")).lower(), str(d.get("parent", "")).lower())
            checks.append({"child": d.get("child"), "parent": d.get("parent"),
                           "data": found.get(key, "not_tested")})
        declared_keys = {(str(d.get("child", "")).lower(), str(d.get("parent", "")).lower()) for d in declared}
        out["declared"] = {"checks": checks,
                           "contradicted": [c for c in checks if c["data"] in ("no_dependency", "varies_within_entity")],
                           "contradicted_note": "a declared parent with several values per child: the child's other "
                                                "facts repeat when grouped by it (the groups overlap). Often meant, so "
                                                "that a filter on it keeps the children with any such row: then say "
                                                "so in its description. Remove it only if nobody filters that way",
                           "supported_but_undeclared": [d for d in direct
                                                        if (d["child"].lower(), d["parent"].lower()) not in declared_keys]}
    return out


# ── references and join paths ────────────────────────────────────────────────────────────────
# Tables and attributes change in many ways (a form added, a table replaced, an object renamed), so instead of
# predicting each edit, every round tests the outcome: are the names saved SQL uses still there, and does every
# attribute still join each fact table? With no join path, Mosaic cross-joins: the attribute's every value
# gets the fact table's full total, and a metric filtering on it filters nothing.

_FORM_NAME = re.compile(r"^(?P<base>.+?)(?:__(?P<f1>[^_][^()]*)| \((?P<f2>[^()]+)\))$")
_SQL_LITERAL = re.compile(r"('(?:[^']|'')*')")


def _object_ids(export: dict | None) -> dict[str, str]:
    """Object id -> name (lower case) for the export's attributes and metrics: a rename keeps the id."""
    model = _export_model(export)
    out: dict[str, str] = {}
    for key in ("attributes", "factMetrics", "metrics"):
        for o in model.get(key) or []:
            info = o.get("information") or {}
            oid = info.get("objectId") or o.get("id") or info.get("id")
            if oid and info.get("name"):
                out[str(oid)] = str(info["name"]).lower()
    return out


def objects_by_name(findings_doc: dict, export: dict, statuses: tuple[str, ...]) -> tuple[list[str], list[str]]:
    """Object ids belong to one copy of a model; names travel. For each planned action (or item in it) that carries an
    `object_id`: kept when the export has it; else taken from the export by its `object_name` when exactly one object
    of its kind has that name. Edits the findings in place; returns (problems, warnings)."""
    model = _export_model(export) or {}
    ids: dict[str, str] = {}
    named: dict[tuple[str, str], list[str]] = {}
    for key, kind in (("tables", "table"), ("attributes", "attribute"), ("factMetrics", "metric"), ("metrics", "metric")):
        for o in model.get(key) or []:
            info = o.get("information") or {}
            oid, name = info.get("objectId") or o.get("id") or info.get("id"), info.get("name")
            if oid and name:
                ids[str(oid)] = str(name)
                for k in (kind, ""):
                    named.setdefault((k, str(name).casefold()), []).append(str(oid))
    problems, warnings = [], []

    def fix(fid: str, args: dict) -> None:
        oid = str(args.get("object_id") or "")
        if oid and oid not in ids:
            name = str(args.get("object_name") or args.get("current_name") or "")
            word = str(args.get("kind") or args.get("object_type") or "").lower()
            kind = next((k for k in ("attribute", "metric", "table") if k in word), "")
            hits = named.get((kind, name.casefold()), []) if name else []
            if len(hits) == 1:
                args["object_id"] = hits[0]
                warnings.append(f"{fid}: '{name}' has another object id in this copy of the model: taken from the export")
            else:
                problems.append(f"{fid}: object id {oid[:8]}… isn't in the export, and "
                                + (f"{len(hits)} objects are named '{name}'" if name else "the action has no object_name to find it by"))
    for f in findings_doc.get("findings") or []:
        if f.get("status") not in statuses:
            continue
        for a in f.get("actions") or []:
            args = a.get("args") or {}
            fix(str(f.get("id")), args)
            for it in args.get("items") or [] if isinstance(args.get("items"), list) else []:
                if isinstance(it, dict):
                    fix(str(f.get("id")), it)
    return problems, warnings


def _is_interval(name: str, base: str) -> bool:
    rest = name[len(base):]
    return any(rest.startswith(f" ({i})") for i in TIME_INTERVALS)


def approved_renames(findings_doc: dict | None) -> dict[str, tuple[str, str]]:
    """{old name (casefolded): (new name, finding id)} from the rename_describe and merge_attributes actions of findings
    decided to apply (approved, modified, or already applied), so `references` knows a rename without two exports
    (seen 2026-11-18), and that an attribute went into another one."""
    out: dict[str, tuple[str, str]] = {}
    for f in (findings_doc or {}).get("findings") or []:
        if f.get("status") not in ("approved", "modified", "verified", "applied") and not f.get("applied_phases"):
            continue
        for a in f.get("actions") or []:
            args = a.get("args") or {}
            if a.get("kind") == "merge_attributes" and args.get("remove") and args.get("into"):
                out[str(args["remove"]).strip().casefold()] = (str(args["into"]).strip(), f"{f.get('id')}, merged")
            if a.get("kind") != "rename_describe":
                continue
            for it in args.get("items") or []:
                old, new = str(it.get("current_name") or "").strip(), str(it.get("new_name") or "").strip()
                if old and new and old.casefold() != new.casefold():
                    out[old.casefold()] = (new, str(f.get("id")))
    return out


def reference_changes(old_scope: dict, new_scope: dict, *, export: dict | None = None,
                      old_export: dict | None = None,
                      renames: dict[str, tuple[str, str]] | None = None) -> list[dict[str, Any]]:
    """Connector names (attributes, metrics) the old round had and this one doesn't, each with the name that
    replaced it when there is exactly one: the same object id renamed (both exports), the attribute's key
    form when a form was added (`attr` -> `attr__id`), or the plain name when forms were dropped."""
    renamed: dict[str, str] = {}
    if export and old_export:
        old_ids, new_ids = _object_ids(old_export), _object_ids(export)
        renamed = {old_ids[i]: new_ids[i] for i in old_ids if i in new_ids and old_ids[i] != new_ids[i]}
    key_forms: dict[str, str] = {}
    if export:
        for base, a in export_forms(new_scope, export).items():
            key = next((f for f in a["forms"] if f["key"] and f["visible"]), None)
            if key:
                key_forms[base.casefold()] = str(key["query_as"])
    out = []
    for kind in ("attributes", "metrics"):
        old = {o["name"].casefold(): o["name"] for o in old_scope.get(kind) or []}
        new = {o["name"].casefold(): o["name"] for o in new_scope.get(kind) or []}
        for k, name in old.items():
            if k in new:
                continue
            cands: list[str] = []
            how = ""
            if renamed.get(k) in new:
                cands, how = [new[renamed[k]]], "the same object, renamed (export ids)"
            elif renames and renames.get(k) and renames[k][0].casefold() in new:
                by = renames[k][1]
                cands, how = [new[renames[k][0].casefold()]], (
                    f"the attribute it was merged into ({by.split(',')[0]}, findings.json)" if by.endswith(", merged")
                    else f"an approved rename ({by}, findings.json)")
            elif kind == "attributes":
                if key_forms.get(k, "").casefold() in new:
                    cands, how = [new[key_forms[k].casefold()]], "the attribute's key form (export)"
                else:
                    forms = [n for kk, n in new.items() if (kk.startswith(k + "__") or kk.startswith(k + " ("))
                             and not _is_interval(kk, k)]
                    ids = [n for n in forms if re.search(r"(__id| \(id\))$", n.casefold())]
                    cands, how = (ids, "the attribute's id form") if len(ids) == 1 else (forms, "a form of the attribute")
                if not cands:
                    m = _FORM_NAME.match(name)
                    base = (m.group("base") if m else "").casefold()
                    if base and base in new and not _is_interval(k, base):
                        cands, how = [new[base]], "the attribute's plain name (its other forms were dropped)"
            out.append({"name": name, "kind": kind[:-1], "replacement": cands[0] if len(cands) == 1 else None,
                        "candidates": cands, "how": how or "no match",
                        # two names are one now (a merge): SQL that used both asks something else
                        **({"joined": True} if len(cands) == 1 and cands[0].casefold() in old else {})})
    return out


_AS_BEFORE = re.compile(r"\bAS\s*$", re.I)


def replace_identifier(sql: str, old: str, new: str, *, aliases: bool = False) -> tuple[str, int, int]:
    """Rewrite the quoted identifier "old" as "new" outside string literals. Returns (sql, quoted rewrites,
    unquoted mentions left alone: a bare word may be a keyword or another name, so a person checks it).
    A name right after AS is an output alias the query chose, not a reference to the model: never rewritten
    or counted. When the query names an output alias `old`, its bare mentions are taken as uses of the alias.
    With `aliases` (the question's key or measures name `old`, so its result columns must follow) aliases and
    their uses are rewritten too."""
    parts = _SQL_LITERAL.split(sql)
    quoted = re.compile('"' + re.escape(old) + '"', re.I)
    bare = re.compile(r'(?<![\w".])' + re.escape(old) + r'(?![\w"(])', re.I) \
        if re.fullmatch(r"[A-Za-z_]\w*", old) else None
    code = "".join(parts[0::2])
    is_alias = bool(re.search(r"\bAS\s+(\"" + re.escape(old) + r"\"|" + re.escape(old) + r"\b)", code, re.I))
    done = left = 0
    for i in range(0, len(parts), 2):
        text, out, pos = parts[i], [], 0
        for m in quoted.finditer(text):
            out.append(text[pos:m.start()])
            if _AS_BEFORE.search(text[:m.start()]) and not aliases:
                out.append(m.group(0))          # an output alias: the query's own name, kept
            else:
                out.append(quote_ident(new))
                done += 1
            pos = m.end()
        out.append(text[pos:])
        parts[i] = "".join(out)
        pieces = re.split(r'("[^"]*")', parts[i])     # a word inside another quoted name is not a mention
        if bare and is_alias and aliases:
            for k in range(0, len(pieces), 2):
                pieces[k], n = bare.subn(lambda m: quote_ident(new), pieces[k])
                done += n
            parts[i] = "".join(pieces)
        if aliases:                             # "a" AS "a" once the alias follows the name
            same = re.escape(quote_ident(new))
            parts[i] = re.sub(same + r"\s+AS\s+" + same, lambda m: quote_ident(new), parts[i], flags=re.I)
        elif bare and not is_alias:
            left += sum(1 for x in pieces[0::2] for m in bare.finditer(x) if not _AS_BEFORE.search(x[:m.start()]))
    return "".join(parts), done, left


def edit_question(q: dict, fields: dict[str, Any], *, reason_kind: str, reason: str, round_no: int | None = None) -> list[str]:
    """Set question fields (its text, key, level...), keeping the earlier values in `question_history` with the
    round they held until and why they changed. Returns the fields that changed."""
    changed = [k for k, v in fields.items() if q.get(k) != v]
    if changed:
        q.setdefault("question_history", []).append({**{k: q.get(k) for k in changed}, "until_round": round_no,
                                                     "reason_kind": reason_kind, "reason": reason.strip()})
        for k in changed:
            q[k] = fields[k]
    return changed


def _rename_columns(q: dict, old: str, new: str) -> dict[str, Any]:
    """The question's key, measures and metrics, and the rows saved with it, with column `old` named `new`."""
    want = column_canon(old)

    def names(v: Any) -> Any:
        return [new if isinstance(c, str) and column_canon(c) == want else c for c in v]

    def rows(v: Any) -> Any:
        return [{new if column_canon(k) == want else k: x for k, x in row.items()} if isinstance(row, dict) else row for row in v]

    out = {k: names(q[k]) for k in ("key", "measures", "metrics") if isinstance(q.get(k), list)}
    for k in ("expected", "baseline"):
        if isinstance((q.get(k) or {}).get("rows"), list):
            out[k] = {**q[k], "rows": rows(q[k]["rows"])}
    return {k: v for k, v in out.items() if v != q.get(k)}


def _saved_sql(q: dict) -> list[tuple[str, str]]:
    out = [("question", q.get("sql") or "")]
    out.append(("best_answer", (q.get("best_answer") or {}).get("sql") or ""))
    exp = q.get("expected") or {}
    if exp.get("source") == "same_model_sql":
        out.append(("expected", exp.get("sql") or ""))
    return [(w, t) for w, t in out if t.strip()]


def apply_reference_changes(bank: dict, changes: list[dict], *, round_no: int | None = None,
                            apply: bool = False) -> dict[str, Any]:
    """Find saved SQL (question, best answer, expected) naming a name the model no longer has. With apply,
    rewrite it when the name has exactly one replacement (reason kind model_change, history kept); the rest
    is unresolved: no replacement, several candidates, an unquoted mention, or a rewrite the bank's own rules refuse
    (a best answer that would equal the question's SQL). A dry run goes through the same rules on a copy."""
    if not apply:
        return {**apply_reference_changes(copy.deepcopy(bank), changes, round_no=round_no, apply=True), "applied": False}
    gone = [c for c in changes]
    rewritten, unresolved = [], []
    for q in bank.get("questions") or []:
        texts = dict(_saved_sql(q))
        new_texts = dict(texts)
        notes: dict[str, list[str]] = {}
        refused = False                   # the question's own SQL could not be rewritten
        columns: list[dict] = []          # names gone that the question's key or measures use as a result column
        for c in gone:
            in_key = bool(c["replacement"]) and column_canon(c["name"]) in {
                column_canon(x) for k in ("key", "measures") for x in q.get(k) or [] if isinstance(x, str)}
            if in_key or (c["replacement"] and any(column_canon(str(x)) == column_canon(c["name"]) for x in q.get("metrics") or [])):
                columns.append(c)
            if in_key and (q.get("expected") or {}).get("source") == "reference_file":
                unresolved.append({"question": q.get("id"), "where": "expected file", "name": c["name"],
                                   "candidates": c["candidates"],
                                   "why": f"rename its column to '{c['replacement']}': the question's key follows the model"})
            for where, text in list(new_texts.items()):
                probe_sql, n_quoted, n_bare = replace_identifier(text, c["name"], c["replacement"] or c["name"],
                                                                 aliases=in_key)
                if not n_quoted and not n_bare:
                    continue
                if c.get("joined") and n_quoted and re.search('"' + re.escape(c["replacement"]) + '"', text, re.I):
                    unresolved.append({"question": q.get("id"), "where": where, "name": c["name"],
                                       "candidates": c["candidates"],
                                       "why": f"it also uses '{c['replacement']}', and the two are one attribute now: "
                                              f"check what it asks"})
                if c["replacement"] and n_quoted:
                    new_texts[where] = probe_sql
                    notes.setdefault(where, []).append(f'"{c["name"]}" -> "{c["replacement"]}" ({c["how"]})')
                if not c["replacement"] or n_bare:
                    unresolved.append({"question": q.get("id"), "where": where, "name": c["name"],
                                       "candidates": c["candidates"],
                                       "why": "unquoted mention: check it by hand" if c["replacement"] and n_bare
                                       else ("several candidates" if c["candidates"] else "no replacement found")})
        for where, text in new_texts.items():
            if text == texts.get(where):
                continue
            entry = {"question": q.get("id"), "where": where, "changes": notes.get(where, []), "sql": text}
            if apply:
                reason = "the model renamed: " + "; ".join(notes.get(where, []))
                if where == "question":
                    res = set_question_sql(bank, q["id"], sql=text, reason_kind="model_change", reason=reason,
                                           round_no=round_no)
                elif where == "best_answer":
                    res = set_best_answer(bank, q["id"], sql=text, reason_kind="model_change", reason=reason,
                                          round_no=round_no)
                else:
                    exp = q["expected"]
                    exp.setdefault("sql_history", []).append({"sql": exp.get("sql"), "until_round": round_no,
                                                              "reason_kind": "model_change", "reason": reason})
                    exp["sql"] = text
                    res = {"ok": True}
                if not res.get("ok"):
                    refused = refused or where == "question"
                    names = [c["name"] for c in gone if any(x.startswith(f'"{c["name"]}" -> ') for x in notes.get(where, []))]
                    unresolved[:] = [u for u in unresolved if not (u["question"] == q.get("id") and u["where"] == where
                                                                   and u["name"] in names)]
                    unresolved.append({"question": q.get("id"), "where": where, "name": ", ".join(names), "candidates": [],
                                       "refused": True,
                                       "why": "; ".join(res.get("problems") or []) + ": write it again for the new names"})
                    continue
            rewritten.append(entry)
        for c in columns:
            fields = _rename_columns(q, c["name"], c["replacement"])
            if fields and not refused:          # its SQL still returns the old column otherwise
                if apply:
                    edit_question(q, fields, reason_kind="model_change", round_no=round_no,
                                  reason=f'the model renamed: "{c["name"]}" -> "{c["replacement"]}" ({c["how"]})')
                rewritten.append({"question": q.get("id"), "where": ", ".join(fields),
                                  "changes": [f'"{c["name"]}" -> "{c["replacement"]}" ({c["how"]})']})
    carried = [{"question": r["question"], "changes": r["changes"]} for r in rewritten if r["where"] == "question"]
    return {"rewritten": rewritten, "unresolved": unresolved, "applied": apply,
            # questions whose own SQL now reads the renamed object: they can't test that rename (verify-changes)
            "carried": carried}


_YYYYMM = r"(?:19|20)\d{2}(?:0[1-9]|1[0-2])"


def date_filter_changes(old_scope: dict, new_scope: dict) -> list[dict[str, Any]]:
    """Attributes whose filters in saved SQL must change form: one that became a date (an integer yyyyMM
    compared with 202201 now errors, "date = integer"), and a date that gained a month time attribute (filters
    move to "<date> (month)__id", which keeps the yyyyMM number and groups correctly)."""
    old = {a["name"].casefold(): a for a in old_scope.get("attributes") or []}
    new = {a["name"].casefold(): a for a in new_scope.get("attributes") or []}
    out = []
    for k, a in new.items():
        if not str(a.get("type") or "").lower().startswith("date"):
            continue
        month = f"{a['name']} (month)__id"
        has_month = month.casefold() in new
        was = old.get(k)
        if was and not str(was.get("type") or "").lower().startswith("date"):
            out.append({"attribute": a["name"], "change": "became_date", "month_id": month if has_month else None})
        elif was and has_month and month.casefold() not in old:
            out.append({"attribute": a["name"], "change": "gained_month", "month_id": month})
    return out


def _case_spans(sql: str) -> list[tuple[int, int]]:
    spans, stack = [], []
    for m in re.finditer(r"\b(CASE|END)\b", sql, re.I):
        if m.group(1).upper() == "CASE":
            stack.append(m.start())
        elif stack:
            spans.append((stack.pop(), m.end()))
    return spans


def _in_mixed_case(sql: str, pos: int, spans: list[tuple[int, int]], own: set[str]) -> bool:
    """Inside a CASE that also reads another attribute: there Mosaic refuses the month time attribute
    ("Derived Attribute defined on multiple attributes including ... Smart attribute"), the date works."""
    return any(s <= pos < e and {x.casefold() for x in re.findall(r'"([^"]+)"', sql[s:e])} - own
               for s, e in spans)


def rewrite_date_filters(sql: str, change: dict) -> tuple[str, int]:
    """Rewrite comparisons of one attribute with yyyyMM numbers (or, once its month attribute exists, with
    first-of-month dates): `"a" = 202201`, `<`, `>=`, `BETWEEN 202101 AND 202112`, `IN (202111, 202112)`.
    Inside a CASE that also reads another attribute the test stays on the date (`DATE 'yyyy-MM-01'`)."""
    name, month = change["attribute"], change.get("month_id")
    col = '"' + re.escape(name) + '"'
    own = {name.casefold()} | ({month.casefold()} if month else set())
    n = 0

    def date_lit(v: str) -> str:
        return f"DATE '{v[:4]}-{v[4:6]}-01'"

    def form(text: str, pos: int, spans: list[tuple[int, int]]) -> tuple[str, Callable[[str], str]]:
        if month and not _in_mixed_case(text, pos, spans, own):
            return quote_ident(month), lambda v: v
        return quote_ident(name), date_lit

    out = sql
    if change["change"] != "gained_month":
        def sub(pattern: str, build: Callable[[re.Match, str, Callable[[str], str]], str]) -> int:
            nonlocal out
            spans, literals = _case_spans(out), [m.span() for m in _SQL_LITERAL.finditer(out)]
            changed = [0]

            def one(m: re.Match) -> str:
                if any(s <= m.start() < e for s, e in literals):
                    return m.group(0)
                target, lit = form(out, m.start(), spans)
                text = build(m, target, lit)
                changed[0] += text != m.group(0)
                return text
            out = re.sub(pattern, one, out, flags=re.I)
            return changed[0]
        n += sub(col + r"(\s*(?:=|<>|!=|<=|>=|<|>)\s*)(" + _YYYYMM + r")\b",
                 lambda m, t, lit: t + m.group(1) + lit(m.group(2)))
        n += sub(col + r"(\s+BETWEEN\s+)(" + _YYYYMM + r")(\s+AND\s+)(" + _YYYYMM + r")\b",
                 lambda m, t, lit: t + m.group(1) + lit(m.group(2)) + m.group(3) + lit(m.group(4)))
        n += sub(col + r"(\s+IN\s*\()([^)]*)\)",
                 lambda m, t, lit: t + m.group(1) + re.sub(_YYYYMM, lambda x: lit(x.group(0)), m.group(2)) + ")"
                 if re.search(_YYYYMM, m.group(2)) else m.group(0))
    else:
        # "a" op DATE 'yyyy-MM-01' -> "a (month)__id" op yyyyMM, except inside a CASE that reads another attribute
        spans, done = _case_spans(out), [0]

        def to_month(m: re.Match) -> str:
            if _in_mixed_case(out, m.start(), spans, own):
                return m.group(0)
            done[0] += 1
            return quote_ident(month) + m.group(1) + m.group(2) + m.group(3)
        out = re.sub(col + r"(\s*(?:=|<>|!=|<=|>=|<|>)\s*)DATE\s*'(\d{4})-(\d{2})-01'", to_month, out,
                     flags=re.I)
        n += done[0]
    return out, n


def apply_date_filter_changes(bank: dict, changes: list[dict], *, round_no: int | None = None,
                              apply: bool = False) -> list[dict[str, Any]]:
    """Saved SQL (question, best answer, expected) rewritten for date_filter_changes: reason kind type_change
    for question SQL, model_change for best answers (the model changed the column's type)."""
    done = []
    for q in bank.get("questions") or []:
        for where, text in _saved_sql(q):
            new, n = text, 0
            for c in changes:
                new, k = rewrite_date_filters(new, c)
                n += k
            if not n:
                continue
            done.append({"question": q.get("id"), "where": where, "rewrites": n, "sql": new})
            if not apply:
                continue
            reason = "date filter rewritten: " + ", ".join(f"{c['attribute']} {c['change'].replace('_', ' ')}"
                                                           for c in changes)
            if where == "question":
                set_question_sql(bank, q["id"], sql=new, reason_kind="type_change", reason=reason, round_no=round_no)
            elif where == "best_answer":
                set_best_answer(bank, q["id"], sql=new, reason_kind="model_change", reason=reason, round_no=round_no)
            else:
                exp = q["expected"]
                exp.setdefault("sql_history", []).append({"sql": exp.get("sql"), "until_round": round_no,
                                                          "reason_kind": "type_change", "reason": reason})
                exp["sql"] = new
    return done


def integrity_finding(fid: str, title: str, category: str, observed: str, recommendation: str, *,
                      round_no: int | None, questions: list[str] | None = None, impact: str = "high",
                      source: str = "", actions: list[dict] | None = None,
                      checks: list[dict] | None = None) -> dict[str, Any]:
    """A finding a person must answer: proposed and flagged needs_answer. Its actions, when the engine can
    work one out, are a proposal: approving the finding plans them, declining drops them. Its checks name
    the command whose next run shows it fixed (verify-changes marks it verified from that run)."""
    return {"id": fid, "title": title, "category": category, "impact": impact, "effort": "small",
            "evidence": {"questions": list(questions or []), "observed": observed},
            "recommendation": recommendation, "actions": list(actions or []), "risks": [], "depends_on": [],
            "tests": list(questions or []), "checks": list(checks or []), "status": "proposed",
            "needs_answer": True, "introduced_in_round": round_no, "source": source}


def reference_findings(changes: list[dict], usage: dict, round_no: int | None) -> list[dict[str, Any]]:
    by_name: dict[str, list[dict]] = {}
    for u in usage["unresolved"]:
        by_name.setdefault(u["name"], []).append(u)
    out = []
    for name, items in by_name.items():
        qs = sorted({str(u["question"]) for u in items})
        cands = next((u["candidates"] for u in items if u["candidates"]), [])
        refused = all(u.get("refused") for u in items)       # the new name is known; the rewritten SQL isn't accepted
        out.append(integrity_finding(
            f"N-{_slug(name)}", f"Saved SQL names '{name}', which the model no longer has", "attribute",
            f"{len(qs)} question(s) ({', '.join(qs[:10])}) name '{name}' in {sorted({u['where'] for u in items})}: "
            + "; ".join(sorted({u['why'] for u in items})) + (f". Candidates: {cands}" if cands else ""),
            "The new name is known, but the rewritten SQL is refused for the reason above. Write a new best answer for "
            "each question, independent of its own SQL (best-answer, reason kind model_change), or decline." if refused else
            "Say which name replaces it (the SQL is then rewritten with reason kind model_change), or decline to "
            "rewrite the questions as not answerable. A best answer whose value moves after a rewrite needs your "
            "confirmation.", round_no=round_no, questions=qs, source="references"))
    return out


# ── several fact tables ──────────────────────────────────────────────────────────────────────
# A model can hold several fact tables (sales, claims, tickets), and a table that describes an entity can carry a
# metric too (a store's floor area, a product group's margin target). Each real fact gets its own anchor, period and reach:
# an attribute that reaches one fact can't reach another, and then grouping that fact by it gives every group the
# full total (a cross join), repeats rows (a many-to-many path through a third table) or fails with "too many
# intermediate rows" (seen 2026-11-23). So checks are made against a fact the attribute reaches. Reach comes from
# the model export when there is one (offline, no queries); without it, from one-row queries, one fact at a time:
# a query reading several facts fails as a whole when one of them can't reach the grouped attribute.

_CALENDAR_NAME = re.compile(r"\b(year|quarter|month|week|day|date|period|snapshot|as of|fiscal)\b", re.I)


def _base_name(name: str) -> str:
    """The attribute a connector name belongs to, casefolded: 'region__code' and 'region (code)' are 'region'."""
    m = _FORM_NAME.match(name)
    return (m.group("base") if m else name).casefold()


def distinct_on_rows(anchor: str, expr: str) -> str:
    """The distinct values of `expr` on the rows of one table: those where `anchor`, a fact metric of that table,
    is filled. A bare COUNT(DISTINCT key) counts the key in one table Mosaic picks, whatever its lookup table is,
    so a key held by several tables reads low with no error, and other columns in the same query change the pick
    (verified live 2026-12-17 on two tenants: 972 of 1,495 and 6,840 of 110,289; this shape read every table
    right, several columns and pairs per query)."""
    return f"COUNT(DISTINCT CASE WHEN {quote_ident(anchor)} IS NOT NULL THEN {expr} END)"


def values_on(scope: dict, name: str, table: str) -> float | None:
    """An attribute's distinct values on one metric table's own rows (scope.json `table_counts`), or None."""
    counts = scope.get("table_counts") or {}
    per = next((v for t, v in counts.items() if t.casefold() == table.casefold()), None) or {}
    return _num(per.get(name))


def table_count_plan(scope: dict, export: dict | None, tables: dict[str, dict],
                     reach: dict[str, dict] | None = None) -> dict[str, dict[str, Any]]:
    """What to count on each metric table's rows: the attributes several tables hold (their bare count is one
    table's) and, with the export, the declared parent -> child pairs both on that table whose child other tables
    hold too (a 'parent' with several values per child repeats the other tables' rows). Without an export the
    tables an attribute sits on aren't known: attributes with 30 values or more that reach two tables."""
    names = {t["attribute"]: t["name"] for t in _testable_attributes(scope, export)}
    out: dict[str, dict[str, Any]] = {}
    model = _export_model(export)
    if model:
        graph = _export_table_graph(model)
        smart = _smart_attributes(model)
        shared = {a for a, ts in graph["attr_tables"].items() if len(ts) > 1 and a in names and a not in smart}
        rels = [(r["child"], r["parent"]) for r in _export_relationships(model, export)
                if "many_to_many" not in str(r.get("type") or "").lower()]
        for t in tables:
            on = graph["on_table"].get(t, set())
            out[t] = {"attributes": [names[a] for a in sorted(shared & on)],
                      "pairs": [(names[c], names[p]) for c, p in rels
                                if c in shared and {c, p} <= on and p in names and p not in smart]}
    else:
        distinct = {a["name"]: _distinct(a) or 0 for a in scope.get("attributes") or []}
        for t, e in tables.items():
            picks = []
            for base, name in sorted(names.items()):
                on_t = [x for x, v in ((reach or {}).get(base) or {}).items() if v.get("verdict") == "reaches"]
                if len(on_t) > 1 and e["table"] in on_t and distinct.get(name, 0) >= 30:
                    picks.append(name)
            out[t] = {"attributes": picks, "pairs": []}
    return {t: p for t, p in out.items() if p["attributes"]}


def count_on_tables(ask: Callable[[str], dict | None], scope: dict, plan: dict[str, dict], tables: dict[str, dict],
                    where: str = "", batch: int = 8) -> dict[str, Any]:
    """{"counts": {table: {attribute: n}}, "contradicted": [{child, parent, table, values, pairs}], "errors",
    "pending"}. One query per table and batch, keys first: a child with one row per value there has one parent
    value by construction, so only the pairs of the others are asked. A table whose anchor reads several tables
    can't be told apart and is left out."""
    M, clause = quote_model(scope["model"]), f" WHERE {where}" if where else ""
    counts: dict[str, dict[str, float]] = {}
    contradicted: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    pending = 0

    def read(e: dict, cols: list[tuple[Any, str]]) -> dict[Any, float]:
        nonlocal pending
        got: dict[Any, float] = {}
        for i in range(0, len(cols), max(batch, 1)):
            part = cols[i:i + max(batch, 1)]
            res = ask("SELECT " + ", ".join(f"{distinct_on_rows(e['anchor'], x)} AS d{j}"  # nosec B608  # identifiers are quoted; the connector is read-only
                                            for j, (_, x) in enumerate(part)) + f" FROM {M}{clause}")
            if res is None:
                pending += 1
                continue
            if not res.get("ok") or not res.get("rows"):
                errors.append({"table": e["table"], "error": str(res.get("error") or "no rows")[:200]})
                continue
            for j, (key, _) in enumerate(part):
                n = _num(res["rows"][0].get(f"d{j}"))
                if n is not None:
                    got[key] = n
        return got

    for t, p in plan.items():
        e = tables[t]
        if not e.get("anchor") or e.get("anchor_reads_several_tables"):
            continue
        got = read(e, [(n, quote_ident(n)) for n in p["attributes"]])
        if not got:
            continue
        counts[e["table"]] = got
        repeats = [(c, q) for c, q in p["pairs"] if c in got and e["rows"] and got[c] < 0.99 * e["rows"]]
        pairs = read(e, [((c, q), f"{_key_expr(c)} || '|' || {_key_expr(q)}") for c, q in repeats])
        for (c, q), n in pairs.items():
            if n > got[c] * 1.01:   # as classify_pair: up to 1% are exceptions
                contradicted.append({"child": c, "parent": q, "table": e["table"], "values": got[c], "pairs": n})
    return {"counts": counts, "contradicted": contradicted, "errors": errors, "pending": pending}


def correct_distinct_counts(scope: dict, counts: dict[str, dict[str, float]], export: dict | None = None) -> list[dict[str, Any]]:
    """Raise each shared attribute's `distinct_values` to the most any one table holds (the bare count stays as
    `distinct_alone`), and list those whose bare count reads low: analysts' COUNT(DISTINCT ...) does too."""
    out = []
    for a in scope.get("attributes") or []:
        per = {t: n for t, v in counts.items() for x, n in v.items() if x == a["name"]}
        prof = a.get("profile") or {}
        alone = _num(prof.get("distinct_alone", prof.get("distinct_values")))
        if not per or alone is None:
            continue
        table = max(per, key=lambda t: per[t])
        if per[table] > alone + 0.5:
            prof.update(distinct_alone=alone, distinct_values=per[table])
            shown = {str((x.get("information") or {}).get("name") or "").casefold(): str(x["information"]["name"])
                     for x in (_export_model(export) or {}).get("attributes") or []}.get(_base_name(a["name"]))
            out.append({"attribute": a["name"], "alone": alone, "most": per[table], "table": table, "by_table": per,
                        **({"display": shown} if shown else {})})
    return out


def metric_tables(scope: dict) -> dict[str, dict[str, Any]]:
    """Tables the raw fact metrics read, largest first: their metrics, their rows (the fullest metric's non-blank
    rows, from scope's anchor counts) and their anchor (the model's anchor when it reads the table, else the
    fullest metric, first in model order)."""
    counts = (scope.get("anchor") or {}).get("counts") or {}
    model_anchor = (scope.get("anchor") or {}).get("metric")
    raw = set(raw_fact_metrics(scope.get("metrics") or []))
    out: dict[str, dict[str, Any]] = {}
    for m in scope.get("metrics") or []:
        t = _metric_table(m) if m["name"] in raw else ""
        if not t:
            continue
        e = out.setdefault(t.casefold(), {"table": t, "metrics": [], "rows": None, "anchor": None})
        e["metrics"].append(m["name"])
        if len(m.get("reads_tables") or []) > 1:   # its count depends on the query: never the table's rows
            e.setdefault("several_tables", []).append(m["name"])
            continue
        c = _num(counts.get(m["name"]))
        if c is not None and (e["rows"] is None or c > e["rows"]):
            e["rows"], e["anchor"] = c, m["name"]
    for e in out.values():
        if model_anchor in e["metrics"] and model_anchor not in (e.get("several_tables") or []):
            e["anchor"] = model_anchor
        if not e["anchor"]:   # only metrics that read several tables: no reliable row count
            e["anchor"] = e["metrics"][0]
            e["anchor_reads_several_tables"] = True
    return dict(sorted(out.items(), key=lambda kv: -(kv[1]["rows"] or 0)))


def _smart_attributes(model: dict) -> dict[str, str]:
    """A date attribute's time attributes (Studio's day, week, month, quarter, year), by lowercase name: the
    export keeps them under the date's `smartAttributes`, with no table of their own. Each maps to its date."""
    out: dict[str, str] = {}
    for a in model.get("attributes") or []:
        base = str((a.get("information") or {}).get("name") or "").lower()
        for s in a.get("smartAttributes") or []:
            name = str((s.get("information") or {}).get("name") or "").lower()
            if base and name:
                out[name] = base
    return out


def _export_table_graph(model: dict) -> dict[str, Any]:
    """Per attribute (lowercase name): the tables its forms read and its lookup table; per table, the attributes
    mapped on it. Table names casefolded. An attribute without a lookup in the export takes its one table that
    no fact metric reads, if it has exactly one."""
    metric_tabs = {t.casefold() for t in _export_fact_tables(model)}
    attr_tables = {a: {t.casefold() for t in tabs} for a, tabs in _attribute_tables(model).items()}
    lookup: dict[str, str] = {}
    for a in model.get("attributes") or []:
        name = str((a.get("information") or {}).get("name") or "").lower()
        lt = (a.get("attributeLookupTable") or {}).get("name")
        if name and lt:
            lookup[name] = str(lt).casefold()
    for smart, base in _smart_attributes(model).items():   # a date's time attributes live where the date does
        if base in attr_tables and smart not in attr_tables:
            attr_tables[smart] = set(attr_tables[base])
            if base in lookup:
                lookup[smart] = lookup[base]
    for name, tabs in attr_tables.items():
        if name not in lookup:
            others = sorted(t for t in tabs if t not in metric_tabs)
            if len(others) == 1:
                lookup[name] = others[0]
    on_table: dict[str, set[str]] = {}
    for name, tabs in attr_tables.items():
        for t in tabs:
            on_table.setdefault(t, set()).add(name)
    parents: dict[str, set[str]] = {}
    for r in _export_relationships(model, {"model": model}):
        kind = str(r.get("type") or "one_to_many").lower()
        if "many_to_many" in kind:   # a child has several parents: grouping by the parent repeats rows
            continue
        parents.setdefault(r["child"], set()).add(r["parent"])
        if "one_to_one" in kind:
            parents.setdefault(r["parent"], set()).add(r["child"])
    return {"attr_tables": attr_tables, "lookup": lookup, "on_table": on_table, "parents": parents}


def reached_attributes(table: str, graph: dict[str, Any], metric_tables: set[str] | None = None,
                       many: set[tuple[str, str]] | None = None) -> set[str]:
    """Attributes a fact table reaches: those mapped on the tables it reaches through lookups, then each one's
    parents, grandparents... in the model's relationships (one-to-many or one-to-one; never many-to-many). A
    child of a reached attribute is not reached: grouping by it repeats or splits the fact's rows."""
    seen = {a for t in _reached_tables(table, graph, metric_tables, many) for a in graph["on_table"].get(t, ())}
    todo = list(seen)
    while todo:
        for p in graph["parents"].get(todo.pop(), ()):
            if p not in seen:
                seen.add(p)
                todo.append(p)
    return seen


def _reached_tables(table: str, graph: dict[str, Any], metric_tables: set[str] | None = None,
                    many: set[tuple[str, str]] | None = None) -> set[str]:
    """Tables a fact table reaches the way Mosaic joins: from a table to the lookup table of each attribute
    mapped on it (many rows to one), then on from that lookup (a snowflake). Also, from a table some metric
    reads, to a table with no metric that shares one of its own attributes (an attribute whose lookup is that
    table: a period mapping table keyed on the fact's own period). Never from a lookup back to the other tables
    its key is mapped on: that is how a fact reaches another fact's rows, many to many. `many`: (attribute,
    table) pairs counted to have several rows per value there (a department looked up on the employees' table):
    no path either, as the department's facts would repeat per employee."""
    metric_tables = metric_tables or set()
    seen, todo = {table}, [table]
    while todo:
        t = todo.pop()
        for a in sorted(graph["on_table"].get(t, ())):
            lt = graph["lookup"].get(a)
            nxt = {lt} if lt and (a, lt) not in (many or set()) else set()
            if lt == t and t in metric_tables:
                nxt |= {x for x in graph["attr_tables"].get(a, set()) if x not in metric_tables}
            for x in sorted(nxt - seen):
                seen.add(x)
                todo.append(x)
    return seen


def _rows(e: dict) -> float:
    return float(e.get("rows") or 0)


def _own_dates(table: str, graph: dict[str, Any], scope: dict, metric_tabs: set[str]) -> set[str]:
    """The attributes that can be a table's own period: its own dates and calendar attributes, what a calendar
    table keyed on one of them holds, and their parents and time attributes. A date reached through another key
    (an entity's start date, from that entity's table) is that entity's, not the table's period."""
    dated = {_base_name(a["name"]) for a in scope.get("attributes") or []
             if (a.get("type") or "").lower() in ("date", "timestamp") or looks_like_stored_date(a)
             or _CALENDAR_NAME.search(_words(a["name"]))}
    seen = graph["on_table"].get(table, set()) & dated
    for a in sorted(seen):
        for t in graph["attr_tables"].get(a, set()) - metric_tabs:
            seen = seen | (graph["on_table"].get(t, set()) & dated)
    todo = list(seen)
    while todo:
        for p in graph["parents"].get(todo.pop(), ()):
            if p in dated and p not in seen:
                seen = seen | {p}
                todo.append(p)
    return seen


def _one_row_per_key(t: str, f: str, e: dict, graph: dict[str, Any], reached: set[str],
                     counts: dict[str, float]) -> tuple[bool, str | None]:
    """(may table t be fact f's lookup, its key): an attribute looked up on t that f's side holds too must have one
    row per value on t. Without counts the lookup setting is trusted; a lookup set to a table with many rows per
    value (a category looked up on the entity's table) doesn't make that table a dimension of f."""
    links = sorted(a for a, lt in graph["lookup"].items() if lt == t and graph["attr_tables"].get(a, set()) & (reached - {t}))
    known = {a: counts[a] for a in links if a in counts}
    unique = [a for a in known if e["rows"] and known[a] >= 0.999 * e["rows"]]
    if unique:
        return True, unique[0]
    if known and len(known) == len(links) and e["rows"]:
        return False, None
    return True, next((a for a in links if a not in known), None) if links else None


def tables_from_export(scope: dict, export: dict | None, counted: dict | None = None) -> dict[str, Any] | None:
    """Facts and dimension tables, and which attributes reach each, from the export alone. A table some fact
    metric reads is a dimension when a larger metric table reaches it as a lookup (its key is that table's
    attribute): its metrics describe the entity, one row each, and are not anchors. With `counted` (count_on_tables)
    the key must have one row per value there, and a declared parent with several values per child doesn't carry
    the child's other facts up: those read 'many_to_many' (the groups overlap)."""
    model = _export_model(export)
    tables = metric_tables(scope)
    if not model or not tables:
        return None
    graph = _export_table_graph(model)
    metric_tabs = {t.casefold() for t in _export_fact_tables(model)} | set(tables)
    loose = {t: reached_attributes(t, graph, metric_tabs) for t in tables}
    broken = {(_base_name(c["child"]), _base_name(c["parent"])) for c in (counted or {}).get("contradicted") or []}
    graph = {**graph, "parents": {c: {p for p in ps if (c, p) not in broken} for c, ps in graph["parents"].items()}}
    on_rows = {t.casefold(): {_base_name(a): n for a, n in v.items()}
               for t, v in ((counted or {}).get("counts") or {}).items()}
    many = {(a, t) for t, v in on_rows.items() for a, n in v.items() if t in tables and n < 0.99 * _rows(tables[t])}
    reached = {t: _reached_tables(t, graph, metric_tabs, many) for t in tables}
    attrs = {t: reached_attributes(t, graph, metric_tabs, many) for t in tables}
    dims: dict[str, dict[str, Any]] = {}
    for t, e in tables.items():
        by = [f for f in tables if f != t and t in reached[f] and (
            (_rows(tables[f]) > _rows(e)) if e["rows"] is not None and tables[f]["rows"] is not None
            else f not in reached[t] if e["rows"] is None and tables[f]["rows"] is None
            else False)]   # one count unknown (a table whose metrics read several tables): can't say which is larger
        for f in by:
            ok, key = _one_row_per_key(t, f, e, graph, reached[f], on_rows.get(t) or {})
            if ok:
                dims[t] = {"reached_by": tables[f]["table"], "key": key, "evidence": "export"}
                break
    if len(dims) == len(tables):   # every table reaching another one both ways: no dimension can be told apart
        dims = {}
    reach: dict[str, dict[str, dict[str, Any]]] = {}
    for a in graph["attr_tables"]:
        reach[a] = {tables[t]["table"]: {"verdict": "reaches" if a in attrs[t] else
                                         "many_to_many" if a in loose[t] else "not_reached",
                                         "source": "export"} for t in tables}
    own = {t: set(graph["on_table"].get(t, ())) for t in tables}
    held = {a: sorted(ts) for a, ts in sorted(graph["attr_tables"].items()) if ts}
    keys = {t: sorted(a for a, lt in graph["lookup"].items() if lt == t) for t in tables}
    return {"tables": tables, "dimensions": dims, "reach": reach, "source": "export", "own": own, "keys": keys,
            "attribute_tables": held,
            "own_dates": {t: _own_dates(t, graph, scope, metric_tabs) for t in tables}}


def _alone_sql(M: str, N: str, A: str, base: str) -> str:
    """probe's one-row 'alone' check: groups, groups with fact rows, and the fact rows the groups keep. The
    ORDER BY ... LIMIT barrier stops the outer aggregate from being pushed down (it misreads without it)."""
    return (f"SELECT CAST(COUNT(*) AS VARCHAR) AS groups, CAST(SUM(CASE WHEN n > 0 THEN ok ELSE 0 END) AS VARCHAR) "  # nosec B608  # identifiers are quoted; the connector is read-only
            f"AS with_rows, CAST(SUM(n) AS VARCHAR) AS kept FROM (SELECT {_value_and_flag(N)}, COUNT({A}) AS n "
            f"FROM {M}{base} GROUP BY 1, 2 ORDER BY 1 LIMIT {PROBE_GROUP_LIMIT}) t")


def reach_verdict(parsed: dict | None, total: float | None) -> dict[str, Any]:
    """Does grouping a fact's anchor by an attribute keep the fact's rows once each? From the 'alone' check:
    the same rows (fewer when a key is missing from the lookup) is 'reaches'; every value getting all rows is
    'cross_join'; rows repeated otherwise is 'many_to_many'; a query that fails ('too many intermediate rows')
    is 'no_path'."""
    if parsed is None:
        return {"verdict": "pending"}
    if not parsed.get("ok") or not parsed.get("rows"):
        err = str(parsed.get("error") or "no rows")
        return {"verdict": "no_path" if _NO_PATH_ERROR.search(err) or _JOIN_ERROR.search(err) else "error",
                "error": err[:300]}
    row = parsed["rows"][0]
    groups, kept = _num(row.get("groups")) or 0, _num(row.get("kept")) or 0
    filled = _num(row.get("with_rows")) or groups
    if groups >= PROBE_GROUP_LIMIT or total is None:
        return {"verdict": "unknown", "why": "too many groups to check" if total is not None else "no fact total"}
    if total and kept > total + 0.5:
        times = kept / total
        if filled >= 2 and abs(times - round(times)) < 1e-9 and round(times) == round(filled):
            return {"verdict": "cross_join", "kept": kept, "total": total}
        return {"verdict": "many_to_many", "kept": kept, "total": total, "times": round(times, 2)}
    return {"verdict": "reaches", "kept": kept, "total": total}


def _key_candidates(scope: dict, rows: float, table: str) -> list[str]:
    """Attributes whose distinct values equal a table's rows (its possible key), the names closest to the
    table's first (fewest queries), at most three."""
    tokens = _tokens(re.sub(r"[._]+", " ", table))
    picks = {t["name"] for t in _testable_attributes(scope, None)}   # one form per attribute
    names = [a["name"] for a in scope.get("attributes") or [] if _distinct(a) == rows and a["name"] in picks]
    return sorted(names, key=lambda n: (-len(_tokens(n) & tokens), n))[:3]


REACH_QUERY_LIMIT = 60   # more per-fact reach queries than this are asked only on request: the export has the answer


def tables_by_query(ask: Callable[[str], dict | None], scope: dict, *, where: str = "",
                    reach: bool = True, ask_reach: bool = False, log: Callable[[str], None] = lambda s: None) -> dict[str, Any] | None:
    """The fallback with no export. A metric table whose rows equal some attribute's distinct values may be a
    dimension; it is one when a larger metric table, grouped by that attribute, keeps its own rows (real groups,
    not a cross join or a failed query). A fact's own row id also matches the first test, but no larger fact
    reaches it. Then each fact's reach: one 'alone' query per fact and attribute, one fact at a time."""
    tables = metric_tables(scope)
    if not tables:
        return None
    if any(e["rows"] is None for e in tables.values()):   # replay: the anchor counts come first
        return {"tables": tables, "dimensions": {}, "reach": {}, "source": "query", "waiting": "the anchor counts"}
    M = quote_model(scope["model"])
    base = f" WHERE {where}" if where else ""
    attrs = _testable_attributes(scope, None)
    distinct = {a["name"]: _distinct(a) for a in scope.get("attributes") or []}
    reach_out: dict[str, dict[str, dict[str, Any]]] = {}

    def test(att: str, t: str) -> dict[str, Any]:
        e = tables[t]
        if (distinct.get(att) or 0) >= PROBE_GROUP_LIMIT:   # the barrier would cut the groups: smallest two instead
            parsed = ask(join_path_sql(scope["model"], att, e["anchor"], where))
            if parsed is None:
                return {"verdict": "pending"}
            if not parsed.get("ok"):
                return reach_verdict(parsed, e["rows"])
            counts = [_num(r.get("n")) for r in parsed.get("rows") or []]
            cross = len(counts) >= 2 and e["rows"] and all(c is not None and _close(c, e["rows"]) for c in counts)
            return {"verdict": "cross_join" if cross else "reaches", "smallest_groups": counts}
        return reach_verdict(ask(_alone_sql(M, quote_ident(att), quote_ident(e["anchor"]), base)), e["rows"])

    dims: dict[str, dict[str, Any]] = {}
    for t, e in tables.items():
        larger = [f for f in tables if f != t and e["rows"] is not None and _rows(tables[f]) > _rows(e)]
        waiting = False
        for key in _key_candidates(scope, e["rows"], e["table"]) if larger else []:
            for f in larger:
                v = test(key, f)
                reach_out.setdefault(_base_name(key), {})[tables[f]["table"]] = {**v, "source": "query"}
                if v["verdict"] == "reaches":
                    dims[t] = {"reached_by": tables[f]["table"], "key": key, "evidence": "query"}
                    break
                if v["verdict"] == "pending":   # replay: one test per table per pass, as live stops at a hit
                    waiting = True
                    break
            if t in dims or waiting:
                break
    facts = [t for t in tables if t not in dims] or list(tables)
    if any(v.get("verdict") == "pending" for r in reach_out.values() for v in r.values()):
        return {"tables": tables, "dimensions": dims, "reach": {}, "source": "query",
                "waiting": "the fact / dimension tests"}   # replay: which tables are facts comes first
    left = sum(1 for t in facts for a in attrs if not reach_out.get(_base_name(a["name"]), {}).get(tables[t]["table"]))
    if reach and len(facts) > 1 and left > REACH_QUERY_LIMIT and not ask_reach:
        return {"tables": tables, "dimensions": dims, "reach": {}, "source": "query", "not_asked": left}
    if reach and len(facts) > 1:
        log(f"reach: {len(facts)} fact tables x {len(attrs)} attributes, one query each")
        for t in facts:
            for att in attrs:
                known = reach_out.get(_base_name(att["name"]), {}).get(tables[t]["table"])
                if not known:
                    reach_out.setdefault(_base_name(att["name"]), {})[tables[t]["table"]] = {
                        **test(att["name"], t), "source": "query"}
    return {"tables": tables, "dimensions": dims, "reach": reach_out if len(facts) > 1 else {}, "source": "query"}


def reach_of(scope: dict, name: str, table: str) -> str | None:
    """'reaches', another verdict, or None (not known) for an attribute and a metric table, from scope.json."""
    reach = scope.get("reach") or {}
    base = name.casefold() if name.casefold() in reach else _base_name(name)      # 'cycle (months)' can be the whole name
    if base not in reach:   # a time attribute ('<date> (month)') reaches what its date reaches (older scope files,
        m = _TIME_FORM.match(base)   # and reach tested by query, which leaves time attributes out)
        base = m.group(1).casefold() if m else base
    r = reach.get(base) or {}
    hit = next((v for t, v in r.items() if t.casefold() == table.casefold()), None)
    return str(hit.get("verdict")) if hit else None


def reached_facts(scope: dict, name: str) -> list[dict[str, Any]] | None:
    """The fact tables an attribute reaches, largest first; None when the scope doesn't say (one fact, or an
    older scope.json)."""
    facts = scope.get("facts") or []
    if len(facts) < 2 or not scope.get("reach"):
        return None
    out = [f for f in facts if reach_of(scope, name, f["table"]) == "reaches"]
    if all(reach_of(scope, name, f["table"]) is None for f in facts):
        return None
    return out


def _dates_reaching(scope: dict, table: str) -> list[str]:
    dates = dated_attributes(scope)
    return [a["name"] for a in scope.get("attributes") or [] if a["name"] in dates
            and reach_of(scope, a["name"], table) == "reaches" and (_distinct(a) or 0) >= 2]


def _own_attributes(scope: dict, table: str, own: set[str] | None) -> set[str]:
    """Attributes on a fact's own table: from the export when there is one, else those whose name shares a word
    with the table's ('disbursement date' for a disbursements table)."""
    if own is not None:
        return {a["name"] for a in scope.get("attributes") or [] if _base_name(a["name"]) in own}
    words = {w.rstrip("s") for w in _tokens(re.sub(r"[._]+", " ", table))}
    return {a["name"] for a in scope.get("attributes") or []
            if {w.rstrip("s") for w in _tokens(_words(a["name"]))} & words}


def _row_id(scope: dict, fact: dict, own: set[str]) -> str | None:
    """A fact's own row id: as many values as the fact has rows and reaching it; one on the fact's own table
    first (a header fact's id also reaches the facts that join to it), then the fewest facts reached."""
    shared = {n for v in (scope.get("table_counts") or {}).values() for n in v}

    def on_rows(a: dict) -> float | None:   # its values on this fact's rows; a key counted on other tables only isn't here
        n = values_on(scope, a["name"], fact["table"])
        return n if n is not None or a["name"] in shared else _distinct(a)
    hits = [a["name"] for a in scope.get("attributes") or []
            if fact["rows"] and on_rows(a) == fact["rows"] and reach_of(scope, a["name"], fact["table"]) != "not_reached"]
    n_reached = {n: sum(1 for f in scope.get("facts") or [] if reach_of(scope, n, f["table"]) == "reaches") for n in hits}
    return min(hits, key=lambda n: (n not in own, n_reached[n], n)) if hits else None


def multi_fact_entity(scope: dict) -> dict[str, Any] | None:
    """The entity for a model with several facts: among the attributes that reach more than half of them, the one
    that tells the most apart for the facts it reaches (share of facts x log of its values, more when it looks
    like an identifier), then one more tables hold; never a fact's row id unless a lookup table is keyed on it
    or it repeats on two other facts, a date or a number with fractions. Reaching every fact isn't enough: on a model whose plan is stored per
    department, a five-value department beat the customer five of seven facts hold."""
    facts = scope.get("facts") or []
    if len(facts) < 2 or not scope.get("reach"):
        return None
    keyed = {str(d.get("key") or "").casefold() for d in scope.get("dimension_tables") or []}
    counts = scope.get("table_counts") or {}
    held = {n: sum(1 for v in counts.values() if n in v) for v in counts.values() for n in v}
    rows = {f["table"]: f.get("rows") or 0 for f in facts}
    repeats = {n: sum(1 for t, v in counts.items() if n in v and v[n] < 0.99 * rows.get(t, 0)) for n in held}
    row_ids = {f["row_id"] for f in facts if f.get("row_id") and _base_name(f["row_id"]) not in keyed
               and repeats.get(f["row_id"], 0) < 2}
    by_attr = {a["name"]: a for a in scope.get("attributes") or []}
    best = None
    for t in _testable_attributes(scope, None):
        a = by_attr.get(t["name"]) or {}
        typ = (a.get("type") or "").lower()
        if t["name"] in row_ids or (_distinct(a) or 0) < 2 or typ in _SKIP_TYPES or typ in ("date", "timestamp") \
                or looks_like_stored_date(a) or _CALENDAR_NAME.search(_words(t["name"])):
            continue
        n = sum(1 for f in facts if reach_of(scope, t["name"], f["table"]) == "reaches")
        hint = bool(_ENTITY_HINT.search(_words(t["name"]))) or "identifier" in (a.get("description") or "").lower()
        score = n / len(facts) * math.log10(_distinct(a) or 1) * (1.5 if hint else 1)
        rank = (2 * n > len(facts), round(score, 6), held.get(t["name"], 0), _distinct(a) or 0)
        if n and (best is None or rank > best[0]):
            best = (rank, t["name"], n)
    if not best:
        return None
    return {"attribute": best[1], "facts_reached": best[2], "facts": len(facts),
            "note": "reaches every fact table" if best[2] == len(facts) else
                    f"reaches {best[2]} of {len(facts)} fact tables: no attribute reaches them all"}


def entity_facts(scope: dict, dimensions: list[dict], entity: str) -> list[dict]:
    """Dimension tables that are facts as well: keyed on the model's entity, with a metric that adds its rows up (a Sum
    or a Count: headcount on the employees' table, balances on the accounts'). Larger facts join through it, which made
    it look like a dimension only, but it is what the entity's own totals are read from. A table with averages alone,
    or one that describes another entity, stays a dimension."""
    formulas = {m["name"]: str(m.get("formula") or "") for m in scope.get("metrics") or []}
    return [d for d in dimensions if _base_name(str(d.get("key") or "")) == _base_name(entity) and d.get("anchor")
            and any(re.match(r"\s*(sum|count)\s*\(", formulas.get(n, ""), re.I) for n in d.get("metrics") or [])]


def held_on(scope: dict, name: str) -> list[str] | None:
    """The tables an attribute's forms read, casefolded (scope.json `attribute_tables`, from the model export; a time
    attribute's are its date's), or None when the scope doesn't say."""
    tables = scope.get("attribute_tables") or {}
    base = name.casefold() if name.casefold() in tables else _base_name(name)
    if base not in tables:
        m = _TIME_FORM.match(base)
        base = m.group(1).casefold() if m else base
    return tables.get(base)


def home_table(scope: dict, name: str, *, facts_only: bool = False) -> dict[str, Any] | None:
    """The metric table (one of scope's facts or dimension tables) that holds an attribute itself: the one with the
    most of its values, then the one keyed on it, then the largest. None when none does or the scope doesn't say."""
    held = held_on(scope, name)
    if not held:
        return None
    tables = [t for t in [*(scope.get("facts") or []), *([] if facts_only else scope.get("dimension_tables") or [])]
              if str(t.get("table")).casefold() in held and t.get("anchor")]
    return max(tables, key=lambda t: (values_on(scope, name, t["table"]) or 0,
                                      _base_name(str(t.get("row_id") or t.get("key") or "")) == _base_name(name), _rows(t)),
               default=None)


def direct_facts(scope: dict, name: str) -> list[dict[str, Any]]:
    """The facts an attribute belongs to: those that hold it, else those that hold the key its lookup joins on (through
    further lookups when it takes more than one). Any other fact it reaches only through a key the two facts share, and
    has rows for entities this one never lists. [] when the scope doesn't say (no model export)."""
    facts = {str(f.get("table")).casefold(): f for f in scope.get("facts") or []}
    tables = {a: set(ts) for a, ts in (scope.get("attribute_tables") or {}).items()}
    seen: set[str] = set()
    now = set(held_on(scope, name) or [])
    while now and not now & set(facts):
        seen |= now
        now = {t for ts in tables.values() if ts & now for t in ts} - seen
    return [facts[t] for t in sorted(now & set(facts), key=lambda t: (-_rows(facts[t]), t))]


def reuse_fact_structure(scope: dict, previous: dict) -> dict[str, Any] | None:
    """A metric-only round (scope --reuse-profiles) keeps the previous round's facts, dimension tables, reach and
    entity when the same tables carry the raw metrics: no fact or attribute changed. The rows come from this
    round's anchor counts."""
    if not previous.get("facts") or previous.get("reach_waiting"):
        return None
    tables = metric_tables(scope)
    before = {str(f["table"]).casefold() for f in previous["facts"]} | \
             {str(d["table"]).casefold() for d in previous.get("dimension_tables") or []}
    if set(tables) != before:
        return None
    out = {k: copy.deepcopy(previous[k]) for k in ("facts", "dimension_tables", "reach", "entity", "table_counts",
                                                     "undercounted_keys", "several_parents", "attribute_tables") if k in previous}
    for f in out["facts"] + out.get("dimension_tables", []):
        f["rows"] = tables[str(f["table"]).casefold()]["rows"]
    out["fact_source"] = f"{previous.get('fact_source') or 'previous round'} (reused: only derived metrics changed)"
    return out


def fact_structure(runner: Runner | None, project: str, scope: dict, *, export: dict | None = None,
                   where: str = "", reach: bool = True, ask_reach: bool = False,
                   log: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    """scope's `facts` (one entry per real fact: table, anchor, rows, metrics, the dates that reach it, its
    period, its row id), `dimension_tables` (tables that carry a metric but describe an entity), `reach` (per
    attribute and fact: reaches, not_reached, cross_join, many_to_many, no_path) and the multi-fact `entity`.
    With one metric table nothing is asked and reach is left out (every attribute must reach that fact)."""
    tables = metric_tables(scope)
    if len(tables) < 2:
        only = next(iter(tables.values()), None)
        return {"facts": [{"table": only["table"], "anchor": only["anchor"], "rows": only["rows"],
                           "metrics": only["metrics"]}] if only else [],
                "fact_source": "one metric table"}
    pending = 0

    def ask(sql: str) -> dict | None:
        nonlocal pending
        if runner is None:
            return None
        try:
            return parse_query_result(runner.call("query", {"project": project, "query": sql}))
        except PendingReply:
            pending += 1
            return None

    res = tables_from_export(scope, export) if export else None
    if res is None:
        res = tables_by_query(ask, scope, where=where, reach=reach, ask_reach=ask_reach, log=log)
    if res is None:
        return {}
    counted: dict[str, Any] = {}
    if runner is not None and not res.get("waiting") and not pending:
        counted = count_on_tables(ask, scope, table_count_plan(scope, export if res["source"] == "export" else None,
                                                               res["tables"], res["reach"]), res["tables"], where)
        if not counted["pending"]:
            low = correct_distinct_counts(scope, counted["counts"], export)
            scope = {**scope, "table_counts": counted["counts"]}
            if res["source"] == "export":
                res = tables_from_export(scope, export, counted) or res
    out: dict[str, Any] = {"fact_source": res["source"], "reach": res["reach"]}
    if res.get("attribute_tables"):
        out["attribute_tables"] = res["attribute_tables"]
    if res.get("not_asked"):
        out["reach_not_asked"] = res["not_asked"]
    if counted.get("pending"):
        out["reach_waiting"] = "waiting for the counts per table: run scope again once the pending replies are saved"
    elif counted:
        out.update({k: v for k, v in (("table_counts", counted["counts"]), ("undercounted_keys", low),
                                      ("several_parents", counted["contradicted"]),
                                      ("table_count_errors", counted["errors"])) if v})
    if res.get("waiting"):
        out["reach_waiting"] = f"waiting for {res['waiting']}: run scope again once the pending replies are saved"
    dims = res["dimensions"]
    out["dimension_tables"] = [{"table": e["table"], "rows": e["rows"], "metrics": e["metrics"],
                                "anchor": e["anchor"], **dims[t]} for t, e in res["tables"].items() if t in dims]
    view = {**scope, "reach": res["reach"], "dimension_tables": out["dimension_tables"]}

    def period_of(f: dict, own: set[str]) -> str:
        own_dates = (res.get("own_dates") or {}).get(f["table"].casefold())
        among = [d for d in f["dates"] if own_dates is None or _base_name(d) in own_dates
                 or (_TIME_FORM.match(d) and _TIME_FORM.match(d).group(1).casefold() in own_dates)]
        return guess_period(view, among=among, own=own) if among else ""
    for f in out["dimension_tables"]:
        f["dates"] = _dates_reaching(view, f["table"]) if res["reach"] else []
        f["period"] = period_of(f, _own_attributes(view, f["table"], (res.get("own") or {}).get(f["table"].casefold())))
    facts = [{"table": e["table"], "anchor": e["anchor"], "rows": e["rows"], "metrics": e["metrics"],
              **({"anchor_reads_several_tables": True} if e.get("anchor_reads_several_tables") else {})}
             for t, e in res["tables"].items() if t not in dims]
    view["facts"] = facts
    for f in facts:
        own = _own_attributes(view, f["table"], (res.get("own") or {}).get(f["table"].casefold()))
        f["dates"] = _dates_reaching(view, f["table"]) if res["reach"] else []
        f["period"] = period_of(f, own)
        f["row_id"] = _row_id(view, f, own)
        keys = (res.get("keys") or {}).get(f["table"].casefold()) or []
        if not f["row_id"] and keys:   # no row count to match (its metrics read several tables): the attribute
            keyed = [a for a in scope.get("attributes") or [] if _base_name(a["name"]) in keys]   # keyed on the
            best = max(keyed, key=lambda a: (_distinct(a) or 0, "__" not in a["name"])) if keyed else None   # table,
            if best and (not f["rows"] or (values_on(view, best["name"], f["table"]) or _distinct(best) or 0)    # most
                         >= 0.9 * f["rows"]):   # values; a date or a wave looked up on the fact is no row id
                f["row_id"] = best["name"]
    out["facts"] = facts
    view["facts"] = facts
    entity = multi_fact_entity(view)
    if entity:
        out["entity"] = entity
        promoted = entity_facts(scope, out["dimension_tables"], entity["attribute"])
        if promoted:
            out["dimension_tables"] = [d for d in out["dimension_tables"] if d not in promoted]
            facts += [{**{k: v for k, v in d.items() if k not in ("key", "evidence")}, "row_id": entity["attribute"],
                       "entity_table": True} for d in promoted]
            facts.sort(key=lambda f: -_rows(f))
            for k in ("facts", "facts_reached"):
                entity[k] += len(promoted)
            entity["note"] = ("reaches every fact table" if entity["facts_reached"] == entity["facts"] else
                              f"reaches {entity['facts_reached']} of {entity['facts']} fact tables: no attribute reaches them all")
    if res["source"] == "query" and not reach and len(facts) > 1:
        out["reach_note"] = "reach not tested (--no-reach): checks use the model's one anchor"
    if pending:
        out["reach_pending"] = pending
        out.setdefault("reach_waiting", "waiting for the reach queries: run scope again once the pending replies "
                                        "are saved")
    return out


def fact_anchors(scope: dict) -> list[dict[str, Any]]:
    """One anchor per real fact: scope's `facts` when it has them (dimension tables that carry a metric left
    out), else one per table a raw metric reads (older scope files)."""
    if scope.get("facts"):
        return [{"table": f["table"], "anchor": f["anchor"]} for f in scope["facts"] if f.get("anchor")]
    return _anchors_by_fact(scope)


def _anchors_by_fact(scope: dict) -> list[dict[str, Any]]:
    """One anchor per fact table (the fullest raw fact metric reading it): an attribute can join one fact
    table and not another, so join paths are tested against each."""
    metrics = scope.get("metrics") or []
    raw = set(raw_fact_metrics(metrics))
    counts = (scope.get("anchor") or {}).get("counts") or {}
    by: dict[str, list[str]] = {}
    for m in metrics:
        if m["name"] in raw:
            by.setdefault(_metric_table(m), []).append(m["name"])
    out = [{"table": t or None, "anchor": max(names, key=lambda n: counts.get(n, -1))} for t, names in by.items()]
    if not out and (scope.get("anchor") or {}).get("metric"):
        out = [{"table": None, "anchor": scope["anchor"]["metric"]}]
    return out


def _export_fact_tables(model: dict) -> list[str]:
    """Tables the fact metrics read. Exports keep a fact metric's expressions either on it or under `fact`."""
    return sorted({str(t.get("name")) for fm in model.get("factMetrics") or []
                   for e in ((fm.get("fact") or {}).get("expressions") or []) + (fm.get("expressions") or [])
                   for t in e.get("tables") or [] if t.get("name")})


def _ref_name(ref: Any, ids: dict[str, str]) -> str:
    if isinstance(ref, str):
        return ids.get(ref) or ref.lower()
    if not isinstance(ref, dict):
        return ""
    info = ref.get("information") or {}
    oid = str(ref.get("objectId") or ref.get("id") or info.get("objectId") or "")
    return ids.get(oid) or str(ref.get("name") or info.get("name") or "").lower()


def _export_relationships(model: dict, export: dict | None) -> list[dict[str, str]]:
    """Declared parent-child relationships by attribute name: under `hierarchy.relationships` (as exports
    keep them) or on each attribute."""
    ids = _object_ids(export)
    found: list[Any] = []
    hier = model.get("hierarchy") or {}
    found += hier.get("relationships") or [] if isinstance(hier, dict) else []
    for a in model.get("attributes") or []:
        rr = a.get("relationships")
        found += (rr.get("relationships") if isinstance(rr, dict) else rr) or []
    rels = set()
    for r in found:
        if not isinstance(r, dict):
            continue
        p, c = _ref_name(r.get("parent"), ids), _ref_name(r.get("child"), ids)
        if p and c:
            rels.add((p, c, str(r.get("relationshipType") or r.get("type") or ""),
                      str(r.get("relationshipStatus") or r.get("status") or "")))
    return [{"parent": p, "child": c, "type": t, **({"status": st} if st else {})} for p, c, t, st in sorted(rels)]


def _attribute_tables(model: dict) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for a in model.get("attributes") or []:
        name = str((a.get("information") or {}).get("name") or "").lower()
        tabs = {str(t.get("name")) for f in a.get("forms") or [] for e in f.get("expressions") or []
                for t in e.get("tables") or [] if t.get("name")}
        lt = (a.get("attributeLookupTable") or {}).get("name")
        if lt:
            tabs.add(str(lt))
        if name and tabs:
            out[name] = tabs
    return out


def export_join_graph(export: dict | None) -> dict[str, Any]:
    """From the export: tables joined through attributes mapped to columns in both, which tables each
    attribute reaches, the fact tables it can't reach, and the declared relationships by name."""
    model = _export_model(export)
    if not model:
        return {}
    facts = _export_fact_tables(model)
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    attr_tables = _attribute_tables(model)
    for tabs in attr_tables.values():
        first = sorted(tabs)[0]
        for t in tabs:
            parent[find(t)] = find(first)
    for t in facts:
        find(t)
    unreachable = []
    for name, tabs in sorted(attr_tables.items()):
        comps = {find(t) for t in tabs}
        missing = [f for f in facts if find(f) not in comps]
        if facts and missing:
            unreachable.append({"attribute": name, "tables": sorted(tabs), "facts_not_reached": missing,
                                "reaches_no_fact": len(missing) == len(facts)})
    tables = sorted({str((t.get("information") or {}).get("name") or t.get("name")) for t in model.get("tables") or []
                     if (t.get("information") or {}).get("name") or t.get("name")} | {x for v in attr_tables.values() for x in v})
    return {"fact_tables": facts, "tables": tables, "unreachable": unreachable,
            "relationships": _export_relationships(model, export)}


def join_path_sql(model: str, attribute: str, anchor: str, where: str = "") -> str:
    clause = f" WHERE {where}" if where else ""
    a = quote_ident(attribute)
    return (f"SELECT {a} AS v, COUNT({quote_ident(anchor)}) AS n FROM {quote_model(model)}{clause} "  # nosec B608  # identifiers are quoted; the connector is read-only
            f"GROUP BY {a} ORDER BY 2 ASC LIMIT 2")


def _typed_literal(value: Any, typ: str) -> str:
    """A literal of the attribute's type. The connector shows numbers with thousands separators
    ("201,812"), so a numeric value loses them and is written unquoted."""
    t = (typ or "").lower()
    if not t.startswith(("varchar", "char")) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value).strip()):
        return f"DATE '{str(value).strip()}'"   # a date shown as text, whatever an older scope called the type
    if t in _NUMERIC or t.startswith(("decimal", "numeric")):
        raw = str(value).strip()
        if re.fullmatch(r"-?\d{1,3}(,\d{3})+(\.\d+)?|-?\d+(\.\d+)?", raw):
            return raw.replace(",", "")
    text = str(value).replace("'", "''")
    if t.startswith("date"):
        return f"DATE '{text[:10]}'"
    if t.startswith("timestamp"):
        return f"TIMESTAMP '{text}'"
    return _sql_literal(value, typ)


def filter_test_sql(model: str, attribute: str, anchor: str, value: Any, typ: str, where: str = "") -> str:
    cond = f"{quote_ident(attribute)} = {_typed_literal(value, typ)}"
    return (f"SELECT COUNT({quote_ident(anchor)}) AS n FROM {quote_model(model)} "  # nosec B608  # identifiers are quoted; the value is a typed literal; the connector is read-only
            f"WHERE {cond}" + (f" AND ({where})" if where else ""))


_JOIN_ERROR = re.compile(r"\b(join|joins|joined|cross|path|relationship|unrelated|not related|no common)\b", re.I)


def _testable_attributes(scope: dict, export: dict | None) -> list[dict[str, Any]]:
    """One connector name per attribute (time intervals left out): its plain name, else its key form (the
    export's, else `__id` / `(id)`, else its first form). Attributes with one value are tested too: a blank
    is a second group. With the export, each attribute also carries the tables its forms read, so it is
    skipped only against a fact table it is mapped to directly."""
    attrs = scope.get("attributes") or []
    types = {a["name"]: a.get("type") or "" for a in attrs}
    interval = re.compile(r" \((" + "|".join(TIME_INTERVALS) + r")\)")
    names = [a["name"] for a in attrs if not interval.search(a["name"])]
    plain = {n.casefold() for n in names}
    key_forms: dict[str, str] = {}
    if export:
        for base, a in export_forms(scope, export).items():
            key = next((f for f in a["forms"] if f["key"] and f["visible"]), None)
            if key:
                key_forms[base.casefold()] = str(key["query_as"])
    by_base: dict[str, list[str]] = {}
    for n in names:
        m = _FORM_NAME.match(n)
        by_base.setdefault((m.group("base") if m else n).casefold(), []).append(n)
    tables = _attribute_tables(_export_model(export)) if export else {}
    out = []
    for base, members in by_base.items():
        if base in plain:
            pick = next(n for n in members if n.casefold() == base)
        elif key_forms.get(base, "").casefold() in {x.casefold() for x in members}:
            pick = next(n for n in members if n.casefold() == key_forms[base].casefold())
        else:
            ids = [n for n in members if re.search(r"(__id| \(id\))$", n.casefold())]
            pick = ids[0] if ids else sorted(members)[0]
        out.append({"name": pick, "attribute": base, "type": types.get(pick, ""),
                    "tables": sorted(tables[base]) if base in tables else None})
    return out


def _ancestors(parents: dict[str, set[str]], name: str) -> set[str]:
    seen, todo = set(), [name]
    while todo:
        for p in parents.get(todo.pop(), ()):
            if p not in seen:
                seen.add(p)
                todo.append(p)
    return seen


def filter_path_gaps(scope: dict, export: dict | None) -> list[dict[str, Any]]:
    """Attributes whose filter Mosaic will ignore, read from the export with no query. An attribute on a lookup
    table reaches a fact through the table's join column, so grouping by it works; a WHERE on it, when it isn't
    selected (and, seen live, even when it is), is applied only through a parent-child relationship down to an
    attribute the fact has. Without one the filter is dropped and the fact's full total comes back (verified
    live 2026-11-30: 4 of 4 predictions on one model; a year, a month name and a day name with no relationship to
    the dates the fact joins on were ignored, a weekend flag related to the day was applied). Per attribute: the
    facts it reaches through a table but not through a relationship, and a proposed relationship: the attribute
    as parent of the key of its own table that reaches the fact (the coarsest when it sits on several)."""
    model = _export_model(export)
    if not model:
        return []
    graph = _export_table_graph(model)
    smart = _smart_attributes(model)
    dims = {str(d.get("table") or "").casefold() for d in scope.get("dimension_tables") or []}
    facts = [str(f["table"]).casefold() for f in scope.get("facts") or []] or \
        [t for t in metric_tables(scope) if t not in dims]
    metric_tabs = {t.casefold() for t in _export_fact_tables(model)} | set(facts)
    parents: dict[str, set[str]] = {}
    loose: dict[str, set[str]] = {}   # many_to_many ones included
    for r in _export_relationships(model, export):
        loose.setdefault(r["child"], set()).add(r["parent"])
        if "many_to_many" in str(r.get("type") or "").lower():
            continue
        parents.setdefault(r["child"], set()).add(r["parent"])
        if "one_to_one" in str(r.get("type") or "").lower():
            parents.setdefault(r["parent"], set()).add(r["child"])
    tables = graph["attr_tables"]
    on_fact = {f: {a for a, ts in tables.items() if f in ts} for f in facts}
    distinct = {_base_name(a["name"]): _distinct(a) for a in scope.get("attributes") or [] if _distinct(a)}
    display = {str((a.get("information") or {}).get("name") or "").lower(): str((a.get("information") or {}).get("name"))
               for a in model.get("attributes") or []}

    def safe(name: str, fact: str, up: dict[str, set[str]] = parents) -> bool:
        return name in on_fact[fact] or any(name in _ancestors(up, k) for k in on_fact[fact])
    out = []
    for a, ts in sorted(tables.items()):
        if a in smart:
            continue   # Studio's time attributes are built on their date
        missed = []
        for f in facts:
            if f in ts or safe(a, f) or not ts & _reached_tables(f, graph, metric_tabs):
                continue
            missed.append(f)
        if not missed:
            continue
        # the key of one of its own tables that a fact table also maps (the column the table joins on): every row of
        # that table has one value of the attribute, so the attribute is its parent by construction
        keys = [k for k, lt in graph["lookup"].items() if lt in ts and k != a and k not in smart
                and any(k in on_fact[f] for f in facts) and all(safe(k, f) for f in missed)]
        # per table its row key (the most values); across its tables the coarsest of those (a year sitting on a
        # daily and a monthly table: the month)
        row_keys = []
        for lt in sorted({graph["lookup"][k] for k in keys}):
            known = [k for k in keys if graph["lookup"][k] == lt and distinct.get(k)]
            if known:
                row_keys.append(max(known, key=lambda k: (distinct[k], k)))
        child = min(row_keys, key=lambda k: (distinct[k], k)) if row_keys else None
        # a parent can't have more values than its child: each child value has one parent
        too_many = bool(child and distinct.get(a) and distinct[a] > distinct[child])
        loosely = all(safe(a, f, loose) for f in missed)
        out.append({"attribute": display.get(a, a), "facts": [next(x["table"] for x in scope.get("facts") or []
                                                                    if str(x["table"]).casefold() == f) if scope.get("facts")
                                                               else f for f in missed],
                    **({"via_many_to_many": True} if loosely else {}),
                    **({"not_a_parent": f"{display.get(a, a)} has {distinct[a]:,.0f} values, {display.get(child, child)} "
                                        f"{distinct[child]:,.0f}"} if child and too_many else
                       {"proposal": {"parent": display.get(a, a), "child": display.get(child, child),
                                     "table": _table_display(model, graph["lookup"][child])}} if child else {})})
    return out


def _table_display(model: dict, lower: str) -> str:
    for t in model.get("tables") or []:
        n = str((t.get("information") or {}).get("name") or t.get("name") or "")
        if n.casefold() == lower:
            return n
    return lower


_CONDITION = re.compile(r"<\[[^\]]*\](?P<flags>[^<>]*)>")


def conditional_report_filters(export: dict | None) -> dict[str, list[str]]:
    """Conditional metrics (an embedded filter, '<[%Filter 1%]...>' in the export's expression) by whether
    they apply the report's filter too. Seen live on two models (2026-11-24, 2026-11-30): a condition written
    '<[%Filter 1%];+>' kept a report filter on another attribute; one written '<[%Filter 1%]>' ignored it and
    returned its whole-model value under any WHERE (7 of 7 metrics checked). build_mosaic's
    create-conditional-metric (conditionality embedMethod report_into_metric_filter, removeElements False) writes
    the '+' (4 of 4 rewritten metrics, export and live filters checked 2026-12-01)."""
    model = _export_model(export)
    out: dict[str, list[str]] = {"applies_report_filter": [], "ignores_report_filter": []}
    for mm in (model or {}).get("metrics") or []:
        text = str((mm.get("expression") or {}).get("text") or "")
        m = _CONDITION.search(text)
        if not m:
            continue
        flags = [x.strip() for x in m.group("flags").split(";") if x.strip()]
        name = str((mm.get("information") or {}).get("name") or "")
        out["applies_report_filter" if "+" in flags else "ignores_report_filter"].append(name)
    return out


def filters_through_shared_key(scope: dict, export: dict | None) -> list[dict[str, Any]]:
    """Attributes on one fact's rows whose filter the other facts ignore though both hold the same entity key: an
    event's type, WHERE'd, keeps every customer's sales, while grouping by it shows each customer's sales under
    each type it has (verified live 2026-12-17). Declared many_to_many with the key, on the attribute's own table,
    the filter keeps the entities with any such row (right on both tenants tried). Per table: its attributes, the
    key and the facts that ignore them. [{table, key, attributes, facts}]"""
    model = _export_model(export)
    facts = {str(f["table"]).casefold(): f for f in scope.get("facts") or []}
    if not model or len(facts) < 2 or not scope.get("table_counts"):
        return []
    graph = _export_table_graph(model)
    smart = _smart_attributes(model)
    up: dict[str, set[str]] = {}
    for r in _export_relationships(model, export):
        up.setdefault(r["child"], set()).add(r["parent"])
    display = {str((a.get("information") or {}).get("name") or "").lower(): str((a.get("information") or {}).get("name"))
               for a in model.get("attributes") or []}
    listed = {_base_name(a["name"]) for a in scope.get("attributes") or []}
    counts = {t.casefold(): {_base_name(a): n for a, n in v.items()} for t, v in scope["table_counts"].items()}
    out = []
    for t, f in facts.items():
        keys = [k for k in counts.get(t, {}) if any(k in counts.get(o, {}) for o in facts if o != t)]
        if not keys or not f.get("rows"):
            continue
        key = max(keys, key=lambda k: (counts[t][k], k))
        others = [o for o in facts if o != t and key in counts.get(o, {})]
        if counts[t][key] >= 0.99 * f["rows"]:
            continue   # one row per key there: its attributes are the key's own
        above = _ancestors(up, key)
        loose = [a for a in sorted(graph["on_table"].get(t, ())) if a in listed and a not in smart and a not in above
                 and a != key and a not in counts[t] and a != _base_name(str(f.get("row_id") or ""))]
        if loose:
            out.append({"table": f["table"], "key": display.get(key, key), "attributes": [display.get(a, a) for a in loose],
                        "facts": [facts[o]["table"] for o in others]})
    return out


def shared_key_finding(g: dict[str, Any], live: dict | None, round_no: int | None) -> dict[str, Any]:
    names = ", ".join(g["attributes"][:12]) + (f" and {len(g['attributes']) - 12} more" if len(g["attributes"]) > 12 else "")
    f = integrity_finding(
        f"J-through-key-{_slug(g['table'])}", f"{len(g['attributes'])} attribute(s) of {g['table']} don't filter the other facts",
        "relationship",
        f"{names} sit on {g['table']}, which holds {g['key']} as {', '.join(g['facts'])} do, but nothing relates them to "
        f"it: a WHERE on one returns the other facts' full totals, with no error"
        + (f". Seen live: {live['attribute']} = {live.get('sent')} counts {live.get('filtered')} rows of "
           f"'{live['anchor']}', its group holds {live.get('grouped')}" if live else " (model export, not tested)"),
        f"If people ask '<another fact> of the {g['key']}s with such a row', declare each many_to_many with {g['key']} on "
        f"{g['table']}: the filter then keeps every {g['key']} with any matching row, and two filters on that table hold "
        f"on the same row. Groups still overlap, so they don't add up to the total: say so in the descriptions. Don't "
        f"put time attributes on a date used this way (its filter stops working). Approve all, Modify to name the ones "
        f"people filter by, or Decline.", round_no=round_no, impact="medium", source="probe",
        actions=[{"kind": "wire_relationships", "args": {"relationships": [
            {"parent_attribute": a, "child_attribute": g["key"], "type": "many_to_many", "relationship_table": g["table"]}
            for a in g["attributes"]]}}],
        checks=[{"command": "probe", "expect": "no such attribute, or declined"}])
    return f


def undercounted_finding(k: dict[str, Any], scope: dict, round_no: int | None) -> dict[str, Any]:
    """COUNT(DISTINCT key) counts one table's keys: a governed count on the fullest table, whatever the query."""
    home = next((f for f in [*(scope.get("facts") or []), *(scope.get("dimension_tables") or [])]
                 if f["table"] == k["table"]), {})
    base = _base_name(k["attribute"])
    others = "; ".join(f"{t}: {n:,.0f}" for t, n in sorted(k["by_table"].items(), key=lambda x: -x[1]))
    # names and texts people will read: the attribute's own name (the connector shows it in lower case), and no table
    shown = str(k.get("display") or " ".join("ID" if w == "id" else w[:1].upper() + w[1:] for w in base.split()))
    count = f"Distinct {shown} Count"
    says = str(next((a.get("description") for a in scope.get("attributes") or [] if a["name"] == k["attribute"]), "") or "")
    longer = f"To count different values, use the metric {count}: COUNT(DISTINCT) misses some of them."
    hint = longer if len(says) + len(longer) + 2 <= DESCRIPTION_LIMIT else f"Count it with {count}."
    return integrity_finding(
        f"K-distinct-{_slug(base)}", f"COUNT(DISTINCT {base}) counts {k['alone']:,.0f} of {k['most']:,.0f}", "missing_metric",
        f"Several tables hold '{base}' ({others}). COUNT(DISTINCT \"{k['attribute']}\") reads one of them, whatever the "
        f"attribute's lookup table is, also next to a metric and when grouped, with no error",
        f"Add a governed count guided by '{home.get('anchor')}' ({k['table']}), so that it counts that table's values in "
        f"every query, and say in the attribute's description to use it. Changing the lookup table doesn't help. Approve, "
        f"Modify (another table's values meant: name its metric; another name: it stands in both actions), or Decline.",
        round_no=round_no, source="probe",
        actions=[{"kind": "create_conditional_metric", "args": {
            "name": count, "count_attribute": base, "base_metric": home.get("anchor"),
            "description": f"How many different {shown} values there are. Read it with SUM(). Use it instead of "
                           f"COUNT(DISTINCT) on {shown}, which misses some of them."}},
                 {"kind": "rename_describe", "args": {"items": [{
                     "object_type": "attribute", "current_name": base, "append": True,
                     "description": hint}]}}]
        if home.get("anchor") else None,
        checks=[{"command": "check", "expect": "no question counts the key with COUNT(DISTINCT)"}])


def export_checks(scope: dict, export: dict | None) -> dict[str, Any]:
    """What the export alone says about filters and fact metrics (no query): attributes whose filter will be
    ignored, conditional metrics that ignore the report's filter, fact metrics reading several tables."""
    if not _export_model(export):
        return {}
    cond = conditional_report_filters(export)
    out: dict[str, Any] = {"filter_path_gaps": filter_path_gaps(scope, export), "settings": model_settings(export)}
    for k, found in (("invalid_relationships", invalid_relationships(export)), ("movable_lookups", movable_lookups(export))):
        if found:
            out[k] = found
    if cond["ignores_report_filter"] or cond["applies_report_filter"]:
        out["conditional_metrics"] = cond
    several = {m["name"]: m["reads_tables"] for m in scope.get("metrics") or [] if len(m.get("reads_tables") or []) > 1}
    if several:
        out["multi_table_metrics"] = several
    through = filters_through_shared_key(scope, export)
    if through:
        out["filters_through_shared_key"] = through
    risky = dates_filtering_through_an_entity(scope, export)
    if risky:
        out["dates_filtering_through_an_entity"] = risky
    return out


MODEL_SETTINGS = ("dataServeMode", "attributeOuterJoinBehavior", "autoJoin", "sampling")   # they can change answers


def model_settings(export: dict | None) -> dict[str, Any]:
    model = _export_model(export) or {}
    return {k: model[k] for k in MODEL_SETTINGS if k in model}


def invalid_relationships(export: dict | None) -> list[dict[str, str]]:
    """Relationships Mosaic itself marks invalid (set at a Studio publish; none right after a REST write)."""
    if not _export_model(export):
        return []
    return [{"parent": _display_name(export, p), "child": _display_name(export, c), "type": v["type"],
             **({"table": x} if x else {})}
            for (p, c), tables in sorted(_relationship_rows(export or {}, {}).items())
            for x, v in sorted(tables.items()) if v["status"].lower() == "invalid"]


def movable_lookups(export: dict | None) -> list[str]:
    """Attributes on several tables whose lookup table Strategy picks itself: a type change or a Studio save can move
    it with no message (seen live: 11 and 7 attributes at once)."""
    model = _export_model(export) or {}
    tables = _attribute_tables(model)
    names = [str((a.get("information") or {}).get("name") or "") for a in model.get("attributes") or []
             if a.get("autoDetectLookupTable") is True]
    return sorted(n for n in names if len(tables.get(n.lower()) or ()) > 1)


def invalid_relationship_finding(invalid: list[dict[str, str]], round_no: int | None, source: str) -> dict[str, Any]:
    """The same finding whether probe (from the export) or join-paths raised it. Never a removal: a relationship marked
    invalid still carries filters to the tables its child joins (live 2026-12-09), and is their only way there."""
    retype = [r for r in invalid if r["type"] != "many_to_many"]
    rest = len(invalid) - len(retype)
    return integrity_finding(
        "R-invalid-relationships", f"{len(invalid)} relationship(s) the model marks invalid", "relationship",
        "; ".join(f"{r['parent']} -> {r['child']}" + (f" ({r['table']})" if r.get("table") else "") for r in invalid[:30])
        + (" …" if len(invalid) > 30 else ""),
        "Strategy flags a relationship when a child has several parent values (an order date or a status over a "
        "customer, which changes from row to row): declared one_to_many, it isn't. It still works: a filter on the parent "
        "reaches other tables through the child, and stops reaching them if it is removed. Proposed: declare "
        + ("each" if not rest else f"the {len(retype)} that aren't yet") + " many_to_many, which is what the data says "
        "(one retyped in Studio lost the flag at the next publish). Groups by such a parent overlap: say so in its "
        "description. Approve, Modify (name the ones to leave, or to remove because nobody filters through them), or Decline.",
        round_no=round_no, impact="medium", source=source,
        actions=[{"kind": "wire_relationships", "args": {"relationships": [
            {"parent_attribute": r["parent"], "child_attribute": r["child"], "type": "many_to_many",
             "retype_from": r["type"] or "one_to_many", **({"relationship_table": r["table"]} if r.get("table") else {})}
            for r in retype]}}] if retype else None,
        checks=[{"command": c, "expect": "no invalid relationships (export from after a Studio publish)"}
                for c in ("probe", "join-paths")])


def dates_filtering_through_an_entity(scope: dict, export: dict | None) -> list[dict[str, Any]]:
    """Dates declared as a parent of an entity on a table that holds several rows per entity (an order's date and
    its customer): a filter on the date reaches other facts through the entity. On one tenant, adding time
    attributes to such a date stopped that filter with no error, and removing them restored it (three dates;
    dates on one-row-per-entity tables kept filtering; live 2026-12-09)."""
    model = _export_model(export)
    if not model:
        return []
    rows = {str(f["table"]).casefold(): _num(f.get("rows")) for f in scope.get("facts") or []}
    distinct = {_base_name(a["name"]): _distinct(a) for a in scope.get("attributes") or [] if _distinct(a)}
    tables = {n: {t.casefold() for t in ts} for n, ts in _attribute_tables(model).items()}
    on_rows = {t.casefold(): {_base_name(a): _num(n) for a, n in v.items()} for t, v in (scope.get("table_counts") or {}).items()}
    names = {str((a.get("information") or {}).get("name") or "").casefold(): a for a in model.get("attributes") or []}
    out = []
    for r in _export_relationships(model, export):
        kinds = {str((f.get("dataType") or {}).get("type") or "") for f in (names.get(r["parent"]) or {}).get("forms") or []}
        if not kinds & {"date", "time_stamp"}:
            continue
        for t in sorted(tables.get(r["parent"], set()) & tables.get(r["child"], set())):
            # the entities on that table's own rows when counted: the model may hold many more of them
            n, d = rows.get(t), (on_rows.get(t) or {}).get(r["child"]) or distinct.get(r["child"])
            if n and d and n > 1.01 * d:
                out.append({"date": str((names[r["parent"]].get("information") or {}).get("name")), "entity": r["child"],
                            "table": t, "rows": n, "entities": d})
    return out


def export_join_key(export: dict | None, scope: dict, attribute: str, fact_table: str) -> str | None:
    """The connector name of the attribute that joins an attribute's table to a fact table (its forms read both):
    the key whose values a lost row has and the attribute's table lacks. None when the export doesn't name
    exactly one (or the attribute is on the fact table itself)."""
    model = _export_model(export)
    if not model or not fact_table:
        return None
    tables = {a: {t.casefold() for t in ts} for a, ts in _attribute_tables(model).items()}
    mine = tables.get(_base_name(attribute)) or set()
    fact = fact_table.casefold()
    if not mine or fact in mine:
        return None
    keys = sorted(k for k, ts in tables.items() if k != _base_name(attribute) and ts & mine and fact in ts)
    if len(keys) != 1:
        return None
    names = [a["name"] for a in scope.get("attributes") or [] if _base_name(a["name"]) == keys[0]]
    return min(names, key=lambda x: ("__" in x and not x.endswith("__id"), x)) if names else keys[0]


def _join_attributes(export: dict | None) -> dict[str, dict[str, str]]:
    """For each attribute on a lookup table, the attribute of that table that joins the fact (its forms read
    both): the child a parent on the table needs a relationship to. Only when exactly one does."""
    model = _export_model(export)
    if not model:
        return {}
    facts = {f.casefold() for f in _export_fact_tables(model)}
    tables = _attribute_tables(model)
    display = {str((a.get("information") or {}).get("name") or "").lower(): str((a.get("information") or {}).get("name"))
               for a in model.get("attributes") or []}
    lookup = {str((a.get("information") or {}).get("name") or "").lower(): (a.get("attributeLookupTable") or {}).get("name")
              for a in model.get("attributes") or []}
    out: dict[str, dict[str, str]] = {}
    for n, t in lookup.items():
        if not t or str(t).casefold() in facts:
            continue
        joiners = [c for c, tabs in tables.items() if c != n and t in tabs and {x.casefold() for x in tabs} & facts]
        if len(joiners) == 1:
            out[n] = {"parent": display.get(n, n), "child": display.get(joiners[0], joiners[0]), "table": str(t)}
    return out


def _lost_relationship_spec(export: dict | None, r: dict, typ: str | None) -> dict[str, str] | None:
    model = _export_model(export)
    if not model:
        return None
    attrs = {str((a.get("information") or {}).get("name") or "").lower(): a for a in model.get("attributes") or []}
    p, c = attrs.get(r["parent"]), attrs.get(r["child"])
    if not p or not c:
        return None   # one of them is gone: a person decides
    shared = sorted(set(_attribute_tables(model).get(r["parent"], set())) & set(_attribute_tables(model).get(r["child"], set())))
    return {"parent": str(p["information"]["name"]), "child": str(c["information"]["name"]),
            "table": shared[0] if len(shared) == 1 else "", "type": typ or "one_to_many"}


def _display_name(export: dict | None, lower: str) -> str:
    for a in _export_model(export).get("attributes") or []:
        n = str((a.get("information") or {}).get("name") or "")
        if n.lower() == lower:
            return n
    return lower


def _relationship_action(spec: dict[str, str]) -> dict[str, Any]:
    rel = {"parent_attribute": spec["parent"], "child_attribute": spec["child"],
           "type": spec.get("type") or "one_to_many"}
    if spec.get("table"):
        rel["relationship_table"] = spec["table"]
    return {"kind": "wire_relationships", "args": {"relationships": [rel]}}


def _relationship_check(f: dict) -> list[tuple[str, str]] | None:
    """The relationships a lost-relationship finding (one whose check expects a relationship present) expects:
    those its wire_relationships actions write when it has any (a Modify can reverse the pair or change its
    table), else the pair its check names. None for any other finding."""
    named = [c.get("relationship") for c in f.get("checks") or [] if c.get("expect") == "present"
             and isinstance(c.get("relationship"), (list, tuple)) and len(c.get("relationship")) == 2]
    if not named:
        return None
    wired = [(str(r.get("parent_attribute") or ""), str(r.get("child_attribute") or ""))
             for a in f.get("actions") or [] if a.get("kind") == "wire_relationships"
             for r in (a.get("args") or {}).get("relationships") or [] if isinstance(r, dict)]
    wired = [p for p in wired if all(p)]
    return wired or [(str(named[0][0]), str(named[0][1]))]


def resolved_findings(findings_doc: dict, current: list[dict],
                      relationships: list[dict] | None = None, command: str = "join-paths",
                      tested: Callable[[dict], bool] | None = None) -> dict[str, list[str]]:
    """Findings an earlier join-paths or references run raised, or any finding whose check names `command`
    (probe's findings name probe or join-paths): the ones this run no longer raises are resolved (their check
    passes now), the rest still present. A lost relationship (L-) is raised only in the round it goes missing,
    so it is resolved only when the relationship is in this export again; without an export it is
    "not_checked". `tested(finding)` says whether this run repeated the finding's own test: join-paths filters a
    sample of the attributes, and one outside it is "not_checked", never resolved."""
    now = {x for f in current for x in [f["id"]] + list(f.get("covers") or [])}
    have = {(str(r.get("parent") or "").casefold(), str(r.get("child") or "").casefold())
            for r in relationships or []}
    out: dict[str, list[str]] = {"resolved": [], "still_present": [], "not_checked": []}
    for f in findings_doc.get("findings") or []:
        named = any(c.get("command") == command for c in f.get("checks") or [])
        if not named and command == "probe" and f.get("source") == "probe":
            # probe's own filter findings name join-paths as their check (one id for both): raised again, it is still
            # there; not raised, this run may not have tested it
            out["still_present" if f["id"] in now else "not_checked"].append(f["id"])
            continue
        if not named and (command != "join-paths" or f.get("source") not in ("join-paths", "references")):
            continue
        rel = _relationship_check(f)
        if f["id"] in now:
            out["still_present"].append(f["id"])
        elif f["id"] == "R-invalid-relationships" and command == "join-paths" and relationships is None:
            out["not_checked"].append(f["id"])          # only an export shows Mosaic's own status
        elif rel is None:
            out["resolved" if tested is None or tested(f) else "not_checked"].append(f["id"])
        elif relationships is None:
            out["not_checked"].append(f["id"])
        else:
            back = all((p.casefold(), c.casefold()) in have for p, c in rel)
            out["resolved" if back else "still_present"].append(f["id"])
    if not out["not_checked"]:
        del out["not_checked"]
    return out


def gap_anchors(scope: dict, gap: dict) -> dict[str, str]:
    """{fact table: the metric that counts its rows} for the facts a filter gap names. A fact this scope left out stands
    under its own name, which no run tests."""
    by = {str(f.get("table")).casefold(): str(f["anchor"]) for f in fact_anchors(scope)}
    return {str(t): by.get(str(t).casefold(), str(t)) for t in gap.get("facts") or []}


def join_paths_tested(attributes: dict[str, dict[str, dict]], scope: dict | None = None) -> Callable[[dict], bool]:
    """Did this join-paths run (its `attributes` results) repeat a finding's test? A filter finding needs the filter
    applied on each fact it was raised for: its check's `anchors`, or, for a finding of an earlier engine that names
    none, the facts the export (`scope`) still predicts the gap for, and at least one. A filter that holds live on all
    of them closes it, whatever the export predicts. A join finding needs the attribute's groups read. A finding that
    names no attribute was judged on the whole run."""
    by = {_base_name(n): per for n, per in attributes.items()}
    predicted = {g["attribute"].casefold(): set(gap_anchors(scope or {}, g).values())
                 for g in ((scope or {}).get("export_checks") or {}).get("filter_path_gaps") or []}

    def tested(f: dict) -> bool:
        for c in f.get("checks") or []:
            if c.get("command") != "join-paths" or not c.get("attribute"):
                continue
            per = by.get(_base_name(str(c["attribute"]))) or {}
            if "filter" in str(c.get("expect") or ""):
                applied = {a for a, r in per.items() if (r.get("filter") or {}).get("verdict") == "ok"}
                needed = set(c.get("anchors") or []) or predicted.get(_base_name(str(c["attribute"]))) or set()
                if not applied or not needed <= applied:
                    return False
            elif not any(r.get("verdict") in ("joined", "single_value") for r in per.values()):
                return False
        return True
    return tested


def filters_to_retest(findings_doc: dict) -> set[str]:
    """Attributes (base names) of the filter findings the user didn't decline: join-paths tests these filters whatever
    the sample, since verify-changes closes the findings on the result."""
    return {_base_name(str(c["attribute"])) for f in findings_doc.get("findings") or [] if f.get("status") != "declined"
            for c in f.get("checks") or [] if c.get("command") == "join-paths" and c.get("attribute")
            and "filter" in str(c.get("expect") or "")}


def filter_finding(n: str, probs: list[dict], *, rel_note: str = "", metrics: list[str] | None = None,
                   proposal: dict[str, str] | None = None, round_no: int | None = None,
                   source: str = "join-paths", untested: Iterable[str] = ()) -> dict[str, Any]:
    """'Filtering on X doesn't filter the fact': one id (J-filter-<attribute>) whether join-paths or probe's
    calendar filter test found it, so the two merge into one finding. `untested`: the anchors of facts the export
    predicts it for that no query tried; the finding is about them too."""
    detail = "; ".join(f"with {p['anchor']}: {n} = {p.get('sent') or repr(p['value'])} counts {p['filtered']} rows "
                       f"filtered, {p['grouped']} grouped" + (" (the full total: the filter is ignored)"
                                                              if p["verdict"] == "ignored" else "") for p in probs)
    return integrity_finding(
        f"J-filter-{_slug(n)}", f"Filtering on '{n}' doesn't filter the fact", "relationship",
        detail + rel_note + (f". Metrics that filter on it: {metrics}" if metrics else ""),
        "Grouped by the attribute the counts are right, but a filter on it alone isn't applied to the fact: "
        "usually a missing parent-child relationship to the attribute its table joins the fact through. "
        + (f"Proposed: {proposal['parent']} -> {proposal['child']} through {proposal['table']} "
           f"(one to many). Approve to create it, Modify to change it, or Decline."
           if proposal else "Create the relationship (wire_relationships); say which, or decline."),
        round_no=round_no, source=source,
        actions=[_relationship_action(proposal)] if proposal else None,
        checks=[{"command": "join-paths", "attribute": n, "expect": "filter ok",
                 **({"anchors": sorted({str(p["anchor"]) for p in probs} | set(untested))} if probs or untested else {})}])


def parent_counts(ask: Callable[[str], dict | None], M: str, base: str, gaps: list[dict],
                  columns: dict[str, str]) -> dict[str, float]:
    """For each proposed `parent -> child`: the most parent values one child value has (1: it is a parent), one
    query per child. {attribute: count}; an attribute without an answer is left out (not tested)."""
    by_child: dict[str, list[str]] = {}
    for g in gaps:
        if g.get("proposal") and not g.get("via_many_to_many"):
            by_child.setdefault(g["proposal"]["child"], []).append(g["attribute"])
    out: dict[str, float] = {}
    for child, names in sorted(by_child.items()):
        for i in range(0, len(names), 12):
            part = names[i:i + 12]
            cols = [quote_ident(columns.get(n.casefold(), n)) for n in part]
            inner = ", ".join(f"COUNT(DISTINCT {c}) AS n{j}" for j, c in enumerate(cols))
            outer = ", ".join(f"MAX(n{j}) AS m{j}" for j in range(len(cols)))
            res = ask(f"SELECT {outer} FROM (SELECT {quote_ident(columns.get(child.casefold(), child))} AS c, {inner} "  # nosec B608  # identifiers are quoted; the connector is read-only
                      f"FROM {M}{base} GROUP BY 1 ORDER BY 1 LIMIT {PROBE_GROUP_LIMIT}) t")
            row = (res.get("rows") or [{}])[0] if res and res.get("ok") else {}
            for j, n in enumerate(part):
                got = _num(row.get(f"m{j}"))
                if got is not None:
                    out[n] = got
    return out


def partial_reach_finding(gaps: list[dict], columns: dict[str, str], round_no: int | None) -> dict[str, Any]:
    """One low finding for the attributes that can't filter some facts and that no relationship would fix: the fact
    is stored at another grain. `covers` lists the J-filter ids it stands for."""
    by_fact: dict[str, list[str]] = {}
    for g in gaps:
        for t in g["facts"]:
            by_fact.setdefault(t, []).append(f"{g['attribute']} ({g['why']})")
    observed = "; ".join(f"{t}: {', '.join(x[:12])}{f' and {len(x) - 12} more' if len(x) > 12 else ''}"
                         for t, x in sorted(by_fact.items()))
    f = integrity_finding(
        "J-partial-filters", f"{len(gaps)} attribute(s) can't filter every fact", "relationship",
        "From the model export and the data: a WHERE on these returns the full totals of the facts named. " + observed,
        "These facts are stored at another grain, so a question that combines them with these attributes has no answer "
        "in the data; a relationship would return wrong totals. Say it in the facts' or attributes' descriptions, or "
        "decline.", round_no=round_no, impact="low", source="probe",
        checks=[{"command": "probe", "expect": "no such attribute, or described"}])
    f["covers"] = [f"J-filter-{_slug(columns.get(g['attribute'].casefold(), g['attribute']))}" for g in gaps]
    return f


CASE_FANOUT_TESTS = 2   # declared parents with several values per child the probe tries beside a CASE (two queries each)
EXPORT_FILTER_TESTS = 12   # attributes the export predicts ignored whose filter the probe tries (two or three queries each)


def filter_check(ask: Callable[[str], dict | None], model: str, name: str, typ: str, anchor: str,
                 where: str = "") -> dict[str, Any] | None:
    """join-paths' filter test for one attribute and anchor (two queries): COUNT(<anchor>) grouped by the
    attribute's two smallest groups, then filtered to the smallest filled value alone. 'ignored': the filtered
    count is the fact's full total; 'mismatch': neither. None when the group query gives nothing to test."""
    parsed = ask(join_path_sql(model, name, anchor, where))
    if parsed is None or not parsed.get("ok"):
        return None
    rows = [(r.get("v"), _num(r.get("n"))) for r in parsed.get("rows") or []]
    pick = next(((v, c) for v, c in rows if not _blank(v)), None)
    if not pick:
        return None
    clause = f" WHERE {where}" if where else ""
    tot = ask(f"SELECT COUNT({quote_ident(anchor)}) AS n FROM {quote_model(model)}{clause}")  # nosec B608  # identifiers are quoted; the connector is read-only
    total = _num(tot["rows"][0].get("n")) if tot and tot.get("ok") and tot.get("rows") else None
    fq = ask(filter_test_sql(model, name, anchor, pick[0], typ, where))
    if fq is None:
        return {"value": pick[0], "verdict": "pending"}
    got = _num(fq["rows"][0].get("n")) if fq.get("ok") and fq.get("rows") else None
    fv = ("error" if got is None else "ok" if pick[1] is not None and _close(got, pick[1]) else
          "ignored" if total is not None and _close(got, total) else "mismatch")
    return {"anchor": anchor, "value": pick[0], "sent": _typed_literal(pick[0], typ), "grouped": pick[1],
            "filtered": got, "total": total, "verdict": fv,
            **({"error": (fq.get("error") or "")[:300]} if not fq.get("ok") else {})}


REPEAT_TESTS = 6   # join-paths: pairs of a fact and an attribute it isn't reached by whose groups are read (one query each)


def combining_metrics(scope: dict, missed: Iterable[str], reached: Iterable[str]) -> list[str]:
    """The model's own metrics that read both a fact an attribute doesn't reach and one it does (actual against plan):
    grouped by it, one side repeats and the metric is wrong."""
    m, r = {t.casefold() for t in missed}, {t.casefold() for t in reached}
    tables = metric_facts(scope)
    return [str(x["name"]) for x in scope.get("metrics") or []
            if (ts := set(tables.get(str(x.get("name") or "").casefold()) or [])) & m and ts & r]


def repeated_totals(ask: Callable[[str], dict | None], scope: dict, facts: list[dict], groups: dict[tuple[str, ...], list[str]],
                    where: str = "") -> tuple[list[dict[str, Any]], int]:
    """What a fact's metric shows when it is grouped by an attribute that doesn't reach it, read live: the fact's full
    total in every group with no error ('repeats'), an error ('fails'), nothing ('blank'), or groups that aren't its rows
    ('unrelated'). One attribute stands for all that reach the same facts; the pairs a metric of the model combines come
    first. Returns the results and how many pairs were left out."""
    attrs = {a["name"]: a for a in scope.get("attributes") or []}
    pairs = []
    for reached, names in groups.items():
        usable = [n for n in names if (_distinct(attrs.get(n) or {}) or 0) >= 2]
        for f in facts:
            if usable and f.get("table") and f["table"] not in reached and _num(f.get("total")):
                pairs.append({"fact": f["table"], "anchor": f["anchor"], "total": _num(f["total"]), "reaches": list(reached),
                              "attribute": min(usable, key=lambda n: (_distinct(attrs[n]) or 0, n)),
                              "metrics": combining_metrics(scope, [f["table"]], reached)})
    pairs.sort(key=lambda p: (not p["metrics"], -p["total"], p["attribute"]))
    out = []
    for p in pairs[:REPEAT_TESTS]:
        res = ask(join_path_sql(scope["model"], p["attribute"], p["anchor"], where))
        if res is None:
            continue
        counts = [_num(r.get("n")) for r in res.get("rows") or []] if res.get("ok") else []
        seen = ("fails" if not res.get("ok") else "blank" if not any(counts) else
                "repeats" if len(counts) > 1 and all(c is not None and _close(c, p["total"]) for c in counts) else "unrelated")
        out.append({**p, "seen": seen})
    return out, max(len(pairs) - REPEAT_TESTS, 0)


JOIN_PATHS_FILTER_SAMPLE = 8   # per fact: attributes the export predicts safe whose filter is still tested


def join_path_plan(scope: dict, export: dict | None, *, max_attributes: int = 300,
                   filter_sample: int = JOIN_PATHS_FILTER_SAMPLE, retest: set[str] | None = None) -> dict[str, Any]:
    """Which checks join-paths asks, per fact, and how many queries that is (`--estimate` prints it before any
    query). With scope's export checks (scope --model-export), the filter test runs for every attribute the
    export predicts ignored (to confirm) and for a sample of the others (`filter_sample` per fact; 0 = all); an
    attribute mapped on the fact's own table and not in the sample isn't asked at all (it can't cross-join that
    fact). Without them every attribute gets both tests, as before. `retest`: attributes (filters_to_retest) whose
    filter is tested in any case."""
    facts = fact_anchors(scope)
    multi = len(facts) > 1 and bool(scope.get("reach"))
    todo = _testable_attributes(scope, export)[:max_attributes]
    checks = scope.get("export_checks")
    from_export = str(scope.get("fact_source") or "").startswith("export")
    told: dict[str, int] = {}
    predicted = {g["attribute"].casefold(): g["facts"] for g in (checks or {}).get("filter_path_gaps") or []}
    plan: dict[str, dict[str, dict[str, bool]]] = {}
    queries = 0
    several = {str(f.get("anchor")) for f in scope.get("facts") or [] if f.get("anchor_reads_several_tables")}
    skipped = []
    for fact in facts:
        ftable = (fact.get("table") or "")
        if fact["anchor"] in several:   # its count depends on the query: no total to compare groups with
            skipped.append(ftable or fact["anchor"])
            continue
        per: dict[str, dict[str, bool]] = {}
        sampled = 0
        # attributes on another table first: that is where a filter goes missing
        ordered = sorted(todo, key=lambda t: bool(t["tables"] and ftable.casefold() in {x.casefold() for x in t["tables"]}))
        for att in ordered:
            n = att["name"]
            known = reach_of(scope, n, ftable) if multi and ftable else None
            if known and known not in ("reaches", "unknown", "pending", "error"):
                continue
            own = bool(att["tables"] is not None and ftable and ftable.casefold() in {x.casefold() for x in att["tables"]})
            gap = any(str(f).casefold() == ftable.casefold() for f in predicted.get(att["attribute"], [])) \
                if ftable else att["attribute"] in predicted
            if checks is None or filter_sample <= 0:
                want_filter = True
            elif gap or att["attribute"].casefold() in (retest or ()):
                want_filter = True
            else:
                want_filter = sampled < filter_sample
                sampled += want_filter
            if own and not want_filter and checks is not None:
                continue   # mapped on the fact: no cross join to find, and its filter isn't in the sample
            if known == "reaches" and not want_filter and from_export and checks is not None:
                told[ftable] = told.get(ftable, 0) + 1
                continue   # the export says they join (385 of 390 live cells agreed on one model): only filters are asked
            per[n] = {"group": True, "filter": want_filter, "predicted_ignored": gap}
            queries += 1 + int(want_filter)
        plan[fact["anchor"]] = per
        queries += 1   # the fact's total
    return {"facts": len(facts), "queries": queries, "plan": plan,
            **({"repeat_tests_up_to": REPEAT_TESTS} if multi else {}),      # beyond `queries`
            **({"facts_not_tested": {t: "its anchor reads several tables, so its row count depends on the query"
                                     for t in skipped}} if skipped else {}),
            **({"reach_from_export": told} if told else {}),
            "filter_sample": filter_sample if checks is not None else None,
            "note": ("filter tested for the attributes the export predicts ignored and a sample of the others"
                     if checks is not None else "no export checks in scope.json: every attribute gets both tests")}


def check_join_paths(runner: Runner | None, project: str, scope: dict, *, export: dict | None = None,
                     previous: dict | None = None, where: str = "", round_no: int | None = None,
                     max_attributes: int = 300, filter_sample: int = JOIN_PATHS_FILTER_SAMPLE,
                     retest: set[str] | None = None, log: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    """Does every attribute join each fact table, and does filtering on it filter? Through the connector,
    per fact table's anchor: COUNT(<anchor>) grouped by the attribute, two smallest groups; both equal to
    the anchor's total is a cross join (no join path), and an error naming a join is the same verdict. Then
    COUNT(<anchor>) WHERE attribute = its smallest value: it should equal that value's group; equal to the
    total means the filter is ignored when the attribute isn't selected. Attributes mapped directly to a
    fact table (export) aren't tested against it. From the export: tables each attribute reaches, and the
    declared relationships, compared with the previous round's when both have some."""
    model = scope["model"]
    graph = export_join_graph(export) if export else {}
    facts = fact_anchors(scope)
    multi = len(facts) > 1 and bool(scope.get("reach"))
    todo = _testable_attributes(scope, export)[:max_attributes]
    asked = join_path_plan(scope, export, max_attributes=max_attributes, filter_sample=filter_sample, retest=retest)
    results: dict[str, dict[str, dict]] = {}
    skipped: dict[str, list[str]] = {}
    for fact in facts:
        if runner is None:
            break
        if fact["anchor"] not in asked["plan"]:
            continue   # not tested (asked["facts_not_tested"] says why)
        anchor, ftable = fact["anchor"], (fact.get("table") or "")
        clause = f" WHERE {where}" if where else ""
        try:
            tot = parse_query_result(runner.call("query", {"project": project, "query":
                                                           f"SELECT COUNT({quote_ident(anchor)}) AS n FROM {quote_model(model)}{clause}"}))  # nosec B608  # identifiers are quoted; the connector is read-only
            fact["total"] = _num(tot["rows"][0].get("n")) if tot["ok"] and tot["rows"] else None
        except PendingReply:   # ask for the group queries in the same pass: one replay round, not two
            fact["total"] = "pending"
        per = asked["plan"].get(anchor) or {}
        log(f"join paths against {anchor}: {len(per)} attributes, {sum(1 for x in per.values() if x['filter'])} "
            f"filter tests")
        for att in todo:
            n = att["name"]
            if scope.get("export_checks") is not None and n not in per and not (
                    multi and ftable and reach_of(scope, n, ftable) not in (None, "reaches", "unknown", "pending", "error")):
                continue   # on the fact's own table and outside the filter sample
            known = reach_of(scope, n, ftable) if multi and ftable else None
            if known and known not in ("reaches", "unknown", "pending", "error"):   # scope tested it: not asked again
                results.setdefault(n, {})[anchor] = {"verdict": "not_reached", "reach": known,
                                                     "from": f"scope ({scope.get('fact_source') or 'reach'})"}
                continue
            # mapped to this fact table directly: it can't cross-join it, but its filter still needs testing
            if att["tables"] is not None and ftable and ftable.casefold() in {t.casefold() for t in att["tables"]}:
                skipped.setdefault(anchor, []).append(n)
            try:
                parsed = parse_query_result(runner.call("query", {"project": project,
                                                                  "query": join_path_sql(model, n, anchor, where)}))
            except PendingReply:
                results.setdefault(n, {})[anchor] = {"verdict": "pending"}
                continue
            if not parsed["ok"]:
                err = parsed["error"] or "no reply"
                results.setdefault(n, {})[anchor] = {"verdict": "join_error" if _JOIN_ERROR.search(err) else "error",
                                                     "error": err[:300]}
                continue
            rows = [(r.get("v"), _num(r.get("n"))) for r in parsed["rows"]]
            counts = [c for _, c in rows]
            total = fact["total"]
            if total == "pending":
                verdict = "pending"
            elif len(rows) < 2:
                verdict = "single_value"
            elif total and all(c is not None and _close(c, total) for c in counts):
                verdict = "cross_join"
            else:
                verdict = "joined"
            res = {"verdict": verdict, "smallest_groups": [[v, c] for v, c in rows], "total": total}
            pick = next(((v, c) for v, c in rows if not _blank(v)), None)
            if (per.get(n) or {"filter": True})["filter"] and verdict in ("joined", "single_value") and pick \
                    and total not in (None, "pending"):
                try:
                    fq = parse_query_result(runner.call("query", {"project": project, "query": filter_test_sql(
                        model, n, anchor, pick[0], att["type"], where)}))
                    got = _num(fq["rows"][0].get("n")) if fq["ok"] and fq["rows"] else None
                    fv = ("error" if got is None else "ok" if pick[1] is not None and _close(got, pick[1]) else
                          "ignored" if _close(got, total) else "mismatch")
                    res["filter"] = {"value": pick[0], "sent": _typed_literal(pick[0], att["type"]),
                                     "grouped": pick[1], "filtered": got, "verdict": fv,
                                     **({"error": (fq.get("error") or "")[:300]} if not fq["ok"] else {})}
                except PendingReply:
                    res["filter"] = {"value": pick[0], "verdict": "pending"}
            results.setdefault(n, {})[anchor] = res
    unjoined: dict[str, list[str]] = {}
    filter_problems: dict[str, list[dict]] = {}
    for n, by_anchor in results.items():
        bad = [a for a, r in by_anchor.items() if r["verdict"] in ("cross_join", "join_error", "not_reached")]
        if bad:
            unjoined[n] = bad
        for a, r in by_anchor.items():
            if (r.get("filter") or {}).get("verdict") in ("ignored", "mismatch"):
                filter_problems.setdefault(n, []).append({"anchor": a, **r["filter"]})
    for u in graph.get("unreachable") or []:
        if u["reaches_no_fact"] and not any(t["attribute"] == u["attribute"] and t["name"] in results for t in todo):
            unjoined.setdefault(u["attribute"], ["(export: no shared column with any fact table)"])
    flagged = set(unjoined) | set(filter_problems)
    filtering = []
    for m in scope.get("metrics") or []:
        f = m.get("formula") or ""
        for n in sorted(flagged):
            base = (_FORM_NAME.match(n).group("base") if _FORM_NAME.match(n) else n)
            names = {n, base}
            # a whole name between delimiters ({x}, "x", [x], (x)), never a word inside another name
            if any(re.search(r"[{\"\[(]\s*" + re.escape(x) + r"\s*[}\"\])]", f, re.I) for x in names):
                filtering.append({"metric": m["name"], "attribute": n})
    changes: dict[str, Any] = {}
    prev_rels = (previous or {}).get("relationships")
    if previous is not None and graph.get("relationships") and prev_rels:
        old = {(r["parent"], r["child"]) for r in prev_rels}
        new = {(r["parent"], r["child"]) for r in graph["relationships"]}
        changes = {"lost": [{"parent": p, "child": c} for p, c in sorted(old - new)],
                   "added": [{"parent": p, "child": c} for p, c in sorted(new - old)]}
    elif previous is not None and graph:
        changes = {"note": "not compared: " + ("the previous round recorded no relationships" if not prev_rels
                                               else "this export has no relationships")}
    findings = []
    all_anchors = [f["anchor"] for f in facts]
    table_of = {f["anchor"]: f.get("table") or f["anchor"] for f in facts}
    partial: dict[str, list[str]] = {}
    for n, bad in sorted(unjoined.items()):
        none = all(a in bad for a in all_anchors) or bad[0].startswith("(export")
        if multi and not none:   # several facts: most attributes serve some of them; one finding lists them all
            partial[n] = [table_of[a] for a in all_anchors if a not in bad]
            continue
        mets = [x["metric"] for x in filtering if x["attribute"] == n]
        ev = results.get(n, {})
        detail = "; ".join(f"with {a}: {r['verdict']}" + (f" (every group = {r.get('total')})"
                                                         if r["verdict"] == "cross_join" else
                                                         f" ({r.get('error')})" if r.get("error") else "")
                           for a, r in ev.items() if a in bad)
        exp = next((u for u in graph.get("unreachable") or [] if u["attribute"] == n.lower()), None)
        findings.append(integrity_finding(
            f"J-{_slug(n)}", f"'{n}' has no join path to " + ("any fact table" if none else "every fact table"),
            "relationship",
            (detail or "no shared column with a fact table in the export")
            + (f". Export: its tables {exp['tables']} reach none of {exp['facts_not_reached']}" if exp else "")
            + (f". Metrics that may filter on it (filtering nothing): {mets}" if mets else ""),
            "Every value of the attribute gets the fact's full total (a cross join). Map the attribute's key to the "
            "fact's column (or the lookup table's key to an attribute the fact has), or remove the attribute. Say "
            "which, or decline if it is meant to stand alone.", round_no=round_no,
            impact="high" if none else "medium", source="join-paths",
            checks=[{"command": "join-paths", "attribute": n, "expect": "joined"}]))
    repeats: list[dict[str, Any]] = []
    if partial:
        groups: dict[tuple[str, ...], list[str]] = {}
        for n, reached in partial.items():
            groups.setdefault(tuple(reached), []).append(n)

        def ask(sql: str) -> dict | None:
            try:
                return parse_query_result(runner.call("query", {"project": project, "query": sql})) if runner else None
            except PendingReply:
                return None
        repeats, left = repeated_totals(ask, scope, [f for f in facts if f["anchor"] in asked["plan"]], groups, where)
        wrong = [p for p in repeats if p["seen"] == "repeats"]
        mixed = sorted({m for p in wrong for m in p["metrics"]})
        shown = "; ".join(f"'{p['anchor']}' by '{p['attribute']}': " + {
            "repeats": f"every group shows its full total ({p['total']:,.0f}), with no error", "fails": "the query fails",
            "blank": "blank", "unrelated": "groups that aren't its rows"}[p["seen"]] for p in repeats)
        reach_some = f"{len(partial)} attribute(s) reach only some of the {len(facts)} fact tables"
        title = (f"{', '.join(mixed)}: wrong, with no error, by some attributes ({reach_some})" if mixed else
                 f"{', '.join(sorted({p['anchor'] for p in wrong}))}: every group shows the full total by some attributes ({reach_some})"
                 if wrong else reach_some)
        findings.append(integrity_finding(
            "J-partial-reach", title, "relationship",
            (f"Read live: {shown}" + (f" ({left} more pairs not read)" if left else "") if shown else "Not read live")
            + (f". Metrics that combine the two sides, wrong in such a group: {', '.join(mixed)}" if mixed else "") + ". Reach: "
            + "; ".join(f"only {', '.join(k)}: {', '.join(v[:12])}{' …' if len(v) > 12 else ''}"
                      for k, v in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])))
            + ". With another fact's metrics, such an attribute gives every group that fact's full total, repeats "
              "its rows, or fails with 'too many intermediate rows'",
            "Normal in a model with several facts, but analysts can't see it. Say in each attribute's description "
            "which facts it serves (or in the model description, once per group above), and map its key on a fact it "
            "should serve but doesn't. Say which, or decline.", round_no=round_no,
            impact="high" if mixed else "medium" if wrong else "low", source="join-paths",
            checks=[{"command": "join-paths", "expect": "reach as described"}]))
    rels = graph.get("relationships") or []
    joins = _join_attributes(export) if export else {}
    for n, probs in sorted(filter_problems.items()):
        if n in unjoined:
            continue
        mets = [x["metric"] for x in filtering if x["attribute"] == n]
        base = (_FORM_NAME.match(n).group("base") if _FORM_NAME.match(n) else n).lower()
        mine = [f"{r['parent']} -> {r['child']}" for r in rels if base in (r["parent"], r["child"])]
        rel_note = ("" if not graph else f". Declared relationships: {mine}" if mine else
                    ". The export declares no relationship for it: a filter on an attribute that isn't selected "
                    "needs one to the attribute its table joins the fact through")
        gap = next((g for g in (scope.get("export_checks") or {}).get("filter_path_gaps") or []
                    if g["attribute"].casefold() == base), None)
        proposal = (gap or {}).get("proposal") or (joins[base] if base in joins and not mine else None)
        findings.append(filter_finding(n, probs, rel_note=rel_note, metrics=mets, proposal=proposal,
                                       round_no=round_no, source="join-paths"))
    invalid = invalid_relationships(export)
    if invalid:
        findings.append(invalid_relationship_finding(invalid, round_no, "join-paths"))
    prev_types = {(r["parent"], r["child"]): r.get("type") for r in prev_rels or []}
    for r in changes.get("lost") or []:
        spec = _lost_relationship_spec(export, r, prev_types.get((r["parent"], r["child"])))
        findings.append(integrity_finding(
            f"L-{_slug(r['parent'])}-{_slug(r['child'])}", f"Relationship {r['parent']} -> {r['child']} was lost",
            "relationship", "declared in the previous round's export, missing from this one",
            "Restore it (wire_relationships), or decline if the change was intended. Metrics and SQL that filter "
            "on the parent may now repeat totals or ignore the filter.", round_no=round_no, source="join-paths",
            actions=[_relationship_action(spec)] if spec else None,
            checks=[{"command": "join-paths", "relationship": [r["parent"], r["child"]], "expect": "present"}]))
    return {"version": 2, "model": model, "facts": facts, "attributes": results,
            "asked": {k: v for k, v in asked.items() if k != "plan"},
            **({"partial_reach": partial} if partial else {}), **({"repeated_totals": repeats} if repeats else {}),
            "mapped_to_fact": skipped,
            "not_tested": [t["name"] for t in todo if t["name"] not in results] if runner is not None
            else [t["name"] for t in todo],
            "unjoined": unjoined, "filter_problems": filter_problems, "metrics_filtering_flagged": filtering,
            "export": {k: v for k, v in graph.items() if k != "relationships"} if graph else None,
            "relationships": graph.get("relationships") if graph else (previous or {}).get("relationships"),
            "relationship_changes": changes, "findings": findings,
            "note": "single_value: only one group, so a cross join can't be told apart (its filter is still tested)"}


def source_info(**paths: str | None) -> dict[str, Any]:
    """Which scope and export an output was made from: file name and a short content hash, so outputs made
    from different exports (a table replaced in between) can be told apart. Names only, never content."""
    out: dict[str, Any] = {}
    for key, path in paths.items():
        if not path:
            continue
        try:
            with open(path, "rb") as f:
                digest = hashlib.sha256(f.read()).hexdigest()[:12]
        except OSError:
            digest = None
        out[key] = {"file": os.path.basename(path), "sha": digest}
    return out


def _relationship_rows(export: dict, rename: dict[str, str]) -> dict[tuple[str, str], dict[str, dict]]:
    """(parent, child) -> {relationship table: {type, status}}, names lower case and passed through `rename`. A pair
    can be declared on several tables, and each is a path of its own."""
    model, ids = _export_model(export) or {}, _object_ids(export)
    hier = model.get("hierarchy") or {}
    found: list[Any] = list(hier.get("relationships") or []) if isinstance(hier, dict) else []
    for a in model.get("attributes") or []:
        rr = a.get("relationships")
        found += (rr.get("relationships") if isinstance(rr, dict) else rr) or []
    out: dict[tuple[str, str], dict[str, dict]] = {}
    for r in found:
        if not isinstance(r, dict):
            continue
        p, c = _ref_name(r.get("parent"), ids), _ref_name(r.get("child"), ids)
        if p and c:
            out.setdefault((rename.get(p, p), rename.get(c, c)), {})[_ref_name(r.get("relationshipTable"), {})] = {
                "type": str(r.get("relationshipType") or r.get("type") or ""),
                "status": str(r.get("relationshipStatus") or r.get("status") or "")}
    return out


def _model_tables(export: dict) -> dict[str, dict[str, Any]]:
    """Table object id -> {name, columns (lower case)}."""
    out: dict[str, dict[str, Any]] = {}
    for t in (_export_model(export) or {}).get("tables") or []:
        info = t.get("information") or {}
        cols = (t.get("physicalTable") or {}).get("columns") or []
        out[str(info.get("objectId") or info.get("name") or "")] = {
            "name": str(info.get("name") or ""),
            "columns": {str(c.get("columnName") or (c.get("information") or {}).get("name") or "").casefold() for c in cols}}
    return out


def _table_readers(export: dict, table_id: str) -> dict[str, dict[str, Any]]:
    """Attributes and fact metrics that read a table: object id -> {name, kind, parts: {part: column as written}}. A part is a
    form of the attribute, or the metric's fact. A formula counts as a column of its own text."""
    model = _export_model(export) or {}
    out: dict[str, dict[str, Any]] = {}
    for key, kind in (("attributes", "attribute"), ("factMetrics", "fact metric")):
        for o in model.get(key) or []:
            info = o.get("information") or {}
            sources = (o.get("forms") or []) if kind == "attribute" else [o.get("fact") or {}]
            for s in sources:
                for e in s.get("expressions") or []:
                    if any(str(x.get("objectId") or x.get("name") or "") == table_id for x in e.get("tables") or []):
                        text = str((e.get("expression") or {}).get("text") or "")
                        row = out.setdefault(str(info.get("objectId") or info.get("name")),
                                             {"name": str(info.get("name") or ""), "kind": kind, "parts": {}})
                        row["parts"][str(s.get("name") or s.get("id") or "").casefold()] = _plain_column(text) or text
    return out


def _find_table(export: dict, name: str) -> str | None:
    """A table's object id by its name, with or without the file's extension."""
    tables = _model_tables(export)
    exact = [i for i, x in tables.items() if x["name"].casefold() == str(name).strip().casefold()]
    loose = [i for i, x in tables.items() if _table_key(x["name"]) == _table_key(name)]
    return exact[0] if len(exact) == 1 else loose[0] if len(loose) == 1 else None


def reload_facts(export: dict | None, table: str) -> dict[str, Any] | None:
    """What a table has to take over from the one it replaces: which object reads each column, the relationships declared on
    the table, and the attributes that use it as their lookup. None when the export doesn't hold the table."""
    tid = _find_table(export, table) if export else None
    if not export or tid is None:
        return None
    name = _model_tables(export)[tid]["name"]
    readers = _table_readers(export, tid)
    shown = {str((a.get("information") or {}).get("name") or "").lower(): str((a.get("information") or {}).get("name") or "")
             for a in (_export_model(export) or {}).get("attributes") or []}
    return {"table": name,
            "columns": sorted({(col, r["kind"], r["name"]) for r in readers.values() for col in r["parts"].values()},
                              key=lambda x: (x[0].casefold(), x[2].casefold())),
            "relationships": [{"parent": shown.get(p, p), "child": shown.get(c, c), "type": on[name.lower()]["type"]}
                              for (p, c), on in sorted(_relationship_rows(export, {}).items()) if name.lower() in on],
            "lookup_of": sorted(str((a.get("information") or {}).get("name")) for a in (_export_model(export) or {}).get("attributes") or []
                                if str((a.get("attributeLookupTable") or {}).get("objectId") or "") == tid)}


TABLE_UNTOUCHED = "the same table is there and nothing in its place"


def replaced_table(before: dict, after: dict, name: str) -> dict[str, Any]:
    """Whether another table took the place of a model's table, whole: every attribute form and fact metric that read the old
    one reads the other, no second object was made for them, the old one is deleted. The other table can come from a file or a
    data source, name its columns differently, or have been in the model before. `problems` say what is missing. A table that is
    still there with nothing in its place can't be judged from the exports (its data replaced in place, or nothing done):
    `unclear`."""
    old = _find_table(before, name)
    if old is None:
        return {"table": name, "problems": [], "unclear": "the export from before has no such table"}
    was, now = _model_tables(before), _model_tables(after)
    readers = _table_readers(before, old)
    read = {str(c).casefold() for r in readers.values() for c in r["parts"].values()}
    reads_now = {i: _table_readers(after, i) for i in now if i != old}
    new = [i for i in reads_now if i not in was and (read & now[i]["columns"] or set(readers) & set(reads_now[i]))]
    heirs = new or ([i for i in reads_now if set(readers) & set(reads_now[i])] if old not in now else [])
    heirs.sort(key=lambda i: -len(set(readers) & set(reads_now[i])))
    out: dict[str, Any] = {"table": was[old]["name"], "by": [now[i]["name"] for i in heirs], "problems": []}
    if not heirs:
        if old in now:
            out["unclear"] = f"{TABLE_UNTOUCHED}: only its values can show whether its data was replaced"
        else:
            out["problems"].append(f"'{was[old]['name']}' is gone and nothing reads another table in its place")
        return out
    for oid, r in readers.items():
        taken = {part for i in heirs for part in (reads_now[i].get(oid) or {"parts": {}})["parts"]}
        left = [col for part, col in sorted(r["parts"].items()) if part not in taken]
        if left:
            out["problems"].append(f"{r['kind']} '{r['name']}' read {', '.join(left)} from the old table and nothing from the new one")
    known = {str((o.get("information") or {}).get("objectId")) for k in ("attributes", "factMetrics")
             for o in (_export_model(before) or {}).get(k) or []}
    for oid, r in ((oid, r) for i in heirs for oid, r in reads_now[i].items()):
        again = sorted({c for c in r["parts"].values() if c.casefold() in read})
        if oid not in known and again:
            out["problems"].append(f"{r['kind']} '{r['name']}' is new and reads {', '.join(again)}, a column that already had one: "
                                   f"map the column to the old one and delete '{r['name']}'")
    if old in now:
        out["problems"].append(f"the old table '{was[old]['name']}' is still in the model: delete it once the rest is mapped")
    return out


def relationship_diff(before: dict, after: dict, expected: dict | None = None) -> dict[str, Any]:
    """What a change did to a model's relationships, lookup tables and attributes, from an export before and one after,
    with the action that restores each lost relationship. Names follow object ids, so a rename loses nothing.

    `expected` is what the plan meant to change (plan's specs/expected_phase_<n>.json): `merged` [{removed, into}],
    `removed`, `retyped` and `added` [{parent, child, ...}], `lookups` [attribute], `replaced` [a table another one takes the
    place of]. Those go under `planned`; what is left in lost, type_changed, lookup_changed and attributes_lost was not asked for.
    `not_applied` lists planned changes the export after doesn't show (a step skipped); `replaced` says whether each
    replacement is whole."""
    exp = expected or {}

    def low(x: Any) -> str:
        return str(x or "").strip().lower()

    ids_b, ids_a = _object_ids(before), _object_ids(after)
    rename = {n: ids_a[i] for i, n in ids_b.items() if i in ids_a and ids_a[i] != n}
    attrs = [{str((x.get("information") or {}).get("name") or "").lower(): x
              for x in (_export_model(d) or {}).get("attributes") or []} for d in (before, after)]
    attrs[0] = {rename.get(n, n): x for n, x in attrs[0].items()}
    into = {low(x.get("removed")): low(x.get("into")) for x in exp.get("merged") or []
            if low(x.get("removed")) not in attrs[1]}
    b, a = _relationship_rows(before, rename), _relationship_rows(after, {})
    planned: dict[str, list] = {k: [] for k in ("merged", "carried", "removed", "added", "type_changed", "lookup_changed")}
    not_applied: list[str] = []
    lost, retyped, status, moved_table = [], [], [], []
    for x in exp.get("merged") or []:
        if low(x.get("removed")) in attrs[1]:
            not_applied.append(f"'{x.get('removed')}' is still in the model (merge into '{x.get('into')}')")
        elif low(x.get("removed")) in attrs[0]:
            planned["merged"].append(x)
    to_remove = {(low(x.get("parent")), low(x.get("child"))) for x in exp.get("removed") or []}
    to_retype = {(low(x.get("parent")), low(x.get("child"))): low(x.get("type")) for x in exp.get("retyped") or []}
    to_add = {(low(x.get("parent")), low(x.get("child"))) for x in exp.get("added") or []}
    not_applied += [f"{p} -> {c} is not declared (the plan adds it)" for p, c in sorted(to_add - set(a) - to_retype.keys())]
    not_applied += [f"{p} -> {c} is still declared (its removal is planned)" for p, c in sorted(to_remove & set(a))]
    not_applied += [f"{p} -> {c} is not {typ}" for (p, c), typ in sorted(to_retype.items())
                    if not any(v["type"] == typ for v in (a.get((p, c)) or {}).values())]
    for (p, c), tables in sorted(b.items()):
        key = (into.get(p, p), into.get(c, c))
        now = a.get(key) or {}
        if key[0] == key[1]:
            continue                        # the link between two attributes that are one now
        gone = [x for x in tables if x not in now]
        new = [x for x in now if x not in (b.get(key) or {})] if key == (p, c) else []
        for i, x in enumerate(gone):
            row = {"parent": p, "child": c, "type": tables[x]["type"], **({"table": x} if x else {})}
            if (p, c) in to_remove:
                planned["removed"].append(row)
            elif i < len(new):              # the same pair on a table that wasn't there: a reloaded or replaced table
                moved_table.append({"parent": p, "child": c, "before": x, "after": new[i]})
            else:
                lost.append(row)
        for x in sorted(set(tables) & set(now)):
            if key != (p, c):
                planned["carried"].append({"parent": p, "child": c, "now": f"{key[0]} -> {key[1]}"})
            elif tables[x]["type"] and now[x]["type"] and tables[x]["type"] != now[x]["type"]:
                row = {"parent": p, "child": c, "before": tables[x]["type"], "after": now[x]["type"]}
                (planned["type_changed"] if to_retype.get(key) == now[x]["type"] else retyped).append(row)
            # Mosaic marks one "invalid" at the next Studio publish, and an export taken right after a REST write
            # has no status yet
            if key == (p, c) and tables[x]["status"] != now[x]["status"]:
                status.append({"parent": p, "child": c, "before": tables[x]["status"] or None,
                               "after": now[x]["status"] or None})
    restore = []
    for r in lost:
        spec = _lost_relationship_spec(after, {"parent": into.get(r["parent"], r["parent"]),
                                               "child": into.get(r["child"], r["child"])}, r.get("type"))
        if spec:
            restore.append(_relationship_action({**spec, "table": spec["table"] or r.get("table") or ""}))
    lookups = [{n: str((x.get("attributeLookupTable") or {}).get("name") or "") for n, x in d.items()} for d in attrs]
    moved = [{"attribute": n, "before": lookups[0][n], "after": lookups[1][n]} for n in sorted(lookups[0])
             if n in lookups[1] and lookups[0][n] != lookups[1][n]]
    meant = {low(ids_a.get(str(x)) or x) for x in exp.get("lookups") or []}   # a name or an object id
    replaced = [replaced_table(before, after, str(x)) for x in exp.get("replaced") or []]
    meant |= {x["attribute"] for x in moved for y in replaced if x["before"] == y["table"] and x["after"] in (y.get("by") or [])}
    planned["lookup_changed"] = [x for x in moved if x["attribute"] in meant]
    flat_b, flat_a = ({(p, c, x) for (p, c), ts in d.items() for x in ts} for d in (b, a))
    added = [{"parent": p, "child": c, **{k: v for k, v in a[(p, c)][x].items() if v}, **({"table": x} if x else {})}
             for p, c, x in sorted(flat_a - flat_b)
             if not any(m["parent"] == p and m["child"] == c and m["after"] == x for m in moved_table)
             and not any(m["now"] == f"{p} -> {c}" for m in planned["carried"])]
    planned["added"] = [x for x in added if (x["parent"], x["child"]) in to_add]
    added = [x for x in added if x not in planned["added"]]
    out = {"before": len(flat_b), "after": len(flat_a), "lost": lost, "added": added, "type_changed": retyped,
           "status_changed": status, "restore_actions": restore,
           "lookup_changed": [x for x in moved if x["attribute"] not in meant],
           "attributes_lost": sorted(n for n in attrs[0] if n not in attrs[1] and n not in into)}
    if moved_table:
        out["table_changed"] = moved_table
    if replaced:
        out["replaced"] = replaced
    # Mosaic marks a relationship invalid at a Studio publish, and nothing else says so
    invalid = [{**{k: r[k] for k in ("parent", "child")}, "planned_change": (r["parent"], r["child"]) in {*to_retype, *to_add}}
               for r in status if str(r["after"] or "").lower() == "invalid"]
    invalid += [{"parent": r["parent"], "child": r["child"], "planned_change": (r["parent"], r["child"]) in to_add}
                for r in (*added, *planned["added"]) if str(r.get("status") or "").lower() == "invalid"]
    if invalid:
        out["turned_invalid"] = invalid
    was, now_set = model_settings(before), model_settings(after)
    if was != now_set:
        out["settings_changed"] = [{"setting": k, "before": was.get(k), "after": now_set.get(k)}
                                   for k in MODEL_SETTINGS if was.get(k) != now_set.get(k)]
    if expected is not None:
        out["planned"], out["not_applied"] = {k: v for k, v in planned.items() if v}, not_applied
    return out


def merge_findings(doc: dict, new: list[dict]) -> dict[str, Any]:
    """Add findings from references / join-paths. A finding already there keeps its status and decision once
    the user answered it (only its evidence is refreshed); one still proposed takes the new evidence,
    recommendation, proposed actions and checks. Returns what was added and what was already there."""
    have = {f.get("id"): f for f in doc.setdefault("findings", [])}
    added, kept = [], []
    for f in new:
        old = have.get(f["id"])
        if old is None:
            doc["findings"].append(f)
            have[f["id"]] = f       # two checks can raise the same one
            added.append(f["id"])
        else:
            old["evidence"] = f["evidence"]
            if (old.get("status") or "proposed") == "proposed":
                for k in ("recommendation", "actions", "checks", "impact", "title"):
                    if k in f:
                        old[k] = f[k]
            kept.append({"id": f["id"], "status": old.get("status")})
    return {"added": added, "already_there": kept}


# ── lookup tables ────────────────────────────────────────────────────────────────────────────

_CODE_NAME = re.compile(r"\b(code|status|type|indicator|flag|channel|method|purpose|program|class|category|"
                        r"reason|plan|source|grade|tier|segment)\b", re.I)
_PERIOD_NAME = re.compile(r"\b(month|period|date|week|quarter|snapshot|as of)\b", re.I)
_YES_NO = {"y", "n", "yes", "no", "true", "false", "0", "1", "u", "unknown", ""}


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "lookup"


def _has_description_sibling(name: str, names: list[str]) -> bool:
    base = _form_base(name).lower()
    stem = re.sub(r"\b(code|id|indicator|flag)\b", "", base).strip()
    for other in names:
        o = other.lower()
        if o == name.lower():
            continue
        if _form_base(o) == base and any(w in o for w in ("description", "desc", "name", "label")):
            return True
        # "status description" describes "status code"; "status bucket__desc" describes the bucket, not the code
        if stem and re.fullmatch(rf"{re.escape(stem)}\s*(\(|__)?\s*(description|desc|name|label)\)?", o):
            return True
    return False


def _entity_table_suggestion(relationships: dict) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    static = (relationships.get("suggestions") or {}).get("entity_level_attributes") or []
    if len(static) >= 5:
        out.append({"id": "L-entity", "kind": "entity_table", "attribute": relationships.get("entity"),
                    "reason": f"{len(static)} attributes are fixed per entity but repeat on every fact row; "
                              "an entity table is optional — recommend it only if it fixes a question "
                              "(counts, once-per-entity amounts) or the fact is large",
                    "columns": [relationships.get("entity")] + static[:50]})
    return out


_CODE_TOKEN = re.compile(r"^[A-Z0-9][A-Z0-9_\-./+]{0,9}$")


def looks_like_codes(values: list[str], description: str = "") -> bool:
    """Values that need a lookup to be read: short tokens (up to 4 characters, digits or upper case: "01",
    "XX", "RA", "P"), or values explained only in the description text. Words ("High", "Prepaid", "REO sale")
    are readable, and longer tokens ("19DNA1", "PREPAID") are names or identifiers analysts already use."""
    vals = [str(v).strip() for v in values if str(v).strip()]
    if not vals:
        return False
    if all(len(v) <= 2 or (len(v) <= 4 and (v.isupper() or any(ch.isdigit() for ch in v))) for v in vals):
        return True
    return bool(re.search(r"\b\w{1,4}\s*[=:]\s*\w", description or ""))   # "01 = current, 02 = 30 days"


_DESC_FORM = re.compile(r"\b(desc|description|label|name|text)\b", re.I)


def _export_model(export: dict | None) -> dict | None:
    m = (export or {}).get("model")
    return (m[0] if m else None) if isinstance(m, list) else m


def _plain_column(text: str) -> str:
    """The physical column a form's expression is, '' for a formula: exports write [Column Name] or COLUMN_NAME."""
    m = re.fullmatch(r"\[([^\[\]]+)\]|([A-Za-z_][\w$#]*)", (text or "").strip())
    return (m.group(1) or m.group(2)) if m else ""


def export_forms(scope: dict, export: dict | None) -> dict[str, dict[str, Any]]:
    """Per connector attribute: its table, and each form with its physical column, whether the connector lists
    it, and the name to query it by. The connector shows a key form as the attribute and other forms as
    '<attribute>__<form>' or '<attribute> (<form>)'; a form listed by neither is hidden from analysts (it can
    still be queried as '<attribute> (<form>)')."""
    model = _export_model(export)
    if not model:
        return {}
    listed = {a["name"].casefold() for a in scope.get("attributes") or []}
    out: dict[str, dict[str, Any]] = {}
    for a in model.get("attributes") or []:
        mname = str((a.get("information") or {}).get("name") or "")
        cname = mname.lower()
        # the connector may list an attribute only through its forms ("<attribute> (id)", "<attribute>__<form>")
        if cname.casefold() not in listed and not any(n.startswith(cname.casefold() + " (") or
                                                       n.startswith(cname.casefold() + "__") for n in listed):
            continue
        key_id = (a.get("keyForm") or {}).get("id")
        forms, tables = [], []
        for f in a.get("forms") or []:
            by_table: dict[str, str] = {}   # a form can read a column in several tables (the fact and a lookup)
            for e in f.get("expressions") or []:
                et = (e.get("expression") or {}).get("text") or ""
                ecol = _plain_column(et)
                for t in e.get("tables") or []:
                    if t.get("name"):
                        tables.append(str(t["name"]))
                        if ecol:
                            by_table.setdefault(str(t["name"]), ecol)
            text = ((f.get("expressions") or [{}])[0].get("expression") or {}).get("text") or ""
            col = _plain_column(text)
            fname = str(f.get("name") or "").lower()
            is_key = f.get("id") == key_id
            cands = ([cname, f"{cname} ({fname})", f"{cname}__{fname}", f"{cname} (id)", f"{cname}__id"] if is_key
                     else [f"{cname}__{fname}", f"{cname} ({fname})"])
            visible = next((c for c in cands if c.casefold() in listed), None)
            forms.append({"form": f.get("name"), "category": f.get("category"), "column": col, "key": is_key,
                          "columns_by_table": by_table,
                          "visible": bool(visible), "query_as": visible or f"{cname} ({fname})",
                          "describes": not is_key and bool(_DESC_FORM.search(f"{f.get('name')} {f.get('category')}"))})
        out[cname] = {"table": (a.get("attributeLookupTable") or {}).get("name"), "forms": forms,
                      "tables": list(dict.fromkeys(tables))}
    return out


def hidden_forms(scope: dict, export: dict | None) -> list[dict[str, Any]]:
    """Forms the model has but the connector doesn't list (get_semantics omits them, so analysts and agents never
    see them). A label hidden this way looks like a missing description. A hidden key form is the worse case:
    analysts can't filter or group on the codes the glossary uses."""
    return [{"attribute": n, "form": f["form"], "category": f["category"], "query_as": f["query_as"], "key": f["key"]}
            for n, a in export_forms(scope, export).items() for f in a["forms"] if not f["visible"]]


def existing_lookup_tables(scope: dict, *, relationships: dict | None = None, probes: dict | None = None,
                           export: dict | None = None) -> dict[str, dict[str, Any]]:
    """Lookup and mapping tables the model already has: {table: {attributes, key, columns, source, evidence}}.
    From a model export (definitive: each attribute's lookup table, the fact tables being those its fact
    metrics read), else inferred: attributes that list values with no fact rows (probe), grouped by the
    parent-child relationships between them (relationships). The key is the most detailed attribute: one that
    determines the others in its table."""
    names = {a["name"].casefold(): a["name"] for a in scope.get("attributes") or []}
    edges = [(str(r["child"]), str(r["parent"])) for r in ((relationships or {}).get("suggestions") or {})
             .get("parent_child") or []]
    groups: dict[str, dict[str, Any]] = {}
    model = _export_model(export)
    forms = export_forms(scope, export)
    conn: dict[str, str] = {}   # attribute -> the name the connector answers it by
    if model:
        tables = {(t.get("information") or {}).get("name"): t for t in model.get("tables") or []}
        fact_tables = {str(tb.get("name")) for fm in model.get("factMetrics") or []
                       for e in (fm.get("fact") or fm).get("expressions") or [] for tb in e.get("tables") or []}
        by_table: dict[str, list[str]] = {}
        declared: dict[str, str] = {}
        for a in model.get("attributes") or []:
            t = (a.get("attributeLookupTable") or {}).get("name")
            raw = str((a.get("information") or {}).get("name") or "").casefold()
            n = names.get(raw) or (raw if raw in forms else None)
            if not n:
                continue
            # the connector may list it only through a form ("zero balance__code"): profiles, relationships and
            # queries use that name
            key_form = next((f for f in (forms.get(n.lower()) or {}).get("forms", []) if f["key"]), None)
            conn[n] = n if n.casefold() in names else (key_form["query_as"] if key_form else n)
            if t:
                declared[n] = t
                by_table.setdefault(t, []).append(n)
        if not fact_tables and by_table:   # no metrics read in the export: the table most attributes use is the fact
            fact_tables = {max(by_table, key=lambda t: len(by_table[t]))}
        # an attribute also belongs to every other table its forms read: the attribute that joins a mapping table
        # to the fact often has the fact as its lookup table, and a description table may be set on no attribute
        for n in list(conn):
            for t in (forms.get(n.lower()) or {}).get("tables", []):
                if t not in fact_tables and n not in by_table.setdefault(t, []):
                    by_table[t].append(n)
        for t, attrs in by_table.items():
            if t in fact_tables:
                continue
            cols = [c.get("columnName") or (c.get("information") or {}).get("name")
                    for c in ((tables.get(t) or {}).get("physicalTable") or {}).get("columns") or []]
            read_as: dict[str, str] = {}
            for n in attrs:   # a column read by several forms: prefer one the connector lists, else the first
                for f in (forms.get(n.lower()) or {}).get("forms", []):
                    col = (f.get("columns_by_table") or {}).get(t) or ("" if f.get("columns_by_table") else f["column"])
                    if col and (col not in read_as or f["visible"] and not read_as.get("_v_" + col)):
                        read_as[col] = f["query_as"]
                        if f["visible"]:
                            read_as["_v_" + col] = "1"
            read_as = {k: v for k, v in read_as.items() if not k.startswith("_v_")}
            groups[t] = {"attributes": attrs, "columns": [c for c in cols if c], "source": "model export",
                         "read_as": read_as, "connector_names": {n: conn.get(n, n) for n in attrs},
                         "declared": [n for n in attrs if declared.get(n) == t],
                         # attributes whose forms read the fact too: the columns that join the table to the fact
                         "joins_fact": [n for n in attrs if set((forms.get(n.lower()) or {}).get("tables", []))
                                        & fact_tables],
                         "described": [n for n in attrs if any(f["describes"] for f in (forms.get(n.lower()) or {})
                                                               .get("forms", []))],
                         "evidence": ["each attribute's lookup table in the model export"]}
    else:
        lookup_only = {a["name"]: a.get("lookup_only_values") or [] for a in (probes or {}).get("attributes") or []
                       if a.get("lookup_only_values")}
        members = set(lookup_only)
        for c, p in edges:   # a parent or child of a lookup-only attribute is in the same table, as a rule
            if c in members or p in members:
                members |= {c, p}
        seen: set[str] = set()
        for start in sorted(members):
            if start in seen:
                continue
            comp, todo = set(), [start]
            while todo:
                x = todo.pop()
                if x in comp:
                    continue
                comp.add(x)
                todo += [p for c, p in edges if c == x and p in members] + [c for c, p in edges if p == x and c in members]
            seen |= comp
            ev = [f"'{n}' lists {len(lookup_only[n])} value(s) with no fact rows" for n in sorted(comp) if n in lookup_only]
            ev += [f"'{c}' determines '{p}'" for c, p in edges if c in comp and p in comp]
            groups[f"<inferred: {start}>"] = {"attributes": sorted(comp), "columns": [], "source": "inferred",
                                              "evidence": ev}
    prof = {a["name"]: _distinct(a) or 0 for a in scope.get("attributes") or []}
    for g in groups.values():
        attrs = g["attributes"]
        cn = g.get("connector_names") or {}
        back = {cn.get(n, n): n for n in attrs}
        pairs = [(back.get(c, c), back.get(p, p)) for c, p in edges]
        parents = {p for c, p in pairs if c in attrs and p in attrs}
        children = [a for a in attrs if a not in parents]
        # the key is the column that joins the fact (export), else the most detailed attribute
        pool = [a for a in (children or attrs) if a in (g.get("joins_fact") or [])] or g.get("joins_fact") \
            or children or attrs
        g["key"] = max(pool, key=lambda n: prof.get(cn.get(n, n), 0))
        g["determined"] = [a for a in attrs if a != g["key"]]
    return groups


_PERIOD_PREFERRED = re.compile(r"\b(period|reporting|snapshot|as of|activity|month)\b", re.I)
PERIOD_EVENT_SHARE = 0.9      # at least this share of entities with one period: an event date, not a snapshot period
PERIOD_ROWS_TOLERANCE = 1.01  # rows per entity and period up to here: one each (a snapshot at the entity's grain)
PERIOD_SNAPSHOT_AVG = 1.5     # at least this many periods per entity on average: a snapshot period


def dated_attributes(scope: dict) -> set[str]:
    """Attributes that hold dates: typed, or stored as a number or text. A time attribute is read by its id form; its
    start and label forms are left out."""
    attrs = scope.get("attributes") or []
    forms = {c["name"]: form_alias(c["name"].lower()).endswith("__id")
             for cols in time_attribute_columns(attrs).values() for c in cols}
    return {a["name"] for a in attrs
            if forms.get(a["name"], (a.get("type") or "").lower() in ("date", "timestamp") or looks_like_stored_date(a))}


def guess_period(scope: dict, among: list[str] | None = None, own: set[str] | None = None) -> str:
    """The attribute most likely to be the model's period: a date (or a number or text holding one) whose name
    says period, date, month..., preferring reporting / snapshot / as-of names, then (with `own`) the fact's own
    dates over those it reaches through another table, then the most values. With several facts, the anchor
    fact's period (`among`: one fact's dates)."""
    if among is None and len(scope.get("facts") or []) > 1 and scope.get("reach"):
        anchor = (scope.get("anchor") or {}).get("metric")
        main = next((f for f in scope["facts"] if anchor in (f.get("metrics") or [])), scope["facts"][0])
        if main.get("period"):
            return str(main["period"])
        among = [a["name"] for a in scope.get("attributes") or [] if reach_of(scope, a["name"], main["table"]) != "not_reached"]
    dates = dated_attributes(scope)
    dated = [a for a in scope.get("attributes") or [] if a["name"] in dates
             and _PERIOD_NAME.search(_words(a["name"])) and (_distinct(a) or 0) >= 2
             and (among is None or a["name"] in among)]
    if not dated:
        return ""
    return max(dated, key=lambda a: (bool(_PERIOD_PREFERRED.search(_words(a["name"]))), a["name"] in (own or ()),
                                     _distinct(a) or 0))["name"]


def period_date(value: Any) -> datetime.date | None:
    """The first day of a period value as the connector shows it: 2026-12-01, 2026-12-01 00:00:00, 202612,
    20261215, 2026-12, 2026. None when it isn't one."""
    text = _plain_number(value)
    m = re.match(r"^(\d{4})(?:-?(\d{2})(?:-?(\d{2}))?)?(?:[ T].*)?$", text)
    if not m:
        return None
    try:
        return datetime.date(int(m.group(1)), int(m.group(2) or 1), int(m.group(3) or 1))
    except ValueError:
        return None


def run_date(scope: dict) -> datetime.date:
    """The day the scope was read (its 'generated' date): periods after it are planned, not observed."""
    try:
        return datetime.date.fromisoformat(str(scope.get("generated") or "")[:10])
    except ValueError:
        return datetime.date.today()


def latest_observed(values: list[Any], scope: dict) -> tuple[Any, list[Any]]:
    """(the latest period value not after the run date, the values after it). A future period (a plan, a
    forecast, a scheduled start or end) is never 'latest'. Values that aren't dates compare as given."""
    if not values:
        return None, []
    today = run_date(scope)
    dated = [(v, period_date(v)) for v in values]
    if any(d is None for _, d in dated):
        return max(values, key=lambda v: str(v)), []
    future = [v for v, d in dated if d and d > today]
    past = [(v, d) for v, d in dated if d and d <= today]
    return (max(past, key=lambda x: x[1])[0] if past else None), future


def period_kind(scope: dict, attribute: str) -> str:
    """'snapshot', 'event', 'mixed' or 'unknown' for the period attribute scope tested (scope.json 'period')."""
    p = scope.get("period") or {}
    return str(p.get("kind") or "unknown") if attribute and p.get("attribute") == attribute else "unknown"


def period_profile(runner: Runner, project: str, model: str, scope: dict, where: str = "") -> dict[str, Any] | None:
    """Is the period a snapshot period (each entity repeats across periods: balances, inventory, status) or an
    event date (one period per entity: an order, a start, a shipment)? Counted on the fact: distinct periods per
    entity, rows read through the anchor metric. A 'latest period' only means something for a snapshot. Also
    reports periods after the run date (plans, forecasts), which are never 'latest'."""
    attribute = guess_period(scope)
    if not attribute:
        return None
    prof = next((a.get("profile") or {} for a in scope.get("attributes") or [] if a["name"] == attribute), {})
    latest, future = latest_observed([v for v in (prof.get("values") or []) if not _blank(v)], scope)
    out: dict[str, Any] = {"attribute": attribute, "kind": "unknown", "run_date": run_date(scope).isoformat()}
    largest = period_date(prof.get("max"))
    if largest and largest > run_date(scope):
        out["after_run_date"] = {"largest": prof.get("max"), "values": future[:20],
                                 "note": "periods after the run date are planned or forecast, not observed: "
                                         "never the 'latest' period"}
    if latest is not None and prof.get("values"):
        out["latest_observed"] = latest
    entity, anchor = guess_entity(scope), (scope.get("anchor") or {}).get("metric")
    main = next((f for f in scope.get("facts") or [] if anchor in (f.get("metrics") or [])), None)
    if len(scope.get("facts") or []) > 1 and main and main.get("row_id"):
        # several facts: the model-wide entity repeats across periods in any fact; a row id decides it for the
        # anchor's own fact (one period per row: an event table). Never a date: it has one period by construction
        row = next((a for a in scope.get("attributes") or [] if a["name"] == main["row_id"]), {"name": main["row_id"]})
        if not str(row.get("type") or "").lower().startswith(("date", "timestamp")) and \
                not _TIME_FORM.match(row["name"]) and row["name"] not in (main.get("dates") or []):
            entity = row["name"]
    if not entity or entity == attribute or not anchor:
        out["note"] = "no entity or anchor metric to test it with"
        return out
    E, T, A = quote_ident(entity), quote_ident(attribute), quote_ident(anchor)
    clause = f" WHERE {where}" if where else ""
    sql = (f"SELECT CAST(COUNT(*) AS VARCHAR) AS entities, "  # nosec B608  # identifiers are quoted; the connector is read-only
           f"CAST(SUM(CASE WHEN p_ = 1 THEN 1 ELSE 0 END) AS VARCHAR) AS one_period, "
           f"CAST(AVG(CAST(p_ AS DOUBLE)) AS VARCHAR) AS avg_periods FROM (SELECT e_, COUNT(*) AS p_ FROM "
           f"(SELECT {E} AS e_, {T} AS t_, COUNT({A}) AS r_ FROM {quote_model(model)}{clause} GROUP BY 1, 2) x "
           f"WHERE r_ > 0 GROUP BY e_) y")
    try:
        parsed = parse_query_result(runner.call("query", {"project": project, "query": sql}))
    except PendingReply:
        out["note"] = "pending: the per-entity query has no saved reply yet"
        return out
    row = (parsed.get("rows") or [{}])[0] if parsed.get("ok") else {}
    n, one, avg = _num(row.get("entities")), _num(row.get("one_period")), _num(row.get("avg_periods"))
    if not n:
        out["note"] = f"the per-entity query failed: {parsed.get('error') or 'no rows'}"
        return out
    share = (one or 0) / n
    kind = "event" if share >= PERIOD_EVENT_SHARE else "snapshot" if (avg or 0) >= PERIOD_SNAPSHOT_AVG else "mixed"
    # a snapshot holds one row per entity and period. More rows than that: the entity repeats for another reason
    # (it has several events), or the snapshot is kept at a finer grain. No row id to tell which
    rows, keyed_on_row = _num(((scope.get("anchor") or {}).get("counts") or {}).get(anchor)), entity == (main or {}).get("row_id")
    per_period = rows / (n * avg) if kind == "snapshot" and rows and avg and not where and not keyed_on_row else None
    if per_period and per_period > PERIOD_ROWS_TOLERANCE:
        kind = "mixed"
        out["rows_per_entity_and_period"] = round(per_period, 3)
    out.update({"kind": kind, "entity": entity, "entities": n, "one_period_share": round(share, 4),
                "avg_periods_per_entity": avg,
                "note": {"event": "one period per entity: an event date. Time attributes give its calendar; a "
                                  "latest-period flag would mean nothing",
                         "snapshot": "entities repeat across periods: a snapshot. 'Latest' is the latest observed "
                                     "period",
                         "mixed": (f"entities repeat across periods, but with {per_period:.2f} rows per entity and "
                                   f"period: events, or a snapshot at a finer grain. No latest-period flag unless it "
                                   f"is a snapshot") if per_period and kind == "mixed" else
                                  "neither clearly a snapshot nor an event date: check before adding a "
                                  "latest-period flag"}[kind]})
    return out


def lookup_suggestions(scope: dict, *, period: str = "", max_code_values: int = 200,
                       relationships: dict | None = None, time_attributes: bool = True,
                       probes: dict | None = None, export: dict | None = None) -> list[dict[str, Any]]:
    """Lookups and calendar parents. Existing lookup or mapping tables (from a model export, else inferred from
    the probe's lookup-only values and the relationships) are extended rather than duplicated: one CSV per table,
    keyed on its most detailed code, carrying the existing columns plus descriptions. Calendar parents (year, quarter, month) come from time attributes on a date
    (converting a number stored as a date first); with time_attributes=False they come from lookup CSVs instead,
    the fallback when a column can't be converted."""
    attrs = scope.get("attributes") or []
    names = [a["name"] for a in attrs]
    out: list[dict[str, Any]] = []
    existing = existing_lookup_tables(scope, relationships=relationships, probes=probes, export=export)
    in_table: dict[str, str] = {}
    for t, g in existing.items():   # an attribute in several tables: its own lookup first
        for n in g["attributes"]:
            for name in {n, (g.get("connector_names") or {}).get(n, n)}:
                if name not in in_table or n in (g.get("declared") or []):
                    in_table[name] = t
    extend: dict[str, list[str]] = {}
    for a in attrs:
        prof = a.get("profile") or {}
        d = prof.get("distinct_values")
        is_text = a.get("type", "").lower() in ("varchar", "char", "string", "text") and not looks_like_stored_date(a)
        is_numeric_code = a.get("type", "").lower() in _NUMERIC and bool(_CODE_NAME.search(_words(a["name"]))) \
            and not looks_like_integer_date(a)
        if not (is_text or is_numeric_code) or not d or d < 2:
            continue
        if d > max_code_values or "__" in a["name"] or _has_description_sibling(a["name"], names):
            continue
        if re.search(r"\b(description|desc|name|label|text)\b", a["name"], re.I):
            continue   # already the readable side
        values = [str(v) for v in prof.get("values") or [] if v is not None]
        if values and {v.lower() for v in values} <= _YES_NO:
            continue   # readable as it is
        if values and not looks_like_codes(values, a.get("description") or ""):
            continue   # words, readable as they are: a missing definition is a description change, not a lookup
        short_codes = bool(values) and all(len(v) <= 4 for v in values)
        if not (_CODE_NAME.search(_words(a["name"])) or short_codes or values):
            continue
        desc = (a.get("description") or "").lower()
        if a["name"] in in_table:   # the model already has its table: extend it, keyed on the most detailed code
            extend.setdefault(in_table[a["name"]], []).append(a["name"])
            continue
        out.append({"id": f"L-{_slug(a['name'])}", "kind": "code_lookup", "attribute": a["name"],
                    "distinct_values": d,
                    "reason": "coded values with no description form or attribute"
                              + ("; the codes are explained only in the description text" if "=" in desc or ":" in desc
                                 else ""),
                    "columns": [a["name"], f"{a['name']} description"],
                    "new_forms": [f"{a['name']} description"], "new_attributes": []})
    for table, coded in extend.items():
        g = existing[table]
        described = set(g.get("described") or [])
        need = [n for n in [g["key"]] + g["determined"] if n in coded and n not in described]
        if not need:
            continue   # every coded attribute of the table already has a description form (maybe hidden)
        from_export = g["source"] == "model export"
        keep = g["columns"] if from_export and g["columns"] else [g["key"]] + g["determined"]
        descs = [f"{n} description" for n in need]
        out.append({"id": f"X-{_slug(g['key'])}", "kind": "extend_lookup", "attribute": g["key"],
                    "table": table, "table_source": g["source"], "evidence": g["evidence"],
                    "keep_columns": keep, "read_as": g.get("read_as") or {c: c for c in keep},
                    "headers": "table columns" if from_export else "connector names",
                    "reason": f"the model already has this table ({g['source']}): add descriptions to it, keyed on its "
                              f"most detailed code '{g['key']}', instead of a new table and a second join"
                              + ("" if from_export else
                                 "; the table and its columns are inferred, and the headers are connector names: "
                                 "export the model (export-model, --model-export) before replacing the table"),
                    "columns": keep + descs, "new_forms": descs, "new_attributes": [],
                    "key_column": next((c for c, v in (g.get("read_as") or {}).items()
                                        if v == (g.get("connector_names") or {}).get(g["key"], g["key"])), keep[0] if keep else g["key"]),
                    "load_format": (load_formats(export).get(_table_key(table)) if from_export else None)})
    lost_by = {a["name"]: [x for x in a.get("issues") or [] if "keeps" in x and "fact rows" in x]
               for a in (probes or {}).get("attributes") or []}
    anchor_of = {a["name"]: a.get("lost_anchor") or a.get("anchor") for a in (probes or {}).get("attributes") or []}
    for n, lost in lost_by.items():
        if lost and n in names:   # rows lost through an attribute's lookup, whether or not it gets a CSV
            g = existing.get(in_table.get(n, ""), {})
            key = g.get("key") if g else None   # the column that joins the fact
            key = (g.get("connector_names") or {}).get(key, key) if key else None
            source = g.get("source") if key and key != n else None
            if (not key or key == n) and export:   # the export names the column its table joins the fact on
                fact = next((f for f in scope.get("facts") or [] if f.get("anchor") == (anchor_of.get(n) or
                             (scope.get("anchor") or {}).get("metric"))), None)
                joined = export_join_key(export, scope, n, fact["table"] if fact else "")
                if joined:
                    key, source = joined, "model export"
            out.append({"id": f"B-{_slug(n)}", "kind": "blank_key", "attribute": n, "rows_lost": lost,
                        **({"anchor": anchor_of[n]} if anchor_of.get(n) else {}),
                        "count_on": key if key and key != n else n,
                        "count_on_source": source,
                        "reason": "the probe saw fact rows lost through this attribute's lookup (often a blank key "
                                  "that no lookup row matches): give blank a code in the source, then a lookup row "
                                  "for it",
                        "columns": [], "new_forms": [], "new_attributes": []})
    for h in hidden_forms(scope, export):
        out.append({"id": f"H-{_slug(h['attribute'])}-{_slug(str(h['form']))}", "kind": "hidden_form",
                    "attribute": h["attribute"], "form": h["form"], "category": h["category"],
                    "query_as": h["query_as"], "key_form": bool(h.get("key")),
                    "reason": f"the model has the {'key ' if h.get('key') else ''}form '{h['form']}' (category "
                              f"{h['category']}) but the connector doesn't list it, so analysts and agents never see it"
                              + ("; it holds the codes, so nobody can filter or group on the codes the glossary and "
                                 "source use" if h.get("key") else "")
                              + f". It should answer as \"{h['query_as']}\" (check with a query). Make it visible "
                                f"instead of adding a column that duplicates it",
                    "action": {"kind": "show_forms", "args": {"attribute": h["attribute"], "forms": [h["form"]]}},
                    "columns": [], "new_forms": [], "new_attributes": []})
    period_attr = period or guess_period(scope)
    # an event date: a 'latest' flag means nothing. Nor is it offered for a period that may be one (scope's note says why)
    event_period = period_kind(scope, period_attr) == "event" or (
        (scope.get("period") or {}).get("attribute") == period_attr and "rows_per_entity_and_period" in scope["period"])
    latest = any("latest" in n.lower() or "current period" in n.lower() for n in names)
    if time_attributes:
        for a in attrs:
            if "__" in a["name"] or (_distinct(a) or 0) < 2:
                continue
            is_date = a.get("type", "").lower() in ("date", "timestamp")
            if not (is_date or looks_like_stored_date(a)) or has_time_attributes(a["name"], attrs):
                continue
            pattern = "" if is_date else date_pattern(a)
            month_grain = pattern == "yyyyMM"
            ef = export_forms(scope, export).get(a["name"].lower()) or {}
            homes = ef.get("tables") or ([ef["table"]] if ef.get("table") else [])
            out.append({"id": f"T-{_slug(a['name'])}", "kind": "time_attributes", "attribute": a["name"],
                        "table": homes[0] if homes else None, "tables": homes,
                        "shared_table_note": (f"the attribute reads {', '.join(repr(h) for h in homes)}: converting its "
                                              f"type changes {'each of these tables' if len(homes) > 1 else 'that table'}, "
                                              f"so check whether other models read the same files") if homes else None,
                        "convert": {"type": "date", "date_format": pattern} if pattern else None,
                        "intervals": ["year", "quarter", "month"] if month_grain or is_date
                        else ["year", "quarter", "month", "day"],
                        "reason": (f"a date stored as {'text' if (a.get('type') or '').lower() in _TEXT_TYPES else 'a number'}: "
                                   "convert it to a date (change_column_type, "
                                   f"date_format {pattern}), then add time attributes" if pattern else
                                   "a date without time attributes") +
                                  " (add_time_attributes): year, quarter and month intervals that group correctly, "
                                  "enable time-intelligence metrics, and need no lookup table",
                        "columns": [], "new_forms": [], "new_attributes": []})
        if period_attr and not latest and not event_period:   # time attributes give the calendar, not "latest"
            out.append({"id": f"L-{_slug(period_attr)}", "kind": "period_lookup", "attribute": period_attr,
                        "reason": "no latest-period flag: point-in-time metrics resolve 'latest' per group without "
                                  "one (calendar parents come from the period's time attributes)",
                        "columns": [period_attr, "latest period flag"],
                        "new_forms": [], "new_attributes": ["latest period flag"]})
        if relationships:
            out += _entity_table_suggestion(relationships)
        return out
    if period_attr and not latest and not event_period:
        out.append({"id": f"L-{_slug(period_attr)}", "kind": "period_lookup", "attribute": period_attr,
                    "reason": "no latest-period flag: point-in-time metrics resolve 'latest' per group without one, "
                              "and calendar parents (year, quarter) need a period table",
                    "columns": [period_attr, "year", "quarter", "month", "latest period flag"],
                    "new_forms": ["month"], "new_attributes": ["year", "quarter", "latest period flag"]})
    # Calendar parents of other dates come from a lookup keyed on the date, not a derived attribute: a lookup
    # is faster at run time and can be replaced without deleting the metrics built on it.
    for a in attrs:
        if a["name"] == period_attr or (_distinct(a) or 0) < 2:
            continue
        if not (a.get("type", "").lower() in ("date", "timestamp") or looks_like_stored_date(a)):
            continue
        year = f"{a['name']} year"
        if any(n.lower() in (year.lower(), f"{a['name']} yr".lower()) for n in names):
            continue
        out.append({"id": f"L-{_slug(a['name'])}", "kind": "date_lookup", "attribute": a["name"],
                    "reason": "no calendar parents: grouping by year or quarter needs a lookup keyed on the date "
                              "(preferred to a derived attribute: faster, and replaceable without deleting the "
                              "metrics built on it)",
                    "columns": [a["name"], year, f"{a['name']} quarter"],
                    "new_forms": [], "new_attributes": [year, f"{a['name']} quarter"]})
    if relationships:
        out += _entity_table_suggestion(relationships)
    return out


def _period_parts(value: str) -> tuple[str, str, str]:
    m = re.match(r"^(\d{4})-?(\d{2})", _plain_number(value))
    if not m:
        return "", "", ""
    year, month = m.group(1), int(m.group(2))
    return year, f"{year}-Q{(month - 1) // 3 + 1}", f"{month:02d}"


# A table's load format, from the export's import settings. Without one, a template is written the safe way: no
# quote character, so a value holding the separator is a problem to fix (rephrase), never quoted.
ASSUMED_LOAD_FORMAT = {"separator": ",", "quote": "", "header": True, "encoding": "utf-8", "assumed": True}


def _table_key(name: Any) -> str:
    n = str(name or "").strip().casefold()
    return re.sub(r"\.(csv|txt|tsv)$", "", n)


def _load_format(opts: dict) -> dict[str, Any]:
    def pick(*keys: str) -> Any:
        for k in keys:
            for kk, v in opts.items():
                if str(kk).casefold() == k.casefold():
                    return v
        return None
    sep = pick("separator", "delimiter", "columnSeparator", "fieldSeparator")
    sep = {"\\t": "\t", "tab": "\t", "comma": ",", "pipe": "|", "semicolon": ";"}.get(str(sep).lower(), sep) \
        if sep is not None else ","
    quote = pick("quote", "quoteChar", "quoteCharacter", "textQualifier")
    header = pick("header", "hasHeader", "firstRowHeader", "firstRowAsHeader")
    if isinstance(header, str):
        header = header.strip().lower() in ("true", "1", "yes")
    enc = pick("encoding", "charset", "fileEncoding")
    return {"separator": str(sep), "quote": "" if quote is None else str(quote),
            "header": True if header is None else bool(header), "encoding": str(enc or "utf-8"),
            "assumed": False, **({"quote_unset": True} if quote is None else {})}


def load_formats(export: dict | None) -> dict[str, dict[str, Any]]:
    """Each table's import settings (separator, quote character, header row, encoding) from the export's pipeline
    (importSource.dataOptions), keyed by table name without its extension. A reload is read with these settings,
    so a template must be written with them."""
    out: dict[str, dict[str, Any]] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            src = node.get("importSource")
            if isinstance(src, dict) and isinstance(src.get("dataOptions"), dict):
                for name in (node.get("name"), (node.get("information") or {}).get("name"), src.get("name"),
                             src.get("fileName"), src.get("file")):
                    if isinstance(name, str) and name:
                        out.setdefault(_table_key(name), _load_format(src["dataOptions"]))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(export)
    return out


def _model_load_format(export: dict | None) -> dict[str, Any]:
    """The format most of the model's tables load with: the one a new table should use too."""
    fmts = list(load_formats(export).values())
    if not fmts:
        return dict(ASSUMED_LOAD_FORMAT)
    keyed = [(f["separator"], f["quote"], f["header"], f["encoding"]) for f in fmts]
    best = max(dict.fromkeys(keyed), key=keyed.count)
    return {"separator": best[0], "quote": best[1], "header": best[2], "encoding": best[3], "assumed": False,
            "from": "the format most of the model's tables use"}


def _codec(name: str) -> str:
    try:
        return codecs.lookup(name).name
    except LookupError:
        return "utf-8"


def _value_problems(value: str, fmt: dict) -> list[str]:
    sep, q = fmt["separator"], fmt.get("quote") or ""
    bad = []
    if "\n" in value or "\r" in value:
        bad.append("a line break")
    if not q:
        if sep in value:
            bad.append(f"the separator {sep!r}")
        if '"' in value:
            bad.append("a double quote (the table has no quote character)")
    return bad


def _write_csv(path: str, header: list[str], rows: list[list[Any]], fmt: dict | None = None) -> list[str]:
    """Write a file in the table's load format. With no quote character nothing is quoted: a value holding the
    separator, a quote or a line break would shift columns on reload, so it is reported, not quoted."""
    fmt = fmt or ASSUMED_LOAD_FORMAT
    sep, q = fmt["separator"], fmt.get("quote") or ""
    problems: list[str] = []
    lines = []
    body = ([header] if fmt.get("header", True) else []) + rows
    for i, r in enumerate(body, 1):
        cells = ["" if v is None else str(v) for v in r]
        for j, c in enumerate(cells):
            bad = _value_problems(c, fmt)
            if bad:
                problems.append(f"line {i}, column '{header[j] if j < len(header) else j}': {c[:40]!r} holds "
                                + " and ".join(bad))
        if q:
            buf = io.StringIO()
            csv.writer(buf, delimiter=sep, quotechar=q, lineterminator="").writerow(cells)
            lines.append(buf.getvalue())
        else:
            lines.append(sep.join(cells))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding=_codec(fmt.get("encoding") or "utf-8"), newline="") as f:
        f.write("\n".join(lines) + "\n")
    return problems


def _write_sources(path: str, key_header: str, keys: list[Any], desc_cols: list[str]) -> None:
    """Sources for the description columns, one row per key: kept out of the load file (the table has no such
    column), read by the check and by reviewers. Not loaded, so ordinary CSV quoting is fine here."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow([key_header] + [f"{d} source" for d in desc_cols])
        w.writerows([[k] + [""] * len(desc_cols) for k in keys])


def _finish_template(entry: dict, path: str, header: list[str], rows: list[list[Any]], fmt: dict) -> dict:
    """Write the load file and its sources file; record the format and the fixed columns' rows (those the filler
    must not change) so check-lookup can compare a filled file with them."""
    problems = _write_csv(path, header, rows, fmt)
    descs = [c for c in entry.get("new_forms") or [] if c in header]
    fixed = [c for c in header if c not in descs]
    out = {**entry, "csv": path, "load_format": fmt,
           "template": {"columns": header, "fixed_columns": fixed,
                        "rows": [[r[header.index(c)] for c in fixed] for r in rows]}}
    if descs:
        key_col = entry.get("key_column") or header[0]
        src = re.sub(r"\.csv$", "", path) + "_sources.csv"
        _write_sources(src, key_col, [r[header.index(key_col)] if key_col in header else r[0] for r in rows], descs)
        out["sources_csv"] = src
    if problems:
        out["format_problems"] = problems
    return out


def build_lookups(runner: Runner, project: str, scope: dict, suggestions: list[dict], csv_dir: str, *,
                  where: str = "", max_values: int = 1000, batch: int = 8,
                  export: dict | None = None) -> list[dict[str, Any]]:
    """Write a CSV template per suggestion: key values from the data (reusing the scope's samples,
    querying the rest in batches); description columns left blank for the agent to fill from cited
    sources (or the user to fill)."""
    os.makedirs(csv_dir, exist_ok=True)
    model = scope["model"]
    new_fmt = _model_load_format(export)   # a new table loads like the model's other tables
    profiles = {a["name"]: a.get("profile") or {} for a in scope.get("attributes") or []}
    known: dict[str, Any] = {}
    wanted: dict[str, float] = {}
    for sug in suggestions:
        if sug["kind"] in ("entity_table", "time_attributes", "extend_lookup", "blank_key", "hidden_form"):
            continue
        prof = profiles.get(sug["attribute"], {})
        if prof.get("values") is not None and prof.get("distinct_values") is not None \
                and len([v for v in prof["values"] if v is not None]) >= prof["distinct_values"]:
            known[sug["attribute"]] = prof["values"]
        else:
            wanted[sug["attribute"]] = min(prof.get("distinct_values") or max_values, max_values)
    known.update(_sample_values(runner, project, model, wanted, where, batch))
    done = []
    for sug in suggestions:
        if sug["kind"] == "entity_table":
            done.append({**sug, "csv": None, "note": "not generated: build it from the source extract if approved"})
            continue
        if sug["kind"] == "time_attributes":
            done.append({**sug, "csv": None, "note": "no CSV: a type change (if needed) and add_time_attributes"})
            continue
        if sug["kind"] in ("blank_key", "hidden_form"):
            extra = {}
            if sug["kind"] == "blank_key":
                on = sug.get("count_on") or sug["attribute"]
                b = _blank_key_rows(runner, project, scope, on, where, anchor=sug.get("anchor") or "")
                extra = _blank_note(b, on, sug.get("rows_lost")) if b else {
                    "blank_key_note": f"no blank '{on}' rows" + (
                        f": the rows are lost some other way (a key value with no row in the table, not a blank); "
                        f"compare the fact's '{on}' values with the table's" if sug.get("count_on_source") == "model export"
                        else f": '{sug['attribute']}' has no column in the fact, so the rows are lost through its "
                             f"table's key; name that key with a model export (export-model, --model-export)")}
            done.append({**sug, **extra, "csv": None})
            continue
        blank = _blank_key_rows(runner, project, scope, sug["attribute"], where)
        if sug["kind"] == "extend_lookup":
            done.append(_extend_template(runner, project, model, sug, csv_dir, where, blank,
                                         sug.get("load_format") or new_fmt))
            continue
        got = known.get(sug["attribute"])
        if got == "pending":
            done.append({**sug, "csv": None, "pending": True})
            continue
        if got is None:
            done.append({**sug, "csv": None, "error": "values could not be read"})
            continue
        values = [_plain_number(v) if sug["kind"] in ("period_lookup", "date_lookup") else v
                  for v in got if v not in (None, "")]
        dropped = _null_artifacts(values, profiles.get(sug["attribute"], {}), scope, sug["attribute"])
        values = [v for v in values if v not in dropped]
        path = os.path.join(csv_dir, f"{_slug(sug['attribute'])}_lookup.csv")
        if sug["kind"] == "code_lookup":
            rows = [[v, ""] for v in values]
        elif sug["kind"] == "date_lookup":
            rows = [[v, *_period_parts(v)[:2]] for v in values]
        else:
            latest, future = latest_observed(values, scope)
            parts = (lambda v: _period_parts(v)) if len(sug["columns"]) > 2 else (lambda v: ())
            rows = [[v, *parts(v), "Y" if v == latest else "N"] for v in values]
        entry = {**_finish_template(sug, path, sug["columns"], [[str(x) for x in r] for r in rows], new_fmt),
                 "rows": len(values), **_blank_note(blank, sug["attribute"])}
        if dropped:
            entry["note"] = (f"dropped {sorted(dropped)}: outside the attribute's min/max, so a NULL rendered as a "
                             f"number by CAST — represent 'no value' explicitly if users need it")
        if sug["kind"] == "period_lookup" and future:
            entry["latest_note"] = (f"{len(future)} period(s) after the run date ({run_date(scope).isoformat()}), "
                                    f"e.g. {future[0]}: planned or forecast, so flagged N; latest = {latest}. "
                                    f"Update the flag when the data is reloaded")
        done.append(entry)
    return done


def _blank_key_rows(runner: Runner, project: str, scope: dict, attribute: str, where: str = "",
                    anchor: str = "") -> float | None:
    """Fact rows whose key is blank, counted with the anchor metric (the fact's own, where the probe lost the
    rows against another fact's). A lookup row can't match a blank key, so those rows vanish from any query that
    joins the lookup (a filter or a second attribute)."""
    anchor = anchor or (scope.get("anchor") or {}).get("metric")
    if not anchor:
        return None
    k = quote_ident(attribute)
    cond = f"({k} IS NULL OR CAST({k} AS VARCHAR) = '')" + (f" AND ({where})" if where else "")
    sql = f"SELECT CAST(COUNT({quote_ident(anchor)}) AS VARCHAR) AS n FROM {quote_model(scope['model'])} WHERE {cond}"  # nosec B608  # identifiers are quoted; the connector is read-only
    try:
        parsed = parse_query_result(runner.call("query", {"project": project, "query": sql}))
    except PendingReply:
        return None
    return _num(parsed["rows"][0].get("n")) if parsed["ok"] and parsed["rows"] else None


def _blank_note(blank: float | None, attribute: str, lost: list[str] | None = None) -> dict[str, Any]:
    if not blank:
        return {}
    if lost:
        return {"blank_key_fact_rows": blank, "rows_lost": lost,
                "blank_key_warning": f"{blank:,.0f} fact rows have a blank '{attribute}', and the probe saw rows lost "
                                     f"through it ({'; '.join(lost)}): give blank a code in the source "
                                     f"(source_change), then a lookup row for that code."}
    return {"blank_key_fact_rows": blank,
            "blank_key_note": f"{blank:,.0f} fact rows have a blank '{attribute}'; the probe's shapes kept them (a "
                              f"blank matches no lookup row, but this join keeps them). Re-check after any lookup "
                              f"change."}


def _read_table_rows(runner: Runner, project: str, model: str, read_as: dict[str, str], columns: list[str],
                     where: str = "") -> tuple[list[list[str]] | None, str | None]:
    """A table's rows through the connector: an attribute-only query reads the lookup itself, rows with no fact
    included, but only when each column is read with attribute_text (a CASE with an ELSE is worked out on one table
    Mosaic picks: 11 of 18 and 972 of 1,495 rows, live 2026-12-22 on two tenants). Blanks stay blank (CAST alone turns
    a NULL into 0). Columns with no connector name come back blank."""
    readable = [c for c in columns if read_as.get(c)]
    if not readable:
        return [], None
    cols = ", ".join(f"{attribute_text(quote_ident(read_as[c]))} AS c{i}" for i, c in enumerate(readable))
    clause = f" WHERE {where}" if where else ""
    sql = f"SELECT {cols} FROM {quote_model(model)}{clause} GROUP BY {', '.join(str(i + 1) for i in range(len(readable)))}"  # nosec B608  # identifiers are quoted; the connector is read-only
    parsed = parse_query_result(runner.call("query", {"project": project, "query": sql}))
    if not parsed["ok"]:
        return None, parsed["error"] or "the table's rows could not be read"
    pos = {c: i for i, c in enumerate(readable)}
    return sorted([[(r.get(f"c{pos[c]}") or "") if c in pos else "" for c in columns] for r in parsed["rows"]]), None


def _extend_template(runner: Runner, project: str, model: str, sug: dict, csv_dir: str, where: str,
                     blank: float | None, fmt: dict | None = None) -> dict[str, Any]:
    """The existing table's rows (an attribute-only query reads the lookup itself), every column kept under the
    table's own names, description columns blank to fill from cited sources. Blanks stay blank: CAST alone
    turns a NULL into 0, which a reload would write into the table."""
    keep, read_as = sug["keep_columns"], sug.get("read_as") or {}
    try:
        rows, err = _read_table_rows(runner, project, model, read_as, keep, where)
    except PendingReply:
        return {**sug, "csv": None, "pending": True}
    if rows is None:
        return {**sug, "csv": None, "error": err}
    extra = len(sug["columns"]) - len(keep)
    path = os.path.join(csv_dir, f"{_slug(sug['attribute'])}_lookup.csv")
    fmt = fmt or sug.get("load_format") or ASSUMED_LOAD_FORMAT
    built = _finish_template(sug, path, sug["columns"], [r + [""] * extra for r in rows], fmt)
    unread = [c for c in keep if not read_as.get(c)]
    note = ("starts from the existing table's rows, every column kept under the table's own names, written in the "
            "table's load format; descriptions to fill from cited sources, named in the sources file (or 'model data' "
            "when derived from the table itself)")
    if not sug.get("load_format"):
        note += "; the table's load format isn't in the export, so the file uses the model's usual format: confirm it"
    if unread:
        note += (f". Columns no attribute reads through the connector are left blank: {unread} — copy them from the "
                 f"source file before reloading")
    return {**built, "rows": len(rows), "unreadable_columns": unread, **_blank_note(blank, sug["attribute"]),
            "note": note}


def _split_lines(text: str, fmt: dict) -> list[list[str]]:
    sep, q = fmt["separator"], fmt.get("quote") or ""
    if q:
        return [r for r in csv.reader(io.StringIO(text, newline=""), delimiter=sep, quotechar=q) if r != []]
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [ln[:-1].split(sep) if ln.endswith("\r") else ln.split(sep) for ln in lines]


def check_lookup_csv(entry: dict, csv_path: str, *, live_rows: list[list[str]] | None = None) -> dict[str, Any]:
    """Is a filled lookup file load-ready? Read with the table's own load format: every line splits into the
    expected fields; no value holds the separator, a quote or a line break when the table has no quote
    character; the header is the table's columns plus the added description columns, exactly; the fixed
    columns (the existing table's, and the keys) are unchanged from the template, row for row, blanks still
    blank. With live_rows (the reloaded table read through the connector), the file's readable columns must
    match the model's rows."""
    fmt = entry.get("load_format") or ASSUMED_LOAD_FORMAT
    tmpl = entry.get("template") or {}
    expected = list(tmpl.get("columns") or entry.get("columns") or [])
    fixed = list(tmpl.get("fixed_columns") or [])
    problems: list[str] = []
    warnings: list[str] = []
    try:
        with open(csv_path, "rb") as f:
            raw = f.read()
    except OSError as e:
        return {"ok": False, "csv": csv_path, "problems": [f"can't read the file: {e}"], "warnings": []}
    enc = _codec(fmt.get("encoding") or "utf-8")
    try:
        text = raw.decode(enc)
    except UnicodeDecodeError as e:
        return {"ok": False, "csv": csv_path, "problems": [f"not valid {fmt.get('encoding')}: {e}"], "warnings": []}
    if text.startswith("\ufeff"):
        problems.append("the file starts with a byte-order mark, which the loader reads into the first header")
        text = text[1:]
    if "\r\n" in text and not fmt.get("quote"):
        warnings.append("Windows line endings: the loader may keep a carriage return in the last column")
    rows = _split_lines(text, fmt)
    if fmt.get("header", True):
        header = rows[0] if rows else []
        rows = rows[1:]
        if header != expected:
            missing = [c for c in expected if c not in header]
            extra = [c for c in header if c not in expected]
            problems.append("the header doesn't match the table's columns"
                            + (f"; missing {missing}" if missing else "") + (f"; not in the table {extra}" if extra else "")
                            + ("; same columns in another order" if not missing and not extra else "")
                            + (" (sources go in the sources file, not the load file)" if any(
                                c.strip().lower() == "source" for c in extra) else ""))
    else:
        header = expected
    bad_len = [(i, len(r)) for i, r in enumerate(rows, 2 if fmt.get("header", True) else 1) if len(r) != len(expected)]
    if bad_len:
        problems.append(f"{len(bad_len)} line(s) don't split into {len(expected)} fields with separator "
                        f"{fmt['separator']!r}" + ("" if fmt.get("quote") else " and no quote character")
                        + ": " + ", ".join(f"line {i} has {n}" for i, n in bad_len[:10])
                        + (" — a value holds the separator: rephrase it" if any(n > len(expected) for _, n in bad_len)
                           else ""))
    for i, r in enumerate(rows, 2 if fmt.get("header", True) else 1):
        for j, v in enumerate(r):
            bad = [b for b in _value_problems(v, fmt) if not b.startswith("the separator")]
            if bad:
                problems.append(f"line {i}, column '{header[j] if j < len(header) else j}': holds " + " and ".join(bad))
    idx = {c: header.index(c) for c in fixed if c in header}
    if tmpl.get("rows") is not None and len(idx) == len(fixed):
        got = [[r[idx[c]] if idx[c] < len(r) else "" for c in fixed] for r in rows]
        want = [[str(x) for x in r] for r in tmpl["rows"]]
        if len(got) != len(want):
            problems.append(f"{len(got)} rows, the template has {len(want)}: rows were added or removed")
        changed = [(i, w, g) for i, (w, g) in enumerate(zip(want, got), 1) if w != g]
        filled = [(i, c) for i, w, g in changed for c, a, b in zip(fixed, w, g) if a == "" and b != ""]
        if changed:
            problems.append(f"{len(changed)} row(s) change the table's existing columns {fixed}, which must stay as "
                            f"the template has them: " + "; ".join(f"row {i}: {w} -> {g}" for i, w, g in changed[:5]))
        if filled:
            problems.append(f"{len(filled)} blank value(s) filled in existing columns (a blank must stay blank): "
                            + ", ".join(f"row {i} '{c}'" for i, c in filled[:10]))
    elif fixed and len(idx) != len(fixed):
        warnings.append("the existing columns couldn't all be found, so rows weren't compared with the template")
    descs = [c for c in expected if c not in fixed and c in header]
    filled_desc = sum(1 for r in rows for c in descs if header.index(c) < len(r) and r[header.index(c)].strip())
    src = entry.get("sources_csv")
    if descs and src and os.path.exists(src):
        with open(src, encoding="utf-8", newline="") as f:
            srows = list(csv.reader(f))[1:]
        cited = sum(1 for r in srows for v in r[1:] if v.strip())
        if filled_desc and not cited:
            warnings.append("descriptions are filled but the sources file names no source")
    live: dict[str, Any] = {}
    if live_rows is not None:
        read_as = entry.get("read_as") or {}
        cols = [c for c in expected if read_as.get(c) and c in header]
        file_set = {tuple(r[header.index(c)] if header.index(c) < len(r) else "" for c in cols) for r in rows}
        model_set = {tuple(r) for r in live_rows}
        only_file, only_model = sorted(file_set - model_set), sorted(model_set - file_set)
        live = {"columns": cols, "rows_in_model": len(model_set), "rows_in_file": len(file_set),
                "only_in_file": [list(x) for x in only_file[:20]], "only_in_model": [list(x) for x in only_model[:20]]}
        if only_file or only_model:
            problems.append(f"the reloaded table doesn't match the file on {cols}: {len(only_file)} row(s) only in the "
                            f"file, {len(only_model)} only in the model (a shifted column or a cut value)")
    return {"ok": not problems, "csv": csv_path, "load_format": fmt, "rows": len(rows),
            "descriptions_filled": filled_desc, "problems": problems, "warnings": warnings,
            **({"live": live} if live else {})}


def _null_artifacts(values: list, prof: dict, scope: dict, attribute: str) -> set:
    """Values of a numeric attribute below its profiled MIN: seen live, a NULL in a numeric column comes
    back as '0' from CAST(... AS VARCHAR) while MIN / COUNT(DISTINCT) ignore it."""
    attr = next((a for a in scope.get("attributes") or [] if a["name"] == attribute), {})
    lo = _plain_number(prof.get("min"))
    if attr.get("type", "").lower() not in _NUMERIC or not re.fullmatch(r"-?\d+(\.\d+)?", lo or ""):
        return set()
    out = set()
    for v in values:
        pv = _plain_number(v)
        if re.fullmatch(r"-?\d+(\.\d+)?", pv) and float(pv) < float(lo):
            out.add(v)
    return out


def _csv_header(path: str, fmt: dict | None = None) -> list[str]:
    fmt = fmt or {"separator": ",", "quote": '"'}
    try:
        with open(path, encoding=_codec(fmt.get("encoding") or "utf-8"), newline="") as f:
            first = f.readline().rstrip("\r\n").lstrip("\ufeff")
    except (OSError, UnicodeDecodeError):
        return []
    rows = _split_lines(first + "\n", {"separator": fmt.get("separator") or ",", "quote": fmt.get("quote") or ""})
    return rows[0] if rows else []


def lookup_steps(args: dict) -> str:
    """The step by hand for one table, without what only the whole plan knows (the export, the types it changes)."""
    return lookups_checklist([(args, False)])


def _format_text(fmt: dict) -> str:
    sep = {"\t": "tab"}.get(fmt.get("separator"), repr(fmt.get("separator")))
    q = repr(fmt["quote"]) if fmt.get("quote") else "no quote character"
    return f"separator {sep}, {q}, {'a' if fmt.get('header', True) else 'no'} header row, {fmt.get('encoding')}"


def _file_or_table(a: dict) -> str:
    st = a.get("source_table")
    if isinstance(st, dict):
        return f"'{st.get('table')}' ({st.get('namespace')}, data source {st.get('datasource')})"
    return str(a.get("csv") or "<csv file>")


def _load_lines(a: dict, retyped: bool, types: str) -> list[str]:
    """What matters at the moment the new table is loaded: how the file is read, and the types of its columns."""
    out = []
    if a.get("load_format"):
        out.append(f"Import settings: {_format_text(a['load_format'])}.")
    out.append("Column types: the commands right after this step set the key's." if retyped else types)
    if not a.get("source_table") and not a.get("any_table"):
        out.append("Its sources are in a separate file. Don't load that one.")
    return out


def _new_columns(a: dict, kept: Iterable[str] = ()) -> list[str]:
    """New columns: attributes of their own where a metric may filter on them (an embedded filter can target an attribute, not a
    form), forms of the key where they are only shown."""
    key, old = a.get("key_attribute") or "<key attribute>", {str(c).casefold() for c in kept}
    attrs, forms = ([str(x) for x in a.get(k) or [] if str(x).casefold() not in old] for k in ("new_attributes", "new_forms"))
    out = []
    if attrs:
        out.append(f"New attributes of their own (not forms), each related to '{key}': {', '.join(attrs)}")
    if forms:
        out.append(f"New forms of '{key}' (shown only, never filtered on): {', '.join(forms)}")
    if not attrs and not forms and not a.get("extends_table"):
        out.append(f"The other columns: attributes of their own if a metric will filter on them, otherwise forms of '{key}'")
    return out


def _listed(title: str, steps: list[tuple[str, list[str]]]) -> str:
    """A step by hand as it is read in a terminal: a title, then one lettered line per thing to do with its details under it."""
    out = [title]
    for letter, (text, details) in zip("abcdefghij", steps):
        out += [f"  {letter}. {text}", *(f"     {x}" for x in details)]
    return "\n".join(out)


def _add_block(a: dict, retyped: bool, title: str) -> str:
    key = a.get("key_attribute") or "<key attribute>"
    column = a.get("key_column") or key
    return _listed(title, [
        (f"Add the new table: {_file_or_table(a)}", _load_lines(a, retyped, f"Column types: the key column like '{key}' "
                                                                            f"(codes such as 01 stay text).")),
        ("Map its columns:", [f"{column} -> the EXISTING attribute '{key}'", *_new_columns(a),
                              f"Keep '{key}': deleting or replacing it deletes the metrics that filter on it."]),
        (f"Check that '{key}' uses the new table as its lookup (Studio may have kept the fact table), and save.", [])])


def _replace_block(a: dict, retyped: bool, title: str, export: dict | None) -> str:
    """How a table takes the place of another in Studio: the new one goes in beside the old one, takes over what that one gave, and
    the old one is deleted. With the model export it names what reads each column and the relationships to carry over."""
    old, key = str(a["extends_table"]), a.get("key_attribute")
    kept = [str(c) for c in a.get("keep_columns") or []]
    facts = reload_facts(export, old)
    if facts:
        kept += [col for col, _, _ in facts["columns"]]
        maps = [f"{col} -> {kind} '{name}'" for col, kind, name in facts["columns"]]
        rels = [f"{x['parent']} -> {x['child']} ({x['type'].replace('_', ' ')})" for x in facts["relationships"]]
        carry = ("Check that these relationships are declared on the new table:", rels) if rels else None
        lookups = [(f"Check that the new table is the lookup of: {', '.join(facts['lookup_of'])}", [])] if facts["lookup_of"] else []
    else:
        maps = [f"{', '.join(kept) or 'Its columns'} -> the attributes and metrics that read them from '{old}' now"
                + (f" (key: '{key}')" if key else "")]
        carry = (f"Note the relationships that use '{old}', and declare the same ones on the new table.", [])
        lookups = []
    named = ["The columns are named as in the old table; the new one may call them something else."] if a.get("source_table") else []
    after = "Check the relationships once more (deleting a table takes its own with it), and save." if carry else "Save."
    return _listed(title, [
        (f"Add the new table: {_file_or_table(a)}", _load_lines(a, retyped, "Column types: as in the old table.")),
        ("Map its columns to what reads the old table now:", [*maps, *_new_columns(a, kept), *named,
         "Studio may make new attributes or metrics for the mapped columns: delete those."]),
        *([carry] if carry else []), *lookups,
        (f"Delete the old table, '{old}', from the model. Never delete an attribute the model had before: the metrics that filter on it go with it.", []),
        (after, [])])


def lookups_checklist(items: list[tuple[dict, bool]], export: dict | None = None) -> str:
    """The step by hand for a phase's tables, new ones first, one block for each: what to do, in order, with every detail where it
    is needed. `items` is [(add_lookup_table args, key retyped by a command after this step)]."""
    ordered = sorted(items, key=lambda x: bool(x[0].get("extends_table")))
    blocks = []
    for i, (a, retyped) in enumerate(ordered, 1):
        count = f"Table {i} of {len(ordered)}. " if len(ordered) > 1 else ""
        if a.get("extends_table"):
            blocks.append(_replace_block(a, retyped, f"{count}Replace the table '{a['extends_table']}':", export))
        else:
            blocks.append(_add_block(a, retyped, f"{count}Add a lookup table for '{a.get('key_attribute') or '<key attribute>'}':"))
    return "\n\n".join(blocks) + "\n\nDon't publish yet: the phase asks for that once, at the end."


def split_test_steps(steps) -> tuple[list[str], list[str]]:
    """Manual steps -> (work, tests). Tests ("Test after republish: ...", "Check that ...") are checked when the
    phase is verified (references/verify.md); they don't stop the apply script."""
    if isinstance(steps, (list, tuple)):
        items = [str(x).strip() for x in steps if str(x).strip()]
    else:
        items = [x.strip() for x in re.split(r"(?:^|\s)\d+\.\s+", str(steps or "")) if x.strip()]
    tests = [x for x in items if _TEST_STEP.match(x)]
    return [x for x in items if x not in tests], tests


def column_type_set_args(changes: list[dict]) -> list[str]:
    """--set COLUMN TYPE [DATE_FORMAT] for each change_column_type action."""
    out: list[str] = []
    for c in changes:
        out += ["--set", str(c.get("column") or ""), str(c.get("type") or "").lower()]
        if c.get("date_format"):
            out.append(str(c["date_format"]))
    return out


def source_change_text(changes: list[dict]) -> str:
    """One consolidated rebuild of the source data for every source_change action in the plan."""
    by_table: dict[str, list[dict]] = {}
    for c in changes:
        by_table.setdefault(c.get("table") or "the source table", []).append(c)
    lines = ["Rebuild the source data ONCE with every change below, reload it, then re-map the EXISTING "
             "attributes and fact metrics to the reloaded columns (never delete and recreate them: derived "
             "metrics that reference them would be deleted)."]
    for table, items in by_table.items():
        lines.append(f"In {table}:")
        for c in items:
            what = c.get("change") or ""
            col = c.get("column")
            lines.append(f"  - [{c.get('finding')}] {col + ': ' if col else ''}{what}")
    lines.append("Then republish and re-certify (once, at the end of this phase).")
    return "\n".join(lines)


# ── grade ────────────────────────────────────────────────────────────────────────────────────

def _reference_rows(q: dict, result: dict, bank_dir: str) -> tuple[list[dict] | None, str]:
    exp = q.get("expected") or {}
    src = exp.get("source") or "none"
    if src == "inline":
        return list(exp.get("rows") or []), ""
    if src == "reference_file":
        path = exp.get("file") or ""
        path = path if os.path.isabs(path) else os.path.join(bank_dir, path)
        try:
            return svm.load_rows(path), ""
        except SystemExit as e:
            return None, str(e)
    if src == "same_model_sql":
        run = result.get("expected_run") or {}
        if not run:
            return None, "expected SQL was not run"
        if not run.get("ok"):
            return None, f"expected SQL failed: {run.get('error')}"
        return list(run.get("rows") or []), ""
    return None, "no expected value"


def rows_digest(rows: list[dict] | None) -> str:
    """A stable fingerprint of a result, to tell whether it changed between rounds."""
    return hashlib.sha256(json.dumps(sorted(json.dumps(r, sort_keys=True) for r in rows or []))
                          .encode("utf-8")).hexdigest()[:12]


def column_canon(name: str) -> str:
    """One spelling for a result column. get_semantics names a form '<attribute>__<form>', while the connector
    heads that column '<attribute> (<form>)' in a result; both read as '<attribute> (<form>)'. Case, quotes and
    spacing are ignored."""
    text = _WS.sub(" ", str(name or "").strip().strip('"').lower())
    head, sep, tail = text.rpartition("__")
    return f"{head.strip()} ({tail.strip()})" if sep and head.strip() and tail.strip() else text


def align_columns(rows: list[dict], cols: list[str]) -> tuple[list[dict], list[str]]:
    """Rename each result header that names one of `cols` in another spelling (a form column's '__' name
    against the connector's '(form)' header, case, quotes) to the name in `cols`. -> (rows, columns of
    `cols` the result doesn't have). An empty result has no headers to check."""
    if not rows:
        return rows, []
    headers = list(rows[0].keys())
    rename: dict[str, str] = {}
    missing = []
    for c in cols:
        if c in headers:
            continue
        hit = next((h for h in headers if column_canon(h) == column_canon(c) and h not in rename), None)
        if hit is None:
            missing.append(c)
        else:
            rename[hit] = c
    if rename:
        rows = [{rename.get(k, k): v for k, v in r.items()} for r in rows]
    return rows, missing


def _compare(q: dict, rows: list[dict], ref: list[dict], tol: float,
             sides: tuple[str, str] = ("question", "reference"),
             sqls: tuple[str, str] = ("", "")) -> tuple[str, dict | None, str | None]:
    """-> (verdict, comparison, error note) with the question's key and measures. A key or measure named in
    another spelling than the result's header (a form column) is matched; one the result doesn't have is an
    error that names the result's columns."""
    keys, measures = list(q.get("key") or []), list(q.get("measures") or [])
    rows, miss_rows = align_columns(rows or [], keys + measures)
    ref, miss_ref = align_columns(ref or [], keys + measures)
    for side, data, miss in ((sides[0], rows, miss_rows), (sides[1], ref, miss_ref)):
        if miss:
            what = "key" if miss[0] in keys else "measure"
            return "error", None, (f"comparison: {what} column {miss[0]!r} is not in the {side} result (its columns: "
                                   f"{', '.join(data[0].keys())}); name the column as the SQL outputs it, or give "
                                   f"both queries the same alias (reason kind sql_error)")
    if q.get("zero_is_blank") and measures:   # for counts: no rows, a blank and a 0 all say "none"
        def zeroed(data: list[dict]) -> list[dict]:
            out = [{**r, **{c: "0" for c in measures if _blank(r.get(c))}} for r in data]
            return [r for r in out if any(_num(r.get(c)) != 0 for c in measures)]
        rows, ref = zeroed(rows), zeroed(ref)
        if not rows and not ref:
            return "pass", {"status": "ok", "note": "both sides read zero, blank or no rows (zero_is_blank)"}, None
    blank_only = {}
    if measures:   # a row whose measures are all blank says "no value here", like a row left out
        for side, data in ((sides[0], rows), (sides[1], ref)):
            kept = [r for r in data if not all(_blank(r.get(mcol)) for mcol in measures)]
            if len(kept) != len(data):
                blank_only[side] = len(data) - len(kept)
        rows = [r for r in rows if not all(_blank(r.get(mcol)) for mcol in measures)]
        ref = [r for r in ref if not all(_blank(r.get(mcol)) for mcol in measures)]
    try:
        cmp = svm.compare_rows(rows, ref, keys, measures, float(tol), str(q.get("id")))
        if blank_only:
            cmp["blank_only_rows"] = blank_only   # left out of the pairing on both sides
        if cmp["status"] == "empty" and "--allow-empty" in str(cmp.get("note") or ""):   # that command's option, not grade's
            cmp["note"] = ("both sides returned no rows; check the query or, when none is the right answer, mark the "
                           "question \"zero_is_blank\": true (question-edit --edits)")
        return {"ok": "pass", "mismatch": "fail", "empty": "empty"}.get(cmp["status"], "fail"), cmp, None
    except SystemExit as e:
        msg = str(e)
        if "duplicate keys" in msg:
            side_sql = sqls[0] if msg.startswith("model") else sqls[1]
            msg = msg.replace("model:", f"{sides[0]}:", 1).replace("reference:", f"{sides[1]}:", 1)
            msg += " — the result repeats a key: the key columns don't identify one row"
            if grouped_expressions(side_sql):
                msg += (". It groups by an expression of an attribute, which doesn't regroup in Mosaic: group by the "
                        "attribute or its time attribute (reason kind sql_error)")
            else:
                msg += (". Add the missing grouping column to the key, or check that the SQL groups by every key "
                        "column (reason kind sql_error)")
        return "error", None, f"comparison: {msg}"


_SQL_KW_END = re.compile(r"\b(having|order\s+by|limit|union|except|intersect|window|qualify|offset|fetch)\b", re.I)


def _mask_names(text: str) -> str:
    """text with what stands between double quotes replaced by x, same length: a quoted name may hold a keyword,
    a comma or a parenthesis ("from store", "size (cm)") and none of them is SQL."""
    return re.sub(r'"[^"]*"', lambda m: '"' + "x" * (len(m.group(0)) - 2) + '"', text)


def _split_top(text: str, sep: str = ",") -> list[str]:
    out, depth, cur = [], 0, []
    quoted = _mask_names(text)
    for i, ch in enumerate(text):
        if quoted[i] != ch:
            cur.append(ch)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == sep and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return [x.strip() for x in out if x.strip()]


def _strip_alias(item: str) -> tuple[str, str]:
    m = re.match(r"^(.*?)\s+(?:as\s+)?(\"[^\"]+\"|[A-Za-z_]\w*)$", item.strip(), re.I | re.S)
    if m and not re.fullmatch(r"\"[^\"]+\"|[A-Za-z_]\w*", item.strip()) and not m.group(1).rstrip().endswith(
            (".", "(")):
        return m.group(1).strip(), m.group(2).strip('"').lower()
    return item.strip(), ""


def grouped_expressions(sql: str) -> list[str]:
    """Expressions a query groups by, at any level, instead of a plain column: in Mosaic grouping by an
    expression computed from an attribute doesn't regroup (each underlying value stays its own row), even in
    an outer query over a subquery. Group by the attribute itself, or its time attribute."""
    bare = re.compile(r'(?:(?:"[^"]+"|[A-Za-z_]\w*)\.)?(?:"[^"]+"|[A-Za-z_]\w*)')
    return [e for e in group_by_items(sql) if not bare.fullmatch(e) and not re.fullmatch(r"-?\d+(\.\d+)?|''", e)]


def group_by_items(sql: str) -> list[str]:
    """Every GROUP BY item of every SELECT in the query, ordinals and aliases resolved to their expressions."""
    return [expr for clause in group_by_clauses(sql) for _, expr in clause]


def group_by_clauses(sql: str) -> list[list[tuple[str, str]]]:
    """Each SELECT's GROUP BY list, in order: (the item as written, its expression with ordinals and aliases
    resolved)."""
    text = _SQL_LITERAL.sub("''", sql or "")
    masked = _mask_names(text)
    depth, d = [], 0
    for ch in masked:
        if ch == "(":
            d += 1
            depth.append(d)
        elif ch == ")":
            depth.append(d)
            d -= 1
        else:
            depth.append(d)
    low = masked.lower()

    def at(i: int) -> int:
        return depth[i] if i < len(depth) else 0

    def region_end(i: int, dd: int) -> int:
        j = i
        while j < len(text) and not (masked[j] == ")" and at(j) == dd):
            j += 1
        return j

    def find(word: str, start: int, stop: int, dd: int) -> int:
        for m in re.finditer(word, low[start:stop]):
            k = start + m.start()
            if at(k) == dd:
                return k
        return -1
    found: list[list[tuple[str, str]]] = []
    for m in re.finditer(r"\bselect\b", low):
        i = m.start()
        dd = at(i)
        end = region_end(i, dd)
        f = find(r"\bfrom\b", m.end(), end, dd)
        g = find(r"\bgroup\s+by\b", m.end(), end, dd)
        if f < 0 or g < 0 or g < f:
            continue
        gstart = g + len(re.match(r"group\s+by", low[g:]).group(0))
        stop = end
        for kw in re.finditer(_SQL_KW_END, low[gstart:end]):
            if at(gstart + kw.start()) == dd:
                stop = gstart + kw.start()
                break
        select_items = _split_top(text[m.end():f])
        aliases = {}
        for it in select_items:
            expr, alias = _strip_alias(it)
            if alias:
                aliases[alias] = expr
        clause = []
        for item in _split_top(text[gstart:stop]):
            expr = item
            if re.fullmatch(r"\d+", item) and 0 < int(item) <= len(select_items):
                expr = _strip_alias(select_items[int(item) - 1])[0]
            elif item.strip('"').lower() in aliases:
                expr = aliases[item.strip('"').lower()]
            clause.append((item.strip(), expr.strip()))
        found.append(clause)
    return found


def form_group_by_lint(sql: str) -> list[str]:
    """get_semantics lists forms as `<attribute>__<form>` (`month__id`, `<date> (month)__id`, `<code>__description`);
    the engine's own columns are `<attribute> (<form>)` (`month (id)`, `<date> (month) (id)`; SHOW COLUMNS lists
    them). The connector translates the `__` alias everywhere except in a GROUP BY written by name after its first
    item, which then fails with MOSAIC_SQL_COLUMN_NOT_FOUND. The engine's name, or GROUP BY by position, works
    everywhere (seen live 2026-11-17/18 on two tenants, time and code forms; a blind analyst hit it on 3 of 3 first
    attempts)."""
    out = []
    for clause in group_by_clauses(sql):
        late = [item.strip('"') for i, (item, _) in enumerate(clause)
                if i > 0 and not re.fullmatch(r"\d+", item) and "__" in item]
        if late:
            fixed = ", ".join(repr(re.sub(r"__(\w[\w ]*)$", r" (\1)", x)) for x in late)
            out.append(f"its GROUP BY names the form column(s) {', '.join(repr(x) for x in late)} after another "
                       f"column: the connector translates get_semantics' '__' names everywhere but there, so this "
                       f"fails with MOSAIC_SQL_COLUMN_NOT_FOUND. Use the engine's own name ({fixed}, as SHOW COLUMNS "
                       f"lists it) in the query, or group by position (GROUP BY 1, 2, ...)")
    return out


# ── Time-shift metrics in SQL ─────────────────────────────────────────────────────────────────
# A Mosaic time-shift metric (PreviousMonth and friends) reads right only grouped AND filtered by its date's
# period attribute (memory/reference_mosaic_derived_metrics.md §0e, seen live 2026-11-17): with no grouping, or
# grouped by a parent date, it returns unshifted values with no error; by a coarser period, or with one period
# filtered but not grouped, it reads blank; a filter on the base date blanks a range's first period.
_TIME_SHIFT_CALL = re.compile(r"\b(previous(?:day|week|month|quarter|year)|(?:month|quarter|year)todate)\s*\(\s*"
                              r"\{([^{}]+)\}", re.I)
_FORMULA_REF = re.compile(r"\{([^{}]+)\}")
TIME_PERIODS = ("day", "week", "month", "quarter", "year")
# Period attributes a Previous<P> metric reads right grouped by: its own and the calendar periods nested in it (seen
# live 2026-11-17: PreviousYear by year, quarter and month; PreviousMonth by month). A <P>ToDate metric reads right
# at its period or any finer one (YearToDate by year, quarter and month).
PREVIOUS_GROUPINGS = {"year": ("year", "quarter", "month"), "quarter": ("quarter", "month"), "month": ("month",),
                      "week": ("week",), "day": ("day",)}


def time_shift_groupings(function: str) -> list[str]:
    """The period attributes (finest last) a time-shift function reads right grouped by."""
    period = time_shift_period(function)
    if function.startswith("Previous"):
        return list(PREVIOUS_GROUPINGS.get(period, (period,)))
    return list(reversed(TIME_PERIODS[:TIME_PERIODS.index(period) + 1])) if period in TIME_PERIODS else [period]


def time_shift_metrics(metrics: list[dict]) -> dict[str, dict]:
    """get_semantics metrics ({name, formula}) -> {lower(name): {name, function, attribute, period, via?}} for every
    time-shift metric, and every metric whose formula refers to one (a ratio over it reads by the same rule)."""
    canon = {f.lower(): f for f in TIME_SHIFT_FUNCTIONS}
    out: dict[str, dict] = {}
    for m in metrics or []:
        hit = _TIME_SHIFT_CALL.search(str(m.get("formula") or ""))
        if hit and m.get("name"):
            fn = canon[hit.group(1).lower()]
            out[str(m["name"]).lower()] = {"name": m["name"], "function": fn, "attribute": hit.group(2).strip(),
                                           "period": time_shift_period(fn)}
    changed = True
    while changed:
        changed = False
        for m in metrics or []:
            key = str(m.get("name") or "").lower()
            if not key or key in out:
                continue
            for ref in _FORMULA_REF.findall(str(m.get("formula") or "")):
                base = out.get(ref.strip().lower())
                if base:
                    out[key] = {**base, "name": m["name"], "via": base.get("via") or base["name"]}
                    changed = True
                    break
    return out


COMPOUNDS_KEY = "\x00compounds"   # in the lint mapping: {casefolded name: name} of compound metrics
AGGREGATES_KEY = "\x00aggregates"   # in the lint mapping: {name: aggregation} of metrics that aren't sums
IGNORED_FILTERS_KEY = "\x00ignored_filters"   # in the lint mapping: {connector name: facts} from the export checks


def compound_metric_names(metrics: list[dict]) -> dict[str, str]:
    """Metrics whose formula combines other metrics with + - * / ({A} / ZeroToNull({B}), 1 - {A}, ...):
    {casefolded name: name}. A filter on such a metric's column is pushed down with a blank read as 0."""
    out = {}
    for m in metrics or []:
        f = str(m.get("formula") or "")
        if "{" in f and re.search(r"[})]\s*[-+*/]|[-+*/]\s*[({]|^\s*[\d.]+\s*[-+*/]", f):
            out[str(m.get("name") or "").casefold()] = str(m.get("name") or "")
    return out


DERIVED_COUNT = "derived count"
_ONE_CALL = re.compile(r"^\s*\w+\s*\((?:[^()]|\([^()]*\))*\)\s*$")   # one function call, nothing after it


def non_sum_fact_metrics(metrics: list[dict]) -> dict[str, str]:
    """Fact metrics that don't aggregate with Sum (Count, Avg, Min, Max), and derived counts: {name: aggregation}. A
    count is "count" when it counts a table's column and DERIVED_COUNT when it is a derived metric (conditional,
    guided, or a count of another metric): the two read right in opposite shapes (count_metric_lint)."""
    out = {}
    for m in metrics or []:
        f = str(m.get("formula") or "").strip()
        agg = (re.match(r"^\s*(\w+)\(", f) or [None, ""])[1].lower()
        # a derived count too: a conditional count's formula is one Count(...) call (seen live 2026-12-11: SUM(CASE ...
        # THEN <conditional count> END) read every row's share as 100%)
        if agg in ("count", "avg", "min", "max") and _RAW_METRIC.match(f):
            out[str(m.get("name") or "")] = agg
        elif agg == "count" and _ONE_CALL.match(f):
            out[str(m.get("name") or "")] = DERIVED_COUNT
    return out


def time_shift_from_scope(path: str) -> dict[str, dict]:
    """The lint mapping from a scope.json: time_shift_metrics() of its metrics, plus the compound metrics under
    COMPOUNDS_KEY and the fact metrics that aren't sums under AGGREGATES_KEY; {} when the file is missing."""
    if not path or not os.path.isfile(path):
        return {}
    metrics = _load_json(path).get("metrics") or []
    out = time_shift_metrics(metrics)
    comp = compound_metric_names(metrics)
    if comp:
        out[COMPOUNDS_KEY] = comp
    aggs = non_sum_fact_metrics(metrics)
    if aggs:
        out[AGGREGATES_KEY] = aggs
    scope = _load_json(path)
    gaps = (scope.get("export_checks") or {}).get("filter_path_gaps") or []
    if gaps:   # every connector column of an attribute whose filter the export predicts ignored
        bases = {g["attribute"].casefold(): g for g in gaps}
        out[IGNORED_FILTERS_KEY] = {a["name"]: ", ".join(bases[_base_name(a["name"])]["facts"])
                                    for a in scope.get("attributes") or [] if _base_name(a["name"]) in bases
                                    and not bases[_base_name(a["name"])].get("via_many_to_many")}
        out[METRIC_FACTS_KEY] = metric_facts(scope)
    low = undercounted_for_lint(scope)
    if low:
        out[UNDERCOUNTED_KEY] = low
    return out


UNDERCOUNTED_KEY = "\x00undercounted_keys"   # in the lint mapping: {attribute: its bare and true counts}
METRIC_FACTS_KEY = "\x00metric_facts"   # in the lint mapping: {casefolded metric: fact tables it reads, None = unknown}


def metric_facts(scope: dict) -> dict[str, list[str] | None]:
    """The fact tables each metric reads, casefolded: its own table, or the ones the metrics in its formula read. A
    count of an attribute can't read a fact that attribute doesn't reach (the export's gaps). None when it can't
    be told."""
    metrics = {str(m.get("name") or "").casefold(): m for m in scope.get("metrics") or []}
    facts = {str(f["table"]).casefold() for f in scope.get("facts") or []}
    gaps = {g["attribute"].casefold(): {str(t).casefold() for t in g["facts"]}
            for g in (scope.get("export_checks") or {}).get("filter_path_gaps") or []}
    done: dict[str, list[str] | None] = {}

    def read(name: str, seen: tuple[str, ...]) -> list[str] | None:
        if name in done:
            return done[name]
        m = metrics[name]
        several = [str(t).casefold() for t in m.get("reads_tables") or []]
        table = _metric_table(m)
        if not table:   # an expression over one table's columns: sum(ORDERS.PRICE * QUANTITY)
            table = str((re.match(r"\s*\w+\s*\(\s*([^\s.(){}]+)\.", str(m.get("formula") or "")) or [None, ""])[1]).casefold()
        if several or table:
            return several or [table]
        parts = [p.casefold() for p in formula_operands(str(m.get("formula") or ""), list(metrics)) if p.casefold() not in seen]
        if parts:
            got = [read(p, seen + (name,)) for p in parts]
            return None if any(g is None for g in got) else sorted({t for g in got for t in g or []})
        counted = re.match(r"\s*count\s*\(\s*\{?([^{}()]+?)\}?\s*(?:\(|\))", str(m.get("formula") or ""), re.I)
        if counted and facts:
            a = counted.group(1).strip().casefold()
            got = {t: reach_of(scope, a, t) for t in facts}
            if a in gaps or any(v in ("reaches", "not_reached") for v in got.values()):
                return sorted(t for t, v in got.items() if v != "not_reached" and t not in gaps.get(a, set()))
        return None

    for n in metrics:
        done[n] = read(n, ())
    return done


def _reads_fact(text: str, facts: str, metric_tables_of: dict[str, list[str] | None] | None) -> bool:
    """Does the query read a metric of one of `facts` ('a, b')? True when that can't be told."""
    if not metric_tables_of:
        return True
    named = [t for n, t in metric_tables_of.items() if _mentions(text, n)]
    want = {x.strip().casefold() for x in facts.split(",")}
    return any(t is None or want & set(t) for t in named)


def ignored_filter_lint(sql: str, ignored: dict[str, str] | None,
                        metric_tables_of: dict[str, list[str] | None] | None = None) -> list[str]:
    """A WHERE on an attribute the export predicts Mosaic ignores (no relationship down to the fact's key): the
    query returns the full totals, with no error. Only when the query reads a metric of such a fact: the same
    filter applies to the facts the attribute does reach."""
    if not ignored or not (sql or "").strip():
        return []
    text = _SQL_LITERAL.sub("''", sql)
    hit = sorted({n for m in _FILTER_CLAUSE.finditer(text) for n in ignored if _mentions(m.group(2), n)
                  and _reads_fact(text, ignored[n], metric_tables_of)})
    return [f"it filters on {', '.join(repr(n) for n in hit)}, which has no relationship down to the key of "
            f"{ignored[hit[0]]} (scope.json export_checks): Mosaic ignores that filter and returns the full totals. "
            f"Filter on an attribute that has the relationship (or group by this one and pick its rows in an outer "
            f"query) until the relationship is added"] if hit else []


_WINDOW_CALL = re.compile(r"\)\s*over\s*\(", re.I)


def _call_spans(text: str, name: str) -> list[tuple[int, int]]:
    """(start, end) of each `name(...)` call in text (literals blanked)."""
    out = []
    for m in re.finditer(rf"\b{name}\s*\(", text, re.I):
        depth, j = 1, m.end()
        while j < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[j], 0)
            j += 1
        out.append((m.start(), j))
    return out


def wrapped_aggregate_lint(sql: str, aggregates: dict[str, str] | None) -> list[str]:
    """A fact metric that averages (Avg, Min, Max) read inside CASE or CAST, or in a query with a window function,
    loses its own aggregation: the outer function aggregates the raw column (seen live 2026-11-24). Read it plain in a
    subquery. Counts have their own rule (count_metric_lint)."""
    if not aggregates or not (sql or "").strip():
        return []
    text = _SQL_LITERAL.sub("''", sql)
    named = [n for n, agg in aggregates.items() if agg not in ("count", DERIVED_COUNT) and _mentions(text, n)]
    if not named:
        return []
    spans = [("CASE", a, b) for a, b in _case_spans(text)] + [("CAST", a, b) for a, b in _call_spans(text, "cast")]
    hits: dict[str, list[str]] = {}
    for n in named:
        pat = re.compile(rf'"{re.escape(n)}"', re.I)
        for m in pat.finditer(text):
            for kind, a, b in spans:
                if a <= m.start() < b and kind not in hits.get(n, []):
                    hits.setdefault(n, []).append(kind)
        if _WINDOW_CALL.search(text):
            hits.setdefault(n, []).append("a query with a window function")
    if not hits:
        return []
    shown = "; ".join(f"'{n}' ({aggregates[n]}) inside {', '.join(k)}" for n, k in hits.items())
    return [f"it reads a fact metric that isn't a sum outside its own aggregation ({shown}): Mosaic then aggregates "
            f"the raw column with the outer function. Read the metric plain in a subquery (AVG(\"<metric>\") with no CASE, "
            f"CAST or window), or count the rows with another metric"]


_IN_SELECT = re.compile(r"\bin\s*\(\s*select\b", re.I)
_CTE_BODY = re.compile(r"(?:\bwith\b(?:\s+recursive\b)?|,|\))\s*(?:[A-Za-z_]\w*|\"[^\"]*\")\s*(?:\([^()]*\)\s*)?\bas\s*\(\s*select\b", re.I)


def _query_blocks(text: str) -> list[tuple[int, int]]:
    """(start, end) of each subquery in a FROM or JOIN and of each WITH query; text has its literals blanked."""
    out = _from_subqueries(text)
    masked = _mask_names(text)
    if re.match(r"\s*with\b", masked, re.I):
        for m in _CTE_BODY.finditer(masked):
            i, d = masked.index("(", re.search(r"\bas\s*\(\s*select\b", masked[m.start():m.end()], re.I).start() + m.start()), 0
            for j in range(i, len(masked)):
                d += {"(": 1, ")": -1}.get(masked[j], 0)
                if d == 0:
                    out.append((i + 1, j))
                    break
    return sorted(set(out))


def _own_text(text: str, block: tuple[int, int], blocks: list[tuple[int, int]]) -> str:
    """A query block's text without the subqueries inside it."""
    a, b = block
    for x, y in sorted((x for x in blocks if x != block and a <= x[0] and x[1] <= b), reverse=True):
        if y <= b:
            text, b = text[:x] + text[y:], b - (y - x)
    return text[a:b]


def count_metric_lint(sql: str, aggregates: dict[str, str] | None) -> list[str]:
    """Counts read right in one form only, and the form depends on where the count is defined (every shape below live
    2026-12-22, same on two tenants, with several metrics):
    - a count of a table's column (a fact metric): COUNT("<metric>") is right in every shape tried. SUM is right in a
      flat query, but SUM in a subquery whose result is summed again reads the number of groups (6 for 266; right when
      the outer query holds a CASE, which keeps the two aggregations apart), SUM
      beside a filter on a subquery (IN (SELECT ...)) reads the number of values, SUM(CASE ... THEN metric END) sums
      the counted column (25,472 for 30, or blank for a text key), and a window function over a subquery's SUM too;
    - a derived count (conditional, guided, a count of another metric): SUM("<metric>") is right, also in those
      shapes; COUNT("<metric>") reads 1 per group. Inside a CASE neither works: SUM ignores the CASE's condition and
      COUNT reads 1. Its condition belongs in WHERE."""
    if not aggregates or not (sql or "").strip():
        return []
    text = _SQL_LITERAL.sub("''", sql)
    counts = {n: agg for n, agg in aggregates.items() if agg in ("count", DERIVED_COUNT) and _mentions(text, n)}
    if not counts:
        return []
    blocks = _query_blocks(text)
    whole = (0, len(text))
    masked = _mask_names(text)       # a quoted name can hold a keyword ("end date")
    cases = _case_spans(masked)
    sums, tallies = _call_spans(masked, "sum"), _call_spans(masked, "count")

    def inside(spans: list[tuple[int, int]], at: int) -> tuple[int, int] | None:
        hits = [x for x in spans if x[0] <= at < x[1]]
        return min(hits, key=lambda x: x[1] - x[0]) if hits else None

    def case_value(call: tuple[int, int], at: int) -> bool:   # the THEN or ELSE value of a CASE inside the call
        c = inside([x for x in cases if call[0] <= x[0] and x[1] <= call[1]], at)
        last = re.findall(r"\b(when|then|else)\b", masked[c[0]:at], re.I) if c else []
        return bool(last) and last[-1].lower() != "when"

    def aggregated_again(block: tuple[int, int]) -> bool:
        # outwards from the subquery. Mosaic merges a level that only sums (or shifts) into the one below; a CASE
        # anywhere in a level keeps them apart, and its sums are then right
        around = sorted((b for b in blocks if b != block and b[0] <= block[0] and block[1] <= b[1]), key=lambda b: b[1] - b[0])
        for level in around + [whole]:
            own = _mask_names(_own_text(text, level, blocks))
            if re.search(r"\bcase\b", own, re.I):
                return False
            if re.search(r"\bsum\s*\(|\)\s*over\s*\(", own, re.I):
                return True
        return False

    facts: dict[str, set[str]] = {}
    derived: dict[str, set[str]] = {}
    for n, agg in counts.items():
        bare = rf'|(?<![\w".]){re.escape(n)}(?![\w"(])' if re.fullmatch(r"[A-Za-z_]\w*", n) else ""
        for m in re.finditer(rf'"{re.escape(n)}"{bare}', text, re.I):
            at = m.start()
            summed, tallied = inside(sums, at), inside(tallies, at)
            if agg == DERIVED_COUNT:
                if tallied and case_value(tallied, at):
                    derived.setdefault(n, set()).add("COUNT(CASE ...) reads 1 per group")
                elif tallied and re.fullmatch(r"\w+\s*\(\s*(?:all\s+)?", text[tallied[0]:at], re.I):
                    derived.setdefault(n, set()).add("COUNT(...) reads 1 per group")
                elif summed and case_value(summed, at):
                    derived.setdefault(n, set()).add("SUM(CASE ...) ignores the CASE's condition")
                continue
            if not summed:
                continue
            block = inside(blocks, at) or whole
            if case_value(summed, at):
                facts.setdefault(n, set()).add("SUM(CASE ...) sums the counted column")
            elif block != whole and aggregated_again(block):
                facts.setdefault(n, set()).add("SUM in a subquery, summed or windowed again outside, reads the number of "
                                               "groups or the counted column")
            elif _IN_SELECT.search(_mask_names(_own_text(text, block, blocks))):
                facts.setdefault(n, set()).add("SUM beside a filter on a subquery (IN (SELECT ...)) reads the number of values")
    out = []
    if facts:
        out.append("it sums a count metric where Mosaic doesn't keep its own aggregation ("
                   + "; ".join(f"'{n}': {', '.join(sorted(w))}" for n, w in facts.items())
                   + "). Read it with COUNT(\"<metric>\") in place of SUM: right in every shape for a count of a table's column")
    if derived:
        out.append("it reads a derived count outside its own aggregation ("
                   + "; ".join(f"'{n}': {', '.join(sorted(w))}" for n, w in derived.items())
                   + "). Read it with SUM(\"<metric>\") and put the condition in WHERE")
    return out


def unqueryable_alias_lint(sql: str) -> list[str]:
    """A listed alias '<attribute>___<form>' (an attribute name ending in '_'): the connector reads it as
    '<attribute> (_<form>)' and can't find it (seen 2026-11-24); '"<attribute> (<form>)"' works."""
    text = _SQL_LITERAL.sub("''", sql or "")
    bad = sorted({m.group(1) for m in re.finditer(r'"([^"]*_{3}[^"_][^"]*)"', text)})
    return [f"it names {', '.join(repr(b) for b in bad)}: an attribute whose name ends in '_' can't be queried by its "
            f"listed alias; write {', '.join(repr(connector_spelling(b) or b) for b in bad)} (and rename the attribute)"] if bad else []


_FILTER_CLAUSE = re.compile(r"\b(where|having)\b(.*?)(?=\bgroup\s+by\b|\border\s+by\b|\blimit\b|\bhaving\b|"
                            r"\bunion\b|\)|$)", re.I | re.S)


def compound_filter_lint(sql: str, compounds: dict[str, str] | None) -> list[str]:
    """A WHERE or HAVING on a compound metric, or on a subquery column computed from one, is evaluated apart
    from the projection with a blank read as 0: `< x` keeps the blank rows, `> x` drops them, IS NOT NULL
    doesn't help (verified live 2026-11-20 on two tenants). CASE buckets in the SELECT, or an ORDER BY ... LIMIT
    in the subquery (it stops the push-down), read right."""
    if not compounds or not (sql or "").strip():
        return []
    text = _SQL_LITERAL.sub("''", sql)
    if re.search(r"\blimit\s+\d+\s*\)", text, re.I):   # a LIMIT barrier in a subquery
        return []
    named = [n for n in compounds.values() if _mentions(text, n)]
    if not named:
        return []
    aliases = set()
    for m in re.finditer(r"\bAS\s+(\"[^\"]+\"|[A-Za-z_]\w*)", text, re.I):
        expr = text[max(0, m.start() - 300):m.start()]
        expr = expr[expr.rfind(",") + 1:] if "," in expr else expr
        if any(_mentions(expr, n) for n in named):
            aliases.add(m.group(1).strip('"').lower())
    hits = []
    for m in _FILTER_CLAUSE.finditer(text):
        clause = m.group(2)
        cols = [n for n in named if _mentions(clause, n)] + [a for a in sorted(aliases) if _mentions(clause, a)]
        if cols:
            hits.append(f"{m.group(1).upper()} on {', '.join(cols)}")
    if not hits:
        return []
    return [f"it filters a compound metric ({'; '.join(hits)}): Mosaic evaluates such a filter with a blank read as 0, "
            f"so '< x' keeps blank rows and '> x' drops them, IS NOT NULL included; count with CASE buckets in the "
            f"SELECT, or put ORDER BY ... LIMIT in the subquery so the filter runs on its result"]


_AGG_CALL = re.compile(r"\b(count|sum|avg|min|max|approx_distinct|count_if|stddev\w*|variance)\s*\(", re.I)


def _from_subqueries(text: str) -> list[tuple[int, int]]:
    """(start, end) of each parenthesized SELECT that follows FROM or JOIN; text has its literals blanked."""
    out = []
    text = _mask_names(text)
    for m in re.finditer(r"\b(from|join)\s*\(\s*select\b", text, re.I):
        i, d = text.index("(", m.start()), 0
        for j in range(i, len(text)):
            d += {"(": 1, ")": -1}.get(text[j], 0)
            if d == 0:
                out.append((i + 1, j))
                break
    return out


def _top_level(sub: str) -> str:
    """sub with every nested parenthesized part removed (its own clauses only)."""
    out, d = [], 0
    for ch in sub:
        d += ch == "("
        if d == 0:
            out.append(ch)
        d -= ch == ")" and d > 0
    return "".join(out)


def attribute_subquery_lint(sql: str) -> list[str]:
    """An outer aggregate over a FROM subquery that groups attributes alone (no aggregate in its SELECT) is
    pushed down and misreads: SELECT COUNT(*) FROM (SELECT a FROM m GROUP BY 1) t read 1 on one tenant and the
    fact's row count on the other, where the attribute has 10 and 5 values (verified live 2026-11-21). An
    ORDER BY ... LIMIT in the subquery stops the push-down when the column is read as it is; one computed with a
    CAST or another function is pushed down all the same, and then lists one table's values (attribute_text; live
    2026-12-17). COUNT(DISTINCT a) is right only for an attribute one
    table holds: for a key several tables hold it counts one of them (undercounted_key_lint)."""
    text = _SQL_LITERAL.sub("''", sql or "")
    hits = []
    for a, b in _from_subqueries(text):
        sub = _mask_names(text[a:b])
        own = _top_level(sub)
        if not re.search(r"\bgroup\s+by\b", own, re.I):
            continue
        if re.search(r"\blimit\s+\d+\s*$", own.strip(), re.I):
            items = re.search(r"\bselect\b(.*?)\bfrom\b", sub, re.I | re.S)
            if not items or not re.search(r"\b(?!case\b)[A-Za-z_]+\s*\(", items.group(1), re.I) or \
                    re.search(r"\bcase\b", items.group(1), re.I):
                continue
        if not _AGG_CALL.search(sub):   # no aggregate anywhere in it (a metric in HAVING reads right, live)
            outside = text[:a - 1] + text[b + 1:]
            if _AGG_CALL.search(outside):
                hits.append(" ".join(text[a:b].split())[:80])
    if not hits:
        return []
    return [f"it aggregates over a subquery that groups attributes alone ({'; '.join(hits)}): Mosaic pushes that "
            f"down and miscounts (COUNT(*) read 1, or the fact's row count); put ORDER BY ... LIMIT in the subquery and "
            f"read the attribute there as it is (a CAST or another function is pushed down anyway), or use a governed "
            f"count metric. COUNT(DISTINCT <attribute>) works only for an attribute one table holds"]


def undercounted_key_lint(sql: str, keys: dict[str, dict] | None) -> list[str]:
    """COUNT(DISTINCT key) over a key several tables hold, which Mosaic reads from one of them (scope.json
    `undercounted_keys`). Quiet when a WHERE names an attribute that table can't reach: the count then comes from
    the filter's own table and is right (verified live 2026-12-17), and inside CASE WHEN <metric> ..., which picks
    the table."""
    text = _SQL_LITERAL.sub("''", sql or "")
    out = []
    for name, k in sorted((keys or {}).items()):
        if not re.search(rf'count\s*\(\s*distinct\s+(?:cast\s*\(\s*)?(?:"{re.escape(name)}"|{re.escape(name)}\b)', text, re.I):
            continue
        if any(_mentions(m.group(2), x) for m in _FILTER_CLAUSE.finditer(text) for x in k.get("moved_by") or []):
            continue
        out.append(f"COUNT(DISTINCT \"{name}\") reads {k['alone']:,.0f}, the values of one table Mosaic picks; "
                   f"'{k['table']}' holds {k['most']:,.0f} (scope.json undercounted_keys). Use a governed count metric, or "
                   f"count on the fact you mean: COUNT(DISTINCT CASE WHEN \"<a fact metric of it>\" IS NOT NULL THEN "
                   f"\"{name}\" END)")
    return out


def undercounted_for_lint(scope: dict) -> dict[str, dict]:
    """scope's undercounted keys for the lint, each with the attributes that move its count off the picked table."""
    out = {}
    for k in scope.get("undercounted_keys") or []:
        picked = [t for t, n in (k.get("by_table") or {}).items() if _close(n, k["alone"])]
        out[k["attribute"]] = {**k, "moved_by": [a["name"] for a in scope.get("attributes") or [] if picked and all(
            reach_of(scope, a["name"], t) not in (None, "reaches") for t in picked)]}
    return out


_CONSTANT_CASE = re.compile(r"\bsum\s*\(\s*case\b(?:(?!\bend\b).)*?\bthen\s+\d+(?:\.\d+)?\s*(?:else\s+(?:\d+(?:\.\d+)?|null)\s*)?"
                            r"end\s*\)", re.I | re.S)


def _before_top_paren(block: str) -> str:
    """The query text up to the parenthesis that follows its own FROM, when there is one ('' otherwise)."""
    depth = 0
    for i, ch in enumerate(block):
        if ch == "(":
            if depth == 0 and re.search(r"\bfrom\s*$", block[:i], re.I):
                return block[:i]
            depth += 1
        elif ch == ")":
            depth -= 1
    return ""


def constant_measure_lint(sql: str) -> list[str]:
    """SUM(CASE ... THEN 1 ...) or COUNT(*) read straight from the model: nothing names the fact to count, so the
    connector joins whatever the attributes need (seen live 2026-12-11: 50 million intermediate rows, refused).
    Over a subquery's rows both are fine."""
    text = _SQL_LITERAL.sub("''", sql or "")
    hits = []
    for block in [text] + [text[a:b] for a, b in _from_subqueries(text)]:
        nested = [block[a:b] for a, b in _from_subqueries(block)]
        if re.search(r"\bfrom\s*$", _before_top_paren(block), re.I):
            continue   # its own FROM is a subquery: it counts that subquery's rows
        body = block
        for sub in nested:
            body = body.replace(sub, " ")
        if re.search(r"\bcount\s*\(\s*\*\s*\)", body, re.I):
            hits.append("COUNT(*)")
        if _CONSTANT_CASE.search(body):
            hits.append("SUM(CASE ... THEN <constant>)")
    return [f"it counts model rows with {' and '.join(dict.fromkeys(hits))}: no metric names the fact, so the result "
            f"depends on the joins the connector picks, or is refused for size. Count the fact's anchor metric "
            f"(COUNT(CASE WHEN ... THEN \"<anchor>\" END), or WHERE), or aggregate over a grouped subquery"] if hits else []


_SHIFT_DIVIDE = re.compile(r"/\s*(lag|lead)\s+over\b", re.I)   # in _top_level text: the call's parentheses are gone
_SHIFT_OVER = re.compile(r"\b(lag|lead)\s+over\b", re.I)


def window_shift_lint(sql: str) -> list[str]:
    """LAG / LEAD in Mosaic (verified live 2026-11-23): a missing neighbouring row reads 0, not blank, so
    x / LAG(x) - 1 reads -1 for the first period (two models); and in a grouped query filtered on an attribute it
    doesn't select, the window brought back the groups the filter removed, blank (one model: a month grouped, a day
    filtered; the same query without the window returned only the filtered months). A shift inside a FROM
    subquery whose outer query filters its rows is the recommended shape and is not warned."""
    text = _SQL_LITERAL.sub("''", sql or "")
    outer_filters = bool(re.search(r"\bwhere\b", _top_level(text), re.I))
    blocks = [(text, False)] + [(text[a:b], outer_filters) for a, b in _from_subqueries(text)]
    divides, filtered = False, []
    for block, trimmed in blocks:
        own = _top_level(block)
        if trimmed or not _SHIFT_OVER.search(own):
            continue
        divides = divides or bool(_SHIFT_DIVIDE.search(own))
        where = re.search(r"\bwhere\b(.*?)(\bgroup\s+by\b|$)", own, re.I | re.S)
        select = re.search(r"\bselect\b(.*?)\bfrom\b", own, re.I | re.S)
        if where and select and re.search(r"\bgroup\s+by\b", own, re.I):
            chosen = {c.lower() for c in re.findall(r'"([^"]+)"', select.group(1))}
            filtered += [c for c in re.findall(r'"([^"]+)"', where.group(1)) if c.lower() not in chosen]
    out = []
    if divides:
        out.append("it divides by LAG(...) / LEAD(...): Mosaic reads a missing previous (next) row as 0, so the first "
                   "(last) period's change reads -1 instead of blank. Take the shifted value in a subquery and divide "
                   "by NULLIF(<it>, 0) in the outer query, or filter that period out there")
    if filtered:
        out.append(f"it uses LAG / LEAD in a grouped query filtered on {', '.join(repr(c) for c in dict.fromkeys(filtered))}, "
                   f"which it doesn't select: Mosaic can bring back the groups the filter removes, blank (seen on one "
                   f"model). Group and shift in a subquery, and filter its rows in the outer query")
    return out


_NTILE_OVER = re.compile(r"\bntile\s*\([^()]*\)\s*over\s*\(", re.I)


def ntile_lint(sql: str) -> list[str]:
    """NTILE(...) OVER (ORDER BY a, b) fails in Mosaic: "The NTILE function only supports ordering by one metric"
    (seen live 2026-11-23). Order by one column; break ties in a ROW_NUMBER instead."""
    text = _SQL_LITERAL.sub("''", sql or "")
    for m in _NTILE_OVER.finditer(text):
        depth, j = 1, m.end()
        while j < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[j], 0)
            j += 1
        over = text[m.end():j - 1]
        order = re.search(r"\border\s+by\b(.*)$", over, re.I | re.S)
        if order and len([x for x in _split_top(order.group(1)) if x.strip()]) > 1:
            return ["NTILE(...) OVER (ORDER BY ...) orders by more than one column, which Mosaic refuses (\"The NTILE "
                    "function only supports ordering by one metric\"): order it by one column"]
    return []


def _mentions(text: str, name: str) -> bool:
    """The query names this column, quoted ("name") or, for a one-word name, bare."""
    low = text.lower()
    if f'"{name.lower()}"' in low:
        return True
    return bool(re.fullmatch(r"[A-Za-z_]\w*", name)) and bool(
        re.search(rf'(?<![\w"]){re.escape(name.lower())}(?![\w"])', low))


def time_shift_sql_lint(sql: str, shifted: dict[str, dict] | None) -> list[str]:
    """Problems with how a query reads the time-shift metrics in `shifted` (from time_shift_metrics)."""
    if not shifted or not (sql or "").strip():
        return []
    text = _SQL_LITERAL.sub("''", sql)
    grouped = {e.strip().strip('"').lower() for e in group_by_items(sql)}
    out = []
    for key in sorted(k for k in shifted if not k.startswith("\x00")):   # the \x00 keys are for the other lints
        ts = shifted[key]
        if not _mentions(text, ts["name"]):
            continue
        attr, period = ts["attribute"].lower(), ts["period"]
        allowed = time_shift_groupings(ts["function"])
        ok_cols = {spelled for p in allowed for form in ("id", "start", "desc")      # get_semantics' alias, and
                   for spelled in (f"{attr} ({p})__{form}", f"{attr} ({p}) ({form})")}  # the engine's own name
        col = f'"{attr} ({period})__id"'
        label = f"time-shift metric '{ts['name']}'" + (f" (built on '{ts['via']}')" if ts.get("via") else "")
        if not grouped & ok_cols:
            out.append(f"it reads {label} without grouping by {col}: it then returns unshifted values with no error "
                       f"(no grouping, grouped by other attributes or another date, even with a latest-period flag), "
                       f"or blank (a coarser period, or one {period} filtered but not grouped); group (and filter) "
                       f"by {col}")
        if _mentions(text, attr):
            out.append(f"it filters or groups by the base date \"{attr}\" with {label}: a filter there also applies "
                       f"to the shifted {period}, so a range's first {period} reads blank; use {col} instead")
    return out


def _sql_lint(sql: str, shifted: dict[str, dict] | None = None) -> list[str]:
    bad = grouped_expressions(sql)
    out = [f"it groups by an expression ({', '.join(b[:60] for b in bad)}), which doesn't regroup in Mosaic, even in "
           f"an outer query over a subquery: group by the attribute itself or its time attribute ((year), (month) "
           f"forms), or compute the expression in the subquery's SELECT (e.g. YEAR(MAX(<date>)) AS vintage) and "
           f"group the outer query by that column"] if bad else []
    return (out + form_group_by_lint(sql) + time_shift_sql_lint(sql, shifted) + avg_decimal_lint(sql)
            + compound_filter_lint(sql, (shifted or {}).get(COMPOUNDS_KEY)) + attribute_subquery_lint(sql)
            + ntile_lint(sql) + window_shift_lint(sql)
            + wrapped_aggregate_lint(sql, (shifted or {}).get(AGGREGATES_KEY))
            + count_metric_lint(sql, (shifted or {}).get(AGGREGATES_KEY)) + unqueryable_alias_lint(sql)
            + ignored_filter_lint(sql, (shifted or {}).get(IGNORED_FILTERS_KEY), (shifted or {}).get(METRIC_FACTS_KEY))
            + undercounted_key_lint(sql, (shifted or {}).get(UNDERCOUNTED_KEY)))


def output_columns(sql: str) -> list[str | None] | None:
    """The names of the main SELECT's output columns, in order: an alias, else a bare column's name; None for an
    expression without an alias (the connector heads it _col<n>). None when it can't tell (SELECT *, no SELECT)."""
    text = _SQL_LITERAL.sub("''", sql or "")
    masked = _mask_names(text)
    d, start = 0, -1
    for m in re.finditer(r"\(|\)|\bselect\b", masked, re.I):
        tok = m.group(0)
        if tok == "(":
            d += 1
        elif tok == ")":
            d -= 1
        elif d == 0:
            start = m.end()
            break
    if start < 0:
        return None
    d, end = 0, len(text)
    for m in re.finditer(r"\(|\)|\bfrom\b", masked[start:], re.I):
        tok = m.group(0)
        if tok == "(":
            d += 1
        elif tok == ")":
            d -= 1
        elif d == 0:
            end = start + m.start()
            break
    items = _split_top(re.sub(r"^\s*(distinct|all)\b", "", text[start:end], flags=re.I))
    out: list[str | None] = []
    for item in items:
        if re.search(r"(^|\.)\*$", item.strip()):
            return None
        expr, alias = _strip_alias(item)
        if alias:
            out.append(alias)
            continue
        bare = re.fullmatch(r'(?:(?:"[^"]+"|[A-Za-z_]\w*)\.)*("[^"]+"|[A-Za-z_]\w*)', expr.strip())
        out.append(bare.group(1).strip('"').lower() if bare else None)
    return out


def bank_column_lint(q: dict) -> list[str]:
    """Key and measure columns each query of a question doesn't output (by alias or column name, a form column's
    '__' name matching the connector's '(form)' header): grade can't pair rows on a column a result lacks."""
    cols = [c for c in list(q.get("key") or []) + list(q.get("measures") or []) if isinstance(c, str)]
    if not cols:
        return []
    out = []
    sqls = (("sql", q.get("sql") or ""), ("best answer", (q.get("best_answer") or {}).get("sql") or ""),
            ("expected sql", (q.get("expected") or {}).get("sql") or ""))
    for where, text in sqls:
        names = output_columns(text) if text.strip() else None
        if names is None:
            continue
        have = {column_canon(n) for n in names if n}
        missing = [c for c in cols if column_canon(c) not in have]
        if missing:
            shown = ", ".join(n or "<expression with no alias>" for n in names)
            out.append(f"{where}: outputs no column {', '.join(repr(c) for c in missing)} named in key/measures "
                       f"(it outputs: {shown}); alias each query's columns with the names in key and measures")
    return out


_AVG_DECIMAL_LITERAL = re.compile(r"\bavg\s*\(\s*(?:\d+\.\d+\s*\*|[^()]*?\*\s*\d+\.\d+\s*\))", re.I)


def avg_decimal_lint(sql: str) -> list[str]:
    """AVG over a decimal literal times a value keeps the literal's decimals: 1.0 is DECIMAL(2,1), so
    AVG(1.0 * n) over integers returns one decimal (11.095 -> 11.1). Standard Trino typing."""
    text = _SQL_LITERAL.sub("''", sql or "")
    if _AVG_DECIMAL_LITERAL.search(text):
        return ["it averages a decimal literal times a value (AVG(1.0 * n)): the result keeps the literal's "
                "decimals (one for 1.0), so 11.095 reads 11.1; write 1.0 * SUM(n) / COUNT(n) (full precision) or "
                "AVG(n)"]
    return []


def best_answer_version(q: dict) -> int:
    return len((q.get("best_answer") or {}).get("history") or []) + 1


def baseline_check(q: dict, res: dict) -> dict[str, Any]:
    """An ungraded question with a frozen, reviewed answer: is today's answer the same? A difference is
    'changed', to review (an intended fix or a regression), never a pass or fail: a baseline says what the
    model answered when someone checked it, not that it was right."""
    base = q["baseline"]
    try:
        cols = list(q.get("key") or []) + list(q.get("measures") or [])
        cmp = svm.compare_rows(align_columns(res.get("rows") or [], cols)[0],
                               align_columns(list(base.get("rows") or []), cols)[0], list(q.get("key") or []),
                               list(q.get("measures") or []), float(base.get("tolerance", 1e-6)), str(q.get("id")),
                               allow_empty=True)
    except SystemExit as e:   # no numeric columns: compare the rows as they are
        same = sorted(json.dumps(r, sort_keys=True) for r in res.get("rows") or []) == \
               sorted(json.dumps(r, sort_keys=True) for r in base.get("rows") or [])
        return {"baseline": "same" if same else "changed", "baseline_round": base.get("round"),
                "baseline_note": f"compared as text ({e})"}
    return {"baseline": "same" if cmp["status"] == "ok" else "changed", "baseline_round": base.get("round"),
            "baseline_comparison": cmp}


BEST_ANSWER_REASONS = ("initial", "decision", "definition", "data_change", "sql_error", "model_change")
# decision: the user decided a definition. definition: Claude chose one; the workbook asks the user to confirm.
_WS = re.compile(r"\s+")


def set_best_answer(bank: dict, qid: str, *, sql: str = "", not_answerable: str = "", reason_kind: str,
                    reason: str = "", rationale: str = "", round_no: int | None = None,
                    time_shift: dict[str, dict] | None = None) -> dict[str, Any]:
    """Record a question's best answer: expert SQL over the model's own columns (or why none exists), with
    its rationale. Later changes are overrides with a recorded reason: the user's decision, a data change,
    or an error found in the earlier SQL. The history keeps every earlier version."""
    q = next((x for x in bank.get("questions") or [] if x.get("id") == qid), None)
    problems = []
    if q is None:
        return {"ok": False, "problems": [f"unknown question {qid}"]}
    if reason_kind not in BEST_ANSWER_REASONS:
        problems.append(f"reason kind must be one of {', '.join(BEST_ANSWER_REASONS)}")
    if bool(sql.strip()) == bool(not_answerable.strip()):
        problems.append("give the best-answer SQL or a not-answerable reason, not both")
    current = q.get("best_answer")
    if reason_kind == "initial" and current:
        problems.append(f"{qid} has a best answer; change it with reason kind decision, definition, data_change, "
                        f"sql_error or model_change")
    if reason_kind != "initial" and not current:
        problems.append(f"{qid} has no best answer yet; set it with reason kind initial")
    if reason_kind != "initial" and not reason.strip():
        problems.append("an override needs --reason: what was decided, what changed in the data, or what was wrong")
    if sql.strip() and _WS.sub(" ", sql.strip()).lower() == _WS.sub(" ", (q.get("sql") or "").strip()).lower():
        problems.append("the best answer must be independent of the question's own SQL, or it proves nothing")
    problems += [f"the best answer: {p}" for p in _sql_lint(sql, time_shift)]
    if problems:
        return {"ok": False, "problems": problems}
    history = list((current or {}).get("history") or [])
    if current:
        history.append({k: current.get(k) for k in ("sql", "not_answerable", "rationale", "round", "reason_kind",
                                                     "reason") if current.get(k) is not None})
    q["best_answer"] = {k: v for k, v in {"sql": sql.strip() or None, "not_answerable": not_answerable.strip() or None,
                                          "rationale": rationale.strip() or (current or {}).get("rationale"),
                                          "round": round_no, "reason_kind": reason_kind, "reason": reason.strip() or None,
                                          "history": history}.items() if v not in (None, [])}
    return {"ok": True, "id": qid, "version": best_answer_version(q)}


_READ_PLAIN = re.compile(r"\b(?:sum|avg|min|max)\s*\(\s*$", re.I)


def sql_path(sql: str, metrics: Any) -> str:
    """The answer path the SQL itself takes (references/blind-rubric.md uses the same three): governed_metric when it only
    reads the model's metrics as they are, grouped or not; simple_sql with a filter, a CASE, arithmetic, a row count or an
    aggregate of anything else; expert_sql with a subquery, a CTE, a join or window logic. '' when the model's metrics
    aren't known or there is no SQL. A label typed by hand drifts: on one bank of 285 questions 120 didn't match (2026-12-17)."""
    names = {str(n).casefold() for n in metrics or []}
    text = _SQL_LITERAL.sub("''", sql or "")
    if not names or not text.strip():
        return ""
    masked = _mask_names(text)
    if len(re.findall(r"\bselect\b", masked, re.I)) != 1 or re.search(r"\b(with|join|union|over|qualify)\b", masked, re.I):
        return "expert_sql"
    if re.search(r"\b(where|having|case)\b", masked, re.I):
        return "simple_sql"
    body = re.search(r"\bselect\b(.*?)\bfrom\b", masked, re.I | re.S)
    if not body or re.search(r"[-+*/%]", body.group(1)):
        return "simple_sql"
    start, read = body.start(1), 0
    for m in re.finditer(r'"([^"]*)"', text[start:body.end(1)]):
        before = text[start:start + m.start()]
        if m.group(1).casefold() in names and not re.search(r"\bas\s*$", before, re.I):
            if re.search(r"\w\s*\(\s*(?:distinct\s*)?$", before, re.I) and not _READ_PLAIN.search(before):
                return "simple_sql"      # COUNT(metric), or a function over it
            read += 1
    return "governed_metric" if read and read >= len(_AGG_CALL.findall(body.group(1))) else "simple_sql"


def path_mismatches(bank: dict, metrics: Any) -> dict[str, str]:
    """{question id: the path its SQL takes} where the label says another; a question marked not answerable is left out."""
    out = {}
    for q in bank.get("questions") or []:
        path = sql_path(q.get("sql") or "", metrics)
        if path and q.get("expected_path") not in (path, "not_answerable"):
            out[str(q.get("id"))] = path
    return out


QUESTION_SQL_REASONS = ("new_object", "sql_error", "type_change", "decision", "model_change")
# model_change: the model renamed a column the SQL names (a form added, an object renamed); rewritten by
# `references --apply`, never to change what the SQL computes.


def set_question_sql(bank: dict, qid: str, *, sql: str = "", not_answerable: bool = False, reason_kind: str,
                     reason: str, round_no: int | None = None, path: str = "",
                     time_shift: dict[str, dict] | None = None, columns: dict[str, list[str]] | None = None,
                     model_metrics: list[str] | None = None) -> dict[str, Any]:
    """Rewrite a question's governed SQL: a phase added the object that answers it (new_object), the SQL was
    wrong (sql_error), a type change altered the values it filters on (type_change), or the user decided
    (decision). The earlier SQL stays in `sql_history`, so the round it became answerable is on record.
    `columns` sets key / measures / metrics with it; without metrics, the list becomes the model's metrics the new
    SQL reads (`model_metrics`, from the scope). Without `path`, the path is the one the new SQL takes (sql_path). Columns the SQL doesn't output are returned as warnings."""
    q = next((x for x in bank.get("questions") or [] if x.get("id") == qid), None)
    if q is None:
        return {"ok": False, "problems": [f"unknown question {qid}"]}
    problems = []
    if reason_kind not in QUESTION_SQL_REASONS:
        problems.append(f"reason kind must be one of {', '.join(QUESTION_SQL_REASONS)}")
    if not reason.strip():
        problems.append("give --reason: the object that now answers it, or what was wrong")
    if bool(sql.strip()) == bool(not_answerable):
        problems.append("give the new SQL, or --not-answerable, not both")
    if sql.strip() and _WS.sub(" ", sql.strip()).lower() == _WS.sub(" ", (q.get("sql") or "").strip()).lower():
        problems.append("the SQL is unchanged")
    best = (q.get("best_answer") or {}).get("sql") or ""
    if sql.strip() and best and _WS.sub(" ", sql.strip()).lower() == _WS.sub(" ", best.strip()).lower():
        problems.append("the question's SQL can't be its best answer: then the grade proves nothing")
    if path and path not in PATHS:
        problems.append(f"path must be one of {', '.join(PATHS)}")
    problems += [f"the SQL: {p}" for p in _sql_lint(sql, time_shift)]
    if problems:
        return {"ok": False, "problems": problems}
    history = list(q.get("sql_history") or [])
    history.append({"sql": q.get("sql") or None, "expected_path": q.get("expected_path"), "until_round": round_no,
                    "reason_kind": reason_kind, "reason": reason.strip()})
    q["sql_history"] = history
    q["sql"] = sql.strip() if sql.strip() else ""
    if not_answerable:
        q["expected_path"] = "not_answerable"
    elif path:
        q["expected_path"] = path
    elif reason_kind != "model_change" and sql_path(sql, model_metrics):
        q["expected_path"] = sql_path(sql, model_metrics)
    elif q.get("expected_path") == "not_answerable":
        q["expected_path"] = "governed_metric" if reason_kind == "new_object" else "simple_sql"
    fields: dict[str, Any] = {k: v for k, v in (columns or {}).items() if v}
    if sql.strip() and "metrics" not in fields and model_metrics and reason_kind != "model_change":
        used = {x.casefold() for x in re.findall(r'"([^"]+)"', _SQL_LITERAL.sub("''", sql))}
        fields["metrics"] = [m for m in model_metrics if m.casefold() in used] or q.get("metrics") or []
    changed = edit_question(q, fields, reason_kind=reason_kind, reason=reason, round_no=round_no) if fields else []
    lint = bank_column_lint(q) if sql.strip() else []
    return {"ok": True, "id": qid, "expected_path": q.get("expected_path"), "versions": len(history) + 1,
            **({"changed": changed} if changed else {}), **({"warnings": lint} if lint else {})}


QUESTION_FIELDS = ("question", "level", "area", "use_case", "domain_claims", "key", "measures", "metrics", "expected",
                   "expected_path", "zero_is_blank")     # question-edit sets these; SQL and best answers have their own commands
QUESTION_EDIT_REASONS = ("wording", "as_of", "definition", "decision", "error")


def edit_questions(bank: dict, edits: dict[str, Any], *, reason_kind: str, reason: str,
                   round_no: int | None = None) -> dict[str, Any]:
    """Reword questions or change what they are graded on: {id: new text} or {id: {field: value}}. All or none. The
    earlier values stay in `question_history`. A question whose text changed keeps its SQL and best answer, which
    were written for the old text: they are listed under `review`."""
    by_id = {q.get("id"): q for q in bank.get("questions") or []}
    problems, plan = [], []
    if reason_kind not in QUESTION_EDIT_REASONS:
        problems.append(f"reason kind must be one of {', '.join(QUESTION_EDIT_REASONS)}")
    if not reason.strip():
        problems.append("give a reason: what the wording or the expected value should have said, or who decided")
    if not edits:
        problems.append("no edits")
    for qid, new in edits.items():
        fields = {"question": new} if isinstance(new, str) else new
        if qid not in by_id:
            problems.append(f"unknown question {qid}")
            continue
        if not isinstance(fields, dict) or not fields:
            problems.append(f"{qid}: give the new text, or an object of fields")
            continue
        bad = sorted(set(fields) - set(QUESTION_FIELDS))
        if bad:
            problems.append(f"{qid}: can't set {', '.join(bad)} here (fields: {', '.join(QUESTION_FIELDS)}; SQL has "
                            f"question-sql, best answers have best-answer)")
            continue
        if all(by_id[qid].get(k) == v for k, v in fields.items()):
            problems.append(f"{qid}: nothing changes")
            continue
        trial = {**bank, "questions": [{**by_id[qid], **fields}]}
        problems += [p for p in check_bank(trial)["problems"] if p.startswith(f"{qid}:")]
        plan.append((qid, fields))
    if problems:
        return {"ok": False, "problems": problems}
    done, review = {}, {}
    for qid, fields in plan:
        q = by_id[qid]
        done[qid] = edit_question(q, fields, reason_kind=reason_kind, reason=reason, round_no=round_no)
        if "question" in done[qid] or "expected" in done[qid]:
            what = [w for w, x in (("sql", q.get("sql")), ("best_answer", q.get("best_answer"))) if x]
            if what:
                review[qid] = what
    return {"ok": True, "edited": done, **({"review": review, "review_note": "written for the earlier wording: check that "
                                            "each still answers the question, else question-sql / best-answer"} if review else {})}


def _same_sql_key(sql: str) -> str:
    """SQL with its spaces and letter case levelled, literals kept as they are."""
    parts = _SQL_LITERAL.split((sql or "").strip().rstrip(";"))
    return "".join(p if i % 2 else re.sub(r"\s*([(),=<>])\s*", r"\1", _WS.sub(" ", p)).lower() for i, p in enumerate(parts)).strip()


def add_questions(bank: dict, new: Any, *, reason: str, round_no: int | None = None,
                  time_shift: dict[str, dict] | None = None) -> dict[str, Any]:
    """Append questions to the bank, each with the round and the reason it was added for. One without an id gets the
    next free one, in the bank's own numbering. All or none: what check refuses in a bank is refused here."""
    items = new if isinstance(new, list) else (new.get("questions") if isinstance(new, dict) and "questions" in new else [new])
    problems = [] if reason.strip() else ["give a reason: what the bank doesn't test without it"]
    if not items or not all(isinstance(q, dict) for q in items):
        return {"ok": False, "problems": problems + ["give a question object, a list of them, or {\"questions\": [...]}"]}
    have = bank.setdefault("questions", [])
    ids = {str(q.get("id")) for q in have}
    numbered = [m for m in (re.fullmatch(r"(\D*)(\d+)", i) for i in ids) if m]
    last = max(numbered, key=lambda m: int(m.group(2))) if numbered else None
    prefix, width, n = (last.group(1), len(last.group(2)), int(last.group(2))) if last else ("Q", 3, 0)
    texts = {_WS.sub(" ", str(q.get("question") or "")).strip().casefold(): q.get("id") for q in have}
    sqls = {_same_sql_key(q["sql"]): q.get("id") for q in have if str(q.get("sql") or "").strip()}
    ready = []
    for q in items:
        q = {"domain_claims": [], "expected": {"source": "none"}, **copy.deepcopy(q)}
        if not q.get("id"):
            n += 1
            while f"{prefix}{n:0{width}d}" in ids:
                n += 1
            q["id"] = f"{prefix}{n:0{width}d}"
        if str(q["id"]) in ids:
            problems.append(f"{q['id']} is already in the bank")
        ids.add(str(q["id"]))
        same = texts.get(_WS.sub(" ", str(q.get("question") or "")).strip().casefold())
        if same:
            problems.append(f"{q['id']}: the bank already asks this ({same})")
        key = _same_sql_key(str(q.get("sql") or ""))
        if key and key in sqls and not same:
            problems.append(f"{q['id']}: the same SQL as {sqls[key]}, so it tests nothing new: change what it asks, or "
                            f"edit {sqls[key]}'s wording (question-edit)")
        texts.setdefault(_WS.sub(" ", str(q.get("question") or "")).strip().casefold(), q["id"])
        if key:
            sqls.setdefault(key, q["id"])
        q["added"] = {"round": round_no, "reason": reason.strip()}
        ready.append({"id": q.pop("id"), **q})
    checked = check_bank({**bank, "questions": ready}, time_shift)
    own = tuple(f"{q['id']}:" for q in ready)
    problems += [p for p in checked["problems"] if p.startswith(own)]
    if problems:
        return {"ok": False, "problems": problems}
    have += ready
    out = {"ok": True, "added": [q["id"] for q in ready], "questions": len(have)}
    warned = [w for w in checked["warnings"] if w.startswith(own)]
    bare = [q["id"] for q in ready if not q.get("best_answer") and (q.get("expected") or {}).get("source") == "none"]
    if bare:
        warned.append(f"{', '.join(bare)}: no best answer and no expected value yet, so nothing grades them (best-answer)")
    return {**out, **({"warnings": warned} if warned else {})}


def question_versions(q: dict) -> dict[str, int]:
    """How many times each part of a question was rewritten: a verdict that moves after one moved with the question."""
    return {"question": len(q.get("question_history") or []), "sql": len(q.get("sql_history") or []),
            "best_answer": len((q.get("best_answer") or {}).get("history") or [])}


def carry_results(bank: dict, results: dict, earlier: list[dict]) -> dict[str, Any]:
    """`results` (some of the bank's questions) completed with earlier runs' results for the rest, newest run first.
    Each one says which run it is from. One whose SQL has changed since, or was run on another model, isn't carried:
    it needs a run. `not_carried` says which and why."""
    model = str(bank.get("model") or "")
    have = {r.get("id") for r in results.get("results") or []}
    rows = list(results.get("results") or [])
    left: dict[str, list[str]] = {}
    for q in bank.get("questions") or []:
        if q.get("id") in have:
            continue
        for doc in earlier:
            res = next((x for x in doc.get("results") or [] if x.get("id") == q.get("id")), None)
            if res is None:
                continue
            best = (q.get("best_answer") or {}).get("sql") or ""
            now = (svm.inject_model(q["sql"], model) if (q.get("sql") or "").strip() else "",
                   svm.inject_model(best, model) if best.strip() else "")
            if now == (res.get("sql") or "", (res.get("best_run") or {}).get("sql") or ""):
                rows.append({**res, "carried_from": res.get("carried_from") or doc.get("generated") or "an earlier run"})
            else:
                was = str(doc.get("model") or "")
                left.setdefault(f"the earlier run is of another model ('{was}', this bank's is '{model}')"
                                if was and was.casefold() != model.casefold() else
                                "its SQL has changed since that run", []).append(str(q.get("id")))
            break
    return {**results, "results": rows, **({"not_carried": left} if left else {})}


_SQL_NAME = re.compile(r"""'(?:[^']|'')*'|--[^\n]*|/\*.*?\*/|"((?:[^"]|"")*)"|([A-Za-z_]\w*)""", re.S)


def names_in_sql(sql: str) -> set[str]:
    """Every name a query can mean, in lower case: SQL takes a one-word name without quotes. Keywords and aliases come
    along, so a metric called like one counts as read. Text values and comments name nothing."""
    return {(m.group(1).replace('""', '"') if m.group(1) is not None else m.group(2)).casefold()
            for m in _SQL_NAME.finditer(sql or "") if m.group(1) is not None or m.group(2)}


def names_in_bank(bank: dict) -> set[str]:
    """What the bank's questions read: the names in their SQL and in their best answers."""
    return {n for q in bank.get("questions") or [] for sql in (q.get("sql"), (q.get("best_answer") or {}).get("sql"))
            for n in names_in_sql(sql or "")}


def metrics_in_bank(bank: dict, scope: dict) -> dict[str, Any]:
    """Which of the model's metrics the bank's questions read: what a set of metrics costs (every analyst session reads
    its names and descriptions) against what it answers."""
    used = names_in_bank(bank)
    names = [str(m.get("name")) for m in scope.get("metrics") or []]

    def formula(m: dict) -> str:      # an export writes [Name] where the connector writes {Name}
        return re.sub(r"\[([^\[\]]+)\]", r"{\1}", str(m.get("formula") or ""))
    inside = {o for m in scope.get("metrics") or [] for o in formula_operands(formula(m), names)
              if o != str(m.get("name"))}
    idle = [n for n in names if n.casefold() not in used]
    return {"metrics": len(names), "read_by_questions": len(names) - len(idle),
            "only_inside_other_metrics": [n for n in idle if n in inside], "unused": [n for n in idle if n not in inside]}


def freeze_baselines(bank: dict, results: dict, ids: list[str], *, round_no: int | None, note: str = "",
                     force: bool = False) -> dict[str, Any]:
    """Save reviewed answers of ungraded questions as baselines (in place on `bank`)."""
    by_id = {r.get("id"): r for r in results.get("results") or []}
    done, skipped = [], []
    for q in bank.get("questions") or []:
        if q.get("id") not in ids:
            continue
        res = by_id.get(q["id"])
        if (q.get("expected") or {}).get("source") not in (None, "none") and not force:
            skipped.append({"id": q["id"], "why": "has an expected value; a baseline is for ungraded questions"})
        elif not res or not res.get("ok"):
            skipped.append({"id": q["id"], "why": "no successful result to freeze"})
        else:
            q["baseline"] = {"rows": res.get("rows") or [], "round": round_no, "note": note}
            done.append(q["id"])
    missing = [i for i in ids if i not in {q.get("id") for q in bank.get("questions") or []}]
    return {"frozen": done, "skipped": skipped, "unknown": missing}


def path_taken(graded: dict) -> str:
    """How a graded question is answered: by its SQL, else by its label."""
    return str(graded.get("sql_path") or graded.get("expected_path") or "")


def grade_bank(bank: dict, results: dict, *, bank_dir: str = ".", tolerance: float | None = None,
               previous: dict | None = None, scope: dict | None = None) -> dict[str, Any]:
    metric_names = ([m.get("name") for m in (scope or {}).get("metrics") or []]
                    or [n for q in bank.get("questions") or [] for n in q.get("metrics") or []])
    by_id = {r.get("id"): r for r in results.get("results") or []}
    graded = []
    for q in bank.get("questions") or []:
        exp = q.get("expected") or {}
        item: dict[str, Any] = {"id": q.get("id"), "level": q.get("level"), "area": q.get("area"),
                                "use_case": q.get("use_case"), "expected_path": q.get("expected_path"),
                                "strength": exp.get("strength") or ("same_model" if exp.get("source") == "same_model_sql"
                                                                    else None),
                                "versions": question_versions(q)}
        if item["expected_path"] != "not_answerable":
            item["sql_path"] = sql_path(q.get("sql") or "", metric_names) or None
        res = by_id.get(q.get("id"))
        carried = (res or {}).get("carried_from")
        best_q = q.get("best_answer") or {}
        if best_q:
            item["best_answer_version"] = best_answer_version(q)
            if best_q.get("not_answerable"):
                item["best_answer"] = f"not answerable: {best_q['not_answerable']}"
        if carried:
            item["carried_from"] = carried       # an earlier run's answer: not this round's cost, nor its changes
        if res is not None:
            if not carried:
                item["cost"] = add_costs(res.get("cost"), (res.get("expected_run") or {}).get("cost"))
            if res.get("sql_warnings"):
                item["sql_warnings"] = list(res["sql_warnings"])
            brun = res.get("best_run") or {}
            if brun:
                if not carried:
                    item["best_cost"] = add_costs(brun.get("cost"))
                item["best_digest"] = rows_digest(brun.get("rows")) if brun.get("ok") else None
                if not brun.get("ok"):
                    item["best_answer_error"] = brun.get("error")
        if res is None:
            item["verdict"] = "not_run"
        elif res.get("skipped"):
            item["verdict"] = "ungraded" if q.get("expected_path") == "not_answerable" else "error"
            item["note"] = res.get("error")
            item["no_sql"] = True
        elif not res.get("ok"):
            # a timeout says the query is slow, not that the model answered wrong
            timed = bool(re.search(r"timed?\s*out|timeout|deadline exceeded", str(res.get("error") or ""), re.I))
            item.update({"verdict": "timeout" if timed else "error", "note": res.get("error")})
        else:
            ref, why = _reference_rows(q, res, bank_dir)
            tol = exp.get("tolerance", tolerance if tolerance is not None else 1e-6)
            outside = exp.get("source") in ("inline", "reference_file")
            best = res.get("best_run") or {}
            if not outside and best.get("ok"):
                # no outside reference: the best answer ranks above a plain same-model check
                ref, why = list(best.get("rows") or []), ""
                item["strength"], item["graded_against"] = "best_answer", "best_answer"
            if ref is None:
                item.update({"verdict": "ungraded" if why == "no expected value" else "error", "note": why})
            else:
                graded_against = item.get("graded_against") or ("expected" if exp.get("source") == "same_model_sql"
                                                                else "reference")
                ref_sql = ((q.get("best_answer") or {}).get("sql") if graded_against == "best_answer"
                           else exp.get("sql")) or ""
                verdict, cmp, err = _compare(q, res.get("rows") or [], ref, tol,
                                             ("question", graded_against.replace("_", " ")),
                                             (q.get("sql") or "", ref_sql))
                item["verdict"] = verdict
                if cmp:
                    item["comparison"] = cmp
                if err:
                    item["note"] = err
            if outside and best.get("ok") and ref is not None:   # an outside reference checks the best answer too
                item["best_vs_reference"] = _compare(q, best.get("rows") or [], ref, tol, ("best answer", "reference"),
                                                     ((q.get("best_answer") or {}).get("sql") or "", ""))[0]
            item["seconds"] = res.get("seconds")
            item["rows_digest"] = rows_digest(res.get("rows"))
            if item["verdict"] == "ungraded" and q.get("baseline") and res.get("ok"):
                item.update(baseline_check(q, res))
        graded.append(item)

    summary: dict[str, Any] = {"total": len(graded), "by_verdict": {}, "by_level": {}, "by_expected_path": {},
                               "by_strength": {}, "by_use_case": {}}
    for g in graded:
        summary["by_verdict"][g["verdict"]] = summary["by_verdict"].get(g["verdict"], 0) + 1
        for key, val in (("by_level", str(g["level"])), ("by_expected_path", str(g["expected_path"])),
                         ("by_strength", str(g["strength"])), ("by_use_case", str(g["use_case"]))):
            bucket = summary[key].setdefault(val, {})
            bucket[g["verdict"]] = bucket.get(g["verdict"], 0) + 1
    summary["cost"] = {"answers": add_costs(*[g.get("cost") for g in graded]),
                       "best_answers": add_costs(*[g.get("best_cost") for g in graded]), "by_level": {}}
    for g in graded:
        lvl = summary["cost"]["by_level"].setdefault(str(g["level"]), {"answers": add_costs(), "best_answers": add_costs()})
        lvl["answers"] = add_costs(lvl["answers"], g.get("cost"))
        lvl["best_answers"] = add_costs(lvl["best_answers"], g.get("best_cost"))
    summary["cost"]["model_description"] = results.get("semantics_cost")
    summary["cost"]["note"] = (f"connector I/O only: SQL sent plus replies received, ~{CHARS_PER_TOKEN} characters "
                               f"per token; Claude's own reasoning is not included")
    n_carried, n_not = (sum(1 for g in graded if test(g)) for test in (
        lambda g: g.get("carried_from"), lambda g: g["verdict"] == "not_run"))
    summary["run"] = {"kind": "full" if not n_carried and not n_not else "partial",
                      "questions_run": len(graded) - n_carried - n_not, "carried": n_carried, "not_run": n_not}
    if results.get("not_carried"):
        summary["run"]["not_carried"] = results["not_carried"]
    if n_carried:
        summary["run"]["note"] = ("carried verdicts come from earlier runs: the model may have changed since, so they "
                                  "say nothing about this round")
    answerable = [g for g in graded if g.get("expected_path") != "not_answerable"]
    # counted from the SQL, not from the label someone gave the question; the label only where the SQL can't tell
    governed = sum(1 for g in answerable if path_taken(g) == "governed_metric")
    size = (results.get("semantics_cost") or {}).get("est_tokens")
    summary["coverage"] = {"governed_metric": governed, "answerable": len(answerable),
                           "share": round(governed / len(answerable), 3) if answerable else None,
                           "description_tokens": size, **(metrics_in_bank(bank, scope) if scope else {})}
    if previous:
        was = ((previous.get("summary") or {}).get("cost") or {}).get("model_description") or {}
        before_paths = [path_taken(g) for g in previous.get("questions") or [] if g.get("expected_path") != "not_answerable"]
        by_sql = any(g.get("sql_path") for g in previous.get("questions") or [])   # else counted from labels: not comparable
        summary["coverage"]["before"] = {
            "governed_metric": sum(1 for x in before_paths if x == "governed_metric") if by_sql else None,
            "answerable": len(before_paths),
            "description_tokens": was.get("est_tokens")}
    summary["baseline"] = {}
    for g in graded:
        if g.get("baseline"):
            summary["baseline"][g["baseline"]] = summary["baseline"].get(g["baseline"], 0) + 1
    out: dict[str, Any] = {"version": 1, "model": bank.get("model"), "summary": summary, "questions": graded,
                           "baseline_changes": [g["id"] for g in graded if g.get("baseline") == "changed"]}
    if previous:
        before = {g.get("id"): g.get("verdict") for g in previous.get("questions") or []}
        prev = {g.get("id"): g for g in previous.get("questions") or []}
        changes: list[dict[str, Any]] = []
        for g in graded:
            if g["id"] not in before or before[g["id"]] == g["verdict"] or g.get("carried_from"):
                continue
            then = prev[g["id"]].get("versions")     # a verdict that moved with its question, not with the model
            edited = [k for k, n in g["versions"].items() if then and n != then.get(k, 0)]
            changes.append({"id": g["id"], "before": before[g["id"]], "after": g["verdict"],
                            **({"edited": edited} if edited else {})})
        out["changes"] = changes
        out["regressions"] = [c["id"] for c in changes if c["before"] == "pass"]
        moved, overridden, suspicious = [], [], []
        for g in graded:
            if g.get("carried_from"):
                continue
            p = prev.get(g["id"]) or {}
            if not (p.get("best_digest") and g.get("best_digest")) or p["best_digest"] == g["best_digest"]:
                continue
            if p.get("best_answer_version") == g.get("best_answer_version"):
                moved.append(g["id"])            # same SQL, different result: the data or model changed under it
                if g.get("verdict") == "pass" and p.get("verdict") != "pass" and \
                        p.get("rows_digest") != g.get("rows_digest"):
                    suspicious.append(g["id"])   # both answers moved this round and now agree: check why
            else:
                overridden.append(g["id"])
        out["best_answer_moved"], out["best_answer_overridden"] = moved, overridden
        out["suspicious_agreement"] = suspicious
        # Answerability: questions that could not run before and now do, and paths that got simpler.
        rank = {p: i for i, p in enumerate(PATHS)}
        runnable_before = {g.get("id") for g in previous.get("questions") or []
                           if g.get("verdict") not in ("error", "timeout", "not_run") and not g.get("no_sql")
                           and not str(g.get("note") or "").startswith("no sql")}
        newly, simpler = [], []
        for g in graded:
            p = prev.get(g["id"])
            if not p or g.get("carried_from"):
                continue
            if g["id"] not in runnable_before and g.get("verdict") not in ("error", "timeout", "not_run") and not g.get("no_sql"):
                newly.append(g["id"])
            both = p.get("sql_path") and g.get("sql_path")
            before_path, after_path = (p["sql_path"], g["sql_path"]) if both else (p.get("expected_path"), g.get("expected_path"))
            if before_path in rank and after_path in rank and rank[after_path] < rank[before_path]:
                simpler.append({"id": g["id"], "before": before_path, "after": after_path})
        out["answerability"] = {"newly_runnable": newly, "simpler_path": simpler,
                                "governed_now": sum(1 for g in graded if path_taken(g) == "governed_metric"),
                                "governed_before": out["summary"]["coverage"]["before"]["governed_metric"]}
    return out


# ── plan ─────────────────────────────────────────────────────────────────────────────────────

DERIVED_METRIC_KINDS = ("create_conditional_metric", "create_compound_metric", "create_level_metric",
                        "create_weighted_average", "create_time_shift_metric")


def new_fact_metric_order_problems(findings: list[dict]) -> list[str]:
    """A derived metric that reads a fact metric this plan adds (add_column_fact_metric, always phase 3) must run after
    phase 3's republish: refuse a finding that would create it in phase 3 or earlier (seen 2026-11-18)."""
    new = {str((a.get("args") or {}).get("name") or "").strip().casefold()
           for f in findings for a in f.get("actions") or [] if a.get("kind") == "add_column_fact_metric"} - {""}
    if not new:
        return []

    def reads(value: Any) -> set[str]:
        if isinstance(value, dict):
            return set().union(*(reads(v) for v in value.values())) if value else set()
        if isinstance(value, list):
            return set().union(*(reads(v) for v in value)) if value else set()
        text = str(value or "").casefold()
        return {n for n in new if re.search(r"(?<![\w])" + re.escape(n) + r"(?![\w])", text)}

    out = []
    for f in findings:
        phase = _phase_of(f)
        if phase is None or phase > FIXED_PHASE_KINDS["add_column_fact_metric"]:
            continue
        hit = sorted({n for a in f.get("actions") or [] if a.get("kind") in DERIVED_METRIC_KINDS
                      for n in reads({k: v for k, v in (a.get("args") or {}).items()
                                      if k not in ("name", "description")})})
        if hit:
            out.append(f"{f.get('id')}: its derived metric(s) read {hit}, fact metric(s) this plan adds in phase 3, but "
                       f"the finding is in phase {phase}, so they would be created before phase 3's republish. Set the "
                       f"finding's \"phase\": 4 (its add_column_fact_metric still runs in phase 3)")
    return out


def no_change(f: dict) -> bool:
    """A finding decided as "no change": an explicit empty action list (`actions: []`), not covered by another
    finding. A finding with no `actions` key at all still becomes a manual step from its recommendation."""
    return isinstance(f.get("actions"), list) and not f["actions"] and not f.get("covered_by")


def no_change_note(f: dict) -> str:
    """The note a no-change finding's step prints: what was decided (rework note, then the decision's note), not
    the proposal it started from."""
    text = _one_line(f.get("rework_note") or f.get("decision_note") or f.get("recommendation") or f.get("title")
                     or "decided to leave the model as it is")
    return text if text.lower().startswith("no model change") else "No model change: " + text


def _one_line(text: Any) -> str:
    if isinstance(text, (list, tuple)):
        text = " ".join(str(x) for x in text)
    return " ".join(str(text or "").split())


def _phase_of(f: dict) -> int | None:
    if f.get("phase") in PHASES:
        return int(f["phase"])
    return CATEGORY_PHASE.get(str(f.get("category") or ""))


# actions that change only derived metrics (or nothing): attributes, tables, joins and the data stay as they were, so a
# verify round can reuse the previous round's attribute profiles and join paths (seen 2026-11-18: ~120 identical queries
# re-run after a phase that rewrote one derived metric)
METRIC_ONLY_KINDS = ("create_conditional_metric", "create_compound_metric", "delete_derived_metric",
                     "create_level_metric", "create_weighted_average", "create_time_shift_metric", "publish", "certify",
                     "write_ai_descriptions")


def planned_structural_actions(plan: dict, phases: list[int]) -> list[str]:
    """structural_actions read from the plan whose scripts ran: what its steps in `phases` do, whatever the
    findings list for other rounds or other phases."""
    files = plan.get("files") or {}
    out = []
    for ph in plan.get("phases") or []:
        if ph.get("phase") not in phases or ph.get("blocked_by"):
            continue
        for st in ph.get("steps") or []:
            kind = st.get("kind")
            if kind in METRIC_ONLY_KINDS or not (st.get("apply") or st.get("manual")):
                continue
            if kind == "rename_describe":
                argv = [str(x) for x in (st.get("apply") or {}).get("argv") or []]
                items = [it for rel, body in files.items() if rel in argv and isinstance(body, dict)
                         for it in body.get("items") or []]
                if items and not any((it or {}).get("new_name") for it in items):
                    continue
            out.append(f"{st.get('finding')}: {kind}")
    return list(dict.fromkeys(out))


def structural_actions(findings_doc: dict | None, phases: list[int] | None,
                       plan: dict | None = None) -> list[str] | None:
    """The applied actions (of `phases`) that may change attributes, tables, joins or data, as 'F001: kind'. None
    when that can't be told (no findings or no phases): treat as structural. A rename_describe that renames
    nothing (descriptions only) is not structural. With the plan that was applied, its steps decide; without
    it, every action the findings place in those phases counts, except those of findings nobody approved."""
    if plan and phases:
        return planned_structural_actions(plan, phases)
    if not findings_doc or not phases:
        return None
    out = []
    for f in findings_doc.get("findings") or []:
        if f.get("status") in ("declined", "proposed") and not f.get("applied_phases"):
            continue   # never reached the model
        for a in f.get("actions") or []:
            if action_phase(f, a) not in phases:
                continue
            kind = a.get("kind")
            if kind in METRIC_ONLY_KINDS:
                continue
            if kind == "rename_describe" and not any(
                    (it or {}).get("new_name") for it in ((a.get("args") or {}).get("items") or [])):
                continue
            out.append(f"{f.get('id')}: {kind}")
    return list(dict.fromkeys(out))


def _phase_list(values: list[str] | None) -> list[int]:
    return [int(p) for p in re.split(r"[,\s]+", " ".join(values or [])) if p.strip().isdigit()]


def reuse_profiles(scope: dict, old_scope: dict) -> int:
    """Copy the old scope's attribute profiles onto attributes with the same name and type; returns how many."""
    old = {a["name"]: a for a in old_scope.get("attributes") or []}
    n = 0
    for a in scope.get("attributes") or []:
        o = old.get(a["name"])
        if o and o.get("type") == a.get("type") and o.get("profile") and "error" not in o["profile"]:
            a["profile"] = o["profile"]
            n += 1
    return n


def action_phase(f: dict, action: dict) -> int | None:
    """The phase an action runs in: merged and fixed-phase kinds have a set phase, the rest run in the finding's."""
    return PHASED_KINDS.get(str(action.get("kind") or "")) or _phase_of(f)


def _dependency_in_model(d: dict) -> bool:
    """A dependency is met when its actions reached the model (`applied_phases` covers every phase they run in),
    whatever its status: a finding can be `failed` on a test while its change is in the model."""
    applied = d.get("applied_phases")
    if not isinstance(applied, list) or not applied:
        return False
    done = {int(p) for p in applied if str(p).isdigit()}
    phases = {action_phase(d, a) for a in d.get("actions") or []} or {_phase_of(d)}
    return all(p in done for p in phases if p is not None)


def applied_phase_set(f: dict) -> set[int]:
    """The phases whose actions for this finding reached the model."""
    applied = f.get("applied_phases")
    return {int(p) for p in applied if str(p).isdigit()} if isinstance(applied, list) else set()


def pending_actions(f: dict) -> list[dict]:
    """Actions of an applied or verified finding whose phase isn't in its `applied_phases` yet. A finding can
    span phases (a metric in phase 4, its description in phase 6): verifying the first part must not drop the
    rest from the plan."""
    if f.get("status") not in ("applied", "verified") or not isinstance(f.get("applied_phases"), list):
        return []
    done = applied_phase_set(f)
    return [a for a in f.get("actions") or [] if action_phase(f, a) not in done]


def action_label(f: dict, a: dict) -> str:
    """'phase 5 create_conditional_metric 'active customers'': an action in a message."""
    args = a.get("args") or {}
    name = args.get("name") or args.get("object_name") or args.get("attribute") or args.get("remove")
    return f"phase {action_phase(f, a)} {a.get('kind')}" + (f" '{name}'" if name else "")


def scope_names(scope: dict | None) -> set[str] | None:
    """Names of the model's attributes and metrics, casefolded, '__form' and dedup suffixes off; None with no scope.
    'orders (2026)' stays itself: it says nothing about an object named 'orders'."""
    if not scope:
        return None
    listed = [str(o.get("name") or "").casefold().split("__", 1)[0] for k in ("attributes", "metrics")
              for o in scope.get(k) or []]
    return {n for x in listed for n in (x, _DEDUP_SUFFIX.sub("", x)) if n} or None


def applied_state(f: dict, a: dict, names: set[str] | None) -> str:
    """'applied', 'to run' or 'unclear' for an action of an approved or modified finding. The phase alone can't say:
    a rework keeps actions that ran in an applied phase and can add new ones to that same phase. Marks decide
    first (`"applied": true`, `"reapply": true`); then whether the model has the object a create makes. A create with
    `replace` writes its object in place, so it runs. rename_describe is decided item by item (settle_renames)."""
    args = a.get("args") or {}
    if a.get("reapply") is True or action_phase(f, a) not in applied_phase_set(f):
        return "to run"
    if a.get("applied") is True:
        return "applied"
    if a.get("kind") == "rename_describe" or (a.get("kind") in NAMED_CREATE_KINDS and args.get("replace")):
        return "to run"
    if a.get("kind") == "merge_attributes" and args.get("remove") and names is not None:
        return "to run" if str(args["remove"]).casefold() in names else "applied"
    if a.get("kind") in NAMED_CREATE_KINDS and args.get("name") and names is not None:
        return "applied" if str(args["name"]).casefold() in names else "to run"
    return "unclear"


def not_yet_applied(f: dict, names: set[str] | None = None) -> tuple[dict | None, list[dict], list[dict]]:
    """(the finding with only the actions still to run, the ones left out as applied, the ones nobody can tell) for an
    approved or modified finding. An action that ran must not run again (it would create or rename over what it
    made), and a new one must not be dropped, so the unclear ones stay in and are the caller's to refuse. The
    finding is None when nothing is left."""
    acts = f.get("actions") or []
    if not applied_phase_set(f) or not acts:
        return f, [], []
    state = [applied_state(f, a, names) for a in acts]
    gone = [a for a, st in zip(acts, state) if st == "applied"]
    unclear = [a for a, st in zip(acts, state) if st == "unclear"]
    rest = [a for a, st in zip(acts, state) if st != "applied"]
    if not gone or not rest:
        return (f if rest else None), gone, unclear
    phases_left = [p for p in (action_phase(f, a) for a in rest) if p is not None]
    republish = bool(f.get("republish")) and any(a.get("kind") not in NO_REPUBLISH_MERGED for a in rest)
    return {**f, "actions": rest, "phase": min(phases_left) if phases_left else f.get("phase"),
            "republish": republish}, gone, unclear


def settle_renames(chosen: list[dict], every: list[dict], names: set[str] | None) -> tuple[list[str], list[str]]:
    """Drop, in place, the renames of partly applied findings that already ran: (dropped, unclear). One that frees a
    name runs with the phase that creates the new object, not in the rename phase (see free_names_ahead), so
    `applied_phases` lists the creating phase only; run again, it would rename the new object. The model having the
    new name says it ran. If it doesn't, and the current name now belongs to an object an applied phase created,
    an approved or modified finding is unclear (the rename may be new); an applied or verified one ran it."""
    created: dict[str, set[int]] = {}
    for f in every:
        for a in f.get("actions") or []:
            args, phase = a.get("args") or {}, action_phase(f, a)
            if a.get("kind") in NAMED_CREATE_KINDS and args.get("name") and not args.get("replace") and \
                    not a.get("reapply") and phase in applied_phase_set(f) and phase < MERGED_KINDS["rename_describe"]:
                created.setdefault(str(args["name"]).casefold(), set()).add(phase)
    dropped: list[str] = []
    unclear: list[str] = []
    emptied: list[dict] = []
    for f in chosen:
        acts: list[dict] = []
        done = applied_phase_set(f)
        for a in f.get("actions") or []:
            items = (a.get("args") or {}).get("items")
            if a.get("kind") != "rename_describe" or not isinstance(items, list) or not done or a.get("reapply"):
                acts.append(a)
                continue
            keep = []
            for it in items:
                cur = str((it or {}).get("current_name") or "").casefold() if isinstance(it, dict) else ""
                new = str((it or {}).get("new_name") or "").casefold() if isinstance(it, dict) else ""
                taken = bool(created.get(cur, set()) & done)
                if not new or new == cur or not (taken or action_phase(f, a) in done):
                    keep.append(it)
                    continue
                what = f"{f['id']}: '{it['current_name']}' -> '{it['new_name']}'"
                if (names is not None and new in names) or a.get("applied") is True or \
                        (taken and f.get("status") in ("applied", "verified")):
                    dropped.append(what)
                else:
                    keep.append(it)
                    unclear += [what] if taken else []
            if keep or not items:
                acts.append({**a, "args": {**a["args"], "items": keep}} if len(keep) != len(items) else a)
        if f.get("actions") and acts != f["actions"]:
            f["actions"] = acts
            emptied += [f] if not acts else []
    chosen[:] = [f for f in chosen if not any(f is e for e in emptied)]
    return dropped, unclear


def _arg_list(value: Any) -> list[str]:
    if value is None:
        return []
    return [str(v) for v in (value if isinstance(value, list) else [value])]


def entity_args(args: dict) -> list[str]:
    """--entity-attribute once per attribute of the value's grain (`entity_attribute`: a name or a list)."""
    return [x for e in _arg_list(args.get("entity_attribute")) for x in ("--entity-attribute", e)]


def filter_attributes(args: dict) -> list[str]:
    """The attributes a create_conditional_metric action filters on: its list, `and` lists and ranges."""
    more = [c[0] for key in ("and", "ranges") for c in args.get(key) or [] if isinstance(c, list) and c]
    return [str(x) for x in [args.get("attribute")] + more if x]


def compound_formula_problem(formula: str) -> str | None:
    """Why build_mosaic.py create-compound-metric would refuse this formula (syntax only), or None."""
    import build_mosaic   # the command's own parser; imported here to keep assess_model's start-up light
    return build_mosaic.compound_formula_problem(formula)


_DISPLAY_AGG = re.compile(r"\b(sum|avg|average|count|min|max|median|stdev|var)\s*\(", re.I)


def compound_from_display(formula: str) -> str:
    """A derived metric's formula as get_semantics shows it (Sum({Sales}) / Count(Order (ID)) * 100), in the
    syntax create-compound-metric reads: each aggregate call and each {metric} becomes one [operand], so the
    constant and blank checks can read the model's own metrics. '' when there is nothing to read."""
    out: list[str] = []
    labels: dict[str, str] = {}
    i, text = 0, formula or ""
    while i < len(text):
        m = _DISPLAY_AGG.match(text, i) if (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")) else None
        if m:
            depth, j = 0, m.end() - 1
            while j < len(text):
                depth += {"(": 1, ")": -1}.get(text[j], 0)
                if depth == 0:
                    break
                j += 1
            if depth:
                return ""
            call = re.sub(r"\s+", "", text[i:j + 1]).lower()   # the same call twice is the same operand
            labels.setdefault(call, f"[operand {len(labels) + 1}]")
            out.append(labels[call])
            i = j + 1
            continue
        out.append(text[i])
        i += 1
    converted = re.sub(r"\{([^{}]+)\}", r"[\1]", "".join(out))
    converted = re.sub(r"(\[[^\]]*\])|\b([A-Za-z_]\w*)\b(?!\s*[(.])",             # a one-word metric has no braces
                       lambda m: m.group(1) or f"[{m.group(2)}]", converted)
    return converted if "[" in converted else ""


def compound_constant_warnings(formula: str) -> list[str]:
    """Constants Mosaic reads badly in this formula (build_mosaic.compound_constant_warnings)."""
    import build_mosaic
    return build_mosaic.compound_constant_warnings(formula)


def time_shift_period(function: str) -> str:
    """'PreviousMonth' / 'MonthToDate' -> 'month'."""
    return re.sub(r"^Previous|ToDate$", "", function).lower()


def time_shift_problems(args: dict) -> list[str]:
    """Why create-time-shift-metric would refuse these args (offline)."""
    out = []
    fn = str(args.get("function") or "")
    if fn and fn not in TIME_SHIFT_FUNCTIONS:
        out.append(f"function must be one of {', '.join(TIME_SHIFT_FUNCTIONS)} (got '{fn}')")
    elif fn and fn not in TIME_SHIFT_VERIFIED:
        out.append(f"{fn} is not yet verified live (verified: {', '.join(TIME_SHIFT_VERIFIED)}); check it on a "
                   f"scratch model first: create-time-shift-metric refuses it without --unverified-ok")
    periods = args.get("periods")
    if periods not in (None, ""):
        if fn.endswith("ToDate"):
            out.append(f"periods applies to Previous* functions only, not {fn}")
        elif isinstance(periods, bool) or not isinstance(periods, int) or periods < 1:
            out.append(f"periods must be a whole number of 1 or more (got {periods!r})")
    agg = args.get("aggregation")
    if agg not in (None, "") and agg not in TIME_SHIFT_AGGREGATIONS:
        out.append(f"aggregation must be one of {', '.join(TIME_SHIFT_AGGREGATIONS)} (got '{agg}')")
    return out


def time_shift_risk(args: dict) -> str:
    """How a time-shift metric reads through the connector (seen live 2026-11-17 for PreviousMonth, PreviousYear and
    YearToDate)."""
    fn = str(args.get("function") or "")
    period = time_shift_period(fn) or "period"
    attr = args.get("time_attribute") or "its time attribute"
    finer = [p for p in (time_shift_groupings(fn) if fn in TIME_SHIFT_FUNCTIONS else []) if p != period]
    also = f" or a finer one: {', '.join(finer)}" if finer else ""
    return (f"Reads right only grouped AND filtered by the {period} of '{attr}' (its ({period}) attribute{also}), not by "
            f"the base date. Without that {period} in GROUP BY it returns UNSHIFTED values with no error (no grouping, "
            f"grouped by a deal or a parent date, even with a latest-period flag), or blank (a coarser period, or "
            f"one {period} filtered but not grouped). With it, a latest-period flag or an attribute that changes "
            f"between {period}s reads blank, and a base-date filter blanks a range's first {period} (seen live for "
            f"PreviousMonth, 17 Nov). Say so in its description.")


def description_length_problems(action: dict) -> list[str]:
    """Descriptions over DESCRIPTION_LIMIT, which every build_mosaic.py command refuses at its dry run: an
    action's args.description and each rename_describe item's."""
    kind = action.get("kind")
    args = action.get("args") or {}
    texts = [(args.get("name") or args.get("object_id") or "", args.get("description"))]
    items = args.get("items")
    if kind == "rename_describe" and isinstance(items, list):
        texts += [(it.get("current_name") or it.get("object_type") or "", it.get("description"))
                  for it in items if isinstance(it, dict)]
    return [f"{kind}: the description of '{label}' is {len(str(text))} characters, over {DESCRIPTION_LIMIT}"
            for label, text in texts if text is not None and len(str(text)) > DESCRIPTION_LIMIT]


def compound_join_warning(fid: str, args: dict) -> str | None:
    """A tree compound without join: outer drops rows whose operand is blank (derived-metrics note §0d rule 7)."""
    if args.get("join"):
        return None
    return (f"{fid}: compound '{args.get('name')}' has no join, so a row whose operand has no data drops from the "
            f"result; set join: outer, or join: inner when dropping those rows is intended")


def action_commands(action: dict, model_id: str, python: str = "python3") -> dict[str, Any]:
    """One finding action → {"dry_run": argv | None, "apply": argv | None, "manual": text | None,
    "problems": [...]}."""
    kind = action.get("kind")
    a = action.get("args") or {}
    base = [python, BUILD_SCRIPT]
    problems: list[str] = []

    def need(*keys: str) -> None:
        for k in keys:
            if a.get(k) in (None, "", []):
                problems.append(f"{kind}: missing args.{k}")

    def opt(argv: list[str], flag: str, key: str) -> None:
        if a.get(key) not in (None, "", []):
            argv += [flag, str(a[key])]

    for key in ("name", "column", "source_metric", "entity_attribute", "attribute"):   # templates from roles.json
        if re.fullmatch(r"<[^<>]*>", str(a.get(key) or "").strip()):
            problems.append(f"{kind}: args.{key} is still a placeholder ({a[key]}); fill it in")
    for key, kinds in MODE_ARGS.items():   # a dropped mode flag turns a rewrite into a plain create
        if a.get(key) and kind not in kinds:
            problems.append(f"{kind}: args.{key} is not supported for this kind ({', '.join(kinds)} only), so the "
                            f"step would run as a plain create; drop it, or delete the object first")

    if kind == "create_conditional_metric":
        need("name")
        if bool(a.get("source_metric")) == bool(a.get("count_attribute")):
            problems.append(f"{kind}: give exactly one of args.source_metric or args.count_attribute")
        import build_mosaic   # the command's own range check; imported here to keep assess_model's start-up light
        for cond in a.get("ranges") or []:
            why = build_mosaic.range_problem(cond)
            if why:
                problems.append(f"{kind}: args.ranges {cond}: {why}")
        if bool(a.get("attribute")) != bool(a.get("elements")):
            problems.append(f"{kind}: args.attribute and args.elements go together (both for a filter, neither "
                            f"for a plain count or total)")
        elif not a.get("attribute") and not a.get("ranges") and (a.get("and") or a.get("level_rule")):
            problems.append(f"{kind}: args.and and args.level_rule need a filter (args.attribute and args.elements, or "
                            f"args.ranges); without one, give neither")
        if a.get("base_metric") and not a.get("count_attribute"):
            problems.append(f"{kind}: args.base_metric guides a count_attribute count only")
        argv = base + ["create-conditional-metric", "--model-id", model_id, "--name", str(a.get("name", ""))]
        opt(argv, "--source-metric", "source_metric")
        opt(argv, "--count-attribute", "count_attribute")
        opt(argv, "--base-metric", "base_metric")
        if a.get("attribute") or a.get("elements"):
            argv += ["--attribute", str(a.get("attribute", "")), "--elements"] + _arg_list(a.get("elements"))
        for cond in a.get("and") or []:
            if not isinstance(cond, list) or len(cond) < 2:
                problems.append(f"{kind}: each args.and entry is [attribute, value, ...]")
                continue
            argv += ["--and"] + [str(c) for c in cond]
        for cond in a.get("ranges") or []:
            if isinstance(cond, list) and len(cond) > 2:   # the operator as a word: '>' needs quoting in a shell
                argv += ["--range", str(cond[0]), build_mosaic.range_operator(cond[1]) or str(cond[1])] + \
                    [str(c) for c in cond[2:]]
        for flag, key in (("--function", "function"), ("--level-rule", "level_rule"),
                          ("--level-attribute", "level_attribute"), ("--format", "format"),
                          ("--description", "description")):
            opt(argv, flag, key)
        if a.get("replace"):
            argv.append("--replace")
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    if kind == "create_compound_metric":
        need("name", "formula")   # formula syntax and join are checked by check_findings, which plan runs first
        argv = base + ["create-compound-metric", "--model-id", model_id, "--name", str(a.get("name", "")),
                       "--formula", str(a.get("formula", ""))]
        for flag, key in (("--join", "join"), ("--format", "format"), ("--description", "description")):
            opt(argv, flag, key)
        if a.get("replace"):
            argv.append("--replace")
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    if kind == "create_level_metric":
        need("name", "source_metric", "entity_attribute")
        argv = base + ["create-level-metric", "--model-id", model_id, "--name", str(a.get("name", "")),
                       "--source-metric", str(a.get("source_metric", ""))] + entity_args(a)
        for flag, key in (("--inner", "inner"), ("--outer", "outer"), ("--format", "format"),
                          ("--description", "description")):
            opt(argv, flag, key)
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    if kind == "create_time_shift_metric":   # function, periods and aggregation are checked by check_findings
        need("name", "function", "time_attribute", "source_metric")
        argv = base + ["create-time-shift-metric", "--model-id", model_id, "--name", str(a.get("name", "")),
                       "--function", str(a.get("function", "")), "--time-attribute", str(a.get("time_attribute", "")),
                       "--source-metric", str(a.get("source_metric", ""))]
        for flag, key in (("--periods", "periods"), ("--aggregation", "aggregation"), ("--format", "format"),
                          ("--description", "description")):
            opt(argv, flag, key)
        if a.get("replace"):
            argv.append("--replace")
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    if kind == "create_weighted_average":
        need("name", "weight_metric", "entity_attribute")
        if bool(a.get("value_attribute")) == bool(a.get("value_metric")):
            problems.append(f"{kind}: give exactly one of args.value_attribute or args.value_metric")
        argv = base + ["create-weighted-average", "--model-id", model_id, "--name", str(a.get("name", ""))]
        opt(argv, "--value-attribute", "value_attribute")
        opt(argv, "--value-metric", "value_metric")
        argv += ["--weight-metric", str(a.get("weight_metric", ""))] + entity_args(a)
        for flag, key in (("--numerator-name", "numerator_name"), ("--denominator-name", "denominator_name"),
                          ("--format", "format"), ("--description", "description")):
            opt(argv, flag, key)
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    if kind == "delete_derived_metric":
        if not a.get("name") and not a.get("object_id"):
            problems.append(f"{kind}: missing args.name or args.object_id")
        argv = base + ["delete-derived-metric", "--model-id", model_id]
        argv += ["--object-id", str(a["object_id"])] if a.get("object_id") else ["--name", str(a.get("name", ""))]
        argv += ["--force"] if a.get("force") else []      # the dry run refuses what the delete would
        return {"dry_run": argv + ["--dry-run"], "apply": argv + ["--yes"], "manual": None, "problems": problems}
    if kind == "patch_model_object":
        need("kind")
        if not a.get("json_file"):   # plan writes args.body into the bundle and sets json_file
            problems.append(f"{kind}: give the request body in args.body (plan writes it into the bundle), or an "
                            f"existing file in args.json_file")
        target = ["--kind", str(a.get("kind", "")), "--model-id", model_id]
        if a.get("object_id"):
            target += ["--object-id", str(a["object_id"])]
        # the object as it was, to restore from: tenant data, so under ignore/exports/ (git ignores ignore/), not
        # the repo root the phase scripts run in. The "dry run" is only this read; the body is checked at apply.
        before = str(a.get("before_out") or f"ignore/exports/before_{a.get('object_id') or 'model'}.json")
        return {"dry_run": base + ["get-model-object"] + target + ["--out", before],
                "apply": base + ["patch-model-object"] + target + ["--json-file", str(a.get("json_file", "")),
                                                                    "--before-out", before, "--yes"],
                "manual": None, "problems": problems}
    if kind == "patch_fact_metrics":
        need("spec")
        argv = base + ["patch-fact-metrics", "--model-id", model_id, "--spec", str(a.get("spec", ""))]
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    if kind == "source_change":
        if not (a.get("change") or "").strip():
            problems.append(f"{kind}: missing args.change")
        elif _TYPE_CHANGE_TEXT.search(a.get("change") or ""):
            problems.append(f"{kind}: '{a.get('column') or a.get('change')}' looks like a column type change: use "
                            f"change_column_type (made in the model, no reload), or reword the change if the source "
                            f"values themselves must change")
        return {"dry_run": None, "apply": None, "manual": None, "problems": problems}
    if kind == "change_column_type":
        need("column", "type")
        t = str(a.get("type") or "").lower()
        if t and t not in COLUMN_TYPES:
            problems.append(f"{kind}: type '{a.get('type')}' is not one of {', '.join(COLUMN_TYPES)}")
        if t in ("date", "timestamp") and not a.get("date_format"):
            problems.append(f"{kind}: {t} needs args.date_format (the source pattern, e.g. yyyyMM)")
        argv = base + ["set-column-types", "--model-id", model_id] + column_type_set_args([a])
        opt(argv, "--table", "table")
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    if kind == "add_time_attributes":
        bad = [x for x in a.get("intervals") or [] if str(x).lower() not in TIME_INTERVALS]
        if not a.get("attribute") or not a.get("intervals") or bad:
            problems.append(f"{kind}: args need attribute and intervals from {', '.join(TIME_INTERVALS)}"
                            + (f" (unknown: {bad})" if bad else ""))
        names = a.get("names")
        if names is not None and not isinstance(names, dict):
            problems.append(f"{kind}: args.names is {{interval: name}}, e.g. {{\"year\": \"Year\"}}")
        elif names:
            stray = sorted(set(str(k).lower() for k in names) - {str(x).lower() for x in a.get("intervals") or []})
            if stray:
                problems.append(f"{kind}: args.names names intervals not in args.intervals: {stray}")
        return {"dry_run": [], "apply": [], "manual": None, "problems": problems}
    if kind == "rename_describe":
        items = a.get("items")
        if not isinstance(items, list) or not items:
            problems.append(f"{kind}: args.items must list object_type, current_name and new_name or description")
        for it in items if isinstance(items, list) else []:
            otype = str(it.get("object_type") or "").lower()
            if otype not in ("attribute", "fact_metric", "metric", "model"):
                problems.append(f"{kind}: '{it.get('current_name')}': object_type must be attribute, fact_metric, "
                                f"metric (a derived metric) or model")
            if otype == "model":
                if it.get("new_name") or it.get("description") is None:
                    problems.append(f"{kind}: a model item takes only a description")
                elif it.get("append"):
                    problems.append(f"{kind}: append is for attributes and metrics: give the model's whole description")
            elif not it.get("current_name") or not (it.get("new_name") or it.get("description") is not None):
                problems.append(f"{kind}: each item needs current_name and a new_name or description")
        argv = base + ["rename-describe", "--model-id", model_id, "--spec", RENAME_DESCRIBE_SPEC]
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    if kind == "add_column_attribute":   # one column as-is: an attribute role for a column read as a measure
        need("name", "column")
        argv = base + ["add-column-attribute", "--model-id", model_id, "--name", str(a.get("name", "")),
                       "--column", str(a.get("column", ""))]
        for flag, key in (("--description", "description"), ("--display-format", "display_format"),
                          ("--data-type", "data_type"), ("--table", "table")):
            opt(argv, flag, key)
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    if kind == "add_column_fact_metric":   # the reverse: a number held only as an attribute, made addable
        need("name", "column", "function")
        fn = str(a.get("function") or "").lower()
        if a.get("function") and fn not in FACT_METRIC_FUNCTIONS:
            problems.append(f"{kind}: function must be one of {', '.join(FACT_METRIC_FUNCTIONS)} (got "
                            f"'{a.get('function')}'): the aggregation the column's meaning calls for")
        argv = base + ["add-column-fact-metric", "--model-id", model_id, "--name", str(a.get("name", "")),
                       "--column", str(a.get("column", "")), "--function", fn]
        for flag, key in (("--format", "format"), ("--description", "description"), ("--table", "table")):
            opt(argv, flag, key)
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    if kind == "create_formula_attribute":
        need("name", "formula")
        if a.get("requested_by_user") is not True:
            problems.append(f"{kind}: '{a.get('name')}' is a derived attribute. Prefer a lookup table (faster at run "
                            f"time, and replaceable without deleting the metrics built on it); plan a derived "
                            f"attribute only when the user asks for one, then set args.requested_by_user")
        argv = base + ["create-formula-attribute", "--model-id", model_id, "--name", str(a.get("name", "")),
                       "--formula", str(a.get("formula", ""))]
        for flag, key in (("--description", "description"), ("--display-format", "display_format"),
                          ("--data-type", "data_type"), ("--table", "table")):
            opt(argv, flag, key)
        if a.get("update"):
            argv.append("--update")
        if a.get("unverified_ok"):
            argv.append("--unverified-ok")
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    if kind == "wire_relationships":
        rels = a.get("relationships")
        if not isinstance(rels, list) or not rels:
            problems.append(f"{kind}: args.relationships must list parent_attribute, child_attribute, type "
                            f"and (on a model with several tables) relationship_table")
        for r in rels if isinstance(rels, list) else []:
            missing = [k for k in ("parent_attribute", "child_attribute") if not r.get(k)]   # table: optional
            if missing:
                problems.append(f"{kind}: a relationship is missing {missing}")
            if r.get("type", "one_to_many") not in RELATIONSHIP_TYPES:
                problems.append(f"{kind}: type '{r.get('type')}' is not one of {', '.join(RELATIONSHIP_TYPES)}")
            was = r.get("retype_from")
            if was and (was not in RELATIONSHIP_TYPES or was == r.get("type", "one_to_many")):
                problems.append(f"{kind}: retype_from is the type the relationship has now (one of "
                                f"{', '.join(RELATIONSHIP_TYPES)}), and type the one it should get")
        argv = base + ["wire-relationships", "--model-id", model_id, "--hints", RELATIONSHIP_HINTS]
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    def source_names() -> dict:
        st = a.get("source_table")
        if isinstance(st, dict) and all(st.get(k) for k in ("datasource", "namespace", "table")):
            return st
        problems.append(f"{kind}: args.source_table is {{datasource, namespace, table}} as the data source names "
                        f"them (list-datasources, list-namespaces)")
        return {}

    if kind == "add_lookup_table" and a.get("source_table") and not a.get("extends_table"):
        # the table already sits in a data source: build_mosaic.py add-source-table adds it (verified live 2026-11-20)
        need("key_attribute")
        st = source_names()
        if a.get("new_forms"):
            problems.append(f"{kind}: new_forms aren't supported for a source_table yet; add the "
                            f"forms in Studio after this step")
        argv = base + ["add-source-table", "--model-id", model_id, "--instance", str(st.get("datasource", "")),
                       "--namespace", str(st.get("namespace", "")), "--table", str(st.get("table", "")),
                       "--key-attribute", str(a.get("key_attribute", ""))]
        if a.get("key_column"):
            argv += ["--key-column", str(a["key_column"])]
        for name in a.get("new_attributes") or []:
            argv += ["--attribute", f"{name}={name}"]
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    if kind == "add_lookup_table":
        if a.get("source_table"):    # a table of a data source that takes the place of one: its columns may have other names
            need(*([] if a.get("any_table") else ["key_attribute"]))
            source_names()
        else:
            need("csv", *([] if a.get("any_table") else ["key_attribute"]))
        if a.get("extends_table") and not a.get("source_table") and not (a.get("any_table") and not a.get("keep_columns")):   # the file must keep every column read from the old table
            keep = [str(c) for c in a.get("keep_columns") or []]
            cols = [str(c) for c in a.get("columns") or []] or _csv_header(str(a.get("csv_source") or a.get("csv") or ""), a.get("load_format"))
            if not keep:
                problems.append(f"{kind}: extends_table needs keep_columns (the columns its attributes read)")
            elif cols:
                lost = [c for c in keep if c.casefold() not in {x.casefold() for x in cols}]
                if lost:
                    problems.append(f"{kind}: the CSV for '{a['extends_table']}' drops {lost}, which attributes still "
                                    f"read; add them back or the attributes lose their source")
        cols = [str(c) for c in a.get("columns") or []] or _csv_header(str(a.get("csv_source") or a.get("csv") or ""), a.get("load_format"))
        if any(c.strip().lower() == "source" for c in cols):
            problems.append(f"{kind}: {a.get('csv')} has a source column the table doesn't have; move sources to the "
                            f"sources file, then run check-lookup")
        chk = a.get("check") or {}
        if chk and not chk.get("ok"):
            problems.append(f"{kind}: check-lookup failed for {a.get('csv')}: " + "; ".join(chk.get("problems") or []))
        out = {"dry_run": None, "apply": None, "manual": lookup_steps(a), "problems": problems}
        if a.get("extends_table"):
            # no API replaces a table of a model, so it is done by hand, and that has dropped attribute relationships
            # (seen live): export before and after, and stop if any was lost or the old table is still there
            slug = _slug(str(a["extends_table"]))
            before, after = f"ignore/exports/before_reload_{slug}.json", f"ignore/exports/after_reload_{slug}.json"
            out["guard_before"] = [base + ["export-model", "--model-id", model_id, "--out", before]]
            out["guard_after"] = [base + ["export-model", "--model-id", model_id, "--out", after],
                                  [python, ASSESS_SCRIPT, "relationship-diff", "--before", before, "--after", after,
                                   "--replaced", str(a["extends_table"])]]
        return out
    if kind == "remove_relationships":
        rels = a.get("relationships") or []
        if not rels:
            problems.append(f"{kind}: args need relationships [{{parent_attribute, child_attribute}}]")
        argv = base + ["remove-relationships", "--model-id", model_id]
        for r in rels:
            argv += ["--pair", f"{r.get('parent_attribute')} -> {r.get('child_attribute')}"]
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    if kind == "merge_attributes":
        need("remove", "into")
        if a.get("remove") and str(a.get("remove")).casefold() == str(a.get("into") or "").casefold():
            problems.append(f"{kind}: remove and into are the same attribute")
        argv = base + ["merge-attributes", "--model-id", model_id, "--merge", f"{a.get('remove', '')} -> {a.get('into', '')}"]
        if a.get("accept_loss"):
            argv.append("--accept-loss")
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    if kind == "show_forms":
        forms = _arg_list(a.get("forms"))
        if not a.get("attribute") or not forms:
            problems.append(f"{kind}: args need attribute and forms (names or categories)")
        argv = base + ["show-forms", "--model-id", model_id, "--attribute", str(a.get("attribute", "")),
                       "--forms", ",".join(forms)]
        return {"dry_run": argv + ["--dry-run"], "apply": argv, "manual": None, "problems": problems}
    if kind == "publish":
        return {"dry_run": None, "apply": base + ["publish", "--model-id", model_id] + PUBLISH_WAIT, "manual": None,
                "problems": problems}
    if kind == "certify":
        return {"dry_run": None, "apply": base + ["certify", "--object-id", model_id], "manual": None,
                "problems": problems}
    if kind == "write_ai_descriptions":   # the model's own descriptions over the ones generated for AI
        argv = base + ["ai-descriptions", "--model-id", model_id, "--from-model"]
        for name in _arg_list(a.get("objects")):
            argv += ["--object", name]
        return {"dry_run": argv + ["--dry-run"],
                "apply": argv + ["--before-out", "ignore/exports/before_ai_descriptions.json"], "manual": None,
                "problems": problems}
    steps = action.get("steps") or a.get("steps")
    if isinstance(steps, list):    # a list of steps reads as one numbered paragraph
        steps = " ".join(f"{i}. {str(x).strip().rstrip('.')}." for i, x in enumerate(steps, 1) if str(x).strip())
    if kind != "manual":
        problems.append(f"unknown action kind '{kind}' (use one of {', '.join(ACTION_KINDS)})")
    elif not steps:
        problems.append("manual: missing steps")
    return {"dry_run": None, "apply": None, "manual": steps, "problems": problems}


def _ps_quote(arg: str) -> str:
    return arg if re.fullmatch(r"[A-Za-z0-9_\-./:=+,@]+", arg) else "'" + arg.replace("'", "''") + "'"


def render(argv: list[str] | None, quoting: str = "posix") -> str | None:
    if argv is None:
        return None
    if quoting == "powershell":
        return " ".join(_ps_quote(a) for a in argv)
    return shlex.join(argv)


def _order(findings: list[dict], problems: list[str]) -> list[dict]:
    """Phase order, then depends_on (topological, stable by id) inside each phase."""
    ids = {f["id"]: f for f in findings}
    done: set[str] = set()
    ordered: list[dict] = []
    for phase in sorted({_phase_of(f) for f in findings if _phase_of(f) is not None}):
        pending = sorted((f for f in findings if _phase_of(f) == phase), key=lambda f: f["id"])
        while pending:
            ready = [f for f in pending if all(d in done or d not in ids for d in f.get("depends_on") or [])]
            if not ready:
                problems.append(f"phase {phase}: dependency cycle or later-phase dependency among "
                                f"{[f['id'] for f in pending]}")
                ready = pending[:]
            for f in ready:
                ordered.append(f)
                done.add(f["id"])
                pending.remove(f)
    return ordered


def form_base_name(name: str) -> str:
    """'<attribute>__<form>' or '<attribute> (<form>)' (how the connector shows a form) -> '<attribute>', else ''."""
    n = (name or "").strip()
    if "__" in n:
        return n.split("__", 1)[0].strip()
    hit = re.match(r"^(.*\S)\s+\(([^()]+)\)$", n)
    return hit.group(1) if hit else ""


# step kinds whose result reached the connector only after a publish from Studio (see build_plan)
STUDIO_PUBLISH_KINDS = ("wire_relationships", "remove_relationships", "add_time_attributes", "add_column_attribute",
                        "merge_attributes", "create_formula_attribute",   # not add_column_fact_metric: its data showed after the REST publish
                        "add_lookup_table")   # maps a key onto an attribute and adds forms or attributes: a change of
#                                               attributes, like add_column_attribute (assumed; not seen otherwise)
# patch_model_object targets that are model structure, like the kinds above (an attribute's outer-join setting, a
# table). Derived and fact metrics are left out: their changes have reached the connector after the REST publish.
STUDIO_PUBLISH_OBJECT_KINDS = ("attribute", "table")


_ATTRIBUTE_ARGS = ("attribute", "parent_attribute", "child_attribute", "entity_attribute", "count_attribute",
                   "key_attribute", "attributes")


def named_attributes(value: Any, key: str = "") -> set[str]:
    """The attribute names an action's args mention (casefolded): what must exist when its step runs."""
    if isinstance(value, dict):
        out = set().union(*(named_attributes(v, str(k)) for k, v in value.items())) if value else set()
        if str(value.get("object_type") or "").lower() == "attribute" and value.get("current_name"):
            out.add(str(value["current_name"]).casefold())
        return out
    if isinstance(value, list):
        if key in ("and", "ranges"):                  # [attribute, value, ...]
            return {str(c[0]).casefold() for c in value if isinstance(c, list) and c}
        return set().union(*(named_attributes(v, key) for v in value)) if value else set()
    return {str(value).casefold()} if key in _ATTRIBUTE_ARGS and value else set()


def merge_problems(ordered: list[dict]) -> list[str]:
    """Steps that name an attribute a merge_attributes step of the same or an earlier phase has removed by then."""
    gone: dict[str, tuple[str, str, int]] = {}
    problems = []
    for f in ordered:
        for a in f.get("actions") or []:
            args = a.get("args") or {}
            if a.get("kind") != "merge_attributes" or not args.get("remove"):
                continue
            k = str(args["remove"]).casefold()
            if k in gone:
                problems.append(f"merge_attributes: '{args['remove']}' is merged twice ({gone[k][1]} and {f['id']})")
            gone[k] = (str(args.get("into") or ""), str(f["id"]), action_phase(f, a) or 0)
    for f in ordered:
        for a in f.get("actions") or []:
            args = a.get("args") or {}
            used = {str(args.get("into") or "").casefold()} if a.get("kind") == "merge_attributes" else named_attributes(args)
            for n in sorted(used & set(gone)):
                into, by, phase = gone[n]
                if (action_phase(f, a) or 0) >= phase:
                    problems.append(f"{f['id']}: {a.get('kind')} names '{n}', which {by} merges into '{into}' in phase "
                                    f"{phase}; name '{into}'")
    return problems


def expected_changes(findings: list[dict], phase: int, rels: list[dict]) -> dict[str, list]:
    """What a phase means to change in relationships, lookups and attributes, for relationship-diff --expected."""
    def pair(r: dict) -> dict[str, str]:
        return {"parent": str(r.get("parent_attribute") or ""), "child": str(r.get("child_attribute") or "")}

    def key(r: dict) -> tuple[str, str]:
        return str(r.get("parent_attribute") or "").casefold(), str(r.get("child_attribute") or "").casefold()

    out: dict[str, list] = {"merged": [], "removed": [], "retyped": [], "added": [], "lookups": [], "replaced": []}
    wired = {key(r): r for r in rels} if phase == MERGED_KINDS["wire_relationships"] else {}
    out["retyped"] = [{**pair(r), "type": r.get("type") or "one_to_many"} for r in wired.values() if r.get("retype_from")]
    for f in findings:
        for a in f.get("actions") or []:
            args, kind = a.get("args") or {}, a.get("kind")
            if action_phase(f, a) != phase:
                continue
            if kind == "merge_attributes":
                out["merged"].append({"removed": args.get("remove"), "into": args.get("into")})
            elif kind == "remove_relationships":
                for r in args.get("relationships") or []:
                    again = wired.get(key(r))        # removed and declared again: what is left is its new type
                    out["retyped" if again else "removed"].append(
                        {**pair(r), "type": again.get("type") or "one_to_many"} if again else pair(r))
            elif kind == "patch_model_object" and str(args.get("kind") or "").lower() == "attribute":
                out["lookups"].append(str(args.get("object_name") or args.get("object_id") or ""))
            elif kind == "add_lookup_table":
                if args.get("key_attribute"):
                    out["lookups"].append(str(args["key_attribute"]))
                if args.get("extends_table"):
                    out["replaced"].append(str(args["extends_table"]))
    again_declared = [(x["parent"].casefold(), x["child"].casefold()) for x in out["retyped"]]
    out["added"] = [pair(r) for k, r in wired.items() if k not in again_declared]
    return {k: v for k, v in out.items() if v}


def free_names_ahead(ordered: list[dict], merged: dict[str, list[dict]], problems: list[str]) -> dict[int, list[dict]]:
    """Names through the phases. A step that creates an object under a name another object holds needs that
    object renamed first; renames run in phase 6, after the phases that create. Each rename that frees a name an
    earlier phase creates is moved out of merged['rename_describe'] into {phase: [items]}, to run at the start of
    that phase. A name created twice, or taken by a rename's new name, is a problem. Names the model holds that no
    rename frees are left to each command's dry run, which checks the model."""
    created: dict[str, tuple[int, str]] = {}   # casefolded name -> (phase, what creates it)
    for f in ordered:
        for a in f.get("actions") or []:
            kind, args, phase = a.get("kind"), a.get("args") or {}, action_phase(f, a)
            names = []
            if kind in NAMED_CREATE_KINDS and args.get("name") and not args.get("replace"):   # a replace keeps its
                names.append((str(args["name"]), f"{kind} '{args['name']}' ({f['id']})"))      # object: no new name
            if kind == "add_time_attributes" and isinstance(args.get("names"), dict):
                names += [(str(v), f"the {k} time attribute of '{args.get('attribute')}' ({f['id']})")
                          for k, v in args["names"].items() if v]
            for n, what in names:
                if n.casefold() in created and created[n.casefold()][1] != what:
                    problems.append(f"'{n}' is created twice: by {created[n.casefold()][1]} and by {what}")
                created.setdefault(n.casefold(), (phase or 0, what))
    rename_phase = MERGED_KINDS["rename_describe"]
    early: dict[int, list[dict]] = {}
    for c in merged.get("rename_describe") or []:
        keep = []
        for it in c.get("items") or []:
            if not isinstance(it, dict):
                keep.append(it)
                continue
            cur, new = str(it.get("current_name") or ""), str(it.get("new_name") or "")
            if new and new.casefold() in created and new.casefold() != cur.casefold():
                problems.append(f"{c['finding']}: rename_describe renames '{cur}' to '{new}', the name "
                                f"{created[new.casefold()][1]} creates; pick another name")
            hit = created.get(cur.casefold()) if new and new.casefold() != cur.casefold() else None
            if hit and hit[0] < rename_phase:
                early.setdefault(hit[0], []).append(dict(it, finding=c["finding"], needed_by=hit[1]))
            else:
                keep.append(it)
        c["items"] = keep
    merged["rename_describe"] = [c for c in merged.get("rename_describe") or [] if c.get("items")]
    return early


def needs_studio_publish(step: dict) -> bool:
    """True for a plan step whose change reaches the connector only after a publish from Studio."""
    kind = step.get("kind")
    return kind in STUDIO_PUBLISH_KINDS or (
        kind == "patch_model_object" and str(step.get("object_kind") or "").lower() in STUDIO_PUBLISH_OBJECT_KINDS)


def count_tables_problem(fid: str, args: dict, scope: dict | None) -> str | None:
    """A distinct count of an attribute that several fact tables hold reads whichever table Mosaic picks unless
    a base metric names it (item 91: 253 loans counted on a payments table, not the 266 of the loans table).
    With a scope that has several facts, such a count needs args.base_metric."""
    if not scope or not args.get("count_attribute") or args.get("base_metric"):
        return None
    tables = [f["table"] for f in scope.get("facts") or [] if reach_of(scope, str(args["count_attribute"]),
                                                                       f["table"]) == "reaches"]
    if len(tables) < 2:
        return None
    return (f"{fid}: '{args.get('name')}' counts '{args['count_attribute']}', which {len(tables)} fact tables hold "
            f"({', '.join(tables)}): set args.base_metric to a fact metric on the table whose rows it should count "
            f"(the attribute's own table counts every one; for a --replace, the metric's current MetricID). The dry "
            f"run stops without one and lists the candidates")


def step_title(f: dict, action: dict) -> str | None:
    """The finding's title, with the object when the finding has several steps of this kind (they would
    otherwise all read the same at the prompt)."""
    title, args = f.get("title"), action.get("args") or {}
    same = [a for a in f.get("actions") or [] if a.get("kind") == action.get("kind")]
    name = args.get("name") or args.get("object_name") or args.get("object_id")
    if len(same) < 2 or not name:
        return title
    what = f"{args['kind']} " if action.get("kind") == "patch_model_object" and args.get("kind") else ""
    return f"{title or f.get('id')} ({what}'{name}')"


def bundle_patch_specs(ordered: list[dict], bundle: str, files: dict[str, Any], copies: dict[str, str],
                       warnings: list[str], export: dict | None = None) -> list[str]:
    """Put every patch_model_object body into the plan's bundle and point its action there, so the scripts read
    nothing another run left behind. `args.body` is written as a spec; a `json_file` outside the bundle is
    copied in; one that doesn't exist is a problem now, not at apply. With an export, the ids inside each body are
    checked too: one of another copy of the model is replaced by the same-named object's. Returns the problems."""
    problems: list[str] = []
    ids = object_ids.ModelIds(export) if export else None

    def check_ids(fid: str, label: str, body: Any, fix: bool = True) -> None:
        if ids is None:
            return
        bad, replaced, notes = object_ids.check_body(body, ids, fix)
        problems.extend(f"{fid}: the body for '{label}': {p}" for p in bad)
        if replaced:
            warnings.append(f"{fid}: the body for '{label}' was written for another copy of the model; ids taken from the "
                            f"export by name: {'; '.join(replaced)}")
        warnings.extend(f"{fid}: the body for '{label}': {n}" for n in notes)

    for f in ordered:
        n = 0
        for a in f.get("actions") or []:
            if a.get("kind") != "patch_model_object":
                continue
            n += 1
            args = a.get("args") or {}
            body, src = args.get("body"), str(args.get("json_file") or "").replace("\\", "/")
            if body is not None and src:
                problems.append(f"{f['id']}: patch_model_object has both args.body and args.json_file; keep one")
                continue
            if body is not None:
                if not isinstance(body, dict) or not body:
                    problems.append(f"{f['id']}: patch_model_object args.body must be a non-empty object")
                    continue
                text = untokenized_expressions(str(args.get("kind") or ""), body)
                if text:
                    problems.append(f"{f['id']}: patch_model_object body: expression(s) given as text only "
                                    f"({', '.join(repr(t) for t in text[:3])}); the service needs tokens for a formula "
                                    f"(read the object with get-model-object --show-expression-as tokens)")
                label = args.get("object_name") or (body.get("information") or {}).get("name") or args.get("kind") or ""
                path = bundle_path(bundle, f"specs/{f['id']}_{n}_{_slug(str(label)) or 'patch'}.json")
                check_ids(str(f["id"]), str(label), body)
                files[path] = body
                a["args"] = {**{k: v for k, v in args.items() if k != "body"}, "json_file": path}
            elif src and not (bundle and src.startswith(bundle + "/")):
                if not os.path.isfile(src):
                    problems.append(f"{f['id']}: patch_model_object reads '{src}', which doesn't exist; give the body "
                                    f"in args.body")
                    continue
                path = bundle_path(bundle, f"specs/{f['id']}_{n}_{os.path.basename(src)}")
                if ids is not None:      # checked, so its content goes in the plan (and in the plan's id)
                    files[path] = _load_json(src)
                    check_ids(str(f["id"]), str(args.get("object_name") or os.path.basename(src)), files[path])
                else:
                    copies[path] = src
                    warnings.append(f"{f['id']}: patch_model_object's body comes from '{src}', outside this plan's bundle: "
                                    f"copied in. Check that its object ids belong to this model (--model-export does it)")
                a["args"] = {**args, "json_file": path}
            elif src and not os.path.isfile(src):
                problems.append(f"{f['id']}: patch_model_object reads '{src}', which doesn't exist; give the body in "
                                f"args.body")
            elif src:      # a file already in the bundle: checked, never edited here
                check_ids(str(f["id"]), str(args.get("object_name") or os.path.basename(src)), _load_json(src), fix=False)
    return problems


def plan_digest(plan: dict) -> str:
    """The plan's id, from what its scripts and the apply command run. A plan file whose id doesn't match was edited."""
    return hashlib.sha256(json.dumps({"phases": plan.get("phases"), "files": plan.get("files"), "copies": plan.get("copies"),
                                      "model_id": plan.get("model_id") or "", "statuses": plan.get("statuses_planned")},
                                     sort_keys=True, default=str).encode()).hexdigest()[:12]


def untokenized_expressions(kind: str, body: dict) -> list[str]:
    """Expressions of a patch body that build_mosaic.py patch-model-object can't send (see its tokenize_columns)."""
    import build_mosaic   # the command's own check; imported here to keep assess_model's start-up light
    return build_mosaic.tokenize_columns(kind, copy.deepcopy(body))[1]


def _own_descriptions(model: dict) -> dict[str, dict]:
    import build_mosaic   # as in untokenized_expressions
    return build_mosaic.own_descriptions(model)


def replaced_by_hand(findings_doc: dict, export: dict | None, statuses: tuple[str, ...]) -> list[str]:
    """Any table can be replaced, not only a lookup: `replace_table` {table, csv | source_table} becomes the step by hand
    that a lookup's replacement gets (add_lookup_table with extends_table), without a key attribute. What the new table takes
    over comes from the model export, so it needs one. Changes the actions in place; returns the problems."""
    bad = []
    for f in findings_doc.get("findings") or []:
        for a in f.get("actions") or []:
            if a.get("kind") != "replace_table":
                continue
            args = a.get("args") or {}
            facts = reload_facts(export, str(args.get("table") or "")) if args.get("table") else None
            if f.get("status") in statuses:
                if not args.get("table") or bool(args.get("csv")) == bool(args.get("source_table")):
                    bad.append(f"{f.get('id')}: replace_table needs table (the one to replace) and either csv or source_table")
                elif export is None:
                    bad.append(f"{f.get('id')}: replace_table: plan with --model-export, which says what reads '{args['table']}'")
            columns = [str(c) for c in args.get("keep_columns") or []] or list(dict.fromkeys(c for c, _, _ in (facts or {}).get("columns") or []))
            fmt = args.get("load_format") or load_formats(export).get(_table_key(str(args.get("table") or "")))
            a.update(kind="add_lookup_table", args={**{k: v for k, v in args.items() if k != "table"}, "any_table": True,
                                                    "extends_table": args.get("table"), "keep_columns": columns,
                                                    **({"load_format": fmt} if fmt and args.get("csv") else {})})
    return bad


def build_plan(findings_doc: dict, *, model_id: str = "", statuses: tuple[str, ...] = PLANNED_STATUSES,
               python: str = "python3", quoting: str = "posix", project: str = "",
               bank: str = "question_bank.json", bundle_dir: str | None = None,
               scope: dict | None = None, export: dict | None = None) -> dict[str, Any]:
    findings_doc = copy.deepcopy(findings_doc)    # inline specs become file paths below; leave the input alone
    replacing = replaced_by_hand(findings_doc, export, statuses)
    moved = objects_by_name(findings_doc, export, statuses) if export else ([], [])
    bundle = default_bundle_dir(str(findings_doc.get("model") or "")) if bundle_dir is None else bundle_dir.rstrip("/")
    copies: dict[str, str] = {}                   # bundle path -> source: lookup CSVs the scripts load
    for f in findings_doc.get("findings") or []:
        for a in f.get("actions") or []:
            ar = a.get("args") or {}
            if a.get("kind") == "add_lookup_table" and ar.get("csv") and bundle and \
                    not str(ar["csv"]).replace("\\", "/").startswith(bundle + "/"):
                dest = bundle_path(bundle, "lookups/" + os.path.basename(str(ar["csv"])))
                copies[dest] = str(ar["csv"])
                ar["csv_source"], ar["csv"] = str(ar["csv"]), dest
    # what is wrong in a declined finding's actions is no reason to hold back the approved ones: nothing runs them
    declined = tuple(f"{f['id']}:" for f in findings_doc.get("findings") or []
                     if f.get("id") and f.get("status") == "declined" and "declined" not in statuses)
    found = list(check_findings(findings_doc)["problems"])
    problems: list[str] = [p for p in found if not (declined and p.startswith(declined))] + moved[0] + replacing
    warnings: list[str] = list(moved[1]) + [f"{p} (declined, so not planned)" for p in found if declined and p.startswith(declined)]
    every = findings_doc.get("findings") or []
    by_id = {f.get("id"): f for f in every}
    chosen = []
    in_model = scope_names(scope)
    marks = ('mark each action (beside kind) "applied": true if it ran, or "reapply": true to run it'
             + ("" if scope else "; with --scope, read after the last applied phase, the model itself tells most of them"))
    for f in every:
        if f.get("status") not in statuses:
            continue
        left, gone, unclear = not_yet_applied(f, in_model)
        if left is not None:
            chosen.append(dict(left))
        if gone:
            warnings.append(f"{f['id']} is {f.get('status')}, and phase(s) {sorted(applied_phase_set(f))} already "
                            f"reached the model: left out {', '.join(action_label(f, a) for a in gone)}. To run one "
                            f"again on purpose, mark that action \"reapply\": true")
        if unclear:
            problems.append(f"{f['id']}: phase(s) {sorted(applied_phase_set(f))} already ran, and nothing says whether "
                            f"these did: {', '.join(action_label(f, a) for a in unclear)}. Run again they could change "
                            f"what they made; left out, a new one would be lost: {marks}")
    for f in every:   # applied or verified, with actions in phases not applied yet: plan the rest
        rest = pending_actions(f)
        if rest:
            phases_left = sorted({action_phase(f, a) for a in rest if action_phase(f, a) is not None})
            # The finding's republish, risks and (once verified) tests were for the part already applied: a
            # description left for phase 6 must not bring phase 2's republish, risks or type-change tests with it.
            rest_republish = bool(f.get("republish")) and any(a.get("kind") not in NO_REPUBLISH_MERGED for a in rest)
            chosen.append({**f, "actions": rest, "phase": phases_left[0] if phases_left else f.get("phase"),
                           "republish": rest_republish, "risks": [],
                           "tests": [] if f.get("status") == "verified" else f.get("tests")})
            warnings.append(f"{f['id']} is {f.get('status')} (phases {sorted(f.get('applied_phases') or [])} applied); "
                            f"its actions in phase(s) {phases_left} are still planned")
        elif f.get("status") in ("applied", "verified") and not isinstance(f.get("applied_phases"), list):
            spans = sorted({action_phase(f, a) for a in f.get("actions") or []} - {None})
            if len(spans) > 1:
                warnings.append(f"{f['id']} is {f.get('status')} and has actions in phases {spans}, but no "
                                f"applied_phases: if a phase isn't applied yet, record applied_phases (the phases "
                                f"that are) so the plan includes the rest")
    rerun, maybe_rerun = settle_renames(chosen, every, in_model)
    if maybe_rerun:
        problems.append(f"rename(s) whose current name an applied phase gave to a new object: {'; '.join(maybe_rerun)}. "
                        f"If the rename ran, running it again renames the new object: {marks}")
    if rerun:
        warnings.append(f"left out rename(s) that already ran ahead of the phase that took their name: "
                        f"{'; '.join(rerun)}")
    mid = model_id or "<MODEL_ID>"
    if not model_id:
        warnings.append("no --model-id: this plan can't be previewed or applied, its commands carry the <MODEL_ID> placeholder. "
                        "connect.py finds the id; then plan again with it")
    for f in chosen:
        for dep in f.get("depends_on") or []:
            d = by_id.get(dep)
            if d is None:
                continue
            if d.get("status") not in statuses + ("applied", "verified") and not _dependency_in_model(d):
                warnings.append(f"{f['id']} depends on {dep}, which is {d.get('status')}"
                                + (" and only partly applied" if d.get("applied_phases") else ""))
            elif d.get("status") in statuses and (_phase_of(d) or 0) > (_phase_of(f) or 0):
                problems.append(f"{f['id']} (phase {_phase_of(f)}) depends on {dep} in a later phase "
                                f"({_phase_of(d)}); move one of them")
    ordered = _order(chosen, problems)

    own_paths = {str((a.get("args") or {}).get("before_out")) for f in findings_doc.get("findings") or [] for a in f.get("actions") or []}

    def cmd(argv: list[str] | None) -> dict[str, Any] | None:
        if argv and bundle:      # exports sit with the plan they belong to, not with every other model's
            argv = [f"{bundle}/exports/{x[len('ignore/exports/'):]}" if str(x).startswith("ignore/exports/") and x not in own_paths
                    else x for x in argv]
        return None if argv is None else {"argv": argv, "display": render(argv, quoting)}

    # Merged kinds run once for the whole plan, at the start of their phase: every source_change becomes one
    # rebuild in phase 1; every change_column_type becomes one set-column-types command per table in phase 2.
    merged: dict[str, list[dict]] = {k: [] for k in PHASED_KINDS}
    for f in ordered:
        for a in f.get("actions") or []:
            if a.get("kind") in PHASED_KINDS:
                merged[a["kind"]].append({**(a.get("args") or {}), "finding": f["id"]})
    merged_steps: dict[int, list[dict]] = {}
    if merged["source_change"]:
        sc = merged["source_change"]
        merged_steps.setdefault(MERGED_KINDS["source_change"], []).append(
            {"finding": ", ".join(dict.fromkeys(c["finding"] for c in sc)),
             "title": "Rebuild the source data once", "kind": "source_change", "dry_run": None,
             "apply": None, "manual": source_change_text(sc),
             "risks": ["Re-map existing attributes and fact metrics to the reloaded columns; deleting "
                       "them deletes the derived metrics that reference them."],
             # a rebuild reloads tables by hand, like a lookup reload: it can drop attribute relationships
             **_reload_guards(python, mid, cmd, "phase1_source")})
    by_table: dict[str, list[dict]] = {}
    for c in merged["change_column_type"]:
        by_table.setdefault(c.get("table") or "", []).append(c)
    for table, items in by_table.items():
        dup = _dupes([str(c.get("column") or "").casefold() for c in items])
        if dup:
            problems.append(f"change_column_type: column(s) {dup} changed twice; keep one type per column")
        argv = [python, BUILD_SCRIPT, "set-column-types", "--model-id", mid] + column_type_set_args(items)
        if table:
            argv += ["--table", table]
        merged_steps.setdefault(MERGED_KINDS["change_column_type"], []).append(
            {"finding": ", ".join(dict.fromkeys(c["finding"] for c in items)),
             "title": f"Change column types in the model{' (' + table + ')' if table else ''} (no reload)",
             "kind": "change_column_type", "dry_run": cmd(argv + ["--dry-run"]), "apply": cmd(argv),
             "manual": None,
             "risks": ["The data changes only after the republish at the end of this phase; check the values "
                       "then (codes keep leading zeros, letter codes survive, dates parse)."],
             # seen live: a type change made Strategy re-choose attributes' lookup tables; stop if it did, or if a
             # relationship was lost
             **_reload_guards(python, mid, cmd, f"types_{_slug(table or 'main')}", lookup_changes=True)})
    rels, seen = [], {}
    for c in merged["wire_relationships"]:
        for r in c.get("relationships") or []:
            if not isinstance(r, dict):
                continue
            p_, c_ = str(r.get("parent_attribute") or "").casefold(), str(r.get("child_attribute") or "").casefold()
            tbl = str(r.get("relationship_table") or "").casefold()
            typ = str(r.get("type") or "one_to_many").casefold()
            # two findings naming the same relationship write it once: a second copy reads to wire-relationships
            # as a role-playing secondary (seen live)
            if (p_, c_, tbl) in seen:
                if seen[(p_, c_, tbl)] != typ:
                    problems.append(f"wire_relationships: {r.get('parent_attribute')} -> {r.get('child_attribute')} "
                                    f"is planned as {seen[(p_, c_, tbl)]} and as {typ}; keep one")
                continue
            if any(k[0] == c_ and k[1] == p_ for k in seen):
                problems.append(f"wire_relationships: {r.get('parent_attribute')} -> {r.get('child_attribute')} and "
                                f"its reverse are both planned; keep one direction")
                continue
            seen[(p_, c_, tbl)] = typ
            rels.append(dict(r))
    problems += merge_problems(ordered)
    files: dict[str, Any] = {}
    if merged["wire_relationships"]:
        files[bundle_path(bundle, RELATIONSHIP_HINTS)] = {"relationships": rels}
        argv = [python, BUILD_SCRIPT, "wire-relationships", "--model-id", mid, "--hints",
                bundle_path(bundle, RELATIONSHIP_HINTS)]
        merged_steps.setdefault(MERGED_KINDS["wire_relationships"], []).append(
            {"finding": ", ".join(dict.fromkeys(c["finding"] for c in merged["wire_relationships"])),
             "title": "Declare attribute relationships", "kind": "wire_relationships",
             "dry_run": cmd(argv + ["--dry-run"]), "apply": cmd(argv), "manual": None,
             "risks": ["The dry run lists any relationship it cannot wire (unknown attribute or table) and why."]})
    early_renames = free_names_ahead(ordered, merged, problems)
    for phase, moved in sorted(early_renames.items()):
        spec = FREE_NAMES_SPEC.format(phase=phase)
        files[bundle_path(bundle, spec)] = {"items": [{k: v for k, v in it.items() if k not in ("finding", "needed_by")}
                                                      for it in moved]}
        argv = [python, BUILD_SCRIPT, "rename-describe", "--model-id", mid, "--spec", bundle_path(bundle, spec)]
        merged_steps.setdefault(phase, []).insert(0, {
            "finding": ", ".join(dict.fromkeys(it["finding"] for it in moved)),
            "title": "Rename first, to free names this phase uses", "kind": "rename_describe",
            "dry_run": cmd(argv + ["--dry-run"]), "apply": cmd(argv), "manual": None,
            "risks": [f"Moved ahead from phase {MERGED_KINDS['rename_describe']}: "
                      + "; ".join(f"'{it['current_name']}' -> '{it['new_name']}' frees '{it['current_name']}' for "
                                  f"{it['needed_by']}" for it in moved)
                      + ". Takes effect at once (no republish); derived metrics refer to objects by id."]})
    if merged["rename_describe"]:
        items = [dict(it, finding=c["finding"]) for c in merged["rename_describe"] for it in c.get("items") or []
                 if isinstance(it, dict)]
        dup = _dupes([f"{it.get('object_type')}:{str(it.get('current_name') or '').casefold()}" for it in items if not it.get("append")])
        if dup:
            problems.append(f"rename_describe: {dup} changed twice; merge them into one item")
        # A connector form name ('<attribute>__<form>', '<attribute> (<form>)') stands for its attribute: forms
        # share the attribute's description and can't be renamed by rename-describe.
        by_attr: dict[str, list[dict]] = {}
        for it in items:
            if str(it.get("object_type") or "").lower() != "attribute":
                continue
            cur = str(it.get("current_name") or "")
            base = form_base_name(cur)
            if base and re.search(r"\((?:year|quarter|month|week|day)\)\s*$", cur, re.I):
                base = ""   # '<date> (year)' is also Studio's name for a time attribute: rename-describe looks it up
            if base:        # by exact name first (seen 2026-11-20), so it isn't read as a form here
                if it.get("new_name"):
                    problems.append(f"{it['finding']}: rename_describe renames '{cur}', a connector form name of "
                                    f"'{base}'; forms can't be renamed. Rename the attribute or drop new_name")
                else:
                    warnings.append(f"{it['finding']}: '{cur}' looks like a connector form name; its description is "
                                    f"set on attribute '{base}' (shown on every form). Write one description for the "
                                    f"attribute that covers its forms")
            by_attr.setdefault((base or cur).casefold(), []).append(it)
        for key, group in by_attr.items():
            texts = {str(it.get("description")) for it in group if it.get("description") is not None and not it.get("append")}
            if len(group) > 1 and len(texts) > 1:
                problems.append(f"rename_describe: attribute '{key}' gets {len(texts)} different descriptions "
                                f"({', '.join(str(it.get('current_name')) for it in group)}); forms share the "
                                f"attribute's description, so give it one item")
        if export:       # rename-describe refuses a text over the limit, and with it every name and description of the step
            texts_now = {str(w["name"] or "").casefold(): [w["desc"], *w["forms"].values()]
                         for w in _own_descriptions(_export_model(export) or {}).values()}
            for it in items:
                now = max((len(t or "") for t in texts_now.get(str(it.get("current_name") or "").casefold(), [])), default=0)
                size = now + 2 + len(str(it.get("description") or ""))
                if it.get("append") and size > DESCRIPTION_LIMIT:
                    problems.append(f"{it['finding']}: '{it.get('current_name')}' would have a description of about {size} characters "
                                    f"(max {DESCRIPTION_LIMIT}): give it a whole new description instead, without append")
        files[bundle_path(bundle, RENAME_DESCRIBE_SPEC)] = {"items": [{k: v for k, v in it.items() if k != "finding"}
                                                                for it in items]}
        argv = [python, BUILD_SCRIPT, "rename-describe", "--model-id", mid, "--spec",
                bundle_path(bundle, RENAME_DESCRIBE_SPEC)]
        merged_steps.setdefault(MERGED_KINDS["rename_describe"], []).append(
            {"finding": ", ".join(dict.fromkeys(c["finding"] for c in merged["rename_describe"])),
             "title": "Set names and descriptions", "kind": "rename_describe",
             "dry_run": cmd(argv + ["--dry-run"]), "apply": cmd(argv), "manual": None,
             "risks": ["Takes effect at once (no republish). Derived metrics keep working after a rename: "
                       "they refer to objects by id."]})
    if merged["add_time_attributes"]:
        tas = merged["add_time_attributes"]
        through = {d["date"].casefold(): d for d in ((scope or {}).get("export_checks") or {}).get(
            "dates_filtering_through_an_entity") or []}
        for c in tas:
            d = through.get(str(c.get("attribute") or "").casefold())
            if d:
                warnings.append(f"{c['finding']}: '{d['date']}' filters other facts through '{d['entity']}' ({d['table']} "
                                f"has several rows per {d['entity']}). On one tenant, time attributes on such a date "
                                f"stopped that filter with no error. Try it on a copy first, re-test a filter on the date "
                                f"against another fact after the phase, or use a yyyymm attribute instead")
        files[bundle_path(bundle, TIME_ATTRIBUTES_SPEC)] = {"items": [
            {"attribute": c.get("attribute"), "intervals": c.get("intervals"),
             **({"names": c["names"]} if c.get("names") else {})} for c in tas]}
        argv = [python, BUILD_SCRIPT, "add-time-attributes", "--model-id", mid, "--spec",
                bundle_path(bundle, TIME_ATTRIBUTES_SPEC)]
        merged_steps.setdefault(MERGED_KINDS["add_time_attributes"], []).append(
            {"finding": ", ".join(dict.fromkeys(c["finding"] for c in tas)),
             "title": "Add time attributes", "kind": "add_time_attributes",
             "dry_run": cmd(argv + ["--dry-run"]), "apply": cmd(argv), "manual": None,
             # only when a date gets its time attributes after this plan's type change (item 89)
             "risks": ["Runs after the phase 2 type change and republish: a number stored as a date takes time "
                       "attributes only once it is a date. Analysts' filters on the number become filters on "
                       "'<date> (month)__id' (same yyyyMM values)."]
             if {str(c.get("attribute") or "").casefold() for c in tas} & {
                 str(x or "").casefold() for c in merged["change_column_type"]
                 for x in (c.get("column"), c.get("attribute"), c.get("name"))} - {""} else []})
    for c in merged["add_column_fact_metric"]:   # one step each, in plan order, after phase 3's merged steps
        cc = action_commands({"kind": "add_column_fact_metric",
                              "args": {k: v for k, v in c.items() if k != "finding"}}, mid, python)
        merged_steps.setdefault(FIXED_PHASE_KINDS["add_column_fact_metric"], []).append(
            {"finding": c["finding"], "title": f"Add fact metric '{c.get('name')}'", "kind": "add_column_fact_metric",
             "dry_run": cmd(cc["dry_run"]), "apply": cmd(cc["apply"]), "manual": None,
             "risks": [FACT_METRIC_RISK]})
    merged_findings = {k: {c["finding"] for c in v} for k, v in merged.items()}
    moved_ahead: dict[str, list[int]] = {}   # finding -> the phases its renames moved to
    for phase, moved in sorted(early_renames.items()):
        for it in moved:
            moved_ahead.setdefault(it["finding"], []).append(phase)
    retyped_to = {str(c.get("column") or "").casefold(): (str(c.get("type") or "").lower(), c.get("date_format") or "")
                  for c in merged["change_column_type"]}

    # A type change can already restore what a source change would rewrite (leading zeros, letter codes):
    # test the values after the type change, and change the source only if they are still wrong.
    retyped = {str(c.get("column") or "").casefold(): c["finding"] for c in merged["change_column_type"]}
    for c in merged["source_change"]:
        for col in [x.strip() for x in str(c.get("column") or "").split(",") if x.strip()]:
            if col.casefold() in retyped:
                problems.append(f"{c['finding']}: '{col}' has a source change and a type change "
                                f"({retyped[col.casefold()]}); the type change may already restore it. Keep the type "
                                f"change, add a test of the values after phase 2, and change the source only if "
                                f"that test fails")

    # Display columns (descriptions, names, labels) are forms unless a metric filters on them.
    filtered = {str(u).lower() for f in ordered for a in f.get("actions") or []
                if a.get("kind") == "create_conditional_metric"
                for u in filter_attributes(a.get("args") or {})}
    for f in ordered:
        for a in f.get("actions") or []:
            if a.get("kind") != "add_lookup_table":
                continue
            for col in (a.get("args") or {}).get("new_attributes") or []:
                if _DISPLAY_COLUMN.search(str(col)) and str(col).lower() not in filtered:
                    warnings.append(f"{f['id']}: '{col}' looks like a display column; list it under new_forms "
                                    f"unless a metric will filter on it")

    # A derived metric built on a derived attribute is hard to replace later: replacing the attribute (say, with
    # a lookup) deletes every metric that filters on it or counts it.
    formula_attrs = {str((a.get("args") or {}).get("name") or "").lower(): f["id"] for f in ordered
                     for a in f.get("actions") or [] if a.get("kind") == "create_formula_attribute"}
    for f in ordered:
        for a in f.get("actions") or []:
            args = a.get("args") or {}
            if a.get("kind") not in ("create_conditional_metric", "create_level_metric", "create_weighted_average"):
                continue
            used = [args.get(k) for k in ("count_attribute", "level_attribute", "value_attribute")] + \
                _arg_list(args.get("entity_attribute")) + filter_attributes(args)
            for u in used:
                if u and str(u).lower() in formula_attrs:
                    warnings.append(f"{f['id']}: '{args.get('name')}' is built on '{u}', a derived attribute "
                                    f"({formula_attrs[str(u).lower()]}); replacing that attribute later deletes "
                                    f"this metric. Prefer a lookup table for it")
        for a in f.get("actions") or []:
            if a.get("kind") == "create_compound_metric":
                warn = compound_join_warning(f["id"], a.get("args") or {})
                if warn:
                    warnings.append(warn)
            formula = str((a.get("args") or {}).get("formula") or "") if a.get("kind") == "create_formula_attribute" else ""
            new_fns = sorted({fn for fn in re.findall(r"([A-Za-z_]\w*)\s*\(", formula)
                              if fn.lower() not in VERIFIED_FORMULA_FUNCTIONS})
            gone = [fn for fn in new_fns if fn.lower() in MISSING_FORMULA_FUNCTIONS]
            if gone:   # observed on one tenant, so a warning: another tenant's library may differ
                warnings.append(f"{f['id']}: '{(a.get('args') or {}).get('name')}' uses {', '.join(gone)}, which a "
                                f"tenant has refused as an unknown function; prefer another formula (Case is accepted)")
                new_fns = [fn for fn in new_fns if fn not in gone]
            if new_fns:
                warnings.append(f"{f['id']}: '{(a.get('args') or {}).get('name')}' uses {', '.join(new_fns)}, not yet "
                                f"confirmed live. The dry run checks columns only; the tenant checks the functions "
                                f"when the step is applied (one changeset, discarded if refused). Record the result")
            if a.get("kind") == "create_formula_attribute" and re.search(r"'|\d\.\d", formula):
                if not (a.get("args") or {}).get("unverified_ok"):
                    warnings.append(f"{f['id']}: the formula of '{(a.get('args') or {}).get('name')}' uses a string "
                                    f"literal or a decimal, not yet confirmed live; set args.unverified_ok to try it")

    # patch_fact_metrics may carry its spec inline (args.metrics): plan writes the file into the bundle.
    for f in ordered:
        for i, a in enumerate(f.get("actions") or []):
            args = a.get("args") or {}
            if a.get("kind") == "patch_fact_metrics" and isinstance(args.get("metrics"), list) and not args.get("spec"):
                path = bundle_path(bundle, f"specs/{f['id']}_fact_metrics{'_' + str(i + 1) if i else ''}.json")
                files[path] = {k: args[k] for k in ("presets", "metrics") if k in args}
                a["args"] = {**args, "spec": path}

    problems += bundle_patch_specs(ordered, bundle, files, copies, warnings, export)

    described = [dict(it, finding=f["id"]) for f in ordered for a in f.get("actions") or []
                 if a.get("kind") == "rename_describe" for it in (a.get("args") or {}).get("items") or []
                 if isinstance(it, dict) and it.get("description") and it.get("object_type") != "model"]
    new_names = [str((a.get("args") or {}).get("name")) for f in ordered for a in f.get("actions") or []
                 if a.get("kind") in NAMED_CREATE_KINDS and (a.get("args") or {}).get("name")]
    caveats, carrier_problems = caveat_report(described, scope, new_names)
    problems += carrier_problems
    rewrites = rewrites_descriptions(scope)
    if rewrites and described:
        passed = scope["notes"]["semantics_descriptions"] if scope else {}
        whole = any(a.get("kind") == "write_ai_descriptions" and not (a.get("args") or {}).get("objects")
                    for f in ordered for a in f.get("actions") or [])
        warnings.append(f"get_semantics shows generated text on this model ({passed['verbatim']} of {passed['compared']} "
                        f"descriptions verbatim): rename-describe writes the {len(described)} planned description(s) there "
                        f"too, and check-descriptions reads them back"
                        + ("" if whole else ". The others keep their generated text: a write_ai_descriptions action "
                                            "puts the model's own in its place"))
    elif rewrites is None and caveats:
        warnings.append(f"{len(caveats)} planned description(s) state a caveat, and whether get_semantics shows this "
                        f"model's descriptions is not checked (it can differ by model): run scope with --model-export "
                        f"and pass --scope")
    formulas = {str(x.get("name") or "").casefold(): str(x.get("formula") or "")
                for x in (scope or {}).get("metrics") or []}
    for f in ordered:   # a fact metric that counts a key: Sum over it sums the key and reads blank
        for a in f.get("actions") or []:
            args = a.get("args") or {}
            if a.get("kind") == "create_conditional_metric" and args.get("function") in ("Sum", "Avg") and \
                    re.match(r"\s*count\s*\(", formulas.get(str(args.get("source_metric") or "").casefold(), ""), re.I):
                problems.append(f"{f['id']}: '{args.get('name')}' takes {args['function']} of '{args['source_metric']}', "
                                f"a count metric: it would read blank (and 0 in a ratio). Set args.function to Count, "
                                f"or leave it out")
    for f in ordered:   # item 91: a count the dry run would refuse (several fact tables, no base metric)
        for a in f.get("actions") or []:
            if a.get("kind") == "create_conditional_metric":
                p = count_tables_problem(f["id"], a.get("args") or {}, scope)
                if p and not (a.get("args") or {}).get("replace"):
                    problems.append(p)
                elif p:   # a rewrite keeps the metric's current guide: fine when it has one
                    warnings.append(p + " (a --replace keeps the current one when the metric has it)")

    # A metric can filter on an attribute, not on a form: flag filters on columns the plan adds as forms.
    forms_added = {str(x).lower(): f["id"] for f in ordered for a in f.get("actions") or []
                   if a.get("kind") == "add_lookup_table" for x in (a.get("args") or {}).get("new_forms") or []}
    for f in ordered:
        for a in f.get("actions") or []:
            if a.get("kind") != "create_conditional_metric":
                continue
            args = a.get("args") or {}
            used = filter_attributes(args)
            for u in used:
                if u and str(u).lower() in forms_added:
                    problems.append(f"{f['id']}: filters on '{u}', which {forms_added[str(u).lower()]} adds as a form; "
                                    f"list it under new_attributes instead (filters need an attribute)")

    run_cmd = [python, ASSESS_SCRIPT, "run", "--project", project or "<PROJECT>", "--bank", bank,
               "--out", "results_after_phase_{n}.json"]
    grade_cmd = [python, ASSESS_SCRIPT, "grade", "--bank", bank, "--results", "results_after_phase_{n}.json",
                 "--previous", "graded_before.json", "--out", "graded_after_phase_{n}.json"]
    phases = []
    phase_numbers = sorted({_phase_of(f) for f in ordered} | set(merged_steps))
    for n in phase_numbers:
        items = [f for f in ordered if _phase_of(f) == n]
        steps = [st for st in merged_steps.get(n, []) if st["kind"] not in CLOSING_KINDS]
        noted: set[tuple[str, str]] = set()
        lookups: list[tuple[dict, bool]] = []
        lookup_at, lookup_findings, retypes = None, [], []
        for f in items:
            if f.get("covered_by") and not f.get("actions"):
                continue   # another finding's action fixes it; its own check verifies it (verify-changes)
            if no_change(f):   # decided: nothing to change in the model (keep as is, ignore, assume correct)
                steps.append({"finding": f["id"], "title": f.get("title"), "kind": "note", "dry_run": None,
                              "apply": None, "manual": None, "risks": [],
                              "note": no_change_note(f)})
                continue
            for action in f.get("actions") or [{"kind": "manual", "steps": f.get("recommendation")}]:
                kind = action.get("kind")
                if kind in PHASED_KINDS:
                    c = action_commands(action, mid, python)
                    problems += [f"{f['id']}: {p}" for p in c["problems"]]
                    target = PHASED_KINDS[kind]
                    if n != target and (f["id"], kind) not in noted:
                        noted.add((f["id"], kind))
                        what = MERGED_NOTES[kind].format(phase=target)
                        if kind == "rename_describe" and f["id"] in moved_ahead:
                            ahead = sorted(set(moved_ahead[f["id"]]))
                            where = "this phase's first step" if ahead == [n] else \
                                f"the first step of phase {', '.join(map(str, ahead))}"
                            rest_too = f["id"] in merged_findings["rename_describe"]
                            what = f"Renamed in {where}, to free the name" + \
                                (f"; its other names and descriptions are set in phase {target}" if rest_too else "")
                        steps.append({"finding": f["id"], "title": f.get("title"), "kind": "note", "dry_run": None,
                                      "apply": None, "manual": None, "risks": [],
                                      "note": f"{what}; nothing to do here."})
                    continue
                c = action_commands(action, mid, python)
                problems += [f"{f['id']}: {p}" for p in c["problems"]]
                if kind == "manual":
                    work, tests = split_test_steps(action.get("steps") or (action.get("args") or {}).get("steps"))
                    if tests:
                        steps.append({"finding": f["id"], "title": f.get("title"), "kind": "verify",
                                      "dry_run": None, "apply": None, "manual": None, "risks": [],
                                      "note": "Checked when this phase is verified: " + " ".join(tests)})
                        if not work:
                            continue
                        c = {**c, "manual": " ".join(f"{i}. {w.rstrip('.')}." for i, w in enumerate(work, 1))}
                retype = None
                largs = action.get("args") or {}      # a replacement is done by hand, wherever the new table comes from
                from_source = kind == "add_lookup_table" and bool(largs.get("source_table")) and not largs.get("extends_table")
                if kind == "add_lookup_table" and not from_source:   # add-source-table checks the key's type itself
                    key = str(largs.get("key_column") or largs.get("key_attribute") or "")
                    t = retyped_to.get(key.casefold()) or retyped_to.get(str(largs.get("key_attribute") or "").casefold())
                    if t:   # the fact column changes type in this plan: the lookup's key must match it to join
                        st = largs.get("source_table")
                        table = str(st.get("table")) if isinstance(st, dict) else \
                            os.path.splitext(os.path.basename(str(largs.get("csv") or "")))[0]
                        argv = [python, BUILD_SCRIPT, "set-column-types", "--model-id", mid, "--table", table,
                                "--set", key, t[0]] + ([t[1]] if t[1] else [])
                        retype = {"finding": f["id"], "title": f"Give the {table} key the type of '{key}'",
                                  "kind": "change_column_type", "dry_run": cmd(argv + ["--dry-run"]),
                                  "apply": cmd(argv), "manual": None,
                                  "risks": ["Run after the lookup table is added; the table name is the new "
                                            "table's (a CSV's file name), matched loosely."]}
                first = (f["id"], "risks") not in noted          # a finding's risks show on its first step only
                noted.add((f["id"], "risks"))
                if kind == "add_lookup_table" and not from_source:   # a phase's CSV lookups: one checklist step
                    if lookup_at is None:
                        lookup_at = len(steps)
                    lookups.append((action.get("args") or {}, bool(retype)))
                    lookup_findings.append(f["id"])
                    if retype:
                        retypes.append(retype)
                    continue
                steps.append({"finding": f["id"], "title": step_title(f, action), "kind": action.get("kind"),
                              "dry_run": cmd(c["dry_run"]), "apply": cmd(c["apply"]), "manual": c["manual"],
                              "risks": (f.get("risks") or []) if first else []})
                if kind == "merge_attributes":
                    old = str((action.get("args") or {}).get("remove") or "")
                    steps[-1]["risks"] = list(steps[-1]["risks"]) + [
                        f"SQL, dashboards and reports that use '{old}' break: it is gone after this step. The question "
                        f"bank's SQL is rewritten by the references command when the phase is verified."]
                if kind == "patch_model_object":
                    steps[-1]["object_kind"] = str((action.get("args") or {}).get("kind") or "")
                if kind == "create_time_shift_metric":
                    steps[-1]["risks"] = list(steps[-1]["risks"]) + [time_shift_risk(action.get("args") or {})]
                if retype:
                    steps.append(retype)
        if lookups:
            ids = list(dict.fromkeys(lookup_findings))
            risks = [r for fid in ids for f in items if f["id"] == fid for r in (f.get("risks") or [])]
            olds = [str(la["extends_table"]) for la, _ in lookups if la.get("extends_table")]
            counts = [f"{word} {k}" for word, k in (("add", len(lookups) - len(olds)), ("replace", len(olds))) if k]
            what = "table" if any(la.get("any_table") for la, _ in lookups) else "lookup table"
            title = f"{' and '.join(counts)} {what}{'s' if len(lookups) > 1 else ''}"
            step = {"finding": ", ".join(ids), "title": title[0].upper() + title[1:], "kind": "add_lookup_table",
                    "dry_run": None, "apply": None, "manual": lookups_checklist(lookups, export),
                    "risks": list(dict.fromkeys(risks))}
            for old in olds:
                if export and _find_table(export, old) is None:
                    names = sorted(x["name"] for x in _model_tables(export).values())
                    problems.append(f"{', '.join(ids)}: extends_table names '{old}', and the model export has no such table (it "
                                    f"has {', '.join(names[:20])})")
            if olds:
                # a table replaced by hand can lose attribute relationships: export before and after, stop if so
                step.update(_reload_guards(python, mid, cmd, f"phase{n}_reload", replaced=olds))
            steps[lookup_at:lookup_at] = [step] + retypes
        steps += [st for st in merged_steps.get(n, []) if st["kind"] in CLOSING_KINDS]
        guarded = guard_structure(steps, n, python, mid, cmd, bundle, files, expected_changes(ordered, n, rels))
        before = ["Save a backup copy of the model before applying this phase."]
        if n == 3:
            before.append("For every attribute removed or replaced: list the derived metrics that filter on "
                          "it (they are deleted with it) and plan to recreate them.")
        # names and descriptions take effect on commit (memory/reference_mosaic_rest_gotchas.md; seen again live
        # 2026-11-16: 19 descriptions and the model description showed after a re-certify alone)
        republish = (n in REPUBLISH_PHASES or any(f.get("republish") for f in items)
                     or any(st.get("kind") not in NO_REPUBLISH_MERGED for st in merged_steps.get(n, [])))
        own = [a for f in items if not no_change(f) for a in f.get("actions") or [{"kind": "manual"}]]
        if not merged_steps.get(n) and own and all(a.get("kind") in PHASED_KINDS and PHASED_KINDS[a["kind"]] != n
                                                   for a in own) and not any(f.get("republish") for f in items):
            republish = False   # its only work moved into another phase
        # nothing runs here (no-change findings, work done in another phase): no republish, no re-certify, and
        # the phase script only says so
        nothing = not any(st.get("apply") or st.get("manual") for st in steps)
        if nothing:
            republish = False
        after = []
        if republish:
            after.append({"what": "Republish the model (tables, attributes or fact metrics changed).",
                          "command": cmd([python, BUILD_SCRIPT, "publish", "--model-id", mid] + PUBLISH_WAIT)})
            if any(needs_studio_publish(st) for st in steps):
                # seen live (2026-11-15): after new attributes, time attributes and relationships the REST publish
                # reported every table loaded, yet the connector read the new attributes blank and ignored the
                # relationships until the model was published from Studio
                after.append({"what": "Publish the model from Studio as well: the REST publish reloads the tables "
                                      "but has not rebuilt new or changed attributes or relationships (they read "
                                      "blank and filters are ignored until a Studio publish).",
                              "confirm": "Published from Studio and finished?"})
        if not nothing:
            after.append({"what": "Re-certify the model (edits drop certification; MCP cannot see an uncertified "
                                  "model).", "command": cmd([python, BUILD_SCRIPT, "certify", "--object-id", mid])})
        if guarded and any(a.get("confirm") for a in after):
            # a Studio edit has re-chosen seven attributes' lookup tables with no message (2026-12-10)
            last, diff = guarded
            after += [{"what": "Export the model as the Studio publish left it (read only).",
                       "command": cmd([python, BUILD_SCRIPT, "export-model", "--model-id", mid, "--out", last])},
                      {"what": "Compare it with the model before this phase: a Studio save or publish can move lookup "
                               "tables and drop relationships without saying so (read only).", "command": cmd(diff)}]
        tests = sorted({t for f in items for t in f.get("tests") or []})
        for kind, target in PHASED_KINDS.items():
            if n == target and merged[kind]:
                tests = sorted(set(tests) | {t for f in ordered if f["id"] in merged_findings[kind]
                                             for t in f.get("tests") or []})
        if not tests and not nothing:
            warnings.append(f"phase {n}: no unit tests named in its findings")
        names = [f["id"] for f in items]
        for kind, target in PHASED_KINDS.items():
            if n == target and merged[kind]:
                first = list(dict.fromkeys(c["finding"] for c in merged[kind]))
                names = first + [x for x in names if x not in first]
        if nothing:
            before = []
        phases.append({"phase": n, "name": PHASES[n], "findings": names, **({"nothing_to_apply": True} if nothing else {}),
                       "before": before, "steps": steps, "unit_tests": tests,
                       "regression": [cmd([a.replace("{n}", str(n)) for a in run_cmd]),
                                      cmd([a.replace("{n}", str(n)) for a in grade_cmd])],
                       "after": after})
    planned_ids = {f.get("id") for f in chosen}
    skipped = [{"id": f.get("id"), "status": f.get("status")} for f in every if f.get("id") not in planned_ids]
    # Every phase enforces answers: a finding nobody decided (proposed) blocks the phases of its actions, or its
    # own phase when it has none, whether the assessment, verify-changes or a check found it.
    unanswered = unanswered_by_phase(every)
    for ph in phases:
        ph["manual_steps"] = sum(1 for st in ph.get("steps") or [] if st.get("manual"))
        if ph["manual_steps"]:
            warnings.append(f"phase {ph['phase']}: {ph['manual_steps']} manual step(s)")
        if unanswered.get(ph["phase"]):
            ph["blocked_by"] = unanswered[ph["phase"]]
            warnings.append(f"phase {ph['phase']}: it can't be applied until these findings are answered: "
                            f"{', '.join(unanswered[ph['phase']])}")
    # spec files that only blocked phases read are held back (not written) until those phases are answered, as the
    # apply command does: a file in the bundle should mean a script that runs reads it
    blocked = {ph["phase"] for ph in phases if ph.get("blocked_by")}
    readers: dict[str, set[int]] = {}
    for ph in phases:
        text = json.dumps(ph.get("steps") or [])
        for rel in files:
            if rel in text:
                readers.setdefault(rel, set()).add(ph["phase"])
    held = sorted(rel for rel, ps in readers.items() if ps and ps <= blocked)
    # the id covers what the scripts will run: every phase's steps (blocks included) and the spec files they read.
    # A finding change that alters no step (verify-changes marking findings verified, a decision note) keeps the id,
    # so delivered scripts still run (seen 2026-11-18); one that alters a step, or an engine change that does, retires
    # the scripts made before it
    digest = plan_digest({"phases": phases, "files": files, "copies": copies, "model_id": model_id,
                          "statuses_planned": list(statuses)})
    engine = engine_commit()
    return {"version": 1, "model": findings_doc.get("model"), "model_id": model_id or None,
            "generated": time.strftime("%Y-%m-%d"), "statuses_planned": list(statuses), "plan_id": digest,
            # when, and on which decisions: the apply command refuses a plan older than the bundle's, or one whose
            # findings were decided again since. Neither is part of the id
            "made_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "planned_decisions": {str(f.get("id")): {"status": f.get("status"), "note": f.get("decision_note") or ""}
                                  for f in chosen},
            **({"engine_commit": engine} if engine else {}),
            "bundle_dir": bundle, "copies": copies,
            "phases": phases, "files": files, **({"files_held": held} if held else {}),
            "not_planned": skipped, "problems": problems,
            **({"caveats": {"get_semantics_rewrites": rewrites, "items": caveats}} if caveats else {}),
            "warnings": warnings, "unanswered": {str(k): v for k, v in sorted(unanswered.items())}}


_CONSULT = re.compile(r"\b(consult|confirm with|check with|ask (the )?(data )?owner|data owner|agree with|decide|"
                      r"design (it|the|a|this)|review (it )?with|discuss)\b", re.I)


def consult_steps(f: dict) -> list[str]:
    """Manual steps that are a question for someone (a design, a data owner's review) rather than a model
    edit: they belong in a finding of their own that needs an answer, not inside one being approved."""
    out = []
    for a in f.get("actions") or []:
        if a.get("kind") != "manual":
            continue
        steps = a.get("steps") or (a.get("args") or {}).get("steps") or []
        for st in steps if isinstance(steps, list) else [steps]:
            if _CONSULT.search(str(st)):
                out.append(str(st)[:120])
    return out


def _reload_guards(python: str, mid: str, cmd: Callable, label: str, lookup_changes: bool = False,
                   replaced: Iterable[str] = ()) -> dict[str, list]:
    """Around a step that reloads tables by hand (a source rebuild, a lookup reload) or retypes columns: export
    the model before and after (to ignore/, never committed) and stop the script when a relationship was lost,
    and, with lookup_changes, when an attribute's lookup table changed (a reload changes lookups on purpose). `replaced`:
    tables another one takes the place of; stops when that is only half done."""
    b4, af = f"ignore/exports/before_{label}.json", f"ignore/exports/after_{label}.json"
    diff = [python, ASSESS_SCRIPT, "relationship-diff", "--before", b4, "--after", af, "--stop-on-type-change"]
    diff += [x for name in replaced for x in ("--replaced", name)]
    return {"guard_before": [cmd([python, BUILD_SCRIPT, "export-model", "--model-id", mid, "--out", b4])],
            "guard_after": [cmd([python, BUILD_SCRIPT, "export-model", "--model-id", mid, "--out", af]),
                            cmd(diff + (["--stop-on-lookup-change"] if lookup_changes else []))]}


def guard_structure(steps: list[dict], phase: int, python: str, mid: str, cmd: Callable, bundle: str,
                    files: dict[str, Any], expected: dict[str, list]) -> tuple[str, list[str]] | None:
    """Export the model before a phase's first step that changes attributes or relationships and after its last, and stop
    the script when something went that the plan didn't mean to change. A merge, a removal or a patch can take a
    relationship or a lookup table with it (seen 2026-12-09), and only the exports show it. Steps done by hand count
    in the phases about tables, types and attributes; what they do to lookups isn't known, so lookup changes are
    then only listed. Returns (export file, diff command) for a last look after the Studio publish."""
    def changes(st: dict) -> bool:
        return needs_studio_publish(st) or (bool(st.get("manual")) and st.get("kind") == "manual" and phase in REPUBLISH_PHASES)

    at = [i for i, st in enumerate(steps) if changes(st)]
    if not any(needs_studio_publish(steps[i]) for i in at) and not (at and phase == MERGED_KINDS["wire_relationships"]):
        return None
    spec = bundle_path(bundle, EXPECTED_SPEC.format(phase=phase))
    files[spec] = expected
    before, after, last = (f"ignore/exports/{x}_phase{phase}.json" for x in ("before", "after", "after_studio"))
    by_hand = any(steps[i].get("kind") == "manual" for i in at)

    def diff(to: str) -> list[str]:
        return [python, ASSESS_SCRIPT, "relationship-diff", "--before", before, "--after", to, "--expected", spec,
                "--stop-on-type-change"] + ([] if by_hand else ["--stop-on-lookup-change"])

    def export(to: str) -> list[str]:
        return [python, BUILD_SCRIPT, "export-model", "--model-id", mid, "--out", to]

    first_st, last_st = steps[at[0]], steps[at[-1]]
    first_st["guard_before"] = [cmd(export(before))] + list(first_st.get("guard_before") or [])
    last_st["guard_after"] = list(last_st.get("guard_after") or []) + [cmd(export(after)), cmd(diff(after))]
    return last, diff(last)


def unanswered_by_phase(findings: list[dict]) -> dict[int, list[str]]:
    """Phase -> findings still awaiting a decision (status proposed) that bear on it: the phases of their
    actions, else the finding's own phase."""
    out: dict[int, list[str]] = {}
    for f in findings:
        if (f.get("status") or "proposed") != "proposed":
            continue
        phases = {action_phase(f, a) for a in f.get("actions") or []} - {None} or {_phase_of(f)} - {None}
        for n in phases:
            out.setdefault(int(n), []).append(str(f.get("id")))
    return out


# ── check ────────────────────────────────────────────────────────────────────────────────────

def _dupes(ids: list[Any]) -> list[Any]:
    seen, dup = set(), []
    for i in ids:
        if i in seen and i not in dup:
            dup.append(i)
        seen.add(i)
    return dup


def check_bank(bank: dict, time_shift: dict[str, dict] | None = None) -> dict[str, Any]:
    problems: list[str] = []
    warnings: list[str] = []
    if not bank.get("model"):
        problems.append("bank: missing model")
    qs = bank.get("questions")
    if not isinstance(qs, list) or not qs:
        return {"problems": problems + ["bank: no questions"], "warnings": warnings}
    if _dupes([q.get("id") for q in qs]):
        problems.append(f"bank: duplicate ids {_dupes([q.get('id') for q in qs])}")
    for q in qs:
        qid = q.get("id") or "<no id>"
        if not q.get("id"):
            problems.append("bank: a question has no id")
        if q.get("level") not in LEVELS:
            problems.append(f"{qid}: level must be 1-5")
        if not (q.get("question") or "").strip():
            problems.append(f"{qid}: missing question text")
        if q.get("expected_path") not in PATHS:
            problems.append(f"{qid}: expected_path must be one of {', '.join(PATHS)}")
        if not (q.get("sql") or "").strip() and q.get("expected_path") != "not_answerable":
            problems.append(f"{qid}: missing sql")
        if (q.get("sql") or "").strip() and "{{MODEL}}" not in q["sql"]:
            warnings.append(f"{qid}: sql has no {{{{MODEL}}}} placeholder")
        for where, text in (("sql", q.get("sql") or ""), ("best answer", (q.get("best_answer") or {}).get("sql") or "")):
            for lint in _sql_lint(text, time_shift) + constant_measure_lint(text):
                warnings.append(f"{qid}: {where}: {lint}; fix with reason kind sql_error")
        for lint in bank_column_lint(q):
            warnings.append(f"{qid}: {lint}")
        for key in ("key", "measures", "metrics", "domain_claims"):
            if key in q and not isinstance(q[key], list):
                problems.append(f"{qid}: {key} must be a list")
        if q.get("use_case") is not None and not isinstance(q["use_case"], str):
            problems.append(f"{qid}: use_case must be a use-case id (text)")
        exp = q.get("expected") or {"source": "none"}
        src = exp.get("source", "none")
        if src not in EXPECTED_SOURCES:
            problems.append(f"{qid}: expected.source must be one of {', '.join(EXPECTED_SOURCES)}")
        if src == "inline" and not isinstance(exp.get("rows"), list):
            problems.append(f"{qid}: inline expected needs rows")
        if src == "reference_file" and not exp.get("file"):
            problems.append(f"{qid}: reference_file expected needs file")
        if src == "same_model_sql" and not (exp.get("sql") or "").strip():
            problems.append(f"{qid}: same_model_sql expected needs sql")
        if exp.get("strength") not in (None,) + STRENGTHS:
            problems.append(f"{qid}: expected.strength must be one of {', '.join(STRENGTHS)}")
        if src == "same_model_sql" and exp.get("strength") not in (None, "same_model"):
            problems.append(f"{qid}: same-model SQL can only be strength same_model")
    target = {str(k): float(v) for k, v in (bank.get("target_mix") or DEFAULT_MIX).items()}
    total_target = sum(target.values()) or 1.0
    counts = {str(lv): sum(1 for q in qs if q.get("level") == lv) for lv in LEVELS}
    mix = {lv: {"count": counts[lv], "share": round(counts[lv] / len(qs), 3),
                "target_share": round(target.get(lv, 0) / total_target, 3)} for lv in counts}
    tolerance = max(0.05, 1 / len(qs)) + 1e-9   # one question's share: a small (quick) bank can't round closer
    for lv, m in mix.items():
        if abs(m["share"] - m["target_share"]) > tolerance:
            warnings.append(f"level {lv}: {m['share']:.0%} of questions vs target {m['target_share']:.0%}")
    graded = sum(1 for q in qs if (q.get("expected") or {}).get("source", "none") != "none")
    can = [q for q in qs if q.get("expected_path") != "not_answerable"]
    given = sum(1 for q in can if (q.get("expected") or {}).get("source", "none") != "none")
    if 3 * given < len(can):
        warnings.append(f"{given} of {len(can)} answerable questions have an expected value: give at least a third one, from the "
                        f"strongest source there is. Without them the grade shows that the queries ran, not that the answers "
                        f"are right")
    return {"problems": problems, "warnings": warnings, "mix": mix,
            "with_expected_values": graded, "questions": len(qs)}


def _cycles(findings: list[dict]) -> list[str]:
    graph = {f.get("id"): [d for d in f.get("depends_on") or []] for f in findings}
    state: dict[Any, int] = {}
    found: list[str] = []

    def visit(node: Any, path: list[Any]) -> None:
        state[node] = 1
        for nxt in graph.get(node, []):
            if nxt not in graph:
                continue
            if state.get(nxt) == 1:
                found.append(" -> ".join(str(p) for p in path[path.index(nxt):] + [nxt]))
            elif not state.get(nxt):
                visit(nxt, path + [nxt])
        state[node] = 2

    for node in graph:
        if not state.get(node):
            visit(node, [node])
    return found


FINDING_LISTS = ("actions", "checks", "covers", "depends_on", "risks", "tests")


def check_findings(doc: dict) -> dict[str, Any]:
    problems: list[str] = []
    warnings: list[str] = []
    fs = doc.get("findings")
    if not isinstance(fs, list):
        return {"problems": ["findings: missing findings list"], "warnings": warnings}
    ids = [f.get("id") for f in fs]
    if _dupes(ids):
        problems.append(f"findings: duplicate ids {_dupes(ids)}")
    known = set(ids)
    for f in fs:
        fid = f.get("id") or "<no id>"
        wrong = [k for k in FINDING_LISTS if f.get(k) is not None and not isinstance(f[k], list)]
        if wrong:                                  # a text would be read letter by letter further on
            problems += [f"{fid}: {k} must be a list, not {type(f[k]).__name__}" for k in wrong]
            f = {**f, **{k: [] for k in wrong}}
        if not f.get("id"):
            problems.append("findings: a finding has no id")
        if f.get("category") not in CATEGORY_PHASE:
            if f.get("phase") in PHASES:
                warnings.append(f"{fid}: category '{f.get('category')}' is not a standard one")
            else:
                problems.append(f"{fid}: unknown category '{f.get('category')}' and no phase 1-7")
        if f.get("phase") is not None and f.get("phase") not in PHASES:
            problems.append(f"{fid}: phase must be 1-7")
        ap = f.get("applied_phases")
        if ap is not None and (not isinstance(ap, list) or any(p not in PHASES for p in ap)):
            problems.append(f"{fid}: applied_phases must be a list of phases 1-7")
        for key, allowed in (("impact", IMPACTS), ("effort", EFFORTS), ("status", STATUSES)):
            if f.get(key) not in allowed:
                problems.append(f"{fid}: {key} must be one of {', '.join(allowed)}")
        for dep in f.get("depends_on") or []:
            if dep not in known:
                problems.append(f"{fid}: depends_on unknown finding {dep}")
        for action in f.get("actions") or []:
            problems.extend(f"{fid}: {p}" for p in description_length_problems(action))
            aargs = action.get("args") or {}
            if action.get("kind") == "patch_model_object" and aargs.get("object_id") and not aargs.get("object_name"):
                warnings.append(f"{fid}: patch_model_object carries an object_id with no object_name: the id fits this copy "
                                f"of the model only, and nothing says which object it is")
            if action.get("kind") not in ACTION_KINDS:
                problems.append(f"{fid}: unknown action kind '{action.get('kind')}'")
            elif action.get("kind") == "create_time_shift_metric":
                targs = action.get("args") or {}
                problems.extend(f"{fid}: time shift '{targs.get('name')}': {p}" for p in time_shift_problems(targs))
                if not str(targs.get("description") or "").strip():
                    warnings.append(f"{fid}: time shift '{targs.get('name')}' has no description; say how to read "
                                    f"it (group by its period; no latest-period filter)")
            elif action.get("kind") == "create_compound_metric":
                cargs = action.get("args") or {}
                bad = compound_formula_problem(str(cargs["formula"])) if cargs.get("formula") else None
                if bad:
                    problems.append(f"{fid}: compound '{cargs.get('name')}': {bad}")
                warnings.extend(f"{fid}: compound '{cargs.get('name')}': {w}" for w in
                                compound_constant_warnings(str(cargs.get("formula") or "")))
                if cargs.get("join") not in (None, "", "outer", "inner"):
                    problems.append(f"{fid}: compound '{cargs.get('name')}': join must be outer or inner")
                elif warn := compound_join_warning(fid, cargs):
                    warnings.append(warn)
        if f.get("status") in ("modified", "declined") and not (f.get("decision_note") or "").strip():
            warnings.append(f"{fid}: {f.get('status')} without a decision_note")
        if not f.get("tests"):
            texts_only = bool(f.get("actions")) and all(a.get("kind") in ("rename_describe", "write_ai_descriptions")
                                                        for a in f["actions"])      # tested by the read-back, not a question
            if not f.get("checks") and not texts_only:
                warnings.append(f"{fid}: no tests named")
        cov = f.get("covered_by")
        if cov:
            other = next((g for g in doc.get("findings") or [] if g.get("id") == cov), None)
            if other is None:
                problems.append(f"{fid}: covered_by names '{cov}', which isn't a finding")
            elif f.get("actions"):
                warnings.append(f"{fid}: covered_by {cov} but it has actions of its own: they still run")
            elif other.get("status") == "declined" and f.get("status") in PLANNED_STATUSES:
                warnings.append(f"{fid}: covered_by {cov}, which is declined: nothing will fix it")
        for st in consult_steps(f) if f.get("status") != "declined" else []:
            warnings.append(f"{fid}: a manual step is a question for someone, not a model edit ('{st}'): make it "
                            f"its own finding with needs_answer and no action, so this one holds only steps that run")
    problems += [f"findings: dependency cycle {c}" for c in _cycles(fs)]
    problems += new_fact_metric_order_problems(fs)
    return {"problems": problems, "warnings": warnings}


def check_domain(doc: dict) -> dict[str, Any]:
    problems: list[str] = []
    warnings: list[str] = []
    claims = doc.get("claims")
    if not isinstance(claims, list):
        return {"problems": ["domain: missing claims list"], "warnings": warnings}
    if _dupes([c.get("id") for c in claims]):
        problems.append(f"domain: duplicate ids {_dupes([c.get('id') for c in claims])}")
    for c in claims:
        cid = c.get("id") or "<no id>"
        if not (c.get("claim") or "").strip():
            problems.append(f"{cid}: missing claim text")
        sources = c.get("sources")
        if not isinstance(sources, list) or not any(isinstance(s, dict) and (s.get("url") or s.get("title"))
                                                    for s in sources):
            problems.append(f"{cid}: no source — move it to assumptions or cite where it comes from")
        if c.get("verified_against_data") not in VERIFIED_VALUES:
            problems.append(f"{cid}: verified_against_data must be one of {', '.join(VERIFIED_VALUES)}")
        if c.get("verified_against_data") == "contradicted":
            warnings.append(f"{cid}: contradicted by the data — record a finding")
        for s in sources if isinstance(sources, list) else []:
            if not isinstance(s, dict):
                continue
            if s.get("type") not in (None,) + SOURCE_TYPES:
                warnings.append(f"{cid}: source type '{s.get('type')}' is not one of {', '.join(SOURCE_TYPES)}")
            if s.get("type") == "user_document" and not s.get("location"):
                warnings.append(f"{cid}: user document '{s.get('title')}' cited without a section or page")
    use_cases = doc.get("use_cases") or []
    if not isinstance(use_cases, list):
        problems.append("domain: use_cases must be a list")
        use_cases = []
    if _dupes([u.get("id") for u in use_cases]):
        problems.append(f"domain: duplicate use-case ids {_dupes([u.get('id') for u in use_cases])}")
    for u in use_cases:
        uid = u.get("id") or "<no id>"
        if not u.get("id"):
            problems.append("domain: a use case has no id")
        if not (u.get("description") or "").strip():
            problems.append(f"{uid}: missing use-case description")
        if u.get("priority") not in PRIORITIES:
            problems.append(f"{uid}: priority must be one of {', '.join(PRIORITIES)}")
        if not (u.get("source") or "").strip():
            warnings.append(f"{uid}: no source for this use case (user document, user statement or claim id)")
    if not use_cases:
        warnings.append("domain: no use_cases recorded; questions cannot be checked for coverage")
    user_docs = sorted({s.get("title") for c in claims for s in (c.get("sources") or [])
                        if isinstance(s, dict) and s.get("type") == "user_document" and s.get("title")})
    return {"problems": problems, "warnings": warnings, "claims": len(claims), "use_cases": len(use_cases),
            "user_documents": user_docs, "assumptions": len(doc.get("assumptions") or [])}


def check_coverage(bank: dict, domain: dict, meta: dict | None = None) -> dict[str, Any]:
    """Cross-check a bank against domain notes: every use case has questions, and every claim or
    use case a question cites exists. A quick assessment (meta.json "depth": "quick") may leave use cases
    uncovered if it lists them in "uncovered_use_cases" (ids or names): those are notes, not problems, except a
    high-priority one, which a quick assessment still covers."""
    problems: list[str] = []
    warnings: list[str] = []
    notes: list[str] = []
    meta = meta or {}
    listed = {str(x).strip().lower() for x in meta.get("uncovered_use_cases") or []} \
        if meta.get("depth") == "quick" else set()
    claims = {c.get("id") for c in domain.get("claims") or [] if isinstance(c, dict)}
    use_cases = {u.get("id"): u for u in domain.get("use_cases") or [] if isinstance(u, dict)}
    per_use_case = {uid: 0 for uid in use_cases}
    for q in bank.get("questions") or []:
        qid = q.get("id") or "<no id>"
        for cid in q.get("domain_claims") or []:
            if cid not in claims:
                problems.append(f"{qid}: cites unknown domain claim {cid}")
        uc = q.get("use_case")
        if uc is None:
            if use_cases:
                warnings.append(f"{qid}: no use_case")
        elif uc not in use_cases:
            problems.append(f"{qid}: unknown use case {uc}")
        else:
            per_use_case[uc] += 1
    total = sum(per_use_case.values()) or 1
    for uid, n in per_use_case.items():
        if n == 0:
            uc = use_cases[uid]
            named = {str(uid).lower(), str(uc.get("name") or uc.get("title") or "").strip().lower()} & listed
            if named and uc.get("priority") != "high":
                notes.append(f"use case {uid} has no questions: listed as uncovered in meta.json (quick assessment)")
            elif named:
                problems.append(f"use case {uid} has no questions: it is high priority, and a quick assessment still "
                                f"gives every high-priority use case a question (listing it as uncovered doesn't "
                                f"exempt it)")
            else:
                problems.append(f"use case {uid} has no questions"
                                + (" (a quick assessment may list it in meta.json uncovered_use_cases)"
                                   if meta.get("depth") == "quick" else ""))
        elif use_cases[uid].get("priority") == "high" and n / total < 1 / max(len(use_cases), 1):
            warnings.append(f"use case {uid} is high priority but has a below-average share of questions ({n})")
    return {"problems": problems, "warnings": warnings, **({"notes": notes} if notes else {}),
            "questions_per_use_case": per_use_case}


# ── CLI ──────────────────────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default="", help="Library URL used to find the MCP server (env MSTR_BASE)")
    ap.add_argument("--mcp-url", default=os.environ.get("MSTR_MCP_URL", ""), help="MCP endpoint (env MSTR_MCP_URL)")
    ap.add_argument("--server", default="mosaic", help="which tenant MCP server (default mosaic)")
    ap.add_argument("--replies", default="",
                    help="replay mode: read MCP replies saved in this folder instead of signing in; missing ones "
                         "are listed in <folder>/pending.json (for sessions that call the connector tools directly)")
    ap.add_argument("--fresh-since", default="",
                    help="with --replies: a reply saved before this moment is stale and asked again (the model changed "
                         "since). An ISO time (2026-11-14T16:00) or a file whose modification time marks the change")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("scope", help="list attributes and metrics and profile each attribute")
    sp.add_argument("--project", required=True)
    sp.add_argument("--model", required=True)
    sp.add_argument("--out", required=True)
    sp.add_argument("--no-profile", action="store_true", help="skip the per-attribute profiling queries")
    sp.add_argument("--where", default="", help="SQL condition that scopes profiling on large models")
    sp.add_argument("--sample-max", type=int, default=30,
                    help="list the values of attributes with at most this many distinct values (default 30)")
    sp.add_argument("--max-attributes", type=int, default=200, help="profile at most this many attributes")
    sp.add_argument("--profile-batch", type=int, default=8, help="attributes profiled per query (default 8)")
    sp.add_argument("--reuse-profiles", help="the previous round's scope.json: when the applied phases (--findings, "
                                              "--phases) changed only derived metrics, attributes with the same name "
                                              "and type keep their profile instead of being queried again")
    sp.add_argument("--findings", help="findings.json, with --reuse-profiles")
    sp.add_argument("--phases", nargs="*", default=[], help="applied phases (3,4,6), with --reuse-profiles")
    sp.add_argument("--plan", help="change_plan.json whose scripts were applied, with --reuse-profiles: its steps say "
                                   "what --phases changed (better than --findings, which also lists other rounds)")
    sp.add_argument("--model-export", help="the model export (build_mosaic.py export-model): with several fact "
                                           "tables, which tables are facts and which attributes reach each come "
                                           "from it, with no queries")
    sp.add_argument("--no-reach", action="store_true",
                    help="with several fact tables and no export: don't ask the per-fact reach queries (one per "
                         "fact and attribute); later checks then use the model's one anchor")
    sp.add_argument("--ask-reach", action="store_true",
                    help=f"with no export, send the reach queries even when there are more than {REACH_QUERY_LIMIT}")

    sp = sub.add_parser("run", help="run a question bank through the MCP query tool")
    sp.add_argument("--project", required=True)
    sp.add_argument("--bank", required=True)
    sp.add_argument("--out", required=True)
    sp.add_argument("--only", default="", help="comma-separated question ids")
    sp.add_argument("--levels", default="", help="comma-separated levels, e.g. 1,2")
    sp.add_argument("--max-rows", type=int, default=1000, help="rows kept per question (default 1000)")

    sp = sub.add_parser("relationships", help="test parent-child dependencies between attributes in the data")
    sp.add_argument("--project", required=True)
    sp.add_argument("--scope", required=True, help="scope.json from the scope command (with profiles)")
    sp.add_argument("--out", required=True)
    sp.add_argument("--entity", default="", help="entity key attribute (default: guessed from the profiles)")
    sp.add_argument("--where", default="", help="SQL condition that scopes the tests on large models")
    sp.add_argument("--max-pairs", type=int, default=120, help="child-parent pairs to test besides the entity tests")
    sp.add_argument("--batch", type=int, default=10, help="pairs per query (default 10)")
    sp.add_argument("--declared", help="JSON list of the model's declared relationships: [{child, parent}]")

    sp = sub.add_parser("roles", help="find numeric columns read as the wrong kind of object (codes and counts as "
                                      "measures, entity characteristics summed across rows, measures held as attributes)")
    sp.add_argument("--project", required=True)
    sp.add_argument("--scope", required=True, help="scope.json from the scope command (with profiles)")
    sp.add_argument("--out", required=True)
    sp.add_argument("--entity", default="", help="entity key attribute (default: relationships.json's, else guessed)")
    sp.add_argument("--relationships", help="relationships.json, for its entity")
    sp.add_argument("--where", default="", help="SQL condition that scopes the checks on large models")
    sp.add_argument("--batch", type=int, default=8, help="measures per query (default 8)")
    sp.add_argument("--low-span", type=int, default=ROLE_LOW_SPAN,
                    help=f"integer range treated as a code, band or small count (default {ROLE_LOW_SPAN})")

    sp = sub.add_parser("probe", help="automatic checks on attributes and metrics: rows lost, values only in a "
                                      "lookup, parts that don't add up, one value in every group, latest-only")
    sp.add_argument("--project", required=True)
    sp.add_argument("--scope", required=True, help="scope.json with profiles and an anchor metric")
    sp.add_argument("--out", required=True)
    sp.add_argument("--attributes", help="comma-separated names (default: every attribute with at most --max-values)")
    sp.add_argument("--metrics", help="comma-separated names (default: every metric)")
    sp.add_argument("--changed-since", help="previous scope.json: probe only what changed since (verify-changes)")
    sp.add_argument("--findings", help="findings.json: also probe objects named by actions of --phases")
    sp.add_argument("--phases", nargs="*", default=[],
                    help="phases applied this round: 3,4,6 or 3 4 6 (both were written)")
    sp.add_argument("--probe-all-changed", action="store_true",
                    help="probe every changed attribute (default: forms of a probed attribute, a new date's time "
                         "attributes other than (year), and numeric attributes with more than 50 values are "
                         "listed under not_probed)")
    sp.add_argument("--probe-type-changes", action="store_true",
                    help="probe value by value an attribute whose type changed even when its profile shows every "
                         "value kept (default: listed under type_checks, not probed)")
    sp.add_argument("--period", default="", help="period attribute: metrics are also checked across periods")
    sp.add_argument("--split", default="", help="partner attribute grouped with each object (default: a 3-30 "
                                                "value attribute)")
    sp.add_argument("--filter", default="", help='"<attribute>=<value>" (default: a latest-period flag, else the '
                                                 'latest period)')
    sp.add_argument("--where", default="")
    sp.add_argument("--max-values", type=int, default=PROBE_MAX_VALUES)
    sp.add_argument("--batch", type=int, default=6)
    sp.add_argument("--previous", help="the previous round's probes.json: a metric whose groups went from blank to 0 "
                                       "(or back) is a warning (verify-changes)")
    sp.add_argument("--cross-check", nargs="?", type=int, const=PROBE_CROSS_CHECK_SAMPLE, default=0, metavar="N",
                    help="also ask the full value lists (the old way) of a sample of N attributes (default 8: those "
                         "the one-row checks flag first) and record under cross_check whether they agree with the "
                         "one-row checks (item 32; a full assessment's first probe)")
    sp.add_argument("--no-calendar-filters", action="store_true",
                    help="skip the filter test on calendar attributes (year, quarter, month, date...; two queries "
                         "each): a filter that is ignored when the attribute isn't selected")
    sp.add_argument("--round", type=int, help="round number for the findings the calendar filter test raises")

    sp = sub.add_parser("question-sql", help="rewrite a question's governed SQL, keeping the earlier version")
    sp.add_argument("--bank", required=True)
    sp.add_argument("--id", required=True)
    g2 = sp.add_mutually_exclusive_group(required=True)
    g2.add_argument("--sql")
    g2.add_argument("--sql-file")
    g2.add_argument("--not-answerable", action="store_true")
    sp.add_argument("--reason-kind", required=True, choices=QUESTION_SQL_REASONS)
    sp.add_argument("--reason", required=True)
    sp.add_argument("--path", default="", choices=("",) + PATHS)
    sp.add_argument("--round", type=int, default=None)
    sp.add_argument("--scope", help="scope.json for the time-shift SQL check (default: the one beside --bank)")
    for k, what in (("key", "the columns that key the result"), ("measures", "the columns compared"),
                    ("metrics", "the model metrics it reads (default: found in the SQL, with a scope)")):
        sp.add_argument(f"--{k}", action="append", metavar="COLUMN", help=f"{what}, when they change with the SQL (repeatable)")

    sp = sub.add_parser("question-add", help="append questions to the bank, with the round and the reason for each")
    sp.add_argument("--bank", required=True)
    sp.add_argument("--from", dest="source", required=True, help="JSON: a question, a list, or {\"questions\": [...]}; a "
                    "missing id gets the next free one")
    sp.add_argument("--reason", required=True, help="what the bank doesn't test without them")
    sp.add_argument("--round", type=int, default=None)
    sp.add_argument("--scope", help="scope.json for the time-shift SQL check (default: the one beside --bank)")

    sp = sub.add_parser("question-edit", help="reword questions or change their level, key, expected value..., keeping the "
                        "earlier values")
    sp.add_argument("--bank", required=True)
    sp.add_argument("--id", help="one question, with --text")
    sp.add_argument("--text", help="its new wording")
    sp.add_argument("--edits", help="JSON for several, or for other fields: {\"Q1\": \"new text\", \"Q2\": {\"key\": [...]}}")
    sp.add_argument("--paths-from-sql", action="store_true",
                    help="set every expected_path to the path the question's SQL takes (needs the scope's metric names)")
    sp.add_argument("--scope", help="scope.json, for --paths-from-sql (default: the one beside --bank)")
    sp.add_argument("--reason-kind", required=True, choices=QUESTION_EDIT_REASONS)
    sp.add_argument("--reason", required=True)
    sp.add_argument("--round", type=int, default=None)

    sp = sub.add_parser("lookups", help="recommend lookup tables and write CSV templates for them")
    sp.add_argument("--probes", help="probes.json: attributes listing values with no fact rows point to existing tables")
    sp.add_argument("--model-export", help="the model's export JSON (build_mosaic.py export-model): its lookup tables, "
                                           "definitive; without it they are inferred")
    sp.add_argument("--calendar-lookups", action="store_true",
                    help="calendar parents from lookup CSVs instead of time attributes (when a date column can't be "
                         "converted)")
    sp.add_argument("--project", required=True)
    sp.add_argument("--scope", required=True)
    sp.add_argument("--out", required=True)
    sp.add_argument("--csv-dir", required=True, help="folder for the CSV templates")
    sp.add_argument("--relationships", help="relationships.json, to consider an entity table")
    sp.add_argument("--period", default="", help="period attribute (default: guessed)")
    sp.add_argument("--where", default="")
    sp.add_argument("--max-code-values", type=int, default=200,
                    help="treat text attributes with at most this many values as codes (default 200)")

    sp = sub.add_parser("check-lookup", help="check a filled lookup file is load-ready: the table's load format, its "
                        "header, the existing columns unchanged from the template; with --project, also against the "
                        "reloaded table")
    sp.add_argument("--lookups", help="lookups.json from the lookups command (needed with --id, and for --record)")
    sp.add_argument("--id", help="the suggestion's id (X-..., L-...)")
    sp.add_argument("--table", help="instead of --id: an existing lookup table of the model (one already extended "
                    "and reloaded, which no suggestion names); needs --scope and --model-export")
    sp.add_argument("--scope", help="scope.json (with --table)")
    sp.add_argument("--model-export", help="the model export (with --table): the table's columns and load format")
    sp.add_argument("--csv", help="the filled file (default: the template path in lookups.json)")
    sp.add_argument("--project", help="query the model: compare the reloaded table with the file (after a reload)")
    sp.add_argument("--model", help="model name (default: lookups.json)")
    sp.add_argument("--read-as", action="append", default=[], metavar="COLUMN=NAME",
                    help="how the connector answers a column the suggestion doesn't map (a new description form)")
    sp.add_argument("--record", action="store_true", help="save the result in lookups.json (the workbook shows it)")

    sp = sub.add_parser("grade", help="compare results with expected values; summarize by level and path")
    sp.add_argument("--bank", required=True)
    sp.add_argument("--results", required=True)
    sp.add_argument("--out", required=True)
    sp.add_argument("--tolerance", type=float, default=None,
                    help="relative tolerance when a question sets none (default 1e-6)")
    sp.add_argument("--previous", help="an earlier graded.json: report changed verdicts and regressions")
    sp.add_argument("--carry", action="append", metavar="RESULTS", help="after `run --only`: an earlier results file for "
                    "the questions not run (repeatable, newest first); kept out of the round's cost and changes")
    sp.add_argument("--scope", help="scope.json (default: the one beside --bank): coverage counted from the model's own "
                    "metrics, and which of them the questions read")

    sp = sub.add_parser("baseline", help="freeze reviewed answers of ungraded questions as baselines")
    sp.add_argument("--bank", required=True, help="question bank to update in place")
    sp.add_argument("--results", required=True, help="results.json holding the reviewed answers")
    sp.add_argument("--ids", required=True, help="comma-separated question ids, reviewed and judged right")
    sp.add_argument("--round", type=int, default=None)
    sp.add_argument("--note", default="", help="what the review checked")
    sp.add_argument("--force", action="store_true", help="also for questions that have an expected value")

    sp = sub.add_parser("best-answer", help="set a question's best answer, or override it with a recorded reason")
    sp.add_argument("--bank", required=True, help="question bank to update in place")
    sp.add_argument("--id", required=True)
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--sql", help="expert SQL over the model's own columns")
    g.add_argument("--sql-file", help="file holding the expert SQL")
    g.add_argument("--not-answerable", help="why no SQL over this model can answer it")
    sp.add_argument("--reason-kind", required=True, choices=BEST_ANSWER_REASONS)
    sp.add_argument("--reason", default="", help="for an override: the decision, the data change or the error")
    sp.add_argument("--rationale", default="", help="what the SQL does and why it is the right definition")
    sp.add_argument("--round", type=int, default=None)
    sp.add_argument("--scope", help="scope.json for the time-shift SQL check (default: the one beside --bank)")

    sp = sub.add_parser("references", help="names saved SQL uses that the model no longer has: compare this "
                        "round's scope with the previous one, rewrite SQL where the replacement is certain")
    sp.add_argument("--old-scope", required=True, help="the previous round's scope (scope_round<N-1>.json)")
    sp.add_argument("--scope", required=True)
    sp.add_argument("--bank", required=True)
    sp.add_argument("--model-export", help="this round's export: the key form a plain name became")
    sp.add_argument("--old-model-export", help="the previous round's export: objects renamed (same id)")
    sp.add_argument("--apply", action="store_true", help="rewrite the SQL (reason kind model_change) in --bank")
    sp.add_argument("--findings", help="findings.json: report which earlier name findings are resolved; its "
                                       "approved rename_describe renames count as replacements (no export needed)")
    sp.add_argument("--round", type=int)
    sp.add_argument("--out", required=True)

    sp = sub.add_parser("join-paths", help="does every attribute join each fact table (a cross join otherwise); "
                        "relationships lost since the previous round")
    sp.add_argument("--project", required=True)
    sp.add_argument("--scope", required=True)
    sp.add_argument("--model-export", help="the export: tables each attribute reaches, declared relationships")
    sp.add_argument("--previous", help="the previous round's join_paths.json, to compare relationships")
    sp.add_argument("--findings", help="findings.json: report which earlier join-paths findings are resolved")
    sp.add_argument("--phases", nargs="*", default=[],
                    help="applied phases (3,4,6): when they changed only derived metrics, --previous is carried "
                         "forward instead of re-run (no attribute it would test is new)")
    sp.add_argument("--plan", help="change_plan.json whose scripts were applied: its steps say what --phases changed "
                                   "(better than --findings, which also lists other rounds)")
    sp.add_argument("--always", action="store_true", help="re-run even when --phases changed only derived metrics")
    sp.add_argument("--where", default="")
    sp.add_argument("--round", type=int)
    sp.add_argument("--max-attributes", type=int, default=300)
    sp.add_argument("--filter-sample", type=int, default=JOIN_PATHS_FILTER_SAMPLE, metavar="N",
                    help="with scope's export checks: filter-test the attributes the export predicts ignored and N "
                         "others per fact (0 = every attribute)")
    sp.add_argument("--estimate", action="store_true",
                    help="print how many queries the run would ask, per fact, and ask none")
    sp.add_argument("--out", required=True)

    sp = sub.add_parser("relationship-diff", help="relationships one model export has and another lacks (by "
                        "name); exits 1 when any was lost, with the actions that restore them")
    sp.add_argument("--before", required=True)
    sp.add_argument("--after", required=True)
    sp.add_argument("--expected", help="what the plan meant to change (its specs/expected_phase_<n>.json): those changes "
                    "are listed as planned and don't stop the script")
    sp.add_argument("--replaced", action="append", default=[], metavar="TABLE",
                    help="a table another one takes the place of (repeatable): also exit 1 when that is only half done")
    sp.add_argument("--stop-on-lookup-change", action="store_true",
                    help="also exit 1 when an attribute's lookup table changed (after a type change, where none should)")
    sp.add_argument("--stop-on-type-change", action="store_true",
                    help="also exit 1 when a relationship changed type (one_to_many to many_to_many); without it the "
                         "change is only reported")

    sp = sub.add_parser("add-findings", help="merge the findings references / join-paths proposed into "
                        "findings.json (existing ones keep their status)")
    sp.add_argument("--findings", required=True)
    sp.add_argument("--from", dest="sources", action="append", required=True, help="references or join-paths output")

    sp = sub.add_parser("check-descriptions",
                        help="read back the descriptions a change wrote: SHOW COLUMNS and get_semantics (2 calls)")
    sp.add_argument("--project", required=True)
    sp.add_argument("--model", required=True)
    sp.add_argument("--spec", required=True,
                    help="a rename_describe spec ({items: [{object_type, current_name, new_name?, description}]})")
    sp.add_argument("--out", required=True)

    sp = sub.add_parser("plan", help="order approved findings into phases with commands and test plans")
    sp.add_argument("--findings", required=True)
    sp.add_argument("--out", required=True)
    sp.add_argument("--model-id", default="", help="model objectId for the generated commands")
    sp.add_argument("--project", default="", help="project for the regression commands")
    sp.add_argument("--bank", default="question_bank.json", help="question bank path for the regression commands")
    sp.add_argument("--status", default=",".join(PLANNED_STATUSES),
                    help="finding statuses to plan (default approved,modified). Not proposed: a finding nobody "
                         "answered blocks its phases")
    sp.add_argument("--python", default="python3", help="interpreter in the generated commands")
    sp.add_argument("--quoting", choices=["posix", "powershell"], default="posix",
                    help="quoting for the display form of each command")
    sp.add_argument("--scope", default=None,
                    help="scope.json: with several facts, a count of an attribute several fact tables hold needs "
                         "args.base_metric")
    sp.add_argument("--model-export", default=None,
                    help="export-model file of the model to change: object ids the findings carry are checked against it, "
                         "and one from another copy of the model is replaced by its object_name's")
    sp.add_argument("--bundle-dir", default=None,
                    help=f"where the plan's specs and lookup CSVs go, relative to the repo root (default "
                         f"{BUNDLE_ROOT}/<model-slug>; git ignores ignore/)")

    sp = sub.add_parser("check", help="validate question bank, findings and domain notes files; with --bank "
                        "and --domain, also check that every use case has questions")
    sp.add_argument("--bank")
    sp.add_argument("--findings")
    sp.add_argument("--domain")
    sp.add_argument("--scope", help="scope.json: its metric formulas let the bank check catch time-shift misuse")
    sp.add_argument("--meta", help="meta.json (default: the one beside --bank): a quick assessment's "
                                   "uncovered_use_cases are notes in the coverage check, not problems")
    return ap


def _bank_time_shift(args: argparse.Namespace) -> dict[str, dict]:
    """Time-shift metrics from --scope, else from the scope.json beside the bank (none when neither exists)."""
    path = getattr(args, "scope", None) or os.path.join(os.path.dirname(os.path.abspath(args.bank)), "scope.json")
    return time_shift_from_scope(path)


def _bank_metrics(args: argparse.Namespace) -> list[str]:
    """The model's metric names from --scope, else from the scope.json beside the bank."""
    path = getattr(args, "scope", None) or os.path.join(os.path.dirname(os.path.abspath(args.bank)), "scope.json")
    if not os.path.exists(path):
        return []
    return [str(m.get("name")) for m in (_load_json(path) or {}).get("metrics") or [] if m.get("name")]


def main(argv: list[str] | None = None, runner_factory: Callable[[argparse.Namespace], Runner] | None = None) -> int:
    import plain_output      # strategy-platform/scripts, on the path since the top of this file
    plain_output.enable()
    args = build_parser().parse_args(argv)

    def log(msg: str) -> None:
        print(f"[assess] {msg}", file=sys.stderr)

    made: list[Runner] = []

    def runner() -> Runner:
        if runner_factory is not None:
            r = runner_factory(args)
        elif args.replies:
            r = ReplayRunner(args.replies, fresh_since=_moment(args.fresh_since))
        else:
            r = McpRunner(args.base, args.mcp_url, args.server)
        made.append(r)
        return r
    runner.made = made  # type: ignore[attr-defined]

    if args.cmd in LIVE_COMMANDS or (args.cmd == "check-lookup" and args.project):
        try:
            code = _live(args, runner, log)
            pending = [r for r in made if getattr(r, "pending", None)]
            if pending and hasattr(pending[0], "write_pending"):
                path = pending[0].write_pending()
                print(json.dumps({"ok": False, "pending": len(pending[0].pending), "pending_file": path,
                                  "next": "save the replies listed there, then run the same command again"},
                                 indent=2))
                return 3
            return code
        except PendingReply:
            r = made[-1]
            print(json.dumps({"ok": False, "pending": len(r.pending), "pending_file": r.write_pending(),
                              "next": "save the replies listed there, then run the same command again"}, indent=2))
            return 3
        except Exception as e:  # sign-in, MCP and network failures: one line, no traceback
            if type(e).__name__ in ("McpError", "AuthError") or isinstance(e, OSError) or \
                    type(e).__module__.startswith(("requests", "urllib3")):
                print(f"FATAL: {type(e).__name__}: {e}", file=sys.stderr)
                return 2
            raise
    return _offline(args)


def _live(args: argparse.Namespace, runner: Callable[[], Runner], log: Callable[[str], None]) -> int:
    if args.cmd == "scope":
        reuse, why = None, ""
        if args.reuse_profiles:
            structural = structural_actions(_load_json(args.findings) if args.findings else None,
                                            _phase_list(args.phases), _load_json(args.plan) if args.plan else None)
            if structural is None:
                why = ("--reuse-profiles needs --phases, with --plan (the plan that was applied) or --findings: "
                       "profiling every attribute")
            elif structural:
                why = f"applied phases change more than derived metrics ({', '.join(structural[:5])}): profiling every attribute"
            else:
                reuse = _load_json(args.reuse_profiles)
        export = _load_json(args.model_export) if args.model_export else None
        out = scope_model(runner(), args.project, args.model, profile=not args.no_profile, where=args.where,
                          sample_max=args.sample_max, max_attributes=args.max_attributes,
                          profile_batch=args.profile_batch, reuse_from=reuse, export=export,
                          reach=not args.no_reach, ask_reach=args.ask_reach, log=log)
        if why:
            out["notes"]["profiles_not_reused"] = why
        if args.model_export:
            out["sources"] = source_info(export=args.model_export)
        _write_json(args.out, out)
        if _pending(runner):
            return 3
        facts = out.get("facts") or []
        print(json.dumps({"ok": True, "out": args.out, "attributes": len(out["attributes"]),
                          "metrics": len(out["metrics"]), "maturity": out["maturity"]["estimated_level"],
                          **({"fact_tables": [f["table"] for f in facts],
                              "dimension_tables_with_metrics": [d["table"] for d in out.get("dimension_tables") or []],
                              "reach_from": out.get("fact_source"),
                              **({"entity": out["entity"]["attribute"]} if out.get("entity") else {}),
                              **({"reach_waiting": out["reach_waiting"]} if out.get("reach_waiting") else {})}
                             if len(facts) > 1 or out.get("dimension_tables") else {}),
                          **out["notes"]}, indent=2))
        return 0
    if args.cmd == "relationships":
        declared = _load_json(args.declared) if args.declared else None
        out = review_relationships(runner(), args.project, _load_json(args.scope), entity=args.entity,
                                   where=args.where, max_pairs=args.max_pairs, batch=args.batch,
                                   declared=declared, log=log)
        _write_json(args.out, out)
        if _pending(runner):
            return 3
        print(json.dumps({"ok": True, "out": args.out, "entity": out["entity"], "tested_pairs": out["tested_pairs"],
                          "parent_child": len(out["suggestions"]["parent_child"]),
                          "one_to_one": len(out["suggestions"]["same_entity_one_to_one"])}, indent=2))
        return 0
    if args.cmd == "roles":
        entity = args.entity or ((_load_json(args.relationships) or {}).get("entity") if args.relationships else "")
        out = review_roles(runner(), args.project, _load_json(args.scope), entity=entity or "", where=args.where,
                           batch=args.batch, low_span=args.low_span, log=log)
        out["sources"] = source_info(scope=args.scope)
        _write_json(args.out, out)
        if _pending(runner):
            return 3
        print(json.dumps({"ok": True, "out": args.out, "entity": out["entity"], "measures_checked": out["measures_checked"],
                          "candidates": {r: sum(1 for c in out["candidates"] if c["role"] == r)
                                         for r in sorted({c["role"] for c in out["candidates"]})}}, indent=2))
        return 0
    if args.cmd == "probe":
        scope = _load_json(args.scope)
        attrs = [x.strip() for x in args.attributes.split(",") if x.strip()] if args.attributes else None
        mets = [x.strip() for x in args.metrics.split(",") if x.strip()] if args.metrics else None
        if args.changed_since or args.findings:
            phases = [int(p) for p in re.split(r"[,\s]+", " ".join(args.phases or [])) if p.strip().isdigit()]
            changed = changed_objects(_load_json(args.changed_since) if args.changed_since else None, scope,
                                      _load_json(args.findings) if args.findings else None, phases or None)
            attrs = changed["attributes"] if attrs is None else attrs
            mets = changed["metrics"] if mets is None else mets
        # a type change that kept every value (same count, same range) needs no value-by-value probe: the scope
        # profiles already answer whether the values parsed; join-paths tests its filter
        type_checks = type_only_changes(_load_json(args.changed_since), scope) if args.changed_since else {}
        if type_checks and not args.probe_type_changes and attrs is not None and not args.attributes:
            attrs = [n for n in attrs if (type_checks.get(n) or {}).get("verdict") != "values kept"]
        not_probed: dict[str, str] = {}
        if attrs is not None and not args.attributes and not args.probe_all_changed:
            attrs, not_probed = trim_probe_list(attrs, scope)
        out = probe_objects(runner(), args.project, scope, attributes=attrs, metrics=mets, period=args.period,
                            split=args.split, filter_spec=args.filter, where=args.where, max_values=args.max_values,
                            batch=args.batch, previous=_load_json(args.previous) if args.previous else None,
                            cross_check=args.cross_check or 0, calendar_filters=not args.no_calendar_filters,
                            round_no=args.round, log=log)
        if type_checks:
            out["type_checks"] = type_checks
        if not_probed:
            out["not_probed"] = not_probed
        out["warnings"] = list(out.get("warnings") or []) + time_attribute_floor(scope)
        waiting = any(getattr(r, "pending", None) for r in getattr(runner, "made", []))
        if args.findings and scope.get("export_checks") is not None and not waiting:   # the export checks ran: they can
            # resolve; with replies missing, a finding not raised yet would read as resolved
            out["earlier_findings"] = resolved_findings(_load_json(args.findings), out.get("findings") or [],
                                                        command="probe")
        out["sources"] = source_info(scope=args.scope)
        _write_json(args.out, out)
        if _pending(runner):
            return 3
        print(json.dumps({"ok": True, "out": args.out, "attributes": len(out["attributes"]),
                          "metrics": len(out["metrics"]), "warnings": len(out["warnings"]),
                          **({"type_checks": {n: c["verdict"] for n, c in out["type_checks"].items()}}
                             if out.get("type_checks") else {})}, indent=2))
        return 0
    if args.cmd == "check-lookup":
        return _check_lookup_cmd(args, runner)
    if args.cmd == "join-paths":
        scope = _load_json(args.scope)
        retest = filters_to_retest(_load_json(args.findings)) if args.findings else None
        if args.estimate:
            est = join_path_plan(scope, _load_json(args.model_export) if args.model_export else None,
                                 max_attributes=args.max_attributes, filter_sample=args.filter_sample, retest=retest)
            per_fact = {a: {"attributes": len(p), "filter_tests": sum(1 for x in p.values() if x["filter"])}
                        for a, p in est["plan"].items()}
            print(json.dumps({"queries": est["queries"], "per_fact": per_fact, "note": est["note"],
                              **({"repeat_tests_up_to": est["repeat_tests_up_to"]} if est.get("repeat_tests_up_to") else {})}, indent=2))
            return 0
        prev = _load_json(args.previous) if args.previous else None
        structural = structural_actions(_load_json(args.findings) if args.findings else None, _phase_list(args.phases),
                                        _load_json(args.plan) if args.plan else None) if args.phases else None
        if not prev and structural == [] and not args.always:   # nothing it tests changed, and nothing to carry forward
            print(json.dumps({"ok": True, "out": None, "not_run": "the applied phases changed only derived metrics, so "
                              "joins and filters are as they were; no --previous result to carry forward. Record it as "
                              "not run, or pass --always to test them now"}, indent=2))
            return 0
        if prev and prev.get("incomplete"):
            print("[join-paths] --previous is incomplete (replies were missing): not carried forward", file=sys.stderr)
            prev = None
        if prev and structural == [] and not args.always:
            tested = {n.casefold() for n in (prev.get("attributes") or {})} | \
                     {n.casefold() for n in prev.get("not_tested") or []}
            new = [t["name"] for t in _testable_attributes(scope, _load_json(args.model_export) if args.model_export
                                                           else None) if t["name"].casefold() not in tested]
            if not new and not any(v.get("verdict") == "pending" for r in (prev.get("attributes") or {}).values()
                                   for v in r.values()):
                out = dict(prev, carried={"from": args.previous, "round": args.round,
                                          "reason": "the applied phases changed only derived metrics: joins and "
                                                    "attributes are as the previous round tested them"})
                if args.findings:
                    out["earlier_findings"] = resolved_findings(
                        _load_json(args.findings), out.get("findings") or [],
                        out.get("relationships") if args.model_export else None,
                        tested=join_paths_tested(out.get("attributes") or {}, scope))
                out["sources"] = source_info(scope=args.scope, export=args.model_export)
                _write_json(args.out, out)
                print(json.dumps({"out": args.out, "carried": out["carried"], "unjoined": out.get("unjoined"),
                                  "filter_problems": sorted(out.get("filter_problems") or [])}, indent=2))
                return 0
        out = check_join_paths(runner(), args.project, scope,
                               export=_load_json(args.model_export) if args.model_export else None,
                               previous=_load_json(args.previous) if args.previous else None, where=args.where,
                               round_no=args.round, max_attributes=args.max_attributes,
                               filter_sample=args.filter_sample, retest=retest, log=log)
        if _pending(runner):   # nothing can be called resolved, and a later round must not carry this forward
            out["incomplete"] = "replies are missing: run the same command again once they are saved"
        elif args.findings:
            out["earlier_findings"] = resolved_findings(
                _load_json(args.findings), out["findings"],
                out.get("relationships") if args.model_export else None, tested=join_paths_tested(out["attributes"], scope))
        out["sources"] = source_info(scope=args.scope, export=args.model_export)
        _write_json(args.out, out)
        print(json.dumps({"out": args.out, "facts": out["facts"], "unjoined": out["unjoined"],
                          "filter_problems": sorted(out["filter_problems"]),
                          "metrics_filtering_flagged": out["metrics_filtering_flagged"],
                          "relationship_changes": out["relationship_changes"],
                          "findings": [f["id"] for f in out["findings"]],
                          **({"earlier_findings": out["earlier_findings"]} if out.get("earlier_findings") else {}),
                          **({"incomplete": out["incomplete"]} if out.get("incomplete") else {})}, indent=2))
        return _pending(runner)
    if args.cmd == "check-descriptions":
        spec = _load_json(args.spec)
        out = check_descriptions(runner(), args.project, args.model, spec.get("items") if isinstance(spec, dict) else spec)
        if out.get("pending"):   # no counts until both replies are in (they would read as all missing)
            print(json.dumps({"ok": False, "pending": True, "out": None}, indent=2))
            return 3
        _write_json(args.out, out)
        print(json.dumps({"ok": not out.get("error"), "counts": out["counts"], "out": args.out}, indent=2))
        return 0
    if args.cmd == "lookups":
        scope = _load_json(args.scope)
        rel = _load_json(args.relationships) if args.relationships else None
        sugg = lookup_suggestions(scope, period=args.period, max_code_values=args.max_code_values, relationships=rel,
                                  time_attributes=not args.calendar_lookups,
                                  probes=_load_json(args.probes) if args.probes else None,
                                  export=_load_json(args.model_export) if args.model_export else None)
        export = _load_json(args.model_export) if args.model_export else None
        built = build_lookups(runner(), args.project, scope, sugg, args.csv_dir, where=args.where, export=export)
        doc = {"version": 1, "model": scope.get("model"), "lookups": built,
               "sources": source_info(scope=args.scope, export=args.model_export)}
        chosen = args.period or guess_period(scope)
        if chosen and (period_kind(scope, chosen) == "event" or (
                (scope.get("period") or {}).get("attribute") == chosen and "rows_per_entity_and_period" in scope["period"])):
            doc["notes"] = [f"no latest-period lookup for '{chosen}': {(scope.get('period') or {}).get('note')}"]
        _write_json(args.out, doc)
        if _pending(runner):
            return 3
        print(json.dumps({"ok": True, "out": args.out, "suggestions": len(built),
                          "csv_files": [b["csv"] for b in built if b.get("csv")], "notes": doc.get("notes") or []},
                         indent=2))
        return 0
    if args.cmd == "run":
        bank = _load_json(args.bank)
        problems = check_bank(bank)["problems"]
        if problems:
            print(json.dumps({"ok": False, "problems": problems}, indent=2))
            return 2
        out = run_bank(runner(), args.project, bank, only=args.only, levels=args.levels,
                       max_rows=args.max_rows, log=log)
        _write_json(args.out, out)
        if _pending(runner):
            return 3
        print(json.dumps({"ok": True, "out": args.out, **out["summary"]}, indent=2))
        return 0
    return 2


LIVE_COMMANDS = ("scope", "run", "relationships", "roles", "probe", "lookups", "join-paths", "check-descriptions")   # commands that query the model


def _pending(runner: Callable[[], Runner]) -> bool:
    """True when the runner made for this command is a replay runner with replies still missing."""
    made = getattr(runner, "made", [])
    return any(getattr(r, "pending", None) for r in made)


def table_entry(scope: dict, export: dict, table: str) -> dict[str, Any] | None:
    """A check-lookup entry for an existing lookup table, from the export: its columns, how the connector
    answers each, its load format. For a table already extended and reloaded, which no suggestion names."""
    groups = existing_lookup_tables(scope, export=export)
    key = _table_key(table)
    name = next((t for t in groups if _table_key(t) == key), None)
    if name is None:
        return None
    g = groups[name]
    return {"id": f"T-{_slug(key)}", "kind": "existing_table", "table": name, "attribute": g.get("key"),
            "columns": list(g.get("columns") or []),
            "read_as": {c: v for c, v in (g.get("read_as") or {}).items() if not str(c).startswith("_v_")},
            "load_format": load_formats(export).get(key), "source": "check-lookup --table"}


def _check_lookup_cmd(args: argparse.Namespace, runner: Callable[[], Runner] | None = None) -> int:
    data = _load_json(args.lookups) if args.lookups else {"lookups": []}
    if args.table:
        if not (args.scope and args.model_export):
            print(json.dumps({"ok": False, "error": "--table needs --scope and --model-export"}, indent=2))
            return 2
        entry = table_entry(_load_json(args.scope), _load_json(args.model_export), args.table)
        if not entry:
            print(json.dumps({"ok": False, "error": f"no lookup table '{args.table}' in the export"}, indent=2))
            return 2
        args.id = entry["id"]
        data.setdefault("model", _load_json(args.scope).get("model"))
    else:
        entry = next((x for x in data.get("lookups") or [] if x.get("id") == args.id), None) if args.id else None
        if not entry:
            print(json.dumps({"ok": False, "error": f"no suggestion '{args.id}' in {args.lookups}" if args.id
                              else "give --id (with --lookups) or --table"}, indent=2))
            return 2
    path = args.csv or entry.get("csv")
    if not path:
        print(json.dumps({"ok": False, "error": f"'{args.id}' has no CSV file; pass --csv"}, indent=2))
        return 2
    extra = dict(x.split("=", 1) for x in args.read_as if "=" in x)
    if extra or entry.get("kind") == "code_lookup":
        entry = {**entry, "read_as": {**({entry["columns"][0]: entry["attribute"]} if entry.get("kind") == "code_lookup"
                                        else {}), **(entry.get("read_as") or {}), **extra}}
    live = None
    if runner is not None:
        cols = [c for c in (entry.get("template") or {}).get("columns") or entry.get("columns") or []
                if (entry.get("read_as") or {}).get(c)]
        live, err = _read_table_rows(runner(), args.project, args.model or data.get("model") or "",
                                     entry.get("read_as") or {}, cols)
        if live is None:
            if re.search(r"COLUMN_NOT_FOUND|does not exist", str(err or ""), re.I):
                err = (f"{err} — the connector no longer has a name this check used: the scope (or lookups.json) "
                       f"is older than the model. Re-run scope (and lookups) on the current model first.")
            print(json.dumps({"ok": False, "error": err}, indent=2))
            return 2
    res = check_lookup_csv(entry, path, live_rows=live)
    if args.record:
        if not args.lookups:
            print(json.dumps({"ok": False, "error": "--record needs --lookups"}, indent=2))
            return 2
        if args.table:   # an existing table joins lookups.json so the workbook shows its check
            data["lookups"] = [x for x in data.get("lookups") or [] if x.get("id") != entry["id"]] + [{**entry, "csv": path}]
        for x in data.get("lookups") or []:
            if x.get("id") == args.id:
                x["check"] = {k: res[k] for k in ("ok", "csv", "problems", "warnings") if k in res}
                if live is not None:
                    x["check"]["against_model"] = True
        _write_json(args.lookups, data)
    print(json.dumps(res, indent=2))
    return 0 if res["ok"] else 1


def _offline(args: argparse.Namespace) -> int:
    if args.cmd == "check-lookup":
        return _check_lookup_cmd(args)
    if args.cmd == "references":
        old, new, bank = _load_json(args.old_scope), _load_json(args.scope), _load_json(args.bank)
        findings_doc = _load_json(args.findings) if getattr(args, "findings", None) else None
        changes = reference_changes(old, new, export=_load_json(args.model_export) if args.model_export else None,
                                    old_export=_load_json(args.old_model_export) if args.old_model_export else None,
                                    renames=approved_renames(findings_doc))
        usage = apply_reference_changes(bank, changes, round_no=args.round, apply=args.apply)
        dchanges = date_filter_changes(old, new)
        dates = apply_date_filter_changes(bank, dchanges, round_no=args.round, apply=args.apply)
        if args.apply and (usage["rewritten"] or dates):
            _write_json(args.bank, bank)
        out = {"version": 1, "model": new.get("model"), "removed": changes, "usage": usage,
               "date_filters": {"changes": dchanges, "rewritten": dates},
               "findings": reference_findings(changes, usage, args.round),
               "carried": usage["carried"]}   # not tests of the rename they were carried to
        if getattr(args, "findings", None):
            done = resolved_findings(_load_json(args.findings), out["findings"])
            done = {k: [i for i in v if i.startswith("N-")] for k, v in done.items()}
            out["earlier_findings"] = done
        _write_json(args.out, out)
        print(json.dumps({"out": args.out, "names_gone": [c["name"] for c in changes],
                          "rewritten": len(usage["rewritten"]), "date_filters_rewritten": len(dates),
                          "applied": args.apply,
                          "unresolved": usage["unresolved"], "findings": [f["id"] for f in out["findings"]]},
                         indent=2))
        return 0
    if args.cmd == "relationship-diff":
        meant = _load_json(args.expected) if args.expected else {"replaced": args.replaced} if args.replaced else None
        res = relationship_diff(_load_json(args.before), _load_json(args.after), meant)
        print(json.dumps(res, indent=2))
        stop = False
        if res["lost"]:
            print(f"STOP: {len(res['lost'])} relationship(s) lost: "
                  + "; ".join(f"{r['parent']} -> {r['child']} ({r['type'].replace('_', ' ')}" + (f", on table {r['table']}" if r.get("table") else "") + ")"
                              for r in res["lost"])
                  + ". Declare it again in Studio, save, and run the same command again: it compares once more before it goes on. "
                    "If it can't be put back, stop here and verify the phase (references/verify.md, step 3a): join-paths then "
                    "proposes the action that restores it.", file=sys.stderr)
            stop = True
        if res["attributes_lost"]:
            print(f"{'STOP' if meant else 'NOTE'}: {len(res['attributes_lost'])} attribute(s) gone that nothing "
                  f"planned to remove: {', '.join(res['attributes_lost'][:20])}", file=sys.stderr)
            stop = stop or bool(meant)
        for x in res.get("replaced") or []:
            if x["problems"]:
                print(f"STOP: the replacement of table '{x['table']}'" + (f" by '{x['by'][0]}'" if x.get("by") else "")
                      + " isn't finished: " + "; ".join(x["problems"]) + ". Finish it in Studio, save, and run the same command "
                        "again.", file=sys.stderr)
                stop = True
            elif x.get("unclear"):
                print(f"NOTE: table '{x['table']}': {x['unclear']}. Compare its values when this phase is verified.", file=sys.stderr)
        if res.get("settings_changed"):
            print("NOTE: model setting(s) changed, which can change answers: " + "; ".join(
                f"{x['setting']}: {x['before']} -> {x['after']}" for x in res["settings_changed"]), file=sys.stderr)
        for r in res.get("turned_invalid") or []:
            print(f"WARNING: the relationship {r['parent']} -> {r['child']} is now marked invalid"
                  + (" (this plan changed it)" if r["planned_change"] else ", and this plan didn't touch it")
                  + ": check a filter through it before relying on the model.", file=sys.stderr)
        if res.get("not_applied"):
            print("NOTE: planned but not in the model (a step skipped?): " + "; ".join(res["not_applied"]), file=sys.stderr)
        if res["type_changed"]:
            what = "; ".join(f"{r['parent']} -> {r['child']}: {r['before']} -> {r['after']}" for r in res["type_changed"])
            print(f"{'STOP' if args.stop_on_type_change else 'NOTE'}: {len(res['type_changed'])} relationship(s) changed "
                  f"type: {what}", file=sys.stderr)
            stop = stop or args.stop_on_type_change
        if res["lookup_changed"] and args.stop_on_lookup_change:
            print(f"STOP: Strategy changed the lookup table of {len(res['lookup_changed'])} attribute(s): "
                  + "; ".join(f"{x['attribute']}: {x['before']} -> {x['after']}" for x in res["lookup_changed"][:10])
                  + ". Don't republish: compare both exports first (references/verify.md, step 3a).", file=sys.stderr)
            stop = True
        return 1 if stop else 0
    if args.cmd == "add-findings":
        doc = _load_json(args.findings)
        new = [f for src in args.sources for f in _load_json(src).get("findings") or []]
        res = merge_findings(doc, new)
        _write_json(args.findings, doc)
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "grade":
        bank = _load_json(args.bank)
        results = _load_json(args.results)
        if args.carry:
            results = carry_results(bank, results, [_load_json(p) for p in args.carry])
        scope_path = args.scope or os.path.join(os.path.dirname(os.path.abspath(args.bank)), "scope.json")
        grade_scope = _load_json(scope_path) if args.scope or os.path.isfile(scope_path) else None
        scope_note = ""
        if grade_scope and not args.scope and str(grade_scope.get("model") or "").casefold() != str(bank.get("model") or "").casefold():
            scope_note = f"the scope.json beside the bank is of another model ('{grade_scope.get('model')}'): not used"
            grade_scope = None
        elif not grade_scope:
            scope_note = "no scope.json beside the bank: coverage is counted from the metrics the questions list (pass --scope)"
        out = grade_bank(bank, results, bank_dir=os.path.dirname(os.path.abspath(args.bank)),
                         tolerance=args.tolerance, previous=_load_json(args.previous) if args.previous else None,
                         scope=grade_scope)
        if scope_note:
            out["summary"]["coverage"]["note"] = scope_note
        _write_json(args.out, out)
        report = {"ok": True, "out": args.out, "by_verdict": out["summary"]["by_verdict"]}
        if out["summary"]["run"]["kind"] != "full":
            report["run"] = out["summary"]["run"]
            report["not_run"] = [g["id"] for g in out["questions"] if g["verdict"] == "not_run"][:50]
        if scope_note:
            report["note"] = scope_note
        if "regressions" in out:
            report["regressions"] = out["regressions"]
        if out["baseline_changes"]:
            report["baseline_changes"] = out["baseline_changes"]   # review: an intended fix or a regression
        print(json.dumps(report, indent=2))
        return 0
    if args.cmd == "best-answer":
        bank = _load_json(args.bank)
        sql = args.sql or ""
        if args.sql_file:
            with open(args.sql_file, encoding="utf-8") as f:
                sql = f.read()
        out = set_best_answer(bank, args.id, sql=sql, not_answerable=args.not_answerable or "",
                              reason_kind=args.reason_kind, reason=args.reason, rationale=args.rationale,
                              round_no=args.round, time_shift=_bank_time_shift(args))
        if out["ok"]:
            _write_json(args.bank, bank)
        print(json.dumps(out, indent=2))
        return 0 if out["ok"] else 2
    if args.cmd == "question-sql":
        bank = _load_json(args.bank)
        sql = args.sql or ""
        if args.sql_file:
            with open(args.sql_file, encoding="utf-8") as f:
                sql = f.read()
        out = set_question_sql(bank, args.id, sql=sql, not_answerable=bool(args.not_answerable),
                               reason_kind=args.reason_kind, reason=args.reason, round_no=args.round, path=args.path,
                               time_shift=_bank_time_shift(args), model_metrics=_bank_metrics(args),
                               columns={k: getattr(args, k) for k in ("key", "measures", "metrics")})
        if out["ok"]:
            _write_json(args.bank, bank)
        print(json.dumps(out, indent=2))
        return 0 if out["ok"] else 2
    if args.cmd in ("question-add", "question-edit"):
        bank = _load_json(args.bank)
        if args.cmd == "question-add":
            out = add_questions(bank, _load_json(args.source), reason=args.reason, round_no=args.round,
                                time_shift=_bank_time_shift(args))
        elif sum((bool(args.edits), bool(args.id and args.text), args.paths_from_sql)) != 1:
            out = {"ok": False, "problems": ["give --id and --text, or --edits, or --paths-from-sql"]}
        elif args.paths_from_sql:
            names = _bank_metrics(args)
            labels = {i: {"expected_path": p} for i, p in path_mismatches(bank, names).items()}
            out = (edit_questions(bank, labels, reason_kind="error", reason=args.reason, round_no=args.round) if labels else
                   {"ok": bool(names), **({"edited": {}} if names else {"problems": ["give --scope: it names the model's metrics"]})})
        else:
            out = edit_questions(bank, _load_json(args.edits) if args.edits else {args.id: args.text},
                                 reason_kind=args.reason_kind, reason=args.reason, round_no=args.round)
        if out["ok"]:
            _write_json(args.bank, bank)
        print(json.dumps(out, indent=2))
        return 0 if out["ok"] else 2
    if args.cmd == "baseline":
        bank = _load_json(args.bank)
        out = freeze_baselines(bank, _load_json(args.results), [i.strip() for i in args.ids.split(",") if i.strip()],
                               round_no=args.round, note=args.note, force=args.force)
        if out["frozen"]:
            _write_json(args.bank, bank)
        print(json.dumps({"ok": not out["unknown"], **out}, indent=2))
        return 0 if not out["unknown"] else 2
    if args.cmd == "plan":
        statuses = tuple(s.strip() for s in args.status.split(",") if s.strip())
        if "proposed" in statuses:
            print(json.dumps({"ok": False, "problems": [
                "--status proposed can't be planned: a proposed finding blocks its phases until it is answered, so "
                "they would get no script. To preview one, set it to approved in a copy of findings.json"]}, indent=2))
            return 2
        bad = [s for s in statuses if s not in STATUSES]
        if bad:
            print(json.dumps({"ok": False, "problems": [f"unknown status {bad}"]}, indent=2))
            return 2
        earlier = (_load_json(args.out) or {}) if os.path.isfile(args.out) else {}
        before_id = earlier.get("plan_id")
        bundle_dir, bundle_from = plan_bundle_dir(args, earlier)
        out = build_plan(_load_json(args.findings), model_id=args.model_id, statuses=statuses,
                         python=args.python, quoting=args.quoting, project=args.project, bank=args.bank,
                         scope=_load_json(args.scope) if args.scope else None,
                         export=_load_json(args.model_export) if args.model_export else None,
                         bundle_dir=bundle_dir)
        _write_json(args.out, out)
        base = os.path.dirname(os.path.abspath(args.out))   # stands for the repo root: paths are relative to it
        for rel, content in (out.get("files") or {}).items():   # spec files the commands read (relative paths)
            if rel in (out.get("files_held") or []):               # only blocked phases read it: not yet
                continue
            dest = os.path.normpath(os.path.join(base, rel))
            if not dest.startswith(base + os.sep):
                continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            _write_json(dest, content)
        for rel, src in (out.get("copies") or {}).items():       # lookup CSVs the scripts load, into the bundle
            dest = os.path.normpath(os.path.join(base, rel))
            if dest.startswith(base + os.sep) and os.path.exists(src):
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.copyfile(src, dest)
        id_note = ("new plan" if before_id is None else
                   "plan_id unchanged: scripts already delivered for this plan still run" if before_id == out["plan_id"]
                   else f"plan_id changed ({before_id} -> {out['plan_id']}): nothing is left to run, so the scripts "
                        f"made before now refuse, as they should (their phases are applied)" if not out["phases"]
                   else f"plan_id changed ({before_id} -> {out['plan_id']}): the steps changed, so the earlier plan "
                        f"and scripts made from it are refused; use this one")
        print(json.dumps({"ok": not out["problems"], "out": args.out, "plan_id": out["plan_id"], "plan_id_note": id_note,
                          "bundle_dir": out["bundle_dir"], "bundle_dir_from": bundle_from,
                          "phases": [p["phase"] for p in out["phases"]],
                          "steps": sum(len(p["steps"]) for p in out["phases"]), "files": sorted(out.get("files") or {}),
                          "problems": out["problems"], "warnings": out["warnings"]}, indent=2))
        return 1 if out["problems"] else 0
    # check
    if not (args.bank or args.findings or args.domain):
        print(json.dumps({"ok": False, "problems": ["pass --bank, --findings and/or --domain"]}, indent=2))
        return 2
    report: dict[str, Any] = {}
    if args.bank:
        report["bank"] = check_bank(_load_json(args.bank), time_shift_from_scope(getattr(args, "scope", None) or ""))
        if not getattr(args, "scope", None):
            report["bank"]["notes"] = ["no --scope: the time-shift SQL check was skipped"]
        else:
            labels = path_mismatches(_load_json(args.bank), _bank_metrics(args))
            if labels:
                report["bank"]["warnings"].append(
                    f"{len(labels)} question(s) have an expected_path their SQL doesn't take (grade counts from the SQL): "
                    f"{', '.join(f'{i} {p}' for i, p in list(labels.items())[:15])}{' …' if len(labels) > 15 else ''}. "
                    f"question-edit --paths-from-sql sets them all")
    if args.findings:
        report["findings"] = check_findings(_load_json(args.findings))
    if args.domain:
        report["domain"] = check_domain(_load_json(args.domain))
    if args.bank and args.domain:
        meta_path = getattr(args, "meta", None) or os.path.join(os.path.dirname(os.path.abspath(args.bank)), "meta.json")
        meta = _load_json(meta_path) if os.path.isfile(meta_path) else {}
        report["coverage"] = check_coverage(_load_json(args.bank), _load_json(args.domain), meta)
    ok = not any(r["problems"] for r in report.values())
    print(json.dumps({"ok": ok, **report}, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
