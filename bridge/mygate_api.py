"""
MyGate REST helpers — the shared surface the bridge and the helper scripts
use instead of re-implementing HTTP calls inline.

Single source of truth for:
  - reading the persisted auth profile (`.mygate_auth.json`)
  - building the canonical header set MyGate's Android app sends
  - GET  /notif/v2/validation/active   — list "what's pending right now"
  - POST /ecom/v1/approvalrequest/allowonce  — approve a pending entry
  - POST /ecom/v1/approvalrequest/userreject — deny a pending entry
  - POST <entry.replyto> with valstatus=A/D — the validate-visitor approve

The `/notif/v2/validation/active` GET is the call MyGate makes from the Home
screen to render the pending approvals list. It returns `data:null` when
nothing is pending and a populated list when there is.

USAGE — always import from here; never re-roll the HTTP call:

    from bridge.mygate_api import list_pending, approve, AuthError

    items = list_pending()              # [] when nothing pending
    for it in items:
        print(it["notification_id"], it["partner"], it["visitor_name"])

    result = approve(notification_id="abc...", response_label="Allow once")
    if result["ok"]:
        print("approved")

The `notification_id` returned by `list_pending` is the same opaque token that
`approve()` consumes — round-trips by design.

Auth profile rotation: when MyGate invalidates `access_key`, every call here
returns `AuthError` and you re-obtain a fresh auth profile (see README).
"""
from __future__ import annotations

import json
import logging
import os
import sys
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("mygate-api")

REPO_ROOT = Path(__file__).resolve().parent.parent
AUTH_PATH = Path(os.environ.get("MYGATE_AUTH_PATH", str(REPO_ROOT / ".mygate_auth.json")))

# Endpoints — keep this list flat; if it grows past ~6, split into a separate
# `endpoints.py` and namespace by category.
PATH_PENDING        = "/notif/v2/validation/active"
PATH_APPROVE        = "/ecom/v1/approvalrequest/allowonce"
PATH_DENY           = "/ecom/v1/approvalrequest/userreject"
PATH_ACK            = "/acknowledge/v1/notification"          # FCM ack — also rate-limit
PATH_INVOICE_LIST   = "/notif/v1/list"                        # historical, not "pending"

# The REAL approve/deny mechanism (root-caused 2026-06-12 from decompiled
# com.mygate.user v7.25.3 — NotificationEngine.y / validateVisitorFromNotification).
# The app POSTs to the entry's OWN `replyto` URL (a full absolute URL carried in
# every pending entry), NOT to a fixed path. This fallback is only used if a real
# entry somehow lacks `replyto` (schema drift); the canonical source is the entry.
VALIDATE_URL_FALLBACK = "https://ack.mygate.in/acknowledge/v1/notification/validation"
VALSTATUS_APPROVE   = "A"   # NotificationForegroundService:220  "A".equals → entry_approved
VALSTATUS_DENY      = "D"   # NotificationForegroundService:222  "D".equals → entry_denied

DEFAULT_TIMEOUT = 10.0


class AuthError(RuntimeError):
    """Raised when the persisted auth profile is missing/invalid or the API
    rejects our credentials (401/403). Re-sniff to recover."""


class MyGateApiError(RuntimeError):
    """Raised when MyGate returns a structured error (es != 0) or a non-2xx."""


@dataclass(frozen=True)
class PendingEntry:
    """One pending approval as exposed by /notif/v2/validation/active.

    NOTE: field names below are MyGate's. We DO NOT rename them on the way in
    — the rest of the bridge passes them straight to /allowonce, and stability
    of the schema is the only way we know whether MyGate broke compat.
    """
    notification_id: str
    partner: str | None        # e.g. "Amazon", "Zepto", "Urban Company", "Visitor"
    visitor_name: str | None   # e.g. "Test Visitor"
    title: str | None          # raw notification title
    body: str | None           # raw notification body
    posted_at_ms: int | None
    response_label: str | None # the "Allow once" / "Approve" label MyGate displays
    validation_id: str | None  # the id the /allowonce body actually wants (callsite
                               # contract: body = {flatid, userid, validation_id}).
                               # Often == notification_id, but MyGate exposes it under
                               # validation_id/validationid/validation_log_id — we try
                               # those first and fall back to notification_id.
    replyto: str | None        # the entry's OWN absolute approve URL — the REAL approve
                               # POSTs here with valstatus=A (decompiled NotificationEngine.y,
                               # 2026-06-12). e.g. https://ack.mygate.in/acknowledge/v1/notification/validation
    validationid: str | None   # MyGate's lowercase `validationid` — the value the
                               # validate-visitor body wants (DISTINCT from notification_id).
    flat_id: str | None        # the entry's own flat_id (preferred over auth's active_flatid)
    raw: dict[str, Any]        # the entire MyGate item — never reformatted

    @property
    def kind(self) -> str:
        """Classify the entry: 'ecom_preapprove' | 'gate_visitor' | 'unknown'.

        Two observed MyGate approval flows (raw entries captured 2026-06-12):
          - ecom_preapprove: dispatched-order push, "Your order from <X> is on
            the way". category=mygate_validate_visitor_ecom, ecom_type=DELIVERY,
            ecom_request=1, ecom_options=[APPROVE_ON_ARRIVAL, WRONG_MATCH].
          - gate_visitor: someone physically at the gate, "Delivery Executive is
            waiting at the Main Gate". category=mygate_validate_visitor (plain).
        Both approve via the SAME replyto+valstatus=A mechanism — this label is
        purely for observability/policy, not for choosing the approve call.
        """
        return classify_entry(self.raw)


def classify_entry(raw: dict[str, Any] | None) -> str:
    """Return the approval-flow kind for a raw MyGate entry. See PendingEntry.kind."""
    if not raw:
        return "unknown"
    category = str(raw.get("category") or "")
    ecom_request = str(raw.get("ecom_request") or "")
    ecom_type = str(raw.get("ecom_type") or "")
    has_ecom_block = bool(raw.get("ecom"))
    if (category == "mygate_validate_visitor_ecom"
            or ecom_request == "1"
            or ecom_type == "DELIVERY"
            or has_ecom_block):
        return "ecom_preapprove"
    if category == "mygate_validate_visitor":
        return "gate_visitor"
    return "unknown"


def entry_provider(raw: dict[str, Any] | None) -> str | None:
    """Best-effort delivery-provider name from a raw entry (e.g. 'Zepto').

    The pre-approve push carries it in the embedded `guest` JSON (`vaddress`)
    and in the body text; the company_logo URL is the most reliable signal.
    """
    if not raw:
        return None
    # company_logo like .../delivery-provider-logos/zepto.png
    logo = str(raw.get("company_logo") or "")
    if "delivery-provider-logos/" in logo:
        name = logo.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if name:
            return name.title()
    # guest.vaddress is the provider for ecom ("Zepto", "Swiggy Instamart", ...)
    guest = raw.get("guest")
    if isinstance(guest, str):
        try:
            guest = json.loads(guest)
        except Exception:
            guest = None
    if isinstance(guest, dict):
        va = guest.get("vaddress")
        if va:
            return str(va)
    return None


# --------------------------------------------------------------------------- #
# Auth                                                                        #
# --------------------------------------------------------------------------- #

def load_auth(path: Path | None = None) -> dict[str, str]:
    """Read the persisted MyGate auth profile from disk.

    Raises AuthError on missing-file, bad JSON, or missing required keys.
    Returns the full dict (caller must not log `access_key` / `gcmid`).
    """
    p = path or AUTH_PATH
    try:
        raw = p.read_text()
    except FileNotFoundError as e:
        raise AuthError(f"auth profile not found at {p}") from e
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise AuthError(f"auth profile is not valid JSON: {e}") from e
    required = {"host", "user_id", "deviceid", "access_key", "active_flatid"}
    missing = required - data.keys()
    if missing:
        raise AuthError(f"auth profile missing required keys: {sorted(missing)}")
    return data


def _build_headers(auth: dict[str, str]) -> dict[str, str]:
    """Headers that MyGate's Android app sends on every call we replay."""
    return {
        "access-key":            auth["access_key"],
        "user-id":               str(auth["user_id"]),
        "deviceid":              auth["deviceid"],
        "app-client":            auth.get("app_client", "N"),
        "app-version":           auth.get("app_version", "7.25.3"),
        "app-client-os-version": "33",
        "accept":                "application/json",
        "content-type":          "application/json; charset=UTF-8",
        "user-agent":            auth.get("user_agent", "okhttp/4.12.0"),
        "accept-encoding":       "gzip",
    }


# --------------------------------------------------------------------------- #
# Pending-list                                                                #
# --------------------------------------------------------------------------- #

def _entry_from_item(item: dict[str, Any]) -> PendingEntry | None:
    """Build ONE PendingEntry from a raw MyGate item.

    The same field vocabulary appears in two places that we treat identically:
      - an element of the `/notif/v2/validation/active` pending list, and
      - the `data` payload of an FCM approval push (MESSAGE_TYPE=VISITOR_VALIDATION).

    Both carry notification_id / validationid / replyto / flat_id under the same
    (tolerated) key variants, so one extractor serves both. Returns None when the
    item lacks a notification_id (we can't approve without it).
    """
    if not isinstance(item, dict):
        return None
    nid = (
        item.get("notification_id")
        or item.get("notificationId")
        or item.get("_id")
        or item.get("id")
    )
    if not nid:
        # Without a notification_id we cannot approve — record-only for the
        # caller to inspect. Skipping is safer than emitting half a contract.
        log.warning("entry without notification_id: keys=%s", sorted(item.keys()))
        return None
    return PendingEntry(
        notification_id=str(nid),
        partner=item.get("delivery_provider_name")
                or item.get("partner")
                or item.get("partner_name")
                or item.get("partner_type"),
        visitor_name=item.get("visitor_name")
                or item.get("name")
                or item.get("delivery_executive_name"),
        title=item.get("title") or item.get("notification_title"),
        body=item.get("body")
                or item.get("description")
                or item.get("message")
                or item.get("subtitle"),
        posted_at_ms=(
            int(item["created_at"]) if isinstance(item.get("created_at"), (int, str)) and str(item["created_at"]).isdigit()
            else int(item["timestamp"]) if isinstance(item.get("timestamp"), (int, str)) and str(item["timestamp"]).isdigit()
            else int(item["crtTime"]) if isinstance(item.get("crtTime"), (int, str)) and str(item["crtTime"]).isdigit()
            else None
        ),
        response_label=item.get("response_label") or item.get("default_response"),
        validation_id=(
            item.get("validation_id")
            or item.get("validationid")
            or item.get("validation_log_id")
            or item.get("validationLogId")
            or item.get("val_id")
            or str(nid)
        ),
        replyto=(
            item.get("replyto")
            or item.get("replyTo")
            or item.get("reply_to")
        ),
        validationid=(
            item.get("validationid")
            or item.get("validationId")
            or item.get("validation_id")
        ),
        flat_id=(
            item.get("flat_id")
            or item.get("flatid")
            or item.get("flatId")
        ),
        raw=item,
    )


def entry_from_push(payload: dict[str, Any]) -> PendingEntry | None:
    """Build a PendingEntry directly from an FCM push `data` payload.

    The approval-REQUEST push (MESSAGE_TYPE=VISITOR_VALIDATION / VALIDATEVISITOR)
    carries every field the approve call needs — notification_id, validationid,
    replyto, flatid — so we can approve straight from the push WITHOUT the racy
    list round-trip (the list endpoint lags the push 15-30s, letting a human beat
    us; root-caused 2026-06-22). Returns None if the payload has no notification_id.
    """
    return _entry_from_item(payload)


def is_actionable_request(entry: PendingEntry | None) -> bool:
    """True iff this entry is a real pending approval REQUEST we can approve
    straight from the push.

    Requires the three fields the validate-visitor body needs (replyto +
    validationid + flat_id) AND rejects post-decision STATUS updates
    (MESSAGE_TYPE=VISIT_VALIDATION_UPDATE, status='A'/'D') which carry no flatid
    and must never be re-approved. This is the guard that keeps the push-direct
    fast path from acting on "Entry approved by Security" notifications.
    """
    if entry is None:
        return False
    if not (entry.replyto and entry.validationid and entry.flat_id):
        return False
    raw = entry.raw or {}
    mt = str(raw.get("MESSAGE_TYPE") or "").upper().replace("-", "_")
    gt = str(raw.get("GROUPING_TYPE") or "").upper().replace("-", "_")
    if "UPDATE" in mt or "UPDATE" in gt:
        return False
    if str(raw.get("status") or "").upper() in ("A", "D"):
        return False
    return True


def _parse_pending_payload(payload: Any) -> list[PendingEntry]:
    """Normalize whatever shape `/notif/v2/validation/active` returns into a list.

    Observed shapes:
      - `{"data": null, "es": "2", "message": "No data found"}`   → []
      - `{"data": {...}, "es": "0", ...}`                          → 1 entry
      - `{"data": [{...},{...}], "es": "0", ...}`                  → many

    We tolerate `data` being dict-with-list-inside (`data.notifications`,
    `data.list`, `data.items`) because MyGate has been seen using either.
    """
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if data is None:
        return []
    # Some MyGate endpoints wrap the list one level deeper.
    if isinstance(data, dict):
        for k in ("notifications", "list", "items", "active"):
            if isinstance(data.get(k), list):
                data = data[k]
                break
        else:
            # Single item wrapped as a dict — promote to a 1-element list.
            data = [data]
    if not isinstance(data, list):
        return []

    out: list[PendingEntry] = []
    for item in data:
        entry = _entry_from_item(item)
        if entry is not None:
            out.append(entry)
    return out


def list_pending(
    *,
    type_: str = "N",
    timeout: float = DEFAULT_TIMEOUT,
    auth: dict[str, str] | None = None,
) -> list[PendingEntry]:
    """
    GET /notif/v2/validation/active — what's currently pending your approval.

    Returns [] when nothing's pending (MyGate returns `data:null` in that case,
    which we normalize to an empty list). Raises AuthError on 401/403.

    This is the call MyGate makes from the Home screen each time you open it
    to render the "pending approvals" carousel.
    """
    auth = auth or load_auth()
    url = auth["host"].rstrip("/") + PATH_PENDING + "?" + urllib.parse.urlencode({
        "userid": auth["user_id"],
        "flatid": auth["active_flatid"],
        "type": type_,
    })
    try:
        r = httpx.get(url, headers=_build_headers(auth), timeout=timeout)
    except httpx.HTTPError as e:
        raise MyGateApiError(f"transport: {e}") from e

    if r.status_code in (401, 403):
        raise AuthError(f"MyGate rejected our auth: HTTP {r.status_code} body={r.text[:200]}")
    if r.status_code >= 400:
        raise MyGateApiError(f"HTTP {r.status_code}: {r.text[:300]}")

    try:
        payload = r.json()
    except json.JSONDecodeError as e:
        raise MyGateApiError(f"non-JSON response: {e} body={r.text[:200]}") from e

    return _parse_pending_payload(payload)


# --------------------------------------------------------------------------- #
# Approve / deny                                                              #
# --------------------------------------------------------------------------- #

def _approve_or_deny_body(auth: dict[str, str], notification_id: str,
                           verb: str, response_label: str | None,
                           validation_id: str | None = None,
                           reason: str | None = None) -> dict[str, Any]:
    """Build the /allowonce (approve) or /userreject (deny) request body.

    The body shape is the app's own callsite contract, extracted from the
    decompiled APK (confidence=callsite):

        approve  POST /ecom/{beta}/approvalrequest/allowonce
                 body = {flatid, userid, validation_id}
        deny     POST /ecom/{beta}/approvalrequest/userreject
                 body = {flatid, userid, validation_id, request_id, reason}

    IMPORTANT: the id field is `validation_id`, NOT `notification_id`, and
    `flatid` is REQUIRED. Sending the old {notification_id, deviceid, gcmid,
    action, response, appversion} shape returns HTTP 400 (confirmed live on
    2026-06-10 with a real "Delivery Executive at Main Gate" event). We keep
    `validation_id` defaulting to notification_id because for the validation/
    active feed the two are usually the same opaque token.
    """
    vid = validation_id or notification_id
    body: dict[str, Any] = {
        "flatid":        str(auth["active_flatid"]),
        "userid":        str(auth["user_id"]),
        "validation_id": str(vid),
    }
    if verb == "deny":
        body["request_id"] = str(notification_id)
        body["reason"] = reason or "Not expected"
    return body


def _fire(path: str, notification_id: str, verb: str, *,
          response_label: str | None = None,
          timeout: float = DEFAULT_TIMEOUT,
          auth: dict[str, str] | None = None) -> dict[str, Any]:
    auth = auth or load_auth()
    url = auth["host"].rstrip("/") + path
    body = _approve_or_deny_body(auth, notification_id, verb, response_label)
    log.info("rest.%s notification_id=%s url=%s", verb, notification_id, url)
    try:
        r = httpx.post(url, headers=_build_headers(auth), json=body, timeout=timeout)
    except httpx.HTTPError as e:
        return {"ok": False, "via": "rest", "error": f"transport: {e}",
                "status": 0, "path": path}

    out = {"ok": False, "via": "rest", "status": r.status_code, "path": path,
           "notification_id": notification_id, "verb": verb}
    if r.status_code in (401, 403):
        out["error"] = "auth_rejected"
        raise AuthError(f"MyGate rejected our auth on {path}: HTTP {r.status_code} body={r.text[:200]}")
    if r.status_code >= 400:
        out["error"] = f"http_{r.status_code}"
        out["body"]  = r.text[:300]
        return out
    try:
        payload = r.json()
    except json.JSONDecodeError:
        out["body"] = r.text[:300]
        return out
    out["response"] = payload
    es = payload.get("es")
    # MyGate's success convention: es == 0 or "0".
    if es in (0, "0") or payload.get("status_code") == 200:
        out["ok"] = True
    else:
        out["error"] = f"es_{es}"
    return out


def approve(notification_id: str, *, response_label: str | None = None,
            timeout: float = DEFAULT_TIMEOUT,
            auth: dict[str, str] | None = None) -> dict[str, Any]:
    """POST /ecom/v1/approvalrequest/allowonce. Returns the actuator-shape dict."""
    return _fire(PATH_APPROVE, notification_id, "approve",
                 response_label=response_label, timeout=timeout, auth=auth)


def deny(notification_id: str, *, response_label: str | None = None,
         timeout: float = DEFAULT_TIMEOUT,
         auth: dict[str, str] | None = None) -> dict[str, Any]:
    """POST /ecom/v1/approvalrequest/userreject. Returns the actuator-shape dict."""
    return _fire(PATH_DENY, notification_id, "deny",
                 response_label=response_label, timeout=timeout, auth=auth)


# --------------------------------------------------------------------------- #
# The REAL approve/deny — validate-visitor (root-caused 2026-06-12)           #
# --------------------------------------------------------------------------- #
def _validate_visitor_body(auth: dict[str, str], *, notification_id: str,
                            validationid: str, flat_id: str | None,
                            valstatus: str,
                            action_screen: str = "FULL_SCREEN_NOTIFICATION",
                            network_type: str = "wifi") -> dict[str, Any]:
    """Build the validate-visitor body the app sends when you tap Approve/Deny.

    Mirrors decompiled `NotificationEngine.y()` (com.mygate.user v7.25.3) exactly:

        POST <entry.replyto>
        {
          action_screen, device_number, network_type,
          notification_id, userid, flatid,
          validationid (trimmed), valstatus
        }

    KEY DETAILS (each cost us a failed event to learn):
      - the id key is `validationid` (lowercase), NOT `validation_id`, and it is a
        DIFFERENT value from `notification_id` — both are required.
      - `device_number` is the deviceid (the app sends AppConfig.c() == deviceid).
      - `valstatus`: "A"=approve, "D"=deny (NotificationForegroundService:220/222).
    """
    return {
        "action_screen": action_screen,
        "device_number": str(auth["deviceid"]),
        "network_type": network_type,
        "notification_id": str(notification_id),
        "userid": str(auth["user_id"]),
        "flatid": str(flat_id or auth["active_flatid"]),
        "validationid": str(validationid).strip(),
        "valstatus": valstatus,
    }


def validate_visitor(*, replyto: str, notification_id: str, validationid: str,
                      valstatus: str, flat_id: str | None = None,
                      timeout: float = DEFAULT_TIMEOUT,
                      auth: dict[str, str] | None = None) -> dict[str, Any]:
    """THE real approve/deny. POST to the entry's own `replyto` URL with valstatus.

    This is what tapping Approve/Deny in the app actually does — confirmed live
    2026-06-12 (es:0 "Success" vs the `/allowonce` path's es:1 "Failed to process
    allow once"). Works for BOTH notification types (ecom pre-approve AND plain
    at-gate visitor) — they share the same replyto + valstatus mechanism.

    Returns the actuator-shape dict {ok, status, response, ...}. `ok` is True only
    when MyGate's body confirms es==0 (or status_code==200) — an HTTP 200 with a
    non-zero es is NOT success (the lesson from the false-positive 05:12 event).
    """
    auth = auth or load_auth()
    url = replyto or VALIDATE_URL_FALLBACK
    body = _validate_visitor_body(
        auth, notification_id=notification_id, validationid=validationid,
        flat_id=flat_id, valstatus=valstatus)
    verb = "approve" if valstatus == VALSTATUS_APPROVE else "deny"
    log.info("rest.validate_visitor %s nid=%s url=%s", verb, notification_id, url)
    try:
        r = httpx.post(url, headers=_build_headers(auth), json=body, timeout=timeout)
    except httpx.HTTPError as e:
        return {"ok": False, "via": "validate_visitor", "error": f"transport: {e}",
                "status": 0, "url": url}

    out = {"ok": False, "via": "validate_visitor", "status": r.status_code,
           "url": url, "notification_id": notification_id, "valstatus": valstatus}
    if r.status_code in (401, 403):
        out["error"] = "auth_rejected"
        raise AuthError(f"MyGate rejected our auth on {url}: HTTP {r.status_code} body={r.text[:200]}")
    if r.status_code >= 400:
        out["error"] = f"http_{r.status_code}"
        out["body"] = r.text[:300]
        return out
    try:
        payload = r.json()
    except json.JSONDecodeError:
        out["body"] = r.text[:300]
        return out
    out["response"] = payload
    es = payload.get("es")
    # MyGate's success convention: es == 0 or "0" (or explicit status_code 200).
    if es in (0, "0") or payload.get("status_code") == 200:
        out["ok"] = True
    else:
        out["error"] = f"es_{es}"
    return out


# --------------------------------------------------------------------------- #
# tiny test smoke                                                             #
# --------------------------------------------------------------------------- #
if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        items = list_pending()
    except (AuthError, MyGateApiError) as e:
        print(f"list_pending FAILED: {e}", file=sys.stderr)
        sys.exit(2)
    print(f"pending entries: {len(items)}")
    for it in items:
        print(f"  - {it.notification_id} | {it.partner or '?'} | {it.visitor_name or '?'} | {it.title or ''}")
