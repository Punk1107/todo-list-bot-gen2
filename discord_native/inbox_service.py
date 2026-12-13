"""
discord_native/inbox_service.py — Interactive Triage & Clarification Inbox
(Gen 6.0 Feature 69 — /inbox).

Collects incomplete tasks (missing deadline, P0 priority, missing category, or
unassigned project tasks), ranks them by WSJF Urgency Score (Feature 99) +
clarification gap weight, and exposes atomic 1-click triage actions:
  Today / Tomorrow / Defer +1w / Set Priority / Set Category / Delegate / Trash.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Optional

import pytz

from core.database import db
from search_recommendation.adaptive_weights import compute_wsjf_score

log = logging.getLogger(__name__)


@dataclass
class InboxItem:
    task_id: int
    task: str
    priority: int
    status: str
    deadline: Optional[str]
    category_id: Optional[int]
    project_id: Optional[int]
    guild_id: Optional[str]
    tags: Optional[str]
    estimated_hours: Optional[float]
    story_points: Optional[int]
    created_at: Optional[datetime]
    missing_fields: list[str] = field(default_factory=list)
    wsjf_score: float = 0.0
    age_days: float = 0.0


def _parse_dt(raw: Any) -> Optional[datetime]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    s = str(raw).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def score_triage_candidate(row: dict[str, Any], *, now_utc: Optional[datetime] = None) -> InboxItem:
    """Compute missing clarification gaps and WSJF Urgency Score (Feature 99) for one task."""
    now = now_utc or datetime.now(timezone.utc)
    prio = int(row.get("priority") or 0)
    dl_raw = (row.get("deadline") or "").strip() if row.get("deadline") else None
    cat_id = row.get("category_id")
    proj_id = row.get("project_id")
    assignee_cnt = int(row.get("assignee_count") or 0)

    missing: list[str] = []
    if not dl_raw:
        missing.append("deadline")
    if prio <= 0:
        missing.append("priority")
    if cat_id is None:
        missing.append("category")
    if proj_id is not None and assignee_cnt <= 0:
        missing.append("assignee")

    created_dt = _parse_dt(row.get("created_at"))
    age_days = max(0.0, (now - created_dt).total_seconds() / 86400.0) if created_dt else 0.0

    # Derive WSJF components (0..100 scale) matching Feature 99 contract
    priority_raw = (max(0, min(7, prio)) / 7.0) * 100.0 if prio > 0 else 30.0
    urgency_raw = 0.0
    overdue_raw = 0.0
    dl_dt = _parse_dt(dl_raw)
    if dl_dt is not None:
        hours_left = (dl_dt - now).total_seconds() / 3600.0
        if hours_left < 0:
            overdue_raw = min(100.0, 60.0 + abs(hours_left) * 1.5)
            urgency_raw = 100.0
        elif hours_left <= 24:
            urgency_raw = 90.0
        elif hours_left <= 72:
            urgency_raw = 65.0
        else:
            urgency_raw = max(15.0, 55.0 - hours_left / 24.0)
    else:
        # Missing deadline gains urgency as task sits untriaged in inbox
        urgency_raw = min(85.0, 35.0 + age_days * 4.0)

    est_h = float(row["estimated_hours"]) if row.get("estimated_hours") is not None else None
    sp = int(row["story_points"]) if row.get("story_points") is not None else None
    base_wsjf = compute_wsjf_score(
        priority_raw,
        urgency_raw,
        overdue_raw,
        estimated_hours=est_h,
        story_points=sp,
    )
    # Clarification gap & staleness nudge (keeps WSJF in 0..100)
    gap_boost = min(12.0, len(missing) * 2.5 + min(4.5, age_days * 0.35))
    final_wsjf = round(min(100.0, base_wsjf + gap_boost), 2)

    return InboxItem(
        task_id=int(row["task_id"]),
        task=str(row.get("task") or ""),
        priority=prio,
        status=str(row.get("status") or "Pending"),
        deadline=dl_raw,
        category_id=int(cat_id) if cat_id is not None else None,
        project_id=int(proj_id) if proj_id is not None else None,
        guild_id=str(row["guild_id"]) if row.get("guild_id") else None,
        tags=row.get("tags"),
        estimated_hours=est_h,
        story_points=sp,
        created_at=created_dt,
        missing_fields=missing,
        wsjf_score=final_wsjf,
        age_days=round(age_days, 1),
    )


async def fetch_triage_inbox(
    user_id: str,
    *,
    guild_id: Optional[str] = None,
    limit: int = 40,
) -> list[InboxItem]:
    """
    Fetch incomplete tasks belonging to ``user_id`` (owned or assigned) and
    sort them descending by WSJF Urgency Score (Feature 99).
    """
    uid = str(user_id)
    params: list[Any] = [uid, int(limit)]
    guild_clause = ""
    if guild_id:
        guild_clause = " AND (t.guild_id IS NULL OR t.guild_id = $3)"
        params.append(str(guild_id))

    rows = await db.afetchall(
        f"""SELECT t.task_id, t.task, t.priority, t.status, t.deadline,
                   t.category_id, t.project_id, t.guild_id, t.tags,
                   t.estimated_hours, t.story_points, t.created_at,
                   (SELECT COUNT(*) FROM task_assignees ta WHERE ta.task_id = t.task_id)
                   + (SELECT COUNT(*) FROM task_role_assignments tr WHERE tr.task_id = t.task_id)
                   AS assignee_count
            FROM tasks t
            WHERE t.is_deleted = FALSE
              AND t.status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
              AND (
                    t.owner_id = $1
                    OR EXISTS (
                        SELECT 1 FROM task_assignees ta2
                        WHERE ta2.task_id = t.task_id AND ta2.user_id = $1
                    )
              )
              AND (
                    NULLIF(TRIM(COALESCE(t.deadline, '')), '') IS NULL
                    OR COALESCE(t.priority, 0) = 0
                    OR t.category_id IS NULL
                    OR (
                        t.project_id IS NOT NULL
                        AND NOT EXISTS (SELECT 1 FROM task_assignees ta3 WHERE ta3.task_id = t.task_id)
                        AND NOT EXISTS (SELECT 1 FROM task_role_assignments tr3 WHERE tr3.task_id = t.task_id)
                    )
              )
              {guild_clause}
            ORDER BY t.created_at ASC
            LIMIT $2""",
        tuple(params),
    )

    now = datetime.now(timezone.utc)
    items = [score_triage_candidate(dict(r), now_utc=now) for r in (rows or [])]
    items = [it for it in items if it.missing_fields]
    items.sort(key=lambda it: (-it.wsjf_score, -len(it.missing_fields), it.task_id))
    return items


async def triage_set_deadline_preset(
    task_id: int,
    user_id: str,
    preset: str,
    tz_name: str = "Asia/Bangkok",
) -> str:
    """Set task deadline using 1-click presets: 'today', 'tomorrow', or 'defer_1w'."""
    try:
        tz = pytz.timezone(tz_name)
    except Exception:
        tz = pytz.utc
    local_now = datetime.now(tz)

    if preset == "today":
        target_local = local_now.replace(hour=18, minute=0, second=0, microsecond=0)
        if target_local <= local_now:
            target_local = (local_now + timedelta(hours=2)).replace(second=0, microsecond=0)
    elif preset == "tomorrow":
        target_local = (local_now + timedelta(days=1)).replace(hour=18, minute=0, second=0, microsecond=0)
    elif preset == "defer_1w":
        target_local = (local_now + timedelta(days=7)).replace(hour=18, minute=0, second=0, microsecond=0)
    else:
        raise ValueError(f"Unknown deadline preset: {preset}")

    iso_utc = target_local.astimezone(timezone.utc).isoformat()
    res = await db.aexecute(
        """UPDATE tasks
           SET deadline=$1, dm_reminded=0, last_reminder=NULL, updated_at=NOW()
           WHERE task_id=$2
             AND (
                 owner_id=$3
                 OR EXISTS (
                     SELECT 1 FROM task_assignees ta
                     WHERE ta.task_id = tasks.task_id AND ta.user_id = $3
                 )
             )
             AND is_deleted=FALSE
           RETURNING task_id""",
        (iso_utc, int(task_id), str(user_id)),
    )
    if res is False or res == 0 or (isinstance(res, str) and res.strip().endswith(" 0")):
        return False
    db.invalidate_stats(str(user_id))
    await db.alog_action(str(user_id), "inbox_set_deadline", str(task_id), f"{preset}->{iso_utc[:16]}")
    return iso_utc


async def triage_set_priority(task_id: int, user_id: str, priority: int) -> int | bool:
    clean_p = max(0, min(7, int(priority)))
    res = await db.aexecute(
        """UPDATE tasks SET priority=$1, updated_at=NOW()
           WHERE task_id=$2
             AND (
                 owner_id=$3
                 OR EXISTS (
                     SELECT 1 FROM task_assignees ta
                     WHERE ta.task_id = tasks.task_id AND ta.user_id = $3
                 )
             )
             AND is_deleted=FALSE
           RETURNING task_id""",
        (clean_p, int(task_id), str(user_id)),
    )
    if res is False or res == 0 or (isinstance(res, str) and res.strip().endswith(" 0")):
        return False
    db.invalidate_stats(str(user_id))
    await db.alog_action(str(user_id), "inbox_set_priority", str(task_id), f"P{clean_p}")
    return clean_p


async def triage_set_category(task_id: int, user_id: str, category_id: int) -> int | bool:
    res = await db.aexecute(
        """UPDATE tasks SET category_id=$1, updated_at=NOW()
           WHERE task_id=$2
             AND (
                 owner_id=$3
                 OR EXISTS (
                     SELECT 1 FROM task_assignees ta
                     WHERE ta.task_id = tasks.task_id AND ta.user_id = $3
                 )
             )
             AND EXISTS (
                 SELECT 1 FROM categories c
                 WHERE c.category_id = $1 AND c.owner_id = $3
             )
             AND is_deleted=FALSE
           RETURNING task_id""",
        (int(category_id), int(task_id), str(user_id)),
    )
    if res is False or res == 0 or (isinstance(res, str) and res.strip().endswith(" 0")):
        return False
    db.invalidate_stats(str(user_id))
    await db.alog_action(str(user_id), "inbox_set_category", str(task_id), f"cat={category_id}")
    return int(category_id)


async def triage_delegate(
    task_id: int,
    actor_id: str,
    target_user_id: str,
    *,
    guild_id: Optional[str] = None,
    is_guild_admin: bool = False,
) -> str:
    """Delegate a task via assignments.service.assign_users (falls back to direct assignee insert)."""
    clean_target = "".join(ch for ch in str(target_user_id) if ch.isdigit())
    if not clean_target:
        raise ValueError("Please provide a valid user mention or numeric Discord user ID.")
    from assignments import service as assign_service
    await assign_service.assign_users(
        int(task_id),
        [clean_target],
        str(actor_id),
        guild_id=str(guild_id) if guild_id else None,
        is_guild_admin=is_guild_admin,
    )
    await db.alog_action(str(actor_id), "inbox_delegated", str(task_id), f"to={clean_target}")
    return clean_target


async def triage_trash(
    task_id: int,
    user_id: str,
    *,
    guild_id: Optional[str] = None,
    is_guild_admin: bool = False,
) -> bool:
    """Move an untriaged task into the Recycle Bin safely."""
    row = await db.afetchone(
        """UPDATE tasks
           SET is_deleted=TRUE, deleted_at=NOW(), updated_at=NOW()
           WHERE task_id=$1 AND owner_id=$2 AND is_deleted=FALSE
           RETURNING task_id""",
        (int(task_id), str(user_id)),
    )
    if row:
        db.invalidate_stats(str(user_id))
        await db.alog_action(str(user_id), "inbox_trashed", str(task_id), "soft_deleted")
        return True
    return False
