"""Applies one phase of a change plan. It asks its questions through `ask` and never reads the keyboard itself, so the
command line (apply_plan.py) decides who answers.

What it guarantees, whoever answers:
- nothing runs from a plan that was edited, replaced by a newer one, made by a newer engine, or whose findings were
  decided again; nor with an object id the model doesn't hold;
- every change has its dry run first, and an answer after it;
- a step that builds on an earlier one of the phase is dry-run only after that one was applied;
- the first change that fails stops the phase, and a results file says what ran, so a rerun goes on from there.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from typing import Any, Callable, Iterable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import assess_model  # noqa: E402
import decisions  # noqa: E402
import engine_version  # noqa: E402
import object_ids  # noqa: E402

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), *[os.pardir] * 3))
SCRIPTS = (assess_model.BUILD_SCRIPT, assess_model.ASSESS_SCRIPT)   # the only programs a plan may run

# Steps whose dry run shows what they do and that only add an object, or set names, texts and formats: they can share one
# question. Everything else is asked on its own, and keeps its place in the plan.
GROUPED = ("create_conditional_metric", "create_compound_metric", "create_level_metric", "create_weighted_average",
           "create_time_shift_metric", "add_column_fact_metric", "add_column_attribute", "patch_fact_metrics",
           "rename_describe")
READ_ONLY = ("export-model", "relationship-diff")      # run around the steps without a question
# What the planner writes for its actions. A plan file can come from someone else: it runs nothing beyond this list.
CHANGES = ("add-column-attribute", "add-column-fact-metric", "add-source-table", "add-time-attributes", "ai-descriptions", "certify",
           "create-compound-metric", "create-conditional-metric", "create-formula-attribute", "create-level-metric",
           "create-time-shift-metric", "create-weighted-average", "delete-derived-metric", "merge-attributes",
           "patch-fact-metrics", "patch-model-object", "publish", "remove-relationships", "rename-describe", "set-column-types",
           "show-forms", "wire-relationships")
DONE = ("applied", "by_hand")          # in the model: not run again
EXIT_DONE, EXIT_FAILED, EXIT_REFUSED, EXIT_STOPPED = 0, 1, 2, 3


class Stop(Exception):
    """The phase ends here."""

    def __init__(self, code: int, text: str):
        super().__init__(text)
        self.code, self.text = code, text


# ── the steps, their order and their groups ─────────────────────────────────────────────────

@dataclasses.dataclass
class Step:
    n: int                      # its number in the plan's phase, from 1
    raw: dict
    mentions: set[str]          # every name the step's command or spec holds
    writes: set[str]            # names it creates, frees or takes
    alone: bool

    @property
    def kind(self) -> str:
        return str(self.raw.get("kind") or "")

    @property
    def label(self) -> str:
        return f"{self.n}. {self.raw.get('finding')}: {describe(self)}"


def _argv(step: dict, which: str = "apply") -> list[str]:
    return list((step.get(which) or {}).get("argv") or [])


def _flag(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1] if flag in argv[:-1] else ""


def _name(text: Any) -> str:
    return " ".join(str(text or "").split()).casefold()


def _texts(node: Any) -> Iterable[str]:
    """Every text in a spec but descriptions, which may name other objects without using them."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k != "description":
                yield from _texts(v)
    elif isinstance(node, list):
        for v in node:
            yield from _texts(v)
    elif isinstance(node, str):
        yield node


# flags whose values are texts, settings or data, never the name of an object
_NOT_NAMES = ("--description", "--format", "--display-format", "--function", "--join", "--data-type", "--level-rule", "--periods",
              "--aggregation", "--elements")


def _named_args(argv: list[str]) -> list[str]:
    """The arguments that can name an object: a filter's values ('North') are data, even when a metric is called that."""
    out, flag, taken = [], "", 0
    for a in argv[3:]:
        if a.startswith("--"):
            flag, taken = a, 0
            continue
        taken += 1
        if flag not in _NOT_NAMES and not (flag in ("--and", "--range") and taken > 1):
            out.append(a)
    return out


def _specs(argv: list[str], files: dict[str, Any]) -> list[Any]:
    return [files[a] for a in argv if a in files]


def read_step(n: int, raw: dict, files: dict[str, Any]) -> Step:
    argv = _argv(raw)
    texts = [*_named_args(argv), *(t for spec in _specs(argv, files) for t in _texts(spec))]
    mentions = set()
    for t in texts:
        mentions.add(_name(t))
        mentions |= {_name(x.split(":", 1)[-1]) for x in re.findall(r"\[([^\[\]]+)\]", t)}
        if " -> " in t:
            mentions |= {_name(x) for x in t.split(" -> ")}
    kind = str(raw.get("kind") or "")
    writes = {_name(_flag(argv, f)) for f in ("--name", "--numerator-name", "--denominator-name")}
    if kind == "create_weighted_average":     # the helper metrics' default names
        writes |= {_name(f"{_flag(argv, '--name')} {x}") for x in ("numerator", "denominator")}
    if kind == "rename_describe":
        writes |= {_name(it.get(k)) for spec in _specs(argv, files) for it in spec.get("items") or []
                   if it.get("new_name") for k in ("current_name", "new_name")}
    alone = bool(kind not in GROUPED or raw.get("manual") or raw.get("guard_before") or raw.get("guard_after")
                 or not raw.get("dry_run"))
    return Step(n, raw, mentions - {""}, writes - {""}, alone)


def needs(step: Step, earlier: Iterable[Step]) -> list[Step]:
    """The earlier steps whose result this one uses: a name one of them creates, frees or takes."""
    return [e for e in earlier if e.writes & (step.mentions | step.writes)]


def group_steps(steps: list[Step]) -> list[list[Step]]:
    """The order to run in. A step asked on its own stays where the plan has it, and nothing moves across it. Between two of
    those, each group holds the steps whose earlier steps are all in the groups before it: it can be dry-run as a whole. Two
    steps that touch one name, one of them writing it, keep the plan's order."""
    out: list[list[Step]] = []
    run: list[Step] = []

    def close() -> None:
        level: dict[int, int] = {}
        for i, s in enumerate(run):
            before = [level[e.n] + 1 for e in run[:i] if e.writes & (s.mentions | s.writes) or s.writes & e.mentions]
            level[s.n] = max(before, default=0)
        for lv in range(max(level.values(), default=-1) + 1):
            out.append([s for s in run if level[s.n] == lv])
        run.clear()

    for s in steps:
        if s.alone:
            close()
            out.append([s])
        else:
            run.append(s)
    close()
    return out


def describe(step: Step) -> str:
    """The step in one line, for the person who approves it."""
    raw, argv = step.raw, _argv(step.raw)
    title, name, kind = str(raw.get("title") or kind_text(step.kind)), _flag(argv, "--name"), step.kind
    if raw.get("manual"):
        return f"by hand: {title}"
    again = " (rewrites the existing one in place)" if "--replace" in argv or "--update" in argv else ""
    if kind == "create_compound_metric":
        return f"metric '{name}' = {_flag(argv, '--formula')}{again}"
    if kind == "create_conditional_metric":
        source = _flag(argv, "--source-metric") or f"count of {_flag(argv, '--count-attribute')}"
        tests = []
        for i, a in enumerate(argv):
            if a in ("--elements", "--and", "--range"):
                end = next((j for j in range(i + 1, len(argv)) if argv[j].startswith("--")), len(argv))
                vals = argv[i + 1:end]
                tests.append(f"{_flag(argv, '--attribute')} is {' or '.join(vals)}" if a == "--elements" else
                             f"{vals[0]} is {' or '.join(vals[1:])}" if a == "--and" and vals else " ".join(vals))
        return f"metric '{name}' = {source}{' where ' + ' and '.join(tests) if tests else ''}{again}"
    if kind.startswith("create_") or kind.startswith("add_column_"):
        return f"{kind_text(kind)} '{name}'{again}" if name else title
    if kind == "delete_derived_metric":
        return f"DELETE the metric {_flag(argv, '--name') or _flag(argv, '--object-id')}"
    if kind == "merge_attributes":
        return f"merge attributes: {_flag(argv, '--merge')} (the first one is deleted)"
    return title


def kind_text(kind: str) -> str:
    return kind.replace("create_", "new ").replace("add_column_", "new ").replace("_", " ") or "step"


def spec_lines(step: Step, files: dict[str, Any]) -> list[str]:
    """What a step with a spec file changes, line by line."""
    out = []
    for spec in _specs(_argv(step.raw), files):
        if not isinstance(spec, dict):
            continue
        for it in spec.get("items") or []:
            if it.get("intervals"):
                out.append(f"{it.get('attribute')}: {', '.join(map(str, it['intervals']))}")
                continue
            bits = [f"'{it.get('current_name') or it.get('object_type')}'" + (f" -> '{it['new_name']}'" if it.get("new_name") else "")]
            if it.get("description") is not None:
                text = str(it["description"])
                bits.append(f"adds to the description: {text}" if it.get("append") else
                            "description: " + (text[:100].rstrip() + "..." if len(text) > 103 else text))
            out.append(", ".join(bits))
        for r in spec.get("relationships") or []:
            was = f"{r['retype_from']} to " if r.get("retype_from") else ""
            out.append(f"{r.get('parent_attribute')} -> {r.get('child_attribute')}: {was}{r.get('type') or 'one_to_many'}")
        for m in spec.get("metrics") or []:
            out.append(f"'{m.get('name')}': " + ", ".join(f"{k} {v}" for k, v in m.items() if k not in ("name", "object_id")))
    return out


# ── checks before anything runs ─────────────────────────────────────────────────────────────

def phase_of(plan: dict, number: int) -> dict:
    for ph in plan.get("phases") or []:
        if ph.get("phase") == number:
            return ph
    have = ", ".join(str(ph.get("phase")) for ph in plan.get("phases") or [])
    raise Stop(EXIT_REFUSED, f"the plan has no phase {number}" + (f" (it has {have})" if have else ": nothing is left to apply"))


def bundle_of(plan: dict, root: str) -> str:
    """The plan's folder, under ignore/ in the clone (git never commits it: it names the model and holds its data)."""
    rel = os.path.normpath(str(plan.get("bundle_dir") or "")).replace("\\", "/")
    if not rel.startswith("ignore/"):
        raise Stop(EXIT_REFUSED, f"the plan's folder '{plan.get('bundle_dir')}' isn't under ignore/: git would see files that "
                                 f"name the model. Plan again without --bundle-dir, or with one under ignore/")
    return os.path.join(root, *rel.split("/"))


def _read(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def _command_problem(argv: list[str], allowed: Iterable[str], model_id: str) -> str:
    """Why this command may not run here, or ''. argparse takes a flag's beginning and --flag=value too: neither is let through."""
    if len(argv) < 3 or argv[1].replace("\\", "/") not in SCRIPTS:
        return "runs something other than this engine's scripts"
    if argv[2] not in allowed:
        return f"runs {argv[2]}, which has no place there"
    if argv[2] != "relationship-diff":
        flag = "--object-id" if argv[2] == "certify" else "--model-id"
        named = [a for a in argv[3:] if a.startswith("--") and len(a) > 2 and flag.startswith(a.split("=", 1)[0])]
        if named != [flag] or _flag(argv, flag) != model_id:
            return "names another model than the plan's, or none"
    for a, value in zip(argv[3:], [*argv[4:], ""]):
        path = os.path.normpath(value.replace("\\", "/")).replace("\\", "/")
        writes = len(a) > 2 and any(f.startswith(a.split("=", 1)[0]) for f in ("--out", "--before-out"))
        if writes and ("=" in a or not path.startswith("ignore/")):
            return "writes outside ignore/"
    return ""


def check_commands(ph: dict, model_id: str) -> list[str]:
    """The promise that nothing changes without an answer, held against the plan file itself: a dry run is one, what runs without
    a question only reads, a step applies what its dry run showed, and all of it is about the plan's model."""
    bad = []

    def check(where: str, argv: list[str], allowed: Iterable[str]) -> bool:
        problem = _command_problem(argv, allowed, model_id)
        if problem:
            bad.append(f"{where} {problem}: {' '.join(argv[1:3])}")
        return not problem

    for n, st in enumerate(ph.get("steps") or [], 1):
        dry, change = _argv(st, "dry_run"), _argv(st)
        for g in (*(st.get("guard_before") or []), *(st.get("guard_after") or [])):
            check(f"step {n}: a comparison that runs without a question", list(g.get("argv") or []), READ_ONLY)
        fine = not change or check(f"step {n}", change, CHANGES)
        kind = str(st.get("kind") or "")
        if fine and change and kind in GROUPED and change[2] != kind.replace("_", "-"):
            bad.append(f"step {n} is called {kind} and runs {change[2]}")
        if not dry or not check(f"step {n}: its dry run", dry, (*CHANGES, "get-model-object")) or not fine or not change:
            continue
        if dry[2] == "get-model-object":      # the object as it is, saved before a patch
            shown = dry[3:dry.index("--out")] if "--out" in dry else dry[3:]
            same = change[2] == "patch-model-object" and change[3:3 + len(shown)] == shown
        else:
            shown = [a for a in dry[2:] if a != "--dry-run"]
            if len(shown) == len(dry) - 2:
                bad.append(f"step {n}: its dry run would change the model: it has no --dry-run")
                continue
            same = change[2:2 + len(shown)] == shown and "--dry-run" not in change
        if not same:
            bad.append(f"step {n}: its dry run shows something other than what it applies")
    for a in ph.get("after") or []:
        if a.get("command"):
            check("the end of the phase", list(a["command"].get("argv") or []), (*READ_ONLY, "publish", "certify"))
    return bad


def unfinished_before(plan: dict, ph: dict, root: str) -> list[str]:
    """The plan's earlier phases that this clone hasn't seen to the end, in words."""
    out = []
    for p in plan.get("phases") or []:
        if p["phase"] >= ph["phase"] or not any(st.get("apply") or st.get("manual") for st in p.get("steps") or []):
            continue
        res = _read(os.path.join(bundle_of(plan, root), f"phase_{p['phase']}_results.json")) or {}
        ran = res if res.get("plan_id") == plan.get("plan_id") else {}
        if not ran.get("finished"):
            out.append(f"{p['phase']} ({'waits for answers' if p.get('blocked_by') else 'stopped part-way' if ran.get('steps') else 'not run'})")
    return out


def check_plan(plan: dict, ph: dict, root: str, findings: dict | None, preview: bool = False) -> tuple[list[str], list[str]]:
    """(why this phase can't run, what the user should know), without signing in. A preview changes nothing, so undecided
    findings don't stop it: the answer may depend on what it shows."""
    bad, notes = [], []
    bad += [f"the plan has a problem: {p}" for p in plan.get("problems") or []]
    if plan.get("plan_id") != assess_model.plan_digest(plan):
        bad.append("the plan file was edited after it was made: its id doesn't match its steps. Change the findings and plan again")
    if not plan.get("model_id"):
        bad.append("the plan has no model id: plan again with --model-id")
    blocked = ph.get("blocked_by") or (plan.get("unanswered") or {}).get(str(ph.get("phase"))) or []
    if blocked:
        why = f"these findings need an answer first: {', '.join(blocked)}. Decide them (decisions.py decide), then plan again"
        (notes if preview else bad).append(f"to apply this phase, {why}" if preview else why)
    bad += check_commands(ph, str(plan.get("model_id") or ""))
    waiting = unfinished_before(plan, ph, root)
    if waiting:
        notes.append(f"earlier phases of this plan aren't finished here: {', '.join(waiting)}. Later phases build on earlier ones")
    commit = plan.get("engine_commit")
    have = engine_version.has_commit(commit) if commit else None
    if commit and have is False:
        bad.append(f"the plan was made with engine {commit[:7]}, which this clone doesn't have (it is at "
                   f"{engine_version.described(engine_version.engine_commit())}). Update it with git pull")
    elif have is None:
        notes.append("can't check that this engine is as new as the plan's"
                     + (f" ({commit[:7]}): no git history here" if commit else ": the plan doesn't say which one made it"))
    planned = plan.get("planned_decisions")
    if findings is None or planned is None:
        notes.append("decisions made after the plan were not checked: "
                     + ("findings.json isn't beside the plan (--findings says where it is)" if findings is None else
                        "this plan is from an engine that didn't record them"))
    else:
        now = {f.get("id"): f for f in findings.get("findings") or []}
        for fid in ph.get("findings") or []:
            f, was = now.get(fid), planned.get(fid)
            if f is None or was is None or f.get("status") in (*decisions.DONE, "failed"):
                continue
            if f.get("status") != was.get("status") or not decisions.same_text(f.get("decision_note"), was.get("note")):
                bad.append(f"{fid} was decided again after the plan was made ({was.get('status')} -> {f.get('status')}): plan again")
    return bad, notes


def install(plan: dict, ph: dict, root: str, plan_dir: str) -> list[str]:
    """Put the phase's spec files (from the plan itself) and lookup CSVs where its commands read them. A bundle that a newer
    plan wrote, or a spec edited by hand since this plan was installed, is refused. Returns what couldn't be done."""
    bundle, pid = bundle_of(plan, root), str(plan.get("plan_id") or "")
    os.makedirs(bundle, exist_ok=True)
    marker, stamp = os.path.join(bundle, "plan_id.txt"), os.path.join(bundle, "plan_made_at.txt")

    def text(path: str) -> str:
        try:
            with open(path, encoding="utf-8-sig") as f:
                return f.read().strip()
        except FileNotFoundError:
            return ""
    there, made = text(marker), str(plan.get("made_at") or "")
    if there and there != pid:
        owner, _, when = text(stamp).partition(" ")
        if owner != there:        # the PowerShell writer sets plan_id.txt alone: that plan was made before the file was
            when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(os.path.getmtime(marker)))
        if not made or made <= when:
            return [f"the folder {plan['bundle_dir']} belongs to another plan ({there}), and this one ({pid}) is not newer. "
                    f"Use the newest change_plan.json, or plan again"]
    used = json.dumps(ph)
    bad = []
    for rel, content in (plan.get("files") or {}).items():
        if rel not in used:
            continue
        dest = os.path.normpath(os.path.join(root, rel))
        if not dest.startswith(os.path.normpath(root) + os.sep):
            bad.append(f"the plan writes outside this clone: {rel}")
            continue
        if there == pid and os.path.exists(dest) and _read(dest) != content:
            bad.append(f"{rel} was changed after the plan was installed. Change the findings and plan again, or delete the "
                       f"file to have the plan's own written back")
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        decisions.save(os.path.dirname(dest), os.path.basename(dest), content)
    for rel, src in (plan.get("copies") or {}).items():
        dest = os.path.normpath(os.path.join(root, rel))
        if rel not in used and os.path.basename(rel) not in used:
            continue
        if not dest.startswith(os.path.normpath(root) + os.sep):
            bad.append(f"the plan writes outside this clone: {rel}")
            continue
        found = next((p for p in (os.path.join(plan_dir, rel), os.path.join(plan_dir, src), src) if os.path.isfile(p)), None)
        if found and os.path.abspath(found) != dest:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copyfile(found, dest)
        elif not os.path.isfile(dest):
            bad.append(f"{rel} is missing: copy it there from the assessment folder ({src})")
    if not bad:
        for path, value in ((marker, pid), (stamp, f"{pid} {made}")):
            with open(path, "w", encoding="utf-8") as f:
                f.write(value + "\n")
    return bad


def check_ids(plan: dict, steps: list[Step], export: dict) -> tuple[list[str], list[str]]:
    """(problems, notes) for every object id the phase's steps carry, bodies included, against the model as it is now."""
    ids, bad, notes = object_ids.ModelIds(export), [], []
    files = plan.get("files") or {}
    for s in steps:
        argv = _argv(s.raw)
        oid = _flag(argv, "--object-id")
        if oid and not ids.has(oid):
            bad.append(f"step {s.n}: this model has no object with the id {oid[:8]}...")
        for spec in _specs(argv, files):
            p, _, n = object_ids.check_body(spec, ids)
            bad += [f"step {s.n}: {x}" for x in p]
            notes += [f"step {s.n}: {x}" for x in n]
            for it in spec.get("items") or spec.get("metrics") or [] if isinstance(spec, dict) else []:
                if it.get("object_id") and not ids.has(it["object_id"]):
                    bad.append(f"step {s.n}: this model has no object with the id {str(it['object_id'])[:8]}... "
                               f"('{it.get('current_name') or it.get('name')}')")
    return bad, notes


# ── running commands, logs, questions ───────────────────────────────────────────────────────

def execute(argv: list[str], root: str, show: Callable[[str], None]) -> tuple[int, str]:
    """Run one of the plan's commands with this Python, from the clone's root. `show` gets each line as it comes."""
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
    env.pop("MOSAIC_PLAIN_OUTPUT", None)      # that is for PowerShell, which can't decode UTF-8
    p = subprocess.Popen([sys.executable, *argv[1:]], cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
    lines = []
    with p:
        for line in p.stdout or ():
            lines.append(line.rstrip("\r\n"))
            show(lines[-1])
    return p.returncode, "\n".join(lines)


_SIGN_IN = re.compile(r"^\s*\[auth\]|\bAllow\b|\bbrowser\b")


def waits_for_user(line: str) -> bool:
    """A sign-in line: it can wait for a click in the browser, so it goes on the screen even from a quiet command."""
    return bool(_SIGN_IN.search(line))


def clock() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def private_names(environ: Any = None) -> list[str]:
    """What a shared log must not hold: the user, the account, the computer, the home folder and the server."""
    env = os.environ if environ is None else environ
    user, domain = env.get("USERNAME") or env.get("USER") or "", env.get("USERDOMAIN") or ""
    host = re.sub(r"^\w+://", "", env.get("MSTR_BASE") or "").split("/")[0]
    raw = [os.path.expanduser("~"), env.get("USERPROFILE"), f"{domain}\\{user}" if domain and user else "",
           env.get("COMPUTERNAME"), socket.gethostname(), host, env.get("MSTR_USER"), user]
    return sorted({n for n in raw if n and len(n) > 2 and n != "~"}, key=len, reverse=True)


def masked(text: str, names: Iterable[str]) -> str:
    for n in names:
        for form in dict.fromkeys((n, n.replace("\\", "/"), n.replace("\\", "\\\\"))):
            text = re.sub(r"(?<![A-Za-z0-9])" + re.escape(form) + r"(?![A-Za-z0-9])", "<removed>", text, flags=re.I)
    return re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "<removed>", text)


class Log:
    """phase_N.log holds everything; phase_N_share.log is a copy without the names in private_names(). `screen` prints."""

    def __init__(self, bundle: str, phase: int, screen: Callable[[str], None], word: str = "phase"):
        self.path = os.path.join(bundle, f"{word}_{phase}.log")
        self.share = os.path.join(bundle, f"{word}_{phase}_share.log")
        self.screen = screen
        if os.path.exists(self.path):
            with open(self.path, "rb") as f:
                head = f.read(2)
            if head in (b"\xff\xfe", b"\xfe\xff"):     # a PowerShell script's transcript (UTF-16): keep it apart
                os.replace(self.path, os.path.join(bundle, f"{word}_{phase}.powershell.log"))
        self._f = open(self.path, "a", encoding="utf-8")        # noqa: SIM115 (closed in close())

    def line(self, text: str = "") -> None:
        """To the log only."""
        self._f.write(text + "\n")
        self._f.flush()

    def event(self, text: str) -> None:
        """To the log only, with the time."""
        self.line(f"[{clock()}] {text}")

    def say(self, text: str = "") -> None:
        """To the screen, and to the log with the time."""
        self.screen(text)
        self.line(f"[{clock()}] {text}" if text else "")

    def close(self) -> None:
        self._f.close()
        with open(self.path, encoding="utf-8") as f:
            text = f.read()
        with open(self.share, "w", encoding="utf-8") as f:
            f.write("Copy for sharing: without the names of the user, the computer and the server.\n" + masked(text, private_names()))


@dataclasses.dataclass
class Question:
    """What the runner needs answered. `kind` is one of begin, group, step, failed, manual, command, studio; `choices` maps
    each accepted answer to what it does."""
    kind: str
    text: str
    choices: dict[str, str]
    steps: list[Step] = dataclasses.field(default_factory=list)
    details: dict[str, str] = dataclasses.field(default_factory=dict)   # step number -> its full dry run


Ask = Callable[[Question], str]
Execute = Callable[[list[str], str, Callable[[str], None]], tuple[int, str]]


def still_used_by(output: str) -> set[str]:
    """The metrics that a deletion's dry run names as using the one to delete."""
    start = output.find("{")
    try:
        doc = json.JSONDecoder().raw_decode(output[start:])[0] if start >= 0 else {}
    except ValueError:
        return set()
    return {_name(d.get("name")) for d in doc.get("dependents") or [] if isinstance(d, dict)}


def told(output: str) -> list[str]:
    """The lines of a command's output the user should see: warnings, notes and refusals."""
    out = []
    start = output.find("{")
    if start >= 0:
        try:
            doc = json.JSONDecoder().raw_decode(output[start:])[0]
            for key in ("warnings", "problems", "notes"):
                v = doc.get(key)
                out += [str(x) for x in (v if isinstance(v, list) else [v] if isinstance(v, str) else [])]
        except ValueError:
            pass
    out += [x.strip() for x in output.splitlines()
            if re.match(r"\s*(!|\[note\]|(WARNING|NOTE|STOP|FATAL|ERROR|Traceback)\b)", x)]
    return list(dict.fromkeys(out))


# ── one phase ───────────────────────────────────────────────────────────────────────────────

class PhaseRun:
    def __init__(self, plan: dict, number: int, *, root: str, ask: Ask, log: Log, run: Execute = execute):
        self.plan, self.root, self.ask_user, self.log, self.run = plan, root, ask, log, run
        self.ph, self.files = phase_of(plan, number), plan.get("files") or {}
        self.steps = [read_step(i, st, self.files) for i, st in enumerate(self.ph.get("steps") or [], 1)
                      if st.get("apply") or st.get("manual")]
        self.results_path = os.path.join(bundle_of(plan, root), f"phase_{number}_results.json")
        old = _read(self.results_path) or {}
        self.results: dict[str, Any] = old if old.get("plan_id") == plan.get("plan_id") else {
            "plan_id": plan.get("plan_id"), "phase": number, "model_id": plan.get("model_id"), "steps": {}, "exports": []}
        self.results["engine_commit"] = engine_version.engine_commit()
        self.outputs: dict[int, str] = {}       # step -> its last dry run
        self.warnings: list[str] = []

    # results: written at every change, so an interrupted run says where it was
    def status(self, s: Step) -> str:
        return str((self.results["steps"].get(str(s.n)) or {}).get("status") or "")

    def record(self, s: Step, status: str, why: str = "") -> None:
        self.results["steps"][str(s.n)] = {"finding": s.raw.get("finding"), "kind": s.kind, "what": describe(s), "status": status,
                                           "at": clock(), **({"why": why} if why else {})}
        if status in DONE or status == "started":      # the model changed: comparisons from here on have to look again
            self.results["compared"] = [n for n in self.results.get("compared") or [] if n < s.n]
            for e in self.results["steps"].values():
                if e.get("untouched"):
                    e["behind"] = True      # what was saved before that step is behind the model now
        self.log.event(f"step {s.n}: {status}{': ' + why if why else ''}")
        self.save()

    def save(self) -> None:
        decisions.save(os.path.dirname(self.results_path), os.path.basename(self.results_path), self.results)

    def ask(self, q: Question) -> str:
        self.log.event(f"Question ({q.kind}): {q.text}")
        answer = self.ask_user(q)
        if answer not in q.choices:
            raise ValueError(f"answer {answer!r} is not one of {', '.join(q.choices)}")
        self.log.event(f"Answer: {answer} = {q.choices[answer]}")
        return answer

    def command(self, argv: list[str], loud: bool) -> tuple[int, str]:
        """Loud: on the screen as it runs. Quiet: only in the log."""
        self.log.event("Run: " + " ".join(argv[1:]))

        def show(line: str) -> None:
            if loud or waits_for_user(line):
                self.log.screen("   " + line)
            self.log.line("   " + line)
        code, out = self.run(argv, self.root, show)
        self.log.event(f"Exit {code}")
        self.warnings += [x for x in told(out) if x.startswith("WARNING")]
        return code, out

    # ── the parts of a phase

    def start(self) -> None:
        self.log.say(f"Phase {self.ph['phase']}: {self.ph.get('name', '')}   plan {self.plan.get('plan_id')}, engine "
                     f"{engine_version.described(self.results['engine_commit'])}")
        done = [s for s in self.steps if self.status(s) in DONE]
        if done:
            self.log.say(f"Going on from an earlier run: {len(done)} of {len(self.steps)} steps are done and won't run again.")
        broken = [s for s in self.steps if self.status(s) == "started"]
        for s in broken:
            self.log.say(f"! The earlier run was cut off while this step was being applied: {s.label}. Its dry run will show "
                         f"whether it reached the model.")
        for b in self.ph.get("before") or []:
            self.log.say(f"Before: {b}")

    def begin(self, model_name: str) -> None:
        name = f"'{model_name}'" if model_name else "the model"
        if self.ask(Question("begin", f"This changes {name} (id {self.plan.get('model_id')}). Have you done the steps above?",
                             {"y": "go on", "n": "stop"})) == "n":
            raise Stop(EXIT_STOPPED, "Stopped by you. Nothing was changed.")

    def notes(self) -> None:
        for st in self.ph.get("steps") or []:
            if not (st.get("apply") or st.get("manual")) and st.get("note"):
                word = "Check later" if st.get("kind") == "verify" else "Note"
                self.log.say(f"{word} - {st.get('finding')}: {st['note']}")

    def exports(self, commands: list[dict], s: Step | None = None) -> None:
        """The exports and comparisons around a step. They only read, so nobody is asked; a comparison that fails stops."""
        for g in commands:
            argv = list(g.get("argv") or [])
            what = "Saving the model as it is" if argv[2] == "export-model" else "Comparing the model with the one before"
            self.log.say(f"{what} (read only) ...")
            code, out = self.command(argv, loud=False)
            # a table step that was skipped: that nothing changed is no news
            found = [x for x in told(out) if not (assess_model.TABLE_UNTOUCHED in x and any(
                self.status(e) == "skipped" and e.kind == "add_lookup_table" for e in self.steps))]
            for x in found:
                self.log.say("   " + x)
            where = f" around step {s.n}" if s else ""
            if code and any(x.lstrip().startswith("STOP") for x in found):      # said in full above
                raise Stop(EXIT_FAILED, f"Stopped{where}: the comparison found something to put right (STOP, above). "
                                        f"Nothing after it was run.")
            if code:
                self.log.say("\n".join("   " + x for x in out.splitlines()[-15:]))
                raise Stop(EXIT_FAILED, f"Stopped: {what[0].lower() + what[1:]} failed"
                           + (f" around step {s.n}." if s else ".") + " Look at it before going on.")

    def dry_run(self, s: Step) -> bool:
        argv = _argv(s.raw, "dry_run")
        if not argv:
            return True
        code, self.outputs[s.n] = self.command(argv, loud=False)
        return code == 0

    def show_step(self, s: Step) -> None:
        self.log.say(f"  {s.label}")
        for x in spec_lines(s, self.files):
            self.log.say(f"       {x}")
        for x in told(self.outputs.get(s.n, "")):
            self.log.say(f"     ! {x.lstrip('! ')}")

    def skip(self, s: Step, why: str) -> None:
        self.record(s, "skipped", why)

    def held_back(self, s: Step) -> bool:
        """Skips the step when one it builds on isn't in the model."""
        missing = [e for e in needs(s, [x for x in self.steps if x.n < s.n]) if self.status(e) not in DONE]
        if missing and not s.raw.get("manual"):
            names = ", ".join(str(e.n) for e in missing)
            self.log.say(f"  Skipping step {s.n}: it builds on step {names}, which wasn't applied. {describe(s)}")
            self.skip(s, f"builds on step {names}, which wasn't applied")
            return True
        return False

    def apply(self, s: Step) -> None:
        self.record(s, "started")
        self.log.say(f"Applying {s.label}")
        code, out = self.command(_argv(s.raw), loud=s.alone)
        if code:
            self.record(s, "failed", f"exit {code}")
            if not s.alone:
                self.log.say("\n".join("   " + x for x in out.splitlines()[-15:]))
            raise Stop(EXIT_FAILED, f"Step {s.n} failed (exit {code}), so the phase stops here. The rest was not run. Once the "
                                    f"cause is fixed, run the same command again: it goes on from this step.")
        self.record(s, "applied")

    def failed_dry_run(self, s: Step) -> None:
        self.log.say(f"The dry run of this step failed: {s.label}")
        for x in self.outputs.get(s.n, "").splitlines()[-12:]:
            self.log.say("   " + x)
        a = self.ask(Question("failed", f"Step {s.n} can't be applied as it is.",
                              {"s": "skip it, and the steps that build on it", "d": "it is already in the model, done another way",
                               "n": "stop"}, [s], {str(s.n): self.outputs.get(s.n, "")}))
        if a == "n":
            raise Stop(EXIT_STOPPED, "Stopped by you.")
        if a == "d":
            self.record(s, "by_hand", "said to be in the model already")
        else:
            self.skip(s, "its dry run failed")

    def group(self, group: list[Step]) -> None:
        group = [s for s in group if self.status(s) not in DONE and not self.held_back(s)]
        if not group:
            return
        self.log.say()
        self.log.say(f"Dry run of {len(group)} step{'s' if len(group) != 1 else ''} ...")
        bad = []
        for i, s in enumerate(group, 1):
            if not self.dry_run(s):
                bad.append(s)
            if i % 10 == 0 and i < len(group):
                self.log.say(f"  {i} of {len(group)} ...")
        good = [s for s in group if s not in bad]
        if good:
            for s in good:
                self.show_step(s)
            if bad:
                self.log.say(f"  ({len(bad)} more failed their dry run and are tried again after these: "
                             f"{', '.join(str(s.n) for s in bad)})")
            self.approve(good)
        for s in bad:       # once more, now that the rest of the group is in the model
            if self.held_back(s):
                continue
            if good and self.dry_run(s):
                self.show_step(s)
                self.approve([s])
            else:
                self.failed_dry_run(s)

    def approve(self, group: list[Step]) -> None:
        many = len(group) > 1
        choices = {"y": f"apply {'all ' + str(len(group)) if many else 'it'}", **({"o": "ask for each one"} if many else {}),
                   "s": f"skip {'all of them' if many else 'it'}", "n": "stop"}
        text = f"Apply these {len(group)} steps?" if many else f"Apply step {group[0].n}?"
        a = self.ask(Question("group" if many else "step", text, choices, group,
                              {str(s.n): self.outputs.get(s.n, "") for s in group}))
        if a == "o":
            for s in group:
                self.approve([s])
            return
        if a == "n":
            raise Stop(EXIT_STOPPED, "Stopped by you.")
        for s in group:
            if a == "s":
                self.skip(s, "skipped by you")
            else:
                self.apply(s)

    def own_exports(self, s: Step) -> list[dict]:
        """The exports taken before this step that only its own comparison reads. The phase's (before_phase<N>.json) stands
        among them when the step is the first to change the structure, and must stay as the model was at first: the phase's
        last comparisons read it, and find with it what any of the steps lost."""
        def read_by(commands: Iterable[dict]) -> set[str]:
            return {_flag(list(c.get("argv") or []), "--before") for c in commands}
        steps = self.ph.get("steps") or []
        others = read_by([*(g for st in steps if st is not s.raw for g in st.get("guard_after") or []),
                          *(a["command"] for a in self.ph.get("after") or [] if a.get("command"))])
        mine = read_by(s.raw.get("guard_after") or []) - others
        return [g for g in s.raw.get("guard_before") or [] if _flag(list(g.get("argv") or []), "--out") in mine
                and not re.search(r"before_phase\d+\.json$", _flag(list(g.get("argv") or []), "--out"))]

    def save_for_skipped(self) -> None:
        """Before this run ends: a skipped step's own comparison needs the model as the other steps left it, when they are done and
        before anyone does the step in Studio. Only its own export is taken again, never the phase's."""
        for s in self.steps:
            entry = self.results["steps"].get(str(s.n)) or {}
            mine = self.own_exports(s) if entry.get("status") == "skipped" and entry.get("behind") else []
            if not mine:
                continue
            self.log.say(f"Step {s.n} was skipped and the model has changed since. For when you do it later:")
            self.exports(mine, s)
            entry.pop("behind")
            self.save()

    def ask_again(self, s: Step) -> None:
        """A step skipped in an earlier run and asked for now: whatever is answered, it is compared again."""
        entry = self.results["steps"].get(str(s.n)) or {}
        if entry.get("status") != "skipped":
            return
        if entry.pop("behind", None):      # the earlier run was cut off before it could do this
            self.log.say(f"The model has changed since step {s.n} was skipped, so it is saved again. If you did the step in Studio "
                         f"already, only the comparison at the end of the phase covers it.")
            self.exports(self.own_exports(s), s)
        entry.pop("untouched", None)
        self.results["compared"] = [n for n in self.results.get("compared") or [] if n != s.n]
        self.save()

    def alone(self, s: Step) -> None:
        guards = self.results["exports"]
        if s.raw.get("guard_before") and s.n not in guards:   # a rerun compares with the model as it was at first
            self.exports(s.raw["guard_before"], s)
            guards.append(s.n)
            self.save()
        elif s.raw.get("guard_before"):
            self.ask_again(s)
        if self.status(s) not in DONE and not self.held_back(s):
            self.log.say()
            for r in s.raw.get("risks") or []:
                self.log.say(f"Risk: {r}")
            if s.raw.get("manual"):
                self.by_hand(s)
            elif not self.dry_run(s):
                self.failed_dry_run(s)
            else:
                self.show_step(s)
                if s.kind == "patch_model_object":
                    self.log.say("     ! This dry run only saved the object as it is now. The change itself is checked by the "
                                 "server when you apply it.")
                else:      # asked on its own: its dry run in full, up to a screenful
                    lines = self.outputs.get(s.n, "").splitlines()
                    for x in lines[:40] + ([f"... {len(lines) - 40} more lines in the log"] if len(lines) > 40 else []):
                        self.log.screen("     " + x)
                self.approve([s])
        # one that passed is not made again on a rerun: later steps have changed the model since, as planned
        if s.raw.get("guard_after") and s.n not in (self.results.get("compared") or []):
            self.exports(s.raw["guard_after"], s)
            self.results.setdefault("compared", []).append(s.n)
            if self.status(s) == "skipped":       # nothing of it is in the model: compared, not only answered
                self.results["steps"][str(s.n)]["untouched"] = True
            self.save()

    def by_hand(self, s: Step) -> None:
        text = s.raw["manual"]
        if isinstance(text, (list, tuple)):
            text = " ".join(f"{i}. {str(x).strip()}" for i, x in enumerate(text, 1) if str(x).strip())
        self.log.say(f"To do by hand - {s.label}")
        for x in str(text).splitlines():
            self.log.say(f"   {x}" if x.strip() else "")
        for e in self.steps:
            if e.n < s.n and self.status(e) == "skipped" and any(w in _name(text) for w in e.writes):
                self.log.say(f"   ! It names something step {e.n} would have made, which was skipped.")
        a = self.ask(Question("manual", f"Is step {s.n} done?", {"y": "done", "s": "not done: go on without it", "n": "stop"}, [s]))
        if a == "n":
            raise Stop(EXIT_STOPPED, "Stopped by you.")
        if a == "y":
            self.record(s, "applied", "by hand")
        else:
            self.skip(s, "not done by hand")

    def after(self) -> None:
        for a in self.ph.get("after") or []:
            argv = list((a.get("command") or {}).get("argv") or [])
            if argv and argv[2] in READ_ONLY:
                self.exports([a["command"]])
                continue
            self.log.say()
            self.log.say(f"After: {a.get('what', '')}")
            if argv:
                answer = self.ask(Question("command", f"Run {argv[2]} now?", {"y": "run it", "s": "skip it", "n": "stop"}))
                if answer == "n":
                    raise Stop(EXIT_STOPPED, "Stopped by you, before the end of the phase.")
                if answer == "s":
                    self.results.setdefault("after", {})[argv[2]] = "skipped"
                    self.save()
                    continue
                code, out = self.command(argv, loud=True)
                self.results.setdefault("after", {})[argv[2]] = "done" if code == 0 else "failed"
                self.save()
                if code:
                    raise Stop(EXIT_FAILED, f"{argv[2]} failed (exit {code}). The changes above are in the model. Run the same "
                                            f"command again once it is fixed.")
                if "NOT CONFIRMED" in out:
                    self.warnings.append("The publish was not confirmed: check the new data in the connector before relying on it.")
            elif a.get("confirm"):
                if self.ask(Question("studio", str(a["confirm"]), {"y": "yes, done", "n": "stop"})) == "n":
                    raise Stop(EXIT_STOPPED, "Stopped by you, before the end of the phase.")
        self.results["finished"] = clock()
        self.save()

    def summary(self) -> list[str]:
        out = []
        for word, title in (("applied", "Applied"), ("by_hand", "Already in the model"), ("skipped", "Skipped"), ("failed", "Failed"),
                            ("started", "Cut off while being applied")):
            hits = [s for s in self.steps if self.status(s) == word]
            if hits and word in ("applied", "by_hand"):
                out.append(f"{title}: {len(hits)} step{'s' if len(hits) != 1 else ''} ({', '.join(str(s.n) for s in hits)})")
            elif hits:
                out.append(f"{title}:")
                out += [f"  {s.label} ({self.results['steps'][str(s.n)].get('why', '')})" for s in hits]
        left = [s for s in self.steps if not self.status(s)]
        if left:
            out.append(f"Not reached: {', '.join(str(s.n) for s in left)}")
        out += [f"! {w}" for w in dict.fromkeys(self.warnings)]
        return out

    def run_all(self, model_name: str = "") -> None:
        self.start()
        self.notes()
        if not self.steps:
            self.log.say(f"Phase {self.ph['phase']} changes nothing in the model.")
            return
        self.begin(model_name)
        try:
            for g in group_steps(self.steps):
                if g[0].alone:
                    self.alone(g[0])
                else:
                    self.group(g)
        except Stop:
            try:
                self.save_for_skipped()
            except Stop as e:       # what stopped the phase is what the user has to read; a rerun saves it then
                self.log.event(f"Not saved for a skipped step: {e.text}")
            raise
        self.save_for_skipped()
        if any(self.status(s) in DONE for s in self.steps):
            self.after()
        else:
            self.log.say("Nothing was applied, so there is nothing to publish or certify.")

    def deleted_first(self, s: Step) -> list[Step]:
        """The earlier steps that delete everything still using what this one deletes: then its failed dry run is no news."""
        users = still_used_by(self.outputs.get(s.n, "")) if s.kind == "delete_derived_metric" else set()
        before = [e for e in self.steps if e.n < s.n and e.kind == s.kind and self.status(e) not in DONE and e.writes & users]
        return before if users and users <= {w for e in before for w in e.writes} else []

    def preview(self) -> int:
        """Every dry run that can work before anything is applied. Changes nothing. Returns how many failed."""
        failed = 0
        self.start()
        self.notes()
        for i, g in enumerate(group_steps(self.steps), 1):
            self.log.say()
            self.log.say(f"Prompt {i}: {len(g)} step{'s' if len(g) != 1 else ''}")
            for s in g:
                waits = [e for e in needs(s, [x for x in self.steps if x.n < s.n]) if self.status(e) not in DONE]
                if self.status(s) in DONE:
                    self.log.say(f"  {s.label} (done)")
                elif s.raw.get("manual"):
                    self.log.say(f"  {s.label}")
                elif waits:
                    self.log.say(f"  {s.label}\n       can be dry-run only after step {', '.join(str(e.n) for e in waits)}")
                elif self.dry_run(s):
                    self.show_step(s)
                    if s.kind == "patch_model_object":
                        self.log.say("     ! Only reads the object: the change itself is checked when it is applied.")
                elif first := self.deleted_first(s):
                    self.log.say(f"  {s.label}\n       can be dry-run only after step {', '.join(str(e.n) for e in first)}: it is used there")
                else:
                    failed += 1
                    self.log.say(f"  FAILED: {s.label}")
                    for x in self.outputs[s.n].splitlines()[-8:]:
                        self.log.say("       " + x)
        return failed
