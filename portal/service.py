"""
portal/service.py — Pure PostgreSQL data aggregators & access guards for Pillar 4 Micro-Portal.

Implements data assembly for:
  - Feature 17: Board (Kanban + Gantt)
  - Feature 18: Project Health & SLA Status Page
  - Feature 19: Interactive SVG Mindmap & Dependency Graph (PageRank + Betweenness + Louvain)
  - Feature 20: Authenticated Atom 1.0 / RSS 2.0 Activity & Deadline Feed
  - Feature 21: Client Timesheet & Invoice View (task_time_logs × project_members.hourly_rate)
  - Feature 22: Dynamic SVG Status Badges (sprint | sla | tasks | health)
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Optional

from core.database import db
from monitoring.health_monitor import health_monitor
from portal.graph_math import (
    compute_brandes_betweenness,
    compute_layered_layout,
    compute_louvain_communities,
    compute_pagerank,
)
from portal.models import (
    BadgeMetricData,
    BoardTaskItem,
    BoardViewData,
    FeedData,
    FeedItem,
    GraphEdge,
    GraphNode,
    GraphViewData,
    InvoiceLineItem,
    InvoiceMemberSubtotal,
    InvoiceViewData,
    StatusBlockerItem,
    StatusMilestoneItem,
    StatusPageData,
)

log = logging.getLogger(__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(raw: Any) -> Optional[datetime]:
    """Parse PostgreSQL datetime or text deadline strings gracefully into UTC-aware datetime."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    s = str(raw).strip()
    if not s or s.lower() in ("none", "no deadline", "null", "n/a", "-"):
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d",
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y",
    ):
        try:
            dt = datetime.strptime(s, fmt)
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _normalize_status(raw: Any) -> str:
    s = str(raw or "Pending").strip()
    low = s.lower().replace(" ", "_")
    if low in ("in_progress", "inprogress", "doing", "active"):
        return "In_Progress"
    if low in ("in_review", "inreview", "review"):
        return "In_Review"
    if low in ("blocked", "stuck", "on_hold"):
        return "Blocked"
    if low in ("completed", "done", "closed"):
        return "Completed"
    if low in ("cancelled", "canceled"):
        return "Cancelled"
    return "Pending"


def _safe_hex_color(raw: Any, default: str = "#5865F2") -> str:
    s = str(raw or "").strip()
    if len(s) == 7 and s.startswith("#") and all(c in "0123456789abcdefABCDEF" for c in s[1:]):
        return s
    return default


# ── Access Control Helpers ────────────────────────────────────────────────────

async def verify_project_access(
    project_id: int,
    user_id: str,
    *,
    guild_id: Optional[str] = None,
    is_guild_admin: bool = False,
    require_lead: bool = False,
    require_write: bool = False,
) -> dict[str, Any]:
    """
    Verify project existence and user access.
    Returns project row dict on success; raises ValueError (not found) or PermissionError (denied).
    """
    proj = await db.fetchone(
        """
        SELECT project_id, guild_id, name, description, owner_id, lead_id,
               status, color, emoji, budget, currency
          FROM projects
         WHERE project_id = $1
        """,
        (int(project_id),),
    )
    if not proj:
        raise ValueError(f"Project #{project_id} not found.")

    if guild_id is not None and str(proj["guild_id"]) != str(guild_id):
        raise PermissionError("Project belongs to a different server.")

    uid = str(user_id)
    is_owner_or_lead = uid == str(proj["owner_id"]) or (
        proj.get("lead_id") is not None and uid == str(proj["lead_id"])
    )
    if is_guild_admin or is_owner_or_lead:
        return dict(proj)

    member = await db.fetchone(
        "SELECT role FROM project_members WHERE project_id = $1 AND user_id = $2",
        (int(project_id), uid),
    )
    if not member:
        raise PermissionError("You do not have access to this project.")
    if require_lead and str(member.get("role", "")) != "lead":
        raise PermissionError("Only project owners, leads, or server admins can perform this action.")
    if require_write and str(member.get("role", "")) not in ("owner", "lead", "member"):
        raise PermissionError("Read-only project viewers cannot perform this action.")

    return dict(proj)


# ── Feature 17: Kanban & Gantt Board ──────────────────────────────────────────

async def build_board_data(
    user_id: str,
    *,
    guild_id: Optional[str] = None,
    project_id: Optional[int] = None,
    default_view: str = "kanban",
    expires_at: Optional[datetime] = None,
    is_guild_admin: bool = False,
) -> BoardViewData:
    now = _utc_now()
    exp = expires_at or (now + timedelta(minutes=15))
    view_mode = "gantt" if str(default_view).lower() == "gantt" else "kanban"

    accent = "#5865F2"
    if project_id is not None:
        proj = await verify_project_access(
            project_id,
            user_id,
            guild_id=guild_id,
            is_guild_admin=is_guild_admin,
        )
        title = f"{proj.get('emoji') or '📁'} {proj['name']}"
        subtitle = f"Project #{project_id} · Live Kanban & Gantt Board"
        scope_label = f"Project #{project_id}"
        accent = _safe_hex_color(proj.get("color"))
        rows = await db.fetchall(
            """
            SELECT t.task_id, t.task, t.status, t.priority, t.deadline,
                   t.created_at, t.completed_at, t.story_points, t.estimated_hours,
                   c.name AS category_name,
                   e.name AS epic_name,
                   m.title AS milestone_title,
                   (SELECT string_agg(ta.user_id, ', ')
                      FROM task_assignments ta
                     WHERE ta.task_id = t.task_id) AS assignees
              FROM tasks t
              LEFT JOIN categories c ON c.category_id = t.category_id
              LEFT JOIN epics e ON e.epic_id = t.epic_id
              LEFT JOIN project_milestones m ON m.milestone_id = t.milestone_id
             WHERE t.project_id = $1
               AND COALESCE(t.is_deleted, FALSE) = FALSE
               AND (COALESCE(t.is_private, FALSE) = FALSE OR t.owner_id = $2)
               AND t.status <> 'Cancelled'
             ORDER BY t.priority DESC, t.task_id ASC
             LIMIT 250
            """,
            (int(project_id), str(user_id)),
        )
    else:
        title = "📋 Personal Workspace Board"
        subtitle = "Live Kanban & Gantt Overview"
        scope_label = "Personal Tasks"
        rows = await db.fetchall(
            """
            SELECT t.task_id, t.task, t.status, t.priority, t.deadline,
                   t.created_at, t.completed_at, t.story_points, t.estimated_hours,
                   c.name AS category_name,
                   NULL AS epic_name,
                   NULL AS milestone_title,
                   NULL AS assignees
              FROM tasks t
              LEFT JOIN categories c ON c.category_id = t.category_id
             WHERE t.owner_id = $1
               AND t.project_id IS NULL
               AND COALESCE(t.is_deleted, FALSE) = FALSE
               AND t.status <> 'Cancelled'
             ORDER BY t.priority DESC, t.task_id ASC
             LIMIT 250
            """,
            (str(user_id),),
        )

    items: list[BoardTaskItem] = []
    for r in rows or []:
        st = _normalize_status(r.get("status"))
        due = _parse_dt(r.get("deadline"))
        created = _parse_dt(r.get("created_at"))
        completed = _parse_dt(r.get("completed_at"))
        is_overdue = bool(due and st != "Completed" and due < now)
        items.append(
            BoardTaskItem(
                task_id=int(r["task_id"]),
                title=str(r.get("task") or f"Task #{r['task_id']}"),
                status=st,
                priority=int(r.get("priority") or 0),
                created_at=created,
                deadline=due,
                completed_at=completed,
                story_points=int(r["story_points"]) if r.get("story_points") is not None else None,
                estimated_hours=float(r["estimated_hours"]) if r.get("estimated_hours") is not None else None,
                category=str(r.get("category_name") or ""),
                assignee=str(r.get("assignees") or ""),
                epic_name=str(r.get("epic_name") or ""),
                milestone_title=str(r.get("milestone_title") or ""),
                is_overdue=is_overdue,
            )
        )

    return BoardViewData(
        title=title,
        subtitle=subtitle,
        scope_label=scope_label,
        default_view=view_mode,
        tasks=tuple(items),
        generated_at=now,
        expires_at=exp,
        accent_color=accent,
        project_id=project_id,
    )


# ── Feature 18: Guild SLA & Project Health Status Page ────────────────────────

async def build_status_page_data(project_id: int) -> StatusPageData:
    now = _utc_now()
    proj = await db.fetchone(
        "SELECT project_id, name, emoji, color, status FROM projects WHERE project_id = $1",
        (int(project_id),),
    )
    if not proj:
        raise LookupError(f"Project #{project_id} not found.")

    task_stats, sla_row, ms_rows, blocker_rows = await asyncio.gather(
        db.fetchone(
            """
            SELECT
                COUNT(*) FILTER (WHERE status <> 'Completed' AND status <> 'Cancelled') AS open_tasks,
                COUNT(*) FILTER (WHERE status = 'Completed') AS completed_tasks
              FROM tasks
             WHERE project_id = $1
               AND COALESCE(is_deleted, FALSE) = FALSE
               AND COALESCE(is_private, FALSE) = FALSE
            """,
            (int(project_id),),
        ),
        db.fetchone(
            """
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE breached = TRUE) AS breached,
                COUNT(*) FILTER (
                    WHERE breached = FALSE
                      AND resolved_at IS NULL
                      AND target_deadline <= NOW() + INTERVAL '4 hours'
                ) AS at_risk
              FROM task_sla_tracking
             WHERE project_id = $1
            """,
            (int(project_id),),
        ),
        db.fetchall(
            """
            SELECT m.milestone_id, m.title, m.target_date, m.status,
                   COUNT(t.task_id) FILTER (WHERE COALESCE(t.is_deleted, FALSE) = FALSE AND COALESCE(t.is_private, FALSE) = FALSE AND t.status <> 'Cancelled') AS total_tasks,
                   COUNT(t.task_id) FILTER (WHERE COALESCE(t.is_deleted, FALSE) = FALSE AND COALESCE(t.is_private, FALSE) = FALSE AND t.status = 'Completed') AS completed_tasks
              FROM project_milestones m
              LEFT JOIN tasks t ON t.milestone_id = m.milestone_id
             WHERE m.project_id = $1
             GROUP BY m.milestone_id, m.title, m.target_date, m.status
             ORDER BY m.target_date ASC NULLS LAST, m.milestone_id ASC
             LIMIT 50
            """,
            (int(project_id),),
        ),
        db.fetchall(
            """
            SELECT t.task_id, t.task, t.priority, t.status, t.deadline,
                   COUNT(d.blocked_by_task_id) FILTER (
                       WHERE bt.status NOT IN ('Completed', 'Cancelled') AND COALESCE(bt.is_deleted, FALSE) = FALSE
                   ) AS open_blockers
              FROM tasks t
              LEFT JOIN project_task_dependencies d ON d.task_id = t.task_id
              LEFT JOIN tasks bt ON bt.task_id = d.blocked_by_task_id
             WHERE t.project_id = $1
               AND COALESCE(t.is_deleted, FALSE) = FALSE
               AND COALESCE(t.is_private, FALSE) = FALSE
               AND t.status NOT IN ('Completed', 'Cancelled')
             GROUP BY t.task_id, t.task, t.priority, t.status, t.deadline
            HAVING t.status = 'Blocked'
                OR COUNT(d.blocked_by_task_id) FILTER (
                       WHERE bt.status NOT IN ('Completed', 'Cancelled') AND COALESCE(bt.is_deleted, FALSE) = FALSE
                   ) > 0
             ORDER BY t.priority DESC, t.task_id ASC
             LIMIT 30
            """,
            (int(project_id),),
        ),
    )
    open_tasks = int((task_stats or {}).get("open_tasks") or 0)
    completed_tasks = int((task_stats or {}).get("completed_tasks") or 0)

    sla_total = int((sla_row or {}).get("total") or 0)
    sla_breached = int((sla_row or {}).get("breached") or 0)
    sla_at_risk = int((sla_row or {}).get("at_risk") or 0)
    sla_pct: Optional[float] = None
    if sla_total > 0:
        sla_pct = round(((sla_total - sla_breached) / sla_total) * 100.0, 1)

    milestones = tuple(
        StatusMilestoneItem(
            milestone_id=int(r["milestone_id"]),
            title=str(r.get("title") or f"Milestone #{r['milestone_id']}"),
            target_date=_parse_dt(r.get("target_date")),
            status=str(r.get("status") or "active"),
            total_tasks=int(r.get("total_tasks") or 0),
            completed_tasks=int(r.get("completed_tasks") or 0),
        )
        for r in (ms_rows or [])
    )

    blockers = tuple(
        StatusBlockerItem(
            task_id=int(r["task_id"]),
            title=str(r.get("task") or f"Task #{r['task_id']}"),
            priority=int(r.get("priority") or 0),
            status=_normalize_status(r.get("status")),
            blocked_by_count=int(r.get("open_blockers") or 0),
            deadline=_parse_dt(r.get("deadline")),
        )
        for r in (blocker_rows or [])
    )

    snap = health_monitor.latest
    bot_healthy = bool(snap.is_healthy)
    if not bot_healthy or (sla_pct is not None and sla_pct < 80.0) or len(blockers) >= 5:
        overall = "Degraded"
    elif (sla_pct is not None and sla_pct < 95.0) or sla_at_risk > 0 or len(blockers) > 0:
        overall = "At Risk"
    else:
        overall = "Operational"

    return StatusPageData(
        project_id=int(project_id),
        project_name=str(proj.get("name") or f"Project #{project_id}"),
        project_emoji=str(proj.get("emoji") or "📁"),
        accent_color=_safe_hex_color(proj.get("color")),
        overall_status=overall,
        sla_compliance_pct=sla_pct,
        sla_total=sla_total,
        sla_breached=sla_breached,
        sla_at_risk=sla_at_risk,
        open_tasks=open_tasks,
        completed_tasks=completed_tasks,
        milestones=milestones,
        blockers=blockers,
        bot_healthy=bot_healthy,
        db_latency_ms=round(float(snap.db_latency_ms), 1),
        discord_latency_ms=round(float(snap.discord_latency_ms), 1),
        uptime_s=round(float(snap.uptime_s), 1),
        generated_at=now,
        refresh_seconds=60,
    )


# ── Feature 19: Interactive SVG Mindmap & Dependency Explorer ─────────────────

async def build_graph_data(
    user_id: str,
    project_id: int,
    *,
    guild_id: Optional[str] = None,
    expires_at: Optional[datetime] = None,
    is_guild_admin: bool = False,
) -> GraphViewData:
    now = _utc_now()
    exp = expires_at or (now + timedelta(minutes=15))
    proj = await verify_project_access(
        project_id,
        user_id,
        guild_id=guild_id,
        is_guild_admin=is_guild_admin,
    )

    epics, milestones, tasks, deps = await asyncio.gather(
        db.fetchall(
            "SELECT epic_id, name, status, color FROM epics WHERE project_id = $1 ORDER BY epic_id ASC LIMIT 40",
            (int(project_id),),
        ),
        db.fetchall(
            "SELECT milestone_id, title, status, target_date FROM project_milestones WHERE project_id = $1 ORDER BY milestone_id ASC LIMIT 40",
            (int(project_id),),
        ),
        db.fetchall(
            """
            SELECT task_id, task, status, priority, epic_id, milestone_id, sprint_id, deadline
              FROM tasks
             WHERE project_id = $1
               AND COALESCE(is_deleted, FALSE) = FALSE
               AND (COALESCE(is_private, FALSE) = FALSE OR owner_id = $2)
               AND status <> 'Cancelled'
             ORDER BY priority DESC, task_id ASC
             LIMIT 120
            """,
            (int(project_id), str(user_id)),
        ),
        db.fetchall(
            """
            SELECT task_id, blocked_by_task_id
              FROM project_task_dependencies
             WHERE project_id = $1
            """,
            (int(project_id),),
        ),
    )

    node_meta: dict[str, dict[str, Any]] = {}
    node_kinds: dict[str, str] = {}
    for e in epics or []:
        nid = f"epic:{int(e['epic_id'])}"
        node_kinds[nid] = "epic"
        node_meta[nid] = {
            "label": str(e.get("name") or nid),
            "status": str(e.get("status") or "open"),
            "priority": 0,
            "meta": f"Epic #{int(e['epic_id'])}",
        }
    for m in milestones or []:
        nid = f"ms:{int(m['milestone_id'])}"
        node_kinds[nid] = "milestone"
        dt = _parse_dt(m.get("target_date"))
        due_str = dt.strftime("%Y-%m-%d") if dt else "No target"
        node_meta[nid] = {
            "label": str(m.get("title") or nid),
            "status": str(m.get("status") or "active"),
            "priority": 0,
            "meta": f"Milestone · {due_str}",
        }

    task_by_id: dict[int, dict[str, Any]] = {}
    for t_row in tasks or []:
        tid = int(t_row["task_id"])
        task_by_id[tid] = dict(t_row)
        nid = f"task:{tid}"
        node_kinds[nid] = "task"
        node_meta[nid] = {
            "label": f"#{tid} {str(t_row.get('task') or '')}".strip(),
            "status": _normalize_status(t_row.get("status")),
            "priority": int(t_row.get("priority") or 0),
            "meta": f"P{int(t_row.get('priority') or 0)} · {_normalize_status(t_row.get('status'))}",
        }

    edges: list[GraphEdge] = []
    directed_pairs: list[tuple[str, str]] = []
    weighted_undirected: list[tuple[str, str, float]] = []
    task_dep_pairs: list[tuple[str, str]] = []
    blocked_by_cnt: dict[str, int] = defaultdict(int)
    blocks_cnt: dict[str, int] = defaultdict(int)

    seen_hierarchy: set[tuple[str, str]] = set()
    for tid, t_row in task_by_id.items():
        t_nid = f"task:{tid}"
        e_id = t_row.get("epic_id")
        m_id = t_row.get("milestone_id")
        e_nid = f"epic:{int(e_id)}" if e_id is not None and f"epic:{int(e_id)}" in node_kinds else None
        m_nid = f"ms:{int(m_id)}" if m_id is not None and f"ms:{int(m_id)}" in node_kinds else None

        if e_nid and m_nid:
            if (e_nid, m_nid) not in seen_hierarchy:
                seen_hierarchy.add((e_nid, m_nid))
                edges.append(GraphEdge(source=e_nid, target=m_nid, edge_type="hierarchy"))
                directed_pairs.append((e_nid, m_nid))
                weighted_undirected.append((e_nid, m_nid, 1.2))
            if (m_nid, t_nid) not in seen_hierarchy:
                seen_hierarchy.add((m_nid, t_nid))
                edges.append(GraphEdge(source=m_nid, target=t_nid, edge_type="hierarchy"))
                directed_pairs.append((m_nid, t_nid))
                weighted_undirected.append((m_nid, t_nid, 1.0))
        elif m_nid:
            if (m_nid, t_nid) not in seen_hierarchy:
                seen_hierarchy.add((m_nid, t_nid))
                edges.append(GraphEdge(source=m_nid, target=t_nid, edge_type="hierarchy"))
                directed_pairs.append((m_nid, t_nid))
                weighted_undirected.append((m_nid, t_nid, 1.0))
        elif e_nid:
            if (e_nid, t_nid) not in seen_hierarchy:
                seen_hierarchy.add((e_nid, t_nid))
                edges.append(GraphEdge(source=e_nid, target=t_nid, edge_type="hierarchy"))
                directed_pairs.append((e_nid, t_nid))
                weighted_undirected.append((e_nid, t_nid, 1.0))

    seen_dep: set[tuple[str, str]] = set()
    for d in deps or []:
        src_id = int(d["blocked_by_task_id"])
        dst_id = int(d["task_id"])
        src = f"task:{src_id}"
        dst = f"task:{dst_id}"
        if src in node_kinds and dst in node_kinds and src != dst and (src, dst) not in seen_dep:
            seen_dep.add((src, dst))
            edges.append(GraphEdge(source=src, target=dst, edge_type="dependency"))
            directed_pairs.append((src, dst))
            task_dep_pairs.append((src, dst))
            weighted_undirected.append((src, dst, 2.5))
            blocks_cnt[src] += 1
            blocked_by_cnt[dst] += 1

    all_ids = list(node_kinds.keys())

    def _compute_graph_metrics():
        pr_m = compute_pagerank(all_ids, directed_pairs)
        bc_m = compute_brandes_betweenness(all_ids, directed_pairs, directed=False, normalized=True)
        cl, mq = compute_louvain_communities(all_ids, weighted_undirected)
        co, cw, ch = compute_layered_layout(node_kinds, task_dep_pairs)
        return pr_m, bc_m, cl, mq, co, cw, ch

    pr_map, bc_map, clusters, mod_q, coords, canvas_w, canvas_h = await asyncio.to_thread(_compute_graph_metrics)

    max_pr = max(pr_map.values(), default=0.0) or 1.0
    max_bc = max(bc_map.values(), default=0.0) or 1.0
    imp_map = {
        nid: round(0.5 * (pr_map.get(nid, 0.0) / max_pr) + 0.5 * (bc_map.get(nid, 0.0) / max_bc), 4)
        for nid in all_ids
    }

    # Highlight Top-3 bottleneck/hub nodes with non-trivial centrality
    ranked_ids = sorted(
        all_ids,
        key=lambda nid: (imp_map.get(nid, 0.0), blocks_cnt.get(nid, 0), nid),
        reverse=True,
    )
    top_bottlenecks = tuple(
        nid for nid in ranked_ids[:3] if (bc_map.get(nid, 0.0) > 0 or blocks_cnt.get(nid, 0) > 0 or len(all_ids) > 1)
    )
    bottleneck_set = set(top_bottlenecks)

    graph_nodes: list[GraphNode] = []
    for nid in all_ids:
        lyr, x, y = coords.get(nid, (0, 120.0, 100.0))
        m = node_meta[nid]
        graph_nodes.append(
            GraphNode(
                node_id=nid,
                kind=node_kinds[nid],
                label=m["label"],
                status=m["status"],
                priority=m["priority"],
                layer=lyr,
                x=x,
                y=y,
                pagerank=round(pr_map.get(nid, 0.0), 4),
                betweenness=round(bc_map.get(nid, 0.0), 4),
                importance=imp_map.get(nid, 0.0),
                cluster_id=clusters.get(nid, 0),
                is_bottleneck=nid in bottleneck_set,
                blocked_by_count=blocked_by_cnt.get(nid, 0),
                blocks_count=blocks_cnt.get(nid, 0),
                meta=m["meta"],
            )
        )

    cluster_count = len(set(clusters.values())) if clusters else 0

    return GraphViewData(
        project_id=int(project_id),
        project_name=str(proj.get("name") or f"Project #{project_id}"),
        nodes=tuple(graph_nodes),
        edges=tuple(edges),
        width=canvas_w,
        height=canvas_h,
        modularity_q=round(mod_q, 4),
        cluster_count=cluster_count,
        top_bottlenecks=top_bottlenecks,
        generated_at=now,
        expires_at=exp,
    )


# ── Feature 20: Authenticated RSS / Atom 2.0 Feed ─────────────────────────────

async def build_feed_data(
    user_id: str,
    *,
    project_id: Optional[int] = None,
    guild_id: Optional[str] = None,
    self_url: str = "",
) -> FeedData:
    now = _utc_now()
    horizon = now + timedelta(days=30)
    items: list[FeedItem] = []

    if project_id is not None:
        proj = await verify_project_access(project_id, user_id, guild_id=guild_id)
        feed_title = f"To-Do Bot · {proj['name']} Feed"
        feed_subtitle = f"Upcoming deadlines & recent activity for Project #{project_id}"
        feed_id = f"urn:todobot:feed:project:{project_id}"

        task_rows, act_rows = await asyncio.gather(
            db.fetchall(
                """
                SELECT task_id, task, status, priority, deadline, updated_at
                  FROM tasks
                 WHERE project_id = $1
                   AND COALESCE(is_deleted, FALSE) = FALSE
                   AND (COALESCE(is_private, FALSE) = FALSE OR owner_id = $2)
                   AND status NOT IN ('Completed', 'Cancelled')
                 ORDER BY priority DESC, task_id DESC
                 LIMIT 60
                """,
                (int(project_id), str(user_id)),
            ),
            db.fetchall(
                """
                SELECT activity_id, user_id, action, detail, created_at
                  FROM project_activity_log
                 WHERE project_id = $1
                 ORDER BY created_at DESC
                 LIMIT 30
                """,
                (int(project_id),),
            ),
        )
        for a in act_rows or []:
            ts = _parse_dt(a.get("created_at")) or now
            items.append(
                FeedItem(
                    item_id=f"urn:todobot:activity:{int(a['activity_id'])}",
                    title=f"[Activity] {str(a.get('action') or 'update')}",
                    summary=str(a.get("detail") or f"By user {a.get('user_id')}"),
                    category="activity",
                    updated_at=ts,
                )
            )
    else:
        feed_title = "To-Do Bot · Personal Deadlines & Activity"
        feed_subtitle = "Upcoming task deadlines and recent personal activity"
        feed_id = f"urn:todobot:feed:user:{user_id}"

        task_rows, audit_rows = await asyncio.gather(
            db.fetchall(
                """
                SELECT task_id, task, status, priority, deadline, updated_at
                  FROM tasks
                 WHERE owner_id = $1
                   AND project_id IS NULL
                   AND COALESCE(is_deleted, FALSE) = FALSE
                   AND status NOT IN ('Completed', 'Cancelled')
                 ORDER BY priority DESC, task_id DESC
                 LIMIT 60
                """,
                (str(user_id),),
            ),
            db.fetchall(
                """
                SELECT log_id, action, target_id, detail, created_at
                  FROM audit_log
                 WHERE user_id = $1
                 ORDER BY created_at DESC
                 LIMIT 25
                """,
                (str(user_id),),
            ),
        )
        for a in audit_rows or []:
            ts = _parse_dt(a.get("created_at")) or now
            items.append(
                FeedItem(
                    item_id=f"urn:todobot:audit:{int(a['log_id'])}",
                    title=f"[Activity] {str(a.get('action') or 'update')}",
                    summary=str(a.get("detail") or f"Target {a.get('target_id') or '-'}"),
                    category="activity",
                    updated_at=ts,
                )
            )

    for r in task_rows or []:
        due = _parse_dt(r.get("deadline"))
        if due is None or due > horizon:
            continue
        is_overdue = due < now
        cat = "overdue" if is_overdue else "deadline"
        prefix = "[OVERDUE]" if is_overdue else "[DUE]"
        items.append(
            FeedItem(
                item_id=f"urn:todobot:task:{int(r['task_id'])}:{cat}",
                title=f"{prefix} #{int(r['task_id'])} {str(r.get('task') or '')}",
                summary=(
                    f"Priority: P{int(r.get('priority') or 0)} | "
                    f"Status: {_normalize_status(r.get('status'))} | "
                    f"Deadline: {due.strftime('%Y-%m-%d %H:%M UTC')}"
                ),
                category=cat,
                updated_at=_parse_dt(r.get("updated_at")) or due,
            )
        )

    items.sort(key=lambda it: it.updated_at, reverse=True)
    return FeedData(
        feed_id=feed_id,
        title=feed_title,
        subtitle=feed_subtitle,
        updated_at=items[0].updated_at if items else now,
        items=tuple(items[:80]),
        self_url=self_url,
    )


# ── Feature 21: Client Timesheet & Invoice Web Print View ─────────────────────

async def build_invoice_data(
    user_id: str,
    project_id: int,
    *,
    guild_id: Optional[str] = None,
    days: int = 30,
    billable_only: bool = True,
    expires_at: Optional[datetime] = None,
    is_guild_admin: bool = False,
) -> InvoiceViewData:
    now = _utc_now()
    exp = expires_at or (now + timedelta(minutes=15))
    period_days = max(1, min(365, int(days)))
    period_start = now - timedelta(days=period_days)

    proj = await verify_project_access(
        project_id,
        user_id,
        guild_id=guild_id,
        is_guild_admin=is_guild_admin,
    )
    currency = str(proj.get("currency") or "THB")
    budget = float(proj.get("budget") or 0.0)

    rows = await db.fetchall(
        """
        SELECT ttl.log_id, ttl.task_id, t.task AS task_title,
               ttl.user_id, ttl.hours_spent, ttl.is_billable,
               ttl.logged_at, ttl.note,
               COALESCE(pm.hourly_rate, 0.0) AS hourly_rate
          FROM task_time_logs ttl
          JOIN tasks t ON t.task_id = ttl.task_id
          LEFT JOIN project_members pm
            ON pm.project_id = t.project_id AND pm.user_id = ttl.user_id
         WHERE t.project_id = $1
           AND COALESCE(t.is_deleted, FALSE) = FALSE
           AND COALESCE(t.is_private, FALSE) = FALSE
           AND ttl.logged_at >= $2
         ORDER BY ttl.logged_at DESC, ttl.log_id DESC
         LIMIT 500
        """,
        (int(project_id), period_start),
    )

    line_items: list[InvoiceLineItem] = []
    member_agg: dict[str, dict[str, float]] = {}
    total_billable = 0.0
    total_non_billable = 0.0
    total_amount = 0.0

    for r in rows or []:
        is_bill = bool(r.get("is_billable", False))
        hours = round(float(r.get("hours_spent") or 0.0), 2)
        rate = round(float(r.get("hourly_rate") or 0.0), 2)
        uid = str(r.get("user_id") or "")

        agg = member_agg.setdefault(
            uid,
            {"billable": 0.0, "non_billable": 0.0, "rate": rate, "subtotal": 0.0},
        )
        if rate > 0:
            agg["rate"] = rate

        if is_bill:
            amt = round(hours * rate, 2)
            total_billable += hours
            total_amount += amt
            agg["billable"] += hours
            agg["subtotal"] += amt
        else:
            amt = 0.0
            total_non_billable += hours
            agg["non_billable"] += hours

        if billable_only and not is_bill:
            continue

        line_items.append(
            InvoiceLineItem(
                log_id=int(r["log_id"]),
                logged_at=_parse_dt(r.get("logged_at")) or now,
                task_id=int(r["task_id"]),
                task_title=str(r.get("task_title") or f"Task #{r['task_id']}"),
                user_id=uid,
                member_label=f"User {uid}",
                hours_spent=hours,
                is_billable=is_bill,
                hourly_rate=rate,
                amount=amt,
                note=str(r.get("note") or ""),
            )
        )

    subtotals = tuple(
        InvoiceMemberSubtotal(
            user_id=uid,
            member_label=f"User {uid}",
            billable_hours=round(v["billable"], 2),
            non_billable_hours=round(v["non_billable"], 2),
            hourly_rate=round(v["rate"], 2),
            subtotal=round(v["subtotal"], 2),
        )
        for uid, v in sorted(member_agg.items(), key=lambda kv: (-kv[1]["subtotal"], kv[0]))
    )

    inv_num = f"INV-P{project_id}-{now.strftime('%Y%m%d')}"
    return InvoiceViewData(
        invoice_number=inv_num,
        project_id=int(project_id),
        project_name=str(proj.get("name") or f"Project #{project_id}"),
        currency=currency,
        budget=round(budget, 2),
        period_days=period_days,
        period_start=period_start,
        period_end=now,
        billable_only=bool(billable_only),
        total_billable_hours=round(total_billable, 2),
        total_non_billable_hours=round(total_non_billable, 2),
        total_amount=round(total_amount, 2),
        member_subtotals=subtotals,
        line_items=tuple(line_items),
        generated_at=now,
        expires_at=exp,
    )


# ── Feature 22: Dynamic SVG Status Badges ─────────────────────────────────────

VALID_BADGE_METRICS = frozenset({"sprint", "sla", "tasks", "health"})


async def build_badge_metric(project_id: int, metric: str) -> BadgeMetricData:
    kind = str(metric).lower().strip()
    if kind not in VALID_BADGE_METRICS:
        raise ValueError(f"Unsupported badge metric: {metric!r}")

    proj = await db.fetchone(
        "SELECT project_id, name FROM projects WHERE project_id = $1",
        (int(project_id),),
    )
    if not proj:
        raise LookupError(f"Project #{project_id} not found.")

    if kind == "sprint":
        sprint = await db.fetchone(
            "SELECT sprint_id, name FROM sprints WHERE project_id = $1 AND status = 'active' LIMIT 1",
            (int(project_id),),
        )
        if not sprint:
            return BadgeMetricData(kind="sprint", label="Active Sprint", value="None", color_hex="#6c757d")
        row = await db.fetchone(
            """
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status = 'Completed') AS done
              FROM tasks
             WHERE sprint_id = $1
               AND COALESCE(is_deleted, FALSE) = FALSE
               AND COALESCE(is_private, FALSE) = FALSE
               AND status <> 'Cancelled'
            """,
            (int(sprint["sprint_id"]),),
        )
        total = int((row or {}).get("total") or 0)
        done = int((row or {}).get("done") or 0)
        pct = round((done / total) * 100.0) if total > 0 else 0
        color = "#2ea043" if pct >= 75 else ("#d29922" if pct >= 40 else "#5865F2")
        return BadgeMetricData(kind="sprint", label="Active Sprint", value=f"{pct}%", color_hex=color)

    if kind == "sla":
        row = await db.fetchone(
            """
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE breached = TRUE) AS breached
              FROM task_sla_tracking
             WHERE project_id = $1
            """,
            (int(project_id),),
        )
        total = int((row or {}).get("total") or 0)
        breached = int((row or {}).get("breached") or 0)
        if total == 0:
            return BadgeMetricData(kind="sla", label="SLA", value="N/A", color_hex="#6c757d")
        pct = round(((total - breached) / total) * 100.0, 1)
        color = "#2ea043" if pct >= 95.0 else ("#d29922" if pct >= 80.0 else "#da3633")
        return BadgeMetricData(kind="sla", label="SLA", value=f"{pct:.1f}%", color_hex=color)

    if kind == "tasks":
        row = await db.fetchone(
            """
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status = 'Completed') AS done
              FROM tasks
             WHERE project_id = $1
               AND COALESCE(is_deleted, FALSE) = FALSE
               AND COALESCE(is_private, FALSE) = FALSE
               AND status <> 'Cancelled'
            """,
            (int(project_id),),
        )
        total = int((row or {}).get("total") or 0)
        done = int((row or {}).get("done") or 0)
        color = "#2ea043" if (total > 0 and done == total) else "#5865F2"
        return BadgeMetricData(kind="tasks", label="Tasks", value=f"{done}/{total}", color_hex=color)

    # kind == "health"
    status_data = await build_status_page_data(project_id)
    color_map = {
        "Operational": "#2ea043",
        "At Risk": "#d29922",
        "Degraded": "#da3633",
    }
    return BadgeMetricData(
        kind="health",
        label="Status",
        value=status_data.overall_status,
        color_hex=color_map.get(status_data.overall_status, "#5865F2"),
    )
