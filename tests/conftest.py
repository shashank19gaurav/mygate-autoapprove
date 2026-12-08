"""Test-only state paths for MyGate bridge suites."""

import pytest


@pytest.fixture(autouse=True)
def temp_mygate_data(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"

    from bridge import app as bridge_app

    monkeypatch.setattr(bridge_app, "DATA_DIR", data_dir)
    monkeypatch.setattr(bridge_app, "AUDIT_PATH", data_dir / "audit.jsonl")
