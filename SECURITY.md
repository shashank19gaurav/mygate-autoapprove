# Security

This document describes what can go wrong, what the allowlist does
and does not do, and how secrets are handled. Read it before
arming the bridge.

## Threat model

This system auto-opens a physical gate at a home. The attacker
model is small and specific:

1. **A stranger at the gate.** Someone walks up to the guard and
   says a name. The guard types that name into MyGate. This tool
   treats the typed name as a provider signal. If the name matches
   your allowlist, the gate opens. No code in this repo can tell a
   real courier from an impostor.
2. **A person on your local network or box.** The bridge exposes an
   approve trigger. If it is reachable beyond loopback without a
   shared secret, anyone who can reach it can force an approval.
3. **A stolen or copied secret file.** `.mygate_auth.json` and
   `.env` carry bearer credentials for your MyGate account.
   Anyone with them can act as you against `app.mygate.in` until
   the access key is rotated.
4. **A visitor privacy leak.** The audit log contains visitor
   names, ids, and titles. It is useful for proving an approval
   after the fact, and harmful if copied, posted, or backed up
   casually.

## The provider name is spoofable

When a delivery arrives, a human guard types the delivery company
name. This tool reads that typed name from `company_logo`,
`guest.vaddress`, or the notification body, normalizes it, and
compares it with your allowlist. There is no cryptographic binding
between the person at the gate, the typed name, and any proof of
employment by that company. A stranger can be approved by claiming
a listed provider.

**The allowlist is damage control, not authentication.** Keeping
it as small as possible (one or two partners you actually order
from) reduces the exposed surface to exactly one spoofable label.
Removing a partner from the list stops approvals for that
partner's name. Setting `enabled` to `false` stops all
auto-approvals. None of these prove identity.

After the fact, `data/audit.jsonl` records every auto-approval
with the provider, notification id, and `es` result. Use it to
review what was approved and when.

## Bridge exposure

- Bind `127.0.0.1:8723` only. Do not bind `0.0.0.0`. The systemd
  unit in this repo uses `--host 127.0.0.1`. If you override the
  host, you own that risk.
- Optional `BRIDGE_TOKEN`: set `BRIDGE_TOKEN` in `.env` (generate
  with `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`)
  and send it as `Authorization: Bearer <token>` on bridge calls. The
  listener and watchdog automatically send the same header on
  `/trigger` when it is set. `/audit/tail` requires `BRIDGE_TOKEN`;
  the watchdog reads the audit file directly and does not need it. On a loopback-only box this
  is defense in depth, not a boundary. If the listener and the
  bridge share a box and an account, a local process can read both
  sides. The token helps against accidental cross-talk and
  low-privilege local callers, not against a hostile local user.
- `POST /trigger` with a mismatched `package` field is skipped.
  That check is spoofable and is not a security boundary.

## Secrets and handling

Secrets are never committed. The following are gitignored and
must stay local:

- `.env` (contains `MYGATE_ARMED`, ports, optional token and
  notifier settings)
- `.mygate_auth.json` (MyGate `access_key`, `user_id`, device id)
- `fcm-direct/.fcm_credentials.json` (FCM token and check-in state)
- `fcm-direct/.fcm_token.txt`, `fcm-direct/.mg_firebase_creds.txt`,
  `fcm-direct/.mygate_serverless_deviceid.txt`
- `data/audit.jsonl`, `data/fcm_push_hits.jsonl`, `logs/`

Keep file permissions tight (`chmod 600 .mygate_auth.json`).
Generated auth via `scripts/bootstrap_auth.py` is written mode
600. Do not paste secrets into chat, issues, screenshots, or
logs. Do not log `access_key` or `gcmid`. The audit log is
explicitly an exception: it contains visitor PII by design.
Protect `data/audit.jsonl` like a secrets file. Rotate the
MyGate access key by logging in again if you suspect exposure;
the old key stops working and the bridge reports
`auth_dead` until you reload.

## One-home scope

The bridge serves one flat and one society from one
`.mygate_auth.json`. There is no multi-household support, no
tenant isolation, and no per-user roles. Running it for more than
one home means running more than one instance with separate
auth files and separate data dirs, which this repo does not ship.

## Unofficial status and resale

This project is unofficial and is not affiliated with MyGate. It
may violate MyGate Terms of Service, may be rate-limited, and may
break without warning. Do not resell, rent, or repackage it as a
service. If MyGate blocks automated access, stop and use the
official app.

## What the tests guarantee

`pytest -q` runs offline with fake auth and synthetic payloads.
No test contacts MyGate, Firebase, or your network. Passing tests
prove logic, not that MyGate will accept the same calls tomorrow.
