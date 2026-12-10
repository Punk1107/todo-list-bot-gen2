"""
automation/business_hours.py — Pure Python Business-Hours & Guild Holiday Calendar Engine
(Gen 6.0 Feature 61 — shared by SLA Tracking and Recurrence Rules).

Provides:
  - BusinessHoursConfig (timezone, work_days Mon=0..Sun=6, start_hour..end_hour, holidays)
  - is_business_time(dt, cfg)
  - add_business_hours(start_dt, hours, cfg)
  - business_seconds_between(start_dt, end_dt, cfg)
  - shift_to_next_business_day(dt, cfg)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Optional

import pytz

_DAY_NAME_MAP: dict[str, int] = {
    "mon": 0, "monday": 0, "0": 0,
    "tue": 1, "tuesday": 1, "1": 1,
    "wed": 2, "wednesday": 2, "2": 2,
    "thu": 3, "thursday": 3, "3": 3,
    "fri": 4, "friday": 4, "4": 4,
    "sat": 5, "saturday": 5, "5": 5,
    "sun": 6, "sunday": 6, "6": 6,
}
DAY_LABELS: tuple[str, ...] = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def parse_work_days(raw: str) -> list[int]:
    """Parse work-day specification like 'mon-fri', 'mon,wed,fri', or '0,1,2,3,4' -> sorted Python weekdays."""
    text = (raw or "").strip().lower()
    if not text:
        return [0, 1, 2, 3, 4]
    days: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = [p.strip() for p in part.split("-", 1)]
            if a not in _DAY_NAME_MAP or b not in _DAY_NAME_MAP:
                raise ValueError(f"Unknown weekday range '{part}'.")
            ia, ib = _DAY_NAME_MAP[a], _DAY_NAME_MAP[b]
            if ia <= ib:
                days.update(range(ia, ib + 1))
            else:
                days.update(range(ia, 7))
                days.update(range(0, ib + 1))
        else:
            if part not in _DAY_NAME_MAP:
                raise ValueError(f"Unknown weekday '{part}'.")
            days.add(_DAY_NAME_MAP[part])
    if not days:
        raise ValueError("At least one working day is required.")
    return sorted(days)


def _get_tz(tz_name: str):
    try:
        return pytz.timezone(tz_name or "Asia/Bangkok")
    except Exception:
        return pytz.UTC


def _to_local(dt: datetime, tz) -> datetime:
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return aware.astimezone(tz)


def _day_window(d: date, start_hour: int, end_hour: int, tz) -> tuple[datetime, datetime]:
    start_naive = datetime.combine(d, time(hour=start_hour, minute=0))
    if end_hour >= 24:
        end_naive = datetime.combine(d + timedelta(days=1), time(hour=0, minute=0))
    else:
        end_naive = datetime.combine(d, time(hour=end_hour, minute=0))
    return tz.localize(start_naive), tz.localize(end_naive)


@dataclass(frozen=True)
class BusinessHoursConfig:
    """Guild-level business hours and holiday schedule."""
    guild_id: str = ""
    timezone: str = "Asia/Bangkok"
    work_days: frozenset[int] = field(default_factory=lambda: frozenset({0, 1, 2, 3, 4}))
    start_hour: int = 9
    end_hour: int = 18
    holidays: frozenset[date] = field(default_factory=frozenset)
    is_active: bool = True

    def is_working_day(self, d: date) -> bool:
        return d.weekday() in self.work_days and d not in self.holidays

    @property
    def work_days_label(self) -> str:
        return ", ".join(DAY_LABELS[d] for d in sorted(self.work_days) if 0 <= d <= 6)

    @classmethod
    def from_parts(
        cls,
        guild_id: str,
        *,
        timezone_name: str = "Asia/Bangkok",
        work_days: Iterable[int] = (0, 1, 2, 3, 4),
        start_hour: int = 9,
        end_hour: int = 18,
        holidays: Iterable[date] = (),
        is_active: bool = True,
    ) -> "BusinessHoursConfig":
        wd = frozenset(int(d) for d in work_days if 0 <= int(d) <= 6) or frozenset({0, 1, 2, 3, 4})
        sh = max(0, min(23, int(start_hour)))
        eh = max(sh + 1, min(24, int(end_hour)))
        hol = frozenset(h for h in holidays if isinstance(h, date))
        return cls(
            guild_id=str(guild_id),
            timezone=timezone_name or "Asia/Bangkok",
            work_days=wd,
            start_hour=sh,
            end_hour=eh,
            holidays=hol,
            is_active=bool(is_active),
        )


def is_business_time(dt: datetime, cfg: Optional[BusinessHoursConfig]) -> bool:
    """Return True if ``dt`` falls inside configured guild business hours (or if cfg inactive)."""
    if cfg is None or not cfg.is_active:
        return True
    tz = _get_tz(cfg.timezone)
    local = _to_local(dt, tz)
    if not cfg.is_working_day(local.date()):
        return False
    win_start, win_end = _day_window(local.date(), cfg.start_hour, cfg.end_hour, tz)
    return win_start <= local < win_end


def add_business_hours(
    start_dt: datetime,
    hours: float,
    cfg: Optional[BusinessHoursConfig],
) -> datetime:
    """
    Advance ``start_dt`` by ``hours`` of working time only (pausing outside business hours
    and across weekends & guild holidays). Returns a UTC-aware datetime.
    """
    base_utc = start_dt.astimezone(timezone.utc) if start_dt.tzinfo else start_dt.replace(tzinfo=timezone.utc)
    rem_seconds = max(0.0, float(hours) * 3600.0)
    if cfg is None or not cfg.is_active or rem_seconds <= 0.0:
        return base_utc + timedelta(seconds=rem_seconds)

    tz = _get_tz(cfg.timezone)
    cur = _to_local(base_utc, tz)

    for _ in range(3660):  # safety cap: 10 years
        d = cur.date()
        if not cfg.is_working_day(d):
            next_d = d + timedelta(days=1)
            cur, _ = _day_window(next_d, cfg.start_hour, cfg.end_hour, tz)
            continue

        win_start, win_end = _day_window(d, cfg.start_hour, cfg.end_hour, tz)
        if cur < win_start:
            cur = win_start
        if cur >= win_end:
            next_d = d + timedelta(days=1)
            cur, _ = _day_window(next_d, cfg.start_hour, cfg.end_hour, tz)
            continue

        avail_sec = (win_end - cur).total_seconds()
        if rem_seconds <= avail_sec:
            return (cur + timedelta(seconds=rem_seconds)).astimezone(timezone.utc)

        rem_seconds -= avail_sec
        next_d = d + timedelta(days=1)
        cur, _ = _day_window(next_d, cfg.start_hour, cfg.end_hour, tz)

    return base_utc + timedelta(hours=hours)


def business_seconds_between(
    start_dt: datetime,
    end_dt: datetime,
    cfg: Optional[BusinessHoursConfig],
) -> float:
    """Return total business seconds elapsed between ``start_dt`` and ``end_dt`` (>= 0)."""
    s_utc = start_dt.astimezone(timezone.utc) if start_dt.tzinfo else start_dt.replace(tzinfo=timezone.utc)
    e_utc = end_dt.astimezone(timezone.utc) if end_dt.tzinfo else end_dt.replace(tzinfo=timezone.utc)
    if e_utc <= s_utc:
        return 0.0
    if cfg is None or not cfg.is_active:
        return (e_utc - s_utc).total_seconds()

    tz = _get_tz(cfg.timezone)
    s_loc = _to_local(s_utc, tz)
    e_loc = _to_local(e_utc, tz)

    total = 0.0
    cur_d = s_loc.date()
    end_d = e_loc.date()
    steps = 0
    while cur_d <= end_d and steps < 3660:
        steps += 1
        if cfg.is_working_day(cur_d):
            win_start, win_end = _day_window(cur_d, cfg.start_hour, cfg.end_hour, tz)
            seg_start = max(s_loc, win_start)
            seg_end = min(e_loc, win_end)
            if seg_end > seg_start:
                total += (seg_end - seg_start).total_seconds()
        cur_d += timedelta(days=1)
    return total


def shift_to_next_business_day(
    dt: datetime,
    cfg: Optional[BusinessHoursConfig],
) -> datetime:
    """
    If ``dt`` lands on a guild holiday or non-working day, shift it forward to the next
    working day while preserving the local wall-clock time-of-day. Returns UTC datetime.
    """
    base_utc = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    if cfg is None or not cfg.is_active:
        return base_utc

    tz = _get_tz(cfg.timezone)
    local = _to_local(base_utc, tz)
    cur_d = local.date()
    if cfg.is_working_day(cur_d):
        return base_utc

    wall_t = local.timetz().replace(tzinfo=None)
    for _ in range(366):
        cur_d += timedelta(days=1)
        if cfg.is_working_day(cur_d):
            shifted_local = tz.localize(datetime.combine(cur_d, wall_t))
            return shifted_local.astimezone(timezone.utc)
    return base_utc
