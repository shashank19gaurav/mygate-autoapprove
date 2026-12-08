"""Tests for bridge/env.py load_dotenv. Uses tmp_path only; never creates
a real .env in the repo root."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge.env import load_dotenv


def _write(tmp_path, text):
    p = tmp_path / ".env"
    p.write_text(text)
    return p


def test_parses_basic_and_ignores_comments(tmp_path, monkeypatch):
    monkeypatch.delenv("MYGATE_ARMED", raising=False)
    monkeypatch.delenv("BRIDGE_TOKEN", raising=False)
    p = _write(tmp_path, "# comment\n\nMYGATE_ARMED=1\nBRIDGE_TOKEN=secret123\n# end\n")
    loaded = load_dotenv(p)
    assert loaded == p
    assert os.environ["MYGATE_ARMED"] == "1"
    assert os.environ["BRIDGE_TOKEN"] == "secret123"


def test_strips_matching_quotes(tmp_path, monkeypatch):
    monkeypatch.delenv("A", raising=False)
    monkeypatch.delenv("B", raising=False)
    monkeypatch.delenv("C", raising=False)
    p = _write(tmp_path, "A='single'\nB=\"double\"\nC=unquoted\n")
    load_dotenv(p)
    assert os.environ["A"] == "single"
    assert os.environ["B"] == "double"
    assert os.environ["C"] == "unquoted"


def test_export_prefix_and_whitespace(tmp_path, monkeypatch):
    monkeypatch.delenv("MYGATE_ARMED", raising=False)
    p = _write(tmp_path, "export MYGATE_ARMED = 1\n")
    load_dotenv(p)
    assert os.environ["MYGATE_ARMED"] == "1"


def test_never_overrides_existing(tmp_path, monkeypatch):
    monkeypatch.setenv("MYGATE_ARMED", "0")
    p = _write(tmp_path, "MYGATE_ARMED=1\n")
    load_dotenv(p)
    assert os.environ["MYGATE_ARMED"] == "0"


def test_missing_file_returns_none(tmp_path):
    assert load_dotenv(tmp_path / "nope.env") is None


def test_no_dotenv_created_in_repo():
    repo_root = Path(__file__).resolve().parent.parent
    assert not (repo_root / ".env").exists()
