"""
heuristics/quick_parser.py — Deterministic Shorthand Quick-Parser (Gen 6.0 Feature 13)

Parses compact shorthand task strings into structured tasks in one shot:
  Example:
    แก้ Auth 500 !p6 @tomorrow 17:00 #backend ~2h // อัปเดต Docs !p3 @fri +sprint:S4

Supported syntax:
  - `!p0`..`!p7`           -> Priority (0..7)
  - `@<date [time]>`       -> Deadline via utils.helpers.parse_deadline + weekday shortcuts (mon..sun)
  - `#<tag>`               -> Tags (multiple allowed, supports Thai & English)
  - `~<num>(m|h|d)`        -> Estimated duration in hours (m=/60, h=*1, d=*8)
  - `+sprint:<ref>`        -> Sprint name or ID reference
  - `+epic:<ref>`          -> Epic name or ID reference
  - `//`                   -> Batch delimiter (up to 10 tasks per invocation)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import re
from typing import Optional

import pytz

from utils.helpers import parse_deadline

MAX_QUICK_BATCH = 10

_PRIO_RE = re.compile(r"(?:^|\s)!p([0-7])(?=\s|$)", re.IGNORECASE)
_DUR_RE = re.compile(r"(?:^|\s)~(\d+(?:\.\d+)?)\s*(m|min|mins|h|hr|hrs|d|day|days)(?=\s|$)", re.IGNORECASE)
_TAG_RE = re.compile(r"(?:^|\s)#([\w\u0E00-\u0E7F-]{1,30})(?=\s|$)")
_SPRINT_RE = re.compile(r"(?:^|\s)\+sprint:([^\s/]{1,40})(?=\s|$)", re.IGNORECASE)
_EPIC_RE = re.compile(r"(?:^|\s)\+epic:([^\s/]{1,40})(?=\s|$)", re.IGNORECASE)
# @date optionally followed by HH:MM time token (stops before next sigil !, #, ~, +, //)
_AT_DATE_RE = re.compile(
    r"(?:^|\s)@([^\s!#~+]+(?:\s+\d{1,2}:\d{2})?)(?=\s|$)"
)

_WEEKDAY_MAP = {
    "mon": 0, "monday": 0, "จันทร์": 0,
    "tue": 1, "tues": 1, "tuesday": 1, "อังคาร": 1,
    "wed": 2, "wednesday": 2, "พุธ": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3, "พฤหัส": 3,
    "fri": 4, "friday": 4, "ศุกร์": 4,
    "sat": 5, "saturday": 5, "เสาร์": 5,
    "sun": 6, "sunday": 6, "อาทิตย์": 6,
}


@dataclass(frozen=True)
class ParsedQuickTask:
    """Structured task extracted from a single shorthand segment."""

    title:           str
    priority:        int = 0
    deadline:        Optional[datetime] = None
    deadline_raw:    Optional[str] = None
    tags:            list[str] = field(default_factory=list)
    estimated_hours: Optional[float] = None
    sprint_ref:      Optional[str] = None
    epic_ref:        Optional[str] = None


def _parse_shorthand_date(
    expr: str,
    tz_name: str,
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    """Parse @date expressions using utils.helpers.parse_deadline + weekday shortcuts."""
    raw = (expr or "").strip()
    if not raw:
        return None

    ref = now or datetime.now(timezone.utc)
    try:
        tz = pytz.timezone(tz_name)
    except Exception:
        tz = pytz.utc
    local_now = ref.astimezone(tz)

    # Check weekday shortcut (e.g. 'fri', 'fri 17:00', 'ศุกร์ 15:00')
    parts = raw.split()
    day_key = parts[0].lower()
    if day_key in _WEEKDAY_MAP:
        target_wd = _WEEKDAY_MAP[day_key]
        delta_days = (target_wd - local_now.weekday()) % 7
        if delta_days == 0:
            delta_days = 7
        hour, minute = 18, 0
        if len(parts) >= 2 and ":" in parts[1]:
            try:
                hh, mm = parts[1].split(":", 1)
                hour = max(0, min(23, int(hh)))
                minute = max(0, min(59, int(mm)))
            except ValueError:
                pass
        target_local = (local_now + timedelta(days=delta_days)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        return target_local.astimezone(timezone.utc)

    # Delegate to existing i18n-aware parse_deadline (supports today, tomorrow, พรุ่งนี้, +2h, DD/MM/YYYY, etc.)
    try:
        dt = parse_deadline(raw, tz_name, now=ref)
        if dt is not None:
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    return None


def parse_quick_segment(
    segment: str,
    *,
    tz_name: str = "Asia/Bangkok",
    now: Optional[datetime] = None,
) -> Optional[ParsedQuickTask]:
    """Parse one shorthand segment into a ParsedQuickTask."""
    text = (segment or "").strip()
    if not text:
        return None

    priority = 0
    estimated_hours: Optional[float] = None
    tags: list[str] = []
    sprint_ref: Optional[str] = None
    epic_ref: Optional[str] = None
    deadline_dt: Optional[datetime] = None
    deadline_raw: Optional[str] = None

    m_prio = _PRIO_RE.search(text)
    if m_prio:
        priority = int(m_prio.group(1))
        text = text[: m_prio.start()] + " " + text[m_prio.end() :]

    m_dur = _DUR_RE.search(text)
    if m_dur:
        val = float(m_dur.group(1))
        unit = m_dur.group(2).lower()
        if unit.startswith("m"):
            hours = val / 60.0
        elif unit.startswith("d"):
            hours = val * 8.0
        else:
            hours = val
        estimated_hours = round(max(0.1, min(500.0, hours)), 2)
        text = text[: m_dur.start()] + " " + text[m_dur.end() :]

    m_sprint = _SPRINT_RE.search(text)
    if m_sprint:
        sprint_ref = m_sprint.group(1).strip()
        text = text[: m_sprint.start()] + " " + text[m_sprint.end() :]

    m_epic = _EPIC_RE.search(text)
    if m_epic:
        epic_ref = m_epic.group(1).strip()
        text = text[: m_epic.start()] + " " + text[m_epic.end() :]

    seen_tags: set[str] = set()
    for m_tag in list(_TAG_RE.finditer(text)):
        t_val = m_tag.group(1).strip()
        if t_val and t_val.lower() not in seen_tags:
            seen_tags.add(t_val.lower())
            tags.append(t_val)
    text = _TAG_RE.sub(" ", text)

    m_at = _AT_DATE_RE.search(text)
    if m_at:
        cand_expr = m_at.group(1).strip()
        parsed_dt = _parse_shorthand_date(cand_expr, tz_name, now=now)
        if parsed_dt is None and " " in cand_expr:
            # Try just the first token if second wasn't part of date
            first_tok = cand_expr.split()[0]
            parsed_dt = _parse_shorthand_date(first_tok, tz_name, now=now)
            if parsed_dt is not None:
                cand_expr = first_tok
        if parsed_dt is not None:
            deadline_dt = parsed_dt
            deadline_raw = cand_expr
            text = text[: m_at.start()] + " " + text[m_at.end() :]

    clean_title = re.sub(r"\s+", " ", text).strip()
    if not clean_title:
        return None

    return ParsedQuickTask(
        title=clean_title[:200],
        priority=priority,
        deadline=deadline_dt,
        deadline_raw=deadline_raw,
        tags=tags[:10],
        estimated_hours=estimated_hours,
        sprint_ref=sprint_ref,
        epic_ref=epic_ref,
    )


def parse_quick_batch(
    raw_text: str,
    *,
    tz_name: str = "Asia/Bangkok",
    now: Optional[datetime] = None,
    max_items: int = MAX_QUICK_BATCH,
) -> list[ParsedQuickTask]:
    """Split shorthand input on `//` and parse up to `max_items` (default 10) tasks."""
    if not raw_text or not raw_text.strip():
        return []
    limit = max(1, min(MAX_QUICK_BATCH, int(max_items)))
    segments = [seg.strip() for seg in raw_text.split("//") if seg.strip()]
    results: list[ParsedQuickTask] = []
    for seg in segments[:limit]:
        item = parse_quick_segment(seg, tz_name=tz_name, now=now)
        if item is not None:
            results.append(item)
    return results
