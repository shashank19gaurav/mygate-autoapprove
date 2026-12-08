# Troubleshooting (command-first)

Run these commands before reinstalling anything. Paths are
repo-relative. Use `.venv/bin/python` everywhere.

## Quick checks

```bash
# Bridge health (post-auth want: ok true, armed true, auth_dead false;
# pre-auth want: ok false, auth_dead true. Missing auth file vs expired
# auth differ: no file = create it (README step 2); 401 = redo OTP login)
curl -s http://127.0.0.1:8723/healthz | python3 -m json.tool
# Listener socket to Google (want: ESTAB to ...:5228)
ss -tnp | grep :5228
# Listener heartbeat freshness (want: recent timestamp)
cat data/fcm_listener_heartbeat.txt; date -Iseconds
# Audit tail (want: recent policy_pass / approved es=0)
# The HTTP /audit/tail endpoint requires BRIDGE_TOKEN; the watchdog
# reads data/audit.jsonl directly and does not need the token.
.venv/bin/python scripts/audit_tail.py
# Listener + creds sanity (no network on --help/--check)
.venv/bin/python fcm-direct/fcm_listener.py --help
.venv/bin/python fcm-direct/fcm_listener.py --check
# Pending list right now (hand-approve from here if needed)
PYTHONPATH=. .venv/bin/python scripts/mygate_pending.py
```

## No pushes at all

Symptoms: `ss -tnp | grep :5228` empty, `data/fcm_push_hits.jsonl`
stuck, no `PUSH RECEIVED` in listener log.

```bash
.venv/bin/python fcm-direct/fcm_listener.py --check
.venv/bin/python fcm-direct/register_with_mygate.py
# see: es:0. If not, fix auth (docs/AUTH.md) and Firebase creds first.
tail -n 50 logs/fcm-listener.log   # or stdout if running bare
```

Causes: token never minted (run listener once, step 4 in README),
token never registered (`register_with_mygate.py` not run or
failed), outbound 5228 blocked by firewall, or the process
crashed on start. Fix the cause, restart the listener, then place
a real order from an allowlisted provider and watch for
`PUSH RECEIVED`.

## Auth dead (401, auth_dead true)

```bash
.venv/bin/python scripts/bootstrap_auth.py --check
.venv/bin/python scripts/bootstrap_auth.py --phone 9876543210  # replace with your number
# or manual capture per docs/AUTH.md Option B, then:
chmod 600 .mygate_auth.json
curl -s -X POST http://127.0.0.1:8723/reload | python3 -m json.tool
curl -s http://127.0.0.1:8723/healthz | python3 -m json.tool
```

`auth_dead` flips on the first 401/403 from MyGate. The fix is
always a fresh login, not a restart. `POST /reload` clears the
flag only when the new file loads.

## es:1 on approve

```bash
tail -n 20 data/audit.jsonl | grep -E 'approve|policy_pass'
PYTHONPATH=. .venv/bin/python scripts/mygate_pending.py
```

`es:1` means the server received the call but did not apply it.
Typical causes: approval attempted against the old
`/ecom/v1/approvalrequest/allowonce` shape, stalled entry with
no `replyto`, or the pending row expired before the bridge ran.
Approve that entry by hand in the MyGate app, and verify new
approvals log `approved` with `es=0`. Do not retry the same
notification id in a loop.

## 403 API_KEY_ANDROID_APP_BLOCKED

```bash
.venv/bin/python fcm-direct/fcm_listener.py --check
# re-extract from your own APK: keytool -printcert on the APK
# re-write fcm-direct/.mg_firebase_creds.txt in the same 4-line order
```

The Firebase Installations endpoint rejected the request. The
sender id, api key, app id, project id, or signing-cert SHA-1 in
`fcm-direct/.mg_firebase_creds.txt` is stale or from a different
app build. Copy the example file again and re-extract. Do not
reuse another person's values.

## Wrong provider approved

```bash
cat data/autoapprove.json
grep -E 'policy_pass|notify_only' data/audit.jsonl | tail -n 20
```

The guard types the provider name, and any name on your list
will pass. To stop a partner: remove it from `partners` or set
`"enabled": false` in `data/autoapprove.json`. The file
hot-reloads; no restart needed. If a stranger abused an allowed
name, nothing in config can prove they were real. Narrow the
list or disarm. See SECURITY.md.

## Port 8723 already in use

```bash
ss -tnp | grep :8723
# stop the other bridge, or run this one on another port:
MYGATE_ARMED=1 .venv/bin/python -m uvicorn bridge.app:app \
  --host 127.0.0.1 --port 8724
```

If you change the port, set `MYGATE_BRIDGE_URL=http://127.0.0.1:8724`
in `.env` for the listener too.

## Stale heartbeat

```bash
cat data/fcm_listener_heartbeat.txt; date -Iseconds
ss -tnp | grep :5228
tail -n 50 logs/fcm-listener.log
systemctl --user restart mygate-fcm-listener   # if using systemd
```

The heartbeat file is rewritten about every 30 seconds. If it
is older than a minute, the listener hung or its MCS socket
zombied. Restart the listener. The watchdog restarts it
automatically when systemd mode is on; without systemd, restart
manually and check that `:5228` is `ESTAB` again.

## Still stuck

```bash
.venv/bin/python -m pytest -q
.venv/bin/python scripts/watchdog.py --once
```

Offline tests passing means local logic is fine; the fault is
external (auth, Firebase, network, or MyGate itself). Collect
`/healthz`, the last 50 audit lines, and the last 50 listener
log lines, with secrets redacted, before filing a bug.
