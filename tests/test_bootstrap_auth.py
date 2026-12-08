"""Mocked tests for scripts/bootstrap_auth.py. No network calls."""

import json
import os
import stat
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import bootstrap_auth as ba  # noqa: E402


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class FakeClient:
    """httpx.Client stand-in serving responses queued per URL substring."""

    def __init__(self, routes):
        self.routes = routes  # list of (substring, FakeResponse | exception)
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, headers=None):
        self.calls.append({"url": url, "json": json, "headers": headers})
        for needle, resp in self.routes:
            if needle in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        raise AssertionError(f"unexpected URL: {url}")


def client_for(monkeypatch, routes):
    fake = FakeClient(routes)

    def factory(*args, **kwargs):
        return fake

    monkeypatch.setattr(ba.httpx, "Client", factory)
    return fake


LOGIN_OK = {
    "es": "0", "message": "success", "api_key": "secret-key",
    "userid": "user-123", "flatid": "flat-login", "flatname": "A-101",
    "societyid": "soc-1", "societyname": "Test Society",
    "buildingname": "Block A",
}

FLAT_A = {"flatid": "flat-a", "flatname": "A-101", "societyid": "soc-1",
          "societyname": "Test Society", "buildingname": "Block A"}
FLAT_B = {"flatid": "flat-b", "flatname": "B-202", "societyid": "soc-2",
          "societyname": "Test Society", "buildingname": "Block B"}


def info_payload(activeflat="flat-a", flats=(FLAT_A,)):
    # activeflat may be None (missing-field case)
    return {
        "es": "0", "message": "success", "activeflat": activeflat,
        "flats": list(flats), "societyid": "soc-1",
        "societyname": "Test Society", "buildingname": "Block A",
    }


SUCCESS_ROUTES = [
    ("user/validate", FakeResponse(200, {"es": "0", "is_existing_user": True})),
    ("auth/v2/login", FakeResponse(200, LOGIN_OK)),
    ("user/v3/info", FakeResponse(200, info_payload())),
]


def run_main(monkeypatch, argv, routes):
    client_for(monkeypatch, routes)
    return ba.main(argv), ba


def test_check_exits_zero_without_phone(monkeypatch, capsys):
    rc = ba.main(["--check"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Planned MyGate auth bootstrap flow" in out
    assert "validate" in out and "login" in out and "user/v3/info" in out


def test_check_makes_no_network(monkeypatch, capsys):
    class Boom:
        def __init__(self, *a, **k):
            raise AssertionError("network attempted during --check")

    monkeypatch.setattr(ba.httpx, "Client", Boom)
    assert ba.main(["--check"]) == 0


def test_missing_phone_is_error():
    assert ba.main([]) == 2
    assert ba.main(["--otp", "123456"]) == 2


def test_successful_login_writes_profile(tmp_path, monkeypatch, capsys):
    out = tmp_path / "auth.json"
    rc, _ = run_main(monkeypatch, [
        "--phone", "9876543210", "--otp", "123456",
        "--device-id", "dev-1", "--out", str(out),
    ], SUCCESS_ROUTES)
    assert rc == 0
    profile = json.loads(out.read_text())
    assert profile["access_key"] == "secret-key"
    assert profile["user_id"] == "user-123"
    assert profile["deviceid"] == "dev-1"
    assert profile["active_flatid"] == "flat-a"
    assert profile["active_flatname"] == "A-101"
    assert profile["societyid"] == "soc-1"
    assert profile["societyname"] == "Test Society"
    assert profile["blockname"] == "Block A"
    assert profile["app_version"] == "7.25.3"
    assert profile["app_client"] == "N"
    assert profile["user_agent"] == "okhttp/4.12.0"
    assert profile["host"] == "https://app.mygate.in"
    printed = capsys.readouterr().out
    assert "secret-key" not in printed
    assert "123456" not in printed
    assert "98***10" in printed  # masked phone


def test_validate_triggers_otp_prompt(tmp_path, monkeypatch):
    out = tmp_path / "auth.json"
    monkeypatch.setattr("builtins.input", lambda prompt="": "654321")
    rc, _ = run_main(monkeypatch, [
        "--phone", "9876543210", "--device-id", "dev-1", "--out", str(out),
    ], SUCCESS_ROUTES)
    assert rc == 0
    assert json.loads(out.read_text())["user_id"] == "user-123"


def test_validate_not_existing_user_message(monkeypatch, capsys):
    routes = [("user/validate",
               FakeResponse(200, {"es": "0", "is_existing_user": False}))]
    rc, _ = run_main(monkeypatch, ["--phone", "9876543210"], routes)
    assert rc == 2
    assert "did not trigger an OTP" in capsys.readouterr().out


def test_nonzero_es_login(monkeypatch, capsys):
    routes = [
        ("user/validate",
         FakeResponse(200, {"es": "0", "is_existing_user": True})),
        ("auth/v2/login",
         FakeResponse(200, {"es": "1", "message": "invalid otp"})),
    ]
    rc, _ = run_main(monkeypatch, ["--phone", "9876543210", "--otp", "000000"],
                     routes)
    assert rc == 1
    assert "login failed" in capsys.readouterr().err


def test_non_200_login(monkeypatch, capsys):
    routes = [
        ("user/validate",
         FakeResponse(200, {"es": "0", "is_existing_user": True})),
        ("auth/v2/login", FakeResponse(500, {})),
    ]
    rc, _ = run_main(monkeypatch, ["--phone", "9876543210", "--otp", "123456"],
                     routes)
    assert rc == 1
    assert "HTTP 500" in capsys.readouterr().err


def test_network_error(monkeypatch, capsys):
    import httpx
    routes = [("user/validate", httpx.ConnectError("down"))]
    rc, _ = run_main(monkeypatch, ["--phone", "9876543210"], routes)
    assert rc == 1
    assert "network error" in capsys.readouterr().err


def test_missing_login_fields(monkeypatch, capsys):
    login = dict(LOGIN_OK)
    del login["api_key"]
    routes = [
        ("user/validate",
         FakeResponse(200, {"es": "0", "is_existing_user": True})),
        ("auth/v2/login", FakeResponse(200, login)),
        ("user/v3/info", FakeResponse(200, info_payload())),
    ]
    rc, _ = run_main(monkeypatch, ["--phone", "9876543210", "--otp", "123456"],
                     routes)
    assert rc == 1
    assert "api_key" in capsys.readouterr().err


def test_missing_flat_fields(monkeypatch, capsys, tmp_path):
    out = tmp_path / "auth.json"
    routes = [
        ("user/validate",
         FakeResponse(200, {"es": "0", "is_existing_user": True})),
        ("auth/v2/login", FakeResponse(200, LOGIN_OK)),
        ("user/v3/info", FakeResponse(200, info_payload(activeflat=None,
                                                        flats=()))),
    ]
    rc, _ = run_main(monkeypatch, ["--phone", "9876543210", "--otp", "123456",
                                   "--out", str(out)], routes)
    # login fallback flatid is present, so this succeeds via login fields
    assert rc == 0


def test_multiple_flats_prompts(tmp_path, monkeypatch):
    out = tmp_path / "auth.json"
    monkeypatch.setattr("builtins.input", lambda prompt="": "2")
    routes = [
        ("user/validate",
         FakeResponse(200, {"es": "0", "is_existing_user": True})),
        ("auth/v2/login", FakeResponse(200, LOGIN_OK)),
        ("user/v3/info", FakeResponse(200, info_payload(
            activeflat=None, flats=(FLAT_A, FLAT_B)))),
    ]
    rc, _ = run_main(monkeypatch, [
        "--phone", "9876543210", "--otp", "123456",
        "--device-id", "dev-1", "--out", str(out),
    ], routes)
    assert rc == 0
    profile = json.loads(out.read_text())
    assert profile["active_flatid"] == "flat-b"
    assert profile["active_flatname"] == "B-202"


def test_multiple_flats_bad_selection(monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda prompt="": "9")
    routes = [
        ("user/validate",
         FakeResponse(200, {"es": "0", "is_existing_user": True})),
        ("auth/v2/login", FakeResponse(200, LOGIN_OK)),
        ("user/v3/info", FakeResponse(200, info_payload(
            activeflat=None, flats=(FLAT_A, FLAT_B)))),
    ]
    rc, _ = run_main(monkeypatch, ["--phone", "9876543210", "--otp", "123456"],
                     routes)
    assert rc == 1
    assert "out of range" in capsys.readouterr().err


def test_output_file_chmod_600(tmp_path, monkeypatch):
    out = tmp_path / "auth.json"
    rc, _ = run_main(monkeypatch, [
        "--phone", "9876543210", "--otp", "123456",
        "--device-id", "dev-1", "--out", str(out),
    ], SUCCESS_ROUTES)
    assert rc == 0
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600


def test_atomic_write_no_leftover(tmp_path):
    out = tmp_path / "auth.json"
    ba.write_profile(out, {"a": 1})
    assert json.loads(out.read_text()) == {"a": 1}
    assert list(tmp_path.glob(".mygate_auth.*")) == []


def test_request_shapes(monkeypatch, tmp_path):
    fake = client_for(monkeypatch, SUCCESS_ROUTES)
    out = tmp_path / "auth.json"
    # With --otp given, validate is skipped per spec; only login + info run.
    ba.main(["--phone", "9876543210", "--otp", "123456", "--out", str(out)])
    by_url = {c["url"]: c for c in fake.calls}
    assert "https://app.mygate.in/auth/v2/user/validate" not in by_url
    login = by_url["https://app.mygate.in/auth/v2/login"]
    assert login["json"]["username"] == "9876543210"
    assert login["json"]["version"] == 3
    assert login["json"]["type"] == "N"
    assert login["json"]["osversion"] == 33
    assert login["json"]["model"] == "mygate-autoapprove"
    assert login["json"]["appversion"] == "7.25.3"
    info = by_url["https://app.mygate.in/user/v3/info"]
    assert info["headers"]["access-key"] == "secret-key"
    assert info["headers"]["user-id"] == "user-123"
    assert info["headers"]["app-client"] == "N"
    assert info["headers"]["app-version"] == "7.25.3"
    assert info["json"]["userid"] == "user-123"
