"""Round 8 (expert panel on 0.3.0): regression tests, one class per finding.

R8-1 Terminal control and bidi characters in a tool / model name reached
     stderr, the Markdown receipt, the hook's reasons and `fleet list`.
R8-2 The hook blocked forever on a FIFO / read /dev/zero as the transcript, and
     treated a directory or unreadable transcript as "no spend".
R8-3 `run` held an endless output line in memory (300 MB line: 1.2 GB RSS).
R8-4 `hook install`: replaced a symlinked settings file by a regular file;
     took any command containing "shortleash" and " hook" for its own;
     wrote budgets with 6 digits (`:g`).
R8-5 The ledger was read in full for every file on every check (2.3 s for 1500
     sessions); runs and sessions without a daily cap were not recorded at all,
     so a run WITH a cap could not see them. `shortleash spend` shows it.
"""

import _isolate  # noqa: F401

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from shortleash import cli, guard, hook, ledger, loops, receipt, textsafe

EVIL = "Bash\x1b]0;PWNED\x07\x1b[2J\u202eevil\u2066\x9b31m"


def _bad_chars(text):
    return [c for c in text if c not in "\n\t" and (
        ord(c) < 32 or 0x7f <= ord(c) < 0xa0 or c in "\u202e\u2066\u200b")]


class TestTextSafe(unittest.TestCase):
    def test_escapes_control_and_bidi(self):
        out = textsafe.safe(EVIL)
        self.assertEqual(_bad_chars(out), [])
        self.assertIn("\\x1b", out)
        self.assertIn("\\u202e", out)
        self.assertIn("Bash", out)

    def test_newline_only_when_asked(self):
        self.assertEqual(textsafe.safe("a\nb"), "a\\x0ab")
        self.assertEqual(textsafe.safe("a\nb", keep_newlines=True), "a\nb")
        self.assertEqual(textsafe.safe("héllo ✓ 日本"), "héllo ✓ 日本")

    def test_lone_surrogate_and_line_separator(self):
        self.assertEqual(_bad_chars(textsafe.safe("a\ud800b\u2028c")), [])

    def test_loop_reason_has_no_control(self):
        fp = loops.fingerprint(EVIL, {"a": 1})
        for block in ([fp], [fp, loops.fingerprint("Read", {})]):
            self.assertEqual(_bad_chars(loops.describe(block, 3)), [])

    def test_markdown_cell_and_stderr(self):
        self.assertEqual(_bad_chars(receipt._md_cell(EVIL)), [])
        buf = io.StringIO()
        with mock.patch.object(sys, "stderr", buf):
            guard._say(f"x {EVIL}\nline2\n")
        self.assertEqual(_bad_chars(buf.getvalue()), [])
        self.assertIn("\nline2", buf.getvalue())

    def test_hook_render_and_log(self):
        out = hook.render({"decision": "deny", "stop": True,
                           "reason": "bad " + EVIL})
        self.assertEqual(_bad_chars(json.dumps(out, ensure_ascii=False)), [])


class TestVerifyJson(unittest.TestCase):
    def test_json_output_and_exit_code(self):
        from shortleash import chain
        path = os.path.join(tempfile.mkdtemp(), "c.jsonl")
        head = chain.append(path, {"a": 1})
        chain.append(path, {"a": 2})
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["verify", path, "--json"])
        data = json.loads(out.getvalue())
        self.assertEqual((rc, data["ok"], data["records"]), (0, True, 2))
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["verify", path, "--json", "--expect-head", head])
        self.assertEqual(rc, 1)
        self.assertFalse(json.loads(out.getvalue())["ok"])


class TestHookTranscriptKinds(unittest.TestCase):
    def _call(self, path, *flags):
        ev = {"tool_name": "Bash", "session_id": "s", "tool_input": {},
              "transcript_path": path}
        return subprocess.run([sys.executable, "-m", "shortleash", "hook",
                               "--budget", "1", *flags],
                              input=json.dumps(ev), capture_output=True,
                              text=True, timeout=20)

    def test_directory_is_an_error_not_zero_spend(self):
        d = tempfile.mkdtemp()
        self.assertEqual(self._call(d, "--fail-closed").returncode, 2)
        self.assertEqual(self._call(d).returncode, 1)

    @unittest.skipIf(os.name == "nt", "no FIFOs")
    def test_fifo_does_not_hang(self):
        fifo = os.path.join(tempfile.mkdtemp(), "t.jsonl")
        os.mkfifo(fifo)
        r = self._call(fifo, "--fail-closed")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not a regular file", r.stderr)

    @unittest.skipIf(not os.path.exists("/dev/zero"), "no /dev/zero")
    def test_device_does_not_hang(self):
        self.assertEqual(self._call("/dev/zero", "--fail-closed").returncode, 2)

    def test_missing_transcript_is_still_fine(self):
        r = self._call(os.path.join(tempfile.mkdtemp(), "nope.jsonl"),
                       "--fail-closed")
        self.assertEqual(r.returncode, 0)


class TestLongLine(unittest.TestCase):
    def test_endless_line_is_skipped_and_counted(self):
        agent = ("import sys,json\n"
                 "sys.stdout.write('x'*5000+'\\n')\n"
                 "sys.stdout.write('y'*2500)\n"          # no newline yet
                 "sys.stdout.write('z'*2500+'\\n')\n"
                 "print(json.dumps({'type':'result','total_cost_usd':0.5,"
                 "'usage':{'input_tokens':1,'output_tokens':1}}))\n")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(guard, "MAX_LINE_CHARS", 1000), \
                redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["run", "--budget", "1", "--",
                           sys.executable, "-c", agent])
        self.assertEqual(rc, 0, err.getvalue())
        self.assertIn("were not parsed", err.getvalue())
        self.assertIn("2 line(s)", err.getvalue())
        self.assertIn("$0.5000", err.getvalue())  # the line after it parsed


class TestHookInstall(unittest.TestCase):
    def test_symlinked_settings_stay_a_symlink(self):
        if os.name == "nt":
            self.skipTest("symlinks need privileges on Windows")
        d = tempfile.mkdtemp()
        real = os.path.join(d, "dotfiles.json")
        link = os.path.join(d, "settings.json")
        with open(real, "w") as f:
            json.dump({"theme": "dark"}, f)
        os.symlink(real, link)
        hook.write_settings(link, "shortleash hook --budget 1")
        self.assertTrue(os.path.islink(link))
        with open(real) as f:
            data = json.load(f)
        self.assertEqual(data["theme"], "dark")
        self.assertIn("PreToolUse", data["hooks"])

    def test_foreign_hook_with_similar_name_is_kept(self):
        foreign = {"matcher": "*", "hooks": [{
            "type": "command", "command": "/opt/shortleash-notes/notify hook"}]}
        out = hook.merge_settings({"hooks": {"PreToolUse": [foreign]}},
                                  "shortleash hook --budget 1")
        self.assertIn(foreign, out["hooks"]["PreToolUse"])
        self.assertEqual(len(out["hooks"]["PreToolUse"]), 2)

    def test_own_hook_is_replaced_in_each_spelling(self):
        for cmd in ("/usr/bin/shortleash hook --budget 5",
                    "python3 -m shortleash hook --budget 5",
                    "C:\\Py\\Scripts\\shortleash.exe hook --budget 5",
                    "'/my dir/shortleash' hook"):
            old = {"matcher": "*", "hooks": [{"type": "command",
                                              "command": cmd}]}
            out = hook.merge_settings({"hooks": {"PreToolUse": [old]}},
                                      "shortleash hook --budget 1")
            self.assertEqual(len(out["hooks"]["PreToolUse"]), 1, cmd)

    def test_large_budget_keeps_every_digit(self):
        self.assertEqual(hook._num(1234567.0), "1234567")
        self.assertEqual(hook._num(0.1234567891), "0.1234567891")
        self.assertEqual(float(hook._num(2.5)), 2.5)


class TestLedger(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.patch = mock.patch.dict(os.environ, {"SHORTLEASH_HOME": self.d})
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_quick_read_equals_full_read(self):
        import random
        rng = random.Random(7)
        now = time.time()
        start, end = ledger.day_bounds(now)
        path = os.path.join(self.d, "f.jsonl")
        for _ in range(120):
            n = rng.choice([1, 2, 5, 60, 300])
            c, t = 0.0, start + rng.choice([5.0, -7200.0])
            with open(path, "w") as f:
                for _ in range(n):
                    c += rng.random()
                    t += rng.random() * 5
                    f.write(json.dumps({"t": t, "c": c,
                                        "p": "p" * rng.choice([1, 150])},
                                       separators=(",", ":")) + "\n")
                if rng.random() < .2:
                    f.write('{"t": 1, "c"')

            def spend(lines):
                before = upto = 0.0
                for ln in lines:
                    if ln["t"] < start:
                        before = max(before, ln["c"])
                    if ln["t"] < end:
                        upto = max(upto, ln["c"])
                return upto - before
            q = ledger._quick_lines(path, start, end)
            if q:
                self.assertAlmostEqual(spend(q), spend(ledger._read_lines(path)))

    def test_summary_and_cli(self):
        ledger.record("a", 2.0, "proj-a")
        ledger.record("b", 1.0, "proj-b")
        ledger.record("a", 3.5, "proj-a")
        days = ledger.daily_summary(2)
        self.assertEqual(len(days), 2)
        self.assertAlmostEqual(days[0]["total_usd"], 4.5)
        self.assertEqual(days[0]["sessions"], 2)
        self.assertEqual(list(days[0]["projects"]), ["proj-a", "proj-b"])
        self.assertEqual(days[1]["total_usd"], 0)
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["spend", "--json", "--daily-budget", "10"])
        data = json.loads(out.getvalue())
        self.assertEqual(rc, 0)
        self.assertAlmostEqual(data["today_remaining_usd"], 5.5)
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["spend", "--days", "0"]), 2)
            self.assertEqual(cli.main(["spend", "--daily-budget", "nan"]), 2)

    @unittest.skipIf(not os.path.exists("/dev/zero") or os.name == "nt",
                     "needs /dev/zero symlinks")
    def test_special_and_hostile_files_are_ignored(self):
        d = ledger.ledger_dir()
        os.makedirs(d, exist_ok=True)
        os.symlink("/dev/zero", os.path.join(d, "zero.jsonl"))
        os.mkdir(os.path.join(d, "dir.jsonl"))
        with open(os.path.join(d, "big.jsonl"), "w") as f:
            f.write(json.dumps({"t": time.time(), "c": 1.5,
                                "p": "x" * 100000}) + "\n")
        with open(os.path.join(d, "junk.jsonl"), "wb") as f:
            f.write(os.urandom(5000))
        rows = ledger.window_spend(*ledger.day_bounds())
        self.assertEqual([round(c, 3) for _, c in rows], [1.5])
        self.assertLessEqual(len(rows[0][0]), ledger.MAX_PROJECT)

    def test_run_without_a_cap_is_still_recorded(self):
        agent = ("import json\nprint(json.dumps({'type':'result',"
                 "'total_cost_usd':0.75,'usage':{'input_tokens':1,"
                 "'output_tokens':1}}))\n")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            cli.main(["run", "--budget", "5", "--quiet", "--",
                      sys.executable, "-c", agent])
        self.assertAlmostEqual(ledger.today_spend(), 0.75, places=3)

    def test_hook_without_a_cap_is_recorded(self):
        tp = os.path.join(self.d, "s.jsonl")
        line = {"type": "assistant", "message": {
            "id": "m1", "model": "claude-sonnet-4-5", "content": [],
            "usage": {"input_tokens": 1_000_000, "output_tokens": 0}}}
        with open(tp, "w") as f:
            f.write(json.dumps(line) + "\n")
        ev = {"tool_name": "Bash", "session_id": "S1", "tool_input": {},
              "transcript_path": tp, "hook_event_name": "PreToolUse"}
        r = subprocess.run([sys.executable, "-m", "shortleash", "hook",
                            "--budget", "100"], input=json.dumps(ev),
                           capture_output=True, text=True,
                           env={**os.environ, "SHORTLEASH_HOME": self.d})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertGreater(ledger.today_spend(), 1.0)


if __name__ == "__main__":
    unittest.main()
