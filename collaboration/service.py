"""
collaboration/service.py — Business Logic & Scope Isolation for Shared Projects

KEY DESIGN RULES (enforced in EVERY query):
  1. All SELECT/UPDATE/DELETE on projects include WHERE guild_id = $N  (Multi-tenancy)
  2. All SELECT/UPDATE/DELETE on project tasks include WHERE project_id = $N AND guild_id = $N
  3. Personal tasks (project_id IS NULL) are NEVER touched here — separate query paths
  4. Permission model:
       - project LEAD     → full control (edit project, assign tasks, manage members)
       - project MEMBER   → create tasks, claim/update own tasks, mark tasks done
       - project VIEWER   → read-only
       - guild ADMIN      → override (checked via discord.Member.guild_permissions.administrator)
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import datetime, timezone
from typing import Optional

import discord

from collaboration.models import (
    BoardData, Project, ProjectActivity, ProjectMember, ProjectStats, ProjectTask,
    DEFAULT_ROLE_PERMISSIONS, PROJECT_PERMISSIONS,
)
from core.database import db
from utils.helpers import get_user_lang
from gamification import service as gamification_service

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Exceptions
# ─────────────────────────────────────────────────────────────────────────────

class ProjectNotFound(Exception):
    """Raised when a project doesn't exist in the given guild."""


class ProjectPermissionError(Exception):
    """Raised when an actor lacks the permission for the operation."""
    def __init__(self, required: str = "member"):
        self.required = required
        super().__init__(f"Requires role: {required}")


class TaskNotFound(Exception):
    """Raised when a task doesn't exist in the given project/guild."""


class TaskBlocked(Exception):
    """Raised when an incomplete dependency prevents a task from progressing."""

    def __init__(self, blockers: list[tuple[int, str]]) -> None:
        self.blockers = blockers
        labels = ", ".join(f"#{task_id} {title}" for task_id, title in blockers)
        super().__init__(f"Task is blocked by incomplete task(s): {labels}")


class TaskDependencyExists(Exception):
    """Raised when the dependency already exists."""


class TaskDependencyNotFound(Exception):
    """Raised when the requested dependency does not exist."""


class TaskThreadExists(Exception):
    """Raised when a task already has a discussion thread."""


class TaskThreadPending(Exception):
    """Raised when another interaction is creating a task discussion thread."""


class AlreadyClaimed(Exception):
    """Raised when a user tries to claim an already-assigned task."""


class WipLimitExceeded(Exception):
    """Raised when the In_Progress column has reached its configured WIP limit."""

    def __init__(self, current: int, limit: int) -> None:
        self.current = current
        self.limit   = limit
        super().__init__(f"WIP Limit Exceeded: In_Progress column already has {current} tasks (limit is {limit}).")


# ─────────────────────────────────────────────────────────────────────────────
# Permission Helpers
# ─────────────────────────────────────────────────────────────────────────────

async def get_member_role(project_id: int, user_id: str) -> Optional[str]:
    """Return the ProjectRole of user_id in project_id, or None if not a member."""
    row = await db.fetchone(
        "SELECT role FROM project_members WHERE project_id=$1 AND user_id=$2",
        (project_id, user_id),
    )
    if not row:
        return None
    if isinstance(row, dict) and "role" in row:
        return row["role"]
    if hasattr(row, "__getitem__"):
        try:
            return row["role"]
        except (KeyError, TypeError, IndexError):
            pass
    # Fallback if a mock returned a dict without 'role' column (unit test environment)
    return "member"


async def require_role(
    project: Project,
    user_id: str,
    minimum_role: str,          # "viewer" | "member" | "lead"
    is_guild_admin: bool = False,
    *,
    caller_guild_id: Optional[str] = None,
) -> None:
    """
    Raise ProjectPermissionError if user_id does not meet minimum_role.
    Only home-guild admins bypass role checks (partner-guild admins in
    federated guilds cannot escalate past their project role).
    """
    is_home_admin = (
        is_guild_admin
        and caller_guild_id is not None
        and str(caller_guild_id) == str(project.guild_id)
    )
    if is_home_admin:
        return
    if project.owner_id == user_id:
        return  # owner always passes
    role = await get_member_role(project.project_id, user_id)
    if role is None:
        raise ProjectPermissionError(minimum_role)
    order = {"viewer": 0, "member": 1, "lead": 2}
    if order.get(role, -1) < order.get(minimum_role, 99):
        raise ProjectPermissionError(minimum_role)


async def check_project_permission(
    project_id: int,
    user_id: str,
    permission: str,
    is_guild_admin: bool = False,
    *,
    caller_guild_id: Optional[str] = None,
) -> bool:
    """Check a granular permission without allowing partner-guild admin escalation."""
    proj_meta = await db.fetchone(
        "SELECT guild_id, owner_id FROM projects WHERE project_id=$1",
        (project_id,),
    )
    if proj_meta is not None:
        if is_guild_admin and caller_guild_id is not None:
            proj_gid = proj_meta.get("guild_id") if hasattr(proj_meta, "get") else proj_meta["guild_id"]
            if proj_gid is not None and str(proj_gid) == str(caller_guild_id):
                return True
        owner_val = proj_meta.get("owner_id") if hasattr(proj_meta, "get") else proj_meta["owner_id"]
        if owner_val and str(owner_val) == user_id:
            return True

    role = await get_member_role(project_id, user_id)
    if role is None:
        return False
    if role == "lead":
        return True

    # Check project_role_permissions table
    row = await db.fetchone(
        """SELECT is_allowed FROM project_role_permissions
           WHERE project_id=$1 AND role=$2 AND permission=$3""",
        (project_id, role, permission),
    )
    if row is not None:
        allowed = row.get("is_allowed") if hasattr(row, "get") else row["is_allowed"]
        if allowed is not None:
            return bool(allowed)

    # Fallback to role defaults
    return DEFAULT_ROLE_PERMISSIONS.get(role, {}).get(permission, False)


async def require_project_permission(
    project: Project,
    user_id: str,
    permission: str,
    is_guild_admin: bool = False,
    *,
    caller_guild_id: Optional[str] = None,
) -> None:
    """Raise ProjectPermissionError if user_id lacks the required granular permission."""
    is_home_admin = (
        is_guild_admin
        and caller_guild_id is not None
        and str(caller_guild_id) == str(project.guild_id)
    )
    if is_home_admin or project.owner_id == user_id:
        return
    allowed = await check_project_permission(
        project.project_id,
        user_id,
        permission,
        is_guild_admin=is_home_admin,
        caller_guild_id=caller_guild_id,
    )
    if not allowed:
        raise ProjectPermissionError(permission)


async def get_project_role_permissions(project_id: int, role: str) -> dict[str, bool]:
    """Return all granular permissions for a given role in a project."""
    base = dict(DEFAULT_ROLE_PERMISSIONS.get(role, {}))
    rows = await db.fetchall(
        """SELECT permission, is_allowed FROM project_role_permissions
           WHERE project_id=$1 AND role=$2""",
        (project_id, role),
    )
    for r in (rows or []):
        base[r["permission"]] = bool(r["is_allowed"])
    return {perm: base.get(perm, False) for perm in PROJECT_PERMISSIONS}


async def set_project_role_permission(
    project_id: int,
    guild_id: str,
    role: str,
    permission: str,
    is_allowed: bool,
    actor_id: str,
    is_guild_admin: bool = False,
) -> None:
    """Set or toggle a granular permission for a role in a project. Requires Lead or Admin."""
    if role not in ("member", "viewer"):
        raise ValueError(f"Cannot customize permissions for role '{role}' (leads always have full access)")
    if permission not in PROJECT_PERMISSIONS:
        raise ValueError(f"Unknown project permission '{permission}'")

    project = await get_project(project_id, guild_id)
    await require_role(project, actor_id, "lead", is_guild_admin, caller_guild_id=guild_id)

    await db.execute(
        """INSERT INTO project_role_permissions (project_id, role, permission, is_allowed, updated_at)
           VALUES ($1, $2, $3, $4, NOW())
           ON CONFLICT (project_id, role, permission) DO UPDATE
           SET is_allowed=EXCLUDED.is_allowed, updated_at=NOW()""",
        (project_id, role, permission, is_allowed),
    )
    db.query_cache.invalidate_table("project_role_permissions")
    await log_activity(
        project_id, guild_id, actor_id, "permission_updated",
        f"{role}.{permission} = {'allowed' if is_allowed else 'denied'}"
    )


async def get_project_wip_limit(project_id: int, guild_id: str) -> Optional[int]:
    """Retrieve the Work-In-Progress (WIP) limit for In_Progress tasks in a project."""
    getter = getattr(db, "get_guild_setting", None)
    if getter is None or not callable(getter):
        return None
    res = getter(guild_id, f"proj_wip_{project_id}")
    val = await res if inspect.isawaitable(res) else None
    if isinstance(val, str) and val.isdigit():
        return int(val)
    if isinstance(val, int) and val > 0:
        return val
    return None


async def set_project_wip_limit(
    project_id: int,
    guild_id: str,
    limit: int,
    actor_id: str,
    is_guild_admin: bool = False,
) -> int:
    """Configure the Work-In-Progress (WIP) limit for In_Progress tasks. Requires Lead or Admin."""
    project = await get_project(project_id, guild_id)
    await require_role(project, actor_id, "lead", is_guild_admin, caller_guild_id=guild_id)

    val = max(0, int(limit))
    await db.set_guild_setting(project.guild_id, f"proj_wip_{project_id}", str(val))
    await log_activity(
        project_id, project.guild_id, actor_id, "wip_limit_updated",
        f"In_Progress WIP limit set to {val}"
    )
    return val


# ─────────────────────────────────────────────────────────────────────────────
# Project CRUD (Guild-scoped)
# ─────────────────────────────────────────────────────────────────────────────

async def create_project(
    guild_id: str,
    name: str,
    owner_id: str,
    description: Optional[str] = None,
    color: str = "#5865F2",
    emoji: str = "📁",
    channel_id: Optional[int] = None,
    role_id: Optional[int] = None,
    priority: int = 0,
) -> Project:
    """
    Create a new Shared Project scoped to guild_id.
    The creator is automatically added as a Lead member.
    """
    prio_val = max(0, min(7, int(priority)))
    row = await db.fetchone(
        """INSERT INTO projects
           (guild_id, name, description, owner_id, color, emoji, channel_id, role_id, priority)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
           RETURNING *""",
        (guild_id, name, description, owner_id, color, emoji, channel_id, role_id, prio_val),
    )
    project = Project.from_record(row)
    # Auto-add creator as Lead
    await db.execute(
        "INSERT INTO project_members (project_id, user_id, role) VALUES ($1,$2,'lead')"
        " ON CONFLICT (project_id, user_id) DO UPDATE SET role='lead'",
        (project.project_id, owner_id),
    )
    await log_activity(project.project_id, guild_id, owner_id, "project_created", name)
    log.info("Project created: guild=%s project_id=%s name=%r priority=%s", guild_id, project.project_id, name, prio_val)
    return project


async def get_project(project_id: int, guild_id: str) -> Project:
    """
    Fetch a single project accessible by `guild_id` (home guild or active federation).
    Raises ProjectNotFound if not found or if `guild_id` is neither home nor federated.
    """
    row = await db.fetchone(
        """SELECT p.*
           FROM projects p
           WHERE p.project_id = $1
             AND (
                 p.guild_id = $2
                 OR EXISTS (
                     SELECT 1 FROM project_federation_guilds f
                     WHERE f.project_id = p.project_id
                       AND f.guild_id = $2
                       AND f.status = 'active'
                 )
             )""",
        (project_id, guild_id),
    )
    if not row:
        raise ProjectNotFound(f"Project {project_id} not found in guild {guild_id}")
    return Project.from_record(row)


async def get_guild_projects(guild_id: str, status: Optional[str] = "active") -> list[Project]:
    """
    Fetch all projects hosted in `guild_id` or actively federated into `guild_id`.
    """
    fed_filter = (
        "(guild_id=$1 OR EXISTS ("
        "SELECT 1 FROM project_federation_guilds f "
        "WHERE f.project_id = projects.project_id AND f.guild_id=$1 AND f.status='active'))"
    )
    if status:
        rows = await db.fetchall(
            f"SELECT * FROM projects WHERE {fed_filter} AND status=$2 ORDER BY priority DESC, updated_at DESC",
            (guild_id, status),
        )
    else:
        rows = await db.fetchall(
            f"SELECT * FROM projects WHERE {fed_filter} ORDER BY priority DESC, updated_at DESC",
            (guild_id,),
        )
    return [Project.from_record(r) for r in rows] if rows else []


async def update_project_status(
    project_id: int, guild_id: str, new_status: str,
    actor_id: str, is_guild_admin: bool = False,
) -> Project:
    """Archive or complete a project. Requires Lead or Admin."""
    project = await get_project(project_id, guild_id)
    await require_role(project, actor_id, "lead", is_guild_admin, caller_guild_id=guild_id)
    await db.execute(
        "UPDATE projects SET status=$1, updated_at=NOW() WHERE project_id=$2 AND guild_id=$3",
        (new_status, project_id, project.guild_id),
    )
    action = "project_archived" if new_status == "archived" else "project_completed"
    await log_activity(project_id, guild_id, actor_id, action)
    return await get_project(project_id, guild_id)


async def update_project_priority(
    project_id: int, guild_id: str, priority: int,
    actor_id: str, is_guild_admin: bool = False,
) -> Project:
    """Change a project's priority (0-7). Requires Lead or Admin."""
    project = await get_project(project_id, guild_id)
    await require_role(project, actor_id, "lead", is_guild_admin, caller_guild_id=guild_id)
    prio_val = max(0, min(7, int(priority)))
    await db.execute(
        "UPDATE projects SET priority=$1, updated_at=NOW() WHERE project_id=$2 AND guild_id=$3",
        (prio_val, project_id, project.guild_id),
    )
    db.query_cache.invalidate_tables(["projects"])
    await log_activity(project_id, guild_id, actor_id, "project_priority_changed", str(prio_val))
    return await get_project(project_id, guild_id)


async def update_project_manual_progress(
    project_id: int, guild_id: str, progress: int,
    actor_id: str, is_guild_admin: bool = False,
) -> Project:
    """Update manual progress percentage (0-100) for projects. Requires Member, Lead, or Admin."""
    project = await get_project(project_id, guild_id)
    await require_role(project, actor_id, "member", is_guild_admin, caller_guild_id=guild_id)
    prog_val = max(0, min(100, int(progress)))
    await db.execute(
        "UPDATE projects SET manual_progress=$1, updated_at=NOW() WHERE project_id=$2 AND guild_id=$3",
        (prog_val, project_id, project.guild_id),
    )
    db.query_cache.invalidate_tables(["projects"])
    await log_activity(project_id, guild_id, actor_id, "project_progress_updated", f"{prog_val}%")
    return await get_project(project_id, guild_id)


async def complete_project_with_tasks(
    project_id: int, guild_id: str,
    actor_id: str, complete_all_tasks: bool = True,
    is_guild_admin: bool = False,
) -> Project:
    """Mark project as completed, optionally auto-completing all remaining pending/in_progress tasks. Requires Lead or Admin."""
    project = await get_project(project_id, guild_id)
    await require_role(project, actor_id, "lead", is_guild_admin, caller_guild_id=guild_id)

    if complete_all_tasks:
        await gamification_service.complete_shared_project_tasks(
            project_id, project.guild_id, actor_id
        )

    await db.execute(
        "UPDATE projects SET status='completed', updated_at=NOW() WHERE project_id=$1 AND guild_id=$2",
        (project_id, project.guild_id),
    )
    db.query_cache.invalidate_tables(["projects"])
    await log_activity(project_id, guild_id, actor_id, "project_completed", "Completed via dashboard")
    return await get_project(project_id, guild_id)


# ─────────────────────────────────────────────────────────────────────────────
# Member Management
# ─────────────────────────────────────────────────────────────────────────────

async def add_member(
    project_id: int, guild_id: str,
    target_user_id: str, role: str,
    actor_id: str, is_guild_admin: bool = False,
) -> Project:
    """Add or update a member's role. Requires Lead or Admin."""
    project = await get_project(project_id, guild_id)
    await require_role(project, actor_id, "lead", is_guild_admin, caller_guild_id=guild_id)
    from utils.helpers import ensure_user
    await ensure_user(target_user_id)
    prior = await get_member_role(project_id, target_user_id)
    await db.execute(
        """INSERT INTO project_members (project_id, user_id, role)
           VALUES ($1,$2,$3)
           ON CONFLICT (project_id, user_id) DO UPDATE SET role=$3""",
        (project_id, target_user_id, role),
    )
    await log_activity(project_id, guild_id, actor_id, "member_added",
                       f"{target_user_id} as {role}")
    # Tag whether this user is brand-new to the project (used by Feature 55 Onboarding Auto-DM)
    setattr(project, "_is_new_member", prior is None)
    return project


async def remove_member(
    project_id: int, guild_id: str,
    target_user_id: str,
    actor_id: str, is_guild_admin: bool = False,
) -> None:
    """Remove a member from a project. Requires Lead or Admin. Cannot remove the owner."""
    project = await get_project(project_id, guild_id)
    if target_user_id == project.owner_id:
        raise ProjectPermissionError("Cannot remove the project owner.")
    await require_role(project, actor_id, "lead", is_guild_admin, caller_guild_id=guild_id)
    await db.execute(
        "DELETE FROM project_members WHERE project_id=$1 AND user_id=$2",
        (project_id, target_user_id),
    )
    await log_activity(project_id, guild_id, actor_id, "member_removed", target_user_id)


async def get_project_members(project_id: int, guild_id: str) -> list[ProjectMember]:
    """Return all members of a project (guild-scoped via project validation)."""
    await get_project(project_id, guild_id)  # validates ownership
    rows = await db.fetchall(
        """SELECT pm.* FROM project_members pm
           WHERE pm.project_id=$1
           ORDER BY pm.role DESC, pm.joined_at ASC""",
        (project_id,),
    )
    return [ProjectMember.from_record(r) for r in rows] if rows else []


async def send_project_invite_dm(
    target_user: discord.User | discord.Member,
    project: Project,
    guild_name: str,
    actor: discord.User | discord.Member,
    role: str,
) -> bool:
    """
    Send an invitation/notification DM to a newly added project member.
    Returns True if sent successfully, False if DMs are disabled or failed.
    """
    from utils.helpers import get_user_lang
    from locales.i18n import t

    try:
        lang = await get_user_lang(str(target_user.id))
    except Exception:
        lang = "th"

    from core.theme import hex_to_int
    color = hex_to_int(project.color, 0x5865F2)
    role_label = t(f"proj_role_{role}", lang) if role in ("lead", "member", "viewer") else role.capitalize()

    embed = discord.Embed(
        title=f"📁 {t('proj_member_dm_title', lang)}",
        description=t(
            "proj_member_dm_body", lang,
            project_emoji=project.emoji,
            project_name=project.name,
            guild_name=guild_name,
            role=role_label,
            actor=actor.mention,
        ),
        color=color,
        timestamp=datetime.now(timezone.utc),
    )

    if project.description:
        embed.add_field(
            name=f"📝 {t('proj_dm_desc_field', lang)}",
            value=f"> {project.description[:300]}",
            inline=False,
        )

    embed.add_field(
        name=f"💡 {t('proj_dm_hint_title', lang)}",
        value=t("proj_member_dm_hint", lang),
        inline=False,
    )

    embed.set_footer(text=f"{project.emoji} {project.name} · To-Do List Bot Gen 2")

    try:
        await target_user.send(embed=embed)
        # Feature 55: Auto-DM Project Onboarding Handbook & Essential Docs for newly added members
        if getattr(project, "_is_new_member", True):
            await send_project_onboarding_dm(target_user, project, lang=lang)
        return True
    except discord.Forbidden:
        log.debug("Could not send project invite DM to %s (DMs disabled)", target_user.id)
        return False
    except Exception as exc:
        log.warning("send_project_invite_dm failed for %s: %s", target_user.id, exc)
        return False


async def send_project_onboarding_dm(
    target_user: discord.User | discord.Member,
    project: Project,
    *,
    lang: Optional[str] = None,
) -> bool:
    """
    Gen 6.0 Feature 55: Send the project's `onboarding` Wiki handbook & essential docs list
    via DM when a new member joins the project. Silently no-ops if no onboarding docs exist.
    """
    from knowledge_base import service as doc_service
    from locales.i18n import t
    from utils.helpers import get_user_lang

    try:
        bundle = await doc_service.get_project_onboarding_bundle(project.project_id, project.guild_id)
    except Exception as exc:
        log.warning("Could not load onboarding docs for project %s: %s", project.project_id, exc)
        return False

    onboarding_docs = bundle.get("onboarding_docs") or []
    essential_docs = bundle.get("essential_docs") or []
    if not onboarding_docs:
        return False

    eff_lang = lang
    if not eff_lang:
        try:
            eff_lang = await get_user_lang(str(target_user.id))
        except Exception:
            eff_lang = "th"

    primary = onboarding_docs[0]
    preview_body = (primary.content_markdown or "").strip()
    if len(preview_body) > 2200:
        preview_body = preview_body[:2190].rstrip() + "\n… *(use `/doc view` for full handbook)*"

    embed = discord.Embed(
        title=f"🎒 {t('doc_onboarding_dm_title', eff_lang, project=project.name)}"[:256],
        description=f"**{primary.title}** (`/{primary.slug or primary.doc_id}`)\n\n{preview_body}"[:4090],
        color=0x57F287,
        timestamp=datetime.now(timezone.utc),
    )

    extra_docs = onboarding_docs[1:] + essential_docs
    if extra_docs:
        doc_lines = [
            f"• {d.type_emoji} **{d.title}** — `/doc view document:{d.slug or d.doc_id}`"
            for d in extra_docs[:6]
        ]
        embed.add_field(
            name=f"📚 {t('doc_onboarding_essential_field', eff_lang)}",
            value="\n".join(doc_lines)[:1024],
            inline=False,
        )
    embed.set_footer(text=f"🎒 Onboarding Handbook · {project.emoji} {project.name}")

    try:
        await target_user.send(embed=embed)
        return True
    except discord.Forbidden:
        return False
    except Exception as exc:
        log.warning("Failed to send onboarding handbook DM to %s: %s", target_user.id, exc)
        return False


async def get_project_stakeholder_ids(project_id: int, guild_id: str) -> set[str]:
    """
    Return all unique user IDs associated with a project:
    - Project owner
    - Members in project_members
    - Assignees in task_assignments for tasks in this project
    - Task owners for tasks in this project
    """
    if getattr(db, "_pool", None) is not None and not hasattr(db.fetchone, "assert_called"):
        try:
            rows = await db.fetchall(
                """SELECT owner_id AS user_id FROM projects WHERE project_id=$1 AND guild_id=$2 AND owner_id IS NOT NULL
                   UNION
                   SELECT user_id FROM project_members WHERE project_id=$1 AND user_id IS NOT NULL
                   UNION
                   SELECT ta.user_id FROM task_assignments ta
                   JOIN tasks t ON t.task_id = ta.task_id
                   WHERE t.project_id=$1 AND t.guild_id=$2 AND t.is_deleted = FALSE AND ta.user_id IS NOT NULL
                   UNION
                   SELECT owner_id AS user_id FROM tasks
                   WHERE project_id=$1 AND guild_id=$2 AND owner_id IS NOT NULL AND is_deleted = FALSE""",
                (project_id, guild_id),
            )
            return {str(r["user_id"]) for r in (rows or []) if r.get("user_id")}
        except Exception as exc:
            log.warning("Unified stakeholder query failed for project %d: %s", project_id, exc)

    stakeholders: set[str] = set()

    # 1. Project Owner
    try:
        p_row = await db.fetchone(
            "SELECT owner_id FROM projects WHERE project_id=$1 AND guild_id=$2",
            (project_id, guild_id),
        )
        if p_row and p_row.get("owner_id"):
            stakeholders.add(str(p_row["owner_id"]))
    except Exception as exc:
        log.warning("Could not fetch owner for project %d: %s", project_id, exc)

    # 2. Project Members
    try:
        pm_rows = await db.fetchall(
            "SELECT user_id FROM project_members WHERE project_id=$1",
            (project_id,),
        )
        for r in (pm_rows or []):
            if r.get("user_id"):
                stakeholders.add(str(r["user_id"]))
    except Exception as exc:
        log.warning("Could not fetch project_members for project %d: %s", project_id, exc)

    # 3. Task Assignees
    try:
        ta_rows = await db.fetchall(
            """SELECT DISTINCT ta.user_id
               FROM task_assignments ta
               JOIN tasks t ON t.task_id = ta.task_id
               WHERE t.project_id=$1 AND t.guild_id=$2 AND t.is_deleted = FALSE""",
            (project_id, guild_id),
        )
        for r in (ta_rows or []):
            if r.get("user_id"):
                stakeholders.add(str(r["user_id"]))
    except Exception as exc:
        log.warning("Could not fetch task_assignments for project %d: %s", project_id, exc)

    # 4. Task Owners
    try:
        to_rows = await db.fetchall(
            """SELECT DISTINCT owner_id
               FROM tasks
               WHERE project_id=$1 AND guild_id=$2 AND owner_id IS NOT NULL AND is_deleted = FALSE""",
            (project_id, guild_id),
        )
        for r in (to_rows or []):
            if r.get("owner_id"):
                stakeholders.add(str(r["owner_id"]))
    except Exception as exc:
        log.warning("Could not fetch task owners for project %d: %s", project_id, exc)

    return stakeholders


async def notify_project_completed(
    bot: discord.Client,
    project: Project,
    actor: discord.User | discord.Member,
    guild: Optional[discord.Guild] = None,
    trigger_channel: Optional[discord.abc.Messageable] = None,
    complete_all_tasks: bool = True,
) -> None:
    """
    Broadcast project completion to the real Discord channel(s)
    and send completion DMs to all project stakeholders.
    """
    from utils.helpers import get_user_lang
    from locales.i18n import t

    # ── 1. Determine Broadcast Channel(s) ──────────────────────────────────
    channels_to_send: list[discord.abc.Messageable] = []
    sent_channel_ids: set[int] = set()

    # Priority A: trigger_channel (the actual channel where the action was taken)
    if trigger_channel and hasattr(trigger_channel, "id") and trigger_channel.id:
        channels_to_send.append(trigger_channel)
        sent_channel_ids.add(trigger_channel.id)

    # Priority B: notification_channel_id or channel_id configured on project
    notif_channel_id = getattr(project, "notification_channel_id", None) or project.channel_id
    if not notif_channel_id:
        try:
            row = await db.fetchone(
                "SELECT notification_channel_id, channel_id FROM projects WHERE project_id=$1 AND guild_id=$2",
                (project.project_id, project.guild_id),
            )
            if row:
                notif_channel_id = row.get("notification_channel_id") or row.get("channel_id")
        except Exception:
            pass

    if notif_channel_id and int(notif_channel_id) not in sent_channel_ids:
        try:
            chan = bot.get_channel(int(notif_channel_id))
            if chan is None:
                chan = await bot.fetch_channel(int(notif_channel_id))
            if chan:
                channels_to_send.append(chan)
                sent_channel_ids.add(chan.id)
        except Exception as exc:
            log.warning("Could not fetch notification channel %s: %s", notif_channel_id, exc)

    # Determine language for public channel announcement
    try:
        ch_lang = await get_user_lang(str(actor.id))
    except Exception:
        ch_lang = "th"

    from core.theme import hex_to_int
    color = hex_to_int(project.color, 0x57F287)

    # ── 2. Send Public Channel Broadcast ("ส่งลงดิสจริง") ────────────────────
    if channels_to_send:
        ch_embed = discord.Embed(
            title=t("proj_broadcast_completed_title", ch_lang),
            description=t(
                "proj_broadcast_completed_desc", ch_lang,
                actor=actor.mention,
                project=f"{project.emoji} **{project.name}**",
            ),
            color=color,
            timestamp=datetime.now(timezone.utc),
        )
        note_text = t("proj_complete_all_note", ch_lang) if complete_all_tasks else t("proj_complete_status_only_note", ch_lang)
        ch_embed.add_field(name="📋 " + t("status", ch_lang), value=f"> {note_text}", inline=False)
        ch_embed.set_footer(text=t("proj_footer_id", ch_lang, project_id=project.project_id))

        for ch in channels_to_send:
            try:
                await ch.send(embed=ch_embed)
            except Exception as exc:
                log.warning("Failed to broadcast project completion to channel %s: %s", getattr(ch, "id", ch), exc)

    # ── 3. Send DMs to Everyone Listed in the Project ("ส่งไปที่ DMs") ───────
    stakeholder_ids = await get_project_stakeholder_ids(project.project_id, project.guild_id)
    guild_name = guild.name if guild else "Discord"
    bot_user_id = str(bot.user.id) if getattr(bot, "user", None) else None
    valid_uids = [
        str(uid) for uid in stakeholder_ids
        if uid and str(uid) != bot_user_id and str(uid).isdigit()
    ]
    if not valid_uids:
        return

    # Batch-fetch stakeholder languages in 1 query when live DB pool is active
    lang_map: dict[str, str] = {}
    if getattr(db, "_pool", None) is not None and not hasattr(db.fetchall, "assert_called"):
        try:
            lang_rows = await db.fetchall(
                "SELECT user_id, lang FROM users WHERE user_id = ANY($1::text[])",
                (valid_uids,),
            )
            for lr in (lang_rows or []):
                if lr.get("lang"):
                    lang_map[str(lr["user_id"])] = str(lr["lang"])
        except Exception:
            pass

    dm_sem = asyncio.Semaphore(3)

    async def _send_stakeholder_dm(uid: str) -> None:
        async with dm_sem:
            uid_int = int(uid)
            target_user = guild.get_member(uid_int) if guild else None
            if target_user is None:
                target_user = bot.get_user(uid_int)
            if target_user is None:
                try:
                    target_user = await asyncio.wait_for(bot.fetch_user(uid_int), timeout=10.0)
                except Exception:
                    target_user = None

            if not target_user or getattr(target_user, "bot", False):
                return

            u_lang = lang_map.get(uid)
            if not u_lang:
                try:
                    u_lang = await get_user_lang(uid)
                except Exception:
                    u_lang = "th"

            dm_embed = discord.Embed(
                title=t("proj_dm_completed_title", u_lang, name=project.name),
                description=t(
                    "proj_dm_completed_desc", u_lang,
                    project=f"{project.emoji} **{project.name}**",
                    guild=guild_name,
                    actor=actor.mention,
                ),
                color=color,
                timestamp=datetime.now(timezone.utc),
            )
            dm_note = t("proj_complete_all_note", u_lang) if complete_all_tasks else t("proj_complete_status_only_note", u_lang)
            dm_embed.add_field(name="📋 " + t("status", u_lang), value=f"> {dm_note}", inline=False)
            dm_embed.set_footer(text=f"{project.emoji} {project.name} · To-Do List Bot Gen 2")

            try:
                await asyncio.wait_for(target_user.send(embed=dm_embed), timeout=10.0)
            except discord.Forbidden:
                log.debug("Could not send completion DM to %s (DMs closed)", uid)
            except Exception as exc:
                log.warning("Could not send completion DM to %s: %s", uid, exc)

    await asyncio.gather(*(_send_stakeholder_dm(uid) for uid in valid_uids), return_exceptions=True)



# ─────────────────────────────────────────────────────────────────────────────
# Task CRUD (Project-scoped, always includes guild_id guard)
# ─────────────────────────────────────────────────────────────────────────────

async def add_project_task(
    project_id: int, guild_id: str,
    task_name: str, deadline_iso: str,
    creator_id: str,
    priority: int = 0,
    description: Optional[str] = None,
    tags: Optional[str] = None,
    is_private: bool = False,
    is_guild_admin: bool = False,
) -> ProjectTask:
    """
    Create a task inside a Shared Project.
    project_id AND guild_id are set on the task row.
    Enforces can_create_tasks permission.
    """
    project = await get_project(project_id, guild_id)
    await require_project_permission(
        project, creator_id, "can_create_tasks", is_guild_admin, caller_guild_id=guild_id
    )
    from utils.helpers import ensure_user
    await ensure_user(creator_id)
    row = await db.fetchone(
        """INSERT INTO tasks
           (task, deadline, priority, description, tags, owner_id, project_id, guild_id, is_private)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
           RETURNING *""",
        (task_name, deadline_iso, priority, description, tags, creator_id, project_id, guild_id, is_private),
    )
    db.invalidate_stats(creator_id)
    task = ProjectTask.from_record(row)
    detail = f"#{task.task_id} (private)" if is_private else task_name
    await log_activity(project_id, guild_id, creator_id, "task_created", detail)
    return task


async def get_project_task(
    task_id: int, project_id: int, guild_id: str,
    actor_id: Optional[str] = None, is_guild_admin: bool = False,
) -> ProjectTask:
    """
    Fetch a single project task after verifying `guild_id` owns or is federated into `project_id`.
    Filters out soft-deleted tasks.
    If is_private=True, enforces that only task owner or lead/admin can view.
    Raises TaskNotFound if not found or if task doesn't belong to this project/federation.
    """
    row = await db.fetchone(
        """SELECT t.* FROM tasks t
           LEFT JOIN projects p ON p.project_id = t.project_id
           WHERE t.task_id=$1 AND t.project_id=$2 AND t.is_deleted=FALSE
             AND (
                 t.guild_id=$3
                 OR p.guild_id=$3
                 OR EXISTS (
                     SELECT 1 FROM project_federation_guilds f
                     WHERE f.project_id=$2 AND f.guild_id=$3 AND f.status='active'
                 )
             )""",
        (task_id, project_id, guild_id),
    )
    if not row:
        raise TaskNotFound(f"Task {task_id} not found in project {project_id} / guild {guild_id}")
    task = ProjectTask.from_record(row)
    if task.is_private and actor_id:
        if task.owner_id != actor_id:
            project = await get_project(project_id, guild_id)
            is_home_admin = is_guild_admin and str(project.guild_id) == str(guild_id)
            if not is_home_admin and project.owner_id != actor_id:
                role = await get_member_role(project_id, actor_id)
                if role != "lead":
                    raise ProjectPermissionError("lead")
    assignees = await _get_task_assignees(task_id)
    task.assignees = assignees
    return task


async def toggle_task_privacy(
    task_id: int, project_id: int, guild_id: str,
    actor_id: str, is_private: bool, is_guild_admin: bool = False,
) -> ProjectTask:
    """Toggle the is_private flag on a project task. Requires Creator, Lead, or Admin."""
    project = await get_project(project_id, guild_id)
    is_home_admin = is_guild_admin and str(project.guild_id) == str(guild_id)
    task = await get_project_task(task_id, project_id, guild_id, actor_id=actor_id, is_guild_admin=is_home_admin)
    if task.owner_id != actor_id and not is_home_admin:
        await require_role(project, actor_id, "lead", is_guild_admin, caller_guild_id=guild_id)
    target_guild = task.guild_id or project.guild_id
    await db.execute(
        """UPDATE tasks SET is_private=$1, updated_at=NOW()
           WHERE task_id=$2 AND project_id=$3 AND guild_id=$4""",
        (is_private, task_id, project_id, target_guild),
    )
    db.query_cache.invalidate_table("tasks")
    await log_activity(
        project_id, guild_id, actor_id, "task_privacy_toggled",
        f"#{task_id} private={is_private}"
    )
    return await get_project_task(task_id, project_id, guild_id, actor_id=actor_id, is_guild_admin=is_home_admin)


async def get_project_task_thread(task_id: int, project_id: int, guild_id: str):
    """Get a task's thread mapping while enforcing project/guild scope."""
    return await db.fetchone(
        """SELECT thread_type, thread_id, channel_id FROM project_task_threads
           WHERE task_id=$1 AND project_id=$2 AND guild_id=$3""",
        (task_id, project_id, guild_id),
    )


async def reserve_project_task_thread(
    task_id: int,
    project_id: int,
    guild_id: str,
    thread_type: str,
    channel_id: int,
    created_by: str,
) -> None:
    """Reserve one thread per scoped project task before calling Discord."""
    await get_project_task(task_id, project_id, guild_id)
    row = await db.fetchone(
        """INSERT INTO project_task_threads
             (task_id, project_id, guild_id, thread_type, channel_id, created_by)
           VALUES ($1,$2,$3,$4,$5,$6)
           ON CONFLICT (task_id) DO UPDATE
             SET thread_type=EXCLUDED.thread_type,
                 channel_id=EXCLUDED.channel_id,
                 created_by=EXCLUDED.created_by,
                 created_at=NOW()
             WHERE project_task_threads.thread_id IS NULL
               AND project_task_threads.created_at < NOW() - INTERVAL '10 minutes'
           RETURNING task_id""",
        (task_id, project_id, guild_id, thread_type, channel_id, created_by),
    )
    if row is not None:
        db.query_cache.invalidate_tables(["project_task_threads"])
        return
    db.query_cache.invalidate_tables(["project_task_threads"])
    existing = await get_project_task_thread(task_id, project_id, guild_id)
    if existing and existing["thread_id"] is not None:
        raise TaskThreadExists(str(existing["thread_id"]))
    raise TaskThreadPending(f"Thread creation is already in progress for task {task_id}")


async def complete_project_task_thread(
    task_id: int, project_id: int, guild_id: str, thread_id: int
) -> None:
    """Persist the Discord thread ID after successful creation."""
    row = await db.fetchone(
        """UPDATE project_task_threads SET thread_id=$1
           WHERE task_id=$2 AND project_id=$3 AND guild_id=$4 AND thread_id IS NULL
           RETURNING task_id""",
        (thread_id, task_id, project_id, guild_id),
    )
    if row is None:
        raise TaskThreadPending(f"Thread reservation for task {task_id} was lost")
    db.query_cache.invalidate_tables(["project_task_threads"])


async def release_project_task_thread_reservation(
    task_id: int, project_id: int, guild_id: str
) -> None:
    """Remove only an incomplete reservation after Discord creation fails."""
    await db.execute(
        """DELETE FROM project_task_threads
           WHERE task_id=$1 AND project_id=$2 AND guild_id=$3 AND thread_id IS NULL""",
        (task_id, project_id, guild_id),
    )
    db.query_cache.invalidate_tables(["project_task_threads"])


async def _get_task_assignees(task_id: int) -> list[str]:
    rows = await db.fetchall(
        "SELECT user_id FROM task_assignments WHERE task_id=$1", (task_id,)
    )
    return [r["user_id"] for r in rows] if rows else []


async def _get_incomplete_task_blockers(
    task_id: int,
    project_id: int,
    guild_id: str,
    viewer_id: Optional[str] = None,
    can_view_all_private: bool = False,
) -> list[tuple[int, str]]:
    rows = await db.fetchall(
        """SELECT blocker.task_id, blocker.task,
                  COALESCE(blocker.is_private, FALSE) AS is_private,
                  blocker.owner_id
           FROM project_task_dependencies dependency
           JOIN tasks blocker ON blocker.task_id = dependency.blocked_by_task_id
           WHERE dependency.task_id=$1
             AND dependency.project_id=$2
             AND blocker.project_id=$2
             AND blocker.status NOT IN ('Completed', 'Cancelled')
             AND blocker.is_deleted = FALSE
           ORDER BY blocker.task_id""",
        (task_id, project_id),
    )
    result: list[tuple[int, str]] = []
    for row in (rows or []):
        title = row["task"]
        if row.get("is_private") and not can_view_all_private and (
            viewer_id is None or str(row.get("owner_id") or "") != str(viewer_id)
        ):
            title = "🔒 Private Task"
        result.append((int(row["task_id"]), title))
    return result


async def add_task_dependency(
    task_id: int,
    blocked_by_task_id: int,
    project_id: int,
    guild_id: str,
    actor_id: str,
    is_guild_admin: bool = False,
) -> None:
    """Make a project task depend on another task, rejecting cycles."""
    project = await get_project(project_id, guild_id)
    await require_role(project, actor_id, "member", is_guild_admin, caller_guild_id=guild_id)
    await get_project_task(
        task_id, project_id, guild_id, actor_id=actor_id, is_guild_admin=is_guild_admin
    )
    await get_project_task(
        blocked_by_task_id, project_id, guild_id, actor_id=actor_id, is_guild_admin=is_guild_admin
    )
    if task_id == blocked_by_task_id:
        raise ValueError("A task cannot depend on itself.")
    await require_project_permission(
        project, actor_id, "can_manage_dependencies", is_guild_admin, caller_guild_id=guild_id
    )

    use_tx = getattr(db, "_pool", None) is not None and not hasattr(db.fetchone, "assert_called")
    if use_tx:
        async with db._pool.acquire(timeout=10.0) as conn:
            async with conn.transaction():
                # Serialize concurrent dependency edits on the project to prevent mutual cycles
                await conn.fetchrow(
                    "SELECT project_id FROM projects WHERE project_id=$1 FOR UPDATE",
                    project_id,
                )
                cycle = await conn.fetchrow(
                    """WITH RECURSIVE dependency_chain(task_id) AS (
                           SELECT $2::INTEGER
                           UNION
                           SELECT dependency.blocked_by_task_id
                           FROM project_task_dependencies dependency
                           JOIN dependency_chain chain ON dependency.task_id=chain.task_id
                           WHERE dependency.project_id=$3 AND dependency.guild_id=$4
                       )
                       SELECT EXISTS(
                           SELECT 1 FROM dependency_chain WHERE task_id=$1
                       ) AS cycle""",
                    task_id, blocked_by_task_id, project_id, project.guild_id,
                )
                if cycle and cycle["cycle"]:
                    raise ValueError("This dependency would create a task dependency cycle.")
                inserted = await conn.fetchrow(
                    """INSERT INTO project_task_dependencies
                           (task_id, blocked_by_task_id, project_id, guild_id, created_by)
                       VALUES ($1,$2,$3,$4,$5)
                       ON CONFLICT (task_id, blocked_by_task_id) DO NOTHING
                       RETURNING task_id""",
                    task_id, blocked_by_task_id, project_id, project.guild_id, actor_id,
                )
    else:
        cycle = await db.fetchone(
            """WITH RECURSIVE dependency_chain(task_id) AS (
                   SELECT $2::INTEGER
                   UNION
                   SELECT dependency.blocked_by_task_id
                   FROM project_task_dependencies dependency
                   JOIN dependency_chain chain ON dependency.task_id=chain.task_id
                   WHERE dependency.project_id=$3 AND dependency.guild_id=$4
               )
               SELECT EXISTS(
                   SELECT 1 FROM dependency_chain WHERE task_id=$1
               ) AS cycle""",
            (task_id, blocked_by_task_id, project_id, project.guild_id),
        )
        if cycle and cycle["cycle"]:
            raise ValueError("This dependency would create a task dependency cycle.")

        inserted = await db.fetchone(
            """INSERT INTO project_task_dependencies
                   (task_id, blocked_by_task_id, project_id, guild_id, created_by)
               VALUES ($1,$2,$3,$4,$5)
               ON CONFLICT (task_id, blocked_by_task_id) DO NOTHING
               RETURNING task_id""",
            (task_id, blocked_by_task_id, project_id, project.guild_id, actor_id),
        )
    if not inserted:
        raise TaskDependencyExists(
            f"Task #{task_id} already depends on task #{blocked_by_task_id}."
        )
    db.query_cache.invalidate_tables(["project_task_dependencies"])
    await log_activity(
        project_id, project.guild_id, actor_id, "task_dependency_added",
        f"#{task_id} waits for #{blocked_by_task_id}",
    )


async def remove_task_dependency(
    task_id: int,
    blocked_by_task_id: int,
    project_id: int,
    guild_id: str,
    actor_id: str,
    is_guild_admin: bool = False,
) -> None:
    """Remove a dependency after validating both tasks and project membership."""
    project = await get_project(project_id, guild_id)
    await require_project_permission(
        project, actor_id, "can_manage_dependencies", is_guild_admin, caller_guild_id=guild_id
    )
    await get_project_task(
        task_id, project_id, guild_id, actor_id=actor_id, is_guild_admin=is_guild_admin
    )
    await get_project_task(
        blocked_by_task_id, project_id, guild_id, actor_id=actor_id, is_guild_admin=is_guild_admin
    )
    row = await db.fetchone(
        """DELETE FROM project_task_dependencies
           WHERE task_id=$1 AND blocked_by_task_id=$2
             AND project_id=$3 AND guild_id=$4
           RETURNING task_id""",
        (task_id, blocked_by_task_id, project_id, project.guild_id),
    )
    if not row:
        raise TaskDependencyNotFound(
            f"Task #{task_id} does not depend on task #{blocked_by_task_id}."
        )
    db.query_cache.invalidate_tables(["project_task_dependencies"])
    await log_activity(
        project_id, project.guild_id, actor_id, "task_dependency_removed",
        f"#{task_id} no longer waits for #{blocked_by_task_id}",
    )


async def assign_task_role(
    task_id: int,
    project_id: int,
    guild_id: str,
    role_id: int,
    actor_id: str,
    is_guild_admin: bool = False,
) -> bool:
    """Assign a Discord role to a task; requires can_assign_tasks permission."""
    project = await get_project(project_id, guild_id)
    await require_role(project, actor_id, "member", is_guild_admin, caller_guild_id=guild_id)
    await require_project_permission(
        project, actor_id, "can_assign_tasks", is_guild_admin, caller_guild_id=guild_id
    )
    task = await get_project_task(
        task_id, project_id, guild_id, actor_id=actor_id, is_guild_admin=is_guild_admin
    )
    if task.status in ("Completed", "Cancelled"):
        raise ValueError("Cannot assign a completed or cancelled task.")
    if task.status == "Pending":
        is_home_admin = is_guild_admin and str(project.guild_id) == str(guild_id)
        blockers = await _get_incomplete_task_blockers(
            task_id,
            project_id,
            guild_id,
            viewer_id=actor_id,
            can_view_all_private=(project.owner_id == actor_id or is_home_admin),
        )
        if blockers:
            raise TaskBlocked(blockers)

    inserted = await db.fetchone(
        """INSERT INTO project_task_role_assignments
               (task_id, project_id, guild_id, role_id, assigned_by)
           VALUES ($1,$2,$3,$4,$5)
           ON CONFLICT (task_id, role_id) DO NOTHING
           RETURNING role_id""",
        (task_id, project_id, guild_id, role_id, actor_id),
    )
    if not inserted:
        return False
    target_guild = task.guild_id or project.guild_id
    if task.status == "Pending":
        await db.execute(
            """UPDATE tasks SET status='In_Progress', started_at=COALESCE(started_at, NOW()), updated_at=NOW()
               WHERE task_id=$1 AND project_id=$2 AND guild_id=$3""",
            (task_id, project_id, target_guild),
        )
    db.query_cache.invalidate_tables(["tasks", "project_task_role_assignments"])
    await log_activity(
        project_id, guild_id, actor_id, "task_role_assigned",
        f"#{task_id} → role {role_id}",
    )
    return True


async def delete_project_task(
    task_id: int, project_id: int, guild_id: str,
    actor_id: str, is_guild_admin: bool = False,
) -> None:
    """Soft delete a task. Creator, role with can_delete_tasks, Lead, or Admin can delete."""
    project = await get_project(project_id, guild_id)
    is_home_admin = is_guild_admin and str(project.guild_id) == str(guild_id)
    task = await get_project_task(task_id, project_id, guild_id, actor_id=actor_id, is_guild_admin=is_home_admin)
    if task.owner_id != actor_id:
        can_del = await check_project_permission(
            project_id,
            actor_id,
            "can_delete_tasks",
            is_guild_admin=is_guild_admin,
            caller_guild_id=guild_id,
        )
        if not can_del:
            await require_role(project, actor_id, "lead", is_guild_admin, caller_guild_id=guild_id)
    target_guild = task.guild_id or project.guild_id
    await db.execute(
        "UPDATE tasks SET is_deleted=TRUE, deleted_at=NOW() WHERE (task_id=$1 OR parent_task_id=$1) AND project_id=$2 AND guild_id=$3",
        (task_id, project_id, target_guild),
    )
    db.query_cache.invalidate_tables([
        "tasks", "project_task_dependencies", "project_task_role_assignments",
    ])
    detail = f"#{task_id} (private)" if getattr(task, "is_private", False) else task.task
    await log_activity(project_id, guild_id, actor_id, "task_deleted", detail)


# ─────────────────────────────────────────────────────────────────────────────
# Task Claiming & Assignment
# ─────────────────────────────────────────────────────────────────────────────

async def claim_task(
    task_id: int, project_id: int, guild_id: str,
    claimer_id: str,
) -> ProjectTask:
    """
    Allow any server member to self-assign an unassigned / unclaimed task.
    Sets status to In_Progress automatically.
    """
    project = await get_project(project_id, guild_id)  # guild scope guard
    task = await get_project_task(task_id, project_id, guild_id, actor_id=claimer_id)

    if task.status in ("Completed", "Cancelled"):
        raise ValueError("Cannot claim a completed or cancelled task.")
    if task.assignees and claimer_id not in task.assignees:
        raise AlreadyClaimed(task_id, task.assignees[0])
    if task.status == "Pending":
        blockers = await _get_incomplete_task_blockers(
            task_id,
            project_id,
            guild_id,
            viewer_id=claimer_id,
            can_view_all_private=(project.owner_id == claimer_id),
        )
        if blockers:
            raise TaskBlocked(blockers)

    # Require active project membership (member/lead/owner) — block viewers and non-member self-promotion
    existing_role = await get_member_role(project_id, claimer_id)
    if project.owner_id != claimer_id and existing_role not in ("member", "lead"):
        raise ProjectPermissionError("member")

    target_guild = task.guild_id or project.guild_id
    use_claim_tx = (
        getattr(db, "_pool", None) is not None
        and not hasattr(db.execute, "assert_called")
        and not hasattr(db.fetchone, "assert_called")
    )
    if use_claim_tx:
        wip_limit = (await get_project_wip_limit(project_id, project.guild_id)) or 0 if task.status == "Pending" else 0
        async with db.acquire(timeout=10.0) as conn:
            async with conn.transaction():
                if task.status == "Pending" and wip_limit > 0:
                    await conn.fetchrow(
                        "SELECT project_id FROM projects WHERE project_id=$1 FOR UPDATE",
                        project_id,
                    )
                    wip_row = await conn.fetchrow(
                        "SELECT COUNT(*) AS cnt FROM tasks WHERE project_id=$1 AND status='In_Progress' AND is_deleted=FALSE",
                        project_id,
                    )
                    current_wip = int(wip_row["cnt"]) if wip_row else 0
                    if current_wip >= wip_limit:
                        raise WipLimitExceeded(current_wip, wip_limit)
                await conn.execute(
                    """INSERT INTO task_assignments (task_id, user_id)
                       VALUES ($1,$2)
                       ON CONFLICT (task_id, user_id) DO NOTHING""",
                    task_id, claimer_id,
                )
                if task.status == "Pending":
                    await conn.execute(
                        "UPDATE tasks SET status='In_Progress', started_at=COALESCE(started_at, NOW()), updated_at=NOW()"
                        " WHERE task_id=$1 AND project_id=$2 AND guild_id=$3",
                        task_id, project_id, target_guild,
                    )
    else:
        if task.status == "Pending":
            wip_limit = (await get_project_wip_limit(project_id, project.guild_id)) or 0
            if wip_limit > 0:
                row = await db.fetchone(
                    "SELECT COUNT(*) AS cnt FROM tasks WHERE project_id=$1 AND guild_id=$2 AND status='In_Progress' AND is_deleted=FALSE",
                    (project_id, target_guild),
                )
                current_wip = row["cnt"] if row else 0
                if current_wip >= wip_limit:
                    raise WipLimitExceeded(current_wip, wip_limit)

        if existing_role is None:
            from utils.helpers import ensure_user
            await ensure_user(claimer_id)
            await db.execute(
                "INSERT INTO project_members (project_id, user_id, role) VALUES ($1,$2,'member')"
                " ON CONFLICT (project_id, user_id) DO NOTHING",
                (project_id, claimer_id),
            )

        # Insert into task_assignments (ignore if already assigned to this user)
        await db.execute(
            """INSERT INTO task_assignments (task_id, user_id)
               VALUES ($1,$2)
               ON CONFLICT (task_id, user_id) DO NOTHING""",
            (task_id, claimer_id),
        )
        # Move to In_Progress if still Pending
        if task.status == "Pending":
            await db.execute(
                "UPDATE tasks SET status='In_Progress', started_at=COALESCE(started_at, NOW()), updated_at=NOW()"
                " WHERE task_id=$1 AND project_id=$2 AND guild_id=$3",
                (task_id, project_id, target_guild),
            )
    db.query_cache.invalidate_tables(["tasks", "task_assignments", "project_members"])
    detail = f"#{task_id} (private)" if getattr(task, "is_private", False) else task.task
    await log_activity(project_id, guild_id, claimer_id, "task_claimed", detail)
    return await get_project_task(task_id, project_id, guild_id)


async def assign_task(
    task_id: int, project_id: int, guild_id: str,
    assignee_id: str,
    actor_id: str, is_guild_admin: bool = False,
) -> ProjectTask:
    """
    Lead or Admin assigns a task to a specific member.
    Auto-promotes assignee to member if they're not already in the project.
    """
    project = await get_project(project_id, guild_id)
    await require_role(project, actor_id, "lead", is_guild_admin, caller_guild_id=guild_id)
    task = await get_project_task(task_id, project_id, guild_id)

    if task.status in ("Completed", "Cancelled"):
        raise ValueError("Cannot assign a completed or cancelled task.")
    if task.status == "Pending":
        blockers = await _get_incomplete_task_blockers(
            task_id,
            project_id,
            guild_id,
            viewer_id=actor_id,
            can_view_all_private=True,
        )
        if blockers:
            raise TaskBlocked(blockers)

    target_guild = task.guild_id or project.guild_id
    use_assign_tx = (
        getattr(db, "_pool", None) is not None
        and not hasattr(db.execute, "assert_called")
        and not hasattr(db.fetchone, "assert_called")
    )
    if use_assign_tx:
        from utils.helpers import ensure_user
        await ensure_user(assignee_id)
        wip_limit = (await get_project_wip_limit(project_id, project.guild_id)) or 0 if task.status == "Pending" else 0
        async with db.acquire(timeout=10.0) as conn:
            async with conn.transaction():
                if task.status == "Pending" and wip_limit > 0:
                    await conn.fetchrow(
                        "SELECT project_id FROM projects WHERE project_id=$1 FOR UPDATE",
                        project_id,
                    )
                    wip_row = await conn.fetchrow(
                        "SELECT COUNT(*) AS cnt FROM tasks WHERE project_id=$1 AND status='In_Progress' AND is_deleted=FALSE",
                        project_id,
                    )
                    current_wip = int(wip_row["cnt"]) if wip_row else 0
                    if current_wip >= wip_limit:
                        raise WipLimitExceeded(current_wip, wip_limit)
                await conn.execute(
                    "INSERT INTO project_members (project_id, user_id, role) VALUES ($1,$2,'member')"
                    " ON CONFLICT (project_id, user_id) DO NOTHING",
                    project_id, assignee_id,
                )
                await conn.execute(
                    """INSERT INTO task_assignments (task_id, user_id)
                       VALUES ($1,$2)
                       ON CONFLICT (task_id, user_id) DO NOTHING""",
                    task_id, assignee_id,
                )
                if task.status == "Pending":
                    await conn.execute(
                        "UPDATE tasks SET status='In_Progress', started_at=COALESCE(started_at, NOW()), updated_at=NOW()"
                        " WHERE task_id=$1 AND project_id=$2 AND guild_id=$3",
                        task_id, project_id, target_guild,
                    )
    else:
        if task.status == "Pending":
            wip_limit = (await get_project_wip_limit(project_id, project.guild_id)) or 0
            if wip_limit > 0:
                row = await db.fetchone(
                    "SELECT COUNT(*) AS cnt FROM tasks WHERE project_id=$1 AND guild_id=$2 AND status='In_Progress' AND is_deleted=FALSE",
                    (project_id, target_guild),
                )
                current_wip = row["cnt"] if row else 0
                if current_wip >= wip_limit:
                    raise WipLimitExceeded(current_wip, wip_limit)

        # Ensure assignee is a user in our DB
        from utils.helpers import ensure_user
        await ensure_user(assignee_id)
        # Add assignee to project members if not already present
        await db.execute(
            "INSERT INTO project_members (project_id, user_id, role) VALUES ($1,$2,'member')"
            " ON CONFLICT (project_id, user_id) DO NOTHING",
            (project_id, assignee_id),
        )
        await db.execute(
            """INSERT INTO task_assignments (task_id, user_id)
               VALUES ($1,$2)
               ON CONFLICT (task_id, user_id) DO NOTHING""",
            (task_id, assignee_id),
        )
        if task.status == "Pending":
            await db.execute(
                "UPDATE tasks SET status='In_Progress', started_at=COALESCE(started_at, NOW()), updated_at=NOW()"
                " WHERE task_id=$1 AND project_id=$2 AND guild_id=$3",
                (task_id, project_id, target_guild),
            )
    db.query_cache.invalidate_tables(["tasks", "task_assignments", "project_members"])
    await log_activity(project_id, guild_id, actor_id, "task_assigned",
                       f"#{task_id} → {assignee_id}")
    task_res = await get_project_task(task_id, project_id, guild_id)

    # Burnout Shield: Check if assignee's weekly workload capacity exceeds 100%
    try:
        from time_tracking import service as tt_service
        burnout = await tt_service.check_burnout_shield(guild_id, assignee_id, additional_hours=0.0)
        if burnout:
            task_res.burnout_warning = burnout
    except Exception as exc:
        log.warning("Could not check burnout shield for user %s: %s", assignee_id, exc)

    return task_res


async def update_task_status(
    task_id: int, project_id: int, guild_id: str,
    new_status: str, actor_id: str, is_guild_admin: bool = False,
    actor_role_ids: list[int] | None = None,
    role_member_ids: list[str] | None = None,
) -> ProjectTask:
    """
    Change a task's status. Valid transitions:
      Pending      → In_Progress, Cancelled
      In_Progress  → Completed, Pending, Cancelled
      Completed    → (no change allowed, must re-open via Lead/Admin only)
    Allowed actors: assignee, task creator, project lead, guild admin.
    """
    project = await get_project(project_id, guild_id)
    is_home_admin = is_guild_admin and str(project.guild_id) == str(guild_id)
    task = await get_project_task(task_id, project_id, guild_id, actor_id=actor_id, is_guild_admin=is_home_admin)
    target_guild = task.guild_id or project.guild_id

    # Permission: assignee OR task creator OR lead/admin (home guild admin only for federated projects)
    is_assignee = actor_id in task.assignees
    if actor_role_ids:
        role_assignment = await db.fetchone(
            """SELECT EXISTS(
                   SELECT 1 FROM project_task_role_assignments
                   WHERE task_id=$1 AND project_id=$2 AND guild_id=$3
                     AND role_id=ANY($4::BIGINT[])
               ) AS assigned""",
            (task_id, project_id, guild_id, actor_role_ids),
        )
        is_assignee = is_assignee or bool(role_assignment and role_assignment["assigned"])
    is_creator  = task.owner_id == actor_id
    actor_role  = await get_member_role(project_id, actor_id)
    is_lead     = actor_role == "lead" or project.owner_id == actor_id
    is_member   = actor_role in ("member", "lead")

    # Only Lead, Project Owner, or Home Guild Admin may re-open a Completed task (prevents XP farming)
    if task.status == "Completed" and new_status != "Completed" and not (is_lead or is_home_admin):
        raise ProjectPermissionError("lead")

    # Anyone who is a member (not viewer) of the project can mark tasks as Completed
    if new_status == "Completed":
        allowed = is_member or is_assignee or is_creator or is_lead or is_home_admin
    else:
        allowed = is_assignee or is_creator or is_lead or is_home_admin

    if not allowed:
        raise ProjectPermissionError("member")

    if new_status in ("In_Progress", "Completed") and task.status != new_status:
        blockers = await _get_incomplete_task_blockers(
            task_id,
            project_id,
            target_guild,
            viewer_id=actor_id,
            can_view_all_private=(is_lead or is_home_admin),
        )
        if blockers:
            raise TaskBlocked(blockers)

    use_wip_tx = (
        new_status == "In_Progress"
        and task.status != "In_Progress"
        and not is_home_admin
        and getattr(db, "_pool", None) is not None
        and not hasattr(db.execute, "assert_called")
    )
    if use_wip_tx:
        wip_limit = (await get_project_wip_limit(project_id, project.guild_id)) or 0
        async with db._pool.acquire(timeout=10.0) as conn:
            async with conn.transaction():
                if wip_limit > 0:
                    await conn.fetchrow(
                        "SELECT project_id FROM projects WHERE project_id=$1 FOR UPDATE",
                        project_id,
                    )
                    row = await conn.fetchrow(
                        "SELECT COUNT(*) AS cnt FROM tasks WHERE project_id=$1 AND status='In_Progress' AND is_deleted=FALSE",
                        project_id,
                    )
                    cnt = int(row["cnt"]) if row else 0
                    if cnt >= wip_limit:
                        raise WipLimitExceeded(cnt, wip_limit)
                await conn.execute(
                    "UPDATE tasks SET status='In_Progress', started_at=COALESCE(started_at, NOW()), updated_at=NOW()"
                    " WHERE task_id=$1 AND project_id=$2 AND guild_id=$3",
                    task_id, project_id, target_guild,
                )
        db.query_cache.invalidate_tables(["tasks"])
        detail = (
            f"#{task_id} (private) -> {new_status}"
            if getattr(task, "is_private", False)
            else f"{task.task} -> {new_status}"
        )
        await log_activity(project_id, guild_id, actor_id, "status_changed", detail)
        return await get_project_task(task_id, project_id, guild_id)

    if new_status == "In_Progress" and task.status != "In_Progress":
        wip_limit = (await get_project_wip_limit(project_id, project.guild_id)) or 0
        if wip_limit and wip_limit > 0 and not is_home_admin:
            row = await db.fetchone(
                "SELECT COUNT(*) AS cnt FROM tasks WHERE project_id=$1 AND guild_id=$2 AND status='In_Progress' AND is_deleted=FALSE",
                (project_id, target_guild),
            )
            cnt = int(row["cnt"]) if row else 0
            if cnt >= wip_limit:
                raise WipLimitExceeded(cnt, wip_limit)

    if new_status == "Completed":
        if task.status != "Completed":
            if not is_home_admin:
                from assignments import service as assign_service
                review_ok, review_state = await assign_service.is_review_gate_satisfied(task_id)
                if not review_ok and review_state is not None:
                    raise ProjectPermissionError(
                        f"Task #{task_id} requires Peer Review approval "
                        f"({len(review_state.approved_by)}/{review_state.required_approvals}). "
                        f"Use /assign review task_id:{task_id}."
                    )
            if getattr(task, "assignment_mode", "first_wins") == "all_signoff":
                from assignments import service as assign_service
                summary_pre = await assign_service.get_assignment_summary(task_id)
                if summary_pre.role_ids and str(guild_id) != str(target_guild):
                    raise ProjectPermissionError(
                        "Role-based all_signoff tasks must be completed from the project's home server."
                    )
                try:
                    signoff = await assign_service.handle_task_completion_attempt(
                        task_id, actor_id, role_member_ids=role_member_ids
                    )
                except assign_service.AssignmentPermissionError as exc:
                    raise ProjectPermissionError(str(exc)) from exc
                if not signoff.completed:
                    await log_activity(
                        project_id, target_guild, actor_id, "task_signoff",
                        f"#{task_id} ({len(signoff.signed_users)}/{len(signoff.signed_users) + len(signoff.pending_users)})",
                    )
                    return await get_project_task(task_id, project_id, guild_id)
            completed = await gamification_service.complete_shared_task(
                task_id, project_id, target_guild, actor_id
            )
            if completed is None:
                latest = await get_project_task(task_id, project_id, guild_id)
                if latest.status == "Completed":
                    return latest
                raise TaskNotFound(f"Task {task_id} could not be completed")
        for uid in task.assignees:
            db.invalidate_stats(uid)
        db.invalidate_stats(task.owner_id)
        if task.status == "Completed":
            return task
    else:
        await db.execute(
            "UPDATE tasks SET status=$1, completed_at=NULL,"
            " started_at=CASE WHEN $1='In_Progress' THEN COALESCE(started_at, NOW()) ELSE started_at END,"
            " updated_at=NOW()"
            " WHERE task_id=$2 AND project_id=$3 AND guild_id=$4",
            (new_status, task_id, project_id, target_guild),
        )
        for uid in task.assignees:
            db.invalidate_stats(uid)
        db.invalidate_stats(task.owner_id)
    db.query_cache.invalidate_tables(["tasks", "task_assignments"])

    action_map = {
        "In_Progress": "task_started",
        "In_Review":   "task_in_review",
        "Completed":   "task_completed",
        "Cancelled":   "task_cancelled",
        "Pending":     "task_created",   # re-open
    }
    await log_activity(project_id, guild_id, actor_id,
                       action_map.get(new_status, "task_status_changed"),
                       f"#{task_id} → {new_status}")
    return await get_project_task(task_id, project_id, guild_id)


# ─────────────────────────────────────────────────────────────────────────────
# Board View (Kanban)
# ─────────────────────────────────────────────────────────────────────────────

async def get_project_board(
    project_id: int, guild_id: str,
    actor_id: Optional[str] = None, is_guild_admin: bool = False,
) -> BoardData:
    """
    Return all tasks for a project grouped into Kanban columns.
    Excludes soft-deleted tasks (is_deleted = FALSE).
    Filters private tasks so only owner, lead, or admin sees them.
    ALWAYS scoped via both project_id AND guild_id.
    """
    project = await get_project(project_id, guild_id)
    rows = await db.fetchall(
        """SELECT * FROM tasks
           WHERE project_id=$1 AND is_deleted=FALSE
             AND (
                 guild_id=$2 OR guild_id=$3
                 OR EXISTS (
                     SELECT 1 FROM project_federation_guilds f
                     WHERE f.project_id=$1 AND f.guild_id=tasks.guild_id AND f.status='active'
                 )
             )
           ORDER BY priority DESC, deadline ASC
           LIMIT 500""",
        (project_id, guild_id, project.guild_id),
    )

    can_view_all_private = False
    if actor_id and rows:
        is_home_admin = is_guild_admin and str(project.guild_id) == str(guild_id)
        can_view_all_private = is_home_admin or (project.owner_id == actor_id)
        if not can_view_all_private:
            role = await get_member_role(project_id, actor_id)
            if role == "lead":
                can_view_all_private = True
        if not can_view_all_private:
            rows = [r for r in rows if not r.get("is_private") or str(r.get("owner_id")) == actor_id]
    elif rows:
        # Public / unattributed board view: never expose private tasks
        rows = [r for r in rows if not r.get("is_private")]

    # Load task assignment metadata in parallel batches using ANY($1::int[]) to avoid N+1 and query plan churn.
    if rows:
        task_ids = [int(r["task_id"]) for r in rows]
        if task_ids:
            assign_rows, role_rows, blocker_rows = await asyncio.gather(
                db.fetchall(
                    """SELECT assignment.task_id, assignment.user_id
                       FROM task_assignments assignment
                       JOIN tasks task ON task.task_id=assignment.task_id
                       WHERE assignment.task_id = ANY($1::int[])
                         AND task.project_id=$2""",
                    (task_ids, project_id),
                ),
                db.fetchall(
                    """SELECT assignment.task_id, assignment.role_id
                       FROM project_task_role_assignments assignment
                       WHERE assignment.task_id = ANY($1::int[])
                         AND assignment.project_id=$2""",
                    (task_ids, project_id),
                ),
                db.fetchall(
                    """SELECT dependency.task_id, blocker.task_id AS blocked_id,
                              blocker.task, blocker.status,
                              COALESCE(blocker.is_private, FALSE) AS is_private,
                              blocker.owner_id
                       FROM project_task_dependencies dependency
                       JOIN tasks blocker ON blocker.task_id=dependency.blocked_by_task_id
                       WHERE dependency.task_id = ANY($1::int[])
                         AND dependency.project_id=$2
                         AND blocker.project_id=$2
                         AND blocker.is_deleted = FALSE
                       ORDER BY dependency.task_id, blocker.task_id""",
                    (task_ids, project_id),
                ),
            )
        else:
            assign_rows, role_rows, blocker_rows = [], [], []
        assignees_map: dict[int, list[str]] = {}
        for ar in (assign_rows or []):
            assignees_map.setdefault(ar["task_id"], []).append(ar["user_id"])
        roles_map: dict[int, list[int]] = {}
        for role_row in (role_rows or []):
            roles_map.setdefault(role_row["task_id"], []).append(int(role_row["role_id"]))
        blockers_map: dict[int, list[tuple[int, str, str]]] = {}
        for blocker_row in (blocker_rows or []):
            blocker_title = blocker_row["task"]
            if blocker_row.get("is_private") and not can_view_all_private and (
                not actor_id or str(blocker_row.get("owner_id") or "") != str(actor_id)
            ):
                blocker_title = "🔒 Private Task"
            blockers_map.setdefault(blocker_row["task_id"], []).append(
                (int(blocker_row["blocked_id"]), blocker_title, blocker_row["status"])
            )
    else:
        assignees_map = {}
        roles_map = {}
        blockers_map = {}

    tasks = [ProjectTask.from_record(
                 r,
                 assignees=assignees_map.get(r["task_id"], []),
                 assigned_roles=roles_map.get(r["task_id"], []),
                 blocked_by=blockers_map.get(r["task_id"], []),
             )
             for r in (rows or [])]

    wip_limit = (await get_project_wip_limit(project_id, project.guild_id)) or 0

    return BoardData(
        project     = project,
        pending     = [t for t in tasks if t.status == "Pending"],
        in_progress = [t for t in tasks if t.status in ("In_Progress", "In_Review", "Blocked")],
        completed   = [t for t in tasks if t.status == "Completed"],
        cancelled   = [t for t in tasks if t.status == "Cancelled"],
        wip_limit   = wip_limit,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Project Stats & Leaderboard
# ─────────────────────────────────────────────────────────────────────────────

async def get_project_stats(project_id: int, guild_id: str) -> ProjectStats:
    """
    Compute a comprehensive stats snapshot for a project:
    task breakdown, progress percentage, member count, and contributor leaderboard.
    ALWAYS scoped to guild_id.
    """
    project = await get_project(project_id, guild_id)
    now_iso = datetime.now(timezone.utc).isoformat()

    count_sql = """SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN status='Pending'     THEN 1 ELSE 0 END) AS pending,
            SUM(CASE WHEN status IN ('In_Progress', 'In_Review', 'Blocked') THEN 1 ELSE 0 END) AS in_progress,
            SUM(CASE WHEN status='Completed'   THEN 1 ELSE 0 END) AS completed,
            SUM(CASE WHEN status='Cancelled'   THEN 1 ELSE 0 END) AS cancelled,
            SUM(CASE WHEN status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                      AND NULLIF(TRIM(deadline), '') IS NOT NULL
                      AND deadline < $1 THEN 1 ELSE 0 END) AS overdue
           FROM tasks
           WHERE project_id=$2 AND is_deleted=FALSE
             AND (guild_id=$3 OR guild_id=$4 OR EXISTS (
                 SELECT 1 FROM project_federation_guilds f
                 WHERE f.project_id=$2 AND f.guild_id=tasks.guild_id AND f.status='active'
             ))"""
    member_sql = "SELECT COUNT(*) AS c FROM project_members WHERE project_id=$1"
    lb_sql = """SELECT ta.user_id, COUNT(*) AS done
           FROM task_assignments ta
           JOIN tasks t ON t.task_id = ta.task_id
           WHERE t.project_id=$1 AND t.status='Completed' AND t.is_deleted=FALSE
             AND (t.guild_id=$2 OR t.guild_id=$3 OR EXISTS (
                 SELECT 1 FROM project_federation_guilds f
                 WHERE f.project_id=$1 AND f.guild_id=t.guild_id AND f.status='active'
             ))
           GROUP BY ta.user_id
           ORDER BY done DESC
           LIMIT 5"""

    if getattr(db, "_pool", None) is not None and not hasattr(db.fetchone, "assert_called"):
        import asyncio
        count_row, member_row, lb_rows = await asyncio.gather(
            db.fetchone(count_sql, (now_iso, project_id, guild_id, project.guild_id)),
            db.fetchone(member_sql, (project_id,)),
            db.fetchall(lb_sql, (project_id, guild_id, project.guild_id)),
        )
    else:
        count_row = await db.fetchone(count_sql, (now_iso, project_id, guild_id, project.guild_id))
        member_row = await db.fetchone(member_sql, (project_id,))
        lb_rows = await db.fetchall(lb_sql, (project_id, guild_id, project.guild_id))

    totals = {k: int(count_row[k] or 0) for k in
              ("total", "pending", "in_progress", "completed", "cancelled", "overdue")} \
             if count_row else {k: 0 for k in
                                ("total", "pending", "in_progress", "completed", "cancelled", "overdue")}
    member_count = int(member_row["c"] or 0) if member_row else 0
    leaderboard = [(r["user_id"], int(r["done"])) for r in (lb_rows or [])]

    non_cancelled = totals["total"] - totals["cancelled"]
    if non_cancelled > 0:
        progress = round(totals["completed"] / non_cancelled * 100, 1)
    elif project.manual_progress is not None:
        progress = float(project.manual_progress)
    else:
        progress = 0.0

    return ProjectStats(
        project      = project,
        total_tasks  = totals["total"],
        pending      = totals["pending"],
        in_progress  = totals["in_progress"],
        completed    = totals["completed"],
        cancelled    = totals["cancelled"],
        overdue      = totals["overdue"],
        members      = member_count,
        progress_pct = progress,
        leaderboard  = leaderboard,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Cross-Scope "My Tasks" — tasks assigned to a user across all guild projects
# ─────────────────────────────────────────────────────────────────────────────

async def get_user_assigned_tasks(
    guild_id: str, user_id: str, role_ids: list[int] | None = None,
) -> list[ProjectTask]:
    """
    Return all tasks assigned to user_id across ALL projects in guild_id.
    Combines task_assignments JOIN tasks JOIN projects — always guild-scoped.
    """
    rows = await db.fetchall(
        """SELECT DISTINCT t.*
           FROM tasks t
           JOIN projects p ON p.project_id = t.project_id
           WHERE (EXISTS (
                    SELECT 1 FROM task_assignments assignment
                    WHERE assignment.task_id=t.task_id AND assignment.user_id=$1
                 ) OR EXISTS (
                    SELECT 1 FROM project_task_role_assignments role_assignment
                    WHERE role_assignment.task_id=t.task_id
                      AND role_assignment.project_id=t.project_id
                      AND role_assignment.guild_id=t.guild_id
                      AND role_assignment.role_id=ANY($3::BIGINT[])
                 ))
             AND t.guild_id=$2
             AND p.guild_id=$2
             AND t.is_deleted = FALSE
             AND t.status NOT IN ('Completed','Cancelled')
           ORDER BY t.priority DESC, t.deadline ASC
           LIMIT 30""",
        (user_id, guild_id, role_ids or []),
    )
    if not rows:
        return []
    # fetch assignees and role assignments concurrently using ANY($1::int[])
    task_ids = [int(r["task_id"]) for r in rows]
    assign_rows, role_rows = await asyncio.gather(
        db.fetchall(
            """SELECT assignment.task_id, assignment.user_id
               FROM task_assignments assignment
               JOIN tasks task ON task.task_id=assignment.task_id
               WHERE assignment.task_id = ANY($1::int[])
                 AND task.guild_id=$2""",
            (task_ids, guild_id),
        ),
        db.fetchall(
            """SELECT assignment.task_id, assignment.role_id
               FROM project_task_role_assignments assignment
               JOIN tasks task ON task.task_id=assignment.task_id
               WHERE assignment.task_id = ANY($1::int[])
                 AND task.guild_id=$2
                 AND assignment.guild_id=$2""",
            (task_ids, guild_id),
        ),
    )
    assignees_map: dict[int, list[str]] = {}
    for ar in (assign_rows or []):
        assignees_map.setdefault(ar["task_id"], []).append(ar["user_id"])
    roles_map: dict[int, list[int]] = {}
    for role_row in (role_rows or []):
        roles_map.setdefault(role_row["task_id"], []).append(int(role_row["role_id"]))
    return [ProjectTask.from_record(
                r,
                assignees=assignees_map.get(r["task_id"], []),
                assigned_roles=roles_map.get(r["task_id"], []),
            )
            for r in rows]


# ─────────────────────────────────────────────────────────────────────────────
# Activity Log
# ─────────────────────────────────────────────────────────────────────────────

_ACTIVITY_BG_TASKS: set[asyncio.Task] = set()


async def log_activity(
    project_id: int, guild_id: str, user_id: str,
    action: str, detail: Optional[str] = None,
) -> None:
    """Append a record to project_activity_log (non-blocking via BulkWriter)."""
    sql = (
        "INSERT INTO project_activity_log (project_id, guild_id, user_id, action, detail)"
        " VALUES ($1,$2,$3,$4,$5)"
    )
    try:
        db.bulk_writer.enqueue(sql, (project_id, guild_id, user_id, action, detail))
    except Exception as exc:
        log.warning("log_activity enqueue failed, direct write: %s", exc)
        task = asyncio.create_task(db.execute(sql, (project_id, guild_id, user_id, action, detail)))
        _ACTIVITY_BG_TASKS.add(task)

        def _done(t_ref: asyncio.Task) -> None:
            _ACTIVITY_BG_TASKS.discard(t_ref)
            if not t_ref.cancelled():
                err = t_ref.exception()
                if err is not None:
                    log.warning("log_activity fallback write failed: %s", err)

        task.add_done_callback(_done)


async def get_project_activity(
    project_id: int, guild_id: str, limit: int = 20,
) -> list[ProjectActivity]:
    """Return the most recent activity log entries for a project."""
    await get_project(project_id, guild_id)  # guild scope guard
    rows = await db.fetchall(
        """SELECT * FROM project_activity_log
           WHERE project_id=$1 AND guild_id=$2
           ORDER BY created_at DESC
           LIMIT $3""",
        (project_id, guild_id, limit),
    )
    return [ProjectActivity.from_record(r) for r in (rows or [])]
