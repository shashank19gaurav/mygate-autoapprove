"""bridge.notify.send against a fake `hermes-notify` found on PATH."""
from __future__ import annotations

import os
import sys
import time

import pytest

from bridge import notify

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX sh fake")


def _fake(tmp_path, monkeypatch, body: str) -> None:
    fake = tmp_path / "hermes-notify"
    fake.write_text("#!/bin/sh\n" + body)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")


def test_send_passes_argv_and_stdin(tmp_path, monkeypatch):
    out = tmp_path / "out"
    _fake(tmp_path, monkeypatch,
          f'printf "%s\\n" "$@" > {out}.argv\ncat > {out}.stdin\necho oops >&2\nexit 3\n')
    rc, err = notify.send("-x name \ud800 end", "warn", 10, bin="hermes-notify")
    assert rc == 3 and err.strip() == b"oops"
    assert (tmp_path / "out.argv").read_text().splitlines() == ["-l", "warn", "--no-media", "-"]
    assert (tmp_path / "out.stdin").read_bytes() == "-x name ? end".encode()


def test_send_timeout_kills_notifier(tmp_path, monkeypatch):
    _fake(tmp_path, monkeypatch, "sleep 30\n")
    t0 = time.monotonic()
    rc, err = notify.send("x", "alert", 0.5, bin="hermes-notify")
    assert rc is None and err == b""
    assert time.monotonic() - t0 < 5
