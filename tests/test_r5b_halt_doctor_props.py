"""Round 5: the emergency stop, `doctor`, `spend --csv`, and properties.

R5-1 `halt` / `resume`: one file stops every hook and every run.
R5-2 `doctor` finds the silent failure (a hook that points nowhere).
R5-3 `spend --csv` cannot carry a spreadsheet formula.
R5-4 `verify` on a single receipt says what it is.
R5-5 Properties with a seeded generator: no byte change to a chain goes
     unnoticed (mutation check), textsafe never lets a control character
     through, pricing is monotone, the hook never allows what a bigger bill
     denied.
R5-6 Author, license and version are pinned.
"""

import _isolate  # noqa: F401

import io
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout

import shortleash
from shortleash import chain, cli, doctor, halt, hook, ledger, pricing, textsafe

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run(*args, home=None, stdin=None, timeout=60):
    env = dict(os.environ)
    if home:
        env["SHORTLEASH_HOME"] = home
    return subprocess.run([sys.executable, "-m", "shortleash", *args],
                          capture_output=True, text=True, timeout=timeout,
                          env=env, input=stdin, encoding="utf-8",
                          errors="replace")


class _Home(unittest.TestCase):
    """Each test gets its own state directory."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self._tmp.name, "state")
        self._old = os.environ.get("SHORTLEASH_HOME")
        os.environ["SHORTLEASH_HOME"] = self.home

    def tearDown(self):
        if self._old is None:
            os.environ.pop("SHORTLEASH_HOME", None)
        else:
            os.environ["SHORTLEASH_HOME"] = self._old
        self._tmp.cleanup()


class TestHaltFile(_Home):
    def test_roundtrip(self):
        self.assertIsNone(halt.status())
        halt.engage("bill spike \x1b[31m")
        st = halt.status()
        self.assertFalse(st["damaged"])
        self.assertIn("bill spike", st["reason"])
        self.assertNotIn("\x1b", st["reason"])
        self.assertTrue(halt.release())
        self.assertFalse(halt.release())
        self.assertIsNone(halt.status())

    def test_any_damage_still_halts(self):
        os.makedirs(self.home)
        p = halt.halt_path()
        for content in (b"", b"not json", b"[1,2]", b"\xff\xfe\x00",
                        b'{"reason": 5, "halted_at": []}'):
            with open(p, "wb") as f:
                f.write(content)
            st = halt.status()
            self.assertIsNotNone(st, content)
            self.assertIn("HALTED", halt.describe(st))
            os.unlink(p)
        os.mkdir(p)  # a directory in the way still halts, and resume clears it
        self.assertIsNotNone(halt.status())
        self.assertTrue(halt.release())
        self.assertIsNone(halt.status())

    def test_long_reason_is_cut(self):
        halt.engage("x" * 100000)
        self.assertLessEqual(len(halt.status()["reason"]), halt.MAX_REASON)

    def test_unwritable_state_is_exit_2_and_says_nothing_was_halted(self):
        with open(self.home, "w") as f:  # a FILE where the directory should be
            f.write("x")
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            rc = cli.main(["halt", "why"])
        self.assertEqual(rc, 2)
        self.assertIn("NOTHING was halted", err.getvalue())


class TestHaltHook(_Home):
    EVENT = {"hook_event_name": "PreToolUse", "session_id": "s1",
             "tool_name": "Bash", "tool_input": {"command": "ls"},
             "transcript_path": "/definitely/not/here.jsonl"}

    def test_not_halted_is_unchanged(self):
        p = _run("hook", "--budget", "5", home=self.home,
                 stdin=json.dumps(self.EVENT))
        self.assertEqual(p.stdout, "")  # missing transcript: fail open as before

    def test_halted_denies_and_stops_even_without_a_transcript(self):
        halt.engage("incident 42")
        p = _run("hook", "--budget", "5", home=self.home,
                 stdin=json.dumps(self.EVENT))
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIs(out["continue"], False)
        self.assertIn("incident 42", p.stdout)
        with open(os.path.join(self.home, hook.HOOK_LOG)) as f:
            self.assertIn("HALTED", f.read())

    def test_halted_blocks_prompts_only_when_registered_for_them(self):
        halt.engage("")
        ev = dict(self.EVENT, hook_event_name="UserPromptSubmit")
        p = _run("hook", "--budget", "5", "--block-prompts", home=self.home,
                 stdin=json.dumps(ev))
        self.assertEqual(json.loads(p.stdout)["decision"], "block")
        p = _run("hook", "--budget", "5", home=self.home,
                 stdin=json.dumps(ev))
        self.assertEqual(p.stdout, "")  # not registered for prompts: stays out

    def test_resume_lets_it_through_again(self):
        halt.engage("x")
        halt.release()
        p = _run("hook", "--budget", "5", home=self.home,
                 stdin=json.dumps(self.EVENT))
        self.assertNotIn("HALTED", p.stdout)


class TestHaltRun(_Home):
    def test_run_refuses_to_start(self):
        halt.engage("freeze")
        p = _run("run", "--", sys.executable, "-c", "print('ran')",
                 home=self.home)
        self.assertEqual(p.returncode, 2)
        self.assertNotIn("ran", p.stdout)
        self.assertIn("HALTED", p.stderr)
        self.assertIn("resume", p.stderr)

    def test_halt_kills_a_running_agent_quickly(self):
        receipt = os.path.join(self._tmp.name, "r.json")
        proc = subprocess.Popen(
            [sys.executable, "-m", "shortleash", "run", "--quiet",
             "--receipt", receipt, "--", sys.executable, "-c",
             "import time; time.sleep(60)"],
            env=dict(os.environ), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE)
        try:
            time.sleep(1.5)
            started = time.monotonic()
            halt.engage("stop everything")
            rc = proc.wait(timeout=20)
            took = time.monotonic() - started
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate()
        self.assertEqual(rc, 124)
        self.assertLess(took, 8)
        with open(receipt) as f:
            r = json.load(f)
        self.assertTrue(r["breached"])
        self.assertIn("HALTED", r["breach_reason"])
        self.assertIn("stop everything", r["breach_reason"])

    def test_halt_cli_json_and_status(self):
        p = _run("halt", "--json", "because", "reasons", home=self.home)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(json.loads(p.stdout)["reason"], "because reasons")
        p = _run("halt", "--status", "--json", home=self.home)
        self.assertTrue(json.loads(p.stdout)["halted"])
        p = _run("resume", "--json", home=self.home)
        self.assertEqual(json.loads(p.stdout), {"halted": False,
                                                "was_halted": True})
        p = _run("halt", "--status", home=self.home)
        self.assertEqual(p.stdout.strip(), "not halted")


class TestDoctor(_Home):
    def _settings(self, command):
        path = os.path.join(self._tmp.name, "settings.json")
        with open(path, "w") as f:
            json.dump(hook.merge_settings({}, command), f)
        return path

    def test_hook_pointing_nowhere_is_a_failure(self):
        path = self._settings("/gone/venv/bin/shortleash hook --budget 5")
        rows = doctor.check_settings(path)
        self.assertEqual([r["level"] for r in rows], ["fail"])
        self.assertIn("does not exist", rows[0]["message"])
        self.assertIn("OFF", rows[0]["message"])
        p = _run("doctor", "--settings", path, home=self.home)
        self.assertEqual(p.returncode, 1)
        self.assertIn("[FAIL] hook", p.stdout)

    def test_working_hook_is_ok(self):
        path = self._settings(f'"{sys.executable}" -m shortleash hook '
                              f'--budget 5')
        self.assertEqual([r["level"] for r in doctor.check_settings(path)],
                         ["ok"])
        p = _run("doctor", "--json", "--settings", path, home=self.home)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertTrue(json.loads(p.stdout)["ok"])

    def test_windows_paths_are_read_the_windows_way(self):
        cmd = r'"C:\Program Files\Py\Scripts\shortleash.exe" hook --budget 5'
        self.assertEqual(doctor._command_program(cmd, windows=True),
                         r"C:\Program Files\Py\Scripts\shortleash.exe")
        cmd = r"C:\Users\me\venv\Scripts\shortleash.exe hook"
        self.assertEqual(doctor._command_program(cmd, windows=True),
                         r"C:\Users\me\venv\Scripts\shortleash.exe")
        self.assertEqual(doctor._command_program("/a b/c hook", windows=False),
                         "/a")

    def test_foreign_hook_and_junk_settings_are_not_ours(self):
        path = os.path.join(self._tmp.name, "s.json")
        with open(path, "w") as f:
            f.write("{not json")
        self.assertEqual(doctor.check_settings(path)[0]["level"], "warn")
        with open(path, "w") as f:
            json.dump({"hooks": {"PreToolUse": [{"hooks": [
                {"type": "command", "command": "/x/other-tool hook"}]}]}}, f)
        self.assertIn("no shortleash hook", doctor.check_settings(path)[0]["message"])
        self.assertEqual(doctor.check_settings(path + ".missing"), [])

    def test_halt_shows_up_as_a_warning_and_is_read_only(self):
        halt.engage("x")
        rows = doctor.run_checks([])
        self.assertEqual([r for r in rows if r["check"] == "halt"][0]["level"],
                         "warn")
        fresh = os.path.join(self._tmp.name, "fresh")
        os.environ["SHORTLEASH_HOME"] = fresh
        doctor.run_checks([])
        self.assertFalse(os.path.exists(fresh), "doctor must not write")

    def test_unwritable_state_is_a_failure(self):
        os.makedirs(self.home)
        real = os.access
        try:
            os.access = lambda p, m: False
            rows = doctor.run_checks([])
        finally:
            os.access = real
        self.assertEqual([r for r in rows if r["check"] == "state"][0]["level"],
                         "fail")
        self.assertEqual(doctor.exit_code(rows), 1)


class TestSpendCsv(_Home):
    def test_csv_neutralises_formulas_and_lists_every_project(self):
        evil = '=HYPERLINK("http://x","y")'
        ledger.record("a", 1.5, project=evil)
        ledger.record("b", 0.5, project="@sum\x1b[2J")
        for i in range(12):
            ledger.record(f"p{i}", 0.01, project=f"proj{i}")
        p = _run("spend", "--csv", home=self.home)
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.splitlines()
        self.assertEqual(lines[0], "date,project,usd")
        self.assertEqual(len(lines), 1 + 14)  # not cut at 10 like the text view
        self.assertNotIn("\x1b", p.stdout)
        import csv as _csv
        cells = [r[1] for r in _csv.reader(lines[1:])]
        self.assertTrue(all(c[:1] not in "=+-@" for c in cells if c), cells)
        self.assertIn("'" + evil, cells)

    def test_csv_and_json_together_is_an_error(self):
        p = _run("spend", "--csv", "--json", home=self.home)
        self.assertEqual(p.returncode, 2)


class TestLogAndSpendNote(_Home):
    def test_log_skips_junk_and_is_terminal_safe(self):
        os.makedirs(self.home)
        with open(os.path.join(self.home, hook.HOOK_LOG), "wb") as f:
            f.write(b"junk\n" + b"\xff\xfe\n")
            f.write(json.dumps({"at": "t", "decision": "deny", "stop": True,
                                "tool": "Ba\x1b[2Jsh", "cost_usd": True,
                                "reason": "r\u202eevil"}).encode() + b"\n")
            f.write(b'{"decision": 5}\n[]\n')
        p = _run("log", "--json", home=self.home)
        rows = json.loads(p.stdout)
        self.assertEqual(len(rows), 1)
        self.assertNotIn("\x1b", p.stdout)
        self.assertNotIn("\u202e", rows[0]["reason"])
        self.assertIsNone(rows[0]["cost_usd"])
        p = _run("log", home=self.home)
        self.assertEqual(p.returncode, 0)
        self.assertNotIn("\x1b", p.stdout)
        self.assertEqual(_run("log", "-n", "0", home=self.home).returncode, 2)

    def test_log_when_nothing_happened(self):
        self.assertIn("nothing yet", _run("log", home=self.home).stdout)

    def test_spend_text_says_when_projects_are_cut(self):
        for i in range(12):
            ledger.record(f"p{i}", 0.01 * (i + 1), project=f"proj{i}")
        p = _run("spend", home=self.home)
        self.assertIn("and 2 more project(s)", p.stdout)


class TestVerifyHint(unittest.TestCase):
    def test_single_receipt_is_named_as_such(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "r.json")
            with open(path, "w") as f:
                json.dump({"tool": "shortleash", "version": "0.1.0"}, f, indent=2)
            res = chain.verify(path)
            self.assertFalse(res["ok"])
            self.assertIn("single receipt", res["problems"][0])


class TestProperties(unittest.TestCase):
    """A seeded generator (hypothesis is not a dependency): the same inputs
    every run, so a failure can be reproduced."""

    def test_chain_mutation_never_goes_unnoticed(self):
        rng = random.Random(5150)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.jsonl")
            for i in range(4):
                chain.append(path, {"n": i, "cost": round(rng.random(), 4),
                                    "note": "é" * rng.randint(0, 3)})
            good = open(path, "rb").read()
            self.assertTrue(chain.verify(path)["ok"])
            orig = [json.loads(x) for x in good.splitlines()]
            caught = skipped = 0
            for _ in range(400):
                b = bytearray(good)
                i = rng.randrange(len(b))
                b[i] = rng.choice([x for x in range(32, 127) if x != b[i]])
                try:
                    same = [json.loads(x) for x in bytes(b).splitlines()] == orig
                except ValueError:
                    same = False
                if same:
                    skipped += 1
                    continue
                with open(path, "wb") as f:
                    f.write(bytes(b))
                if not chain.verify(path)["ok"]:
                    caught += 1
                else:
                    self.fail(f"byte {i} changed to {b[i]!r} went unnoticed")
            self.assertGreater(caught, 300)

    def test_chain_truncation_and_swap_are_caught(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.jsonl")
            head = None
            for i in range(5):
                head = chain.append(path, {"n": i})
            lines = open(path, "rb").read().splitlines(keepends=True)
            for k in range(1, 5):  # drop the last k records
                with open(path, "wb") as f:
                    f.write(b"".join(lines[:5 - k]))
                self.assertTrue(chain.verify(path)["ok"])  # shorter is valid...
                self.assertFalse(chain.verify(path, expect_head=head)["ok"])
            swapped = lines[:]
            swapped[1], swapped[2] = swapped[2], swapped[1]
            with open(path, "wb") as f:
                f.write(b"".join(swapped))
            self.assertFalse(chain.verify(path)["ok"])

    def test_textsafe_output_has_no_control_or_format_characters(self):
        import unicodedata
        rng = random.Random(7)
        pools = [range(0, 0x250), range(0x2000, 0x2070), range(0xD800, 0xE000),
                 range(0xFFF0, 0x10010), range(0x1F300, 0x1F320)]
        for _ in range(3000):
            s = "".join(chr(rng.choice(rng.choice(pools)))
                        for _ in range(rng.randint(0, 20)))
            out = textsafe.safe(s)
            for ch in out:
                self.assertNotIn(unicodedata.category(ch),
                                 ("Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn"),
                                 repr(s))

    def test_cost_is_monotone_in_tokens(self):
        table = pricing.PricingTable(rates=dict(pricing.DEFAULT_PRICING))
        rng = random.Random(11)
        for _ in range(300):
            t = hook.SessionTally()
            u = {k: rng.randint(0, 10**6) for k in
                 ("input_tokens", "output_tokens",
                  "cache_creation_input_tokens", "cache_read_input_tokens")}
            t.usage_by_model["claude-sonnet-4-5"] = dict(u)
            c1 = t.cost(table)
            u2 = dict(u)
            u2[rng.choice(list(u))] += rng.randint(0, 10**6)
            t.usage_by_model["claude-sonnet-4-5"] = u2
            self.assertGreaterEqual(t.cost(table), c1)
            self.assertGreaterEqual(c1, 0.0)

    def test_a_bigger_bill_never_flips_a_deny_to_allow(self):
        table = pricing.PricingTable(rates=dict(pricing.DEFAULT_PRICING))
        rng = random.Random(13)
        for _ in range(300):
            budget = round(rng.uniform(0.01, 5), 2)
            t = hook.SessionTally()
            t.usage_by_model["claude-sonnet-4-5"] = {
                "input_tokens": rng.randint(0, 3 * 10**6),
                "output_tokens": rng.randint(0, 10**6)}
            ev = {"tool_name": "Bash", "tool_input": {}, "tool_use_id": "x",
                  "transcript_path": "/t.jsonl"}
            before = hook.decide(ev, t, budget=budget, table=table)
            t.usage_by_model["claude-sonnet-4-5"]["output_tokens"] += 10**6
            after = hook.decide(ev, t, budget=budget, table=table)
            if before and before["decision"] == "deny":
                self.assertIsNotNone(after)
                self.assertEqual(after["decision"], "deny")

    def test_random_hook_input_never_raises(self):
        rng = random.Random(17)
        junk = ["", "{", "[]", "null", '{"transcript_path": 5}',
                '{"hook_event_name": "PreToolUse", "transcript_path": ""}',
                '{"transcript_path": "\\u0000"}', "\x00" * 10]
        for _ in range(60):
            junk.append("".join(chr(rng.randint(0, 0x2FF))
                                for _ in range(rng.randint(0, 80))))
        for text in junk:
            out, err = io.StringIO(), io.StringIO()
            args = type("A", (), dict(
                pricing=None, budget=1.0, ask_over=None, max_tokens=None,
                max_spawns=None, max_repeats=None, max_errors=None,
                daily_budget=None, project_daily_budget=None,
                block_prompts=False, loop_fuzzy=False, fail_closed=False))()
            rc = hook.run_hook(args, stdin=io.StringIO(text), stdout=out,
                               stderr=err)
            self.assertIn(rc, (0, 1, 2))


class TestAuthorAndVersion(unittest.TestCase):
    def test_author_is_pinned_everywhere_it_is_stated(self):
        name = "Calas Automations Inc."
        with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as f:
            self.assertIn(f'authors = [{{ name = "{name}" }}]', f.read())
        with open(os.path.join(ROOT, "LICENSE"), encoding="utf-8") as f:
            self.assertIn(f"Copyright (c) 2026 {name}", f.read())

    def test_no_stray_owner_label_in_the_tree(self):
        bad = re.compile(r"Dan Calas|DC Enterprises|calasdan(?!-sketch/)",
                         re.I)
        for sub in ("shortleash", "docs", "tests", "bench", "sim"):
            for dp, _, fns in os.walk(os.path.join(ROOT, sub)):
                if "__pycache__" in dp:
                    continue
                for fn in fns:
                    if fn == os.path.basename(__file__):
                        continue
                    with open(os.path.join(dp, fn), encoding="utf-8",
                              errors="replace") as f:
                        self.assertIsNone(bad.search(f.read()), (dp, fn))

    def test_version_agrees_in_readme_and_changelog(self):
        v = shortleash.__version__
        with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as f:
            self.assertRegex(f.read(), rf"## {re.escape(v)}\b")
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
            self.assertIn(f"v{v}", f.read())


if __name__ == "__main__":
    unittest.main()
