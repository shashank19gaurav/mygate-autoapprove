"""Tests for the watchdog heartbeat probe - serverless-primary liveness.

Regression guard for the 2026-06-19 false alarm: after Waydroid was
decommissioned, the serverless listener only fires /trigger on APPROVAL pushes,
so a quiet-delivery period (no triggers) must NOT alarm as long as the FCM wake
path is provably alive (recent push hits). Only a genuinely silent receive chain
(no FCM push AND no trigger beyond the window) should alarm.
"""
import json
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import watchdog  # noqa: E402


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(watchdog, "REPO", tmp_path)
    monkeypatch.setattr(watchdog, "QUIET_ALERT_HOURS", 36)
    return tmp_path


def _write_push(repo: Path, epoch: float):
    rec = {"ts": "x", "epoch": epoch, "persistent_id": "p",
           "notification": {"data": {"MESSAGE_TYPE": "CHECKINORCHECKOUTDAILYHELP"}}}
    (repo / "data" / "fcm_push_hits.jsonl").open("a").write(json.dumps(rec) + "\n")


def _write_audit(repo: Path, evt: str, ts: float):
    (repo / "data" / "audit.jsonl").open("a").write(
        json.dumps({"ts": ts, "evt": evt}) + "\n")


def test_recent_fcm_push_keeps_heartbeat_ok_with_no_triggers(repo):
    # The exact false-alarm scenario: no /trigger for 40h, but FCM pushes fresh.
    _write_push(repo, time.time() - 0.3 * 3600)       # push 18 min ago
    _write_audit(repo, "noop", time.time() - 40 * 3600)  # last trigger 40h ago
    p = watchdog.probe_heartbeat(armed=True)
    assert p.ok is True
    assert "wake path alive" in p.detail


def test_recent_trigger_keeps_heartbeat_ok_even_without_push_file(repo):
    _write_audit(repo, "approved", time.time() - 2 * 3600)
    p = watchdog.probe_heartbeat(armed=True)
    assert p.ok is True
    assert "last trigger" in p.detail


def test_alarms_only_when_both_silent(repo):
    # FCM push AND trigger both older than the window → genuine outage.
    _write_push(repo, time.time() - 40 * 3600)
    _write_audit(repo, "noop", time.time() - 40 * 3600)
    p = watchdog.probe_heartbeat(armed=True)
    assert p.ok is False
    assert "SILENT" in p.detail


def test_disarmed_never_alarms(repo):
    p = watchdog.probe_heartbeat(armed=False)
    assert p.ok is True


def test_no_data_yet_is_flagged(repo):
    # Nothing recorded at all - can't prove liveness.
    p = watchdog.probe_heartbeat(armed=True)
    assert p.ok is False
