# MyGate API surface used by this repo

Summary of only the endpoints this codebase calls. No captured
bodies, no personal data, no full catalog. Paths are as the code
defines them in `bridge/mygate_api.py`, `fcm-direct/`, and
`scripts/bootstrap_auth.py`.

## Auth headers

Every authenticated call sends the Android-app header set built by
`_build_headers(auth)`:

| Header | Value |
| --- | --- |
| `access-key` | `auth["access_key"]` (login `api_key`; secret, never logged) |
| `user-id` | `auth["user_id"]` |
| `deviceid` | `auth["deviceid"]` |
| `app-client` | `auth.get("app_client", "N")` |
| `app-version` | `auth.get("app_version", "7.25.3")` |
| `app-client-os-version` | `33` |
| `user-agent` | `auth.get("user_agent", "okhttp/4.12.0")` |
| `accept` / `content-type` / `accept-encoding` | `application/json`, `application/json; charset=UTF-8`, `gzip` |

`401`/`403` on any call raises `AuthError` and flips `auth_dead`
in the bridge. Renew the login (`docs/AUTH.md`) and call
`POST /reload`.

## POST /auth/v2/user/validate

Base: `https://app.mygate.in/auth/v2/user/validate`. Used by the
bootstrap script to check the phone is a registered MyGate user
before OTP login. Request shape (from the login contract):
`{"uname": "<phone>", "country_code": "91", "device_type": "N"}`.
Success is `es:0` with `is_existing_user: true`. A false value is
fatal for the bootstrap run.

## POST /auth/v2/login

Base: `https://app.mygate.in/auth/v2/login`. One-time OTP login.
Response carries `api_key` (stored as `access_key`), `userid`,
and profile flat fields. The bridge never calls this; only
`scripts/bootstrap_auth.py` does, once, at setup. No secret is
printed by the script.

## POST /user/v3/info

Base: `https://app.mygate.in/user/v3/info`. Fetches the active
flat and society after login. Response carries `activeflat` and
`flats[]` (each with `flatid`, `flatname`, `societyid`,
`societyname`, `buildingname`) plus top-level society fields.
The bootstrap script reads `activeflat` to pick `active_flatid`.

## GET /notif/v2/validation/active

Base: `https://app.mygate.in/notif/v2/validation/active?userid=...&flatid=...&type=N`.
The pending-approvals feed the bridge lists on every trigger.
Returns `data: null` when nothing is pending (normalized to an
empty list) or a populated list. The bridge uses
`notification_id`, `validationid`, `replyto`, `flat_id`, plus
`category` , `ecom_request` , and `ecom_type` for policy. This
is a read; it approves nothing by itself. `data/audit.jsonl`
records `list_ok` with the count.

## POST <entry.replyto> valstatus=A with es:0

The real approve call. The bridge `POST`s to the entry's own
`replyto` URL (`https://ack.mygate.in/acknowledge/v1/notification/validation`
in captured entries), not to a fixed path. Body:

```json
{
  "action_screen": "FULL_SCREEN_NOTIFICATION",
  "device_number": "<deviceid>",
  "network_type": "wifi",
  "notification_id": "<nid>",
  "userid": "<user_id>",
  "flatid": "<flat_id or active_flatid>",
  "validationid": "<validationid, trimmed>",
  "valstatus": "A"
}
```

`valstatus: "A"` approves, `"D"` denies. Success requires
`es == "0"` in the response body. An HTTP `200` with `es:1` or
`es:"2"` is **not** success and is treated as failure. The older
`/ecom/v1/approvalrequest/allowonce` path returned `es:1` and is
not the approve path.

## POST /user/v3/gcm

Base: `https://app.mygate.in/user/v3/gcm`. Registers the FCM
token with MyGate's push registry. Called once by
`fcm-direct/register_with_mygate.py` under a synthetic device
id, so the phone's device row is untouched. Payload is
`{"userid", "deviceid", "gcmid", "type": "N", "appversion"}`.
Success is `es:"0"`. Re-runs update the same synthetic row.

## GET /ecom/v1/validatedpartners

Base: `https://app.mygate.in/ecom/v1/validatedpartners?userid=...&flatid=...`.
Read-only check of MyGate's native validated-partner
auto-approve list. Run with
`.venv/bin/python fcm-direct/read_validated_partners.py`.
Approving on MyGate's own backend (native feature) is separate
from this bridge's allowlist and does not need this repo's
listener.

## Endpoints this repo does not use

The code reads only the above. Older constants such as
`/ecom/v1/approvalrequest/allowonce` and `/userreject` exist in
the code as legacy fallbacks and were not the working approve
path. Do not add new endpoints by guessing; capture the real
app traffic and read the decompiled call site first.
