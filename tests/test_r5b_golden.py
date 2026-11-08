"""Round 5: golden files for every output format a script may parse.

A change to the receipt's fields, the Markdown receipt, the hook's JSON or
`doctor --json` must be a deliberate edit of the file in tests/golden/, not
an accident. To refresh after a deliberate change, run the commands in
this file by hand and review the diff.
"""

import _isolate  # noqa: F401

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

from shortleash import hook

HERE = os.path.dirname(os.path.abspath(__file__))
GOLD = os.path.join(HERE, "golden")

AGENT = (
    "import json\n"
    "print(json.dumps({'type':'assistant','message':{'id':'m1','model':"
    "'claude-sonnet-4-5','usage':{'input_tokens':1000,'output_tokens':500},"
    "'content':[{'type':'text','text':'hi'}]}}))\n"
    "print(json.dumps({'type':'result','is_error':False,'total_cost_usd':0.01,"
    "'usage':{'input_tokens':1000,'output_tokens':500}}))\n")


def _shape(v):
    if isinstance(v, dict):
        return {k: _shape(x) for k, x in v.items()}
    if isinstance(v, list):
        return ["list"]
    return "null" if v is None else type(v).__name__


class TestReceiptGolden(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = cls.tmp.name
        cls.json_path = os.path.join(d, "r.json")
        cls.md_path = os.path.join(d, "r.md")
        env = dict(os.environ, SHORTLEASH_HOME=os.path.join(d, "state"))
        p = subprocess.run(
            [sys.executable, "-m", "shortleash", "run", "--budget", "5",
             "--max-repeats", "3", "--receipt", cls.json_path,
             "--receipt-md", cls.md_path, "--quiet", "--",
             sys.executable, "-c", AGENT],
            capture_output=True, text=True, env=env, timeout=60)
        assert p.returncode == 0, p.stderr

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_receipt_json_shape(self):
        with open(self.json_path) as f:
            got = _shape(json.load(f))
        with open(os.path.join(GOLD, "receipt_shape.json")) as f:
            want = json.load(f)
        self.assertEqual(got, want)
        self.assertEqual(list(got), list(want), "field order changed")

    def test_receipt_markdown(self):
        with open(self.md_path) as f:
            got = re.sub(r"\| duration \| [0-9.]+s", "| duration | <DURATION>",
                         f.read())
        with open(os.path.join(GOLD, "receipt.md")) as f:
            want = f.read().replace("0.17s", "<DURATION>").replace(
                "| duration | <DURATION>", "| duration | <DURATION>")
        self.assertEqual(got.replace("<DURATION>", "X"),
                         want.replace("<DURATION>", "X"))


class TestHookGolden(unittest.TestCase):
    def test_deny_with_stop_json(self):
        got = hook.render({"decision": "deny", "stop": True, "reason": "r"})
        self.assertEqual(got, {
            "hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "deny",
                                   "permissionDecisionReason": "r"},
            "continue": False, "stopReason": "r"})

    def test_ask_json_has_no_stop(self):
        got = hook.render({"decision": "ask", "stop": False, "reason": "r"})
        self.assertEqual(sorted(got), ["hookSpecificOutput"])
        self.assertEqual(got["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_install_block_is_what_claude_code_reads(self):
        got = hook.settings_block("cmd hook", fail_closed=True, prompts=True)
        self.assertEqual(got, {"hooks": {
            "PreToolUse": [{"matcher": "*", "hooks": [{
                "type": "command", "command": "cmd hook",
                "onFailure": "block", "timeout": 60}]}],
            "UserPromptSubmit": [{"hooks": [{
                "type": "command", "command": "cmd hook",
                "onFailure": "block", "timeout": 60}]}]}})


class TestDoctorGolden(unittest.TestCase):
    def test_doctor_json_shape(self):
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, SHORTLEASH_HOME=os.path.join(d, "s"))
            p = subprocess.run(
                [sys.executable, "-m", "shortleash", "doctor", "--json",
                 "--settings", os.path.join(d, "none.json")],
                capture_output=True, text=True, env=env, timeout=60)
            out = json.loads(p.stdout)
        self.assertEqual(sorted(out), ["checks", "ok"])
        self.assertEqual([r["check"] for r in out["checks"]],
                         ["state", "halt", "ledger", "pricing", "fleet",
                          "claude", "hook"])
        for r in out["checks"]:
            self.assertEqual(sorted(r), ["check", "level", "message"])
            self.assertIn(r["level"], ("ok", "warn", "fail"))


if __name__ == "__main__":
    unittest.main()
