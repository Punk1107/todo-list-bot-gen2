"""Discord Cog for Multi-Assignees & Collective Sign-off (/assign)."""
from __future__ import annotations

import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from assignments import service
from assignments.views import TaskReviewView
from core.database import db
from core.security import rate_limit_check
from gamification import service as gamification_service
from locales.i18n import t
from utils.helpers import ensure_user, get_user_lang

log = logging.getLogger(__name__)


def _is_guild_admin(interaction: discord.Interaction) -> bool:
    if not isinstance(interaction.user, discord.Member):
        return False
    perms = interaction.user.guild_permissions
    return bool(perms and perms.administrator)


def _resolve_role_member_ids(guild: Optional[discord.Guild], role_ids: list[int]) -> list[str]:
    if not guild or not role_ids:
        return []
    members: set[str] = set()
    for rid in role_ids:
        role = guild.get_role(rid)
        if role:
            for member in role.members:
                if not member.bot:
                    members.add(str(member.id))
    return sorted(members)


class AssignmentsCog(commands.Cog, name="Assignments"):
    """Assign multiple users or Discord Roles to tasks with First-Wins or All-Sign-Off modes."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    assign_group = app_commands.Group(
        name="assign",
        description="👥 มอบหมายงานหลายคนหรือทั้ง Role / Multi-assignee & role assignment",
    )

    @assign_group.command(
        name="users",
        description="👥 มอบหมายงานให้สมาชิกหลายคนพร้อมกัน / Assign multiple users to a task",
    )
    @app_commands.describe(
        task_id="รหัสงาน / Task ID",
        users="แท็กผู้ใช้หลายคนหรือวาง User ID คั่นด้วยเว้นวรรค (@user1 @user2)",
        mode="เงื่อนไขการปิดงาน / Completion mode",
    )
    @app_commands.choices(mode=[
        app_commands.Choice(name="⚡ First Finisher Wins (ใครทำเสร็จคนแรกถือว่าเสร็จ)", value="first_wins"),
        app_commands.Choice(name="🤝 All-Must-Sign-Off (ทุกคนต้องกดยืนยันครบ)", value="all_signoff"),
    ])
    @rate_limit_check("command")
    async def assign_users_cmd(
        self,
        interaction: discord.Interaction,
        task_id: int,
        users: str,
        mode: Optional[str] = None,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        parsed_ids = service.parse_user_ids(users)
        if not parsed_ids:
            await interaction.followup.send(t("assign_no_valid_users", lang), ephemeral=True)
            return

        try:
            summary = await service.assign_users(
                task_id=task_id,
                user_ids=parsed_ids,
                actor_id=uid,
                guild_id=str(interaction.guild_id) if interaction.guild_id else None,
                mode=mode,
                is_guild_admin=_is_guild_admin(interaction),
            )
        except service.AssignmentPermissionError:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        except (service.AssignmentError, ValueError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        mentions = ", ".join(f"<@{u}>" for u in summary.user_ids) or "—"
        embed = discord.Embed(
            title=t("assign_updated_title", lang, task_id=task_id),
            description=t(
                "assign_users_summary",
                lang,
                users=mentions,
                mode=summary.assignment_mode,
            ),
            color=0x5865F2,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @assign_group.command(
        name="role",
        description="🎭 มอบหมายงานให้ Discord Role ทั้งทีม / Assign a Discord role to a task",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        task_id="รหัสงาน / Task ID",
        role="Discord Role ที่รับผิดชอบ / Discord Role",
        mode="เงื่อนไขการปิดงาน / Completion mode",
    )
    @app_commands.choices(mode=[
        app_commands.Choice(name="⚡ First Finisher Wins", value="first_wins"),
        app_commands.Choice(name="🤝 All-Must-Sign-Off", value="all_signoff"),
    ])
    @rate_limit_check("command")
    async def assign_role_cmd(
        self,
        interaction: discord.Interaction,
        task_id: int,
        role: discord.Role,
        mode: Optional[str] = None,
    ) -> None:
        if not interaction.guild_id or not interaction.guild:
            return
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        if role.is_default() or getattr(role, "guild", None) is None or role.guild.id != interaction.guild.id:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return

        try:
            summary = await service.assign_role(
                task_id=task_id,
                role_id=role.id,
                actor_id=uid,
                guild_id=str(interaction.guild_id),
                mode=mode,
                is_guild_admin=_is_guild_admin(interaction),
            )
        except service.AssignmentPermissionError:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        except (service.AssignmentError, ValueError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        roles_str = ", ".join(f"<@&{rid}>" for rid in summary.role_ids) or "—"
        await interaction.followup.send(
            f"✅ {t('assign_role_ok', lang, task_id=task_id, roles=roles_str, mode=summary.assignment_mode)}",
            ephemeral=True,
        )

    @assign_group.command(
        name="remove",
        description="➖ ถอนชื่อผู้รับผิดชอบออกจากงาน / Remove an assignee from a task",
    )
    @app_commands.describe(task_id="รหัสงาน / Task ID", user="ผู้ใช้ / User to unassign")
    @rate_limit_check("command")
    async def assign_remove_cmd(
        self,
        interaction: discord.Interaction,
        task_id: int,
        user: discord.Member | discord.User,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)

        try:
            await service.remove_assignee(
                task_id=task_id,
                target_user_id=str(user.id),
                actor_id=uid,
                guild_id=str(interaction.guild_id) if interaction.guild_id else None,
                is_guild_admin=_is_guild_admin(interaction),
            )
        except service.AssignmentPermissionError:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        except service.AssignmentError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        await interaction.followup.send(
            f"✅ {t('assign_removed_ok', lang, user=user.mention, task_id=task_id)}",
            ephemeral=True,
        )

    @assign_group.command(
        name="mode",
        description="⚙️ ตั้งเงื่อนไขการปิดงานกลุ่ม / Set First-Wins vs All-Must-Sign-Off",
    )
    @app_commands.describe(task_id="รหัสงาน / Task ID", mode="Completion policy")
    @app_commands.choices(mode=[
        app_commands.Choice(name="⚡ First Finisher Wins", value="first_wins"),
        app_commands.Choice(name="🤝 All-Must-Sign-Off", value="all_signoff"),
    ])
    @rate_limit_check("command")
    async def assign_mode_cmd(
        self,
        interaction: discord.Interaction,
        task_id: int,
        mode: str,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)

        try:
            summary = await service.set_assignment_mode(
                task_id=task_id,
                mode=mode,
                actor_id=uid,
                guild_id=str(interaction.guild_id) if interaction.guild_id else None,
                is_guild_admin=_is_guild_admin(interaction),
            )
        except service.AssignmentPermissionError:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        except (service.AssignmentError, ValueError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        await interaction.followup.send(
            f"✅ {t('assign_mode_updated', lang, task_id=task_id, mode=summary.assignment_mode)}",
            ephemeral=True,
        )

    @assign_group.command(
        name="signoff",
        description="✍️ กดยืนยันความเสร็จในส่วนของคุณ (All-Must-Sign-Off) / Sign off your part of a shared task",
    )
    @app_commands.describe(task_id="รหัสงาน / Task ID")
    @rate_limit_check("command")
    async def assign_signoff_cmd(self, interaction: discord.Interaction, task_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        try:
            task_row = await service._fetch_task_row(task_id)
        except service.AssignmentError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        task_gid = task_row.get("guild_id")
        task_proj_id = task_row.get("project_id")
        if task_gid is not None:
            if not interaction.guild_id:
                await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                return
            if str(interaction.guild_id) != str(task_gid):
                if task_proj_id is not None:
                    from collaboration import service as collab_service
                    try:
                        await collab_service.get_project(int(task_proj_id), str(interaction.guild_id))
                    except collab_service.ProjectNotFound:
                        await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                        return
                else:
                    await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                    return

        actor_roles = [int(r.id) for r in getattr(interaction.user, "roles", [])]
        summary_pre = await service.get_assignment_summary(task_id)
        target_guild = interaction.guild
        if (
            summary_pre.role_ids
            and task_gid is not None
            and str(interaction.guild_id) != str(task_gid)
        ):
            target_guild = self.bot.get_guild(int(task_gid))
            if target_guild is None and summary_pre.assignment_mode == "all_signoff":
                await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                return
        role_members = _resolve_role_member_ids(target_guild, summary_pre.role_ids)
        is_owner = str(task_row["owner_id"]) == uid
        is_direct_assigned = uid in summary_pre.user_ids
        actor_role_set = set(actor_roles)
        is_role_assigned = bool(actor_role_set and any(rid in actor_role_set for rid in summary_pre.role_ids))
        is_assigned = is_direct_assigned or is_role_assigned
        if not (is_owner or is_assigned):
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return

        if task_row.get("status") == "Completed":
            await interaction.followup.send(t("task_already_done", lang), ephemeral=True)
            return
        if task_row.get("status") == "Cancelled":
            await interaction.followup.send(t("task_already_cancelled", lang), ephemeral=True)
            return

        role_authorized = bool(not is_owner and is_role_assigned and not is_direct_assigned)

        if task_row.get("project_id") is not None:
            blocker_row = await db.afetchone(
                """SELECT d.blocked_by_task_id
                   FROM project_task_dependencies d
                   JOIN tasks bt ON bt.task_id = d.blocked_by_task_id
                   WHERE d.task_id=$1
                     AND bt.is_deleted=FALSE
                     AND bt.status NOT IN ('Completed', 'Cancelled')
                   LIMIT 1""",
                (task_id,),
            )
            if blocker_row is not None:
                await interaction.followup.send(
                    f"⛔ Task **#{task_id}** is blocked by incomplete task **#{blocker_row['blocked_by_task_id']}**.",
                    ephemeral=True,
                )
                return

        review_ok, review_state = await service.is_review_gate_satisfied(task_id)
        if not review_ok:
            done_cnt = len(review_state.approved_by) if review_state is not None else 0
            req_cnt = review_state.required_approvals if review_state is not None else 1
            await interaction.followup.send(
                f"🛡️ {t('review_gate_blocked', lang, task_id=task_id, done=done_cnt, total=req_cnt)}",
                ephemeral=True,
            )
            return

        try:
            res = await service.handle_task_completion_attempt(
                task_id, uid, role_member_ids=role_members, summary=summary_pre
            )
        except service.AssignmentPermissionError:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        if res.completed:
            awarded = await gamification_service.complete_personal_task(
                task_id, uid, allow_assigned=True, role_authorized=role_authorized
            )
            if awarded is None:
                await interaction.followup.send(t("task_already_done", lang), ephemeral=True)
                return
            await interaction.followup.send(
                f"✅ {t('assign_signoff_all_done', lang, task_id=task_id)}",
                ephemeral=True,
            )
        else:
            pending_mentions = [f"<@{u}>" for u in res.pending_users[:20]]
            if len(res.pending_users) > 20:
                pending_mentions.append(f"… +{len(res.pending_users) - 20} more")
            waiting = ", ".join(pending_mentions) or "—"
            msg = t(
                "assign_signoff_pending",
                lang,
                done=len(res.signed_users),
                total=len(res.signed_users) + len(res.pending_users),
                waiting=waiting,
            )
            await interaction.followup.send(f"✍️ {msg}"[:1990], ephemeral=True)

    @assign_group.command(
        name="review-rule",
        description="🛡️ ตั้งกติการีวิวแบบ Role-Gated (QA / Lead Approve) / Set peer review gate",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        task_id="รหัสงาน / Task ID",
        role="Discord Role ที่มีสิทธิ์ Approve (เช่น QA) / Reviewer Discord Role",
        require_lead="อนุญาต Project Lead อนุมัติได้ด้วยหรือไม่ / Allow Project Lead approval",
        min_approvals="จำนวนการอนุมัติขั้นต่ำ (1–10) / Minimum approvals required",
    )
    @rate_limit_check("command")
    async def assign_review_rule_cmd(
        self,
        interaction: discord.Interaction,
        task_id: int,
        role: Optional[discord.Role] = None,
        require_lead: bool = True,
        min_approvals: app_commands.Range[int, 1, 10] = 1,
    ) -> None:
        if not interaction.guild_id:
            return
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        if role is not None and (
            (callable(getattr(role, "is_default", None)) and role.is_default())
            or getattr(role, "guild", None) is None
            or interaction.guild is None
            or role.guild.id != interaction.guild.id
        ):
            await interaction.response.send_message(
                "❌ Invalid reviewer role: cannot use `@everyone` or a role from another server.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            rule = await service.set_review_rule(
                task_id=task_id,
                guild_id=str(interaction.guild_id),
                actor_id=uid,
                required_role_id=role.id if role else None,
                require_lead=require_lead,
                min_approvals=min_approvals,
                is_guild_admin=_is_guild_admin(interaction),
            )
        except service.AssignmentPermissionError:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        except (service.AssignmentError, ValueError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        role_txt = f"<@&{rule.required_role_id}>" if rule.required_role_id else "—"
        await interaction.followup.send(
            f"🛡️ {t('review_rule_saved', lang, task_id=task_id, role=role_txt, min_approvals=rule.min_approvals)}",
            ephemeral=True,
        )

    @assign_group.command(
        name="review",
        description="🔎 เปิดแผงรีวิวงาน (In_Review / Approve / Request Changes) / Open Peer Review panel",
    )
    @app_commands.guild_only()
    @app_commands.describe(task_id="รหัสงานที่ต้องการรีวิว / Task ID to review")
    @rate_limit_check("command")
    async def assign_review_cmd(self, interaction: discord.Interaction, task_id: int) -> None:
        if not interaction.guild_id:
            return
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        task_row = await db.afetchone(
            """SELECT task_id, owner_id, project_id, guild_id, COALESCE(is_private, FALSE) AS is_private
               FROM tasks WHERE task_id = $1 AND is_deleted = FALSE""",
            (task_id,),
        )
        if not task_row:
            await interaction.followup.send(t("task_not_found", lang, task_id=task_id), ephemeral=True)
            return

        is_admin = _is_guild_admin(interaction)
        actor_roles = [
            r.id for r in getattr(interaction.user, "roles", [])
            if not (callable(getattr(r, "is_default", None)) and r.is_default())
        ]
        task_gid = task_row.get("guild_id")
        proj_id = task_row.get("project_id")
        is_private = bool(task_row.get("is_private"))
        proj = None
        proj_fetched = False
        project_accessible = False
        if proj_id is not None:
            if is_admin:
                from collaboration import service as collab_service
                proj_fetched = True
                try:
                    proj = await collab_service.get_project(int(proj_id), gid)
                    project_accessible = True
                except Exception:
                    proj = None
            is_home_admin = bool(
                is_admin
                and proj is not None
                and getattr(proj, "guild_id", None) is not None
                and str(proj.guild_id) == gid
            )
        else:
            is_home_admin = bool(is_admin and bool(task_gid) and str(task_gid) == gid)
        authorized = (
            str(task_row.get("owner_id") or "") == uid
            or (is_home_admin and not is_private)
            or await service.is_user_assigned_to_task(task_id, uid, actor_roles)
        )
        if not authorized and proj_id is not None:
            from collaboration import service as collab_service
            try:
                if not proj_fetched:
                    proj = await collab_service.get_project(int(proj_id), gid)
                    project_accessible = True
                if proj is not None:
                    proj_home_admin = bool(
                        is_admin
                        and getattr(proj, "guild_id", None) is not None
                        and str(proj.guild_id) == gid
                    )
                    role = await collab_service.get_member_role(int(proj_id), uid)
                    if is_private:
                        if proj.owner_id == uid or proj_home_admin or role == "lead":
                            authorized = True
                    else:
                        if proj.owner_id == uid or proj_home_admin or role is not None:
                            authorized = True
            except Exception:
                pass
        if not authorized and not is_private and gid and (
            (bool(task_gid) and str(task_gid) == gid) or project_accessible
        ):
            rule_row = await db.afetchone(
                "SELECT required_role_id FROM task_review_rules WHERE task_id = $1",
                (task_id,),
            )
            req_role = (
                rule_row.get("required_role_id")
                if rule_row and hasattr(rule_row, "get")
                else (rule_row["required_role_id"] if rule_row else None)
            )
            if req_role is not None and int(req_role) in {int(r) for r in actor_roles}:
                authorized = True
        if not authorized:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return

        try:
            state = await service.get_review_state(task_id)
        except service.AssignmentError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        view = TaskReviewView(state, gid, lang)
        await interaction.followup.send(embed=view.make_embed(), view=view, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AssignmentsCog(bot))
