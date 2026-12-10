"""
history_reporting/cog.py — Slash commands /history and /retrospective
"""
from __future__ import annotations

import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.database import db
from core.security import rate_limit_check
from history_reporting import service as history_service
from history_reporting.views import (
    ArchiveSearchView,
    TaskHistoryView,
    TaskRevisionDiffView,
    WeeklyRetrospectiveView,
)
from locales.i18n import t
from utils.helpers import ensure_user, get_user_lang, progress_bar

log = logging.getLogger(__name__)


async def _history_task_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[int]]:
    """Autocomplete user or guild project tasks for /history log and /history diff."""
    uid = str(interaction.user.id)
    gid = str(interaction.guild.id) if interaction.guild else None
    try:
        if current:
            if gid:
                rows = await db.afetchall(
                    """SELECT t.task_id, t.task, t.status
                       FROM tasks t
                       WHERE t.is_deleted = FALSE
                         AND (
                             t.owner_id = $1
                             OR (
                                 t.guild_id = $2
                                 AND t.project_id IS NOT NULL
                                 AND COALESCE(is_private, FALSE) = FALSE
                                 AND (
                                     EXISTS (SELECT 1 FROM projects p WHERE p.project_id = t.project_id AND p.owner_id = $1)
                                     OR EXISTS (SELECT 1 FROM project_members pm WHERE pm.project_id = t.project_id AND pm.user_id = $1)
                                 )
                             )
                         )
                         AND (t.task ILIKE $3 OR CAST(t.task_id AS TEXT) ILIKE $3)
                       ORDER BY t.updated_at DESC
                       LIMIT 25""",
                    (uid, gid, f"%{current}%"),
                )
            else:
                rows = await db.afetchall(
                    """SELECT task_id, task, status
                       FROM tasks
                       WHERE is_deleted = FALSE
                         AND owner_id = $1
                         AND (task ILIKE $2 OR CAST(task_id AS TEXT) ILIKE $2)
                       ORDER BY updated_at DESC
                       LIMIT 25""",
                    (uid, f"%{current}%"),
                )
        else:
            if gid:
                rows = await db.afetchall(
                    """SELECT t.task_id, t.task, t.status
                       FROM tasks t
                       WHERE t.is_deleted = FALSE
                         AND (
                             t.owner_id = $1
                             OR (
                                 t.guild_id = $2
                                 AND t.project_id IS NOT NULL
                                 AND COALESCE(is_private, FALSE) = FALSE
                                 AND (
                                     EXISTS (SELECT 1 FROM projects p WHERE p.project_id = t.project_id AND p.owner_id = $1)
                                     OR EXISTS (SELECT 1 FROM project_members pm WHERE pm.project_id = t.project_id AND pm.user_id = $1)
                                 )
                             )
                         )
                       ORDER BY t.updated_at DESC
                       LIMIT 25""",
                    (uid, gid),
                )
            else:
                rows = await db.afetchall(
                    """SELECT task_id, task, status
                       FROM tasks
                       WHERE is_deleted = FALSE AND owner_id = $1
                       ORDER BY updated_at DESC
                       LIMIT 25""",
                    (uid,),
                )
        return [
            app_commands.Choice(
                name=f"#{r['task_id']} — {str(r['task'])[:65]} ({r['status']})"[:100],
                value=int(r["task_id"]),
            )
            for r in (rows or [])
        ]
    except Exception:
        return []


class HistoryReportingCog(commands.Cog, name="HistoryReporting"):
    """Audit Trail, Revision Diff & Rollback, and Weekly Retrospective commands."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    history = app_commands.Group(
        name="history",
        description="📜 ประวัติการแก้ไขงานและเปรียบเทียบเวอร์ชัน / Task audit history & revision diff",
    )

    @history.command(
        name="log",
        description="📜 ดูประวัติการแก้ไขและกิจกรรมของ Task / View task audit trail & history",
    )
    @app_commands.describe(task_id="รหัสงาน / Task ID number")
    @app_commands.autocomplete(task_id=_history_task_autocomplete)
    @rate_limit_check("command")
    async def history_log_cmd(self, interaction: discord.Interaction, task_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        is_admin = bool(
            interaction.user.guild_permissions.administrator
            if (interaction.guild and hasattr(interaction.user, "guild_permissions"))
            else False
        )
        gid = str(interaction.guild.id) if interaction.guild else None

        history = await history_service.get_task_audit_history(
            task_id, uid, is_guild_admin=is_admin, guild_id=gid
        )
        if not history:
            await interaction.followup.send(
                t("history_not_found_or_denied", lang, task_id=task_id),
                ephemeral=True,
            )
            return

        view = TaskHistoryView(history=history, user_id=uid, lang=lang, guild_id=gid)
        await interaction.followup.send(embed=view.make_embed(), view=view, ephemeral=True)

    @history.command(
        name="diff",
        description="🔀 เปรียบเทียบคำอธิบายงานแบบ Git Diff และย้อนเวอร์ชัน / Diff & rollback task description",
    )
    @app_commands.describe(
        task_id="รหัสงาน / Task ID number",
        revision_id="หมายเลข Revision (ไม่ระบุ = ล่าสุด) / Revision ID (optional, defaults to latest)",
    )
    @app_commands.autocomplete(task_id=_history_task_autocomplete)
    @rate_limit_check("command")
    async def history_diff_cmd(
        self,
        interaction: discord.Interaction,
        task_id: int,
        revision_id: Optional[int] = None,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        is_admin = bool(
            interaction.user.guild_permissions.administrator
            if (interaction.guild and hasattr(interaction.user, "guild_permissions"))
            else False
        )
        gid = str(interaction.guild.id) if interaction.guild else None

        diff_res = await history_service.get_revision_diff(
            task_id=task_id,
            user_id=uid,
            revision_id=revision_id,
            is_guild_admin=is_admin,
            guild_id=gid,
        )
        if diff_res is None:
            await interaction.followup.send(
                t("history_not_found_or_denied", lang, task_id=task_id),
                ephemeral=True,
            )
            return

        view = TaskRevisionDiffView(
            diff_result=diff_res,
            user_id=uid,
            lang=lang,
            is_guild_admin=is_admin,
            guild_id=gid,
        )
        await interaction.followup.send(embed=view.make_embed(), view=view, ephemeral=True)

    @history.command(
        name="archive",
        description="🕰️ ค้นหางานเก่าในคลัง Archive (>90 วัน) และกู้คืนในคลิกเดียว / Search & unarchive old tasks",
    )
    @app_commands.describe(
        query="คำค้นหาชื่อ/รายละเอียด/Metadata ของงานเก่า / Search keyword in archived tasks",
        tag="กรองตามแท็ก / Optional tag filter",
    )
    @rate_limit_check("search")
    async def history_archive_cmd(
        self,
        interaction: discord.Interaction,
        query: Optional[str] = None,
        tag: Optional[str] = None,
    ) -> None:
        """Gen 6.0 Feature 65: Archive Time-Travel Search & One-Click Unarchive."""
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        is_admin = bool(
            interaction.guild
            and hasattr(interaction.user, "guild_permissions")
            and interaction.user.guild_permissions.administrator
        )
        gid = str(interaction.guild.id) if interaction.guild else None

        from recovery import janitor
        items = await janitor.search_archived_tasks(
            uid,
            guild_id=gid,
            query=query,
            tag=tag,
            limit=20,
            is_guild_admin=is_admin,
        )
        view = ArchiveSearchView(
            items,
            uid,
            lang,
            guild_id=gid,
            is_guild_admin=is_admin,
            query=query,
        )
        await interaction.followup.send(embed=view.make_embed(), view=view, ephemeral=True)

    @app_commands.command(
        name="retrospective",
        description="🌅 ดูรายงานสรุปย้อนหลังประจำสัปดาห์ / View weekly retrospective self-digest",
    )
    @rate_limit_check("command")
    async def retrospective_cmd(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        retro_data = await history_service.get_weekly_retrospective_data(uid)

        embed = discord.Embed(
            title=f"🌅 {t('retro_title', lang, week=retro_data.week_str)}",
            description=f"> {retro_data.coaching_tip}",
            color=0x6366f1,
        )

        # Progress Bar
        pbar = progress_bar(retro_data.completed_tasks, retro_data.total_tasks)
        embed.add_field(
            name=t("retro_completion_rate", lang),
            value=f"**{retro_data.completion_rate}%** ({retro_data.completed_tasks}/{retro_data.total_tasks})\n{pbar}",
            inline=False,
        )

        # Snooze Bottleneck Analysis
        if retro_data.top_snoozed_tasks:
            snooze_lines = [
                f"• **{str(t_info['name'])[:80]}** — {t('retro_snoozed_times', lang, count=t_info['snooze_count'])}"
                for t_info in retro_data.top_snoozed_tasks[:5]
            ]
            embed.add_field(
                name=f"⏰ {t('retro_snooze_bottlenecks', lang)} ({retro_data.snooze_count_total} total)"[:256],
                value="\n".join(snooze_lines)[:1024],
                inline=False,
            )
        else:
            embed.add_field(
                name=f"⏰ {t('retro_snooze_bottlenecks', lang)}"[:256],
                value=f"*{t('retro_no_snoozes', lang)}*"[:1024],
                inline=False,
            )

        # Overdue Carryovers
        if retro_data.overdue_carryover_tasks:
            carry_lines = [
                f"• [P{t_info['priority']}] **#{t_info['task_id']}** {str(t_info['task'])[:80]} *(due {t_info['deadline']})*"
                for t_info in retro_data.overdue_carryover_tasks[:5]
            ]
            if len(retro_data.overdue_carryover_tasks) > 5:
                carry_lines.append(f"... +{len(retro_data.overdue_carryover_tasks) - 5} more")
            embed.add_field(
                name=f"⚠️ {t('retro_overdue_carryovers', lang)} ({len(retro_data.overdue_carryover_tasks)})"[:256],
                value="\n".join(carry_lines)[:1024],
                inline=False,
            )

        # Category Distribution
        if retro_data.category_distribution:
            cat_lines = [
                f"`{str(cname)[:40]}`: {cnt}"
                for cname, cnt in sorted(retro_data.category_distribution.items(), key=lambda x: -x[1])[:5]
            ]
            embed.add_field(
                name=f"🏷️ {t('retro_category_breakdown', lang)}"[:256],
                value=" • ".join(cat_lines)[:1024],
                inline=False,
            )

        embed.set_footer(text=t("retro_footer", lang))
        view = WeeklyRetrospectiveView(user_id=uid, lang=lang)

        await interaction.followup.send(embed=embed, view=view, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(HistoryReportingCog(bot))
