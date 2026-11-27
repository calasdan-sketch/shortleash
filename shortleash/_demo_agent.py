"""A fake agent for `shortleash demo`: prints Claude Code style telemetry for a
run that keeps growing. It calls no API and costs nothing."""

import argparse
import json
import sys
import time


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--turns", type=int, default=20)
    p.add_argument("--delay", type=float, default=0.3)
    args = p.parse_args(argv)
    print(
        json.dumps({"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}),
        flush=True,
    )
    for i in range(args.turns):
        n = int(15000 * (1 + i * 0.15))
        print(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "text", "text": f"Working on step {i + 1}..."}
                        ],
                        "usage": {
                            "input_tokens": n,
                            "output_tokens": int(n * 0.3),
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 0,
                        },
                    },
                }
            ),
            flush=True,
        )
        time.sleep(args.delay)
    print(
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "done",
            }
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
