"""Limits what the telemetry tools can see to the current incident.

Evaluation trials run minutes apart, but the tools look back up to 15 minutes
by default, so the agent would read error lines and slow traces left by the
*previous* trial's fault and mistake them for the current one. An alert-driven
investigation therefore gets a window that starts shortly before its first
alert fired (`settings.evidence_lead_seconds`); logs, traces and PromQL range
selectors are clamped to it. Investigations without a window (manual
`/investigate`) are unrestricted.

The window is a context variable set around the investigation, so tool
signatures and the model's view of them are unchanged.
"""

import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime

from agent_service.config import settings

_not_before: ContextVar[float | None] = ContextVar("evidence_not_before", default=None)

_MIN_WINDOW_SECONDS = 30.0
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

# `[15m]`, `[15m:1m]` (subquery), each optionally followed by `offset 10m`.
_RANGE = re.compile(r"\[(\d+)([smhdw])((?::\d*[smhdw]?)?)\](?:(\s+offset\s+)(\d+)([smhdw]))?")


@contextmanager
def evidence_window(not_before: datetime | None) -> Iterator[None]:
    start = not_before.timestamp() if (not_before and settings.evidence_window_enabled) else None
    token = _not_before.set(start)
    try:
        yield
    finally:
        _not_before.reset(token)


def window_seconds(requested: float, now: float | None = None) -> float:
    """`requested` seconds of lookback, shortened so it does not reach back past the window start."""
    start = _not_before.get()
    if start is None:
        return requested
    elapsed = (now if now is not None else time.time()) - start
    return min(requested, max(elapsed, _MIN_WINDOW_SECONDS))


def clamp_promql(promql: str, now: float | None = None) -> str:
    """Shortens range selectors (and `offset`s) so the query cannot read data from before the window.

    Only plain single-unit durations (`15m`, `90s`) are rewritten; a compound one
    such as `1h30m` is left alone."""
    start = _not_before.get()
    if start is None:
        return promql
    elapsed = max((now if now is not None else time.time()) - start, _MIN_WINDOW_SECONDS)

    def shrink(match: re.Match) -> str:
        count, unit, subquery_step, offset_kw, offset_count, offset_unit = match.groups()
        span = min(int(count) * _UNIT_SECONDS[unit], elapsed)
        text = f"[{int(span)}s{subquery_step}]"
        if offset_kw:
            room = max(elapsed - span, 0)  # how far the window can be pushed back and still be inside it
            offset = min(int(offset_count) * _UNIT_SECONDS[offset_unit], room)
            if offset > 0:
                text += f"{offset_kw}{int(offset)}s"
        return text

    return _RANGE.sub(shrink, promql)
