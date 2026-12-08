# mygate-autoapprove

Auto-approves MyGate gate entries from a server, without a phone. A
Python FCM listener impersonates the MyGate Android app to Firebase,
receives gate approval pushes, and calls a FastAPI bridge. The bridge
reads the push first, falls back to the pending list, checks the
delivery provider against a local allowlist, and performs the same
validate-visitor approval call the MyGate app makes.

Only providers you list in `data/autoapprove.json` are auto-approved.
Everything else is left for you to approve by hand in the MyGate app.

```
MyGate backend (app.mygate.in)
  -- FCM push (mtalk.google.com:5228) -->
fcm-direct/fcm_listener.py (synthetic Android device, firebase-messaging)
  -- POST /trigger (127.0.0.1:8723) -->
bridge/app.py (FastAPI) : _process_trigger
  1. bridge/mygate_api.py list_pending()  GET /notif/v2/validation/active
  2. bridge/policy.py Policy.decide()     data/autoapprove.json allowlist (fail-closed)
  3. bridge/mygate_api.py approve()       POST <entry.replyto> valstatus="A", success = es=="0"
scripts/watchdog.py (60s loop) probes bridge :8723, heartbeat file, :5228 socket
```

## Safety warning: read this before arming

**This auto-opens a physical gate.** When it works, a delivery person
walks in without you tapping anything. Treat every config line like
a door key.

- Allowlist only. Only provider names listed in
  `data/autoapprove.json` are approved. An empty, missing, or broken
  allowlist file approves nothing (fail-closed).
- The provider name is guard-typed and spoofable. The guard types
  the provider name when a delivery arrives. A stranger can ask for
  "Zepto" or "Swiggy" and get approved. The allowlist is damage
  control, not authentication. It narrows the blast radius, it does
  not prove a courier is who they claim to be.
- Loopback only. The bridge listens on `127.0.0.1:8723` and expects
  calls from the listener on the same box. Nothing should be able
  to reach it from your LAN or the internet.
- If you do not want this, set `MYGATE_ARMED=0` (or omit it). The
  bridge still runs, reports health, and approves nothing.

**Unofficial project.** This tool is not affiliated with, sponsored
by, or endorsed by MyGate. It talks to MyGate's backend using
reversed request shapes. It may violate MyGate Terms of Service,
and MyGate can break it at any time with a server or app update.
Run it for one home only. Do not resell it.

See [SECURITY.md](SECURITY.md) for the full threat model.

## What you need before you start

- Python 3.11 or newer.
- An always-on Linux box. It must reach `app.mygate.in` and
  `mtalk.google.com:5228` outbound, 24/7. A laptop that sleeps will
  miss pushes.
- A MyGate resident account and the phone number registered with it,
  able to receive the OTP text.
- The MyGate Android APK, to extract the Firebase config from your
  own copy (step 3 below).
- Java 17+ (for apktool/jadx), plus one of apktool or jadx, and
  keytool (ships with the JDK) to verify the APK signing cert.
- For the manual auth fallback (docs/AUTH.md Option B only): an
  Android device or emulator, mitmproxy, and Frida TLS unpinning.

## Setup from zero

Commands are copy-pasteable. All paths are relative to the repo
root. `.venv/bin/python` is the only interpreter used.

### 1. Clone and install

```bash
git clone https://github.com/shashank19gaurav/mygate-autoapprove.git mygate-autoapprove  # or substitute your fork URL if different
cd mygate-autoapprove
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. Create your MyGate auth file

See `docs/AUTH.md` for the full walkthrough. Two ways to get
`.mygate_auth.json`:

```bash
# Preview the flow, no network:
.venv/bin/python scripts/bootstrap_auth.py --check

# Ask MyGate to send an OTP, then enter it:  (experimental, may need fallback)
.venv/bin/python scripts/bootstrap_auth.py --phone 9876543210  # replace with your number

# Or pass the OTP directly (replace both values first):
.venv/bin/python scripts/bootstrap_auth.py --phone 9876543210 --otp 123456
```

The bootstrap script is experimental and is not live-tested against
the real backend. If it fails, follow the manual mitmproxy capture
in `docs/AUTH.md` Option B and fill `.mygate_auth.example.json` by
hand instead:

```bash
cp .mygate_auth.example.json .mygate_auth.json
# edit .mygate_auth.json with your values, then:
chmod 600 .mygate_auth.json
```

### 3. Extract the Firebase config from your own APK

The listener needs MyGate's public Firebase identifiers. `parse_creds`
expects 4 `(string8)` lines in this exact order in
`fcm-direct/.mg_firebase_creds.txt`: `sender_id`, `api_key`,
`app_id`, `project_id`.

```bash
cp fcm-direct/.mg_firebase_creds.example.txt \
   fcm-direct/.mg_firebase_creds.txt
```

Extract the values from a MyGate APK you own with `apktool` or
`jadx`, then grep for `gcm_defaultSenderId`, `google_api_key`, and
`google_app_id`, and confirm `project_id` in the shipped
`google-services.json`. The order above is load-bearing; do not
reorder. Also check the APK signing-cert SHA-1 with
`keytool -printcert`. A mismatch returns
`403 API_KEY_ANDROID_APP_BLOCKED` from Firebase Installations.

### 4. Mint the FCM token (listener first run)

```bash
.venv/bin/python fcm-direct/fcm_listener.py --help   # no network
.venv/bin/python fcm-direct/fcm_listener.py --check  # validates deps + creds
.venv/bin/python fcm-direct/fcm_listener.py
```

The listener mints and saves `.fcm_credentials.json` and
`.fcm_token.txt`. Let it run about 30 seconds until you see it log
in, then stop it with Ctrl-C. Reusing the saved token across
restarts is correct; no re-registration churn happens.

### 5. Register the synthetic device with MyGate

```bash
.venv/bin/python fcm-direct/register_with_mygate.py --check  # validates auth + token files, no network
.venv/bin/python fcm-direct/register_with_mygate.py
```

This posts your token to `POST /user/v3/gcm` under a fresh synthetic
device id, so your phone's device row is never overwritten. Expect
`es:0`. Re-runs update the same synthetic row.

### 6. Configure the allowlist and environment

```bash
cp data/autoapprove.example.json data/autoapprove.json
# edit partners in data/autoapprove.json, then:
cp .env.example .env
# edit .env: set MYGATE_ARMED=1 to arm, MYGATE_ARMED=0 to run disarmed
```

The bridge, listener and watchdog load `.env` automatically from the
repo root (bridge/env.py). An inline env var (step 7) wins over `.env`
when both are set.

`data/autoapprove.json` example:

```json
{
  "mode": "permissive",
  "enabled": true,
  "partners": ["swiggy", "zepto", "blinkit"]
}
```

Matching is normalization-tolerant. Swiggy, Instamart, and
Swiggy Genie count as one family. Urban Company spellings
(urbanclap, urban company, urbancompany) collapse to one. Unknown
visitors and unlisted providers are never approved.

### 6b. Optional: set BRIDGE_TOKEN (recommended)

For defense in depth, set a bearer token for the bridge control
endpoints (`/trigger`, `/reload`, `/audit/tail`):

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
# put the printed value as BRIDGE_TOKEN=... in .env
```

The listener and watchdog automatically send it as
`Authorization: Bearer <token>` on every `/trigger` POST when the
variable is set, so no listener or watchdog code change is needed.
`/audit/tail` strictly requires `BRIDGE_TOKEN`; the watchdog reads
the audit file directly and does not need the token for that.

### 7. Start the bridge and the listener

```bash
MYGATE_ARMED=1 .venv/bin/python -m uvicorn bridge.app:app \
  --host 127.0.0.1 --port 8723

# in a second terminal:
.venv/bin/python -u fcm-direct/fcm_listener.py
```

Optional watchdog:

```bash
.venv/bin/python scripts/watchdog.py --tick 60
```

## How to verify it is working

```bash
curl -s http://127.0.0.1:8723/healthz | python3 -m json.tool
ss -tnp | grep :5228
```

You want `{"ok": true, "armed": true, "auth_dead": false}` from
`/healthz` after auth. Before auth is set up, `/healthz` returns
`{"ok": false, "armed": false, "auth_dead": true}`. That same shape
also appears when the stored auth has expired; the boot log and
`docs/TROUBLESHOOTING.md` distinguish missing auth (file absent) from
expired auth (401 from MyGate). and a live `ESTAB` socket to `mtalk.google.com:5228`
from `ss`.

Then watch for these log lines in order during a real delivery from
an allowlisted provider:

- Listener log: `PUSH RECEIVED`
- Bridge log: `firing /trigger`
- Audit log (`data/audit.jsonl`): `policy_pass` with the provider
  name, then `approved` with `es=0`
- MyGate's own follow-up pushes: "Entry approved by ..." and
  "... has checked in" in the MyGate app

A quick offline sanity check, with no network and no auth:

```bash
.venv/bin/python -m pytest -q
```

The full suite runs offline, with no live services needed.

## systemd (optional)

Units are in `systemd/` and use `%h` paths. Clone the repo to
`~/mygate-autoapprove` first so `%h/mygate-autoapprove` resolves.

```bash
mkdir -p ~/.config/systemd/user
cp systemd/mygate-bridge.service \
   systemd/mygate-fcm-listener.service \
   systemd/mygate-watchdog.service \
   ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now mygate-bridge mygate-fcm-listener mygate-watchdog
systemctl --user status mygate-bridge
loginctl enable-linger "$USER"
```

`loginctl enable-linger "$USER"` keeps user services running after
logout and across reboots.

## Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| No pushes at all | Listener never registered, token stale, or `:5228` blocked | Re-run `fcm_listener.py --check`, then `register_with_mygate.py`; run `ss -tnp \| grep :5228` and check outbound 5228 |
| `curl /healthz` shows `auth_dead: true` or auth load failed | `access_key` expired or wrong fields. Missing auth file and expired auth both show `auth_dead: true` but differ: no file means create it (step 2), 401 means redo login | Redo login per `docs/AUTH.md`, then `curl -X POST http://127.0.0.1:8723/reload` |
| `es:1` on approve | Old allowonce path, or wrong `validationid`/`replyto`, or no pending row | Confirm `data/audit.jsonl` shows `approved` with `es=0`; ensure the bridge uses `<entry.replyto>` with `valstatus=A`. If `es:1` persists, the server rejected the entry, approve by hand |
| `403 API_KEY_ANDROID_APP_BLOCKED` | Wrong Firebase cert or app id from APK | Re-extract from your own APK with `keytool -printcert` and re-write `fcm-direct/.mg_firebase_creds.txt` |
| Wrong provider approved | Guard typed a known provider name; name is spoofable | Narrow `data/autoapprove.json` to one partner, or disable (`enabled: false`). No config fixes a spoofed name; see SECURITY.md |
| Port 8723 in use | Another bridge already running | `ss -tnp \| grep :8723`, stop the other process, or change the port in `.env` and `MYGATE_BRIDGE_URL` |
| Listener heartbeat stale | Listener hung or MCS socket zombie | Check `data/fcm_listener_heartbeat.txt` mtime and `ss -tnp \| grep :5228`; restart `systemctl --user restart mygate-fcm-listener` or let watchdog restart it |

`/audit/tail` requires `BRIDGE_TOKEN`; the watchdog reads the audit
file directly and does not need the token.

Full runbook: [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md).

## Project layout

```
mygate-autoapprove/
  bridge/app.py            FastAPI: /trigger, /healthz, /reload, policy, approve
  bridge/mygate_api.py     MyGate REST helpers, headers, pending list, approve
  bridge/policy.py         allowlist gate (fail-closed)
  bridge/notify.py         optional notifier shim
  fcm-direct/              FCM listener, register, validated partners
  scripts/                 bootstrap_auth, pending/approve helpers, watchdog
  systemd/                 user units (%h paths)
  data/autoapprove.example.json
  docs/AUTH.md             how to obtain .mygate_auth.json
  docs/API.md              endpoints this repo uses
  docs/TROUBLESHOOTING.md  command-first runbook
```

## Tests

```bash
.venv/bin/python -m pytest -q
```

## License

MIT. See [LICENSE](LICENSE).
