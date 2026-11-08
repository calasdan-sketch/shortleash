"""`shortleash doctor`: is the leash actually going to work here? (read only)

The worst failure of a guard is the silent one: a hook that points at a
program that was deleted with its virtual environment, a state directory
nobody can write to, a halt switch left on. Claude Code treats a hook that
cannot start as a non-blocking error and carries on, so the caps are off
and nobody is told. These checks look for exactly those. Nothing is
written, started, or fetched.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat

from . import halt
from . import hook
from . import ledger
from . import paths
from . import pricing
from . import textsafe

OK, WARN, FAIL = "ok", "warn", "fail"
#: Settings files are small; never read more than this.
_MAX_SETTINGS = 4 * 1024 * 1024


def default_settings() -> list[str]:
    here = os.path.join(os.getcwd(), ".claude")
    return [os.path.join(here, "settings.json"),
            os.path.join(here, "settings.local.json"),
            os.path.join(os.path.expanduser("~"), ".claude", "settings.json")]


def _nearest_dir(p: str) -> str:
    p = os.path.abspath(p)
    while p and not os.path.isdir(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return p


def _command_program(cmd: str, windows: bool | None = None) -> str | None:
    """The program a hook command starts (first word), or None. On Windows
    the command is written with list2cmdline, where a backslash is a path
    separator, not an escape: read it the non-POSIX way first."""
    windows = os.name == "nt" if windows is None else windows
    for posix in ((False, True) if windows else (True, False)):
        try:
            parts = shlex.split(cmd, posix=posix)
        except ValueError:
            continue
        if parts:
            return parts[0].strip("\"'")
    return None


def _program_exists(prog: str) -> bool:
    if os.path.isabs(prog) or os.sep in prog or "/" in prog:
        return os.path.isfile(prog)
    return shutil.which(prog) is not None


def _read_settings(path: str):
    """(object, None) | (None, why) | (None, None) when there is no file."""
    try:
        st = os.stat(path)
    except OSError:
        return None, None
    if not stat.S_ISREG(st.st_mode):
        return None, "not a regular file"
    if st.st_size > _MAX_SETTINGS:
        return None, "too large to be a settings file"
    try:
        with open(path, "rb") as f:
            raw = f.read(_MAX_SETTINGS)
        text = raw.decode("utf-8-sig")
        data = json.loads(text)
    except (OSError, ValueError, RecursionError) as e:
        return None, f"cannot be read as JSON ({e})"
    if not isinstance(data, dict):
        return None, "is not a JSON object"
    return data, None


def check_settings(path: str) -> list[dict]:
    """What one Claude Code settings file says about our hook."""
    label = textsafe.safe(path)
    data, why = _read_settings(path)
    if data is None and why is None:
        return []
    if data is None:
        return [_row(WARN, "hook", f"{label}: {why}")]
    hooks = data.get("hooks")
    hooks = hooks if isinstance(hooks, dict) else {}
    found = []
    for event in ("PreToolUse", "UserPromptSubmit"):
        entries = hooks.get(event)
        for entry in entries if isinstance(entries, list) else []:
            if hook._is_ours(entry):
                for h in entry.get("hooks") or []:
                    cmd = h.get("command") if isinstance(h, dict) else None
                    if isinstance(cmd, str) and hook._runs_our_hook(cmd):
                        found.append((event, cmd))
    if not found:
        return [_row(OK, "hook", f"{label}: no shortleash hook "
                                 f"(`shortleash hook install` adds one)")]
    rows = []
    for event, cmd in found:
        prog = _command_program(cmd)
        if prog and not _program_exists(prog):
            rows.append(_row(
                FAIL, "hook",
                f"{label}: the {event} hook runs {textsafe.safe(prog)}, "
                f"which does not exist. Claude Code lets the call through "
                f"when a hook cannot start, so your caps are OFF. Run "
                f"`shortleash hook install --write {label} ...` again."))
        else:
            rows.append(_row(OK, "hook", f"{label}: {event} hook installed "
                                         f"({textsafe.safe(cmd)[:200]})"))
    return rows


def _row(level: str, name: str, message: str) -> dict:
    return {"level": level, "check": name, "message": message}


def run_checks(settings: list[str] | None = None) -> list[dict]:
    rows = []
    state = paths.state_dir()
    where = _nearest_dir(state)
    if os.path.isdir(state):
        writable = os.access(state, os.W_OK | os.X_OK)
    else:
        writable = os.access(where, os.W_OK | os.X_OK)
    if writable:
        rows.append(_row(OK, "state", f"state directory {textsafe.safe(state)} "
                                      f"is usable"))
    else:
        rows.append(_row(FAIL, "state", f"state directory "
                                        f"{textsafe.safe(state)} cannot be "
                                        f"written: the ledger, history and "
                                        f"halt switch will not work"))
    info = halt.status()
    if info:
        rows.append(_row(WARN, "halt", f"{halt.describe(info)}. Every hook "
                                       f"denies and every run refuses until "
                                       f"`shortleash resume`."))
    else:
        rows.append(_row(OK, "halt", "not halted"))
    try:
        ledger.daily_summary(1)
        rows.append(_row(OK, "ledger", "the spend ledger can be read"))
    except (OSError, ValueError) as e:
        rows.append(_row(FAIL, "ledger", f"the spend ledger cannot be read "
                                         f"({e}): --daily-budget caps are "
                                         f"not checked"))
    try:
        table = pricing.load_table(None)
        note = pricing.stale_note(table.as_of)
        rows.append(_row(WARN if note else OK, "pricing",
                         note or f"pricing: {table.describe()}"))
    except (OSError, ValueError) as e:
        rows.append(_row(FAIL, "pricing", f"the pricing table cannot be "
                                          f"loaded ({e})"))
    try:
        import sqlite3  # noqa: F401
        rows.append(_row(OK, "fleet", "sqlite3 is available (--fleet works)"))
    except ImportError:
        rows.append(_row(WARN, "fleet", "this Python has no sqlite3: --fleet "
                                        "claims run without a claim"))
    claude = shutil.which("claude")
    rows.append(_row(OK if claude else WARN, "claude",
                     f"claude found at {textsafe.safe(claude)}" if claude
                     else "claude is not on PATH (fine if you run it "
                          "elsewhere)"))
    files = settings if settings else default_settings()
    hook_rows = []
    for p in files:
        hook_rows += check_settings(p)
    if not any("hook installed" in r["message"] or r["level"] == FAIL
               for r in hook_rows):
        hook_rows.append(_row(WARN, "hook", "no shortleash hook found in "
                                            + ", ".join(textsafe.safe(f)
                                                        for f in files)
                                            + " (only needed for interactive "
                                              "sessions)"))
    return rows + hook_rows


def exit_code(rows: list[dict]) -> int:
    return 1 if any(r["level"] == FAIL for r in rows) else 0
