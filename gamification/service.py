"""Persistence and business rules for streaks, achievements, and leaderboards."""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytz

from core.database import db
from gamification.rpg import award_exp, get_task_exp
from gamification.vacation import (
    MAX_STREAK_FREEZE_TOKENS,
    STREAK_MILESTONE_INTERVAL,
    evaluate_streak_update,
)

log = logging.getLogger(__name__)

BADGE_KEYS = {
    "early_bird": "habit_badge_early_bird",
    "speed_demon": "habit_badge_speed_demon",
    "p7_slayer": "habit_badge_p7_slayer",
    "inbox_zero": "habit_badge_inbox_zero",
}


def _next_streak(current: int, last_day: Optional[date], completion_day: date) -> int:
    if last_day == completion_day:
        return current
    if last_day == completion_day - timedelta(days=1):
        return current + 1
    return 1


def _productivity_score(
    completed: int, on_time: int, deadline_count: int,
    active_days: int, p7_completed: int,
) -> float:
    if completed <= 0:
        return 0.0
    on_time_rate = on_time / deadline_count if deadline_count else 0
    return round(
        40 * on_time_rate
        + 30 * min(completed / 6, 1)
        + 20 * min(active_days / 5, 1)
        + 10 * min(p7_completed, 1),
        1,
    )


def _deadline_datetime(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        log.warning("Ignoring unparseable task deadline in completion snapshot: %r", value)
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


async def _award(conn: Any, user_id: str, badge: str) -> bool:
    row = await conn.fetchrow(
        """INSERT INTO user_achievements (user_id, type)
           VALUES ($1, $2) ON CONFLICT (user_id, type) DO NOTHING
           RETURNING achievement_id""",
        user_id, badge,
    )
    return row is not None


async def _record_completion(
    conn: Any,
    task: Any,
    user_id: str,
    completed_at: datetime,
) -> list[str]:
    """Snapshot a completion and update the user's local-calendar streak atomically."""
    completed_at = completed_at.astimezone(timezone.utc)
    deadline = _deadline_datetime(task["deadline"])

    await conn.execute(
        "INSERT INTO users (user_id) VALUES ($1) ON CONFLICT (user_id) DO NOTHING",
        user_id,
    )
    await conn.execute(
        """INSERT INTO task_completion_events
           (task_id, user_id, guild_id, project_id, task_title, priority, deadline, completed_at)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8)""",
        task["task_id"], user_id, task["guild_id"], task["project_id"],
        task["task"], task["priority"], deadline, completed_at,
    )

    user = await conn.fetchrow(
        """SELECT timezone, streak_days, streak_last_completion,
                  streak_freeze_tokens, vacation_start, vacation_until
           FROM users WHERE user_id=$1 FOR UPDATE""",
        user_id,
    )
    if user is None:
        raise RuntimeError(f"Completion actor {user_id} has no user profile")

    tz_name = user["timezone"] or "UTC"
    try:
        user_tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        log.warning("Unknown timezone %r for user %s; using UTC for streak", tz_name, user_id)
        user_tz = timezone.utc
    local_day = completed_at.astimezone(user_tz).date()
    last_day = user["streak_last_completion"]
    streak = int(user["streak_days"] or 0)
    try:
        freeze_tokens = int(user["streak_freeze_tokens"] or 0)
    except (KeyError, IndexError, TypeError):
        freeze_tokens = 0
    try:
        vacation_start = user["vacation_start"]
    except (KeyError, IndexError, TypeError):
        vacation_start = None
    try:
        vacation_until = user["vacation_until"]
    except (KeyError, IndexError, TypeError):
        vacation_until = None

    if last_day is None or local_day > last_day:
        streak, freeze_used, vacation_shielded, remaining_tokens = evaluate_streak_update(
            current_streak=streak,
            last_day=last_day,
            completion_day=local_day,
            vacation_until=vacation_until,
            freeze_tokens=freeze_tokens,
            vacation_start=vacation_start,
        )
        # Check 14-day milestone for awarding a new streak freeze token
        if streak > 0 and streak % STREAK_MILESTONE_INTERVAL == 0 and last_day != local_day:
            if remaining_tokens < MAX_STREAK_FREEZE_TOKENS:
                remaining_tokens += 1
                log.info("Awarded Streak Freeze Token to user %s for reaching %d-day streak", user_id, streak)

        await conn.execute(
            """UPDATE users SET streak_days=$1, streak_last_completion=$2, streak_freeze_tokens=$3
               WHERE user_id=$4""",
            streak, local_day, remaining_tokens, user_id,
        )

    badges: list[str] = []
    local_time = completed_at.astimezone(user_tz).time()
    if local_time < time(9, 0):
        badges.append("early_bird")
    if deadline is not None and deadline - completed_at >= timedelta(hours=24):
        badges.append("speed_demon")
    if int(task["priority"] or 0) == 7:
        badges.append("p7_slayer")

    # /today and /overdue both list owner-owned Pending tasks; together they cover
    # every deadline before the end of this local day, including overdue work.
    end_of_local_day = datetime.combine(
        local_day + timedelta(days=1), time.min, tzinfo=user_tz
    ).astimezone(timezone.utc)
    remaining = await conn.fetchval(
        """SELECT EXISTS (
             SELECT 1 FROM tasks
             WHERE owner_id=$1 AND status='Pending' AND is_deleted=FALSE
               AND CASE
                     WHEN TRIM(COALESCE(deadline, '')) ~ '^\\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\\d|3[01])([T ]([01]\\d|2[0-3]):[0-5]\\d(:[0-5]\\d(\\.\\d+)?)?([Zz]|[+-]([01]\\d|2[0-3]):?[0-5]\\d)?)?$'
                     THEN TRIM(deadline)::timestamptz < $2
                     ELSE FALSE
                   END
           )""",
        user_id, end_of_local_day,
    )
    if not remaining:
        badges.append("inbox_zero")

    awarded: list[str] = []
    for badge in badges:
        if await _award(conn, user_id, badge):
            awarded.append(badge)
    return awarded


async def _apply_post_completion_rewards(task: Any, user_id: str) -> None:
    """Award RPG EXP and record guild quest contribution after the completion transaction commits.

    Running these outside ``conn.transaction()`` prevents pool-level queries in ``award_exp``
    and ``quest_service.record_task_contribution`` from self-deadlocking against the
    ``FOR UPDATE`` lock on ``users`` held during ``_record_completion``.
    """
    raw_prio = task.get("priority") if hasattr(task, "get") else (task["priority"] if "priority" in task else 1)
    priority = int(raw_prio or 1)
    task_exp = get_task_exp(priority)
    try:
        await award_exp(user_id, task_exp, reason=f"Task #{task['task_id']} completed")
    except Exception as exc:
        log.warning("Could not award RPG exp for user %s: %s", user_id, exc)

    guild_id = task.get("guild_id") if hasattr(task, "get") else (task["guild_id"] if "guild_id" in task else None)
    if guild_id:
        try:
            from quests import service as quest_service
            await quest_service.record_task_contribution(str(guild_id), user_id)
        except Exception as exc:
            log.warning("Could not record quest contribution for guild %s: %s", guild_id, exc)


async def complete_personal_task(
    task_id: int,
    user_id: str,
    *,
    allow_assigned: bool = False,
    role_authorized: bool = False,
) -> Optional[list[str]]:
    """Complete an owned or assigned task and record gamification data in the same transaction."""
    owner_to_invalidate: Optional[str] = None
    if role_authorized:
        scope_clause = "$2::text IS NOT NULL"
    elif allow_assigned:
        scope_clause = """(
            owner_id=$2
            OR EXISTS (SELECT 1 FROM task_assignees ta WHERE ta.task_id=tasks.task_id AND ta.user_id=$2)
            OR EXISTS (SELECT 1 FROM task_assignments ta2 WHERE ta2.task_id=tasks.task_id AND ta2.user_id=$2)
        )"""
    else:
        scope_clause = "owner_id=$2"
    async with db.acquire() as conn:
        async with conn.transaction():
            task = await conn.fetchrow(
                f"""UPDATE tasks
                   SET status='Completed', completed_at=NOW(), updated_at=NOW()
                   WHERE task_id=$1 AND {scope_clause}
                     AND status IN ('Pending','In_Progress','In_Review','Blocked')
                     AND is_deleted = FALSE
                   RETURNING task_id, task, priority, deadline, project_id, guild_id,
                             completed_at, owner_id""",
                task_id, user_id,
            )
            if task is None:
                return None
            if hasattr(task, "get"):
                raw_owner = task.get("owner_id")
            elif hasattr(task, "keys") and "owner_id" in task.keys():
                raw_owner = task["owner_id"]
            else:
                raw_owner = None
            if raw_owner is not None and str(raw_owner) != str(user_id):
                owner_to_invalidate = str(raw_owner)
            completed_at = task["completed_at"]
            if completed_at.tzinfo is None:
                completed_at = completed_at.replace(tzinfo=timezone.utc)
            await conn.execute(
                """UPDATE focus_sessions
                   SET status='stopped', notification_pending=FALSE, updated_at=NOW()
                   WHERE task_id=$1 AND status='active'""",
                task_id,
            )
            await conn.execute(
                """UPDATE task_sla_tracking
                   SET resolved_at = NOW()
                   WHERE task_id=$1 AND resolved_at IS NULL""",
                task_id,
            )
            awarded = await _record_completion(conn, task, user_id, completed_at)
    await _apply_post_completion_rewards(task, user_id)
    db.invalidate_stats(user_id)
    if owner_to_invalidate:
        db.invalidate_stats(owner_to_invalidate)
    db.query_cache.invalidate_tables([
        "tasks", "users", "task_completion_events", "user_achievements", "focus_sessions",
    ])
    return awarded


async def complete_shared_task(
    task_id: int, project_id: int, guild_id: str, user_id: str
) -> Optional[list[str]]:
    """Complete a guild-scoped shared task for an authorized actor."""
    async with db.acquire() as conn:
        async with conn.transaction():
            task = await conn.fetchrow(
                """UPDATE tasks
                   SET status='Completed', completed_at=NOW(), updated_at=NOW()
                   WHERE task_id=$1 AND project_id=$2 AND guild_id=$3
                     AND status IN ('Pending','In_Progress','In_Review','Blocked')
                     AND is_deleted = FALSE
                   RETURNING task_id, task, priority, deadline, project_id, guild_id,
                             owner_id, completed_at""",
                task_id, project_id, guild_id,
            )
            if task is None:
                return None
            completed_at = task["completed_at"]
            if completed_at.tzinfo is None:
                completed_at = completed_at.replace(tzinfo=timezone.utc)
            await conn.execute(
                """UPDATE focus_sessions
                   SET status='stopped', notification_pending=FALSE, updated_at=NOW()
                   WHERE task_id=$1 AND status='active'""",
                task_id,
            )
            await conn.execute(
                """UPDATE task_sla_tracking
                   SET resolved_at = NOW()
                   WHERE task_id=$1 AND resolved_at IS NULL""",
                task_id,
            )
            awarded = await _record_completion(conn, task, user_id, completed_at)
    await _apply_post_completion_rewards(task, user_id)
    db.invalidate_stats(user_id)
    task_owner_id = str(task.get("owner_id") or "") if hasattr(task, "get") else str(task["owner_id"] or "")
    if task_owner_id and task_owner_id != str(user_id):
        db.invalidate_stats(task_owner_id)
    db.query_cache.invalidate_tables([
        "tasks", "users", "task_completion_events", "user_achievements", "focus_sessions",
    ])
    return awarded


async def complete_shared_project_tasks(
    project_id: int, guild_id: str, actor_id: str
) -> int:
    """Record bulk completions from the authorized project-completion action."""
    assignments = []
    async with db.acquire() as conn:
        async with conn.transaction():
            tasks = await conn.fetch(
                """UPDATE tasks
                   SET status='Completed', completed_at=NOW(), updated_at=NOW()
                   WHERE project_id=$1 AND guild_id=$2
                     AND status IN ('Pending','In_Progress','In_Review','Blocked')
                     AND is_deleted = FALSE
                   RETURNING task_id, task, priority, deadline, project_id, guild_id,
                             completed_at, owner_id""",
                project_id, guild_id,
            )
            if tasks:
                completed_ids = [task["task_id"] for task in tasks]
                await conn.execute(
                    """UPDATE focus_sessions
                       SET status='stopped', notification_pending=FALSE, updated_at=NOW()
                       WHERE task_id = ANY($1::int[]) AND status='active'""",
                    completed_ids,
                )
                assignments = await conn.fetch(
                    """SELECT DISTINCT user_id FROM task_assignments
                       WHERE task_id = ANY($1::int[])""",
                    completed_ids,
                )
                # Batch-insert all completion events via executemany (except first task handled by _record_completion)
                if len(tasks) > 1:
                    extra_events = []
                    for t_row in tasks[1:]:
                        c_at = t_row["completed_at"]
                        if c_at.tzinfo is None:
                            c_at = c_at.replace(tzinfo=timezone.utc)
                        c_at = c_at.astimezone(timezone.utc)
                        extra_events.append((
                            t_row["task_id"],
                            actor_id,
                            t_row["guild_id"],
                            t_row["project_id"],
                            t_row["task"],
                            t_row["priority"],
                            _deadline_datetime(t_row["deadline"]),
                            c_at,
                        ))
                    await conn.executemany(
                        """INSERT INTO task_completion_events
                           (task_id, user_id, guild_id, project_id, task_title, priority, deadline, completed_at)
                           VALUES ($1,$2,$3,$4,$5,$6,$7,$8)""",
                        extra_events,
                    )
                # Record first task + streak/badge update once for the batch
                first_task = tasks[0]
                first_completed_at = first_task["completed_at"]
                if first_completed_at.tzinfo is None:
                    first_completed_at = first_completed_at.replace(tzinfo=timezone.utc)
                await _record_completion(conn, first_task, actor_id, first_completed_at)
                # Award any task-specific badges (p7_slayer / speed_demon) triggered by remaining tasks
                extra_badges: set[str] = set()
                for t_row in tasks[1:]:
                    if int(t_row["priority"] or 0) == 7:
                        extra_badges.add("p7_slayer")
                    dl = _deadline_datetime(t_row["deadline"])
                    c_at = t_row["completed_at"]
                    if c_at.tzinfo is None:
                        c_at = c_at.replace(tzinfo=timezone.utc)
                    if dl is not None and dl - c_at.astimezone(timezone.utc) >= timedelta(hours=24):
                        extra_badges.add("speed_demon")
                for badge in extra_badges:
                    await _award(conn, actor_id, badge)
    affected_users: set[str] = {str(actor_id)}
    if tasks:
        total_exp = sum(get_task_exp(int(t_row["priority"] or 1)) for t_row in tasks)
        if total_exp > 0:
            try:
                await award_exp(
                    actor_id,
                    total_exp,
                    reason=f"Project #{project_id} bulk completion ({len(tasks)} tasks)",
                )
            except Exception as exc:
                log.warning("Could not award bulk RPG exp for user %s: %s", actor_id, exc)
        if guild_id:
            try:
                from quests import service as quest_service
                await quest_service.record_task_contribution(str(guild_id), actor_id, increment=len(tasks))
            except Exception as exc:
                log.warning("Could not record bulk quest contribution for guild %s: %s", guild_id, exc)
        for task in tasks:
            affected_users.add(str(task["owner_id"]))
    for assignment in assignments or []:
        affected_users.add(str(assignment["user_id"]))
    for uid_inv in affected_users:
        db.invalidate_stats(uid_inv)
    db.query_cache.invalidate_tables([
        "tasks", "task_assignments", "users",
        "task_completion_events", "user_achievements", "focus_sessions",
    ])
    return len(tasks)


async def get_habit_summary(user_id: str) -> dict[str, Any]:
    row = await db.afetchone(
        """SELECT timezone, streak_days, streak_last_completion, vacation_until, streak_freeze_tokens
           FROM users WHERE user_id=$1""",
        (user_id,),
    )
    if row is None:
        return {"streak_days": 0, "today_completions": 0, "badges": []}
    tz_name = row["timezone"] or "UTC"
    try:
        user_tz = pytz.timezone(tz_name)
    except pytz.UnknownTimeZoneError:
        log.warning("Unknown timezone %r for user %s; using UTC", tz_name, user_id)
        user_tz = pytz.UTC
    now = datetime.now(timezone.utc).astimezone(user_tz)
    today = now.date()
    last_day = row["streak_last_completion"]
    streak = int(row["streak_days"] or 0)
    vac_until = row.get("vacation_until") if hasattr(row, "get") else None
    freeze_tokens = int(row.get("streak_freeze_tokens") or 0) if hasattr(row, "get") else 0
    if isinstance(vac_until, datetime):
        vac_until = vac_until.date()
    if last_day is None:
        streak = 0
    elif last_day < today - timedelta(days=1):
        vacation_covered = (
            vac_until is not None
            and vac_until >= last_day
            and today <= vac_until + timedelta(days=1)
        )
        freeze_covered = (last_day == today - timedelta(days=2) and freeze_tokens > 0)
        if not (vacation_covered or freeze_covered):
            streak = 0
    start = user_tz.localize(datetime.combine(today, time.min)).astimezone(pytz.UTC)
    end = user_tz.localize(
        datetime.combine(today + timedelta(days=1), time.min)
    ).astimezone(pytz.UTC)
    import asyncio
    completions, achievements = await asyncio.gather(
        db.afetchone(
            """SELECT COUNT(*) AS count FROM task_completion_events
               WHERE user_id=$1 AND guild_id IS NULL
                 AND completed_at >= $2 AND completed_at < $3""",
            (user_id, start, end),
        ),
        db.afetchall(
            "SELECT type, awarded_at FROM user_achievements WHERE user_id=$1 ORDER BY awarded_at DESC",
            (user_id,),
        ),
    )
    return {
        "streak_days": streak,
        "today_completions": int(completions["count"] or 0) if completions else 0,
        "badges": [dict(item) for item in (achievements or [])],
    }


async def get_guild_leaderboard(guild_id: str, period: str) -> list[dict[str, Any]]:
    if period not in {"week", "month"}:
        raise ValueError("period must be 'week' or 'month'")
    since = datetime.now(timezone.utc) - timedelta(days=7 if period == "week" else 30)
    rows = await db.afetchall(
        """SELECT user_id, COUNT(*) AS completed,
                  COUNT(*) FILTER (WHERE deadline IS NOT NULL) AS deadline_count,
                  COUNT(*) FILTER (WHERE deadline IS NOT NULL
                                    AND completed_at <= deadline) AS on_time,
                  COUNT(DISTINCT (completed_at AT TIME ZONE 'UTC')::date) AS active_days,
                  COUNT(*) FILTER (WHERE priority=7) AS p7_completed
           FROM task_completion_events
           WHERE guild_id=$1 AND completed_at >= $2
           GROUP BY user_id""",
        (guild_id, since),
    )
    result = []
    for row in rows or []:
        completed = int(row["completed"])
        on_time = int(row["on_time"])
        deadline_count = int(row["deadline_count"])
        active_days = int(row["active_days"])
        p7_completed = int(row["p7_completed"])
        result.append({
            "user_id": row["user_id"],
            "completed": completed,
            "on_time": on_time,
            "score": _productivity_score(
                completed, on_time, deadline_count, active_days, p7_completed
            ),
        })
    return sorted(result, key=lambda item: (-item["score"], -item["completed"], item["user_id"]))


async def claim_streak_reminder(user_id: str, local_day: date) -> bool:
    """Atomically mark the date before sending so restarts cannot duplicate a DM."""
    async with db.acquire() as conn:
        row = await conn.fetchrow(
            """UPDATE users SET streak_reminder_date=$2
               WHERE user_id=$1 AND notify_enabled=1
                 AND streak_reminder_date IS DISTINCT FROM $2
               RETURNING user_id""",
            user_id, local_day,
        )
    if row is not None:
        db.query_cache.invalidate_tables(["users"])
    return row is not None
