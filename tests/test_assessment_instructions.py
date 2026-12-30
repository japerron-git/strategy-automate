"""The assessment skill's texts name commands, options and files. Each one must exist, and none may need the
mosaic-model-review plugin: the skill has to work in any tool, from a clone alone."""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _hermetic  # noqa: E402,F401  (scrub MSTR_*/proxy env, private secret store)

import functools
import pathlib
import re
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "strategy-model-assessment"
TEXTS = [SKILL / "SKILL.md", *sorted((SKILL / "references").glob("*.md"))]
WRITTEN = {"ontology_notes.md"}          # files a job writes, not files of the skill
SCRIPTS = ("connect.py", "assess_model.py", "workbook.py", "decisions.py", "apply_plan.py", "batch_check.py", "health.py", "regression.py",
           "prune.py", "dependents.py")
OPTIONS_ONLY = ("connect.py", "health.py", "regression.py", "prune.py", "dependents.py")
CALL = re.compile(r"(?:python3? )?(?:\$S/|skills/strategy-model-assessment/scripts/)?\b(" + "|".join(map(re.escape, SCRIPTS))
                  + r")\s+([^`]*?)(?=`|\n```|\n\n|\n\s*python3 |#)")


@functools.lru_cache(maxsize=None)
def help_of(script, *command):
    out = subprocess.run([sys.executable, str(SKILL / "scripts" / script), *command, "--help"],
                         capture_output=True, text=True, encoding="utf-8", cwd=ROOT)
    return out.stdout if out.returncode == 0 else ""


def calls():
    for path in TEXTS:
        for m in CALL.finditer(path.read_text(encoding="utf-8")):
            words = m.group(2).replace("\\\n", " ").split()
            while words and words[0].startswith("--"):          # options before the command (--replies <folder>)
                words = words[2:]
            if m.group(1) in OPTIONS_ONLY:                         # it has options only
                if "--project" in m.group(2):
                    yield path.name, m.group(1), "", re.findall(r"(?<![\w-])--[a-z][a-z-]*", m.group(2))
            elif words and re.fullmatch(r"[a-z][a-z-]*", words[0]):
                yield path.name, m.group(1), words[0], re.findall(r"(?<![\w-])--[a-z][a-z-]*", " ".join(words[1:]))


class InstructionTests(unittest.TestCase):
    def test_every_command_and_option_exists(self):
        seen, problems = 0, []
        for text, script, command, options in calls():
            seen += 1
            known = help_of(script, *([command] if command else []))
            if not known:
                problems.append(f"{text}: {script} has no command '{command}'")
                continue
            problems += [f"{text}: {script} {command} has no {o}" for o in options if not re.search(re.escape(o) + r"\b(?!-)", known)]
        self.assertGreater(seen, 40)
        self.assertEqual(sorted(set(problems)), [])

    def test_every_file_named_exists(self):
        problems = []
        for path in TEXTS:
            text = path.read_text(encoding="utf-8")
            for ref in re.findall(r"`((?:references/|\.\./|memory/|skills/)?[\w./-]+\.md)`", text):
                places = [ROOT / ref, SKILL / ref, SKILL / "references" / ref, ROOT / "memory" / ref]
                if ref not in WRITTEN and not any(p.is_file() for p in places):
                    problems.append(f"{path.name}: {ref}")
        self.assertEqual(problems, [])

    def test_every_reference_is_reached_from_the_skill(self):
        text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        self.assertEqual([p.name for p in TEXTS[1:] if p.name not in text], [])

    def test_connecting_comes_first_and_a_hand_check_is_no_assessment(self):
        # seen 2026-12-28: a new session looked for a settings folder, found none, took that for "no sign-in" and put
        # nineteen queries of its own in place of the commands
        text = " ".join((SKILL / "SKILL.md").read_text(encoding="utf-8").split())
        setup = text[text.index("## Set up"):text.index("## Rules")]
        self.assertLess(setup.index("$S/connect.py"), setup.index("replay mode"))
        self.assertIn("Never conclude from a missing file, setting or variable that there is no sign-in", setup)
        self.assertIn("Never put queries of your own in place of the job's commands", text)
        replay = (SKILL / "references" / "replay-mode.md").read_text(encoding="utf-8")
        self.assertLess(replay.index("connect.py"), replay.index("--replies"))

    def test_nothing_needs_the_plugin(self):
        command = re.compile(r"(?<![\w./])/(?:assess-model|review-decisions|verify-changes|blind-test)\b|CLAUDE_PLUGIN_ROOT|"
                             r"powershell_plan|apply_phase_")
        files = [*TEXTS, *(SKILL / "scripts").glob("*.py"), ROOT / "memory" / "reference_model_assessment.md", ROOT / "README.md"]
        self.assertEqual([f"{p.name}: {m.group(0)}" for p in files for m in command.finditer(p.read_text(encoding="utf-8"))], [])

    def test_the_analyst_request_gives_nothing_away(self):
        request = (SKILL / "references" / "blind-analyst.md").read_text(encoding="utf-8").split("\n---\n", 1)[1]
        self.assertNotRegex(request.casefold(), r"blind|assessment|findings|graded|expected value|\.md\b|skills/")


if __name__ == "__main__":
    unittest.main()
