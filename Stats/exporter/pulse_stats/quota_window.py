"""One rule for whether a quota window reading counts as current.

The query (``query.py``) and the App (``QuotaWindowRule`` in
``PulseStats/Core/PanelViewModels.swift``) both judge with this rule, and both
test suites assert the same table, ``tests/fixtures/quota-window-cases.json``.
A reading is ``current``, ``unknown`` (missing, invalid or outside its window),
``stale`` (a valid reading past its own validity) or ``not_applicable`` (the
subscription has no such window, or the provider suspended it). A reading the
publisher withheld as ``quota_reading_stale`` stays stale.
"""
from __future__ import annotations

from datetime import datetime
import math
import re
from typing import Any

CURRENT, UNKNOWN, STALE, NOT_APPLICABLE = 'current', 'unknown', 'stale', 'not_applicable'
FUTURE_TOLERANCE_SECONDS = 60
PERIOD_START_TOLERANCE_SECONDS = 60
WEEK_SECONDS = 7 * 24 * 3600
FIVE_HOUR_SECONDS = 5 * 3600
# No provider window resets further ahead than this; a later reset is not a reading.
MAX_RESET_AHEAD_SECONDS = 8 * 24 * 3600
SCALE_TOP = {'percent': 100, 'fraction': 1}


def number(value: Any) -> int | float | None:
    """A finite real, else None. Booleans and numeric strings are not numbers;
    an integer is compared as an integer, so a huge one never overflows."""
    if type(value) is int:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return None


# RFC 3339 internet time, the only form the App's ISO8601DateFormatter accepts.
_INTERNET_TIME = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)')


def instant(value: Any) -> datetime | None:
    """An RFC 3339 timestamp with a time zone, else None."""
    if not isinstance(value, str) or not _INTERNET_TIME.fullmatch(value):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def judge(now: datetime, *, value: Any, status: str = 'available', reason: str | None = None,
          observed_at: Any = None, resets_at: Any = None, period_start: Any = None,
          window_seconds: int | None = None, max_age_seconds: int | None = None,
          scale: str = 'percent', disabled: Any = None, applicable: bool = True) -> tuple[str, str | None]:
    """(state, reason) of one window reading at ``now``; reason is None only when current.

    ``window_seconds`` bounds the window: with a reset time the reading must be
    taken after ``resets_at - window_seconds`` (or ``period_start`` when the
    provider names it); without one it is current while younger than the
    window. None means the reset came from the same read, so no start check.
    """
    if not applicable:
        return NOT_APPLICABLE, 'window_not_applicable'
    if disabled is True:
        return NOT_APPLICABLE, 'window_disabled'
    if disabled is not None and disabled is not False:
        return UNKNOWN, 'invalid_quota_window'
    if status != 'available' or value is None:
        # The publisher already judged the reading expired; it stays 待更新, not unknown.
        if reason == 'quota_reading_stale':
            return STALE, reason
        return UNKNOWN, reason or 'quota_source_unavailable'
    figure = number(value)
    if figure is None or not 0 <= figure <= SCALE_TOP[scale]:
        return UNKNOWN, 'invalid_quota_value'
    if observed_at is None:
        return UNKNOWN, 'quota_time_missing'
    stamp = instant(observed_at)
    if stamp is None:
        return UNKNOWN, 'invalid_quota_time'
    current, seen = now.timestamp(), stamp.timestamp()
    if seen > current + FUTURE_TOLERANCE_SECONDS:
        return UNKNOWN, 'quota_from_future'
    if resets_at is not None:
        reset = number(resets_at)
        if reset is None or reset <= 0 or reset > current + MAX_RESET_AHEAD_SECONDS:
            return UNKNOWN, 'invalid_quota_window'
        if reset <= current:
            return UNKNOWN, 'quota_window_elapsed'
        if period_start is not None:
            start = number(period_start)
            if start is None or start <= 0:
                return UNKNOWN, 'invalid_quota_window'
            if seen < start - PERIOD_START_TOLERANCE_SECONDS:
                return UNKNOWN, 'quota_outside_current_window'
        elif window_seconds is not None and seen <= reset - window_seconds:
            return UNKNOWN, 'quota_outside_current_window'
    elif window_seconds is not None and current - seen >= window_seconds:
        return UNKNOWN, 'quota_window_elapsed'
    if max_age_seconds is not None and current - seen >= max_age_seconds:
        return STALE, 'quota_reading_stale'
    return CURRENT, None
