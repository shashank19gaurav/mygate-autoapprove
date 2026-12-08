#!/usr/bin/env python3
"""
Serverless FCM push receiver for MyGate — the PRIMARY auto-approval wake path.

WHAT THIS IS
------------
A pure-Python client that receives MyGate's Firebase Cloud Messaging (FCM)
pushes directly on a Linux server — with NO Android device and NO emulator. It impersonates the MyGate Android
app to Google's MCS (Mobile Connection Server) protocol and holds the push
socket (mtalk.google.com:5228) open durably.

HOW IT FITS IN (proven in production 2026-06-16, real Swiggy order, 83ms)
------------------------------------------------------------------------
    MyGate backend ── FCM push ──> Google MCS ──> [THIS FILE] ── POST /trigger ──> bridge
                                                                                      │
                                          bridge: list pending → policy allowlist → approve (es:0)

This listener's ONLY job is to be the wake signal: when an approval-relevant
push arrives, it fires `POST /trigger` to the local FastAPI bridge (exactly the
same /trigger contract the bridge expects). The bridge owns
the actual decision: it lists the real pending entries, runs the provider
allowlist (bridge/policy.py), and approves only allowlisted delivery partners.
We deliberately do NOT approve from here — the bridge is the single brain, so
the listener and bridge can't disagree, and dedup (on MyGate's
notification_id) guarantees one approval per real event.

HOW RECEPTION WORKS (the serverless trick)
------------------------------------------
1. Firebase config (project_id/sender_id/app_id/api_key) is extracted from the
   MyGate APK — all public. Parsed from .mg_firebase_creds.txt by parse_creds().
2. Google blocks anonymous Firebase Installations with 403
   API_KEY_ANDROID_APP_BLOCKED. We defeat it by injecting the app's identity
   headers (X-Android-Package + signing-cert X-Android-Cert) into every
   Google-API call — see the _patched_session monkeypatch below.
3. checkin_or_register() mints our FCM token; it is persisted to
   .fcm_credentials.json so the SAME token survives restarts (no churn, no
   re-register storms).
4. That token is registered with MyGate's own push registry via
   register_with_mygate.py (POST /user/v3/gcm) under a fresh synthetic
   device-id, so MyGate fans gate pushes out to us too — additively, never
   evicting the real phone.
5. pc.start() opens the MCS socket; on_push() fires for every delivered push.

WHICH PUSHES WE ACT ON
----------------------
MyGate sends many push types (gate approvals, Daily-Help check-in/out, community
feed, chat). _is_approval_push() gates /trigger to ONLY gate-approval pushes
(category=mygate_validate_visitor*, ecom_request=1, MESSAGE_TYPE=VALIDATEVISITOR,
click_action=validate). Everything else is logged and ignored — firing /trigger
on noise is harmless (the bridge finds nothing pending) but wasteful, so we skip.

DURABILITY
----------
Runs under systemd-user (mygate-fcm-listener.service, Restart=always, linger on).
Rewrites a heartbeat file every ~30s; scripts/watchdog.py::probe_serverless_fcm
restarts this service if the heartbeat goes stale or the MCS socket zombies.
Every received push is appended to data/fcm_push_hits.jsonl for durable proof.
"""
import asyncio
import base64
import json
import logging
import os

import re
import sys
import time
import traceback
import urllib.request
from pathlib import Path

import signal
import threading
import subprocess


# The shared notifier lives in the bridge package (repo root). Import lazily
# inside _send_telegram so --help/--check never require bridge deps.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    from bridge.env import load_dotenv as _load_dotenv
    _load_dotenv()
except Exception:
    pass

def _notify_enabled() -> bool:
    """Aligns with bridge/notify._is_enabled(): unset = auto-detect on PATH."""
    raw = os.environ.get("NOTIFY_ENABLED")
    if raw is not None:
        return raw.strip().lower() not in ("0", "false", "no", "off", "")
    import shutil as _sh
    return _sh.which("hermes-notify") is not None

def _notify_bin() -> str:
    import shutil
    env = os.environ.get("NOTIFY_BIN", "").strip()
    if env:
        return env
    try:
        from bridge import notify as _n  # noqa
        v = getattr(_n, "NOTIFY_BIN", None) or getattr(_n, "DEFAULT_BIN", None)
        if v:
            return str(v)
    except Exception:
        pass
    return shutil.which("hermes-notify") or "hermes-notify"

# The proven approve engine lives in the bridge. The serverless listener's job
# is identical to the bridge's expected /trigger contract: on an approval-
# relevant MyGate push, fire POST /trigger and let the bridge list+filter+approve.
BRIDGE_URL = os.environ.get("MYGATE_BRIDGE_URL", "http://127.0.0.1:8723")
BRIDGE_TRIGGER = BRIDGE_URL.rstrip("/") + "/trigger"

# Only these MESSAGE_TYPE / category values represent a gate approval decision.
# Everything else (Daily-Help check-in/out, feed posts, chat) is noise we log
# but do NOT act on — firing /trigger on them would be harmless (bridge finds
# nothing pending) but wasteful, so we gate here.
APPROVAL_MESSAGE_TYPES = {
    "VALIDATEVISITOR", "VALIDATE_VISITOR", "ECOM_VALIDATE_VISITOR",
    "PREAPPROVE", "PRE_APPROVE", "APPROVALREQUEST", "APPROVAL_REQUEST",
}
APPROVAL_CATEGORY_HINTS = ("validate_visitor", "approvalrequest", "preapprove",
                           "pre_approve", "ecom")

HERE = Path(__file__).resolve().parent
aiohttp = None  # lazy-imported in _init_fcm()
FcmPushClient = None
FcmRegisterConfig = None
FcmPushClientConfig = None
_fr = None
_fpc = None
_original_handle_data_message = None
_original_decrypt_raw_data = None
DATA = HERE.parent / "data"

CREDS_RAW = HERE / ".mg_firebase_creds.txt"          # MyGate's public Firebase IDs
CRED = HERE / ".fcm_credentials.json"                 # our per-device token+gcm (secret)
TOKEN_OUT = HERE / ".fcm_token.txt"
HITLOG = DATA / "fcm_push_hits.jsonl"
HEARTBEAT = DATA / "fcm_listener_heartbeat.txt"
# Supervisor tunables (see supervise_client): how long a session must survive to
# count as "healthy" and reset the re-exec backoff ladder.
STARTED_MONO = time.monotonic()
HEALTHY_UPTIME = 300
# Persistent-ID acks: GCM replays any push whose persistent_id we didn't include
# in the LoginRequest.received_persistent_id list. If we ever crash on a push
# BEFORE the library appends it to that list, GCM replays the SAME poison push
# forever and every restart re-crashes (observed 2026-08-05: one push with a
# malformed crypto-key header shut the client down, GCM replayed it, loop).
# We persist every persistent_id we've SEEN (whether we could decrypt it or not)
# and seed the client with them so GCM stops replaying acknowledged messages.
PIDS = DATA / "fcm_persistent_ids.txt"
PIDS_MAX = 500  # ring cap; GCM won't replay anything older than a few days anyway
POISON_DIR = DATA / "poison_dumps"  # raw forensics for undecodable pushes

# MyGate app identity — required to defeat API_KEY_ANDROID_APP_BLOCKED (403) on
# Firebase Installations. These are public (shipped in the APK).
PKG = "com.mygate.user"
CERT = os.environ.get("MYGATE_APK_CERT", "aab7e367980da927fb146e862057cc87cd766987")  # MyGate APK signing-cert SHA-1 (public APK constant; verify from your own APK)
ANDROID_HEADERS = {"X-Android-Package": PKG, "X-Android-Cert": CERT}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("fcm-listener")
logging.getLogger("firebase_messaging").setLevel(logging.INFO)


def parse_creds(p: Path) -> dict:
    """Parse the APK-extracted Firebase config. Order is load-bearing:
    sender_id, api_key, app_id, project_id (one (string8) value per line)."""
    if not p.exists():
        raise FileNotFoundError(
            f"missing Firebase creds file: {p}. Copy "
            "fcm-direct/.mg_firebase_creds.example.txt to that path and fill "
            "in the 4 values extracted from your own MyGate APK "
            "(sender_id, api_key, app_id, project_id)."
        )
    vals = []
    for l in p.read_text().splitlines():
        if "(string8)" not in l:
            continue
        m = re.search(r'\(string8\)\s+"([^"]*)"', l)
        if m:
            vals.append(m.group(1))
    if len(vals) < 4:
        raise ValueError(
            f"malformed Firebase creds file: {p} (found {len(vals)} "
            "(string8) value(s), need 4 in order: sender_id, api_key, app_id, "
            "project_id). See fcm-direct/.mg_firebase_creds.example.txt."
        )
    return dict(sender_id=vals[0], api_key=vals[1], app_id=vals[2], project_id=vals[3])

def _init_fcm() -> None:
    """Lazy-import aiohttp/firebase_messaging and apply upstream patches."""
    global aiohttp, FcmPushClient, FcmRegisterConfig, FcmPushClientConfig
    global _fr, _fpc, _original_handle_data_message, _original_decrypt_raw_data
    if _fpc is not None:
        return
    import aiohttp as _aiohttp
    from firebase_messaging import FcmPushClient as _FcmPushClient
    from firebase_messaging import FcmRegisterConfig as _FcmRegisterConfig
    from firebase_messaging.fcmpushclient import FcmPushClientConfig as _FcmPushClientConfig
    from firebase_messaging import fcmregister as _fr_mod
    from firebase_messaging import fcmpushclient as _fpc_mod
    aiohttp = _aiohttp
    FcmPushClient = _FcmPushClient
    FcmRegisterConfig = _FcmRegisterConfig
    FcmPushClientConfig = _FcmPushClientConfig
    _fr = _fr_mod
    _fpc = _fpc_mod
    _original_handle_data_message = _fpc.FcmPushClient._handle_data_message
    _fpc.FcmPushClient._handle_data_message = _safe_handle_data_message
    _original_decrypt_raw_data = _fpc.FcmPushClient._decrypt_raw_data
    _fpc.FcmPushClient._decrypt_raw_data = _padded_decrypt_raw_data
def check() -> int:
    """Validate deps and creds without starting the network client."""
    missing = []
    for mod in ("aiohttp", "firebase_messaging"):
        try:
            __import__(mod)
        except Exception as e:
            missing.append(f"{mod} ({e})")
    if missing:
        print(f"ERROR: missing dependencies: {', '.join(missing)}. "
              "Install with: pip install -r requirements.txt", file=sys.stderr)
        return 2
    try:
        c = parse_creds(CREDS_RAW)
    except (FileNotFoundError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    missing_keys = [k for k, v in c.items() if not v]
    if missing_keys:
        print(f"ERROR: empty value(s) in {CREDS_RAW}: {', '.join(missing_keys)}", file=sys.stderr)
        return 2
    print(f"OK: dependencies present; creds file {CREDS_RAW} parsed "
          f"(sender_id, api_key, app_id, project_id).")
    return 0


# --- header-injection patch: every Google-API call in the register chain carries
#     the Android app identity (FIS install + FCM registration both need it). ---
def _patched_session(self):
    if self._http_client_session:
        return self._http_client_session
    if self._local_session is None:
        self._local_session = aiohttp.ClientSession(headers=ANDROID_HEADERS)
    return self._local_session


# --------------------------------------------------------------------------- #


# --- poison-push guard: MyGate has been observed sending a push whose crypto-key
#     header fails base64 decoding (binascii.Error: Incorrect padding). The
#     upstream firebase_messaging library lets this exception bubble out of
#     _handle_data_message -> _handle_message -> _listen, hits the "Unknown
#     error" handler in _listen(), and calls self._terminate() which kills the
#     MCS socket. Because the client crashed BEFORE the persistent_id was
#     appended to received_persistent_id, GCM replays the same poison push on
#     every restart -> infinite crash loop.
#
#     Fix: wrap _handle_data_message so any exception is logged + swallowed;
#     the outer _listen loop then continues, appends the persistent_id to the
#     ack list, and the poison push is acknowledged the normal way. Correct
#     pushes are unaffected. Root-caused 2026-08-05 (~63,000 log lines of the
#     same traceback).


def _dump_poison(msg, exc) -> None:
    """Persist raw forensics for an undecodable push (best-effort, never raises).

    Captures every app_data pair (crypto-key / encryption included), the full
    traceback, and the serialized stanza — so a 'poison' push can be analyzed
    offline instead of vanishing into a swallowed exception. Born 2026-10-16
    when a flood of Incorrect-padding pushes silently dropped real approvals.
    """
    try:
        POISON_DIR.mkdir(exist_ok=True)
        pid = getattr(msg, "persistent_id", "?") or "nopid"
        try:
            app_data = {str(d.key): str(d.value) for d in msg.app_data}
        except Exception as inner:  # pragma: no cover
            app_data = {"<unreadable>": str(inner)}
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "persistent_id": pid,
            "stream_id": getattr(msg, "stream_id", None),
            "from": getattr(msg, "from", None),
            "sent": getattr(msg, "sent", None),
            "ttl": getattr(msg, "ttl", None),
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc()[-4000:],
            "app_data": app_data,
            # b64 diagnosis: base64url needs len % 4 == 0 (after dh=/salt= strip)
            "b64_lens": {
                k: {"len": len(v), "mod4": len(v) % 4}
                for k, v in app_data.items()
                if k in ("crypto-key", "encryption")
            },
            "raw_data_len": len(getattr(msg, "raw_data", b"") or b""),
            "stanza_b64": base64.b64encode(msg.SerializeToString()).decode("ascii"),
        }
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", pid)
        (POISON_DIR / f"poison_{safe}.json").write_text(json.dumps(rec, indent=2))
    except Exception as e:  # never break the reader loop for forensics
        log.warning("poison dump failed: %s", e)


def _safe_handle_data_message(self, msg):
    # Compact diagnosis for every message: base64 lengths of the two fields the
    # upstream decoder urlsafe_b64decode()s WITHOUT adding padding. len%4 != 0
    # there = binascii.Error('Incorrect padding') = whole push undecodable.
    try:
        ad = {str(d.key): str(d.value) for d in msg.app_data}
        ck, salt = ad.get("crypto-key", ""), ad.get("encryption", "")
        log.info("data msg: crypto-key len=%d(%%4=%d) encryption len=%d(%%4=%d) raw=%dB",
                 len(ck), len(ck) % 4, len(salt), len(salt) % 4,
                 len(getattr(msg, "raw_data", b"") or b""))
    except Exception:
        pass
    try:
        return _original_handle_data_message(self, msg)
    except Exception as e:
        pid = getattr(msg, "persistent_id", "?")
        # Dump BEFORE swallowing: the raw stanza is the only way to tell WHAT
        # the undecodable push contained (approval request? noise?).
        _dump_poison(msg, e)
        log.warning(
            "poison push swallowed (persistent_id=%s, %s: %s) — "
            "acking anyway so GCM stops replaying",
            pid, type(e).__name__, e,
        )
        # Record it so the persistent_ids ring reflects reality even if on_push
        # never ran.
        try:
            _record_pid(pid)
        except Exception:
            pass
        return None


# --------------------------------------------------------------------------- #


# --- padding-tolerant + webpush-aware decrypt: 2026-10-16 MyGate started
#     sending pushes in FCM's webpush envelope (subtype "wp:com.mygate.user#…")
#     where the crypto-key is "dh=<87-char key>; p256ecdsa=<sig>" instead of a
#     bare "dh=<key>" — and the 87-char DH key has its base64 '=' padding
#     stripped. Upstream urlsafe_b64decodes the WHOLE string (dies with
#     'Incorrect padding'), and even padded it chokes on the '; p256ecdsa='
#     suffix ('Invalid EC key'). Fix: keep only the dh part, re-pad both
#     fields. Normally-formatted pushes are unaffected. ---


@staticmethod
def _padded_decrypt_raw_data(credentials, crypto_key_str, salt_str, raw_data):
    # Caller already stripped the leading "dh="; the DH key is only the part
    # before the first ';' (anything after it is a VAPID ECDSA signature we
    # don't need for decryption).
    ck = crypto_key_str.split(";", 1)[0].strip()
    salt = salt_str.strip()
    ck_pad = "=" * (-len(ck) % 4)
    salt_pad = "=" * (-len(salt) % 4)
    if ";" in crypto_key_str or ck_pad or salt_pad:
        log.info("normalized b64 fields: ck len=%d(+%d pad)%s, salt len=%d(+%d pad)",
                 len(ck), len(ck_pad),
                 " [p256ecdsa suffix stripped]" if ";" in crypto_key_str else "",
                 len(salt), len(salt_pad))
    return _original_decrypt_raw_data(
        credentials, ck + ck_pad, salt + salt_pad, raw_data,
    )


# --------------------------------------------------------------------------- #


_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_PIDS: set[int] = set()
_SHUTTING_DOWN = False


def _send_telegram_bg(text: str) -> None:
    """Fire the alert on a daemon thread: on_push runs on the MCS event loop
    and a 75s subprocess must never stall heartbeats or later pushes."""
    import threading

    threading.Thread(target=_send_telegram, args=(text,), daemon=True).start()


def _send_telegram(text: str) -> None:
    """Best-effort alert via the configured notifier. Never raises.
    Honors NOTIFY_ENABLED (0/false disables) and NOTIFY_BIN. When the
    notifier binary is absent this is a clean no-op, not an error."""
    if not _notify_enabled():
        return
    _INFLIGHT_LOCK.acquire()
    if _SHUTTING_DOWN:
        _INFLIGHT_LOCK.release()
        return
    pids: list[int] = []

    def _register(p) -> None:
        _INFLIGHT_PIDS.add(p.pid)
        pids.append(p.pid)
        _INFLIGHT_LOCK.release()

    notifier_bin = _notify_bin()
    try:
        try:
            from bridge import notify as _notify
            rc, err = _notify.send(text, "alert", 75, bin=notifier_bin, on_spawn=_register)
        except ImportError:
            import shutil
            if not shutil.which(notifier_bin) and not Path(notifier_bin).exists():
                if not pids:
                    _INFLIGHT_LOCK.release()
                log.warning("notifier unavailable (%s); alert skipped", notifier_bin)
                return
            proc = subprocess.run([notifier_bin, "-l", "alert", "--no-media", "-"],
                                  input=text.encode("utf-8", "replace"),
                                  capture_output=True, timeout=75)
            rc, err = proc.returncode, proc.stderr or b""
            if not pids:
                _INFLIGHT_LOCK.release()
    except (OSError, subprocess.TimeoutExpired) as e:
        if not pids:
            _INFLIGHT_LOCK.release()
        log.warning("notifier spawn failed: %s", e)
        return
    finally:
        if pids:
            with _INFLIGHT_LOCK:
                _INFLIGHT_PIDS.discard(pids[0])
    if rc is None:
        log.warning("notifier timed out after 75s")
    elif rc != 0:
        log.warning("notifier failed rc=%s err=%s",
                    rc, err[:200].decode("utf-8", "replace"))


def _is_approval_push(payload: dict) -> tuple[bool, str]:
    """Classify a MyGate FCM data payload: is it a gate-approval decision?

    Returns (is_approval, reason). We act (fire /trigger) only on approval
    pushes; everything else (Daily-Help check-in/out, feed, chat) is logged
    but ignored. Matching is deliberately broad on the approval side — a false
    positive just makes the bridge find nothing pending (harmless noop), while a
    false negative would MISS a real delivery. So we err toward triggering.
    """
    mt = str(payload.get("MESSAGE_TYPE") or "").upper().replace("-", "_")
    cat = str(payload.get("category") or "").lower()
    ecom = str(payload.get("ecom_request") or "")
    click = str(payload.get("click_action") or payload.get("click_action_v2") or "").lower()
    if mt in APPROVAL_MESSAGE_TYPES:
        return True, f"message_type={mt}"
    if any(h in cat for h in APPROVAL_CATEGORY_HINTS):
        return True, f"category={cat}"
    if ecom == "1":
        return True, "ecom_request=1"
    if "validate" in click or "approve" in click:
        return True, f"click={click}"
    # Daily-Help / attendance / feed are explicitly NOT approvals.
    return False, f"non_approval(mt={mt or '-'},cat={cat or '-'})"


def _fire_trigger(payload: dict, persistent_id: str) -> None:
    """POST /trigger to the bridge — same /trigger contract the bridge expects,
    PLUS the full push `data` payload so the bridge can approve straight from the
    push (no racy list round-trip).

    The bridge owns list -> policy filter -> approve. Best-effort; never raises.

    Why forward the whole payload: MyGate's pending-list endpoint lags the push
    by 15-30s, so a list-then-approve cycle can return empty and let a human guard
    approve first (root-caused 2026-06-22, missed Zepto entry). The approval-
    REQUEST push already carries notification_id / validationid / replyto / flatid
    — everything the approve call needs — so we hand the bridge the payload and it
    approves directly, falling back to the list only if the payload is incomplete.

    Uses stdlib urllib (no httpx dep in this venv); on_push is a sync callback
    so a blocking 8s POST is fine — pushes are serialized and rare.
    """
    title = str(payload.get("title") or payload.get("notice_desc") or "")
    body = str(payload.get("body") or payload.get("subtitle") or "")
    trig = {
        "package": PKG,
        "title": title,
        "text": body,
        "key": f"fcm:{persistent_id}",
        "source": "serverless_fcm",
        # The full MyGate push data payload — lets the bridge approve directly,
        # bypassing the list-propagation race. The bridge validates it and falls
        # back to the list path if any required field is missing.
        "push": payload,
    }
    raw = json.dumps(trig).encode("utf-8")
    headers = {"content-type": "application/json"}
    _token = os.environ.get("BRIDGE_TOKEN", "").strip()
    if _token:
        headers["Authorization"] = f"Bearer {_token}"
    req = urllib.request.Request(
        BRIDGE_TRIGGER, data=raw, headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            log.info("trigger -> %s %s", resp.status,
                     resp.read(120).decode("utf-8", "ignore"))
    except Exception as e:
        log.warning("trigger POST failed: %s", e)
        # Bridge unreachable is the one case worth alerting on — the whole
        # auto-approve chain is down.
        _send_telegram_bg(f"serverless push received but bridge /trigger failed: {e}")


def _record_pid(persistent_id: str) -> None:
    """Append persistent_id to the ring file so we can ack it on the next login.

    Best-effort: any I/O error is logged and swallowed — the listener stays up.
    """
    if not persistent_id:
        return
    try:
        with PIDS.open("a") as f:
            f.write(persistent_id + "\n")
        # Trim ring occasionally to keep the file bounded.
        if PIDS.stat().st_size > PIDS_MAX * 128:
            lines = PIDS.read_text().splitlines()[-PIDS_MAX:]
            PIDS.write_text("\n".join(lines) + "\n")
    except Exception as e:
        log.warning("failed to record persistent_id: %s", e)


def _load_pids() -> list[str]:
    if not PIDS.exists():
        return []
    try:
        return [l.strip() for l in PIDS.read_text().splitlines() if l.strip()][-PIDS_MAX:]
    except Exception as e:
        log.warning("failed to load persistent_ids: %s", e)
        return []


def on_push(notification, persistent_id, context):
    DATA.mkdir(parents=True, exist_ok=True)
    # Record FIRST — if downstream trigger blows up we still ack GCM next login.
    _record_pid(persistent_id)
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "epoch": time.time(),
        "persistent_id": persistent_id,
        "notification": notification,
    }
    log.info("PUSH RECEIVED persistent_id=%s", persistent_id)
    print("\n" + "=" * 64)
    print("PUSH FROM MYGATE (server-side, no Android):")
    print(json.dumps(rec, indent=2)[:4000])
    print("=" * 64 + "\n", flush=True)
    with HITLOG.open("a") as f:
        f.write(json.dumps(rec) + "\n")

    # MyGate FCM data payloads may appear flat or nested under "data".
    data = notification if isinstance(notification, dict) else {}
    payload = data.get("data") if isinstance(data.get("data"), dict) else data

    is_appr, reason = _is_approval_push(payload)
    title = (payload.get("title") or payload.get("notice_desc") or "‹no title›")
    if is_appr:
        log.info("APPROVAL push (%s) — firing /trigger", reason)
        _fire_trigger(payload, persistent_id)
        # No per-push Telegram here: the BRIDGE sends the authoritative
        # "✅ approved" / "🔔 notify-only" receipt after it runs the policy.
        # Double-sending would be confusing. We only log locally.
    else:
        # Non-approval push (maid checkout, feed, ...). Log only, stay quiet.
        log.info("non-approval push ignored (%s) title=%r", reason, str(title)[:60])


async def heartbeat_loop():
    while True:
        HEARTBEAT.write_text(time.strftime("%Y-%m-%dT%H:%M:%S%z") + "\n")
        await asyncio.sleep(30)


async def supervise_client(pc) -> None:
    """Re-exec the process when the MCS client gives up (silent-deafness guard).

    `pc.start()` is FIRE-AND-FORGET: it spawns `_listen()` + `_do_monitor()`
    and returns. When `_listen()` hits 3 sequential ErrorType.CONNECTION errors
    it calls `_terminate()` and stops for good — while THIS process keeps
    running and heartbeat_loop keeps rewriting the heartbeat file. Every health
    check that trusts the heartbeat (or `systemctl is-active`) then sees a
    perfectly healthy listener that is stone deaf.

    2026-10-24: exactly that left the listener deaf 05:04 → 10:06 (5h) with a
    fresh heartbeat the whole time (watchdog paged "mtalk:5228 MISSING /
    heartbeat 9s"); 13 pushes queued at Google and replayed on reconnect.
    Only a socket probe noticed — the stale-heartbeat repair could never fire.

    A self-exec is the cheapest correct repair: creds persist on disk so
    checkin_or_register() just reuses them (no token churn), and the pid is
    preserved so systemd cgroup bookkeeping and the watchdog's `fcm_listener`
    socket match stay intact.
    """
    while True:
        await asyncio.sleep(15)
        tasks = list(getattr(pc, "tasks", []) or [])
        if not tasks or any(not t.done() for t in tasks):
            continue
        # Backoff across re-execs: a network outage that kills every connection
        # attempt must not become a hot loop of checkin_or_register() calls
        # against Google. Boot-fast deaths escalate 20s → 40s → 80s … cap 300s;
        # a session that stayed up HEALTHY_UPTIME resets the ladder.
        restarts = int(os.environ.get("FCM_SUPERVISOR_RESTARTS", "0") or 0)
        if time.monotonic() - STARTED_MONO > HEALTHY_UPTIME:
            restarts = 0
        restarts += 1
        delay = min(20 * (2 ** min(restarts - 1, 4)), 300)
        log.error(
            "MCS client terminated (run_state=%s, all %d tasks done) — re-exec "
            "in %ds (supervisor restart #%d)",
            getattr(pc, "run_state", "?"), len(tasks), delay, restarts,
        )
        await asyncio.sleep(delay)
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        os.environ["FCM_SUPERVISOR_RESTARTS"] = str(restarts)
        # execv would replace this process and destroy the alert thread that
        # enforces the notifier timeout; reap any in-flight notifier group
        # first so it cannot outlive the re-exec.
        global _SHUTTING_DOWN
        with _INFLIGHT_LOCK:
            _SHUTTING_DOWN = True
            pids = list(_INFLIGHT_PIDS)
            _INFLIGHT_PIDS.clear()
        for pid in pids:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                os.waitpid(pid, 0)  # reap before exec; no zombies
            except OSError:
                pass
        os.execv(sys.executable, [sys.executable, "-u",
                                  str(Path(__file__).resolve())])


async def main():
    DATA.mkdir(parents=True, exist_ok=True)
    _init_fcm()
    try:
        c = parse_creds(CREDS_RAW)
    except (FileNotFoundError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        raise SystemExit(2)
    cfg = FcmRegisterConfig(
        project_id=c["project_id"],
        app_id=c["app_id"],
        api_key=c["api_key"],
        messaging_sender_id=c["sender_id"],
        bundle_id=PKG,
    )
    pcfg = FcmPushClientConfig(log_debug_verbose=False)

    creds = None
    if CRED.exists():
        try:
            creds = json.loads(CRED.read_text())
            log.info("reusing saved credentials (token persists across restarts)")
        except Exception:
            creds = None

    def on_creds(cr):
        CRED.write_text(json.dumps(cr, indent=2))
        log.info("credentials updated -> %s", CRED.name)

    pc = FcmPushClient(on_push, cfg, creds, on_creds, config=pcfg)
    # Seed the client with every persistent_id we've already recorded so GCM
    # doesn't replay them on this login. Without this, one push whose decrypt
    # crashes the client will be replayed on every restart -> infinite crash
    # loop (root-caused 2026-08-05, poison mygate_validate_visitor push).
    seeded = _load_pids()
    if seeded:
        pc.persistent_ids = list(seeded)
        log.info("seeded %d persistent_ids to suppress GCM replay", len(seeded))
    token = await pc.checkin_or_register()
    TOKEN_OUT.write_text(token)
    log.info("FCM token ready (prefix=%s...)", token[:24])

    await pc.start()
    log.info("MCS connection started — LISTENING for MyGate pushes")

    asyncio.create_task(heartbeat_loop())
    asyncio.create_task(supervise_client(pc))
    while True:
        await asyncio.sleep(5)


def _parse_args(argv=None):
    import argparse
    ap = argparse.ArgumentParser(
        description="Serverless FCM listener for MyGate. Receives FCM pushes "
                    "and forwards approval pushes to the bridge POST /trigger.",
        epilog="Run --check to validate dependencies and the Firebase creds "
               "file without starting the network client. Creds file: "
               "fcm-direct/.mg_firebase_creds.txt (see "
               ".mg_firebase_creds.example.txt for the 4-line format).")
    ap.add_argument("--check", action="store_true",
                    help="validate dependencies and creds file, print OK or an "
                         "error, and exit without starting the listener")
    return ap.parse_args(argv)


if __name__ == "__main__":
    _args = _parse_args()
    if _args.check:
        raise SystemExit(check())
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("stopped")
