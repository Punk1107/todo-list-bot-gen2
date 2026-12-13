"""
Service layer for Data Visualization queries and metric series calculation.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from core.database import db

log = logging.getLogger(__name__)


async def get_user_365_day_completions(user_id: str) -> dict[str, int]:
    """
    Fetches the number of completed tasks per day over the past 365 days for a user.
    Returns mapping of 'YYYY-MM-DD' -> count.
    """
    query = """
        SELECT DATE(COALESCE(completed_at, updated_at)) AS cdate, COUNT(*) AS cnt
        FROM tasks
        WHERE owner_id = $1
          AND status = 'Completed'
          AND is_deleted = FALSE
          AND COALESCE(completed_at, updated_at) >= NOW() - INTERVAL '365 days'
        GROUP BY cdate
        ORDER BY cdate ASC
    """
    rows = await db.fetchall(query, str(user_id))
    result: dict[str, int] = {}
    for r in rows:
        cdate = r["cdate"]
        if isinstance(cdate, (date, datetime)):
            key = cdate.strftime("%Y-%m-%d")
        else:
            key = str(cdate)
        result[key] = int(r["cnt"])
    return result


async def get_user_7day_activity(user_id: str) -> list[int]:
    """
    Fetches task completion count for each of the last 7 days (oldest to newest).
    """
    today = datetime.now(timezone.utc).date()
    seven_days_ago = today - timedelta(days=6)
    seven_days_ago_dt = datetime(seven_days_ago.year, seven_days_ago.month, seven_days_ago.day)

    query = """
        SELECT DATE(COALESCE(completed_at, updated_at)) AS cdate, COUNT(*) AS cnt
        FROM tasks
        WHERE owner_id = $1
          AND status = 'Completed'
          AND is_deleted = FALSE
          AND COALESCE(completed_at, updated_at) >= $2
        GROUP BY cdate
    """
    rows = await db.fetchall(query, str(user_id), seven_days_ago_dt)
    counts_map = {str(r["cdate"]): int(r["cnt"]) for r in rows}

    result = []
    for i in range(7):
        d_str = (seven_days_ago + timedelta(days=i)).isoformat()
        result.append(counts_map.get(d_str, 0))
    return result


async def get_sprint_burndown_data(sprint_id: int) -> Optional[dict[str, Any]]:
    """
    Calculates day-by-day Burndown series for a Sprint:
    - total_points: initial committed points
    - ideal_burn: line from total_points to 0
    - actual_burn: remaining points recorded per day
    """
    sprint_row = await db.fetchone(
        "SELECT * FROM sprints WHERE sprint_id = $1",
        int(sprint_id),
    )
    if not sprint_row:
        return None

    tasks = await db.fetchall(
        "SELECT task_id, status, story_points, updated_at FROM tasks WHERE sprint_id = $1 AND is_deleted = FALSE AND status != 'Cancelled' AND COALESCE(is_private, FALSE) = FALSE LIMIT 1000",
        int(sprint_id),
    )

    total_pts = float(sprint_row.get("total_points") or 0.0)
    if total_pts <= 0.0:
        total_pts = sum(float(t.get("story_points") or 0.0) for t in tasks)
    if total_pts <= 0.0:
        total_pts = float(len(tasks))  # Fallback to task count if no story points set

    # Determine sprint duration
    start_dt = sprint_row.get("start_date") or sprint_row.get("created_at")
    end_dt = sprint_row.get("end_date")

    now_utc = datetime.now(timezone.utc)
    if start_dt is None:
        start_dt = now_utc - timedelta(days=7)
    if end_dt is None:
        end_dt = start_dt + timedelta(days=14)

    if start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=timezone.utc)
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=timezone.utc)

    total_days = min(365, max(2, (end_dt.date() - start_dt.date()).days + 1))
    day_labels = [f"D{i+1}" for i in range(total_days)]

    # Ideal burn: linear decline to 0
    ideal_burn = [
        max(0.0, total_pts - (total_pts / float(total_days - 1)) * i)
        for i in range(total_days)
    ]

    # Actual burn: calculate remaining points
    completed_pts = float(sprint_row.get("completed_points") or 0.0)
    if completed_pts <= 0.0:
        completed_pts = sum(
            float(t.get("story_points") or 0.0)
            for t in tasks
            if t.get("status") == "Completed"
        )
        if completed_pts <= 0.0 and all(not t.get("story_points") for t in tasks):
            completed_pts = float(sum(1 for t in tasks if t.get("status") == "Completed"))
    current_remaining = max(0.0, total_pts - completed_pts)

    days_elapsed = min(total_days, max(1, (now_utc.date() - start_dt.date()).days + 1))
    actual_burn = []
    for i in range(days_elapsed):
        # Interpolate progress from total_pts down to current_remaining
        if days_elapsed == 1:
            actual_burn.append(current_remaining)
        else:
            prog = (total_pts - current_remaining) / float(days_elapsed - 1) * i
            actual_burn.append(max(0.0, total_pts - prog))

    return {
        "sprint_name": sprint_row.get("name") or f"Sprint #{sprint_id}",
        "total_points": total_pts,
        "ideal_burn": ideal_burn,
        "actual_burn": actual_burn,
        "day_labels": day_labels,
    }


async def get_sprint_cfd_data(sprint_id: int) -> Optional[dict[str, Any]]:
    """
    Calculates Cumulative Flow Diagram series (Pending, In Progress, Completed)
    across the active days of the sprint.
    """
    sprint_row = await db.fetchone(
        "SELECT * FROM sprints WHERE sprint_id = $1",
        int(sprint_id),
    )
    if not sprint_row:
        return None

    tasks = await db.fetchall(
        "SELECT task_id, status, created_at, updated_at FROM tasks WHERE sprint_id = $1 AND is_deleted = FALSE AND status != 'Cancelled' AND COALESCE(is_private, FALSE) = FALSE LIMIT 1000",
        int(sprint_id),
    )

    now_utc = datetime.now(timezone.utc)
    start_dt = sprint_row.get("start_date") or sprint_row.get("created_at") or (now_utc - timedelta(days=7))
    if start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=timezone.utc)

    num_days = min(14, max(3, (now_utc.date() - start_dt.date()).days + 1))
    dates = [(start_dt + timedelta(days=i)).strftime("%b %d") for i in range(num_days)]

    # Current task status breakdown (exclude Cancelled)
    completed_cnt = sum(1 for t in tasks if t.get("status") == "Completed")
    in_prog_cnt = sum(1 for t in tasks if t.get("status") in ("In_Progress", "In Progress", "In_Review"))
    pending_cnt = sum(1 for t in tasks if t.get("status") not in ("Completed", "In_Progress", "In Progress", "In_Review", "Cancelled"))

    # Construct gradual accumulation series ending at exact current counts on the final day
    total_tracked = completed_cnt + in_prog_cnt + pending_cnt
    completed_series = [
        completed_cnt if i == num_days - 1 else max(0, int(completed_cnt * (i + 1) / num_days))
        for i in range(num_days)
    ]
    in_prog_series = [in_prog_cnt] * num_days
    pending_series = [
        pending_cnt if i == num_days - 1 else max(0, total_tracked - completed_series[i] - in_prog_series[i])
        for i in range(num_days)
    ]

    return {
        "title": sprint_row.get("name") or f"Sprint #{sprint_id}",
        "dates": dates,
        "completed_series": completed_series,
        "in_progress_series": in_prog_series,
        "pending_series": pending_series,
    }


async def get_project_velocity_history(project_id: int) -> dict[str, Any]:
    """
    Fetches the last 6 sprints for a project to build the Velocity Comparison Chart.
    """
    proj = await db.fetchone("SELECT name FROM projects WHERE project_id = $1", int(project_id))
    proj_name = proj.get("name") if proj else f"Project #{project_id}"

    sprints = await db.fetchall(
        """SELECT s.sprint_id,
                  s.name,
                  s.status,
                  COALESCE(SUM(t.story_points), 0) AS total_points,
                  COALESCE(SUM(t.story_points) FILTER (WHERE t.status = 'Completed'), 0) AS completed_points
           FROM sprints s
           LEFT JOIN tasks t ON t.sprint_id = s.sprint_id AND t.is_deleted = FALSE AND t.status != 'Cancelled' AND COALESCE(t.is_private, FALSE) = FALSE
           WHERE s.project_id = $1
           GROUP BY s.sprint_id, s.name, s.status
           ORDER BY s.sprint_id DESC
           LIMIT 6""",
        int(project_id),
    )
    sprints = sorted(sprints or [], key=lambda s: int(s.get("sprint_id", 0)))

    sprint_names = [s.get("name") or f"S{s['sprint_id']}" for s in sprints]
    planned_pts = [float(s.get("total_points") or 0.0) for s in sprints]
    completed_pts = [float(s.get("completed_points") or 0.0) for s in sprints]

    return {
        "project_name": proj_name,
        "sprint_names": sprint_names,
        "planned_points": planned_pts,
        "completed_points": completed_pts,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Gen 6.0 Pillar 8: Kanban Swimlane + Little's Law (F45) & 6-Axis Radar (F46)
# ─────────────────────────────────────────────────────────────────────────────

async def get_project_kanban_snapshot_data(
    project_id: int,
    viewer_id: Optional[str] = None,
) -> dict[str, Any]:
    """Fetch 4-column Kanban tasks & compute Little's Law recommended WIP (F102)."""
    from visualization.studio_math import compute_littles_law_wip

    proj = await db.fetchone(
        "SELECT project_id, guild_id, name FROM projects WHERE project_id = $1",
        (int(project_id),),
    )
    proj_name = str((proj or {}).get("name") or f"Project #{project_id}")
    wip_limit = int((proj or {}).get("wip_limit") or 0)
    if proj and proj.get("guild_id"):
        try:
            from collaboration import service as collab_service

            raw_wip = await collab_service.get_project_wip_limit(int(project_id), str(proj["guild_id"]))
            if raw_wip is not None:
                wip_limit = int(raw_wip)
        except Exception:
            pass

    if viewer_id is not None:
        rows = await db.fetchall(
            """
            SELECT task_id, task, status, priority, deadline, created_at, completed_at
              FROM tasks
             WHERE project_id = $1
               AND COALESCE(is_deleted, FALSE) = FALSE
               AND status <> 'Cancelled'
               AND (COALESCE(is_private, FALSE) = FALSE OR owner_id = $2)
             ORDER BY priority DESC, task_id ASC
             LIMIT 200
            """,
            (int(project_id), str(viewer_id)),
        )
    else:
        rows = await db.fetchall(
            """
            SELECT task_id, task, status, priority, deadline, created_at, completed_at
              FROM tasks
             WHERE project_id = $1
               AND COALESCE(is_deleted, FALSE) = FALSE
               AND status <> 'Cancelled'
               AND COALESCE(is_private, FALSE) = FALSE
             ORDER BY priority DESC, task_id ASC
             LIMIT 200
            """,
            (int(project_id),),
        )
    now = datetime.now(timezone.utc)
    cutoff_30d = now - timedelta(days=30)

    cols: dict[str, list[dict[str, Any]]] = {
        "pending": [],
        "in_progress": [],
        "blocked": [],
        "completed": [],
    }
    completed_30d = 0
    cycle_hours_samples: list[float] = []

    for r in rows or []:
        st_raw = str(r.get("status") or "Pending").strip().lower().replace(" ", "_")
        if st_raw in ("in_progress", "inprogress", "in_review", "inreview"):
            key = "in_progress"
        elif st_raw == "blocked":
            key = "blocked"
        elif st_raw == "completed":
            key = "completed"
        else:
            key = "pending"

        dl_raw = r.get("deadline")
        is_overdue = False
        if dl_raw and key != "completed":
            try:
                dl_dt = (
                    dl_raw
                    if isinstance(dl_raw, datetime)
                    else datetime.fromisoformat(str(dl_raw).replace("Z", "+00:00"))
                )
                if dl_dt.tzinfo is None:
                    dl_dt = dl_dt.replace(tzinfo=timezone.utc)
                is_overdue = dl_dt < now
            except ValueError:
                pass

        cols[key].append(
            {
                "task_id": int(r["task_id"]),
                "task": str(r.get("task") or f"Task #{r['task_id']}"),
                "priority": int(r.get("priority") or 0),
                "is_overdue": is_overdue,
            }
        )

        if key == "completed":
            comp_dt = r.get("completed_at")
            cr_dt = r.get("created_at")
            if isinstance(comp_dt, datetime):
                c_utc = comp_dt if comp_dt.tzinfo else comp_dt.replace(tzinfo=timezone.utc)
                if c_utc >= cutoff_30d:
                    completed_30d += 1
                    if isinstance(cr_dt, datetime):
                        s_utc = cr_dt if cr_dt.tzinfo else cr_dt.replace(tzinfo=timezone.utc)
                        hrs = max(0.5, (c_utc - s_utc).total_seconds() / 3600.0)
                        cycle_hours_samples.append(min(720.0, hrs))

    avg_cycle_h = (
        sum(cycle_hours_samples) / len(cycle_hours_samples)
        if cycle_hours_samples
        else 36.0
    )
    littles = compute_littles_law_wip(completed_30d, avg_cycle_h, window_days=30)
    return {
        "project_name": proj_name,
        "columns": cols,
        "wip_limit": wip_limit,
        "littles_wip": littles,
    }


async def _compute_6axis_window(
    user_id: str,
    window_start: datetime,
    window_end: datetime,
) -> dict[str, float]:
    """Compute normalized 0..100 scores across all 6 productivity dimensions for [start, end)."""
    uid = str(user_id)
    win_start_naive = (
        window_start.astimezone(timezone.utc).replace(tzinfo=None)
        if window_start.tzinfo is not None
        else window_start
    )
    win_end_naive = (
        window_end.astimezone(timezone.utc).replace(tzinfo=None)
        if window_end.tzinfo is not None
        else window_end
    )
    comp_row = await db.fetchone(
        """
        SELECT
            COUNT(*) AS total_done,
            COUNT(DISTINCT completed_at::date) AS active_days,
            COUNT(*) FILTER (WHERE deadline IS NOT NULL AND completed_at <= deadline) AS on_time_cnt
          FROM task_completion_events
         WHERE user_id = $1 AND completed_at >= $2 AND completed_at < $3
        """,
        (uid, window_start, window_end),
    )
    focus_row = await db.fetchone(
        """
        SELECT COALESCE(SUM(total_work_seconds), 0) AS secs
          FROM focus_sessions
         WHERE user_id = $1 AND updated_at >= $2 AND updated_at < $3
        """,
        (uid, window_start, window_end),
    )
    collab_row = await db.fetchone(
        """
        SELECT
            (SELECT COUNT(*) FROM peer_kudos
              WHERE (from_user_id = $1 OR to_user_id = $1)
                AND created_at >= $2 AND created_at < $3) AS kudos_cnt,
            (SELECT COUNT(*) FROM tasks
              WHERE owner_id = $1 AND project_id IS NOT NULL
                AND status = 'Completed'
                AND is_deleted = FALSE
                AND completed_at >= $4 AND completed_at < $5) AS shared_done
        """,
        (uid, window_start, window_end, win_start_naive, win_end_naive),
    )
    est_rows = await db.fetchall(
        """
        SELECT estimated_hours, actual_hours
          FROM tasks
         WHERE owner_id = $1
           AND status = 'Completed'
           AND is_deleted = FALSE
           AND estimated_hours IS NOT NULL AND estimated_hours > 0
           AND actual_hours IS NOT NULL AND actual_hours > 0
           AND completed_at >= $2 AND completed_at < $3
         LIMIT 200
        """,
        (uid, win_start_naive, win_end_naive),
    )

    total_done = int((comp_row or {}).get("total_done") or 0)
    active_days = int((comp_row or {}).get("active_days") or 0)
    on_time_cnt = int((comp_row or {}).get("on_time_cnt") or 0)
    focus_hrs = float((focus_row or {}).get("secs") or 0.0) / 3600.0
    kudos_cnt = int((collab_row or {}).get("kudos_cnt") or 0)
    shared_done = int((collab_row or {}).get("shared_done") or 0)

    speed_score = min(100.0, round((total_done / 30.0) * 100.0, 1))
    focus_score = min(100.0, round((focus_hrs / 20.0) * 100.0, 1))
    on_time_score = round((on_time_cnt / total_done) * 100.0, 1) if total_done > 0 else 50.0
    consistency_score = min(100.0, round((active_days / 20.0) * 100.0, 1))
    collab_score = min(100.0, round(((kudos_cnt * 2 + shared_done) / 15.0) * 100.0, 1))

    if est_rows:
        accs = []
        for er in est_rows:
            est = float(er["estimated_hours"])
            act = float(er["actual_hours"])
            err_pct = abs(act - est) / max(0.25, est) * 100.0
            accs.append(max(0.0, 100.0 - err_pct))
        est_score = round(sum(accs) / len(accs), 1)
    else:
        est_score = 50.0

    return {
        "Completion Speed": speed_score,
        "Deep Focus": focus_score,
        "On-Time Delivery": on_time_score,
        "Consistency": consistency_score,
        "Team Collaboration": collab_score,
        "Estimation Accuracy": est_score,
    }


async def compute_6axis_radar_comparison(
    user_id: str,
    *,
    now_utc: Optional[datetime] = None,
) -> tuple[dict[str, float], dict[str, float]]:
    """Return (this_30d_scores, prev_30d_scores) for Feature 46 (/stats radar)."""
    now = now_utc or datetime.now(timezone.utc)
    t_30 = now - timedelta(days=30)
    t_60 = now - timedelta(days=60)
    cur = await _compute_6axis_window(user_id, t_30, now)
    prev = await _compute_6axis_window(user_id, t_60, t_30)
    return cur, prev


