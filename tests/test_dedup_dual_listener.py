"""Dedup safety test - two listeners may fire POST /trigger for a single gate
event (near-simultaneously). The bridge MUST approve it exactly once.

Dedup is keyed on MyGate's notification_id (source-agnostic) and serialized by
S.lock. This test fires two triggers for the same pending entry and asserts
_approve runs exactly once.
"""
import asyncio
import json
import os

os.environ["MYGATE_ARMED"] = "1"
os.environ["TELEGRAM_PER_EVENT"] = "0"

from bridge import app as bridge_app          # noqa: E402
from bridge import mygate_api as mg           # noqa: E402
import bridge.policy as pol                    # noqa: E402


def _mk(raw):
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
    "title": "Your order from Zepto is on the way",
    "notification_id": "nid_dedup_zepto",
}


def test_double_trigger_same_event_approves_once(tmp_path, monkeypatch):
    allow = tmp_path / "autoapprove.json"
    allow.write_text(json.dumps({"enabled": True, "partners": ["zepto"]}))
    monkeypatch.setattr(bridge_app, "AUTOAPPROVE_PATH", allow)
    pol._POLICY_SINGLETON = None
    bridge_app.S.auth = {"host": "https://app.mygate.in", "user_id": "1",
                         "active_flatid": "f1", "deviceid": "d", "access_key": "k"}
    bridge_app.S.auth_dead = False
    bridge_app.S.approved.clear()
    bridge_app.S.in_flight.clear()
    bridge_app.S.last_trigger_at = 0.0

    # The same single pending entry is returned on every list call.
    async def fake_list():
        return [_mk(ZEPTO)]
    approve_count = {"n": 0}
    async def fake_approve(entry):
        approve_count["n"] += 1
        return True
    monkeypatch.setattr(bridge_app, "_list_pending", fake_list)
    monkeypatch.setattr(bridge_app, "_approve", fake_approve)

    async def run_both():
        # Two triggers for the SAME event, back to back.
        await bridge_app._process_trigger({"key": "waydroid:evt1"})
        await bridge_app._process_trigger({"key": "fcm:evt1"})
    asyncio.run(run_both())

    # Exactly ONE approval despite two triggers.
    assert approve_count["n"] == 1, f"expected 1 approve, got {approve_count['n']}"
    assert "nid_dedup_zepto" in bridge_app.S.approved
