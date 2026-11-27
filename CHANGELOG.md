# Changelog

## 0.1.5 - 2026-11-27

- Receipts now redact secret-bearing header values in the wrapped command, not only flag names: `-H "x-api-key: ..."`, `--header "Authorization: ..."`, `Cookie:` and other headers whose name contains key/token/secret/password/auth/cookie/credential/bearer/signature/session; curl `-u user:pw`, `-b`, `--oauth2-bearer`. Secrets inside URLs and bare positionals are still stored as typed; the README says so.
- Code style: added a minimal `[tool.ruff]` config (E, F, W, I, UP), ran `ruff format` and applied the safe fixes (import order, quoted annotations). No behaviour change; the printf-style and `stdout=PIPE` rewrites were left alone on purpose.

## 0.1.4 - 2026-11-27

- New `shortleash demo`: watch the leash kill a fake runaway agent in about a second, with no agent, API key or cost.
- New `shortleash check`: tells you whether claude is on PATH, whether the state folder is writable and how old the built-in price table is.
- Fixed: on Windows legacy code pages the receipt no longer prints literal `\u2500` escapes.
- Branded README with banner and a real demo transcript; `--help` and the "no command given" error now show example commands.
- README now opens with a 10-second path and an honest statement of scope.
