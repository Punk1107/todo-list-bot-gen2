"""
study/views.py — Interactive Flashcard Creation Modal & SM-2+ Spaced Repetition Review Session UI.
"""
from __future__ import annotations

import logging
from typing import Optional

import discord
from discord import ui

from locales.i18n import t
from study import service
from study.service import StudyCard, StudyDeck

log = logging.getLogger(__name__)


class AddCardModal(ui.Modal):
    """Modal form to add a Front/Back flashcard to a study deck."""

    def __init__(self, deck: StudyDeck, user_id: str, lang: str) -> None:
        super().__init__(title=t("study_add_card_modal", lang, deck=deck.name)[:45])
        self.deck = deck
        self.user_id = user_id
        self.lang = lang

        self.front_input = ui.TextInput(
            label=t("study_front_label", lang)[:45],
            placeholder="Question, concept, or prompt...",
            style=discord.TextStyle.short,
            max_length=300,
            required=True,
        )
        self.back_input = ui.TextInput(
            label=t("study_back_label", lang)[:45],
            placeholder="Answer, explanation, or code snippet...",
            style=discord.TextStyle.paragraph,
            max_length=1500,
            required=True,
        )
        self.add_item(self.front_input)
        self.add_item(self.back_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            card = await service.add_card(
                self.deck.deck_id,
                self.user_id,
                self.front_input.value,
                self.back_input.value,
            )
        except (service.DeckNotFound, ValueError) as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.send_message(
            f"✅ {t('study_card_added', self.lang, card_id=card.card_id, deck=self.deck.name)}",
            ephemeral=True,
        )


class StudySessionView(ui.View):
    """Interactive SM-2+ review loop: Front -> Reveal Answer -> Grade (Again/Hard/Good/Easy)."""

    def __init__(
        self,
        deck: StudyDeck,
        card: StudyCard,
        user_id: str,
        lang: str,
        *,
        revealed: bool = False,
        last_feedback: Optional[str] = None,
    ) -> None:
        super().__init__(timeout=300)
        self.deck = deck
        self.card = card
        self.user_id = user_id
        self.lang = lang
        self.revealed = revealed
        self.last_feedback = last_feedback
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.reveal_btn.disabled = self.revealed
        for btn in (self.again_btn, self.hard_btn, self.good_btn, self.easy_btn):
            btn.disabled = not self.revealed

    def make_embed(self) -> discord.Embed:
        ret_pct = self.card.current_retrievability() * 100.0
        embed = discord.Embed(
            title=f"🧠 {self.deck.name} · Card #{self.card.card_id}"[:256],
            color=0x57F287 if self.revealed else 0x5865F2,
        )
        if self.last_feedback:
            embed.description = f"_{self.last_feedback}_"
        embed.add_field(
            name=f"❓ {t('study_front_label', self.lang)}",
            value=self.card.front[:1024],
            inline=False,
        )
        if self.revealed:
            embed.add_field(
                name=f"💡 {t('study_back_label', self.lang)}",
                value=self.card.back[:1024],
                inline=False,
            )
        embed.set_footer(
            text=(
                f"SM-2+ · EF {self.card.ease_factor:.2f} · "
                f"Stability {self.card.stability:.1f}d · "
                f"Est. Recall R(t)={ret_pct:.0f}% · Rep #{self.card.repetitions}"
            )
        )
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return False
        return True

    @ui.button(label="👁️ Reveal Answer", style=discord.ButtonStyle.primary, row=0)
    async def reveal_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        self.revealed = True
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    async def _grade(self, interaction: discord.Interaction, quality: int, label: str) -> None:
        await interaction.response.defer()
        try:
            _, res = await service.record_card_review(self.card.card_id, self.user_id, quality)
            next_card = await service.get_next_due_card(self.deck.deck_id, self.user_id)
        except (service.CardNotFound, service.DeckNotFound) as exc:
            await interaction.followup.send(t(str(exc), self.lang), ephemeral=True)
            return

        fb = (
            f"Graded **{label}** (q={quality}) → next review in **{res.interval_days:.1f}d** "
            f"(EF `{res.ease_factor:.2f}`, S `{res.stability:.1f}d`)"
        )
        if next_card is None:
            done_embed = discord.Embed(
                title=f"🎉 {t('study_session_done_title', self.lang, deck=self.deck.name)}"[:256],
                description=f"{fb}\n\n{t('study_no_due_cards', self.lang)}",
                color=0x57F287,
            )
            for item in self.children:
                if hasattr(item, "disabled"):
                    item.disabled = True
            await interaction.edit_original_response(embed=done_embed, view=self)
            return

        self.card = next_card
        self.revealed = False
        self.last_feedback = fb
        self._sync_buttons()
        await interaction.edit_original_response(embed=self.make_embed(), view=self)

    @ui.button(label="🔴 Again", style=discord.ButtonStyle.danger, row=1)
    async def again_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._grade(interaction, 1, "Again")

    @ui.button(label="🟠 Hard", style=discord.ButtonStyle.secondary, row=1)
    async def hard_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._grade(interaction, 3, "Hard")

    @ui.button(label="🟢 Good", style=discord.ButtonStyle.success, row=1)
    async def good_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._grade(interaction, 4, "Good")

    @ui.button(label="🔵 Easy", style=discord.ButtonStyle.primary, row=1)
    async def easy_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._grade(interaction, 5, "Easy")
