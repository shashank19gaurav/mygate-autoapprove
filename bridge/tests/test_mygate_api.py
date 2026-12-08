"""Tests for bridge.mygate_api - the shared REST helper.

We test pure logic only (payload normalisation, auth error mapping). The
network calls themselves are exercised by `scripts/mygate_pending.py` smoke
in CI/manual runs; reproducing the MyGate server here would just test
respx/httpx instead of our code.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from bridge import mygate_api


# ---------------------------------------------------------------------------
# load_auth
# ---------------------------------------------------------------------------

def test_load_auth_missing_file(tmp_path: Path) -> None:
    with pytest.raises(mygate_api.AuthError, match="not found"):
        mygate_api.load_auth(tmp_path / "nope.json")


def test_load_auth_bad_json(tmp_path: Path) -> None:
    p = tmp_path / "auth.json"
    p.write_text("not-json{")
    with pytest.raises(mygate_api.AuthError, match="not valid JSON"):
        mygate_api.load_auth(p)


def test_load_auth_missing_keys(tmp_path: Path) -> None:
    p = tmp_path / "auth.json"
    p.write_text(json.dumps({"host": "x", "user_id": "1"}))
    with pytest.raises(mygate_api.AuthError, match="missing required keys"):
        mygate_api.load_auth(p)


def test_load_auth_happy(tmp_path: Path) -> None:
    p = tmp_path / "auth.json"
    p.write_text(json.dumps({
        "host": "https://x", "user_id": "1", "deviceid": "d",
        "access_key": "k", "active_flatid": "f",
    }))
    auth = mygate_api.load_auth(p)
    assert auth["access_key"] == "k"


# ---------------------------------------------------------------------------
# _parse_pending_payload - the bit that breaks first when MyGate shifts shapes
# ---------------------------------------------------------------------------

def test_parse_pending_empty() -> None:
    assert mygate_api._parse_pending_payload({"data": None, "es": "2"}) == []


def test_parse_pending_garbage() -> None:
    assert mygate_api._parse_pending_payload(None) == []
    assert mygate_api._parse_pending_payload("string") == []
    assert mygate_api._parse_pending_payload({"data": "what"}) == []


def test_parse_pending_single_dict_wrapped() -> None:
    """MyGate sometimes returns data as a single dict, not a list."""
    out = mygate_api._parse_pending_payload({
        "data": {
            "notification_id": "abc123",
            "delivery_provider_name": "Amazon",
            "visitor_name": "Test Visitor",
            "title": "Pre-Approve Entry",
            "body": "Test Visitor is at the gate",
        },
        "es": "0",
    })
    assert len(out) == 1
    assert out[0].notification_id == "abc123"
    assert out[0].partner == "Amazon"
    assert out[0].visitor_name == "Test Visitor"


def test_parse_pending_list_with_nested_key() -> None:
    out = mygate_api._parse_pending_payload({
        "data": {"notifications": [
            {"notification_id": "id1", "partner": "Zepto"},
            {"notification_id": "id2", "partner": "Swiggy"},
        ]},
        "es": "0",
    })
    assert [i.notification_id for i in out] == ["id1", "id2"]
    assert out[0].partner == "Zepto"


def test_parse_pending_drops_items_without_nid(caplog: pytest.LogCaptureFixture) -> None:
    out = mygate_api._parse_pending_payload({
        "data": [
            {"partner": "Amazon"},  # no nid - dropped
            {"notification_id": "good", "partner": "Zepto"},
        ],
        "es": "0",
    })
    assert len(out) == 1
    assert out[0].notification_id == "good"


def test_parse_pending_id_field_aliases() -> None:
    """MyGate has been seen returning `_id`, `id`, `notificationId` - accept all."""
    cases = [{"_id": "a"}, {"id": "b"}, {"notificationId": "c"}, {"notification_id": "d"}]
    for c in cases:
        out = mygate_api._parse_pending_payload({"data": [c], "es": "0"})
        assert len(out) == 1, f"failed for {c}"


# ---------------------------------------------------------------------------
# Parser extracts the validate-visitor fields (root-caused 2026-06-12).
# The REAL approve POSTs to entry.replyto with the lowercase `validationid`
# (DISTINCT from notification_id) and the entry's own flat_id.
# ---------------------------------------------------------------------------

def test_parse_pending_extracts_replyto_validationid_flatid() -> None:
    out = mygate_api._parse_pending_payload({
        "data": {
            "notification_id": "NID1",
            "validationid": "VID_lower",          # the real validate id
            "replyto": "https://ack.mygate.in/acknowledge/v1/notification/validation",
            "flat_id": "FLAT_X",
            "delivery_provider_name": "Zepto",
        },
        "es": "0",
    })
    assert len(out) == 1
    e = out[0]
    assert e.notification_id == "NID1"
    assert e.validationid == "VID_lower"          # lowercase key, NOT == nid
    assert e.replyto.endswith("/notification/validation")
    assert e.flat_id == "FLAT_X"


def test_parse_pending_validationid_distinct_from_nid() -> None:
    """The whole bug: validationid != notification_id. Both must survive parse."""
    out = mygate_api._parse_pending_payload({
        "data": {"notification_id": "AAA", "validationid": "BBB"},
        "es": "0",
    })
    assert out[0].notification_id == "AAA"
    assert out[0].validationid == "BBB"


# ---------------------------------------------------------------------------
# _validate_visitor_body - the REAL approve body (decompiled NotificationEngine.y)
#   POST <replyto> {action_screen, device_number, network_type,
#                   notification_id, userid, flatid, validationid, valstatus}
# ---------------------------------------------------------------------------

def test_validate_visitor_valstatus_constants() -> None:
    assert mygate_api.VALSTATUS_APPROVE == "A"
    assert mygate_api.VALSTATUS_DENY == "D"


# ---------------------------------------------------------------------------
# classify_entry / entry_provider - distinguishing pre-approve from at-gate.
# Fixtures use the REAL captured field sets (2026-06-12 Zepto + Amazon events).
# ---------------------------------------------------------------------------

_ECOM_PREAPPROVE_RAW = {
    "title": "Your order from Zepto is on the way",
    "category": "mygate_validate_visitor_ecom",
    "ecom_type": "DELIVERY",
    "ecom_request": "1",
    "company_logo": "https://img.static.mygate.com/mgmedia/delivery-provider-logos/zepto.png",
    "ecom": "{\"ecom_message\":\"Your order from Zepto is on the way\",\"ecom_options\":[{\"name\":\"APPROVE_ON_ARRIVAL\"},{\"name\":\"WRONG_MATCH\"}]}",
    "guest": "{\"name\":\"Test Visitor\",\"vaddress\":\"Zepto\",\"ecom_request\":\"1\"}",
    "notification_id": "NID_E",
    "validationid": "VID_E",
}

_GATE_VISITOR_RAW = {
    "title": "Delivery Executive is waiting at the Main Gate",
    "category": "mygate_validate_visitor",
    "body": "Test Visitor from Amazon requires your approval for entry",
    "notification_id": "NID_G",
    "validationid": "VID_G",
}


def test_classify_ecom_preapprove() -> None:
    assert mygate_api.classify_entry(_ECOM_PREAPPROVE_RAW) == "ecom_preapprove"


def test_classify_gate_visitor() -> None:
    assert mygate_api.classify_entry(_GATE_VISITOR_RAW) == "gate_visitor"


def test_classify_unknown_and_empty() -> None:
    assert mygate_api.classify_entry({}) == "unknown"
    assert mygate_api.classify_entry(None) == "unknown"
    assert mygate_api.classify_entry({"category": "something_else"}) == "unknown"


def test_entry_provider_from_logo_and_guest() -> None:
    assert mygate_api.entry_provider(_ECOM_PREAPPROVE_RAW) == "Zepto"
    # guest-only fallback (no logo)
    assert mygate_api.entry_provider(
        {"guest": "{\"vaddress\":\"Swiggy Instamart\"}"}) == "Swiggy Instamart"
    assert mygate_api.entry_provider(_GATE_VISITOR_RAW) is None
    assert mygate_api.entry_provider(None) is None


# ---------------------------------------------------------------------------
# _approve_or_deny_body - callsite contract from decompiled APK:
#   approve: {flatid, userid, validation_id}
#   deny:    {flatid, userid, validation_id, request_id, reason}
# The OLD {notification_id, action, response, deviceid, gcmid, appversion}
# shape returned HTTP 400 against the real server (2026-06-10 live event).
# ---------------------------------------------------------------------------

def test_approve_body_shape() -> None:
    auth = {"user_id": "1000000", "active_flatid": "FLAT1", "deviceid": "dev",
            "gcmid": "gcm", "app_version": "7.25.3"}
    body = mygate_api._approve_or_deny_body(auth, "nid42", "approve", None)
    # Defaults validation_id to notification_id when not supplied explicitly.
    assert body == {
        "flatid": "FLAT1",
        "userid": "1000000",
        "validation_id": "nid42",
    }


def test_approve_body_uses_explicit_validation_id() -> None:
    auth = {"user_id": "1000000", "active_flatid": "FLAT1"}
    body = mygate_api._approve_or_deny_body(
        auth, "nid42", "approve", None, validation_id="VAL99")
    assert body == {
        "flatid": "FLAT1",
        "userid": "1000000",
        "validation_id": "VAL99",
    }


def test_deny_body_shape() -> None:
    auth = {"user_id": "1", "active_flatid": "F"}
    body = mygate_api._approve_or_deny_body(auth, "n", "deny", None,
                                            validation_id="V")
    assert body["flatid"] == "F"
    assert body["userid"] == "1"
    assert body["validation_id"] == "V"
    assert body["request_id"] == "n"
    assert "reason" in body


def test_approve_body_omits_old_fields() -> None:
    """Regression guard: the fields that caused the 400 must NOT reappear."""
    auth = {"user_id": "1", "active_flatid": "F", "deviceid": "d",
            "gcmid": "g", "app_version": "v"}
    body = mygate_api._approve_or_deny_body(auth, "n", "approve", None)
    for forbidden in ("notification_id", "action", "response", "deviceid",
                      "gcmid", "appversion"):
        assert forbidden not in body, f"{forbidden} must not be in approve body"


# ---------------------------------------------------------------------------
# _build_headers - schema MUST match what mitmproxy captured
# ---------------------------------------------------------------------------

def test_build_headers_required_keys() -> None:
    auth = {"access_key": "AK", "user_id": "1", "deviceid": "D"}
    h = mygate_api._build_headers(auth)
    # These six are non-negotiable per captured traffic.
    for k in ("access-key", "user-id", "deviceid", "app-client",
              "app-version", "user-agent"):
        assert k in h, f"missing header: {k}"
    assert h["access-key"] == "AK"


class FakeHttpResponse:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self.status_code = status_code
        self.text = json.dumps(payload)
        self._payload = payload

    def json(self) -> object:
        return self._payload


def test_list_pending_reads_the_http_response(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}

    def fake_get(url, *, headers, timeout):
        seen.update(url=url, headers=headers)
        return FakeHttpResponse({"data": {
            "notification_id": "abc123",
            "delivery_provider_name": "Amazon",
            "visitor_name": "Test Visitor",
            "validationid": " VID ",
            "replyto": "https://ack.mygate.in/acknowledge/v1/notification/validation",
            "flat_id": "FLAT_X",
        }, "es": "0"})

    monkeypatch.setattr(mygate_api.httpx, "get", fake_get)
    auth = {"host": "https://api.mygate.com", "user_id": "1",
            "active_flatid": "F", "access_key": "AK", "deviceid": "D"}
    entries = mygate_api.list_pending(auth=auth)

    assert seen["url"].startswith("https://api.mygate.com/notif/v2/validation/active?")
    assert all(seen["headers"][key] for key in (
        "access-key", "user-id", "deviceid", "app-client", "app-version", "user-agent"))
    assert entries[0].notification_id == "abc123"
    assert entries[0].partner == "Amazon"
    assert entries[0].validationid == " VID "
    assert entries[0].flat_id == "FLAT_X"


@pytest.mark.parametrize(
    ("verb", "url_suffix", "extra"),
    [
        ("approve", mygate_api.PATH_APPROVE, {}),
        ("deny", mygate_api.PATH_DENY, {"request_id": "nid42", "reason": "Not expected"}),
    ],
)
def test_approve_and_deny_send_exact_http_contract(
    monkeypatch: pytest.MonkeyPatch, verb: str, url_suffix: str, extra: dict[str, str],
) -> None:
    seen = {}

    def fake_post(url, *, headers, json, timeout):
        seen.update(url=url, headers=headers, json=json)
        return FakeHttpResponse({"es": "0"})

    monkeypatch.setattr(mygate_api.httpx, "post", fake_post)
    auth = {
        "host": "https://api.mygate.com",
        "user_id": "1000000",
        "active_flatid": "FLAT1",
        "access_key": "AK",
        "deviceid": "DEV9",
        "gcmid": "GCM",
        "app_version": "7.25.3",
    }
    result = mygate_api.approve("nid42", auth=auth) if verb == "approve" else mygate_api.deny("nid42", auth=auth)

    assert seen["url"] == "https://api.mygate.com" + url_suffix
    assert all(seen["headers"][key] for key in (
        "access-key", "user-id", "deviceid", "app-client", "app-version", "user-agent"))
    assert seen["json"] == {
        "flatid": "FLAT1",
        "userid": "1000000",
        "validation_id": "nid42",
        **extra,
    }
    assert result["ok"] is True


def test_validate_visitor_sends_exact_http_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}

    def fake_post(url, *, headers, json, timeout):
        seen.update(url=url, headers=headers, json=json)
        return FakeHttpResponse({"es": "0"})

    monkeypatch.setattr(mygate_api.httpx, "post", fake_post)
    auth = {"host": "https://api.mygate.com", "user_id": "1000000",
            "active_flatid": "AUTHFLAT", "access_key": "AK", "deviceid": "DEV9"}
    result = mygate_api.validate_visitor(
        replyto="https://ack.mygate.in/validate",
        notification_id="NID",
        validationid=" VID ",
        valstatus="A",
        flat_id="FLATE",
        auth=auth,
    )

    assert seen["url"] == "https://ack.mygate.in/validate"
    assert all(seen["headers"][key] for key in (
        "access-key", "user-id", "deviceid", "app-client", "app-version", "user-agent"))
    assert seen["json"] == {
        "action_screen": "FULL_SCREEN_NOTIFICATION",
        "device_number": "DEV9",
        "network_type": "wifi",
        "notification_id": "NID",
        "userid": "1000000",
        "flatid": "FLATE",
        "validationid": "VID",
        "valstatus": "A",
    }
    assert result["ok"] is True
