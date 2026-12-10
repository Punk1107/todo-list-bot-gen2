"""Data models for Multi-Assignees & Collective Sign-off (Feature 39)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class AssignmentSummary:
    """Snapshot of all users, roles, mode, and sign-off progress on a task."""
    task_id: int
    assignment_mode: str = "first_wins"
    user_ids: list[str] = field(default_factory=list)
    role_ids: list[int] = field(default_factory=list)
    signed_user_ids: list[str] = field(default_factory=list)
    pending_user_ids: list[str] = field(default_factory=list)

    @property
    def total_required(self) -> int:
        return len(self.signed_user_ids) + len(self.pending_user_ids)


@dataclass
class SignoffResult:
    """Outcome of a task completion or sign-off attempt."""
    task_id: int
    completed: bool
    mode: str
    signed_users: list[str] = field(default_factory=list)
    pending_users: list[str] = field(default_factory=list)
    already_signed: bool = False


@dataclass
class TaskReviewRule:
    """Role-gated Peer Review policy attached to a task (Gen 6.0 Feature 51)."""
    task_id: int
    guild_id: str
    required_role_id: Optional[int] = None
    require_lead: bool = True
    min_approvals: int = 1
    created_by: str = ""


@dataclass
class TaskReviewEvent:
    """Single submission, approval, or request-changes action on a task."""
    review_id: int
    task_id: int
    reviewer_id: str
    decision: str  # submitted | approved | changes_requested
    feedback: Optional[str] = None
    created_at: str = ""


@dataclass
class TaskReviewState:
    """Computed live review state for a task (approvals since latest cycle)."""
    task_id: int
    task_title: str
    task_status: str
    owner_id: str
    project_id: Optional[int]
    rule: Optional[TaskReviewRule]
    approved_by: list[str] = field(default_factory=list)
    events: list[TaskReviewEvent] = field(default_factory=list)

    @property
    def required_approvals(self) -> int:
        return self.rule.min_approvals if self.rule else 0

    @property
    def is_approved(self) -> bool:
        if self.rule is None:
            return True
        return len(self.approved_by) >= self.rule.min_approvals


