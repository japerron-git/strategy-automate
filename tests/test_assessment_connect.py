"""connect.py (which sign-in works, and the model's id) and MSTR_PROJECT_NAME in build_mosaic.py, as real commands against the
stand-in tenant. The connector is a stand-in too: its own sign-in is covered in test_mcp_cli."""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _hermetic  # noqa: E402,F401  (scrub MSTR_*/proxy env, private secret store)

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skills", "strategy-model-assessment", "scripts"))
sys.path.insert(0, os.path.join(ROOT, "skills", "strategy-platform", "scripts"))

import connect
import strategy_mcp as sm
from fake_tenant import PROJECT_ID, FakeTenant

MODEL = {"id": "A" * 32, "name": "Store Sales", "type": 3, "subtype": 779}
LISTED = "Available Models (1):\n- Name: `Store Sales` | Type: Mosaic Model | Description: d"


class ConnectTests(unittest.TestCase):
    def setUp(self):
        self.tenant = FakeTenant()
        self.addCleanup(self.tenant.close)
        self.tenant.state.search_items = [MODEL, {**MODEL, "id": "B" * 32, "subtype": 776}, {**MODEL, "name": "Store Sales old"}]
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        env = {k: v for k, v in os.environ.items() if not k.startswith("MSTR_")}
        env.update({"MSTR_BASE": self.tenant.base, "MSTR_SECRET_STORE": "file", "MSTR_USER": "alice",
                    "MSTR_PASSWORD": "correct horse", "XDG_CONFIG_HOME": folder.name, "XDG_CACHE_HOME": folder.name})
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_it(self, reply=LISTED, error=False, project="Tutorial", model="store sales", **env):
        runner = mock.Mock()
        if isinstance(reply, Exception):
            runner.side_effect = reply
        else:
            runner.return_value.call.return_value = {"isError": error, "content": [{"type": "text", "text": reply}]}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(connect.assess_model, "McpRunner", runner), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = connect.main(["--project", project, "--model", model])
        self.assertNotIn("correct horse", out.getvalue() + err.getvalue())
        return code, json.loads(out.getvalue())

    def test_both_work(self):
        code, doc = self.run_it()
        self.assertEqual((code, doc["ok"], doc["rest"]["model_id"]), (0, True, "A" * 32))    # not the cube, not 'old'
        self.assertTrue(any("without --replies" in n for n in doc["next"]))
        self.assertTrue(any("--export" in n for n in doc["next"]))
        search = [c for c in self.tenant.calls if c.path.endswith("/api/searches/results")][-1]
        self.assertEqual({k.lower(): v for k, v in search.headers.items()}["x-mstr-projectid"], PROJECT_ID)

    def test_no_address_is_no_reason_for_replay_mode(self):
        code, doc = self.run_it(MSTR_BASE="")
        self.assertEqual(code, 1)
        self.assertIn("MSTR_BASE", doc["why"])
        self.assertIn("no reason for replay mode", doc["next"][0])
        self.assertEqual(self.tenant.calls, [])

    def test_a_failed_connector_sign_in_asks_the_user_first(self):
        code, doc = self.run_it(reply=sm.McpError("no answer from the browser within 100 s"))
        self.assertEqual((code, doc["connector"]["ok"], doc["rest"]["ok"]), (1, False, True))
        self.assertIn("strategy_mcp.py login", doc["next"][0])
        self.assertIn("after the user agrees", doc["next"][0])

    def test_a_cloud_session_isnt_asked_for_an_address_or_a_sign_in(self):
        code, doc = self.run_it(CLAUDE_CODE_REMOTE="true", MSTR_BASE="")
        self.assertEqual((code, self.tenant.calls), (1, []))
        self.assertIn("replay-mode.md", doc["next"][0])
        self.assertIn('--model "store sales" --export ignore/exports/store_sales.json', doc["next"][1])
        self.assertFalse(any("MSTR_BASE to it" in n or "login" in n for n in doc["next"]))

    def test_a_cloud_session_opens_no_browser_and_uses_what_needs_none(self):
        with mock.patch.object(sm.sa.webbrowser, "open", side_effect=AssertionError("a browser")), \
                mock.patch.object(sm.sa, "_run_loopback", side_effect=AssertionError("a wait")):
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_REMOTE": "true"}), self.assertRaises(sm.McpError) as stop:
                sm.login(None, {}, sm.sa.AuthConfig.from_env())
            refused = stop.exception
            code, doc = self.run_it(reply=refused, CLAUDE_CODE_REMOTE="true")          # a password is set: REST works
            self.assertEqual((code, doc["connector"]["ok"], doc["rest"]["model_id"]), (1, False, "A" * 32))
            self.assertIn("This is a cloud session", doc["next"][0])
            self.assertFalse(any("login" in n for n in doc["next"]))
            _, doc = self.run_it(reply=refused, CLAUDE_CODE_REMOTE="true", MSTR_USER="", MSTR_PASSWORD="")
            self.assertFalse(doc["rest"]["ok"])
            self.assertFalse(any("login`" in n for n in doc["next"]))
            self.assertEqual(sum("--export ignore/exports/" in n for n in doc["next"]), 1)

    def test_a_server_that_refuses_the_address_is_not_asked_again(self):
        _, doc = self.run_it(reply=sm.McpError(f"{sm.REFUSED} (http://127.0.0.1:8753/)"))
        self.assertIn("administrator", doc["next"][0])
        self.assertIn("hearing yes", doc["next"][0])
        self.assertFalse(any("strategy_mcp.py login" in n for n in doc["next"]))

    def test_a_model_the_connector_does_not_list(self):
        code, doc = self.run_it(reply=LISTED.replace("Store Sales", "Other"))
        self.assertEqual((code, doc["connector"]["model_listed"], doc["connector"]["models"]), (1, False, ["Other"]))
        self.assertIn("certified", doc["next"][0])

    def test_a_failed_rest_sign_in_still_lets_the_assessment_run(self):
        code, doc = self.run_it(MSTR_PASSWORD="wrong")
        self.assertEqual((code, doc["rest"]["ok"]), (0, False))
        self.assertTrue(any("strategy_auth.py" in n and "login" in n for n in doc["next"]))

    def test_a_project_name_that_does_not_exist_is_said(self):
        _, doc = self.run_it(MSTR_PROJECT_NAME="Nowhere")
        self.assertIn("no project called 'Nowhere'", doc["rest"]["why"])

    def test_two_models_of_one_name(self):
        self.tenant.state.search_items.append({**MODEL, "id": "C" * 32})
        _, doc = self.run_it()
        self.assertEqual((doc["rest"]["model_id"], doc["rest"]["candidates"]), (None, ["A" * 32, "C" * 32]))
        self.assertTrue(any("which id" in n for n in doc["next"]))


if __name__ == "__main__":
    unittest.main()
