# Changelog

## Unreleased

- Repeat-call guard for hook mode (`shortleash hook install --loop-guard`): a per-session log of tool-call fingerprints (tool name + SHA-256 of the whole input; white space collapsed only in a Bash command; the input itself is never stored). Default metric is the same call N times in a row (warn at 6); a window metric is optional. **Refusing is off by default**: `--loop-deny N` (at least 12 unless `--force-low`) turns it on, a refused call is not recorded, and a project `.shortleash.toml` cannot set a deny below 12. Warnings use `additionalContext` and `systemMessage` and never send an `allow`. Append-only state (no rewrite, so no lost lines), `hook uninstall` removes the saved settings, `hook status` warns when a shared matcher group hides tools from the guard. Optional spend-velocity warning. The README lists the false positives (test re-runs, polling, re-reads) and the measured per-call cost.

## 0.2.0

- `shortleash init` (hook plus a starter `.shortleash.toml`: $5, 10 spawns, 30 minutes) and `shortleash report` (cost per agent and day from the history file).
- State folders are created 0700 and history/hook files 0600; the history is appended with one write; hook session files older than 7 days are pruned when a session starts.
- A warning when the built-in price table is more than 90 days old; a test that every price key resolves.
- README opens with "a seatbelt, not a sandbox".
- Spawn-storm guard: `--max-spawns` now explains itself. When it trips, the receipt says what to do and that the run stops quickly, not instantly.
- The receipt names the culprit: `38 spawns, 71% of tokens in agent Explore` (new `culprit` and `agents` fields in the JSON receipt).
- `.shortleash.toml`: per-repo limits (budget, max_spawns, max_tokens, timeout, forecast, profile). Flags win over the file. `--config`, `--no-config`.
- Early-warning forecast at 20%, 50% and 80% of a budget or token cap, at the pace so far. `--no-forecast` turns it off.
- `shortleash hook install | uninstall | status`: a Claude Code PreToolUse hook that denies the subagent start past a per-session cap, and a SubagentStart hook that records agent types. Your own hooks are never changed. It fails open and cannot stop a running subagent; the README lists what it cannot do.

## 0.1.5 - 2026-11-27 (published on PyPI, from main)

- Receipts now redact secret-bearing header values in the wrapped command, not only flag names: `-H "x-api-key: ..."`, `--header "Authorization: ..."`, `Cookie:` and other headers whose name contains key/token/secret/password/auth/cookie/credential/bearer/signature/session; curl `-u user:pw`, `-b`, `--oauth2-bearer`. Secrets inside URLs and bare positionals are still stored as typed; the README says so.
- Code style: added a minimal `[tool.ruff]` config (E, F, W, I, UP), ran `ruff format` and applied the safe fixes (import order, quoted annotations). No behaviour change; the printf-style and `stdout=PIPE` rewrites were left alone on purpose.

## 0.1.4 - 2026-11-27 (published on PyPI, from main)

- New `shortleash demo`: watch the leash kill a fake runaway agent in about a second, with no agent, API key or cost.
- New `shortleash check`: tells you whether claude is on PATH, whether the state folder is writable and how old the built-in price table is.
- Fixed: on Windows legacy code pages the receipt no longer prints literal `\u2500` escapes.
- Branded README with banner and a real demo transcript; `--help` and the "no command given" error now show example commands.
- README now opens with a 10-second path and an honest statement of scope.
## 0.1.5 (feat/r10 line, never published under this number; folded into 0.2.0)

- Release workflow: the tag check read a version from `pyproject.toml` that does not exist here (the version is dynamic), so a correct tag failed. The check now compares the tag with the version in the built file names (`.github/scripts/release_check.py`), and refuses a tag whose commit is not on `main`.
- CI builds the source archive and runs the tests from the unpacked archive.
- Receipts no longer mangle ordinary words: `disk-usage-report` and `basic functionality` in a prompt are left alone, and `--author` is not treated as a secret (`auth` now matches only as a whole word: `--auth`, `--oauth`, `--authorization`).
- Receipts redact more: `-uuser:pass`, `https://user:pass@host/x` (the `user:pass@` part) and `password:value`.
- README: the 8 million character line skip, the echo queue counting pieces rather than lines, `claude-3-haiku` being priced as Haiku 4.5, and 1-hour cache writes not being modelled are now written down.

## 0.1.4 (feat/r10 line, never published under this number; folded into 0.2.0)

- `run --fleet`: if stderr is closed early (`... 2>&1 | head -1`) the agent now still starts and the fleet claim is released, instead of leaking the claim and never running.
- An agent printing one enormous output line no longer balloons memory: lines over 8 MB are skipped (with a warning in the receipt) instead of being buffered whole.
- Receipts redact more secrets: `Authorization`/`Cookie` headers (`-H`/`--header`), `--auth`, `--bearer`, `--credential`, `--cookie`, `-u`/`--user`, and bare `sk-...`, `Bearer ...`, GitHub, Slack and AWS tokens. Receipt files are written with mode 0600.
- Built-in price table updated to Anthropic's published rates (Opus 4.5 and later $5/$25, Haiku 4.5 $1/$5, Sonnet 5 $2/$10, plus Opus 4.1/4 at $15/$75 and Haiku 3.5 at $0.80/$4). `PRICING_AS_OF` is now 2026-10-24.
- `python -m unittest discover -s tests -t .` works as well as `-s tests`.
- Package metadata: authors, changelog URL, Python 3.14 classifier. `pip install shortleash` is the documented install.

## 0.1.3

- Previous release.
