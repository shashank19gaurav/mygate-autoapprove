#!/usr/bin/env python3
"""
mygate_pending.py — list what's currently pending your approval at the gate.

Wraps `mygate_api.list_pending`. All the durable contract lives in
`mygate_api.py` — do NOT re-implement the HTTP call here.

Modes:
    ./mygate_pending.py                # human one-shot
    ./mygate_pending.py --json         # machine-readable one-shot (jq-friendly)
    ./mygate_pending.py --watch 15     # poll every 15s, print only on change

Exit codes:
    0  ok (regardless of whether anything is pending)
    1  no auth / API error
    2  unknown flag
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

# Make `scripts/` importable when run from anywhere.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

def _api():
    from bridge.mygate_api import (  # noqa: E402
        AuthError,
        MyGateApiError,
        PendingEntry,
        list_pending,
    )
    return AuthError, MyGateApiError, PendingEntry, list_pending


def _fmt_human(items) -> str:
    if not items:
        return "no pending approvals"
    lines = [f"{len(items)} pending:"]
    for it in items:
        bits = [it.notification_id]
        if it.partner:      bits.append(f"partner={it.partner}")
        if it.visitor_name: bits.append(f"name={it.visitor_name}")
        if it.title:        bits.append(f"title={it.title!r}")
        lines.append("  - " + "  ".join(bits))
    return "\n".join(lines)


def _fmt_json(items: list[PendingEntry]) -> str:
    return json.dumps([asdict(i) for i in items], indent=2, default=str)


def _snapshot_key(items: list[PendingEntry]) -> tuple[str, ...]:
    return tuple(i.notification_id for i in items)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true", help="emit JSON list")
    ap.add_argument("--watch", type=int, metavar="SEC",
                    help="poll every SEC seconds; only print when the set of pending ids changes")
    args = ap.parse_args()

    AuthError, MyGateApiError, _PE, list_pending = _api()

    def fetch_once():
        try:
            return list_pending()
        except AuthError as e:
            print(f"AUTH: {e}", file=sys.stderr)
            return 1
        except MyGateApiError as e:
            print(f"API: {e}", file=sys.stderr)
            return 1

    if args.watch is None:
        result = fetch_once()
        if isinstance(result, int):
            return result
        print(_fmt_json(result) if args.json else _fmt_human(result))
        return 0

    last_key = None
    while True:
        result = fetch_once()
        if isinstance(result, int):
            # Don't exit on transient API errors during watch — back off and retry.
            time.sleep(max(args.watch, 5))
            continue
        key = _snapshot_key(result)
        if key != last_key:
            print(_fmt_json(result) if args.json else _fmt_human(result), flush=True)
            print("---", flush=True)
            last_key = key
        time.sleep(args.watch)


if __name__ == "__main__":
    sys.exit(main())
