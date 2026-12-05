"""Which detector(s) may start investigations right now.

Kept apart from both detectors so the webhook handler (investigations.py) and
the polling detector (detector.py) can each read it without importing the other.
Switchable at runtime — the evaluation runner flips it between runs — so it is
process state, initialised from `settings.detector_mode`.
"""

import threading
from collections.abc import Callable

from agent_service.config import settings

MODES = ("rules", "polling", "both")

_lock = threading.Lock()
_mode: str = settings.detector_mode
_listeners: list[Callable[[str], None]] = []


def get() -> str:
    return _mode


def set_mode(mode: str) -> str:
    global _mode
    if mode not in MODES:
        raise ValueError(f"unknown detector mode {mode!r}; use one of {MODES}")
    with _lock:
        changed = mode != _mode
        _mode = mode
    if changed:
        for listener in _listeners:
            listener(mode)
    return mode


def on_change(listener: Callable[[str], None]) -> None:
    _listeners.append(listener)


def rules_enabled() -> bool:
    return _mode in ("rules", "both")


def polling_enabled() -> bool:
    return _mode in ("polling", "both")
