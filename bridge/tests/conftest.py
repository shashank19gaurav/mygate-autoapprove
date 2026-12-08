"""Shared pytest fixtures for the v5 MyGate bridge test suite.

v5 is intentionally tiny - most fixtures from v4 (autoapprove kill switch,
policy state dirs, mock actuator chain) are gone with the modules that needed
them. What remains is a single fake httpx.AsyncClient that lets us drive the
listener -> /trigger -> list -> approve loop without ever touching the network.
"""
from __future__ import annotations

import json

import pytest


@pytest.fixture
def fake_auth(tmp_path, monkeypatch):
    """Write a minimal .mygate_auth.json into tmp and point the bridge at it."""
    auth = {
        "host": "https://app.mygate.in",
        "user_id": "1000000",
        "deviceid": "test-deviceid",
        "gcmid": "test-gcmid",
        "access_key": "test-access-key",
        "active_flatid": "test-flatid",
        "active_flatname": "A-101",
        "societyid": "test-societyid",
        "societyname": "Test Society",
        "blockname": "Block A",
        "app_version": "7.25.3",
        "app_client": "N",
        "user_agent": "okhttp/4.12.0",
    }
    p = tmp_path / ".mygate_auth.json"
    p.write_text(json.dumps(auth))
    monkeypatch.setenv("MYGATE_AUTH_PATH", str(p))
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    # The trigger flow consults the provider allowlist (bridge/policy.py); without
    # an enabled autoapprove.json the policy fails CLOSED (notify-only) and nothing
    # is ever approved. Write a permissive allowlist covering the test providers so
    # these core list->approve tests actually exercise the approve path.
    (data_dir / "autoapprove.json").write_text(json.dumps({
        "enabled": True, "mode": "permissive",
        "partners": ["zepto", "swiggy", "urban company", "amazon", "blinkit"],
    }))
    # The policy is a module-level singleton cached across tests - reset it so it
    # re-reads our per-test allowlist instead of a stale path.
    import bridge.policy as _pol
    _pol._POLICY_SINGLETON = None
    monkeypatch.setenv("MYGATE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MYGATE_ARMED", "1")
    monkeypatch.setenv("MYGATE_DEBOUNCE_MS", "0")        # no debounce in tests
    monkeypatch.setenv("MYGATE_EMPTY_RETRY_S", "0")      # no race-retry sleep
    return auth
