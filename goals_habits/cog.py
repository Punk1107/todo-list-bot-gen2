"""
goals_habits/cog.py — Discord Slash Commands for Pillar 6 (OKRs & Dedicated Habit Tracker 2.0).

Command Groups:
  /goal create | kr | update | link | view
  /habit create | check | stack | skip | calendar | list
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.security import rate_limit_check
from goals_habits import habit_service, okr_service, views as gh_views
from goals_habits.renderer import render_habit_calendar_png
from locales.i18n import t
from portal.service import verify_project_access
from utils.helpers import ensure_user, get_user_lang, get_user_timezone

log = logging.getLogger(__name__)


class GoalsHabitsCog(commands.Cog, name="Goals & Habits"):
    """Multi-Tier Goals (OKRs), Auto-Linked Telemetry & Dedicated Habit Tracker 2.0."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    goal_group = app_commands.Group(
        name="goal",
        description="🎯 Multi-tier OKR goals, auto-linked Key Results & OLS trajectory analytics",
    )
    habit_group = app_commands.Group(
        name="habit",
        description="✨ Dedicated Habit Tracker 2.0: Positive/Quit, Stacking Chains & Matrix PNG",
    )

    # ─────────────────────────────────────────────────────────────────────────
    # /goal Group — Features 29 & 30
    # ─────────────────────────────────────────────────────────────────────────

    @goal_group.command(
        name="create",
        description="🎯 Create a Personal, Project, or Guild Objective (Monthly/Quarterly/Yearly)",
    )
    @app_commands.describe(
        title="Objective title (e.g. Ship Gen 6.0 with 99.5% reliability)",
        scope="Objective tier: personal, project, or guild",
        cycle="Cycle duration: monthly, quarterly, or yearly",
        project_id="Project ID (required when scope is project)",
        days="Optional custom cycle length in days (7-365)",
    )
    @app_commands.choices(
        scope=[
            app_commands.Choice(name="👤 Personal", value="personal"),
            app_commands.Choice(name="📁 Project", value="project"),
            app_commands.Choice(name="🏰 Guild / Server", value="guild"),
        ],
        cycle=[
            app_commands.Choice(name="Monthly", value="monthly"),
            app_commands.Choice(name="Quarterly", value="quarterly"),
            app_commands.Choice(name="Yearly", value="yearly"),
        ],
    )
    @rate_limit_check("command")
    async def goal_create(
        self,
        interaction: discord.Interaction,
        title: str,
        scope: str = "personal",
        cycle: str = "quarterly",
        project_id: Optional[int] = None,
        days: Optional[int] = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        gid = str(interaction.guild_id) if interaction.guild_id else None

        if scope == "guild" and not gid:
            await interaction.followup.send(t("proj_guild_only", lang), ephemeral=True)
            return
        if scope == "project":
            if project_id is None:
                await interaction.followup.send("❌ Please specify `project_id` for a project Objective.", ephemeral=True)
                return
            is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
            try:
                await verify_project_access(
                    project_id, uid, guild_id=gid, is_guild_admin=is_admin, require_write=True
                )
            except (PermissionError, ValueError) as exc:
                await interaction.followup.send(f"❌ {exc}", ephemeral=True)
                return

        try:
            obj = await okr_service.create_objective(
                uid,
                title,
                scope_type=scope,
                guild_id=gid if scope in ("guild", "project") else None,
                project_id=project_id if scope == "project" else None,
                cycle_type=cycle,
                days=days,
            )
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        await interaction.followup.send(
            t(
                "goal_created",
                lang,
                obj_id=obj.objective_id,
                title=obj.title,
                scope=obj.scope_type,
                end_date=obj.end_date.isoformat(),
            ),
            ephemeral=True,
        )

    @goal_group.command(
        name="kr",
        description="📌 Add a Key Result (Numeric, Percentage, Binary, or Time Budget) to an Objective",
    )
    @app_commands.describe(
        objective_id="Target Objective ID",
        title="Key Result title (e.g. Complete 40 focus hours)",
        kr_type="Metric type: numeric, percentage, binary, or time_budget",
        target="Target value (default: 100; ignored for binary)",
        unit="Optional display unit (e.g. tasks, hrs, PRs)",
        weight="Relative weight for Objective rollup (0.1-10, default: 1.0)",
    )
    @app_commands.choices(
        kr_type=[
            app_commands.Choice(name="Numeric Target (0 -> N)", value="numeric"),
            app_commands.Choice(name="Percentage (0% -> 100%)", value="percentage"),
            app_commands.Choice(name="Binary Milestone (0/1)", value="binary"),
            app_commands.Choice(name="Time Budget (Hours)", value="time_budget"),
        ]
    )
    @rate_limit_check("command")
    async def goal_kr(
        self,
        interaction: discord.Interaction,
        objective_id: int,
        title: str,
        kr_type: str = "numeric",
        target: float = 100.0,
        unit: str = "",
        weight: float = 1.0,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        try:
            kr = await okr_service.add_key_result(
                objective_id,
                uid,
                title,
                kr_type=kr_type,
                target_value=target,
                unit=unit,
                weight=weight,
            )
        except (PermissionError, ValueError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        await interaction.followup.send(
            t(
                "goal_kr_added",
                lang,
                kr_id=kr.kr_id,
                obj_id=kr.objective_id,
                title=kr.title,
                target=f"{kr.target_value:g} {kr.unit}".strip(),
            ),
            ephemeral=True,
        )

    @goal_group.command(
        name="update",
        description="📈 Update the current progress value of a Key Result",
    )
    @app_commands.describe(
        kr_id="Key Result ID to update",
        value="New current value (use 1 for completed binary milestones)",
    )
    @rate_limit_check("command")
    async def goal_update(
        self,
        interaction: discord.Interaction,
        kr_id: int,
        value: float,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        try:
            kr = await okr_service.update_key_result_value(kr_id, uid, value)
        except (PermissionError, ValueError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        await interaction.followup.send(
            t(
                "goal_kr_updated",
                lang,
                kr_id=kr.kr_id,
                title=kr.title,
                pct=f"{kr.progress_pct:.1f}",
                val=f"{kr.current_value:g}/{kr.target_value:g} {kr.unit}".strip(),
            ),
            ephemeral=True,
        )

    @goal_group.command(
        name="link",
        description="🔗 Auto-link a Key Result to live PostgreSQL telemetry (tasks, focus, kudos)",
    )
    @app_commands.describe(
        kr_id="Key Result ID to auto-link",
        source="Live telemetry source (project_tasks, tag_tasks, focus_hours, peer_kudos)",
        project_id="Project ID (required for project_tasks; optional for tag_tasks)",
        tag="Task tag to track (required for tag_tasks)",
    )
    @app_commands.choices(
        source=[
            app_commands.Choice(name="📁 Project Tasks Progress", value="project_tasks"),
            app_commands.Choice(name="🏷️ Tagged Tasks Progress", value="tag_tasks"),
            app_commands.Choice(name="⏱️ Focus Hours (Cycle Window)", value="focus_hours"),
            app_commands.Choice(name="💖 Peer Kudos Count", value="peer_kudos"),
        ]
    )
    @rate_limit_check("command")
    async def goal_link(
        self,
        interaction: discord.Interaction,
        kr_id: int,
        source: str,
        project_id: Optional[int] = None,
        tag: Optional[str] = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        gid = str(interaction.guild_id) if interaction.guild_id else None

        if project_id is not None:
            is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
            try:
                await verify_project_access(
                    project_id, uid, guild_id=gid, is_guild_admin=is_admin, require_write=True
                )
            except (PermissionError, ValueError) as exc:
                await interaction.followup.send(f"❌ {exc}", ephemeral=True)
                return

        try:
            kr = await okr_service.link_key_result_telemetry(
                kr_id,
                uid,
                source,
                project_id=project_id,
                tag=tag,
                guild_id=gid,
            )
        except (PermissionError, ValueError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        await interaction.followup.send(
            t(
                "goal_kr_linked",
                lang,
                kr_id=kr.kr_id,
                source=source,
                pct=f"{kr.progress_pct:.1f}",
            ),
            ephemeral=True,
        )

    @goal_group.command(
        name="view",
        description="📊 View OKR dashboard with OLS Trajectory (F112) & Spearman Habit Impact (F129)",
    )
    @app_commands.describe(
        objective_id="Optional specific Objective ID to inspect",
        project_id="Optional project ID to filter project OKRs",
    )
    @rate_limit_check("command")
    async def goal_view(
        self,
        interaction: discord.Interaction,
        objective_id: Optional[int] = None,
        project_id: Optional[int] = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        gid = str(interaction.guild_id) if interaction.guild_id else None

        is_admin = bool(
            isinstance(interaction.user, discord.Member)
            and interaction.user.guild_permissions.administrator
        )
        objs = await okr_service.get_objectives_dashboard(
            uid,
            objective_id=objective_id,
            guild_id=gid,
            project_id=project_id,
            sync_telemetry=True,
            is_guild_admin=is_admin,
        )
        if not objs:
            await interaction.followup.send(t("goal_none", lang), ephemeral=True)
            return

        embeds = [gh_views.build_okr_embed(o) for o in objs[:3]]
        view = (
            gh_views.GoalOkrView(uid, objs[0].objective_id, guild_id=gid, is_guild_admin=is_admin)
            if len(objs) == 1
            else None
        )
        if view is not None:
            await interaction.followup.send(embeds=embeds, view=view, ephemeral=True)
        else:
            await interaction.followup.send(embeds=embeds, ephemeral=True)

    # ─────────────────────────────────────────────────────────────────────────
    # /habit Group — Features 31, 32, 33, 34
    # ─────────────────────────────────────────────────────────────────────────

    @habit_group.command(
        name="create",
        description="✨ Create a Positive or Quit habit (Daily, Specific Weekdays, or Weekly Quota)",
    )
    @app_commands.describe(
        name="Habit name (e.g. Read 20 pages, No late caffeine)",
        habit_type="Positive (build daily) or Quit (track clean abstinence streak)",
        frequency="Schedule type: daily, weekdays, or weekly_quota",
        weekdays="Target weekdays for weekdays mode (e.g. mon,wed,fri)",
        weekly_quota="Target sessions per week for weekly_quota mode (1-7)",
        rest_days="Optional rest days that preserve streak (e.g. sat,sun)",
        grace_tokens="Monthly Grace Skip Tokens allowed without breaking streak (0-10)",
        emoji="Optional custom emoji for this habit",
    )
    @app_commands.choices(
        habit_type=[
            app_commands.Choice(name="🌱 Positive Habit (Build)", value="positive"),
            app_commands.Choice(name="🚫 Quit / Abstinence Habit", value="quit"),
        ],
        frequency=[
            app_commands.Choice(name="Daily", value="daily"),
            app_commands.Choice(name="Specific Weekdays (e.g. Mon/Wed/Fri)", value="weekdays"),
            app_commands.Choice(name="Weekly Quota (N times/week)", value="weekly_quota"),
        ],
    )
    @rate_limit_check("command")
    async def habit_create(
        self,
        interaction: discord.Interaction,
        name: str,
        habit_type: str = "positive",
        frequency: str = "daily",
        weekdays: Optional[str] = None,
        weekly_quota: int = 3,
        rest_days: Optional[str] = None,
        grace_tokens: int = 2,
        emoji: str = "✨",
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        try:
            h = await habit_service.create_habit(
                uid,
                name,
                emoji=emoji,
                habit_type=habit_type,
                freq_type=frequency,
                weekdays_csv=weekdays,
                weekly_quota=weekly_quota if frequency == "weekly_quota" else 7,
                rest_days_csv=rest_days,
                grace_tokens_per_month=grace_tokens,
            )
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        await interaction.followup.send(
            t(
                "habit2_created",
                lang,
                habit_id=h.habit_id,
                emoji=h.emoji,
                name=h.name,
                freq=h.freq_type,
                grace=h.grace_tokens_per_month,
            ),
            ephemeral=True,
        )

    @habit_group.command(
        name="check",
        description="✅ Check in a habit (or open interactive stackable check-in board)",
    )
    @app_commands.describe(
        habit_id="Optional Habit ID to check in immediately (omit for interactive panel)",
        relapsed="Set True only if recording a relapse on a Quit habit",
    )
    @rate_limit_check("command")
    async def habit_check(
        self,
        interaction: discord.Interaction,
        habit_id: Optional[int] = None,
        relapsed: bool = False,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        tz = await get_user_timezone(uid)

        highlighted_id: Optional[int] = None
        banner = ""
        if habit_id is not None:
            try:
                res = await habit_service.check_in_habit(
                    uid,
                    habit_id,
                    status="relapsed" if relapsed else "done",
                    tz_name=tz,
                )
            except ValueError as exc:
                await interaction.followup.send(f"❌ {exc}", ephemeral=True)
                return
            banner = t("habit2_checked_in", lang, name=res.habit.name, streak=res.habit.current_streak)
            if not relapsed and res.next_in_stack is not None and res.next_in_stack.today_status != "done":
                highlighted_id = res.next_in_stack.habit_id
                banner += "\n" + t("habit2_stack_next_hint", lang, next_name=res.next_in_stack.name)

        habits = await habit_service.list_user_habits(uid, tz_name=tz)
        if not habits:
            await interaction.followup.send(t("habit2_empty", lang), ephemeral=True)
            return

        view = gh_views.HabitCheckView(uid, habits, highlighted_habit_id=highlighted_id)
        embed = gh_views.build_habit_board_embed(habits, highlighted_habit_id=highlighted_id, banner_note=banner)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    @habit_group.command(
        name="stack",
        description="⛓️ Link two habits into a Habit Stacking chain (Habit A -> Habit B)",
    )
    @app_commands.describe(
        habit_id="Anchor Habit ID (completed first)",
        next_habit_id="Follow-up Habit ID to highlight next (omit to unlink)",
    )
    @rate_limit_check("command")
    async def habit_stack(
        self,
        interaction: discord.Interaction,
        habit_id: int,
        next_habit_id: Optional[int] = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        try:
            anchor, nxt = await habit_service.set_habit_stack(uid, habit_id, next_habit_id)
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        if nxt is None:
            await interaction.followup.send(t("habit2_stack_cleared", lang, name=anchor.name), ephemeral=True)
        else:
            await interaction.followup.send(
                t("habit2_stack_linked", lang, first=anchor.name, second=nxt.name),
                ephemeral=True,
            )

    @habit_group.command(
        name="skip",
        description="🛡️ Use a monthly Grace Skip Token on a habit without breaking your streak",
    )
    @app_commands.describe(
        habit_id="Habit ID to apply a Grace Skip Token for today",
        note="Optional reason (e.g. Sick day, traveling)",
    )
    @rate_limit_check("command")
    async def habit_skip(
        self,
        interaction: discord.Interaction,
        habit_id: int,
        note: str = "",
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        tz = await get_user_timezone(uid)
        try:
            res = await habit_service.check_in_habit(
                uid,
                habit_id,
                status="skipped",
                note=note,
                tz_name=tz,
            )
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        await interaction.followup.send(
            t(
                "habit2_skipped",
                lang,
                name=res.habit.name,
                streak=res.habit.current_streak,
                left=res.habit.grace_remaining,
            ),
            ephemeral=True,
        )

    @habit_group.command(
        name="calendar",
        description="🗓️ Render your Monthly Habit Calendar Matrix Heatmap Card PNG",
    )
    @app_commands.describe(
        month="Optional month number 1-12 (defaults to current month)",
        year="Optional 4-digit year (defaults to current year)",
    )
    @rate_limit_check("command")
    async def habit_calendar(
        self,
        interaction: discord.Interaction,
        month: Optional[int] = None,
        year: Optional[int] = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        tz = await get_user_timezone(uid)

        matrix = await habit_service.build_monthly_habit_matrix(uid, year=year, month=month, tz_name=tz)
        if not matrix.rows:
            await interaction.followup.send(t("habit2_empty", lang), ephemeral=True)
            return

        png_buf = await asyncio.to_thread(render_habit_calendar_png, matrix, interaction.user.display_name)
        file = discord.File(fp=png_buf, filename="habit_calendar.png")
        embed = discord.Embed(
            title=f"🗓️ {t('habit2_calendar_title', lang)} — {matrix.month_label}",
            description=f"**Active Habits:** `{len(matrix.rows)}` · **Overall Consistency:** `{matrix.overall_consistency_pct:.1f}%`",
            color=0x57F287,
        )
        embed.set_image(url="attachment://habit_calendar.png")
        await interaction.followup.send(embed=embed, file=file, ephemeral=True)

    @habit_group.command(
        name="list",
        description="📋 List all active habits, streaks, stacking chains & Grace Token quotas",
    )
    @rate_limit_check("command")
    async def habit_list(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        tz = await get_user_timezone(uid)

        habits = await habit_service.list_user_habits(uid, tz_name=tz)
        if not habits:
            await interaction.followup.send(t("habit2_empty", lang), ephemeral=True)
            return

        view = gh_views.HabitCheckView(uid, habits)
        embed = gh_views.build_habit_board_embed(habits)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(GoalsHabitsCog(bot))
