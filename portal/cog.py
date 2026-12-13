"""
portal/cog.py — Discord Slash Commands for Pillar 4 Pure In-Process Micro-Portal.

Commands (/portal group):
  /portal board    — Feature 17: 15-min HMAC-signed Web Kanban & Gantt Viewer
  /portal status   — Feature 18: Opt-in Read-Only SLA & Project Health Status Page
  /portal graph    — Feature 19: Interactive SVG Mindmap & Dependency Explorer (PageRank/Betweenness/Louvain)
  /portal rss      — Feature 20: Authenticated Atom 1.0 / RSS 2.0 Activity & Deadline Feed
  /portal invoice  — Feature 21: Client Timesheet & Invoice Web Print View (Save as PDF)
  /portal badge    — Feature 22: Dynamic Pure Python SVG Status Badges
"""
from __future__ import annotations

import logging
import os
from typing import Any, Optional
from urllib.parse import urlsplit

import discord
from discord import app_commands
from discord.ext import commands

from core.config import config
from core.security import rate_limit_check
from locales.i18n import t
from portal.service import verify_project_access
from portal.tokens import (
    revoke_rotatable_token,
    sign_ephemeral_token,
    upsert_rotatable_token,
)
from utils.helpers import ensure_user, get_user_lang

log = logging.getLogger(__name__)


def _resolve_public_base_url() -> Optional[str]:
    """
    Resolve validated public base URL for portal links.
    Checks PORTAL_PUBLIC_URL -> CALENDAR_PUBLIC_URL -> config.webserver.public_url.
    Allows https:// always, and http://localhost or http://127.0.0.1 for local development.
    """
    raw = (
        os.getenv("PORTAL_PUBLIC_URL", "").strip()
        or os.getenv("CALENDAR_PUBLIC_URL", "").strip()
        or (config.webserver.public_url or "").strip()
    ).rstrip("/")
    if not raw:
        return None
    parts = urlsplit(raw)
    if not parts.netloc or parts.query or parts.fragment or parts.path not in ("", "/"):
        return None
    if parts.scheme == "https":
        return raw
    if parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1"):
        return raw
    return None


def _is_guild_admin(interaction: discord.Interaction) -> bool:
    return isinstance(interaction.user, discord.Member) and bool(
        interaction.user.guild_permissions.administrator
    )


class PortalCog(commands.Cog, name="Micro-Portal"):
    """Pure In-Process aiohttp Micro-Portal & Signed Web Views (Gen 6.0 Pillar 4)."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    portal_group = app_commands.Group(
        name="portal",
        description="🌐 Signed web views, live status pages, SVG graphs, RSS feeds & badges",
    )

    # ── Feature 17: /portal board ─────────────────────────────────────────────

    @portal_group.command(
        name="board",
        description="🗂️ Open 15-min signed Kanban & Gantt board in your browser",
    )
    @app_commands.describe(
        project_id="Optional project ID (omit for your personal workspace board)",
        view="Default view mode when opening the board",
    )
    @app_commands.choices(
        view=[
            app_commands.Choice(name="Kanban Board", value="kanban"),
            app_commands.Choice(name="Gantt Timeline", value="gantt"),
        ]
    )
    @rate_limit_check("command")
    async def portal_board(
        self,
        interaction: discord.Interaction,
        project_id: Optional[int] = None,
        view: str = "kanban",
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        base_url = _resolve_public_base_url()
        if not base_url:
            await interaction.followup.send(t("portal_public_url_missing", lang), ephemeral=True)
            return

        guild_id = str(interaction.guild_id) if interaction.guild_id else None
        is_admin = _is_guild_admin(interaction)
        if project_id is not None:
            try:
                proj = await verify_project_access(
                    project_id,
                    uid,
                    guild_id=guild_id,
                    is_guild_admin=is_admin,
                )
                scope_label = f"{proj.get('emoji') or '📁'} {proj['name']} (#{project_id})"
            except PermissionError:
                await interaction.followup.send(t("portal_forbidden", lang), ephemeral=True)
                return
            except ValueError as exc:
                await interaction.followup.send(f"❌ {exc}", ephemeral=True)
                return
        else:
            scope_label = "Personal Workspace"

        board_opts: dict[str, Any] = {"view": view}
        if is_admin:
            board_opts["adm"] = True
        token, exp_ts = sign_ephemeral_token(
            "board",
            uid,
            guild_id=guild_id,
            project_id=project_id,
            opts=board_opts,
        )
        url = f"{base_url}/portal/board?token={token}"

        embed = discord.Embed(
            title=f"🗂️ {t('portal_board_title', lang)}",
            description=t(
                "portal_ephemeral_desc",
                lang,
                scope=scope_label,
                expires=f"<t:{exp_ts}:R>",
            ),
            color=0x5865F2,
        )
        btn_view = discord.ui.View()
        btn_view.add_item(discord.ui.Button(label="Open Board", url=url, style=discord.ButtonStyle.link))
        await interaction.followup.send(embed=embed, view=btn_view, ephemeral=True)

    # ── Feature 18: /portal status ────────────────────────────────────────────

    @portal_group.command(
        name="status",
        description="📡 Manage opt-in live SLA & Project Health status page",
    )
    @app_commands.describe(
        project_id="Project ID to manage the read-only status page for",
        action="Create/rotate link or revoke status page access",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Create / Rotate Link", value="link"),
            app_commands.Choice(name="Revoke Access", value="revoke"),
        ]
    )
    @rate_limit_check("command")
    async def portal_status(
        self,
        interaction: discord.Interaction,
        project_id: int,
        action: str = "link",
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        guild_id = str(interaction.guild_id) if interaction.guild_id else None
        try:
            proj = await verify_project_access(
                project_id,
                uid,
                guild_id=guild_id,
                is_guild_admin=_is_guild_admin(interaction),
                require_lead=True,
            )
        except PermissionError:
            await interaction.followup.send(t("portal_lead_required", lang), ephemeral=True)
            return
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        if action == "revoke":
            revoked = await revoke_rotatable_token("status", uid, project_id=project_id)
            msg_key = "portal_token_revoked" if revoked else "portal_token_none"
            await interaction.followup.send(t(msg_key, lang), ephemeral=True)
            return

        base_url = _resolve_public_base_url()
        if not base_url:
            await interaction.followup.send(t("portal_public_url_missing", lang), ephemeral=True)
            return

        raw_token, rotated = await upsert_rotatable_token(
            "status",
            uid,
            guild_id=str(proj["guild_id"]),
            project_id=project_id,
        )
        url = f"{base_url}/portal/status/{raw_token}"
        embed = discord.Embed(
            title=f"📡 {t('portal_status_title', lang)} — {proj['name']}",
            description=t("portal_status_created", lang, url=url),
            color=0x23A55A,
        )
        if rotated:
            embed.set_footer(text=t("portal_token_rotated_footer", lang))
        btn_view = discord.ui.View()
        btn_view.add_item(discord.ui.Button(label="Open Status Page", url=url, style=discord.ButtonStyle.link))
        await interaction.followup.send(embed=embed, view=btn_view, ephemeral=True)

    # ── Feature 19: /portal graph ─────────────────────────────────────────────

    @portal_group.command(
        name="graph",
        description="🕸️ Open interactive SVG mindmap & dependency explorer",
    )
    @app_commands.describe(
        project_id="Project ID to visualize Epics, Milestones & Dependencies",
    )
    @rate_limit_check("command")
    async def portal_graph(
        self,
        interaction: discord.Interaction,
        project_id: int,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        base_url = _resolve_public_base_url()
        if not base_url:
            await interaction.followup.send(t("portal_public_url_missing", lang), ephemeral=True)
            return

        guild_id = str(interaction.guild_id) if interaction.guild_id else None
        is_admin = _is_guild_admin(interaction)
        try:
            proj = await verify_project_access(
                project_id,
                uid,
                guild_id=guild_id,
                is_guild_admin=is_admin,
            )
        except PermissionError:
            await interaction.followup.send(t("portal_forbidden", lang), ephemeral=True)
            return
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        graph_opts = {"adm": True} if is_admin else None
        token, exp_ts = sign_ephemeral_token(
            "graph",
            uid,
            guild_id=guild_id,
            project_id=project_id,
            opts=graph_opts,
        )
        url = f"{base_url}/portal/graph?token={token}"
        embed = discord.Embed(
            title=f"🕸️ {t('portal_graph_title', lang)}",
            description=t(
                "portal_ephemeral_desc",
                lang,
                scope=f"{proj.get('emoji') or '📁'} {proj['name']} (#{project_id})",
                expires=f"<t:{exp_ts}:R>",
            ),
            color=0x5865F2,
        )
        btn_view = discord.ui.View()
        btn_view.add_item(discord.ui.Button(label="Open Dependency Graph", url=url, style=discord.ButtonStyle.link))
        await interaction.followup.send(embed=embed, view=btn_view, ephemeral=True)

    # ── Feature 20: /portal rss ───────────────────────────────────────────────

    @portal_group.command(
        name="rss",
        description="📰 Manage authenticated Atom 1.0 / RSS 2.0 deadline & activity feed",
    )
    @app_commands.describe(
        project_id="Optional project ID (omit for your personal deadlines & activity feed)",
        feed_format="Feed format: Atom 1.0 (default) or RSS 2.0",
        action="Create/rotate feed URL or revoke feed access",
    )
    @app_commands.choices(
        feed_format=[
            app_commands.Choice(name="Atom 1.0 (Standard)", value="atom"),
            app_commands.Choice(name="RSS 2.0", value="rss"),
        ],
        action=[
            app_commands.Choice(name="Create / Rotate Link", value="link"),
            app_commands.Choice(name="Revoke Access", value="revoke"),
        ],
    )
    @rate_limit_check("command")
    async def portal_rss(
        self,
        interaction: discord.Interaction,
        project_id: Optional[int] = None,
        feed_format: str = "atom",
        action: str = "link",
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        guild_id = str(interaction.guild_id) if interaction.guild_id else None
        if project_id is not None:
            try:
                proj = await verify_project_access(
                    project_id,
                    uid,
                    guild_id=guild_id,
                    is_guild_admin=False,
                )
                scope_label = f"{proj['name']} (#{project_id})"
            except PermissionError:
                await interaction.followup.send(t("portal_forbidden", lang), ephemeral=True)
                return
            except ValueError as exc:
                await interaction.followup.send(f"❌ {exc}", ephemeral=True)
                return
        else:
            scope_label = "Personal Feed"

        if action == "revoke":
            revoked = await revoke_rotatable_token("rss", uid, project_id=project_id)
            msg_key = "portal_token_revoked" if revoked else "portal_token_none"
            await interaction.followup.send(t(msg_key, lang), ephemeral=True)
            return

        base_url = _resolve_public_base_url()
        if not base_url:
            await interaction.followup.send(t("portal_public_url_missing", lang), ephemeral=True)
            return

        raw_token, rotated = await upsert_rotatable_token(
            "rss",
            uid,
            guild_id=guild_id,
            project_id=project_id,
        )
        suffix = "?format=rss" if feed_format == "rss" else ""
        url = f"{base_url}/feed/{raw_token}.xml{suffix}"
        embed = discord.Embed(
            title=f"📰 {t('portal_rss_title', lang)} — {scope_label}",
            description=t("portal_rss_created", lang, url=url),
            color=0xF0B232,
        )
        if rotated:
            embed.set_footer(text=t("portal_token_rotated_footer", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ── Feature 21: /portal invoice ───────────────────────────────────────────

    @portal_group.command(
        name="invoice",
        description="🧾 Open printable client timesheet & invoice web view (Save as PDF)",
    )
    @app_commands.describe(
        project_id="Project ID to generate the timesheet & invoice statement for",
        days="Lookback period in days (default: 30)",
        billable_only="Include only billable time logs in itemized table (default: True)",
    )
    @app_commands.choices(
        days=[
            app_commands.Choice(name="Last 7 days", value=7),
            app_commands.Choice(name="Last 14 days", value=14),
            app_commands.Choice(name="Last 30 days", value=30),
            app_commands.Choice(name="Last 60 days", value=60),
            app_commands.Choice(name="Last 90 days", value=90),
        ]
    )
    @rate_limit_check("command")
    async def portal_invoice(
        self,
        interaction: discord.Interaction,
        project_id: int,
        days: int = 30,
        billable_only: bool = True,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        base_url = _resolve_public_base_url()
        if not base_url:
            await interaction.followup.send(t("portal_public_url_missing", lang), ephemeral=True)
            return

        guild_id = str(interaction.guild_id) if interaction.guild_id else None
        is_admin = _is_guild_admin(interaction)
        try:
            proj = await verify_project_access(
                project_id,
                uid,
                guild_id=guild_id,
                is_guild_admin=is_admin,
            )
        except PermissionError:
            await interaction.followup.send(t("portal_forbidden", lang), ephemeral=True)
            return
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        inv_opts: dict[str, Any] = {"days": int(days), "billable_only": bool(billable_only)}
        if is_admin:
            inv_opts["adm"] = True
        token, exp_ts = sign_ephemeral_token(
            "invoice",
            uid,
            guild_id=guild_id,
            project_id=project_id,
            opts=inv_opts,
        )
        url = f"{base_url}/portal/invoice?token={token}"
        embed = discord.Embed(
            title=f"🧾 {t('portal_invoice_title', lang)}",
            description=t(
                "portal_ephemeral_desc",
                lang,
                scope=f"{proj['name']} (#{project_id}, {days}d)",
                expires=f"<t:{exp_ts}:R>",
            ),
            color=0x57F287,
        )
        btn_view = discord.ui.View()
        btn_view.add_item(discord.ui.Button(label="Open Printable Invoice", url=url, style=discord.ButtonStyle.link))
        await interaction.followup.send(embed=embed, view=btn_view, ephemeral=True)

    # ── Feature 22: /portal badge ─────────────────────────────────────────────

    @portal_group.command(
        name="badge",
        description="🏷️ Manage live dynamic SVG status badges for docs & wikis",
    )
    @app_commands.describe(
        project_id="Project ID to generate live SVG status badges for",
        metric="Badge metric to display (sprint, sla, tasks, or health)",
        action="Create/rotate badge token or revoke badge access",
    )
    @app_commands.choices(
        metric=[
            app_commands.Choice(name="Active Sprint %", value="sprint"),
            app_commands.Choice(name="SLA Compliance %", value="sla"),
            app_commands.Choice(name="Tasks Progress", value="tasks"),
            app_commands.Choice(name="Overall Health", value="health"),
        ],
        action=[
            app_commands.Choice(name="Create / Rotate Token", value="link"),
            app_commands.Choice(name="Revoke Access", value="revoke"),
        ],
    )
    @rate_limit_check("command")
    async def portal_badge(
        self,
        interaction: discord.Interaction,
        project_id: int,
        metric: str = "sprint",
        action: str = "link",
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        guild_id = str(interaction.guild_id) if interaction.guild_id else None
        try:
            proj = await verify_project_access(
                project_id,
                uid,
                guild_id=guild_id,
                is_guild_admin=_is_guild_admin(interaction),
                require_lead=True,
            )
        except PermissionError:
            await interaction.followup.send(t("portal_lead_required", lang), ephemeral=True)
            return
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        if action == "revoke":
            revoked = await revoke_rotatable_token("badge", uid, project_id=project_id)
            msg_key = "portal_token_revoked" if revoked else "portal_token_none"
            await interaction.followup.send(t(msg_key, lang), ephemeral=True)
            return

        base_url = _resolve_public_base_url()
        if not base_url:
            await interaction.followup.send(t("portal_public_url_missing", lang), ephemeral=True)
            return

        raw_token, rotated = await upsert_rotatable_token(
            "badge",
            uid,
            guild_id=str(proj["guild_id"]),
            project_id=project_id,
        )
        badge_url = f"{base_url}/badge/{raw_token}/{metric}.svg"
        md_snippet = f"![{proj['name']} {metric.upper()}]({badge_url})"
        embed = discord.Embed(
            title=f"🏷️ {t('portal_badge_title', lang)} — {proj['name']}",
            description=t("portal_badge_created", lang, url=badge_url, markdown=md_snippet),
            color=0x5865F2,
        )
        embed.add_field(
            name="All Available Metrics",
            value=(
                f"`sprint` · `sla` · `tasks` · `health`\n"
                f"Pattern: `{base_url}/badge/<token>/<metric>.svg`"
            ),
            inline=False,
        )
        if rotated:
            embed.set_footer(text=t("portal_token_rotated_footer", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ── Feature 73 / 98C: /portal flow ────────────────────────────────────────

    @portal_group.command(
        name="flow",
        description="⚡ เปิดหน้า Interactive SVG DAG Studio บน Browser (15 นาที) / Open signed NativeFlow SVG canvas",
    )
    @app_commands.describe(workflow_id="รหัส Workflow / NativeFlow Workflow ID")
    @rate_limit_check("command")
    async def portal_flow(self, interaction: discord.Interaction, workflow_id: int) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        base_url = _resolve_public_base_url()
        if not base_url:
            await interaction.followup.send(t("portal_public_url_missing", lang), ephemeral=True)
            return

        from native_flow import store as nf_store
        wf = await nf_store.get_workflow(workflow_id)
        if not wf:
            await interaction.followup.send(t("flow_not_found", lang, wf_id=workflow_id), ephemeral=True)
            return
        if wf.guild_id is not None:
            if gid != wf.guild_id or (wf.owner_id != uid and not _is_guild_admin(interaction)):
                await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                return
        elif wf.owner_id != uid:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return

        flow_opts: dict[str, Any] = {"workflow_id": wf.workflow_id}
        if _is_guild_admin(interaction):
            flow_opts["adm"] = True
        token, exp = sign_ephemeral_token(
            "flow", uid, guild_id=gid, opts=flow_opts
        )
        url = f"{base_url}/portal/flow?token={token}"
        embed = discord.Embed(
            title=f"⚡ NativeFlow SVG Canvas — #{wf.workflow_id} {wf.name}",
            description=f"[🌐 Open Interactive DAG Studio]({url})\n\n⏳ Link expires <t:{exp}:R> · 0% CDN · Live Trace & Node Inspector",
            color=0x5865F2,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PortalCog(bot))
