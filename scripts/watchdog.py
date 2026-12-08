#!/usr/bin/env python3
"""
MyGate Bridge watchdog — keeps the full auto-approve chain alive.

Architecture rationale
----------------------
If any piece of the pipeline goes down, auto-approve goes silent and the user
finds out only when a delivery is left waiting at the gate. Watchdog
continuously verifies each piece and self-heals what it can, alerts Telegram
for what it can't.

Chain (top-down):
  1. mygate-bridge.service       — FastAPI on :8723 ; list + policy + approve
  2. mygate-fcm-listener.service — serverless FCM listener, posts to bridge /trigger

The watchdog runs every WATCH_INTERVAL seconds (default 60). Each tick:
  - probes each component
  - attempts a fix for fixable failures (1-fix-per-tick to avoid thrash)
  - records a structured log line
  - alerts Telegram on:
       * any unrecoverable failure
       * any state transition (recovered / degraded)
       * heartbeat absence > QUIET_ALERT_HOURS *if autoapprove is armed*

Designed to be idempotent and survive its own crashes. Run via systemd-user
unit with Restart=always.

Run: ./watchdog.py            (default 60s loop)
     ./watchdog.py --once     (single tick + exit, for cron testing)
     ./watchdog.py --tick 30  (custom interval seconds)
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import socket
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Run as a script from scripts/: the shared notifier lives in the bridge
# package at the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    from bridge.env import load_dotenv as _load_dotenv
    _load_dotenv()
except Exception:
    pass
try:
    from bridge import notify  # noqa: E402
except Exception:
    notify = None  # type: ignore  # bridge-notify may not exist yet; notifier resolves via env/PATH

# ─── Config ──────────────────────────────────────────────────────────────────

REPO = Path(__file__).resolve().parent.parent
BRIDGE_URL = os.environ.get("MYGATE_BRIDGE_URL", "http://127.0.0.1:8723")

# Storage
STATE_DIR = REPO / "data" / "watchdog"

def _ensure_state_dir() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
LAST_TICK = STATE_DIR / "last_tick.json"
LAST_ALERT = STATE_DIR / "last_alert.json"
FAIL_STREAK = STATE_DIR / "fail_streak.json"  # per-probe consecutive-fail counter
LOG_FILE = STATE_DIR / "watchdog.log"

# Tunables
WATCH_INTERVAL_DEFAULT = 60
QUIET_ALERT_HOURS = 36  # alert if no /ingest activity AND armed for this long
ALERT_COOLDOWN_S = 600  # don't repeat same alert within 10 min
# Debounce: only page after a probe has failed this many CONSECUTIVE ticks.
# A transient blip (e.g. container stop/restart that self-heals next tick)
# never reaches the threshold, so the watchdog stops crying wolf during its
# own successful recoveries. Heartbeat dryness is exempt (it's already a
# slow 36h signal — no point double-debouncing it).
ALERT_FAIL_STREAK = 2
# Reconcile: self-trigger the bridge every this-many seconds as an FCM-INDEPENDENT
# safety net. The bridge's /trigger forces a list→approve cycle, so even if the
# FCM push path is dead (doze, zombie socket), any pending entry gets approved
# within RECONCILE_INTERVAL_S instead of sitting until the 36h heartbeat. This is
# the backstop that turns "never goes down" from aspiration into a bounded SLA.
RECONCILE_INTERVAL_S = 180  # 3 min — bounds worst-case approve latency on FCM loss
LAST_RECONCILE = STATE_DIR / "last_reconcile.json"
# Serverless listener: consecutive "fresh heartbeat but no :5228" ticks, plus
# the last time we force-restarted it (rate limit so a genuine network outage
# can't turn into a restart storm).
SERVERLESS_STATE = STATE_DIR / "serverless_fcm.json"
SERVERLESS_MISS_TICKS = 3          # ~3 ticks of confirmed deafness before acting
SERVERLESS_RESTART_COOLDOWN_S = 900

def _read(p: Path) -> str | None:
    try:
        return p.read_text().strip() or None
    except Exception:
        return None


# Alert delivery. Set NOTIFY_ENABLED=0 to disable alerts entirely.
# NOTIFY_BIN overrides the binary; WATCHDOG_NOTIFY_BIN is kept as a
# watchdog-specific override. When neither is set, fall back to the
# bridge notify module default and finally to a binary on PATH.
def _notify_enabled() -> bool:
    """Aligns with bridge/notify._is_enabled(): unset = auto-detect on PATH."""
    raw = os.environ.get("NOTIFY_ENABLED")
    if raw is not None:
        return raw.strip().lower() not in ("0", "false", "no", "off", "")
    return shutil.which("hermes-notify") is not None

def _resolve_notify_bin() -> str:
    import shutil
    for key in ("WATCHDOG_NOTIFY_BIN", "NOTIFY_BIN"):
        v = os.environ.get(key, "").strip()
        if v:
            return v
    try:
        v = getattr(notify, "NOTIFY_BIN", None) or getattr(notify, "DEFAULT_BIN", None)
        if v:
            return str(v)
    except Exception:
        pass
    return shutil.which("hermes-notify") or "hermes-notify"

NOTIFY_BIN = _resolve_notify_bin()


# ─── Result types ────────────────────────────────────────────────────────────

@dataclass
class Probe:
    name: str
    ok: bool
    detail: str = ""
    fixed: bool = False         # we performed a self-heal during this tick
    unrecoverable: bool = False  # we tried and couldn't fix


@dataclass
class TickReport:
    ts: float = field(default_factory=time.time)
    probes: list[Probe] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)

    def all_ok(self) -> bool:
        return all(p.ok for p in self.probes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(self.ts)),
            "probes": [p.__dict__ for p in self.probes],
            "actions": self.actions,
            "alerts": self.alerts,
            "all_ok": self.all_ok(),
        }


# ─── Shell helpers ───────────────────────────────────────────────────────────

def run(cmd: list[str], timeout: int = 10, check: bool = False,
        input: str | None = None) -> subprocess.CompletedProcess:
    """Run a command with a hard timeout. Never raises unless check=True."""
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=check,
            input=input,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"timeout after {timeout}s")
    except FileNotFoundError as e:
        return subprocess.CompletedProcess(cmd, 127, "", f"not found: {e}")
    except OSError as e:
        return subprocess.CompletedProcess(cmd, 126, "", f"spawn failed: {e}")


def systemctl_user(*args: str) -> subprocess.CompletedProcess:
    """systemctl --user wrapper. When systemctl is absent (macOS, containers,
    non-systemd hosts) returns rc=127 so probes degrade instead of crashing.
    Restart actions become no-ops; the failure shows up as an unrecoverable
    probe failure and an alert (when notifications are enabled)."""
    if shutil.which("systemctl") is None:
        return subprocess.CompletedProcess(["systemctl", "--user"] + list(args), 127, "", "systemctl not available")
    return run(["systemctl", "--user"] + list(args), timeout=15)


# ─── Probes (and their fixes) ────────────────────────────────────────────────

def probe_bridge() -> Probe:
    try:
        with urllib.request.urlopen(f"{BRIDGE_URL}/healthz", timeout=5) as r:
            data = json.loads(r.read())
            if data.get("ok"):
                return Probe("bridge", True, f"pending={data.get('pending', 0)}")
            return Probe("bridge", False, f"healthz returned ok=false: {data}")
    except Exception as e:
        # Try to self-heal
        sc = systemctl_user("is-active", "mygate-bridge.service")
        if sc.stdout.strip() != "active":
            r = systemctl_user("restart", "mygate-bridge.service")
            if r.returncode == 0:
                time.sleep(3)
                try:
                    urllib.request.urlopen(f"{BRIDGE_URL}/healthz", timeout=5).read()
                    return Probe("bridge", True, "restarted", fixed=True)
                except Exception:
                    pass
        return Probe("bridge", False, f"down: {e}", unrecoverable=True)


def probe_serverless_fcm() -> Probe:
    """Health of the SERVERLESS FCM listener — now the PRIMARY wake path.

    The serverless listener (fcm_listener.py, systemd: mygate-fcm-listener)
    holds a pure-Python MCS socket to Google and POSTs /trigger on MyGate
    approval pushes — no Android. It can fail two ways:
      1. process dead / crashed  -> systemd Restart=always usually covers it,
         but a crash-loop or a hung process won't recover on its own.
      2. ZOMBIE MCS socket: heartbeat file goes stale while the process lives
         (Doze/NAT-timeout class). The kernel
         may still show ESTAB, so we trust the HEARTBEAT file (rewritten every
         ~30s by the listener) as the liveness signal, not the socket alone.

    Self-heal: if the heartbeat is older than STALE_S, restart the service
    (forces a fresh checkin_or_register + MCS reconnect). The token persists
    across restarts (saved creds), so this is cheap and safe.
    """
    hb = REPO / "data" / "fcm_listener_heartbeat.txt"
    STALE_S = 180  # heartbeat cadence is 30s; 6 missed beats = clearly wedged
    svc = "mygate-fcm-listener.service"

    active = systemctl_user("is-active", svc).stdout.strip()
    if active != "active":
        systemctl_user("restart", svc)
        return Probe("serverless_fcm", True, f"service was {active!r} — restarted",
                     fixed=True)

    try:
        age = time.time() - hb.stat().st_mtime
    except FileNotFoundError:
        # No heartbeat yet (just started?) — give it one cycle before alarming.
        return Probe("serverless_fcm", True, "no heartbeat file yet (fresh start)")

    if age <= STALE_S:
        # Confirm our process actually holds an ESTAB :5228 socket too.
        ss = run(["ss", "-tnp"], timeout=6).stdout
        has_mtalk = any(":5228" in ln and "ESTAB" in ln and "fcm_listener" in ln
                        for ln in ss.splitlines())
        if not has_mtalk:
            # Heartbeat fresh but no labelled socket — ss -p may lack perms;
            # fall back to a process-agnostic ESTAB check before judging.
            has_mtalk = any(":5228" in ln and "ESTAB" in ln for ln in ss.splitlines())
        if has_mtalk:
            st = _load_serverless_state()
            if st.get("misses"):
                st["misses"] = 0
                _save_serverless_state(st)
            return Probe("serverless_fcm", True,
                         f"heartbeat {int(age)}s, mtalk:5228 ESTAB, listening")

        # DEAF CLIENT: heartbeat fresh but NO socket. firebase_messaging's
        # `_listen()` gives up after 3 sequential CONNECTION errors and calls
        # `_terminate()`, but `start()` is fire-and-forget — the process and
        # its heartbeat task live on, so the stale-heartbeat repair below can
        # NEVER fire for the most common outage there is. 2026-10-24: 5h deaf
        # (05:04→10:06) with a green heartbeat; 13 pushes queued at Google.
        # Restart (which re-runs checkin_or_register; creds are persisted so
        # it's a reuse, no token churn) after N consecutive misses, and never
        # faster than the cooldown.
        now = time.time()
        st = _load_serverless_state()
        misses = int(st.get("misses", 0) or 0) + 1
        last_restart = float(st.get("last_restart", 0) or 0)
        if (misses >= SERVERLESS_MISS_TICKS
                and now - last_restart >= SERVERLESS_RESTART_COOLDOWN_S):
            systemctl_user("restart", svc)
            _save_serverless_state({"misses": 0, "last_restart": now})
            return Probe("serverless_fcm", True,
                         f"deaf client (heartbeat {int(age)}s, no mtalk:5228, "
                         f"{misses} ticks) — restarted", fixed=True)
        _save_serverless_state({"misses": misses, "last_restart": last_restart})
        # Stable FAIL text on purpose: _alert_key buckets on detail, so a
        # per-tick counter here would mint a new key every tick and page
        # Telegram continuously for the whole outage.
        return Probe("serverless_fcm", False,
                     "deaf client: no mtalk:5228 ESTAB (heartbeat fresh)")

    # Heartbeat stale -> the listener is wedged. Restart to force reconnect.
    systemctl_user("restart", svc)
    _save_serverless_state({"misses": 0, "last_restart": time.time()})
    return Probe("serverless_fcm", True,
                 f"heartbeat stale {int(age)}s > {STALE_S}s — restarted",
                 fixed=True)


def probe_poison_pushes() -> Probe:
    """Alert when pushes are ARRIVING but failing to decode ('poison pushes').

    Poison pushes are acked + swallowed (fcm_listener._safe_handle_data_message)
    so the MCS socket and heartbeat stay green through a TOTAL decode failure —
    exactly how MyGate's 2026-10-16 switch to the webpush envelope silently
    dropped 23 pushes in a day (any approval among them was lost forever).
    Detection must come from the log, not the socket.

    Offset-based: state stores a byte offset into fcm-listener.log; only lines
    appended AFTER the first deployment of this probe can alert. Historical
    drops (incl. those from before a fix) are never re-counted, and a restart
    of the watchdog does not re-page. 3+ new drops within an hour = FAIL ->
    Telegram. Alert-only (the cure is a decode change, not a restart).
    Forensics for each drop land in data/poison_dumps/*.json.
    """
    path = REPO / "logs" / "fcm-listener.log"
    state_path = REPO / "data" / "watchdog" / "poison_events.json"
    HOUR = 3600
    now = time.time()

    try:
        state = json.loads(state_path.read_text())
    except Exception:
        state = {}
    events = [e for e in state.get("events", [])
              if isinstance(e, dict) and now - e.get("ts", 0) < HOUR]

    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return Probe("poison_pushes", True, "no listener log yet")
    except Exception as e:
        return Probe("poison_pushes", True, f"log stat failed ({e})")

    offset = state.get("offset")
    if not isinstance(offset, int) or offset < 0 or offset > size:
        # First deployment of this probe, or the log was truncated/rotated:
        # start watching from the CURRENT end so pre-existing history never
        # alerts (historical drops get their due via the incident report).
        offset = size

    try:
        with path.open("rb") as f:
            f.seek(offset)
            chunk = f.read()
    except Exception as e:
        return Probe("poison_pushes", True, f"log read failed ({e})")

    # Process only COMPLETE lines; a trailing partial line waits for next tick.
    cut = chunk.rfind(b"\n")
    if cut == -1:
        consumed, complete = 0, b""
    else:
        consumed, complete = cut + 1, chunk[:cut + 1]

    for raw in complete.decode("utf-8", "ignore").splitlines():
        if "poison push swallowed" not in raw:
            continue
        try:
            ts = time.mktime(time.strptime(raw[:19], "%Y-%m-%d %H:%M:%S"))
        except Exception:
            ts = now
        events.append({"ts": ts})

    offset += consumed
    events = [e for e in events if now - e.get("ts", 0) < HOUR][-200:]
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps({"offset": offset, "events": events}))
    except Exception:
        pass

    n = len(events)
    if n >= 3:
        # Keep the FAIL text STABLE: _alert_key buckets on detail, so a
        # changing count here would mint a fresh key every tick and re-page
        # Telegram continuously during a flood.
        return Probe("poison_pushes", False,
                     "undecodable pushes ARRIVING — ACKED + DROPPED, approvals may be lost")
    return Probe("poison_pushes", True, f"{n} undecodable push(es) in the last hour")


def probe_api_auth() -> Probe:
    """Hit /notif/v2/validation/active with our stored auth. 200 = healthy.

    401/403 = stored auth has rotated and a re-login is needed (OTP flow,
    unrecoverable from watchdog — alert the user so they refresh).
    """
    try:
        # Imported lazily so a missing bridge module doesn't break watchdog.
        sys.path.insert(0, str(REPO))
        from bridge import mygate_api  # type: ignore
        auth = mygate_api.load_auth()
        headers = mygate_api._build_headers(auth)  # type: ignore[attr-defined]
        params = {
            "userid": auth["user_id"],
            "flatid": auth["active_flatid"],
            "type": "N",
        }
        import httpx
        host = auth.get("host", "https://app.mygate.in").rstrip("/")
        if not host.startswith("http"):
            host = f"https://{host}"
        r = httpx.get(f"{host}/notif/v2/validation/active",
                      headers=headers, params=params, timeout=8)
        if r.status_code == 200:
            return Probe("api_auth", True, "200 ok")
        if r.status_code in (401, 403):
            return Probe(
                "api_auth", False,
                f"auth rotated (HTTP {r.status_code}) — refresh .mygate_auth.json",
                unrecoverable=True,
            )
        return Probe("api_auth", False, f"HTTP {r.status_code}",
                     unrecoverable=True)
    except Exception as e:
        # Network blip / DNS hiccup — don't alarm, retry next tick.
        return Probe("api_auth", True, f"skipped: {type(e).__name__}")


def probe_reconcile(armed: bool) -> Probe:
    """FCM-independent safety net: periodically self-trigger the bridge.

    THE backstop for "never goes down". The bridge normally wakes on an FCM push
    (listener → /trigger). But if that push path silently dies — Doze zombie
    socket, GMS not reconnecting, container hiccup — a pending approval would sit
    unprocessed (observed: a 10h outage on 2026-06-15). This probe POSTs a
    synthetic /trigger every RECONCILE_INTERVAL_S, which forces the bridge to
    list pending entries and approve any that are there — REGARDLESS of FCM. So
    worst-case approve latency on a dead push channel drops from ~36h (old
    heartbeat) to ≤3 min.

    Cheap and safe: /trigger is idempotent (dedup TTL prevents re-approving an
    already-handled nid), and when nothing's pending it's a no-op list call.
    Throttled by a state file so it fires on the right cadence even though the
    watchdog ticks every 60s. Skipped when disarmed.
    """
    if not armed:
        return Probe("reconcile", True, "disarmed (skip)")
    now = time.time()
    try:
        last = json.loads(LAST_RECONCILE.read_text()).get("ts", 0)
    except Exception:
        last = 0
    if now - last < RECONCILE_INTERVAL_S:
        return Probe("reconcile", True, f"next in {RECONCILE_INTERVAL_S-(now-last):.0f}s")
    # Fire a synthetic trigger; the bridge does the list→approve.
    try:
        body = json.dumps({"package": "com.mygate.user",
                           "title": "watchdog reconcile",
                           "text": "periodic FCM-independent sweep"}).encode()
        _headers = {"content-type": "application/json"}
        _token = os.environ.get("BRIDGE_TOKEN", "").strip()
        if _token:
            _headers["Authorization"] = f"Bearer {_token}"
        req = urllib.request.Request(f"{BRIDGE_URL}/trigger", data=body,
                                     headers=_headers, method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            ok = r.status in (200, 202)
        try:
            LAST_RECONCILE.write_text(json.dumps({"ts": now}))
        except Exception:
            pass
        if ok:
            return Probe("reconcile", True, "swept (FCM-independent)", fixed=False)
        return Probe("reconcile", False, f"trigger HTTP {r.status}")
    except Exception as e:
        return Probe("reconcile", False, f"sweep failed: {type(e).__name__}")


def _newest_fcm_push_epoch() -> float | None:
    """Epoch of the most recent FCM push the serverless listener received.

    ANY push counts (Daily-Help check-in/out, feed, gate approvals) — they all
    prove the full receive chain is alive: MCS socket → on_push → disk. This is
    the real liveness signal in the serverless-primary architecture, where
    /trigger only fires on the rare APPROVAL push (a quiet delivery day is not a
    failure). Reads the tail of data/fcm_push_hits.jsonl cheaply.
    """
    hits = REPO / "data" / "fcm_push_hits.jsonl"
    if not hits.exists():
        return None
    try:
        with hits.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 8192))
            lines = f.read().decode("utf-8", errors="ignore").splitlines()
        for ln in reversed(lines):
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
            except Exception:
                continue
            ep = obj.get("epoch")
            if ep:
                return float(ep)
    except Exception:
        return None
    return None


def probe_heartbeat(armed: bool) -> Probe:
    """Liveness of the wake→approve chain (serverless-primary aware).

    THE FIX (2026-06-19): the old probe used "no /trigger activity in 36h = dead"
    as a proxy for liveness. That held when an Android listener forwarded EVERY
    MyGate notification (so a quiet-but-alive system still produced triggers).
    Now the serverless listener only fires /trigger on
    APPROVAL pushes — so a 40h gap with no delivery produced a FALSE "DOWN" alarm
    while the system was perfectly healthy (FCM pushes arriving every few hours).

    New layered liveness, in priority order:
      1. PRIMARY — serverless FCM push freshness. If the listener received ANY
         push within QUIET_ALERT_HOURS, the wake path is provably alive. No
         delivery just means no delivery; that is NOT a fault.
      2. SECONDARY — /trigger activity in the bridge audit (covers a recent
         approval).
      3. Only if BOTH are silent beyond QUIET_ALERT_HOURS do we alarm — that is a
         genuinely dead receive chain (MCS dropped and never reconnected, etc.).

    Note: the serverless socket/heartbeat itself is also guarded every tick by
    probe_serverless_fcm (restarts on a stale heartbeat), so this probe is the
    slow backstop, not the first line of defense.
    """
    if not armed:
        return Probe("heartbeat", True, "autoapprove disarmed (skip)")

    now = time.time()

    # 1) PRIMARY: serverless FCM push freshness.
    push_ep = _newest_fcm_push_epoch()
    if push_ep is not None:
        push_age_h = (now - push_ep) / 3600
        if push_age_h <= QUIET_ALERT_HOURS:
            return Probe("heartbeat", True,
                         f"FCM push {push_age_h:.1f}h ago (wake path alive)")

    # 2) SECONDARY: /trigger activity in the audit log.
    audit_path = REPO / "data" / "audit.jsonl"
    ACTIVITY = {"list_ok", "approved", "noop", "skip_disarmed", "dedup_skip",
                "noop_all_dedup", "debounce", "foreign_pkg", "approve_fail",
                "list_fail", "inflight_skip"}
    trig_age_h = None
    if audit_path.exists():
        try:
            with audit_path.open("rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 16384))
                last_lines = f.read().decode("utf-8", errors="ignore").splitlines()
            for ln in reversed(last_lines):
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    obj = json.loads(ln)
                except Exception:
                    continue
                if obj.get("evt") in ACTIVITY and "ts" in obj:
                    trig_age_h = (now - float(obj["ts"])) / 3600
                    break
        except Exception as e:
            return Probe("heartbeat", False, f"audit read failed: {e}",
                         unrecoverable=True)
    if trig_age_h is not None and trig_age_h <= QUIET_ALERT_HOURS:
        return Probe("heartbeat", True, f"last trigger {trig_age_h:.1f}h ago")

    # 3) Both silent → genuine concern. Report whichever signal we have.
    if push_ep is None and trig_age_h is None:
        return Probe("heartbeat", False,
                     "no FCM push and no trigger activity recorded yet",
                     unrecoverable=True)
    parts = []
    if push_ep is not None:
        parts.append(f"last FCM push {(now-push_ep)/3600:.1f}h ago")
    else:
        parts.append("no FCM push hits")
    if trig_age_h is not None:
        parts.append(f"last trigger {trig_age_h:.1f}h ago")
    return Probe(
        "heartbeat", False,
        f"wake path SILENT >{QUIET_ALERT_HOURS}h while armed ({'; '.join(parts)})",
        unrecoverable=True,
    )


# ─── Autoapprove status ─────────────────────────────────────────────────────

def is_autoapprove_armed() -> bool:
    """v5: arming is exposed on /healthz as `armed` (no /autoapprove/status)."""
    try:
        with urllib.request.urlopen(f"{BRIDGE_URL}/healthz", timeout=5) as r:
            return bool(json.loads(r.read()).get("armed"))
    except Exception:
        return False


# ─── Alerting (Telegram) ────────────────────────────────────────────────────

def _alert_key(probe_name: str, detail: str) -> str:
    # bucket alerts by (probe, simplified detail) to apply cooldown
    return f"{probe_name}:{detail[:80]}"


def _load_alert_state() -> dict[str, float]:
    try:
        return json.loads(LAST_ALERT.read_text())
    except Exception:
        return {}


def _save_alert_state(state: dict[str, float]) -> None:
    try:
        _ensure_state_dir()
        LAST_ALERT.write_text(json.dumps(state))
    except Exception:
        pass


_INFLIGHT_NOTIFIER_PID: int | None = None
_SHUTDOWN_REQUESTED = False
_SPAWN_IN_PROGRESS = False


def _shutdown(signum, _frame) -> None:
    """SIGTERM/SIGINT: kill the in-flight notifier PROCESS GROUP before exit.

    PDEATHSIG covers only the immediate child; the notifier's bws grandchild
    is cleared when the notifier forks. The notifier runs with
    start_new_session=True, so killpg(pid) reaps the notifier AND bws in one
    shot — the unit's KillMode=process would otherwise leave bws running.

    A signal that arrives between spawn and PID registration cannot kill the
    group yet; it sets _SHUTDOWN_REQUESTED and send_telegram finishes the job
    the moment the pid is known.
    """
    global _SHUTDOWN_REQUESTED
    pid = _INFLIGHT_NOTIFIER_PID
    if pid:
        with contextlib.suppress(OSError):
            os.killpg(pid, signal.SIGKILL)
        raise SystemExit(0)
    if _SPAWN_IN_PROGRESS:
        # defer only inside the fork->register window; send_telegram finishes
        # the kill as soon as the pid exists
        _SHUTDOWN_REQUESTED = True
        return
    raise SystemExit(0)  # nothing running: exit immediately


def send_telegram(text: str) -> bool:
    """Deliver via `hermes-notify` — the Hermes Pager channel (send-only bot).

    A direct Bot API call now (no agent cold-start), bounded to 20s so a
    60s tick can absorb it:
    a slow alert must never block the watchdog tick. Body goes on stdin so
    report text can never be parsed as CLI flags.
    """
    if not _notify_enabled():
        return False
    if not (Path(NOTIFY_BIN).exists() and os.access(NOTIFY_BIN, os.X_OK)) and shutil.which(NOTIFY_BIN) is None:
        print(f"[watchdog] send_telegram: notifier missing or not executable at {NOTIFY_BIN}",
              file=sys.stderr, flush=True)
        return False
    global _SPAWN_IN_PROGRESS, _INFLIGHT_NOTIFIER_PID

    def _register(p) -> None:
        global _SPAWN_IN_PROGRESS, _INFLIGHT_NOTIFIER_PID
        _INFLIGHT_NOTIFIER_PID = p.pid
        _SPAWN_IN_PROGRESS = False  # cleared only AFTER the pid is registered
        if _SHUTDOWN_REQUESTED:
            # signal arrived during spawn; finish the shutdown now that the pid
            # is known (otherwise the group would survive the process)
            with contextlib.suppress(OSError):
                os.killpg(p.pid, signal.SIGKILL)
            raise SystemExit(0)

    _SPAWN_IN_PROGRESS = True
    try:
        if notify is not None:
            rc, err = notify.send(text, "alert", 20, bin=NOTIFY_BIN, on_spawn=_register)
        else:
            import shutil as _sh
            if not (Path(NOTIFY_BIN).exists() and os.access(NOTIFY_BIN, os.X_OK)) and not _sh.which(NOTIFY_BIN):
                _SPAWN_IN_PROGRESS = False
                print(f"[watchdog] send_telegram: notifier missing at {NOTIFY_BIN}", file=sys.stderr, flush=True)
                return False
            _proc = subprocess.run([NOTIFY_BIN, "-l", "alert", "--no-media", "-"],
                                   input=text.encode("utf-8", "replace"),
                                   capture_output=True, timeout=20)
            rc, err = _proc.returncode, _proc.stderr or b""
    except (OSError, subprocess.TimeoutExpired) as e:
        _SPAWN_IN_PROGRESS = False
        print(f"[watchdog] send_telegram: spawn failed: {e}",
              file=sys.stderr, flush=True)
        if _SHUTDOWN_REQUESTED:
            raise SystemExit(0)  # deferred SIGTERM must not be lost
        return False
    finally:
        _INFLIGHT_NOTIFIER_PID = None
    if rc is None:
        print("[watchdog] send_telegram: notifier timed out after 20s",
              file=sys.stderr, flush=True)
        return False
    if rc != 0:
        print(f"[watchdog] send_telegram failed rc={rc} "
              f"err={err[:200].decode('utf-8', 'replace')}",
              file=sys.stderr, flush=True)
    return rc == 0


def _load_serverless_state() -> dict[str, Any]:
    try:
        return json.loads(SERVERLESS_STATE.read_text())
    except Exception:
        return {}


def _save_serverless_state(state: dict[str, Any]) -> None:
    try:
        _ensure_state_dir()
        SERVERLESS_STATE.write_text(json.dumps(state))
    except Exception:
        pass


def _load_fail_streak() -> dict[str, int]:
    try:
        return json.loads(FAIL_STREAK.read_text())
    except Exception:
        return {}


def _save_fail_streak(state: dict[str, int]) -> None:
    try:
        _ensure_state_dir()
        FAIL_STREAK.write_text(json.dumps(state))
    except Exception:
        pass





def maybe_alert(report: TickReport) -> None:
    """Telegram only when a failure PERSISTS and is not self-healing.

    Two gates before we page you:
      1. Debounce by consecutive-fail streak — a probe must fail
         ALERT_FAIL_STREAK ticks in a row. This stops the watchdog crying
         wolf during its OWN successful recoveries: a container stop that
         self-heals next tick produces one FAIL tick, streak=1, no alert.
         The streak resets to 0 the instant the probe goes green (incl.
         fixed=True self-heals, which report ok=True).
      2. Cooldown — don't repeat the same alert within ALERT_COOLDOWN_S.

    Exemption: `heartbeat` dryness is already a slow 36h signal, so it pages
    on the first failing tick (no point debouncing a 36h-granularity probe).
    """
    streaks = _load_fail_streak()
    state = _load_alert_state()
    now = time.time()
    msgs: list[str] = []
    new_keys: list[str] = []

    # Build the set of probe names present this tick so we can reset streaks
    # for any probe that recovered (or wasn't run because an earlier gate
    # short-circuited — treat absent as "not failing" and clear it).
    seen = {p.name for p in report.probes}
    for name in list(streaks):
        if name not in seen:
            streaks.pop(name, None)

    for p in report.probes:
        if p.ok:
            # Recovered (or self-healed) — clear the streak so the next blip
            # starts counting fresh.
            streaks[p.name] = 0
            continue
        # Probe is failing this tick — increment its consecutive-fail streak.
        streaks[p.name] = streaks.get(p.name, 0) + 1
        # Heartbeat is exempt from debounce (already a 36h-slow signal).
        threshold = 1 if p.name == "heartbeat" else ALERT_FAIL_STREAK
        if streaks[p.name] < threshold:
            # Not persistent yet — stay quiet, give the self-heal a chance.
            continue
        key = _alert_key(p.name, p.detail)
        last = state.get(key, 0)
        if now - last < ALERT_COOLDOWN_S:
            continue
        state[key] = now
        new_keys.append(key)
        streak_n = streaks[p.name]
        if p.unrecoverable:
            msgs.append(f"🚨 *{p.name}* DOWN ({streak_n} ticks) — {p.detail}")
        else:
            msgs.append(f"⚠️ *{p.name}* degraded ({streak_n} ticks) — {p.detail}")
    if msgs:
        body = "🛡️ MyGate watchdog\n\n" + "\n".join(msgs)
        # Synchronous, bounded send (20s cap inside send_telegram). A 60s tick
        # can afford it, and it makes the cooldown bookkeeping trivial: the
        # reservation survives only when delivery actually succeeded.
        if send_telegram(body):
            report.alerts.extend(msgs)
        else:
            for k in new_keys:
                state.pop(k, None)
    _save_alert_state(state)
    _save_fail_streak(streaks)


# ─── Tick ───────────────────────────────────────────────────────────────────

def tick() -> TickReport:
    report = TickReport()
    armed = is_autoapprove_armed()

    # Order matters: each step's fix presumes earlier steps are up.
    report.probes.append(probe_bridge())
    # Serverless FCM listener is the wake path.
    report.probes.append(probe_serverless_fcm())
    # Silent-drop detector: pushes that ARRIVE but fail to decode are acked and
    # lost; the socket/heartbeat probes stay green through exactly that failure
    # (2026-10-16 incident), so surface it as its own alert-only probe.
    report.probes.append(probe_poison_pushes())
    # ZERO periodic MyGate polling (2026-06-15). REMOVED:
    #   - probe_api_auth  (was GET /notif/v2/validation/active EVERY 60s = 1440/day)
    #   - probe_reconcile (was POST /trigger every 180s = 480/day)
    # Both polled MyGate's servers on a timer and risked rate-limit/blacklist.
    # The bridge is push-only again (the original design): a real FCM push →
    # one list → one approve. Auth death surfaces organically on the next real
    # push→list (bridge flips auth_dead + alerts). FCM-channel liveness is
    # guarded by probe_serverless_fcm. The api_auth/reconcile functions remain defined for manual/debug
    # use but are no longer invoked on the tick loop.
    report.probes.append(probe_heartbeat(armed))

    # Persist tick + log line
    try:
        _ensure_state_dir()
        LAST_TICK.write_text(json.dumps(report.to_dict(), indent=2))
    except Exception:
        pass
    line = " ".join(
        f"{p.name}={'OK' if p.ok else 'FAIL'}{('(fixed)' if p.fixed else '')}"
        for p in report.probes
    )
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] armed={armed} {line}"
    try:
        _ensure_state_dir()
        with LOG_FILE.open("a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)

    maybe_alert(report)
    return report


def loop(interval: int) -> None:
    while True:
        try:
            tick()
        except Exception as e:
            print(f"[watchdog] tick crashed: {e}", file=sys.stderr, flush=True)
        time.sleep(interval)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="single tick, then exit")
    ap.add_argument("--tick", type=int, default=WATCH_INTERVAL_DEFAULT,
                    help=f"interval seconds (default {WATCH_INTERVAL_DEFAULT})")
    args = ap.parse_args()
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    if args.once:
        r = tick()
        return 0 if r.all_ok() else 1
    loop(args.tick)
    return 0


if __name__ == "__main__":
    sys.exit(main())
