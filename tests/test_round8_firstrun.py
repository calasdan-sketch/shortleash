"""Round 8: first-run experience (demo, check, ASCII-safe console output)."""

import datetime
import io
import os
import subprocess
import sys
import unittest

import _isolate  # noqa: F401  (must come first: private HOME)

from shortleash import cli


def _run(*args, timeout=60):
    return subprocess.run(
        [sys.executable, "-m", "shortleash", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
    )


class DemoTests(unittest.TestCase):
    def test_demo_stops_a_fake_runaway_and_exits_zero(self):
        r = _run("demo")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("STOPPED", r.stderr)
        self.assertIn("budget", r.stderr)
        self.assertIn("no real agent", r.stderr.lower())

    def test_demo_makes_no_history_entry(self):
        _run("demo")
        hist = os.path.join(os.environ["SHORTLEASH_HOME"], "history.jsonl")
        self.assertFalse(os.path.exists(hist))

    def test_demo_agent_is_part_of_the_package(self):
        r = subprocess.run(
            [
                sys.executable,
                "-m",
                "shortleash._demo_agent",
                "--turns",
                "1",
                "--delay",
                "0",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(r.returncode, 0)
        self.assertIn('"type": "assistant"', r.stdout)


class CheckTests(unittest.TestCase):
    def test_check_reports_and_exits_zero_when_fine(self):
        r = _run("check")
        self.assertIn("python", r.stdout.lower())
        self.assertIn("claude", r.stdout.lower())
        self.assertIn("price table", r.stdout.lower())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_check_flags_old_prices(self):
        old = (datetime.date.today() - datetime.timedelta(days=200)).isoformat()
        age = cli._price_age_days(old)
        self.assertGreaterEqual(age, 200)
        self.assertTrue(cli._prices_stale(old))
        self.assertFalse(cli._prices_stale(datetime.date.today().isoformat()))

    def test_unparseable_date_is_not_stale_but_unknown(self):
        self.assertIsNone(cli._price_age_days("soon"))
        self.assertFalse(cli._prices_stale("soon"))

    def test_check_state_dir_unwritable_is_a_problem(self):
        import tempfile

        f = tempfile.NamedTemporaryFile(delete=False)
        f.close()
        env = dict(os.environ, SHORTLEASH_HOME=os.path.join(f.name, "x"))
        r = subprocess.run(
            [sys.executable, "-m", "shortleash", "check"],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        os.unlink(f.name)
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot write", r.stdout.lower())


class AsciiFallbackTests(unittest.TestCase):
    def test_box_and_dash_become_ascii_not_backslash_u(self):
        cli._register_console_fallback()
        raw = io.BytesIO()
        s = io.TextIOWrapper(
            raw, encoding="cp1252", errors=cli.CONSOLE_ERRORS, write_through=True
        )
        s.write("── receipt — ok ✓")
        self.assertEqual(raw.getvalue(), b"-- receipt \x97 ok v")

    def test_harden_streams_upgrades_backslashreplace(self):
        raw = io.BytesIO()
        s = io.TextIOWrapper(raw, encoding="cp1252", errors="backslashreplace")
        old = sys.stderr
        sys.stderr = s
        try:
            cli._harden_streams()
            self.assertEqual(s.errors, cli.CONSOLE_ERRORS)
        finally:
            sys.stderr = old


if __name__ == "__main__":
    unittest.main()
