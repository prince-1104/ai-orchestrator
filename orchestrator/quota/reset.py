"""Calendar-based reset schedules.

Monthly renewals happen on a calendar day (e.g. the 18th), not every 30 days. When the
exact reset instant or timezone is unverified, only the *date* is known, so the possible
reset moment is bounded by the earliest and latest timezones on Earth:

* earliest: 00:00 on the reset date in UTC+14   (= previous day 10:00 UTC)
* latest:   24:00 on the reset date in UTC-12   (= next day 12:00 UTC)

Nothing here ever raises remaining quota: a passed reset only makes old evidence unusable
until a fresh snapshot is recorded.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, time, timedelta, timezone, tzinfo

PENDING = "pending"        # reset cannot have happened yet
POSSIBLE = "possible"      # reset may have happened (date known, instant unknown)
PASSED = "passed"          # reset has certainly happened

_OFFSET_RE = re.compile(r"^(?:UTC)?([+-])(\d{1,2})(?::?(\d{2}))?$")


def resolve_tz(name: str | None) -> tzinfo | None:
    """Resolve an IANA name or fixed offset. Returns None when it cannot be verified."""
    if not name:
        return None
    if name.upper() in ("UTC", "Z"):
        return timezone.utc
    m = _OFFSET_RE.match(name.strip())
    if m:
        delta = timedelta(hours=int(m.group(2)), minutes=int(m.group(3) or 0))
        return timezone(delta if m.group(1) == "+" else -delta)
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # missing tzdata or unknown key: not verifiable
        return None


def monthly_reset_date_after(day: int, observed: date) -> date:
    """First calendar reset date strictly after ``observed``; short months clamp to month end."""
    year, month = observed.year, observed.month
    for _ in range(3):
        d = min(day, calendar.monthrange(year, month)[1])
        candidate = date(year, month, d)
        if candidate > observed:
            return candidate
        month += 1
        if month == 13:
            year, month = year + 1, 1
    raise AssertionError("unreachable")


def reset_bounds(reset_at: datetime | None, reset_date: date | None, tz_name: str | None
                 ) -> tuple[datetime, datetime] | None:
    """(earliest, latest) UTC instants at which the reset can occur, or None if unknown."""
    if reset_at is not None:
        return reset_at, reset_at
    if reset_date is None:
        return None
    tz = resolve_tz(tz_name)
    if tz is not None:
        start = datetime.combine(reset_date, time.min, tzinfo=tz).astimezone(timezone.utc)
        return start, start
    earliest = datetime.combine(reset_date, time.min, tzinfo=timezone(timedelta(hours=14)))
    latest = datetime.combine(reset_date + timedelta(days=1), time.min, tzinfo=timezone(timedelta(hours=-12)))
    return earliest.astimezone(timezone.utc), latest.astimezone(timezone.utc)


def reset_state(now: datetime, bounds: tuple[datetime, datetime] | None) -> str | None:
    if bounds is None:
        return None
    earliest, latest = bounds
    if now < earliest:
        return PENDING
    if now >= latest:
        return PASSED
    return POSSIBLE
