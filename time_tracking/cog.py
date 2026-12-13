"""
time_tracking/cog.py — Discord Slash Commands for Time Tracking, Timers, Capacity & Burnout Shield.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.database import db
from locales.i18n import t
from time_tracking import service
from time_tracking.views import (
    ActiveTimerControlsView,
    TimesheetExportView,
    build_capacity_embed,
    build_estimation_analytics_embed,
    build_timer_embed,
    build_timesheet_embed,
)
from utils.helpers import ensure_user, get_user_lang

log = logging.getLogger(__name__)


class TimeTrackingCog(commands.Cog, name="TimeTracking"):
    """Time Logging, Stopwatch Timers, Timesheets, Workload Capacity & Burnout Shield."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _get_authorized_task(
        self,
        interaction: discord.Interaction,
        task_id: int,
        *,
        require_write: bool = False,
    ) -> tuple[Optional[dict], Optional[str]]:
        """Ensure task exists and actor has permission to view or log time against it."""
        row = await db.fetchone(
            """SELECT task_id, task, owner_id, project_id, guild_id,
                      COALESCE(is_private, FALSE) AS is_private
               FROM tasks WHERE task_id = $1 AND is_deleted = FALSE""",
            (task_id,),
        )
        if not row:
            return None, "not_found"

        uid = str(interaction.user.id)
        if str(row.get("owner_id") or "") == uid:
            return dict(row), None

        from assignments import service as assign_service
        actor_roles = [r.id for r in getattr(interaction.user, "roles", [])]
        if await assign_service.is_user_assigned_to_task(task_id, uid, actor_roles):
            return dict(row), None

        proj_id = row.get("project_id")
        gid = str(interaction.guild_id) if interaction.guild_id else None
        if proj_id is not None and gid:
            from collaboration import service as collab_service
            is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
            try:
                project = await collab_service.get_project(int(proj_id), gid)
            except collab_service.ProjectNotFound:
                return None, "denied"
            is_home_admin = is_admin and str(project.guild_id) == gid
            if is_home_admin or project.owner_id == uid:
                return dict(row), None
            role = await collab_service.get_member_role(int(proj_id), uid)
            is_private = bool(row.get("is_private"))
            if is_private:
                if role in ("owner", "lead"):
                    return dict(row), None
                return None, "denied"
            allowed_roles = ("owner", "lead", "member") if require_write else ("owner", "lead", "member", "viewer")
            if role in allowed_roles:
                return dict(row), None

        return None, "denied"

    time_group = app_commands.Group(
        name="time",
        description="⏱️ Time tracking, stopwatch timers, and timesheet analytics",
    )
    timer_subgroup = app_commands.Group(
        name="timer",
        description="⏳ Live stopwatch timers for tasks",
        parent=time_group,
    )
    workload_group = app_commands.Group(
        name="workload",
        description="🛡️ Workload capacity management and Burnout Shield",
    )

    # ─────────────────────────────────────────────────────────────────────────
    # /time log
    # ─────────────────────────────────────────────────────────────────────────

    @time_group.command(
        name="log",
        description="⏱️ บันทึกเวลาการทำงานลงใน Task / Manually log time spent on a task",
    )
    @app_commands.describe(
        task_id="ID of the task to log time for",
        hours="Number of hours spent (e.g. 1.5)",
        note="Optional description of work done",
        is_billable="Whether this work is billable (defaults to true if project has budget)",
    )
    async def time_log(
        self,
        interaction: discord.Interaction,
        task_id: int,
        hours: float,
        note: Optional[str] = None,
        is_billable: Optional[bool] = None,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        import math
        if not math.isfinite(hours) or hours <= 0 or hours > 1000:
            await interaction.response.send_message("❌ Hours must be a finite number between 0.01 and 1000.", ephemeral=True)
            return

        # Check task existence and access authorization
        task_row, err_reason = await self._get_authorized_task(interaction, task_id, require_write=True)
        if err_reason == "not_found":
            await interaction.response.send_message(t("task_not_found", lang, task_id=task_id), ephemeral=True)
            return
        if err_reason == "denied" or not task_row:
            await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
            return

        entry = await service.log_time(
            task_id=task_id,
            user_id=uid,
            hours=hours,
            note=note,
            is_billable=is_billable,
        )

        embed = discord.Embed(
            title=f"✅ {t('time_logged_success', lang)}",
            description=f"Logged **{entry.hours_spent:.2f} hrs** on task **#{task_id}: {task_row['task'][:60]}**",
            color=0x2ECC71,
        )
        embed.add_field(name="💼 Type", value="Billable" if entry.is_billable else "Non-Billable", inline=True)
        if entry.note:
            embed.add_field(name="📝 Note", value=entry.note, inline=True)

        await interaction.response.send_message(embed=embed, ephemeral=bool(task_row.get("is_private")))

    # ─────────────────────────────────────────────────────────────────────────
    # /time timer (start / stop / status)
    # ─────────────────────────────────────────────────────────────────────────

    @timer_subgroup.command(
        name="start",
        description="▶️ เริ่มต้นจับเวลาการทำงาน (Stopwatch) / Start live stopwatch timer",
    )
    @app_commands.describe(
        task_id="ID of the task to time",
        note="Optional note on what you're working on",
    )
    async def timer_start(
        self,
        interaction: discord.Interaction,
        task_id: int,
        note: Optional[str] = None,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        task_row, err_reason = await self._get_authorized_task(interaction, task_id, require_write=True)
        if err_reason == "not_found":
            await interaction.response.send_message(t("task_not_found", lang, task_id=task_id), ephemeral=True)
            return
        if err_reason == "denied" or not task_row:
            await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
            return

        active = await service.get_active_timer(uid)
        if active:
            embed = build_timer_embed(interaction.user.display_name, active)
            view = ActiveTimerControlsView(uid, active)
            await interaction.response.send_message(
                content=f"⚠️ {t('time_timer_already_running', lang)} Stop or cancel your existing timer first:",
                embed=embed,
                view=view,
                ephemeral=True,
            )
            return

        timer = await service.start_timer(uid, task_id, note)
        embed = build_timer_embed(interaction.user.display_name, timer)
        view = ActiveTimerControlsView(uid, timer)
        await interaction.response.send_message(
            content=f"⏳ {t('time_timer_started', lang)}",
            embed=embed,
            view=view,
            ephemeral=bool(task_row.get("is_private")),
        )

    @timer_subgroup.command(
        name="stop",
        description="⏹️ หยุดและบันทึกเวลาที่จับได้ / Stop stopwatch timer and log time",
    )
    async def timer_stop(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        res = await service.stop_timer(uid)
        if not res:
            await interaction.response.send_message(
                f"ℹ️ {t('time_timer_none', lang)}",
                ephemeral=True,
            )
            return

        timer, entry = res
        priv_row = await db.fetchone(
            "SELECT COALESCE(is_private, FALSE) AS is_private FROM tasks WHERE task_id = $1",
            (timer.task_id,),
        )
        is_private = bool(priv_row["is_private"]) if priv_row else False
        embed = build_timer_embed(interaction.user.display_name, timer, is_stopped=True, logged_entry=entry)
        await interaction.response.send_message(
            content=f"✅ {t('time_timer_stopped', lang)}",
            embed=embed,
            ephemeral=is_private,
        )

    @timer_subgroup.command(
        name="status",
        description="🔍 ดูสถานะตัวจับเวลาที่กำลังเดินอยู่ / View currently running stopwatch timer",
    )
    async def timer_status(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        timer = await service.get_active_timer(uid)
        if not timer:
            await interaction.response.send_message(
                f"ℹ️ {t('time_timer_none', lang)}",
                ephemeral=True,
            )
            return

        embed = build_timer_embed(interaction.user.display_name, timer)
        view = ActiveTimerControlsView(uid, timer)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    # ─────────────────────────────────────────────────────────────────────────
    # /time timesheet
    # ─────────────────────────────────────────────────────────────────────────

    @time_group.command(
        name="timesheet",
        description="📊 ดูรายงานสรุปเวลาทำงานและส่งออก Timesheet / View & export timesheet",
    )
    @app_commands.describe(
        member="Team member to view timesheet for (defaults to yourself)",
        period="Time period to summarize",
    )
    @app_commands.choices(period=[
        app_commands.Choice(name="📅 Today (วันนี้)", value="today"),
        app_commands.Choice(name="📆 Past 7 Days (7 วันล่าสุด)", value="week"),
        app_commands.Choice(name="🗓️ Past 30 Days (30 วันล่าสุด)", value="month"),
        app_commands.Choice(name="♾️ All Time (ทั้งหมด)", value="all"),
    ])
    async def time_timesheet(
        self,
        interaction: discord.Interaction,
        member: Optional[discord.Member] = None,
        period: Optional[app_commands.Choice[str]] = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        target_user = member or interaction.user
        uid = str(target_user.id)
        caller_uid = str(interaction.user.id)
        lang = await get_user_lang(caller_uid)
        if uid == caller_uid and not getattr(target_user, "bot", False):
            await ensure_user(uid, lang)

        gid = str(interaction.guild_id) if interaction.guild_id else None
        period_key = period.value if period else "week"
        is_admin = bool(
            interaction.guild
            and getattr(getattr(interaction.user, "guild_permissions", None), "administrator", False) is True
        )
        timesheet = await service.get_user_timesheet(
            uid, period=period_key, guild_id=gid, viewer_id=caller_uid, is_guild_admin=is_admin
        )
        embed = build_timesheet_embed(target_user.display_name, timesheet, lang=lang)
        view = TimesheetExportView(timesheet, target_user.display_name, lang=lang, caller_id=caller_uid)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    # ─────────────────────────────────────────────────────────────────────────
    # /time estimation
    # ─────────────────────────────────────────────────────────────────────────

    @time_group.command(
        name="estimation",
        description="🎯 วิเคราะห์ความแม่นยำในการประเมินเวลา / Estimation Accuracy & Variance",
    )
    @app_commands.describe(
        project_id="Optional project ID to filter analytics",
        member="Optional team member to filter analytics",
    )
    async def time_estimation(
        self,
        interaction: discord.Interaction,
        project_id: Optional[int] = None,
        member: Optional[discord.Member] = None,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        target_uid = str(member.id) if member else None
        gid = str(interaction.guild_id) if interaction.guild_id else None

        is_admin = bool(
            interaction.guild
            and getattr(getattr(interaction.user, "guild_permissions", None), "administrator", False) is True
        )
        query_guild_id = gid
        query_is_admin = is_admin
        if project_id is not None:
            if not gid:
                await interaction.response.send_message(t("proj_guild_only", lang), ephemeral=True)
                return
            from collaboration import service as collab_service
            try:
                project = await collab_service.get_project(project_id, gid)
            except collab_service.ProjectNotFound:
                await interaction.response.send_message(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
                return
            is_home_admin = is_admin and str(project.guild_id) == gid
            if not is_home_admin and project.owner_id != uid:
                role = await collab_service.get_member_role(project_id, uid)
                if role is None:
                    await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
                    return
            query_guild_id = str(project.guild_id)
            query_is_admin = is_home_admin

        if not gid and not target_uid:
            target_uid = uid

        scope_title = (
            f"Project #{project_id}"
            if project_id
            else (f"Member: {member.display_name}" if member else (interaction.guild.name if interaction.guild else "Personal Tasks"))
        )
        data = await service.calculate_estimation_accuracy(
            project_id=project_id,
            user_id=target_uid,
            guild_id=query_guild_id,
            viewer_id=uid,
            is_guild_admin=query_is_admin,
        )

        embed = build_estimation_analytics_embed(data, scope_title=scope_title, lang=lang)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # ─────────────────────────────────────────────────────────────────────────
    # /workload (set-hours & capacity)
    # ─────────────────────────────────────────────────────────────────────────

    @workload_group.command(
        name="set-hours",
        description="⚙️ ตั้งค่าชั่วโมงความพร้อมทำงานต่อสัปดาห์ / Set your weekly capacity hours",
    )
    @app_commands.describe(hours="Available working hours per week (e.g. 35 or 40)")
    async def workload_set_hours(
        self,
        interaction: discord.Interaction,
        hours: float,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        try:
            saved = await service.set_user_capacity(uid, hours)
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        await interaction.followup.send(
            f"✅ {t('workload_capacity_set', lang, hours=f'{saved:.1f}')}",
            ephemeral=True,
        )

    @workload_group.command(
        name="capacity",
        description="🛡️ ตรวจสอบภาระงานของทีมและ Burnout Shield / Team capacity & Burnout Shield",
    )
    @app_commands.describe(
        project_id="Optional project ID to inspect member workload for",
        member="Optional member to inspect workload for",
    )
    async def workload_capacity(
        self,
        interaction: discord.Interaction,
        project_id: Optional[int] = None,
        member: Optional[discord.Member] = None,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message("❌ This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        guild_id = str(interaction.guild.id)

        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
        query_guild_id = guild_id
        if project_id is not None:
            from collaboration import service as collab_service
            try:
                project = await collab_service.get_project(project_id, guild_id)
            except collab_service.ProjectNotFound:
                await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
                return
            query_guild_id = str(project.guild_id)
            is_home_admin = is_admin and str(project.guild_id) == str(guild_id)
            if not is_home_admin and project.owner_id != uid:
                role = await collab_service.get_member_role(project_id, uid)
                if role is None:
                    await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                    return
            if member is not None:
                target_is_member = (
                    is_home_admin
                    or str(member.id) == project.owner_id
                    or await collab_service.get_member_role(project_id, str(member.id)) is not None
                )
                if not target_is_member:
                    await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                    return
        elif not is_admin:
            if member is not None and str(member.id) != uid:
                await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                return

        target_uids = [str(member.id)] if member else []
        if not target_uids and project_id:
            rows = await db.fetchall(
                "SELECT user_id FROM project_members WHERE project_id = $1 LIMIT 50",
                (project_id,),
            )
            target_uids = [str(r["user_id"]) for r in rows]
        elif not target_uids and not is_admin:
            target_uids = [uid]
        elif not target_uids:
            # Fetch active assignees in this guild
            rows = await db.fetchall(
                """
                SELECT DISTINCT ta.user_id
                FROM task_assignments ta
                JOIN tasks t ON ta.task_id = t.task_id
                JOIN projects p ON t.project_id = p.project_id
                WHERE p.guild_id = $1 AND t.status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') AND t.is_deleted = FALSE
                LIMIT 15
                """,
                (guild_id,),
            )
            target_uids = [str(r["user_id"]) for r in rows]
            if uid not in target_uids:
                target_uids.insert(0, uid)

        metrics_list = await service.calculate_members_workload_capacity(
            query_guild_id, target_uids, viewer_id=uid
        )

        scope_title = f"Project #{project_id}" if project_id else (f"Member: {member.display_name}" if member else interaction.guild.name)
        embed = build_capacity_embed(metrics_list, scope_title=scope_title, lang=lang)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @workload_group.command(
        name="assign",
        description="👥 มอบหมายงานให้สมาชิกในทีมพร้อมระบบ Burnout Shield / Assign task with Burnout Shield",
    )
    @app_commands.describe(
        task_id="Task ID to assign",
        member="Team member to assign to",
        project_id="Optional project ID (auto-detected if omitted)",
    )
    async def workload_assign(
        self,
        interaction: discord.Interaction,
        task_id: int,
        member: discord.Member,
        project_id: Optional[int] = None,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message("❌ This command can only be used in a server.", ephemeral=True)
            return

        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        guild = interaction.guild

        pid = project_id
        if pid is None:
            t_row = await db.fetchone(
                "SELECT project_id FROM tasks WHERE task_id = $1 AND is_deleted = FALSE",
                (task_id,),
            )
            if not t_row or not t_row["project_id"]:
                await interaction.response.send_message(f"❌ Task `#{task_id}` does not belong to a project.", ephemeral=True)
                return
            pid = int(t_row["project_id"])

        from collaboration import service as collab_service
        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
        try:
            task = await collab_service.assign_task(
                task_id=task_id,
                project_id=pid,
                guild_id=str(guild.id),
                assignee_id=str(member.id),
                actor_id=uid,
                is_guild_admin=is_admin,
            )
        except collab_service.ProjectNotFound:
            await interaction.response.send_message(t("proj_not_found", lang, project_id=pid), ephemeral=True)
            return
        except collab_service.TaskNotFound:
            await interaction.response.send_message(t("proj_task_not_found", lang, task_id=task_id), ephemeral=True)
            return
        except collab_service.ProjectPermissionError:
            await interaction.response.send_message(t("proj_no_permission", lang), ephemeral=True)
            return
        except collab_service.TaskBlocked as exc:
            blockers_str = ", ".join(f"#{b[0]} {b[1]}" for b in exc.blockers[:3])
            await interaction.response.send_message(t("proj_task_blocked", lang, blockers=blockers_str), ephemeral=True)
            return
        except collab_service.WipLimitExceeded as exc:
            await interaction.response.send_message(
                f"⚠️ WIP limit reached ({exc.current}/{exc.limit}).", ephemeral=True
            )
            return
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return

        response_text = f"✅ Assigned task **#{task_id}: {task.task[:60]}** to {member.mention}."
        if task.burnout_warning:
            bw = task.burnout_warning
            pct_val = f"{bw['workload_pct']:.0f}"
            burnout_text = t("workload_burnout_warning", lang, member=member.display_name, pct=pct_val)
            response_text += f"\n\n⚠️ **{burnout_text}**"

        await interaction.response.send_message(response_text, ephemeral=bool(getattr(task, "is_private", False)))

    @workload_group.command(
        name="contention",
        description="🔥 ตรวจคอขวดภาระงานข้ามโปรเจกต์ (+ Federation) 7–14 วัน / Cross-project contention",
    )
    @app_commands.describe(
        days="Lookahead horizon in days (7–14, default: 14)",
        member="Optional server member to inspect (scoped to current server & linked federated projects)",
    )
    @app_commands.choices(
        days=[
            app_commands.Choice(name="Next 7 days", value=7),
            app_commands.Choice(name="Next 10 days", value=10),
            app_commands.Choice(name="Next 14 days (Default)", value=14),
        ]
    )
    async def workload_contention(
        self,
        interaction: discord.Interaction,
        days: int = 14,
        member: Optional[discord.Member] = None,
    ) -> None:
        """Cross-project & federation workload bottleneck detector (Gen 6.0 Feature 8)."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        target_uid = str(member.id) if member is not None else uid
        target_name = member.display_name if member is not None else interaction.user.display_name
        guild_id = str(interaction.guild_id) if interaction.guild_id else None

        from forecasting import service as forecast_service
        from forecasting.renderer import render_contention_chart

        try:
            report = await forecast_service.analyze_workload_contention(
                target_user_id=target_uid,
                viewer_user_id=uid,
                guild_id=guild_id,
                days=days,
            )
        except PermissionError:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return

        png_buf = await asyncio.to_thread(render_contention_chart, report, target_name)

        bn_cnt = len(report.bottleneck_days)
        color = 0xED4245 if bn_cnt > 0 else (0xFEE75C if any(s.is_tight for s in report.slots) else 0x57F287)
        scope_note = "All Personal + Projects + Federated" if report.cross_guild_scoped else "Current Server + Linked Federated Projects"

        embed = discord.Embed(
            title=f"🔥 {t('workload_contention_title', lang)} — {target_name}",
            description=(
                f"**Scope:** {scope_note} · **Horizon:** `{report.horizon_days}d` (`{report.timezone}`)\n"
                f"**Tasks Scanned:** `{report.total_active_tasks}` across `{report.projects_scanned}` project(s) "
                f"(`{report.federated_projects_used}` federated)"
            ),
            color=color,
        )
        embed.add_field(
            name="🧠 Bayesian Calibration (F103)",
            value=f"Multiplier: **{report.bias.multiplier:.2f}x**\nSamples: `{report.bias.sample_count}` tasks",
            inline=True,
        )
        embed.add_field(
            name="⚡ Poisson Interrupt Buffer (F126)",
            value=f"Reserve: **+{report.interrupt_buffer.buffer_hours_per_day:.1f}h/day**\nArrival λ: `{report.interrupt_buffer.daily_arrival_rate:.2f}/d`",
            inline=True,
        )
        embed.add_field(
            name="🛡️ Capacity Baseline",
            value=f"**{report.daily_capacity_hours:.1f}h/day**\n(`{report.weekly_capacity_hours:.0f}h/week`)",
            inline=True,
        )

        if report.bottleneck_days:
            bn_lines = [
                f"• 🔴 **{s.day_label}** — `{s.total_load_hours:.1f}h / {s.capacity_hours:.1f}h` (**{s.utilization_pct:.0f}%**, `{s.due_task_count}` due) · {', '.join(s.project_names[:3])}"
                for s in report.bottleneck_days[:6]
            ]
            embed.add_field(
                name=f"🚨 Bottleneck Days Detected ({bn_cnt})",
                value="\n".join(bn_lines),
                inline=False,
            )
        else:
            embed.add_field(
                name="✅ Bottleneck Status",
                value=t("workload_contention_clear", lang, days=report.horizon_days),
                inline=False,
            )

        embed.set_image(url="attachment://workload_contention.png")
        embed.set_footer(text=t("forecast_footer", lang))

        await interaction.followup.send(
            embed=embed,
            file=discord.File(png_buf, filename="workload_contention.png"),
            ephemeral=True,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Feature 48: /workload chart — Team Capacity vs Burnout Chart PNG + Jain/Gini
    # ─────────────────────────────────────────────────────────────────────────

    @workload_group.command(
        name="chart",
        description="📊 Render Team Capacity vs 100% Burnout Chart PNG (Jain's Fairness & Gini)",
    )
    @app_commands.describe(
        project_id="Optional project ID to chart team workload balance",
    )
    async def workload_chart(
        self,
        interaction: discord.Interaction,
        project_id: Optional[int] = None,
    ) -> None:
        from visualization.studio_math import compute_workload_fairness
        from visualization.studio_renderers import render_workload_capacity_png

        if not interaction.guild:
            await interaction.response.send_message("❌ This command can only be used in a server.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        guild_id = str(interaction.guild.id)
        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator

        scope_title = interaction.guild.name
        query_guild_id = guild_id
        target_uids: list[str] = []
        if project_id is not None:
            from collaboration import service as collab_service
            try:
                project = await collab_service.get_project(project_id, guild_id)
            except collab_service.ProjectNotFound:
                await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
                return
            query_guild_id = str(project.guild_id)
            is_home_admin = is_admin and str(project.guild_id) == guild_id
            if not is_home_admin and project.owner_id != uid:
                role = await collab_service.get_member_role(project_id, uid)
                if role is None:
                    await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                    return
            scope_title = f"{project.emoji} {project.name}"
            rows = await db.fetchall(
                "SELECT user_id FROM project_members WHERE project_id = $1 LIMIT 30",
                (project_id,),
            )
            target_uids = [str(r["user_id"]) for r in (rows or [])]
        elif not is_admin:
            target_uids = [uid]
        else:
            rows = await db.fetchall(
                """
                SELECT DISTINCT ta.user_id
                  FROM task_assignments ta
                  JOIN tasks t ON ta.task_id = t.task_id
                  JOIN projects p ON t.project_id = p.project_id
                 WHERE p.guild_id = $1 AND t.status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') AND t.is_deleted = FALSE
                 LIMIT 20
                """,
                (guild_id,),
            )
            target_uids = [str(r["user_id"]) for r in (rows or [])]
            if uid not in target_uids:
                target_uids.insert(0, uid)

        metrics_list = await service.calculate_members_workload_capacity(query_guild_id, target_uids)
        if not metrics_list:
            await interaction.followup.send(t("viz_workload_empty", lang), ephemeral=True)
            return

        fairness = compute_workload_fairness([m.workload_pct for m in metrics_list])
        name_map = {}
        for m in metrics_list:
            if m.user_id.isdigit():
                mem = interaction.guild.get_member(int(m.user_id))
                if mem:
                    name_map[m.user_id] = mem.display_name

        png_buf = await asyncio.to_thread(
            render_workload_capacity_png,
            scope_title,
            metrics_list,
            fairness,
            name_map=name_map,
        )
        overloaded = sum(1 for m in metrics_list if m.is_overloaded)
        embed = discord.Embed(
            title=f"📊 {t('viz_workload_chart_title', lang)} — {scope_title}",
            description=(
                f"**Members Analyzed:** `{len(metrics_list)}` · **Overloaded (>=100%):** `{overloaded}`\n"
                f"**Jain's Fairness Index (F107):** `{fairness.jain_index:.3f}` · "
                f"**Gini Coefficient:** `{fairness.gini_coeff:.3f}` (**{fairness.balance_label}**)"
            ),
            color=0xED4245 if overloaded > 0 else 0x57F287,
        )
        embed.set_image(url="attachment://workload_capacity.png")
        await interaction.followup.send(embed=embed, file=discord.File(png_buf, filename="workload_capacity.png"))


async def setup(bot: commands.Bot) -> None:
    """Register TimeTrackingCog."""
    await bot.add_cog(TimeTrackingCog(bot))

