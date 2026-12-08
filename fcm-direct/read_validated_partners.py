#!/usr/bin/env python3
"""
READ MyGate's validated-partner auto-approve config (safe GET).

GET /ecom/v1/validatedpartners?userid=&flatid=
Returns the partners eligible for server-side auto-approve and their current
opt-in state. This is MyGate's NATIVE "auto-approve deliveries from <partner>"
feature — the real always-on path (no push reception needed: MyGate approves
on its own backend when an enabled partner's delivery agent reaches the gate).
"""
import json
import os
from pathlib import Path
import httpx

REPO = Path(__file__).resolve().parent.parent
AUTH = Path(os.environ.get("MYGATE_AUTH_PATH", str(REPO / ".mygate_auth.json")))


def main() -> int:
    auth = json.loads(AUTH.read_text())
    headers = {
        "access-key": auth["access_key"],
        "user-id": str(auth["user_id"]),
        "deviceid": auth["deviceid"],
        "app-client": auth.get("app_client", "N"),
        "app-version": auth.get("app_version", "7.25.3"),
        "app-client-os-version": "33",
        "accept": "application/json",
        "user-agent": auth.get("user_agent", "okhttp/4.12.0"),
        "accept-encoding": "gzip",
    }
    params = {"userid": str(auth["user_id"]), "flatid": auth["active_flatid"]}
    url = "https://app.mygate.in/ecom/v1/validatedpartners"
    with httpx.Client(timeout=30) as c:
        r = c.get(url, headers=headers, params=params)
    print(f"GET {url}?userid=…&flatid=…  HTTP {r.status_code}")
    try:
        j = r.json()
    except Exception:
        print("non-JSON:", r.text[:600]); return 1
    print(json.dumps(j, indent=2, ensure_ascii=False)[:3000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
