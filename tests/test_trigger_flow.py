"""End-to-end integration test for the bridge trigger->filter->approve flow.

Exercises the REAL `_process_trigger` with network calls stubbed:
- `_list_pending` returns synthetic pending entries (Zepto + unknown visitor).
- `_approve` is replaced with a spy that records which entries reached it.

Proves the policy gate sits correctly in the live path: only allowlisted
providers reach `_approve`; unknown visitors are diverted to notify-only.
"""
import asyncio
import json
import os
from pathlib import Path

import pytest

# Arm the bridge for the test BEFORE importing it (ARMED is read at import).
os.environ["MYGATE_ARMED"] = "1"
os.environ["TELEGRAM_PER_EVENT"] = "0"

from bridge import app as bridge_app          # noqa: E402
from bridge import mygate_api as mg           # noqa: E402


def _mk(raw: dict) -> mg.PendingEntry:
    import dataclasses
    fields = {f.name for f in dataclasses.fields(mg.PendingEntry)}
    kwargs = {k: None for k in fields}
    kwargs["notification_id"] = raw["notification_id"]
    kwargs["raw"] = raw
    if "title" in fields:
        kwargs["title"] = raw.get("title")
    return mg.PendingEntry(**kwargs)


ZEPTO = {
    "category": "mygate_validate_visitor_ecom", "ecom_request": "1",
    "company_logo": "https://img.static.mygate.com/mgmedia/delivery-provider-logos/zepto.png",
    "guest": json.dumps({"name": "Test Visitor", "vaddress": "Zepto"}),
    "title": "Your order from Zepto is on the way", "notification_id": "nid_zepto",
}
UNKNOWN = {
    "category": "mygate_validate_visitor", "ecom_request": "0",
    "guest": json.dumps({"name": "Test Visitor", "vaddress": ""}),
    "title": "Visitor at gate", "notification_id": "nid_unknown",
}


@pytest.fixture(autouse=True)
def wire(tmp_path, monkeypatch):
    # Point the policy at a known allowlist that includes zepto, excludes nothing odd.
    allow = tmp_path / "autoapprove.json"
    allow.write_text(json.dumps({"enabled": True, "mode": "permissive",
                                 "partners": ["zepto", "swiggy", "urban company"]}))
    monkeypatch.setattr(bridge_app, "AUTOAPPROVE_PATH", allow)
    # reset the policy singleton so it re-reads our temp file
    import bridge.policy as pol
    pol._POLICY_SINGLETON = None
    # Minimal fake auth so _process_trigger doesn't bail on auth_dead.
    bridge_app.S.auth = {"host": "https://app.mygate.in", "user_id": "1",
                         "active_flatid": "f1", "deviceid": "d", "access_key": "k"}
    bridge_app.S.auth_dead = False
    bridge_app.S.approved.clear()
    bridge_app.S.in_flight.clear()
    yield


def test_only_allowlisted_reaches_approve(monkeypatch):
    # Stub list -> both a Zepto entry and an unknown visitor pending.
    async def fake_list():
        return [_mk(ZEPTO), _mk(UNKNOWN)]
    approved_spy = []
    async def fake_approve(entry):
        approved_spy.append(entry.notification_id)
        return True
    monkeypatch.setattr(bridge_app, "_list_pending", fake_list)
    monkeypatch.setattr(bridge_app, "_approve", fake_approve)

    res = asyncio.run(bridge_app._process_trigger({"key": "test", "title": "x"}))

    # Only Zepto should have reached _approve; unknown visitor diverted.
    assert approved_spy == ["nid_zepto"], approved_spy
    assert res["approved"] == 1
    assert res["fresh"] == 1          # only 1 passed the policy
    assert res["pending"] == 2        # but 2 were actually pending


def test_unknown_only_results_in_zero_approvals(monkeypatch):
    async def fake_list():
        return [_mk(UNKNOWN)]
    approved_spy = []
    async def fake_approve(entry):
        approved_spy.append(entry.notification_id)
        return True
    monkeypatch.setattr(bridge_app, "_list_pending", fake_list)
    monkeypatch.setattr(bridge_app, "_approve", fake_approve)

    res = asyncio.run(bridge_app._process_trigger({"key": "test"}))
    assert approved_spy == []
    assert res.get("fresh", 0) == 0
