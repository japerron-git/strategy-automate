"""Every skill has a pointer in .agents/skills/ (tools that look for skills there find them), and the pointer says what the
skill says: same name, same description, a path that exists."""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _hermetic  # noqa: E402,F401  (scrub MSTR_*/proxy env, private secret store)

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
POINTERS = ROOT / ".agents" / "skills"


def front(path):
    """{field: text} of one-line frontmatter fields. A ': ' inside a value would end it for a strict YAML reader."""
    head = path.read_text(encoding="utf-8").split("---\n")[1]
    return dict(re.findall(r"(?m)^(\w[\w-]*): (.*)$", head))


class PointerTests(unittest.TestCase):
    def test_every_skill_has_a_pointer_that_says_the_same(self):
        skills = {p.parent.name: front(p) for p in (ROOT / "skills").glob("*/SKILL.md")}
        pointers = {p.parent.name: front(p) for p in POINTERS.glob("*/SKILL.md")}
        self.assertEqual(sorted(skills), sorted(pointers))
        for name, fields in skills.items():
            with self.subTest(skill=name):
                self.assertEqual(pointers[name], {"name": name, "description": fields["description"]})
                text = (POINTERS / name / "SKILL.md").read_text(encoding="utf-8")
                self.assertIn(f"`skills/{name}/SKILL.md`", text)
                self.assertLess(len(text), 2000, "a pointer holds no instructions of its own")

    def test_descriptions_fit_and_parse(self):
        for path in POINTERS.glob("*/SKILL.md"):
            with self.subTest(skill=path.parent.name):
                description = front(path)["description"]
                self.assertLessEqual(len(description), 1024)       # the Agent Skills limit
                if not description.startswith(('"', "'")):
                    self.assertNotRegex(description, r": | #")     # breaks an unquoted YAML value


if __name__ == "__main__":
    unittest.main()
