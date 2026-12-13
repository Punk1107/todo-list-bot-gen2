"""
utils/helpers.py — Shared utility functions v4 (PostgreSQL)
Changes over v3:
  - SQL placeholders: ? → $N (PostgreSQL/asyncpg)
  - ensure_user: INSERT OR IGNORE → INSERT ... ON CONFLICT DO NOTHING
  - save_user_settings: 4 separate UPDATEs → 1 dynamic single UPDATE query
  - _load_user_from_db_async: uses $1 placeholder
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging
from datetime import datetime, timedelta
from typing import Any, Optional

import re
import discord
import pytz

from core.config import config
from locales.i18n import t

log = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Colour palette — one place to change everything
# ─────────────────────────────────────────────────────────────────────────────

_C_OVERDUE   = 0xED4245   # Discord red
_C_CRITICAL  = 0xE67E22   # orange    (< 3 h)
_C_WARNING   = 0xFEE75C   # yellow    (< 24 h) — Discord yellow
_C_UPCOMING  = 0x5865F2   # Discord blurple (< 72 h)
_C_FINE      = 0x57F287   # Discord green   (>= 72 h)
_C_COMPLETED = 0x95A5A6   # grey
_C_CANCELLED = 0x7F8C8D   # dark grey
_C_PINNED    = 0xFEE75C   # gold / yellow


# ─────────────────────────────────────────────────────────────────────────────
# Urgency helpers
# ─────────────────────────────────────────────────────────────────────────────

def urgency_color(deadline_val: Any, status: str) -> int:
    """Return embed colour based on deadline proximity and task status."""
    if status == "Completed":
        return _C_COMPLETED
    if status == "Cancelled":
        return _C_CANCELLED
    # "Overdue" is a derived status set in build_task_embed — treat same as past deadline
    if status == "Overdue":
        return _C_OVERDUE
    try:
        if isinstance(deadline_val, datetime):
            dt = deadline_val
        elif isinstance(deadline_val, str):
            dt = datetime.fromisoformat(deadline_val)
        else:
            return _C_UPCOMING
        if dt.tzinfo is None:
            dt = pytz.utc.localize(dt)
        secs = (dt - datetime.now(pytz.utc)).total_seconds()
        if secs < 0:
            return _C_OVERDUE
        if secs < 10_800:     # 3 h
            return _C_CRITICAL
        if secs < 86_400:     # 24 h
            return _C_WARNING
        if secs < 259_200:    # 72 h
            return _C_UPCOMING
        return _C_FINE
    except Exception:
        return _C_UPCOMING


def urgency_badge(deadline_val: Any, status: str, lang: str = "en") -> str:
    """Return a short urgency badge string for embed titles."""
    if status in ("Completed", "Cancelled"):
        return ""
    if status == "Overdue":
        return t("badge_overdue", lang)
    try:
        if isinstance(deadline_val, datetime):
            dt = deadline_val
        elif isinstance(deadline_val, str):
            dt = datetime.fromisoformat(deadline_val)
        else:
            return ""
        if dt.tzinfo is None:
            dt = pytz.utc.localize(dt)
        secs = (dt - datetime.now(pytz.utc)).total_seconds()
        if secs < 0:
            return t("badge_overdue", lang)
        if secs < 10_800:
            return t("badge_critical", lang)
        if secs < 86_400:
            return t("badge_due_today", lang)
        if secs < 259_200:
            return t("badge_upcoming", lang)
        return t("badge_on_track", lang)
    except Exception:
        return ""


# ─────────────────────────────────────────────────────────────────────────────
# Progress bar
# ─────────────────────────────────────────────────────────────────────────────

def progress_bar(value: int, total: int, width: int = 12) -> str:
    """Build a modern progress bar string with percentage and counts."""
    if total <= 0:
        return f"`{'▱' * width}` **0%** (0/0)"
    pct = min(max(value / total, 0.0), 1.0)
    filled = int(round(pct * width))
    bar = "▰" * filled + "▱" * (width - filled)
    return f"`{bar}` **{pct * 100:.0f}%** ({value}/{total})"


def percentage_progress_bar(value: int, width: int = 10) -> str:
    """Build a colored progress bar for a 0–100 percentage."""
    pct = min(max(int(value), 0), 100)
    filled = int(round(pct / 100 * width))
    return f"{'🟩' * filled}{'⬜' * (width - filled)} **{pct}%**"


def urgency_bar(deadline_val: Any) -> str:
    """Return a short horizontal bar showing time urgency as colored square indicators.
    Returns an empty string if deadline cannot be parsed.
    """
    try:
        if isinstance(deadline_val, datetime):
            dt = deadline_val
        elif isinstance(deadline_val, str):
            dt = datetime.fromisoformat(deadline_val)
        else:
            return ""
        if dt.tzinfo is None:
            dt = pytz.utc.localize(dt)
        secs = (dt - datetime.now(pytz.utc)).total_seconds()
        if secs < 0:
            return "🟥🟥🟥🟥🟥"   # overdue
        if secs < 3_600:            # < 1h
            return "🟥🟥🟥🟥⬜"
        if secs < 10_800:           # < 3h
            return "🟧🟧🟧⬜⬜"
        if secs < 86_400:           # < 24h
            return "🟨🟨🟨⬜⬜"
        if secs < 172_800:          # < 48h
            return "🟦🟦🟦🟦⬜"
        return "🟩🟩🟩🟩🟩"         # plenty of time
    except Exception:
        return ""


# ─────────────────────────────────────────────────────────────────────────────
# User helpers — ALL ASYNC to never block the event loop
# ─────────────────────────────────────────────────────────────────────────────

async def _load_user_from_db_async(uid: str):
    """Async: fetch user row from DB and populate cache."""
    from core.database import db
    row = await db.afetchone(
        """SELECT lang, timezone, channel_id, role, theme,
                  COALESCE(weekly_retrospective, 1) AS weekly_retrospective,
                  COALESCE(display_mode, 'standard') AS display_mode
           FROM users WHERE user_id=$1""", (uid,)
    )
    if row and ("lang" in row):
        theme = row.get("theme") or "default"
        weekly_retro = 1 if row.get("weekly_retrospective") is None else int(row["weekly_retrospective"])
        display_mode = row.get("display_mode") or "standard"
        db.user_cache.set(
            uid, row["lang"], row["timezone"], row["channel_id"], row["role"],
            theme=theme, weekly_retrospective=weekly_retro, display_mode=display_mode,
        )
        return row
    return None


async def get_user_lang(user_id) -> str:
    """Async: return user's language preference (cache-first)."""
    from core.database import db
    uid = str(user_id)
    cached = db.user_cache.get(uid)
    if cached:
        return cached.lang
    row = await _load_user_from_db_async(uid)
    return row["lang"] if row else config.bot.default_lang


async def get_user_timezone(user_id) -> str:
    """Async: return user's timezone string (cache-first)."""
    from core.database import db
    uid = str(user_id)
    cached = db.user_cache.get(uid)
    if cached:
        return cached.timezone
    row = await _load_user_from_db_async(uid)
    return row["timezone"] if row else config.bot.default_timezone


async def get_user_channel(user_id) -> Optional[int]:
    """Async: return user's notification channel ID (cache-first)."""
    from core.database import db
    uid = str(user_id)
    cached = db.user_cache.get(uid)
    if cached:
        return cached.channel_id
    row = await _load_user_from_db_async(uid)
    return row["channel_id"] if row else None


async def get_user_role(user_id) -> str:
    """Async: return user's role (cache-first)."""
    from core.database import db
    uid = str(user_id)
    cached = db.user_cache.get(uid)
    if cached:
        return cached.role
    row = await _load_user_from_db_async(uid)
    return row["role"] if row else "user"


async def get_user_theme(user_id) -> str:
    """Async: return user's theme preference (cache-first)."""
    from core.database import db
    uid = str(user_id)
    cached = db.user_cache.get(uid)
    if cached and hasattr(cached, "theme") and cached.theme:
        return cached.theme
    row = await _load_user_from_db_async(uid)
    if row and row.get("theme"):
        return row["theme"]
    return "default"


async def get_user_theme_color(
    user_id,
    guild_id: Optional[str | int] = None,
    status: str = "primary",
) -> int:
    """Async: return effective theme color int (custom user -> preset -> guild -> default)."""
    from core.theme import resolve_user_palette
    palette = await resolve_user_palette(user_id, guild_id=guild_id)
    return palette.color_for(status)


async def get_user_display_mode(user_id) -> str:
    """Async: return user's display_mode ('standard' or 'compact', cache-first)."""
    from core.database import db
    uid = str(user_id)
    cached = db.user_cache.get(uid)
    if cached and hasattr(cached, "display_mode") and cached.display_mode:
        return cached.display_mode
    row = await _load_user_from_db_async(uid)
    if row and row.get("display_mode") in ("standard", "compact"):
        return row["display_mode"]
    return "standard"


async def set_user_display_mode(user_id, mode: str) -> str:
    """Validate and persist display_mode ('standard' or 'compact')."""
    clean_mode = (mode or "standard").strip().lower()
    if clean_mode not in ("standard", "compact"):
        raise ValueError("Display mode must be 'standard' or 'compact'.")
    await save_user_settings(str(user_id), display_mode=clean_mode)
    return clean_mode


def format_user_display(user_id: Optional[str]) -> str:
    """Format a user_id safely, displaying anonymized GDPR records without broken mentions."""
    if not user_id or user_id in ("deleted_user", "[Deleted User]"):
        return "[Deleted User]"
    return f"<@{user_id}>"


async def ensure_user(user_id, lang: Optional[str] = None,
                      discord_locale: Optional[str] = None) -> None:
    """Async: insert user row if not present (PostgreSQL ON CONFLICT DO NOTHING).

    Initial language priority for new users:
      1. explicit ``lang`` argument (e.g. from /setup)
      2. ``discord_locale`` mapped via DISCORD_LOCALE_MAP
      3. config.bot.default_lang
    Existing users are never updated by this function — use save_user_settings().

    Cache-first: if the user already exists in UserCache, skip the DB write
    entirely to preserve QueryCache hit rates and avoid redundant round-trips.
    """
    from core.database import db
    from locales.i18n import SUPPORTED_LANGS, locale_to_lang
    uid = str(user_id)
    if lang is not None and lang not in SUPPORTED_LANGS:
        lang = None
    # Fast path 1: user already cached → definitely exists in DB, nothing to do
    if db.user_cache.get(uid) is not None:
        return
    # Fast path 2: check DB read-only first so existing users whose 5-min UserCache
    # expired do not run INSERT ON CONFLICT and bust QueryCache["users"].
    if getattr(db, "_pool", None) is not None or hasattr(db.afetchone, "assert_called"):
        existing = await _load_user_from_db_async(uid)
        if existing is not None:
            return
    if lang is None and discord_locale is not None:
        lang = locale_to_lang(discord_locale)
    user_lang = lang or config.bot.default_lang
    res = await db.aexecute(
        "INSERT INTO users (user_id, timezone, lang) VALUES ($1,$2,$3) ON CONFLICT DO NOTHING",
        (uid, config.bot.default_timezone, user_lang),
    )
    # Only warm UserCache with defaults when a new user row was actually inserted.
    # If ON CONFLICT DO NOTHING skipped inserting ("INSERT 0 0"), leave cache cold
    # so existing users' custom role/timezone/lang/theme are loaded from DB instead of poisoned.
    already_existed = isinstance(res, str) and res.strip().endswith(" 0")
    if not already_existed and db.user_cache.get(uid) is None:
        db.user_cache.set(
            uid,
            lang=user_lang,
            timezone=config.bot.default_timezone,
            channel_id=None,
            role="user",
            theme="default",
            weekly_retrospective=1,
        )



async def save_user_settings(
    user_id,
    *,
    timezone: Optional[str] = None,
    channel_id: Optional[int] = None,
    lang: Optional[str] = None,
    notify_enabled: Optional[int] = None,
    daily_digest: Optional[int] = None,
    theme: Optional[str] = None,
    weekly_retrospective: Optional[int] = None,
    display_mode: Optional[str] = None,
) -> None:
    """Async: persist one or more user settings and invalidate cache.
    Builds a single UPDATE query dynamically — avoids multiple round-trips.
    """
    from core.database import db
    uid = str(user_id)
    await ensure_user(uid)

    # Build dynamic SET clause — only update provided fields
    sets: list[str] = []
    values: list = []
    idx = 1

    if timezone is not None:
        sets.append(f"timezone=${idx}"); values.append(timezone); idx += 1
    if channel_id is not None:
        sets.append(f"channel_id=${idx}"); values.append(channel_id); idx += 1
    if lang is not None:
        sets.append(f"lang=${idx}"); values.append(lang); idx += 1
    if notify_enabled is not None:
        sets.append(f"notify_enabled=${idx}"); values.append(notify_enabled); idx += 1
    if daily_digest is not None:
        sets.append(f"daily_digest=${idx}"); values.append(daily_digest); idx += 1
    if theme is not None:
        sets.append(f"theme=${idx}"); values.append(theme); idx += 1
    if weekly_retrospective is not None:
        sets.append(f"weekly_retrospective=${idx}"); values.append(weekly_retrospective); idx += 1
    if display_mode is not None:
        sets.append(f"display_mode=${idx}"); values.append(display_mode); idx += 1

    if sets:
        values.append(uid)
        await db.aexecute(
            f"UPDATE users SET {', '.join(sets)} WHERE user_id=${idx}",
            tuple(values),
        )

    cached = db.user_cache.get(uid)
    if cached:
        if timezone is not None:
            cached.timezone = timezone
        if channel_id is not None:
            cached.channel_id = channel_id
        if lang is not None:
            cached.lang = lang
        if theme is not None:
            cached.theme = theme
        if weekly_retrospective is not None:
            cached.weekly_retrospective = weekly_retrospective
        if display_mode is not None:
            cached.display_mode = display_mode
    else:
        db.user_cache.invalidate(uid)


async def get_user_weekly_retrospective(user_id) -> int:
    """Async: return user's weekly retrospective setting (1=enabled, 0=disabled, cache-first)."""
    from core.database import db
    uid = str(user_id)
    cached = db.user_cache.get(uid)
    if cached and hasattr(cached, "weekly_retrospective"):
        return cached.weekly_retrospective
    row = await _load_user_from_db_async(uid)
    if row and "weekly_retrospective" in row.keys():
        return 1 if row["weekly_retrospective"] is None else int(row["weekly_retrospective"])
    return 1


# ─────────────────────────────────────────────────────────────────────────────
# Date/time helpers
# ─────────────────────────────────────────────────────────────────────────────

import re as _re

_DATE_FORMATS = [
    # ── ISO / slash / dash ────────────────────────────────────────────────────
    "%d/%m/%Y %H:%M",
    "%d-%m-%Y %H:%M",
    "%Y-%m-%d %H:%M",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%Y-%m-%d",
    # Shorthand without year  — year is inferred below
    "%d/%m %H:%M",
    "%d/%m",
    # ── European dot format (German, Russian, etc.) ───────────────────────────
    "%d.%m.%Y %H:%M",
    "%d.%m.%Y",
    "%d.%m %H:%M",
    "%d.%m",
    # ── East Asian year-first formats (Japanese, Chinese) ────────────────────
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d",
    "%Y.%m.%d %H:%M",
    "%Y.%m.%d",
]

# Natural language relative day keywords for all 9 supported languages
# Maps lowercased keyword -> day offset (0 = today, 1 = tomorrow, 2 = day after tomorrow)
_NATURAL_DAYS_OFFSET: dict[str, int] = {
    # English
    "today": 0, "tomorrow": 1, "day after tomorrow": 2,
    # Thai
    "วันนี้": 0, "พรุ่งนี้": 1, "มะรืนนี้": 2,
    # German
    "heute": 0, "morgen": 1, "übermorgen": 2, "ubermorgen": 2,
    # Spanish
    "hoy": 0, "mañana": 1, "manana": 1, "pasado mañana": 2, "pasado manana": 2,
    # French
    "aujourd'hui": 0, "aujourdhui": 0, "demain": 1, "après-demain": 2, "apres-demain": 2,
    # Japanese
    "今日": 0, "明日": 1, "明後日": 2,
    # Korean
    "오늘": 0, "내일": 1, "모레": 2,
    # Chinese
    "今天": 0, "明天": 1, "后天": 2, "後天": 2,
    # Russian
    "сегодня": 0, "завтра": 1, "послезавтра": 2,
}

# Natural language weekday names across all 9 languages (0=Monday ... 6=Sunday)
_NATURAL_WEEKDAY_MAP: dict[str, int] = {
    # English
    "mon": 0, "monday": 0,
    "tue": 1, "tuesday": 1,
    "wed": 2, "wednesday": 2,
    "thu": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
    # Thai
    "จันทร์": 0, "วันจันทร์": 0,
    "อังคาร": 1, "วันอังคาร": 1,
    "พุธ": 2, "วันพุธ": 2,
    "พฤหัส": 3, "พฤหัสบดี": 3, "วันพฤหัส": 3, "วันพฤหัสบดี": 3,
    "ศุกร์": 4, "วันศุกร์": 4,
    "เสาร์": 5, "วันเสาร์": 5,
    "อาทิตย์": 6, "วันอาทิตย์": 6,
    # German
    "mo": 0, "montag": 0,
    "di": 1, "dienstag": 1,
    "mi": 2, "mittwoch": 2,
    "do": 3, "donnerstag": 3,
    "fr": 4, "freitag": 4,
    "sa": 5, "samstag": 5,
    "so": 6, "sonntag": 6,
    # Spanish
    "lun": 0, "lunes": 0,
    "mar": 1, "martes": 1,
    "mié": 2, "mie": 2, "miércoles": 2, "miercoles": 2,
    "jue": 3, "jueves": 3,
    "vie": 4, "viernes": 4,
    "sáb": 5, "sab": 5, "sábado": 5, "sabado": 5,
    "dom": 6, "domingo": 6,
    # French
    "lundi": 0,
    "mardi": 1,
    "mercredi": 2,
    "jeudi": 3,
    "vendredi": 4,
    "samedi": 5,
    "dimanche": 6,
    # Japanese
    "月曜": 0, "月曜日": 0, "月": 0,
    "火曜": 1, "火曜日": 1, "火": 1,
    "水曜": 2, "水曜日": 2, "水": 2,
    "木曜": 3, "木曜日": 3, "木": 3,
    "金曜": 4, "金曜日": 4, "金": 4,
    "土曜": 5, "土曜日": 5, "土": 5,
    "日曜": 6, "日曜日": 6, "日": 6,
    # Korean
    "월요일": 0, "월": 0,
    "화요일": 1, "화": 1,
    "수요일": 2, "수": 2,
    "목요일": 3, "목": 3,
    "금요일": 4, "금": 4,
    "토요일": 5, "토": 5,
    "일요일": 6, "일": 6,
    # Chinese
    "星期一": 0, "周一": 0, "礼拜一": 0,
    "星期二": 1, "周二": 1, "礼拜二": 1,
    "星期三": 2, "周三": 2, "礼拜三": 2,
    "星期四": 3, "周四": 3, "礼拜四": 3,
    "星期五": 4, "周五": 4, "礼拜五": 4,
    "星期六": 5, "周六": 5, "礼拜六": 5,
    "星期日": 6, "星期天": 6, "周日": 6, "周天": 6, "礼拜日": 6, "礼拜天": 6,
    # Russian
    "пн": 0, "понедельник": 0,
    "вт": 1, "вторник": 1,
    "ср": 2, "среда": 2,
    "чт": 3, "четверг": 3,
    "пт": 4, "пятница": 4,
    "сб": 5, "суббота": 5,
    "вс": 6, "воскресенье": 6,
}

# Pre-sorted tuples for O(1) module load instead of O(N log N) per parse_deadline call
_NATURAL_DAYS_SORTED = tuple(
    sorted(_NATURAL_DAYS_OFFSET.items(), key=lambda x: len(x[0]), reverse=True)
)
_NATURAL_WEEKDAY_SORTED = tuple(
    sorted(_NATURAL_WEEKDAY_MAP.items(), key=lambda x: len(x[0]), reverse=True)
)

_WEEKDAY_MAP = _NATURAL_WEEKDAY_MAP  # backward compatibility

_DELTA_RE = _re.compile(
    r"""^
    \+?(?P<value>\d+(?:\.\d+)?)    # integer or decimal number
    \s*(?P<unit>[hmsdw])             # h=hours m=minutes d=days w=weeks s=seconds
    $""",
    _re.VERBOSE | _re.IGNORECASE,
)
# Extended time regex: supports HH:MM, HH.MM, and optional Thai น. / น suffix
_TIME_RE = _re.compile(
    r"^(?P<h>\d{1,2})(?:[:.](?P<m>\d{2}))?"
    r"\s*(?P<ampm>a\.?m\.?|p\.?m\.?)?(?:น\.?)?$",
    _re.IGNORECASE,
)
_RELATIVE_DAYS_RE = _re.compile(
    r"^(?:in\s+)?(?P<days>\d+)\s+days?(?:\s+(?P<time>.+))?$",
    _re.IGNORECASE,
)
_RELATIVE_THAI_DAYS_RE = _re.compile(
    r"^อีก\s*(?P<days>\d+)\s*วัน(?:\s*(?P<time>.+))?$"
)
# Asian date pattern: supports Kanji/Hanzi (年/月/日) and Hangul (년/월/일)
# Year is optional — when omitted, current/next year is inferred.
# Optional whitespace between components is allowed.
_ASIAN_DATE_RE = _re.compile(
    r"^(?:(?P<year>\d{4})\s*(?:\u5e74|\ub144)\s*)?"
    r"(?P<month>\d{1,2})\s*(?:\u6708|\uc6d4)\s*"
    r"(?P<day>\d{1,2})\s*(?:\u65e5|\uc77c)"
    r"(?:\s+(?P<hour>\d{1,2}):(?P<minute>\d{2}))?$"
)


def parse_deadline(
    text: str,
    tz_name: str,
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    """Parse user text → UTC-aware datetime.

    Supported formats:
      Classic:     DD/MM/YYYY HH:MM  |  DD-MM-YYYY HH:MM  |  YYYY-MM-DD HH:MM
                   (date-only variants default to 23:59 local time)
      Shorthand:   DD/MM HH:MM       |  DD/MM
      Relative:    +2h  +30m  +3d  +1w  +45s
      Natural:     today [HH:MM]  |  tomorrow [HH:MM|5pm]  |  next monday  |  in 3 days
                   Supports noon/midnight and Thai relative days
                   Supports all 9 languages (TH, EN, DE, ES, FR, JA, KO, ZH, RU)
                   Weekdays across all 9 languages
      i18n extras:
        - Unspaced Asian keywords (e.g. พรุ่งนี้18:00, 明日18:00, 明天18:00)
        - Thai dot-time & น. suffix (18.00, 18.00น., 18:00น.)
        - Thai Buddhist Era (25/12/2569 → 25/12/2026)
        - European dot dates (DD.MM.YYYY, DD.MM)
        - East Asian year-first (YYYY/MM/DD, YYYY.MM.DD, YYYY年MM月DD日)

    Returns None on failure.
    """
    try:
        tz = pytz.timezone(tz_name)
    except pytz.exceptions.UnknownTimeZoneError:
        tz = pytz.utc

    raw = text.strip()
    now_utc = now or datetime.now(pytz.utc)
    if now_utc.tzinfo is None:
        now_utc = tz.localize(now_utc).astimezone(pytz.utc)
    else:
        now_utc = now_utc.astimezone(pytz.utc)
    now_local = now_utc.astimezone(tz)

    # ── 1. Relative delta  (+2h, +3d, +1w, +30m) ───────────────────────────
    m = _DELTA_RE.match(raw)
    if m:
        try:
            val = float(m.group("value"))
            unit = m.group("unit").lower()
            seconds = {
                "s": val,
                "m": val * 60,
                "h": val * 3600,
                "d": val * 86400,
                "w": val * 604800,
            }[unit]
            return now_utc + timedelta(seconds=seconds)
        except (OverflowError, ValueError):
            return None

    # ── 2. Asian date: YYYY年/년MM月/월DD日/일 [HH:MM]  (Kanji, Hanzi, Hangul)
    #    Year is optional — when missing, current/next year is inferred.
    km = _ASIAN_DATE_RE.match(raw)
    if km:
        year_str = km.group("year")
        month  = int(km.group("month"))
        day    = int(km.group("day"))
        hour   = int(km.group("hour"))   if km.group("hour")   else 23
        minute = int(km.group("minute")) if km.group("minute") else 59
        if year_str:
            year = int(year_str)
            if year >= 2400:  # Thai Buddhist Era
                year -= 543
        else:
            # Infer year: use current year, roll to next if date already past
            year = now_local.year
        try:
            naive = datetime(year, month, day, hour, minute)
            localized = tz.localize(naive)
            # Roll to next year for yearless shorthand that is already past
            if not year_str and localized.astimezone(pytz.utc) < now_utc:
                try:
                    naive = naive.replace(year=year + 1)
                except ValueError:
                    naive = naive.replace(year=year + 1, day=28)
                localized = tz.localize(naive)
            return localized.astimezone(pytz.utc)
        except ValueError:
            pass

    # ── 3. Natural language  (relative days, weekdays and common time phrases) ──
    lower_raw = raw.lower()
    base_date = None
    time_str = None

    # Check relative day keywords (pre-sorted longest first)
    for kw, offset in _NATURAL_DAYS_SORTED:
        # Match: exact, or keyword + space, or keyword immediately followed by digit (unspaced Asian)
        remainder = None
        if lower_raw == kw:
            remainder = ""
        elif lower_raw.startswith(kw + " "):
            remainder = lower_raw[len(kw):].strip()
        elif lower_raw.startswith(kw) and len(lower_raw) > len(kw) and lower_raw[len(kw)].isdigit():
            remainder = lower_raw[len(kw):]
        if remainder is not None:
            base_date = (now_local + timedelta(days=offset)).date()
            if remainder:
                time_str = remainder
            break

    if base_date is None:
        relative_match = _RELATIVE_DAYS_RE.match(lower_raw)
        if relative_match is None:
            relative_match = _RELATIVE_THAI_DAYS_RE.match(raw)
        if relative_match is not None:
            offset = int(relative_match.group("days"))
            if offset > 3650:
                return None
            base_date = (now_local + timedelta(days=offset)).date()
            time_str = relative_match.group("time")

    # If not a relative day, check weekday keywords (pre-sorted longest first)
    if base_date is None:
        weekday_text = lower_raw[5:] if lower_raw.startswith("next ") else lower_raw
        for kw, target_wd in _NATURAL_WEEKDAY_SORTED:
            remainder = None
            if weekday_text == kw:
                remainder = ""
            elif weekday_text.startswith(kw + " "):
                remainder = weekday_text[len(kw):].strip()
            elif weekday_text.startswith(kw) and len(weekday_text) > len(kw) and weekday_text[len(kw)].isdigit():
                remainder = weekday_text[len(kw):]
            if remainder is not None:
                current_wd = now_local.weekday()
                days_ahead = (target_wd - current_wd) % 7
                if days_ahead == 0:
                    days_ahead = 7  # next occurrence, not today
                base_date = (now_local + timedelta(days=days_ahead)).date()
                if remainder:
                    time_str = remainder
                break

    if base_date is not None:
        if time_str:
            parsed_time = _parse_natural_time(time_str)
            if parsed_time is None:
                return None
            hour, minute = parsed_time
        else:
            hour, minute = 23, 59

        naive = datetime(base_date.year, base_date.month, base_date.day, hour, minute)
        return tz.localize(naive).astimezone(pytz.utc)


    # ── 4. Classic, shorthand & extended date formats ────────────────────────
    for fmt in _DATE_FORMATS:
        try:
            if "%Y" not in fmt:
                # Prepend the current year to avoid the Python 3.15 deprecation
                # warning about parsing dates without a year being ambiguous.
                year_raw = f"{now_local.year}/{raw}"
                year_fmt = f"%Y/{fmt}"
                try:
                    naive = datetime.strptime(year_raw, year_fmt)
                except ValueError:
                    # If parsing failed on leap day (e.g. 29/02 in non-leap year), find next leap year
                    import calendar
                    y_candidate = now_local.year
                    while not calendar.isleap(y_candidate) and y_candidate < now_local.year + 8:
                        y_candidate += 1
                    naive = datetime.strptime(f"{y_candidate}/{raw}", year_fmt)
            else:
                # Convert Thai Buddhist Era 4-digit years (>= 2400) before strptime
                # so leap days like 29/02/2571 (BE) -> 29/02/2028 (CE) parse cleanly.
                normalized_raw = re.sub(
                    r"(?<!\d)(2[4-9]\d{2})(?!\d)",
                    lambda m_yr: str(int(m_yr.group(1)) - 543),
                    raw,
                )
                naive = datetime.strptime(normalized_raw, fmt)

            # Thai Buddhist Era safety net
            if naive.year >= 2400:
                naive = naive.replace(year=naive.year - 543)

            if "%H" not in fmt:
                naive = naive.replace(hour=23, minute=59)

            # Infer current/next year for shorthand formats missing the year
            if "%Y" not in fmt:
                # Roll over to next year if the resulting date is already past
                localized = tz.localize(naive)
                if localized.astimezone(pytz.utc) < now_utc:
                    try:
                        naive = naive.replace(year=naive.year + 1)
                    except ValueError:
                        # Feb 29 rollover to non-leap year falls back to Feb 28
                        naive = naive.replace(year=naive.year + 1, day=28)
            return tz.localize(naive).astimezone(pytz.utc)
        except (ValueError, OverflowError):
            continue

    return None


def _parse_natural_time(value: str) -> Optional[tuple[int, int]]:
    """Parse a 12/24-hour clock or common noon/midnight phrase."""
    raw_time = value.strip().lower()
    if raw_time.startswith("at "):
        raw_time = raw_time[3:].strip()
    if raw_time == "noon":
        return 12, 0
    if raw_time == "midnight":
        return 0, 0
    match = _TIME_RE.match(raw_time)
    if match is None:
        return None
    hour = int(match.group("h"))
    minute = int(match.group("m") or 0)
    meridiem = (match.group("ampm") or "").replace(".", "")
    if minute > 59:
        return None
    if meridiem:
        if not 1 <= hour <= 12:
            return None
        if meridiem == "am":
            hour = hour % 12
        else:
            hour = hour % 12 + 12
    elif hour > 23:
        return None
    return hour, minute


def format_deadline(dt_val: Any, tz_name: str) -> str:
    """Format stored UTC ISO or datetime → user's local timezone string."""
    try:
        if isinstance(dt_val, datetime):
            dt = dt_val
        elif isinstance(dt_val, str):
            dt = datetime.fromisoformat(dt_val)
        else:
            return str(dt_val or "")
        if dt.tzinfo is None:
            dt = pytz.utc.localize(dt)
        local = dt.astimezone(pytz.timezone(tz_name))
        return local.strftime("%d/%m/%Y %H:%M")
    except Exception:
        return str(dt_val or "")


def time_left_str(deadline_val: Any) -> str:
    """Human-readable time remaining (or overdue) from a stored UTC ISO string or datetime."""
    try:
        if isinstance(deadline_val, datetime):
            dt = deadline_val
        elif isinstance(deadline_val, str):
            dt = datetime.fromisoformat(deadline_val)
        else:
            return "?"
        if dt.tzinfo is None:
            dt = pytz.utc.localize(dt)
        delta = dt - datetime.now(pytz.utc)
        if delta.total_seconds() < 0:
            elapsed = -delta
            d, rem = divmod(int(elapsed.total_seconds()), 86400)
            h, rem = divmod(rem, 3600)
            m = rem // 60
            if d:
                return f"-{d}d {h}h"
            if h:
                return f"-{h}h {m}m"
            return f"-{m}m"
        d, rem = divmod(int(delta.total_seconds()), 86400)
        h, rem = divmod(rem, 3600)
        m = rem // 60
        parts = []
        if d:
            parts.append(f"{d}d")
        if h:
            parts.append(f"{h}h")
        if m and not d:
            parts.append(f"{m}m")
        return " ".join(parts) or "< 1m"
    except Exception:
        return "?"


def calculate_next_deadline(deadline_val: Any, recurring: str) -> Optional[str]:
    try:
        if isinstance(deadline_val, datetime):
            dt = deadline_val
        elif isinstance(deadline_val, str):
            dt = datetime.fromisoformat(deadline_val)
        else:
            return None
        if dt.tzinfo is None:
            dt = pytz.utc.localize(dt)
        if recurring == "daily":
            nxt = dt + timedelta(days=1)
        elif recurring == "weekly":
            nxt = dt + timedelta(weeks=1)
        elif recurring == "monthly":
            m = dt.month + 1
            y = dt.year
            if m > 12:
                m, y = 1, y + 1
            try:
                nxt = dt.replace(month=m, year=y)
            except ValueError:
                import calendar
                max_day = calendar.monthrange(y, m)[1]
                nxt = dt.replace(year=y, month=m, day=min(dt.day, max_day))
        else:
            return None
        return nxt.isoformat()
    except Exception as exc:
        log.error("calculate_next_deadline: %s", exc)
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Label helpers
# ─────────────────────────────────────────────────────────────────────────────

_PRIORITY_KEYS = {
    0: "priority_0",
    1: "priority_1",
    2: "priority_2",
    3: "priority_3",
    4: "priority_4",
    5: "priority_5",
    6: "priority_6",
    7: "priority_7",
}
_STATUS_KEYS = {
    "Pending":     "status_pending",
    "In_Progress": "status_in_progress",
    "In_Review":   "status_in_review",
    "Blocked":     "status_blocked",
    "Completed":   "status_completed",
    "Cancelled":   "status_cancelled",
    "Overdue":     "status_overdue",
}
_STATUS_FALLBACKS = {
    "In_Review": "🔎 In Review",
    "Blocked":   "⛔ Blocked",
}
_RECURRING_KEYS = {
    "daily":   "recurring_daily",
    "weekly":  "recurring_weekly",
    "monthly": "recurring_monthly",
}


def _prio_label(priority: int, lang: str) -> str:
    return t(_PRIORITY_KEYS.get(priority, "priority_0"), lang)


def _status_label(status: str, lang: str) -> str:
    key = _STATUS_KEYS.get(status, "status_pending")
    label = t(key, lang)
    if label == key and status in _STATUS_FALLBACKS:
        return _STATUS_FALLBACKS[status]
    return label


def _recurring_label(recurring: Optional[str], lang: str) -> str:
    if not recurring:
        return t("recurring_none", lang)
    return t(_RECURRING_KEYS.get(recurring, "recurring_none"), lang)


# ─────────────────────────────────────────────────────────────────────────────
# Embed builders
# ─────────────────────────────────────────────────────────────────────────────

def build_task_embed(row, lang: str, tz_name: str,
                     subtasks=None, category=None, checklists=None,
                     custom_fields=None, assignment_summary=None) -> discord.Embed:
    """
    Build a premium, visually hierarchical embed for a single task.
    Accepts pre-fetched subtasks/category to avoid blocking DB calls.
    """
    task_id   = row["task_id"]
    status    = row["status"]
    deadline  = row["deadline"]
    priority  = row["priority"]
    is_pinned = bool(row["is_pinned"]) if hasattr(row, "keys") and "is_pinned" in row.keys() else False

    # Determine effective status for colouring
    try:
        if isinstance(deadline, datetime):
            dt = deadline
        else:
            dt = datetime.fromisoformat(deadline)
        if dt.tzinfo is None:
            dt = pytz.utc.localize(dt)
        if dt < datetime.now(pytz.utc) and status in ("Pending", "In_Progress", "In_Review", "Blocked"):
            status = "Overdue"
    except Exception:
        pass

    color    = urgency_color(deadline, status)
    badge    = urgency_badge(deadline, status, lang)
    tl       = time_left_str(deadline)
    dl_fmt   = format_deadline(deadline, tz_name)
    ubar     = urgency_bar(deadline) if status not in ("Completed", "Cancelled") else ""

    # ── Title ──────────────────────────────────────────────────────────────────────
    pin_prefix   = "📌 " if is_pinned else ""
    badge_suffix = f"  {badge}" if badge else ""
    task_name    = row["task"]
    title_text   = f"{pin_prefix}#{task_id} — {task_name[:80]}{badge_suffix}"

    embed = discord.Embed(title=title_text, color=color)
    embed.timestamp = datetime.now(pytz.utc)  # live timestamp shown in footer

    # ── Row 1: Status | Priority ─────────────────────────────────────────────
    embed.add_field(
        name=t("task_detail_status", lang),
        value=_status_label(status, lang),
        inline=True,
    )
    embed.add_field(
        name=t("task_detail_priority", lang),
        value=_prio_label(priority, lang),
        inline=True,
    )
    if hasattr(row, "get"):
        raw_progress = row.get("progress_pct", 0)
    elif hasattr(row, "keys") and "progress_pct" in row.keys():
        raw_progress = row["progress_pct"]
    else:
        raw_progress = 0
    progress_pct = int(raw_progress or 0)
    embed.add_field(
        name=t("task_detail_progress", lang),
        value=percentage_progress_bar(progress_pct),
        inline=False,
    )

    # ── Row 2: Deadline with urgency bar ───────────────────────────────────────────
    dl_value = (
        f"📅 `{dl_fmt}`\n⏱️ {tl}"
        if deadline else f"📅 {t('task_no_deadline', lang)}"
    )
    if ubar:
        dl_value += f"\n{ubar}"
    embed.add_field(
        name=t("task_detail_deadline", lang),
        value=dl_value,
        inline=False,
    )

    # ── Description ──────────────────────────────────────────────────────────────────
    desc_val = row.get("description") if hasattr(row, "get") else (row["description"] if "description" in row else None)
    if desc_val:
        desc_display = desc_val[:500]
        # Use blockquote for better readability instead of codeblock
        desc_lines = "\n".join(f"> {line}" for line in desc_display.splitlines()) or f"> {desc_display}"
        if len(desc_lines) > 1024:
            desc_lines = desc_lines[:1021] + "..."
        embed.add_field(
            name=t("task_detail_desc", lang),
            value=desc_lines,
            inline=False,
        )
    source_message_url = row.get("source_message_url") if hasattr(row, "get") else None
    if source_message_url:
        embed.add_field(
            name=t("context_source_message", lang),
            value=f"[{t('context_jump_link', lang)}]({source_message_url})",
            inline=False,
        )

    # ── Tags ─────────────────────────────────────────────────────────────────
    tags_val = row.get("tags") if hasattr(row, "get") else (row["tags"] if "tags" in row else None)
    if tags_val:
        tag_display = "  ".join(
            f"`{tag.strip()}`"
            for tag in tags_val.split(",")
            if tag.strip()
        )
        if tag_display:
            if len(tag_display) > 1024:
                tag_display = tag_display[:1021] + "..."
            embed.add_field(name=t("task_detail_tags", lang), value=tag_display, inline=True)

    # ── Recurring ────────────────────────────────────────────────────────────
    rec_val = row.get("recurring") if hasattr(row, "get") else (row["recurring"] if "recurring" in row else None)
    if rec_val:
        embed.add_field(
            name=t("task_detail_recurring", lang),
            value=_recurring_label(rec_val, lang),
            inline=True,
        )

    # ── Subtask progress (pre-fetched) ──────────────────────────────────────────────
    if subtasks:
        total_sub = len(subtasks)
        done_sub = sum(1 for s in subtasks if (s.get("status") if hasattr(s, "get") else s["status"]) == "Completed")
        bar = progress_bar(done_sub, total_sub)
        sub_val = f"✅ {done_sub}/{total_sub}  {bar}"
        checklist_lines = []
        for s in subtasks[:10]:
            try:
                task_name = s.get("task") if hasattr(s, "get") else s["task"]
            except Exception:
                task_name = None
            if task_name:
                try:
                    s_id = s.get("task_id") if hasattr(s, "get") else s["task_id"]
                except Exception:
                    s_id = ""
                s_st = s.get("status") if hasattr(s, "get") else s["status"]
                icon = "✅" if s_st == "Completed" else "⏳"
                id_prefix = f"`#{s_id}` " if s_id else ""
                checklist_lines.append(f"{icon} {id_prefix}{task_name[:35]}")
        if len(subtasks) > 10:
            checklist_lines.append(t("subtasks_more", lang, count=len(subtasks) - 10))
        if checklist_lines:
            sub_val += "\n" + "\n".join(checklist_lines)
        if len(sub_val) > 1024:
            sub_val = sub_val[:1021] + "..."
        embed.add_field(
            name=t("task_detail_subtasks", lang),
            value=sub_val,
            inline=False,
        )

    # ── Category (pre-fetched) ───────────────────────────────────────────────
    if category:
        embed.add_field(
            name=t("task_detail_category", lang),
            value=f"{category['emoji']} {category['name']}",
            inline=True,
        )

    # ── Definition of Done (Checklists) ──────────────────────────────────────
    if checklists:
        done_chk = sum(
            1 for c in checklists
            if (c.get("is_done") if hasattr(c, "get") else getattr(c, "is_done", False))
        )
        total_chk = len(checklists)
        chk_bar = progress_bar(done_chk, total_chk)
        lines = []
        for c in checklists[:5]:
            is_c_done = c.get("is_done") if hasattr(c, "get") else getattr(c, "is_done", False)
            c_title = c.get("title") if hasattr(c, "get") else getattr(c, "title", "")
            lines.append(f"{'✅' if is_c_done else '⬜'} {c_title}")
        if len(checklists) > 5:
            lines.append(f"... +{len(checklists) - 5}")
        chk_value = f"{chk_bar}\n" + "\n".join(lines)
        if len(chk_value) > 1024:
            chk_value = chk_value[:1021] + "..."
        embed.add_field(
            name=f"📋 {t('dod_field_title', lang)} ({done_chk}/{total_chk})",
            value=chk_value,
            inline=False,
        )

    # ── Custom Dynamic Meta-Fields (JSONB EAV) ───────────────────────────────
    if custom_fields:
        cf_lines = [f"**{lbl}**: `{val}`" for lbl, val in custom_fields[:10]]
        if len(custom_fields) > 10:
            cf_lines.append(f"... +{len(custom_fields) - 10}")
        embed.add_field(
            name=f"🧩 {t('field_embed_section', lang)}",
            value="\n".join(cf_lines)[:1024],
            inline=False,
        )

    # ── Multi-Assignees, Roles & Sign-off Mode (Feature 39) ──────────────────
    if assignment_summary and (assignment_summary.user_ids or assignment_summary.role_ids):
        parts = []
        if assignment_summary.user_ids:
            parts.append("👥 " + ", ".join(format_user_display(u) for u in assignment_summary.user_ids[:10]))
        if assignment_summary.role_ids:
            parts.append("🎭 " + ", ".join(f"<@&{rid}>" for rid in assignment_summary.role_ids[:5]))
        mode_lbl = t("assign_mode_all" if assignment_summary.assignment_mode == "all_signoff" else "assign_mode_first", lang)
        parts.append(f"⚙️ `{mode_lbl}`")
        if assignment_summary.assignment_mode == "all_signoff":
            parts.append(
                f"✍️ {len(assignment_summary.signed_user_ids)}/{max(1, assignment_summary.total_required)}"
            )
        embed.add_field(
            name=f"👥 {t('assign_embed_section', lang)}",
            value="\n".join(parts)[:1024],
            inline=False,
        )

    def _fmt_ts(val) -> str:
        if not val:
            return ""
        if isinstance(val, datetime):
            dt = val if val.tzinfo else pytz.utc.localize(val)
            try:
                user_tz = pytz.timezone(tz_name)
                return dt.astimezone(user_tz).strftime("%d/%m/%Y %H:%M")
            except Exception:
                return dt.strftime("%d/%m/%Y %H:%M")
        elif isinstance(val, str):
            try:
                dt = datetime.fromisoformat(val)
                if dt.tzinfo is None:
                    dt = pytz.utc.localize(dt)
                user_tz = pytz.timezone(tz_name)
                return dt.astimezone(user_tz).strftime("%d/%m/%Y %H:%M")
            except Exception:
                return val[:16]
        return ""

    created_raw = row.get("created_at") if hasattr(row, "get") else (row["created_at"] if "created_at" in row else None)
    updated_raw = row.get("updated_at") if hasattr(row, "get") else (row["updated_at"] if "updated_at" in row else None)

    created = _fmt_ts(created_raw)
    updated = _fmt_ts(updated_raw)

    footer_parts = [f"🆔 #{task_id}"]
    if created:
        footer_parts.append(f"🕐 {t('task_detail_created', lang)}: {created} ({tz_name})")
    if updated and updated != created:
        footer_parts.append(f"✏️ {t('task_detail_updated', lang)}: {updated}")
    footer_parts.append(t("footer_text", lang))

    embed.set_footer(text="  •  ".join(footer_parts))
    return embed


def _compact_deadline_label(deadline_val, tz_name: str) -> str:
    """Format deadline concisely for mobile compact view (e.g., Today 18:00 or 12/11)."""
    if not deadline_val:
        return "—"
    try:
        tz = pytz.timezone(tz_name)
    except Exception:
        tz = pytz.utc
    try:
        dt = deadline_val if isinstance(deadline_val, datetime) else datetime.fromisoformat(str(deadline_val))
        if dt.tzinfo is None:
            dt = pytz.utc.localize(dt)
        local_dt = dt.astimezone(tz)
        local_now = datetime.now(pytz.utc).astimezone(tz)
        if local_dt.date() == local_now.date():
            return local_dt.strftime("%H:%M")
        return local_dt.strftime("%d/%m")
    except Exception:
        return "—"


def build_task_list_embed(
    tasks, page: int, total_pages: int,
    lang: str, tz_name: str, filter_label: str,
    total_count: int = 0, overdue_count: int = 0,
    display_mode: str = "standard",
) -> discord.Embed:
    """Build a paginated task list embed supporting both standard and mobile compact modes.

    Dynamic embed colour: reflects the most urgent pending task in the list.
    Adds a summary line showing total tasks and overdue count.
    """
    is_compact = (display_mode or "standard").lower() == "compact"

    # Compute dynamic colour from worst urgency in current page
    now = datetime.now(pytz.utc)
    worst_color = 0x5865F2  # default blurple
    if tasks:
        for row in tasks:
            if row["status"] not in ("Pending", "In_Progress", "In_Review", "Blocked", "Overdue"):
                continue
            c = urgency_color(row["deadline"], row["status"])
            # Priority: red > orange > yellow > blurple > green
            color_priority = {_C_OVERDUE: 5, _C_CRITICAL: 4, _C_WARNING: 3,
                              _C_UPCOMING: 2, _C_FINE: 1}.get(c, 0)
            worst_priority = {_C_OVERDUE: 5, _C_CRITICAL: 4, _C_WARNING: 3,
                              _C_UPCOMING: 2, _C_FINE: 1}.get(worst_color, 0)
            if color_priority > worst_priority:
                worst_color = c

    embed = discord.Embed(
        title=f"{t('tasks_title', lang)} › {filter_label}" if is_compact else f"{t('tasks_title', lang)}  ›  {filter_label}",
        color=worst_color,
    )

    if not tasks:
        embed.description = (
            f"\n> {t('tasks_empty', lang)}\n"
        )
    else:
        lines: list[str] = []

        # Summary line at top
        if total_count > 0:
            if is_compact:
                lines.append(f"`{total_count}t · 🚨{overdue_count}`")
            else:
                summary = t("tasks_summary", lang, total=total_count, overdue=overdue_count)
                lines.append(f"――― {summary} ―――")

        for row in tasks:
            tid  = row["task_id"]
            name = row["task"]

            try:
                dl_val = row["deadline"]
                if isinstance(dl_val, datetime):
                    dt = dl_val
                else:
                    dt = datetime.fromisoformat(dl_val)
                if dt.tzinfo is None:
                    dt = pytz.utc.localize(dt)
                is_overdue = dt < now and row["status"] in ("Pending", "In_Progress", "In_Review", "Blocked")
            except Exception:
                is_overdue = False

            _PRIO_ICONS = ["⬜", "🟦", "🟩", "🟨", "🟧", "🟥", "🔴", "🆘"]
            prio_icon = _PRIO_ICONS[min(row["priority"], 7)]
            if is_overdue:
                status_icon = "🚨"
            elif row["status"] == "Completed":
                status_icon = "✅"
            elif row["status"] == "Cancelled":
                status_icon = "❌"
            else:
                status_icon = "⏳"

            pin_icon = "📌" if (row.get("is_pinned") if hasattr(row, "get") else False) else ""

            if is_compact:
                compact_name = (name[:28] + "…") if len(name) > 28 else name
                short_dl = _compact_deadline_label(row["deadline"], tz_name)
                lines.append(f"{status_icon}{prio_icon}{pin_icon}`#{tid}` {compact_name} · `{short_dl}`")
            else:
                name_disp = (name[:48] + "…") if len(name) > 48 else name
                dl_str   = format_deadline(row["deadline"], tz_name)
                tl       = time_left_str(row["deadline"])
                pin_spaced = f" {pin_icon}" if pin_icon else ""
                deadline_line = (
                    f"📅 `{dl_str}`  ·  ⏱️ `{tl}`"
                    if row["deadline"] else f"📅 {t('task_no_deadline', lang)}"
                )
                lines.append(
                    f"{status_icon}{prio_icon}{pin_spaced} **#{tid}** {name_disp}\n"
                    f"   ╰ {deadline_line}"
                )

        desc_joined = "\n".join(lines) if is_compact else "\n\n".join(lines)
        embed.description = (desc_joined[:4093] + "...") if len(desc_joined) > 4096 else desc_joined

    page_str = f"📄 {page}/{total_pages}" if is_compact else f"📄 {page} / {total_pages}"
    embed.set_footer(text=page_str if is_compact else f"{page_str}  ·  {t('footer_text', lang)}")
    return embed


def format_duration(hours: float, lang: str) -> str:
    """Convert a floating-point number of hours to a human-readable duration string."""
    if hours <= 0:
        return t("duration_na", lang)
    total_mins = int(round(hours * 60))
    d = total_mins // (60 * 24)
    remaining = total_mins % (60 * 24)
    h = remaining // 60
    m = remaining % 60
    if d > 0:
        return t("duration_days", lang, d=d, h=h)
    if h > 0:
        return t("duration_hours", lang, h=h, m=m)
    return t("duration_mins", lang, m=max(m, 1))


def get_productivity_badge_tip(score: float, lang: str) -> tuple[str, str]:
    """Return (badge_text, tip_text) based on Productivity Score."""
    if score >= 90:
        return t("badge_master", lang), t("tip_master", lang)
    if score >= 75:
        return t("badge_pro", lang), t("tip_pro", lang)
    if score >= 60:
        return t("badge_achiever", lang), t("tip_achiever", lang)
    if score >= 40:
        return t("badge_rising", lang), t("tip_rising", lang)
    if score > 0:
        return t("badge_pacing", lang), t("tip_pacing", lang)
    return t("badge_new", lang), t("tip_new", lang)


def build_task_stats_embed(
    data: dict,
    lang: str,
    username: str,
    avatar_url: Optional[str] = None,
    view_mode: str = "overview",
) -> discord.Embed:
    """
    Build a premium Productivity Analytics embed for /task-stats.

    view_mode:
      "overview" — Completion rate, velocity, streak, pending/overdue
      "speed"    — On-time rate, turnaround, lead/lag margins
    """
    score  = data.get("productivity_score", 0.0)
    badge, tip = get_productivity_badge_tip(score, lang)

    if view_mode == "speed":
        # ── Speed & Timeliness tab ─────────────────────────────────────────────
        completed = data.get("completed", 0)
        on_time   = data.get("on_time_count", 0)
        late      = data.get("late_count", 0)
        on_rate   = data.get("on_time_rate", 0.0)
        late_rate = data.get("late_rate", 0.0)
        turn_hrs  = data.get("avg_turnaround_hours", 0.0)
        lead_hrs  = data.get("avg_lead_hours", 0.0)
        lag_hrs   = data.get("avg_lag_hours", 0.0)

        # Color based on on-time rate
        if on_rate >= 80:
            color = _C_FINE
        elif on_rate >= 50:
            color = _C_UPCOMING
        elif completed == 0:
            color = 0x5865F2
        else:
            color = _C_CRITICAL

        embed = discord.Embed(
            title=t("taskstats_speed_title", lang, username=username),
            color=color,
        )
        if avatar_url:
            embed.set_thumbnail(url=avatar_url)

        if completed == 0:
            embed.description = f"> {t('taskstats_no_completed', lang)}"
        else:
            # Build a timeliness bar
            bar = progress_bar(on_time, on_time + late)
            embed.description = f"> **{badge}**\n{bar}"

            embed.add_field(
                name=t("taskstats_ontime_label", lang),
                value=t("taskstats_ontime_value", lang, rate=on_rate, count=on_time),
                inline=True,
            )
            embed.add_field(
                name=t("taskstats_late_label", lang),
                value=t("taskstats_late_value", lang, rate=late_rate, count=late),
                inline=True,
            )
            embed.add_field(name="\u200B", value="\u200B", inline=True)  # spacer

            embed.add_field(
                name=t("taskstats_turnaround_label", lang),
                value=t("taskstats_turnaround_value", lang,
                        hours=format_duration(turn_hrs, lang)),
                inline=True,
            )
            if lead_hrs > 0:
                embed.add_field(
                    name=t("taskstats_lead_label", lang),
                    value=t("taskstats_lead_value", lang,
                            hours=format_duration(lead_hrs, lang)),
                    inline=True,
                )
            if lag_hrs > 0:
                embed.add_field(
                    name=t("taskstats_lag_label", lang),
                    value=t("taskstats_lag_value", lang,
                            hours=format_duration(lag_hrs, lang)),
                    inline=True,
                )

        embed.add_field(
            name=t("taskstats_tip_label", lang),
            value=f"> {tip}",
            inline=False,
        )

    else:
        # ── Overview tab (default) ─────────────────────────────────────────────
        total   = data.get("total", 0)
        done    = data.get("completed", 0)
        pending = data.get("pending", 0)
        overdue = data.get("overdue", 0)
        v7      = data.get("done_7d", 0)
        v30     = data.get("done_30d", 0)
        streak  = data.get("streak_days", 0)
        comp_rate = data.get("completion_rate", 0.0)

        # Dynamic color from score
        if score >= 80:
            color = _C_FINE
        elif score >= 50:
            color = _C_UPCOMING
        elif overdue > 0:
            color = _C_CRITICAL
        else:
            color = 0x5865F2

        embed = discord.Embed(
            title=t("taskstats_title", lang, username=username),
            color=color,
        )
        if avatar_url:
            embed.set_thumbnail(url=avatar_url)

        # Score + badge as description
        embed.description = (
            f"> {t('taskstats_score_label', lang)}: "
            f"**{score}/100**  {badge}\n"
            f"{progress_bar(int(score), 100)}"
        )

        # Completion rate
        embed.add_field(
            name=t("taskstats_completion_label", lang),
            value=t("taskstats_completion_value", lang,
                    rate=comp_rate, done=done, total=total),
            inline=True,
        )

        # Streak
        embed.add_field(
            name=t("taskstats_streak_label", lang),
            value=t("taskstats_streak_value", lang, days=streak),
            inline=True,
        )
        embed.add_field(name="\u200B", value="\u200B", inline=True)  # spacer

        # Velocity
        embed.add_field(
            name=t("taskstats_velocity_label", lang),
            value=t("taskstats_velocity_value", lang, v7=v7, v30=v30),
            inline=False,
        )

        # Pending / Overdue status bar
        embed.add_field(
            name="\u200B",
            value=t("taskstats_pending_overdue", lang,
                    pending=pending, overdue=overdue),
            inline=False,
        )

        # Personalized tip
        embed.add_field(
            name=t("taskstats_tip_label", lang),
            value=f"> {tip}",
            inline=False,
        )

    embed.set_footer(text=t("footer_text", lang))
    return embed


def build_stats_embed(stats: dict[str, int], lang: str, username: str,
                      avatar_url: Optional[str] = None) -> discord.Embed:
    """Build a premium stats embed with progress bar, dynamic header, and breakdown."""
    total     = stats.get("total", 0)
    done      = stats.get("completed", 0)
    pending   = stats.get("pending", 0)
    overdue   = stats.get("overdue", 0)
    pinned    = stats.get("pinned", 0)
    cancelled = stats.get("cancelled", 0)

    if total == 0:
        color = _C_COMPLETED
    elif overdue > 0:
        color = _C_CRITICAL
    elif done == total:
        color = _C_FINE
    else:
        color = _C_UPCOMING

    # Dynamic header message based on current state
    if total == 0:
        header = t("stats_header_empty", lang)
    elif overdue > 0:
        header = t("stats_header_overdue", lang, overdue=overdue)
    elif done == total and total > 0:
        header = t("stats_header_all_done", lang)
    else:
        header = t("stats_header_on_track", lang)

    embed = discord.Embed(
        title=f"{t('stats_title', lang)}  ·  {username}",
        description=f"> **{header}**",
        color=color,
    )

    # Optional: set user avatar as thumbnail
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)

    # Completion progress bar
    bar = progress_bar(done, total)
    embed.add_field(
        name=t("stats_completion_rate", lang),
        value=bar,
        inline=False,
    )

    # 3-column breakdown grouped logically:
    # Row 1: Active / Immediate attention
    embed.add_field(name=f"⏳ {t('stats_pending', lang)}",   value=f"**{pending}**",   inline=True)
    embed.add_field(name=f"🚨 {t('stats_overdue', lang)}",   value=f"**{overdue}**",   inline=True)
    embed.add_field(name="📌 Pinned",                        value=f"**{pinned}**",    inline=True)
    # Row 2: Finished / Lifetime totals
    embed.add_field(name=f"✅ {t('stats_completed', lang)}", value=f"**{done}**",      inline=True)
    embed.add_field(name=f"❌ {t('stats_cancelled', lang)}",  value=f"**{cancelled}**", inline=True)
    embed.add_field(name=f"📝 {t('stats_total', lang)}",     value=f"**{total}**",     inline=True)

    # Motivational note
    if total == 0:
        note = t("stats_note_empty", lang)
    elif overdue > 0:
        note = t("stats_note_overdue", lang, overdue=overdue)
    elif done == total and total > 0:
        note = t("stats_note_all_done", lang)
    else:
        pct = int(done / total * 100) if total else 0
        note = t("stats_note_progress", lang, pct=pct)
    embed.add_field(name="\u200B", value=f"> {note}", inline=False)

    embed.set_footer(text=t("footer_text", lang))
    return embed


# ─────────────────────────────────────────────────────────────────────────────
# CSV export
# ─────────────────────────────────────────────────────────────────────────────

def build_csv_export(tasks, tz_name: str) -> io.BytesIO:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow([
        "ID", "Task", "Status", "Priority", "Deadline", "Recurring",
        "Category", "Tags", "Description", "Pinned", "Created",
    ])
    def _sanitize_csv_cell(val: Any) -> Any:
        if isinstance(val, str):
            stripped = val.lstrip(" \t\r\n")
            if stripped.startswith(("=", "+", "-", "@")) or val.startswith(("\t", "\r")):
                return "'" + val
        return val

    def _row_val(r: Any, key: str, default: Any = "") -> Any:
        if hasattr(r, "get"):
            val = r.get(key, default)
            return default if val is None else val
        if hasattr(r, "keys") and key in r.keys():
            val = r[key]
            return default if val is None else val
        try:
            val = r[key]
            return default if val is None else val
        except (KeyError, IndexError, TypeError):
            return default

    for row in tasks:
        created_val = _row_val(row, "created_at", None)
        if isinstance(created_val, datetime):
            if created_val.tzinfo is None:
                created_val = pytz.utc.localize(created_val)
            try:
                user_tz = pytz.timezone(tz_name)
                created_str = created_val.astimezone(user_tz).strftime("%d/%m/%Y %H:%M")
            except Exception:
                created_str = created_val.strftime("%d/%m/%Y %H:%M")
        else:
            created_str = str(created_val or "")

        w.writerow([
            _row_val(row, "task_id", ""),
            _sanitize_csv_cell(_row_val(row, "task", "")),
            _row_val(row, "status", ""),
            _row_val(row, "priority", 0),
            format_deadline(_row_val(row, "deadline", None), tz_name),
            _row_val(row, "recurring", "") or "",
            _row_val(row, "category_id", "") or "",
            _sanitize_csv_cell(_row_val(row, "tags", "") or ""),
            _sanitize_csv_cell((str(_row_val(row, "description", "") or "")).replace("\n", " ")),
            bool(_row_val(row, "is_pinned", 0)),
            created_str,
        ])
    return io.BytesIO(out.getvalue().encode("utf-8-sig"))  # BOM for Excel
