"""
cpm_roadmap/cog.py — Discord Slash Commands for Strategic Roadmap & Health Predictor.

Commands:
  /roadmap view project_id:[id]       — ดูแผนผังยุทธศาสตร์พร้อมสถานะสุขภาพ (On Track / At Risk / Delayed)
  /roadmap create project_id:[id]     — สร้าง Milestone เชิงยุทธศาสตร์ใหม่ (ผ่าน Modal)
  /roadmap attach task_id:[id] ...    — ผูก Task เข้ากับ Milestone
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
from typing import Dict, Optional

import discord
from discord import app_commands
from discord.ext import commands

from collaboration import service as collab_service
from core.security import rate_limit_check
from cpm_roadmap import cpm_engine, gantt_renderer, roadmap_service
from cpm_roadmap.models import MilestoneHealth
from cpm_roadmap.views import (
    GanttSwitchView,
    MilestoneCreateModal,
    build_cpm_embed,
    build_gantt_embed,
    build_roadmap_embed,
)
from locales.i18n import t
from utils.helpers import ensure_user, get_user_lang

log = logging.getLogger(__name__)


async def _guild_only(interaction: discord.Interaction, lang: str = "th") -> bool:
    """Ensure interaction is run inside a guild."""
    if not interaction.guild:
        await interaction.response.send_message(t("proj_guild_only", lang), ephemeral=True)
        return False
    return True


class RoadmapCog(commands.Cog, name="Strategic Roadmap"):
    """Strategic Milestone Roadmap & Health Predictor Cog."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    roadmap = app_commands.Group(
        name="roadmap",
        description="🗺️ Strategic Milestone Roadmap & Health Predictor",
    )

    # ─────────────────────────────────────────────────────────────────────────
    # /roadmap view
    # ─────────────────────────────────────────────────────────────────────────

    @roadmap.command(name="view", description="ดูแผนผัง Roadmap เชิงยุทธศาสตร์และสถานะสุขภาพโครงการ")
    @app_commands.describe(project_id="Project ID number")
    @rate_limit_check("command")
    async def roadmap_view(self, interaction: discord.Interaction, project_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await ensure_user(uid, lang)
        await interaction.response.defer()

        guild_id = str(interaction.guild.id)
        try:
            project = await collab_service.get_project(project_id, guild_id)
        except collab_service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return

        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
        is_home_admin = is_admin and str(project.guild_id) == guild_id
        if not is_home_admin and project.owner_id != uid:
            role = await collab_service.get_member_role(project_id, uid)
            if role is None:
                await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
                return

        milestones = (await roadmap_service.get_project_milestones(project_id))[:25]
        try:
            health_map = await roadmap_service.predict_project_milestones_health(
                project_id,
                milestones,
                project_created_at=getattr(project, "created_at", None),
            )
        except Exception as exc:
            log.warning("Could not predict milestone health batch for project %d: %s", project_id, exc)
            health_map = {}

        embed = build_roadmap_embed(
            project_name=f"{project.emoji} {project.name}",
            project_id=project_id,
            milestones=milestones,
            health_map=health_map,
            lang=lang,
        )
        await interaction.followup.send(embed=embed)

    # ─────────────────────────────────────────────────────────────────────────
    # /roadmap create
    # ─────────────────────────────────────────────────────────────────────────

    @roadmap.command(name="create", description="สร้าง Strategic Milestone ใหม่ในโครงการ")
    @app_commands.describe(project_id="Project ID number")
    @rate_limit_check("command")
    async def roadmap_create(self, interaction: discord.Interaction, project_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await ensure_user(uid, lang)

        guild_id = str(interaction.guild.id)
        try:
            project = await collab_service.get_project(project_id, guild_id)
        except collab_service.ProjectNotFound:
            await interaction.response.send_message(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return

        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
        is_home_admin = is_admin and str(project.guild_id) == guild_id
        role = await collab_service.get_member_role(project_id, uid)
        if not (is_home_admin or project.owner_id == uid or role in ("owner", "lead", "member")):
            await interaction.response.send_message(t("proj_no_permission", lang), ephemeral=True)
            return

        modal = MilestoneCreateModal(project_id, lang)
        await interaction.response.send_modal(modal)

    # ─────────────────────────────────────────────────────────────────────────
    # /roadmap attach
    # ─────────────────────────────────────────────────────────────────────────

    @roadmap.command(name="attach", description="ผูก Task เข้ากับ Milestone / Attach task to a milestone")
    @app_commands.describe(
        task_id="Task ID number",
        milestone_id="Milestone ID number",
        project_id="Project ID number",
    )
    @rate_limit_check("command")
    async def roadmap_attach(
        self,
        interaction: discord.Interaction,
        task_id: int,
        milestone_id: int,
        project_id: int,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)

        guild_id = str(interaction.guild.id)
        try:
            project = await collab_service.get_project(project_id, guild_id)
        except collab_service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return

        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
        is_home_admin = is_admin and str(project.guild_id) == guild_id
        role = await collab_service.get_member_role(project_id, uid)
        if not (is_home_admin or project.owner_id == uid or role in ("owner", "lead", "member")):
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        milestone = await roadmap_service.get_milestone(milestone_id)
        if not milestone or milestone.project_id != project_id:
            await interaction.followup.send(f"❌ ไม่พบ Milestone #{milestone_id} ในโครงการ #{project_id}", ephemeral=True)
            return

        try:
            task = await collab_service.get_project_task(task_id, project_id, guild_id)
        except collab_service.TaskNotFound:
            await interaction.followup.send(t("task_not_found", lang, task_id=task_id), ephemeral=True)
            return
        if getattr(task, "is_private", False) and not (is_home_admin or project.owner_id == uid or role == "lead" or task.owner_id == uid):
            await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
            return

        ok = await roadmap_service.attach_task_to_milestone(task_id, milestone_id, project_id)
        if ok:
            await interaction.followup.send(
                t("milestone_attached", lang, task_id=task_id, milestone_id=milestone_id, title=milestone.title),
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                f"❌ #{task_id}",
                ephemeral=True,
            )

    # ─────────────────────────────────────────────────────────────────────────
    # Feature 47: /roadmap graph — Topological DAG & Critical Path Visualizer PNG
    # ─────────────────────────────────────────────────────────────────────────

    @roadmap.command(
        name="graph",
        description="🕸️ Render Topological DAG & Critical Path Visualizer PNG (Slack=0 + Betweenness)",
    )
    @app_commands.describe(project_id="Project ID number to visualize")
    @rate_limit_check("command")
    async def roadmap_graph(self, interaction: discord.Interaction, project_id: int) -> None:
        from portal.graph_math import compute_brandes_betweenness
        from visualization.studio_renderers import render_cpm_dag_png

        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not await _guild_only(interaction, lang):
            return
        await ensure_user(uid, lang)
        await interaction.response.defer(thinking=True)

        guild_id = str(interaction.guild.id)
        try:
            project = await collab_service.get_project(project_id, guild_id)
        except collab_service.ProjectNotFound:
            await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
            return

        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
        is_home_admin = is_admin and str(project.guild_id) == guild_id
        if not is_home_admin and project.owner_id != uid:
            role = await collab_service.get_member_role(project_id, uid)
            if role is None:
                await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
                return

        cpm_res = await cpm_engine.calculate_project_cpm(project_id, include_private=False)
        if cpm_res.has_cycle:
            await interaction.followup.send(
                t("cpm_cycle_error", lang, project_id=project_id),
                ephemeral=True,
            )
            return

        node_ids = [f"task:{tid}" for tid in cpm_res.nodes.keys()]
        edges = [
            (f"task:{tid}", f"task:{s}")
            for tid, node in cpm_res.nodes.items()
            for s in node.successors
            if s in cpm_res.nodes
        ]
        def _compute_and_render_dag():
            bc_map = compute_brandes_betweenness(node_ids, edges, directed=False, normalized=True)
            return render_cpm_dag_png(
                f"{project.emoji} {project.name}",
                cpm_res,
                bc_map,
            )

        png_buf = await asyncio.to_thread(_compute_and_render_dag)
        embed = discord.Embed(
            title=f"🕸️ {t('viz_dag_title', lang)} — {project.name}",
            description=(
                f"**Nodes:** `{len(cpm_res.nodes)}` · **Critical Path:** `{len(cpm_res.critical_path)}` tasks "
                f"(`{cpm_res.total_duration_hours:.1f}h`)\n"
                f"Red = Critical Path (`Slack = 0`) · Gold `[HUB]` = High Betweenness Centrality (F109)"
            ),
            color=0xED4245 if cpm_res.is_at_risk else 0x5865F2,
        )
        embed.set_image(url="attachment://cpm_dag.png")
        await interaction.followup.send(embed=embed, file=discord.File(png_buf, filename="cpm_dag.png"))


async def setup(bot: commands.Bot) -> None:
    """Setup hook to register Roadmap Cog."""
    await bot.add_cog(RoadmapCog(bot))

