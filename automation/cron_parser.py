"""
automation/cron_parser.py — Pure Python 5-Field POSIX Cron Expression Parser & Scheduler Math
(Gen 6.0 Feature 56 — reusable by Pillar 13 Automation Trigger Nodes).

Format: ``minute hour dom month dow``
  - minute : 0-59
  - hour   : 0-23
  - dom    : 1-31
  - month  : 1-12 or JAN-DEC
  - dow    : 0-7 (0 or 7 = Sunday, 1 = Monday .. 6 = Saturday) or SUN-SAT

Supports: ``*``, ``*/step``, ``a-b``, ``a-b/step``, ``a/step``, comma-separated lists,
and standard shorthands (``@hourly``, ``@daily``, ``@weekly``, ``@monthly``).
100% Python stdlib — zero external dependencies.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

_MONTH_NAMES: dict[str, int] = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_DOW_NAMES: dict[str, int] = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}
_PRESETS: dict[str, str] = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}


class CronSyntaxError(ValueError):
    """Raised when a 5-field cron expression is syntactically invalid."""


def _parse_atom(token: str, lo: int, hi: int, names: Optional[dict[str, int]], wrap_seven: bool) -> int:
    raw = token.strip().lower()
    if names and raw in names:
        return names[raw]
    if not raw.isascii() or not raw.isdigit():
        raise CronSyntaxError(f"Invalid cron value '{token}'.")
    val = int(raw)
    if wrap_seven and val == 7:
        return 0
    if not (lo <= val <= hi):
        raise CronSyntaxError(f"Cron value {val} out of range [{lo}, {hi}].")
    return val


def _parse_field(
    expr: str,
    lo: int,
    hi: int,
    *,
    names: Optional[dict[str, int]] = None,
    wrap_seven: bool = False,
) -> tuple[frozenset[int], bool]:
    """Parse one cron field -> (allowed_integers, is_wildcard)."""
    clean = (expr or "").strip()
    if not clean:
        raise CronSyntaxError("Empty cron field.")
    if clean == "*":
        return frozenset(range(lo, hi + 1)), True

    values: set[int] = set()
    for part in clean.split(","):
        part = part.strip()
        if not part:
            raise CronSyntaxError(f"Empty list segment in '{expr}'.")

        if "/" in part:
            pieces = part.split("/")
            if len(pieces) != 2 or not pieces[1].isdigit():
                raise CronSyntaxError(f"Invalid step syntax '{part}'.")
            step = int(pieces[1])
            if step <= 0:
                raise CronSyntaxError(f"Step must be > 0 in '{part}'.")
            base = pieces[0].strip()
        else:
            step = 1
            base = part

        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            bounds = base.split("-")
            if len(bounds) != 2:
                raise CronSyntaxError(f"Invalid range '{base}'.")
            raw_lo_s, raw_hi_s = bounds[0].strip(), bounds[1].strip()
            start = _parse_atom(raw_lo_s, lo, hi, names, wrap_seven=False if wrap_seven and raw_lo_s == "7" else wrap_seven)
            # For DOW ranges like FRI-SUN or 5-7, allow 7 as end-of-week before mapping 7->0
            if wrap_seven and raw_hi_s.lower() in ("7", "sun") and start > 0:
                end = 7
            else:
                end = _parse_atom(raw_hi_s, lo, hi, names, wrap_seven=wrap_seven)
            if start > end:
                raise CronSyntaxError(f"Range start > end in '{base}'.")
        else:
            val = _parse_atom(base, lo, hi, names, wrap_seven=wrap_seven)
            if "/" in part:
                start, end = val, hi
            else:
                values.add(0 if (wrap_seven and val == 7) else val)
                continue

        for v in range(start, end + 1, step):
            values.add(0 if (wrap_seven and v == 7) else v)

    if not values:
        raise CronSyntaxError(f"Cron field '{expr}' produced no valid values.")
    return frozenset(values), False


@dataclass(frozen=True)
class CronSchedule:
    """Parsed 5-field POSIX Cron schedule."""
    expression: str
    minutes: frozenset[int]
    hours: frozenset[int]
    doms: frozenset[int]
    months: frozenset[int]
    dows: frozenset[int]      # 0=Sun, 1=Mon, ..., 6=Sat
    dom_wildcard: bool
    dow_wildcard: bool

    def matches(self, dt: datetime) -> bool:
        """Return True if ``dt`` (at minute granularity) satisfies this cron schedule."""
        if dt.minute not in self.minutes or dt.hour not in self.hours or dt.month not in self.months:
            return False
        cron_dow = (dt.weekday() + 1) % 7  # Python Mon=0..Sun=6 -> Cron Sun=0..Sat=6
        dom_ok = dt.day in self.doms
        dow_ok = cron_dow in self.dows
        if not self.dom_wildcard and not self.dow_wildcard:
            # Standard POSIX cron: match either DOM or DOW when both are restricted
            return dom_ok or dow_ok
        return dom_ok and dow_ok

    def next_run_after(self, after_dt: datetime, *, max_years: int = 4) -> datetime:
        """Compute the next datetime strictly after ``after_dt`` matching this schedule."""
        cur = after_dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit_year = cur.year + max_years

        while cur.year <= limit_year:
            if cur.month not in self.months:
                # Jump to 1st of next month
                if cur.month == 12:
                    cur = cur.replace(year=cur.year + 1, month=1, day=1, hour=0, minute=0)
                else:
                    cur = cur.replace(month=cur.month + 1, day=1, hour=0, minute=0)
                continue

            cron_dow = (cur.weekday() + 1) % 7
            dom_ok = cur.day in self.doms
            dow_ok = cron_dow in self.dows
            day_ok = (dom_ok or dow_ok) if (not self.dom_wildcard and not self.dow_wildcard) else (dom_ok and dow_ok)
            if not day_ok:
                cur = (cur + timedelta(days=1)).replace(hour=0, minute=0)
                continue

            if cur.hour not in self.hours:
                cur = (cur + timedelta(hours=1)).replace(minute=0)
                continue

            if cur.minute not in self.minutes:
                cur = cur + timedelta(minutes=1)
                continue

            return cur

        raise CronSyntaxError(f"No matching run found within {max_years} years for '{self.expression}'.")


def parse_cron(expression: str) -> CronSchedule:
    """Validate and compile a 5-field POSIX cron expression (or @daily/@hourly preset)."""
    raw = (expression or "").strip()
    if not raw:
        raise CronSyntaxError("Cron expression cannot be empty.")
    expanded = _PRESETS.get(raw.lower(), raw)
    fields = expanded.split()
    if len(fields) != 5:
        raise CronSyntaxError(
            "Cron expression must have exactly 5 fields: 'minute hour dom month dow' (e.g. '0 9 * * 1-5')."
        )

    mins, _ = _parse_field(fields[0], 0, 59)
    hrs, _ = _parse_field(fields[1], 0, 23)
    doms, dom_wc = _parse_field(fields[2], 1, 31)
    months, _ = _parse_field(fields[3], 1, 12, names=_MONTH_NAMES)
    dows, dow_wc = _parse_field(fields[4], 0, 7, names=_DOW_NAMES, wrap_seven=True)

    return CronSchedule(
        expression=expanded,
        minutes=mins,
        hours=hrs,
        doms=doms,
        months=months,
        dows=dows,
        dom_wildcard=dom_wc,
        dow_wildcard=dow_wc,
    )


def same_minute(a: Optional[datetime], b: datetime) -> bool:
    """Return True if two timestamps fall in the exact same UTC minute."""
    if a is None:
        return False
    au = a.astimezone(timezone.utc) if a.tzinfo else a.replace(tzinfo=timezone.utc)
    bu = b.astimezone(timezone.utc) if b.tzinfo else b.replace(tzinfo=timezone.utc)
    return (
        au.year == bu.year
        and au.month == bu.month
        and au.day == bu.day
        and au.hour == bu.hour
        and au.minute == bu.minute
    )
