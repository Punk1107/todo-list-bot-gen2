"""
analytics/cog.py — Pure Local Self-Contained Analytics Cog & Weekly Digest Scheduler (Gen 6.0)

Commands:
  /analytics snapshot    — On-demand 4-panel Weekly Productivity PNG + Sparkline sent to DM (< 300ms)
  /analytics weekly      — Enable/disable automated Sunday/Monday morning Weekly Digest (per-user TZ)
  /analytics sparkline   — 7-day Unicode Sparklines & Braille focus continuity wave
  /analytics peak-hours  — 24-Hour Peak Productivity Clock PNG + Cosinor Harmonic Regression (F116)
  /analytics flow        — Cycle Time & Lead Time Control Chart PNG + Streaming P² (F117) & MAD Outliers (F105)

Background Loops:
  weekly_digest_loop     — Per-user timezone Sunday/Monday 08:00 local digest dispatcher with atomic idempotency
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import io
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks
import pytz

from analytics import service as analytics_service
from analytics.renderer import (
    render_flow_control_chart,
    render_peak_hours_polar_chart,
    render_wrapped_poster,
)
from core.database import db
from core.security import rate_limit_check
from locales.i18n import t
from utils.helpers import ensure_user, get_user_lang
from visualization import (
    render_block_sparkline,
    render_braille_sparkline,
    render_braille_wave,
)
from visualization import service as viz_service

log = logging.getLogger(__name__)

_UTC = pytz.utc
_DIGEST_HOUR_LOCAL = 8


def _format_hours_label(hours: float) -> str:
    if hours < 1.0:
        return f"{int(round(hours * 60))}m"
    if hours < 24.0:
        return f"{hours:.1f}h"
    return f"{hours / 24.0:.1f}d"


class AnalyticsCog(commands.Cog, name="Analytics"):
    """100% Pure Local Productivity Analytics, Statistical Modeling & Automated Weekly Digest."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._all_pytz_cache: Optional[list[tuple[str, pytz.BaseTzInfo]]] = None

    async def cog_load(self) -> None:
        if not self.weekly_digest_loop.is_running():
            self.weekly_digest_loop.start()

    async def cog_unload(self) -> None:
        if self.weekly_digest_loop.is_running():
            self.weekly_digest_loop.cancel()

    # ── Background Scheduler: Local Automated Weekly Digest (Feature 2) ───────

    @tasks.loop(minutes=1)
    async def weekly_digest_loop(self) -> None:
        """
        Per-user timezone automated Weekly Digest dispatcher (Sunday/Monday 08:00 local).
        Sends the 4-panel Pillow Snapshot PNG + Unicode Sparkline directly to opted-in users.
        """
        try:
            now_utc = datetime.now(_UTC)
            # Temporal guard: Sunday/Monday 08:00 local anywhere on Earth (UTC-12..UTC+14)
            # can only occur on Sat (5), Sun (6), Mon (0), or Tue (1) UTC and quarter-hour marks.
            if now_utc.weekday() not in (5, 6, 0, 1) or now_utc.minute not in (0, 15, 30, 45):
                return

            if self._all_pytz_cache is None:
                cache: list[tuple[str, pytz.BaseTzInfo]] = []
                for tz_name in pytz.all_timezones:
                    try:
                        cache.append((tz_name, pytz.timezone(tz_name)))
                    except Exception:
                        continue
                self._all_pytz_cache = cache

            # Match timezones where local time is currently Sunday 08:00 or Monday 08:00
            matching_by_day: dict[str, list[str]] = {"sunday": [], "monday": []}
            matching_weeks: set[str] = set()
            for tz_candidate, tz_obj in self._all_pytz_cache:
                try:
                    l_now = now_utc.astimezone(tz_obj)
                    if l_now.hour == _DIGEST_HOUR_LOCAL and l_now.minute == 0:
                        if l_now.weekday() == 6:
                            matching_by_day["sunday"].append(tz_candidate)
                            matching_weeks.add(analytics_service._iso_week_key(l_now))
                        elif l_now.weekday() == 0:
                            matching_by_day["monday"].append(tz_candidate)
                            matching_weeks.add(analytics_service._iso_week_key(l_now))
                except Exception:
                    continue

            due_pairs: list[tuple[str, str]] = []
            for day_key in ("sunday", "monday"):
                tz_list = matching_by_day[day_key]
                if not tz_list:
                    continue
                users = await db.afetchall(
                    """SELECT user_id, timezone, lang, last_weekly_digest_date
                       FROM users
                       WHERE weekly_digest = 1
                         AND COALESCE(weekly_digest_day, 'monday') = $1
                         AND COALESCE(timezone, 'Asia/Bangkok') = ANY($2::text[])
                         AND (
                             last_weekly_digest_date IS NULL
                             OR NOT (last_weekly_digest_date = ANY($3::text[]))
                         )
                       ORDER BY user_id ASC
                       LIMIT 500""",
                    (day_key, tz_list, list(matching_weeks)),
                )
                for u in (users or []):
                    uid = str(u["user_id"])
                    if uid == "system":
                        continue
                    _, user_tz = analytics_service._resolve_tz(u.get("timezone"))
                    local_now = now_utc.astimezone(user_tz)
                    expected_weekday = 6 if day_key == "sunday" else 0
                    if (
                        local_now.weekday() != expected_weekday
                        or local_now.hour != _DIGEST_HOUR_LOCAL
                        or local_now.minute != 0
                    ):
                        continue
                    week_key = analytics_service._iso_week_key(local_now)
                    if u.get("last_weekly_digest_date") == week_key:
                        continue
                    due_pairs.append((uid, week_key))

            if not due_pairs:
                return

            sem = asyncio.Semaphore(5)

            async def _dispatch_one(uid: str, week_key: str) -> None:
                async with sem:
                    png_buf = None
                    try:
                        _, _, png_buf, _ = await analytics_service.deliver_weekly_digest_dm(
                            self.bot,
                            uid,
                            force=False,
                            expected_week=week_key,
                            now_utc=now_utc,
                        )
                    except Exception as exc:
                        log.error("[analytics] weekly_digest_loop error uid=%s: %s", uid, exc)
                    finally:
                        if png_buf is not None:
                            png_buf.close()

            await asyncio.gather(*(_dispatch_one(uid, wk) for uid, wk in due_pairs), return_exceptions=True)
        except Exception as exc:
            log.error("[analytics] Unexpected error in weekly_digest_loop: %s", exc, exc_info=True)

    @weekly_digest_loop.before_loop
    async def before_weekly_digest(self) -> None:
        await self.bot.wait_until_ready()
        now = datetime.now(_UTC)
        wait_s = 60 - now.second
        if wait_s < 60:
            await asyncio.sleep(wait_s)

    # ── Slash Command Group ───────────────────────────────────────────────────

    analytics_group = app_commands.Group(
        name="analytics",
        description="📊 Pure local productivity analytics, charts & weekly reports",
    )

    # ── 1. /analytics snapshot (v2 — Pure Local SQL + Pillow PNG) ─────────────

    @analytics_group.command(
        name="snapshot",
        description="📊 Generate & send your 4-panel weekly productivity snapshot PNG to DM",
    )
    @rate_limit_check("command")
    async def analytics_snapshot(self, interaction: discord.Interaction) -> None:
        """Pure local on-demand weekly productivity snapshot (< 300ms, zero external APIs)."""
        await interaction.response.defer(ephemeral=True, thinking=True)

        user_id = str(interaction.user.id)
        lang = await get_user_lang(user_id)

        try:
            dm_sent, metrics, png_buf, status = await analytics_service.deliver_weekly_digest_dm(
                self.bot,
                user_id,
                force=True,
                username=interaction.user.display_name,
                lang=lang,
            )
        except Exception as exc:
            log.error("[analytics] snapshot failed uid=%s: %s", user_id, exc, exc_info=True)
            err_embed = discord.Embed(
                title=t("error", lang),
                description=t("analytics_snapshot_failed", lang, error=str(exc)),
                color=0xED4245,
            )
            await interaction.followup.send(embed=err_embed, ephemeral=True)
            return

        if metrics is None:
            err_embed = discord.Embed(
                title=t("error", lang),
                description=t("analytics_snapshot_failed", lang, error=status),
                color=0xED4245,
            )
            await interaction.followup.send(embed=err_embed, ephemeral=True)
            return

        if dm_sent:
            spark = render_block_sparkline(metrics.daily_completions) or "       "
            success_embed = discord.Embed(
                title=t("success", lang),
                description=f"{t('analytics_snapshot_sent', lang)}\n**7-Day Trend:** `{spark}`",
                color=0x57F287,
            )
            success_embed.add_field(
                name=t("analytics_field_score", lang),
                value=f"**{metrics.productivity_score}/100** {metrics.productivity_emoji}",
                inline=True,
            )
            success_embed.add_field(
                name=t("analytics_field_completed", lang),
                value=f"**{metrics.completed_count}** / {metrics.total_tasks}",
                inline=True,
            )
            success_embed.add_field(
                name=t("analytics_field_ontime", lang),
                value=f"**{metrics.on_time_rate_percent:.1f}%**",
                inline=True,
            )
            await interaction.followup.send(embed=success_embed, ephemeral=True)
        else:
            # Graceful fallback: user has DMs closed -> deliver full Snapshot PNG inline ephemerally
            warn_embed = analytics_service.build_weekly_snapshot_embed(metrics, lang)
            warn_embed.description = (
                f"{t('analytics_snapshot_dm_disabled', lang)}\n\n{warn_embed.description}"
            )
            if png_buf is not None:
                inline_buf = None
                try:
                    png_buf.seek(0)
                    inline_buf = io.BytesIO(png_buf.getvalue())
                    file = discord.File(inline_buf, filename="weekly_snapshot.png")
                    await interaction.followup.send(embed=warn_embed, file=file, ephemeral=True)
                finally:
                    if inline_buf is not None:
                        inline_buf.close()
            else:
                await interaction.followup.send(embed=warn_embed, ephemeral=True)

    # ── 2. /analytics weekly (v2 — Pure Local Scheduler Preference) ───────────

    @analytics_group.command(
        name="weekly",
        description="🔔 Enable or disable automated Sunday/Monday morning weekly DM digests",
    )
    @app_commands.describe(
        enabled="Set to True to enable, False to disable",
        day="Morning delivery day in your local timezone (default: Monday 08:00)",
    )
    @app_commands.choices(
        day=[
            app_commands.Choice(name="Monday 08:00 (Default)", value="monday"),
            app_commands.Choice(name="Sunday 08:00", value="sunday"),
        ]
    )
    @rate_limit_check("command")
    async def analytics_weekly(
        self,
        interaction: discord.Interaction,
        enabled: bool,
        day: Optional[str] = "monday",
    ) -> None:
        """Toggles local automated weekly digest delivery for the user."""
        await interaction.response.defer(ephemeral=True)

        user_id = str(interaction.user.id)
        lang = await get_user_lang(user_id)
        clean_day = day if day in ("sunday", "monday") else "monday"

        try:
            await ensure_user(user_id, lang)
            await db.execute(
                "UPDATE users SET weekly_digest = $1, weekly_digest_day = $2 WHERE user_id = $3",
                (1 if enabled else 0, clean_day, user_id),
            )
        except Exception as exc:
            log.warning("Could not persist weekly_digest for user %s: %s", user_id, exc)
            await interaction.followup.send(t("err_db", lang), ephemeral=True)
            return

        if enabled:
            day_label = "Sunday 08:00" if clean_day == "sunday" else "Monday 08:00"
            desc = t("analytics_weekly_enabled_day", lang, day=day_label)
        else:
            desc = t("analytics_weekly_disabled", lang)

        embed = discord.Embed(
            description=desc,
            color=0x57F287 if enabled else 0x4F545C,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)
        log.info(
            "[analytics] User %s (%s) %s weekly digest (day=%s)",
            interaction.user, user_id, "enabled" if enabled else "disabled", clean_day,
        )

    # ── 3. /analytics sparkline ───────────────────────────────────────────────

    @analytics_group.command(
        name="sparkline",
        description="📈 แสดงแนวโน้มผลผลิต 7 วันล่าสุดด้วย Unicode Sparklines และ Braille Waves",
    )
    @rate_limit_check("command")
    async def analytics_sparkline(self, interaction: discord.Interaction) -> None:
        """Renders 7-day productivity sparklines and Braille focus wave."""
        await interaction.response.defer(ephemeral=True)
        user_id = str(interaction.user.id)
        activity_7d = await viz_service.get_user_7day_activity(user_id)
        total_7d = sum(activity_7d)
        avg_7d = total_7d / 7.0

        block_spark = render_block_sparkline(activity_7d) or "       "
        braille_spark = render_braille_sparkline(activity_7d) or "       "
        focus_wave = render_braille_wave(count=12)

        embed = discord.Embed(
            title="📈 7-Day Productivity Sparkline & Focus Waves",
            description=(
                f"**7-Day Completion Trend:** `{block_spark}`\n"
                f"**Braille Height Matrix:** `{braille_spark}`\n"
                f"**Focus Continuity Wave:** {focus_wave}\n\n"
                f"• งานที่เสร็จใน 7 วัน: **{total_7d}** งาน\n"
                f"• ค่าเฉลี่ยต่อวัน: **{avg_7d:.1f}** งาน/วัน"
            ),
            color=0x5865F2,
        )
        embed.set_footer(text="Pure In-Bot Text Sparklines · Zero external network latency")
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ── 4. /analytics peak-hours (Feature 3 + Cosinor Harmonic Regression) ────

    @analytics_group.command(
        name="peak-hours",
        description="🕐 24-Hour Peak Productivity Clock & Golden Focus Windows (Cosinor Regression)",
    )
    @app_commands.describe(days="Lookback window in days (default: 90)")
    @app_commands.choices(
        days=[
            app_commands.Choice(name="Last 30 days", value=30),
            app_commands.Choice(name="Last 90 days (Default)", value=90),
            app_commands.Choice(name="Last 180 days", value=180),
        ]
    )
    @rate_limit_check("command")
    async def analytics_peak_hours(
        self,
        interaction: discord.Interaction,
        days: int = 90,
    ) -> None:
        """Analyzes 24-hour energy rhythm via Cosinor Harmonic Regression and renders Polar Rose PNG."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        user_id = str(interaction.user.id)
        lang = await get_user_lang(user_id)

        analysis = await analytics_service.compute_peak_hours(user_id, days=days)
        png_buf = await asyncio.to_thread(
            render_peak_hours_polar_chart,
            analysis,
            interaction.user.display_name,
        )

        if analysis.total_events == 0:
            embed = discord.Embed(
                title=f"🕐 {t('analytics_peak_title', lang)}",
                description=t("analytics_peak_empty", lang, days=analysis.window_days),
                color=0x5865F2,
            )
            embed.set_image(url="attachment://peak_hours_clock.png")
            embed.set_footer(text=t("analytics_local_footer", lang))
            await interaction.followup.send(
                embed=embed,
                file=discord.File(png_buf, filename="peak_hours_clock.png"),
                ephemeral=True,
            )
            return

        c = analysis.cosinor
        windows_text = "\n".join(
            f"{'🥇' if i == 0 else '🥈'} **{gw.label}** (`{gw.share_percent:.0f}%` energy)"
            for i, gw in enumerate(c.golden_windows)
        ) or "—"

        embed = discord.Embed(
            title=f"🕐 {t('analytics_peak_title', lang)}",
            description=(
                f"**Window:** Last `{analysis.window_days}d` · **Timezone:** `{analysis.timezone}`\n"
                f"**Events Analyzed:** `{analysis.total_task_events}` tasks + `{analysis.total_focus_events}` Pomodoro cycles"
            ),
            color=0xFEE75C,
        )
        embed.add_field(name="✨ Golden Focus Windows", value=windows_text, inline=False)
        embed.add_field(name="⚡ Peak Hour", value=f"**{c.peak_hour:02d}:00**", inline=True)
        embed.add_field(name="🌙 Low-Energy Trough", value=f"**{c.trough_hour:02d}:00**", inline=True)
        embed.add_field(name="📐 Cosinor Fit (R²)", value=f"**{c.r_squared * 100:.1f}%**", inline=True)
        embed.set_image(url="attachment://peak_hours_clock.png")
        embed.set_footer(text=t("analytics_local_footer", lang))

        await interaction.followup.send(
            embed=embed,
            file=discord.File(png_buf, filename="peak_hours_clock.png"),
            ephemeral=True,
        )

    # ── 5. /analytics flow (Feature 4 + Streaming P² & MAD Outliers) ──────────

    @analytics_group.command(
        name="flow",
        description="📉 Cycle Time & Lead Time Control Chart (P50/P85/P95 via P² + MAD Outliers)",
    )
    @app_commands.describe(
        days="Lookback window in days (default: 60)",
        project_id="Optional project ID to analyze team flow (requires membership)",
    )
    @app_commands.choices(
        days=[
            app_commands.Choice(name="Last 30 days", value=30),
            app_commands.Choice(name="Last 60 days (Default)", value=60),
            app_commands.Choice(name="Last 90 days", value=90),
            app_commands.Choice(name="Last 180 days", value=180),
        ]
    )
    @rate_limit_check("command")
    async def analytics_flow(
        self,
        interaction: discord.Interaction,
        days: int = 60,
        project_id: Optional[int] = None,
    ) -> None:
        """Measures Lead & Cycle Time with Streaming P² Quantiles and MAD Outliers."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        user_id = str(interaction.user.id)
        lang = await get_user_lang(user_id)
        guild_id = str(interaction.guild_id) if interaction.guild_id else None

        try:
            analysis = await analytics_service.compute_flow_metrics(
                user_id,
                days=days,
                project_id=project_id,
                guild_id=guild_id,
            )
        except PermissionError:
            await interaction.followup.send(t("analytics_flow_forbidden", lang), ephemeral=True)
            return

        png_buf = await asyncio.to_thread(
            render_flow_control_chart,
            analysis,
            interaction.user.display_name,
        )

        if not analysis.samples:
            embed = discord.Embed(
                title=f"📉 {t('analytics_flow_title', lang)}",
                description=t("analytics_flow_empty", lang, days=analysis.window_days),
                color=0x5865F2,
            )
            embed.set_image(url="attachment://flow_control_chart.png")
            embed.set_footer(text=t("analytics_local_footer", lang))
            await interaction.followup.send(
                embed=embed,
                file=discord.File(png_buf, filename="flow_control_chart.png"),
                ephemeral=True,
            )
            return

        ls = analysis.lead_stats
        cs = analysis.cycle_stats
        scope_lbl = (
            f"Project **#{analysis.project_id}** ({analysis.project_name})"
            if analysis.project_id is not None
            else "Personal Tasks"
        )

        embed = discord.Embed(
            title=f"📉 {t('analytics_flow_title', lang)}",
            description=(
                f"**Scope:** {scope_lbl} · **Window:** Last `{analysis.window_days}d`\n"
                f"**Samples:** `{ls.sample_size}` completed tasks (`{cs.sample_size}` with Cycle start signal)"
            ),
            color=0x00C4CC,
        )
        embed.add_field(
            name="⏱️ Lead Time (Created → Done)",
            value=(
                f"P50: **{_format_hours_label(ls.p50)}** · "
                f"P85: **{_format_hours_label(ls.p85)}** · "
                f"P95: **{_format_hours_label(ls.p95)}**\n"
                f"Median: `{_format_hours_label(ls.median)}` · MAD: `{_format_hours_label(ls.mad)}`"
            ),
            inline=False,
        )
        if cs.sample_size > 0:
            cycle_val = (
                f"P50: **{_format_hours_label(cs.p50)}** · "
                f"P85: **{_format_hours_label(cs.p85)}** · "
                f"P95: **{_format_hours_label(cs.p95)}**\n"
                f"Median: `{_format_hours_label(cs.median)}` · MAD: `{_format_hours_label(cs.mad)}`"
            )
        else:
            cycle_val = "_No In_Progress / Focus / Timer start timestamps recorded in window yet._"
        embed.add_field(name="⚡ Cycle Time (In Progress → Done)", value=cycle_val, inline=False)

        outliers = [s for s in analysis.samples if s.is_lead_outlier or s.is_cycle_outlier]
        if outliers:
            top_out = sorted(outliers, key=lambda s: max(s.lead_modified_z, s.cycle_modified_z), reverse=True)[:4]
            out_lines = [
                f"• `#{s.task_id}` **{s.task_title[:36]}** — Lead `{_format_hours_label(s.lead_time_hours)}` (`M={s.lead_modified_z:.1f}`)"
                for s in top_out
            ]
            embed.add_field(
                name=f"🚨 MAD Outliers Detected ({len(outliers)})",
                value="\n".join(out_lines),
                inline=False,
            )

        embed.set_image(url="attachment://flow_control_chart.png")
        embed.set_footer(text=t("analytics_local_footer", lang))

        await interaction.followup.send(
            embed=embed,
            file=discord.File(png_buf, filename="flow_control_chart.png"),
            ephemeral=True,
        )

    # ── 6. /analytics wrapped (Feature 35 — Quarterly / Yearly Poster PNG) ───

    @analytics_group.command(
        name="wrapped",
        description="🎁 Generate a high-res Quarterly or Yearly Productivity Wrapped Poster PNG",
    )
    @app_commands.describe(
        period="Summary window: quarterly (current quarter) or yearly (current year)",
    )
    @app_commands.choices(
        period=[
            app_commands.Choice(name="📅 Quarterly Wrapped", value="quarterly"),
            app_commands.Choice(name="🏆 Yearly Wrapped", value="yearly"),
        ]
    )
    @rate_limit_check("command")
    async def analytics_wrapped(
        self,
        interaction: discord.Interaction,
        period: str = "quarterly",
    ) -> None:
        """Render a high-resolution Productivity Wrapped poster PNG from PostgreSQL."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        report = await analytics_service.compute_wrapped_report(uid, period=period)
        collab_name: Optional[str] = None
        if report.top_collaborator_id and report.top_collaborator_id.isdigit():
            u_obj = self.bot.get_user(int(report.top_collaborator_id))
            if u_obj is not None:
                collab_name = u_obj.display_name

        png_buf = await asyncio.to_thread(
            render_wrapped_poster,
            report,
            interaction.user.display_name,
            collab_name,
        )
        embed = discord.Embed(
            title=f"🎁 {t('analytics_wrapped_title', lang)} — {report.period_label}",
            description=(
                f"**Completed:** `{report.total_completed}` · **Focus Hours:** `{report.total_focus_hours:.1f}h` · "
                f"**Longest Streak:** `{report.longest_streak}d`\n"
                f"**Top Month:** `{report.top_month_label}` ({report.top_month_count}) · "
                f"**Golden Hour:** `{report.golden_hour:02d}:00` · **Top Tag:** `{report.most_used_tag}`\n"
                f"**RPG:** Level `{report.rpg_level}` ({report.rpg_title}) · **Habits:** `{report.habit_checkins}`"
            ),
            color=0x5865F2,
        )
        embed.set_image(url="attachment://productivity_wrapped.png")
        embed.set_footer(text=t("analytics_local_footer", lang))
        await interaction.followup.send(
            embed=embed,
            file=discord.File(png_buf, filename="productivity_wrapped.png"),
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AnalyticsCog(bot))
    log.info("[OK] AnalyticsCog loaded — /analytics group registered (pure local Gen 6.0)")
