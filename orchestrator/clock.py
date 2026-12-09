"""Injectable clock. Production code never calls ``datetime.now`` directly."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Protocol


def parse_ts(value: str) -> datetime:
    """Parse an ISO-8601 timestamp; naive values are rejected (timezone must be explicit)."""
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(f"timestamp {value!r} has no timezone offset")
    return dt.astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FakeClock:
    """Manually advanced clock for tests."""

    def __init__(self, start: str | datetime = "2026-12-09T16:30:00Z"):
        self._now = parse_ts(start) if isinstance(start, str) else start.astimezone(timezone.utc)
        self._lock = threading.Lock()

    def now(self) -> datetime:
        with self._lock:
            return self._now

    def set(self, value: str | datetime) -> None:
        with self._lock:
            self._now = parse_ts(value) if isinstance(value, str) else value.astimezone(timezone.utc)

    def advance(self, seconds: float = 0, **kw: float) -> None:
        with self._lock:
            self._now += timedelta(seconds=seconds, **kw)
