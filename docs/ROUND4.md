# Round 4 (package name: shortleash 0.3.0): "the stranger's first hour"

Everything below was run on one Linux machine, Python 3.13 (the test suite
also on 3.11 and 3.12). Windows and macOS were not run. No sub-agents were
available in this session, so every specialist below is one person (the
author of this round) wearing each hat in turn, and each hat re-attacked the
new code in Pass B. That is weaker than independent reviewers; read it so.

## Baseline (before any change)

| What | Result |
|---|---|
| `python3 -m pytest -q` | 481 passed, 3 skipped, 136 subtests, 138 s |
| `bench/bench_hook.py` (40 MB, 41 transcripts) | cold 5936 ms, warm median 736 ms (machine shared and busy; the README's figures come from a quieter run and were not changed) |
| `bench/bench_ledger.py` | full read 2266 ms, quick read 764 ms, same total |
| `bench/bench_loops.py` | exact 1/8 stuck caught, 0/8 healthy stopped; fuzzy 6/8 and 1/8; fuzzy+errors 8/8 and 1/8 |
| `bench/bench_orphans.py` | survivors of 3 sleepers: breach 2 to 0, kill -9 3 to 0, SIGTERM 2 to 0 |

After: see the end of this file. No code on a hot path changed, so no
benchmark delta is claimed.

## Specialists and what each found

1. **First-time user, README only, clean venv.** Built the wheel, installed it
   (not editable) in a new venv, ran `--version`, `--help`, `run`, `spend`,
   `verify`, `fleet list`, `hook install`, `cache check` from a directory with
   a space in its name. Finding: the README's "try it for free" line needs
   `sim/runaway.py`, which is not in the wheel, so a pip user cannot see the
   tool work without a real agent. Fixed: `shortleash demo`.
   Also: `shortleash` with no command printed "the following arguments are
   required: cmd" (fixed); `spend` printed "started before 0.3.1", a version
   that does not exist (fixed).
2. **Release / packaging engineer.** `python -m build`, `twine check --strict`
   on sdist and wheel (both pass); listed both archives. Wheel: 19 modules,
   LICENSE, entry point, no tests, no secrets, no personal paths. Findings:
   no author in the metadata, no Changelog URL, CHANGELOG.md missing from the
   sdist (all fixed). `py.typed` was NOT added: `mypy shortleash` reports 22
   errors, and claiming "typed" would be false. It is a command-line tool,
   not a library.
3. **Supply-chain reviewer.** Declared dependencies: none; `pip check` clean,
   every module imports in the clean venv. Build backend `setuptools>=77`
   only. `shell=True`: none in `shortleash/`. Version: single source
   (`__version__`), read by pyproject, matches README `(v0.3.0)` and the top
   CHANGELOG heading (new test). License `MIT` in pyproject, LICENSE and the
   holder `Calas Automations Inc.`
4. **Registry check (read only).** `pip index versions shortleash` and
   PyPI's JSON: only 0.1.0 exists (uploaded 2026-10-19, author Calas
   Automations Inc., same repo URL). The repo is at 0.3.0, which already
   includes the unreleased 0.2.0 changes. README now says so honestly.
5. **Hostile-input fuzzer.** 20,000 random JSON/garbage lines through
   `events.parse_line`: 0 exceptions. 150 random inputs through
   `shortleash hook --budget 1`: 0 tracebacks. Agent output of 100 KB of
   random bytes, a bidi/ANSI tool name, an empty and a junk ledger file, a
   directory and a junk file given to `verify`, `--days 99999999999999999999`,
   `--budget nan` / `-1`: all plain one-line errors or clean receipts.
6. **Environment tester.** Read-only/missing state directory: `run` with a
   daily cap exits 2 before starting; without a cap it finishes and warns.
   `--receipt` to a directory or a missing path: exit 2, plain message.
   stdout closed mid-run: warned, exit 0. SIGTERM to the leash: exit 143,
   tree killed, receipt printed. ASCII locale (`PYTHONIOENCODING=ascii`):
   no crash, but the receipt showed `─` fifty times and `✓`.
   Fixed (stderr now prints `-`, `ok`, `->`, and `?` for the rest).
7. **Windows reviewer (static only, nothing was run on Windows).** Read every
   `os.replace`, `open`, signal, `/dev/tty`, `fcntl`/`msvcrt` use.
   `os.replace` of the hook cache entry and of the settings file can raise
   PermissionError on Windows while another process holds the target: now
   retried (`paths.replace_retry`, Windows only, simulated in tests).
   Console encoding (cp1252) handled as in item 6. Text files written
   with `open(..., "w")` get CRLF on Windows, which JSON and Markdown readers
   accept; the hash chain is written in binary, so CRLF cannot touch it.
   `shell=True` none. `/dev/tty` approval prompt: on Windows there is none
   and the gate stops the run (already in the README). `signal.SIGKILL`,
   `os.killpg`, `select` are POSIX-only and only reached on POSIX (module
   header of proctree.py; read, not run on Windows).
8. **Competitor's maintainer (read only).** AgentBudget on PyPI: still 0.4.0
   (2026-05-30), as the README says; `claude --help` 2.1.319 still says
   `--max-budget-usd` "only works with --print". The README comparison table
   was left as it was (dated 2026-11-07). Not re-fetched: ccusage docs,
   LiteLLM docs (unverified today).
9. **Performance engineer.** Baseline benchmarks above on a busy machine;
   nothing on a hot path was touched, so none re-measured as an improvement.

## Idea table (score 1 to 5; higher is better, except effort and risk where
## higher is worse)

| # | Idea | User value | Differentiation | Effort | Risk | Status |
|---|---|---|---|---|---|---|
| 1 | `shortleash demo` (free, built into the wheel) | 5 | 3 | 2 | 1 | DONE |
| 2 | ASCII fallback symbols on consoles that cannot show the receipt | 4 | 1 | 2 | 1 | DONE |
| 3 | No-command message with a hint instead of argparse jargon | 3 | 1 | 1 | 1 | DONE |
| 4 | Author, Changelog link in package metadata | 3 | 1 | 1 | 1 | DONE |
| 5 | CHANGELOG in the sdist | 2 | 1 | 1 | 1 | DONE |
| 6 | Retry `os.replace` on Windows busy files | 3 | 1 | 2 | 2 | DONE (not run on Windows) |
| 7 | Remove the invented "0.3.1" from `spend` text | 2 | 1 | 1 | 1 | DONE |
| 8 | Tests that pin version/README/CHANGELOG/pyproject agreement | 3 | 1 | 2 | 1 | DONE |
| 9 | README install section honest about PyPI having 0.1.0 | 5 | 1 | 1 | 1 | DONE |
| 10 | `py.typed` + type-clean package | 2 | 2 | 4 | 2 | NOT-DONE: 22 mypy errors |
| 11 | Ruff configured in CI (only pyflakes-level rules pass today; style rules give 233 hits) | 2 | 1 | 3 | 1 | NOT-DONE |
| 12 | Python 3.14 classifier (CI already runs 3.14, not run here) | 1 | 1 | 1 | 1 | NOT-DONE: unverified |
| 13 | Run the Windows and macOS CI jobs and read the result | 5 | 1 | 1 | 1 | NOT-DONE: needs GitHub; Dan's call |
| 14 | `shortleash doctor` (check state dir writable, tty, hook installed) | 4 | 3 | 3 | 1 | NOT-DONE |
| 15 | Sub-budgets for child sessions (AgentBudget has them) | 3 | 3 | 5 | 3 | NOT-DONE |
| 16 | Support for agents other than Claude Code (Codex, Cursor) | 5 | 4 | 5 | 3 | NOT-DONE (event parser is isolated) |
| 17 | Verify `claude -p` end to end with a real key | 5 | 2 | 2 | 1 | NOT-DONE: costs money; Dan decides |
| 18 | Provider price table fetched live | 3 | 2 | 4 | 4 | NOT-DONE: network at runtime is a risk; README says verify |
| 19 | Trim the 1,000-line README into a short one plus docs | 4 | 1 | 3 | 1 | NOT-DONE |
| 20 | Split the 1,700-line `guard.py` | 2 | 1 | 4 | 3 | NOT-DONE |
| 21 | Colour output on a real terminal | 1 | 1 | 2 | 1 | NOT-DONE |
| 22 | Release workflow with trusted publishing | 4 | 1 | 3 | 3 | NOT-DONE: publishing is Dan's step |
| 23 | Receipts to a webhook / Slack on a kill | 3 | 2 | 3 | 3 | NOT-DONE: needs network |

## Not tested

Windows (any part), macOS, Python 3.10 (syntax checked only), a real `claude`
run, a real Claude Code hook session, a network file system, any GitHub CI
run. The Windows retry and the console fallback are simulated, not run on a
console.

## Results after the changes

- Tests: 502 passed, 3 skipped (pytest, Python 3.13); `unittest` on 3.11: 505
  run, OK; on 3.12: 502 run, OK. Before: 481 passed. 21 new tests
  (`tests/test_round9_fixes.py`) and two old ones updated (the console symbol
  expectations in `tests/test_harden_streams.py`).
- A first pass of the suite on 3.12 under load failed one approval-gate test
  (`test_synapse1`), as the CHANGELOG already notes for that test; it passed
  on the rerun.
- Benchmarks re-run (same code on the hot paths; the machine was less busy):
  hook cold 3598 ms / warm 389 ms (was 5936 / 736), ledger full 1231 ms /
  quick 424 ms (was 2266 / 764), loops and orphans identical. The gaps are
  machine load, not a code change, so the README's committed figures stay.
- Pass B (same hats on the new code): rebuilt sdist and wheel, `twine check
  --strict` passes; fresh venv install; `--version`, `demo`, `demo budget`,
  no-argument help, `pip check` re-run from the rebuilt wheel; README install
  block and CHANGELOG claims matched the output.
- Recommended next release: **0.3.0**, additive (see PUBLISH-CHECKLIST.md).
