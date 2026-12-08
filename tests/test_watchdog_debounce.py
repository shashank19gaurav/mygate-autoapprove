"""Watchdog debounce + transport tests (isolated pytest form).

The original file ran as a module-level script: it reassigned w.send_telegram
globally at import time and never restored it, polluting the whole suite.
Everything is scoped through fixtures now.
"""
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import watchdog as w


def _mk(name, ok, unrecoverable=False, fixed=False, detail="x"):
    return w.Probe(name, ok, detail, fixed=fixed, unrecoverable=unrecoverable)


def _report(probes):
    r = w.TickReport()
    r.probes = probes
    return r


@pytest.fixture
def sent(monkeypatch, tmp_path):
    """Isolate state files and capture alerts instead of sending."""
    monkeypatch.setattr(w, "FAIL_STREAK", tmp_path / "fail_streak.json")
    monkeypatch.setattr(w, "LAST_ALERT", tmp_path / "last_alert.json")
    out = []
    monkeypatch.setattr(w, "send_telegram", lambda text: (out.append(text), True)[1])
    return out


def test_transient_blip_stays_silent(sent):
    w.maybe_alert(_report([
        _mk("bridge", True),
        _mk("container", False, unrecoverable=True, detail="STOPPED, restart failed"),
        _mk("adb", False, unrecoverable=True, detail="reconnect failed"),
    ]))
    assert len(sent) == 0, "alerted on first failing tick"
    w.maybe_alert(_report([
        _mk("bridge", True), _mk("container", True, fixed=True), _mk("adb", True, fixed=True),
    ]))
    assert len(sent) == 0, "alerted after recovery"


def test_persistent_outage_pages_once(sent):
    probes = [ _mk("bridge", True),
               _mk("container", False, unrecoverable=True, detail="STOPPED, restart failed") ]
    w.maybe_alert(_report(list(probes)))          # tick 1: debounce
    assert len(sent) == 0
    w.maybe_alert(_report(list(probes)))          # tick 2: persistent -> page
    assert len(sent) == 1, f"expected 1 alert, got {len(sent)}"
    assert "container" in sent[0] and "2 ticks" in sent[0]
    w.maybe_alert(_report(list(probes)))          # tick 3: cooldown
    assert len(sent) == 1


def test_heartbeat_pages_immediately(sent):
    w.maybe_alert(_report([
        _mk("bridge", True),
        _mk("heartbeat", False, unrecoverable=True, detail="no trigger in 40h"),
    ]))
    assert len(sent) == 1, "heartbeat should page immediately"


def test_failed_delivery_does_not_reserve_cooldown(monkeypatch, tmp_path):
    monkeypatch.setattr(w, "FAIL_STREAK", tmp_path / "fail_streak.json")
    monkeypatch.setattr(w, "LAST_ALERT", tmp_path / "last_alert.json")
    attempts = []
    monkeypatch.setattr(w, "send_telegram", lambda text: (attempts.append(text), False)[1])
    probes = [_mk("container", False, unrecoverable=True, detail="down")]
    for _ in range(3):
        w.maybe_alert(_report(list(probes)))
    # delivery failed on every attempt, so no cooldown reservation survives and
    # each failing tick retries: 2 alert attempts (streak threshold) + 1 more
    assert len(attempts) == 2, f"expected 2 delivery attempts, got {len(attempts)}"
    assert w._load_alert_state() == {}, "failed delivery must not leave a reservation"


def test_send_telegram_missing_binary(monkeypatch):
    monkeypatch.setattr(w, "NOTIFY_BIN", "/nonexistent/notify")
    assert w.send_telegram("x") is False


def test_send_telegram_timeout_kills_group(monkeypatch):
    class FakeP:
        pid = 424242
        returncode = -9

        def communicate(self, *a, **k):
            raise subprocess.TimeoutExpired("x", 1)

        def wait(self, timeout=None):
            return -9

    monkeypatch.setattr(w, "NOTIFY_BIN", "/bin/true")
    monkeypatch.setattr(w.subprocess, "Popen", lambda *a, **k: FakeP())
    killed = []
    monkeypatch.setattr(w.os, "killpg", lambda pid, sig: killed.append(pid))
    assert w.send_telegram("x") is False
    assert killed == [424242], "timeout must killpg the notifier group"
