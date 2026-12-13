"""
collaboration/models.py — Data Models & Enums for Shared Projects

These are lightweight dataclasses that map 1-to-1 with database rows
(asyncpg.Record -> Model) to make service + view code cleaner.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Optional


# ─────────────────────────────────────────────────────────────────────────────
# Enums
# ─────────────────────────────────────────────────────────────────────────────

class ProjectStatus(str, Enum):
    ACTIVE    = "active"
    ARCHIVED  = "archived"
    COMPLETED = "completed"


class ProjectRole(str, Enum):
    LEAD   = "lead"
    MEMBER = "member"
    VIEWER = "viewer"


class SharedTaskStatus(str, Enum):
    PENDING     = "Pending"
    IN_PROGRESS = "In_Progress"
    IN_REVIEW   = "In_Review"
    COMPLETED   = "Completed"
    CANCELLED   = "Cancelled"


# ─────────────────────────────────────────────────────────────────────────────
# Data Models (constructed from asyncpg Records)
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class Project:
    project_id:  int
    guild_id:    str
    name:        str
    description: Optional[str]
    owner_id:    str
    status:      str   # ProjectStatus value
    color:       str   # hex string e.g. "#5865F2"
    emoji:       str
    channel_id:  Optional[int]
    role_id:     Optional[int]
    created_at:  datetime
    updated_at:  datetime
    priority:    int = 0
    manual_progress: Optional[int] = None
    notification_channel_id: Optional[int] = None
    budget: float = 0.0
    currency: str = "THB"
    release_channel_id: Optional[int] = None

    @classmethod
    def from_record(cls, row) -> "Project":
        priority = 0
        manual_progress = None
        notification_channel_id = None
        release_channel_id = None
        budget = 0.0
        currency = "THB"
        try:
            val = row["budget"]
            if val is not None:
                budget = float(val)
        except (KeyError, TypeError, IndexError):
            pass
        try:
            val = row["currency"]
            if val is not None:
                currency = str(val)
        except (KeyError, TypeError, IndexError):
            pass
        try:
            val = row["priority"]
            if val is not None:
                priority = int(val)
        except (KeyError, TypeError, IndexError):
            pass
        try:
            val = row["manual_progress"]
            if val is not None:
                manual_progress = int(val)
        except (KeyError, TypeError, IndexError):
            pass
        try:
            val = row["notification_channel_id"]
            if val is not None:
                notification_channel_id = int(val)
        except (KeyError, TypeError, IndexError):
            pass
        try:
            val = row["release_channel_id"]
            if val is not None:
                release_channel_id = int(val)
        except (KeyError, TypeError, IndexError):
            pass

        return cls(
            project_id      = row["project_id"],
            guild_id        = row["guild_id"],
            name            = row["name"],
            description     = row["description"],
            owner_id        = row["owner_id"],
            status          = row["status"],
            color           = row["color"],
            emoji           = row["emoji"],
            channel_id      = row["channel_id"],
            role_id         = row["role_id"],
            created_at      = row["created_at"],
            updated_at      = row["updated_at"],
            priority        = priority,
            manual_progress = manual_progress,
            notification_channel_id = notification_channel_id,
            budget          = budget,
            currency        = currency,
            release_channel_id = release_channel_id,
        )

    @property
    def status_emoji(self) -> str:
        return {
            "active":    "🟢",
            "archived":  "📦",
            "completed": "✅",
        }.get(self.status, "⚪")

    @property
    def priority_emoji(self) -> str:
        return ["⬜", "🟦", "🟩", "🟨", "🟧", "🟥", "🔴", "🆘"][self.priority] \
            if isinstance(self.priority, int) and 0 <= self.priority <= 7 else "⬜"


@dataclass
class ProjectMember:
    project_id: int
    user_id:    str
    role:       str   # ProjectRole value
    joined_at:  datetime
    hourly_rate: float = 0.0

    @classmethod
    def from_record(cls, row) -> "ProjectMember":
        rate = 0.0
        try:
            val = row["hourly_rate"]
            if val is not None:
                rate = float(val)
        except (KeyError, TypeError, IndexError):
            pass
        return cls(
            project_id  = row["project_id"],
            user_id     = row["user_id"],
            role        = row["role"],
            joined_at   = row["joined_at"],
            hourly_rate = rate,
        )

    @property
    def role_emoji(self) -> str:
        return {"lead": "👑", "member": "👤", "viewer": "👁️"}.get(self.role, "")


@dataclass
class ProjectTask:
    """A Task that belongs to a Shared Project (project_id + guild_id are set)."""
    task_id:     int
    project_id:  int
    guild_id:    str
    task:        str       # title
    status:      str       # SharedTaskStatus value
    priority:    int
    deadline:    str       # ISO timestamp string
    owner_id:    str       # creator
    description: Optional[str]
    tags:        Optional[str]
    created_at:  datetime
    updated_at:  datetime
    is_private:  bool = False
    assignment_mode: str = "first_wins"
    # Populated after JOIN with task_assignments:
    assignees:   list[str] = field(default_factory=list)
    assigned_roles: list[int] = field(default_factory=list)
    blocked_by: list[tuple[int, str, str]] = field(default_factory=list)
    burnout_warning: Optional[Dict[str, Any]] = None

    @classmethod
    def from_record(
        cls,
        row,
        assignees: list[str] | None = None,
        assigned_roles: list[int] | None = None,
        blocked_by: list[tuple[int, str, str]] | None = None,
    ) -> "ProjectTask":
        return cls(
            task_id     = row["task_id"],
            project_id  = row["project_id"],
            guild_id    = row["guild_id"],
            task        = row["task"],
            status      = row["status"],
            priority    = row["priority"],
            deadline    = row["deadline"],
            owner_id    = row["owner_id"],
            description = row.get("description"),
            tags        = row.get("tags"),
            created_at  = row["created_at"],
            updated_at  = row["updated_at"],
            is_private  = bool(row.get("is_private") or False),
            assignment_mode = str(row.get("assignment_mode") or "first_wins") if hasattr(row, "get") else "first_wins",
            assignees   = assignees or [],
            assigned_roles = assigned_roles or [],
            blocked_by  = blocked_by or [],
        )

    @property
    def status_emoji(self) -> str:
        return {
            "Pending":     "📋",
            "In_Progress": "⚡",
            "In_Review":   "🔎",
            "Blocked":     "🚫",
            "Completed":   "✅",
            "Cancelled":   "❌",
        }.get(self.status, "❓")

    @property
    def priority_emoji(self) -> str:
        emojis = ["⚪", "🔵", "🟡", "🟠", "🔴", "🔴", "💀", "🚨"]
        if isinstance(self.priority, int) and 0 <= self.priority < len(emojis):
            return emojis[self.priority]
        return "⚪"


PROJECT_PERMISSIONS = (
    "can_create_tasks",
    "can_edit_tasks",
    "can_change_deadline",
    "can_assign_tasks",
    "can_delete_tasks",
    "can_manage_dependencies",
)

DEFAULT_ROLE_PERMISSIONS: dict[str, dict[str, bool]] = {
    "lead": {
        "can_create_tasks": True,
        "can_edit_tasks": True,
        "can_change_deadline": True,
        "can_assign_tasks": True,
        "can_delete_tasks": True,
        "can_manage_dependencies": True,
    },
    "member": {
        "can_create_tasks": True,
        "can_edit_tasks": True,
        "can_change_deadline": True,
        "can_assign_tasks": True,
        "can_delete_tasks": False,
        "can_manage_dependencies": True,
    },
    "viewer": {
        "can_create_tasks": False,
        "can_edit_tasks": False,
        "can_change_deadline": False,
        "can_assign_tasks": False,
        "can_delete_tasks": False,
        "can_manage_dependencies": False,
    },
}


@dataclass
class ProjectActivity:
    activity_id: int
    project_id:  int
    guild_id:    str
    user_id:     str
    action:      str
    detail:      Optional[str]
    created_at:  datetime

    @classmethod
    def from_record(cls, row) -> "ProjectActivity":
        return cls(
            activity_id = row["activity_id"],
            project_id  = row["project_id"],
            guild_id    = row["guild_id"],
            user_id     = row["user_id"],
            action      = row["action"],
            detail      = row.get("detail"),
            created_at  = row["created_at"],
        )

    @property
    def action_emoji(self) -> str:
        return {
            "project_created":  "🎉",
            "task_created":     "➕",
            "task_claimed":     "🙋",
            "task_assigned":    "📌",
            "task_started":     "⚡",
            "task_completed":   "✅",
            "task_cancelled":   "❌",
            "task_deleted":     "🗑️",
            "task_dependency_added":   "🔗",
            "task_dependency_removed": "🔓",
            "task_role_assigned":      "🏷️",
            "member_added":     "👋",
            "member_removed":   "🚪",
            "project_archived": "📦",
            "project_completed":"🏁",
        }.get(self.action, "📝")


@dataclass
class BoardData:
    """Aggregated view of tasks grouped into Kanban columns."""
    project:     Project
    pending:     list[ProjectTask]
    in_progress: list[ProjectTask]
    completed:   list[ProjectTask]
    cancelled:   list[ProjectTask]
    wip_limit:   int = 0

    @property
    def total(self) -> int:
        return len(self.pending) + len(self.in_progress) + len(self.completed) + len(self.cancelled)

    @property
    def done_count(self) -> int:
        return len(self.completed)

    @property
    def progress_pct(self) -> float:
        non_cancelled = self.total - len(self.cancelled)
        if non_cancelled <= 0:
            if self.project and self.project.manual_progress is not None:
                return float(self.project.manual_progress)
            return 0.0
        return round(self.done_count / non_cancelled * 100, 1)


@dataclass
class ProjectStats:
    project:      Project
    total_tasks:  int
    pending:      int
    in_progress:  int
    completed:    int
    cancelled:    int
    overdue:      int
    members:      int
    progress_pct: float
    # Leaderboard: list of (user_id, completed_count)
    leaderboard:  list[tuple[str, int]] = field(default_factory=list)
