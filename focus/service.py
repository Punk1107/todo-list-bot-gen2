"""
focus/service.py — Domain Services & Pure Math Engines for Gen 6.0 Pillar 5.

Covers:
  - Feature 24: Synchronized Co-Working Pomodoro Lobbies & +25% Co-op EXP Bonus
  - Feature 25: Flow-State Auto-Extend ("Keep Going" +15m buffer)
  - Feature 26: Adaptive Focus Profiles (Classic 25/5, Deep Work 50/10, Ultradian 90/20, Micro-Sprint 15/3, Custom)
  - Feature 27: Distraction Log, Voice AFK Guard & Feature 106 Shannon Entropy Fragmentation Index
  - Feature 28: Deep-Work Hour Milestones (10h, 50h, 100h, 500h) & Continuous Focus Streak
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
from typing import Any, Optional

import pytz

from core.database import db
from gamification.rpg import EXP_POMODORO

log = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

FOCUS_PRESETS: dict[str, tuple[int, int, str]] = {
    "classic": (25, 5, "🍅 Classic Pomodoro (25/5)"),
    "deep_work": (50, 10, "🧠 Deep Work (50/10)"),
    "ultradian": (90, 20, "🌊 Ultradian Rhythm (90/20)"),
    "micro_sprint": (15, 3, "⚡ Micro-Sprint (15/3)"),
}

FLOW_EXTEND_MINUTES = 15
MAX_FLOW_EXTENSIONS = 4
COOP_EXP_MULTIPLIER = 1.25

DEEP_WORK_MILESTONES: tuple[tuple[str, int, str, str], ...] = (
    ("10h", 10, "🥉", "Deep Focus Apprentice (10h)"),
    ("50h", 50, "🥈", "Flow Craftsman (50h)"),
    ("100h", 100, "🥇", "Deep-Work Master (100h)"),
    ("500h", 500, "💎", "Grand Focus Sage (500h)"),
)

DISTRACTION_CATEGORIES: dict[str, tuple[str, str]] = {
    "meeting": ("📅", "Meeting / Call"),
    "lost_focus": ("💭", "Lost Focus / Drift"),
    "urgent_task": ("🚨", "Urgent Task Interrupt"),
    "notification": ("🔔", "Chat / Notification"),
    "break": ("☕", "Unplanned Break"),
    "other": ("📝", "Other"),
}


# ── Dataclasses ───────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class FocusProfile:
    user_id: str
    preset: str = "classic"
    work_minutes: int = 25
    break_minutes: int = 5
    daily_goal_minutes: int = 25


@dataclass(frozen=True)
class FlowExtendResult:
    session_id: int
    task_name: str
    extra_minutes: int
    new_ends_at: datetime
    extended_minutes: int
    extension_count: int


@dataclass(frozen=True)
class FocusLobbyState:
    lobby_id: int
    guild_id: str
    channel_id: str
    message_id: Optional[str]
    host_id: str
    topic: str
    work_minutes: int
    break_minutes: int
    phase: str  # waiting | work | break | closed
    current_round: int
    phase_started_at: Optional[datetime]
    phase_ends_at: Optional[datetime]
    members: tuple[str, ...]


@dataclass(frozen=True)
class FragmentationReport:
    total_distractions: int
    entropy_bits: float
    normalized_entropy: float  # 0.0 .. 1.0
    interruptions_per_hour: float
    level: str                 # Laser Focused | Moderate Switching | High Fragmentation
    top_category: Optional[str]
    category_counts: dict[str, int]


@dataclass(frozen=True)
class FocusMilestoneSnapshot:
    user_id: str
    total_focus_seconds: int
    focus_streak_days: int
    longest_focus_streak: int
    today_focus_seconds: int
    daily_goal_minutes: int
    last_focus_date: Optional[date]
    unlocked_badges: tuple[str, ...]
    newly_unlocked: tuple[str, ...] = ()

    @property
    def total_hours(self) -> float:
        return round(self.total_focus_seconds / 3600.0, 2)

    @property
    def next_milestone(self) -> Optional[tuple[str, int, str, str]]:
        unlocked = set(self.unlocked_badges)
        for m in DEEP_WORK_MILESTONES:
            if m[0] not in unlocked:
                return m
        return None


# ── Feature 26: Adaptive Focus Profiles ───────────────────────────────────────

async def get_user_focus_profile(user_id: str) -> FocusProfile:
    row = await db.fetchone(
        """
        SELECT user_id, preset, work_minutes, break_minutes, daily_goal_minutes
          FROM focus_profiles
         WHERE user_id = $1
        """,
        (str(user_id),),
    )
    if not row:
        return FocusProfile(user_id=str(user_id))
    return FocusProfile(
        user_id=str(row["user_id"]),
        preset=str(row.get("preset") or "classic"),
        work_minutes=int(row.get("work_minutes") or 25),
        break_minutes=int(row.get("break_minutes") or 5),
        daily_goal_minutes=int(row.get("daily_goal_minutes") or 25),
    )


async def save_user_focus_profile(
    user_id: str,
    *,
    preset: str = "classic",
    work_minutes: Optional[int] = None,
    break_minutes: Optional[int] = None,
    daily_goal_minutes: Optional[int] = None,
) -> FocusProfile:
    p = str(preset).lower().strip()
    if p in FOCUS_PRESETS:
        wm, bm, _ = FOCUS_PRESETS[p]
    elif p == "custom":
        if work_minutes is None or break_minutes is None:
            raise ValueError("Custom profile requires both work_minutes (5-180) and break_minutes (1-60).")
        wm = int(work_minutes)
        bm = int(break_minutes)
    else:
        raise ValueError(f"Unsupported focus preset: {preset!r}")

    if not (5 <= wm <= 180):
        raise ValueError("work_minutes must be between 5 and 180.")
    if not (1 <= bm <= 60):
        raise ValueError("break_minutes must be between 1 and 60.")

    current = await get_user_focus_profile(user_id)
    goal = int(daily_goal_minutes) if daily_goal_minutes is not None else current.daily_goal_minutes
    if not (10 <= goal <= 480):
        raise ValueError("daily_goal_minutes must be between 10 and 480.")

    await db.aexecute(
        """
        INSERT INTO focus_profiles (user_id, preset, work_minutes, break_minutes, daily_goal_minutes, updated_at)
        VALUES ($1, $2, $3, $4, $5, NOW())
        ON CONFLICT (user_id) DO UPDATE SET
            preset = EXCLUDED.preset,
            work_minutes = EXCLUDED.work_minutes,
            break_minutes = EXCLUDED.break_minutes,
            daily_goal_minutes = EXCLUDED.daily_goal_minutes,
            updated_at = NOW()
        """,
        (str(user_id), p, wm, bm, goal),
    )
    db.query_cache.invalidate_table("focus_profiles")
    return FocusProfile(
        user_id=str(user_id),
        preset=p,
        work_minutes=wm,
        break_minutes=bm,
        daily_goal_minutes=goal,
    )


# ── Feature 25: Flow-State Auto-Extend ("Keep Going" Buffer) ──────────────────

async def extend_focus_session(
    session_id: int,
    user_id: str,
    extra_minutes: int = FLOW_EXTEND_MINUTES,
    *,
    now: Optional[datetime] = None,
) -> FlowExtendResult:
    """
    Extend an active focus session into Flow-State (+15m continuous work inside same session_id).
    Raises ValueError on invalid/stopped session or if MAX_FLOW_EXTENSIONS reached.
    """
    extra = max(5, min(60, int(extra_minutes)))
    ts = now or datetime.now(timezone.utc)
    new_end = ts + timedelta(minutes=extra)

    async with db.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                SELECT fs.session_id, fs.user_id, fs.status, fs.phase,
                       COALESCE(fs.extended_minutes, 0) AS extended_minutes,
                       COALESCE(fs.extension_count, 0) AS extension_count,
                       t.task
                  FROM focus_sessions fs
                  JOIN tasks t ON t.task_id = fs.task_id
                 WHERE fs.session_id = $1 AND fs.user_id = $2
                 FOR UPDATE OF fs
                """,
                int(session_id),
                str(user_id),
            )
            if not row or row["status"] != "active":
                raise ValueError("This focus session is no longer active.")
            ext_cnt = int(row["extension_count"])
            if ext_cnt >= MAX_FLOW_EXTENSIONS:
                raise ValueError(f"Maximum flow extensions ({MAX_FLOW_EXTENSIONS}) reached — time for a healthy break!")

            new_ext_mins = int(row["extended_minutes"]) + extra
            new_ext_cnt = ext_cnt + 1
            await conn.execute(
                """
                UPDATE focus_sessions
                   SET phase = 'work',
                       phase_started_at = $1,
                       phase_ends_at = $2,
                       notification_pending = FALSE,
                       extended_minutes = $3,
                       extension_count = $4,
                       updated_at = NOW()
                 WHERE session_id = $5
                """,
                ts,
                new_end,
                new_ext_mins,
                new_ext_cnt,
                int(session_id),
            )
            task_name = str(row["task"])

    db.query_cache.invalidate_table("focus_sessions")
    return FlowExtendResult(
        session_id=int(session_id),
        task_name=task_name,
        extra_minutes=extra,
        new_ends_at=new_end,
        extended_minutes=new_ext_mins,
        extension_count=new_ext_cnt,
    )


# ── Feature 24: Synchronized Co-Working Pomodoro Lobbies ──────────────────────

def coop_exp_for_round(member_count: int) -> int:
    """Return EXP awarded per participant: +25% Co-op Bonus when >= 2 members work together."""
    if int(member_count) >= 2:
        return int(round(EXP_POMODORO * COOP_EXP_MULTIPLIER))
    return EXP_POMODORO


def _to_utc_opt(raw: Any) -> Optional[datetime]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


async def _hydrate_lobby(row: dict[str, Any]) -> FocusLobbyState:
    lid = int(row["lobby_id"])
    m_rows = await db.fetchall(
        "SELECT user_id FROM focus_lobby_members WHERE lobby_id = $1 ORDER BY joined_at ASC",
        (lid,),
    )
    members = tuple(str(r["user_id"]) for r in (m_rows or []))
    return FocusLobbyState(
        lobby_id=lid,
        guild_id=str(row["guild_id"]),
        channel_id=str(row["channel_id"]),
        message_id=str(row["message_id"]) if row.get("message_id") is not None else None,
        host_id=str(row["host_id"]),
        topic=str(row.get("topic") or "Co-Working Focus Session"),
        work_minutes=int(row.get("work_minutes") or 25),
        break_minutes=int(row.get("break_minutes") or 5),
        phase=str(row.get("phase") or "waiting"),
        current_round=int(row.get("current_round") or 0),
        phase_started_at=_to_utc_opt(row.get("phase_started_at")),
        phase_ends_at=_to_utc_opt(row.get("phase_ends_at")),
        members=members,
    )


async def create_lobby(
    guild_id: str,
    channel_id: str,
    host_id: str,
    *,
    topic: str = "Co-Working Focus Session",
    work_minutes: int = 25,
    break_minutes: int = 5,
) -> FocusLobbyState:
    wm = max(5, min(180, int(work_minutes)))
    bm = max(1, min(60, int(break_minutes)))
    clean_topic = (topic or "Co-Working Focus Session").strip()[:100]

    async with db.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                INSERT INTO focus_lobbies (guild_id, channel_id, host_id, topic, work_minutes, break_minutes, phase)
                VALUES ($1, $2, $3, $4, $5, $6, 'waiting')
                RETURNING *
                """,
                str(guild_id),
                str(channel_id),
                str(host_id),
                clean_topic,
                wm,
                bm,
            )
            lid = int(row["lobby_id"])
            await conn.execute(
                """
                INSERT INTO focus_lobby_members (lobby_id, user_id)
                VALUES ($1, $2)
                ON CONFLICT (lobby_id, user_id) DO NOTHING
                """,
                lid,
                str(host_id),
            )
    db.query_cache.invalidate_tables(["focus_lobbies", "focus_lobby_members"])
    return await _hydrate_lobby(dict(row))


async def set_lobby_message_id(lobby_id: int, message_id: str) -> None:
    await db.aexecute(
        "UPDATE focus_lobbies SET message_id = $1, updated_at = NOW() WHERE lobby_id = $2",
        (str(message_id), int(lobby_id)),
    )
    db.query_cache.invalidate_table("focus_lobbies")


async def get_lobby(lobby_id: int) -> Optional[FocusLobbyState]:
    row = await db.fetchone(
        "SELECT * FROM focus_lobbies WHERE lobby_id = $1",
        (int(lobby_id),),
    )
    if not row:
        return None
    return await _hydrate_lobby(dict(row))


async def get_active_guild_lobby(guild_id: str) -> Optional[FocusLobbyState]:
    row = await db.fetchone(
        """
        SELECT * FROM focus_lobbies
         WHERE guild_id = $1 AND phase IN ('waiting', 'work', 'break')
         ORDER BY lobby_id DESC
         LIMIT 1
        """,
        (str(guild_id),),
    )
    if not row:
        return None
    return await _hydrate_lobby(dict(row))


async def get_due_active_lobbies(now: Optional[datetime] = None) -> list[FocusLobbyState]:
    ts = now or datetime.now(timezone.utc)
    rows = await db.fetchall(
        """
        SELECT * FROM focus_lobbies
         WHERE phase IN ('work', 'break')
           AND phase_ends_at IS NOT NULL
           AND phase_ends_at <= $1
         LIMIT 50
        """,
        (ts,),
    )
    out: list[FocusLobbyState] = []
    for r in rows or []:
        out.append(await _hydrate_lobby(dict(r)))
    return out


async def join_lobby(lobby_id: int, user_id: str) -> Optional[FocusLobbyState]:
    row = await db.fetchone(
        "SELECT * FROM focus_lobbies WHERE lobby_id = $1 AND phase <> 'closed'",
        (int(lobby_id),),
    )
    if not row:
        return None
    await db.aexecute(
        """
        INSERT INTO focus_lobby_members (lobby_id, user_id)
        VALUES ($1, $2)
        ON CONFLICT (lobby_id, user_id) DO NOTHING
        """,
        (int(lobby_id), str(user_id)),
    )
    db.query_cache.invalidate_table("focus_lobby_members")
    return await _hydrate_lobby(dict(row))


async def leave_lobby(lobby_id: int, user_id: str) -> Optional[FocusLobbyState]:
    await db.aexecute(
        "DELETE FROM focus_lobby_members WHERE lobby_id = $1 AND user_id = $2",
        (int(lobby_id), str(user_id)),
    )
    db.query_cache.invalidate_table("focus_lobby_members")
    return await get_lobby(lobby_id)


async def start_lobby_round(lobby_id: int, *, now: Optional[datetime] = None) -> Optional[FocusLobbyState]:
    ts = now or datetime.now(timezone.utc)
    row = await db.fetchone(
        """
        UPDATE focus_lobbies
           SET phase = 'work',
               current_round = current_round + 1,
               phase_started_at = $2,
               phase_ends_at = $2 + (work_minutes || ' minutes')::interval,
               updated_at = NOW()
         WHERE lobby_id = $1 AND phase IN ('waiting', 'break')
         RETURNING *
        """,
        (int(lobby_id), ts),
    )
    if not row:
        return None
    db.query_cache.invalidate_table("focus_lobbies")
    return await _hydrate_lobby(dict(row))


async def advance_lobby_phase(
    lobby_id: int,
    expected_phase: str,
    *,
    now: Optional[datetime] = None,
) -> Optional[tuple[FocusLobbyState, str]]:
    """
    Atomically advance a due lobby from work -> break or break -> work.
    Returns (new_state, completed_phase) or None if already advanced by another worker.
    """
    ts = now or datetime.now(timezone.utc)
    next_phase = "break" if expected_phase == "work" else "work"
    round_inc = 0 if next_phase == "break" else 1
    dur_col = "break_minutes" if next_phase == "break" else "work_minutes"

    row = await db.fetchone(
        f"""
        UPDATE focus_lobbies
           SET phase = $2,
               current_round = current_round + $3,
               phase_started_at = $4,
               phase_ends_at = $4 + ({dur_col} || ' minutes')::interval,
               updated_at = NOW()
         WHERE lobby_id = $1 AND phase = $5
         RETURNING *
        """,
        (int(lobby_id), next_phase, round_inc, ts, expected_phase),
    )
    if not row:
        return None

    if expected_phase == "work":
        await db.aexecute(
            "UPDATE focus_lobby_members SET rounds_completed = rounds_completed + 1 WHERE lobby_id = $1",
            (int(lobby_id),),
        )
    db.query_cache.invalidate_tables(["focus_lobbies", "focus_lobby_members"])
    return await _hydrate_lobby(dict(row)), expected_phase


async def close_lobby(lobby_id: int) -> bool:
    res = await db.aexecute(
        "UPDATE focus_lobbies SET phase = 'closed', phase_ends_at = NULL, updated_at = NOW() WHERE lobby_id = $1 AND phase <> 'closed'",
        (int(lobby_id),),
    )
    db.query_cache.invalidate_table("focus_lobbies")
    return not str(res).endswith(" 0")


# ── Feature 27 & Feature 106: Distraction Log, Voice AFK Guard & Shannon Entropy ─

def classify_distraction_category(reason: str) -> str:
    """Classify free-text distraction reason (Thai & English) into canonical categories."""
    low = (reason or "").strip().lower()
    if not low:
        return "other"
    if any(k in low for k in ("ประชุม", "meet", "call", "sync", "โทร", "ลูกค้า", "standup")):
        return "meeting"
    if any(k in low for k in ("สมาธิ", "หลุด", "เบื่อ", "ง่วง", "drift", "focus", "tired", "distract", "scroll")):
        return "lost_focus"
    if any(k in low for k in ("ด่วน", "แทรก", "urgent", "hotfix", "bug", "prod", "งานอื่น")):
        return "urgent_task"
    if any(k in low for k in ("แจ้งเตือน", "แชท", "chat", "ping", "dm", "notif", "line", "slack", "discord")):
        return "notification"
    if any(k in low for k in ("พัก", "น้ำ", "ห้องน้ำ", "กาแฟ", "break", "coffee", "rest", "eat")):
        return "break"
    return "other"


def compute_fragmentation_entropy(
    category_counts: dict[str, int],
    focus_hours: float = 0.0,
) -> FragmentationReport:
    """
    Feature 106 — Shannon Entropy Fragmentation Index:
      H = -sum(p_i * log2(p_i))
      H_norm = H / log2(max(2, K)) in [0, 1]
    Combined with interruption density lambda_int = total / max(0.5, focus_hours).
    """
    clean = {str(k): int(v) for k, v in category_counts.items() if int(v) > 0}
    total = sum(clean.values())
    if total == 0:
        return FragmentationReport(
            total_distractions=0,
            entropy_bits=0.0,
            normalized_entropy=0.0,
            interruptions_per_hour=0.0,
            level="Laser Focused",
            top_category=None,
            category_counts={},
        )

    h = 0.0
    for cnt in clean.values():
        p = cnt / total
        h -= p * math.log2(p)

    k = len(clean)
    h_norm = h / math.log2(k) if k >= 2 else 0.0
    h_norm = max(0.0, min(1.0, h_norm))

    rate = total / max(0.5, float(focus_hours))
    if total <= 2 and rate < 0.75:
        level = "Laser Focused"
    elif (h_norm >= 0.70 and total >= 5) or rate >= 2.0:
        level = "High Fragmentation"
    else:
        level = "Moderate Switching"

    top_cat = max(clean.items(), key=lambda kv: (kv[1], kv[0]))[0]
    return FragmentationReport(
        total_distractions=total,
        entropy_bits=round(h, 3),
        normalized_entropy=round(h_norm, 3),
        interruptions_per_hour=round(rate, 2),
        level=level,
        top_category=top_cat,
        category_counts=clean,
    )


async def get_guard_settings(user_id: str) -> tuple[bool, int]:
    row = await db.fetchone(
        "SELECT enabled, afk_grace_seconds FROM focus_guard_settings WHERE user_id = $1",
        (str(user_id),),
    )
    if not row:
        return True, 60
    return bool(row.get("enabled", True)), int(row.get("afk_grace_seconds") or 60)


async def set_guard_settings(
    user_id: str,
    *,
    enabled: Optional[bool] = None,
    afk_grace_seconds: Optional[int] = None,
) -> tuple[bool, int]:
    cur_en, cur_grace = await get_guard_settings(user_id)
    new_en = cur_en if enabled is None else bool(enabled)
    new_grace = cur_grace if afk_grace_seconds is None else max(15, min(600, int(afk_grace_seconds)))
    await db.aexecute(
        """
        INSERT INTO focus_guard_settings (user_id, enabled, afk_grace_seconds, updated_at)
        VALUES ($1, $2, $3, NOW())
        ON CONFLICT (user_id) DO UPDATE SET
            enabled = EXCLUDED.enabled,
            afk_grace_seconds = EXCLUDED.afk_grace_seconds,
            updated_at = NOW()
        """,
        (str(user_id), new_en, new_grace),
    )
    db.query_cache.invalidate_table("focus_guard_settings")
    return new_en, new_grace


async def log_distraction(
    user_id: str,
    *,
    reason: str = "",
    category: Optional[str] = None,
    source: str = "manual",
    session_id: Optional[int] = None,
    elapsed_seconds: int = 0,
) -> int:
    src = source if source in ("stop_early", "voice_afk", "manual") else "manual"
    clean_reason = (reason or "").strip()[:300]
    cat = (category or "").strip().lower()
    if cat not in DISTRACTION_CATEGORIES:
        cat = classify_distraction_category(clean_reason)

    row = await db.fetchone(
        """
        INSERT INTO focus_distractions (user_id, session_id, source, category, reason, elapsed_seconds)
        VALUES ($1, $2, $3, $4, $5, $6)
        RETURNING distraction_id
        """,
        (str(user_id), session_id, src, cat, clean_reason, max(0, int(elapsed_seconds))),
    )
    db.query_cache.invalidate_table("focus_distractions")
    return int(row["distraction_id"]) if row else 0


async def get_weekly_distraction_summary(
    user_id: str,
    *,
    days: int = 7,
    focus_hours_override: Optional[float] = None,
) -> FragmentationReport:
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))
    rows = await db.fetchall(
        """
        SELECT category, COUNT(*) AS cnt
          FROM focus_distractions
         WHERE user_id = $1 AND created_at >= $2
         GROUP BY category
        """,
        (str(user_id), cutoff),
    )
    counts = {str(r["category"]): int(r["cnt"]) for r in (rows or []) if r.get("category")}

    if focus_hours_override is not None:
        focus_hours = float(focus_hours_override)
    else:
        f_row = await db.fetchone(
            """
            SELECT COALESCE(SUM(total_work_seconds), 0) AS total_sec
              FROM focus_sessions
             WHERE user_id = $1 AND updated_at >= $2
            """,
            (str(user_id), cutoff),
        )
        focus_hours = float((f_row or {}).get("total_sec") or 0) / 3600.0

    return compute_fragmentation_entropy(counts, focus_hours=focus_hours)


# ── Feature 28: Deep-Work Hour Milestones & Continuous Focus Streak ───────────

def compute_milestone_update(
    *,
    prev_total_seconds: int,
    prev_streak_days: int,
    prev_longest_streak: int,
    prev_today_seconds: int,
    prev_last_date: Optional[date],
    prev_badges: list[str],
    added_seconds: int,
    local_today: date,
    daily_goal_minutes: int = 25,
) -> tuple[int, int, int, int, date, list[str], list[str]]:
    """
    Pure state machine for Deep-Work Hour Milestones & Continuous Focus Streak.
    Returns: (total_sec, streak_days, longest_streak, today_sec, last_date, all_badges, newly_unlocked).
    """
    add = max(0, int(added_seconds))
    goal_sec = max(60, int(daily_goal_minutes) * 60)

    total_sec = max(0, int(prev_total_seconds)) + add
    streak = max(0, int(prev_streak_days))
    longest = max(streak, int(prev_longest_streak))

    if prev_last_date == local_today:
        was_goal_met = prev_today_seconds >= goal_sec
        today_sec = max(0, int(prev_today_seconds)) + add
        is_goal_met = today_sec >= goal_sec
        if not was_goal_met and is_goal_met:
            streak = max(1, streak + 1)
        out_date = local_today
    else:
        # New calendar day in user's local timezone
        gap_days = (local_today - prev_last_date).days if prev_last_date is not None else 999
        if gap_days < 0:
            # Timezone shifted backwards: preserve streak and avoid regressing last_focus_date
            today_sec = max(0, int(prev_today_seconds)) + add
            out_date = prev_last_date or local_today
        else:
            prev_met_goal = prev_today_seconds >= goal_sec
            if gap_days > 1 or (gap_days == 1 and not prev_met_goal):
                streak = 0
            today_sec = add
            if today_sec >= goal_sec:
                streak = (streak + 1) if (gap_days == 1 and prev_met_goal) else 1
            out_date = local_today

    longest = max(longest, streak)

    # Check Deep-Work Hour Milestones (10h, 50h, 100h, 500h)
    unlocked_set = set(prev_badges)
    all_badges = list(dict.fromkeys(prev_badges))
    newly_unlocked: list[str] = []
    total_hours = total_sec / 3600.0
    for code, req_hours, _, _ in DEEP_WORK_MILESTONES:
        if total_hours >= req_hours and code not in unlocked_set:
            unlocked_set.add(code)
            all_badges.append(code)
            newly_unlocked.append(code)

    return total_sec, streak, longest, today_sec, out_date, all_badges, newly_unlocked


def _parse_badges(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return [str(x) for x in parsed] if isinstance(parsed, list) else []
        except ValueError:
            return []
    return []


async def record_focus_completion(
    user_id: str,
    seconds: int,
    *,
    tz_name: str = "Asia/Bangkok",
    now_utc: Optional[datetime] = None,
) -> FocusMilestoneSnapshot:
    """Record completed focus seconds toward Deep-Work Hour Milestones & Continuous Focus Streak."""
    uid = str(user_id)
    add_sec = max(0, int(seconds))
    profile = await get_user_focus_profile(uid)

    try:
        tz = pytz.timezone(tz_name or "Asia/Bangkok")
    except Exception:
        tz = pytz.utc
    ts = now_utc or datetime.now(timezone.utc)
    local_today = ts.astimezone(tz).date()

    def _compute_from_row(row_dict: dict[str, Any]) -> tuple[int, int, int, int, date, list[str], list[str]]:
        prev_total = int(row_dict.get("total_focus_seconds") or 0)
        prev_streak = int(row_dict.get("focus_streak_days") or 0)
        prev_longest = int(row_dict.get("longest_focus_streak") or 0)
        prev_today = int(row_dict.get("today_focus_seconds") or 0)
        prev_date_raw = row_dict.get("last_focus_date")
        prev_date: Optional[date] = None
        if isinstance(prev_date_raw, datetime):
            prev_date = prev_date_raw.date()
        elif isinstance(prev_date_raw, date):
            prev_date = prev_date_raw
        elif isinstance(prev_date_raw, str):
            try:
                prev_date = date.fromisoformat(prev_date_raw[:10])
            except ValueError:
                prev_date = None
        prev_badges = _parse_badges(row_dict.get("unlocked_badges"))
        return compute_milestone_update(
            prev_total_seconds=prev_total,
            prev_streak_days=prev_streak,
            prev_longest_streak=prev_longest,
            prev_today_seconds=prev_today,
            prev_last_date=prev_date,
            prev_badges=prev_badges,
            added_seconds=add_sec,
            local_today=local_today,
            daily_goal_minutes=profile.daily_goal_minutes,
        )

    if getattr(db, "_pool", None) is not None:
        async with db.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT total_focus_seconds, focus_streak_days, longest_focus_streak,
                           today_focus_seconds, last_focus_date, unlocked_badges
                      FROM user_focus_milestones
                     WHERE user_id = $1
                       FOR UPDATE
                    """,
                    uid,
                )
                (
                    new_total,
                    new_streak,
                    new_longest,
                    new_today,
                    new_date,
                    all_badges,
                    newly_unlocked,
                ) = _compute_from_row(dict(row) if row else {})
                await conn.execute(
                    """
                    INSERT INTO user_focus_milestones
                        (user_id, total_focus_seconds, focus_streak_days, longest_focus_streak,
                         today_focus_seconds, last_focus_date, unlocked_badges, updated_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, NOW())
                    ON CONFLICT (user_id) DO UPDATE SET
                        total_focus_seconds = EXCLUDED.total_focus_seconds,
                        focus_streak_days = EXCLUDED.focus_streak_days,
                        longest_focus_streak = EXCLUDED.longest_focus_streak,
                        today_focus_seconds = EXCLUDED.today_focus_seconds,
                        last_focus_date = EXCLUDED.last_focus_date,
                        unlocked_badges = EXCLUDED.unlocked_badges,
                        updated_at = NOW()
                    """,
                    uid,
                    new_total,
                    new_streak,
                    new_longest,
                    new_today,
                    new_date,
                    json.dumps(all_badges),
                )
    else:
        row = await db.fetchone(
            """
            SELECT total_focus_seconds, focus_streak_days, longest_focus_streak,
                   today_focus_seconds, last_focus_date, unlocked_badges
              FROM user_focus_milestones
             WHERE user_id = $1
            """,
            (uid,),
        )
        (
            new_total,
            new_streak,
            new_longest,
            new_today,
            new_date,
            all_badges,
            newly_unlocked,
        ) = _compute_from_row(dict(row) if row else {})
        await db.aexecute(
            """
            INSERT INTO user_focus_milestones
                (user_id, total_focus_seconds, focus_streak_days, longest_focus_streak,
                 today_focus_seconds, last_focus_date, unlocked_badges, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, NOW())
            ON CONFLICT (user_id) DO UPDATE SET
                total_focus_seconds = EXCLUDED.total_focus_seconds,
                focus_streak_days = EXCLUDED.focus_streak_days,
                longest_focus_streak = EXCLUDED.longest_focus_streak,
                today_focus_seconds = EXCLUDED.today_focus_seconds,
                last_focus_date = EXCLUDED.last_focus_date,
                unlocked_badges = EXCLUDED.unlocked_badges,
                updated_at = NOW()
            """,
            (uid, new_total, new_streak, new_longest, new_today, new_date, json.dumps(all_badges)),
        )
    db.query_cache.invalidate_table("user_focus_milestones")

    return FocusMilestoneSnapshot(
        user_id=uid,
        total_focus_seconds=new_total,
        focus_streak_days=new_streak,
        longest_focus_streak=new_longest,
        today_focus_seconds=new_today,
        daily_goal_minutes=profile.daily_goal_minutes,
        last_focus_date=new_date,
        unlocked_badges=tuple(all_badges),
        newly_unlocked=tuple(newly_unlocked),
    )


async def get_user_milestones(
    user_id: str,
    *,
    tz_name: str = "Asia/Bangkok",
) -> FocusMilestoneSnapshot:
    uid = str(user_id)
    profile = await get_user_focus_profile(uid)
    row = await db.fetchone(
        """
        SELECT total_focus_seconds, focus_streak_days, longest_focus_streak,
               today_focus_seconds, last_focus_date, unlocked_badges
          FROM user_focus_milestones
         WHERE user_id = $1
        """,
        (uid,),
    )
    if not row:
        return FocusMilestoneSnapshot(
            user_id=uid,
            total_focus_seconds=0,
            focus_streak_days=0,
            longest_focus_streak=0,
            today_focus_seconds=0,
            daily_goal_minutes=profile.daily_goal_minutes,
            last_focus_date=None,
            unlocked_badges=(),
        )

    try:
        tz = pytz.timezone(tz_name or "Asia/Bangkok")
    except Exception:
        tz = pytz.utc
    local_today = datetime.now(timezone.utc).astimezone(tz).date()

    last_raw = row.get("last_focus_date")
    last_d: Optional[date] = None
    if isinstance(last_raw, datetime):
        last_d = last_raw.date()
    elif isinstance(last_raw, date):
        last_d = last_raw
    elif isinstance(last_raw, str):
        try:
            last_d = date.fromisoformat(last_raw[:10])
        except ValueError:
            last_d = None

    today_sec = int(row.get("today_focus_seconds") or 0) if last_d == local_today else 0
    streak = int(row.get("focus_streak_days") or 0)
    if last_d is not None:
        gap = (local_today - last_d).days
        goal_sec = max(60, int(profile.daily_goal_minutes) * 60)
        if gap > 1 or (gap == 1 and int(row.get("today_focus_seconds") or 0) < goal_sec):
            streak = 0

    return FocusMilestoneSnapshot(
        user_id=uid,
        total_focus_seconds=int(row.get("total_focus_seconds") or 0),
        focus_streak_days=streak,
        longest_focus_streak=int(row.get("longest_focus_streak") or 0),
        today_focus_seconds=today_sec,
        daily_goal_minutes=profile.daily_goal_minutes,
        last_focus_date=last_d,
        unlocked_badges=tuple(_parse_badges(row.get("unlocked_badges"))),
    )
