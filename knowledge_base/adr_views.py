"""
knowledge_base/adr_views.py — Interactive Modals & Views for /decision (ADRs & Postmortems).
"""
from __future__ import annotations

import io
import logging
from datetime import datetime
from typing import Any, Optional

import discord
from discord import ui

from knowledge_base import adr_service
from knowledge_base import service as doc_service
from knowledge_base.adr_service import ArchitectureDecision, format_adr_markdown
from locales.i18n import t

log = logging.getLogger(__name__)


def _is_admin(user: discord.User | discord.Member, guild: Optional[discord.Guild]) -> bool:
    return bool(
        guild and hasattr(user, "guild_permissions") and user.guild_permissions.administrator
    )


class ADRCreateModal(ui.Modal):
    """Structured modal to author an Architecture Decision Record (ADR)."""

    def __init__(
        self,
        guild_id: str,
        lang: str,
        *,
        project_id: Optional[int] = None,
        is_guild_admin: bool = False,
    ) -> None:
        super().__init__(title=t("adr_modal_title", lang)[:45])
        self.guild_id = guild_id
        self.lang = lang
        self.project_id = project_id
        self.is_guild_admin = is_guild_admin

        self.adr_title = ui.TextInput(
            label=t("adr_field_title", lang)[:45],
            placeholder="e.g. Adopt PostgreSQL JSONB for custom fields",
            max_length=150,
            required=True,
        )
        self.adr_context = ui.TextInput(
            label=t("adr_field_context", lang)[:45],
            placeholder="Problem statement, constraints, and forces...",
            style=discord.TextStyle.paragraph,
            max_length=1500,
            required=True,
        )
        self.adr_options = ui.TextInput(
            label=t("adr_field_options", lang)[:45],
            placeholder="Option A vs Option B (pros/cons)",
            style=discord.TextStyle.paragraph,
            max_length=1000,
            required=False,
        )
        self.adr_decision = ui.TextInput(
            label=t("adr_field_decision", lang)[:45],
            placeholder="Chosen option and core rationale...",
            style=discord.TextStyle.paragraph,
            max_length=1500,
            required=True,
        )
        self.adr_consequences = ui.TextInput(
            label=t("adr_field_consequences", lang)[:45],
            placeholder="Positive outcomes, trade-offs, and follow-up risks...",
            style=discord.TextStyle.paragraph,
            max_length=1000,
            required=False,
        )
        self.add_item(self.adr_title)
        self.add_item(self.adr_context)
        self.add_item(self.adr_options)
        self.add_item(self.adr_decision)
        self.add_item(self.adr_consequences)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        try:
            adr = await adr_service.create_adr(
                guild_id=self.guild_id,
                author_id=uid,
                title=self.adr_title.value,
                context=self.adr_context.value,
                options_text=self.adr_options.value,
                decision=self.adr_decision.value,
                consequences=self.adr_consequences.value,
                project_id=self.project_id,
                is_guild_admin=self.is_guild_admin,
            )
        except (adr_service.ADRAccessDenied, adr_service.ADRValidationError) as exc:
            await interaction.response.send_message(t(str(exc), self.lang), ephemeral=True)
            return
        except Exception as exc:
            log.error("ADRCreateModal failed: %s", exc, exc_info=True)
            await interaction.response.send_message(t("err_db", self.lang), ephemeral=True)
            return

        view = ADRDetailView(adr, self.guild_id, uid, self.lang, is_guild_admin=self.is_guild_admin)
        await interaction.response.send_message(
            content=t("adr_created_ok", self.lang, code=adr.code, title=adr.title),
            embed=view.make_embed(),
            view=view,
            ephemeral=(self.project_id is not None),
        )


class ADRDetailView(ui.View):
    """Interactive ADR viewer with status transition buttons and .md export."""

    def __init__(
        self,
        adr: ArchitectureDecision,
        guild_id: str,
        user_id: str,
        lang: str,
        *,
        is_guild_admin: bool = False,
    ) -> None:
        super().__init__(timeout=300)
        self.adr = adr
        self.guild_id = guild_id
        self.user_id = user_id
        self.lang = lang
        self.is_guild_admin = is_guild_admin

    def make_embed(self) -> discord.Embed:
        color_map = {
            "Proposed": 0xFEE75C,
            "Accepted": 0x57F287,
            "Rejected": 0xED4245,
            "Deprecated": 0x99AAB5,
            "Superseded": 0x5865F2,
        }
        ts = self.adr.updated_at.strftime("%Y-%m-%d %H:%M UTC") if isinstance(self.adr.updated_at, datetime) else str(self.adr.updated_at)[:16]
        scope = f"📁 Project #{self.adr.project_id}" if self.adr.project_id else "🌐 Guild ADR"
        embed = discord.Embed(
            title=f"{self.adr.status_emoji} {self.adr.code} — {self.adr.title}"[:256],
            description=f"{scope} · Status: **`{self.adr.status}`** · ✍️ <@{self.adr.author_id or '0'}> · 🕒 `{ts}`",
            color=color_map.get(self.adr.status, 0x5865F2),
        )
        embed.add_field(name="📌 Context", value=(self.adr.context or "—")[:1024], inline=False)
        if self.adr.options_text:
            embed.add_field(name="⚖️ Considered Options", value=self.adr.options_text[:1024], inline=False)
        embed.add_field(name="✅ Decision", value=(self.adr.decision or "—")[:1024], inline=False)
        if self.adr.consequences:
            embed.add_field(name="🌊 Consequences", value=self.adr.consequences[:1024], inline=False)
        if self.adr.superseded_by:
            embed.add_field(name="🔄 Superseded By", value=f"ADR ID `#{self.adr.superseded_by}`", inline=True)
        embed.set_footer(text=f"{self.adr.code} · {t('footer_text', self.lang)}")
        return embed

    async def _transition(self, interaction: discord.Interaction, status: str) -> None:
        uid = str(interaction.user.id)
        is_admin = _is_admin(interaction.user, interaction.guild)
        try:
            self.adr = await adr_service.update_adr_status(
                self.guild_id, self.adr.adr_number, status, uid, is_guild_admin=is_admin
            )
        except (adr_service.ADRNotFound, adr_service.ADRAccessDenied, adr_service.ADRValidationError) as exc:
            await interaction.response.send_message(t(str(exc), self.lang), ephemeral=True)
            return
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    @ui.button(label="🟢 Accept", style=discord.ButtonStyle.success, row=0)
    async def accept_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._transition(interaction, "Accepted")

    @ui.button(label="🔴 Reject", style=discord.ButtonStyle.danger, row=0)
    async def reject_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._transition(interaction, "Rejected")

    @ui.button(label="⚪ Deprecate", style=discord.ButtonStyle.secondary, row=0)
    async def deprecate_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._transition(interaction, "Deprecated")

    @ui.button(label="📥 Export .md", style=discord.ButtonStyle.primary, row=0)
    async def export_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        md = format_adr_markdown(self.adr).encode("utf-8")
        fname = f"{self.adr.code.lower()}.md"
        await interaction.response.send_message(
            file=discord.File(io.BytesIO(md), filename=fname),
            ephemeral=True,
        )


class PostmortemReportView(ui.View):
    """Interactive controls for an auto-generated Incident Postmortem report."""

    def __init__(
        self,
        report: dict[str, Any],
        guild_id: str,
        user_id: str,
        lang: str,
        *,
        is_guild_admin: bool = False,
    ) -> None:
        super().__init__(timeout=300)
        self.report = report
        self.guild_id = guild_id
        self.user_id = user_id
        self.lang = lang
        self.is_guild_admin = is_guild_admin

    @ui.button(label="📚 Save to /doc Wiki", style=discord.ButtonStyle.success, row=0)
    async def save_doc_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            doc = await doc_service.create_document(
                guild_id=self.guild_id,
                author_id=self.user_id,
                title=f"Postmortem: #{self.report['task_id']} {self.report['task_title']}"[:150],
                content_markdown=self.report["markdown"],
                doc_type="sop",
                project_id=self.report.get("project_id"),
                task_id=self.report["task_id"],
                is_guild_admin=self.is_guild_admin,
            )
        except (doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.followup.send(t(str(exc), self.lang), ephemeral=True)
            return
        button.disabled = True
        await interaction.edit_original_response(view=self)
        await interaction.followup.send(
            t("doc_created_msg", self.lang, doc_id=doc.doc_id, slug=doc.slug or doc.doc_id),
            ephemeral=True,
        )

    @ui.button(label="📥 Export .md", style=discord.ButtonStyle.secondary, row=0)
    async def export_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        payload = self.report["markdown"].encode("utf-8")
        fname = f"postmortem-task-{self.report['task_id']}.md"
        await interaction.response.send_message(
            file=discord.File(io.BytesIO(payload), filename=fname),
            ephemeral=True,
        )
