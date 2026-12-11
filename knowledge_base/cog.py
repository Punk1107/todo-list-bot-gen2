"""
knowledge_base/cog.py — Slash commands /doc create, /doc view, /doc edit, /doc list, /doc delete.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.security import rate_limit_check
from knowledge_base import adr_service
from knowledge_base import service as doc_service
from knowledge_base.adr_views import ADRCreateModal, ADRDetailView, PostmortemReportView
from knowledge_base.graph_renderer import render_knowledge_graph_png
from knowledge_base.views import (
    DocCreateModal,
    DocEditModal,
    DocListView,
    DocRevisionDiffView,
    DocViewerView,
)
from locales.i18n import t
from utils.helpers import ensure_user, get_user_lang

log = logging.getLogger(__name__)

_DOC_TYPE_CHOICES = [
    app_commands.Choice(name="📄 General / ทั่วไป", value="general"),
    app_commands.Choice(name="📋 Requirements / ข้อกำหนดระบบ", value="requirement"),
    app_commands.Choice(name="🎨 Design Guidelines / แนวทางการออกแบบ", value="design"),
    app_commands.Choice(name="📘 SOP / คู่มือปฏิบัติงาน", value="sop"),
    app_commands.Choice(name="🎒 Onboarding / คู่มือต้อนรับสมาชิกใหม่", value="onboarding"),
]

_MAX_ATTACHMENT_BYTES = 256 * 1024


async def _doc_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    if not interaction.guild:
        return []
    uid = str(interaction.user.id)
    gid = str(interaction.guild.id)
    is_admin = bool(
        hasattr(interaction.user, "guild_permissions")
        and interaction.user.guild_permissions.administrator
    )
    try:
        docs = await doc_service.list_or_search_documents(
            guild_id=gid,
            user_id=uid,
            query=current.strip() or None,
            limit=25,
            is_guild_admin=is_admin,
            include_content=False,
        )
        return [
            app_commands.Choice(
                name=f"{d.type_emoji} #{d.doc_id} {d.title}"[:100],
                value=str(d.doc_id),
            )
            for d in docs
        ]
    except Exception:
        return []


class KnowledgeBaseCog(commands.Cog, name="KnowledgeBase"):
    """Task & Project Markdown Wiki Docs (/doc) with PostgreSQL Full-Text Search."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    doc = app_commands.Group(
        name="doc",
        description="📚 ระบบวิกิเอกสาร Markdown ของโปรเจกต์และเซิร์ฟเวอร์ / Markdown Wiki Docs",
        guild_only=True,
    )

    async def _read_markdown_attachment(
        self, attachment: discord.Attachment, lang: str
    ) -> tuple[bool, str]:
        if attachment.size > _MAX_ATTACHMENT_BYTES:
            return False, t("doc_attachment_too_large", lang)
        fname = (attachment.filename or "").lower()
        if not (fname.endswith(".md") or fname.endswith(".txt") or fname.endswith(".markdown")):
            return False, t("doc_attachment_invalid_ext", lang)
        raw = await attachment.read()
        try:
            return True, raw.decode("utf-8")
        except UnicodeDecodeError:
            return False, t("doc_attachment_encoding_err", lang)

    @doc.command(name="create", description="📝 สร้างหน้าวิกิ Markdown ใหม่ / Create a Markdown wiki doc")
    @app_commands.describe(
        doc_type="ประเภทเอกสาร / Document type",
        project_id="รหัสโปรเจกต์ (ไม่ระบุ = วิกิระดับเซิร์ฟเวอร์) / Project ID (optional)",
        task_id="รหัสงานที่ต้องการแนบเอกสาร / Linked Task ID (optional)",
        title="ชื่อเอกสาร (ใช้ร่วมกับไฟล์ .md) / Document title (when uploading a file)",
        file="อัปโหลดไฟล์ .md/.txt แทนการกรอกในฟอร์ม / Optional .md file upload",
    )
    @app_commands.choices(doc_type=_DOC_TYPE_CHOICES)
    @rate_limit_check("command")
    async def doc_create(
        self,
        interaction: discord.Interaction,
        doc_type: Optional[str] = "general",
        project_id: Optional[int] = None,
        task_id: Optional[int] = None,
        title: Optional[str] = None,
        file: Optional[discord.Attachment] = None,
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        is_admin = bool(
            hasattr(interaction.user, "guild_permissions")
            and interaction.user.guild_permissions.administrator
        )

        if file is None:
            modal = DocCreateModal(
                guild_id=gid,
                lang=lang,
                doc_type=doc_type or "general",
                project_id=project_id,
                task_id=task_id,
                is_guild_admin=is_admin,
            )
            await interaction.response.send_modal(modal)
            return

        is_task_linked = task_id is not None
        await interaction.response.defer(ephemeral=(is_task_linked or project_id is not None))
        ok, content_or_err = await self._read_markdown_attachment(file, lang)
        if not ok:
            await interaction.followup.send(content_or_err, ephemeral=True)
            return

        doc_title = (title or "").strip() or file.filename.rsplit(".", 1)[0]
        try:
            created = await doc_service.create_document(
                guild_id=gid,
                author_id=uid,
                title=doc_title,
                content_markdown=content_or_err,
                doc_type=doc_type or "general",
                project_id=project_id,
                task_id=task_id,
                is_guild_admin=is_admin,
            )
        except (doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.followup.send(t(str(exc), lang), ephemeral=True)
            return
        except Exception as exc:
            log.error("doc_create error: %s", exc, exc_info=True)
            await interaction.followup.send(t("err_db", lang), ephemeral=True)
            return

        viewer = DocViewerView(doc=created, guild_id=gid, user_id=uid, lang=lang)
        await interaction.followup.send(
            content=t("doc_created_msg", lang, doc_id=created.doc_id, slug=created.slug or created.doc_id),
            embed=viewer.make_embed(),
            view=viewer,
            ephemeral=(is_task_linked or project_id is not None),
        )

    @doc.command(name="view", description="📖 เปิดอ่านเอกสารวิกิ / View a Markdown wiki document")
    @app_commands.describe(document="รหัส Doc ID หรือ Slug / Document ID or slug")
    @app_commands.autocomplete(document=_doc_autocomplete)
    @rate_limit_check("command")
    async def doc_view(self, interaction: discord.Interaction, document: str) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        is_admin = bool(
            hasattr(interaction.user, "guild_permissions")
            and interaction.user.guild_permissions.administrator
        )
        try:
            doc = await doc_service.get_document(gid, document, uid, is_guild_admin=is_admin)
        except (doc_service.DocumentNotFound, doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.followup.send(t(str(exc), lang), ephemeral=True)
            return

        backlinks = await doc_service.get_doc_backlinks(
            doc.doc_id,
            gid,
            viewer_id=uid,
            is_guild_admin=is_admin,
        )
        viewer = DocViewerView(doc=doc, guild_id=gid, user_id=uid, lang=lang, backlinks=backlinks)
        await interaction.followup.send(embed=viewer.make_embed(), view=viewer, ephemeral=True)

    @doc.command(name="edit", description="✏️ แก้ไขเอกสารวิกิ / Edit an existing Markdown wiki document")
    @app_commands.describe(
        document="รหัส Doc ID หรือ Slug / Document ID or slug",
        file="อัปโหลดไฟล์ .md/.txt เพื่อแทนที่เนื้อหา / Optional .md file to replace content",
    )
    @app_commands.autocomplete(document=_doc_autocomplete)
    @rate_limit_check("command")
    async def doc_edit(
        self,
        interaction: discord.Interaction,
        document: str,
        file: Optional[discord.Attachment] = None,
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        is_admin = bool(
            hasattr(interaction.user, "guild_permissions")
            and interaction.user.guild_permissions.administrator
        )
        try:
            doc = await doc_service.get_document(gid, document, uid, is_guild_admin=is_admin)
        except (doc_service.DocumentNotFound, doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.response.send_message(t(str(exc), lang), ephemeral=True)
            return

        if file is not None:
            await interaction.response.defer(ephemeral=True)
            ok, content_or_err = await self._read_markdown_attachment(file, lang)
            if not ok:
                await interaction.followup.send(content_or_err, ephemeral=True)
                return
            try:
                updated = await doc_service.update_document(
                    guild_id=gid,
                    doc_id=doc.doc_id,
                    actor_id=uid,
                    content_markdown=content_or_err,
                    is_guild_admin=is_admin,
                )
            except (doc_service.DocumentNotFound, doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
                await interaction.followup.send(t(str(exc), lang), ephemeral=True)
                return
            viewer = DocViewerView(doc=updated, guild_id=gid, user_id=uid, lang=lang)
            await interaction.followup.send(
                content=t("doc_updated_msg", lang, doc_id=updated.doc_id),
                embed=viewer.make_embed(),
                view=viewer,
                ephemeral=True,
            )
            return

        if len(doc.content_markdown) > 4000:
            await interaction.response.send_message(t("doc_too_long_use_file", lang), ephemeral=True)
            return

        modal = DocEditModal(doc, gid, lang, is_guild_admin=is_admin)
        await interaction.response.send_modal(modal)

    @doc.command(name="list", description="🔍 ค้นหาและแสดงรายการวิกิเอกสาร (Full-Text Search) / List or search docs")
    @app_commands.describe(
        project_id="กรองตามรหัสโปรเจกต์ / Filter by Project ID",
        task_id="กรองตามรหัสงาน / Filter by Task ID",
        doc_type="กรองตามประเภทเอกสาร / Filter by doc type",
        query="คำค้นหา Full-Text Search ในหัวข้อและเนื้อหา / Search keywords",
    )
    @app_commands.choices(doc_type=_DOC_TYPE_CHOICES)
    @rate_limit_check("search")
    async def doc_list(
        self,
        interaction: discord.Interaction,
        project_id: Optional[int] = None,
        task_id: Optional[int] = None,
        doc_type: Optional[str] = None,
        query: Optional[str] = None,
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        is_admin = bool(
            hasattr(interaction.user, "guild_permissions")
            and interaction.user.guild_permissions.administrator
        )
        try:
            docs = await doc_service.list_or_search_documents(
                guild_id=gid,
                user_id=uid,
                project_id=project_id,
                task_id=task_id,
                doc_type=doc_type,
                query=query,
                is_guild_admin=is_admin,
            )
        except (doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.followup.send(t(str(exc), lang), ephemeral=True)
            return
        except Exception as exc:
            log.error("doc_create error: %s", exc, exc_info=True)
            await interaction.followup.send(t("err_db", lang), ephemeral=True)
            return

        view = DocListView(docs=docs, guild_id=gid, lang=lang, query=query, project_id=project_id)
        await interaction.followup.send(embed=view.make_embed(), view=view, ephemeral=True)

    @doc.command(name="delete", description="🗑️ ลบเอกสารวิกิ / Delete a Markdown wiki document")
    @app_commands.describe(document="รหัส Doc ID หรือ Slug / Document ID or slug")
    @app_commands.autocomplete(document=_doc_autocomplete)
    @rate_limit_check("command")
    async def doc_delete(self, interaction: discord.Interaction, document: str) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        is_admin = bool(
            hasattr(interaction.user, "guild_permissions")
            and interaction.user.guild_permissions.administrator
        )
        try:
            doc = await doc_service.get_document(gid, document, uid, is_guild_admin=is_admin)
            await doc_service.delete_document(gid, doc.doc_id, uid, is_guild_admin=is_admin)
        except (doc_service.DocumentNotFound, doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.followup.send(t(str(exc), lang), ephemeral=True)
            return

        await interaction.followup.send(
            t("doc_deleted_msg", lang, doc_id=doc.doc_id, title=doc.title),
            ephemeral=True,
        )

    @doc.command(
        name="ask",
        description="🧠 ถามคำตอบจากวิกิด้วย Local BM25+ / Ask a question across Markdown wiki docs",
    )
    @app_commands.describe(
        question="คำถามหรือหัวข้อที่ต้องการค้นหา / Question to answer from wiki passages",
        project_id="จำกัดเฉพาะโปรเจกต์ (ไม่บังคับ) / Optional project ID scope",
    )
    @rate_limit_check("search")
    async def doc_ask(
        self,
        interaction: discord.Interaction,
        question: str,
        project_id: Optional[int] = None,
    ) -> None:
        """Local BM25+ Passage Q&A across authorized project_documents (Gen 6.0 Feature 11)."""
        uid = str(interaction.user.id)
        gid = str(interaction.guild.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True, thinking=True)

        is_admin = bool(
            hasattr(interaction.user, "guild_permissions")
            and interaction.user.guild_permissions.administrator
        )
        try:
            answers = await doc_service.ask_documents(
                guild_id=gid,
                user_id=uid,
                question=question,
                project_id=project_id,
                is_guild_admin=is_admin,
                top_k=3,
            )
        except (doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.followup.send(t(str(exc), lang), ephemeral=True)
            return
        except Exception as exc:
            log.error("doc_ask error: %s", exc, exc_info=True)
            await interaction.followup.send(t("err_db", lang), ephemeral=True)
            return

        if not answers:
            await interaction.followup.send(
                t("doc_ask_no_match", lang, question=question[:80]),
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title=f"🧠 {t('doc_ask_title', lang)}",
            description=f"**Q:** `{question[:140]}`",
            color=0x5865F2,
        )
        for rank, ans in enumerate(answers, start=1):
            field_title = f"#{rank} · {ans['title'][:45]} — {ans['heading'][:40]}"
            field_val = (
                f"{ans['highlighted']}\n"
                f"╰ 🔗 Slug: `/doc view document:{ans['slug']}` · `#{ans['doc_id']}` · BM25+ `{ans['score']:.2f}`"
            )
            embed.add_field(name=field_title[:256], value=field_val[:1024], inline=False)
        embed.set_footer(text=t("nlp_local_footer", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @doc.command(
        name="graph",
        description="🕸️ วาดกราฟเชื่อมโยงวิกิ [[slug]] (PageRank + Louvain PNG) / Wiki Knowledge Graph",
    )
    @app_commands.describe(
        project_id="จำกัดเฉพาะโปรเจกต์ (ไม่บังคับ) / Optional Project ID scope",
    )
    @rate_limit_check("command")
    async def doc_graph(
        self,
        interaction: discord.Interaction,
        project_id: Optional[int] = None,
    ) -> None:
        """Feature 49: Wiki [[slug]] Backlinks Knowledge Graph PNG (PageRank + Louvain)."""
        uid = str(interaction.user.id)
        gid = str(interaction.guild.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True, thinking=True)
        is_admin = bool(
            hasattr(interaction.user, "guild_permissions")
            and interaction.user.guild_permissions.administrator
        )
        try:
            graph = await doc_service.build_knowledge_graph_data(
                guild_id=gid,
                user_id=uid,
                project_id=project_id,
                is_guild_admin=is_admin,
            )
        except (doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.followup.send(t(str(exc), lang), ephemeral=True)
            return

        scope_name = f"Project #{project_id}" if project_id else (interaction.guild.name if interaction.guild else "Guild Wiki")
        png_buf = await asyncio.to_thread(
            render_knowledge_graph_png,
            scope_name,
            graph["nodes"],
            graph["edges"],
            graph["pagerank"],
            graph["communities"],
            modularity=graph["modularity"],
        )
        embed = discord.Embed(
            title=f"🕸️ {t('doc_graph_title', lang)} — {scope_name}"[:256],
            description=t(
                "doc_graph_summary",
                lang,
                nodes=len(graph["nodes"]),
                edges=len(graph["edges"]),
                clusters=len(set(graph["communities"].values())) if graph["communities"] else 0,
                modularity=f"{graph['modularity']:.2f}",
            ),
            color=0x5865F2,
        )
        if graph["keystone_docs"]:
            ks_lines = [
                f"**{idx}.** `{kd['slug']}` — {kd['title'][:40]} · PR `{kd['pagerank'] * 100:.1f}%` (Cluster #{kd['cluster'] + 1})"
                for idx, kd in enumerate(graph["keystone_docs"], start=1)
            ]
            embed.add_field(
                name=f"⭐ {t('doc_graph_keystones', lang)}",
                value="\n".join(ks_lines)[:1024],
                inline=False,
            )
        embed.set_image(url="attachment://wiki_knowledge_graph.png")
        await interaction.followup.send(
            embed=embed,
            file=discord.File(png_buf, filename="wiki_knowledge_graph.png"),
            ephemeral=True,
        )

    @doc.command(
        name="history",
        description="📜 ดูประวัติการแก้ไขเอกสาร Diff และกด Rollback / Doc revision history & rollback",
    )
    @app_commands.describe(
        document="รหัส Doc ID หรือ Slug / Document ID or slug",
        revision_id="รหัส Revision ที่ต้องการดู Diff (ไม่บังคับ) / Optional Revision ID",
    )
    @app_commands.autocomplete(document=_doc_autocomplete)
    @rate_limit_check("command")
    async def doc_history(
        self,
        interaction: discord.Interaction,
        document: str,
        revision_id: Optional[int] = None,
    ) -> None:
        """Feature 50: Document Revision History, Unified Diff & One-Click Rollback."""
        uid = str(interaction.user.id)
        gid = str(interaction.guild.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        is_admin = bool(
            hasattr(interaction.user, "guild_permissions")
            and interaction.user.guild_permissions.administrator
        )
        try:
            diff_res = await doc_service.get_doc_revision_diff(
                guild_id=gid,
                doc_ref=document,
                user_id=uid,
                revision_id=revision_id,
                is_guild_admin=is_admin,
            )
        except (doc_service.DocumentNotFound, doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.followup.send(t(str(exc), lang), ephemeral=True)
            return

        rev_view = DocRevisionDiffView(diff_res, gid, uid, lang, is_guild_admin=is_admin)
        await interaction.followup.send(embed=rev_view.make_embed(), view=rev_view, ephemeral=True)

    # ── Gen 6.0 Feature 52: /decision (ADRs & Incident Postmortems) ───────────

    decision = app_commands.Group(
        name="decision",
        description="🏛️ บันทึกการตัดสินใจสถาปัตยกรรม (ADR) และสรุป Postmortem / ADRs & Postmortems",
        guild_only=True,
    )

    @decision.command(
        name="create",
        description="📝 สร้าง Architecture Decision Record (ADR) ใหม่ / Create a new ADR",
    )
    @app_commands.describe(
        project_id="รหัสโปรเจกต์ที่เกี่ยวข้อง (ไม่บังคับ) / Optional Project ID",
    )
    @rate_limit_check("command")
    async def decision_create(
        self,
        interaction: discord.Interaction,
        project_id: Optional[int] = None,
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        is_admin = bool(
            hasattr(interaction.user, "guild_permissions")
            and interaction.user.guild_permissions.administrator
        )
        modal = ADRCreateModal(gid, lang, project_id=project_id, is_guild_admin=is_admin)
        await interaction.response.send_modal(modal)

    @decision.command(
        name="view",
        description="📖 เปิดอ่านบันทึก ADR ตามหมายเลข (เช่น ADR-001 หรือ 1) / View an ADR",
    )
    @app_commands.describe(adr="หมายเลข ADR เช่น 1 หรือ ADR-001 / ADR number or code")
    @rate_limit_check("command")
    async def decision_view(self, interaction: discord.Interaction, adr: str) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        is_admin = bool(
            hasattr(interaction.user, "guild_permissions")
            and interaction.user.guild_permissions.administrator
        )
        try:
            rec = await adr_service.get_adr(gid, adr, uid, is_guild_admin=is_admin)
        except (adr_service.ADRNotFound, adr_service.ADRAccessDenied) as exc:
            await interaction.followup.send(t(str(exc), lang), ephemeral=True)
            return
        view = ADRDetailView(rec, gid, uid, lang, is_guild_admin=is_admin)
        await interaction.followup.send(embed=view.make_embed(), view=view, ephemeral=True)

    @decision.command(
        name="list",
        description="📋 แสดงรายการ Architecture Decision Records (ADR) ทั้งหมด / List ADRs",
    )
    @app_commands.describe(
        project_id="กรองตามรหัสโปรเจกต์ / Filter by Project ID",
        status="กรองตามสถานะ ADR / Filter by status",
    )
    @app_commands.choices(
        status=[
            app_commands.Choice(name="🟡 Proposed", value="Proposed"),
            app_commands.Choice(name="🟢 Accepted", value="Accepted"),
            app_commands.Choice(name="🔴 Rejected", value="Rejected"),
            app_commands.Choice(name="⚪ Deprecated", value="Deprecated"),
            app_commands.Choice(name="🔄 Superseded", value="Superseded"),
        ]
    )
    @rate_limit_check("command")
    async def decision_list(
        self,
        interaction: discord.Interaction,
        project_id: Optional[int] = None,
        status: Optional[str] = None,
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        is_admin = bool(
            hasattr(interaction.user, "guild_permissions")
            and interaction.user.guild_permissions.administrator
        )
        try:
            items = await adr_service.list_adrs(
                gid, uid, project_id=project_id, status=status, is_guild_admin=is_admin
            )
        except (adr_service.ADRAccessDenied, adr_service.ADRValidationError) as exc:
            await interaction.followup.send(t(str(exc), lang), ephemeral=True)
            return

        embed = discord.Embed(title=f"🏛️ {t('adr_list_title', lang)}", color=0x5865F2)
        if not items:
            embed.description = f"> {t('adr_list_empty', lang)}"
        else:
            lines = [
                f"{a.status_emoji} **{a.code}** — {a.title[:55]} (`{a.status}`)"
                + (f" · 📁 #{a.project_id}" if a.project_id else "")
                for a in items[:20]
            ]
            embed.description = "\n".join(lines)[:4090]
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @decision.command(
        name="status",
        description="🔄 เปลี่ยนสถานะ ADR (Accepted / Rejected / Superseded) / Update ADR status",
    )
    @app_commands.describe(
        adr="หมายเลข ADR เช่น 1 หรือ ADR-001 / ADR number or code",
        status="สถานะใหม่ / New ADR status",
        superseded_by="หมายเลข ADR ใหม่ที่มาแทน (เมื่อเลือก Superseded) / Superseding ADR number",
    )
    @app_commands.choices(
        status=[
            app_commands.Choice(name="🟡 Proposed", value="Proposed"),
            app_commands.Choice(name="🟢 Accepted", value="Accepted"),
            app_commands.Choice(name="🔴 Rejected", value="Rejected"),
            app_commands.Choice(name="⚪ Deprecated", value="Deprecated"),
            app_commands.Choice(name="🔄 Superseded", value="Superseded"),
        ]
    )
    @rate_limit_check("command")
    async def decision_status(
        self,
        interaction: discord.Interaction,
        adr: str,
        status: str,
        superseded_by: Optional[str] = None,
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        is_admin = bool(
            hasattr(interaction.user, "guild_permissions")
            and interaction.user.guild_permissions.administrator
        )
        try:
            updated = await adr_service.update_adr_status(
                gid,
                adr,
                status,
                uid,
                superseded_by_ref=superseded_by,
                is_guild_admin=is_admin,
            )
        except (adr_service.ADRNotFound, adr_service.ADRAccessDenied, adr_service.ADRValidationError) as exc:
            await interaction.followup.send(t(str(exc), lang), ephemeral=True)
            return
        view = ADRDetailView(updated, gid, uid, lang, is_guild_admin=is_admin)
        await interaction.followup.send(
            content=t("adr_status_updated", lang, code=updated.code, status=updated.status),
            embed=view.make_embed(),
            view=view,
            ephemeral=True,
        )

    @decision.command(
        name="postmortem",
        description="🚨 สร้างรายงาน Incident Postmortem อัตโนมัติจาก Audit Log + Comments / Auto Postmortem",
    )
    @app_commands.describe(task_id="รหัสงานวิกฤตที่ต้องการสรุป Postmortem / Critical incident Task ID")
    @rate_limit_check("command")
    async def decision_postmortem(self, interaction: discord.Interaction, task_id: int) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True, thinking=True)
        is_admin = bool(
            hasattr(interaction.user, "guild_permissions")
            and interaction.user.guild_permissions.administrator
        )
        try:
            report = await adr_service.generate_incident_postmortem(
                task_id=task_id,
                guild_id=gid,
                actor_id=uid,
                is_guild_admin=is_admin,
            )
        except doc_service.DocumentNotFound:
            await interaction.followup.send(t("task_not_found", lang), ephemeral=True)
            return

        embed = discord.Embed(
            title=f"🚨 {t('adr_postmortem_title', lang, task_id=task_id)}"[:256],
            description=report["markdown"][:4000],
            color=0xED4245,
        )
        embed.set_footer(
            text=f"TTR: {report['ttr']} · {report['event_count']} events · {len(report['participants'])} participants"
        )
        view = PostmortemReportView(report, gid, uid, lang, is_guild_admin=is_admin)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(KnowledgeBaseCog(bot))

