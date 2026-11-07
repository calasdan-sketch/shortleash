"""Where shortleash keeps its state (history, fleet DB).

Default: ``~/.shortleash`` (``%USERPROFILE%\\.shortleash`` on Windows).
Override with the ``SHORTLEASH_HOME`` environment variable — tests set
it to a temp dir so they never touch the real user's files. Resolved at
call time, never at import time, so the env var is honoured even when it
is set after the module was imported.
"""

from __future__ import annotations

import os
import time

STATE_ENV = "SHORTLEASH_HOME"


def state_dir() -> str:
    custom = os.environ.get(STATE_ENV)
    if custom:
        return os.path.abspath(os.path.expanduser(custom))
    return os.path.join(os.path.expanduser("~"), ".shortleash")


def history_path() -> str:
    return os.path.join(state_dir(), "history.jsonl")


def fleet_db_path() -> str:
    return os.path.join(state_dir(), "fleet.db")


def replace_retry(src: str, dst: str, attempts: int = 5,
                  delay: float = 0.05) -> None:
    """os.replace that waits a moment when Windows refuses it with
    PermissionError because another process (an antivirus scanner, a second
    hook, an editor) holds the target open. Same call everywhere else; the
    last error is raised if the target stays busy. Not run on Windows."""
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if os.name != "nt" or i == attempts - 1:
                raise
            time.sleep(delay * (i + 1))
