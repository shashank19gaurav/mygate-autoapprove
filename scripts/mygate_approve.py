#!/usr/bin/env python3
"""
mygate_approve.py — approve (or deny) a pending MyGate gate-entry.

Wraps `mygate_api.approve` / `mygate_api.deny`. Use this directly from cron,
Hermes skills, ad-hoc shell, or as the actuator of last resort. Do NOT
re-implement the HTTP call elsewhere — extend mygate_api.py instead.

USAGE
    ./mygate_approve.py --notification-id <hex>       # approve specific id
    ./mygate_approve.py --latest                      # approve the single pending entry
                                                      #   (fails if 0 or >1 pending)
    ./mygate_approve.py --latest --any                # approve the most recently
                                                      #   posted pending entry even if
                                                      #   multiple are queued
    ./mygate_approve.py --notification-id <hex> --deny

Exit codes
    0  approved/denied successfully
    1  auth/API failure
    2  no pending entry to act on (with --latest)
    3  ambiguous (>1 pending) and --any not set
    4  bad CLI args
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

def _api():
    from bridge.mygate_api import (  # noqa: E402
        AuthError,
        MyGateApiError,
        PendingEntry,
        approve,
        deny,
        list_pending,
    )
    return AuthError, MyGateApiError, PendingEntry, approve, deny, list_pending


def pick_latest(items):
    """Heuristic: most recently posted (highest posted_at_ms). Falls back to
    last-in-list when timestamps are missing — MyGate returns them ordered
    newest-first in observed traffic."""
    if not items:
        return None
    with_ts = [i for i in items if i.posted_at_ms]
    if with_ts:
        return max(with_ts, key=lambda i: i.posted_at_ms or 0)
    return items[0]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--notification-id", help="explicit MyGate notification_id (hex)")
    g.add_argument("--latest", action="store_true", help="resolve via /notif/v2/validation/active")
    ap.add_argument("--any", action="store_true",
                    help="with --latest, allow >1 pending and pick the most recent")
    ap.add_argument("--deny", action="store_true",
                    help="deny (valstatus=D) instead of approve (valstatus=A)")
    ap.add_argument("--response-label", help="approve/deny label sent with valstatus (e.g. 'Allow once'). "
                                              "Auto-inferred when omitted.")
    ap.add_argument("--json", action="store_true", help="emit the actuator result as JSON")
    args = ap.parse_args()

    AuthError, MyGateApiError, _PE, approve, deny, list_pending = _api()
    verb_fn = deny if args.deny else approve
    label = args.response_label

    if args.notification_id:
        nid = args.notification_id
    else:
        try:
            pending = list_pending()
        except AuthError as e:
            print(f"AUTH: {e}", file=sys.stderr)
            return 1
        except MyGateApiError as e:
            print(f"API: {e}", file=sys.stderr)
            return 1
        if not pending:
            print("no pending entries", file=sys.stderr)
            return 2
        if len(pending) > 1 and not args.__dict__.get("any"):
            print(f"{len(pending)} pending — refusing to act ambiguously. "
                  f"Re-run with --any or pass --notification-id explicitly.",
                  file=sys.stderr)
            for i in pending:
                print(f"  - {i.notification_id} | {i.partner or '?'} | {i.visitor_name or '?'}",
                      file=sys.stderr)
            return 3
        picked = pick_latest(pending)
        if picked is None:
            return 2
        nid = picked.notification_id
        # Use the UI label MyGate itself suggests if we don't have an override.
        if label is None and picked.response_label:
            label = picked.response_label

    try:
        result = verb_fn(notification_id=nid, response_label=label)
    except AuthError as e:
        print(f"AUTH: {e}", file=sys.stderr)
        return 1
    except MyGateApiError as e:
        print(f"API: {e}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        ok = "OK" if result.get("ok") else "FAIL"
        print(f"{ok}  verb={result.get('verb')}  status={result.get('status')}  "
              f"notification_id={nid}  err={result.get('error') or '-'}")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
