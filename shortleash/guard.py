"""The guard: spawn the agent, tail its telemetry, kill it on breach.

Design:
- Child runs in its own process group (see proctree: start_new_session
  on POSIX, CREATE_NEW_PROCESS_GROUP on Windows) so a breach kill takes
  the whole tree, never our own group.
- A monitor thread reads the child's stdout line-by-line, parses
  stream-json events and checks caps after each observation; it hands
  every line to an echo thread (_EchoPump) that copies it to our stdout
  (best effort, as UTF-8 text: a CR becomes a newline, a bad byte U+FFFD),
  so the user still watches the agent work. Parsing never waits
  for the echo: a reader of OUR stdout that stalls (a paused pager, a
  full pipe) must not blind the caps, so the hand-over is a bounded queue
  that drops lines (and says so) rather than block. If our stdout goes
  away (`| head -1`), echoing stops and parsing continues -- the caps
  still hold.
- On breach: kill the whole tree (SIGTERM, grace period, SIGKILL on
  POSIX; Job Object / taskkill /T /F on Windows).
- A watchdog thread enforces --timeout even when the child goes silent.
- Ctrl-C / SIGTERM / SIGHUP / SIGQUIT to the leash: the child is in its
  own session (and, on Windows, ignores console Ctrl-C), so the signal
  reaches only us -- a closed terminal or a dropped SSH connection is a
  SIGHUP to the leash and to nobody else. We kill the tree, write the
  receipt and exit 128+N (130, 143, 129, 131) -- never die with a
  traceback leaving the agent running. A signal the parent chose to ignore
  (`nohup`) stays ignored. SIGKILL cannot be handled; on Linux the kernel
  is asked to kill the direct child with the leash (proctree).
- Escaped grandchildren: when the child exits but something it spawned
  still holds our stdout pipe open, the monitor would block forever and
  the leash would never return. After the child exits we wait at most
  one grace period for the pipe to close, then kill the stragglers by
  process group and move on -- we never block on closing the pipe.
- Usage de-duplication: Claude Code emits one `assistant` event per
  content block, all carrying the same message id and the same usage.
  Usage is counted once per message id (growing fields are topped up,
  never added twice); spawns are counted once per tool_use block id.
- The agent's FINAL report (its stream-json `result` event) is compared
  with every cap once the run has ended. A cap exceeded only in that
  report could not be enforced live -- the money was already spent -- but
  "finished within guardrails" would be false, so it is a breach, found
  after the fact: the receipt says so (`breach_live: false`, EXCEEDED
  instead of STOPPED) and each cap's `enforced_live` says whether it
  could have stopped the run while it ran or was only checked afterwards.
- Exit code 126 when the command exists but cannot be started (no
  receipt), 2 when it is not found; 124 on guard-triggered kill (mirrors
  timeout(1)) and when a cap was found exceeded only after the fact; 125 when a
  telemetry-dependent cap was requested but there was nothing to enforce
  it against (no usage telemetry at all, or -- for the spawn cap -- no
  per-message events; a usage block with none of the token fields the
  leash reads counts as no usage); 130/143 on Ctrl-C/SIGTERM; 1 when the agent's
  final result says is_error although the process exited 0; a child
  killed by signal N outside a breach is 128+N like a shell; otherwise
  the child's exit code.
"""

from __future__ import annotations

import collections
import math
import os
import signal
import subprocess
import sys
import threading
import time

from . import chain as chain_mod
from . import events
from . import halt as halt_mod
from . import history as history_mod
from . import launch
from . import ledger
from . import loops
from . import pricing
from . import proctree
from . import textsafe
from . import receipt as receipt_mod

BREACH_EXIT_CODE = 124
#: A budget/token/spawn/anomaly cap was requested, but the child sent no
#: usage telemetry, so only the wall-clock limit (if any) was enforced.
NO_TELEMETRY_EXIT_CODE = 125
#: The command exists but could not be started (a directory, no execute
#: permission, not an executable format): the shell's own "found but not
#: executable". Nothing ran, so there is no receipt.
CANNOT_START_EXIT_CODE = 126
#: The leash itself was interrupted (Ctrl-C) / terminated (SIGTERM); the
#: tree was killed and a receipt written. 128 + signal, like a shell.
INTERRUPTED_EXIT_CODE = 130
TERMINATED_EXIT_CODE = 143
#: Every signal the leash turns into "kill the tree, write the receipt":
#: 128 + the signal number, like a shell. SIGHUP (terminal closed, SSH
#: dropped) and SIGQUIT (Ctrl-\) are treated like SIGTERM -- the agent is in
#: its own session and would otherwise run on, uncapped, with nobody
#: watching. SIGBREAK (Windows Ctrl-Break) has no number there and keeps the
#: SIGTERM code. Names the platform lacks are simply never installed.
SIGNAL_EXIT_CODES = {"SIGINT": INTERRUPTED_EXIT_CODE,
                     "SIGTERM": TERMINATED_EXIT_CODE,
                     "SIGHUP": 129, "SIGQUIT": 131,
                     "SIGBREAK": TERMINATED_EXIT_CODE}
#: The process exited 0 but its stream-json result said is_error.
AGENT_ERROR_EXIT_CODE = 1

ANOMALY_HINT = ("stopped by anomaly mode, so this run is NOT in the baseline "
                "and would be stopped again: re-run without --anomaly to let "
                "it finish and be recorded, or use --profile NAME for a "
                "separate baseline")

ANOMALY_HINT_AFTER = ("flagged by anomaly mode only after the run ended, so "
                      "this run is NOT in the baseline: re-run without "
                      "--anomaly to let it be recorded, or use --profile "
                      "NAME for a separate baseline")

_EXE_SUFFIXES = (".exe", ".cmd", ".bat", ".com", ".ps1")
#: Fractions of --budget at which the leash prints a one-line forecast.
DEFAULT_WARN_AT = (0.5, 0.8)
#: Most distinct models priced separately in one run.
MAX_MODELS = 32
#: Seconds the approval gate waits for an answer before it stops the run.
DEFAULT_ASK_TIMEOUT = 300.0
#: How many tool_use block ids to remember for de-duplication.
_CALL_WINDOW = 4096
#: How many message ids to remember for usage de-duplication. The split
#: events of one message are consecutive, so a small window is plenty.
_MESSAGE_WINDOW = 256


#: Most output (characters) that may wait to be echoed while our own stdout
#: does not take it; beyond that lines are dropped, not waited for.
ECHO_QUEUE_LIMIT = 4 * 1024 * 1024
#: The end of a run waits for the echo thread to flush its queue for as long
#: as lines keep going out, and gives up after this many seconds without one.
ECHO_STALL_SECONDS = 2.0


#: Longest line of the agent's output that is parsed (characters).
MAX_LINE_CHARS = 16 * 1024 * 1024


class _EchoPump:
    """Passes the agent's output lines to ``write`` on a thread of its own.

    The monitor thread must never wait for our stdout (a stalled reader
    would blind every cap), so it only ``put``s lines here. The queue is
    bounded: when it is full the line is counted in ``dropped`` and
    discarded -- the echo is a convenience, the caps are the point."""

    def __init__(self, write, limit: int = ECHO_QUEUE_LIMIT):
        self._write = write
        self._limit = limit
        self._cond = threading.Condition()
        self._lines: collections.deque[str] = collections.deque()
        self._queued = 0
        self._closed = False
        self.dropped = 0
        self.written = 0
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def put(self, line: str) -> None:
        with self._cond:
            if self._closed:
                return
            if self._lines and self._queued + len(line) > self._limit:
                self.dropped += 1
                return
            self._lines.append(line)
            self._queued += len(line)
            self._cond.notify()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._lines and not self._closed:
                    self._cond.wait()
                if not self._lines:
                    return
                line = self._lines.popleft()
                self._queued -= len(line)
            self._write(line)  # may block for good: that is why we are a thread
            self.written += 1

    def pending(self) -> int:
        with self._cond:
            return len(self._lines)

    def close(self, stall: float) -> bool:
        """Stop taking lines and let the thread write out what is queued.
        Waits as long as lines keep going out; gives up once ``stall``
        seconds pass without one (a reader that has stopped reading).
        True when everything went out."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        seen, since = self.written, time.monotonic()
        while self._thread.is_alive():
            self._thread.join(0.05)
            if self.written != seen:
                seen, since = self.written, time.monotonic()
            elif time.monotonic() - since >= stall:
                return False
        return True


class _Terminated(BaseException):
    """Raised in the main thread by the SIGTERM/SIGBREAK handler to unwind
    the current wait. Carries the signal's name and the receipt label."""

    def __init__(self, which: str = "SIGTERM",
                 label: str = "terminated (SIGTERM)"):
        super().__init__(which)
        self.which = which
        self.label = label


def child_exit_code(returncode: int) -> int:
    """The exit code the leash reports for a child that exited on its own.

    POSIX: a negative returncode means "killed by signal N"; a shell says
    128+N, so do we. Windows has no signals: its returncode is the
    process's own 32-bit status (an NTSTATUS such as 0xC0000005 for an
    access violation), so 128-N would be nonsense there — it is passed
    through, clamped to 0-255 like a shell's $? (the raw value is kept in
    the receipt as child_returncode).
    """
    if returncode < 0:
        if not proctree.is_windows():
            return 128 - returncode
        returncode &= 0xFFFFFFFF  # a signed view of the 32-bit status
    return returncode if returncode <= 255 else 255


def _child_stderr():
    """Where the child's stderr goes: our own sys.stderr when it is a real
    file (so fd-level redirection follows it), else inherit fd 2. A
    StringIO stderr (redirect_stderr, pytest --capture=sys) has no fileno
    and would make Popen raise."""
    try:
        sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        return None
    return sys.stderr


def _say(text: str) -> None:
    """Write to stderr, never raising: the terminal can be gone by now (a
    SIGHUP means exactly that: EIO from the tty), and by this point the
    verdict is in the receipt file and the exit code -- losing the summary
    must not turn into a traceback."""
    try:
        # text may carry the agent's words (tool or model name, an error):
        # no terminal control or bidi character gets through
        sys.stderr.write(textsafe.safe(text, keep_newlines=True))
        sys.stderr.flush()
    except (OSError, ValueError, AttributeError):
        pass


def ask_on_terminal(text: str, timeout: float, cancelled) -> str | None:
    """Ask yes/no on the controlling terminal -- not stdin and stdout, which
    may be pipes. "yes", "no", "timeout", or None when there is no terminal
    (CI, a service, Windows). Gives up early when ``cancelled()``."""
    if os.name == "nt":
        return None
    try:
        import select
        tty = open("/dev/tty", "r+", encoding="utf-8", errors="replace")
    except (OSError, ImportError):
        return None
    with tty:
        try:
            # A leash running as a background job (`shortleash run … &`)
            # would be stopped by SIGTTIN/SIGTTOU the moment it used the
            # terminal: only the foreground job may ask.
            if os.tcgetpgrp(tty.fileno()) != os.getpgrp():
                return None
        except OSError:
            return None
        try:
            tty.write(text)
            tty.flush()
        except OSError:
            return None
        deadline = time.monotonic() + timeout
        while True:
            if cancelled():
                return "no"
            left = deadline - time.monotonic()
            if left <= 0:
                try:
                    tty.write("\n")
                    tty.flush()
                except OSError:
                    pass
                return "timeout"
            try:
                ready, _, _ = select.select([tty], [], [], min(0.2, left))
            except (OSError, ValueError):
                return None
            if ready:
                line = tty.readline()
                if not line:
                    return None  # the terminal went away
                return ("yes" if line.strip().lower() in ("y", "yes")
                        else "no")


def _fmt_secs(s: float) -> str:
    """12s, 3m05s, 2h04m: short and readable on one line."""
    if not math.isfinite(s) or s < 0:
        return "?"
    s = int(round(s))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def agent_name(argv0: str) -> str:
    """Basename of the agent binary in lower case, without a Windows
    executable suffix ('C:\\tools\\Claude.CMD' -> 'claude'), so history
    baselines, the receipt and the "is this claude?" test use the same key on
    every platform. Windows and macOS file systems are case-insensitive:
    `Claude` and `CLAUDE.EXE` start the very same program as `claude`."""
    name = os.path.basename(argv0.replace("\\", "/")).casefold()
    for suf in _EXE_SUFFIXES:
        if name.endswith(suf) and len(name) > len(suf):
            return name[: -len(suf)]
    return name


class Guard:
    def __init__(
        self,
        *,
        budget: float | None = None,
        max_spawns: int | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,
        grace_period: float = 5.0,
        pricing_table: pricing.PricingTable | None = None,
        receipt_path: str | None = None,
        quiet: bool = False,
        anomaly: float | None = None,
        profile: str = "",
        history_path: str | None = None,
        min_history: int = history_mod.MIN_HISTORY,
        redact_prompt: bool = False,
        max_repeats: int | None = None,
        idle_timeout: float | None = None,
        warn_at: tuple = DEFAULT_WARN_AT,
        receipt_md: str | None = None,
        ask_over: float | None = None,
        ask_timeout: float = DEFAULT_ASK_TIMEOUT,
        ask_fn=None,
        daily_budget: float | None = None,
        project_daily_budget: float | None = None,
        max_errors: int | None = None,
        loop_fuzzy: bool = False,
        ledger_project: str = "",
        ledger_id: str | None = None,
        chain_path: str | None = None,
        chain_key: bytes | None = None,
    ):
        self.budget = budget
        self.chain_path = chain_path
        self.chain_key = chain_key
        self._sentinel = None
        # --daily-budget / --project-daily-budget: caps over the spend of
        # every run and session on the machine, from the shared ledger.
        self.daily_budget = daily_budget
        self.project_daily_budget = project_daily_budget
        self.ledger_project = ledger_project
        self.ledger_id = ledger_id or f"run-{os.getpid()}-{time.time_ns()}"
        self._ledger_others = {"day": 0.0, "project": 0.0}
        self._ledger_checked = 0.0   # monotonic time of the last refresh
        self._ledger_failed = False
        self.ledger_info: dict | None = None  # receipt "ledger" field
        self.max_errors = max_errors
        self.loop_fuzzy = loop_fuzzy
        self._err_streak = 0
        self.max_repeats = max_repeats
        self.idle_timeout = idle_timeout
        # Fractions of --budget at which a one-line forecast is printed.
        self.warn_at = tuple(sorted(f for f in (warn_at or ()) if 0 < f < 1))
        self._warned_at: set = set()
        self.receipt_md = receipt_md
        # The approval gate: past ask_over the tree is paused and a human
        # is asked whether the run may go on (up to --budget).
        self.ask_over = ask_over
        self.ask_timeout = ask_timeout
        self._ask = ask_fn or ask_on_terminal
        self._paused = False
        self.approval: dict | None = None  # receipt "approval" field
        # Tool calls in order (fingerprints, see loops), for --max-repeats.
        # [call id, fingerprint, result digest or None], oldest first
        self._calls: collections.deque[list] = collections.deque(
            maxlen=loops.HISTORY)
        self._seen_calls: collections.OrderedDict[str, None] = \
            collections.OrderedDict()
        # model -> usage counted for messages of that model (per-message
        # pricing: a subagent on a dearer model is priced at its own rate)
        self._usage_by_model: dict[str, dict] = {}
        self._last_output = 0.0  # monotonic time of the agent's last line
        self.max_spawns = max_spawns
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.grace_period = grace_period
        if pricing_table is None:
            pricing_table = pricing.PricingTable(rates=dict(pricing.DEFAULT_PRICING))
        self.pricing_table = pricing_table
        self.receipt_path = receipt_path
        self.quiet = quiet
        self.anomaly = anomaly
        self.profile = profile
        self.history_path = history_path
        self.min_history = min_history
        self.redact_prompt = redact_prompt
        self._baseline: dict | None = None
        self._anomaly_armed: dict | None = None  # receipt "anomaly" field
        self.agent = ""

        self._lock = threading.Lock()
        self.usage = {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0}
        # message id -> the largest usage seen for it (de-duplication)
        self._seen_messages: collections.OrderedDict[str, dict] = \
            collections.OrderedDict()
        self._seen_spawns: set[str] = set()
        self.spawns = 0
        self.num_turns = 0
        self.model = ""
        self._price_notice_shown = False
        self.session_id = ""
        self.reported_cost: float | None = None
        # The usage totals of the agent's final `result` event, or None when
        # it gave none: checked against the caps once the run has ended.
        self.reported_usage: dict | None = None
        self.usage_events = 0
        self.agent_error = False
        self.agent_error_text = ""
        self.breached = False
        self.breach_reason: str | None = None
        # True: the leash itself ended the run (a live check, the watchdog,
        # a signal). False: the breach was only found after the run was
        # over (the final report). None: no breach.
        self.breach_live: bool | None = None
        self.interrupted_by: str | None = None  # "SIGINT", "SIGHUP", ...
        self._in_wait = False     # a signal may unwind the current wait
        self._finishing = False   # receipt time: a signal only kills, never unwinds
        self._pending_signal: tuple[str, str] | None = None  # recorded, not raised
        self.escaped = False
        self.echo = True
        self._pump: _EchoPump | None = None
        self.warnings: list[str] = []
        self.long_lines = 0
        self.proc: subprocess.Popen | None = None
        self.job = None
        self.started_at = 0.0

    # -- accounting -------------------------------------------------

    def _add_usage(self, obs: dict) -> None:
        # Trust boundary: usage comes from the child's own telemetry.
        # Clamp to >= 0 so a misbehaving child reporting negative usage
        # can never drive totals down and blind the caps.
        with self._lock:
            u = {k: max(0, obs["usage"].get(k, 0)) for k in self.usage}
            u["cache_write_1h"] = max(0, obs["usage"].get("cache_write_1h", 0))
            mid = obs.get("message_id") or ""
            prev = self._seen_messages.get(mid) if mid else None
            model = str(obs.get("model") or self.model)[:200]
            # (a model with a long-prompt tier is priced per request: the
            # first copy of a message decides, its later copies follow)
            model = prev["__key"] if prev else pricing.price_key(model, u)
            if (model not in self._usage_by_model
                    and len(self._usage_by_model) >= MAX_MODELS):
                # a child naming a new model on every message must not grow
                # this without bound: the rest is priced at the session's
                model = self.model
            per_model = self._usage_by_model.setdefault(
                model, {k: 0 for k in u})
            if prev is not None:
                # Same API response, next content block: usage repeats.
                # Count only growth (output tokens can still rise), never
                # the same tokens twice.
                for k in u:
                    grow = max(0, u[k] - prev[k])
                    if k in self.usage:
                        self.usage[k] += grow
                    per_model[k] += grow
                    prev[k] = max(prev[k], u[k])
                self._seen_messages.move_to_end(mid)
            else:
                for k in u:
                    if k in self.usage:
                        self.usage[k] += u[k]
                    per_model[k] += u[k]
                if mid:
                    self._seen_messages[mid] = dict(u, __key=model)
                    while len(self._seen_messages) > _MESSAGE_WINDOW:
                        self._seen_messages.popitem(last=False)
            spawn_ids = obs.get("spawn_ids")
            if spawn_ids is None:
                self.spawns += max(0, obs.get("spawns", 0))
            else:
                for sid in spawn_ids:
                    key = f"{mid}:{sid}" if sid.startswith("<no-id>") else sid
                    if key not in self._seen_spawns:
                        self._seen_spawns.add(key)
                        self.spawns += 1
            for cid, fp in obs.get("tool_calls") or ():
                key = f"{mid}:{cid}" if cid.startswith("<no-id>") else cid
                if key in self._seen_calls:
                    continue  # the same block, re-emitted
                self._seen_calls[key] = None
                while len(self._seen_calls) > _CALL_WINDOW:
                    self._seen_calls.popitem(last=False)
                self._calls.append([key, fp, None])
            if not obs.get("usage_unreadable"):
                # (an event whose usage block the leash cannot read is not
                # usage telemetry: it must not make a token cap look live)
                self.usage_events += 1

    def _add_results(self, results) -> None:
        """Attach each tool result's digest to its call (loop detection
        compares results too, when they are known)."""
        with self._lock:
            for tid, digest in results:
                for entry in reversed(self._calls):
                    if entry[0] == tid:
                        entry[2] = digest
                        break

    def _cost_by_model(self, by_model: dict) -> float:
        return sum(pricing.estimate_cost(m, u, self.pricing_table)
                   for m, u in by_model.items())

    def estimated_cost(self) -> float:
        """The live estimate: every message priced at its own model's rate
        (the session's model when the message names none)."""
        with self._lock:
            by_model = {m: dict(u) for m, u in self._usage_by_model.items()}
        return self._cost_by_model(by_model)

    def total_tokens(self) -> int:
        with self._lock:
            return sum(self.usage.values())

    @property
    def telemetry_seen(self) -> bool:
        """True once the child has reported any usage or a final cost."""
        with self._lock:
            return (self.usage_events > 0 or self.reported_cost is not None
                    or self.reported_usage is not None)

    def telemetry_caps(self) -> list[str]:
        """Caps that can only be enforced from the child's telemetry."""
        caps = []
        if self.budget is not None:
            caps.append("budget")
        if self.max_repeats is not None:
            caps.append("max_repeats")
        if self.max_errors is not None:
            caps.append("max_errors")
        if self.daily_budget is not None:
            caps.append("daily_budget")
        if self.project_daily_budget is not None:
            caps.append("project_daily_budget")
        if self.ask_over is not None:
            caps.append("ask_over")
        if self.max_tokens is not None:
            caps.append("max_tokens")
        if self.max_spawns is not None:
            caps.append("max_spawns")
        if self.anomaly is not None and self._baseline:
            caps.append("anomaly")
        return caps

    def cap_basis(self, cap: str) -> str | None:
        """What a requested telemetry cap can be enforced against in this
        run: "live" (per-message usage events arrived while it ran, so it
        could stop the run), "final" (only the agent's final report, which
        arrives when the run is over) or None (nothing at all)."""
        with self._lock:
            events = self.usage_events > 0
            has_cost = self.reported_cost is not None
            has_usage = self.reported_usage is not None
        if events:
            return "live"
        if cap in ("max_spawns", "max_repeats", "ask_over", "max_errors",
                   "daily_budget", "project_daily_budget"):
            return None  # only the per-message events list tool_use blocks
        if cap == "max_tokens":
            return "final" if has_usage else None
        return "final" if (has_cost or has_usage) else None  # budget, anomaly

    def _final_figures(self) -> dict:
        """The run's totals now that it is over: our live count topped up
        with the agent's final report (per field, the larger of the two).
        ``cost`` is the agent's own figure when it gave one, else the
        estimate from the final usage, else None (nothing was reported)."""
        with self._lock:
            live = dict(self.usage)
            reported = (dict(self.reported_usage)
                        if self.reported_usage is not None else None)
            reported_cost = self.reported_cost
            events = self.usage_events
            model = self.model
            by_model = {m: dict(u) for m, u in self._usage_by_model.items()}
        usage = dict(live)
        if reported is not None:
            usage = {k: max(live[k], reported.get(k, 0)) for k in live}
        # What the final report adds on top of the live count has no model
        # attached: it is priced at the session's model.
        extra = {k: usage[k] - live[k] for k in live}
        live_cost = self._cost_by_model(by_model)
        have_data = events > 0 or reported_cost is not None or reported is not None
        if reported_cost is not None:
            cost: float | None = reported_cost
        elif have_data:
            cost = live_cost + pricing.estimate_cost(model, extra,
                                                     self.pricing_table)
        else:
            cost = None
        return {
            "usage": usage,
            "tokens": sum(usage.values()),
            "cost": cost,
            "cost_reported": reported_cost is not None,
            "live_cost": live_cost,
            "live_tokens": sum(live.values()),
            "usage_events": events,
        }

    # -- breach checks ----------------------------------------------

    def _final_reason(self) -> str | None:
        """The run is over and no live check tripped: compare the agent's
        FINAL report with every cap. Anything it exceeds could not be
        stopped (it was already spent) but must not be called "within
        guardrails" either: it is a breach, found after the fact."""
        fig = self._final_figures()
        cost, tokens = fig["cost"], fig["tokens"]
        silent = ("no live usage events were seen, so nothing could be "
                  "stopped while it ran")
        if self.budget is not None and cost is not None and cost > self.budget:
            src = ("reported by the agent" if fig["cost_reported"]
                   else "estimated from its final usage report")
            late = (f"the live estimate was ${fig['live_cost']:.4f}, under "
                    f"the cap, so nothing was stopped"
                    if fig["usage_events"] else silent)
            return (f"budget exceeded after the fact: ${cost:.4f} {src} "
                    f"> ${self.budget:.2f} cap ({late})")
        if self.max_tokens is not None and tokens > self.max_tokens:
            late = (f"the live count was {fig['live_tokens']:,}, under the "
                    f"cap, so nothing was stopped"
                    if fig["usage_events"] else silent)
            return (f"token cap exceeded after the fact: {tokens:,} "
                    f"> {self.max_tokens:,} max ({late})")
        if self.anomaly is not None and self._baseline:
            b = self._baseline
            late = ("the live figures stayed under the limit, so nothing "
                    "was stopped" if fig["usage_events"] else silent)
            med_cost = b["median_cost"]
            if cost is not None and med_cost > 0 and cost > med_cost * self.anomaly:
                return (f"anomaly after the fact: ${cost:.4f} is "
                        f"{cost / med_cost:.1f}x the typical "
                        f"${med_cost:.4f} across {b['runs']} past runs "
                        f"({late})")
            med_toks = b["median_tokens"]
            if med_toks > 0 and tokens > med_toks * self.anomaly:
                return (f"anomaly after the fact: {tokens:,} tokens is "
                        f"{tokens / med_toks:.1f}x the typical "
                        f"{med_toks:,} across {b['runs']} past runs ({late})")
        return None

    def _check_caps(self) -> str | None:
        """Return a breach reason, or None if within guardrails."""
        if self.budget is not None and self.estimated_cost() > self.budget:
            return (
                f"budget exceeded: estimated ${self.estimated_cost():.4f} "
                f"> ${self.budget:.2f} cap"
            )
        reason = self._ledger_check()
        if reason:
            return reason
        if self.max_spawns is not None:
            with self._lock:
                spawns = self.spawns
            if spawns > self.max_spawns:
                return f"spawn cap exceeded: {spawns} subagents > {self.max_spawns} max"
        if self.max_tokens is not None and self.total_tokens() > self.max_tokens:
            return (
                f"token cap exceeded: {self.total_tokens():,} "
                f"> {self.max_tokens:,} max"
            )
        if self.max_repeats is not None:
            with self._lock:
                calls = [(fp, res) for _, fp, res in self._calls]
            block = loops.find_loop(calls, self.max_repeats)
            if block:
                return loops.describe(block, self.max_repeats)
        if self.max_errors is not None:
            with self._lock:
                streak = self._err_streak
            if streak >= self.max_errors:
                return (f"error streak: {streak} tool calls in a row failed "
                        f"(limit {self.max_errors}); the agent is not "
                        f"getting anywhere")
        if self.anomaly is not None and self._baseline:
            b = self._baseline
            cost = self.estimated_cost()
            med_cost = b["median_cost"]
            if med_cost > 0 and cost > med_cost * self.anomaly:
                return (
                    f"anomaly: estimated ${cost:.4f} is "
                    f"{cost / med_cost:.1f}x the typical ${med_cost:.4f} "
                    f"across {b['runs']} past runs"
                )
            toks = self.total_tokens()
            med_toks = b["median_tokens"]
            if med_toks > 0 and toks > med_toks * self.anomaly:
                return (
                    f"anomaly: {toks:,} tokens is "
                    f"{toks / med_toks:.1f}x the typical {med_toks:,} "
                    f"across {b['runs']} past runs"
                )
        return None

    def _ledger_check(self) -> str | None:
        """The machine-wide caps (--daily-budget, --project-daily-budget):
        this run's cost is appended to the shared ledger and added to what
        every other run and session spent today. The directory is re-read at
        most once a second; in between, the last total of the others is
        used with this run's live cost."""
        cost = self.estimated_cost()
        now = time.monotonic()
        if self.daily_budget is None and self.project_daily_budget is None:
            # No machine-wide cap on THIS run, but its spend still goes in
            # the ledger so a run that has one (and `shortleash spend`) can
            # see it. Best effort; at most every 5 seconds.
            if now - self._ledger_checked >= 5.0 and self.ledger_project:
                self._ledger_checked = now
                try:
                    ledger.record(self.ledger_id, cost, self.ledger_project)
                except OSError:
                    pass
            return None
        if now - self._ledger_checked >= 1.0:
            self._ledger_checked = now
            try:
                ledger.record(self.ledger_id, cost, self.ledger_project)
                self._ledger_others["day"] = ledger.today_spend(
                    exclude=self.ledger_id)
                self._ledger_others["project"] = ledger.today_spend(
                    project=self.ledger_project, exclude=self.ledger_id)
            except OSError as e:
                if not self._ledger_failed:
                    self._ledger_failed = True
                    with self._lock:
                        self.warnings.append(
                            f"the spend ledger could not be used mid-run "
                            f"({e.strerror or e}): the daily caps use the "
                            f"last totals read")
        day = self._ledger_others["day"] + cost
        proj = self._ledger_others["project"] + cost
        self.ledger_info = {
            "day_spend_usd": round(day, 6),
            "project_spend_usd": round(proj, 6),
            "daily_budget_usd": self.daily_budget,
            "project_daily_budget_usd": self.project_daily_budget,
        }
        if self.daily_budget is not None and day > self.daily_budget:
            return (f"daily budget exceeded: ${day:.4f} spent today by all "
                    f"runs and sessions on this machine > "
                    f"${self.daily_budget:.2f} cap (this run: ${cost:.4f})")
        if (self.project_daily_budget is not None
                and proj > self.project_daily_budget):
            return (f"project daily budget exceeded: ${proj:.4f} spent today "
                    f"in this project > ${self.project_daily_budget:.2f} cap "
                    f"(this run: ${cost:.4f})")
        return None

    def _trip(self, reason: str) -> None:
        with self._lock:
            if self.breached:
                return
            self.breached = True
            self.breach_reason = reason
            self.breach_live = True
        self._kill_tree()

    # -- process control --------------------------------------------

    def _kill_tree(self) -> None:
        proc = self.proc
        if proc is None:
            return
        proctree.kill_tree(proc, grace=self.grace_period, job=self.job)
        self._note_detached()

    def _note_detached(self) -> None:
        n = proctree.detached_killed
        if n:
            note = (f"{n} process(es) that had detached from the agent's "
                    f"process group (own session) were found by ancestry "
                    f"and killed with it")
            with self._lock:
                if note not in self.warnings:
                    self.warnings.append(note)

    # -- monitor -----------------------------------------------------

    def _echo_line(self, line: str) -> None:
        """Pass one child line through to our stdout. When stdout is gone
        (closed pipe, `| head -1`) stop echoing but keep parsing: the
        caps must hold whether or not anyone is watching."""
        if not self.echo:
            return
        try:
            out = sys.stdout
            out.write(line)
            out.flush()
        except (OSError, ValueError, AttributeError):
            self.echo = False
            self.warnings.append(
                "stdout closed while the agent was running; its output was "
                "no longer echoed (telemetry parsing continued)")
            self._silence_stdout()

    @staticmethod
    def _silence_stdout() -> None:
        """Point fd 1 at the null device so the interpreter's own flush at
        exit cannot fail with another BrokenPipeError."""
        try:
            fd = sys.stdout.fileno()
        except (AttributeError, OSError, ValueError):
            return
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, fd)
            os.close(devnull)
        except OSError:
            pass

    def _monitor_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        stream = self.proc.stdout
        while True:
            line = stream.readline(MAX_LINE_CHARS)
            if not line:
                break
            self._last_output = time.monotonic()
            if len(line) >= MAX_LINE_CHARS and not line.endswith("\n"):
                # an endless line (no newline in sight): never hold it, it
                # is not telemetry. Pass it on in pieces and skip the rest.
                if self._pump is not None and self.echo:
                    self._pump.put(line)
                self._skip_rest_of_line(stream)
                continue
            # Hand the line to the echo thread first (it never waits), then
            # parse: nothing about our stdout may delay a cap check.
            pump = self._pump
            if pump is not None and self.echo:
                pump.put(line)
            try:
                # Trust boundary: the child is untrusted. Lines that are not
                # JSON objects (warnings, entrypoint chatter, plain text) are
                # NOT telemetry and are ignored — events.parse_line returns
                # None for them. A line that IS a telemetry event but whose
                # fields are malformed (a numeric field that isn't numeric,
                # e.g. "input_tokens": "abc" raising ValueError) fails
                # closed: the run is tripped immediately. Letting the
                # exception escape would kill this thread and leave the
                # supervisor blocked on proc.wait() forever.
                obs = events.parse_line(line, self.loop_fuzzy)
                if obs is not None:
                    obs = self._handle_obs(obs)
            except Exception as e:
                self._trip(
                    f"malformed telemetry: unparseable stream-json line "
                    f"({type(e).__name__}: {e}); failing closed"
                )
                break
            if self.breached:
                break

    def _skip_rest_of_line(self, stream) -> None:
        with self._lock:
            self.long_lines += 1
            note = (f"{self.long_lines} line(s) of the agent's output were "
                    f"longer than {MAX_LINE_CHARS // (1 << 20)} million "
                    f"characters and were not parsed (they hold no usable "
                    f"telemetry)")
            self.warnings = [w for w in self.warnings
                             if "were not parsed (they hold" not in w]
            self.warnings.append(note)
        while True:
            rest = stream.readline(MAX_LINE_CHARS)
            self._last_output = time.monotonic()
            if not rest or rest.endswith("\n"):
                return
            if self.breached:
                return
            if self._pump is not None and self.echo:
                self._pump.put(rest)

    def _handle_obs(self, obs: dict) -> dict:
        """Process one parsed observation. Returns the obs; trips on breach."""
        kind = obs["kind"]
        if obs.get("usage_unreadable"):
            self._note_unreadable_usage(obs["usage_unreadable"])
        if kind == "init":
            with self._lock:
                self.model = obs.get("model") or self.model
                self.session_id = obs.get("session_id") or self.session_id
            self._price_notice()
        elif kind == "usage":
            self._add_usage(obs)
            if obs.get("model"):
                self._price_notice(obs["model"])
            reason = self._check_caps()
            if reason:
                self._trip(reason)
            else:
                self._forecast()
                if (self.ask_over is not None and self.approval is None
                        and self.estimated_cost() > self.ask_over):
                    self._gate()
        elif kind == "tool_results":
            self._add_results(obs["results"])
            with self._lock:
                for failed in obs.get("errors") or []:
                    self._err_streak = self._err_streak + 1 if failed else 0
            if self.max_repeats is not None or self.max_errors is not None:
                reason = self._check_caps()
                if reason:
                    self._trip(reason)
        elif kind == "result":
            cost = None
            if obs.get("cost_usd") is not None:
                cost = float(obs["cost_usd"])  # TypeError/ValueError: fail closed
                if not math.isfinite(cost):
                    # inf / NaN would slip past every comparison (and max(0.0,
                    # nan) is 0.0): never accept a figure that cannot be
                    # compared with a cap.
                    raise ValueError("total_cost_usd is not a finite number")
            with self._lock:
                if cost is not None:
                    # Child-reported cost: clamp to >= 0 for the same
                    # reason as usage (see _add_usage).
                    self.reported_cost = max(0.0, cost)
                if obs.get("usage") is not None:
                    self.reported_usage = {k: max(0, int(v)) for k, v
                                           in obs["usage"].items()}
                self.num_turns = obs.get("num_turns") or self.num_turns
                if obs.get("session_id"):
                    self.session_id = obs["session_id"]
                if obs.get("is_error"):
                    self.agent_error = True
                    self.agent_error_text = (obs.get("error_text")
                                             or obs.get("subtype") or "")
        return obs

    def _note_unreadable_usage(self, names: list[str]) -> None:
        """Say, once, that a usage block was ignored and why."""
        note = (f"usage report ignored: its fields ({', '.join(names)}) "
                f"include none of {', '.join(events.TOKEN_FIELDS)}, so no "
                f"token count was read from it and a cap that needs one "
                f"could not be checked")
        with self._lock:
            if note not in self.warnings:
                self.warnings.append(note)

    def _watchdog(self) -> None:
        """--timeout (wall clock) and --idle-timeout (no output line for
        that long): both enforced from here, whatever the agent reports."""
        deadline = (None if self.timeout is None
                    else self.started_at + self.timeout)
        tick = min(0.5, self.idle_timeout / 4) if self.idle_timeout else 0.5
        while True:
            proc = self.proc
            if proc is None or proc.poll() is not None or self.breached:
                return
            try:
                stop = halt_mod.status()
            except Exception:  # noqa: BLE001 -- never let this thread die
                stop = None
            if stop:
                self._trip(f"{halt_mod.describe(stop)} (shortleash halt)")
                return
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                self._trip(
                    f"time limit exceeded: {self.timeout:.0f}s wall clock"
                )
                return
            if self.idle_timeout is not None and not self._paused:
                quiet = now - max(self._last_output, self.started_at)
                if quiet >= self.idle_timeout:
                    self._trip(
                        f"stuck: no output from the agent for "
                        f"{quiet:.0f}s (--idle-timeout {self.idle_timeout:g}s)")
                    return
            time.sleep(tick)

    # -- approval gate ----------------------------------------------------

    def _gate(self) -> None:
        """The live estimate crossed --ask-over: pause the agent's whole
        tree, ask a human, and either let it run on (up to --budget) or stop
        it. No terminal, no answer in time, or a platform that cannot pause
        the tree: the run is stopped -- the gate fails closed."""
        cost = self.estimated_cost()
        what = (f"estimated ${cost:.4f} > ${self.ask_over:.2f} approval "
                f"threshold (--ask-over)")
        self.approval = {"threshold_usd": self.ask_over,
                         "cost_at_ask_usd": round(cost, 6),
                         "answer": None, "waited_s": 0.0}
        if not proctree.can_pause():
            self.approval["answer"] = "unavailable"
            self._trip(f"approval needed: {what}; this platform cannot pause "
                       f"the agent while asking, so the run was stopped")
            return
        if not proctree.pause_tree(self.proc):
            return  # the group is gone: the run is ending anyway
        self._paused = True
        asked = time.monotonic()
        cap = (f"up to the ${self.budget:.2f} budget" if self.budget is not None
               else "with no budget cap")
        text = (f"\n[shortleash] APPROVAL NEEDED: {what}, after "
                f"{_fmt_secs(asked - self.started_at)}. The agent is paused.\n"
                f"[shortleash] Let it continue {cap}? [y/N] "
                f"(no answer in {_fmt_secs(self.ask_timeout)} = stop) ")
        try:
            answer = self._ask(text, self.ask_timeout, lambda: self.breached)
        except Exception as e:  # a broken prompt must not leave it paused
            answer = None
            self.warnings.append(f"the approval prompt failed: "
                                 f"{type(e).__name__}: {e}")
        self.approval["waited_s"] = round(time.monotonic() - asked, 2)
        self.approval["answer"] = answer or "no terminal"
        if self.breached:
            return  # stopped meanwhile (timeout, signal): already killed
        if answer == "yes":
            self._last_output = time.monotonic()
            self._paused = False
            proctree.resume_tree(self.proc)
            _say(f"[shortleash] approved: continuing {cap}\n")
            return
        if answer == "no":
            why = "a human refused to let it continue"
        elif answer == "timeout":
            why = f"no answer within {_fmt_secs(self.ask_timeout)}"
        else:
            why = "there was no terminal to ask on (the gate fails closed)"
        self._trip(f"approval refused: {what}; {why}")

    # -- forecast -------------------------------------------------------

    def _forecast(self) -> None:
        """Print one line the first time the live estimate crosses each
        --warn-at fraction of --budget: what is spent, how fast, and when
        the cap will be reached at this rate."""
        if self.budget is None or self.budget <= 0 or self.quiet:
            return
        cost = self.estimated_cost()
        crossed = [f for f in self.warn_at
                   if cost >= f * self.budget and f not in self._warned_at]
        if not crossed:
            return
        self._warned_at.update(crossed)
        elapsed = max(1e-6, time.monotonic() - self.started_at)
        rate = cost / elapsed * 60.0
        left = self.budget - cost
        eta = (f"at this rate the cap is reached in ~{_fmt_secs(left / rate * 60.0)}"
               if rate > 0 else "no spend rate yet")
        _say(f"[shortleash] {max(crossed):.0%} of budget used: "
             f"${cost:.4f} of ${self.budget:g} after {_fmt_secs(elapsed)} "
             f"(${rate:.4f}/min); {eta}\n")

    # -- escaped children ---------------------------------------------

    def _join_monitor(self, monitor: threading.Thread, timeout: float) -> bool:
        """Wait up to ``timeout`` for the monitor thread, in 0.5 s slices.
        Returns True when the thread has ended.

        A signal that arrives meanwhile is only RECORDED by the handler
        (_pending_signal) and raised here, between slices: a handler that
        raises inside Thread.join() trips a CPython 3.11 bug
        (_wait_for_tstate_lock releases the still-running thread's state
        lock and marks it stopped, so is_alive() lies — closing the pipe
        then deadlocks against the reader). The slices also keep Windows,
        whose waits cannot be interrupted, responsive."""
        deadline = time.monotonic() + max(0.0, timeout)
        while monitor.is_alive():
            pending = self._pending_signal
            if pending is not None and not self._finishing:
                self._pending_signal = None
                raise _Terminated(*pending)
            left = deadline - time.monotonic()
            if left <= 0:
                break
            monitor.join(timeout=min(0.5, left))
        return not monitor.is_alive()

    def _reap_stragglers(self, monitor: threading.Thread) -> None:
        """Called after the child exited. If the monitor is still blocked,
        a grandchild inherited our stdout pipe and is still running: kill
        the child's process group and give the pipe one more grace period
        to close. Never block on it beyond that. A signal to the leash in
        this window unwinds to run(), which kills what is left at once."""
        if self._join_monitor(monitor, self.grace_period):
            return
        self.escaped = True
        self._in_wait = True  # the kill's grace sleep may be unwound
        try:
            killed = proctree.kill_tree(self.proc, grace=self.grace_period,
                                        child_exited=True, job=self.job)
        finally:
            self._in_wait = False
        self._note_detached()
        still_open = not self._join_monitor(monitor, self.grace_period)
        if still_open:
            self.warnings.append(
                "escaped child process(es) still hold the output pipe open "
                "after the kill (detached from the process group?) — "
                "the leash stopped waiting for them")
        elif killed:
            self.warnings.append(
                "the command left child process(es) running after it "
                "exited; they were killed with the process tree")
        else:
            self.warnings.append(
                "the command left child process(es) running after it "
                "exited; they ended on their own during the grace period")

    # -- signals -------------------------------------------------------

    @staticmethod
    def _signal_label(signum) -> tuple[str, str]:
        """("SIGINT", "interrupted (Ctrl-C)") or ("SIGTERM"/"SIGBREAK",
        "terminated (SIGTERM)")."""
        if signum == getattr(signal, "SIGINT", None):
            return "SIGINT", "interrupted (Ctrl-C)"
        try:
            name = signal.Signals(signum).name
        except (ValueError, AttributeError):
            name = "SIGTERM"
        return name, f"terminated ({name})"

    def _on_signal(self, signum, frame):
        """Ctrl-C (SIGINT), SIGTERM, SIGHUP, SIGQUIT and, on Windows,
        Ctrl-Break to the leash.

        Inside the child wait (or a kill's grace sleep) the signal unwinds
        that wait so run() handles it in one place: Ctrl-C as
        KeyboardInterrupt, like Python's default handler would. Past the
        point of no return — the receipt is being built and written, a
        matter of milliseconds — it only kills whatever is left, without
        grace, and lets the write finish: the receipt is the whole point.
        """
        which, label = self._signal_label(signum)
        if self._finishing:
            self.grace_period = 0.0
            self._kill_tree()
            return
        if self._in_wait:
            if which == "SIGINT":
                raise KeyboardInterrupt()
            raise _Terminated(which, label)
        # Anywhere else (a Thread.join in the straggler window, the gap
        # between launch and the first wait): never raise from here — see
        # _join_monitor — just record it; the waits poll for it.
        if self._pending_signal is None:
            self._pending_signal = (which, label)

    def _install_handlers(self) -> list:
        """Route SIGINT, SIGTERM, SIGHUP, SIGQUIT (and SIGBREAK) -- those
        that exist on this platform -- through _on_signal. Only the main
        thread may set handlers; elsewhere
        (Guard.run in a worker thread) the default actions stand. A signal
        the parent set to be ignored stays ignored. Returns what to pass to
        _restore_handlers()."""
        previous = []
        if threading.current_thread() is not threading.main_thread():
            return previous
        for name in SIGNAL_EXIT_CODES:
            signum = getattr(signal, name, None)
            if signum is None:
                continue
            try:
                if signal.getsignal(signum) is signal.SIG_IGN:
                    continue
                previous.append((signum, signal.signal(signum, self._on_signal)))
            except (ValueError, OSError, AttributeError):
                pass
        return previous

    @staticmethod
    def _restore_handlers(previous: list) -> None:
        for signum, handler in previous:
            try:
                signal.signal(signum, handler)
            except (ValueError, OSError, AttributeError):
                pass

    def _wait_child(self) -> int | None:
        """Wait for the child, handling Ctrl-C and SIGTERM to the leash.

        Polls with a short timeout rather than wait() alone: on Windows an
        indefinite WaitForSingleObject is not interruptible, so Ctrl-C
        would only be noticed once the child exited on its own. After a
        kill the wait is bounded; None means the tree would not die.
        """
        proc = self.proc
        assert proc is not None
        deadline: float | None = None
        while True:
            if deadline is not None and time.monotonic() > deadline:
                self.warnings.append(
                    "the agent process did not exit after the kill; the "
                    "leash stopped waiting for it")
                return None
            pending, self._pending_signal = self._pending_signal, None
            if pending is not None:  # arrived between launch and this wait
                self._interrupt(*pending)
                if deadline is None:
                    deadline = time.monotonic() + self.grace_period + 10.0
            self._in_wait = True
            try:
                return proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                continue
            except KeyboardInterrupt:
                self._interrupt("SIGINT", "interrupted (Ctrl-C)")
            except _Terminated as t:
                self._interrupt(t.which, t.label)
            finally:
                self._in_wait = False
            if deadline is None:
                deadline = time.monotonic() + self.grace_period + 10.0

    def _interrupt(self, which: str, reason: str) -> None:
        """The leash was signalled: trip, kill the tree, keep waiting. A
        second Ctrl-C during the grace period force-kills right away."""
        if self.interrupted_by is None:
            self.interrupted_by = which
        try:
            self._trip(f"{reason}: the leash was signalled and killed the "
                       f"agent's process tree")
        except (KeyboardInterrupt, _Terminated):
            self.grace_period = 0.0
            self._kill_tree()

    def _late_interrupt(self, which: str, label: str,
                        monitor: threading.Thread) -> None:
        """The leash was signalled outside the child wait — typically in
        the straggler window: the child has exited but something it spawned
        still holds our stdout pipe, and we were waiting for it (up to two
        grace periods). No more grace: whatever is left of the tree is
        killed outright, and the receipt still gets written (130 / 143).
        (This used to be a KeyboardInterrupt traceback out of monitor.join,
        or a silent death from SIGTERM: no receipt, stragglers running.)"""
        # From here on a further signal only kills, never unwinds: the
        # receipt is about to be written.
        self._finishing = True
        if self.interrupted_by is None:
            self.interrupted_by = which
        child_exited = self.proc is not None and self.proc.poll() is not None
        with self._lock:
            if not self.breached:
                self.breached = True
                self.breach_live = True
                if child_exited:
                    self.breach_reason = (
                        f"{label}: the leash was signalled after the command "
                        f"exited and killed the process(es) it left running")
                else:
                    self.breach_reason = (
                        f"{label}: the leash was signalled and killed the "
                        f"agent's process tree")
        self.grace_period = 0.0
        if monitor.is_alive():
            self.escaped = self.escaped or child_exited
        self._kill_tree()
        if self.proc is not None and not child_exited:
            try:
                self.proc.wait(timeout=5.0)
            except (subprocess.TimeoutExpired, OSError):
                pass
        # The kill closes the pipe unless a grandchild detached into its
        # own session; give the monitor a moment, never more.
        if not self._join_monitor(monitor, 1.0):
            self.warnings.append(
                "escaped child process(es) still hold the output pipe open "
                "after the kill (detached from the process group?) — "
                "the leash stopped waiting for them")
        elif self.escaped:
            self.warnings.append(
                "the command left child process(es) running after it "
                "exited; they were killed with the process tree")

    # -- main ---------------------------------------------------------

    def run(self, argv: list[str]) -> int:
        wall_start = time.time()
        # Monotonic clock for the watchdog (immune to wall-clock jumps).
        self.started_at = time.monotonic()
        self.agent = agent_name(argv[0]) if argv else ""
        if self.anomaly is not None:
            self._baseline = history_mod.baseline(
                self.agent, profile=self.profile,
                path=self.history_path, min_runs=self.min_history,
                warnings=self.warnings)
            runs = (self._baseline["runs"] if self._baseline else
                    history_mod.count_runs(self.agent, profile=self.profile,
                                           path=self.history_path))
            self._anomaly_armed = {
                "armed": bool(self._baseline), "runs": runs,
                "min_runs": self.min_history, "multiplier": self.anomaly}
            if not self._baseline:
                # Say so up front: an un-armed anomaly cap enforces
                # nothing, and the receipt must not imply otherwise.
                self.warnings.append(
                    f"anomaly mode not armed ({runs} of {self.min_history} "
                    f"past runs recorded for "
                    f"{self.profile or self.agent or 'this agent'}) — only "
                    f"the static caps apply to this run")
        stale = pricing.stale_note(self.pricing_table.as_of)
        if stale:
            self.warnings.append(stale)
            if not self.quiet:
                _say(f"[shortleash] warning: {stale}\n")
        self.proc = None
        self.job = None
        # Resolve the executable ourselves (PATHEXT shims on Windows) and
        # never hand prompt text to cmd.exe through a .cmd shim.
        try:
            cmd = launch.resolve_command(argv)
        except launch.LaunchError as e:
            sys.stderr.write(f"shortleash: error: {e}\n")
            sys.stderr.flush()
            return 2
        # The receipt is the whole point of the run: make sure it CAN be
        # written before anything is spent, instead of a FileNotFoundError
        # traceback after the agent finished.
        if self.receipt_path:
            try:
                receipt_mod.prepare_receipt_path(self.receipt_path)
            except OSError as e:
                sys.stderr.write(
                    f"shortleash: error: cannot write the receipt to "
                    f"{self.receipt_path}: {e.strerror or e}\n")
                sys.stderr.flush()
                return 2
        if self.chain_path:
            try:
                chain_mod.prepare(self.chain_path)
            except OSError as e:
                _say(f"shortleash: error: cannot extend the receipt chain "
                     f"{self.chain_path}: {e.strerror or e}\n")
                return 2
        if self.receipt_md:
            try:
                receipt_mod.prepare_receipt_path(self.receipt_md)
            except OSError as e:
                _say(f"shortleash: error: cannot write the markdown receipt "
                     f"to {self.receipt_md}: {e.strerror or e}\n")
                return 2
        # The handlers are installed BEFORE the agent exists and stay
        # installed until the receipt is written and the run recorded: a
        # signal in the straggler window (child gone, a grandchild still
        # holding the pipe) used to find no handler (SIGTERM: silent death)
        # or Python's default one (Ctrl-C: traceback out of monitor.join),
        # and one in the instant after launch killed the leash with the
        # agent already running -- no receipt, nobody watching. A signal
        # that arrives before the first wait is only recorded (see
        # _wait_child) and acted on there.
        previous = self._install_handlers()
        self._sentinel = None
        proctree.set_subreaper()
        # started before the agent: a process start takes a few ms that the
        # agent's first lines should not wait for
        self._sentinel = proctree.start_sentinel()
        try:
            try:
                self.proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=_child_stderr(),
                    # The agent streams UTF-8 JSON; never decode it with the
                    # console code page (cp1252) and never die on a bad byte.
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    **proctree.popen_kwargs(),
                    **proctree.parent_death_kwargs(),
                )
            except FileNotFoundError:
                # Clean error, exit 2 — no traceback, no receipt (no run
                # happened).
                sys.stderr.write(
                    f"shortleash: error: command not found: "
                    f"{argv[0] if argv else ''}\n")
                sys.stderr.flush()
                return 2
            except OSError as e:
                # It is there but cannot be started: a directory, no execute
                # permission, not an executable format, a path through a
                # file... Say so in one line and exit 126 like a shell --
                # not a traceback and exit 1, which would read as "the
                # agent failed". No run happened, so no receipt.
                _say(f"shortleash: error: cannot start "
                     f"{argv[0] if argv else ''}: {e.strerror or e}\n")
                return CANNOT_START_EXIT_CODE
            # Windows: the Job Object is what lets us kill grandchildren
            # whose parent already exited (None elsewhere, or if it could
            # not be set up -- then taskkill is the fallback).
            self.job = proctree.attach_job(self.proc)
            proctree.note_agent(self.proc.pid)
            self._pump = _EchoPump(self._echo_line)
            monitor = threading.Thread(target=self._monitor_stdout, daemon=True)
            monitor.start()
            watchdog = threading.Thread(target=self._watchdog, daemon=True)
            watchdog.start()
            if self._sentinel is not None:
                self._sentinel.attach(self.proc.pid)
            try:
                exit_code = self._wait_child()
                self._reap_stragglers(monitor)
            except (KeyboardInterrupt, _Terminated) as e:
                which, label = ((e.which, e.label) if isinstance(e, _Terminated)
                                else ("SIGINT", "interrupted (Ctrl-C)"))
                self._late_interrupt(which, label, monitor)
                exit_code = self.proc.poll()
            self._finishing = True
            return self._finish(argv, wall_start, exit_code, monitor)
        finally:
            if self._sentinel is not None:
                self._sentinel.done()
                self._sentinel = None
            proctree.clear_subreaper()
            self._restore_handlers(previous)

    def _unpriced_models(self) -> list[str]:
        """Models that usage was counted for but no table entry names."""
        with self._lock:
            models = [m for m, u in self._usage_by_model.items()
                      if any(u.values())]
        return [m for m in models
                if pricing.match(m, self.pricing_table)[0] == "default"]

    def price_assumed(self) -> bool:
        """True when the live estimate behind the caps had to assume a
        rate: usage was priced, but no entry of the table names its model."""
        return bool(self._unpriced_models())

    def _price_assumption_text(self, model: str | None = None) -> str:
        if model is None:
            unpriced = self._unpriced_models()
            model = unpriced[0] if unpriced else self.model
        rate = pricing.match(model, self.pricing_table)[1]
        who = f"model {model!r}" if model else "the model (the agent did not name one)"
        return (f"{who} is not in the pricing table: the estimate behind "
                f"the caps assumed the fallback rate "
                f"${rate[0]:g} / ${rate[1]:g} per 1M tokens in / out -- "
                f"check it, or add the model with --pricing FILE")

    def _price_notice(self, model: str | None = None) -> None:
        """Say once, as soon as a model is known, that its price is a
        guess (the receipt repeats it)."""
        if self._price_notice_shown or self.quiet:
            return
        model = self.model if model is None else model
        if pricing.match(model, self.pricing_table)[0] == "default":
            self._price_notice_shown = True
            _say(f"[shortleash] warning: "
                 f"{self._price_assumption_text(model)}\n")

    def _drain_echo(self) -> None:
        """Let the echo thread write out what is queued, but never wait
        long: a reader of our stdout that has stalled is not worth the
        receipt. What could not be echoed is counted in a warning."""
        pump, self._pump = self._pump, None
        if pump is None:
            return
        done = pump.close(ECHO_STALL_SECONDS)
        lost = pump.dropped + (0 if done else pump.pending())
        if lost:
            self.warnings.append(
                f"the reader of our stdout was not keeping up: {lost} line(s) "
                f"of the agent's output were not echoed (the caps were "
                f"checked on every line regardless)")
        if not done:
            self._abandon_stdout()

    @staticmethod
    def _abandon_stdout() -> None:
        """The echo thread is stuck inside a write to our stdout: the reader
        has stopped reading. Interpreter shutdown flushes sys.stdout and
        would wait for the buffer lock that thread holds, then abort with a
        fatal error -- and the exit code would be lost. Point sys.stdout at
        the null device so that last flush finds a free object (the stuck
        write keeps the original alive; what it was writing is lost, and the
        receipt says so)."""
        try:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        except OSError:
            pass

    def _finish(self, argv: list[str], wall_start: float,
                exit_code: int | None, monitor: threading.Thread) -> int:
        """Close up, build and write the receipt, record the run, print the
        summary. Runs with every signal reduced to "kill what is left"."""
        if not monitor.is_alive():
            # Only close the pipe once the reader is done: closing a
            # buffered reader while another thread is blocked in read()
            # waits for that thread's lock — forever, if a detached
            # grandchild keeps the pipe open.
            try:
                if self.proc.stdout:
                    self.proc.stdout.close()
            except Exception:
                pass
        # Closing a kill-on-close job ends anything still inside it.
        proctree.close_job(self.job)
        ended_at = time.time()  # the run's end, not the time spent echoing
        self._drain_echo()

        # The run is over. What the live checks did not catch, the agent's
        # own final report may still show: compare it with every cap
        # before anything is claimed (see _final_reason).
        if not self.breached:
            reason = self._final_reason()
            if reason:
                with self._lock:
                    self.breached = True
                    self.breach_reason = reason
                    self.breach_live = False

        fig = self._final_figures()
        telemetry = self.telemetry_seen
        requested = self.telemetry_caps()
        basis = {cap: self.cap_basis(cap) for cap in requested}
        enforced = (["timeout"] if self.timeout is not None else []) + (
            ["idle_timeout"] if self.idle_timeout is not None else []) + [
            cap for cap in requested if basis[cap]]
        not_enforced = [cap for cap in requested if not basis[cap]]
        # Could the cap have stopped the run while it ran? The wall-clock
        # limit always could; a telemetry cap only with per-message events.
        enforced_live = {cap: cap in ("timeout", "idle_timeout")
                         or basis.get(cap) == "live" for cap in enforced}
        assumed = self.price_assumed()
        if assumed:
            for m in self._unpriced_models():
                self.warnings.append(self._price_assumption_text(m))
        after_only = [cap for cap in requested if basis[cap] == "final"]
        if after_only and not self.breached:
            self.warnings.append(
                f"checked only after the run ended, not live: "
                f"{', '.join(after_only)} (the agent sent no per-message "
                f"usage events, so nothing but its final report was there "
                f"to check, and these caps could not have stopped the run "
                f"while it was going)")

        child_returncode = exit_code
        if exit_code is None:
            exit_code = BREACH_EXIT_CODE  # the tree would not die (warned)
        else:
            exit_code = child_exit_code(exit_code)
        hint = None
        if self.breached:
            if self.interrupted_by is not None:
                exit_code = SIGNAL_EXIT_CODES.get(self.interrupted_by,
                                                  TERMINATED_EXIT_CODE)
            else:
                exit_code = BREACH_EXIT_CODE
            if (self.breach_reason or "").startswith("anomaly"):
                hint = ANOMALY_HINT if self.breach_live else ANOMALY_HINT_AFTER
        elif self.agent_error and exit_code == 0:
            # The agent said the run failed even though it exited 0.
            exit_code = AGENT_ERROR_EXIT_CODE
        elif not_enforced and exit_code == 0:
            # The child succeeded, but a cap the user asked for was never
            # checked against anything: say so in the exit code.
            exit_code = NO_TELEMETRY_EXIT_CODE

        cost_estimated = self.reported_cost is None
        cost: float | None = fig["cost"] if telemetry else None

        rec = receipt_mod.build_receipt(
            command=argv,
            started_at=wall_start,
            ended_at=ended_at,
            breached=self.breached,
            breach_reason=self.breach_reason,
            cost_usd=cost,
            cost_estimated=cost_estimated,
            usage=fig["usage"],
            num_turns=self.num_turns,
            spawns=self.spawns,
            exit_code=exit_code,
            model=self.model,
            session_id=self.session_id,
            agent=self.agent,
            profile=self.profile,
            baseline=self._baseline,
            telemetry_seen=telemetry,
            usage_events=self.usage_events,
            enforced=enforced,
            not_enforced=not_enforced,
            enforced_live=enforced_live,
            breach_live=self.breach_live,
            price_assumed=assumed,
            pricing={"as_of": self.pricing_table.as_of,
                     "source": self.pricing_table.source},
            warnings=list(self.warnings),
            redact_prompt=self.redact_prompt,
            agent_error=self.agent_error,
            agent_error_text=self.agent_error_text,
            hint=hint,
            child_returncode=child_returncode,
            anomaly_armed=self._anomaly_armed,
            models=self._model_breakdown(),
            budget=self.budget,
            approval=self.approval,
            ledger_info=self.ledger_info,
        )
        # leave the true final figure in the ledger for the next run
        try:
            if rec.get("cost_usd") is not None and self.ledger_project:
                ledger.record(self.ledger_id, rec["cost_usd"],
                              self.ledger_project)
        except OSError:
            pass
        show = not self.quiet
        # Learn from every run that produced telemetry (breached runs are
        # excluded from baselines; telemetry-less runs say nothing about
        # what a normal run costs, so they are not recorded at all). Before
        # the receipt is written, so that a history that cannot be written
        # is a warning IN the receipt, not silence.
        if telemetry:
            try:
                history_mod.record(rec, self.history_path)
            except OSError as e:
                note = (f"this run could not be recorded in the history "
                        f"({e.strerror or e}): anomaly baselines will not "
                        f"learn from it")
                self.warnings.append(note)
                rec["warnings"].append(note)
        if self.receipt_path:
            try:
                receipt_mod.write_receipt(rec, self.receipt_path)
            except OSError as e:
                # The directory was checked before launch, but the disk can
                # still say no (full, removed, permissions changed): never
                # a traceback after a run that already spent money — warn,
                # and print the summary even under --quiet so nothing is
                # lost.
                note = (f"receipt could not be written to {self.receipt_path}: "
                        f"{e.strerror or e}")
                self.warnings.append(note)
                rec["warnings"].append(note)
                _say(f"shortleash: warning: {note}\n")
                show = True
        if self.receipt_md:
            try:
                receipt_mod.append_markdown(rec, self.receipt_md)
            except OSError as e:
                note = (f"markdown receipt could not be written to "
                        f"{self.receipt_md}: {e.strerror or e}")
                self.warnings.append(note)
                rec["warnings"].append(note)
                _say(f"shortleash: warning: {note}\n")
        if self.chain_path:
            try:
                head = chain_mod.append(self.chain_path,
                                        receipt_mod._sanitize(rec),
                                        self.chain_key)
                _say(f"[shortleash] receipt chained; head {head}\n")
            except (OSError, ValueError) as e:
                note = (f"receipt could not be added to the chain "
                        f"{self.chain_path}: {getattr(e, 'strerror', None) or e}")
                self.warnings.append(note)
                rec["warnings"].append(note)
                _say(f"shortleash: warning: {note}\n")
                show = True
        if show:
            _say(receipt_mod.format_human(rec) + "\n")
        return exit_code

    def _model_breakdown(self) -> dict:
        """{model: {"tokens", "cost_usd"}} of the live count, per model."""
        with self._lock:
            by_model = {m: dict(u) for m, u in self._usage_by_model.items()}
        return {(m or "?"): {
                    "tokens": sum(u[k] for k in events.USAGE_KEYS),
                    "cost_usd": round(pricing.estimate_cost(
                        m, u, self.pricing_table), 6)}
                for m, u in by_model.items() if any(u.values())}
