"""Push-direct fast path - the fix for the list-propagation race (2026-06-22).

Root cause being guarded here:
  An at-gate approval push ("Test Visitor from Zepto requires your approval") fired the
  bridge, but MyGate's /notif/v2/validation/active endpoint lagged the push by
  15-30s, so `_list_pending` returned count=0 twice and the bridge gave up
  (noop) - letting a human guard approve manually 25s later.

The fix forwards the FULL push payload to the bridge, which approves straight
from it (every required field - notification_id/validationid/replyto/flatid - is
present in a VISITOR_VALIDATION push) WITHOUT calling the racy list endpoint.

These tests replay synthetic captured-shape payloads and assert:
  1. the missed Zepto request now approves via push-direct, with _list_pending
     NEVER called (race bypassed);
  2. a VISIT_VALIDATION_UPDATE status push ("Entry approved by Owner") does NOT
     trigger an approve and falls through to the list path;
  3. dedup holds across push-direct then a later list trigger for the same
     notification_id (exactly one approve);
  4. a non-allowlisted provider (Amazon) via push-direct is notify-only, never
     approved.
"""
import asyncio
import json
import os

import pytest

os.environ["MYGATE_ARMED"] = "1"
os.environ["TELEGRAM_PER_EVENT"] = "0"

from bridge import app as bridge_app          # noqa: E402
from bridge import mygate_api as mg           # noqa: E402

# --- Synthetic captured-shape payloads --- #

# The exact at-gate request that was MISSED on 2026-06-22 12:49:39.
ZEPTO_REQUEST = {
    "click_action": "com.mygate.user.action.mygate_validate_visitor",
    "ecom_type": "DELIVERY",
    "validationid": "aaaaaaaaaaaaaaaaaaaaaaaa",
    "body": "Test Visitor from Zepto requires your approval for entry to Block A-101",
    "flat": "Block A-101",
    "title": "Your order from Zepto is on the way",
    "flatid": "bbbbbbbbbbbbbbbbbbbbbbbb",
    "replyto": "https://ack.mygate.in/acknowledge/v1/notification/validation",
    "validationId": "aaaaaaaaaaaaaaaaaaaaaaaa",
    "company_logo": "https://img.static.mygate.com/mgmedia/delivery-provider-logos/zepto.png",
    "notification_id": "cccccccccccccccccccccccc",
    "category": "mygate_validate_visitor_ecom",
    "GROUPING_TYPE": "VISITOR_VALIDATION",
    "flat_id": "bbbbbbbbbbbbbbbbbbbbbbbb",
    "ecom_request": "1",
    "MESSAGE_TYPE": "VISITOR_VALIDATION",
    "guest": json.dumps({"name": "Test Visitor", "vaddress": "Zepto",
                         "ecom_request": "1"}),
}

# The post-decision STATUS push that followed ("Entry approved by Owner").
# Note: no flatid, status=A, MESSAGE_TYPE=VISIT_VALIDATION_UPDATE.
ZEPTO_STATUS_UPDATE = {
    "user_id": "1000000",
    "ecom_type": "DELIVERY",
    "MESSAGE_TYPE": "VISIT_VALIDATION_UPDATE",
    "action1": "Approve",
    "GROUPING_TYPE": "VISIT_VALIDATION_UPDATE",
    "status": "A",
    "validationid": "aaaaaaaaaaaaaaaaaaaaaaaa",
    "replyto": "https://ack.mygate.in/acknowledge/v1/notification/validation",
    "title": "Delivery Executive, Zepto",
    "subtitle": "Entry approved by Owner",
    "notification_id": "cccccccccccccccccccccccc",
}

# A non-allowlisted provider request (Amazon) - must be notify-only.
AMAZON_REQUEST = {
    "click_action": "com.mygate.user.action.mygate_validate_visitor",
    "validationid": "amz_validation_1",
    "replyto": "https://ack.mygate.in/acknowledge/v1/notification/validation",
    "title": "Delivery Executive, Amazon",
    "body": "Delivery Executive from Amazon requires your approval",
    "flatid": "bbbbbbbbbbbbbbbbbbbbbbbb",
    "flat_id": "bbbbbbbbbbbbbbbbbbbbbbbb",
    "notification_id": "amz_nid_1",
    "category": "mygate_validate_visitor",
    "GROUPING_TYPE": "VISITOR_VALIDATION",
    "MESSAGE_TYPE": "VISITOR_VALIDATION",
    "ecom_request": "0",
    "company_logo": "https://img.static.mygate.com/mgmedia/delivery-provider-logos/amazon.png",
    "guest": json.dumps({"name": "Test Visitor", "vaddress": "Amazon"}),
}


@pytest.fixture(autouse=True)
def wire(tmp_path, monkeypatch):
    allow = tmp_path / "autoapprove.json"
    allow.write_text(json.dumps({"enabled": True, "mode": "permissive",
                                 "partners": ["zepto", "swiggy", "urban company"]}))
    monkeypatch.setattr(bridge_app, "AUTOAPPROVE_PATH", allow)
    import bridge.policy as pol
    pol._POLICY_SINGLETON = None
    bridge_app.S.auth = {"host": "https://app.mygate.in", "user_id": "1000000",
                         "active_flatid": "bbbbbbbbbbbbbbbbbbbbbbbb",
                         "deviceid": "d", "access_key": "k"}
    bridge_app.S.auth_dead = False
    bridge_app.S.approved.clear()
    bridge_app.S.in_flight.clear()
    yield


def _trigger_from_push(push: dict) -> dict:
    """Mirror what fcm_listener._fire_trigger sends for a push."""
    return {
        "package": "com.mygate.user",
        "title": push.get("title", ""),
        "text": push.get("body", ""),
        "key": f"fcm:test:{push.get('notification_id')}",
        "source": "serverless_fcm",
        "push": push,
    }


def test_missed_zepto_now_approves_via_push_direct(monkeypatch):
    """The exact 12:49:39 miss: push-direct approves it WITHOUT touching the
    racy list endpoint."""
    list_calls = []
    async def fake_list():
        list_calls.append(1)
        return []        # the racy empty list that caused the original miss
    approved_spy = []
    async def fake_approve(entry):
        approved_spy.append(entry.notification_id)
        return True
    monkeypatch.setattr(bridge_app, "_list_pending", fake_list)
    monkeypatch.setattr(bridge_app, "_approve", fake_approve)

    res = asyncio.run(bridge_app._process_trigger(_trigger_from_push(ZEPTO_REQUEST)))

    assert res["via"] == "push_direct", res
    assert res["approved"] == 1, res
    assert approved_spy == ["cccccccccccccccccccccccc"], approved_spy
    # The whole point: the list endpoint (which lagged and caused the miss) was
    # never consulted.
    assert list_calls == [], f"list_pending should NOT be called, got {list_calls}"


def test_approve_uses_push_validationid_and_replyto(monkeypatch):
    """Push-direct must pass MyGate's own validationid + replyto from the push
    to the approve call (the fields that make es:0 work)."""
    captured = {}
    async def fake_list():
        raise AssertionError("list must not be called on a valid request push")
    async def fake_approve(entry):
        captured["validationid"] = entry.validationid
        captured["replyto"] = entry.replyto
        captured["flat_id"] = entry.flat_id
        captured["nid"] = entry.notification_id
        return True
    monkeypatch.setattr(bridge_app, "_list_pending", fake_list)
    monkeypatch.setattr(bridge_app, "_approve", fake_approve)

    asyncio.run(bridge_app._process_trigger(_trigger_from_push(ZEPTO_REQUEST)))

    assert captured["validationid"] == "aaaaaaaaaaaaaaaaaaaaaaaa"
    assert captured["nid"] == "cccccccccccccccccccccccc"
    assert captured["replyto"].endswith("/notification/validation")
    assert captured["flat_id"] == "bbbbbbbbbbbbbbbbbbbbbbbb"


def test_status_update_push_falls_through_to_list(monkeypatch):
    """A VISIT_VALIDATION_UPDATE ('Entry approved by Owner') is NOT an actionable
    request - push-direct must decline and let the list path run (which finds
    nothing and noops). It must never re-approve."""
    list_calls = []
    async def fake_list():
        list_calls.append(1)
        return []
    approved_spy = []
    async def fake_approve(entry):
        approved_spy.append(entry.notification_id)
        return True
    monkeypatch.setattr(bridge_app, "_list_pending", fake_list)
    monkeypatch.setattr(bridge_app, "_approve", fake_approve)

    res = asyncio.run(bridge_app._process_trigger(_trigger_from_push(ZEPTO_STATUS_UPDATE)))

    # Declined by push-direct -> fell through to list -> empty -> noop.
    assert approved_spy == [], approved_spy
    assert list_calls == [1, 1], list_calls   # list path ran (with its 1 retry)
    assert res.get("via") != "push_direct"


def test_dedup_across_push_then_list(monkeypatch):
    """Push-direct approves once; a later list-path trigger for the SAME
    notification_id must dedup to zero additional approvals."""
    async def fake_list():
        # The same event, now visible in the list (propagation caught up).
        return [mg.entry_from_push(ZEPTO_REQUEST)]
    approve_count = []
    async def fake_approve(entry):
        approve_count.append(entry.notification_id)
        return True
    monkeypatch.setattr(bridge_app, "_list_pending", fake_list)
    monkeypatch.setattr(bridge_app, "_approve", fake_approve)

    # 1) push-direct fires first
    r1 = asyncio.run(bridge_app._process_trigger(_trigger_from_push(ZEPTO_REQUEST)))
    # 2) a list-path trigger with NO push payload -> list path, same nid
    r2 = asyncio.run(bridge_app._process_trigger({"key": "waydroid", "title": "x"}))

    assert r1["approved"] == 1, r1
    assert approve_count == ["cccccccccccccccccccccccc"], approve_count  # exactly once
    assert r2.get("fresh", 0) == 0, r2     # list path saw it already approved


def test_non_allowlisted_provider_push_is_notify_only(monkeypatch):
    """Amazon (not in this test's allowlist) via push-direct -> notify-only,
    never approved, and does NOT fall through to the list path."""
    async def fake_list():
        raise AssertionError("notify-only must be terminal, not fall through")
    approved_spy = []
    async def fake_approve(entry):
        approved_spy.append(entry.notification_id)
        return True
    monkeypatch.setattr(bridge_app, "_list_pending", fake_list)
    monkeypatch.setattr(bridge_app, "_approve", fake_approve)

    res = asyncio.run(bridge_app._process_trigger(_trigger_from_push(AMAZON_REQUEST)))

    assert approved_spy == [], approved_spy
    assert res["via"] == "push_direct"
    assert res["outcome"] == "notify_only"
    assert res["approved"] == 0
