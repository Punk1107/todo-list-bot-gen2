"""
goals_habits/okr_service.py — Multi-Tier Goals (OKRs) & Auto-Linked Live Telemetry (Features 29 & 30).

Integrates:
  - Feature 29: Personal / Project / Guild Objectives & 4 KR types (numeric, percentage, binary, time_budget)
  - Feature 30: Auto-Linked Live Telemetry (project_tasks, tag_tasks, focus_hours, peer_kudos)
  - Feature 112: OLS Trajectory Forecasting from goal_kr_history
  - Feature 129: Spearman Rank Correlation Habit Impact Analysis
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import json
import logging
from typing import Any, Optional, Sequence

from core.database import db
from goals_habits.math_stats import (
    classify_correlation_strength,
    compute_ols_trajectory,
    compute_spearman_rho,
)
from goals_habits.models import (
    GoalObjectiveItem,
    HabitImpactCorrelation,
    KeyResultItem,
)

log = logging.getLogger(__name__)

VALID_SCOPES = frozenset({"personal", "project", "guild"})
VALID_CYCLES = frozenset({"monthly", "quarterly", "yearly", "custom"})
VALID_KR_TYPES = frozenset({"numeric", "percentage", "binary", "time_budget"})
VALID_LINK_TYPES = frozenset({"project_tasks", "tag_tasks", "focus_hours", "peer_kudos"})


# ── Pure Calculation Helpers ──────────────────────────────────────────────────

def compute_kr_progress_pct(
    kr_type: str,
    start_value: float,
    target_value: float,
    current_value: float,
) -> float:
    kt = str(kr_type or "numeric").lower()
    cur = float(current_value)
    if kt == "binary":
        return 100.0 if cur >= 1.0 else 0.0
    if kt == "percentage":
        return round(max(0.0, min(100.0, cur)), 1)
    span = float(target_value) - float(start_value)
    if abs(span) <= 1e-9:
        return 100.0 if cur >= float(target_value) else 0.0
    pct = ((cur - float(start_value)) / span) * 100.0
    return round(max(0.0, min(100.0, pct)), 1)


def compute_weighted_objective_progress(krs: Sequence[KeyResultItem]) -> float:
    if not krs:
        return 0.0
    total_w = sum(max(0.01, float(k.weight)) for k in krs)
    if total_w <= 0:
        return 0.0
    weighted = sum(k.progress_pct * max(0.01, float(k.weight)) for k in krs)
    return round(weighted / total_w, 1)


def _default_cycle_dates(cycle_type: str, today: Optional[date] = None) -> tuple[date, date]:
    d = today or datetime.now(timezone.utc).date()
    c = str(cycle_type or "quarterly").lower()
    if c == "monthly":
        start = d.replace(day=1)
        nxt_m = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        end = nxt_m - timedelta(days=1)
        return start, end
    if c == "yearly":
        return date(d.year, 1, 1), date(d.year, 12, 31)
    # quarterly (default)
    q_idx = (d.month - 1) // 3
    q_start_m = q_idx * 3 + 1
    start = date(d.year, q_start_m, 1)
    if q_start_m + 3 <= 12:
        end = date(d.year, q_start_m + 3, 1) - timedelta(days=1)
    else:
        end = date(d.year, 12, 31)
    return start, end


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


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            val = json.loads(raw)
            return val if isinstance(val, dict) else {}
        except ValueError:
            return {}
    return {}


# ── Objective & Key Result CRUD ───────────────────────────────────────────────

async def create_objective(
    owner_id: str,
    title: str,
    *,
    scope_type: str = "personal",
    guild_id: Optional[str] = None,
    project_id: Optional[int] = None,
    cycle_type: str = "quarterly",
    description: str = "",
    days: Optional[int] = None,
) -> GoalObjectiveItem:
    scope = str(scope_type or "personal").lower().strip()
    if scope not in VALID_SCOPES:
        raise ValueError(f"Unsupported scope_type: {scope_type!r}")
    cycle = str(cycle_type or "quarterly").lower().strip()
    if cycle not in VALID_CYCLES:
        raise ValueError(f"Unsupported cycle_type: {cycle_type!r}")
    clean_title = (title or "").strip()[:160]
    if not clean_title:
        raise ValueError("Objective title cannot be empty.")

    today = datetime.now(timezone.utc).date()
    if days is not None:
        start_d = today
        end_d = today + timedelta(days=max(7, min(365, int(days))))
        cycle = "custom"
    else:
        start_d, end_d = _default_cycle_dates(cycle, today)

    row = await db.fetchone(
        """
        INSERT INTO goal_objectives
            (owner_id, scope_type, guild_id, project_id, title, description, cycle_type, start_date, end_date)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
        RETURNING *
        """,
        (
            str(owner_id),
            scope,
            str(guild_id) if guild_id is not None else None,
            int(project_id) if project_id is not None else None,
            clean_title,
            (description or "").strip()[:500],
            cycle,
            start_d,
            end_d,
        ),
    )
    db.query_cache.invalidate_table("goal_objectives")
    return GoalObjectiveItem(
        objective_id=int(row["objective_id"]),
        owner_id=str(row["owner_id"]),
        scope_type=str(row["scope_type"]),
        guild_id=str(row["guild_id"]) if row.get("guild_id") else None,
        project_id=int(row["project_id"]) if row.get("project_id") is not None else None,
        title=str(row["title"]),
        description=str(row.get("description") or ""),
        cycle_type=str(row["cycle_type"]),
        start_date=_parse_date(row.get("start_date"), start_d),
        end_date=_parse_date(row.get("end_date"), end_d),
        status=str(row.get("status") or "active"),
    )


async def add_key_result(
    objective_id: int,
    owner_id: str,
    title: str,
    *,
    kr_type: str = "numeric",
    target_value: float = 100.0,
    start_value: float = 0.0,
    unit: str = "",
    weight: float = 1.0,
) -> KeyResultItem:
    kt = str(kr_type or "numeric").lower().strip()
    if kt not in VALID_KR_TYPES:
        raise ValueError(f"Unsupported kr_type: {kr_type!r}")
    clean_title = (title or "").strip()[:160]
    if not clean_title:
        raise ValueError("Key Result title cannot be empty.")

    obj = await db.fetchone(
        "SELECT objective_id, owner_id FROM goal_objectives WHERE objective_id = $1",
        (int(objective_id),),
    )
    if not obj:
        raise ValueError(f"Objective #{objective_id} not found.")
    if str(obj["owner_id"]) != str(owner_id):
        raise PermissionError("Only the objective owner can add Key Results.")

    s_val = 0.0 if kt in ("binary", "percentage") else float(start_value)
    t_val = 1.0 if kt == "binary" else (100.0 if kt == "percentage" else float(target_value))
    w_val = max(0.1, min(10.0, float(weight)))
    u_txt = (unit or ("%" if kt == "percentage" else ("hrs" if kt == "time_budget" else ""))).strip()[:24]

    row = await db.fetchone(
        """
        INSERT INTO goal_key_results
            (objective_id, title, kr_type, start_value, target_value, current_value, unit, weight)
        VALUES ($1, $2, $3, $4, $5, $4, $6, $7)
        RETURNING *
        """,
        (int(objective_id), clean_title, kt, s_val, t_val, u_txt, w_val),
    )
    kr_id = int(row["kr_id"])
    pct = compute_kr_progress_pct(kt, s_val, t_val, s_val)
    await db.aexecute(
        "INSERT INTO goal_kr_history (kr_id, value, progress_pct) VALUES ($1, $2, $3)",
        (kr_id, s_val, pct),
    )
    db.query_cache.invalidate_tables(["goal_key_results", "goal_kr_history"])
    return KeyResultItem(
        kr_id=kr_id,
        objective_id=int(objective_id),
        title=clean_title,
        kr_type=kt,
        start_value=s_val,
        target_value=t_val,
        current_value=s_val,
        unit=u_txt,
        weight=w_val,
        progress_pct=pct,
    )


async def update_key_result_value(
    kr_id: int,
    owner_id: str,
    new_value: float,
) -> KeyResultItem:
    row = await db.fetchone(
        """
        SELECT kr.*, obj.owner_id
          FROM goal_key_results kr
          JOIN goal_objectives obj ON obj.objective_id = kr.objective_id
         WHERE kr.kr_id = $1
        """,
        (int(kr_id),),
    )
    if not row:
        raise ValueError(f"Key Result #{kr_id} not found.")
    if str(row["owner_id"]) != str(owner_id):
        raise PermissionError("Only the objective owner can update this Key Result.")

    val = float(new_value)
    pct = compute_kr_progress_pct(
        row["kr_type"], float(row["start_value"]), float(row["target_value"]), val
    )
    await db.aexecute(
        "UPDATE goal_key_results SET current_value = $1, updated_at = NOW() WHERE kr_id = $2",
        (val, int(kr_id)),
    )
    await db.aexecute(
        "INSERT INTO goal_kr_history (kr_id, value, progress_pct) VALUES ($1, $2, $3)",
        (int(kr_id), val, pct),
    )
    db.query_cache.invalidate_tables(["goal_key_results", "goal_kr_history"])
    return KeyResultItem(
        kr_id=int(row["kr_id"]),
        objective_id=int(row["objective_id"]),
        title=str(row["title"]),
        kr_type=str(row["kr_type"]),
        start_value=float(row["start_value"]),
        target_value=float(row["target_value"]),
        current_value=val,
        unit=str(row.get("unit") or ""),
        weight=float(row.get("weight") or 1.0),
        progress_pct=pct,
        link_type=row.get("link_type"),
        link_config=_parse_json_dict(row.get("link_config")),
    )


# ── Feature 30: Auto-Linked Key Result Live Telemetry ─────────────────────────

async def link_key_result_telemetry(
    kr_id: int,
    owner_id: str,
    link_type: str,
    *,
    project_id: Optional[int] = None,
    tag: Optional[str] = None,
    guild_id: Optional[str] = None,
) -> KeyResultItem:
    lt = str(link_type or "").lower().strip()
    if lt not in VALID_LINK_TYPES:
        raise ValueError(f"Unsupported telemetry link_type: {link_type!r}")
    if lt == "project_tasks" and project_id is None:
        raise ValueError("link_type='project_tasks' requires a project_id.")
    if lt == "tag_tasks" and not (tag or "").strip():
        raise ValueError("link_type='tag_tasks' requires a tag.")

    row = await db.fetchone(
        """
        SELECT kr.*, obj.owner_id, obj.guild_id AS obj_guild_id, obj.project_id AS obj_project_id,
               obj.start_date, obj.end_date
          FROM goal_key_results kr
          JOIN goal_objectives obj ON obj.objective_id = kr.objective_id
         WHERE kr.kr_id = $1
        """,
        (int(kr_id),),
    )
    if not row:
        raise ValueError(f"Key Result #{kr_id} not found.")
    if str(row["owner_id"]) != str(owner_id):
        raise PermissionError("Only the objective owner can link Key Result telemetry.")

    cfg: dict[str, Any] = {}
    if project_id is not None:
        cfg["project_id"] = int(project_id)
    if tag:
        cfg["tag"] = tag.strip().lstrip("#")
    if guild_id or row.get("obj_guild_id"):
        cfg["guild_id"] = str(guild_id or row.get("obj_guild_id"))

    await db.aexecute(
        """
        UPDATE goal_key_results
           SET link_type = $1, link_config = $2::jsonb, updated_at = NOW()
         WHERE kr_id = $3
        """,
        (lt, json.dumps(cfg), int(kr_id)),
    )
    db.query_cache.invalidate_table("goal_key_results")

    updated_row = dict(row)
    updated_row["link_type"] = lt
    updated_row["link_config"] = cfg
    return await sync_single_key_result(updated_row)


async def evaluate_telemetry_value(
    link_type: str,
    kr_type: str,
    link_config: dict[str, Any],
    *,
    owner_id: str,
    start_date: date,
    end_date: date,
) -> float:
    """Query live PostgreSQL metrics for an auto-linked Key Result."""
    start_ts = datetime(start_date.year, start_date.month, start_date.day, tzinfo=timezone.utc)
    end_ts = datetime(end_date.year, end_date.month, end_date.day, 23, 59, 59, tzinfo=timezone.utc)

    if link_type == "project_tasks":
        pid = int(link_config.get("project_id") or 0)
        r = await db.fetchone(
            """
            SELECT
                COUNT(*) FILTER (WHERE status = 'Completed') AS done_cnt,
                COUNT(*) FILTER (WHERE status <> 'Cancelled') AS total_cnt
              FROM tasks
             WHERE project_id = $1
               AND COALESCE(is_deleted, FALSE) = FALSE
               AND COALESCE(is_private, FALSE) = FALSE
            """,
            (pid,),
        )
        done = int((r or {}).get("done_cnt") or 0)
        tot = int((r or {}).get("total_cnt") or 0)
        if kr_type == "percentage":
            return round((done / tot) * 100.0, 1) if tot > 0 else 0.0
        return float(done)

    if link_type == "tag_tasks":
        tag = str(link_config.get("tag") or "").strip().lstrip("#")
        pid = link_config.get("project_id")
        if pid is not None:
            r = await db.fetchone(
                """
                SELECT
                    COUNT(*) FILTER (WHERE status = 'Completed') AS done_cnt,
                    COUNT(*) FILTER (WHERE status <> 'Cancelled') AS total_cnt
                  FROM tasks
                 WHERE project_id = $1
                   AND COALESCE(is_deleted, FALSE) = FALSE
                   AND COALESCE(is_private, FALSE) = FALSE
                   AND COALESCE(tags, '') ILIKE $2
                """,
                (int(pid), f"%{tag}%"),
            )
        else:
            r = await db.fetchone(
                """
                SELECT
                    COUNT(*) FILTER (WHERE status = 'Completed') AS done_cnt,
                    COUNT(*) FILTER (WHERE status <> 'Cancelled') AS total_cnt
                  FROM tasks
                 WHERE owner_id = $1
                   AND COALESCE(is_deleted, FALSE) = FALSE
                   AND COALESCE(tags, '') ILIKE $2
                """,
                (str(owner_id), f"%{tag}%"),
            )
        done = int((r or {}).get("done_cnt") or 0)
        tot = int((r or {}).get("total_cnt") or 0)
        if kr_type == "percentage":
            return round((done / tot) * 100.0, 1) if tot > 0 else 0.0
        return float(done)

    if link_type == "focus_hours":
        r = await db.fetchone(
            """
            SELECT COALESCE(SUM(total_work_seconds), 0) AS secs
              FROM focus_sessions
             WHERE user_id = $1
               AND updated_at >= $2
               AND updated_at <= $3
            """,
            (str(owner_id), start_ts, end_ts),
        )
        secs = float((r or {}).get("secs") or 0.0)
        return round(secs / 3600.0, 2)

    if link_type == "peer_kudos":
        gid = link_config.get("guild_id")
        if gid:
            r = await db.fetchone(
                """
                SELECT COUNT(*) AS cnt
                  FROM peer_kudos
                 WHERE guild_id = $1
                   AND created_at >= $2
                   AND created_at <= $3
                """,
                (str(gid), start_ts, end_ts),
            )
        else:
            r = await db.fetchone(
                """
                SELECT COUNT(*) AS cnt
                  FROM peer_kudos
                 WHERE to_user_id = $1
                   AND created_at >= $2
                   AND created_at <= $3
                """,
                (str(owner_id), start_ts, end_ts),
            )
        return float(int((r or {}).get("cnt") or 0))

    return 0.0


async def sync_single_key_result(
    kr_row: dict[str, Any],
    *,
    invalidate_cache: bool = True,
) -> KeyResultItem:
    lt = kr_row.get("link_type")
    cfg = _parse_json_dict(kr_row.get("link_config"))
    kt = str(kr_row.get("kr_type") or "numeric")
    today = datetime.now(timezone.utc).date()
    start_d = _parse_date(kr_row.get("start_date"), today - timedelta(days=30))
    end_d = _parse_date(kr_row.get("end_date"), today + timedelta(days=30))
    owner_id = str(kr_row.get("owner_id") or "")

    cur_val = float(kr_row.get("current_value") or 0.0)
    if lt in VALID_LINK_TYPES:
        new_val = await evaluate_telemetry_value(
            str(lt),
            kt,
            cfg,
            owner_id=owner_id,
            start_date=start_d,
            end_date=end_d,
        )
        pct = compute_kr_progress_pct(kt, float(kr_row["start_value"]), float(kr_row["target_value"]), new_val)
        await db.aexecute(
            """
            UPDATE goal_key_results
               SET current_value = $1, last_synced_at = NOW(), updated_at = NOW()
             WHERE kr_id = $2
            """,
            (new_val, int(kr_row["kr_id"])),
        )
        if abs(new_val - cur_val) > 1e-6:
            await db.aexecute(
                "INSERT INTO goal_kr_history (kr_id, value, progress_pct) VALUES ($1, $2, $3)",
                (int(kr_row["kr_id"]), new_val, pct),
            )
        cur_val = new_val
        if invalidate_cache:
            db.query_cache.invalidate_tables(["goal_key_results", "goal_kr_history"])
    else:
        pct = compute_kr_progress_pct(kt, float(kr_row["start_value"]), float(kr_row["target_value"]), cur_val)

    return KeyResultItem(
        kr_id=int(kr_row["kr_id"]),
        objective_id=int(kr_row["objective_id"]),
        title=str(kr_row["title"]),
        kr_type=kt,
        start_value=float(kr_row["start_value"]),
        target_value=float(kr_row["target_value"]),
        current_value=cur_val,
        unit=str(kr_row.get("unit") or ""),
        weight=float(kr_row.get("weight") or 1.0),
        progress_pct=pct,
        link_type=str(lt) if lt else None,
        link_config=cfg,
        last_synced_at=datetime.now(timezone.utc) if lt else kr_row.get("last_synced_at"),
    )


# ── Feature 129: Spearman Habit Impact Correlation ──────────────────────────────

async def compute_user_habit_impacts(
    user_id: str,
    *,
    window_days: int = 30,
) -> tuple[HabitImpactCorrelation, ...]:
    """
    Correlate each active habit's daily binary adherence (0/1) against the user's daily
    task completion volume over the last `window_days` days using Spearman's ρ (Feature 129).
    """
    uid = str(user_id)
    today = datetime.now(timezone.utc).date()
    start_d = today - timedelta(days=max(7, int(window_days)) - 1)
    day_list = [start_d + timedelta(days=i) for i in range((today - start_d).days + 1)]

    habits = await db.fetchall(
        "SELECT habit_id, name, emoji FROM user_habits WHERE user_id = $1 AND is_active = TRUE LIMIT 20",
        (uid,),
    )
    if not habits:
        return ()

    h_logs = await db.fetchall(
        """
        SELECT habit_id, log_date, status
          FROM habit_logs
         WHERE user_id = $1 AND log_date >= $2 AND status = 'done'
        """,
        (uid, start_d),
    )
    done_by_habit: dict[int, set[date]] = defaultdict(set)
    for r in h_logs or []:
        done_by_habit[int(r["habit_id"])].add(_parse_date(r["log_date"], today))

    comp_rows = await db.fetchall(
        """
        SELECT completed_at::date AS comp_day, COUNT(*) AS cnt
          FROM task_completion_events
         WHERE user_id = $1 AND completed_at >= $2
         GROUP BY completed_at::date
        """,
        (uid, datetime(start_d.year, start_d.month, start_d.day, tzinfo=timezone.utc)),
    )
    comp_by_day: dict[date, float] = {
        _parse_date(r["comp_day"], today): float(r["cnt"]) for r in (comp_rows or [])
    }
    y_vec = [comp_by_day.get(d, 0.0) for d in day_list]

    impacts: list[HabitImpactCorrelation] = []
    for h in habits:
        hid = int(h["habit_id"])
        dset = done_by_habit.get(hid, set())
        x_vec = [1.0 if d in dset else 0.0 for d in day_list]
        rho = compute_spearman_rho(x_vec, y_vec)
        impacts.append(
            HabitImpactCorrelation(
                habit_id=hid,
                habit_name=str(h["name"]),
                habit_emoji=str(h.get("emoji") or "✨"),
                spearman_rho=rho,
                sample_days=len(day_list),
                strength=classify_correlation_strength(rho),
            )
        )

    impacts.sort(key=lambda it: abs(it.spearman_rho), reverse=True)
    return tuple(impacts[:3])


# ── Objective Dashboard Loader (with Auto-Sync + OLS + Spearman) ──────────────

async def get_objectives_dashboard(
    user_id: str,
    *,
    objective_id: Optional[int] = None,
    guild_id: Optional[str] = None,
    project_id: Optional[int] = None,
    sync_telemetry: bool = True,
    is_guild_admin: bool = False,
) -> list[GoalObjectiveItem]:
    uid = str(user_id)
    if objective_id is not None:
        raw_rows = await db.fetchall(
            "SELECT * FROM goal_objectives WHERE objective_id = $1",
            (int(objective_id),),
        )
        obj_rows = []
        for row in raw_rows or []:
            scope = str(row.get("scope_type") or "personal")
            row_pid = row.get("project_id")
            if scope == "project" or row_pid is not None:
                if row_pid is None:
                    continue
                from portal import service as portal_service

                try:
                    await portal_service.verify_project_access(
                        int(row_pid),
                        uid,
                        guild_id=guild_id,
                        is_guild_admin=is_guild_admin,
                    )
                except (ValueError, PermissionError):
                    continue
                obj_rows.append(row)
            elif scope == "guild":
                if (
                    guild_id is not None
                    and str(row.get("guild_id") or "") == str(guild_id)
                ) or str(row.get("owner_id") or "") == uid:
                    obj_rows.append(row)
            else:
                if str(row.get("owner_id") or "") == uid:
                    obj_rows.append(row)
    elif project_id is not None:
        from portal import service as portal_service

        try:
            await portal_service.verify_project_access(
                int(project_id),
                uid,
                guild_id=guild_id,
                is_guild_admin=is_guild_admin,
            )
        except (ValueError, PermissionError):
            return []
        obj_rows = await db.fetchall(
            """
            SELECT * FROM goal_objectives
             WHERE project_id = $1 AND status = 'active'
             ORDER BY end_date ASC, objective_id DESC
             LIMIT 10
            """,
            (int(project_id),),
        )
    elif guild_id is not None:
        obj_rows = await db.fetchall(
            """
            SELECT * FROM goal_objectives
             WHERE (owner_id = $1 OR (scope_type = 'guild' AND guild_id = $2))
               AND status = 'active'
             ORDER BY end_date ASC, objective_id DESC
             LIMIT 10
            """,
            (uid, str(guild_id)),
        )
    else:
        obj_rows = await db.fetchall(
            """
            SELECT * FROM goal_objectives
             WHERE owner_id = $1 AND status = 'active'
             ORDER BY end_date ASC, objective_id DESC
             LIMIT 10
            """,
            (uid,),
        )

    if not obj_rows:
        return []

    now_utc = datetime.now(timezone.utc)
    today = now_utc.date()
    habit_impacts = await compute_user_habit_impacts(uid, window_days=30)

    obj_ids = [int(o["objective_id"]) for o in obj_rows]
    all_kr_rows = await db.fetchall(
        """
        SELECT * FROM goal_key_results
         WHERE objective_id = ANY($1::int[])
         ORDER BY objective_id ASC, kr_id ASC
        """,
        (obj_ids,),
    )
    krs_by_obj: dict[int, list[dict[str, Any]]] = {oid: [] for oid in obj_ids}
    for kr in all_kr_rows or []:
        krs_by_obj.setdefault(int(kr["objective_id"]), []).append(dict(kr))

    def _is_recently_synced(last_synced_val: Any) -> bool:
        if last_synced_val is None:
            return False
        if isinstance(last_synced_val, datetime):
            dt = last_synced_val if last_synced_val.tzinfo else last_synced_val.replace(tzinfo=timezone.utc)
        else:
            try:
                parsed = datetime.fromisoformat(str(last_synced_val).replace("Z", "+00:00"))
                dt = parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                return False
        return (now_utc - dt).total_seconds() < 60.0

    # Sync / hydrate KRs per objective, skipping recently synced (<60s) linked KRs
    obj_krs_map: dict[int, list[KeyResultItem]] = {}
    all_kr_ids: list[int] = []
    kr_to_obj: dict[int, int] = {}

    def _hydrate_kr(oid: int, enriched: dict[str, Any]) -> KeyResultItem:
        pct = compute_kr_progress_pct(
            enriched["kr_type"],
            float(enriched["start_value"]),
            float(enriched["target_value"]),
            float(enriched["current_value"]),
        )
        return KeyResultItem(
            kr_id=int(enriched["kr_id"]),
            objective_id=oid,
            title=str(enriched["title"]),
            kr_type=str(enriched["kr_type"]),
            start_value=float(enriched["start_value"]),
            target_value=float(enriched["target_value"]),
            current_value=float(enriched["current_value"]),
            unit=str(enriched.get("unit") or ""),
            weight=float(enriched.get("weight") or 1.0),
            progress_pct=pct,
            link_type=enriched.get("link_type"),
            link_config=_parse_json_dict(enriched.get("link_config")),
            last_synced_at=enriched.get("last_synced_at"),
        )

    enriched_by_obj: dict[int, list[dict[str, Any]]] = {}
    stale_krs: list[tuple[int, dict[str, Any]]] = []
    for o in obj_rows:
        oid = int(o["objective_id"])
        start_d = _parse_date(o.get("start_date"), today)
        end_d = _parse_date(o.get("end_date"), today + timedelta(days=90))
        o_enriched: list[dict[str, Any]] = []
        for kr in krs_by_obj.get(oid, []):
            enriched = dict(kr)
            enriched["owner_id"] = o["owner_id"]
            enriched["start_date"] = start_d
            enriched["end_date"] = end_d
            o_enriched.append(enriched)
            if (
                sync_telemetry
                and enriched.get("link_type")
                and not _is_recently_synced(enriched.get("last_synced_at"))
            ):
                stale_krs.append((int(enriched["kr_id"]), enriched))
        enriched_by_obj[oid] = o_enriched

    synced_items: dict[int, KeyResultItem] = {}
    if stale_krs:
        sync_sem = asyncio.Semaphore(5)

        async def _sync_one(kr_id: int, enriched_row: dict[str, Any]) -> tuple[int, KeyResultItem]:
            async with sync_sem:
                item = await sync_single_key_result(enriched_row, invalidate_cache=False)
                return kr_id, item

        sync_results = await asyncio.gather(
            *(_sync_one(kr_id, row) for kr_id, row in stale_krs),
            return_exceptions=True,
        )
        for res in sync_results:
            if isinstance(res, Exception):
                log.warning("Failed to sync linked KR in dashboard: %s", res)
            else:
                kr_id, item = res
                synced_items[kr_id] = item

    for o in obj_rows:
        oid = int(o["objective_id"])
        krs: list[KeyResultItem] = []
        for enriched in enriched_by_obj.get(oid, []):
            kr_id = int(enriched["kr_id"])
            item = synced_items.get(kr_id) or _hydrate_kr(oid, enriched)
            krs.append(item)
            all_kr_ids.append(item.kr_id)
            kr_to_obj[item.kr_id] = oid
        obj_krs_map[oid] = krs

    if synced_items:
        db.query_cache.invalidate_tables(["goal_key_results", "goal_kr_history"])

    # Batch-fetch KR history across all objectives in 1 query
    hist_by_obj_day: dict[int, dict[date, list[tuple[float, int]]]] = {}
    if all_kr_ids:
        hist_rows = await db.fetchall(
            """
            SELECT kr_id, recorded_at::date AS rec_day,
                   AVG(progress_pct) AS avg_pct,
                   COUNT(*) AS cnt
              FROM goal_kr_history
             WHERE kr_id = ANY($1::int[])
             GROUP BY kr_id, recorded_at::date
             ORDER BY rec_day ASC
            """,
            (all_kr_ids,),
        )
        for hr in hist_rows or []:
            hid_kr = int(hr["kr_id"])
            h_oid = kr_to_obj.get(hid_kr)
            if h_oid is None:
                continue
            rd = _parse_date(hr["rec_day"], today)
            hist_by_obj_day.setdefault(h_oid, {}).setdefault(rd, []).append(
                (float(hr["avg_pct"]), int(hr.get("cnt") or 1))
            )

    results: list[GoalObjectiveItem] = []
    for o in obj_rows:
        oid = int(o["objective_id"])
        start_d = _parse_date(o.get("start_date"), today)
        end_d = _parse_date(o.get("end_date"), today + timedelta(days=90))
        krs = obj_krs_map.get(oid, [])
        overall = compute_weighted_objective_progress(krs)

        # Build OLS trajectory points across KR history snapshots (bucketed by day offset)
        ols_pts: list[tuple[float, float]] = []
        day_buckets = hist_by_obj_day.get(oid)
        if day_buckets:
            for rd in sorted(day_buckets.keys()):
                entries = day_buckets[rd]
                tot_cnt = sum(c for _, c in entries)
                avg_pct = sum(p * c for p, c in entries) / tot_cnt if tot_cnt > 0 else 0.0
                ols_pts.append((float((rd - start_d).days), avg_pct))

        traj = compute_ols_trajectory(
            ols_pts,
            start_date=start_d,
            end_date=end_d,
            today=today,
            current_pct=overall,
        )

        results.append(
            GoalObjectiveItem(
                objective_id=oid,
                owner_id=str(o["owner_id"]),
                scope_type=str(o["scope_type"]),
                guild_id=str(o["guild_id"]) if o.get("guild_id") else None,
                project_id=int(o["project_id"]) if o.get("project_id") is not None else None,
                title=str(o["title"]),
                description=str(o.get("description") or ""),
                cycle_type=str(o["cycle_type"]),
                start_date=start_d,
                end_date=end_d,
                status=str(o.get("status") or "active"),
                key_results=tuple(krs),
                overall_progress_pct=overall,
                trajectory=traj,
                top_habit_impacts=habit_impacts,
            )
        )

    return results
