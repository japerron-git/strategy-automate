"""Every script runs `--help` cleanly on this interpreter: catches syntax and import errors, and
features newer than the oldest supported Python (3.9), in files no other test imports."""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _hermetic  # noqa: E402,F401  (scrub MSTR_*/proxy env, private secret store)

import os
import pathlib
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = sorted(p for p in (ROOT / "skills").glob("*/scripts/*.py") if "__main__" in p.read_text(encoding="utf-8"))


class ScriptHelpTests(unittest.TestCase):
    def test_every_script_prints_help(self):
        self.assertGreater(len(SCRIPTS), 10)
        failures = []
        # captured output on Windows has the old code page (seen 2026-12-28: an arrow in a help text ended the command)
        env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
        for script in SCRIPTS:
            r = subprocess.run([sys.executable, str(script), "--help"], capture_output=True, text=True, encoding="cp1252",
                               timeout=60, cwd=ROOT, env=env, stdin=subprocess.DEVNULL)
            if r.returncode != 0 or "usage" not in r.stdout.lower():
                failures.append(f"{script.relative_to(ROOT)}: exit {r.returncode}: {(r.stderr or r.stdout)[-300:]}")
        self.assertEqual(failures, [])

    def test_no_character_can_end_a_command(self):
        code = ("import sys; sys.path.insert(0, 'skills/strategy-platform/scripts'); import plain_output; plain_output.safe(); "
                "print('a \u2192 b \u2713 \u6771 caf\u00e9'); print('done \u2713', file=sys.stderr)")
        for encoding, expected in (("cp1252", "a -> b OK \\u6771 caf\u00e9"), ("ascii", "a -> b OK \\u6771 caf\\xe9"),
                                   ("utf-8", "a \u2192 b \u2713 \u6771 caf\u00e9")):
            with self.subTest(encoding=encoding):
                r = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60, cwd=ROOT,
                                   env={**os.environ, "PYTHONIOENCODING": encoding, "PYTHONUTF8": "0"})
                self.assertEqual((r.returncode, r.stdout.decode(encoding).strip()), (0, expected))
                self.assertEqual(r.stderr.decode(encoding).strip(), "done \u2713" if encoding == "utf-8" else "done OK")


if __name__ == "__main__":
    unittest.main()
