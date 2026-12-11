"""
math_engine/cog.py — Applied Mathematical, Statistical, Graph & Operations Research Cog
(Gen 6.0 Pillar 14: Features 99–136 — /optimize Group + 24/7 Self-Calibrating Watchdog).

Commands (/optimize — 12 subcommands <= 25 Discord limit):
  score, schedule, weekplan, wip, entropy, balance,
  assign, centrality, markov, pareto, risk, calibrate
"""
from __future__ import annotations

import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.security import rate_limit_check
from locales.i18n import t
from math_engine import autonomous, service as math_service
from portal.service import verify_project_access
from utils.helpers import ensure_user, get_user_lang

log = logging.getLogger(__name__)


class MathEngineCog(commands.Cog, name="Math Optimizer"):
    """Pure-Python Operations Research, Statistics, Graph & 24/7 Self-Calibrating Engine."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.math_self_calibration_loop.start()

    def cog_unload(self) -> None:
        self.math_self_calibration_loop.cancel()

    @staticmethod
    def _is_guild_admin(interaction: discord.Interaction) -> bool:
        if interaction.guild is None:
            return False
        perms = getattr(interaction.user, "guild_permissions", None)
        return bool(perms and perms.administrator)

    async def _authorize_project(
        self, interaction: discord.Interaction, project_id: Optional[int], lang: str
    ) -> bool:
        if project_id is None:
            return True
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        try:
            await verify_project_access(
                project_id,
                uid,
                guild_id=gid,
                is_guild_admin=self._is_guild_admin(interaction),
            )
            return True
        except PermissionError:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return False
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return False

    # ── 24/7 Autonomous Self-Calibrating Math & Survival Watchdog (F133) ──────

    @tasks.loop(hours=6)
    async def math_self_calibration_loop(self) -> None:
        """Periodically audit Brier calibration, scan 48h Weibull zombie hazards & Wiki staleness."""
        try:
            cal = await autonomous.run_self_calibration_cycle()
            zombies = await autonomous.run_zombie_hazard_scan(self.bot)
            stale = await autonomous.run_wiki_staleness_radar(self.bot)
            if cal["sample_size"] or zombies or stale:
                log.info(
                    "MathEngine 24/7 cycle: brier=%.4f (n=%d, scale=%.2f) zombies=%d stale_wiki=%d",
                    cal["brier_score"], cal["sample_size"], cal["variance_scale"], zombies, stale,
                )
        except Exception as exc:
            log.error("math_self_calibration_loop error: %s", exc)

    @math_self_calibration_loop.before_loop
    async def _before_math_loop(self) -> None:
        await self.bot.wait_until_ready()

    # ── /optimize Group (12 Subcommands) ──────────────────────────────────────

    optimize_group = app_commands.Group(
        name="optimize",
        description="🧮 คณิตศาสตร์ประยุกต์ สถิติ กราฟ และวิจัยดำเนินงาน (WSJF, Knapsack, Hungarian, Markov, Pareto)",
    )

    @optimize_group.command(
        name="score",
        description="📊 จัดอันดับงานด้วย Exponential-Decay WSJF + Bayesian Bias (F99/F103)",
    )
    @app_commands.describe(project_id="รหัสโปรเจกต์ (เว้นว่างสำหรับงานส่วนตัว) / Optional project ID")
    @rate_limit_check("command")
    async def opt_score(self, interaction: discord.Interaction, project_id: Optional[int] = None) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        if not await self._authorize_project(interaction, project_id, lang):
            return

        ranked, bias_mult = await math_service.compute_wsjf_rankings(uid, project_id=project_id, limit=12)
        embed = discord.Embed(title=t("opt_score_title", lang)[:256], color=0x5865F2)
        if not ranked:
            embed.description = t("opt_empty_tasks", lang)
        else:
            lines = [
                f"`#{i}` **Task #{r.task_id}** {r.title[:42]} — WSJF `{r.wsjf_score:.1f}` "
                f"(ĥ `{r.calibrated_hours}h` · ×`{r.urgency_multiplier:.2f}`"
                + (f" · blocks `{r.blocker_count}`" if r.blocker_count else "") + ")"
                for i, r in enumerate(ranked, start=1)
            ]
            embed.description = (
                f"Bayesian Bias Calibrator (F103): `×{bias_mult}`\n\n" + "\n".join(lines)
            )[:4096]
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @optimize_group.command(
        name="schedule",
        description="⏱️ จัดตารางวันด้วย 0-1 Knapsack DP & Moore-Hodgson Optimal (F100)",
    )
    @app_commands.describe(
        hours="งบเวลาโฟกัสที่มีวันนี้ (ชั่วโมง, เช่น 6.0) / Available focus hours today",
        project_id="รหัสโปรเจกต์ (ไม่บังคับ) / Optional project ID",
    )
    @rate_limit_check("command")
    async def opt_schedule(
        self, interaction: discord.Interaction, hours: float = 6.0, project_id: Optional[int] = None
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        if not await self._authorize_project(interaction, project_id, lang):
            return

        res = await math_service.compute_optimal_daily_schedule(uid, capacity_hours=hours, project_id=project_id)
        knap = res["knapsack"]
        mh = res["moore_hodgson"]

        embed = discord.Embed(title=t("opt_schedule_title", lang)[:256], color=0x57F287)
        if not knap.selected:
            embed.description = t("opt_empty_tasks", lang)
        else:
            k_lines = [
                f"✅ `#{j.task_id}` **{j.title[:45]}** (`{j.duration_hours}h` · WSJF `{j.value:.1f}`)"
                for j in knap.selected[:10]
            ]
            embed.add_field(
                name=f"🎒 0–1 Knapsack DP Optimal ({knap.total_hours}/{knap.capacity_hours}h · {knap.utilization_pct}%)",
                value="\n".join(k_lines)[:1024],
                inline=False,
            )
            embed.add_field(
                name="⏳ Moore–Hodgson Minimal-Tardy Guarantee (O(n log n))",
                value=(
                    f"On-Time Tasks: `{len(mh.on_time)}` (`{mh.on_time_hours}h`) · "
                    f"Provably Minimal Tardy Count: `{mh.tardy_count}`"
                ),
                inline=False,
            )
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @optimize_group.command(
        name="weekplan",
        description="📅 จัดตารางข้ามหลายวันด้วย Simulated Annealing & 2-Opt (F125)",
    )
    @app_commands.describe(
        days="จำนวนวัน (1-14, ค่าเริ่มต้น 5) / Number of planning days",
        hours_per_day="ชั่วโมงทำงานต่อวัน (ค่าเริ่มต้น 6.0) / Focus hours per day",
        project_id="รหัสโปรเจกต์ (ไม่บังคับ) / Optional project ID",
    )
    @rate_limit_check("command")
    async def opt_weekplan(
        self,
        interaction: discord.Interaction,
        days: int = 5,
        hours_per_day: float = 6.0,
        project_id: Optional[int] = None,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        if not await self._authorize_project(interaction, project_id, lang):
            return

        data = await math_service.compute_optimal_weekplan(
            uid, num_days=days, daily_hours=hours_per_day, project_id=project_id
        )
        plan = data["plan"]
        embed = discord.Embed(
            title=t("opt_weekplan_title", lang)[:256],
            description=(
                f"🔥 Simulated Annealing Energy: `{plan.initial_energy}` ➔ **`{plan.final_energy}`** "
                f"(`-{plan.improvement_pct}%`) · Context Switches: `{plan.context_switches}` · "
                f"Tardiness: `{plan.tardiness_hours}h`"
            ),
            color=0x5865F2,
        )
        for d_idx, bucket in enumerate(plan.days[:7], start=1):
            tot_h = round(sum(j.duration_hours for j in bucket), 1)
            val = (
                "\n".join(f"• `#{j.task_id}` {j.title[:42]} (`{j.duration_hours}h`)" for j in bucket[:5])
                if bucket else "💤 Free / Buffer day"
            )
            embed.add_field(name=f"Day {d_idx} ({tot_h}h / {hours_per_day}h)", value=val[:1024], inline=False)
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @optimize_group.command(
        name="wip",
        description="🚦 คำนวณ WIP Limit ที่เหมาะที่สุดด้วย Little's Law & Erlang-C (F102)",
    )
    @app_commands.describe(
        project_id="รหัสโปรเจกต์ (เว้นว่างสำหรับส่วนตัว) / Optional project ID",
        target_cycle_days="Cycle Time เป้าหมาย (วัน, ค่าเริ่มต้น 3.0) / Target cycle time in days",
    )
    @rate_limit_check("command")
    async def opt_wip(
        self, interaction: discord.Interaction, project_id: Optional[int] = None, target_cycle_days: float = 3.0
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        if not await self._authorize_project(interaction, project_id, lang):
            return

        res = await math_service.compute_project_wip_erlang(
            project_id, uid, target_cycle_days=target_cycle_days, viewer_id=uid
        )
        rep = res["report"]
        wq_str = "∞ (Saturated)" if rep.expected_queue_days == float("inf") else f"{rep.expected_queue_days:.2f}d"
        embed = discord.Embed(
            title=t("opt_wip_title", lang)[:256],
            description=(
                f"**Recommended WIP Limit (Little's Law):** `{rep.littles_optimal_wip}` "
                f"(Current In-Progress: `{res['current_wip']}`)\n"
                f"**Queue Status:** `{rep.status}` · **Team Size (c):** `{rep.team_size}`\n"
                f"**Arrival (λ):** `{rep.arrival_rate_per_day}/d` · **Service (μ):** `{rep.service_rate_per_member}/d/member`\n"
                f"**Utilization (ρ):** `{rep.utilization_rho * 100:.1f}%` · "
                f"**Erlang-C Wait Prob:** `{rep.erlang_c_wait_prob * 100:.1f}%` · **Est. Queue Wait:** `{wq_str}`"
            ),
            color=0x57F287 if rep.status == "HEALTHY" else (0xFEE75C if rep.status == "CONGESTED" else 0xED4245),
        )
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @optimize_group.command(
        name="entropy",
        description="🧠 วัดดัชนีการสลับบริบทและความแตกกระจายสมาธิด้วย Shannon Entropy (F106)",
    )
    @app_commands.describe(days="จำนวนวันย้อนหลัง (ค่าเริ่มต้น 14) / Lookback window in days")
    @rate_limit_check("command")
    async def opt_entropy(self, interaction: discord.Interaction, days: int = 14) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        data = await math_service.compute_user_context_entropy(uid, days=days)
        rep = data["report"]
        top_lines = [
            f"• **{k[:40]}**: `{int(v)}` tasks"
            for k, v in sorted(data["counts"].items(), key=lambda kv: -kv[1])[:8]
        ]
        embed = discord.Embed(
            title=t("opt_entropy_title", lang)[:256],
            description=(
                f"**Normalized Entropy (H_norm):** `{rep.normalized_entropy:.3f}` / `1.000` (`{rep.grade}`)\n"
                f"**Shannon Bits (H):** `{rep.entropy_bits:.3f} bits` across `{rep.distinct_contexts}` context(s) ({days}d)\n\n"
                + ("\n".join(top_lines) if top_lines else "No recent activity.")
            )[:4096],
            color=0x57F287 if rep.grade == "DEEP_FOCUS" else (0xFEE75C if rep.grade == "BALANCED" else 0xED4245),
        )
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @optimize_group.command(
        name="balance",
        description="⚖️ วัดความสมดุลภาระงานทีมด้วย Jain's Fairness & Gini Coefficient (F107)",
    )
    @app_commands.describe(project_id="รหัสโปรเจกต์ / Project ID")
    @rate_limit_check("command")
    async def opt_balance(self, interaction: discord.Interaction, project_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        if not await self._authorize_project(interaction, project_id, lang):
            return

        data = await math_service.compute_team_fairness(project_id, viewer_id=uid)
        st = data["stats"]
        lines = [
            f"• <@{m['user_id']}> — `{m['load_h']}h / {m['cap_h']}h` (`{m['util_pct']}%`)"
            for m in data["members"][:12]
        ]
        embed = discord.Embed(
            title=f"⚖️ Team Workload Balance — Project #{project_id}",
            description=(
                f"**Jain's Fairness Index:** `{st.jain_index * 100:.1f}%` · "
                f"**Gini Coefficient:** `{st.gini_coeff:.3f}`\n\n"
                + ("\n".join(lines) if lines else "No members found in project.")
            )[:4096],
            color=0x57F287 if st.jain_index >= 0.80 else 0xFEE75C,
        )
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @optimize_group.command(
        name="assign",
        description="🎯 จับคู่งานไร้ผู้รับผิดชอบเข้าสมาชิกด้วย Hungarian O(n³) Solver (F108)",
    )
    @app_commands.describe(project_id="รหัสโปรเจกต์ / Project ID")
    @rate_limit_check("command")
    async def opt_assign(self, interaction: discord.Interaction, project_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        if not await self._authorize_project(interaction, project_id, lang):
            return

        res = await math_service.compute_hungarian_project_assignment(project_id, viewer_id=uid)
        if not res["assignments"]:
            await interaction.followup.send(
                f"ℹ️ Project `#{project_id}`: unassigned tasks=`{res['tasks_count']}`, members=`{res['members_count']}` — nothing to match.",
                ephemeral=True,
            )
            return
        lines = [
            f"• Task `#{a['task_id']}` **{a['task'][:40]}** ➔ <@{a['user_id']}> (cost `{a['cost']}`)"
            for a in res["assignments"]
        ]
        embed = discord.Embed(
            title=f"🎯 Hungarian Optimal Assignment — Project #{project_id}",
            description=f"**Minimum Total Cost:** `{res['total_cost']}`\n\n" + "\n".join(lines),
            color=0x5865F2,
        )
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @optimize_group.command(
        name="centrality",
        description="🕸️ ชี้เป้า Super-Blocker / Keystone Wiki ด้วย PageRank, Brandes & Louvain (F109/F128)",
    )
    @app_commands.describe(
        project_id="รหัสโปรเจกต์ / Project ID",
        graph_type="ชนิดกราฟ: tasks (Dependencies) หรือ wiki (Backlinks) / Graph domain",
    )
    @app_commands.choices(
        graph_type=[
            app_commands.Choice(name="📋 Task Dependency Graph", value="tasks"),
            app_commands.Choice(name="📚 Wiki Backlinks Graph", value="wiki"),
        ]
    )
    @rate_limit_check("command")
    async def opt_centrality(
        self, interaction: discord.Interaction, project_id: int, graph_type: str = "tasks"
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        if not await self._authorize_project(interaction, project_id, lang):
            return

        res = await math_service.compute_graph_centrality(
            project_id, graph_type=graph_type, viewer_id=uid, guild_id=gid
        )
        pr_lines = [f"• `{k}` **{lbl[:35]}** — PR `{v:.4f}`" for k, lbl, v in res["top_pagerank"][:6]]
        bt_lines = [f"• `{k}` **{lbl[:35]}** — Betweenness `{v:.4f}`" for k, lbl, v in res["top_betweenness"][:6]]
        embed = discord.Embed(
            title=f"🕸️ Graph Centrality ({graph_type.upper()}) — Project #{project_id}",
            description=f"**Louvain Communities:** `{res['communities']}` · **Modularity Q:** `{res['modularity']}`",
            color=0x5865F2,
        )
        embed.add_field(name="⭐ Top PageRank (Keystone Nodes)", value="\n".join(pr_lines) or "—", inline=False)
        embed.add_field(name="🚧 Top Brandes Betweenness (Super-Blockers)", value="\n".join(bt_lines) or "—", inline=False)
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @optimize_group.command(
        name="markov",
        description="🔮 ทำนายวงจรชีวิตงานด้วย Absorbing Markov Chain N=(I-Q)⁻¹ (F119)",
    )
    @app_commands.describe(project_id="รหัสโปรเจกต์ (เว้นว่างสำหรับงานส่วนตัว) / Optional project ID")
    @rate_limit_check("command")
    async def opt_markov(self, interaction: discord.Interaction, project_id: Optional[int] = None) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        if not await self._authorize_project(interaction, project_id, lang):
            return

        data = await math_service.compute_lifecycle_markov(project_id, uid, viewer_id=uid)
        summ = data["summary"]
        lines = []
        for idx, st_name in enumerate(data["states"]):
            steps = summ.expected_steps[idx] if idx < len(summ.expected_steps) else 0.0
            p_comp = summ.completion_probs[idx] * 100.0 if idx < len(summ.completion_probs) else 0.0
            lines.append(
                f"• **{st_name}** (`{data['counts'].get(st_name, 0)}` active) — "
                f"Est. Steps to Finish: `{steps:.2f}` · P(Completed): `{p_comp:.1f}%`"
            )
        embed = discord.Embed(
            title=t("opt_markov_title", lang)[:256],
            description="\n".join(lines)[:4096],
            color=0x9B59B6,
        )
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @optimize_group.command(
        name="pareto",
        description="💎 คัดแยก Golden Pareto Frontier 4 มิติแบบ NSGA-II Layer 0 (F131)",
    )
    @app_commands.describe(project_id="รหัสโปรเจกต์ (เว้นว่างสำหรับงานส่วนตัว) / Optional project ID")
    @rate_limit_check("command")
    async def opt_pareto(self, interaction: discord.Interaction, project_id: Optional[int] = None) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        if not await self._authorize_project(interaction, project_id, lang):
            return

        front = await math_service.compute_pareto_tasks(uid, project_id=project_id)
        lines = [
            f"💎 `#{c.item_id}` **{c.label[:42]}** — Impact `{c.impact}` · Effort `{c.effort}h` · Blocks `{c.blocker_relief}` · Urg `{c.urgency}`"
            for c in front[:12]
        ]
        embed = discord.Embed(
            title=t("opt_pareto_title", lang)[:256],
            description=(
                f"Non-Dominated Optimal Set (`{len(front)}` Golden Tasks on Impact / -Effort / BlockerRelief / Urgency):\n\n"
                + ("\n".join(lines) if lines else t("opt_empty_tasks", lang))
            )[:4096],
            color=0xFEE75C,
        )
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @optimize_group.command(
        name="risk",
        description="⚠️ วิเคราะห์ Kaplan-Meier, Weibull 48h Zombie Risk, PERT CP & Wiki Decay (F101/F115/F122)",
    )
    @app_commands.describe(project_id="รหัสโปรเจกต์ (เว้นว่างสำหรับงานส่วนตัว) / Optional project ID")
    @rate_limit_check("command")
    async def opt_risk(self, interaction: discord.Interaction, project_id: Optional[int] = None) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        if not await self._authorize_project(interaction, project_id, lang):
            return

        data = await math_service.compute_risk_and_survival_audit(uid, project_id=project_id, viewer_id=uid)
        surv = data["survival"]
        pert = data["pert_cp"]

        embed = discord.Embed(
            title=t("opt_risk_title", lang)[:256],
            description=(
                f"**Kaplan–Meier Median Survival:** `{surv.median_survival_hours or '—'}h` · "
                f"**Weibull:** `β={surv.weibull_shape_beta}`, `η={surv.weibull_scale_eta}h`\n"
                f"**PERT Critical Path (40h budget):** μ=`{pert.mean_hours}h` ± `{pert.std_hours}h` · "
                f"**P(On-Time):** `{pert.on_time_probability * 100:.1f}%` (Z=`{pert.z_score}`)"
            ),
            color=0xE67E22,
        )
        hr_lines = [
            f"• `#{x['task_id']}` **{x['task'][:38]}** — 48h Hazard `{x['hazard_48h'] * 100:.1f}%` (age `{x['age_hours']:.0f}h`)"
            for x in data["high_risk_tasks"][:6]
        ]
        embed.add_field(name="🧟 Top 48h Zombie / SLA Hazard Tasks (F122)", value="\n".join(hr_lines) or "—", inline=False)
        if data["stale_wiki"]:
            w_lines = [f"• `{d['slug']}` **{d['title'][:36]}** — Freshness `{d['freshness'] * 100:.0f}%` ({d['age_days']}d)" for d in data["stale_wiki"]]
            embed.add_field(name="📜 Stale Wiki Radar R(t) < 50% (F115)", value="\n".join(w_lines), inline=False)
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @optimize_group.command(
        name="calibrate",
        description="🎛️ ตรวจความแม่นยำ Brier Score, Drift (KL/JS/KS/Wasserstein) & คลัง 38 Math Engines",
    )
    @rate_limit_check("command")
    async def opt_calibrate(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)

        data = await math_service.compute_calibration_and_drift_audit(gid, viewer_id=uid)
        brier = data["brier"]
        drift = data["dist_drift"]
        kl_js = data["kl_js"]

        brier_txt = (
            f"`{getattr(brier, 'brier_score', 0.0):.4f}` (n=`{data['sample_size']}`, `{getattr(brier, 'rating', 'N/A')}`)"
            if brier else "No resolved forecasts yet (run `/forecast simulate`)"
        )
        kl_txt = (
            f"KL=`{kl_js[0]:.4f}` · JS=`{kl_js[1]:.4f}`"
            if isinstance(kl_js, tuple) and len(kl_js) >= 2 else "—"
        )
        ring_txt = ", ".join(f"{k}:{v}" for k, v in data["ring_dist"].items())
        embed = discord.Embed(
            title=t("opt_calibrate_title", lang)[:256],
            description=(
                f"**Active Pure-Python Math Engines:** `{data['engine_count']}` (0% numpy/scipy)\n"
                f"**Brier Calibration Score (F130):** {brier_txt}\n"
                f"**Distribution Drift (F134 KS/Wasserstein):** KS=`{drift.ks_statistic}` · W1=`{drift.wasserstein_1d}h` · Drift=`{drift.drift_detected}`\n"
                f"**Priority Mix Divergence (F124):** {kl_txt}\n"
                f"**Consistent Hash Ring Shards (F132):** `{ring_txt}`"
            )[:4096],
            color=0x5865F2,
        )
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MathEngineCog(bot))
