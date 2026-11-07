#!/usr/bin/env python3
"""Ledger benchmark: how long a daily-cap check takes as the day's sessions
pile up (what `--daily-budget` pays on every hook call).

Builds a SYNTHETIC ledger (N sessions, L lines each, all written today) in a
temp directory and times `ledger.today_spend()` with the quick read (first and
last line only) and with the full read of every file (the 0.3.0 behaviour).

    python3 bench/bench_ledger.py --sessions 1500 --lines 150

No network, nothing outside the temp directory.
"""

import argparse
import json
import os
import statistics
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions", type=int, default=1500)
    ap.add_argument("--lines", type=int, default=150)
    ap.add_argument("--repeat", type=int, default=5)
    a = ap.parse_args()
    home = tempfile.mkdtemp(prefix="sl-bench-ledger-")
    os.environ["SHORTLEASH_HOME"] = home
    from shortleash import ledger
    d = ledger.ledger_dir()
    os.makedirs(d)
    start, _ = ledger.day_bounds()
    t0 = start + 60
    for i in range(a.sessions):
        with open(os.path.join(d, f"{i:032x}.jsonl"), "w") as f:
            for k in range(a.lines):
                f.write(json.dumps({"t": t0 + k, "c": round(0.01 * (k + 1), 6),
                                    "p": f"proj-{i % 20}"},
                                   separators=(",", ":")) + "\n")

    def timed(fn):
        out = []
        for _ in range(a.repeat):
            t = time.perf_counter()
            fn()
            out.append((time.perf_counter() - t) * 1000)
        return statistics.median(out)

    quick = timed(ledger.today_spend)
    saved = ledger._quick_lines
    ledger._quick_lines = lambda *args: []  # force the full read
    full = timed(ledger.today_spend)
    ledger._quick_lines = saved
    same = abs(ledger.today_spend() - sum(0.01 * a.lines for _ in range(a.sessions))) < 1e-6
    print(f"{a.sessions} sessions x {a.lines} lines: full read {full:.0f} ms, "
          f"quick read {quick:.0f} ms (same total: {same})")
    import shutil
    shutil.rmtree(home, ignore_errors=True)
    return 0 if same else 1


if __name__ == "__main__":
    raise SystemExit(main())
