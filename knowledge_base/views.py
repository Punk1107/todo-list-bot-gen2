"""
knowledge_base/views.py — Interactive Discord UI Modals & Paginated Wiki Viewer for /doc.
"""
from __future__ import annotations

import io
import logging
from datetime import datetime
from typing import Optional

import discord
from discord import ui

from knowledge_base import service as doc_service
from knowledge_base.models import (
    DocBacklink,
    DocDiffResult,
    ProjectDocument,
    extract_snippet,
    split_markdown_pages,
)
from locales.i18n import t
from utils.helpers import get_user_lang

log = logging.getLogger(__name__)


def _is_admin(user: discord.User | discord.Member, guild: Optional[discord.Guild]) -> bool:
    return bool(
        guild and hasattr(user, "guild_permissions") and user.guild_permissions.administrator
    )


class DocCreateModal(ui.Modal):
    """Modal form to author a new Markdown wiki page."""

    def __init__(
        self,
        guild_id: str,
        lang: str,
        doc_type: str = "general",
        project_id: Optional[int] = None,
        task_id: Optional[int] = None,
        is_guild_admin: bool = False,
    ) -> None:
        super().__init__(title=t("doc_modal_create_title", lang)[:45])
        self.guild_id = guild_id
        self.lang = lang
        self.doc_type = doc_type
        self.project_id = project_id
        self.task_id = task_id
        self.is_guild_admin = is_guild_admin

        self.doc_title = ui.TextInput(
            label=t("doc_field_title", lang)[:45],
            placeholder=t("doc_field_title_ph", lang)[:100],
            max_length=150,
            required=True,
        )
        self.doc_slug = ui.TextInput(
            label=t("doc_field_slug", lang)[:45],
            placeholder="api-auth-spec (optional)",
            max_length=60,
            required=False,
        )
        self.doc_content = ui.TextInput(
            label=t("doc_field_content", lang)[:45],
            placeholder=t("doc_field_content_ph", lang)[:100],
            style=discord.TextStyle.paragraph,
            max_length=4000,
            required=True,
        )
        self.add_item(self.doc_title)
        self.add_item(self.doc_slug)
        self.add_item(self.doc_content)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        try:
            doc = await doc_service.create_document(
                guild_id=self.guild_id,
                author_id=uid,
                title=self.doc_title.value,
                content_markdown=self.doc_content.value,
                doc_type=self.doc_type,
                project_id=self.project_id,
                task_id=self.task_id,
                slug=self.doc_slug.value.strip() or None,
                is_guild_admin=self.is_guild_admin,
            )
        except (doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.response.send_message(t(str(exc), self.lang), ephemeral=True)
            return
        except Exception as exc:
            log.error("DocCreateModal error: %s", exc, exc_info=True)
            await interaction.response.send_message(t("err_db", self.lang), ephemeral=True)
            return

        viewer = DocViewerView(doc=doc, guild_id=self.guild_id, user_id=uid, lang=self.lang)
        await interaction.response.send_message(
            content=t("doc_created_msg", self.lang, doc_id=doc.doc_id, slug=doc.slug or doc.doc_id),
            embed=viewer.make_embed(),
            view=viewer,
            ephemeral=(self.task_id is not None or self.project_id is not None),
        )


class DocEditModal(ui.Modal):
    """Modal form pre-filled with existing Markdown wiki page for editing."""

    def __init__(self, doc: ProjectDocument, guild_id: str, lang: str, is_guild_admin: bool = False) -> None:
        super().__init__(title=t("doc_modal_edit_title", lang, doc_id=doc.doc_id)[:45])
        self.doc = doc
        self.guild_id = guild_id
        self.lang = lang
        self.is_guild_admin = is_guild_admin

        self.doc_title = ui.TextInput(
            label=t("doc_field_title", lang)[:45],
            default=doc.title[:150],
            max_length=150,
            required=True,
        )
        self.doc_content = ui.TextInput(
            label=t("doc_field_content", lang)[:45],
            default=doc.content_markdown[:4000],
            style=discord.TextStyle.paragraph,
            max_length=4000,
            required=True,
        )
        self.add_item(self.doc_title)
        self.add_item(self.doc_content)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        try:
            updated = await doc_service.update_document(
                guild_id=self.guild_id,
                doc_id=self.doc.doc_id,
                actor_id=uid,
                title=self.doc_title.value,
                content_markdown=self.doc_content.value,
                is_guild_admin=self.is_guild_admin,
            )
        except (doc_service.DocumentNotFound, doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.response.send_message(t(str(exc), self.lang), ephemeral=True)
            return
        except Exception as exc:
            log.error("DocEditModal error: %s", exc, exc_info=True)
            await interaction.response.send_message(t("err_db", self.lang), ephemeral=True)
            return

        viewer = DocViewerView(doc=updated, guild_id=self.guild_id, user_id=uid, lang=self.lang)
        await interaction.response.send_message(
            content=t("doc_updated_msg", self.lang, doc_id=updated.doc_id),
            embed=viewer.make_embed(),
            view=viewer,
            ephemeral=True,
        )


class DocViewerView(ui.View):
    """Paginated Markdown Wiki viewer with Edit, Export .md, History, Backlinks, and Delete actions."""

    def __init__(
        self,
        doc: ProjectDocument,
        guild_id: str,
        user_id: str,
        lang: str = "th",
        page: int = 0,
        backlinks: Optional[list[DocBacklink]] = None,
    ) -> None:
        super().__init__(timeout=300)
        self.doc = doc
        self.guild_id = guild_id
        self.user_id = user_id
        self.lang = lang
        self.backlinks: list[DocBacklink] = list(backlinks or [])
        self.pages = split_markdown_pages(doc.content_markdown)
        self.page = max(0, min(page, len(self.pages) - 1))
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        total = len(self.pages)
        self.prev_btn.disabled = (self.page <= 0)
        self.next_btn.disabled = (self.page >= total - 1)

    def make_embed(self) -> discord.Embed:
        scope_parts = []
        if self.doc.project_id:
            label = f"📁 {self.doc.project_name}" if self.doc.project_name else f"📁 Project #{self.doc.project_id}"
            scope_parts.append(label)
        else:
            scope_parts.append("🌐 Server Wiki")
        if self.doc.task_id:
            scope_parts.append(f"📌 Task #{self.doc.task_id}")
        if self.doc.slug:
            scope_parts.append(f"`/{self.doc.slug}`")

        updated_str = (
            self.doc.updated_at.strftime("%Y-%m-%d %H:%M UTC")
            if isinstance(self.doc.updated_at, datetime)
            else str(self.doc.updated_at)[:16]
        )
        header = (
            f"{' · '.join(scope_parts)}\n"
            f"Type: `{self.doc.doc_type}` · ✍️ <@{self.doc.author_id or '0'}> · 🕒 `{updated_str}`\n"
            f"────────────────────────\n"
        )
        body = self.pages[self.page]
        embed = discord.Embed(
            title=f"{self.doc.type_emoji} #{self.doc.doc_id} — {self.doc.title}",
            description=f"{header}{body}"[:4090],
            color=0x3B82F6,
        )
        if self.backlinks:
            ref_lines = [
                f"• **#{bl.source_doc_id} {bl.source_title}** (`/{bl.source_slug or bl.source_doc_id}`)"
                for bl in self.backlinks[:8]
            ]
            embed.add_field(
                name=f"🔗 {t('doc_referenced_by', self.lang)}",
                value="\n".join(ref_lines)[:1024],
                inline=False,
            )
        embed.set_footer(
            text=f"📄 {self.page + 1}/{len(self.pages)} · {t('footer_text', self.lang)}"
        )
        return embed

    async def _verify_access(
        self,
        interaction: discord.Interaction,
        *,
        require_write: bool = False,
    ) -> bool:
        uid = str(interaction.user.id)
        is_admin = _is_admin(interaction.user, interaction.guild)
        if self.doc.project_id is not None or self.doc.task_id is not None:
            try:
                await doc_service._verify_scope_access(
                    guild_id=self.guild_id,
                    user_id=uid,
                    project_id=self.doc.project_id,
                    task_id=self.doc.task_id,
                    require_write=require_write,
                    is_guild_admin=is_admin,
                    allow_deleted_task=not require_write,
                )
            except (doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
                await interaction.response.send_message(t(str(exc), self.lang), ephemeral=True)
                return False
            return True
        if require_write and self.doc.author_id != uid and not is_admin:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return False
        return True

    @ui.button(label="◀", style=discord.ButtonStyle.secondary, row=0)
    async def prev_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not await self._verify_access(interaction, require_write=False):
            return
        if self.page > 0:
            self.page -= 1
            self._sync_buttons()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    @ui.button(label="▶", style=discord.ButtonStyle.secondary, row=0)
    async def next_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not await self._verify_access(interaction, require_write=False):
            return
        if self.page < len(self.pages) - 1:
            self.page += 1
            self._sync_buttons()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    @ui.button(label="✏️ Edit", style=discord.ButtonStyle.primary, row=0)
    async def edit_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not await self._verify_access(interaction, require_write=True):
            return
        lang = await get_user_lang(str(interaction.user.id))
        is_admin = _is_admin(interaction.user, interaction.guild)
        if len(self.doc.content_markdown) > 4000:
            await interaction.response.send_message(t("doc_too_long_use_file", lang), ephemeral=True)
            return
        modal = DocEditModal(self.doc, self.guild_id, lang, is_guild_admin=is_admin)
        await interaction.response.send_modal(modal)

    @ui.button(label="📥 Export .md", style=discord.ButtonStyle.secondary, row=0)
    async def export_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not await self._verify_access(interaction, require_write=False):
            return
        md_header = f"# {self.doc.title}\n\n"
        payload = (md_header + self.doc.content_markdown).encode("utf-8")
        fname = f"{self.doc.slug or f'doc-{self.doc.doc_id}'}.md"
        await interaction.response.send_message(
            file=discord.File(io.BytesIO(payload), filename=fname),
            ephemeral=True,
        )

    @ui.button(label="🗑️ Delete", style=discord.ButtonStyle.danger, row=0)
    async def delete_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        is_admin = _is_admin(interaction.user, interaction.guild)
        try:
            await doc_service.delete_document(
                guild_id=self.guild_id,
                doc_id=self.doc.doc_id,
                actor_id=uid,
                is_guild_admin=is_admin,
            )
        except (doc_service.DocumentNotFound, doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.response.send_message(t(str(exc), lang), ephemeral=True)
            return
        for item in self.children:
            if hasattr(item, "disabled"):
                item.disabled = True
        await interaction.response.edit_message(
            content=t("doc_deleted_msg", lang, doc_id=self.doc.doc_id, title=self.doc.title),
            embed=None,
            view=self,
        )

    @ui.button(label="📜 History", style=discord.ButtonStyle.secondary, row=1)
    async def history_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not await self._verify_access(interaction, require_write=False):
            return
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        is_admin = _is_admin(interaction.user, interaction.guild)
        await interaction.response.defer(ephemeral=True)
        try:
            diff_res = await doc_service.get_doc_revision_diff(
                guild_id=self.guild_id,
                doc_ref=self.doc.doc_id,
                user_id=uid,
                is_guild_admin=is_admin,
            )
        except (doc_service.DocumentNotFound, doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.followup.send(t(str(exc), lang), ephemeral=True)
            return
        rev_view = DocRevisionDiffView(diff_res, self.guild_id, uid, lang, is_guild_admin=is_admin)
        await interaction.followup.send(embed=rev_view.make_embed(), view=rev_view, ephemeral=True)


class _DocRevisionSelect(ui.Select):
    """Select dropdown for browsing historical document revisions (Feature 50)."""

    def __init__(self, parent_view: "DocRevisionDiffView") -> None:
        sel_id = parent_view.diff.selected_revision.revision_id if parent_view.diff.selected_revision else None
        options = []
        for rev in parent_view.diff.revisions[:25]:
            ts = rev.created_at.strftime("%m-%d %H:%M") if isinstance(rev.created_at, datetime) else str(rev.created_at)[:11]
            icon = "↩️" if rev.change_source == "rollback" else "✏️"
            options.append(
                discord.SelectOption(
                    label=f"Rev #{rev.revision_id} ({ts})"[:100],
                    value=str(rev.revision_id),
                    emoji=icon,
                    description=f"{rev.previous_title[:45]} -> {rev.new_title[:45]}"[:100],
                    default=(rev.revision_id == sel_id),
                )
            )
        super().__init__(
            placeholder=t("doc_rev_select_ph", parent_view.lang)[:150],
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )
        self.parent_view = parent_view

    async def callback(self, interaction: discord.Interaction) -> None:
        if str(interaction.user.id) != self.parent_view.user_id:
            await interaction.response.send_message(t("permission_denied", self.parent_view.lang), ephemeral=True)
            return
        rev_id = int(self.values[0])
        await interaction.response.defer()
        new_diff = await doc_service.get_doc_revision_diff(
            guild_id=self.parent_view.guild_id,
            doc_ref=self.parent_view.diff.doc_id,
            user_id=self.parent_view.user_id,
            revision_id=rev_id,
            is_guild_admin=self.parent_view.is_guild_admin,
        )
        updated_view = DocRevisionDiffView(
            new_diff,
            self.parent_view.guild_id,
            self.parent_view.user_id,
            self.parent_view.lang,
            is_guild_admin=self.parent_view.is_guild_admin,
        )
        await interaction.edit_original_response(embed=updated_view.make_embed(), view=updated_view)


class DocRevisionDiffView(ui.View):
    """Interactive Unified Diff viewer & One-Click Rollback UI for Wiki Documents (Feature 50)."""

    def __init__(
        self,
        diff: DocDiffResult,
        guild_id: str,
        user_id: str,
        lang: str,
        *,
        is_guild_admin: bool = False,
    ) -> None:
        super().__init__(timeout=300)
        self.diff = diff
        self.guild_id = guild_id
        self.user_id = user_id
        self.lang = lang
        self.is_guild_admin = is_guild_admin
        if diff.revisions:
            self.add_item(_DocRevisionSelect(self))
        has_sel = diff.selected_revision is not None
        self.rollback_btn.disabled = not (has_sel and diff.can_rollback)
        self.download_diff_btn.disabled = not has_sel

    def make_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title=f"📜 {t('doc_rev_title', self.lang, doc_id=self.diff.doc_id, title=self.diff.doc_title)}"[:256],
            color=0x5865F2,
        )
        if not self.diff.selected_revision:
            embed.description = f"> {t('doc_rev_empty', self.lang)}"
            embed.set_footer(text=t("footer_text", self.lang))
            return embed

        rev = self.diff.selected_revision
        ts = rev.created_at.strftime("%Y-%m-%d %H:%M UTC") if isinstance(rev.created_at, datetime) else str(rev.created_at)[:16]
        source_badge = "↩️ Rollback" if rev.change_source == "rollback" else "✏️ Edit"
        meta = (
            f"**Rev #{rev.revision_id}** · {source_badge} · ✍️ <@{rev.edited_by or '0'}> · 🕒 `{ts}`\n"
            f"Diff stats: `+{self.diff.added_lines}` / `-{self.diff.removed_lines}` lines"
        )
        diff_body = self.diff.preview_diff or "(no textual line changes)"
        embed.description = f"{meta}\n```diff\n{diff_body[:3400]}\n```"[:4090]
        embed.set_footer(text=t("doc_rev_footer", self.lang, count=len(self.diff.revisions)))
        return embed

    @ui.button(label="↩️ Rollback", style=discord.ButtonStyle.danger, row=1)
    async def rollback_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        if not self.diff.selected_revision:
            await interaction.response.send_message(t("doc_rev_empty", self.lang), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        rev_id = self.diff.selected_revision.revision_id
        try:
            await doc_service.rollback_document(
                guild_id=self.guild_id,
                doc_id=self.diff.doc_id,
                revision_id=rev_id,
                actor_id=self.user_id,
                is_guild_admin=self.is_guild_admin,
            )
            new_diff = await doc_service.get_doc_revision_diff(
                guild_id=self.guild_id,
                doc_ref=self.diff.doc_id,
                user_id=self.user_id,
                is_guild_admin=self.is_guild_admin,
            )
        except (doc_service.DocumentNotFound, doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.followup.send(t(str(exc), self.lang), ephemeral=True)
            return
        updated_view = DocRevisionDiffView(
            new_diff, self.guild_id, self.user_id, self.lang, is_guild_admin=self.is_guild_admin
        )
        await interaction.edit_original_response(
            content=t("doc_rev_rollback_ok", self.lang, revision_id=rev_id, doc_id=self.diff.doc_id),
            embed=updated_view.make_embed(),
            view=updated_view,
        )

    @ui.button(label="📥 Download .diff", style=discord.ButtonStyle.secondary, row=1)
    async def download_diff_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        if not self.diff.selected_revision:
            return
        payload = (self.diff.full_diff or "(no changes)").encode("utf-8")
        fname = f"doc-{self.diff.doc_id}-rev-{self.diff.selected_revision.revision_id}.diff"
        await interaction.response.send_message(
            file=discord.File(io.BytesIO(payload), filename=fname),
            ephemeral=True,
        )


class _DocSelectDropdown(ui.Select):
    """Select menu to jump directly to a wiki document from /doc list results."""

    def __init__(self, docs: list[ProjectDocument], guild_id: str, lang: str) -> None:
        options = [
            discord.SelectOption(
                label=f"#{d.doc_id} {d.title}"[:100],
                value=str(d.doc_id),
                emoji=d.type_emoji,
                description=f"{d.doc_type} · {d.slug or ''}"[:100],
            )
            for d in docs[:25]
        ]
        super().__init__(
            placeholder=t("doc_select_placeholder", lang)[:150],
            min_values=1,
            max_values=1,
            options=options,
        )
        self.guild_id = guild_id
        self.lang = lang

    async def callback(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        is_admin = _is_admin(interaction.user, interaction.guild)
        try:
            doc = await doc_service.get_document(
                guild_id=self.guild_id,
                doc_ref=int(self.values[0]),
                user_id=uid,
                is_guild_admin=is_admin,
            )
        except (doc_service.DocumentNotFound, doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.response.send_message(t(str(exc), lang), ephemeral=True)
            return
        viewer = DocViewerView(doc=doc, guild_id=self.guild_id, user_id=uid, lang=lang)
        await interaction.response.send_message(embed=viewer.make_embed(), view=viewer, ephemeral=True)


class DocListView(ui.View):
    """List / search results view for guild and project Markdown Wiki Docs."""

    def __init__(
        self,
        docs: list[ProjectDocument],
        guild_id: str,
        lang: str,
        query: Optional[str] = None,
        project_id: Optional[int] = None,
    ) -> None:
        super().__init__(timeout=180)
        self.docs = docs
        self.guild_id = guild_id
        self.lang = lang
        self.query = query
        self.project_id = project_id
        if docs:
            self.add_item(_DocSelectDropdown(docs, guild_id, lang))

    def make_embed(self) -> discord.Embed:
        title = (
            t("doc_search_title", self.lang, query=self.query)
            if self.query
            else t("doc_list_title", self.lang)
        )
        embed = discord.Embed(title=f"📚 {title}"[:256], color=0x3B82F6)
        if not self.docs:
            embed.description = f"> {t('doc_list_empty', self.lang)}"
            embed.set_footer(text=t("footer_text", self.lang))
            return embed

        lines: list[str] = []
        for d in self.docs[:15]:
            scope = f"📁 {d.project_name}" if d.project_name else (f"📁 #{d.project_id}" if d.project_id else "🌐 Server")
            slug_part = f"`{d.slug}`" if d.slug else f"#{d.doc_id}"
            snip = extract_snippet(d.content_markdown, self.query or "", window=90)
            lines.append(
                f"{d.type_emoji} **#{d.doc_id} {d.title}** ({slug_part} · {scope})\n"
                f"   ╰ {snip}"
            )
        embed.description = "\n".join(lines)[:4090]
        embed.set_footer(text=t("doc_list_footer", self.lang, count=len(self.docs)))
        return embed

