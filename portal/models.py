"""
portal/models.py — Typed data structures for Pillar 4 Micro-Portal views, feeds, and badges.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional


# ── Feature 17: Kanban & Gantt Board ──────────────────────────────────────────

@dataclass(frozen=True)
class BoardTaskItem:
    task_id: int
    title: str
    status: str  # Pending | In_Progress | Blocked | Completed
    priority: int
    created_at: Optional[datetime] = None
    deadline: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    story_points: Optional[int] = None
    estimated_hours: Optional[float] = None
    category: str = ""
    assignee: str = ""
    epic_name: str = ""
    milestone_title: str = ""
    is_overdue: bool = False


@dataclass(frozen=True)
class BoardViewData:
    title: str
    subtitle: str
    scope_label: str
    default_view: str  # kanban | gantt
    tasks: tuple[BoardTaskItem, ...]
    generated_at: datetime
    expires_at: datetime
    accent_color: str = "#5865F2"
    project_id: Optional[int] = None


# ── Feature 18: Project Health & SLA Status Page ──────────────────────────────

@dataclass(frozen=True)
class StatusMilestoneItem:
    milestone_id: int
    title: str
    target_date: Optional[datetime]
    status: str
    total_tasks: int
    completed_tasks: int

    @property
    def progress_pct(self) -> float:
        if self.total_tasks <= 0:
            return 100.0 if self.status == "completed" else 0.0
        return round((self.completed_tasks / self.total_tasks) * 100.0, 1)


@dataclass(frozen=True)
class StatusBlockerItem:
    task_id: int
    title: str
    priority: int
    status: str
    blocked_by_count: int
    deadline: Optional[datetime] = None


@dataclass(frozen=True)
class StatusPageData:
    project_id: int
    project_name: str
    project_emoji: str
    accent_color: str
    overall_status: str  # Operational | At Risk | Degraded
    sla_compliance_pct: Optional[float]  # None when no SLA records
    sla_total: int
    sla_breached: int
    sla_at_risk: int
    open_tasks: int
    completed_tasks: int
    milestones: tuple[StatusMilestoneItem, ...]
    blockers: tuple[StatusBlockerItem, ...]
    bot_healthy: bool
    db_latency_ms: float
    discord_latency_ms: float
    uptime_s: float
    generated_at: datetime
    refresh_seconds: int = 60


# ── Feature 19: Interactive SVG Mindmap & Dependency Explorer ─────────────────

@dataclass(frozen=True)
class GraphNode:
    node_id: str          # e.g. "epic:1", "ms:2", "task:42"
    kind: str             # epic | milestone | task
    label: str
    status: str
    priority: int = 0
    layer: int = 0
    x: float = 0.0
    y: float = 0.0
    pagerank: float = 0.0
    betweenness: float = 0.0
    importance: float = 0.0
    cluster_id: int = 0
    is_bottleneck: bool = False
    blocked_by_count: int = 0
    blocks_count: int = 0
    meta: str = ""


@dataclass(frozen=True)
class GraphEdge:
    source: str
    target: str
    edge_type: str  # hierarchy | dependency


@dataclass(frozen=True)
class GraphViewData:
    project_id: int
    project_name: str
    nodes: tuple[GraphNode, ...]
    edges: tuple[GraphEdge, ...]
    width: int
    height: int
    modularity_q: float
    cluster_count: int
    top_bottlenecks: tuple[str, ...]
    generated_at: datetime
    expires_at: datetime


# ── Feature 20: Authenticated RSS / Atom 2.0 Feed ─────────────────────────────

@dataclass(frozen=True)
class FeedItem:
    item_id: str
    title: str
    summary: str
    category: str  # deadline | overdue | activity
    updated_at: datetime
    link: str = ""


@dataclass(frozen=True)
class FeedData:
    feed_id: str
    title: str
    subtitle: str
    updated_at: datetime
    items: tuple[FeedItem, ...]
    self_url: str = ""


# ── Feature 21: Client Timesheet & Invoice Web Print View ─────────────────────

@dataclass(frozen=True)
class InvoiceLineItem:
    log_id: int
    logged_at: datetime
    task_id: int
    task_title: str
    user_id: str
    member_label: str
    hours_spent: float
    is_billable: bool
    hourly_rate: float
    amount: float
    note: str = ""


@dataclass(frozen=True)
class InvoiceMemberSubtotal:
    user_id: str
    member_label: str
    billable_hours: float
    non_billable_hours: float
    hourly_rate: float
    subtotal: float


@dataclass(frozen=True)
class InvoiceViewData:
    invoice_number: str
    project_id: int
    project_name: str
    currency: str
    budget: float
    period_days: int
    period_start: datetime
    period_end: datetime
    billable_only: bool
    total_billable_hours: float
    total_non_billable_hours: float
    total_amount: float
    member_subtotals: tuple[InvoiceMemberSubtotal, ...]
    line_items: tuple[InvoiceLineItem, ...]
    generated_at: datetime
    expires_at: datetime


# ── Feature 22: Dynamic SVG Status Badges ─────────────────────────────────────

@dataclass(frozen=True)
class BadgeMetricData:
    kind: str       # sprint | sla | tasks | health
    label: str
    value: str
    color_hex: str


# ── Security Token Models ─────────────────────────────────────────────────────

@dataclass(frozen=True)
class EphemeralTokenPayload:
    kind: str  # board | graph | invoice
    uid: str
    gid: Optional[str]
    pid: Optional[int]
    iat: int
    exp: int
    opts: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RotatableTokenRecord:
    token_id: int
    token_type: str  # status | rss | badge
    user_id: str
    guild_id: Optional[str]
    project_id: Optional[int]
