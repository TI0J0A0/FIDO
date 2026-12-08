"""Injectable clocks.

Every time-dependent rule (recovery, cooldowns, timestamps) asks a Clock for "now"
instead of calling datetime.now() directly. Tests use FixedClock so results are
reproducible to the microsecond.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol


def ensure_utc(value: datetime) -> datetime:
    """Reject naive datetimes and normalize aware ones to UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("naive datetimes are not allowed; use timezone-aware UTC")
    return value.astimezone(UTC)


class Clock(Protocol):
    def now(self) -> datetime:
        """Return the current time as a timezone-aware UTC datetime."""
        ...


class SystemClock:
    """Real wall-clock time."""

    def now(self) -> datetime:
        return datetime.now(UTC)


class FixedClock:
    """A manually controlled clock for tests and simulations."""

    def __init__(self, start: datetime) -> None:
        self._now = ensure_utc(start)

    def now(self) -> datetime:
        return self._now

    def advance(self, **kwargs: float) -> None:
        """Move forward, e.g. clock.advance(hours=2)."""
        self._now += timedelta(**kwargs)

    def set(self, when: datetime) -> None:
        """Jump to an arbitrary time (including backwards, to test clock changes)."""
        self._now = ensure_utc(when)
