#!/usr/bin/env python3
"""Best-effort MyGate auth bootstrap.

Implements the mobile OTP login flow captured in the MyGate API catalog:
validate (trigger OTP) -> login (OTP exchange for api_key) -> user info
(resolve the active flat). Writes .mygate_auth.json with mode 600.

This flow is experimental and has not been live-tested against MyGate.
If it fails for you, use the manual capture fallback in docs/AUTH.md.

Usage:
    python scripts/bootstrap_auth.py --check
    python scripts/bootstrap_auth.py --phone 9876543210
    python scripts/bootstrap_auth.py --phone 9876543210 --otp 123456
"""

import argparse
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path

import httpx

APP_CLIENT = "N"
USER_AGENT = "okhttp/4.12.0"
OS_VERSION = 33
MODEL = "mygate-autoapprove"


class BootstrapError(Exception):
    """Actionable bootstrap failure (message is safe to show the user)."""


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Bootstrap a MyGate auth profile (.mygate_auth.json)."
    )
    parser.add_argument("--check", action="store_true",
                        help="Print the planned flow and exit 0 (no network).")
    parser.add_argument("--phone", default=None,
                        help="Registered mobile number (required for a real run).")
    parser.add_argument("--otp", default=None,
                        help="OTP code. If omitted, validate is called and you are prompted.")
    parser.add_argument("--device-id", default=None,
                        help="Device id (default: a fresh uuid4).")
    parser.add_argument("--out", default=".mygate_auth.json",
                        help="Output path (default: .mygate_auth.json).")
    parser.add_argument("--host", default="https://app.mygate.in",
                        help="API host (default: https://app.mygate.in).")
    parser.add_argument("--app-version", default="7.25.3",
                        help="MyGate app version (default: 7.25.3).")
    return parser.parse_args(argv)


def mask(value, keep_start=2, keep_end=2):
    value = str(value or "")
    if len(value) <= keep_start + keep_end:
        return "***"
    return value[:keep_start] + "***" + value[-keep_end:]


def _es_is_ok(data):
    return str(data.get("es")) == "0"


def post_json(client, url, payload, headers=None, step="request"):
    try:
        resp = client.post(url, json=payload, headers=headers or {})
    except httpx.HTTPError as exc:
        raise BootstrapError(f"{step} failed: network error ({exc}). "
                             "Check connectivity and that {0} is reachable, "
                             "then rerun.".format(url)) from exc
    if resp.status_code != 200:
        raise BootstrapError(
            f"{step} failed: HTTP {resp.status_code} from {url}. "
            "The API may be down or the app version may be stale; "
            "try --app-version with the version from your MyGate app, "
            "or use the manual fallback in docs/AUTH.md."
        )
    try:
        data = resp.json()
    except ValueError as exc:
        raise BootstrapError(
            f"{step} failed: response was not JSON. "
            "The API may have changed; use the manual fallback in docs/AUTH.md."
        ) from exc
    if not isinstance(data, dict):
        raise BootstrapError(f"{step} failed: unexpected response shape.")
    if not _es_is_ok(data):
        detail = data.get("message") or "no message from server"
        raise BootstrapError(
            f"{step} failed: server returned es={data.get('es')!r} ({detail}). "
            "Check the phone number and OTP, then rerun."
        )
    return data


def call_validate(client, host, phone):
    url = f"{host.rstrip('/')}/auth/v2/user/validate"
    payload = {"uname": phone, "country_code": "91", "device_type": "N"}
    return post_json(client, url, payload, step="validate")


def call_login(client, host, phone, otp, device_id, app_version):
    url = f"{host.rstrip('/')}/auth/v2/login"
    payload = {
        "username": phone,
        "version": 3,
        "password": otp,
        "deviceid": device_id,
        "type": "N",
        "osversion": OS_VERSION,
        "model": MODEL,
        "appversion": app_version,
    }
    return post_json(client, url, payload, step="login")


def call_info(client, host, user_id, device_id, access_key, app_version):
    url = f"{host.rstrip('/')}/user/v3/info"
    payload = {
        "osversion": OS_VERSION,
        "model": MODEL,
        "appversion": app_version,
        "deviceid": device_id,
        "type": "N",
        "permissions": ["READ_CONTACTS", "NOTIFICATION", "CAMERA"],
        "userid": user_id,
        "showallflats": "1",
        "version": "4",
    }
    headers = {
        "access-key": access_key,
        "user-id": user_id,
        "deviceid": device_id,
        "app-client": APP_CLIENT,
        "app-version": app_version,
        "Content-Type": "application/json",
    }
    return post_json(client, url, payload, headers=headers, step="user info")


def resolve_flat(info, login):
    """Return (flatid, flatname, societyid, societyname, blockname)."""
    flats = info.get("flats") or []
    active = info.get("activeflat")
    chosen = None
    if active is not None:
        active = str(active)
        for flat in flats:
            if str(flat.get("flatid")) == active:
                chosen = flat
                break
        if chosen is None:
            raise BootstrapError(
                f"Server said active flat is {mask(active)} but that flat was not "
                "in the flats list. The account shape may have changed; "
                "use the manual fallback in docs/AUTH.md."
            )
    elif len(flats) == 1:
        chosen = flats[0]
    elif len(flats) > 1:
        print("Your account has multiple flats:")
        for idx, flat in enumerate(flats, 1):
            print(f"  {idx}. flatname={flat.get('flatname')!r} "
                  f"flatid={mask(flat.get('flatid'))} "
                  f"society={flat.get('societyname')!r}")
        try:
            answer = input("Enter the number of the active flat: ").strip()
        except EOFError as exc:
            raise BootstrapError(
                "No flat selected. Rerun interactively or set the active flat "
                "in the MyGate app, then rerun."
            ) from exc
        try:
            idx = int(answer)
        except ValueError as exc:
            raise BootstrapError(
                f"Invalid flat selection {answer!r}; enter a number from the list."
            ) from exc
        if not 1 <= idx <= len(flats):
            raise BootstrapError(
                f"Flat selection {idx} is out of range (1-{len(flats)})."
            )
        chosen = flats[idx - 1]

    if chosen is not None:
        flatid = chosen.get("flatid")
        flatname = chosen.get("flatname")
        societyid = chosen.get("societyid") or info.get("societyid")
        societyname = chosen.get("societyname") or info.get("societyname")
        blockname = chosen.get("buildingname") or info.get("buildingname")
    else:
        flatid = info.get("activeflat") or login.get("flatid")
        flatname = login.get("flatname")
        societyid = info.get("societyid") or login.get("societyid")
        societyname = info.get("societyname") or login.get("societyname")
        blockname = info.get("buildingname") or login.get("buildingname")

    missing = [name for name, val in (
        ("active_flatid", flatid), ("active_flatname", flatname),
    ) if val in (None, "")]
    if missing:
        raise BootstrapError(
            f"Login succeeded but the active flat could not be resolved "
            f"(missing: {', '.join(missing)}). The response shape may have "
            "changed; use the manual fallback in docs/AUTH.md and fill "
            ".mygate_auth.json by hand."
        )
    return flatid, flatname, societyid, societyname, blockname


def build_profile(host, user_id, device_id, access_key, flat_fields, app_version):
    flatid, flatname, societyid, societyname, blockname = flat_fields
    return {
        "host": host,
        "user_id": user_id,
        "deviceid": device_id,
        "access_key": access_key,
        "active_flatid": flatid,
        "active_flatname": flatname,
        "societyid": societyid,
        "societyname": societyname,
        "blockname": blockname,
        "app_version": app_version,
        "app_client": APP_CLIENT,
        "user_agent": USER_AGENT,
    }


def write_profile(out_path, profile):
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".mygate_auth.", dir=str(out.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(profile, fh, indent=2)
            fh.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, out)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    os.chmod(out, 0o600)


def run(args):
    host = args.host.rstrip("/")
    device_id = args.device_id or str(uuid.uuid4())
    phone = args.phone
    otp = args.otp

    if otp is None:
        print(f"Step 1/3: validate {mask(phone)} to trigger the OTP...")
        with httpx.Client(timeout=15.0) as client:
            validate = call_validate(client, host, phone)
        if not validate.get("is_existing_user"):
            print(
                "validate did not trigger an OTP (this phone is not an "
                "existing MyGate user, or no OTP was sent). Request the OTP "
                "in the MyGate app first, then rerun with --otp <code>."
            )
            return 2
        print("OTP sent. Check your phone for the code.")
        try:
            otp = input("Enter the OTP: ").strip()
        except EOFError:
            print("No OTP entered. Rerun with --otp <code>.")
            return 2
        if not otp:
            print("Empty OTP. Rerun with --otp <code>.")
            return 2

    print("Step 2/3: login with the OTP...")
    print("Step 3/3: fetching user info to resolve the active flat...")
    with httpx.Client(timeout=15.0) as client:
        login = call_login(client, host, phone, otp, device_id, args.app_version)
        access_key = login.get("api_key")
        user_id = login.get("userid") or login.get("user_id")
        missing = [name for name, val in
                   (("api_key", access_key), ("userid", user_id)) if not val]
        if missing:
            raise BootstrapError(
                f"Login succeeded but the response is missing {', '.join(missing)}. "
                "The API shape may have changed; use the manual fallback in "
                "docs/AUTH.md and fill .mygate_auth.json by hand."
            )
        info = call_info(client, host, user_id, device_id, access_key,
                         args.app_version)

    flat_fields = resolve_flat(info, login)
    profile = build_profile(host, user_id, device_id, access_key,
                            flat_fields, args.app_version)
    write_profile(args.out, profile)
    print(f"Wrote {args.out} (mode 600).")
    print(f"phone={mask(phone)} user_id={mask(user_id)} "
          f"flat={profile['active_flatname']!r} "
          f"flatid={mask(profile['active_flatid'])} "
          f"society={profile['societyname']!r}")
    return 0


CHECK_TEXT = """\
Planned MyGate auth bootstrap flow (no network, no secrets):

1. POST {host}/auth/v2/user/validate
   body: {{"uname": <phone>, "country_code": "91", "device_type": "N"}}
   Triggers the login OTP. Requires is_existing_user=true.
2. POST {host}/auth/v2/login
   body: {{"username": <phone>, "version": 3, "password": <OTP>,
           "deviceid": <uuid>, "type": "N", "osversion": 33,
           "model": "mygate-autoapprove", "appversion": "{app_version}"}}
   Returns api_key (sent later as the access-key header) and userid.
3. POST {host}/user/v3/info
   headers: access-key, user-id, deviceid, app-client N, app-version
   Resolves activeflat, flats[], societyid/societyname, buildingname.

On success the script writes the auth profile atomically to {out} with
mode 600. The access_key and OTP are never printed.

This flow is experimental and has not been live-tested. If it fails,
follow the manual capture fallback in docs/AUTH.md.
"""


def main(argv=None):
    args = parse_args(argv)
    if args.check:
        print(CHECK_TEXT.format(host=args.host.rstrip("/"),
                                app_version=args.app_version, out=args.out))
        return 0
    if not args.phone:
        print("error: --phone is required for a real run (or use --check).",
              file=sys.stderr)
        return 2
    try:
        return run(args)
    except BootstrapError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
