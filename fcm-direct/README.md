# FCM listener (standalone, server-side)

The listener speaks Google FCM MCS directly from Python. It impersonates
the MyGate Android app to Firebase, holds a push socket to
mtalk.google.com:5228, and POSTs /trigger to the local bridge when an
approval push arrives. The bridge owns the decision (list pending,
allowlist via data/autoapprove.json, approve). This process only wakes
the bridge.

## Files

- fcm_listener.py: the durable listener. Run as
  .venv/bin/python fcm-direct/fcm_listener.py
- register_with_mygate.py: registers the listener token with MyGate
  (POST /user/v3/gcm) under a stored synthetic device id. Idempotent:
  re-runs update the same device row. Run once after the listener has
  minted a token.
- read_validated_partners.py: optional read-only GET of MyGate's
  native validated-partner list.
- .mg_firebase_creds.example.txt: template for the Firebase config.

## Firebase creds (.mg_firebase_creds.txt)

Copy the example to .mg_firebase_creds.txt (gitignored) and fill in 4
values extracted from your own MyGate APK. parse_creds expects exactly
4 (string8) values in this order:

  1. sender_id
  2. api_key
  3. app_id
  4. project_id

Extract with apktool or jadx: grep for gcm_defaultSenderId,
google_api_key, and google_app_id, and confirm project_id in
google-services.json. The values are public APK constants, but they
vary per app version. Also verify the APK signing-cert SHA-1 with
keytool -printcert; the listener uses the current public build values
as defaults and a mismatch returns 403 API_KEY_ANDROID_APP_BLOCKED.

## Checks

.venv/bin/python fcm-direct/fcm_listener.py --help   # prints help, no network
.venv/bin/python fcm-direct/fcm_listener.py --check  # validates deps + creds, prints OK or error
.venv/bin/python fcm-direct/fcm_listener.py          # starts listening

--check exits 2 with an actionable message when the creds file is
missing or malformed. No listener or network call happens on --help
or --check.

## Runtime files

- .fcm_credentials.json: persisted token and check-in state (secret,
  gitignored). The same token survives restarts, so no re-register
  churn.
- .fcm_token.txt: current FCM token, written at startup. Used by
  register_with_mygate.py.
- .mygate_serverless_deviceid.txt: synthetic device id created by the
  register step.
- ../data/fcm_push_hits.jsonl: every received push (reception proof).
- ../data/fcm_listener_heartbeat.txt: rewritten about every 30s. The
  watchdog uses it as liveness signal.
- ../data/fcm_persistent_ids.txt: acknowledged push ids, seeded at
  login so Google stops replaying processed pushes.

## Ops

Under systemd, mygate-fcm-listener.service uses %h paths and the single
repo venv. Restart=always keeps it up. If you want a unit-failure alert,
add an OnFailure= line in your own copy pointing at a unit you ship; no
failure-alert unit is bundled with the repo so the base install never
depends on a notifier binary. Notifications are optional: set
NOTIFY_ENABLED=0 to disable them, or NOTIFY_BIN=/path/to/notifier-binary
to point at a hermes-notify-compatible binary.
