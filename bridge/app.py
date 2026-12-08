"""MyGate auto-approval bridge.

Trigger : the FCM listener (fcm-direct/fcm_listener.py) POSTs each
          approval-relevant MyGate push to POST /trigger.
Action  : Bridge calls GET /notif/v2/validation/active for this flat, then
          POSTs the entry's own `replyto` URL with valstatus="A" for each
          pending entry that passes the provider allowlist.
No polling. No UI-tap fallback. No classifier.

Contract intentionally tiny (bind loopback-only; see README):
  POST /trigger      {package, push?{...}} -> 202 (optionally bearer-gated)
  GET  /healthz      {ok, armed, auth_dead, approved_recent}
  POST /reload       reload .mygate_auth.json, clears auth_dead (optionally gated)
  GET  /             tiny human status page (counts only, no PII)
  GET  /audit/tail   recent audit lines (requires BRIDGE_TOKEN)

State: process-local, single flat, single process.
- asyncio.Lock per-flat (we serve one flat), serialises list-then-approve
- in_flight set + TTL approved dict keyed by notification_id (15 min)
- last_trigger_at for ingress debounce (800 ms)
- auth_dead flag flips on first 401 from MyGate; cleared on /reload

Optional alerts go via bridge/notify.py (hermes-notify compatible binary,
NOTIFY_BIN / NOTIFY_ENABLED) when enabled; everything else lives in
data/audit.jsonl.
- 401 from MyGate            -> auth_dead + 1 alert (throttled 1h)
- 3 consec list failures     -> 1 alert (throttled 5 min)
- approve_fail mid-cycle     -> only alerts in "loud" mode (per-event)
- Per-event receipt          -> opt-in via TELEGRAM_PER_EVENT=1 in env
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from bridge import mygate_api as mg
from bridge import notify
from bridge import policy as pol

# --------------------------------------------------------------------------- #
# Config (env-driven, sensible defaults)                                      #
# --------------------------------------------------------------------------- #
ROOT          = Path(__file__).resolve().parent.parent
AUTH_PATH     = Path(os.environ.get("MYGATE_AUTH_PATH", str(ROOT / ".mygate_auth.json")))
DATA_DIR      = Path(os.environ.get("MYGATE_DATA_DIR", str(ROOT / "data")))
AUDIT_PATH    = DATA_DIR / "audit.jsonl"
AUTOAPPROVE_PATH = Path(os.environ.get("MYGATE_AUTOAPPROVE_PATH", str(DATA_DIR / "autoapprove.json")))
ARMED         = os.environ.get("MYGATE_ARMED", "0") == "1"

# Listener may double-fire (FCM retries, system re-deliveries). Collapse.
DEBOUNCE_MS    = int(os.environ.get("MYGATE_DEBOUNCE_MS", "800"))
DEDUP_TTL_S    = int(os.environ.get("MYGATE_DEDUP_TTL_S", "900"))     # 15 min
HTTP_TIMEOUT_S = float(os.environ.get("MYGATE_HTTP_TIMEOUT_S", "8.0"))
APPROVE_RETRY  = int(os.environ.get("MYGATE_APPROVE_RETRY", "1"))     # one retry on 5xx
RETRY_EMPTY_S  = float(os.environ.get("MYGATE_EMPTY_RETRY_S", "1.2")) # push-list race

# Alerts go through bridge/notify.py (optional hermes-notify compatible
# binary). NOTIFY_ENABLED unset means auto-detect hermes-notify on PATH;
# NOTIFY_ENABLED=0 or a missing binary is a clean no-op. NOTIFY_BIN pins a
# specific binary. The token must never live in this repo (the notifier reads
# it from its own store).
NOTIFY_BIN     = notify.NOTIFY_BIN
TG_PER_EVENT   = os.environ.get("TELEGRAM_PER_EVENT", "0") == "1"

# Optional bearer auth for the control endpoints (/trigger, /reload,
# /audit/tail). When BRIDGE_TOKEN is unset, no auth is required (loopback
# only, bind 127.0.0.1). When set, callers must send
# `Authorization: Bearer <BRIDGE_TOKEN>`; wrong/missing tokens get 401.
BRIDGE_TOKEN   = os.environ.get("BRIDGE_TOKEN", "").strip()

# Source package the listener will forward; bridge re-checks defensively.
SOURCE_PKG     = os.environ.get("MYGATE_SOURCE_PACKAGE", "com.mygate.user")

# --------------------------------------------------------------------------- #
log = logging.getLogger("mygate.bridge")
logging.basicConfig(
    level=os.environ.get("MYGATE_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s :: %(message)s",
)
DATA_DIR.mkdir(parents=True, exist_ok=True)


# --------------------------------------------------------------------------- #
# Process-local state                                                         #
# --------------------------------------------------------------------------- #
class State:
    def __init__(self) -> None:
        self.auth: dict[str, str] | None = None
        self.lock: asyncio.Lock = asyncio.Lock()
        self.approved: dict[str, float] = {}     # nid -> approved_at (epoch)
        self.in_flight: set[str] = set()
        self.last_trigger_at: float = 0.0
        self.auth_dead: bool = False
        self.consec_list_fail: int = 0
        self.tg_last: dict[str, float] = {}      # key -> last sent
        self.recent: deque[dict[str, Any]] = deque(maxlen=20)
        self.client: httpx.AsyncClient | None = None
        self.boot_ts: float = time.time()

    def gc(self) -> None:
        cutoff = time.time() - DEDUP_TTL_S
        self.approved = {k: v for k, v in self.approved.items() if v > cutoff}


S = State()


# --------------------------------------------------------------------------- #
# Audit + telegram                                                            #
# --------------------------------------------------------------------------- #
def _audit(evt: str, **fields: Any) -> None:
    line = {"ts": time.time(), "evt": evt, **fields}
    try:
        with AUDIT_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, default=str) + "\n")
    except Exception as e:           # logging must NEVER raise into the request
        log.warning("audit write failed: %s", e)
    log.info("%s %s", evt, {k: v for k, v in fields.items() if k != "raw"})


async def _telegram(key: str, text: str, *, throttle_s: int = 600,
                    level: str = "warn") -> None:
    """Best-effort alert via bridge/notify.py (optional notifier).

    `key` namespaces throttling so a chatty failure mode doesn't spam: 1
    message per (key, throttle_s) window. `level` picks the glyph
    (info/success/warn/alert).

    The body is piped on stdin (report text must never be a bare positional:
    it can start with '-'). A no-op notifier (NOTIFY_ENABLED=0 or missing
    binary) returns immediately; 75s stays as a hard ceiling for a slow
    notifier. The approve path never blocks on a receipt (the approve
    already completed).
    """
    now = time.time()
    if now - S.tg_last.get(key, 0.0) < throttle_s:
        return
    S.tg_last[key] = now
    spawned: list = []
    try:
        rc, err = await asyncio.to_thread(
            notify.send, text, level, 75.0,
            bin=NOTIFY_BIN, on_spawn=spawned.append,
        )
    except asyncio.CancelledError:
        # task cancellation must not orphan the notifier group
        if spawned:
            with contextlib.suppress(OSError):
                os.killpg(spawned[0].pid, signal.SIGKILL)
        raise
    except Exception as e:
        log.warning("notify spawn failed: %s", e)
        return
    if rc is None:
        log.warning("notify timed out after 75s")
    elif rc != 0:
        log.warning("notify failed rc=%s err=%s",
                    rc, err[:200].decode("utf-8", "ignore"))


# --------------------------------------------------------------------------- #
# Approve helper (uses canonical mygate_api but async wraps for http reuse)   #
# --------------------------------------------------------------------------- #
async def _list_pending() -> list[mg.PendingEntry] | None:
    """Return list of pending entries, or None on transient failure."""
    assert S.client and S.auth
    url = S.auth["host"].rstrip("/") + mg.PATH_PENDING
    params = {"userid": S.auth["user_id"], "flatid": S.auth["active_flatid"], "type": "N"}
    try:
        r = await S.client.get(url, params=params,
                               headers=mg._build_headers(S.auth),
                               timeout=HTTP_TIMEOUT_S)
    except httpx.HTTPError as e:
        _audit("list_fail", err=str(e))
        return None
    if r.status_code in (401, 403):
        S.auth_dead = True
        asyncio.create_task(_telegram(
            "auth_dead",
            f"MyGate auth dead on list (HTTP {r.status_code}). "
            f"Run OTP refresh (novel auth profile required).",
            throttle_s=3600, level="alert"))
        _audit("auth_dead", stage="list", http=r.status_code, body=r.text[:200])
        return None
    if r.status_code >= 400:
        _audit("list_fail", http=r.status_code, body=r.text[:200])
        return None
    try:
        entries = mg._parse_pending_payload(r.json())
    except Exception as e:
        _audit("list_parse_fail", err=str(e), body=r.text[:300])
        return None
    _audit("list_ok", count=len(entries))
    return entries


async def _approve(entry: mg.PendingEntry) -> bool:
    """Approve a pending entry via the REAL validate-visitor mechanism.

    POST to the entry's own `replyto` URL with valstatus="A" — this is what the
    app actually does when you tap Approve (decompiled NotificationEngine.y,
    root-caused 2026-06-12). The old `/ecom/v1/allowonce` path returned
    200 es:1 "Failed to process allow once" and was a no-op. Confirmed live:
    replyto+valstatus=A → 200 es:0 "Success".

    Returns True only when MyGate confirms es==0 (or status_code==200). On 401/403
    sets auth_dead and alerts.
    """
    assert S.client and S.auth
    nid = entry.notification_id
    # The validate-visitor body wants the LOWERCASE `validationid` (distinct from
    # notification_id). Fall back through the parsed chain, then nid as last resort.
    vid = entry.validationid or entry.validation_id or nid
    url = entry.replyto or mg.VALIDATE_URL_FALLBACK
    body = mg._validate_visitor_body(
        S.auth, notification_id=nid, validationid=vid,
        flat_id=entry.flat_id, valstatus=mg.VALSTATUS_APPROVE)
    t0 = time.time()
    last_status: int | str = "?"
    last_body: str = ""
    attempt = 0
    for attempt in range(APPROVE_RETRY + 1):
        try:
            r = await S.client.post(url, json=body,
                                    headers=mg._build_headers(S.auth),
                                    timeout=HTTP_TIMEOUT_S)
        except httpx.HTTPError as e:
            last_status = f"exc:{e.__class__.__name__}"
            await asyncio.sleep(0.4)
            continue
        last_status = r.status_code
        last_body = (r.text or "")[:300]
        if r.status_code == 200:
            # CRITICAL: HTTP 200 does NOT mean the approval was applied. MyGate
            # returns 200 with an `es` status field in the body — es==0 means
            # success, anything else (e.g. 1/"2") means "received but NOT applied".
            # The 2026-06-11 05:12 event got 200 but stayed pending because we
            # trusted the status code alone. Require es==0.
            try:
                payload = r.json()
            except Exception:
                payload = {}
            es = payload.get("es")
            applied = (es in (0, "0")) or payload.get("status_code") == 200
            if applied:
                latency_ms = int((time.time() - t0) * 1000)
                kind = entry.kind
                provider = mg.entry_provider(entry.raw)
                _audit("approved", nid=nid, partner=entry.partner,
                       visitor=entry.visitor_name, attempt=attempt,
                       latency_ms=latency_ms, es=es, via="validate_visitor",
                       kind=kind, provider=provider,
                       title=(entry.title or "")[:80])
                S.recent.appendleft({"ts": time.time(), "evt": "approved", "nid": nid,
                                      "partner": entry.partner, "visitor": entry.visitor_name,
                                      "kind": kind, "provider": provider})
                if TG_PER_EVENT:
                    who = provider or entry.partner or entry.visitor_name or "visitor"
                    kind_label = {"ecom_preapprove": "pre-approve",
                                  "gate_visitor": "at gate"}.get(kind, kind)
                    # Fire-and-forget: the approve already succeeded; the receipt
                    # must NOT block the handler. The notifier is fast now, but
                    # awaiting it inline would still stall queued approvals on a
                    # slow network. Detach it.
                    asyncio.create_task(_telegram(
                        f"approved_{nid}",
                        f"{who} {kind_label} approved ({latency_ms} ms)",
                        throttle_s=1, level="success"))
                return True
            # 200 but es!=0 → server did NOT apply it. Retry if budget left,
            # else fall through to the failure dump with the real es/body.
            if attempt < APPROVE_RETRY:
                await asyncio.sleep(0.5)
                continue
            break
        if r.status_code in (401, 403):
            S.auth_dead = True
            asyncio.create_task(_telegram(
                "auth_dead",
                f"MyGate auth dead on approve (HTTP {r.status_code}). "
                f"Run OTP refresh.",
                throttle_s=3600, level="alert"))
            _audit("auth_dead", stage="approve", nid=nid, http=r.status_code)
            return False
        if 500 <= r.status_code < 600 and attempt < APPROVE_RETRY:
            await asyncio.sleep(0.5)
            continue
        break
    # On any non-auth failure, dump the FULL raw entry + server response so the
    # next real event reveals the exact field mapping if our contract is still off.
    _audit("approve_fail", nid=nid, vid=vid, partner=entry.partner,
           status=last_status, attempt=attempt, url=url,
           resp_body=last_body, sent_body_keys=sorted(body.keys()),
           raw_entry_keys=sorted(entry.raw.keys()) if entry.raw else [],
           raw_entry=entry.raw)
    return False


async def _approve_one(e: mg.PendingEntry, policy: "pol.Policy",
                       *, src: str) -> tuple[bool, str]:
    """Run the policy gate on a single entry and, if it passes, approve it.

    Shared by BOTH the push-direct fast path and the list path so they apply
    identical safety logic and dedup. Returns (approved, outcome) where outcome
    is one of: 'approved', 'dedup', 'inflight', 'notify_only', 'approve_fail'.
    Records dedup/in_flight against MyGate's notification_id so the two paths
    (and duplicate pushes) never double-approve the same event.
    """
    nid = e.notification_id
    if nid in S.approved:
        _audit("dedup_skip", nid=nid, src=src)
        return False, "dedup"
    if nid in S.in_flight:
        _audit("inflight_skip", nid=nid, src=src)
        return False, "inflight"
    ok, reason, ctx = policy.decide(e)
    if not ok:
        _audit("notify_only", nid=nid, reason=reason, src=src,
               provider=ctx.get("provider"), kind=ctx.get("kind"),
               title=(e.title or "")[:80])
        if TG_PER_EVENT:
            who = ctx.get("provider") or e.visitor_name or "visitor"
            asyncio.create_task(_telegram(
                f"notify_{nid}",
                f"{who} at gate — NOT auto-approved ({reason}). "
                f"Approve in MyGate if expected.",
                throttle_s=1, level="warn"))
        return False, "notify_only"
    _audit("policy_pass", nid=nid, src=src,
           provider=ctx.get("provider"), family=ctx.get("family"),
           kind=ctx.get("kind"))
    S.in_flight.add(nid)
    try:
        if await _approve(e):
            S.approved[nid] = time.time()
            return True, "approved"
    finally:
        S.in_flight.discard(nid)
    return False, "approve_fail"


async def _try_push_direct(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Fast path: approve straight from the FCM push payload, skipping the racy
    pending-list round-trip.

    Returns a result dict when this path HANDLED the trigger (approved, deduped,
    or deliberately notify-only), or None when the push isn't a directly-
    actionable approval REQUEST — in which case the caller falls back to the
    list path (triggers without a push payload, status-update pushes, schema drift).

    This is the core fix for the list-propagation race (2026-06-22): MyGate's
    /notif/v2/validation/active lags the push 15-30s, so listing first lets a
    human guard approve before us. The approval-request push already carries
    every field the approve call needs, so we act on it immediately.
    """
    push = payload.get("push")
    if not isinstance(push, dict):
        return None
    entry = mg.entry_from_push(push)
    if not mg.is_actionable_request(entry):
        # Not a directly-actionable request (e.g. a VISIT_VALIDATION_UPDATE
        # status push, or missing fields). Let the list path decide.
        _audit("push_not_actionable", src="serverless_fcm",
               nid=(entry.notification_id if entry else None),
               mt=str(push.get("MESSAGE_TYPE") or "")[:40],
               title=(payload.get("title") or "")[:80])
        return None

    assert entry is not None
    policy = pol.get_policy(AUTOAPPROVE_PATH)
    approved, outcome = await _approve_one(entry, policy, src="push_direct")
    if outcome == "approve_fail":
        # Detached: this runs while _process_trigger holds the per-flat lock;
        # awaiting a (potentially slow) alert here would stall every other
        # approval and the list fallback behind it.
        asyncio.create_task(_telegram(
            "approve_fail_push",
            f"push-direct approve FAILED "
            f"(title={payload.get('title','')[:60]!r}); list path will retry.",
            throttle_s=300, level="warn"))
        # Fall through to list path as a safety net on hard approve failure.
        return None
    _audit("push_direct_done", nid=entry.notification_id, outcome=outcome,
           approved=approved)
    return {"ok": True, "via": "push_direct", "outcome": outcome,
            "approved": 1 if approved else 0}


# --------------------------------------------------------------------------- #
# The one and only core path                                                  #
# --------------------------------------------------------------------------- #
async def _process_trigger(payload: dict[str, Any]) -> dict[str, Any]:
    if S.auth_dead:
        _audit("skip_auth_dead", trigger=payload.get("key"))
        return {"ok": False, "skipped": "auth_dead"}

    if not ARMED:
        _audit("skip_disarmed", trigger=payload.get("key"))
        return {"ok": True, "skipped": "disarmed"}

    async with S.lock:
        S.gc()

        # FAST PATH: approve straight from the push payload when present and
        # actionable — bypasses the list-propagation race (root cause of the
        # 2026-06-22 missed Zepto entry). Returns None to fall back to the list.
        direct = await _try_push_direct(payload)
        if direct is not None:
            return direct

        entries = await _list_pending()

        # Push-list race: FCM push can arrive ~200 ms before server commits the row.
        # If first list returns empty, retry once after a short sleep. Still
        # one notification = one cycle (not polling).
        if entries is not None and not entries:
            await asyncio.sleep(RETRY_EMPTY_S)
            entries = await _list_pending()

        if entries is None:
            S.consec_list_fail += 1
            if S.consec_list_fail >= 3:
                asyncio.create_task(_telegram(
                    "list_fail_streak",
                    f"MyGate list endpoint failing "
                    f"({S.consec_list_fail} consecutive).",
                    throttle_s=300, level="warn"))
            return {"ok": False, "stage": "list"}
        S.consec_list_fail = 0

        if not entries:
            _audit("noop", trigger=payload.get("key"),
                   title=(payload.get("title") or "")[:80])
            return {"ok": True, "pending": 0}

        # Filter to fresh-not-yet-approved entries that PASS the provider policy.
        # The policy is the safety gate: only allowlisted delivery partners
        # (data/autoapprove.json) are auto-approved. Unknown visitors and
        # un-listed providers (e.g. Amazon) fall through to notify-only — we
        # NEVER auto-approve an arbitrary entry just because a push arrived.
        # Shares _approve_one with the push-direct fast path (identical dedup,
        # policy, and approve semantics).
        policy = pol.get_policy(AUTOAPPROVE_PATH)
        considered = 0
        ok_n = 0
        for e in entries:
            approved, outcome = await _approve_one(e, policy, src="list")
            if outcome in ("dedup", "inflight", "notify_only"):
                continue
            considered += 1
            if approved:
                ok_n += 1

        if considered == 0:
            _audit("noop_all_dedup", pending=len(entries))
            return {"ok": True, "pending": len(entries), "fresh": 0}

        if ok_n != considered:
            asyncio.create_task(_telegram(
                "approve_fail_mixed",
                f"{considered-ok_n}/{considered} approvals failed "
                f"(title={payload.get('title','')[:60]!r})",
                throttle_s=300, level="warn"))
        return {"ok": ok_n == considered, "pending": len(entries),
                "fresh": considered, "approved": ok_n}


# --------------------------------------------------------------------------- #
# FastAPI                                                                     #
# --------------------------------------------------------------------------- #
def _load_auth_or_die() -> None:
    try:
        S.auth = mg.load_auth(AUTH_PATH)
        S.auth_dead = False
        log.info("auth loaded")
    except mg.AuthError as e:
        S.auth = None
        S.auth_dead = True
        log.error("auth load failed at boot: %s", e)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    S.client = httpx.AsyncClient(http2=False, trust_env=False)
    _load_auth_or_die()
    _audit("boot", armed=ARMED, per_event=TG_PER_EVENT, auth_dead=S.auth_dead)
    # No boot notification: restarts are routine (watchdog, deploys) and the
    # pager should only carry things worth acting on. Health is visible via
    # /healthz and the watchdog's own alerting.
    yield
    with contextlib.suppress(Exception):
        await S.client.aclose()


app = FastAPI(lifespan=_lifespan)


def _check_bearer(authorization: str | None) -> None:
    """Require `Authorization: Bearer $BRIDGE_TOKEN` when BRIDGE_TOKEN set."""
    if not BRIDGE_TOKEN:
        return
    if authorization != f"Bearer {BRIDGE_TOKEN}":
        raise HTTPException(status_code=401, detail="unauthorized")


@app.post("/trigger")
async def trigger(req: Request, authorization: str | None = Header(None)) -> JSONResponse:
    _check_bearer(authorization)
    try:
        payload = await req.json()
    except Exception:
        payload = {}

    pkg = (payload.get("package") or "").strip()
    if pkg and pkg != SOURCE_PKG:
        _audit("foreign_pkg", pkg=pkg)
        return JSONResponse({"ok": True, "skipped": "wrong_pkg"}, status_code=200)

    now = time.time()
    if (now - S.last_trigger_at) * 1000 < DEBOUNCE_MS:
        _audit("debounce", title=(payload.get("title") or "")[:80])
        return JSONResponse({"ok": True, "skipped": "debounce"}, status_code=202)
    S.last_trigger_at = now

    # Fire async — don't make the listener wait for the approve POST.
    asyncio.create_task(_process_trigger(payload))
    return JSONResponse({"ok": True, "queued": True}, status_code=202)


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {
        "ok": (not S.auth_dead) and S.auth is not None,
        "armed": ARMED,
        "auth_dead": S.auth_dead,
        "approved_recent": len(S.approved),
    }


@app.post("/reload")
async def reload_auth(authorization: str | None = Header(None)) -> dict[str, Any]:
    _check_bearer(authorization)
    """Reload .mygate_auth.json after OTP refresh. Clears auth_dead on success."""
    _load_auth_or_die()
    if not S.auth_dead:
        await _telegram("reload_ok", "MyGate bridge auth reloaded.",
                        throttle_s=10, level="success")
    _audit("reload", ok=not S.auth_dead, auth_dead=S.auth_dead)
    return {"ok": not S.auth_dead, "auth_dead": S.auth_dead}


@app.get("/", response_class=HTMLResponse)
async def root() -> str:
    rows = "".join(
        f"<li><code>{r.get('evt')}</code> "
        f"<small>nid={r.get('nid','')[:8]}…</small></li>"
        for r in list(S.recent)[:20]
    ) or "<li>(no events yet)</li>"
    return f"""<html><body style="font-family:sans-serif;max-width:640px;margin:40px auto">
<h1>MyGate bridge</h1>
<p>armed={ARMED} · auth_dead={S.auth_dead}</p>
<h3>Recent</h3><ul>{rows}</ul>
<p><a href="/healthz">/healthz</a></p>
</body></html>"""


@app.get("/audit/tail", response_class=PlainTextResponse)
async def audit_tail(lines: int = 50, authorization: str | None = Header(None)) -> str:
    if not BRIDGE_TOKEN:
        raise HTTPException(status_code=403, detail="set BRIDGE_TOKEN to enable the audit tail")
    _check_bearer(authorization)
    """Quick audit tail for the watchdog / cron digest."""
    lines = max(1, min(lines, 500))
    try:
        data = AUDIT_PATH.read_text(encoding="utf-8").splitlines()[-lines:]
        return "\n".join(data)
    except FileNotFoundError:
        return ""
