"""
task_import/ics_parser.py — Pure Python RFC 5545 iCalendar (.ics) Importer (Gen 6.0 Feature 58).

Parses VEVENT and VTODO components (SUMMARY, DESCRIPTION, DTSTART, DUE, PRIORITY,
STATUS, CATEGORIES, RRULE) with RFC 5545 line unfolding and timezone conversion.
100% Python stdlib + pytz — zero external icalendar packages required.
"""
from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any, Optional

import pytz

_RRULE_FREQ_MAP = {
    "DAILY": "daily",
    "WEEKLY": "weekly",
    "MONTHLY": "monthly",
}

_STATUS_MAP = {
    "COMPLETED": "Completed",
    "CANCELLED": "Cancelled",
    "IN-PROCESS": "In_Progress",
    "NEEDS-ACTION": "Pending",
    "CONFIRMED": "Pending",
    "TENTATIVE": "Pending",
}

_DT_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})(Z)?)?$")


def unfold_ics_lines(text: str) -> list[str]:
    """Unfold RFC 5545 folded lines (CRLF/LF followed by a single space or horizontal tab)."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    for line in normalized.split("\n"):
        if line.startswith((" ", "\t")) and out:
            out[-1] += line[1:]
        elif line.strip():
            out.append(line)
    return out


def _unescape_ics(val: str) -> str:
    return (
        val.replace("\\n", "\n")
        .replace("\\N", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
    )


def _map_ical_priority(raw: str) -> int:
    """Map RFC 5545 PRIORITY (1=highest..9=lowest, 0=undefined) to bot priority 0..7."""
    s = (raw or "").strip()
    if not s.isascii() or not s.isdigit():
        return 0
    val = int(s)
    if val <= 0:
        return 0
    mapping = {1: 7, 2: 6, 3: 5, 4: 5, 5: 4, 6: 3, 7: 3, 8: 2, 9: 1}
    return mapping.get(val, 0)


def _parse_ics_datetime(raw_val: str, params: dict[str, str], default_tz_name: str) -> Optional[str]:
    m = _DT_RE.match((raw_val or "").strip())
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    hh = int(m.group(4) or 9)
    mm = int(m.group(5) or 0)
    ss = int(m.group(6) or 0)
    is_utc = bool(m.group(7))
    try:
        dt = datetime(y, mo, d, hh, mm, ss)
    except ValueError:
        return None

    if is_utc:
        return dt.replace(tzinfo=timezone.utc).isoformat()

    tz_name = params.get("TZID") or default_tz_name or "UTC"
    try:
        tz = pytz.timezone(tz_name)
        return tz.localize(dt).astimezone(timezone.utc).isoformat()
    except Exception:
        return dt.replace(tzinfo=timezone.utc).isoformat()


def _parse_rrule_freq(raw_rrule: str) -> str:
    for part in (raw_rrule or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip().upper() == "FREQ":
                return _RRULE_FREQ_MAP.get(v.strip().upper(), "")
    return ""


def parse_ics_records(text: str, tz_name: str = "UTC", *, max_items: int = 500) -> list[dict[str, Any]]:
    """Parse VEVENT & VTODO entries from an .ics string into standard task_import record dicts."""
    lines = unfold_ics_lines(text)
    records: list[dict[str, Any]] = []
    in_comp: Optional[str] = None
    props: dict[str, tuple[str, dict[str, str]]] = {}

    for line in lines:
        upper = line.strip().upper()
        if upper in ("BEGIN:VEVENT", "BEGIN:VTODO"):
            in_comp = upper.split(":", 1)[1]
            props = {}
            continue
        if upper in ("END:VEVENT", "END:VTODO") and in_comp is not None:
            summary_pair = props.get("SUMMARY")
            summary = _unescape_ics(summary_pair[0]).strip() if summary_pair else ""
            if summary:
                due_pair = props.get("DUE") or props.get("DTSTART")
                dl_iso = (
                    _parse_ics_datetime(due_pair[0], due_pair[1], tz_name)
                    if due_pair
                    else None
                )
                desc_pair = props.get("DESCRIPTION")
                desc = _unescape_ics(desc_pair[0]).strip() if desc_pair else ""
                prio_pair = props.get("PRIORITY")
                prio = _map_ical_priority(prio_pair[0]) if prio_pair else 0
                st_pair = props.get("STATUS")
                status = _STATUS_MAP.get((st_pair[0] if st_pair else "").strip().upper(), "Pending")
                cat_pair = props.get("CATEGORIES")
                tags = _unescape_ics(cat_pair[0]).strip() if cat_pair else ""
                rrule_pair = props.get("RRULE")
                recurring = _parse_rrule_freq(rrule_pair[0]) if rrule_pair else ""
                # Only attach recurring if a deadline exists (matching validator rule)
                if recurring and not dl_iso:
                    recurring = ""

                records.append(
                    {
                        "task": summary[:200],
                        "deadline": dl_iso or "",
                        "priority": prio,
                        "status": status,
                        "recurring": recurring,
                        "tags": tags[:200],
                        "description": desc[:1000],
                        "is_pinned": False,
                    }
                )
                if len(records) >= max_items:
                    break
            in_comp = None
            props = {}
            continue

        if in_comp is None or ":" not in line:
            continue
        left, val = line.split(":", 1)
        parts = left.split(";")
        prop_name = parts[0].strip().upper()
        params: dict[str, str] = {}
        for p in parts[1:]:
            if "=" in p:
                pk, pv = p.split("=", 1)
                params[pk.strip().upper()] = pv.strip().strip('"')
        # Keep first occurrence (or prefer DUE over DTSTART handled above)
        if prop_name not in props:
            props[prop_name] = (val, params)

    return records
