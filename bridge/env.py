"""Tiny stdlib .env loader for the repo root.

The bridge, listener and watchdog all read configuration from the process
environment. This loader lets a repo-root ``.env`` file (copied from
``.env.example``) supply those values without systemd ``EnvironmentFile=``
or a manual ``export``. It never overrides a variable that is already set
in the environment, so an inline ``MYGATE_ARMED=1 ... uvicorn ...`` (or
any exported variable) always wins over the file.
"""
from __future__ import annotations

import os
from pathlib import Path


def load_dotenv(path=None) -> Path | None:
    """Load KEY=VALUE pairs from a .env file into os.environ.

    Defaults to ``<repo-root>/.env`` (repo root is the parent of this
    ``bridge/`` package). Returns the path loaded, or None if the file
    does not exist.

    Parsing rules:
      - blank lines and lines starting with ``#`` are ignored
      - an optional ``export `` prefix is stripped
      - ``KEY=VALUE`` with optional surrounding whitespace
      - matching single or double quotes around VALUE are removed
      - existing os.environ keys are never overridden
    """
    if path is None:
        path = Path(__file__).resolve().parent.parent / ".env"
    else:
        path = Path(path)
    if not path.is_file():
        return None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].lstrip()
        if "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key not in os.environ:
            os.environ[key] = value
    return path
