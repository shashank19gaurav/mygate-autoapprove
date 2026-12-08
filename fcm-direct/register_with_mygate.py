#!/usr/bin/env python3
"""
Register our SERVERLESS FCM token with MyGate's backend push registry.

WHY: The serverless listener (fcm_listener.py) holds a live MCS connection to
Google and owns a valid FCM token for MyGate's Firebase project (MyGate's Firebase project).
But it receives ZERO pushes because MyGate's *backend* has never been told this
token exists. Google only delivers what MyGate sends; MyGate only sends to
tokens in its own per-device registry (POST /user/v3/gcm).

This script posts our token to that registry under a BRAND-NEW deviceid so it
EXISTS alongside (never overwrites) the phone and other device rows. MyGate fans
out gate/approval pushes to every device in the user's list, proven by
multiple devices receiving for weeks.

SAFETY:
  * Uses a fresh UUID deviceid → additive, identifiable, reversible.
  * Never touches the phone deviceid or its gcmid.
  * Exact replay of the live-captured 7.25.3 contract → indistinguishable from
    the real app, near-zero ban risk.
  * Idempotent: persists our chosen deviceid so re-runs update the same row.

Contract (live_captured):
  POST https://app.mygate.in/user/v3/gcm
  {"userid","deviceid","gcmid","type":"N","appversion":"7.25.3"}
  -> {"es":"0","message":"success"}

Usage:
  register_with_mygate.py [--check]
  --check validates that .mygate_auth.json and .fcm_token.txt exist and are
  non-empty, prints OK or an actionable error, and exits 0/2 without network.
"""
import argparse
import json
import os
import sys
import uuid
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
AUTH = Path(os.environ.get("MYGATE_AUTH_PATH", str(REPO / ".mygate_auth.json")))
TOKEN = HERE / ".fcm_token.txt"
DEVID_STORE = HERE / ".mygate_serverless_deviceid.txt"

URL = "https://app.mygate.in/user/v3/gcm"


def _check() -> int:
    problems = []
    if not AUTH.is_file() or not AUTH.read_text(encoding="utf-8").strip():
        problems.append(f"missing or empty auth file: {AUTH} (obtain .mygate_auth.json per docs/AUTH.md, e.g. scripts/bootstrap_auth.py --check)")
    if not TOKEN.is_file() or not TOKEN.read_text(encoding="utf-8").strip():
        problems.append(f"missing or empty FCM token file: {TOKEN} (run fcm_listener.py once to mint a token, step 4 in README)")
    if problems:
        for p in problems:
            print(f"ERROR: {p}", file=sys.stderr)
        return 2
    print("OK: .mygate_auth.json and .fcm_token.txt present and non-empty")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Register the serverless FCM token with MyGate (POST /user/v3/gcm).",
        epilog="Run --check to validate .mygate_auth.json and .fcm_token.txt without network.",
    )
    ap.add_argument("--check", action="store_true",
                    help="validate auth and token files exist and are non-empty, print OK/error, exit 0/2 without network")
    args = ap.parse_args(argv)
    if args.check:
        return _check()

    try:
        sys.path.insert(0, str(REPO))
        from bridge.env import load_dotenv
        load_dotenv()
    except Exception:
        pass

    if not AUTH.is_file():
        print(f"ERROR: missing auth file: {AUTH} (obtain .mygate_auth.json per docs/AUTH.md)", file=sys.stderr)
        return 2
    if not TOKEN.is_file() or not TOKEN.read_text(encoding="utf-8").strip():
        print(f"ERROR: missing or empty FCM token file: {TOKEN} (run fcm_listener.py once to mint a token)", file=sys.stderr)
        return 2
    try:
        auth = json.loads(AUTH.read_text())
    except (OSError, ValueError) as e:
        print(f"ERROR: could not read auth file {AUTH}: {e}", file=sys.stderr)
        return 2
    token = TOKEN.read_text().strip()
    if not token:
        print("FATAL: empty serverless FCM token", file=sys.stderr)
        return 2

    phone_devid = auth["deviceid"]

    # Stable, fresh deviceid for our serverless device (reused across re-runs).
    if DEVID_STORE.exists():
        our_devid = DEVID_STORE.read_text().strip()
    else:
        our_devid = str(uuid.uuid4())
        DEVID_STORE.write_text(our_devid + "\n")

    assert our_devid != phone_devid, "refuse: would collide with phone deviceid"

    body = {
        "userid": str(auth["user_id"]),
        "deviceid": our_devid,
        "gcmid": token,
        "type": "N",
        "appversion": auth.get("app_version", "7.25.3"),
    }

    # Headers mirror the real app. access-key is user-scoped; we present OUR new
    # deviceid in the header so it matches the body (a device registering itself).
    headers = {
        "access-key": auth["access_key"],
        "user-id": str(auth["user_id"]),
        "deviceid": our_devid,
        "app-client": auth.get("app_client", "N"),
        "app-version": auth.get("app_version", "7.25.3"),
        "app-client-os-version": "33",
        "accept": "application/json",
        "content-type": "application/json; charset=UTF-8",
        "user-agent": auth.get("user_agent", "okhttp/4.12.0"),
        "accept-encoding": "gzip",
    }

    print(f"phone deviceid (untouched): {phone_devid[:8]}…")
    print(f"our serverless deviceid:    {our_devid}")
    print(f"our serverless gcmid length: {len(token)} chars")
    print(f"POST {URL}")

    with httpx.Client(timeout=30) as c:
        r = c.post(URL, headers=headers, json=body)

    print(f"HTTP {r.status_code}")
    try:
        j = r.json()
    except Exception:
        print("non-JSON response:", r.text[:500])
        return 1

    print("response:", json.dumps(j, ensure_ascii=False))
    es = str(j.get("es"))
    if r.status_code == 200 and es == "0":
        print("\n✅ REGISTERED — our serverless token is now in MyGate's push registry.")
        print("   MyGate will fan out gate/approval pushes to this device too.")
        print("   Watch fcm_listener for the first real PUSH RECEIVED line.")
        return 0
    print(f"\n⚠️  Registration not confirmed (es={es!r}). No change made to phone.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
