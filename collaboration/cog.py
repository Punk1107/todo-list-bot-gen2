"""
collaboration/cog.py — Slash Command Group /project for Shared Projects

Slash commands:
  /project create            — สร้างโปรเจกต์ใหม่ในเซิร์ฟเวอร์
  /project list              — รายชื่อโปรเจกต์ทั้งหมดในเซิร์ฟเวอร์
  /project view [id]         — ดู Dashboard รายละเอียดโปรเจกต์
  /project board [id]        — ดูกระดาน Kanban แบบ Interactive
  /project add-task [id]     — เพิ่ม Task เข้าโปรเจกต์
  /project my-tasks          — ดูงานที่ตนเองได้รับมอบหมายในเซิร์ฟเวอร์นี้
  /project members [id]      — ดูและจัดการสมาชิก
  /project activity [id]     — ดูกิจกรรมล่าสุด
  /project archive [id]      — ปิดเก็บโปรเจกต์เข้ากรุ

All commands enforce:
  - Guild-only check (DM scope guard)
  - guild_id isolation via service layer
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from collaboration import service
from collaboration.views import (
    CreateProjectModal,
    ProjectDashboardView,
    ProjectBoardView,
    build_project_list_embed,
    ProjectListView,
    build_project_dashboard_embed,
    build_board_embed,
    build_members_embed,
    build_activity_embed,
    build_my_tasks_embed,
    ProjectPermissionsView,
    build_project_permissions_embed,
)
from core.security import rate_limit_check
from locales.i18n import t
from utils.helpers import get_user_lang, ensure_user

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Helper: guild-only guard
# ─────────────────────────────────────────────────────────────────────────────

async def _guild_only(interaction: discord.Interaction, lang: str) -> bool:
    """Return True if we're in a guild, False + send error if in DMs."""
    if not interaction.guild:
        await interaction.response.send_message(t("proj_guild_only", lang), ephemeral=True)
        return False
    return True


def _is_admin(interaction: discord.Interaction) -> bool:
    """Check if the interacting member has Administrator permission."""
    if isinstance(interaction.user, discord.Member):
        return interaction.user.guild_permissions.administrator
    return False


def _member_role_ids(interaction: discord.Interaction) -> list[int]:
    if isinstance(interaction.user, discord.Member):
        return [role.id for role in interaction.user.roles]
    return []


# ─────────────────────────────────────────────────────────────────────────────
# Cog
# ─────────────────────────────────────────────────────────────────────────────

class CollaborationCog(commands.Cog, name="Collaboration"):
    """Shared Projects collaboration commands."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._bg_tasks: set[asyncio.Task] = set()

    def cog_unload(self) -> None:
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()

    def _spawn_bg(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    project = app_commands.Group(
        name="project",
        description="🤝 ระบบโปรเจกต์ร่วมกัน / Shared project collaboration",
    )
    budget_group = app_commands.Group(
        name="budget",
        description="💰 Project budget, hourly rates, and cost tracking",
        parent=project,
    )

    # ─────────────────────────────────────────────────────────────────────────
    # /project create
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(name="create", description="🎉 สร้างโปรเจกต์ร่วมใหม่ในเซิร์ฟเวอร์ / Create a new shared project")
    @app_commands.describe(priority="ระดับความสำคัญ / Priority level (0-7, default: 0)")
    @app_commands.choices(priority=[
        app_commands.Choice(name="⬜ 0: Normal / ปกติ",     value=0),
        app_commands.Choice(name="🟦 1: Low / ต่ำ",          value=1),
        app_commands.Choice(name="🟩 2: Medium / ปานกลาง",   value=2),
        app_commands.Choice(name="🟨 3: High / สูง",         value=3),
        app_commands.Choice(name="🟧 4: Urgent / ด่วน",      value=4),
        app_commands.Choice(name="🟥 5: Immediate / ด่วนมาก", value=5),
        app_commands.Choice(name="🔴 6: Critical / วิกฤต",   value=6),
        app_commands.Choice(name="🆘 7: Emergency / ฉุกเฉิน", value=7),
    ])
    @rate_limit_check("command")
    async def project_create(self, interaction: discord.Interaction, priority: Optional[int] = 0) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await ensure_user(uid, lang)
        modal = CreateProjectModal(lang, priority=priority or 0)
        await interaction.response.send_modal(modal)

    # ─────────────────────────────────────────────────────────────────────────
    # /project list
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(name="list", description="📋 ดูโปรเจกต์ทั้งหมดในเซิร์ฟเวอร์ / List all projects in this server")
    @app_commands.describe(status="Filter by status (default: active)")
    @app_commands.choices(status=[
        app_commands.Choice(name="🟢 Active / กำลังดำเนินการ",   value="active"),
        app_commands.Choice(name="✅ Completed / เสร็จแล้ว",       value="completed"),
        app_commands.Choice(name="📦 Archived / เก็บเข้ากรุ",     value="archived"),
        app_commands.Choice(name="🔍 All / ทั้งหมด",              value="all"),
    ])
    @rate_limit_check("command")
    async def project_list(self, interaction: discord.Interaction, status: str = "active") -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer()

        guild_id    = str(interaction.guild.id)
        status_arg  = None if status == "all" else status
        projects    = await service.get_guild_projects(guild_id, status=status_arg)
        guild_name  = interaction.guild.name
        embed       = build_project_list_embed(projects, guild_name, lang)
        if projects:
            view = ProjectListView(projects, uid, lang)
            await interaction.followup.send(embed=embed, view=view)
        else:
            await interaction.followup.send(embed=embed)

    # ─────────────────────────────────────────────────────────────────────────
    # /project view
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(name="view", description="📊 ดู Dashboard โปรเจกต์ / View project dashboard")
    @app_commands.describe(project_id="Project ID number")
    @rate_limit_check("command")
    async def project_view(self, interaction: discord.Interaction, project_id: int) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer()

        guild_id = str(interaction.guild.id)
        try:
            project = await service.get_project(project_id, guild_id)
            await service.require_role(
                project, uid, "viewer", _is_admin(interaction), caller_guild_id=guild_id
            )
            stats = await service.get_project_stats(project_id, guild_id)
        except service.ProjectNotFound:
            await interaction.followup.send(
                t("proj_not_found", lang, project_id=project_id), ephemeral=True
            )
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        embed = build_project_dashboard_embed(stats, lang)
        view  = ProjectDashboardView(project_id, guild_id, lang, interaction.user)
        msg   = await interaction.followup.send(embed=embed, view=view, wait=True)
        view._message = msg

    # ─────────────────────────────────────────────────────────────────────────
    # /project board
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(name="board", description="📋 ดูกระดาน Kanban ของโปรเจกต์ / View project kanban board")
    @app_commands.describe(
        project_id="Project ID number",
        swimlane="แบ่งแนวนอนตาม (Assignee หรือ Priority) / Group horizontally by swimlane",
    )
    @app_commands.choices(swimlane=[
        app_commands.Choice(name="👤 Assignee", value="assignee"),
        app_commands.Choice(name="🎯 Priority", value="priority"),
    ])
    @rate_limit_check("command")
    async def project_board(
        self, interaction: discord.Interaction, project_id: int, swimlane: Optional[str] = None
    ) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer(ephemeral=True)

        guild_id = str(interaction.guild.id)
        try:
            project = await service.get_project(project_id, guild_id)
            await service.require_role(
                project, uid, "viewer", _is_admin(interaction), caller_guild_id=guild_id
            )
            board = await service.get_project_board(
                project_id, guild_id, actor_id=uid, is_guild_admin=_is_admin(interaction)
            )
        except service.ProjectNotFound:
            await interaction.followup.send(
                t("proj_not_found", lang, project_id=project_id), ephemeral=True
            )
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        embed = build_board_embed(board, lang, "pending", swimlane=swimlane)
        view  = ProjectBoardView(project_id, guild_id, lang, interaction.user, board)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        view._message = await interaction.original_response()

    # ─────────────────────────────────────────────────────────────────────────
    # /project add-task
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(name="add-task", description="➕ เพิ่ม Task เข้าโปรเจกต์ / Add a task to a project")
    @app_commands.describe(
        project_id="Project ID number",
        priority="Task priority level (0-7, default: 0)",
        is_private="งานส่วนตัว/ความลับเฉพาะผู้สร้างและหัวหน้า / Private task visible only to creator and leads",
    )
    @app_commands.choices(priority=[
        app_commands.Choice(name="⬜ 0: Normal / ปกติ",     value=0),
        app_commands.Choice(name="🟦 1: Low / ต่ำ",          value=1),
        app_commands.Choice(name="🟩 2: Medium / ปานกลาง",   value=2),
        app_commands.Choice(name="🟨 3: High / สูง",         value=3),
        app_commands.Choice(name="🟧 4: Urgent / ด่วน",      value=4),
        app_commands.Choice(name="🟥 5: Immediate / ด่วนมาก", value=5),
        app_commands.Choice(name="🔴 6: Critical / วิกฤต",   value=6),
        app_commands.Choice(name="🆘 7: Emergency / ฉุกเฉิน", value=7),
    ])
    @rate_limit_check("command")
    async def project_add_task(
        self, interaction: discord.Interaction, project_id: int,
        priority: Optional[int] = 0, is_private: Optional[bool] = False,
    ) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await ensure_user(uid, lang)

        guild_id = str(interaction.guild.id)
        try:
            project = await service.get_project(project_id, guild_id)
        except service.ProjectNotFound:
            await interaction.response.send_message(
                t("proj_not_found", lang, project_id=project_id), ephemeral=True
            )
            return

        if project.status != "active":
            await interaction.response.send_message(
                t("proj_not_active", lang, status=project.status), ephemeral=True
            )
            return

        from collaboration.views import AddProjectTaskModal
        modal = AddProjectTaskModal(project, lang, priority=priority or 0, is_private=is_private or False)
        await interaction.response.send_modal(modal)

    # ─────────────────────────────────────────────────────────────────────────
    # /project set-priority
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(name="set-priority", description="🎯 ตั้งระดับความสำคัญของโปรเจกต์ / Set project priority")
    @app_commands.describe(
        project_id="Project ID number",
        priority="Priority level (0-7)",
    )
    @app_commands.choices(priority=[
        app_commands.Choice(name="⬜ 0: Normal / ปกติ",     value=0),
        app_commands.Choice(name="🟦 1: Low / ต่ำ",          value=1),
        app_commands.Choice(name="🟩 2: Medium / ปานกลาง",   value=2),
        app_commands.Choice(name="🟨 3: High / สูง",         value=3),
        app_commands.Choice(name="🟧 4: Urgent / ด่วน",      value=4),
        app_commands.Choice(name="🟥 5: Immediate / ด่วนมาก", value=5),
        app_commands.Choice(name="🔴 6: Critical / วิกฤต",   value=6),
        app_commands.Choice(name="🆘 7: Emergency / ฉุกเฉิน", value=7),
    ])
    @rate_limit_check("command")
    async def project_set_priority(
        self, interaction: discord.Interaction, project_id: int, priority: int
    ) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer(ephemeral=True)

        guild_id = str(interaction.guild.id)
        is_admin = _is_admin(interaction)

        try:
            updated = await service.update_project_priority(
                project_id, guild_id, priority, uid, is_guild_admin=is_admin
            )
        except service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return
        except Exception as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        prio_text = f"{updated.priority_emoji} {t(f'priority_{updated.priority}', lang)} (P{updated.priority})"
        await interaction.followup.send(
            t("proj_priority_updated", lang, priority=prio_text),
            ephemeral=True,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # /project complete-task
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(name="complete-task", description="✅ ปิดงานในโปรเจกต์ / Mark a project task as completed")
    @app_commands.describe(
        project_id="Project ID number",
        task_id="Task ID number to complete",
    )
    @rate_limit_check("command")
    async def project_complete_task(
        self,
        interaction: discord.Interaction,
        project_id: int,
        task_id: int,
    ) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer(ephemeral=True)

        guild_id = str(interaction.guild.id)
        is_admin = _is_admin(interaction)

        role_member_ids: list[str] = []
        try:
            from assignments import service as assign_service
            from assignments.cog import _resolve_role_member_ids
            summary_pre = await assign_service.get_assignment_summary(task_id)
            if summary_pre.role_ids:
                role_member_ids = _resolve_role_member_ids(interaction.guild, summary_pre.role_ids)
        except Exception:
            role_member_ids = []

        try:
            task = await service.update_task_status(
                task_id, project_id, guild_id,
                "Completed", uid, is_guild_admin=is_admin,
                actor_role_ids=_member_role_ids(interaction),
                role_member_ids=role_member_ids,
            )
            project = await service.get_project(project_id, guild_id)
        except service.ProjectNotFound:
            await interaction.followup.send(
                t("proj_not_found", lang, project_id=project_id), ephemeral=True
            )
            return
        except service.TaskNotFound:
            await interaction.followup.send(
                t("proj_task_not_found", lang, task_id=task_id), ephemeral=True
            )
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return
        except service.TaskBlocked as exc:
            blockers = ", ".join(f"#{blocker_id} {name}" for blocker_id, name in exc.blockers)
            await interaction.followup.send(
                t("proj_task_blocked", lang, blockers=blockers), ephemeral=True
            )
            return

        is_private_task = bool(getattr(task, "is_private", False))
        task_display = "🔒 [Private Task]" if is_private_task else task.task
        if getattr(task, "status", None) == "Completed":
            embed = discord.Embed(
                title=f"🎉 {t('proj_task_completed_title', lang)}"[:256],
                description=t(
                    "proj_task_completed_desc", lang,
                    user=interaction.user.mention, task_id=task.task_id, name=task_display
                )[:4096],
                color=0x57F287,
            )
        else:
            embed = discord.Embed(
                title=f"✍️ Sign-off Recorded — #{task.task_id}"[:256],
                description=f"{interaction.user.mention} signed off on **#{task.task_id} {task_display}**. Waiting for remaining assignees."[:4096],
                color=0xFEE75C,
            )
        embed.set_footer(text=f"{project.emoji} {project.name} · #{project.project_id}")
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ─────────────────────────────────────────────────────────────────────────
    # /project my-tasks
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(name="my-tasks", description="🙋 ดู Task ที่คุณได้รับมอบหมายในเซิร์ฟเวอร์ / Your assigned tasks")
    @rate_limit_check("command")
    async def project_my_tasks(self, interaction: discord.Interaction) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer()

        guild_id = str(interaction.guild.id)
        tasks    = await service.get_user_assigned_tasks(
            guild_id, uid, _member_role_ids(interaction)
        )
        embed    = build_my_tasks_embed(tasks, lang, interaction.user.display_name)
        await interaction.followup.send(embed=embed)

    @project.command(
        name="dependency-add",
        description="🔗 Make a project task wait for another task / Add a task blocker",
    )
    @app_commands.describe(
        project_id="Project ID number",
        task_id="Task that will be blocked",
        blocked_by_task_id="Task that must be completed first",
    )
    @rate_limit_check("command")
    async def project_dependency_add(
        self,
        interaction: discord.Interaction,
        project_id: int,
        task_id: int,
        blocked_by_task_id: int,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await service.add_task_dependency(
                task_id, blocked_by_task_id, project_id, str(interaction.guild.id),
                uid, is_guild_admin=_is_admin(interaction),
            )
        except service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return
        except service.TaskNotFound as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return
        except service.TaskDependencyExists:
            await interaction.followup.send(t("proj_dependency_duplicate", lang), ephemeral=True)
            return
        except ValueError as exc:
            await interaction.followup.send(f"{t('proj_dependency_cycle', lang)} ({exc})", ephemeral=True)
            return

        await interaction.followup.send(
            t("proj_dependency_added", lang, task_id=task_id, blocked_by_task_id=blocked_by_task_id),
            ephemeral=True,
        )

    @project.command(
        name="dependency-remove",
        description="🔗 Remove a project task dependency / Remove a blocker",
    )
    @app_commands.describe(
        project_id="Project ID number",
        task_id="Task whose dependency should be removed",
        blocked_by_task_id="Task that no longer needs to be completed first",
    )
    @rate_limit_check("command")
    async def project_dependency_remove(
        self,
        interaction: discord.Interaction,
        project_id: int,
        task_id: int,
        blocked_by_task_id: int,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await service.remove_task_dependency(
                task_id, blocked_by_task_id, project_id, str(interaction.guild.id),
                uid, is_guild_admin=_is_admin(interaction),
            )
        except service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return
        except service.TaskNotFound as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return
        except service.TaskDependencyNotFound:
            await interaction.followup.send(t("proj_dependency_missing", lang), ephemeral=True)
            return

        await interaction.followup.send(
            t("proj_dependency_removed", lang, task_id=task_id, blocked_by_task_id=blocked_by_task_id),
            ephemeral=True,
        )

    @project.command(
        name="assign-role",
        description="🏷️ Assign a task to a Discord role / Any project member may use this",
    )
    @app_commands.describe(
        project_id="Project ID number",
        task_id="Task to assign",
        role="Discord role responsible for the task",
    )
    @rate_limit_check("command")
    async def project_assign_role(
        self,
        interaction: discord.Interaction,
        project_id: int,
        task_id: int,
        role: discord.Role,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        if role.is_default() or role.guild.id != interaction.guild.id:
            await interaction.response.send_message(t("proj_role_missing", lang), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        guild_id = str(interaction.guild.id)
        try:
            created = await service.assign_task_role(
                task_id, project_id, guild_id, role.id, uid,
                is_guild_admin=_is_admin(interaction),
            )
            if not created:
                await interaction.followup.send(
                    t("proj_role_already_assigned", lang), ephemeral=True
                )
                return
            task = await service.get_project_task(task_id, project_id, guild_id)
            project = await service.get_project(project_id, guild_id)
        except service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return
        except service.TaskNotFound:
            await interaction.followup.send(t("proj_task_not_found", lang, task_id=task_id), ephemeral=True)
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return
        except service.TaskBlocked as exc:
            blockers = ", ".join(f"#{blocker_id} {name}" for blocker_id, name in exc.blockers)
            await interaction.followup.send(t("proj_task_blocked", lang, blockers=blockers), ephemeral=True)
            return
        except ValueError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        target_members = [m for m in role.members if not m.bot]

        async def _notify_role_members() -> None:
            sem = asyncio.Semaphore(3)
            dm_title = "a private task" if task.is_private else f"**{task.task}**"

            async def _dm_one(member: discord.Member) -> None:
                async with sem:
                    try:
                        await asyncio.wait_for(
                            member.send(
                                f"Task #{task.task_id} ({dm_title}) in project "
                                f"**{project.name}** has been assigned to your Discord role."
                            ),
                            timeout=10.0,
                        )
                    except (discord.HTTPException, asyncio.TimeoutError) as exc:
                        log.info("Role assignment DM failed for user %s: %s", member.id, exc)

            await asyncio.gather(*(_dm_one(m) for m in target_members), return_exceptions=True)

        if target_members:
            self._spawn_bg(_notify_role_members())

        await interaction.followup.send(
            t(
                "proj_role_assigned", lang, task_id=task_id, role=role.name,
                sent=len(target_members), failed=0,
            ),
            ephemeral=True,
        )

    @project.command(
        name="workload",
        description="📊 Show active project tasks by member and Discord role",
    )
    @app_commands.describe(project_id="Project ID number")
    @rate_limit_check("command")
    async def project_workload(
        self, interaction: discord.Interaction, project_id: int,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer()
        guild_id = str(interaction.guild.id)
        try:
            project = await service.get_project(project_id, guild_id)
            await service.require_role(
                project, uid, "viewer", _is_admin(interaction), caller_guild_id=guild_id
            )
            board = await service.get_project_board(
                project_id, guild_id, actor_id=uid, is_guild_admin=_is_admin(interaction)
            )
            members = await service.get_project_members(project_id, guild_id)
        except service.ProjectNotFound:
            await interaction.followup.send(
                t("proj_not_found", lang, project_id=project_id), ephemeral=True
            )
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        active_tasks = board.pending + board.in_progress
        from core.theme import hex_to_int
        embed = discord.Embed(
            title=t("proj_workload_title", lang, project=board.project.name)[:256],
            color=hex_to_int(board.project.color, 0x5865F2),
        )
        if not active_tasks:
            embed.description = t("proj_workload_empty", lang)
            await interaction.followup.send(embed=embed)
            return

        user_tasks: dict[str, set[int]] = {member.user_id: set() for member in members}
        role_task_counts: dict[int, int] = {}
        unassigned: set[int] = set()
        for task in active_tasks:
            assigned = bool(task.assignees or task.assigned_roles)
            for assignee_id in task.assignees:
                user_tasks.setdefault(assignee_id, set()).add(task.task_id)
            for role_id in task.assigned_roles:
                role_task_counts[role_id] = role_task_counts.get(role_id, 0) + 1
                role = interaction.guild.get_role(role_id)
                if role is not None:
                    for role_member in role.members:
                        if not role_member.bot:
                            user_tasks.setdefault(str(role_member.id), set()).add(task.task_id)
            if not assigned:
                unassigned.add(task.task_id)

        sorted_users = sorted(user_tasks.items(), key=lambda entry: (-len(entry[1]), entry[0]))
        member_lines = [
            t("proj_workload_member_line", lang, user_id=user_id, count=len(task_ids))
            for user_id, task_ids in sorted_users[:20]
        ]
        if len(sorted_users) > 20:
            member_lines.append(f"… {len(sorted_users) - 20} more member(s)")
        embed.add_field(
            name=t("proj_workload_members", lang),
            value="\n".join(member_lines)[:1024] or "—",
            inline=False,
        )
        if role_task_counts:
            role_lines = [
                t("proj_workload_role_line", lang, role_id=role_id, count=count)
                for role_id, count in sorted(role_task_counts.items(), key=lambda entry: -entry[1])[:20]
            ]
            embed.add_field(
                name=t("proj_workload_roles", lang),
                value="\n".join(role_lines)[:1024],
                inline=False,
            )
        if unassigned:
            embed.add_field(
                name=t("proj_workload_unassigned", lang),
                value=t("proj_workload_unassigned_line", lang, count=len(unassigned)),
                inline=False,
            )
        await interaction.followup.send(embed=embed)

    # ─────────────────────────────────────────────────────────────────────────
    # /project members
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(name="members", description="👥 ดูและจัดการสมาชิกโปรเจกต์ / View and manage project members")
    @app_commands.describe(project_id="Project ID number")
    @rate_limit_check("command")
    async def project_members(self, interaction: discord.Interaction, project_id: int) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer()

        guild_id = str(interaction.guild.id)
        try:
            project = await service.get_project(project_id, guild_id)
            await service.require_role(
                project, uid, "viewer", _is_admin(interaction), caller_guild_id=guild_id
            )
            members = await service.get_project_members(project_id, guild_id)
        except service.ProjectNotFound:
            await interaction.followup.send(
                t("proj_not_found", lang, project_id=project_id), ephemeral=True
            )
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        embed = build_members_embed(members, project, lang)
        from collaboration.views import MembersView
        view  = MembersView(project, lang, interaction.user, members)
        await interaction.followup.send(embed=embed, view=view)
        view._message = await interaction.original_response()

    # ─────────────────────────────────────────────────────────────────────────
    # /project add-member
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(name="add-member", description="➕ เพิ่มสมาชิกเข้าโปรเจกต์ / Add a member to a project")
    @app_commands.describe(
        project_id="Project ID number",
        user="Member to add to the project",
        role="Role in the project (member or lead)",
    )
    @app_commands.choices(role=[
        app_commands.Choice(name="👤 Member / สมาชิกทั่วไป", value="member"),
        app_commands.Choice(name="👑 Lead / หัวหน้าโปรเจกต์", value="lead"),
    ])
    @rate_limit_check("command")
    async def project_add_member(
        self,
        interaction: discord.Interaction,
        project_id: int,
        user: discord.Member,
        role: str = "member",
    ) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer()

        if user.bot:
            await interaction.followup.send(t("proj_member_bot_error", lang), ephemeral=True)
            return

        guild_id = str(interaction.guild.id)
        is_admin = _is_admin(interaction)

        try:
            project = await service.add_member(
                project_id, guild_id,
                str(user.id), role,
                uid, is_guild_admin=is_admin,
            )
        except service.ProjectNotFound:
            await interaction.followup.send(
                t("proj_not_found", lang, project_id=project_id), ephemeral=True
            )
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        # Send DM notification to the invited user
        guild_name = interaction.guild.name if interaction.guild else "Server"
        dm_sent = await service.send_project_invite_dm(
            user, project, guild_name, interaction.user, role
        )
        dm_status = t("proj_member_dm_sent", lang) if dm_sent else t("proj_member_dm_failed", lang)

        role_label = t(f"proj_role_{role}", lang) if role in ("lead", "member", "viewer") else role.capitalize()
        desc = t(
            "proj_member_added_desc", lang,
            user=user.mention,
            project=f"{project.emoji} {project.name}",
            role=role_label,
            dm_status=dm_status,
        )
        from core.theme import hex_to_int
        embed = discord.Embed(
            title=f"🎉 {t('proj_member_added_title', lang)}"[:256],
            description=desc,
            color=hex_to_int(project.color, 0x57F287),
        )
        embed.set_footer(text=t("proj_footer_id", lang, project_id=project.project_id))
        await interaction.followup.send(embed=embed)

    # ─────────────────────────────────────────────────────────────────────────
    # /project activity
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(name="activity", description="📜 ดูกิจกรรมล่าสุดของโปรเจกต์ / View project activity feed")
    @app_commands.describe(project_id="Project ID number")
    @rate_limit_check("command")
    async def project_activity(self, interaction: discord.Interaction, project_id: int) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer()

        guild_id = str(interaction.guild.id)
        try:
            project    = await service.get_project(project_id, guild_id)
            await service.require_role(
                project, uid, "viewer", _is_admin(interaction), caller_guild_id=guild_id
            )
            activities = await service.get_project_activity(project_id, guild_id)
        except service.ProjectNotFound:
            await interaction.followup.send(
                t("proj_not_found", lang, project_id=project_id), ephemeral=True
            )
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        embed = build_activity_embed(activities, project, lang)
        await interaction.followup.send(embed=embed)

    # ─────────────────────────────────────────────────────────────────────────
    # /project archive
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(name="archive", description="📦 ปิดหรือเก็บโปรเจกต์เข้ากรุ / Archive a project")
    @app_commands.describe(
        project_id="Project ID to archive",
        action="Archive or mark as completed",
    )
    @app_commands.choices(action=[
        app_commands.Choice(name="📦 Archive / เก็บเข้ากรุ",        value="archived"),
        app_commands.Choice(name="✅ Mark Completed / ปิดสำเร็จ",   value="completed"),
    ])
    @rate_limit_check("command")
    async def project_archive(
        self, interaction: discord.Interaction, project_id: int, action: str = "archived"
    ) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer(ephemeral=True)

        guild_id    = str(interaction.guild.id)
        is_admin    = _is_admin(interaction)
        try:
            project = await service.update_project_status(
                project_id, guild_id, action, uid, is_guild_admin=is_admin
            )
        except service.ProjectNotFound:
            await interaction.followup.send(
                t("proj_not_found", lang, project_id=project_id), ephemeral=True
            )
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        action_key = "proj_archived_success" if action == "archived" else "proj_completed_success"
        embed = discord.Embed(
            title  = t(action_key, lang, name=project.name),
            color  = 0x95A5A6 if action == "archived" else 0x57F287,
        )
        embed.set_footer(text=t("proj_footer_id", lang, project_id=project.project_id))
        await interaction.followup.send(embed=embed)

        if action == "completed":
            self._spawn_bg(
                service.notify_project_completed(
                    bot=interaction.client,
                    project=project,
                    actor=interaction.user,
                    guild=interaction.guild,
                    trigger_channel=interaction.channel,
                    complete_all_tasks=False,
                )
            )

    # ─────────────────────────────────────────────────────────────────────────
    # /project set-channel
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(
        name="set-channel",
        description="🔔 ตั้งช่องสำหรับรับแจ้งเตือน Realtime / Set the notification channel for a project",
    )
    @app_commands.describe(
        project_id="Project ID to configure",
        channel="Discord channel to receive task completion announcements",
    )
    @rate_limit_check("command")
    async def project_set_channel(
        self,
        interaction: discord.Interaction,
        project_id: int,
        channel: discord.TextChannel,
    ) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer(ephemeral=True)

        guild_id = str(interaction.guild.id)
        is_admin = _is_admin(interaction)
        try:
            project = await service.get_project(project_id, guild_id)
        except service.ProjectNotFound:
            await interaction.followup.send(
                t("proj_not_found", lang, project_id=project_id), ephemeral=True
            )
            return

        # Only lead/owner/admin in the home guild can configure notification channel
        if str(project.guild_id) != str(guild_id):
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return
        try:
            await service.require_role(
                project, uid, "lead", is_guild_admin=is_admin, caller_guild_id=guild_id
            )
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        # Persist to DB
        from core.database import db
        await db.execute(
            "UPDATE projects SET notification_channel_id=$1 WHERE project_id=$2 AND guild_id=$3",
            (channel.id, project_id, guild_id),
        )
        db.query_cache.invalidate_table("projects")

        embed = discord.Embed(
            title=t("proj_channel_set_title", lang),
            description=t(
                "proj_channel_set_body", lang,
                project_emoji=project.emoji,
                project_name=project.name,
                channel=channel.mention,
            ),
            color=0x57F287,
        )
        embed.set_footer(text=t("proj_footer_id", lang, project_id=project_id))
        await interaction.followup.send(embed=embed)

    # ─────────────────────────────────────────────────────────────────────────
    # /project permissions
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(name="permissions", description="🛡️ จัดการสิทธิ์ของสมาชิกในโปรเจกต์ / Manage project role permissions")
    @app_commands.describe(project_id="Project ID number")
    @rate_limit_check("command")
    async def project_permissions(self, interaction: discord.Interaction, project_id: int) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        guild_id = str(interaction.guild.id)
        is_admin = _is_admin(interaction)

        try:
            project = await service.get_project(project_id, guild_id)
        except service.ProjectNotFound:
            await interaction.followup.send(
                t("proj_not_found", lang, project_id=project_id), ephemeral=True
            )
            return

        actor_role = await service.get_member_role(project_id, uid)
        is_lead = actor_role == "lead" or project.owner_id == uid
        is_home_admin = is_admin and str(project.guild_id) == str(guild_id)
        if not (is_lead or is_home_admin):
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        perms = await service.get_project_role_permissions(project_id, "member")
        embed = build_project_permissions_embed(project, "member", perms, lang)
        view = ProjectPermissionsView(project, lang, interaction.user, role="member", permissions=perms)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    # ─────────────────────────────────────────────────────────────────────────
    # /project set-private
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(name="set-private", description="🔒 สลับสถานะความเป็นส่วนตัวของงาน / Set a project task as private or public")
    @app_commands.describe(
        project_id="Project ID number",
        task_id="Task ID number",
        is_private="เปิดหรือปิดงานลับ / True for private, False for public",
    )
    @rate_limit_check("command")
    async def project_set_private(
        self, interaction: discord.Interaction, project_id: int, task_id: int, is_private: bool
    ) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        guild_id = str(interaction.guild.id)
        is_admin = _is_admin(interaction)

        try:
            task = await service.toggle_task_privacy(
                task_id, project_id, guild_id, uid, is_private, is_guild_admin=is_admin
            )
        except service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return
        except service.TaskNotFound:
            await interaction.followup.send(t("proj_task_not_found", lang, task_id=task_id), ephemeral=True)
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return
        except Exception as exc:
            log.error("project_set_private error: %s", exc)
            await interaction.followup.send(t("err_generic", lang), ephemeral=True)
            return

        msg_key = "task_private_toggled_on" if is_private else "task_private_toggled_off"
        await interaction.followup.send(
            f"✅ {t(msg_key, lang, task_id=task.task_id, name=task.task[:50])}", ephemeral=True
        )

    # ─────────────────────────────────────────────────────────────────────────
    # /project config-wip
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(
        name="config-wip",
        description="🚧 ตั้งค่า Work-In-Progress (WIP) Limit สำหรับงาน In Progress (0 = ไม่จำกัด)",
    )
    @app_commands.describe(
        project_id="Project ID number",
        limit="จำนวนงาน In Progress สูงสุดพร้อมกัน (0 = ไม่จำกัด)",
    )
    @rate_limit_check("command")
    async def project_config_wip(
        self, interaction: discord.Interaction, project_id: int, limit: int
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        guild_id = str(interaction.guild.id)
        is_admin = _is_admin(interaction)

        if limit < 0:
            await interaction.followup.send("❌ WIP Limit ต้องมีค่าตั้งแต่ 0 ขึ้นไป (0 = ไม่จำกัด)", ephemeral=True)
            return

        try:
            val = await service.set_project_wip_limit(
                project_id, guild_id, limit, actor_id=uid, is_guild_admin=is_admin
            )
        except service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return
        except Exception as exc:
            log.error("project_config_wip error: %s", exc)
            await interaction.followup.send(t("err_generic", lang), ephemeral=True)
            return

        if val > 0:
            msg = t("proj_wip_limit_set", lang, project_id=project_id, limit=val)
        else:
            msg = t("proj_wip_limit_unlimited", lang, project_id=project_id)
        await interaction.followup.send(msg, ephemeral=True)

    # ─────────────────────────────────────────────────────────────────────────
    # /project critical-path
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(
        name="critical-path",
        description="🕸️ วิเคราะห์สายงานวิกฤต (Critical Path Method) ด้วย Pure SQL Graph Engine",
    )
    @app_commands.describe(project_id="Project ID number")
    @rate_limit_check("command")
    async def project_critical_path(self, interaction: discord.Interaction, project_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await ensure_user(uid, lang)
        await interaction.response.defer()

        guild_id = str(interaction.guild.id)
        try:
            project = await service.get_project(project_id, guild_id)
            await service.require_role(
                project, uid, "viewer", _is_admin(interaction), caller_guild_id=guild_id
            )
        except service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        from cpm_roadmap import cpm_engine
        from cpm_roadmap.views import build_cpm_embed

        cpm_result = await cpm_engine.calculate_project_cpm(project_id)
        embed = build_cpm_embed(cpm_result, project_name=f"{project.emoji} {project.name}", lang=lang)
        await interaction.followup.send(embed=embed)

    # ─────────────────────────────────────────────────────────────────────────
    # /project gantt
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(
        name="gantt",
        description="📊 เรนเดอร์แผนผัง Gantt Chart แสดงช่วงเวลาและความสัมพันธ์ของงานใน Discord",
    )
    @app_commands.describe(
        project_id="Project ID number",
        view_mode="โหมดการแสดงผล (ASCII Codeblock หรือ High-Res PNG Image)",
    )
    @app_commands.choices(view_mode=[
        app_commands.Choice(name="📝 ASCII Codeblock (Embed View)", value="ascii"),
        app_commands.Choice(name="🖼️ High-Res PNG (Pillow Image)", value="image"),
    ])
    @rate_limit_check("command")
    async def project_gantt(
        self,
        interaction: discord.Interaction,
        project_id: int,
        view_mode: Optional[str] = "ascii",
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await ensure_user(uid, lang)
        await interaction.response.defer()

        guild_id = str(interaction.guild.id)
        try:
            project = await service.get_project(project_id, guild_id)
            await service.require_role(
                project, uid, "viewer", _is_admin(interaction), caller_guild_id=guild_id
            )
        except service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        from cpm_roadmap import cpm_engine, gantt_renderer
        from cpm_roadmap.views import GanttSwitchView, build_gantt_embed

        cpm_result = await cpm_engine.calculate_project_cpm(project_id)
        p_name = f"{project.emoji} {project.name}"

        if view_mode == "image":
            try:
                import asyncio
                buf = await asyncio.to_thread(gantt_renderer.render_png_gantt, cpm_result, project_name=p_name)
                file = discord.File(fp=buf, filename=f"gantt_{project_id}.png")
                await interaction.followup.send(
                    content=f"📊 **แผนผัง Gantt Chart สำหรับ {p_name}** (Pure Pillow High-Res Render):",
                    file=file,
                )
            except Exception as exc:
                log.warning("Gantt image render error: %s", exc)
                ascii_text = gantt_renderer.render_ascii_gantt(cpm_result)
                embed = build_gantt_embed(ascii_text, project_name=p_name, lang=lang)
                view = GanttSwitchView(cpm_result, project_name=p_name)
                await interaction.followup.send(
                    content=f"⚠️ ไม่สามารถเรนเดอร์รูปภาพได้: {exc}\nแสดงผลในรูปแบบข้อความแทน:",
                    embed=embed,
                    view=view,
                )
        else:
            ascii_text = gantt_renderer.render_ascii_gantt(cpm_result)
            embed = build_gantt_embed(ascii_text, project_name=p_name, lang=lang)
            view = GanttSwitchView(cpm_result, project_name=p_name)
            await interaction.followup.send(embed=embed, view=view)

    # ─────────────────────────────────────────────────────────────────────────
    # /project sync-events & /project forum-mode
    # ─────────────────────────────────────────────────────────────────────────

    @project.command(
        name="sync-events",
        description="📅 ซิงค์ Milestones และงานวิกฤต P6/P7 เข้าสู่ Discord Scheduled Events",
    )
    @app_commands.describe(project_id="Project ID number")
    @rate_limit_check("command")
    async def project_sync_events(self, interaction: discord.Interaction, project_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await ensure_user(uid, lang)
        await interaction.response.defer()

        guild = interaction.guild
        if not guild:
            await interaction.followup.send(t("proj_guild_only", lang), ephemeral=True)
            return

        try:
            project = await service.get_project(project_id, str(guild.id))
            if str(project.guild_id) != str(guild.id):
                await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
                return
            await service.require_role(
                project, uid, "lead", _is_admin(interaction), caller_guild_id=str(guild.id)
            )
        except service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        from collaboration import events_service

        res = await events_service.sync_project_events(project_id, guild)
        created = res["created"]
        updated = res["updated"]

        msg = t(
            "proj_events_synced",
            lang,
            project_id=project_id,
            created=created,
            updated=updated,
            count=created + updated,
        )
        await interaction.followup.send(msg)

    @project.command(
        name="forum-mode",
        description="📌 แปลง Discord Forum Channel ให้เป็นกระดานงาน Kanban Task Board",
    )
    @app_commands.describe(
        project_id="Project ID number",
        forum_channel="Discord Forum Channel ที่ต้องการผูกงาน",
    )
    @rate_limit_check("command")
    async def project_forum_mode(
        self,
        interaction: discord.Interaction,
        project_id: int,
        forum_channel: discord.ForumChannel,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        guild = interaction.guild
        if not guild:
            await interaction.followup.send(t("proj_guild_only", lang), ephemeral=True)
            return

        try:
            project = await service.get_project(project_id, str(guild.id))
            if str(project.guild_id) != str(guild.id):
                await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
                return
            await service.require_role(
                project, uid, "lead", _is_admin(interaction), caller_guild_id=str(guild.id)
            )
        except service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        from collaboration import forum_service

        await forum_service.set_project_forum_config(project_id, str(guild.id), str(forum_channel.id))
        tag_map = await forum_service.ensure_forum_kanban_tags(forum_channel)

        msg = t(
            "proj_forum_mode_enabled",
            lang,
            project_id=project_id,
            channel=forum_channel.mention,
            forum=forum_channel.mention,
            tag_count=len(tag_map),
        )
        await interaction.followup.send(msg, ephemeral=True)

    # ─────────────────────────────────────────────────────────────────────────
    # /project budget (view, set, rate)
    # ─────────────────────────────────────────────────────────────────────────

    @budget_group.command(
        name="view",
        description="📊 ดูรายงานงบประมาณและค่าใช้จ่ายของโครงการ / View project budget report",
    )
    @app_commands.describe(project_id="Project ID number")
    @rate_limit_check("command")
    async def budget_view(self, interaction: discord.Interaction, project_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer()
        await ensure_user(uid, lang)

        try:
            project = await service.get_project(project_id, str(interaction.guild.id))
            await service.require_role(
                project, uid, "viewer", _is_admin(interaction), caller_guild_id=str(interaction.guild.id)
            )
        except service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        from time_tracking import service as tt_service
        from time_tracking.views import build_budget_embed

        metric = await tt_service.calculate_project_budget_spent(project_id)
        if not metric:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return

        embed = build_budget_embed(metric, lang=lang)
        await interaction.followup.send(embed=embed)

    @budget_group.command(
        name="set",
        description="💵 กำหนดงบประมาณรวมของโครงการ / Set total project budget",
    )
    @app_commands.describe(
        project_id="Project ID number",
        amount="Total budget amount",
        currency="Currency code (default: THB)",
    )
    @rate_limit_check("command")
    async def budget_set(
        self,
        interaction: discord.Interaction,
        project_id: int,
        amount: float,
        currency: Optional[str] = "THB",
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer()
        await ensure_user(uid, lang)

        is_admin = _is_admin(interaction)
        try:
            project = await service.get_project(project_id, str(interaction.guild.id))
            await service.require_role(
                project, uid, "lead", is_admin, caller_guild_id=str(interaction.guild.id)
            )
        except service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        from time_tracking import service as tt_service

        curr = currency or "THB"
        try:
            await tt_service.set_project_budget(project_id, amount, curr)
        except ValueError as val_err:
            await interaction.followup.send(f"❌ {val_err}", ephemeral=True)
            return
        await interaction.followup.send(
            f"✅ {t('proj_budget_updated', lang, project=project.name, amount=f'{amount:,.2f}', currency=curr)}",
        )

    @budget_group.command(
        name="rate",
        description="💼 กำหนดอัตราค่าจ้างรายชั่วโมงของสมาชิก / Set member's hourly billing rate",
    )
    @app_commands.describe(
        project_id="Project ID number",
        member="Team member to set rate for",
        hourly_rate="Hourly billing rate",
    )
    @rate_limit_check("command")
    async def budget_rate(
        self,
        interaction: discord.Interaction,
        project_id: int,
        member: discord.Member,
        hourly_rate: float,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await interaction.response.defer()
        await ensure_user(uid, lang)

        is_admin = _is_admin(interaction)
        try:
            project = await service.get_project(project_id, str(interaction.guild.id))
            await service.require_role(
                project, uid, "lead", is_admin, caller_guild_id=str(interaction.guild.id)
            )
        except service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return
        except service.ProjectPermissionError:
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        from time_tracking import service as tt_service

        try:
            await tt_service.set_member_rate(project_id, str(member.id), hourly_rate)
        except ValueError as val_err:
            await interaction.followup.send(f"❌ {val_err}", ephemeral=True)
            return
        await interaction.followup.send(
            f"✅ {t('proj_rate_updated', lang, member=member.display_name, rate=f'{hourly_rate:,.2f}')}",
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(CollaborationCog(bot))
