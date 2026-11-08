"""Stop Runaway Agents — a circuit breaker for AI coding-agent runs.

Wraps an agent command, tails its stream-json telemetry in real time,
and kills the run the moment it breaches a guardrail — budget, spawn
cap, token cap, or wall-clock timeout. Emits a per-run receipt.

Subcommands:
  run    the leash (this tool's purpose)
  fleet  see who holds a fleet claim (`fleet list`)
  cache  a separate helper: the prompt-caching optimizer (cacheopt.py).
         It shares nothing with the leash but the package; see the README
         section of the same name.
"""

import argparse
import csv
import errno
import json
import atexit
import math
import os
import sys

from . import cacheopt
from . import doctor as doctor_mod
from . import halt as halt_mod
from . import chain as chain_mod
from . import fleet as fleet_mod
from . import guard as guard_mod
from . import hook as hook_mod
from . import ledger as ledger_mod
from . import pricing
from . import textsafe
from . import __version__

DEFAULT_ANOMALY = 3.0


def _harden_streams() -> None:
    """Never crash on a console that cannot encode the receipt or the
    agent's output (Windows cp1252 consoles, piped output under odd
    locales). Python's stderr already replaces unencodable characters;
    make stdout do the same instead of raising UnicodeEncodeError."""
    for stream, own in ((sys.stdout, False), (sys.stderr, True)):
        if textsafe.harden_stream(stream, own):
            continue  # cannot show our symbols: ASCII lookalikes, never a crash
        reconfigure = getattr(stream, "reconfigure", None)
        # Both handlers raise UnicodeEncodeError on a character the code
        # page lacks: "strict" (the default) and "surrogateescape" (what a
        # piped stdout reports on Windows 11 / Python 3.11, with cp1252).
        if reconfigure is None or getattr(stream, "errors", None) not in (
                "strict", "surrogateescape"):
            continue
        try:
            reconfigure(errors="replace")
        except (OSError, ValueError):
            pass


def _add_run_parser(sub) -> None:
    r = sub.add_parser("run", help="Run a command under guardrails.")
    r.add_argument("--budget", type=float, default=None,
                   help="Max estimated spend in USD before the run is killed "
                        "(a finite number >= 0).")
    r.add_argument("--max-spawns", type=int, default=None,
                   help="Max subagent spawns before the run is killed.")
    r.add_argument("--max-tokens", type=int, default=None,
                   help="Max total tokens (in+out+cache) before the run is killed.")
    r.add_argument("--timeout", type=float, default=None,
                   help="Max wall-clock seconds before the run is killed "
                        "(a finite number > 0).")
    r.add_argument("--max-repeats", type=int, default=None, metavar="N",
                   help="Loop cap: kill the run when the same tool call "
                        "(same tool, same input) -- or the same cycle of up "
                        "to 3 calls -- is repeated N times in a row "
                        "(N >= 2).")
    r.add_argument("--max-errors", type=int, default=None, metavar="N",
                   help="Stop the run after N tool calls in a row FAILED "
                        "(is_error): an agent that varies its commands is "
                        "not repeating itself, but it is not getting "
                        "anywhere (N >= 2). Needs per-message events.")
    r.add_argument("--loop-fuzzy", action="store_true",
                   help="Loop detection also ignores white space and "
                        "numbers in a call's input and timestamps, ids and "
                        "durations in its result.")
    r.add_argument("--daily-budget", type=float, default=None, metavar="USD",
                   help="Stop the run when ALL runs and hook sessions on "
                        "this machine have spent more than this today "
                        "(local day), from the shared spend ledger.")
    r.add_argument("--project-daily-budget", type=float, default=None,
                   metavar="USD",
                   help="Like --daily-budget, counting only runs started in "
                        "this directory (and hook sessions of this "
                        "project).")
    r.add_argument("--idle-timeout", type=float, default=None,
                   metavar="SECONDS",
                   help="Stuck cap: kill the run when the agent prints "
                        "nothing for this many seconds (set it above your "
                        "longest single tool run).")
    r.add_argument("--ask-over", type=float, default=None, metavar="USD",
                   help="Approval gate: past this estimated spend the agent "
                        "is paused and you are asked on the terminal whether "
                        "it may continue (up to --budget). No terminal or no "
                        "answer = stop. POSIX only; on Windows the run stops.")
    r.add_argument("--ask-timeout", type=float,
                   default=guard_mod.DEFAULT_ASK_TIMEOUT, metavar="SECONDS",
                   help="How long the approval gate waits for an answer "
                        f"(default {guard_mod.DEFAULT_ASK_TIMEOUT:g}).")
    r.add_argument("--warn-at", type=_fractions, default=None,
                   metavar="F[,F...]",
                   help="Fractions of --budget at which to print a one-line "
                        "spend forecast (default 0.5,0.8; 'off' for none).")
    r.add_argument("--grace-period", type=float, default=5.0,
                   help="Seconds between SIGTERM and SIGKILL on breach "
                        "(POSIX; Windows force-kills the tree at once), "
                        "and how long to wait for stray child processes "
                        "after the command exits (a finite number >= 0).")
    r.add_argument("--pricing", type=str, default=None,
                   help="JSON file overriding the fallback pricing table "
                        f"(or set ${pricing.PRICING_ENV}). The built-in "
                        f"table is as of {pricing.PRICING_AS_OF} — verify "
                        "against provider pricing.")
    r.add_argument("--receipt", type=str, default=None,
                   help="Write the per-run receipt JSON to this path.")
    r.add_argument("--receipt-md", type=str, default=None, metavar="PATH",
                   help="Append the receipt as Markdown to this file, e.g. "
                        "\"$GITHUB_STEP_SUMMARY\" for a GitHub Actions job "
                        "summary. The command and prompt are left out.")
    r.add_argument("--chain", type=str, default=None, metavar="PATH",
                   help="Append the receipt to a tamper-evident hash chain "
                        "(JSON lines); check it with `shortleash verify`.")
    r.add_argument("--chain-key-env", type=str, default=None, metavar="VAR",
                   help="Name of the environment variable holding a secret "
                        "that also signs each chained record (HMAC-SHA256). "
                        "Default: SHORTLEASH_CHAIN_KEY when it is set.")
    r.add_argument("--redact-prompt", action="store_true",
                   help="Replace the prompt (the argument after -p/--print/"
                        "--prompt) with <redacted> in the receipt. Prompts "
                        "are stored verbatim otherwise.")
    r.add_argument("--quiet", action="store_true",
                   help="Leave the startup banner, the human-readable "
                        "receipt and the one-line notices off stderr. The "
                        "agent's output, the --receipt JSON, errors and "
                        "fleet warnings are not affected.")
    r.add_argument("--anomaly", type=float, default=None, nargs="?",
                   const=DEFAULT_ANOMALY, metavar="MULT",
                   help="Opt in to anomaly mode: trip when live cost/tokens "
                        f"exceed MULT x the historical median for this agent "
                        f"(MULT defaults to {DEFAULT_ANOMALY}). Arms only "
                        "after --min-history past runs. Off unless given.")
    r.add_argument("--no-anomaly", action="store_true",
                   help="Accepted for compatibility: anomaly mode is already "
                        "off unless --anomaly is given.")
    r.add_argument("--profile", type=str, default="",
                   help="Baseline grouping key (default: the agent binary's "
                        "name in lower case, without .exe/.cmd/.bat/.com/"
                        ".ps1).")
    r.add_argument("--history-path", type=str, default=None, metavar="FILE",
                   help="File that finished runs are recorded in and that "
                        "--anomaly reads its baseline from (default: "
                        "history.jsonl in ~/.shortleash, or in "
                        "$SHORTLEASH_HOME).")
    r.add_argument("--min-history", type=int, default=5,
                   help="Past runs needed before anomaly mode arms (at least "
                        "1: the baseline is the median of them; default 5).")
    r.add_argument("--fleet", action="store_true",
                   help="Hold a fleet claim on paths for the run (merged "
                        "from claimlock): warns on conflict, releases on "
                        "exit. Default claim: the current directory.")
    r.add_argument("--claim", nargs="+", default=None, metavar="PATH",
                   help="Paths to claim with --fleet (default: cwd).")
    r.add_argument("--fleet-owner", default="",
                   help="Owner label on the fleet claim.")
    r.add_argument("--fleet-ttl", type=int, default=fleet_mod.DEFAULT_TTL,
                   help=f"Claim TTL in seconds, 1 to {fleet_mod.MAX_TTL} "
                        f"(default {fleet_mod.DEFAULT_TTL}); a value outside "
                        "that range is refused.")
    r.add_argument("command", nargs=argparse.REMAINDER,
                   help="Command to run, after -- : shortleash run --budget 2 -- claude -p ...")


def _fractions(text: str) -> tuple:
    """'0.5,0.8' -> (0.5, 0.8); 'off' -> (). Each strictly between 0 and 1."""
    if text.strip().lower() in ("off", "none", ""):
        return ()
    out = []
    for part in text.split(","):
        try:
            f = float(part)
        except ValueError:
            raise argparse.ArgumentTypeError(
                f"not a number: {part.strip()!r}") from None
        if not (math.isfinite(f) and 0 < f < 1):
            raise argparse.ArgumentTypeError(
                f"each fraction must be between 0 and 1 (got {part.strip()})")
        out.append(f)
    return tuple(sorted(set(out)))


def _add_fleet_parser(sub) -> None:
    f = sub.add_parser("fleet", help="Fleet claims held on this machine.")
    fsub = f.add_subparsers(dest="fleet_cmd", required=True)
    fsub.add_parser("list", help="Show who currently holds which path.")


def _add_hook_caps(p) -> None:
    p.add_argument("--budget", type=float, default=None,
                   help="Hard cap in USD for the session: past it every tool "
                        "call is denied and Claude is stopped.")
    p.add_argument("--ask-over", type=float, default=None, metavar="USD",
                   help="Approval gate: past this spend each tool call needs "
                        "a human's OK in Claude Code's permission prompt.")
    p.add_argument("--max-tokens", type=int, default=None,
                   help="Hard cap on the session's total tokens.")
    p.add_argument("--max-spawns", type=int, default=None,
                   help="Deny a subagent spawn past this many in the session.")
    p.add_argument("--max-repeats", type=int, default=None, metavar="N",
                   help="Deny a tool call that would repeat the same call (or "
                        "cycle of up to 3) N times in a row (N >= 2).")
    p.add_argument("--max-errors", type=int, default=None, metavar="N",
                   help="Deny a tool call after N tool calls in a row "
                        "FAILED (is_error) -- a stuck agent that varies its "
                        "commands is not a repeat, but it is not getting "
                        "anywhere (N >= 2).")
    p.add_argument("--loop-fuzzy", action="store_true",
                   help="Loop detection also ignores white space and "
                        "numbers in a call's input and timestamps, ids and "
                        "durations in its result, so a retry that differs "
                        "only by a timestamp still counts as a repeat.")
    p.add_argument("--daily-budget", type=float, default=None, metavar="USD",
                   help="Hard cap on the USD spent today (local day) by ALL "
                        "sessions and runs on this machine that use the "
                        "ledger.")
    p.add_argument("--project-daily-budget", type=float, default=None,
                   metavar="USD",
                   help="Hard cap on the USD spent today in this project "
                        "(the directory Claude Code keeps its transcripts "
                        "in).")
    p.add_argument("--block-prompts", action="store_true",
                   help="With `install`: also register the hook on "
                        "UserPromptSubmit, so a session over its caps "
                        "cannot take another prompt (a turn without tool "
                        "calls never reaches PreToolUse).")
    p.add_argument("--pricing", type=str, default=None,
                   help="JSON file overriding the fallback pricing table.")
    p.add_argument("--fail-closed", action="store_true",
                   help="Block the tool call when the hook input or the "
                        "pricing file cannot be read (default: let it "
                        "through and report the error).")


def _add_hook_parser(sub) -> None:
    h = sub.add_parser(
        "hook", help="Claude Code PreToolUse hook: caps, loop guard and an "
                     "approval gate for interactive sessions.")
    _add_hook_caps(h)
    hsub = h.add_subparsers(dest="hook_cmd")
    i = hsub.add_parser("install", help="Print (or --write) the Claude Code "
                                        "settings that run the hook.")
    _add_hook_caps(i)
    i.add_argument("--write", metavar="SETTINGS_JSON", default=None,
                   help="Merge the hook into this settings file (e.g. "
                        ".claude/settings.json); the old file is kept as "
                        ".bak.")


def _add_verify_parser(sub) -> None:
    v = sub.add_parser("verify", help="Check a receipt chain written by "
                                      "`run --chain`.")
    v.add_argument("path", help="The chain file.")
    v.add_argument("--key-env", type=str, default=None, metavar="VAR",
                   help="Environment variable holding the secret the chain "
                        "was signed with (default SHORTLEASH_CHAIN_KEY when "
                        "set); every record's MAC must then check out.")
    v.add_argument("--json", action="store_true",
                   help="Print the result as JSON on stdout (ok, records, "
                        "head, mac_checked, problems); the exit code is "
                        "unchanged.")
    v.add_argument("--expect-head", type=str, default=None, metavar="HASH",
                   help="The head hash you wrote down: fails when the chain "
                        "ends anywhere else (records cut off the end).")


def _add_spend_parser(sub) -> None:
    s = sub.add_parser("spend", help="What the spend ledger holds: today's "
                                     "total and per project (read only).")
    s.add_argument("--days", type=int, default=1, metavar="N",
                   help="How many local days to show, today first "
                        "(1 to 90, default 1).")
    s.add_argument("--json", action="store_true",
                   help="Print JSON instead of text.")
    s.add_argument("--csv", action="store_true",
                   help="Print CSV (date,project,usd), every project, for a "
                        "spreadsheet or a cost report. Text that could be "
                        "read as a formula is neutralised.")
    s.add_argument("--daily-budget", type=float, default=None, metavar="USD",
                   help="Also show how much of this cap today has used.")


def _csv_safe(text) -> str:
    """A cell a spreadsheet will not run as a formula (a project key comes
    from a directory name): control characters escaped, and a leading
    = + - @ tab or CR gets a quote in front."""
    t = textsafe.safe(text)
    return "'" + t if t[:1] in ("=", "+", "-", "@") else t


def _cmd_spend(args) -> int:
    if not 1 <= args.days <= 90:
        print("shortleash: error: --days must be between 1 and 90",
              file=sys.stderr)
        return 2
    cap = args.daily_budget
    if cap is not None and not (math.isfinite(cap) and cap >= 0):
        print("shortleash: error: --daily-budget must be a finite number "
              ">= 0", file=sys.stderr)
        return 2
    days = ledger_mod.daily_summary(args.days)
    if args.csv and args.json:
        print("shortleash: error: use --csv or --json, not both",
              file=sys.stderr)
        return 2
    if args.csv:
        w = csv.writer(sys.stdout, lineterminator="\n")
        w.writerow(["date", "project", "usd"])
        for d in days:
            for key, usd in d["projects"].items():
                w.writerow([d["date"], _csv_safe(key), f"{usd:.6f}"])
        return 0
    if args.json:
        out = {"ledger": ledger_mod.ledger_dir(), "days": days}
        if cap is not None:
            out["daily_budget_usd"] = cap
            out["today_remaining_usd"] = round(cap - days[0]["total_usd"], 6)
        print(json.dumps(out, indent=2))
        return 0
    for i, d in enumerate(days):
        line = (f"{d['date']}  ${d['total_usd']:.4f}  "
                f"{d['sessions']} run(s)/session(s)")
        if i == 0 and cap is not None:
            line += (f"  ({d['total_usd'] / cap * 100:.0f}% of the "
                     f"${cap:g} daily cap)" if cap > 0 else "  (cap is 0)")
        print(line)
        for key, usd in list(d["projects"].items())[:10]:
            print(f"    ${usd:>10.4f}  {textsafe.safe(key) or '(no project)'}")
        if len(d["projects"]) > 10:
            print(f"    ... and {len(d['projects']) - 10} more project(s) "
                  f"(--csv or --json lists all)")
    print("Estimates from each run's own telemetry, not a bill. Runs and "
          "hook sessions from before the ledger recorded every run are only "
          "here if they used --daily-budget / --project-daily-budget.")
    return 0


def _add_halt_parsers(sub) -> None:
    h = sub.add_parser(
        "halt", help="Emergency stop: every hook denies, every run is "
                     "killed, until `resume`.")
    h.add_argument("reason", nargs="*", help="Why (shown to the agent and in "
                                             "`doctor`).")
    h.add_argument("--status", action="store_true",
                   help="Only show whether the switch is on.")
    h.add_argument("--json", action="store_true", help="Print JSON.")
    r = sub.add_parser("resume", help="Switch the emergency stop off.")
    r.add_argument("--json", action="store_true", help="Print JSON.")
    lg = sub.add_parser(
        "log", help="The last things the hook denied or asked about "
                    "(read only).")
    lg.add_argument("-n", type=int, default=20, metavar="N",
                    help="How many (1 to 500, default 20).")
    lg.add_argument("--json", action="store_true", help="Print JSON.")
    d = sub.add_parser(
        "doctor", help="Check that the leash will work here: state "
                       "directory, halt switch, ledger, installed hook "
                       "(read only).")
    d.add_argument("--settings", action="append", default=None,
                   metavar="SETTINGS_JSON",
                   help="A Claude Code settings file to check (repeatable; "
                        "default: .claude/settings.json, "
                        ".claude/settings.local.json and "
                        "~/.claude/settings.json).")
    d.add_argument("--json", action="store_true", help="Print JSON.")


def _cmd_halt(args) -> int:
    if args.status:
        info = halt_mod.status()
        if args.json:
            print(json.dumps({"halted": info is not None, **(info or {})}))
        else:
            print(halt_mod.describe(info) if info else "not halted")
        return 0
    try:
        info = halt_mod.engage(" ".join(args.reason))
    except OSError as e:
        print(f"shortleash: error: cannot write the halt switch in "
              f"{halt_mod.halt_path()}: {e.strerror or e}. NOTHING was "
              f"halted.", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"halted": True, **info}))
    else:
        print("HALTED. Hooks now deny every tool call and prompt; running "
              "`shortleash run` agents are killed within about a second. "
              "Undo with: shortleash resume")
    return 0


def _cmd_resume(args) -> int:
    try:
        was = halt_mod.release()
    except OSError as e:
        print(f"shortleash: error: cannot remove {halt_mod.halt_path()}: "
              f"{e.strerror or e}. Still halted.", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"halted": False, "was_halted": was}))
    else:
        print("resumed" if was else "was not halted")
    return 0


def _cmd_log(args) -> int:
    if not 1 <= args.n <= 500:
        print("shortleash: error: -n must be between 1 and 500",
              file=sys.stderr)
        return 2
    rows = halt_mod.read_hook_log(args.n)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("the hook has denied or asked about nothing yet")
        return 0
    for r in rows:
        cost = f"${r['cost_usd']:.2f}" if r["cost_usd"] is not None else "?"
        print(f"{r['at']}  {r['decision'].upper():<4}{' STOP' if r['stop'] else ''}"
              f"  {r['tool']}  session {r['session_id'][:8]}  {cost}")
        print(f"    {r['reason']}")
    return 0


def _cmd_doctor(args) -> int:
    rows = doctor_mod.run_checks(args.settings)
    rc = doctor_mod.exit_code(rows)
    if args.json:
        print(json.dumps({"ok": rc == 0, "checks": rows}, indent=2))
        return rc
    mark = {"ok": "ok  ", "warn": "WARN", "fail": "FAIL"}
    for r in rows:
        print(f"[{mark[r['level']]}] {r['check']}: {r['message']}")
    return rc


def _add_demo_parser(sub) -> None:
    d = sub.add_parser(
        "demo", help="Watch the leash stop a fake runaway agent (free: no "
                     "model, no network, nothing recorded).")
    d.add_argument("scenario", nargs="?", default="loop",
                   choices=("loop", "budget"),
                   help="loop: the agent repeats one call (default); "
                        "budget: the agent overspends.")


def _cmd_demo(args) -> int:
    """Run the bundled fake agent under the leash. State goes to a throw-away
    directory, so the demo never lands in the user's history, ledger or
    anomaly baselines."""
    import tempfile
    agent = [sys.executable, "-m", "shortleash._demo_agent"]
    if args.scenario == "budget":
        guards = ["--budget", "0.05"]
    else:
        guards = ["--budget", "2", "--max-repeats", "4"]
    print("shortleash demo: a fake agent that never stops, under the leash. "
          "No model is called and nothing is spent.", file=sys.stderr)
    old = os.environ.get("SHORTLEASH_HOME")
    with tempfile.TemporaryDirectory(prefix="shortleash-demo-") as tmp:
        os.environ["SHORTLEASH_HOME"] = os.path.join(tmp, "state")
        try:
            rc = main(["run", *guards, "--"] + agent)
        finally:
            if old is None:
                os.environ.pop("SHORTLEASH_HOME", None)
            else:
                os.environ["SHORTLEASH_HOME"] = old
    if rc == 124:
        print("shortleash demo: the leash killed the fake agent (that is the "
              "point). Next: shortleash run --budget 2 -- <your agent "
              "command>", file=sys.stderr)
        return 0
    print(f"shortleash demo: unexpected end (exit code {rc}); the leash "
          f"should have stopped the fake agent.", file=sys.stderr)
    return rc or 1


def _add_cache_parser(sub) -> None:
    # A separate helper that happens to live in this package: it never
    # touches the leash, the receipt or the history.
    c = sub.add_parser("cache", help="Prompt-caching optimizer (separate "
                                     "helper, unrelated to the leash).")
    csub = c.add_subparsers(dest="cache_cmd", required=True)
    csub.add_parser("guide", help="Provider caching docs + the core rule.")
    ck = csub.add_parser("check", help="Report how cacheable a prompt is.")
    ck.add_argument("-i", "--in", dest="in_file", required=True,
                    help="Prompt file with {{variables}}.")
    cm = csub.add_parser("make", help="Restructure a prompt for caching.")
    cm.add_argument("-i", "--in", dest="in_file", required=True,
                    help="Prompt file with {{variables}}.")
    cm.add_argument("-o", "--out", dest="out_file", default=None,
                    help="Write optimized prompt here (default: stdout).")
    cm.add_argument("--provider", default="all",
                    choices=["all", "anthropic", "openai", "gemini", "deepseek"],
                    help="Emit integration snippet for provider(s).")


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="shortleash",
        description=(
            "Circuit breaker for AI coding-agent runs. Wraps a command, "
            "enforces guardrails live, kills on breach."
        ),
    )
    p.add_argument("--version", action="version",
                   version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd")
    _add_run_parser(sub)
    _add_fleet_parser(sub)
    _add_hook_parser(sub)
    _add_verify_parser(sub)
    _add_spend_parser(sub)
    _add_cache_parser(sub)
    _add_demo_parser(sub)
    _add_halt_parsers(sub)
    return p


def _has_flag(argv: list[str], flag: str) -> bool:
    """Is `flag` given, as `--flag VALUE` or as `--flag=VALUE`?"""
    return any(a == flag or a.startswith(flag + "=") for a in argv)


def _maybe_inject_stream_json(argv: list[str]) -> list[str]:
    """If wrapping `claude` without stream-json flags, add them.

    The guard needs the telemetry stream to enforce caps. This keeps the
    common case to: shortleash run --budget 2 -- claude -p "do thing"
    A format the user chose (`--output-format json` or `--output-format=json`)
    is left alone.
    """
    if not argv:
        return argv
    prog = guard_mod.agent_name(argv[0])
    if prog == "claude" and not _has_flag(argv, "--output-format"):
        return argv + ["--output-format", "stream-json", "--verbose"]
    return argv


def _cmd_cache(args) -> int:
    if args.cache_cmd == "guide":
        print(cacheopt.guide_text())
        return 0
    try:
        with open(args.in_file, "rb") as f:
            data = f.read()
    except OSError as e:
        print(f"error: can't read {args.in_file}: {e}", file=sys.stderr)
        return 2
    try:
        text = cacheopt.decode_prompt(data)
    except ValueError as e:
        print(f"error: {args.in_file} {e}", file=sys.stderr)
        return 2
    if args.cache_cmd == "check":
        a = cacheopt.analyze(text)
        print(f"\n  cache check: {args.in_file}\n")
        print(f"    placeholders : {', '.join(a['placeholders']) or 'none'}")
        print(f"    static chars : {a['static_chars']}/{a['total_chars']} "
              f"({a['static_ratio']:.0%} static)")
        if a["n_placeholders"] == 0:
            print("    verdict      : fully cacheable already ✓")
        elif a["static_ratio"] >= 0.7:
            print("    verdict      : good shape — run `cache make` to "
                  "lock it in ✓")
        else:
            print("    verdict      : leaky — most of the prompt changes per "
                  "request; `cache make` can help")
        print()
        return 0
    # make
    optimized, notes = cacheopt.restructure(text)
    out = ["", "  OPTIMIZED PROMPT", "  " + "─" * 40, optimized,
           "  " + "─" * 40]
    for n in notes:
        out.append(f"  note: {n}")
    providers = (["anthropic", "openai", "gemini", "deepseek"]
                 if args.provider == "all" else [args.provider])
    for prov in providers:
        out += ["", f"  ── {prov} ──", cacheopt.provider_snippet(prov)]
    rendered = "\n".join(out)
    if args.out_file:
        try:
            with open(args.out_file, "w", encoding="utf-8") as f:
                f.write(optimized)
        except OSError as e:
            print(f"error: can't write {args.out_file}: {e}", file=sys.stderr)
            return 2
        print(rendered)
        print(f"\n  optimized prompt written to {args.out_file}")
    else:
        print(rendered)
    return 0


def _cmd_fleet(args) -> int:
    try:
        conn = fleet_mod.connect()
        try:
            claims = fleet_mod.active_claims(conn)
        finally:
            conn.close()
    except fleet_mod.FleetUnavailable as e:
        # not a broken database: this Python cannot do fleet claims at all
        print(f"shortleash: error: {e}", file=sys.stderr)
        return 2
    except fleet_mod.db_errors() as e:
        print(f"shortleash: error: the fleet database is unusable "
              f"({_fleet_db()}): {e}", file=sys.stderr)
        return 1
    if not claims:
        print("no active fleet claims")
        return 0
    for c in claims:
        line = (f"{c['claim_id']}  {c['path']}  held by "
                f"{c['owner'] or '?'}  ({c['ttl_left']}s left)")
        if c["note"]:
            line += f"  — {c['note']}"
        print(textsafe.safe(line))
    return 0


def _check_hook_caps(parser, args) -> None:
    for flag, value in (("--budget", args.budget),
                        ("--ask-over", args.ask_over)):
        if value is not None and not (math.isfinite(value) and value >= 0):
            parser.error(f"{flag} must be a finite number >= 0 (got {value:g})")
    for flag, value in (("--max-tokens", args.max_tokens),
                        ("--max-spawns", args.max_spawns)):
        if value is not None and value < 0:
            parser.error(f"{flag} must be >= 0 (got {value})")
    if args.max_repeats is not None and args.max_repeats < 2:
        parser.error(f"--max-repeats must be >= 2 (got {args.max_repeats})")
    if args.max_errors is not None and args.max_errors < 2:
        parser.error(f"--max-errors must be >= 2 (got {args.max_errors})")
    for flag, value in (("--daily-budget", args.daily_budget),
                        ("--project-daily-budget", args.project_daily_budget)):
        if value is not None and not (math.isfinite(value) and value >= 0):
            parser.error(f"{flag} must be a finite number >= 0 (got {value:g})")
    if (args.ask_over is not None and args.budget is not None
            and args.ask_over >= args.budget):
        parser.error(f"--ask-over (${args.ask_over:g}) must be below "
                     f"--budget (${args.budget:g}): past the budget every "
                     f"call is denied, so there is nothing left to approve")


CHAIN_KEY_ENV = "SHORTLEASH_CHAIN_KEY"


def _chain_key(var: str | None) -> tuple[bytes | None, str | None]:
    """(key bytes or None, error text or None). An explicitly named variable
    that is unset or empty is an error; the default one is optional."""
    name = var or CHAIN_KEY_ENV
    value = os.environ.get(name)
    if value:
        return value.encode("utf-8"), None
    if var:
        return None, f"environment variable {var} is not set or is empty"
    return None, None


def _cmd_verify(args) -> int:
    key, err = _chain_key(args.key_env)
    if err:
        print(f"shortleash: error: {err}", file=sys.stderr)
        return 2
    res = chain_mod.verify(args.path, key, args.expect_head)
    if getattr(args, "json", False):
        print(json.dumps({**res, "problems": [textsafe.safe(x)
                                              for x in res["problems"]]}))
        return 0 if res["ok"] else 1
    if res["ok"]:
        print(f"OK: {res['records']} record(s), head {res['head']}"
              + (f", {res['mac_checked']} MAC(s) checked" if key
                 else "; no key given, so only the hash chain was checked"))
        print("Write the head down somewhere the log's writer cannot reach "
              "and pass it as --expect-head next time to notice cut-off "
              "records.")
        return 0
    print(f"BROKEN: {len(res['problems'])} problem(s) in {args.path}",
          file=sys.stderr)
    for problem in res["problems"][:20]:
        print(f"  {textsafe.safe(problem)}", file=sys.stderr)
    return 1


def _cmd_hook_install(args) -> int:
    if all(v is None for v in (args.budget, args.ask_over, args.max_tokens,
                               args.max_spawns, args.max_repeats,
                               args.max_errors, args.daily_budget,
                               args.project_daily_budget)):
        print("shortleash: error: give at least one cap (--budget, "
              "--ask-over, --max-tokens, --max-spawns, --max-repeats, "
              "--max-errors, --daily-budget, --project-daily-budget)",
              file=sys.stderr)
        return 2
    if args.pricing:
        try:
            pricing.load_table(args.pricing)
        except (OSError, ValueError) as e:
            print(f"shortleash: error: can't load pricing file "
                  f"{args.pricing}: {e}", file=sys.stderr)
            return 2
    command = hook_mod.hook_command(args)
    if args.write:
        try:
            backup = hook_mod.write_settings(args.write, command,
                                             args.fail_closed,
                                             args.block_prompts)
        except (OSError, ValueError) as e:
            print(f"shortleash: error: {e}", file=sys.stderr)
            return 2
        print(f"hook written to {args.write}"
              + (f" (previous file kept as {backup})" if backup else ""))
        print(f"  command: {command}")
        print("Restart Claude Code (or run /hooks) for it to take effect.")
        return 0
    print("# Add this to .claude/settings.json (project) or "
          "~/.claude/settings.json (all projects),")
    print("# or run this command again with --write .claude/settings.json")
    print(json.dumps(hook_mod.settings_block(command, args.fail_closed,
                                       args.block_prompts), indent=2))
    return 0


def _fleet_db() -> str:
    return fleet_mod.DB_PATH or fleet_mod.paths.fleet_db_path()


def _caps_banner(args) -> str:
    """Only the caps that are actually set — never `budget=$None`."""
    caps = []
    if args.budget is not None:
        caps.append(f"budget=${args.budget:g}")
    if args.max_spawns is not None:
        caps.append(f"max_spawns={args.max_spawns}")
    if args.max_tokens is not None:
        caps.append(f"max_tokens={args.max_tokens}")
    if args.timeout is not None:
        caps.append(f"timeout={args.timeout:g}s")
    if args.max_repeats is not None:
        caps.append(f"max_repeats={args.max_repeats}")
    if args.idle_timeout is not None:
        caps.append(f"idle_timeout={args.idle_timeout:g}s")
    if args.ask_over is not None:
        caps.append(f"ask_over=${args.ask_over:g}")
    if args.max_errors is not None:
        caps.append(f"max_errors={args.max_errors}")
    if args.daily_budget is not None:
        caps.append(f"daily_budget=${args.daily_budget:g}")
    if args.project_daily_budget is not None:
        caps.append(f"project_daily_budget=${args.project_daily_budget:g}")
    if args.anomaly is not None:
        caps.append(f"anomaly={args.anomaly:g}x (needs {args.min_history} runs)")
    return " ".join(caps) if caps else "no caps set (nothing will be enforced)"


# Tests patch this to exercise the Windows branch on any OS.
_WINDOWS = os.name == "nt"


def _pipe_gone(exc: BaseException) -> bool:
    """Did the reader of our stdout go away?

    POSIX raises BrokenPipeError (EPIPE). Windows reports the same thing as
    a plain OSError with errno EINVAL and no file name (measured on Windows
    11 / Python 3.11: errno 22, winerror None), raised by the FLUSH rather
    than by the print, and it fails a second time at interpreter exit
    (status 120) unless fd 1 is pointed at the null device first."""
    if isinstance(exc, BrokenPipeError):
        return True
    if not isinstance(exc, OSError):
        return False
    if exc.errno == errno.EPIPE:
        return True
    return (_WINDOWS and exc.errno == errno.EINVAL
            and getattr(exc, "filename", None) is None)


def _stdout_gone() -> None:
    """The reader of our stdout went away (`shortleash cache guide | head`):
    nothing left to say, so say it quietly. Python flushes stdout once more
    at exit, which would raise the same BrokenPipeError again — point the
    descriptor at the null device first."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
    except OSError:  # no real descriptor (captured stdout): nothing to do
        pass


def _print_command(fn, args) -> int:
    """Run a subcommand that only prints (cache, fleet): a closed pipe is
    exit 0 and silence, never a traceback. (`run` is not routed through
    here: the leash handles its own stdout, and its exit code is the
    verdict on the agent run — it must not be rewritten to 0.)"""
    try:
        rc = fn(args)
        if sys.stdout is not None:
            sys.stdout.flush()  # a closed pipe surfaces here, not at exit
        return rc
    except OSError as e:
        if not _pipe_gone(e):
            raise
        _stdout_gone()
        return 0


def main(argv: list[str] | None = None) -> int:
    _harden_streams()
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.cmd is None:
        parser.print_help(sys.stderr)
        print("\nshortleash: error: no command given. Try: shortleash demo "
              "(free), or shortleash run --budget 2 -- <command>",
              file=sys.stderr)
        return 2
    if args.cmd == "demo":
        return _print_command(_cmd_demo, args)
    if args.cmd == "cache":
        return _print_command(_cmd_cache, args)
    if args.cmd == "hook":
        _check_hook_caps(parser, args)
        if args.hook_cmd == "install":
            return _print_command(_cmd_hook_install, args)
        return hook_mod.run_hook(args)
    if args.cmd == "fleet":
        return _print_command(_cmd_fleet, args)
    if args.cmd == "verify":
        return _print_command(_cmd_verify, args)
    if args.cmd == "spend":
        return _print_command(_cmd_spend, args)
    if args.cmd == "halt":
        return _print_command(_cmd_halt, args)
    if args.cmd == "resume":
        return _print_command(_cmd_resume, args)
    if args.cmd == "log":
        return _print_command(_cmd_log, args)
    if args.cmd == "doctor":
        return _print_command(_cmd_doctor, args)
    if args.cmd == "run":
        # A cap that is NaN or infinite compares False with everything: it
        # would never trip, yet the banner and the receipt would list it as
        # enforced. Refuse it before anything is spent.
        for flag, value in (("--budget", args.budget),
                            ("--timeout", args.timeout),
                            ("--grace-period", args.grace_period),
                            ("--idle-timeout", args.idle_timeout),
                            ("--ask-over", args.ask_over),
                            ("--ask-timeout", args.ask_timeout),
                            ("--daily-budget", args.daily_budget),
                            ("--project-daily-budget",
                             args.project_daily_budget),
                            ("--anomaly", args.anomaly)):
            if value is not None and not math.isfinite(value):
                parser.error(f"{flag} must be a finite number (got {value:g})")
        # Guardrail caps must be non-negative; a negative cap would either
        # trip every run instantly or (worse) disable the check silently.
        for flag, value in (("--budget", args.budget),
                            ("--max-spawns", args.max_spawns),
                            ("--max-tokens", args.max_tokens),
                            ("--grace-period", args.grace_period)):
            if value is not None and value < 0:
                parser.error(f"{flag} must be >= 0 (got {value})")
        # A zero timeout would trip the instant the child starts.
        if args.timeout is not None and args.timeout <= 0:
            parser.error(f"--timeout must be > 0 seconds (got {args.timeout:g})")
        if args.ask_over is not None and args.ask_over < 0:
            parser.error(f"--ask-over must be >= 0 (got {args.ask_over:g})")
        if args.ask_timeout <= 0:
            parser.error(f"--ask-timeout must be > 0 seconds "
                         f"(got {args.ask_timeout:g})")
        if (args.ask_over is not None and args.budget is not None
                and args.ask_over >= args.budget):
            parser.error(f"--ask-over (${args.ask_over:g}) must be below "
                         f"--budget (${args.budget:g}): the budget would stop "
                         f"the run before anyone was asked")
        if args.idle_timeout is not None and args.idle_timeout <= 0:
            parser.error(f"--idle-timeout must be > 0 seconds "
                         f"(got {args.idle_timeout:g})")
        for flag, value in (("--daily-budget", args.daily_budget),
                            ("--project-daily-budget",
                             args.project_daily_budget)):
            if value is not None and value < 0:
                parser.error(f"{flag} must be >= 0 (got {value:g})")
        if args.max_errors is not None and args.max_errors < 2:
            parser.error(f"--max-errors must be >= 2 (got {args.max_errors})")
        if (args.daily_budget is not None
                or args.project_daily_budget is not None):
            # fail closed on setup: a cap that cannot be checked must not
            # be listed as enforced (same rule as an unwritable --receipt)
            problem = ledger_mod.check_writable()
            if problem:
                print(f"shortleash: error: the spend ledger cannot be "
                      f"used ({problem}); --daily-budget / "
                      f"--project-daily-budget need it", file=sys.stderr)
                return 2
        # One call is no loop: a cap of 1 would stop every run at its
        # first repeated read.
        if args.max_repeats is not None and args.max_repeats < 2:
            parser.error(f"--max-repeats must be >= 2 (got {args.max_repeats})")
        if args.anomaly is not None and args.anomaly <= 0:
            parser.error(f"--anomaly must be > 0 (got {args.anomaly:g})")
        # The baseline is the median of the past runs: there is none to take
        # from zero of them.
        if args.min_history < 1:
            parser.error(f"--min-history must be >= 1 (got {args.min_history})")
        # A claim lives for its TTL and no longer than a day: the database
        # used to cut a larger value down without a word. Say so instead,
        # whether or not --fleet is given (every option is checked up front).
        if not 1 <= args.fleet_ttl <= fleet_mod.MAX_TTL:
            parser.error(f"--fleet-ttl must be between 1 and "
                         f"{fleet_mod.MAX_TTL} seconds (got {args.fleet_ttl})")
        if args.no_anomaly:
            args.anomaly = None
        # argparse puts everything after `--` in `command`, possibly
        # with a leading `--` itself.
        cmd = list(args.command)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            parser.error("no command given: shortleash run [options] -- <command>")
        cmd = _maybe_inject_stream_json(cmd)
        stop = halt_mod.status()
        if stop:
            print(f"shortleash: error: {halt_mod.describe(stop)}. Nothing "
                  f"was started. Undo with: shortleash resume",
                  file=sys.stderr)
            return 2

        try:
            pricing_table = pricing.load_table(args.pricing)
        except (OSError, ValueError) as e:
            # json.JSONDecodeError is a ValueError; never dump a traceback.
            print(f"shortleash: error: can't load pricing file "
                  f"{args.pricing or os.environ.get(pricing.PRICING_ENV)}: "
                  f"{e}", file=sys.stderr)
            return 2

        chain_key = None
        if args.chain:
            chain_key, err = _chain_key(args.chain_key_env)
            if err:
                print(f"shortleash: error: {err}", file=sys.stderr)
                return 2
        g = guard_mod.Guard(
            chain_path=args.chain, chain_key=chain_key,
            budget=args.budget,
            max_spawns=args.max_spawns,
            max_tokens=args.max_tokens,
            timeout=args.timeout,
            grace_period=args.grace_period,
            pricing_table=pricing_table,
            receipt_path=args.receipt,
            quiet=args.quiet,
            anomaly=args.anomaly,
            profile=args.profile,
            history_path=args.history_path,
            min_history=args.min_history,
            redact_prompt=args.redact_prompt,
            max_repeats=args.max_repeats,
            idle_timeout=args.idle_timeout,
            warn_at=(guard_mod.DEFAULT_WARN_AT if args.warn_at is None
                     else args.warn_at),
            receipt_md=args.receipt_md,
            ask_over=args.ask_over,
            ask_timeout=args.ask_timeout,
            daily_budget=args.daily_budget,
            project_daily_budget=args.project_daily_budget,
            max_errors=args.max_errors,
            loop_fuzzy=args.loop_fuzzy,
            ledger_project=ledger_mod.project_of_dir(os.getcwd()),
        )
        if not args.quiet:
            # Never echo the full argv: it may contain secrets. Show only
            # the agent binary name alongside the caps.
            agent_bin = guard_mod.agent_name(cmd[0])
            sys.stderr.write(
                f"[shortleash] guarding: {agent_bin}\n"
                f"[shortleash] {_caps_banner(args)}\n"
                f"[shortleash] pricing: {pricing_table.describe()}\n"
            )
        if args.fleet:
            return _run_with_fleet(g, cmd, args)
        return g.run(cmd)
    return 0


def _run_with_fleet(g, cmd: list[str], args) -> int:
    """Hold a fleet claim for the run. Warn-don't-block on conflict;
    release on exit. The Guard itself turns Ctrl-C/SIGTERM into a clean
    return (tree killed, receipt written), so the release runs in the
    `finally`; atexit and the claim TTL back it up for a hard kill."""
    paths = args.claim or [os.getcwd()]
    try:
        conn = fleet_mod.connect()
        try:
            res = fleet_mod.claim(
                conn, paths, owner=args.fleet_owner,
                note=f"shortleash run: {guard_mod.agent_name(cmd[0])}",
                ttl=args.fleet_ttl)
        finally:
            conn.close()
    except ValueError as e:
        print(f"shortleash: fleet claim error: {e}", file=sys.stderr)
        return 2
    except fleet_mod.FleetUnavailable as e:
        # Also advisory: no sqlite3 in this Python is a warning, not a stop.
        note = f"{e}; running WITHOUT a claim"
        sys.stderr.write(f"[shortleash] fleet WARNING: {note}\n")
        g.warnings.append(note)
        return g.run(cmd)
    except fleet_mod.db_errors() as e:
        # A claim is advisory (a conflict only warns): a database that
        # cannot be opened is a warning too, never a reason not to run.
        note = (f"fleet database unusable ({_fleet_db()}): {e}; running "
                f"WITHOUT a claim")
        sys.stderr.write(f"[shortleash] fleet WARNING: {note}\n")
        g.warnings.append(note)
        return g.run(cmd)
    claim_id = res.get("claim_id")

    def _release() -> None:
        if claim_id:
            try:
                c2 = fleet_mod.connect()
                fleet_mod.release(c2, claim_id)
                c2.close()
            except Exception:
                pass

    if res["ok"]:
        if not args.quiet:
            sys.stderr.write(
                f"[shortleash] fleet claim {claim_id}: "
                f"{', '.join(res['paths'])}\n")
    else:
        sys.stderr.write("[shortleash] fleet WARNING: paths already "
                         "claimed — proceeding anyway:\n")
        for c in res["conflicts"]:
            h = c["holder"]
            sys.stderr.write(
                f"  {c['path']} held by {h['owner'] or '?'} "
                f"({h['ttl_left']}s left)"
                + (f": {h['note']}" if h["note"] else "") + "\n")

    atexit.register(_release)
    try:
        return g.run(cmd)
    finally:
        _release()


if __name__ == "__main__":
    sys.exit(main())
