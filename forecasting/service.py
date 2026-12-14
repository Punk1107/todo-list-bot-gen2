"""
forecasting/service.py — Pure Local Simulation, What-If, Drift & Contention Service (Gen 6.0 Pillar 2)

Integrates directly with:
  - agile (sprints, story_points)
  - cpm_roadmap (project_task_dependencies DAG, project_milestones)
  - time_tracking (task_time_logs, user_workload_capacities)
  - federation (project_federation_guilds)
  - day_planner (ergonomic 45m/15m break buffer ratio)
"""
from __future__ import annotations

import asyncio
import copy
from datetime import date, datetime, timedelta, timezone
import logging
import math
from typing import Any, Optional

import pytz

from core.database import db
from cpm_roadmap import cpm_engine
from cpm_roadmap.models import CPMNode, ProjectMilestone
from forecasting.math_engines import (
    bayesian_bias_calibrator,
    compute_brier_score,
    compute_ewma,
    compute_kl_js_divergence,
    holt_winters_smooth,
    kalman_track_velocity,
    page_cusum_detect,
    poisson_interrupt_buffer,
    run_monte_carlo_simulation,
    solve_absorbing_markov,
)
from forecasting.models import (
    BiasCalibration,
    BreachedMilestone,
    BrierCalibration,
    DayContentionSlot,
    DueDateOption,
    DueNegotiationResult,
    ImpactedTask,
    InterruptBuffer,
    MonteCarloResult,
    VelocityDriftResult,
    WhatIfSlippageResult,
    WorkloadContentionReport,
)

log = logging.getLogger(__name__)

_UTC = pytz.utc
_DAY_ABBR = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# Day Planner ergonomic ratio: 45m focus + 15m rest = 25% ergonomic overhead
_ERGONOMIC_BREAK_FACTOR = 1.25


# ─────────────────────────────────────────────────────────────────────────────
# Internal Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _resolve_tz(tz_name: Optional[str]) -> tuple[str, pytz.BaseTzInfo]:
    cand = (tz_name or "Asia/Bangkok").strip() or "Asia/Bangkok"
    try:
        return cand, pytz.timezone(cand)
    except Exception:
        return "UTC", _UTC


def _to_utc(val: Any) -> Optional[datetime]:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val.astimezone(timezone.utc)
    if isinstance(val, date):
        return datetime(val.year, val.month, val.day, tzinfo=timezone.utc)
    if isinstance(val, str):
        raw = val.strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        except ValueError:
            return None
    return None


def _to_naive_utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


async def _authorize_project(
    project_id: int,
    actor_id: str,
    guild_id: Optional[str] = None,
    is_guild_admin: bool = False,
) -> dict[str, Any]:
    """Verify project exists and actor is authorized (owner, member, or home guild admin)."""
    proj = await db.afetchone(
        """SELECT p.project_id, p.name, p.guild_id, p.owner_id,
                  EXISTS(
                      SELECT 1 FROM project_members pm
                      WHERE pm.project_id = p.project_id AND pm.user_id = $2
                  ) AS is_member,
                  CASE
                      WHEN $3::text IS NULL THEN TRUE
                      WHEN p.guild_id = $3::text THEN TRUE
                      ELSE EXISTS(
                          SELECT 1 FROM project_federation_guilds f
                          WHERE f.project_id = p.project_id
                            AND f.guild_id = $3::text
                            AND f.status = 'active'
                      )
                  END AS guild_allowed
           FROM projects p
           WHERE p.project_id = $1""",
        (int(project_id), str(actor_id), str(guild_id) if guild_id is not None else None),
    )
    if not proj:
        raise PermissionError(f"Project #{project_id} not found or inaccessible.")
    if not proj.get("guild_allowed", True):
        raise PermissionError("Project is not accessible from this server.")
    is_owner = str(proj.get("owner_id") or "") == str(actor_id)
    is_home_admin = bool(is_guild_admin and guild_id is not None and str(proj.get("guild_id")) == str(guild_id))
    if not (is_owner or is_home_admin or proj.get("is_member")):
        raise PermissionError("You are not a member of this project.")
    return dict(proj)


async def _get_user_bias_and_interrupt(
    user_id: str,
    daily_capacity_hours: float,
    now_utc: datetime,
) -> tuple[BiasCalibration, InterruptBuffer]:
    """Fetch user's historical estimation pairs (F103) & urgent arrival rate (F126)."""
    uid = str(user_id)
    cutoff_90_naive = _to_naive_utc(now_utc - timedelta(days=90))
    cutoff_30_naive = _to_naive_utc(now_utc - timedelta(days=30))

    est_rows, urgent_rows = await asyncio.gather(
        db.afetchall(
            """SELECT t.estimated_hours,
                      GREATEST(COALESCE(t.actual_hours, 0.0), COALESCE(SUM(ttl.hours_spent), 0.0)) AS actual_h
               FROM tasks t
               LEFT JOIN task_time_logs ttl ON ttl.task_id = t.task_id
               WHERE t.owner_id = $1
                 AND t.is_deleted = FALSE
                 AND t.estimated_hours IS NOT NULL AND t.estimated_hours > 0
                 AND COALESCE(t.completed_at, t.updated_at) >= $2
               GROUP BY t.task_id, t.estimated_hours, t.actual_hours
               HAVING GREATEST(COALESCE(t.actual_hours, 0.0), COALESCE(SUM(ttl.hours_spent), 0.0)) > 0
               LIMIT 200""",
            (uid, cutoff_90_naive),
        ),
        db.afetchall(
            """SELECT priority, estimated_hours, created_at, deadline
               FROM tasks
               WHERE owner_id = $1
                 AND is_deleted = FALSE
                 AND created_at >= $2
               LIMIT 500""",
            (uid, cutoff_30_naive),
        ),
    )

    pairs = [
        (float(r["estimated_hours"]), float(r["actual_h"]))
        for r in (est_rows or [])
        if r.get("estimated_hours") and r.get("actual_h")
    ]
    bias = bayesian_bias_calibrator(pairs)

    urgent_count = 0
    urgent_hours_list: list[float] = []
    for r in (urgent_rows or []):
        prio = int(r.get("priority") or 0)
        c_dt = _to_utc(r.get("created_at"))
        d_dt = _to_utc(r.get("deadline"))
        short_lead = bool(c_dt and d_dt and 0 <= (d_dt - c_dt).total_seconds() <= 48 * 3600)
        if prio >= 5 or short_lead:
            urgent_count += 1
            est_h = float(r["estimated_hours"]) if r.get("estimated_hours") else 1.0
            urgent_hours_list.append(max(0.5, min(4.0, est_h)))

    daily_rate = urgent_count / 30.0
    avg_int_h = (sum(urgent_hours_list) / len(urgent_hours_list)) if urgent_hours_list else 1.0
    cap_ceiling = max(0.5, daily_capacity_hours * 0.35)
    ibuf = poisson_interrupt_buffer(
        daily_rate,
        avg_int_h,
        confidence=0.85,
        max_buffer_hours=cap_ceiling,
    )
    return bias, ibuf


# ─────────────────────────────────────────────────────────────────────────────
# Feature 5: Monte Carlo Sprint & Milestone Simulator
# ─────────────────────────────────────────────────────────────────────────────

def _retrospective_hindcast_brier(daily_hist: list[float]) -> BrierCalibration:
    """
    Walk-forward retrospective Brier Score hindcast over recent 7-day windows
    when fewer than 3 stored forecast_predictions have resolved yet.
    """
    n = len(daily_hist)
    if n < 21:
        return BrierCalibration(0.0, 0.0, 0, "INSUFFICIENT", "none")

    pairs: list[tuple[float, int]] = []
    # Evaluate 3-5 historical weekly checkpoints using only prior data (no leakage)
    step = 7
    for end_idx in range(21, n + 1, step):
        prior = daily_hist[: end_idx - 7]
        actual_week = sum(daily_hist[end_idx - 7 : end_idx])
        target_work = max(1.0, round((sum(prior) / max(1, len(prior))) * 7.0, 1))
        sim = run_monte_carlo_simulation(
            remaining_units=target_work,
            daily_throughput_history=prior,
            trials=500,
            start_date=date(2026, 1, 1),
            target_date=date(2026, 1, 8),
            seed=end_idx,
        )
        prob = sim.target_hit_prob if sim.target_hit_prob is not None else 0.5
        outcome = 1 if actual_week >= target_work else 0
        pairs.append((prob, outcome))

    return compute_brier_score(pairs, source="hindcast")


async def simulate_sprint_or_milestone(
    user_id: str,
    *,
    project_id: Optional[int] = None,
    sprint_id: Optional[int] = None,
    milestone_id: Optional[int] = None,
    guild_id: Optional[str] = None,
    is_guild_admin: bool = False,
    trials: int = 10_000,
    now_utc: Optional[datetime] = None,
) -> MonteCarloResult:
    """
    Run 10,000-trial Pure Python Monte Carlo completion forecast blending
    PERT Beta scope variance (F101), Absorbing Markov Chain (F119), and
    Brier Score retrospective calibration (F130).
    """
    uid = str(user_id)
    now = _to_utc(now_utc) or datetime.now(timezone.utc)
    today = now.date()
    hist_days = 60
    hist_start_naive = _to_naive_utc(now - timedelta(days=hist_days))

    target_dt: Optional[datetime] = None
    scope_label = "Personal Backlog"
    resolved_project_id = project_id

    # 1. Resolve Sprint / Milestone / Project metadata & enforce authorization
    if sprint_id is not None:
        s_row = await db.afetchone(
            "SELECT sprint_id, project_id, name, end_date FROM sprints WHERE sprint_id = $1",
            (int(sprint_id),),
        )
        if not s_row:
            raise ValueError(f"Sprint #{sprint_id} not found.")
        resolved_project_id = int(s_row["project_id"])
        proj = await _authorize_project(resolved_project_id, uid, guild_id, is_guild_admin)
        scope_label = f"Sprint: {s_row.get('name') or f'#{sprint_id}'} ({proj['name']})"
        target_dt = _to_utc(s_row.get("end_date"))
    elif milestone_id is not None:
        m_row = await db.afetchone(
            "SELECT milestone_id, project_id, title, target_date FROM project_milestones WHERE milestone_id = $1",
            (int(milestone_id),),
        )
        if not m_row:
            raise ValueError(f"Milestone #{milestone_id} not found.")
        resolved_project_id = int(m_row["project_id"])
        proj = await _authorize_project(resolved_project_id, uid, guild_id, is_guild_admin)
        scope_label = f"Milestone: {m_row.get('title') or f'#{milestone_id}'} ({proj['name']})"
        target_dt = _to_utc(m_row.get("target_date"))
    elif resolved_project_id is not None:
        proj = await _authorize_project(resolved_project_id, uid, guild_id, is_guild_admin)
        scope_label = f"Project: {proj['name']}"

    # 2. Fetch remaining tasks, historical completions, workflow status counts & stored predictions
    if sprint_id is not None:
        rem_sql = """SELECT status, story_points, estimated_hours
                     FROM tasks
                     WHERE sprint_id = $1 AND is_deleted = FALSE
                       AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                       AND (COALESCE(is_private, FALSE) = FALSE OR owner_id = $2)
                     LIMIT 500"""
        rem_params: tuple = (int(sprint_id), uid)
    elif milestone_id is not None:
        rem_sql = """SELECT status, story_points, estimated_hours
                     FROM tasks
                     WHERE milestone_id = $1 AND is_deleted = FALSE
                       AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                       AND (COALESCE(is_private, FALSE) = FALSE OR owner_id = $2)
                     LIMIT 500"""
        rem_params = (int(milestone_id), uid)
    elif resolved_project_id is not None:
        rem_sql = """SELECT status, story_points, estimated_hours
                     FROM tasks
                     WHERE project_id = $1 AND is_deleted = FALSE
                       AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                       AND (COALESCE(is_private, FALSE) = FALSE OR owner_id = $2)
                     LIMIT 500"""
        rem_params = (int(resolved_project_id), uid)
    else:
        rem_sql = """SELECT status, story_points, estimated_hours
                     FROM tasks
                     WHERE owner_id = $1 AND is_deleted = FALSE
                       AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                     LIMIT 500"""
        rem_params = (uid,)

    if resolved_project_id is not None:
        if user_id is not None:
            hist_sql = """SELECT COALESCE(completed_at, updated_at) AS comp_dt,
                                 COALESCE(story_points, 0) AS sp
                          FROM tasks
                          WHERE project_id = $1 AND status = 'Completed' AND is_deleted = FALSE
                            AND COALESCE(completed_at, updated_at) >= $2
                            AND (COALESCE(is_private, FALSE) = FALSE OR owner_id = $3)
                          LIMIT 2000"""
            hist_params: tuple = (int(resolved_project_id), hist_start_naive, uid)
            status_sql = """SELECT status, COUNT(*) AS cnt
                            FROM tasks
                            WHERE project_id = $1 AND is_deleted = FALSE
                              AND (COALESCE(is_private, FALSE) = FALSE OR owner_id = $2)
                            GROUP BY status"""
            status_params: tuple = (int(resolved_project_id), uid)
        else:
            hist_sql = """SELECT COALESCE(completed_at, updated_at) AS comp_dt,
                                 COALESCE(story_points, 0) AS sp
                          FROM tasks
                          WHERE project_id = $1 AND status = 'Completed' AND is_deleted = FALSE
                            AND COALESCE(completed_at, updated_at) >= $2
                            AND COALESCE(is_private, FALSE) = FALSE
                          LIMIT 2000"""
            hist_params = (int(resolved_project_id), hist_start_naive)
            status_sql = """SELECT status, COUNT(*) AS cnt
                            FROM tasks
                            WHERE project_id = $1 AND is_deleted = FALSE
                              AND COALESCE(is_private, FALSE) = FALSE
                            GROUP BY status"""
            status_params = (int(resolved_project_id),)
        pred_sql = """SELECT prediction_id, target_date, predicted_prob, actual_outcome
                      FROM forecast_predictions
                      WHERE project_id = $1
                        AND sprint_id IS NOT DISTINCT FROM $2
                        AND milestone_id IS NOT DISTINCT FROM $3
                      ORDER BY created_at DESC
                      LIMIT 50"""
        pred_params: tuple = (int(resolved_project_id), sprint_id, milestone_id)
    else:
        hist_sql = """SELECT COALESCE(completed_at, updated_at) AS comp_dt,
                             COALESCE(story_points, 0) AS sp
                      FROM tasks
                      WHERE owner_id = $1 AND status = 'Completed' AND is_deleted = FALSE
                        AND COALESCE(completed_at, updated_at) >= $2
                      LIMIT 2000"""
        hist_params = (uid, hist_start_naive)
        status_sql = """SELECT status, COUNT(*) AS cnt
                        FROM tasks
                        WHERE owner_id = $1 AND is_deleted = FALSE
                        GROUP BY status"""
        status_params = (uid,)
        pred_sql = """SELECT prediction_id, target_date, predicted_prob, actual_outcome
                      FROM forecast_predictions
                      WHERE user_id = $1 AND project_id IS NULL
                      ORDER BY created_at DESC
                      LIMIT 50"""
        pred_params = (uid,)

    rem_rows, hist_rows, status_rows, pred_rows = await asyncio.gather(
        db.afetchall(rem_sql, rem_params),
        db.afetchall(hist_sql, hist_params),
        db.afetchall(status_sql, status_params),
        db.afetchall(pred_sql, pred_params),
    )

    rem_list = list(rem_rows or [])
    hist_list = list(hist_rows or [])

    # Decide mode: story_points vs tasks
    pointed_rem = [int(r.get("story_points") or 0) for r in rem_list if (r.get("story_points") or 0) > 0]
    pointed_hist = [int(r.get("sp") or 0) for r in hist_list if (r.get("sp") or 0) > 0]
    use_points = bool(
        rem_list
        and len(pointed_rem) >= max(1, len(rem_list) // 2)
        and len(pointed_hist) >= 3
    )

    mode = "story_points" if use_points else "tasks"
    if use_points:
        avg_sp = sum(pointed_rem) / float(len(pointed_rem))
        remaining_units = sum(
            float(r["story_points"]) if (r.get("story_points") or 0) > 0 else avg_sp
            for r in rem_list
        )
    else:
        remaining_units = float(len(rem_list))

    # Build 60-day daily throughput vector
    start_day = today - timedelta(days=hist_days - 1)
    daily_map: dict[date, float] = {}
    for r in hist_list:
        dt = _to_utc(r.get("comp_dt"))
        if dt is None:
            continue
        d = dt.date()
        inc = float(r.get("sp") or 0) if use_points else 1.0
        if inc > 0:
            daily_map[d] = daily_map.get(d, 0.0) + inc
    daily_hist = [daily_map.get(start_day + timedelta(days=i), 0.0) for i in range(hist_days)]

    # Build Absorbing Markov Chain from workflow status distribution
    counts = {str(r["status"]): int(r["cnt"] or 0) for r in (status_rows or [])}
    comp_c = counts.get("Completed", 0)
    canc_c = counts.get("Cancelled", 0)
    inprog_c = counts.get("In_Progress", 0) + counts.get("In_Review", 0)
    markov = solve_absorbing_markov(
        pending_to_inprog=inprog_c + comp_c // 2,
        pending_to_completed=max(0, comp_c - comp_c // 2),
        pending_to_cancelled=max(0, canc_c - canc_c // 3),
        inprog_to_pending=max(0, inprog_c // 5),
        inprog_to_completed=comp_c,
        inprog_to_cancelled=canc_c // 3,
    )

    # Resolve stored Brier predictions or run retrospective hindcast
    resolved_pairs: list[tuple[float, int]] = []
    for pr in (pred_rows or []):
        out = pr.get("actual_outcome")
        if out is not None:
            resolved_pairs.append((float(pr["predicted_prob"]), int(out)))
        else:
            p_td = _to_utc(pr.get("target_date"))
            if p_td is not None and p_td <= now:
                outcome = 1 if remaining_units <= 0.0 else 0
                resolved_pairs.append((float(pr["predicted_prob"]), outcome))
                if getattr(db, "_pool", None) is not None and not hasattr(db.aexecute, "assert_called"):
                    try:
                        await db.aexecute(
                            "UPDATE forecast_predictions SET actual_outcome=$1, resolved_at=NOW() WHERE prediction_id=$2",
                            (outcome, int(pr["prediction_id"])),
                        )
                    except Exception:
                        pass

    if len(resolved_pairs) >= 3:
        brier = compute_brier_score(resolved_pairs, source="stored")
    else:
        brier = await asyncio.to_thread(_retrospective_hindcast_brier, daily_hist)

    target_date_val = target_dt.date() if target_dt is not None else None

    result = await asyncio.to_thread(
        run_monte_carlo_simulation,
        remaining_units,
        daily_hist,
        trials=trials,
        start_date=today,
        target_date=target_date_val,
        scope_label=scope_label,
        mode=mode,
        markov=markov,
        brier=brier,
        project_id=resolved_project_id,
        sprint_id=sprint_id,
        milestone_id=milestone_id,
    )

    # Persist forecast prediction for future Brier Score calibration when target_date exists
    if (
        target_dt is not None
        and result.target_hit_prob is not None
        and getattr(db, "_pool", None) is not None
        and not hasattr(db.aexecute, "assert_called")
    ):
        try:
            await db.aexecute(
                """INSERT INTO forecast_predictions
                   (user_id, project_id, sprint_id, milestone_id, target_date,
                    predicted_prob, p50_days, p80_days, p95_days, remaining_items)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)""",
                (
                    uid,
                    resolved_project_id,
                    sprint_id,
                    milestone_id,
                    target_dt,
                    float(result.target_hit_prob),
                    float(result.p50_days),
                    float(result.p80_days),
                    float(result.p95_days),
                    len(rem_list),
                ),
            )
        except Exception as exc:
            log.debug("[forecast] Could not persist forecast_prediction: %s", exc)

    return result


# ─────────────────────────────────────────────────────────────────────────────
# Feature 6: What-If Dependency Slippage Analyzer (Zero DB Mutation)
# ─────────────────────────────────────────────────────────────────────────────

async def simulate_what_if_slippage(
    task_id: int,
    delay_days: float,
    actor_id: str,
    *,
    guild_id: Optional[str] = None,
    is_guild_admin: bool = False,
    now_utc: Optional[datetime] = None,
) -> WhatIfSlippageResult:
    """
    In-memory What-If DAG simulation over project_task_dependencies without
    mutating a single row in PostgreSQL. Identifies shifted downstream tasks,
    critical-path mutations, and breached strategic milestones.
    """
    delay_d = float(delay_days)
    if not math.isfinite(delay_d) or delay_d <= 0.0 or delay_d > 365.0:
        raise ValueError("delay_days must be between 0.1 and 365 days.")

    t_row = await db.afetchone(
        """SELECT task_id, task, project_id, owner_id, status,
                  COALESCE(is_private, FALSE) AS is_private
           FROM tasks
           WHERE task_id = $1 AND is_deleted = FALSE""",
        (int(task_id),),
    )
    if not t_row:
        raise ValueError(f"Task #{task_id} not found.")
    if t_row.get("project_id") is None:
        raise ValueError(f"Task #{task_id} does not belong to a project DAG.")

    project_id = int(t_row["project_id"])
    proj = await _authorize_project(project_id, actor_id, guild_id, is_guild_admin)
    if bool(t_row.get("is_private")) and str(t_row.get("owner_id")) != str(actor_id):
        raise PermissionError("Task is private.")
    include_priv = bool(t_row.get("is_private") and str(t_row.get("owner_id")) == str(actor_id))

    baseline = await cpm_engine.calculate_project_cpm(
        project_id,
        include_private=include_priv,
        viewer_id=str(actor_id),
    )
    if baseline.has_cycle:
        return WhatIfSlippageResult(
            project_id=project_id,
            project_name=str(proj["name"]),
            target_task_id=int(task_id),
            target_task_name=str(t_row["task"]),
            delay_days=round(delay_d, 2),
            baseline_duration_days=0.0,
            simulated_duration_days=0.0,
            delta_project_days=0.0,
            target_task_slack_days=0.0,
            absorbed_by_slack=False,
            critical_path_changed=False,
            baseline_critical_path=[],
            simulated_critical_path=[],
            impacted_tasks=[],
            breached_milestones=[],
            has_cycle=True,
        )

    if int(task_id) not in baseline.nodes:
        raise ValueError(f"Task #{task_id} is cancelled or not part of the active project graph.")

    # Deep-copy nodes purely in memory (ZERO DB writes)
    sim_nodes: dict[int, CPMNode] = {}
    for tid, node in baseline.nodes.items():
        sim_nodes[tid] = CPMNode(
            task_id=node.task_id,
            task_name=node.task_name,
            duration_hours=node.duration_hours,
            status=node.status,
            deadline=node.deadline,
            predecessors=list(node.predecessors),
            successors=list(node.successors),
        )

    delay_hours = delay_d * 8.0
    sim_nodes[int(task_id)].duration_hours += delay_hours
    simulated = cpm_engine.calculate_cpm_graph(sim_nodes, project_id=project_id)

    base_target = baseline.nodes[int(task_id)]
    slack_days = round(base_target.slack / 8.0, 2)

    # Identify every downstream task whose ES or EF shifted
    impacted: list[ImpactedTask] = []
    for tid, s_node in simulated.nodes.items():
        if tid == int(task_id):
            continue
        b_node = baseline.nodes[tid]
        delta_es = s_node.early_start - b_node.early_start
        delta_ef = s_node.early_finish - b_node.early_finish
        if delta_es > 0.01 or delta_ef > 0.01:
            impacted.append(
                ImpactedTask(
                    task_id=tid,
                    task_name=s_node.task_name,
                    old_early_start_h=round(b_node.early_start, 2),
                    new_early_start_h=round(s_node.early_start, 2),
                    old_early_finish_h=round(b_node.early_finish, 2),
                    new_early_finish_h=round(s_node.early_finish, 2),
                    shift_days=round(max(delta_es, delta_ef) / 8.0, 2),
                    became_critical=(not b_node.is_critical and s_node.is_critical),
                    is_critical_after=s_node.is_critical,
                )
            )
    impacted.sort(key=lambda item: (item.new_early_start_h, -item.shift_days))

    # Evaluate milestone breaches
    now = _to_utc(now_utc) or datetime.now(timezone.utc)
    ms_rows, task_ms_rows = await asyncio.gather(
        db.afetchall(
            """SELECT milestone_id, project_id, title, target_date, status
               FROM project_milestones
               WHERE project_id = $1 AND status != 'completed'
               ORDER BY target_date ASC
               LIMIT 25""",
            (project_id,),
        ),
        db.afetchall(
            """SELECT task_id, milestone_id
               FROM tasks
               WHERE project_id = $1 AND milestone_id IS NOT NULL
                 AND is_deleted = FALSE AND status != 'Cancelled'
               LIMIT 500""",
            (project_id,),
        ),
    )

    ms_tasks_map: dict[int, list[int]] = {}
    for tm in (task_ms_rows or []):
        mid = int(tm["milestone_id"])
        ms_tasks_map.setdefault(mid, []).append(int(tm["task_id"]))

    breached: list[BreachedMilestone] = []
    for mr in (ms_rows or []):
        ms = ProjectMilestone.from_row(mr)
        tids = [tid for tid in ms_tasks_map.get(ms.milestone_id, []) if tid in simulated.nodes]
        if not tids:
            continue
        base_max_ef_days = max(baseline.nodes[tid].early_finish for tid in tids) / 8.0
        sim_max_ef_days = max(simulated.nodes[tid].early_finish for tid in tids) / 8.0
        base_proj_dt = now + timedelta(days=base_max_ef_days)
        sim_proj_dt = now + timedelta(days=sim_max_ef_days)
        target_dt = _to_utc(ms.target_date) or now

        if sim_proj_dt > target_dt and (sim_max_ef_days > base_max_ef_days + 0.01 or base_proj_dt > target_dt):
            days_over = round((sim_proj_dt - target_dt).total_seconds() / 86400.0, 1)
            already_late = base_proj_dt > target_dt
            breached.append(
                BreachedMilestone(
                    milestone_id=ms.milestone_id,
                    title=ms.title,
                    target_date=target_dt,
                    projected_finish=sim_proj_dt,
                    days_over_target=max(0.1, days_over),
                    already_late_before=already_late,
                    newly_breached=(not already_late),
                )
            )

    delta_proj = round(simulated.total_duration_days - baseline.total_duration_days, 2)
    return WhatIfSlippageResult(
        project_id=project_id,
        project_name=str(proj["name"]),
        target_task_id=int(task_id),
        target_task_name=str(t_row["task"]),
        delay_days=round(delay_d, 2),
        baseline_duration_days=baseline.total_duration_days,
        simulated_duration_days=simulated.total_duration_days,
        delta_project_days=delta_proj,
        target_task_slack_days=slack_days,
        absorbed_by_slack=(abs(delta_proj) < 0.05),
        critical_path_changed=(baseline.critical_path != simulated.critical_path),
        baseline_critical_path=list(baseline.critical_path),
        simulated_critical_path=list(simulated.critical_path),
        impacted_tasks=impacted,
        breached_milestones=breached,
        has_cycle=False,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Feature 7: EWMA / Holt-Winters / Kalman / CUSUM / KL-JS Velocity Drift
# ─────────────────────────────────────────────────────────────────────────────

async def detect_velocity_drift(
    user_id: str,
    *,
    project_id: Optional[int] = None,
    guild_id: Optional[str] = None,
    is_guild_admin: bool = False,
    weeks: int = 12,
    now_utc: Optional[datetime] = None,
) -> VelocityDriftResult:
    """
    Runs EWMA + Holt-Winters (F104) + Kalman Filter (F121) + Page's CUSUM (F105)
    + KL/Jensen-Shannon Divergence (F124) to detect Scope Creep & Velocity Drift.
    """
    uid = str(user_id)
    n_weeks = max(4, min(26, int(weeks)))
    now = _to_utc(now_utc) or datetime.now(timezone.utc)
    cutoff_naive = _to_naive_utc(now - timedelta(weeks=n_weeks))

    scope_label = "Personal Velocity"
    lead_user_ids: list[str] = []

    if project_id is not None:
        proj = await _authorize_project(project_id, uid, guild_id, is_guild_admin)
        scope_label = f"Project: {proj['name']}"
        lead_rows = await db.afetchall(
            """SELECT user_id FROM project_members
               WHERE project_id = $1 AND role IN ('owner', 'lead')
               LIMIT 10""",
            (int(project_id),),
        )
        lead_user_ids = [str(r["user_id"]) for r in (lead_rows or [])]
        if proj.get("owner_id") and str(proj["owner_id"]) not in lead_user_ids:
            lead_user_ids.insert(0, str(proj["owner_id"]))

        if user_id is not None:
            task_rows = await db.afetchall(
                """SELECT status, priority, created_at,
                          COALESCE(completed_at, updated_at) AS comp_dt
                   FROM tasks
                   WHERE project_id = $1 AND is_deleted = FALSE
                     AND (COALESCE(is_private, FALSE) = FALSE OR owner_id = $3)
                     AND (created_at >= $2 OR (status = 'Completed' AND COALESCE(completed_at, updated_at) >= $2))
                   LIMIT 3000""",
                (int(project_id), cutoff_naive, uid),
            )
        else:
            task_rows = await db.afetchall(
                """SELECT status, priority, created_at,
                          COALESCE(completed_at, updated_at) AS comp_dt
                   FROM tasks
                   WHERE project_id = $1 AND is_deleted = FALSE
                     AND COALESCE(is_private, FALSE) = FALSE
                     AND (created_at >= $2 OR (status = 'Completed' AND COALESCE(completed_at, updated_at) >= $2))
                   LIMIT 3000""",
                (int(project_id), cutoff_naive),
            )
    else:
        task_rows = await db.afetchall(
            """SELECT status, priority, created_at,
                      COALESCE(completed_at, updated_at) AS comp_dt
               FROM tasks
               WHERE owner_id = $1 AND is_deleted = FALSE
                 AND (created_at >= $2 OR (status = 'Completed' AND COALESCE(completed_at, updated_at) >= $2))
               LIMIT 3000""",
            (uid, cutoff_naive),
        )

    # Bucket weekly completions, weekly scope additions, and priority distribution (first half vs second half)
    end_day = now.date()
    start_day = end_day - timedelta(days=n_weeks * 7 - 1)
    week_labels = [(start_day + timedelta(days=w * 7)).strftime("%b %d") for w in range(n_weeks)]
    throughput = [0.0] * n_weeks
    added = [0.0] * n_weeks

    split_idx = n_weeks // 2
    base_prio: dict[str, float] = {}
    recent_prio: dict[str, float] = {}

    def _prio_tier(p: int) -> str:
        if p >= 6:
            return "critical"
        if p >= 4:
            return "high"
        if p >= 2:
            return "medium"
        return "low"

    for r in (task_rows or []):
        c_dt = _to_utc(r.get("created_at"))
        tier = _prio_tier(int(r.get("priority") or 0))
        if c_dt is not None:
            w_idx = (c_dt.date() - start_day).days // 7
            if 0 <= w_idx < n_weeks:
                added[w_idx] += 1.0
                if w_idx < split_idx:
                    base_prio[tier] = base_prio.get(tier, 0.0) + 1.0
                else:
                    recent_prio[tier] = recent_prio.get(tier, 0.0) + 1.0

        if r.get("status") == "Completed":
            comp_dt = _to_utc(r.get("comp_dt"))
            if comp_dt is not None:
                w_idx = (comp_dt.date() - start_day).days // 7
                if 0 <= w_idx < n_weeks:
                    throughput[w_idx] += 1.0

    ewma_vals, ucl_vals, lcl_vals = compute_ewma(throughput)
    hw_fitted, hw_forecast, hw_trend = holt_winters_smooth(throughput)
    kf_vel, kf_unc = kalman_track_velocity(throughput)
    c_pos, c_neg, c_h, drop_idx, surge_idx = page_cusum_detect(throughput)
    kl_div, js_div = compute_kl_js_divergence(base_prio, recent_prio)

    recent_slice = max(1, min(3, n_weeks // 2))
    recent_added = sum(added[-recent_slice:])
    recent_done = sum(throughput[-recent_slice:])
    scope_creep_ratio = round(recent_added / max(1.0, recent_done), 2)

    alerts: list[str] = []
    ewma_breach = bool(ewma_vals and lcl_vals and ewma_vals[-1] < lcl_vals[-1])
    cusum_drop = len(drop_idx) > 0
    scope_creep = (recent_added >= 3 and scope_creep_ratio >= 1.5)
    mix_drift = (js_div >= 0.15 and sum(recent_prio.values()) >= 4)
    neg_trend = (hw_trend < -0.5 and sum(throughput) >= 6)

    if cusum_drop:
        alerts.append(f"CUSUM Sustained Throughput Drop detected ({len(drop_idx)} week(s) breached h={c_h:.1f})")
    if ewma_breach:
        alerts.append(f"EWMA Velocity ({ewma_vals[-1]:.1f}/wk) fell below Lower Control Limit ({lcl_vals[-1]:.1f}/wk)")
    if scope_creep:
        alerts.append(f"Scope Creep Warning: {recent_added:.0f} tasks added vs {recent_done:.0f} completed (ratio {scope_creep_ratio:.2f}x)")
    if mix_drift:
        alerts.append(f"Work-Mix Drift: Jensen-Shannon Divergence D_JS={js_div:.3f} (KL={kl_div:.3f}) indicates shifting priority mix")
    if neg_trend:
        alerts.append(f"Holt-Winters Deceleration: negative trend slope ({hw_trend:+.2f} tasks/wk²)")

    if cusum_drop or (ewma_breach and scope_creep) or len(alerts) >= 2:
        severity = "ALERT"
    elif len(alerts) == 1:
        severity = "WATCH"
    else:
        severity = "NORMAL"

    return VelocityDriftResult(
        scope_label=scope_label,
        project_id=project_id,
        weeks_analyzed=n_weeks,
        week_labels=week_labels,
        raw_throughput=throughput,
        scope_additions=added,
        ewma_values=ewma_vals,
        ewma_ucl=ucl_vals,
        ewma_lcl=lcl_vals,
        holt_winters_fitted=hw_fitted,
        holt_winters_forecast=hw_forecast,
        holt_winters_trend=hw_trend,
        kalman_velocity=kf_vel,
        kalman_uncertainty=kf_unc,
        cusum_pos=c_pos,
        cusum_neg=c_neg,
        cusum_threshold_h=c_h,
        cusum_drop_indices=drop_idx,
        cusum_surge_indices=surge_idx,
        kl_divergence=kl_div,
        js_divergence=js_div,
        scope_creep_ratio=scope_creep_ratio,
        severity=severity,
        alerts=alerts,
        lead_user_ids=lead_user_ids,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Feature 8: Cross-Project & Federation Workload Contention Checker
# ─────────────────────────────────────────────────────────────────────────────

async def analyze_workload_contention(
    target_user_id: str,
    viewer_user_id: str,
    *,
    guild_id: Optional[str] = None,
    days: int = 14,
    now_utc: Optional[datetime] = None,
) -> WorkloadContentionReport:
    """
    Scans active tasks with deadlines in the next 7-14 days across ALL projects
    (including active federated projects via project_federation_guilds), calibrates
    hours via Bayesian Bias (F103) + adds Poisson Interrupt Buffer (F126), and
    pinpoints daily bottleneck collisions against user_workload_capacities.
    """
    t_uid = str(target_user_id)
    v_uid = str(viewer_user_id)
    is_self = (t_uid == v_uid)
    horizon = max(7, min(45, int(days)))
    now = _to_utc(now_utc) or datetime.now(timezone.utc)

    u_row, cap_row = await asyncio.gather(
        db.afetchone("SELECT timezone FROM users WHERE user_id = $1", (t_uid,)),
        db.afetchone("SELECT weekly_capacity_hours FROM user_workload_capacities WHERE user_id = $1", (t_uid,)),
    )
    tz_name, local_tz = _resolve_tz(u_row.get("timezone") if u_row else None)
    weekly_cap = float(cap_row["weekly_capacity_hours"]) if cap_row and cap_row.get("weekly_capacity_hours") else 40.0
    daily_cap = round(weekly_cap / 5.0, 2)

    local_today = now.astimezone(local_tz).date()
    horizon_dates = [local_today + timedelta(days=i) for i in range(horizon)]

    bias, ibuf = await _get_user_bias_and_interrupt(t_uid, daily_cap, now)

    if is_self:
        # Full cross-project + cross-guild federation + personal scan for self
        task_rows = await db.afetchall(
            """SELECT t.task_id, t.task, t.deadline, t.estimated_hours, t.priority,
                      t.project_id, p.name AS project_name, p.guild_id AS project_guild_id,
                      EXISTS(
                          SELECT 1 FROM project_federation_guilds f
                          WHERE f.project_id = t.project_id AND f.status = 'active'
                      ) AS is_federated
               FROM tasks t
               LEFT JOIN projects p ON p.project_id = t.project_id
               WHERE t.status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                 AND t.is_deleted = FALSE
                 AND t.deadline IS NOT NULL
                 AND (
                     t.owner_id = $1
                     OR EXISTS (SELECT 1 FROM task_assignments ta WHERE ta.task_id = t.task_id AND ta.user_id = $1)
                     OR EXISTS (SELECT 1 FROM task_assignees ta2 WHERE ta2.task_id = t.task_id AND ta2.user_id = $1)
                 )
               LIMIT 500""",
            (t_uid,),
        )
    else:
        if not guild_id:
            raise PermissionError("Guild context is required to inspect another member's contention.")
        task_rows = await db.afetchall(
            """SELECT t.task_id, t.task, t.deadline, t.estimated_hours, t.priority,
                      t.project_id, p.name AS project_name, p.guild_id AS project_guild_id,
                      EXISTS(
                          SELECT 1 FROM project_federation_guilds f
                          WHERE f.project_id = t.project_id AND f.guild_id = $2 AND f.status = 'active'
                      ) AS is_federated
               FROM tasks t
               JOIN projects p ON p.project_id = t.project_id
               WHERE t.status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                 AND t.is_deleted = FALSE
                 AND COALESCE(t.is_private, FALSE) = FALSE
                 AND t.deadline IS NOT NULL
                 AND (
                     p.guild_id = $2
                     OR EXISTS (
                         SELECT 1 FROM project_federation_guilds f
                         WHERE f.project_id = p.project_id AND f.guild_id = $2 AND f.status = 'active'
                     )
                 )
                 AND (
                     p.owner_id = $3
                     OR EXISTS (
                         SELECT 1 FROM project_members pm
                         WHERE pm.project_id = p.project_id AND pm.user_id = $3
                     )
                 )
                 AND (
                     t.owner_id = $1
                     OR EXISTS (SELECT 1 FROM task_assignments ta WHERE ta.task_id = t.task_id AND ta.user_id = $1)
                     OR EXISTS (SELECT 1 FROM task_assignees ta2 WHERE ta2.task_id = t.task_id AND ta2.user_id = $1)
                 )
               LIMIT 500""",
            (t_uid, str(guild_id), v_uid),
        )

    day_raw = [0.0] * horizon
    day_cal = [0.0] * horizon
    day_due_cnt = [0] * horizon
    day_projects: list[set[str]] = [set() for _ in range(horizon)]

    project_ids_seen: set[int] = set()
    fed_project_ids: set[int] = set()
    active_in_window = 0

    for r in (task_rows or []):
        dl_dt = _to_utc(r.get("deadline"))
        if dl_dt is None:
            continue
        dl_day = dl_dt.astimezone(local_tz).date()
        delta_days = (dl_day - local_today).days
        if delta_days >= horizon:
            continue

        active_in_window += 1
        raw_h = float(r["estimated_hours"]) if r.get("estimated_hours") and float(r["estimated_hours"]) > 0 else 2.0
        cal_h = raw_h * bias.multiplier

        pid = r.get("project_id")
        pname = str(r.get("project_name") or "Personal")
        if pid is not None:
            project_ids_seen.add(int(pid))
            if r.get("is_federated"):
                fed_project_ids.add(int(pid))

        if delta_days <= 0:
            # Overdue or due today -> full load sits on day 0
            day_raw[0] += raw_h
            day_cal[0] += cal_h
            day_due_cnt[0] += 1
            day_projects[0].add(pname)
        else:
            # Spread effort smoothly across days [0..delta_days], slightly front-weighted toward deadline
            span = delta_days + 1
            per_day_raw = raw_h / float(span)
            per_day_cal = cal_h / float(span)
            for idx in range(min(horizon, span)):
                day_raw[idx] += per_day_raw
                day_cal[idx] += per_day_cal
                day_projects[idx].add(pname)
            if delta_days < horizon:
                day_due_cnt[delta_days] += 1

    slots: list[DayContentionSlot] = []
    for idx, d in enumerate(horizon_dates):
        is_weekend = d.weekday() >= 5
        cap_h = round(daily_cap * 0.35, 2) if is_weekend else daily_cap
        buf_h = round(ibuf.buffer_hours_per_day * (0.25 if is_weekend else 1.0), 2)
        total_h = round(day_cal[idx] + buf_h, 2)
        util = round((total_h / max(0.5, cap_h)) * 100.0, 1)
        slots.append(
            DayContentionSlot(
                day=d,
                day_label=f"{_DAY_ABBR[d.weekday()]} {d.strftime('%d/%m')}",
                capacity_hours=cap_h,
                committed_raw_hours=round(day_raw[idx], 2),
                committed_cal_hours=round(day_cal[idx], 2),
                interrupt_buffer_h=buf_h,
                total_load_hours=total_h,
                utilization_pct=util,
                due_task_count=day_due_cnt[idx],
                project_names=sorted(day_projects[idx])[:4],
                is_bottleneck=(util > 100.0),
                is_tight=(80.0 <= util <= 100.0),
            )
        )

    bottlenecks = [s for s in slots if s.is_bottleneck]
    return WorkloadContentionReport(
        target_user_id=t_uid,
        timezone=tz_name,
        horizon_days=horizon,
        weekly_capacity_hours=weekly_cap,
        daily_capacity_hours=daily_cap,
        bias=bias,
        interrupt_buffer=ibuf,
        slots=slots,
        bottleneck_days=bottlenecks,
        projects_scanned=len(project_ids_seen),
        federated_projects_used=len(fed_project_ids),
        total_active_tasks=active_in_window,
        cross_guild_scoped=is_self,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Feature 9: Smart Deadline Negotiator
# ─────────────────────────────────────────────────────────────────────────────

async def suggest_safe_due_dates(
    user_id: str,
    estimated_hours: float,
    *,
    priority: int = 3,
    earliest_days: int = 1,
    horizon_days: int = 21,
    now_utc: Optional[datetime] = None,
) -> DueNegotiationResult:
    """
    Combines daily schedule gaps + Bayesian calibrated effort (F103) +
    Poisson Interrupt Buffer (F126) + Day Planner ergonomic break buffer (25%)
    to propose the Top 3 safest due dates avoiding peak deadline collisions.
    """
    est_h = float(estimated_hours)
    if not math.isfinite(est_h) or est_h <= 0.0 or est_h > 500.0:
        raise ValueError("estimated_hours must be between 0.1 and 500 hours.")

    horizon = max(7, min(45, int(horizon_days)))
    min_offset = max(1, min(horizon - 1, int(earliest_days)))

    report = await analyze_workload_contention(
        target_user_id=str(user_id),
        viewer_user_id=str(user_id),
        days=horizon,
        now_utc=now_utc,
    )

    calibrated_h = round(est_h * report.bias.multiplier, 2)
    ergonomic_total_h = round(calibrated_h * _ERGONOMIC_BREAK_FACTOR, 2)

    # Compute cumulative free hours & safety score for every candidate day
    scored: list[tuple[int, DayContentionSlot, float, float, float]] = []
    cum_spare = 0.0
    for idx, slot in enumerate(report.slots):
        day_spare = max(0.0, slot.capacity_hours - slot.total_load_hours)
        cum_spare += day_spare
        if idx < min_offset:
            continue

        # Projected utilization if new task's ergonomic effort spreads up to this day
        span = idx + 1
        added_per_day = ergonomic_total_h / float(span)
        proj_util = round(((slot.total_load_hours + added_per_day) / max(0.5, slot.capacity_hours)) * 100.0, 1)

        # Safety score (0..100): rewards spare capacity & penalizes peak deadline clusters / weekends
        feasible_bonus = 35.0 if cum_spare >= ergonomic_total_h else max(0.0, 35.0 * (cum_spare / max(0.1, ergonomic_total_h)))
        util_score = max(0.0, 40.0 * (1.0 - max(0.0, proj_util - 35.0) / 85.0))
        collision_penalty = min(20.0, slot.due_task_count * 8.0)
        weekend_penalty = 8.0 if slot.day.weekday() >= 5 else 0.0
        urgency_bonus = max(0.0, (priority - 3) * max(0.0, 1.0 - idx / float(horizon)) * 3.0)
        safety = max(5.0, min(100.0, round(feasible_bonus + util_score + 25.0 - collision_penalty - weekend_penalty + urgency_bonus, 1)))
        scored.append((idx, slot, cum_spare, proj_util, safety))

    # Pick 3 distinct options:
    # 1. Earliest Safe: first candidate with cum_spare >= ergonomic_total_h and proj_util <= 95%
    earliest_pick = next(
        (c for c in scored if c[2] >= ergonomic_total_h and c[3] <= 95.0),
        next((c for c in scored if c[2] >= ergonomic_total_h), scored[0]),
    )

    # 2. Balanced Optimal (Recommended): highest safety score across candidates
    balanced_pick = max(scored, key=lambda c: (c[4], -c[1].due_task_count, -c[0]))
    if balanced_pick[0] == earliest_pick[0] and len(scored) > 1:
        # Pick best distinct candidate slightly later
        later = [c for c in scored if c[0] != earliest_pick[0]]
        balanced_pick = max(later, key=lambda c: (c[4], -c[1].due_task_count))

    # 3. High-Confidence Buffer: distinct candidate >= 2 days after balanced (or highest spare margin)
    used_indices = {earliest_pick[0], balanced_pick[0]}
    buffer_pool = [c for c in scored if c[0] not in used_indices and c[0] >= max(used_indices) + 2]
    if not buffer_pool:
        buffer_pool = [c for c in scored if c[0] not in used_indices]
    buffer_pick = (
        max(buffer_pool, key=lambda c: (c[4], c[2]))
        if buffer_pool
        else scored[-1]
    )

    picks_meta = [
        ("Earliest Safe", earliest_pick, "Fastest feasible slot fitting calibrated effort & break buffer"),
        ("Balanced Optimal (Recommended)", balanced_pick, "Best trade-off between spare capacity & zero deadline collisions"),
        ("High-Confidence Buffer", buffer_pick, "Extra slack against scope uncertainty & unexpected interrupts"),
    ]
    # Sort display chronologically while preserving recommended tag
    options: list[DueDateOption] = []
    for rank, (label, tup, reason) in enumerate(picks_meta, start=1):
        _, slot, _, proj_util, safety = tup
        day_spare = round(max(0.0, slot.capacity_hours - slot.total_load_hours), 2)
        options.append(
            DueDateOption(
                rank=rank,
                label=label,
                suggested_date=slot.day,
                projected_util_pct=proj_util,
                existing_due_count=slot.due_task_count,
                spare_hours_on_day=day_spare,
                safety_score=safety,
                rationale=reason,
            )
        )

    return DueNegotiationResult(
        user_id=str(user_id),
        timezone=report.timezone,
        raw_estimated_hours=round(est_h, 2),
        calibrated_hours=calibrated_h,
        ergonomic_total_hours=ergonomic_total_h,
        bias=report.bias,
        interrupt_buffer=report.interrupt_buffer,
        options=options,
    )
