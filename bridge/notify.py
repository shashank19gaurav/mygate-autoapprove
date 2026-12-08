"""Optional notification sender.

Sends alert text to a `hermes-notify`-compatible binary (see README for the
expected CLI: `<bin> -l <level> --no-media -` with the body on stdin).

Configuration (environment, read dynamically so tests can override):
  - NOTIFY_ENABLED: "0"/"false"/"no"/"off"/"" disables notifications. When
    unset, notifications are enabled only if a notifier is resolvable on
    PATH (auto-detect). Set to "1" to force enable via NOTIFY_BIN or PATH.
  - NOTIFY_BIN: explicit path or name of the notifier binary. When unset,
    falls back to `hermes-notify` on PATH.

Missing binary or disabled notifications are a clean no-op: `send()` returns
(0, b"") and logs a single warning per process instead of raising. Alert
delivery must never crash the caller.

Shared by bridge/app.py, fcm-direct/fcm_listener.py and scripts/watchdog.py.
Stdlib only: the FCM listener runs from the same venv without bridge deps.
"""
from __future__ import annotations

import contextlib
import logging
import os
import shutil
import signal
import subprocess
from typing import Callable

log = logging.getLogger("mygate.notify")

try:  # preloaded for the fork-safe preexec hook; never import post-fork
    import ctypes as _ctypes

    _LIBC = _ctypes.CDLL("libc.so.6", use_errno=True)
except Exception:  # non-Linux: hooks become no-ops
    _LIBC = None

DEFAULT_BIN = "hermes-notify"

_DISABLED = ("0", "false", "no", "off", "")

_logged_disabled = False


def _resolve_bin(explicit: str | None = None) -> str:
    """Resolve the notifier binary name/path (NOTIFY_BIN env, else PATH)."""
    if explicit:
        return explicit
    env = os.environ.get("NOTIFY_BIN", "").strip()
    if env:
        return env
    return shutil.which(DEFAULT_BIN) or DEFAULT_BIN


def _is_enabled() -> bool:
    """True when notifications are enabled.

    NOTIFY_ENABLED explicitly set to a truthy value ("1"/"true"/"yes"/"on")
    forces enable. An explicit disable value always disables. When unset,
    auto-detect: enabled only if `hermes-notify` is resolvable on PATH.
    """
    raw = os.environ.get("NOTIFY_ENABLED")
    if raw is not None:
        return raw.strip().lower() not in _DISABLED
    return shutil.which(DEFAULT_BIN) is not None


# Back-compat module attr used by bridge/app.py, fcm_listener.py and watchdog.py
NOTIFY_BIN = _resolve_bin()
NOTIFY_ENABLED = _is_enabled()


def _nowarn_disabled() -> None:
    global _logged_disabled
    if not _logged_disabled:
        log.warning("notifications disabled (NOTIFY_ENABLED off or no hermes-notify on PATH); alert skipped")
        _logged_disabled = True


def _make_die_with_parent(expected_ppid: int):
    """preexec hook: SIGKILL this child if its parent dies.

    ctypes/libc are loaded at MODULE level: importing inside a preexec_fn in a
    multithreaded process can deadlock the forked child on the import lock.
    The hook body only calls already-loaded functions.
    """

    def hook() -> None:
        try:
            if _LIBC is not None:
                _LIBC.prctl(1, 9)  # PR_SET_PDEATHSIG = 1, SIGKILL = 9
            if os.getppid() != expected_ppid:
                os._exit(1)
        except Exception:
            pass

    return hook


def _kill_group(p: subprocess.Popen) -> None:
    # the notifier's bws child must not outlive it
    with contextlib.suppress(OSError):
        os.killpg(p.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        p.wait(timeout=1.0)


def send(text: str, level: str = "alert", timeout: float = 75.0, *,
         bin: str | None = None,
         on_spawn: Callable[[subprocess.Popen], None] | None = None,
         ) -> tuple[int | None, bytes]:
    """Pipe `text` to hermes-notify and block until it exits or `timeout`.

    The body goes on stdin (it can start with '-'); `--no-media` because alert
    text carries untrusted MyGate-supplied names. Returns (returncode, stderr);
    returncode is None when the timeout killed the notifier's process group.

    Notifications are optional. When disabled via NOTIFY_ENABLED, or when the
    binary is missing, this is a clean no-op: it returns (0, b"") and never
    raises for those cases. `on_spawn(proc)` runs right after the spawn, for
    callers that track in-flight notifiers; if it raises, the group is killed
    and the exception propagates.
    """
    # When an explicit `bin` is passed (e.g. tests or watchdog overrides),
    # honor only the global kill switch, not PATH auto-detection: the caller
    # gave us an explicit binary to run. When no explicit bin is given and
    # notifications are disabled or unresolvable, no-op.
    if not _is_enabled() and os.environ.get("NOTIFY_ENABLED") is not None:
        _nowarn_disabled()
        return 0, b""
    if bin is None and not _is_enabled():
        _nowarn_disabled()
        return 0, b""
    # Encode BEFORE spawning: a surrogate (e.g. a visitor name containing
    # \ud800) must not raise after the child exists. Binary pipes: a text-mode
    # pipe raises on non-UTF-8 locales after the child exists.
    payload = text.encode("utf-8", "replace")
    proc_bin = bin or _resolve_bin()
    # Missing binary must not raise: check resolvability before spawn so a
    # NOTIFY_BIN pointing at a nonexistent path is a no-op, not an OSError.
    if not _binary_resolvable(proc_bin):
        _nowarn_disabled()
        return 0, b""
    p = subprocess.Popen(
        [proc_bin, "-l", level, "--no-media", "-"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,  # own group: killpg reaps the bws child too
        preexec_fn=_make_die_with_parent(os.getpid()),
    )
    if on_spawn is not None:
        try:
            on_spawn(p)
        except BaseException:
            _kill_group(p)
            raise
    try:
        _, err = p.communicate(payload, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(p)
        return None, b""
    except BaseException:
        _kill_group(p)
        raise
    return p.returncode, err or b""


def _binary_resolvable(b: str) -> bool:
    """True if `b` is an executable file or resolves on PATH."""
    if "/" in b or os.sep in b:
        return os.path.isfile(b) and os.access(b, os.X_OK)
    return shutil.which(b) is not None
