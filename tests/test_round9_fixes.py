"""Round 9 ("the stranger's first hour"): regression tests.

R9-1 A pip-installed user had no free way to see the leash work (the fake
     agent lived only in the sdist): `shortleash demo`, which must leave no
     trace in the user's state directory.
R9-2 A console that cannot show the receipt's symbols (Windows cp1252 pipe,
     ASCII locale) printed 50 copies of `─` and `✓` literally.
R9-3 `shortleash` with no command printed a confusing "arguments are required: cmd".
R9-4 `shortleash spend` named a version (0.3.1) that does not exist.
R9-5 os.replace on Windows fails while another process holds the target.
R9-6 Metadata drift: author, changelog URL, version in README and CHANGELOG.
"""

import _isolate  # noqa: F401

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import shortleash
from shortleash import cli, paths, textsafe

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run(*args, home=None):
    env = dict(os.environ)
    if home:
        env["SHORTLEASH_HOME"] = home
    return subprocess.run([sys.executable, "-m", "shortleash", *args],
                          capture_output=True, text=True, timeout=60,
                          env=env, encoding="utf-8", errors="replace")


class TestDemo(unittest.TestCase):
    def test_loop_demo_stops_and_leaves_no_trace(self):
        with tempfile.TemporaryDirectory() as home:
            state = os.path.join(home, "state")
            p = _run("demo", home=state)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("loop detected", p.stderr)
            self.assertIn("nothing is spent", p.stderr)
            self.assertFalse(os.path.exists(state),
                             "the demo must not write to the user's state")

    def test_budget_demo(self):
        p = _run("demo", "budget")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("budget exceeded", p.stderr)

    def test_unknown_scenario_is_a_plain_error(self):
        p = _run("demo", "nope")
        self.assertEqual(p.returncode, 2)
        self.assertNotIn("Traceback", p.stderr)

    def test_state_env_restored(self):
        with mock.patch.dict(os.environ, {"SHORTLEASH_HOME": "/keep/me"}):
            with mock.patch.object(cli, "main", return_value=124), \
                    redirect_stderr(io.StringIO()):
                self.assertEqual(cli._cmd_demo(mock.Mock(scenario="loop")), 0)
            self.assertEqual(os.environ["SHORTLEASH_HOME"], "/keep/me")

    def test_agent_ships_in_the_package(self):
        self.assertTrue(os.path.isfile(os.path.join(
            os.path.dirname(shortleash.__file__), "_demo_agent.py")))


class TestConsoleFallback(unittest.TestCase):
    def _stream(self, encoding):
        return io.TextIOWrapper(io.BytesIO(), encoding=encoding,
                                errors="backslashreplace")

    def test_ascii_console_gets_lookalikes(self):
        s = self._stream("ascii")
        self.assertTrue(textsafe.harden_stream(s, True))
        s.write("── receipt ✓ 中")
        s.flush()
        self.assertEqual(s.buffer.getvalue(), b"-- receipt ok ?")

    def test_cp1252_console(self):
        s = self._stream("cp1252")
        self.assertTrue(textsafe.harden_stream(s, True))
        s.write("─ café — ✓")
        s.flush()
        self.assertEqual(s.buffer.getvalue().decode("cp1252"),
                         "- café — ok")

    def test_stdout_keeps_a_lenient_handler(self):
        s = self._stream("ascii")
        self.assertFalse(textsafe.harden_stream(s))
        self.assertEqual(s.errors, "backslashreplace")

    def test_utf8_stream_untouched(self):
        s = self._stream("utf-8")
        self.assertFalse(textsafe.harden_stream(s))

    def test_stream_without_reconfigure(self):
        self.assertFalse(textsafe.harden_stream(io.StringIO()))
        self.assertFalse(textsafe.harden_stream(None))

    def test_real_run_under_ascii_locale(self):
        env = dict(os.environ, PYTHONIOENCODING="ascii", PYTHONUTF8="0")
        agent = os.path.join(ROOT, "sim", "runaway.py")
        p = subprocess.run([sys.executable, "-m", "shortleash", "run",
                            "--budget", "2", "--", sys.executable, agent,
                            "--well-behaved"], capture_output=True,
                           env=env, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr[-300:])
        self.assertNotIn(b"\\u2500", p.stderr)
        self.assertNotIn(b"\\u2713", p.stderr)
        self.assertNotIn(b"Traceback", p.stderr)


class TestCli(unittest.TestCase):
    def test_no_command_is_one_clear_line(self):
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            rc = cli.main([])
        self.assertEqual(rc, 2)
        self.assertIn("no command given", err.getvalue())
        self.assertIn("shortleash demo", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_spend_names_no_future_version(self):
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["spend"])
        self.assertNotIn("0.3.1", out.getvalue())
        src = open(os.path.join(ROOT, "shortleash", "cli.py"),
                   encoding="utf-8").read()
        self.assertNotIn("before 0.3.1", src)


class TestReplaceRetry(unittest.TestCase):
    def test_retries_on_windows_only(self):
        calls = []

        def flaky(a, b):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError("busy")

        with mock.patch.object(paths.os, "name", "nt"), \
                mock.patch.object(paths.os, "replace", flaky), \
                mock.patch.object(paths.time, "sleep"):
            paths.replace_retry("a", "b")
        self.assertEqual(len(calls), 3)

    def test_gives_up_with_the_real_error(self):
        def busy(a, b):
            raise PermissionError("busy")

        with mock.patch.object(paths.os, "name", "nt"), \
                mock.patch.object(paths.os, "replace", busy), \
                mock.patch.object(paths.time, "sleep"):
            with self.assertRaises(PermissionError):
                paths.replace_retry("a", "b", attempts=3)

    def test_posix_does_not_retry(self):
        calls = []

        def busy(a, b):
            calls.append(1)
            raise PermissionError("no")

        with mock.patch.object(paths.os, "name", "posix"), \
                mock.patch.object(paths.os, "replace", busy):
            with self.assertRaises(PermissionError):
                paths.replace_retry("a", "b")
        self.assertEqual(len(calls), 1)

    def test_really_replaces(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = os.path.join(d, "a"), os.path.join(d, "b")
            open(a, "w").write("new")
            open(b, "w").write("old")
            paths.replace_retry(a, b)
            self.assertEqual(open(b).read(), "new")


class TestMetadataConsistent(unittest.TestCase):
    def _read(self, name):
        with open(os.path.join(ROOT, name), encoding="utf-8") as f:
            return f.read()

    def test_version_everywhere(self):
        v = shortleash.__version__
        self.assertRegex(v, r"^\d+\.\d+\.\d+$")
        first = next(l for l in self._read("CHANGELOG.md").splitlines()
                     if l.startswith("## "))
        self.assertTrue(first.startswith(f"## {v}"), first)
        self.assertIn(f"(v{v})", self._read("README.md"))

    def test_pyproject_fields(self):
        t = self._read("pyproject.toml")
        self.assertIn('name = "Calas Automations Inc."', t)
        self.assertIn("github.com/calasdan-sketch/shortleash", t)
        self.assertIn("Changelog =", t)
        self.assertIn('license = "MIT"', t)
        self.assertTrue(self._read("LICENSE").startswith("MIT License"))

    def test_python_floor_matches_classifiers(self):
        t = self._read("pyproject.toml")
        self.assertIn('requires-python = ">=3.10"', t)
        self.assertIn("Programming Language :: Python :: 3.10", t)

    def test_sdist_manifest_carries_changelog_and_tests(self):
        m = self._read("MANIFEST.in")
        for line in ("include CHANGELOG.md", "graft tests", "graft sim"):
            self.assertIn(line, m)


if __name__ == "__main__":
    unittest.main()
