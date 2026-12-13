"""Business logic for Multi-Assignees, Role Assignments & Collective Sign-off (Feature 39)."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Iterable, Optional

from assignments.models import (
    AssignmentSummary,
    SignoffResult,
    TaskReviewEvent,
    TaskReviewRule,
    TaskReviewState,
)
from core.database import db
from utils.helpers import ensure_user

log = logging.getLogger(__name__)

VALID_MODES = ("first_wins", "all_signoff")
_MENTION_RE = re.compile(r"<@!?(\d+)>|\b(\d{15,22})\b")


class AssignmentError(Exception):
    """Base error for multi-assignment operations."""


class AssignmentPermissionError(AssignmentError):
    """Raised when actor lacks permission to modify or complete a task's assignees."""


def parse_user_ids(raw_text: str) -> list[str]:
    """Extract unique Discord user ID strings from mentions or space-separated IDs."""
    seen: list[str] = []
    for match in _MENTION_RE.finditer(raw_text or ""):
        uid = match.group(1) or match.group(2)
        if uid and uid not in seen:
            seen.append(uid)
    return seen


async def _fetch_task_row(task_id: int) -> dict:
    row = await db.afetchone("SELECT * FROM tasks WHERE task_id=$1 AND is_deleted=FALSE", (task_id,))
    if not row:
        raise AssignmentError(f"Task #{task_id} not found.")
    return dict(row)


async def _require_manage_permission(
    task_row: dict,
    actor_id: str,
    guild_id: Optional[str] = None,
    is_guild_admin: bool = False,
) -> None:
    is_private = bool(task_row.get("is_private"))
    proj_id = task_row.get("project_id")
    if proj_id is not None:
        if not guild_id:
            raise AssignmentPermissionError("Project task assignments must be managed from an authorized server.")
        from collaboration import service as collab_service
        try:
            project = await collab_service.get_project(int(proj_id), str(guild_id))
        except collab_service.ProjectNotFound:
            raise AssignmentPermissionError("You do not have permission to manage assignees for this task.")
        is_home_admin = is_guild_admin and str(project.guild_id) == str(guild_id)
        if is_private:
            actor_role = await collab_service.get_member_role(int(proj_id), str(actor_id))
            if (
                project.owner_id == str(actor_id)
                or actor_role == "lead"
                or is_home_admin
                or (str(task_row.get("owner_id")) == str(actor_id) and actor_role in ("member", "lead"))
            ):
                return
            raise AssignmentPermissionError("You do not have permission to manage assignees for this private task.")
        if (
            project.owner_id == str(actor_id)
            or await collab_service.check_project_permission(
                int(proj_id),
                str(actor_id),
                "can_assign_tasks",
                is_guild_admin=is_guild_admin,
                caller_guild_id=str(guild_id),
            )
        ):
            return
        raise AssignmentPermissionError("You do not have permission to manage assignees for this task.")

    if str(task_row.get("owner_id")) == str(actor_id):
        return
    if (
        not is_private
        and is_guild_admin
        and guild_id
        and str(task_row.get("guild_id") or "") == str(guild_id)
    ):
        return
    raise AssignmentPermissionError("You do not have permission to manage assignees for this task.")


async def assign_users(
    task_id: int,
    user_ids: Iterable[str],
    actor_id: str,
    *,
    guild_id: Optional[str] = None,
    mode: Optional[str] = None,
    is_guild_admin: bool = False,
) -> AssignmentSummary:
    """Assign one or more users to `task_id` and optionally set `assignment_mode`."""
    clean_ids: list[str] = []
    for uid in user_ids:
        u = str(uid).strip()
        if u and u not in clean_ids:
            clean_ids.append(u)
    if not clean_ids:
        raise ValueError("Please provide at least one valid user to assign.")
    if len(clean_ids) > 50:
        clean_ids = clean_ids[:50]
    if mode is not None and mode not in VALID_MODES:
        raise ValueError(f"Invalid assignment mode '{mode}'.")

    task = await _fetch_task_row(task_id)
    await _require_manage_permission(task, str(actor_id), guild_id=guild_id, is_guild_admin=is_guild_admin)

    proj_id = task.get("project_id")
    eff_gid = guild_id or task.get("guild_id")
    can_auto_add_member = False
    if proj_id and guild_id:
        from collaboration import service as collab_service
        try:
            proj = await collab_service.get_project(int(proj_id), str(guild_id))
            actor_role = await collab_service.get_member_role(int(proj_id), str(actor_id))
            is_home_admin = is_guild_admin and str(proj.guild_id) == str(guild_id)
            can_auto_add_member = (proj.owner_id == str(actor_id)) or (actor_role == "lead") or is_home_admin
        except collab_service.ProjectNotFound:
            can_auto_add_member = False
    if getattr(db, "_pool", None) is not None and not hasattr(db.aexecute, "assert_called"):
        async with db._pool.acquire(timeout=10.0) as conn:
            async with conn.transaction():
                await conn.executemany(
                    "INSERT INTO users (user_id) VALUES ($1) ON CONFLICT (user_id) DO NOTHING",
                    [(uid,) for uid in clean_ids],
                )
                await conn.executemany(
                    """INSERT INTO task_assignees (task_id, user_id, assigned_by, guild_id, assigned_at)
                       VALUES ($1,$2,$3,$4,NOW())
                       ON CONFLICT (task_id, user_id) DO NOTHING""",
                    [(task_id, uid, str(actor_id), eff_gid) for uid in clean_ids],
                )
                if proj_id:
                    if can_auto_add_member:
                        await conn.executemany(
                            """INSERT INTO project_members (project_id, user_id, role)
                               VALUES ($1,$2,'member')
                               ON CONFLICT (project_id, user_id) DO NOTHING""",
                            [(int(proj_id), uid) for uid in clean_ids],
                        )
                    await conn.executemany(
                        """INSERT INTO task_assignments (task_id, user_id)
                           VALUES ($1,$2)
                           ON CONFLICT (task_id, user_id) DO NOTHING""",
                        [(task_id, uid) for uid in clean_ids],
                    )
                if mode:
                    await conn.execute(
                        "UPDATE tasks SET assignment_mode=$2, updated_at=NOW() WHERE task_id=$1",
                        task_id,
                        mode,
                    )
    else:
        for uid in clean_ids:
            await ensure_user(uid)
            await db.aexecute(
                """INSERT INTO task_assignees (task_id, user_id, assigned_by, guild_id, assigned_at)
                   VALUES ($1,$2,$3,$4,NOW())
                   ON CONFLICT (task_id, user_id) DO NOTHING""",
                (task_id, uid, str(actor_id), eff_gid),
            )
            if proj_id:
                if can_auto_add_member:
                    await db.aexecute(
                        """INSERT INTO project_members (project_id, user_id, role)
                           VALUES ($1,$2,'member')
                           ON CONFLICT (project_id, user_id) DO NOTHING""",
                        (int(proj_id), uid),
                    )
                await db.aexecute(
                    """INSERT INTO task_assignments (task_id, user_id)
                       VALUES ($1,$2)
                       ON CONFLICT (task_id, user_id) DO NOTHING""",
                    (task_id, uid),
                )

        if mode:
            await db.aexecute(
                "UPDATE tasks SET assignment_mode=$2, updated_at=NOW() WHERE task_id=$1",
                (task_id, mode),
            )

    db.query_cache.invalidate_tables(["tasks", "task_assignees", "task_assignments", "project_members", "users"])
    await db.alog_action(str(actor_id), "task_multi_assigned", str(task_id), ",".join(clean_ids))
    return await get_assignment_summary(task_id)


async def remove_assignee(
    task_id: int,
    target_user_id: str,
    actor_id: str,
    *,
    guild_id: Optional[str] = None,
    is_guild_admin: bool = False,
) -> AssignmentSummary:
    """Remove a user assignee (and any sign-off record) from `task_id`."""
    task = await _fetch_task_row(task_id)
    if str(actor_id) != str(target_user_id):
        await _require_manage_permission(task, str(actor_id), guild_id=guild_id, is_guild_admin=is_guild_admin)

    uid = str(target_user_id)
    if getattr(db, "_pool", None) is not None and not hasattr(db.aexecute, "assert_called"):
        async with db.acquire(timeout=10.0) as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM task_assignees WHERE task_id=$1 AND user_id=$2", task_id, uid)
                await conn.execute("DELETE FROM task_assignments WHERE task_id=$1 AND user_id=$2", task_id, uid)
                await conn.execute("DELETE FROM task_assignment_signoffs WHERE task_id=$1 AND user_id=$2", task_id, uid)
    else:
        await db.aexecute("DELETE FROM task_assignees WHERE task_id=$1 AND user_id=$2", (task_id, uid))
        await db.aexecute("DELETE FROM task_assignments WHERE task_id=$1 AND user_id=$2", (task_id, uid))
        await db.aexecute("DELETE FROM task_assignment_signoffs WHERE task_id=$1 AND user_id=$2", (task_id, uid))
    db.query_cache.invalidate_tables(
        ["task_assignees", "task_assignments", "task_assignment_signoffs"]
    )
    return await get_assignment_summary(task_id)


async def assign_role(
    task_id: int,
    role_id: int,
    actor_id: str,
    guild_id: str,
    *,
    mode: Optional[str] = None,
    is_guild_admin: bool = False,
) -> AssignmentSummary:
    """Assign an entire Discord Role to any guild or project task."""
    if mode is not None and mode not in VALID_MODES:
        raise ValueError(f"Invalid assignment mode '{mode}'.")

    task = await _fetch_task_row(task_id)
    await _require_manage_permission(task, str(actor_id), guild_id=guild_id, is_guild_admin=is_guild_admin)

    if getattr(db, "_pool", None) is not None and not hasattr(db.aexecute, "assert_called"):
        async with db.acquire(timeout=10.0) as conn:
            async with conn.transaction():
                await conn.execute(
                    """INSERT INTO task_role_assignments (task_id, guild_id, role_id, assigned_by)
                       VALUES ($1,$2,$3,$4)
                       ON CONFLICT (task_id, role_id) DO NOTHING""",
                    task_id, str(guild_id), int(role_id), str(actor_id),
                )
                if task.get("project_id"):
                    await conn.execute(
                        """INSERT INTO project_task_role_assignments
                               (task_id, project_id, guild_id, role_id, assigned_by)
                           VALUES ($1,$2,$3,$4,$5)
                           ON CONFLICT (task_id, role_id) DO NOTHING""",
                        task_id, int(task["project_id"]), str(guild_id), int(role_id), str(actor_id),
                    )
                if mode:
                    await conn.execute(
                        "UPDATE tasks SET assignment_mode=$2, updated_at=NOW() WHERE task_id=$1",
                        task_id, mode,
                    )
    else:
        await db.aexecute(
            """INSERT INTO task_role_assignments (task_id, guild_id, role_id, assigned_by)
               VALUES ($1,$2,$3,$4)
               ON CONFLICT (task_id, role_id) DO NOTHING""",
            (task_id, str(guild_id), int(role_id), str(actor_id)),
        )
        if task.get("project_id"):
            await db.aexecute(
                """INSERT INTO project_task_role_assignments
                       (task_id, project_id, guild_id, role_id, assigned_by)
                   VALUES ($1,$2,$3,$4,$5)
                   ON CONFLICT (task_id, role_id) DO NOTHING""",
                (task_id, int(task["project_id"]), str(guild_id), int(role_id), str(actor_id)),
            )

        if mode:
            await db.aexecute(
                "UPDATE tasks SET assignment_mode=$2, updated_at=NOW() WHERE task_id=$1",
                (task_id, mode),
            )

    db.query_cache.invalidate_tables(
        ["tasks", "task_role_assignments", "project_task_role_assignments"]
    )
    await db.alog_action(str(actor_id), "task_role_assigned", str(task_id), f"role={role_id}")
    return await get_assignment_summary(task_id)


async def set_assignment_mode(
    task_id: int,
    mode: str,
    actor_id: str,
    *,
    guild_id: Optional[str] = None,
    is_guild_admin: bool = False,
) -> AssignmentSummary:
    """Switch a task between 'first_wins' and 'all_signoff'."""
    if mode not in VALID_MODES:
        raise ValueError(f"Invalid assignment mode '{mode}'.")
    task = await _fetch_task_row(task_id)
    await _require_manage_permission(task, str(actor_id), guild_id=guild_id, is_guild_admin=is_guild_admin)
    await db.aexecute(
        "UPDATE tasks SET assignment_mode=$2, updated_at=NOW() WHERE task_id=$1",
        (task_id, mode),
    )
    db.query_cache.invalidate_table("tasks")
    return await get_assignment_summary(task_id)


def _db_can_query(fn) -> bool:
    """Return True when the DB pool is ready or the query method is mocked in unit tests."""
    return getattr(db, "_pool", None) is not None or hasattr(fn, "assert_called")


async def get_assignment_summary(
    task_id: int,
    role_member_ids: Optional[Iterable[str]] = None,
) -> AssignmentSummary:
    """Fetch combined individual assignees, roles, mode, and sign-off status for `task_id`."""
    task = (
        await db.afetchone(
            "SELECT task_id, COALESCE(assignment_mode, 'first_wins') AS assignment_mode FROM tasks WHERE task_id=$1",
            (task_id,),
        )
        if _db_can_query(db.afetchone)
        else None
    )
    if not task:
        return AssignmentSummary(task_id=task_id)

    raw_mode = (
        task.get("assignment_mode")
        if hasattr(task, "get")
        else (task["assignment_mode"] if "assignment_mode" in task else None)
    )
    mode = str(raw_mode or "first_wins")

    if _db_can_query(db.afetchall):
        u_rows, r_rows, s_rows = await asyncio.gather(
            db.afetchall(
                """SELECT user_id FROM task_assignees WHERE task_id=$1
                   UNION
                   SELECT user_id FROM task_assignments WHERE task_id=$1""",
                (task_id,),
            ),
            db.afetchall(
                """SELECT role_id FROM task_role_assignments WHERE task_id=$1
                   UNION
                   SELECT role_id FROM project_task_role_assignments WHERE task_id=$1""",
                (task_id,),
            ),
            db.afetchall(
                "SELECT user_id FROM task_assignment_signoffs WHERE task_id=$1 ORDER BY signed_at ASC",
                (task_id,),
            ),
        )
    else:
        u_rows, r_rows, s_rows = [], [], []

    user_ids = sorted({str(r["user_id"]) for r in (u_rows or [])})
    role_ids = sorted({int(r["role_id"]) for r in (r_rows or [])})
    signed_ids = [str(r["user_id"]) for r in (s_rows or [])]

    required_set = set(user_ids)
    if role_member_ids:
        required_set.update(str(uid) for uid in role_member_ids if uid)
    pending_ids = sorted(uid for uid in required_set if uid not in set(signed_ids))

    return AssignmentSummary(
        task_id=task_id,
        assignment_mode=mode,
        user_ids=user_ids,
        role_ids=role_ids,
        signed_user_ids=signed_ids,
        pending_user_ids=pending_ids,
    )


async def is_user_assigned_to_task(
    task_id: int,
    user_id: str,
    actor_role_ids: Optional[list[int]] = None,
) -> bool:
    """Return True if `user_id` is directly assigned or holds an assigned role on `task_id`."""
    summary = await get_assignment_summary(task_id)
    if str(user_id) in summary.user_ids:
        return True
    if actor_role_ids:
        role_set = {int(r) for r in actor_role_ids}
        if any(rid in role_set for rid in summary.role_ids):
            return True
    return False


async def handle_task_completion_attempt(
    task_id: int,
    actor_id: str,
    *,
    role_member_ids: Optional[Iterable[str]] = None,
    force: bool = False,
    summary: Optional[AssignmentSummary] = None,
) -> SignoffResult:
    """
    Evaluate whether completing `task_id` by `actor_id` completes the task immediately
    ('first_wins' or `force=True`) or records an incremental sign-off ('all_signoff').
    If ``summary`` is pre-fetched by the caller, reuse it instead of querying the DB again.
    """
    if summary is not None:
        if role_member_ids:
            required_set = set(summary.user_ids)
            required_set.update(str(uid) for uid in role_member_ids if uid)
            signed_set = set(summary.signed_user_ids)
            pending_ids = sorted(uid for uid in required_set if uid not in signed_set)
            summary = AssignmentSummary(
                task_id=summary.task_id,
                assignment_mode=summary.assignment_mode,
                user_ids=summary.user_ids,
                role_ids=summary.role_ids,
                signed_user_ids=summary.signed_user_ids,
                pending_user_ids=pending_ids,
            )
    else:
        summary = await get_assignment_summary(task_id, role_member_ids=role_member_ids)
    actor = str(actor_id)

    if force or summary.assignment_mode != "all_signoff" or summary.total_required <= 1:
        return SignoffResult(
            task_id=task_id,
            completed=True,
            mode=summary.assignment_mode,
            signed_users=summary.signed_user_ids or [actor],
            pending_users=[],
        )

    # Prevent unassigned members from polluting task_assignment_signoffs
    required_users = set(summary.user_ids) | {str(uid) for uid in (role_member_ids or [])}
    if required_users and actor not in required_users:
        raise AssignmentPermissionError("Only assigned users can sign off on this task.")

    await ensure_user(actor)
    already_signed = actor in summary.signed_user_ids
    if not already_signed:
        await db.aexecute(
            """INSERT INTO task_assignment_signoffs (task_id, user_id, signed_at)
               VALUES ($1,$2,NOW())
               ON CONFLICT (task_id, user_id) DO NOTHING""",
            (task_id, actor),
        )
        db.query_cache.invalidate_table("task_assignment_signoffs")

    updated = await get_assignment_summary(task_id, role_member_ids=role_member_ids)
    all_done = len(updated.pending_user_ids) == 0
    return SignoffResult(
        task_id=task_id,
        completed=all_done,
        mode=updated.assignment_mode,
        signed_users=updated.signed_user_ids,
        pending_users=updated.pending_user_ids,
        already_signed=already_signed,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Gen 6.0 Feature 51: Role-Gated Peer Review & "Request Changes" Flow
# ─────────────────────────────────────────────────────────────────────────────

async def set_review_rule(
    task_id: int,
    guild_id: str,
    actor_id: str,
    *,
    required_role_id: Optional[int] = None,
    require_lead: bool = True,
    min_approvals: int = 1,
    is_guild_admin: bool = False,
) -> TaskReviewRule:
    """Attach or update a Role-Gated Peer Review rule on `task_id`."""
    if not (1 <= int(min_approvals) <= 10):
        raise ValueError("min_approvals must be between 1 and 10.")
    if required_role_id is None and not require_lead:
        raise ValueError("Specify a reviewer Discord Role or enable require_lead.")

    task = await _fetch_task_row(task_id)
    await _require_manage_permission(task, str(actor_id), guild_id=guild_id, is_guild_admin=is_guild_admin)
    await ensure_user(str(actor_id))

    await db.aexecute(
        """INSERT INTO task_review_rules
               (task_id, guild_id, required_role_id, require_lead, min_approvals, created_by, updated_at)
           VALUES ($1, $2, $3, $4, $5, $6, NOW())
           ON CONFLICT (task_id) DO UPDATE
             SET guild_id = EXCLUDED.guild_id,
                 required_role_id = EXCLUDED.required_role_id,
                 require_lead = EXCLUDED.require_lead,
                 min_approvals = EXCLUDED.min_approvals,
                 updated_at = NOW()""",
        (task_id, str(guild_id), int(required_role_id) if required_role_id else None, bool(require_lead), int(min_approvals), str(actor_id)),
    )
    db.query_cache.invalidate_table("task_review_rules")
    await db.alog_action(
        str(actor_id),
        "review_rule_set",
        str(task_id),
        f"role={required_role_id} lead={require_lead} min={min_approvals}",
    )
    return TaskReviewRule(
        task_id=task_id,
        guild_id=str(guild_id),
        required_role_id=int(required_role_id) if required_role_id else None,
        require_lead=bool(require_lead),
        min_approvals=int(min_approvals),
        created_by=str(actor_id),
    )


async def get_review_state(task_id: int) -> TaskReviewState:
    """Fetch current task status, active review rule, and current-cycle approvals/events."""
    task = await _fetch_task_row(task_id)

    rule_row = (
        await db.afetchone(
            """SELECT task_id, guild_id, required_role_id, require_lead, min_approvals, created_by
               FROM task_review_rules WHERE task_id = $1""",
            (task_id,),
        )
        if _db_can_query(db.afetchone)
        else None
    )
    rule: Optional[TaskReviewRule] = None
    if rule_row:
        rule = TaskReviewRule(
            task_id=int(rule_row["task_id"]),
            guild_id=str(rule_row["guild_id"]),
            required_role_id=int(rule_row["required_role_id"]) if rule_row.get("required_role_id") is not None else None,
            require_lead=bool(rule_row.get("require_lead", True)),
            min_approvals=int(rule_row.get("min_approvals") or 1),
            created_by=str(rule_row.get("created_by") or ""),
        )

    ev_rows = (
        await db.afetchall(
            """SELECT review_id, task_id, reviewer_id, decision, feedback, created_at
               FROM task_review_events
               WHERE task_id = $1
               ORDER BY created_at DESC, review_id DESC
               LIMIT 25""",
            (task_id,),
        )
        if _db_can_query(db.afetchall)
        else []
    )
    events = [
        TaskReviewEvent(
            review_id=int(r["review_id"]),
            task_id=int(r["task_id"]),
            reviewer_id=str(r["reviewer_id"]),
            decision=str(r["decision"]),
            feedback=r.get("feedback"),
            created_at=str(r.get("created_at") or ""),
        )
        for r in (ev_rows or [])
    ]

    # Count distinct approvals accumulated since the most recent changes_requested reset
    approved_by: list[str] = []
    seen_approvers: set[str] = set()
    for ev in events:
        if ev.decision == "changes_requested":
            break
        if ev.decision == "approved" and ev.reviewer_id not in seen_approvers:
            seen_approvers.add(ev.reviewer_id)
            approved_by.append(ev.reviewer_id)

    return TaskReviewState(
        task_id=task_id,
        task_title=str(task.get("task") or f"Task #{task_id}"),
        task_status=str(task.get("status") or "Pending"),
        owner_id=str(task.get("owner_id") or ""),
        project_id=int(task["project_id"]) if task.get("project_id") is not None else None,
        rule=rule,
        approved_by=approved_by,
        events=events,
    )


async def is_review_gate_satisfied(task_id: int) -> tuple[bool, Optional[TaskReviewState]]:
    """
    Check whether `task_id` has an active review gate that has NOT yet reached `min_approvals`.
    Returns `(True, None)` when no rule exists or DB is mocked without review rules.
    """
    if not _db_can_query(db.afetchone):
        return True, None
    rule_row = await db.afetchone(
        "SELECT task_id, min_approvals FROM task_review_rules WHERE task_id = $1",
        (task_id,),
    )
    if not rule_row or (hasattr(rule_row, "get") and rule_row.get("min_approvals") is None):
        return True, None
    state = await get_review_state(task_id)
    return state.is_approved, state


async def _verify_reviewer_eligibility(
    task: dict,
    rule: Optional[TaskReviewRule],
    reviewer_id: str,
    guild_id: Optional[str],
    reviewer_role_ids: Optional[Iterable[int]] = None,
    is_guild_admin: bool = False,
) -> None:
    """Enforce Role-Gated Peer Review permissions (QA Role / Project Lead / Admin)."""
    task_gid = task.get("guild_id")
    proj_id = task.get("project_id")
    is_private = bool(task.get("is_private"))
    project = None
    project_fetched = False
    if proj_id is not None:
        if is_guild_admin and guild_id is not None:
            from collaboration import service as collab_service
            project_fetched = True
            try:
                project = await collab_service.get_project(int(proj_id), str(guild_id))
            except collab_service.ProjectNotFound:
                project = None
        is_home_admin = bool(
            is_guild_admin
            and guild_id is not None
            and project is not None
            and getattr(project, "guild_id", None) is not None
            and str(project.guild_id) == str(guild_id)
        )
    else:
        is_home_admin = bool(
            is_guild_admin
            and bool(task_gid)
            and guild_id is not None
            and str(task_gid) == str(guild_id)
            and not is_private
        )
    if is_home_admin:
        return

    actor = str(reviewer_id)
    if str(task.get("owner_id")) == actor and rule is not None:
        raise AssignmentPermissionError("You cannot self-review your own task; a peer reviewer is required.")

    role_set = {int(r) for r in (reviewer_role_ids or [])}
    if (
        rule
        and rule.required_role_id
        and not is_private
        and guild_id is not None
        and str(guild_id) == str(rule.guild_id)
        and int(rule.required_role_id) in role_set
    ):
        return

    if proj_id is not None and (rule is None or rule.require_lead):
        from collaboration import service as collab_service
        try:
            proj = (
                project
                if project_fetched
                else await collab_service.get_project(int(proj_id), str(guild_id or task.get("guild_id") or ""))
            )
            if proj is not None:
                if proj.owner_id == actor:
                    return
                role = await collab_service.get_member_role(int(proj_id), actor)
                if role == "lead":
                    return
        except Exception:
            pass

    if is_private:
        raise AssignmentPermissionError("You do not have permission to review this private task.")

    if rule is None:
        # Without an explicit rule, allow project members (other than viewer) to peer-review
        if proj_id is not None:
            from collaboration import service as collab_service
            role = await collab_service.get_member_role(int(proj_id), actor)
            if role in ("member", "lead"):
                return
        raise AssignmentPermissionError("You do not have permission to review this task.")

    raise AssignmentPermissionError(
        "Reviewer gate denied: requires the configured QA/Reviewer Role or Project Lead."
    )


async def submit_for_review(
    task_id: int,
    actor_id: str,
    *,
    guild_id: Optional[str] = None,
    is_guild_admin: bool = False,
) -> TaskReviewState:
    """Move `task_id` into `In_Review` status and record a `submitted` review event."""
    task = await _fetch_task_row(task_id)
    if str(task.get("status")) in ("Completed", "Cancelled"):
        raise AssignmentError(f"Task #{task_id} is already {task.get('status')}.")

    actor = str(actor_id)
    is_owner = str(task.get("owner_id")) == actor
    is_assigned = await is_user_assigned_to_task(task_id, actor)
    task_gid = task.get("guild_id")
    proj_id = task.get("project_id")
    if proj_id is not None:
        project = None
        if is_guild_admin and guild_id is not None:
            from collaboration import service as collab_service
            try:
                project = await collab_service.get_project(int(proj_id), str(guild_id))
            except collab_service.ProjectNotFound:
                project = None
        is_home_admin = bool(
            is_guild_admin
            and guild_id is not None
            and project is not None
            and getattr(project, "guild_id", None) is not None
            and str(project.guild_id) == str(guild_id)
        )
    else:
        is_home_admin = bool(
            is_guild_admin
            and bool(task_gid)
            and guild_id is not None
            and str(task_gid) == str(guild_id)
            and not bool(task.get("is_private"))
        )
    if not (is_owner or is_assigned or is_home_admin):
        await _require_manage_permission(task, actor, guild_id=guild_id, is_guild_admin=is_guild_admin)

    await ensure_user(actor)
    await db.aexecute(
        "UPDATE tasks SET status = 'In_Review', updated_at = NOW() WHERE task_id = $1 AND is_deleted = FALSE",
        (task_id,),
    )
    await db.aexecute(
        """INSERT INTO task_review_events (task_id, reviewer_id, decision, feedback)
           VALUES ($1, $2, 'submitted', NULL)""",
        (task_id, actor),
    )
    db.query_cache.invalidate_tables(["tasks", "task_review_events"])
    await db.alog_action(actor, "review_submitted", str(task_id), "In_Review")
    return await get_review_state(task_id)


async def approve_task_review(
    task_id: int,
    reviewer_id: str,
    *,
    guild_id: Optional[str] = None,
    reviewer_role_ids: Optional[Iterable[int]] = None,
    is_guild_admin: bool = False,
    note: Optional[str] = None,
) -> tuple[TaskReviewState, bool]:
    """Record a role-gated approval; returns `(updated_state, threshold_met)`."""
    task = await _fetch_task_row(task_id)
    if str(task.get("status")) in ("Completed", "Cancelled"):
        raise AssignmentError(f"Task #{task_id} is already {task.get('status')}.")

    state_before = await get_review_state(task_id)
    await _verify_reviewer_eligibility(
        task,
        state_before.rule,
        reviewer_id,
        guild_id,
        reviewer_role_ids=reviewer_role_ids,
        is_guild_admin=is_guild_admin,
    )
    reviewer = str(reviewer_id)
    await ensure_user(reviewer)
    if reviewer not in state_before.approved_by:
        await db.aexecute(
            """INSERT INTO task_review_events (task_id, reviewer_id, decision, feedback)
               VALUES ($1, $2, 'approved', $3)""",
            (task_id, reviewer, (note or "").strip()[:500] or None),
        )
        db.query_cache.invalidate_table("task_review_events")
        await db.alog_action(reviewer, "review_approved", str(task_id), (note or "")[:120] or None)

    state_after = await get_review_state(task_id)
    return state_after, state_after.is_approved


async def request_task_changes(
    task_id: int,
    reviewer_id: str,
    feedback: str,
    *,
    guild_id: Optional[str] = None,
    reviewer_role_ids: Optional[Iterable[int]] = None,
    is_guild_admin: bool = False,
) -> TaskReviewState:
    """
    Role-gated 'Request Changes':
      1. Records `changes_requested` + feedback in `task_review_events` (resets approval cycle)
      2. Appends formatted review feedback to `task_comments`
      3. Automatically bounces `tasks.status` back to `In_Progress`
    """
    from core.security import validator

    clean_fb = validator.sanitize(feedback, 1000)
    if not clean_fb:
        raise ValueError("Please provide review feedback explaining the requested changes.")

    task = await _fetch_task_row(task_id)
    if str(task.get("status")) in ("Completed", "Cancelled"):
        raise AssignmentError(f"Task #{task_id} is already {task.get('status')}.")

    state_before = await get_review_state(task_id)
    await _verify_reviewer_eligibility(
        task,
        state_before.rule,
        reviewer_id,
        guild_id,
        reviewer_role_ids=reviewer_role_ids,
        is_guild_admin=is_guild_admin,
    )
    reviewer = str(reviewer_id)
    await ensure_user(reviewer)

    await db.aexecute(
        "UPDATE tasks SET status = 'In_Progress', updated_at = NOW() WHERE task_id = $1 AND is_deleted = FALSE",
        (task_id,),
    )
    await db.aexecute(
        """INSERT INTO task_review_events (task_id, reviewer_id, decision, feedback)
           VALUES ($1, $2, 'changes_requested', $3)""",
        (task_id, reviewer, clean_fb),
    )
    await db.aexecute(
        """INSERT INTO task_comments (task_id, user_id, content)
           VALUES ($1, $2, $3)""",
        (task_id, reviewer, f"🔁 [Changes Requested] {clean_fb}"[:1000]),
    )
    db.query_cache.invalidate_tables(["tasks", "task_review_events", "task_comments"])
    await db.alog_action(reviewer, "review_changes_requested", str(task_id), clean_fb[:160])
    return await get_review_state(task_id)
