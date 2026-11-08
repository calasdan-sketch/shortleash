"""`shortleash halt` / `shortleash resume`: one switch that stops every agent.

A runaway is found by a person, often by looking at a bill or a screen, and
the person then has seconds, not minutes. Per-run caps do nothing for the
sessions that are already running with no cap, or with a cap far away. The
halt switch is one file, ``HALT`` in the state directory:

- while it exists, the Claude Code hook denies every tool call and every new
  prompt (and tells Claude to stop), whatever the transcript says, even when
  the transcript cannot be read;
- every ``shortleash run`` that is running ends its agent's process tree
  within about half a second (the same kill as a breached cap, exit 124,
  receipt written, reason ``halted``), and a new ``run`` refuses to start;
- ``shortleash resume`` removes the file.

Fail closed: the file *existing* is what halts. A halt file that is empty,
damaged, a directory or not readable still halts; only ``resume`` lifts it.

Limits, stated: it stops what shortleash supervises (``run``) or is hooked
into (``hook``). An agent started without either is not touched, and a hook
only acts at the next tool call or prompt. The file lives in the state
directory (``SHORTLEASH_HOME``), so a halt there does not reach another
user's or another machine's agents. It is a guardrail, not a defence against
an agent that deletes the file; that agent can also delete the hook.
"""

from __future__ import annotations

import json
import os
import tempfile
import time

from . import paths
from . import textsafe

HALT_NAME = "HALT"
#: Longest reason kept; the rest is cut.
MAX_REASON = 500
#: Most bytes of the halt file read back.
_MAX_READ = 64 * 1024


def halt_path() -> str:
    return os.path.join(paths.state_dir(), HALT_NAME)


def engage(reason: str = "") -> dict:
    """Create (or replace) the halt file. Returns what was recorded.
    Raises OSError when it cannot be written (the caller says so)."""
    info = {
        "halted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "reason": textsafe.safe(str(reason))[:MAX_REASON],
    }
    d = paths.state_dir()
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".halt-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(info) + "\n")
        paths.replace_retry(tmp, halt_path())
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return info


def release() -> bool:
    """Remove the halt file. True when there was one."""
    p = halt_path()
    try:
        if os.path.isdir(p) and not os.path.islink(p):
            os.rmdir(p)
        else:
            os.unlink(p)
        return True
    except FileNotFoundError:
        return False


def status() -> dict | None:
    """None when not halted, else {"halted_at", "reason", "damaged"}.
    Anything at the halt path counts as halted, however broken."""
    p = halt_path()
    try:
        os.lstat(p)
    except OSError:
        return None
    info = {"halted_at": None, "reason": "", "damaged": True}
    try:
        with open(p, "rb") as f:
            raw = f.read(_MAX_READ)
        data = json.loads(raw.decode("utf-8"))
        if isinstance(data, dict):
            at = data.get("halted_at")
            reason = data.get("reason")
            info = {
                "halted_at": textsafe.safe(at)[:40] if isinstance(at, str) else None,
                "reason": (textsafe.safe(reason)[:MAX_REASON]
                           if isinstance(reason, str) else ""),
                "damaged": False,
            }
    except (OSError, ValueError, RecursionError):
        pass
    return info


def describe(info: dict) -> str:
    """One line, safe to print or to hand to the agent."""
    when = info.get("halted_at") or "an unknown time"
    text = f"HALTED since {when}"
    if info.get("reason"):
        text += f": {info['reason']}"
    elif info.get("damaged"):
        text += " (the halt file is damaged but still halts)"
    return text


def read_hook_log(limit: int = 20, max_bytes: int = 2 * 1024 * 1024) -> list[dict]:
    """The last ``limit`` decisions in hook-log.jsonl, oldest first. Reads
    only the end of the file; a damaged line is skipped, never an error.
    Every text field is made terminal-safe."""
    p = os.path.join(paths.state_dir(), "hook-log.jsonl")
    try:
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read(max_bytes)
    except OSError:
        return []
    rows = []
    for raw in data.split(b"\n")[-(limit * 4 + 2):]:
        try:
            d = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            continue
        if not isinstance(d, dict) or not isinstance(d.get("decision"), str):
            continue
        rows.append({
            "at": textsafe.safe(d.get("at"))[:30] if d.get("at") else "",
            "session_id": textsafe.safe(d.get("session_id") or "")[:40],
            "tool": textsafe.safe(d.get("tool") or "")[:60],
            "decision": textsafe.safe(d["decision"])[:10],
            "stop": d.get("stop") is True,
            "cost_usd": d.get("cost_usd") if isinstance(
                d.get("cost_usd"), (int, float)) and not isinstance(
                d.get("cost_usd"), bool) else None,
            "reason": textsafe.safe(d.get("reason") or "")[:400],
        })
    return rows[-limit:]
