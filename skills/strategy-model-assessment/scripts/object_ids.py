"""Object ids inside a change plan, checked against the model they are meant for.

An id belongs to one copy of a model: a body written for another copy names tables that this one doesn't have. An export of
the model (build_mosaic.py export-model) says which ids it holds and what they are called.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterator

_ID = re.compile(r"[0-9A-Fa-f]{32}")
_KINDS = (("tables", "table"), ("attributes", "attribute"), ("factMetrics", "metric"), ("metrics", "metric"))


def model_of(export: dict | None) -> dict:
    m = (export or {}).get("model")
    m = m[0] if isinstance(m, list) and m else m
    return m if isinstance(m, dict) else {}


class ModelIds:
    """The ids an export holds, anywhere in it, and its tables, attributes and metrics by name."""

    def __init__(self, export: dict):
        self.all = {i.upper() for i in _ID.findall(json.dumps(export))}
        self.named: dict[tuple[str, str], list[str]] = {}
        for key, kind in _KINDS:
            for o in model_of(export).get(key) or []:
                info = o.get("information") or {}
                oid, name = info.get("objectId") or o.get("id") or info.get("id"), info.get("name")
                if oid and name:
                    self.named.setdefault((kind, str(name).casefold()), []).append(str(oid))

    def has(self, oid: Any) -> bool:
        return str(oid or "").upper() in self.all

    def by_name(self, kind: str, name: Any) -> list[str]:
        return self.named.get((kind, str(name or "").casefold()), [])


def _refs(node: Any) -> Iterator[dict]:
    """Every object that carries an id: {"objectId", "subType", "name"} (a table, an attribute ...) or {"id", "name"} (a form)."""
    if isinstance(node, dict):
        if any(isinstance(node.get(k), str) and _ID.fullmatch(node[k]) for k in ("objectId", "id")):
            yield node
        for v in node.values():
            yield from _refs(v)
    elif isinstance(node, list):
        for v in node:
            yield from _refs(v)


def check_body(body: Any, ids: ModelIds, fix: bool = False) -> tuple[list[str], list[str], list[str]]:
    """(problems, replaced, notes) for the ids inside a body. A table, attribute or metric the model doesn't hold is a
    problem; with `fix`, the id of the one object of that kind with the same name takes its place, in the body itself. Other
    ids (functions, forms) can be the same in every model or new, so they are only noted."""
    problems, replaced, notes = [], [], []
    for ref in _refs(body):
        key = "objectId" if isinstance(ref.get("objectId"), str) else "id"
        oid, name, sub = ref[key], ref.get("name"), str(ref.get("subType") or "").lower()
        if ids.has(oid) or "function" in sub:
            continue
        kind = next((k for k in ("table", "attribute", "metric") if k in sub and "form" not in sub), "")
        label = f"{sub.replace('_', ' ') or 'object'} '{name}'" if name else (sub.replace("_", " ") or "object")
        if not kind:
            text = f"{label} has an id ({oid[:8]}...) that isn't in the export"
            if text not in notes:
                notes.append(text)
            continue
        hits = ids.by_name(kind, name)
        if fix and len(hits) == 1:
            ref[key] = hits[0]
            text = f"{label}: {oid[:8]}... -> {hits[0][:8]}..."
            if text not in replaced:
                replaced.append(text)
            continue
        text = f"{label} has an id ({oid[:8]}...) of another model or copy" + (
            f"; {len(hits) or 'no'} {kind}{'s' if len(hits) != 1 else ''} here with that name" if name else "")
        if text not in problems:
            problems.append(text)
    return problems, replaced, notes
