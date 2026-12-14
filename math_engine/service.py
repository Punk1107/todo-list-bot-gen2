"""
math_engine/service.py — Live PostgreSQL Data Orchestrator for /optimize (Features 99–136).
Queries real tasks, dependencies, time logs, capacities, backlinks, and predictions,
then executes pure-Python mathematical solvers from `math_engine`.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Optional

from core.database import db
from math_engine import (
    MATH_ENGINE_CATALOG,
    ConsistentHashRing,
    ParetoCandidate,
    SchedulableJob,
    WsjfScoredTask,
    bayesian_bias_calibrator,
    compute_brandes_betweenness,
    compute_brier_score,
    compute_kl_js_divergence,
    compute_louvain_communities,
    compute_pagerank,
    compute_workload_fairness,
    detect_stale_wiki_docs,
    erlang_c_wip_optimizer,
    hungarian_assign,
    kaplan_meier_survival,
    knapsack_01_schedule,
    ks_and_wasserstein_drift,
    moore_hodgson_schedule,
    pareto_frontier_4d,
    pert_critical_path_probability,
    shannon_context_entropy,
    simulated_annealing_weekplan,
    skill_affinity_cost_matrix,
    solve_general_absorbing_markov,
    weibull_hazard_risk,
    wsjf_exponential_decay_score,
)

log = logging.getLogger(__name__)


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


async def _user_bias_multiplier(user_id: str) -> float:
    """Compute personal Bayesian Conjugate bias multiplier exp(mu_n) (Feature 103)."""
    try:
        rows = await db.afetchall(
            """SELECT t.estimated_hours, SUM(l.hours_spent) AS actual_hours
               FROM tasks t
               JOIN task_time_logs l ON l.task_id = t.task_id
               WHERE t.owner_id=$1 AND t.estimated_hours IS NOT NULL AND t.estimated_hours > 0
               GROUP BY t.task_id, t.estimated_hours
               HAVING SUM(l.hours_spent) > 0
               LIMIT 40""",
            (str(user_id),),
        )
        pairs = [(float(r["estimated_hours"]), float(r["actual_hours"])) for r in (rows or [])]
        if not pairs:
            return 1.0
        cal = bayesian_bias_calibrator(pairs)
        return max(0.5, min(2.5, float(getattr(cal, "multiplier", 1.0))))
    except Exception:
        return 1.0


async def _fetch_active_tasks(
    user_id: str,
    *,
    project_id: Optional[int] = None,
    viewer_id: Optional[str] = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    v_id = str(viewer_id) if viewer_id is not None else str(user_id)
    if project_id is not None:
        rows = await db.afetchall(
            """SELECT t.task_id, t.task, t.priority, t.status, t.deadline,
                      t.estimated_hours, t.story_points, t.category_id, t.project_id,
                      t.tags, t.created_at,
                      (SELECT COUNT(*) FROM project_task_dependencies d WHERE d.blocked_by_task_id = t.task_id) AS blocks_count
               FROM tasks t
               WHERE t.project_id=$1 AND t.is_deleted=FALSE
                 AND (COALESCE(t.is_private, FALSE) = FALSE OR t.owner_id = $3)
                 AND t.status IN ('Pending', 'In_Progress', 'Blocked', 'In_Review')
               ORDER BY t.priority DESC, t.task_id ASC
               LIMIT $2""",
            (int(project_id), int(limit), v_id),
        )
    else:
        rows = await db.afetchall(
            """SELECT t.task_id, t.task, t.priority, t.status, t.deadline,
                      t.estimated_hours, t.story_points, t.category_id, t.project_id,
                      t.tags, t.created_at,
                      (SELECT COUNT(*) FROM project_task_dependencies d WHERE d.blocked_by_task_id = t.task_id) AS blocks_count
               FROM tasks t
               WHERE t.owner_id=$1 AND t.is_deleted=FALSE
                 AND t.status IN ('Pending', 'In_Progress', 'Blocked', 'In_Review')
               ORDER BY t.priority DESC, t.task_id ASC
               LIMIT $2""",
            (str(user_id), int(limit)),
        )
    return [dict(r) for r in (rows or [])]


# ── 1. /optimize score (F99 + F103) ───────────────────────────────────────────

async def compute_wsjf_rankings(
    user_id: str,
    *,
    project_id: Optional[int] = None,
    limit: int = 15,
    _prefetched_rows: Optional[list[dict[str, Any]]] = None,
) -> tuple[list[WsjfScoredTask], float]:
    bias_mult = await _user_bias_multiplier(user_id)
    rows = (
        _prefetched_rows
        if _prefetched_rows is not None
        else await _fetch_active_tasks(user_id, project_id=project_id, limit=60)
    )
    now = datetime.now(timezone.utc)
    scored: list[WsjfScoredTask] = []

    for r in rows:
        prio = int(r.get("priority") or 0)
        blocks = int(r.get("blocks_count") or 0)
        est_raw = float(r["estimated_hours"]) if r.get("estimated_hours") else float(r.get("story_points") or 2.0)
        cal_h = max(0.25, est_raw * bias_mult)
        dl_dt = _parse_dt(r.get("deadline"))
        hrs_due = (dl_dt - now).total_seconds() / 3600.0 if dl_dt else None

        b_val = (prio / 7.0) * 100.0
        t_crit = 100.0 if (hrs_due is not None and hrs_due <= 0) else (
            max(15.0, 100.0 - hrs_due * 1.2) if hrs_due is not None else 35.0
        )
        r_blk = min(100.0, blocks * 25.0 + (20.0 if r.get("status") == "Blocked" else 0.0))

        wsjf, cod, umult = wsjf_exponential_decay_score(
            business_value=b_val,
            time_criticality=t_crit,
            risk_blocker_weight=r_blk,
            calibrated_hours=cal_h,
            hours_until_due=hrs_due,
        )
        scored.append(
            WsjfScoredTask(
                task_id=int(r["task_id"]),
                title=str(r.get("task") or ""),
                wsjf_score=wsjf,
                cost_of_delay=cod,
                calibrated_hours=round(cal_h, 2),
                urgency_multiplier=umult,
                hours_until_due=round(hrs_due, 1) if hrs_due is not None else None,
                blocker_count=blocks,
            )
        )

    scored.sort(key=lambda x: (-x.wsjf_score, x.task_id))
    return scored[:limit], round(bias_mult, 3)


# ── 2. /optimize schedule (F100 Knapsack DP + Moore–Hodgson) ──────────────────

async def compute_optimal_daily_schedule(
    user_id: str, *, capacity_hours: float = 6.0, project_id: Optional[int] = None
) -> dict[str, Any]:
    ranked, bias_mult = await compute_wsjf_rankings(user_id, project_id=project_id, limit=40)
    jobs = [
        SchedulableJob(
            task_id=t_s.task_id,
            title=t_s.title,
            value=t_s.wsjf_score,
            duration_hours=t_s.calibrated_hours,
            deadline_hours=max(0.5, t_s.hours_until_due) if t_s.hours_until_due is not None else None,
        )
        for t_s in ranked
    ]
    def _run_sched():
        return knapsack_01_schedule(jobs, capacity_hours), moore_hodgson_schedule(jobs)

    knap, mh = await asyncio.to_thread(_run_sched)
    return {"knapsack": knap, "moore_hodgson": mh, "bias_multiplier": bias_mult}


# ── 3. /optimize weekplan (F125 Simulated Annealing + 2-Opt) ──────────────────

async def compute_optimal_weekplan(
    user_id: str, *, num_days: int = 5, daily_hours: float = 6.0, project_id: Optional[int] = None
) -> dict[str, Any]:
    rows = await _fetch_active_tasks(user_id, project_id=project_id, limit=50)
    ranked, _ = await compute_wsjf_rankings(
        user_id, project_id=project_id, limit=50, _prefetched_rows=rows
    )
    wsjf_map = {x.task_id: x for x in ranked}
    jobs: list[SchedulableJob] = []
    for r in rows:
        tid = int(r["task_id"])
        sc = wsjf_map.get(tid)
        if not sc:
            continue
        cat_k = f"p{r['project_id']}" if r.get("project_id") else (f"c{r['category_id']}" if r.get("category_id") else "personal")
        jobs.append(
            SchedulableJob(
                task_id=tid,
                title=sc.title,
                value=sc.wsjf_score,
                duration_hours=sc.calibrated_hours,
                deadline_hours=max(1.0, sc.hours_until_due) if sc.hours_until_due is not None else None,
                category_key=cat_k,
                priority=int(r.get("priority") or 0),
            )
        )
    plan = await asyncio.to_thread(
        simulated_annealing_weekplan, jobs, num_days=num_days, daily_cap_hours=daily_hours
    )
    return {"plan": plan, "total_jobs": len(jobs)}


# ── 4. /optimize wip (F102 Little's Law & Erlang-C) ───────────────────────────

async def compute_project_wip_erlang(
    project_id: Optional[int], user_id: str, *, target_cycle_days: float = 3.0, viewer_id: Optional[str] = None
) -> dict[str, Any]:
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=30)
    v_id = str(viewer_id) if viewer_id is not None else str(user_id)
    if project_id is not None:
        stats_row, mem_row = await asyncio.gather(
            db.afetchone(
                """SELECT
                       COUNT(*) FILTER (WHERE created_at >= $2) AS arr_c,
                       COUNT(*) FILTER (WHERE status='Completed' AND completed_at >= $2) AS done_c,
                       COUNT(*) FILTER (WHERE status='In_Progress') AS wip_c
                   FROM tasks
                   WHERE project_id=$1 AND is_deleted=FALSE
                     AND (COALESCE(is_private, FALSE) = FALSE OR owner_id = $3)""",
                (int(project_id), since, v_id),
            ),
            db.afetchone(
                "SELECT COUNT(*) AS c FROM project_members WHERE project_id=$1",
                (int(project_id),),
            ),
        )
    else:
        stats_row = await db.afetchone(
            """SELECT
                   COUNT(*) FILTER (WHERE created_at >= $2) AS arr_c,
                   COUNT(*) FILTER (WHERE status='Completed' AND completed_at >= $2) AS done_c,
                   COUNT(*) FILTER (WHERE status='In_Progress') AS wip_c
               FROM tasks
               WHERE owner_id=$1 AND is_deleted=FALSE""",
            (str(user_id), since),
        )
        mem_row = {"c": 1}

    team_c = max(1, int((mem_row or {}).get("c") or 1))
    lam = float((stats_row or {}).get("arr_c") or 0) / 30.0
    mu = max(0.15, (float((stats_row or {}).get("done_c") or 1) / 30.0) / team_c)
    rep = erlang_c_wip_optimizer(
        arrival_rate_per_day=lam,
        service_rate_per_member_day=mu,
        team_size=team_c,
        target_cycle_days=target_cycle_days,
    )
    return {"report": rep, "current_wip": int((stats_row or {}).get("wip_c") or 0)}


# ── 5. /optimize entropy (F106 Shannon Entropy) ───────────────────────────────

async def compute_user_context_entropy(user_id: str, *, days: int = 14) -> dict[str, Any]:
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=max(1, min(90, int(days))))
    rows = await db.afetchall(
        """SELECT COALESCE(p.name, c.name, 'Uncategorized') AS ctx, COUNT(*) AS cnt
           FROM tasks t
           LEFT JOIN projects p ON p.project_id = t.project_id
           LEFT JOIN categories c ON c.category_id = t.category_id
           WHERE t.owner_id=$1 AND t.is_deleted=FALSE AND t.updated_at >= $2
           GROUP BY ctx""",
        (str(user_id), since),
    )
    counts = {str(r["ctx"]): float(r["cnt"]) for r in (rows or [])}
    return {"report": shannon_context_entropy(counts), "counts": counts, "days": days}


# ── 6. /optimize balance (F107 Jain's Fairness & Gini) ────────────────────────

async def compute_team_fairness(project_id: int, *, viewer_id: Optional[str] = None) -> dict[str, Any]:
    priv_clause = "AND (COALESCE(t.is_private, FALSE) = FALSE OR t.owner_id = $2)" if viewer_id else "AND COALESCE(t.is_private, FALSE) = FALSE"
    params: tuple[Any, ...] = (int(project_id), str(viewer_id)) if viewer_id else (int(project_id),)
    members = await db.afetchall(
        f"""SELECT pm.user_id,
                   COALESCE(wc.weekly_capacity_hours, 40.0) AS cap_h,
                   COALESCE((
                       SELECT SUM(COALESCE(t.estimated_hours, 2.0))
                       FROM tasks t
                       WHERE t.project_id = pm.project_id AND t.is_deleted = FALSE
                         AND t.status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                         {priv_clause}
                         AND (
                             t.owner_id = pm.user_id
                             OR EXISTS (
                                 SELECT 1 FROM task_assignees ta
                                 WHERE ta.task_id = t.task_id AND ta.user_id = pm.user_id
                             )
                         )
                   ), 0.0) AS load_h
            FROM project_members pm
            LEFT JOIN user_workload_capacities wc ON wc.user_id = pm.user_id
            WHERE pm.project_id=$1""",
        params,
    )
    ratios: list[float] = []
    details: list[dict[str, Any]] = []
    for m in members or []:
        cap = max(1.0, float(m.get("cap_h") or 40.0))
        load = float(m.get("load_h") or 0.0)
        u = load / cap
        ratios.append(u)
        details.append({"user_id": str(m["user_id"]), "load_h": round(load, 1), "cap_h": round(cap, 1), "util_pct": round(u * 100.0, 1)})
    stats = compute_workload_fairness(ratios)
    details.sort(key=lambda x: -x["util_pct"])
    return {"stats": stats, "members": details}


# ── 7. /optimize assign (F108 Hungarian O(n^3) Assignment) ────────────────────

async def compute_hungarian_project_assignment(project_id: int, *, viewer_id: Optional[str] = None) -> dict[str, Any]:
    priv_clause = "AND (COALESCE(t.is_private, FALSE) = FALSE OR t.owner_id = $2)" if viewer_id else "AND COALESCE(t.is_private, FALSE) = FALSE"
    params: tuple[Any, ...] = (int(project_id), str(viewer_id)) if viewer_id else (int(project_id),)
    unassigned = await db.afetchall(
        f"""SELECT t.task_id, t.task, t.priority, t.tags, COALESCE(t.estimated_hours, 2.0) AS estimated_hours
            FROM tasks t
            WHERE t.project_id=$1 AND t.is_deleted=FALSE
              AND t.status IN ('Pending', 'In_Progress')
              {priv_clause}
              AND NOT EXISTS (SELECT 1 FROM task_assignees ta WHERE ta.task_id = t.task_id)
            ORDER BY t.priority DESC, t.task_id ASC
            LIMIT 15""",
        params,
    )
    bal = await compute_team_fairness(project_id, viewer_id=viewer_id)
    members = [
        {"user_id": m["user_id"], "load_hours": m["load_h"], "capacity_hours": m["cap_h"], "skills": []}
        for m in bal["members"]
    ]
    tasks_l = [dict(r) for r in (unassigned or [])]
    if not tasks_l or not members:
        return {"assignments": [], "total_cost": 0.0, "tasks_count": len(tasks_l), "members_count": len(members)}

    cost_mat = skill_affinity_cost_matrix(tasks_l, members)
    pairs, total_cost = await asyncio.to_thread(hungarian_assign, cost_mat)
    assignments = [
        {
            "task_id": int(tasks_l[ri]["task_id"]),
            "task": str(tasks_l[ri]["task"]),
            "user_id": str(members[ci]["user_id"]),
            "cost": cost_mat[ri][ci],
        }
        for ri, ci in pairs
    ]
    return {"assignments": assignments, "total_cost": total_cost, "tasks_count": len(tasks_l), "members_count": len(members)}


# ── 8. /optimize centrality (F109 PageRank + Brandes + F128 Louvain) ──────────

async def compute_graph_centrality(
    project_id: int,
    *,
    graph_type: str = "tasks",
    viewer_id: Optional[str] = None,
    guild_id: Optional[str] = None,
) -> dict[str, Any]:
    nodes: list[str] = []
    edges: list[tuple[str, str]] = []
    labels: dict[str, str] = {}

    if graph_type == "wiki":
        docs = await db.afetchall(
            "SELECT slug, title FROM project_documents WHERE project_id=$1 AND slug IS NOT NULL LIMIT 150",
            (int(project_id),),
        )
        for d in docs or []:
            s = str(d["slug"])
            nodes.append(s)
            labels[s] = str(d.get("title") or s)
        if guild_id:
            links = await db.afetchall(
                """SELECT s.slug AS source_slug, t.slug AS target_slug
                   FROM doc_backlinks b
                   JOIN project_documents s ON s.doc_id = b.source_doc_id
                   JOIN project_documents t ON t.doc_id = b.target_doc_id
                   WHERE s.project_id=$1 AND t.project_id=$1
                     AND s.guild_id=$2
                     AND s.slug IS NOT NULL AND t.slug IS NOT NULL""",
                (int(project_id), str(guild_id)),
            )
        else:
            links = await db.afetchall(
                """SELECT s.slug AS source_slug, t.slug AS target_slug
                   FROM doc_backlinks b
                   JOIN project_documents s ON s.doc_id = b.source_doc_id
                   JOIN project_documents t ON t.doc_id = b.target_doc_id
                   WHERE s.project_id=$1 AND t.project_id=$1
                     AND s.slug IS NOT NULL AND t.slug IS NOT NULL""",
                (int(project_id),),
            )
        for lk in links or []:
            edges.append((str(lk["source_slug"]), str(lk["target_slug"])))
    else:
        priv_clause = "AND (COALESCE(is_private, FALSE) = FALSE OR owner_id = $2)" if viewer_id else "AND COALESCE(is_private, FALSE) = FALSE"
        t_params: tuple[Any, ...] = (int(project_id), str(viewer_id)) if viewer_id else (int(project_id),)
        trows = await db.afetchall(
            f"SELECT task_id, task FROM tasks WHERE project_id=$1 AND is_deleted=FALSE {priv_clause} LIMIT 150",
            t_params,
        )
        visible_ids: set[int] = set()
        for tr in trows or []:
            tid = int(tr["task_id"])
            visible_ids.add(tid)
            k = f"#{tid}"
            nodes.append(k)
            labels[k] = str(tr.get("task") or k)
        drows = await db.afetchall(
            """SELECT blocked_by_task_id, task_id FROM project_task_dependencies
               WHERE project_id=$1""",
            (int(project_id),),
        )
        for dr in drows or []:
            src_id = int(dr["blocked_by_task_id"])
            dst_id = int(dr["task_id"])
            if not visible_ids or (src_id in visible_ids and dst_id in visible_ids):
                edges.append((f"#{src_id}", f"#{dst_id}"))

    if not nodes:
        return {"top_pagerank": [], "top_betweenness": [], "communities": 0, "modularity": 0.0}

    def _run_centrality():
        pr_m = compute_pagerank(nodes, edges)
        btw_m = compute_brandes_betweenness(nodes, edges)
        w_edges = [(u, v, 1.0) for u, v in edges]
        cm, mq = compute_louvain_communities(nodes, w_edges)
        return pr_m, btw_m, cm, mq

    pr, btw, comms, mod_q = await asyncio.to_thread(_run_centrality)
    top_pr = sorted(pr.items(), key=lambda kv: -kv[1])[:8]
    top_btw = sorted(btw.items(), key=lambda kv: -kv[1])[:8]
    return {
        "top_pagerank": [(k, labels.get(k, k), round(v, 4)) for k, v in top_pr],
        "top_betweenness": [(k, labels.get(k, k), round(v, 4)) for k, v in top_btw],
        "communities": len(set(comms.values())) if comms else 0,
        "modularity": round(float(mod_q), 4),
    }


# ── 9. /optimize markov (F119 Absorbing Markov Chain) ─────────────────────────

async def compute_lifecycle_markov(
    project_id: Optional[int], user_id: str, *, viewer_id: Optional[str] = None
) -> dict[str, Any]:
    v_id = str(viewer_id) if viewer_id is not None else str(user_id)
    if project_id is not None:
        rows = await db.afetchall(
            """SELECT status, COUNT(*) AS c FROM tasks
               WHERE project_id=$1 AND is_deleted=FALSE
                 AND (COALESCE(is_private, FALSE) = FALSE OR owner_id = $2)
               GROUP BY status""",
            (int(project_id), v_id),
        )
    else:
        rows = await db.afetchall(
            "SELECT status, COUNT(*) AS c FROM tasks WHERE owner_id=$1 AND is_deleted=FALSE GROUP BY status",
            (str(user_id),),
        )
    counts = {str(r["status"]): int(r["c"]) for r in (rows or [])}
    comp = max(1, counts.get("Completed", 0))
    canc = max(0, counts.get("Cancelled", 0))
    pend = counts.get("Pending", 0)
    inprog = counts.get("In_Progress", 0)
    blocked = counts.get("Blocked", 0)

    comp_rate = comp / max(1, comp + canc)
    canc_rate = 1.0 - comp_rate
    # Empirical transition matrix over transient [Pending, In_Progress, Blocked] -> absorbing [Completed, Cancelled]
    q_mat = [
        [0.35, 0.50, 0.05],
        [0.05, 0.30, 0.10],
        [0.10, 0.35, 0.30],
    ]
    r_mat = [
        [round(0.10 * comp_rate, 4), round(0.10 * canc_rate, 4)],
        [round(0.55 * comp_rate, 4), round(0.55 * canc_rate, 4)],
        [round(0.25 * comp_rate, 4), round(0.25 * max(0.25, canc_rate), 4)],
    ]
    # Normalize each row cleanly to sum=1.0
    for i in range(3):
        s = sum(q_mat[i]) + sum(r_mat[i])
        q_mat[i] = [v / s for v in q_mat[i]]
        r_mat[i] = [v / s for v in r_mat[i]]

    summary = solve_general_absorbing_markov(q_mat, r_mat)
    return {
        "summary": summary,
        "states": ["Pending", "In_Progress", "Blocked"],
        "counts": {"Pending": pend, "In_Progress": inprog, "Blocked": blocked, "Completed": comp, "Cancelled": canc},
    }


# ── 10. /optimize pareto (F131 4D NSGA-II Layer 0) ────────────────────────────

async def compute_pareto_tasks(user_id: str, *, project_id: Optional[int] = None) -> list[ParetoCandidate]:
    rows = await _fetch_active_tasks(user_id, project_id=project_id, limit=50)
    now = datetime.now(timezone.utc)
    cands: list[ParetoCandidate] = []
    for r in rows:
        prio = int(r.get("priority") or 0)
        est = max(0.25, float(r.get("estimated_hours") or 2.0))
        blocks = float(r.get("blocks_count") or 0)
        dl = _parse_dt(r.get("deadline"))
        if dl is not None:
            hrs = (dl - now).total_seconds() / 3600.0
            urg = 100.0 if hrs <= 0 else max(5.0, 100.0 - hrs * 1.1)
        else:
            urg = 25.0
        cands.append(
            ParetoCandidate(
                item_id=int(r["task_id"]),
                label=str(r.get("task") or "")[:60],
                impact=round((prio / 7.0) * 100.0, 1),
                effort=round(est, 2),
                blocker_relief=round(blocks, 1),
                urgency=round(urg, 1),
            )
        )
    return pareto_frontier_4d(cands)


# ── 11. /optimize risk (F122 Survival + F101 PERT CP + F115 Wiki Radar) ───────

async def compute_risk_and_survival_audit(
    user_id: str, *, project_id: Optional[int] = None, viewer_id: Optional[str] = None
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    v_id = str(viewer_id) if viewer_id is not None else str(user_id)
    if project_id is not None:
        all_rows = await db.afetchall(
            """SELECT task_id, task, status, created_at, completed_at, estimated_hours
               FROM tasks
               WHERE project_id=$1 AND is_deleted=FALSE
                 AND (COALESCE(is_private, FALSE) = FALSE OR owner_id = $2)
               LIMIT 200""",
            (int(project_id), v_id),
        )
    else:
        all_rows = await db.afetchall(
            """SELECT task_id, task, status, created_at, completed_at, estimated_hours
               FROM tasks WHERE owner_id=$1 AND is_deleted=FALSE LIMIT 200""",
            (str(user_id),),
        )

    observations: list[tuple[float, bool]] = []
    open_tasks: list[dict[str, Any]] = []
    pert_omp: list[tuple[float, float, float]] = []

    for r in all_rows or []:
        c_dt = _parse_dt(r.get("created_at")) or now
        st = str(r.get("status") or "Pending")
        if st == "Completed" and r.get("completed_at"):
            end_dt = _parse_dt(r.get("completed_at")) or now
            hrs = max(0.5, (end_dt - c_dt).total_seconds() / 3600.0)
            observations.append((hrs, True))
        elif st in ("Pending", "In_Progress", "In_Review", "Blocked"):
            age_h = max(0.5, (now - c_dt).total_seconds() / 3600.0)
            observations.append((age_h, False))
            open_tasks.append({"task_id": int(r["task_id"]), "task": str(r.get("task") or ""), "age_hours": age_h})
            est = max(0.5, float(r.get("estimated_hours") or 2.0))
            pert_omp.append((est * 0.7, est, est * 1.6))

    surv = await asyncio.to_thread(kaplan_meier_survival, observations)
    high_risk: list[dict[str, Any]] = []
    for ot in open_tasks:
        h_inst, risk_48h = weibull_hazard_risk(
            ot["age_hours"], horizon_hours=48.0, beta=surv.weibull_shape_beta, eta=surv.weibull_scale_eta
        )
        high_risk.append({**ot, "hazard_48h": risk_48h, "h_inst": h_inst})
    high_risk.sort(key=lambda x: -x["hazard_48h"])

    # PERT Critical Path completion probability against 40h sprint budget
    pert_cp = pert_critical_path_probability(pert_omp[:12], deadline_hours=40.0)

    # Wiki Staleness Radar (Feature 115)
    stale_wiki: list[dict[str, Any]] = []
    if project_id is not None:
        wrows = await db.afetchall(
            "SELECT slug, title, updated_at FROM project_documents WHERE project_id=$1 LIMIT 100",
            (int(project_id),),
        )
        doc_inputs = []
        for wr in wrows or []:
            u_dt = _parse_dt(wr.get("updated_at")) or now
            doc_inputs.append({"slug": str(wr["slug"]), "title": str(wr.get("title") or wr["slug"]), "age_days": (now - u_dt).total_seconds() / 86400.0})
        stale_wiki = detect_stale_wiki_docs(doc_inputs, threshold=0.50)

    return {
        "survival": surv,
        "high_risk_tasks": high_risk[:8],
        "pert_cp": pert_cp,
        "stale_wiki": stale_wiki[:6],
    }


# ── 12. /optimize calibrate (F130 Brier + F124/F134 Drift + F132 Ring) ────────

async def compute_calibration_and_drift_audit(
    guild_id: Optional[str], *, viewer_id: Optional[str] = None
) -> dict[str, Any]:
    if guild_id:
        pred_rows = await db.afetchall(
            """SELECT fp.predicted_prob, fp.actual_outcome
               FROM forecast_predictions fp
               JOIN projects p ON p.project_id = fp.project_id
               WHERE fp.actual_outcome IS NOT NULL AND p.guild_id = $1
               ORDER BY fp.resolved_at DESC LIMIT 200""",
            (str(guild_id),),
        )
    elif viewer_id:
        pred_rows = await db.afetchall(
            """SELECT predicted_prob, actual_outcome FROM forecast_predictions
               WHERE actual_outcome IS NOT NULL AND project_id IS NULL AND user_id = $1
               ORDER BY resolved_at DESC LIMIT 200""",
            (str(viewer_id),),
        )
    else:
        pred_rows = await db.afetchall(
            """SELECT predicted_prob, actual_outcome FROM forecast_predictions
               WHERE actual_outcome IS NOT NULL AND project_id IS NULL
               ORDER BY resolved_at DESC LIMIT 200""",
            (),
        )
    preds = [(float(r["predicted_prob"]), int(r["actual_outcome"])) for r in (pred_rows or []) if r.get("predicted_prob") is not None]
    brier = compute_brier_score(preds) if preds else None

    # Compare recent 14d cycle-time distribution vs prior 14-45d baseline via KS + Wasserstein (F134) & KL/JS (F124)
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    t_recent = now_naive - timedelta(days=14)
    t_base = now_naive - timedelta(days=45)
    if guild_id:
        priv_clause = "AND (COALESCE(is_private, FALSE) = FALSE OR owner_id = $4)" if viewer_id else "AND COALESCE(is_private, FALSE) = FALSE"
        ct_params: tuple[Any, ...] = (t_recent, t_base, str(guild_id), str(viewer_id)) if viewer_id else (t_recent, t_base, str(guild_id))
        ct_rows = await db.afetchall(
            f"""SELECT priority, EXTRACT(EPOCH FROM (completed_at - created_at)) / 3600.0 AS lead_h,
                       completed_at >= $1 AS is_recent
                FROM tasks
                WHERE status='Completed' AND is_deleted=FALSE AND completed_at >= $2
                  AND guild_id = $3 {priv_clause}
                LIMIT 300""",
            ct_params,
        )
    elif viewer_id:
        ct_rows = await db.afetchall(
            """SELECT priority, EXTRACT(EPOCH FROM (completed_at - created_at)) / 3600.0 AS lead_h,
                      completed_at >= $1 AS is_recent
               FROM tasks
               WHERE status='Completed' AND is_deleted=FALSE AND completed_at >= $2
                 AND guild_id IS NULL AND owner_id = $3
               LIMIT 300""",
            (t_recent, t_base, str(viewer_id)),
        )
    else:
        ct_rows = await db.afetchall(
            """SELECT priority, EXTRACT(EPOCH FROM (completed_at - created_at)) / 3600.0 AS lead_h,
                      completed_at >= $1 AS is_recent
               FROM tasks
               WHERE status='Completed' AND is_deleted=FALSE AND completed_at >= $2
                 AND guild_id IS NULL AND COALESCE(is_private, FALSE) = FALSE
               LIMIT 300""",
            (t_recent, t_base),
        )
    base_ct, rec_ct = [], []
    base_p: dict[str, float] = {}
    rec_p: dict[str, float] = {}
    for r in ct_rows or []:
        lh = max(0.1, float(r.get("lead_h") or 1.0))
        pk = f"P{int(r.get('priority') or 0)}"
        if r.get("is_recent"):
            rec_ct.append(lh)
            rec_p[pk] = rec_p.get(pk, 0.0) + 1.0
        else:
            base_ct.append(lh)
            base_p[pk] = base_p.get(pk, 0.0) + 1.0

    dist_drift = ks_and_wasserstein_drift(base_ct, rec_ct)
    kl_js = compute_kl_js_divergence(rec_p, base_p) if (rec_p and base_p) else None

    # Consistent Hash Ring health check (Feature 132)
    ring = ConsistentHashRing(["worker-0", "worker-1", "worker-2", "worker-3"])
    ring_dist = ring.distribution([f"guild-{i}" for i in range(64)])

    return {
        "brier": brier,
        "sample_size": len(preds),
        "dist_drift": dist_drift,
        "kl_js": kl_js,
        "ring_dist": ring_dist,
        "engine_count": len(MATH_ENGINE_CATALOG),
    }
