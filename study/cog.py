"""
study/cog.py — Slash commands /study (Spaced Repetition Flashcards — SM-2+ & Ebbinghaus).
Gen 6.0 Feature 53.
"""
from __future__ import annotations

import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.security import rate_limit_check
from knowledge_base import service as doc_service
from locales.i18n import t
from study import service
from study.views import AddCardModal, StudySessionView
from utils.helpers import ensure_user, get_user_lang

log = logging.getLogger(__name__)


async def _deck_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[int]]:
    try:
        decks = await service.list_decks(str(interaction.user.id), limit=25)
        q = (current or "").strip().lower()
        out = []
        for d in decks:
            if q and q not in d.name.lower() and q != str(d.deck_id):
                continue
            out.append(
                app_commands.Choice(
                    name=f"#{d.deck_id} {d.name} ({d.due_cards} due)"[:100],
                    value=d.deck_id,
                )
            )
        return out[:25]
    except Exception:
        return []


class StudyCog(commands.Cog, name="StudyFlashcards"):
    """Spaced Repetition Study Flashcards powered by SuperMemo-2+ & Ebbinghaus Forgetting Curve."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    study = app_commands.Group(
        name="study",
        description="🧠 บัตรคำช่วยจำ Spaced Repetition (SM-2+ & Ebbinghaus) / Study Flashcards",
    )

    @study.command(
        name="deck-create",
        description="🗂️ สร้างสำรับบัตรคำทบทวนใหม่ / Create a new flashcard deck",
    )
    @app_commands.describe(
        name="ชื่อสำรับบัตรคำ / Deck name",
        description="คำอธิบายสั้นๆ (ไม่บังคับ) / Optional deck description",
        project_id="เชื่อมกับรหัสโปรเจกต์ (ไม่บังคับ) / Optional Project ID",
    )
    @rate_limit_check("command")
    async def study_deck_create(
        self,
        interaction: discord.Interaction,
        name: str,
        description: Optional[str] = None,
        project_id: Optional[int] = None,
    ) -> None:
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id) if interaction.guild_id else None
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        if project_id is not None:
            if not gid:
                await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
                return
            from portal import service as portal_service

            is_admin = bool(
                isinstance(interaction.user, discord.Member)
                and interaction.user.guild_permissions.administrator
            )
            try:
                await portal_service.verify_project_access(
                    int(project_id),
                    uid,
                    guild_id=gid,
                    is_guild_admin=is_admin,
                )
            except (ValueError, PermissionError):
                await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
                return
        try:
            deck = await service.create_deck(
                owner_id=uid,
                name=name,
                description=description or "",
                guild_id=gid,
                project_id=project_id,
            )
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        await interaction.followup.send(
            f"✅ {t('study_deck_created', lang, deck_id=deck.deck_id, name=deck.name)}",
            ephemeral=True,
        )

    @study.command(
        name="deck-list",
        description="📚 ดูรายการสำรับบัตรคำและจำนวนใบที่ถึงเวลาทบทวน / List your flashcard decks",
    )
    @rate_limit_check("command")
    async def study_deck_list(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        decks = await service.list_decks(uid)
        embed = discord.Embed(title=f"🧠 {t('study_deck_list_title', lang)}", color=0x5865F2)
        if not decks:
            embed.description = f"> {t('study_deck_list_empty', lang)}"
        else:
            lines = [
                f"**#{d.deck_id} {d.name}** — `{d.due_cards}` due / `{d.total_cards}` cards"
                + (f"\n╰ _{d.description[:80]}_" if d.description else "")
                for d in decks[:20]
            ]
            embed.description = "\n".join(lines)[:4090]
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @study.command(
        name="add-card",
        description="➕ เพิ่มบัตรคำ (Front / Back) ลงในสำรับ / Add a flashcard to a deck",
    )
    @app_commands.describe(deck_id="รหัสสำรับบัตรคำ / Target Deck ID")
    @app_commands.autocomplete(deck_id=_deck_autocomplete)
    @rate_limit_check("command")
    async def study_add_card(self, interaction: discord.Interaction, deck_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        try:
            deck = await service.get_owned_deck(deck_id, uid)
        except service.DeckNotFound:
            await interaction.response.send_message(t("study_deck_not_found", lang), ephemeral=True)
            return
        await interaction.response.send_modal(AddCardModal(deck, uid, lang))

    @study.command(
        name="import-doc",
        description="📥 สกัดบัตรคำอัตโนมัติจากหัวข้อ # / ## ของหน้า /doc / Import flashcards from Wiki",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        document="รหัส Doc ID หรือ Slug ของวิกิ / Wiki Doc ID or slug",
        deck_name="ตั้งชื่อสำรับเอง (ไม่บังคับ) / Optional custom deck name",
    )
    @rate_limit_check("command")
    async def study_import_doc(
        self,
        interaction: discord.Interaction,
        document: str,
        deck_name: Optional[str] = None,
    ) -> None:
        if not interaction.guild_id:
            return
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        is_admin = bool(
            hasattr(interaction.user, "guild_permissions")
            and interaction.user.guild_permissions.administrator
        )
        try:
            deck, count = await service.import_deck_from_doc(
                guild_id=gid,
                owner_id=uid,
                doc_ref=document,
                deck_name=deck_name,
                is_guild_admin=is_admin,
            )
        except (doc_service.DocumentNotFound, doc_service.DocumentAccessDenied, doc_service.DocumentValidationError) as exc:
            await interaction.followup.send(t(str(exc), lang), ephemeral=True)
            return
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        await interaction.followup.send(
            f"📥 {t('study_import_ok', lang, count=count, deck_id=deck.deck_id, name=deck.name)}",
            ephemeral=True,
        )

    @study.command(
        name="review",
        description="🎯 เริ่มทบทวนบัตรคำที่ครบกำหนดด้วยอัลกอริทึม SM-2+ / Start SM-2+ review session",
    )
    @app_commands.describe(deck_id="รหัสสำรับที่ต้องการทบทวน / Deck ID to review")
    @app_commands.autocomplete(deck_id=_deck_autocomplete)
    @rate_limit_check("command")
    async def study_review(self, interaction: discord.Interaction, deck_id: int) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        try:
            deck = await service.get_owned_deck(deck_id, uid)
            card = await service.get_next_due_card(deck_id, uid)
        except service.DeckNotFound:
            await interaction.followup.send(t("study_deck_not_found", lang), ephemeral=True)
            return

        if card is None:
            await interaction.followup.send(
                f"🎉 {t('study_no_due_cards', lang)}",
                ephemeral=True,
            )
            return
        view = StudySessionView(deck, card, uid, lang)
        await interaction.followup.send(embed=view.make_embed(), view=view, ephemeral=True)

    @study.command(
        name="stats",
        description="📊 ดูสถิติความจำ Ebbinghaus Retrievability & SM-2+ Stability / Study memory stats",
    )
    @app_commands.describe(deck_id="กรองเฉพาะสำรับ (ไม่บังคับ) / Optional Deck ID")
    @app_commands.autocomplete(deck_id=_deck_autocomplete)
    @rate_limit_check("command")
    async def study_stats(
        self,
        interaction: discord.Interaction,
        deck_id: Optional[int] = None,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        try:
            st = await service.get_study_stats(uid, deck_id=deck_id)
        except service.DeckNotFound:
            await interaction.followup.send(t("study_deck_not_found", lang), ephemeral=True)
            return

        embed = discord.Embed(title=f"📊 {t('study_stats_title', lang)}", color=0x5865F2)
        embed.add_field(name="🃏 Cards", value=f"`{st['total_cards']}` total · `{st['due_cards']}` due · `{st['mastered_cards']}` mastered (≥21d)", inline=False)
        embed.add_field(name="📈 Avg Retrievability R(t)", value=f"**{st['avg_retrievability_pct']:.1f}%**", inline=True)
        embed.add_field(name="⏱️ Avg Stability (S)", value=f"**{st['avg_stability_days']:.1f} days**", inline=True)
        embed.add_field(name="⚡ Avg Ease Factor", value=f"**{st['avg_ease_factor']:.2f}**", inline=True)
        embed.add_field(name="🎯 Historical Retention", value=f"**{st['retention_rate_pct']:.1f}%** (`{st['total_reviews']}` reviews)", inline=False)
        embed.set_footer(text="SuperMemo-2+ & Ebbinghaus Forgetting Curve (Feature 115)")
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(StudyCog(bot))
