"""End-to-end tests for the v5 bridge core: /trigger -> list -> approve.

We swap out httpx.AsyncClient with a tiny faker that records every call and
returns whatever the test sets up. This way the entire request path runs -
the FastAPI route, the lock, the dedup TTL, the retries, the audit log -
without ever opening a real socket.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient


# --------------------------------------------------------------------------- #
# Test doubles                                                                #
# --------------------------------------------------------------------------- #
@dataclass
class FakeResponse:
    status_code: int = 200
    payload: Any = None
    text_body: str = ""

    def json(self) -> Any:
        if self.payload is None:
            raise ValueError("no payload")
        return self.payload

    @property
    def text(self) -> str:
        if self.payload is not None:
            return json.dumps(self.payload)
        return self.text_body


class FakeAsyncClient:
    """Minimal async-httpx stand-in. Records calls, returns programmed responses."""

    def __init__(self, **_: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self._list_responses: list[FakeResponse] = []
        self._approve_responses: list[FakeResponse] = []

    def queue_list(self, *responses: FakeResponse) -> None:
        self._list_responses.extend(responses)

    def queue_approve(self, *responses: FakeResponse) -> None:
        self._approve_responses.extend(responses)

    async def get(self, url: str, *, params=None, headers=None, timeout=None):
        self.calls.append({"method": "GET", "url": url, "params": params})
        if not self._list_responses:
            return FakeResponse(200, {"data": None, "es": "2", "message": "No data found"})
        return self._list_responses.pop(0)

    async def post(self, url: str, *, json=None, headers=None, timeout=None):
        self.calls.append({"method": "POST", "url": url, "json": json})
        # Telegram calls always succeed silently in tests.
        if "telegram.org" in url:
            return FakeResponse(200, {"ok": True})
        if not self._approve_responses:
            return FakeResponse(200, {"es": 0, "message": "Success"})
        return self._approve_responses.pop(0)

    async def aclose(self) -> None:
        pass


# --------------------------------------------------------------------------- #
# Fixtures                                                                    #
# --------------------------------------------------------------------------- #
@pytest.fixture
def client(fake_auth, monkeypatch):
    """Build a TestClient with FakeAsyncClient swapped in."""
    # Re-import the module under test so it picks up our env.
    import importlib
    from bridge import app as app_module
    importlib.reload(app_module)

    fake = FakeAsyncClient()
    monkeypatch.setattr(app_module.httpx, "AsyncClient", lambda **kw: fake)

    # Neutralize Telegram: `_telegram` spawns a real `hermes-notify` subprocess
    # (direct Bot API call, but it WOULD really send, 30s timeout) which would otherwise
    # fire on `boot`/`auth_dead`/`reload` and make the suite hang. Tests assert
    # on audit/state, not on the buzz, so a no-op is correct.
    async def _noop_telegram(*a, **k):
        return None
    monkeypatch.setattr(app_module, "_telegram", _noop_telegram)

    with TestClient(app_module.app) as c:
        c.app_module = app_module      # type: ignore[attr-defined]
        c.fake = fake                  # type: ignore[attr-defined]
        yield c


def _entry(nid: str = "abc123", partner: str = "Zepto",
           validationid: str = None, replyto: str = None) -> dict[str, Any]:
    """Build a fake pending-list entry.

    Includes `replyto` + `validationid` (lowercase) because the REAL approve
    (root-caused 2026-06-12) POSTs to the entry's own `replyto` URL with a
    `validationid` field - distinct from `notification_id`.

    Also includes `company_logo` with the provider slug - the policy layer
    (bridge/policy.py, wired into the trigger flow) derives the provider from
    `company_logo`/`guest.vaddress`, NOT `delivery_provider_name`, so a realistic
    entry must carry it or the policy diverts to notify-only.
    """
    d = {
        "notification_id": nid,
        "delivery_provider_name": partner,
        "company_logo": f"https://img.static.mygate.com/mgmedia/delivery-provider-logos/{partner.lower().replace(' ', '')}.png",
        "ecom_request": "1",
        "category": "mygate_validate_visitor_ecom",
        "validationid": validationid if validationid is not None else nid,
        "replyto": replyto if replyto is not None
                   else "https://ack.mygate.in/acknowledge/v1/notification/validation",
    }
    return {"data": d}


# The real approve URL substring (validate-visitor mechanism). Used by tests to
# locate the approve POST among the recorded calls.
_APPROVE_URL = "acknowledge/v1/notification/validation"


async def _wait_for(predicate, timeout: float = 2.0, step: float = 0.02) -> bool:
    """Poll until predicate() is true or timeout."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(step)
    return predicate()


# --------------------------------------------------------------------------- #
# Tests                                                                       #
# --------------------------------------------------------------------------- #
def test_healthz_armed(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["armed"] is True
    assert body["auth_dead"] is False


def test_trigger_with_one_pending_approves(client):
    client.fake.queue_list(FakeResponse(200, _entry("nid-1", "Zepto")))
    client.fake.queue_approve(FakeResponse(200, {"es": 0, "message": "Success"}))

    r = client.post("/trigger", json={"package": "com.mygate.user",
                                       "title": "Pre-approve", "text": "Zepto"})
    assert r.status_code == 202
    assert r.json()["queued"] is True

    # Wait for the async _process_trigger to finish.
    import time
    time.sleep(0.3)

    calls = client.fake.calls
    methods = [(c["method"], c["url"]) for c in calls]
    assert any("validation/active" in u for _, u in methods)
    assert any(_APPROVE_URL in u for _, u in methods)
    approve_call = [c for c in calls if c["method"] == "POST" and _APPROVE_URL in c["url"]][0]
    # REAL validate-visitor contract (root-caused 2026-06-12): POST to the entry's
    # replyto with {action_screen, device_number, network_type, notification_id,
    # userid, flatid, validationid, valstatus}. valstatus="A" = approve.
    assert approve_call["json"]["valstatus"] == "A"
    assert approve_call["json"]["validationid"] == "nid-1"   # lowercase key, from entry
    assert approve_call["json"]["notification_id"] == "nid-1"
    assert "userid" in approve_call["json"]
    assert "flatid" in approve_call["json"]
    # The /allowonce shape ({validation_id} alone, no valstatus) was a no-op.
    assert "validation_id" not in approve_call["json"]
    assert "action" not in approve_call["json"]


def test_http200_but_es_nonzero_is_NOT_approved(client):
    """REGRESSION (2026-06-11): MyGate returns HTTP 200 even when the approval
    is NOT applied - real success requires es=="0" in the body. A 200 with
    es=="2" must be treated as a FAILURE: not logged as approved, and must NOT
    poison the dedup set (else a retry gets skipped as 'already approved').
    """
    import bridge.app as app_module
    # Clear any prior dedup/recent state.
    app_module.S.approved.clear()
    app_module.S.recent.clear()

    client.fake.queue_list(FakeResponse(200, _entry("nid-pending", "Zepto")))
    # 200 OK but es="2" → server did NOT apply it (the exact 05:12 bug).
    # Queue enough responses to cover the internal retry budget.
    client.fake.queue_approve(FakeResponse(200, {"es": "2", "message": "Not applied"}))
    client.fake.queue_approve(FakeResponse(200, {"es": "2", "message": "Not applied"}))

    r = client.post("/trigger", json={"package": "com.mygate.user",
                                       "title": "Pre-approve", "text": "Zepto"})
    assert r.status_code == 202
    import time; time.sleep(0.4)

    # It must have ATTEMPTED the approve...
    assert any(_APPROVE_URL in c["url"] for c in client.fake.calls)
    # ...but must NOT have recorded a success in the recent ring.
    assert not any(e.get("evt") == "approved" for e in app_module.S.recent), \
        "es!=0 must NOT be logged as approved"
    # ...and CRITICALLY must NOT have poisoned the dedup set (the bug that would
    # make a genuine retry get skipped as 'already approved').
    assert "nid-pending" not in app_module.S.approved, \
        "es!=0 must NOT mark the nid as approved (dedup poison)"


def test_trigger_empty_list_is_noop(client):
    # Both the first list AND the race-retry list return empty.
    r = client.post("/trigger", json={"package": "com.mygate.user", "title": "ad"})
    assert r.status_code == 202

    import time
    time.sleep(0.2)

    calls = client.fake.calls
    assert all(_APPROVE_URL not in c["url"] for c in calls)


def test_dedup_skips_already_approved(client):
    client.fake.queue_list(FakeResponse(200, _entry("nid-dup")))
    client.fake.queue_approve(FakeResponse(200, {"es": 0}))

    r = client.post("/trigger", json={"package": "com.mygate.user"})
    assert r.status_code == 202
    import time; time.sleep(0.3)

    approve_n1 = sum(1 for c in client.fake.calls if _APPROVE_URL in c["url"])
    assert approve_n1 == 1

    # Second trigger for the same nid: list returns it again, but dedup skips.
    client.fake.queue_list(FakeResponse(200, _entry("nid-dup")))
    r2 = client.post("/trigger", json={"package": "com.mygate.user"})
    assert r2.status_code == 202
    time.sleep(0.3)

    approve_n2 = sum(1 for c in client.fake.calls if _APPROVE_URL in c["url"])
    assert approve_n2 == 1, "dedup should have prevented a second approve"


def test_401_on_list_marks_auth_dead(client):
    client.fake.queue_list(
        FakeResponse(401, text_body='{"message":""}'),
        FakeResponse(401, text_body='{"message":""}'),  # for the race-retry
    )

    r = client.post("/trigger", json={"package": "com.mygate.user"})
    assert r.status_code == 202

    import time; time.sleep(0.3)

    h = client.get("/healthz").json()
    assert h["auth_dead"] is True
    assert h["ok"] is False


def test_wrong_package_skips(client):
    r = client.post("/trigger", json={"package": "com.evil.spam"})
    assert r.status_code == 200
    body = r.json()
    assert body["skipped"] == "wrong_pkg"

    import time; time.sleep(0.1)
    assert all(_APPROVE_URL not in c["url"] for c in client.fake.calls)


def test_reload_clears_auth_dead(client):
    # Force into auth_dead first.
    client.fake.queue_list(
        FakeResponse(401, text_body='{"message":""}'),
        FakeResponse(401, text_body='{"message":""}'),
    )
    client.post("/trigger", json={"package": "com.mygate.user"})
    import time; time.sleep(0.3)
    assert client.get("/healthz").json()["auth_dead"] is True

    # Reload (tokens "refreshed" - same file in tests, but the call must clear flag).
    r = client.post("/reload")
    assert r.status_code == 200
    assert r.json()["auth_dead"] is False
    assert client.get("/healthz").json()["auth_dead"] is False


def test_disarmed_returns_skipped(client, monkeypatch):
    monkeypatch.setenv("MYGATE_ARMED", "0")
    import importlib
    from bridge import app as app_module
    importlib.reload(app_module)
    fake = FakeAsyncClient()
    monkeypatch.setattr(app_module.httpx, "AsyncClient", lambda **kw: fake)
    try:
        with TestClient(app_module.app) as c:
            c.post("/trigger", json={"package": "com.mygate.user"})
            import time; time.sleep(0.2)
            # No HTTP calls to MyGate at all in disarmed mode.
            assert all("validation/active" not in cc["url"] for cc in fake.calls)
    finally:
        # The reload above replaced the SHARED bridge.app module with a
        # disarmed copy; later test files import that same module object and
        # would run disarmed. Restore it even when the assertion fails.
        monkeypatch.setenv("MYGATE_ARMED", "1")
        importlib.reload(app_module)


def test_telegram_survives_surrogate_text(monkeypatch, tmp_path):
    """A visitor name with an unpaired surrogate must not raise after spawn
    (would leak the notifier child and bypass its timeout). A real stub proves
    the payload was actually delivered."""
    import asyncio
    from bridge import app as app_module

    stub = tmp_path / "stub-notify.sh"
    payload_file = tmp_path / "payload.txt"
    stub.write_text(f"#!/bin/sh\ncat > {payload_file}\n")
    stub.chmod(0o755)
    monkeypatch.setattr(app_module, "NOTIFY_BIN", str(stub))
    asyncio.run(app_module._telegram("surrogate", "name \ud800 end", throttle_s=0))
    payload = payload_file.read_text(encoding="utf-8", errors="replace")
    assert "name ? end" in payload, "surrogate must be replaced, payload delivered"


def test_telegram_passes_no_media_and_level(monkeypatch, tmp_path):
    """visitor text is untrusted: --no-media must reach the notifier argv
    (otherwise a crafted MEDIA:/path line could upload a local file)."""
    import asyncio
    from bridge import app as app_module

    stub = tmp_path / "stub-notify.sh"
    argv_file = tmp_path / "argv.txt"
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {argv_file}\ncat > /dev/null\n')
    stub.chmod(0o755)
    monkeypatch.setattr(app_module, "NOTIFY_BIN", str(stub))
    asyncio.run(app_module._telegram("k", "visitor Test Visitor", throttle_s=0, level="warn"))
    argv = argv_file.read_text().splitlines()
    assert "--no-media" in argv, "MEDIA injection guard missing from argv"
    assert "-t" not in argv, "title must not be set (no title expected)"
    assert "-l" in argv and "warn" in argv, "severity level missing from argv"
    assert "-" in argv, "stdin marker missing from argv"


def test_audit_tail_requires_bridge_token_when_unset(client, monkeypatch):
    import importlib
    import bridge.app as app_module
    monkeypatch.setattr(app_module, "BRIDGE_TOKEN", "")
    r = client.get("/audit/tail")
    assert r.status_code == 403


def test_audit_tail_bearer_when_set(client, monkeypatch):
    import bridge.app as app_module
    monkeypatch.setattr(app_module, "BRIDGE_TOKEN", "audit-secret")
    r = client.get("/audit/tail", headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401
    r2 = client.get("/audit/tail", headers={"Authorization": "Bearer audit-secret"})
    assert r2.status_code == 200
