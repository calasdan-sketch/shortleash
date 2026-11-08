"""Mutation sanity check (Round 5): flip one key condition at a time in the
source, run the Round 5 tests, and report whether they noticed. Every mutant
must be KILLED. The source file is always restored. Run from the repo root:

    python3 sim/mutation_check.py
"""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MUTANTS = [
    ("shortleash/hook.py", "        if stop:\n            return _halted(event, stop, stdout)",
     "        if False:\n            return _halted(event, stop, stdout)"),
    ("shortleash/guard.py", "            if stop:\n                self._trip(",
     "            if False:\n                self._trip("),
    ("shortleash/cli.py",
     "        if stop:\n            print(f\"shortleash: error: {halt_mod.describe(stop)}. Nothing",
     "        if False:\n            print(f\"shortleash: error: {halt_mod.describe(stop)}. Nothing"),
    ("shortleash/halt.py", "        os.lstat(p)\n    except OSError:\n        return None",
     "        os.stat(p)\n    except OSError:\n        return None\n    if os.path.isdir(p):\n        return None"),
    ("shortleash/cli.py", "return \"'\" + t if t[:1] in", "return t if t[:1] in"),
    ("shortleash/doctor.py", "if prog and not _program_exists(prog):",
     "if prog and _program_exists(prog):"),
    ("shortleash/chain.py", "            if good != h:", "            if False:"),
]


def main() -> int:
    survived = 0
    for rel, old, new in MUTANTS:
        path = os.path.join(ROOT, rel)
        with open(path, encoding="utf-8") as f:
            src = f.read()
        if old not in src:
            print("STALE   ", rel, old[:40].replace("\n", " "))
            survived += 1
            continue
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(src.replace(old, new, 1))
            r = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "-x", "-p",
                 "no:cacheprovider", "tests/test_r5b_halt_doctor_props.py"],
                cwd=ROOT, capture_output=True, text=True, timeout=300)
        finally:
            with open(path, "w", encoding="utf-8") as f:
                f.write(src)
        killed = r.returncode != 0
        survived += 0 if killed else 1
        print("KILLED  " if killed else "SURVIVED", rel, old[:40].replace("\n", " "))
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
