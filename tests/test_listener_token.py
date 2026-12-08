"""BRIDGE_TOKEN header on /trigger from fcm_listener._fire_trigger.
No network: urllib.request.urlopen is monkeypatched."""
import importlib.util
import os
import sys
from pathlib import Path

import pytest

FCM = Path(__file__).resolve().parent.parent / "fcm-direct" / "fcm_listener.py"


def _load():
    spec = importlib.util.spec_from_file_location("fcm_listener_under_test", FCM)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_fire_trigger_sends_bearer_when_set(monkeypatch):
    monkeypatch.setenv("BRIDGE_TOKEN", "test-bridge-token-123")
    mod = _load()
    captured = {}

    class FakeResp:
        status = 202
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self, n=-1): return b"{}"

    def fake_urlopen(req, timeout=None):
        captured["headers"] = dict(req.header_items())
        captured["url"] = req.full_url
        return FakeResp()

    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)
    mod._fire_trigger({"title": "t", "body": "b", "MESSAGE_TYPE": "VALIDATEVISITOR"}, "pid1")
    headers = {k.lower(): v for k, v in captured["headers"].items()}
    assert headers.get("authorization") == "Bearer test-bridge-token-123"


def test_fire_trigger_no_bearer_when_unset(monkeypatch):
    monkeypatch.delenv("BRIDGE_TOKEN", raising=False)
    mod = _load()
    captured = {}

    class FakeResp:
        status = 202
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self, n=-1): return b"{}"

    def fake_urlopen(req, timeout=None):
        captured["headers"] = dict(req.header_items())
        return FakeResp()

    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)
    mod._fire_trigger({"title": "t", "body": "b", "MESSAGE_TYPE": "VALIDATEVISITOR"}, "pid2")
    headers = {k.lower(): v for k, v in captured["headers"].items()}
    assert "authorization" not in headers
