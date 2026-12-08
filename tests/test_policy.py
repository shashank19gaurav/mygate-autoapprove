"""Policy unit tests - the safety gate that decides who gets auto-approved.

Uses synthetic entry shapes (Zepto pre-approve, Amazon at-gate) matching the
fields the policy layer actually reads.
"""
import json
from pathlib import Path

import pytest

from bridge import mygate_api as mg
from bridge import policy as pol


# --- Synthetic raw entries --- #
ZEPTO_PREAPPROVE = {
    "category": "mygate_validate_visitor_ecom",
    "ecom_request": "1",
    "ecom_type": "DELIVERY",
    "company_logo": "https://img.static.mygate.com/mgmedia/delivery-provider-logos/zepto.png",
    "guest": json.dumps({"name": "Test Visitor", "vaddress": "Zepto",
                         "company_logo": "https://img.static.mygate.com/mgmedia/delivery-provider-logos/zepto.png"}),
    "title": "Your order from Zepto is on the way",
    "body": "Test Visitor from Zepto requires your approval for entry",
    "notification_id": "nid_zepto_1",
}
AMAZON_ATGATE = {
    "category": "mygate_validate_visitor",
    "ecom_request": "0",
    "company_logo": "https://img.static.mygate.com/mgmedia/delivery-provider-logos/amazon.png",
    "guest": json.dumps({"name": "Test Visitor", "vaddress": "Amazon",
                         "company_logo": "https://img.static.mygate.com/mgmedia/delivery-provider-logos/amazon.png"}),
    "title": "Delivery Executive is waiting at the Main Gate",
    "body": "Test Visitor from Amazon requires your approval for entry",
    "notification_id": "nid_amazon_1",
}
UC_PREAPPROVE = {
    "category": "mygate_validate_visitor_ecom",
    "ecom_request": "1",
    "company_logo": "https://img.static.mygate.com/mgmedia/delivery-provider-logos/urbanclap.png",
    "guest": json.dumps({"name": "Test Visitor", "vaddress": "Urban Company"}),
    "title": "Your service partner from Urban Company is on the way",
    "notification_id": "nid_uc_1",
}
UNKNOWN_VISITOR = {
    "category": "mygate_validate_visitor",
    "ecom_request": "0",
    "guest": json.dumps({"name": "Test Visitor", "vaddress": ""}),
    "title": "Visitor at the gate",
    "notification_id": "nid_unknown_1",
}


def _mk(raw: dict) -> mg.PendingEntry:
    # Build via the module's own constructor shape; tolerate field drift by
    # only setting what PendingEntry requires + raw.
    import dataclasses
    fields = {f.name for f in dataclasses.fields(mg.PendingEntry)}
    kwargs = {k: None for k in fields}
    kwargs["notification_id"] = raw["notification_id"]
    kwargs["raw"] = raw
    if "title" in fields:
        kwargs["title"] = raw.get("title")
    return mg.PendingEntry(**kwargs)


@pytest.fixture
def allowlist(tmp_path: Path) -> Path:
    p = tmp_path / "autoapprove.json"
    p.write_text(json.dumps({
        "mode": "permissive", "enabled": True,
        "partners": ["swiggy", "instamart", "zepto", "urban company",
                     "urbancompany", "urbanclap", "blinkit", "zomato",
                     "bigbasket", "amazon", "flipkart", "dunzo"],
    }))
    return p


@pytest.fixture
def allowlist_no_amazon(tmp_path: Path) -> Path:
    p = tmp_path / "autoapprove_strict.json"
    p.write_text(json.dumps({
        "mode": "permissive", "enabled": True,
        "partners": ["swiggy", "zepto", "urban company"],
    }))
    return p


def test_zepto_preapprove_allowed(allowlist):
    policy = pol.Policy(allowlist)
    ok, reason, ctx = policy.decide(_mk(ZEPTO_PREAPPROVE))
    assert ok is True
    assert reason == "partner_allowlisted"
    assert ctx["family"] == "zepto"
    assert ctx["kind"] == "ecom_preapprove"


def test_uc_preapprove_allowed_despite_spelling(allowlist):
    policy = pol.Policy(allowlist)
    ok, reason, ctx = policy.decide(_mk(UC_PREAPPROVE))
    assert ok is True
    assert ctx["family"] == "urbancompany"  # urbanclap.png collapses to family


def test_amazon_atgate_allowed_when_listed(allowlist):
    # autoapprove.json (the user's chosen list) DOES include amazon -> allow.
    policy = pol.Policy(allowlist)
    ok, reason, ctx = policy.decide(_mk(AMAZON_ATGATE))
    assert ok is True
    assert ctx["family"] == "amazon"
    assert ctx["kind"] == "gate_visitor"


def test_amazon_denied_when_not_listed(allowlist_no_amazon):
    policy = pol.Policy(allowlist_no_amazon)
    ok, reason, ctx = policy.decide(_mk(AMAZON_ATGATE))
    assert ok is False
    assert reason == "provider_not_allowlisted"


def test_unknown_visitor_never_approved(allowlist):
    policy = pol.Policy(allowlist)
    ok, reason, ctx = policy.decide(_mk(UNKNOWN_VISITOR))
    assert ok is False
    assert reason == "no_provider"


def test_disabled_blocks_everything(tmp_path):
    p = tmp_path / "off.json"
    p.write_text(json.dumps({"enabled": False, "partners": ["zepto"]}))
    policy = pol.Policy(p)
    ok, reason, _ = policy.decide(_mk(ZEPTO_PREAPPROVE))
    assert ok is False
    assert reason == "policy_disabled"


def test_corrupt_file_fails_closed(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json")
    policy = pol.Policy(p)
    ok, reason, _ = policy.decide(_mk(ZEPTO_PREAPPROVE))
    assert ok is False  # fail CLOSED - never approve on a broken policy file


def test_runtime_file_deletion_fails_closed(tmp_path):
    p = tmp_path / "allow.json"
    p.write_text(json.dumps({"enabled": True, "partners": ["zepto"]}))
    policy = pol.Policy(p)
    assert policy.decide(_mk(ZEPTO_PREAPPROVE))[0] is True
    p.unlink()
    ok, reason, _ = policy.decide(_mk(ZEPTO_PREAPPROVE))
    assert ok is False  # deleting the allowlist must disarm, not keep cache
    assert reason == "policy_disabled"


def test_hot_reload_picks_up_changes(allowlist):
    policy = pol.Policy(allowlist)
    assert policy.decide(_mk(ZEPTO_PREAPPROVE))[0] is True
    # Remove zepto, bump mtime; next decide() should re-read and deny.
    import os, time
    allowlist.write_text(json.dumps({"enabled": True, "partners": ["swiggy"]}))
    os.utime(allowlist, (time.time() + 1, time.time() + 1))
    ok, reason, _ = policy.decide(_mk(ZEPTO_PREAPPROVE))
    assert ok is False
    assert reason == "provider_not_allowlisted"
