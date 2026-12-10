"""
forecasting/cog.py — Discord Slash Commands for Monte Carlo Forecasting & What-If Engine (Gen 6.0 Pillar 2)

Commands:
  /forecast simulate     — 10,000-trial Monte Carlo Sprint/Milestone Simulator + PERT + Markov + Brier PNG
  /forecast what-if      — Zero-mutation Dependency DAG Slippage Analyzer & Milestone Breach Detector
  /forecast drift        — EWMA + Holt-Winters + Kalman + Page's CUSUM + KL/JS Scope Creep Detector PNG
  /forecast suggest-due  — Smart Deadline Negotiator proposing Top 3 safest due dates
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.security import rate_limit_check
from forecasting import service as forecast_service
from forecasting.renderer import (
    render_drift_control_chart,
    render_monte_carlo_histogram,
)
from locales.i18n import t
from utils.helpers import ensure_user, get_user_lang

log = logging.getLogger(__name__)


class ForecastingCog(commands.Cog, name="Forecasting"):
    """Monte Carlo Forecasting, Statistical Simulation, Drift Detection & Smart Due Negotiator."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    forecast_group = app_commands.Group(
        name="forecast",
        description="🎲 Monte Carlo simulation, What-If slippage, velocity drift & smart deadlines",
    )

    # ── 1. /forecast simulate (Feature 5) ─────────────────────────────────────

    @forecast_group.command(
        name="simulate",
        description="🎲 Monte Carlo 10,000-trial Sprint/Milestone completion forecast (P50/P80/P95 + Histogram PNG)",
    )
    @app_commands.describe(
        project_id="Optional project ID to forecast project backlog",
        sprint_id="Optional sprint ID to simulate active/planned sprint completion",
        milestone_id="Optional milestone ID to simulate milestone target probability",
        trials="Number of Monte Carlo trials (default: 10,000)",
    )
    @app_commands.choices(
        trials=[
            app_commands.Choice(name="5,000 trials (Fast)", value=5000),
            app_commands.Choice(name="10,000 trials (Standard)", value=10000),
            app_commands.Choice(name="25,000 trials (High Precision)", value=25000),
        ]
    )
    @rate_limit_check("command")
    async def forecast_simulate(
        self,
        interaction: discord.Interaction,
        project_id: Optional[int] = None,
        sprint_id: Optional[int] = None,
        milestone_id: Optional[int] = None,
        trials: int = 10000,
    ) -> None:
        """Runs 10,000-trial Monte Carlo simulation with PERT Beta, Absorbing Markov & Brier Score."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        guild_id = str(interaction.guild_id) if interaction.guild_id else None
        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator

        try:
            sim = await forecast_service.simulate_sprint_or_milestone(
                uid,
                project_id=project_id,
                sprint_id=sprint_id,
                milestone_id=milestone_id,
                guild_id=guild_id,
                is_guild_admin=is_admin,
                trials=trials,
            )
        except PermissionError:
            await interaction.followup.send(t("forecast_forbidden", lang), ephemeral=True)
            return
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        png_buf = await asyncio.to_thread(render_monte_carlo_histogram, sim)

        color = 0x57F287
        if sim.target_hit_prob is not None:
            if sim.target_hit_prob < 0.50:
                color = 0xED4245
            elif sim.target_hit_prob < 0.80:
                color = 0xFEE75C

        embed = discord.Embed(
            title=f"🎲 {t('forecast_sim_title', lang)} — {sim.scope_label[:60]}",
            description=(
                f"**Trials:** `{sim.trials:,}` in `{sim.runtime_ms:.1f}ms` · **Mode:** `{sim.mode}`\n"
                f"**Remaining Scope:** `{sim.remaining_units:.1f}` (Markov effective: `{sim.effective_units:.1f}` · "
                f"Avg `{sim.avg_daily_throughput:.2f}/day`)"
            ),
            color=color,
        )
        embed.add_field(
            name="🎯 P50 (Likely)",
            value=f"**{sim.p50_date.isoformat()}**\n(`+{sim.p50_days}d`)",
            inline=True,
        )
        embed.add_field(
            name="🛡️ P80 (Confident)",
            value=f"**{sim.p80_date.isoformat()}**\n(`+{sim.p80_days}d`)",
            inline=True,
        )
        embed.add_field(
            name="🔒 P95 (Safe)",
            value=f"**{sim.p95_date.isoformat()}**\n(`+{sim.p95_days}d`)",
            inline=True,
        )

        if sim.target_date is not None and sim.target_hit_prob is not None:
            prob_pct = sim.target_hit_prob * 100.0
            badge = "🟢" if prob_pct >= 80 else ("🟡" if prob_pct >= 50 else "🔴")
            embed.add_field(
                name="📅 Target Date Probability",
                value=f"{badge} **{prob_pct:.1f}%** chance to finish by `{sim.target_date.isoformat()}`",
                inline=False,
            )

        brier_line = (
            f"Score: **{sim.brier.brier_score:.4f}** (`{sim.brier.rating}`, n={sim.brier.sample_size}, {sim.brier.source})"
            if sim.brier.sample_size > 0
            else "Calibrating (not enough historical checkpoints yet)"
        )
        embed.add_field(
            name="📐 Model Telemetry (PERT · Markov · Brier)",
            value=(
                f"• **PERT Scope:** `O={sim.pert_summary.optimistic:.1f} / M={sim.pert_summary.most_likely:.1f} / P={sim.pert_summary.pessimistic:.1f}`\n"
                f"• **Absorbing Markov:** `P(Done|Pending)={sim.markov.pending_completion_prob*100:.0f}%` · `E[steps]={sim.markov.expected_steps_pending:.2f}`\n"
                f"• **Brier Calibration:** {brier_line}"
            ),
            inline=False,
        )
        embed.set_image(url="attachment://monte_carlo_forecast.png")
        embed.set_footer(text=t("forecast_footer", lang))

        await interaction.followup.send(
            embed=embed,
            file=discord.File(png_buf, filename="monte_carlo_forecast.png"),
            ephemeral=True,
        )

    # ── 2. /forecast what-if (Feature 6) ──────────────────────────────────────

    @forecast_group.command(
        name="what-if",
        description="🔀 Simulate task delay slippage across the dependency DAG without modifying data",
    )
    @app_commands.describe(
        task_id="Task ID to simulate slippage on",
        delay_days="Simulated delay in workdays (e.g. 4 or 2.5)",
    )
    @rate_limit_check("command")
    async def forecast_what_if(
        self,
        interaction: discord.Interaction,
        task_id: int,
        delay_days: float,
    ) -> None:
        """Zero-mutation What-If DAG dependency slippage & milestone breach analyzer."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        guild_id = str(interaction.guild_id) if interaction.guild_id else None
        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator

        try:
            res = await forecast_service.simulate_what_if_slippage(
                task_id=task_id,
                delay_days=delay_days,
                actor_id=uid,
                guild_id=guild_id,
                is_guild_admin=is_admin,
            )
        except PermissionError:
            await interaction.followup.send(t("forecast_forbidden", lang), ephemeral=True)
            return
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        if res.has_cycle:
            await interaction.followup.send(t("forecast_whatif_cycle", lang), ephemeral=True)
            return

        color = 0x57F287 if res.absorbed_by_slack else (0xED4245 if res.breached_milestones else 0xFEE75C)
        impact_summary = (
            f"🟢 **Absorbed by Slack!** Task slack (`{res.target_task_slack_days:.1f}d`) absorbs the `+{res.delay_days:.1f}d` delay with zero project end-date shift."
            if res.absorbed_by_slack
            else f"🔴 **Project End-Date Shifts by `+{res.delta_project_days:.1f}d`** (`{res.baseline_duration_days:.1f}d` → `{res.simulated_duration_days:.1f}d`)"
        )

        embed = discord.Embed(
            title=f"🔀 {t('forecast_whatif_title', lang)} — #{res.target_task_id} (+{res.delay_days:.1f}d)",
            description=(
                f"**Project:** `{res.project_name}` · **Task:** `{res.target_task_name[:60]}`\n"
                f"{impact_summary}\n"
                f"**Critical Path Mutated:** {'⚠️ Yes' if res.critical_path_changed else 'No'} · *(Read-only simulation — DB untouched)*"
            ),
            color=color,
        )

        if res.impacted_tasks:
            lines = [
                f"• `#{it.task_id}` **{it.task_name[:38]}** — shifts **+{it.shift_days:.1f}d**"
                + (" 🔥 *(new Critical)*" if it.became_critical else (" 🔴 *(Critical)*" if it.is_critical_after else ""))
                for it in res.impacted_tasks[:10]
            ]
            if len(res.impacted_tasks) > 10:
                lines.append(f"_… and {len(res.impacted_tasks) - 10} more downstream tasks_")
            embed.add_field(
                name=f"⛓️ Downstream Tasks Shifted ({len(res.impacted_tasks)})",
                value="\n".join(lines),
                inline=False,
            )
        else:
            embed.add_field(
                name="⛓️ Downstream Tasks Shifted (0)",
                value="✅ No downstream dependent tasks are pushed back.",
                inline=False,
            )

        if res.breached_milestones:
            m_lines = [
                f"• 🚨 **{bm.title[:36]}** (`#{bm.milestone_id}`) — breaches target `{bm.target_date.strftime('%Y-%m-%d')}` by **+{bm.days_over_target:.1f}d**"
                + (" *(NEW breach)*" if bm.newly_breached else " *(already late)*")
                for bm in res.breached_milestones[:6]
            ]
            embed.add_field(
                name=f"🏁 Breached Milestones ({len(res.breached_milestones)})",
                value="\n".join(m_lines),
                inline=False,
            )
        else:
            embed.add_field(
                name="🏁 Milestones Status",
                value="✅ All linked strategic milestones stay within their target dates.",
                inline=False,
            )

        embed.set_footer(text=t("forecast_footer", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ── 3. /forecast drift (Feature 7) ────────────────────────────────────────

    @forecast_group.command(
        name="drift",
        description="📡 Detect Velocity Drift & Scope Creep (EWMA + Holt-Winters + Kalman + CUSUM + KL/JS)",
    )
    @app_commands.describe(
        project_id="Optional project ID to audit team velocity & scope creep",
        weeks="Lookback window in weeks (default: 12)",
    )
    @app_commands.choices(
        weeks=[
            app_commands.Choice(name="8 weeks", value=8),
            app_commands.Choice(name="12 weeks (Default)", value=12),
            app_commands.Choice(name="20 weeks", value=20),
        ]
    )
    @rate_limit_check("command")
    async def forecast_drift(
        self,
        interaction: discord.Interaction,
        project_id: Optional[int] = None,
        weeks: int = 12,
    ) -> None:
        """Detects team/personal Velocity Drift and Scope Creep anomalies."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        guild_id = str(interaction.guild_id) if interaction.guild_id else None
        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator

        try:
            drift = await forecast_service.detect_velocity_drift(
                uid,
                project_id=project_id,
                guild_id=guild_id,
                is_guild_admin=is_admin,
                weeks=weeks,
            )
        except PermissionError:
            await interaction.followup.send(t("forecast_forbidden", lang), ephemeral=True)
            return

        png_buf = await asyncio.to_thread(render_drift_control_chart, drift)

        sev_icon = "🔴" if drift.severity == "ALERT" else ("🟡" if drift.severity == "WATCH" else "🟢")
        color = 0xED4245 if drift.severity == "ALERT" else (0xFEE75C if drift.severity == "WATCH" else 0x57F287)

        latest_ewma = drift.ewma_values[-1] if drift.ewma_values else 0.0
        latest_kf = drift.kalman_velocity[-1] if drift.kalman_velocity else 0.0
        latest_kf_sd = drift.kalman_uncertainty[-1] if drift.kalman_uncertainty else 0.0

        embed = discord.Embed(
            title=f"📡 {t('forecast_drift_title', lang)} — {sev_icon} {drift.severity}",
            description=f"**Scope:** `{drift.scope_label}` · **Window:** `{drift.weeks_analyzed}` weeks",
            color=color,
        )
        embed.add_field(
            name="📈 EWMA & Kalman Velocity",
            value=f"EWMA: **{latest_ewma:.1f}/wk**\nKalman: **{latest_kf:.1f} ± {latest_kf_sd:.1f}/wk**",
            inline=True,
        )
        embed.add_field(
            name="🔮 Holt-Winters Forecast",
            value=f"Next wk: **{drift.holt_winters_forecast:.1f}**\nTrend: `{drift.holt_winters_trend:+.2f}/wk²`",
            inline=True,
        )
        embed.add_field(
            name="🌊 Scope & Mix Drift",
            value=f"Scope ratio: **{drift.scope_creep_ratio:.2f}x**\nJS Div: `{drift.js_divergence:.3f}` · KL: `{drift.kl_divergence:.3f}`",
            inline=True,
        )

        if drift.alerts:
            alert_text = "\n".join(f"• ⚠️ {a}" for a in drift.alerts)
            if drift.severity == "ALERT" and drift.lead_user_ids:
                leads_str = ", ".join(f"<@{lid}>" for lid in drift.lead_user_ids[:4])
                alert_text += f"\n\n📣 **Lead Escalation:** {leads_str}"
            embed.add_field(name="🚨 Detected Anomalies", value=alert_text, inline=False)
        else:
            embed.add_field(
                name="✅ System Health",
                value="Throughput, CUSUM control limits, and work-mix distribution are operating within normal bounds.",
                inline=False,
            )

        embed.set_image(url="attachment://velocity_drift_chart.png")
        embed.set_footer(text=t("forecast_footer", lang))

        await interaction.followup.send(
            embed=embed,
            file=discord.File(png_buf, filename="velocity_drift_chart.png"),
            ephemeral=True,
        )

    # ── 4. /forecast suggest-due (Feature 9) ──────────────────────────────────

    @forecast_group.command(
        name="suggest-due",
        description="🗓️ Smart Deadline Negotiator: propose 3 safest due dates using Bayesian & Break Buffers",
    )
    @app_commands.describe(
        estimated_hours="Estimated hours required for the new or rescheduled task",
        priority="Task priority (0=lowest to 7=critical, default: 3)",
        horizon_days="Search horizon in days (default: 21)",
    )
    @rate_limit_check("command")
    async def forecast_suggest_due(
        self,
        interaction: discord.Interaction,
        estimated_hours: float,
        priority: int = 3,
        horizon_days: int = 21,
    ) -> None:
        """Proposes Top 3 safest due dates avoiding deadline peaks and respecting break buffers."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        clean_prio = max(0, min(7, int(priority)))
        try:
            res = await forecast_service.suggest_safe_due_dates(
                uid,
                estimated_hours=estimated_hours,
                priority=clean_prio,
                horizon_days=horizon_days,
            )
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        embed = discord.Embed(
            title=f"🗓️ {t('forecast_due_title', lang)}",
            description=(
                f"**Raw Estimate:** `{res.raw_estimated_hours:.1f}h` → "
                f"**Bayesian Calibrated ({res.bias.multiplier:.2f}x):** `{res.calibrated_hours:.1f}h` → "
                f"**With 25% Break Buffer:** `{res.ergonomic_total_hours:.1f}h`\n"
                f"**Poisson Interrupt Reserve:** `+{res.interrupt_buffer.buffer_hours_per_day:.1f}h/day` · "
                f"**Timezone:** `{res.timezone}`"
            ),
            color=0x5865F2,
        )

        medals = ("⚡", "⭐", "🛡️")
        for idx, opt in enumerate(res.options):
            ico = medals[idx] if idx < len(medals) else "📅"
            util_badge = "🟢" if opt.projected_util_pct <= 80 else ("🟡" if opt.projected_util_pct <= 100 else "🔴")
            embed.add_field(
                name=f"{ico} Option {opt.rank}: {opt.label} — `{opt.suggested_date.strftime('%a %d/%m/%Y')}`",
                value=(
                    f"{util_badge} Projected Load: **{opt.projected_util_pct:.0f}%** · "
                    f"Existing Deadlines: `{opt.existing_due_count}` · "
                    f"Safety Score: **{opt.safety_score:.0f}/100**\n"
                    f"_{opt.rationale}_"
                ),
                inline=False,
            )

        embed.set_footer(text=t("forecast_footer", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ForecastingCog(bot))
    log.info("[OK] ForecastingCog loaded — /forecast group registered (Gen 6.0 Pillar 2)")
