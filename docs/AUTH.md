# MyGate auth: getting `.mygate_auth.json`

You need one file, `.mygate_auth.json` in the repo root, before the bridge
or the FCM listener can talk to MyGate. It holds your `access_key` (the
`access-key` header), your `user_id`, the synthetic `deviceid`, and the
active flat/society you want approvals for. Treat it as a password: it is
gitignored, written with mode 600, and must never be committed, pasted in
chat, or logged.

## Option A: bootstrap script (experimental)

`scripts/bootstrap_auth.py` implements the mobile OTP login flow
(validate, then login, then user info) and writes the auth file for you:

```bash
# Preview the flow, no network, no secrets:
.venv/bin/python scripts/bootstrap_auth.py --check

# Full run. You will be prompted for the OTP after validate triggers it:
.venv/bin/python scripts/bootstrap_auth.py --phone 9876543210

# Or pass the OTP directly (you requested it in the MyGate app):
.venv/bin/python scripts/bootstrap_auth.py --phone 9876543210 --otp 123456
```

Options: `--device-id <uuid>` (stable device id; a fresh uuid4 is generated
each run if omitted), `--out <path>` (default `.mygate_auth.json`),
`--host` (default `https://app.mygate.in`), `--app-version` (default
`7.25.3`, bump it if MyGate ships a newer app).

**Important: this script is experimental and has NOT been live-tested.**
It is built from live-captured request/response shapes documented in the
API catalog, but MyGate can change payloads, field names, or OTP rules
without notice. The mocked test suite (`tests/test_bootstrap_auth.py`)
covers the script's logic offline, not the real MyGate backend. If the
script errors, stalls, or writes a file the bridge rejects (401/`es:1`
on first use), fall back to Option B below. Do not debug the live API
by hammering it with retries; one clean run, then the fallback.

## Option B: manual capture fallback (reliable)

If the script fails, capture a real login from the MyGate Android app
yourself with mitmproxy plus Frida TLS unpinning, then fill
`.mygate_auth.json` by hand. The same flow is documented by the community
project `sahilgupta/mygatepass` (https://github.com/sahilgupta/mygatepass).

Outline:

1. Run mitmproxy, point an Android device or emulator at it
   as the HTTP(S) proxy, and install the proxy CA on that device.
2. Unpin TLS with Frida (a standard ssl-unpin script against the MyGate
   process), restart the MyGate app, and log in with your phone plus OTP.
3. In the capture, find these two requests:
   - `POST https://app.mygate.in/auth/v2/login` ;  the response contains
     `api_key`, `userid`, and profile fields (`flatid`, `societyid`, ...).
   - `POST https://app.mygate.in/user/v3/info` ;  the request headers carry
     `access-key`, `user-id`, `deviceid`, `app-client: N`,
     `app-version: 7.25.3`; the response contains `activeflat`, `flats[]`
     (each with `flatid`, `flatname`, `societyid`, `societyname`,
     `buildingname`), and top-level `societyid`/`societyname`.
4. Copy the values into `.mygate_auth.json` per the field table below,
   then `chmod 600 .mygate_auth.json`. Never share the capture or the
   file; the api_key is a bearer credential for your account.

## Required fields

| Field | Source | Notes |
| --- | --- | --- |
| `host` | constant | `https://app.mygate.in` |
| `user_id` | login `userid` | sent as `user-id` header |
| `access_key` | login `api_key` | sent as `access-key` header; secret |
| `deviceid` | login request `deviceid` | uuid; reuse it for register/GCM |
| `active_flatid` | info `activeflat` (or the matching `flats[]` entry) | flat approvals act on |
| `active_flatname` | `flats[]` entry `flatname` or login `flatname` | display only |
| `societyid` | info `societyid` or `flats[]` entry | |
| `societyname` | info `societyname` or `flats[]` entry | |
| `blockname` | `flats[]` entry `buildingname` or info `buildingname` | |
| `app_version` | app version used | default `7.25.3` |
| `app_client` | constant | `N` for Android |
| `user_agent` | constant | `okhttp/4.12.0` |

A captured `gcmid` (the phone's FCM registration id) is ignored by the bridge.
The synthetic FCM token lives in `fcm-direct/.fcm_token.txt` and is registered
separately (README step 5). `active_flatname` and `blockname` are display-only;
approvals act on `active_flatid` only.

If your account has multiple flats, pick the `flats[]` entry whose
`flatid` equals `activeflat` and use its fields. If `activeflat` is
absent, log in in the MyGate app, switch to the flat you want, then
capture again so the app sends the current active flat.

## Redacted sample

```json
{
  "host": "https://app.mygate.in",
  "user_id": "1000000",
  "deviceid": "123e4567-e89b-12d3-a456-426614174000",
  "access_key": "REDACTED",
  "active_flatid": "REPLACE_WITH_YOUR_ACTIVE_FLATID",
  "active_flatname": "A-101",
  "societyid": "12345",
  "societyname": "Test Society",
  "blockname": "Block A",
  "app_version": "7.25.3",
  "app_client": "N",
  "user_agent": "okhttp/4.12.0"
}
```

## Verify

```bash
PYTHONPATH=. .venv/bin/python scripts/mygate_pending.py
```

A `[]` result with no auth error means the profile loads. An auth error
means the api_key is stale or a field is wrong; redo the login (the
access_key can expire). The bootstrap script never prints the access_key
or OTP; keep it that way in your own debugging too.
