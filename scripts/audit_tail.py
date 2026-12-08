#!/usr/bin/env python3
"""
Pretty-print the bridge audit log (data/audit.jsonl).

The bridge writes audit entries with an `evt` field. This tail reader
supports the current event names and degrades gracefully when the log
is absent.

Usage:
  scripts/audit_tail.py              # last 20 entries
  scripts/audit_tail.py -n 50        # last 50
  scripts/audit_tail.py --follow     # tail -f style
  scripts/audit_tail.py --skipped    # only skipped decisions
  scripts/audit_tail.py --approved   # only approved decisions

Location: $MYGATE_DATA_DIR/audit.jsonl, or data/audit.jsonl at the repo root.
"""
from __future__ import annotations
import argparse
import json
import os
import time
from pathlib import Path

def _audit_path() -> Path:
    data_dir = os.environ.get("MYGATE_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "audit.jsonl"
    return Path(__file__).resolve().parent.parent / "data" / "audit.jsonl"

def fmt(d: dict) -> str:
    ev = d.get("evt") or d.get("event") or "?"
    ts = d.get("ts_iso") or d.get("ts") or ""
    if isinstance(ts, (int, float)):
        ts = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts))
    provider = d.get("provider") or d.get("partner") or "-"
    title = (d.get("title") or d.get("text") or "")[:60]
    return f"{ts}  {ev:24s}  provider={provider:16s}  {title!r}  {json.dumps(d)[:100]}"

def main() -> int:
    p = argparse.ArgumentParser(description="Tail the bridge audit log (audit.jsonl).")
    p.add_argument("-n", type=int, default=20, help="how many lines (default 20)")
    p.add_argument("--follow", "-f", action="store_true", help="tail -f mode")
    p.add_argument("--skipped", action="store_true", help="only skipped decisions")
    p.add_argument("--approved", action="store_true", help="only approved decisions")
    args = p.parse_args()
    audit = _audit_path()
    if not audit.exists():
        print(f"(no audit log yet at {audit})")
        return 0
    def matches(d: dict) -> bool:
        ev = str(d.get("evt") or d.get("event") or "")
        if args.skipped and ev not in ("skipped", "auto_approve_skipped", "deny", "notify_only"):
            return False
        if args.approved and ev not in ("approved", "auto_approve"):
            return False
        return True
    def emit(line: str) -> None:
        try:
            d = json.loads(line)
        except Exception:
            return
        if matches(d):
            print(fmt(d))
    with audit.open() as f:
        lines = f.readlines()
    for line in lines[-args.n:]:
        emit(line)
    if not args.follow:
        return 0
    pos = audit.stat().st_size
    print("--- following (Ctrl-C to quit) ---", flush=True)
    try:
        while True:
            time.sleep(0.5)
            sz = audit.stat().st_size
            if sz > pos:
                with audit.open() as f:
                    f.seek(pos)
                    for line in f:
                        emit(line)
                    pos = f.tell()
            elif sz < pos:
                pos = 0
    except KeyboardInterrupt:
        return 0
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
