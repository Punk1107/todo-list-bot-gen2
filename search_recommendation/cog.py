"""
search_recommendation/cog.py — Discord Slash Commands (Gen 6.0 Pillar 3)

Provides:
  /search [mode: fts|semantic|hybrid]  — Full Text + Local BM25+ Char N-Gram + RRF Hybrid Search
  /recommend tasks                     — Adaptive / WSJF / Rule-Based task prioritization
  /recommend rebalance                 — MWU + Thompson Sampling/UCB1 Bandit weight re-balancer
"""
from __future__ import annotations

import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.security import rate_limit_check, validator
from locales.i18n import t
from search_recommendation.adaptive_weights import (
    get_user_rebalance_profile,
    reset_user_weights,
)
from search_recommendation.models import (
    SearchFilter,
    SearchMode,
    SearchQuery,
    SortBy,
    WeightConfig,
)
from search_recommendation.service import search_svc
from search_recommendation.views import (
    RecommendationView,
    SearchResultsView,
    build_recommendation_embed,
    build_search_embed,
)
from utils.helpers import ensure_user, get_user_lang, get_user_timezone

log = logging.getLogger(__name__)

_SORT_CHOICES = [
    app_commands.Choice(name="📊 Best Match (relevance)", value="relevance"),
    app_commands.Choice(name="📅 Earliest Deadline", value="deadline_asc"),
    app_commands.Choice(name="📅 Latest Deadline", value="deadline_desc"),
    app_commands.Choice(name="🔴 Highest Priority", value="priority_desc"),
    app_commands.Choice(name="🆕 Newest First", value="created_desc"),
]

_STATUS_CHOICES = [
    app_commands.Choice(name="⏳ Pending", value="Pending"),
    app_commands.Choice(name="🏃 In Progress", value="In_Progress"),
    app_commands.Choice(name="🔎 In Review", value="In_Review"),
    app_commands.Choice(name="⛔ Blocked", value="Blocked"),
    app_commands.Choice(name="✅ Completed", value="Completed"),
]

_SCOPE_CHOICES = [
    app_commands.Choice(name="📋 Personal Tasks", value="personal"),
    app_commands.Choice(name="🏛️ Guild Tasks", value="guild"),
]

_SEARCH_MODE_CHOICES = [
    app_commands.Choice(name="🔀 Hybrid (FTS + BM25+ RRF)", value="hybrid"),
    app_commands.Choice(name="🧠 Semantic (Local BM25+ N-Gram)", value="semantic"),
    app_commands.Choice(name="⚡ Exact FTS (PostgreSQL)", value="fts"),
]


class SearchRecommendationCog(commands.Cog, name="SearchRecommendation"):
    """Cog providing /search (FTS/BM25+/RRF Hybrid) and /recommend (Adaptive MWU/Bandit/WSJF)."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # ──────────────────────────────────────────────────────────────────────────
    # /search
    # ──────────────────────────────────────────────────────────────────────────

    @app_commands.command(
        name="search",
        description="🔍 ค้นหา Task (FTS / Local BM25+ / Hybrid RRF) / Search tasks",
    )
    @app_commands.describe(
        query="คำค้นหา / Search keyword (title, tags, description)",
        mode="โหมดค้นหา (fts / semantic BM25+ / hybrid RRF) / Retrieval mode",
        status="กรองตามสถานะ / Filter by status",
        priority="กรองตาม Priority ขั้นต่ำ (0–7) / Min priority level",
        sort="เรียงลำดับ / Sort order",
        scope="ขอบเขต / Search scope (personal or guild tasks)",
        page_size="จำนวนผลลัพธ์ต่อหน้า (1–25) / Results per page",
    )
    @app_commands.choices(
        mode=_SEARCH_MODE_CHOICES,
        status=_STATUS_CHOICES,
        sort=_SORT_CHOICES,
        scope=_SCOPE_CHOICES,
    )
    @rate_limit_check("search")
    async def search(
        self,
        interaction: discord.Interaction,
        query: str = "",
        mode: Optional[app_commands.Choice[str]] = None,
        status: Optional[app_commands.Choice[str]] = None,
        priority: Optional[int] = None,
        sort: Optional[app_commands.Choice[str]] = None,
        scope: Optional[app_commands.Choice[str]] = None,
        page_size: int = 10,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)
        await ensure_user(uid, lang)

        clean_query = validator.sanitize(query, 200) if query else ""
        if clean_query and validator.is_suspicious(clean_query):
            await interaction.response.send_message(t("err_suspicious", lang), ephemeral=True)
            return

        guild_id_val: Optional[str] = None
        owner_id_val: Optional[str] = None
        scope_val = scope.value if scope else "personal"
        is_personal = (scope_val != "guild" or interaction.guild is None)

        await interaction.response.defer(ephemeral=True)

        is_admin = bool(
            interaction.guild
            and getattr(getattr(interaction.user, "guild_permissions", None), "administrator", False) is True
        )

        if not is_personal and interaction.guild:
            guild_id_val = str(interaction.guild.id)
            scope_label = t("recommend_scope_guild", lang)
        else:
            owner_id_val = uid
            scope_label = t("recommend_scope_personal", lang)

        sort_by = SortBy.RELEVANCE
        if sort:
            try:
                sort_by = SortBy(sort.value)
            except ValueError:
                pass

        search_mode = SearchMode.HYBRID if clean_query else SearchMode.FTS
        if mode:
            try:
                search_mode = SearchMode(mode.value)
            except ValueError:
                pass

        page_size = max(1, min(page_size, 25))

        active_filters: list[str] = []
        if clean_query:
            active_filters.append(f'🔍 "{clean_query[:30]}" [{search_mode.value}]')
        if status:
            active_filters.append(f"Status: {status.value}")
        if priority is not None:
            active_filters.append(f"P{priority}+")

        search_query = SearchQuery(
            text=clean_query,
            filter=SearchFilter(
                owner_id=owner_id_val,
                guild_id=guild_id_val,
                caller_id=uid,
                is_guild_admin=is_admin,
                status=status.value if status else None,
                priority_min=priority,
            ),
            sort_by=sort_by,
            page=1,
            page_size=page_size,
            mode=search_mode,
        )

        try:
            result_page = await search_svc.search(search_query)
        except Exception as exc:
            log.error("Search command error: %s", exc, exc_info=True)
            await interaction.followup.send(t("err_db", lang), ephemeral=True)
            return

        embed = build_search_embed(result_page, lang, tz_name, scope_label, active_filters)
        view = SearchResultsView(
            uid=uid,
            lang=lang,
            tz_name=tz_name,
            query=search_query,
            initial_result=result_page,
            scope_label=scope_label,
            active_filters=active_filters,
        )

        await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        view._message = await interaction.original_response()

    # ──────────────────────────────────────────────────────────────────────────
    # /recommend group  (tasks + rebalance)
    # ──────────────────────────────────────────────────────────────────────────

    recommend_group = app_commands.Group(
        name="recommend",
        description="🎯 แนะนำงานที่ควรทำก่อนและปรับน้ำหนักอัจฉริยะ / Smart recommendations & rebalance",
    )

    @recommend_group.command(
        name="tasks",
        description="🎯 แนะนำงานที่ควรทำก่อน (Adaptive MWU / WSJF / Preset) / Get ranked task recommendations",
    )
    @app_commands.describe(
        limit="จำนวน Task ที่ต้องการแนะนำ (1–10) / Number of recommendations (1–10)",
        scope="ขอบเขต / Scope: personal tasks or guild shared tasks",
        preset="โหมดน้ำหนักคะแนน / Scoring preset (adaptive uses MWU + Bandit + WSJF)",
    )
    @app_commands.choices(
        scope=[
            app_commands.Choice(name="📋 Personal Tasks", value="personal"),
            app_commands.Choice(name="🏛️ Guild Tasks", value="guild"),
        ],
        preset=[
            app_commands.Choice(name="🧠 Adaptive (MWU + Bandit + WSJF)", value="adaptive"),
            app_commands.Choice(name="⚖️ Balanced (default)", value="default"),
            app_commands.Choice(name="⚡ Urgency-focused", value="urgency"),
            app_commands.Choice(name="🔴 Priority-focused", value="priority"),
        ],
    )
    @rate_limit_check("command")
    async def recommend_tasks(
        self,
        interaction: discord.Interaction,
        limit: int = 5,
        scope: Optional[app_commands.Choice[str]] = None,
        preset: Optional[app_commands.Choice[str]] = None,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)
        await ensure_user(uid, lang)

        guild_id_val: Optional[str] = None
        scope_val = scope.value if scope else "personal"
        is_personal = (scope_val != "guild" or interaction.guild is None)

        await interaction.response.defer(ephemeral=True)
        limit = max(1, min(limit, 10))

        if not is_personal and interaction.guild:
            guild_id_val = str(interaction.guild.id)
            scope_label = t("recommend_scope_guild", lang)
        else:
            scope_label = t("recommend_scope_personal", lang)

        preset_val = preset.value if preset else "adaptive"
        arm_used = preset_val
        wsjf_blend = 0.0

        if preset_val == "urgency":
            weights = WeightConfig.urgency_focused()
        elif preset_val == "priority":
            weights = WeightConfig.priority_focused()
        elif preset_val == "default":
            weights = WeightConfig.default()
        else:
            profile = await get_user_rebalance_profile(uid)
            arm_used = profile.selected_arm
            wsjf_blend = profile.wsjf_blend
            if arm_used == "urgency":
                weights = WeightConfig.urgency_focused()
            elif arm_used == "priority":
                weights = WeightConfig.priority_focused()
            else:
                weights = profile.weights

        try:
            recommendations = await search_svc.recommend(
                user_id=uid,
                guild_id=guild_id_val,
                limit=limit,
                weights=weights,
            )
            # Blend WSJF (Feature 99) when adaptive or wsjf bandit arm is active
            if wsjf_blend > 0.0 and recommendations and arm_used in ("adaptive", "wsjf"):
                eff_blend = wsjf_blend * (1.5 if arm_used == "wsjf" else 1.0)
                eff_blend = min(0.5, eff_blend)
                for rec in recommendations:
                    blended = (1.0 - eff_blend) * rec.total_score + eff_blend * rec.breakdown.wsjf_score
                    rec.total_score = round(min(100.0, blended), 2)
                recommendations.sort(key=lambda r: r.total_score, reverse=True)
                for idx, rec in enumerate(recommendations, start=1):
                    rec.rank = idx
        except Exception as exc:
            log.error("Recommend command error: %s", exc, exc_info=True)
            await interaction.followup.send(t("err_db", lang), ephemeral=True)
            return

        embed = build_recommendation_embed(recommendations, lang, tz_name, scope_label, weights)
        embed.set_footer(text=f"Arm: {arm_used} · Click ✅ Done / ⚡ Start / ⏭️ Skip to train your weights")
        view = RecommendationView(
            uid=uid,
            lang=lang,
            tz_name=tz_name,
            guild_id=guild_id_val,
            recommendations=recommendations,
            weights=weights,
            scope_label=scope_label,
            arm_name=arm_used,
        )

        await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        view._message = await interaction.original_response()

    @recommend_group.command(
        name="rebalance",
        description="⚖️ ดู/รีเซ็ตค่าน้ำหนักแนะนำงานส่วนบุคคล (MWU + Bandit + WSJF) / Inspect or reset weights",
    )
    @app_commands.describe(
        reset="ตั้งเป็น True เพื่อรีเซ็ตน้ำหนักกลับเป็นค่าเริ่มต้น / Reset weights to default",
    )
    @rate_limit_check("command")
    async def recommend_rebalance(
        self,
        interaction: discord.Interaction,
        reset: bool = False,
    ) -> None:
        """Inspect or reset personalized MWU + Thompson Sampling/UCB1 + WSJF weights (Feature 16)."""
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        profile = await reset_user_weights(uid) if reset else await get_user_rebalance_profile(uid)
        w = profile.weights

        embed = discord.Embed(
            title=f"⚖️ {t('rec_rebalance_title', lang)}",
            description=(
                (t("rec_rebalance_reset_done", lang) + "\n\n" if reset else "")
                + f"**Feedback Recorded:** `{profile.feedback_count}` · "
                f"**Active Bandit Arm:** `{profile.selected_arm}` · "
                f"**WSJF Blend:** `{profile.wsjf_blend * 100:.0f}%`"
            ),
            color=0x57F287 if reset else 0x5865F2,
        )
        embed.add_field(
            name="🎛️ Personalized MWU WeightConfig",
            value=(
                f"• Priority: **{w.priority*100:.1f}%** · Urgency: **{w.urgency*100:.1f}%**\n"
                f"• Overdue: **{w.overdue*100:.1f}%** · Age: **{w.age*100:.1f}%**\n"
                f"• Assignment: **{w.assignment*100:.1f}%** · Status: **{w.status*100:.1f}%**"
            ),
            inline=False,
        )
        arm_lines = [
            f"• `{a.arm:<8}` — pulls:`{a.pulls}` · Beta(`{a.alpha:.1f}`,`{a.beta:.1f}`) · μ:`{a.thompson_mean:.2f}` · UCB1:`{a.ucb1_score:.2f}`"
            for a in profile.arms
        ]
        embed.add_field(
            name="🎰 Thompson Sampling / UCB1 Bandit (F120)",
            value="\n".join(arm_lines) or "—",
            inline=False,
        )
        embed.set_footer(text=t("nlp_local_footer", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SearchRecommendationCog(bot))
