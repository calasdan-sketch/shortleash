# Round 5 (package name: shortleash 0.3.0): "the incident, the bill, the hook"

Run on one Linux machine, Python 3.13. Windows and macOS were not run. No
sub-agents were available in this session, so each specialist below is one
person (the author of this round) wearing each hat in turn, running real
commands; every finding names the command that proved it. Pass B re-attacked
the new code with the same hats.

## Author line (done first)

`pyproject.toml` `authors = [{ name = "Calas Automations Inc." }]` (name only,
no email: none existed for this project and none was invented); `LICENSE`
`Copyright (c) 2026 Calas Automations Inc.`; there is no `__author__`, no
`package.json`, no SARIF or JUnit output in this tool. The whole tree was
re-grepped for the old name variants (a personal name, the earlier company
name) and the bare GitHub handle: no
hit outside real `github.com/calasdan-sketch/shortleash` URLs (the repo is
public per its own metadata; that was not re-checked online). A test pins it
(`tests/test_r5b_halt_doctor_props.py::TestAuthorAndVersion`, and the
older `test_round9_fixes.py`). Proof from the freshly built wheel:

    python3 -m build --outdir dist .
    unzip -p dist/shortleash-0.3.0-py3-none-any.whl '*/METADATA' | grep -E '^(Name|Version|Author)'
      Name: shortleash / Version: 0.3.0 / Author: Calas Automations Inc.
    unzip -p dist/shortleash-0.3.0-py3-none-any.whl '*/licenses/LICENSE' | sed -n 3p
      Copyright (c) 2026 Calas Automations Inc.

## Baseline

| What | Result |
|---|---|
| `python3 -m pytest -q` | 502 passed, 3 skipped, 136 subtests (one ascii-locale test failed once while I was editing files under it; it passed alone and in the full rerun) |
| `bench/bench_hook.py` | cold 5287 ms, warm median 677 ms (round 4 on a busier moment: 5936 / 736) |
| `bench/bench_ledger.py` | full 2134 ms, quick 847 ms, same total |
| `bench/bench_loops.py`, `bench_orphans.py` | identical to round 4 (exact 1/8, fuzzy 6/8 with 1 false positive, fuzzy+errors 8/8; survivors 2/3/2 off, 0/0/0 on) |

After: 540 passed, 3 skipped, 136 subtests (+38 tests). Benchmarks above are the
"after" run too: the only hot-path change is one `lstat` per hook call and
one per half second in the watchdog, below the noise of a shared machine.
No speed-up is claimed.

## Upgrade path from the registry

`pip download shortleash==0.1.0 --no-deps` worked (PyPI reachable, read only).
0.1.0 was unpacked into scratch and run with a scratch `HOME`: six `run
--fleet` runs wrote `~/.shortleash/history.jsonl` and `fleet.db`. Then this
tree ran against the same directory: `fleet list` opened the old database,
`run --anomaly 3` read the six old history lines ("baseline: typical $0.0100
... (6 past runs)"), `spend` worked. **No migration needed.** One finding: 0.1.0's
`--receipt` file is a single indented JSON object, and `verify` on it said
"not a chain record". Now it says it looks like a single receipt and that chains
come from `run --chain`. Not checked: the other direction (0.1.0 reading files
this version wrote).

## Specialists and what each found

1. **Claude Code hooks power user.** Read `hook.py` and the install code
   against the hooks reference the module cites. Finding: the worst hook
   failure is silent. Claude Code lets a call through when a hook command
   cannot start (a deleted virtual environment, an uninstalled tool), so
   `--budget` is off and nobody is told. Nothing in the tool could notice.
   Built `shortleash doctor` (read only): reads `.claude/settings.json`,
   `.claude/settings.local.json`, `~/.claude/settings.json` (or `--settings`),
   finds our hook entries and checks the program exists. Proved by
   `tests/test_r5b_halt_doctor_props.py::TestDoctor` and by hand: a settings file
   with `/gone/venv/bin/shortleash hook --budget 5` gives `[FAIL] hook` and exit
   1. Windows paths are read the Windows way (a posix `shlex` would have
   mangled `C:\Users\...` into a false FAIL; found in Pass B, test added).
   Also: a hook that reads a missing transcript still fails open (unchanged
   behaviour; `--fail-closed` exists for it).
2. **Runaway-agent incident responder.** Asked: it is 3 a.m., the bill is
   climbing, how do I stop everything in under ten seconds? There was no
   answer except finding PIDs. Built `shortleash halt [reason]` / `resume`:
   one `HALT` file in the state directory. Hooks deny and stop Claude (with an
   unreadable transcript too), running `run` agents are killed by the watchdog
   (it used to exit at once when no `--timeout` was given; it now always
   runs), a new `run` refuses (exit 2). Proved: `shortleash run -- sleep 30`
   with `halt` 1.5 s later ended in 1.7 s total, exit 124, receipt
   `breach_reason: HALTED since ... (shortleash halt)`; test
   `TestHaltRun.test_halt_kills_a_running_agent_quickly`. Any file at the
   path halts, even empty, garbage or a directory (fail closed). Second
   finding: after an incident there was no way to see what the hook had
   denied except reading JSON by hand: `shortleash log [-n N] [--json]`.
3. **FinOps / budget-guard engineer.** Asked for a number a finance person can
   paste into a sheet. `spend` had `--json` and a text view capped at 10
   projects without saying so. Added `spend --csv` (`date,project,usd`, every
   project) and the "... and N more project(s)" line. The project key is a
   directory name, so a folder called `=HYPERLINK(...)` would run as a formula
   in a spreadsheet: cells starting `= + - @` get a quote, control characters
   are escaped. Test `TestSpendCsv`. Not done: spend by model (the ledger
   stores no model).
4. **Process-supervision engineer (Windows + POSIX).** Read the watchdog,
   `_trip`, `_kill_tree` and the halt path. `halt` uses the same `_trip` as a
   timeout, so it gets the same tree kill (Job Object on Windows, process
   groups + sentinel on POSIX). Findings: the watchdog thread must not die on
   an unexpected error from the halt check (a dead watchdog also switches off
   `--timeout`): the check is wrapped. The halt file is written with
   temp-file + `paths.replace_retry` (Windows refuses a replace while a scanner
   holds the target). Concurrency: 8 threads engaging and releasing 50 times
   each raised no exception from `engage`. Read-only static review for
   Windows; **not run on Windows.**
5. **Mutation / property-test reviewer.** No `hypothesis` installed (and no
   dependency is added): a small seeded generator. `TestProperties`: 400
   random single-byte changes to a 4-record chain, none verifies (changes that
   parse to the same JSON are skipped, none found); truncation caught with
   `--expect-head`; swapped records caught; `textsafe.safe` of 3000 random
   strings has no control, format, separator, surrogate or unassigned
   character; cost is monotone in tokens and never negative; a bigger bill
   never turns a deny into an allow; 68 junk hook inputs never raise.
   Mutation sanity: `python3 sim/mutation_check.py` flips 7 key conditions
   one at a time (hook halt check, watchdog halt check, run refusal, halt
   status, CSV quoting, doctor existence check, chain hash check): 7 of 7
   KILLED. A first mutant (budget compared as `cost > budget * 2`) survived
   the new file but is killed by the old hook tests (checked by hand).
6. **Output-format reviewer.** Golden files in `tests/golden/`: the receipt's
   field names, order and types (`receipt_shape.json`), the Markdown receipt
   (`receipt.md`), the hook's deny/ask JSON, the install block, `doctor
   --json`. A format change is now a deliberate edit.
7. **Competitor maintainers (read only).** Re-checked 2026-11-08: PyPI JSON
   for AgentBudget still lists 0.4.0 as latest (versions 0.1.0 to 0.4.0);
   `npm view ccusage version` is 20.0.48 (modified 2026-11-02); `claude --help`
   2.1.319 still has `--max-budget-usd`. The README comparison table needs no
   change. Their feature pages were not re-read today (unverified beyond the
   version numbers).

## Debug sweep

Lint: `ruff check --select F,E9 shortleash` clean (new files too; 4 old
test-file warnings left alone). Type check: mypy not installed here (round 4:
22 errors, unchanged). Hostile input: junk hook-log lines, bidi/ESC in tool
names and halt reasons, a 100 KB halt reason (cut to 500), damaged halt
files, a directory as the halt file, a file where the state directory should
be (`halt` exits 2 and says NOTHING was halted). Spaces and non-ASCII in the
state path, ASCII-only locale (`PYTHONIOENCODING=ascii`): `halt` and `doctor`
print `?` for what the console cannot show and do not crash. No network is
used by anything new. Huge input: `log` reads at most the last 2 MB.

## Idea table (score 1 to 5; higher is better, except effort and risk)

| # | Idea | Value | Diff. | Effort | Risk | Status |
|---|---|---|---|---|---|---|
| 1 | `halt` / `resume` emergency stop | 5 | 4 | 3 | 2 | DONE |
| 2 | `doctor` (dead hook, state dir, halt, ledger, prices) | 5 | 4 | 3 | 1 | DONE (was R4 #14) |
| 3 | `log`: what the hook denied | 3 | 3 | 2 | 1 | DONE |
| 4 | `spend --csv`, formula-safe | 4 | 3 | 2 | 1 | DONE |
| 5 | "... and N more projects" in `spend` | 2 | 1 | 1 | 1 | DONE |
| 6 | `verify` hint for a single receipt | 2 | 1 | 1 | 1 | DONE |
| 7 | Property tests (seeded) | 3 | 1 | 2 | 1 | DONE |
| 8 | Golden files for all output formats | 3 | 1 | 2 | 1 | DONE |
| 9 | Mutation check script | 3 | 1 | 2 | 1 | DONE |
| 10 | Upgrade-path check from 0.1.0 | 4 | 1 | 2 | 1 | DONE (no migration) |
| 11 | `hook install` with no cap, only for `halt` | 3 | 2 | 2 | 3 | NOT-DONE: changes an error into success |
| 12 | `halt` for one project only | 3 | 3 | 3 | 3 | NOT-DONE |
| 13 | `halt` pauses (SIGSTOP) instead of killing | 3 | 3 | 4 | 4 | NOT-DONE: Windows has no equivalent here |
| 14 | `doctor --fix` (rewrite a dead hook path) | 3 | 2 | 3 | 3 | NOT-DONE: writes Dan's settings |
| 15 | Spend by model in the ledger | 3 | 3 | 4 | 2 | NOT-DONE: changes the ledger format |
| 16 | Burn-rate alert in the hook ("$/min") | 3 | 3 | 3 | 2 | NOT-DONE |
| 17 | Notify (webhook / Slack) on halt or kill | 3 | 2 | 3 | 3 | NOT-DONE: network (R4 #23) |
| 18 | `py.typed` + type-clean package | 2 | 2 | 4 | 2 | NOT-DONE: 22 mypy errors (R4 #10) |
| 19 | Ruff config in CI (style rules: 233 hits in R4) | 2 | 1 | 3 | 1 | NOT-DONE (R4 #11) |
| 20 | Python 3.14 classifier | 1 | 1 | 1 | 1 | NOT-DONE: unverified (R4 #12) |
| 21 | Run Windows / macOS CI and read it | 5 | 1 | 1 | 1 | NOT-DONE: needs GitHub, Dan (R4 #13) |
| 22 | Sub-budgets for child sessions (AgentBudget has them) | 3 | 3 | 5 | 3 | NOT-DONE (R4 #15) |
| 23 | Agents other than Claude Code | 5 | 4 | 5 | 3 | NOT-DONE (R4 #16) |
| 24 | End-to-end with a real `claude -p` | 5 | 2 | 2 | 1 | NOT-DONE: costs money (R4 #17) |
| 25 | Short README + docs split | 4 | 1 | 3 | 1 | NOT-DONE (R4 #19); README grew again |
| 26 | Release workflow with trusted publishing | 4 | 1 | 3 | 3 | NOT-DONE: upload is Dan's step (R4 #22) |

## What I could not test

Windows and macOS (any part, including the halt file replace, the Windows
program-path reading in `doctor`, and the Job Object kill on halt); a real
interactive Claude Code session with the hook receiving a halt; a real
`claude -p` run; Python 3.10; hypothesis; mypy; the other direction of the
upgrade path; any GitHub CI run; competitors' feature pages. Prices in the
built-in table were not re-verified against provider pages (the README says
verify).
