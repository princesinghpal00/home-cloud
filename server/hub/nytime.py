"""New York time without tzdata (spec 4.4 gate 12): Windows Python has no zoneinfo database.

US Eastern rule (since 2007): daylight time from the second Sunday of March 02:00 local standard time (07:00 UTC) to
the first Sunday of November 02:00 local daylight time (06:00 UTC). EST = UTC-5, EDT = UTC-4.
"""
from __future__ import annotations

import datetime as _dt
import time

UTC = _dt.timezone.utc


def _nth_sunday(year: int, month: int, n: int) -> int:
    """Day of the month of the n-th Sunday."""
    first = _dt.date(year, month, 1)
    offset = (6 - first.weekday()) % 7          # Monday=0 ... Sunday=6
    return 1 + offset + 7 * (n - 1)


def dst_bounds_utc(year: int) -> tuple:
    """(start, end) of US Eastern daylight time in `year`, as aware UTC datetimes."""
    start = _dt.datetime(year, 3, _nth_sunday(year, 3, 2), 7, 0, tzinfo=UTC)
    end = _dt.datetime(year, 11, _nth_sunday(year, 11, 1), 6, 0, tzinfo=UTC)
    return start, end


def is_dst(t: float | None = None) -> bool:
    t = time.time() if t is None else float(t)
    u = _dt.datetime.fromtimestamp(t, UTC)
    start, end = dst_bounds_utc(u.year)
    return start <= u < end


def utc_offset_hours(t: float | None = None) -> int:
    return -4 if is_dst(t) else -5


def ny_datetime(t: float | None = None) -> _dt.datetime:
    """Naive datetime of the wall clock in New York at epoch `t`."""
    t = time.time() if t is None else float(t)
    u = _dt.datetime.fromtimestamp(t, UTC)
    return (u + _dt.timedelta(hours=utc_offset_hours(t))).replace(tzinfo=None)


def ny_str(t: float | None = None) -> str:
    d = ny_datetime(t)
    return d.strftime("%Y-%m-%d %H:%M") + (" EDT" if is_dst(t) else " EST")


def _minutes(hhmm: str) -> int:
    h, m = str(hhmm).split(":")
    h, m = int(h), int(m)
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"bad time {hhmm!r}")
    return h * 60 + m


def in_windows(t: float | None, windows) -> bool:
    """True when New York wall-clock time at `t` lies in any [start, end) window, e.g. [["16:50","17:50"]].
    A window whose end is before its start wraps past midnight."""
    if not windows:
        return False
    d = ny_datetime(t)
    now = d.hour * 60 + d.minute
    for w in windows:
        a, b = _minutes(w[0]), _minutes(w[1])
        if a <= b:
            if a <= now < b:
                return True
        elif now >= a or now < b:
            return True
    return False


def window_end(t: float | None, windows) -> float | None:
    """Epoch seconds when the blackout that contains `t` ends (None when `t` is not inside one)."""
    t = time.time() if t is None else float(t)
    if not in_windows(t, windows):
        return None
    step = 60.0
    probe = t - (t % 60) + step
    for _ in range(24 * 60 + 2):
        if not in_windows(probe, windows):
            return probe
        probe += step
    return None
