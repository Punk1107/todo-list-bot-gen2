"""
goals_habits/habit_service.py — Dedicated Micro-Habit Tracker 2.0 (Features 31, 32, 33, 34).

Completely separate from `tasks` table:
  - Feature 31: Positive & Negative/Quit Habits; Daily / Specific Weekdays / Weekly Quota
  - Feature 32: Habit Stacking Chains with strict cycle detection
  - Feature 33: Per-Habit Grace Tokens (monthly quota) & Rest Days preserving streaks
  - Feature 34: Monthly Habit Calendar Matrix data builder for Pillow PNG rendering
"""
from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import json
import logging
from typing import Any, Optional

import pytz

from core.database import db
from goals_habits.models import (
    HabitCalendarMatrix,
    HabitCalendarRow,
    HabitCheckResult,
    UserHabit,
)

log = logging.getLogger(__name__)

VALID_HABIT_TYPES = frozenset({"positive", "quit"})
VALID_FREQ_TYPES = frozenset({"daily", "weekdays", "weekly_quota"})

_WEEKDAY_ALIASES: dict[str, int] = {
    "0": 0, "mon": 0, "monday": 0, "จ": 0, "จันทร์": 0,
    "1": 1, "tue": 1, "tuesday": 1, "อ": 1, "อังคาร": 1,
    "2": 2, "wed": 2, "wednesday": 2, "พ": 2, "พุธ": 2,
    "3": 3, "thu": 3, "thursday": 3, "พฤ": 3, "พฤหัส": 3,
    "4": 4, "fri": 4, "friday": 4, "ศ": 4, "ศุกร์": 4,
    "5": 5, "sat": 5, "saturday": 5, "ส": 5, "เสาร์": 5,
    "6": 6, "sun": 6, "sunday": 6, "อา": 6, "อาทิตย์": 6,
}


def parse_weekdays_csv(raw: Optional[str], *, default: tuple[int, ...] = ()) -> tuple[int, ...]:
    """Parse weekday specification like 'mon,wed,fri' or 'จ,พ,ศ' or '5,6' into sorted unique ints (0=Mon..6=Sun)."""
    if not raw or not str(raw).strip():
        return default
    out: set[int] = set()
    for token in str(raw).replace(" ", ",").replace("-", ",").split(","):
        tok = token.strip().lower()
        if not tok:
            continue
        if tok in _WEEKDAY_ALIASES:
            out.add(_WEEKDAY_ALIASES[tok])
    return tuple(sorted(out)) if out else default


def _parse_int_tuple(raw: Any, default: tuple[int, ...]) -> tuple[int, ...]:
    if isinstance(raw, (list, tuple)):
        return tuple(sorted({int(x) for x in raw if 0 <= int(x) <= 6}))
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return tuple(sorted({int(x) for x in parsed if 0 <= int(x) <= 6}))
        except ValueError:
            pass
    return default


def _parse_date(raw: Any, fallback: date) -> date:
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            pass
    return fallback


def _local_today(tz_name: str = "Asia/Bangkok", now_utc: Optional[datetime] = None) -> date:
    try:
        tz = pytz.timezone(tz_name or "Asia/Bangkok")
    except Exception:
        tz = pytz.utc
    ts = now_utc or datetime.now(timezone.utc)
    return ts.astimezone(tz).date()


# ── Pure Streak & Cycle Math ──────────────────────────────────────────────────

def compute_habit_streak(
    *,
    freq_type: str,
    target_weekdays: tuple[int, ...],
    weekly_quota: int,
    rest_weekdays: tuple[int, ...],
    logs_by_date: dict[date, str],
    today: date,
) -> tuple[int, int]:
    """
    Pure Habit Streak calculator supporting:
      - Daily & Specific Weekdays with Rest Days & Grace-Token Skips (preserving streak!)
      - Weekly Quota (consecutive ISO weeks meeting `weekly_quota` done+skipped days)
    Returns (current_streak, longest_streak).
    """
    if not logs_by_date:
        return 0, 0

    rest_set = set(rest_weekdays)
    target_set = set(target_weekdays) if freq_type == "weekdays" and target_weekdays else {0, 1, 2, 3, 4, 5, 6}

    if freq_type == "weekly_quota":
        quota = max(1, min(7, int(weekly_quota)))
        week_hits: dict[tuple[int, int], int] = defaultdict(int)
        week_relapsed: set[tuple[int, int]] = set()
        for d, st in logs_by_date.items():
            wk = (d.isocalendar().year, d.isocalendar().week)
            if st in ("done", "skipped"):
                week_hits[wk] += 1
            elif st == "relapsed":
                week_relapsed.add(wk)

        # Evaluate chronological weeks from earliest logged Monday up to current Monday
        earliest = min(logs_by_date.keys())
        cur_mon = earliest - timedelta(days=earliest.weekday())
        today_mon = today - timedelta(days=today.weekday())
        longest = 0
        run = 0
        while cur_mon <= today_mon:
            wk = (cur_mon.isocalendar().year, cur_mon.isocalendar().week)
            hits = week_hits.get(wk, 0)
            if wk in week_relapsed:
                run = 0
            elif hits >= quota:
                run += 1
                longest = max(longest, run)
            elif cur_mon < today_mon:
                # Past week failed quota -> streak breaks
                run = 0
            cur_mon += timedelta(days=7)
        return run, max(longest, run)

    # Daily or Specific Weekdays
    earliest = min(logs_by_date.keys())
    span_days = min(366, max(0, (today - earliest).days))
    start_d = today - timedelta(days=span_days)

    longest = 0
    run = 0
    d = start_d
    while d <= today:
        st = logs_by_date.get(d)
        wd = d.weekday()
        is_scheduled = (wd in target_set) and (wd not in rest_set)

        if st == "done":
            run += 1
            longest = max(longest, run)
        elif st == "skipped":
            # Grace token protects streak without breaking it
            pass
        elif st == "relapsed":
            run = 0
        else:
            # No log on day d
            if is_scheduled and d < today:
                run = 0
        d += timedelta(days=1)

    return run, max(longest, run)


def would_create_stack_cycle(
    next_map: dict[int, Optional[int]],
    source_id: int,
    target_id: Optional[int],
) -> bool:
    """Return True if linking source_id -> target_id creates any cycle in the habit stack."""
    if target_id is None:
        return False
    if source_id == target_id:
        return True
    visited: set[int] = {source_id}
    cur: Optional[int] = target_id
    while cur is not None:
        if cur in visited:
            return True
        visited.add(cur)
        cur = next_map.get(cur)
    return False


# ── Habit CRUD & Check-in Services ────────────────────────────────────────────

async def create_habit(
    user_id: str,
    name: str,
    *,
    emoji: str = "✨",
    habit_type: str = "positive",
    freq_type: str = "daily",
    weekdays_csv: Optional[str] = None,
    weekly_quota: int = 7,
    rest_days_csv: Optional[str] = None,
    grace_tokens_per_month: int = 2,
) -> UserHabit:
    ht = str(habit_type or "positive").lower().strip()
    if ht not in VALID_HABIT_TYPES:
        raise ValueError(f"Unsupported habit_type: {habit_type!r}")
    ft = str(freq_type or "daily").lower().strip()
    if ft not in VALID_FREQ_TYPES:
        raise ValueError(f"Unsupported freq_type: {freq_type!r}")
    clean_name = (name or "").strip()[:120]
    if not clean_name:
        raise ValueError("Habit name cannot be empty.")

    target_wd = (
        parse_weekdays_csv(weekdays_csv, default=(0, 2, 4))
        if ft == "weekdays"
        else (0, 1, 2, 3, 4, 5, 6)
    )
    rest_wd = parse_weekdays_csv(rest_days_csv, default=())
    quota = max(1, min(7, int(weekly_quota)))
    grace = max(0, min(10, int(grace_tokens_per_month)))
    clean_emoji = (emoji or "✨").strip()[:8] or "✨"

    row = await db.fetchone(
        """
        INSERT INTO user_habits
            (user_id, name, emoji, habit_type, freq_type, target_weekdays,
             weekly_quota, rest_weekdays, grace_tokens_per_month)
        VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8::jsonb, $9)
        RETURNING *
        """,
        (
            str(user_id),
            clean_name,
            clean_emoji,
            ht,
            ft,
            json.dumps(list(target_wd)),
            quota,
            json.dumps(list(rest_wd)),
            grace,
        ),
    )
    db.query_cache.invalidate_table("user_habits")
    return UserHabit(
        habit_id=int(row["habit_id"]),
        user_id=str(row["user_id"]),
        name=str(row["name"]),
        emoji=str(row.get("emoji") or "✨"),
        habit_type=ht,
        freq_type=ft,
        target_weekdays=target_wd,
        weekly_quota=quota,
        rest_weekdays=rest_wd,
        grace_tokens_per_month=grace,
        stack_next_habit_id=None,
    )


async def list_user_habits(
    user_id: str,
    *,
    tz_name: str = "Asia/Bangkok",
    now_utc: Optional[datetime] = None,
) -> list[UserHabit]:
    uid = str(user_id)
    today = _local_today(tz_name, now_utc)
    month_start = today.replace(day=1)
    cutoff = today - timedelta(days=180)

    rows = await db.fetchall(
        "SELECT * FROM user_habits WHERE user_id = $1 AND is_active = TRUE ORDER BY habit_id ASC LIMIT 30",
        (uid,),
    )
    if not rows:
        return []

    log_rows = await db.fetchall(
        """
        SELECT habit_id, log_date, status
          FROM habit_logs
         WHERE user_id = $1 AND log_date >= $2
        """,
        (uid, cutoff),
    )
    logs_by_habit: dict[int, dict[date, str]] = defaultdict(dict)
    grace_used: dict[int, int] = defaultdict(int)
    for lr in log_rows or []:
        hid = int(lr["habit_id"])
        ld = _parse_date(lr["log_date"], today)
        st = str(lr["status"])
        logs_by_habit[hid][ld] = st
        if st == "skipped" and ld >= month_start and ld <= today:
            grace_used[hid] += 1

    habits: list[UserHabit] = []
    for r in rows:
        hid = int(r["habit_id"])
        ft = str(r.get("freq_type") or "daily")
        tw = _parse_int_tuple(r.get("target_weekdays"), (0, 1, 2, 3, 4, 5, 6))
        rw = _parse_int_tuple(r.get("rest_weekdays"), ())
        wq = int(r.get("weekly_quota") or 7)
        h_logs = logs_by_habit.get(hid, {})
        cur_s, best_s = compute_habit_streak(
            freq_type=ft,
            target_weekdays=tw,
            weekly_quota=wq,
            rest_weekdays=rw,
            logs_by_date=h_logs,
            today=today,
        )
        habits.append(
            UserHabit(
                habit_id=hid,
                user_id=uid,
                name=str(r["name"]),
                emoji=str(r.get("emoji") or "✨"),
                habit_type=str(r.get("habit_type") or "positive"),
                freq_type=ft,
                target_weekdays=tw,
                weekly_quota=wq,
                rest_weekdays=rw,
                grace_tokens_per_month=int(r["grace_tokens_per_month"]) if r.get("grace_tokens_per_month") is not None else 2,
                stack_next_habit_id=int(r["stack_next_habit_id"]) if r.get("stack_next_habit_id") is not None else None,
                is_active=True,
                current_streak=cur_s,
                longest_streak=best_s,
                grace_used_this_month=grace_used.get(hid, 0),
                today_status=h_logs.get(today),
            )
        )
    return habits


async def check_in_habit(
    user_id: str,
    habit_id: int,
    *,
    status: str = "done",
    via_stack: bool = False,
    note: str = "",
    tz_name: str = "Asia/Bangkok",
    now_utc: Optional[datetime] = None,
) -> HabitCheckResult:
    uid = str(user_id)
    st = str(status or "done").lower().strip()
    if st not in ("done", "skipped", "relapsed"):
        raise ValueError(f"Unsupported habit log status: {status!r}")

    habits = await list_user_habits(uid, tz_name=tz_name, now_utc=now_utc)
    by_id = {h.habit_id: h for h in habits}
    target = by_id.get(int(habit_id))
    if target is None:
        raise ValueError(f"Habit #{habit_id} not found.")

    today = _local_today(tz_name, now_utc)
    if st == "skipped":
        # Enforce monthly grace token quota (allow re-skipping same day idempotently)
        if target.today_status != "skipped" and target.grace_remaining <= 0:
            raise ValueError(
                f"No Grace Skip Tokens left this month for '{target.name}' "
                f"({target.grace_used_this_month}/{target.grace_tokens_per_month} used)."
            )

    await db.aexecute(
        """
        INSERT INTO habit_logs (habit_id, user_id, log_date, status, via_stack, note)
        VALUES ($1, $2, $3, $4, $5, $6)
        ON CONFLICT (habit_id, log_date) DO UPDATE SET
            status = EXCLUDED.status,
            via_stack = habit_logs.via_stack OR EXCLUDED.via_stack,
            note = EXCLUDED.note
        """,
        (int(habit_id), uid, today, st, bool(via_stack), (note or "").strip()[:200]),
    )
    db.query_cache.invalidate_table("habit_logs")

    refreshed = {h.habit_id: h for h in await list_user_habits(uid, tz_name=tz_name, now_utc=now_utc)}
    updated = refreshed[int(habit_id)]
    next_h = refreshed.get(updated.stack_next_habit_id) if updated.stack_next_habit_id is not None else None
    try:
        from native_flow.event_bus import fire_internal_event_bg
        fire_internal_event_bg(
            None,
            "habit.checked",
            {"user_id": uid, "habit_id": int(habit_id), "name": updated.name, "status": st, "streak": updated.current_streak},
            dedup_key=f"habit:{habit_id}:{today}",
        )
    except Exception:
        pass

    return HabitCheckResult(
        habit=updated,
        log_date=today,
        status=st,
        via_stack=bool(via_stack),
        next_in_stack=next_h,
    )


async def set_habit_stack(
    user_id: str,
    habit_id: int,
    next_habit_id: Optional[int],
) -> tuple[UserHabit, Optional[UserHabit]]:
    """Link habit_id -> next_habit_id (or clear when next_habit_id is None) with cycle guard."""
    uid = str(user_id)
    habits = await list_user_habits(uid)
    by_id = {h.habit_id: h for h in habits}
    if int(habit_id) not in by_id:
        raise ValueError(f"Habit #{habit_id} not found.")
    if next_habit_id is not None and int(next_habit_id) not in by_id:
        raise ValueError(f"Next Habit #{next_habit_id} not found.")

    next_map = {h.habit_id: h.stack_next_habit_id for h in habits}
    if would_create_stack_cycle(next_map, int(habit_id), int(next_habit_id) if next_habit_id is not None else None):
        raise ValueError("Cannot link habits: this would create a circular Habit Stacking loop!")

    await db.aexecute(
        "UPDATE user_habits SET stack_next_habit_id = $1, updated_at = NOW() WHERE habit_id = $2 AND user_id = $3",
        (int(next_habit_id) if next_habit_id is not None else None, int(habit_id), uid),
    )
    db.query_cache.invalidate_table("user_habits")

    refreshed = {h.habit_id: h for h in await list_user_habits(uid)}
    return refreshed[int(habit_id)], (refreshed.get(int(next_habit_id)) if next_habit_id is not None else None)


# ── Feature 34: Monthly Habit Calendar Matrix Builder ─────────────────────────

async def build_monthly_habit_matrix(
    user_id: str,
    *,
    year: Optional[int] = None,
    month: Optional[int] = None,
    tz_name: str = "Asia/Bangkok",
    now_utc: Optional[datetime] = None,
) -> HabitCalendarMatrix:
    uid = str(user_id)
    today = _local_today(tz_name, now_utc)
    y = max(1970, min(2100, int(year))) if year is not None else today.year
    m = max(1, min(12, int(month))) if month is not None else today.month
    days_in_month = calendar.monthrange(y, m)[1]
    start_d = date(y, m, 1)
    end_d = date(y, m, days_in_month)
    month_label = start_d.strftime("%B %Y")
    today_day = today.day if (y == today.year and m == today.month) else None

    habits = await list_user_habits(uid, tz_name=tz_name, now_utc=now_utc)
    if not habits:
        return HabitCalendarMatrix(
            user_id=uid,
            year=y,
            month=m,
            month_label=month_label,
            days_in_month=days_in_month,
            today_day=today_day,
            rows=(),
            overall_consistency_pct=0.0,
        )

    log_rows = await db.fetchall(
        """
        SELECT habit_id, log_date, status, via_stack
          FROM habit_logs
         WHERE user_id = $1 AND log_date >= $2 AND log_date <= $3
        """,
        (uid, start_d, end_d),
    )
    month_logs: dict[int, dict[int, tuple[str, bool]]] = defaultdict(dict)
    for r in log_rows or []:
        ld = _parse_date(r["log_date"], start_d)
        month_logs[int(r["habit_id"])][ld.day] = (str(r["status"]), bool(r.get("via_stack", False)))

    matrix_rows: list[HabitCalendarRow] = []
    cons_list: list[float] = []

    for h in habits[:14]:
        h_map = month_logs.get(h.habit_id, {})
        rest_set = set(h.rest_weekdays)
        target_set = set(h.target_weekdays) if h.freq_type == "weekdays" else {0, 1, 2, 3, 4, 5, 6}

        states: list[str] = []
        scheduled_past = 0
        hit_past = 0
        for day_num in range(1, days_in_month + 1):
            cur_d = date(y, m, day_num)
            wd = cur_d.weekday()
            entry = h_map.get(day_num)
            if cur_d > today:
                states.append("future")
                continue
            if entry is not None:
                st, via_stack = entry
                if st == "done":
                    states.append("stacked" if via_stack else "done")
                    scheduled_past += 1
                    hit_past += 1
                elif st == "skipped":
                    states.append("skip")
                else:
                    states.append("missed")
                    scheduled_past += 1
            else:
                if wd in rest_set or wd not in target_set:
                    states.append("rest")
                elif cur_d == today:
                    states.append("future")
                else:
                    states.append("missed")
                    scheduled_past += 1

        consistency = round((hit_past / scheduled_past) * 100.0, 1) if scheduled_past > 0 else 100.0
        cons_list.append(consistency)
        matrix_rows.append(
            HabitCalendarRow(
                habit_id=h.habit_id,
                name=h.name,
                emoji=h.emoji,
                habit_type=h.habit_type,
                current_streak=h.current_streak,
                grace_remaining=h.grace_remaining,
                consistency_pct=consistency,
                day_states=tuple(states),
            )
        )

    overall_cons = round(sum(cons_list) / len(cons_list), 1) if cons_list else 0.0
    return HabitCalendarMatrix(
        user_id=uid,
        year=y,
        month=m,
        month_label=month_label,
        days_in_month=days_in_month,
        today_day=today_day,
        rows=tuple(matrix_rows),
        overall_consistency_pct=overall_cons,
    )
