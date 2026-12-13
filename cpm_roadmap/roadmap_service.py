"""
cpm_roadmap/roadmap_service.py — Strategic Milestone Roadmap Management & Health Predictor Engine.

Features:
  - Strategic Milestone CRUD operations
  - Task-to-Milestone association
  - Realtime Health Predictor Engine (🟢 On Track / 🟡 At Risk / 🔴 Delayed)
  - Bottleneck task identification and Project Lead risk reporting
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any, List, Optional

from core.database import db
from cpm_roadmap.models import HealthStatus, MilestoneHealth, ProjectMilestone

log = logging.getLogger(__name__)


def _coerce_utc_datetime(val: Any) -> datetime:
    """Parse ISO strings or naive/aware datetimes into a UTC-aware datetime."""
    if isinstance(val, datetime):
        return val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val.astimezone(timezone.utc)
    if isinstance(val, str):
        raw = val.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


# ─────────────────────────────────────────────────────────────────────────────
# 1. Milestone Operations
# ─────────────────────────────────────────────────────────────────────────────

async def create_milestone(
    project_id: int,
    title: str,
    target_date: datetime,
) -> ProjectMilestone:
    """Create a new strategic milestone for a project."""
    row = await db.afetchone(
        """
        INSERT INTO project_milestones (project_id, title, target_date, status)
        VALUES ($1, $2, $3, 'active')
        RETURNING milestone_id, project_id, title, target_date, status
        """,
        (project_id, title.strip(), target_date),
    )
    if not row:
        raise RuntimeError("Failed to create milestone in database.")
    return ProjectMilestone.from_row(row)


async def get_milestone(milestone_id: int) -> Optional[ProjectMilestone]:
    """Retrieve milestone by ID with aggregated task counts and story points."""
    row = await db.afetchone(
        """
        SELECT m.milestone_id, m.project_id, m.title, m.target_date, m.status,
               COUNT(t.task_id) AS total_tasks,
               COUNT(t.task_id) FILTER (WHERE t.status = 'Completed') AS completed_tasks,
               COALESCE(SUM(t.story_points), 0) AS total_points,
               COALESCE(SUM(t.story_points) FILTER (WHERE t.status = 'Completed'), 0) AS completed_points
        FROM project_milestones m
        LEFT JOIN tasks t ON t.milestone_id = m.milestone_id AND t.is_deleted = FALSE AND t.status != 'Cancelled' AND COALESCE(t.is_private, FALSE) = FALSE
        WHERE m.milestone_id = $1
        GROUP BY m.milestone_id, m.project_id, m.title, m.target_date, m.status
        """,
        (milestone_id,),
    )
    if not row:
        return None
    return ProjectMilestone.from_row(row)


async def get_project_milestones(project_id: int) -> List[ProjectMilestone]:
    """List all milestones for a project ordered by target delivery date."""
    rows = await db.afetchall(
        """
        SELECT m.milestone_id, m.project_id, m.title, m.target_date, m.status,
               COUNT(t.task_id) AS total_tasks,
               COUNT(t.task_id) FILTER (WHERE t.status = 'Completed') AS completed_tasks,
               COALESCE(SUM(t.story_points), 0) AS total_points,
               COALESCE(SUM(t.story_points) FILTER (WHERE t.status = 'Completed'), 0) AS completed_points
        FROM project_milestones m
        LEFT JOIN tasks t ON t.milestone_id = m.milestone_id AND t.is_deleted = FALSE AND t.status != 'Cancelled' AND COALESCE(t.is_private, FALSE) = FALSE
        WHERE m.project_id = $1
        GROUP BY m.milestone_id, m.project_id, m.title, m.target_date, m.status
        ORDER BY m.target_date ASC
        LIMIT 25
        """,
        (project_id,),
    )
    return [ProjectMilestone.from_row(r) for r in (rows or [])]


async def attach_task_to_milestone(task_id: int, milestone_id: int, project_id: int) -> bool:
    """Link a project task to a milestone."""
    res = await db.aexecute(
        """
        UPDATE tasks
        SET milestone_id = $1
        WHERE task_id = $2 AND project_id = $3 AND is_deleted = FALSE
        """,
        (milestone_id, task_id, project_id),
    )
    return "UPDATE 1" in res


async def get_milestone_tasks(milestone_id: int) -> List[dict[str, Any]]:
    """Retrieve all tasks attached to a milestone."""
    rows = await db.afetchall(
        """
        SELECT task_id, task, status, priority, story_points, deadline
        FROM tasks
        WHERE milestone_id = $1 AND is_deleted = FALSE AND COALESCE(is_private, FALSE) = FALSE
        ORDER BY priority DESC, created_at ASC
        LIMIT 200
        """,
        (milestone_id,),
    )
    return [dict(r) for r in (rows or [])]


# ─────────────────────────────────────────────────────────────────────────────
# 2. Health Predictor Engine
# ─────────────────────────────────────────────────────────────────────────────

def calculate_milestone_health(
    milestone: ProjectMilestone,
    start_date: datetime,
    now: datetime,
    bottlenecks: Optional[List[dict[str, Any]]] = None,
) -> MilestoneHealth:
    """
    Pure calculation: compute health classification based on progress vs elapsed time.
    """
    # 1. Elapsed Time Ratio
    target_dt = _coerce_utc_datetime(milestone.target_date)
    start_dt = _coerce_utc_datetime(start_date)
    now_dt = _coerce_utc_datetime(now)
    total_time = (target_dt - start_dt).total_seconds()
    if total_time <= 0:
        elapsed_pct = 100.0
    else:
        elapsed = (now_dt - start_dt).total_seconds()
        elapsed_pct = max(0.0, min(100.0, round((elapsed / total_time) * 100.0, 1)))

    # 2. Completed Work Ratio
    if milestone.total_points > 0:
        progress_pct = round((milestone.completed_points / milestone.total_points) * 100.0, 1)
    elif milestone.total_tasks > 0:
        progress_pct = round((milestone.completed_tasks / milestone.total_tasks) * 100.0, 1)
    else:
        progress_pct = 0.0

    gap = round(elapsed_pct - progress_pct, 1)
    b_list = bottlenecks or []

    # 3. Health Classification
    # 🟢 On Track: progress is on pace or ahead, or lag <= 10%
    if progress_pct >= 100.0 or gap <= 10.0:
        status = HealthStatus.ON_TRACK
        rec = "งานดำเนินไปตามแผนและสอดคล้องกับกรอบเวลาส่งมอบ รักษาความเร็วในการทำงานนี้ต่อไป"
        b_list = []

    # 🟡 At Risk: progress lags between 10% and 25%
    elif gap <= 25.0:
        status = HealthStatus.AT_RISK
        rec = f"ความคืบหน้าช้ากว่าแผน {gap}% แนะนำให้ปรับลดขอบเขตงาน (Scope Reduction) หรือเพิ่มกำลังคนเพื่อเร่งส่งมอบ"

    # 🔴 Delayed: progress lags > 25%
    else:
        status = HealthStatus.DELAYED
        rec = f"ความคืบหน้าช้ากว่าแผน {gap}% มีความเสี่ยงสูงที่จะส่งมอบไม่ทันตามเป้าหมาย! ต้องแก้ไขงานคอขวดด่วน"

    return MilestoneHealth(
        milestone_id=milestone.milestone_id,
        title=milestone.title,
        target_date=milestone.target_date,
        status=status,
        elapsed_pct=elapsed_pct,
        progress_pct=progress_pct,
        gap_pct=gap,
        recommendation=rec,
        bottleneck_tasks=b_list,
    )


async def predict_milestone_health(milestone_id: int) -> MilestoneHealth:
    """
    Calculate realtime health status for a milestone by querying database
    and passing parameters to calculate_milestone_health.
    """
    milestone = await get_milestone(milestone_id)
    if not milestone:
        raise ValueError(f"Milestone #{milestone_id} not found.")

    proj_row = await db.afetchone(
        "SELECT created_at FROM projects WHERE project_id = $1",
        (milestone.project_id,),
    )
    target_dt = _coerce_utc_datetime(milestone.target_date)
    raw_start = proj_row.get("created_at") if proj_row else None
    start_date = _coerce_utc_datetime(raw_start) if raw_start is not None else (target_dt - timedelta(days=30))
    now = datetime.now(timezone.utc)

    bottlenecks = await _identify_bottlenecks(milestone.project_id, milestone.milestone_id)
    return calculate_milestone_health(milestone, start_date, now, bottlenecks)


async def _identify_bottlenecks_batch(
    project_id: int, milestone_ids: List[int]
) -> dict[int, List[dict[str, Any]]]:
    """Batch-fetch top bottleneck tasks for multiple milestones in a single query."""
    if not milestone_ids:
        return {}
    now_utc = datetime.now(timezone.utc)
    rows = await db.afetchall(
        """
        WITH ranked AS (
            SELECT t.milestone_id, t.task_id, t.task, t.status, t.deadline,
                   COUNT(dep.task_id) AS blocked_dependents_count,
                   ROW_NUMBER() OVER (
                       PARTITION BY t.milestone_id
                       ORDER BY COUNT(dep.task_id) DESC, t.deadline ASC NULLS LAST
                   ) AS rn
            FROM tasks t
            LEFT JOIN project_task_dependencies d ON d.blocked_by_task_id = t.task_id
            LEFT JOIN tasks dep
              ON dep.task_id = d.task_id
             AND dep.is_deleted = FALSE
             AND dep.status NOT IN ('Completed', 'Cancelled')
            WHERE t.project_id = $1
              AND t.milestone_id = ANY($2::int[])
              AND t.status NOT IN ('Completed', 'Cancelled')
              AND COALESCE(t.is_private, FALSE) = FALSE
              AND t.is_deleted = FALSE
            GROUP BY t.milestone_id, t.task_id, t.task, t.status, t.deadline
            HAVING COUNT(dep.task_id) > 0
                OR (
                    CASE
                        WHEN TRIM(COALESCE(t.deadline, '')) ~ '^\\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\\d|3[01])([T ]([01]\\d|2[0-3]):[0-5]\\d(:[0-5]\\d(\\.\\d+)?)?([Zz]|[+-]([01]\\d|2[0-3]):?[0-5]\\d)?)?$'
                        THEN TRIM(t.deadline)::timestamptz < $3
                        ELSE FALSE
                    END
                )
        )
        SELECT milestone_id, task_id, task, status, deadline, blocked_dependents_count
        FROM ranked
        WHERE rn <= 5
        ORDER BY milestone_id, rn ASC
        """,
        (project_id, milestone_ids, now_utc),
    )
    grouped: dict[int, List[dict[str, Any]]] = {}
    for r in (rows or []):
        mid = int(r["milestone_id"])
        bucket = grouped.setdefault(mid, [])
        if len(bucket) < 5:
            bucket.append(dict(r))
    return grouped


async def predict_project_milestones_health(
    project_id: int,
    milestones: List[ProjectMilestone],
    project_created_at: Any = None,
) -> dict[int, MilestoneHealth]:
    """
    Compute health for a batch of already-loaded milestones without N+1 queries.
    Only fetches bottleneck tasks (in 1 batched query) for AT_RISK/DELAYED milestones.
    """
    if not milestones:
        return {}

    now = datetime.now(timezone.utc)
    if project_created_at is None:
        proj_row = await db.afetchone(
            "SELECT created_at FROM projects WHERE project_id = $1",
            (project_id,),
        )
        project_created_at = proj_row.get("created_at") if proj_row else None

    health_map: dict[int, MilestoneHealth] = {}
    needs_bottlenecks: List[ProjectMilestone] = []
    start_dates: dict[int, datetime] = {}

    for m in milestones:
        target_dt = _coerce_utc_datetime(m.target_date)
        start_dt = (
            _coerce_utc_datetime(project_created_at)
            if project_created_at is not None
            else (target_dt - timedelta(days=30))
        )
        start_dates[m.milestone_id] = start_dt
        h = calculate_milestone_health(m, start_dt, now, bottlenecks=[])
        health_map[m.milestone_id] = h
        if h.status in (HealthStatus.AT_RISK, HealthStatus.DELAYED):
            needs_bottlenecks.append(m)

    if needs_bottlenecks:
        bn_map = await _identify_bottlenecks_batch(
            project_id, [m.milestone_id for m in needs_bottlenecks]
        )
        for m in needs_bottlenecks:
            bns = bn_map.get(m.milestone_id, [])
            if bns:
                health_map[m.milestone_id] = calculate_milestone_health(
                    m, start_dates[m.milestone_id], now, bottlenecks=bns
                )

    return health_map


async def _identify_bottlenecks(project_id: int, milestone_id: int) -> List[dict[str, Any]]:
    """
    Identify critical bottleneck tasks that block multiple other tasks
    or are overdue within the project/milestone.
    """
    now_utc = datetime.now(timezone.utc)
    rows = await db.afetchall(
        """
        SELECT t.task_id, t.task, t.status, t.deadline,
               COUNT(dep.task_id) AS blocked_dependents_count
        FROM tasks t
        LEFT JOIN project_task_dependencies d ON d.blocked_by_task_id = t.task_id
        LEFT JOIN tasks dep
          ON dep.task_id = d.task_id
         AND dep.is_deleted = FALSE
         AND dep.status NOT IN ('Completed', 'Cancelled')
        WHERE t.project_id = $1
          AND t.milestone_id = $2
          AND t.status NOT IN ('Completed', 'Cancelled')
          AND COALESCE(t.is_private, FALSE) = FALSE
          AND t.is_deleted = FALSE
        GROUP BY t.task_id, t.task, t.status, t.deadline
        HAVING COUNT(dep.task_id) > 0
            OR (
                CASE
                    WHEN TRIM(COALESCE(t.deadline, '')) ~ '^\\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\\d|3[01])([T ]([01]\\d|2[0-3]):[0-5]\\d(:[0-5]\\d(\\.\\d+)?)?([Zz]|[+-]([01]\\d|2[0-3]):?[0-5]\\d)?)?$'
                    THEN TRIM(t.deadline)::timestamptz < $3
                    ELSE FALSE
                END
            )
        ORDER BY COUNT(dep.task_id) DESC, t.deadline ASC NULLS LAST
        LIMIT 5
        """,
        (project_id, milestone_id, now_utc),
    )
    return [dict(r) for r in (rows or [])]
