"""
standup/views.py — Discord UI Views, Modals & Embeds for Daily Standup.
"""
from __future__ import annotations

from datetime import date
import logging
from typing import List

import discord
from discord import ui

from locales.i18n import t
from standup import service
from standup.models import DailyStandupEntry
from utils.helpers import ensure_user, get_user_lang

log = logging.getLogger(__name__)


def build_standup_digest_embed(
    guild_name: str,
    standup_date: date,
    entries: List[DailyStandupEntry],
    lang: str = "th",
) -> discord.Embed:
    """Build the daily standup team digest embed."""
    embed = discord.Embed(
        title=f"📋 Daily Standup Digest: {guild_name}",
        description=f"📅 วันที่: **{standup_date.strftime('%Y-%m-%d')}** · ผู้ส่งสรุปทั้งหมด: `{len(entries)}` คน",
        color=0x5865F2,
    )

    if not entries:
        embed.description += f"\n\n*{t('standup_no_entries', lang)}*"
        return embed

    total_chars = len(embed.title or "") + len(embed.description or "")
    shown = 0
    for item in entries[:25]:
        user_mention = f"<@{item.user_id}>"
        yesterday_fmt = service.format_standup_text_with_tasks(item.yesterday_text)[:300]
        today_fmt = service.format_standup_text_with_tasks(item.today_text)[:300]
        blocker_fmt = (
            service.format_standup_text_with_tasks(item.blockers_text)[:250]
            if item.blockers_text
            else "— ไม่มี / None"
        )

        lines = [
            f"👤 {user_mention}",
            f"**✅ เมื่อวานนี้ (Yesterday):**\n> {yesterday_fmt}",
            f"**🎯 วันนี้ (Today):**\n> {today_fmt}",
            f"**⚠️ อุปสรรค/ปัญหา (Blockers):**\n> {blocker_fmt}",
        ]
        field_name = f"👤 สมาชิก: {user_mention}"[:256]
        field_val = "\n".join(lines)[:1024]
        if total_chars + len(field_name) + len(field_val) > 5800:
            break
        embed.add_field(
            name=field_name,
            value=field_val,
            inline=False,
        )
        total_chars += len(field_name) + len(field_val)
        shown += 1

    if len(entries) > shown:
        embed.set_footer(
            text=f"แสดง {shown}/{len(entries)} คน · Daily Standup · /standup submit"
        )
    else:
        embed.set_footer(text="Daily Standup · ตอบแบบฟอร์มได้ด้วยคำสั่ง /standup submit")
    return embed


class StandupSubmitModal(ui.Modal):
    """Interactive Modal with 3 standard Agile Standup questions."""

    def __init__(self, guild_id: str, lang: str = "th") -> None:
        super().__init__(title="📝 Daily Standup Check-in")
        self.guild_id = guild_id
        self.lang = lang

        self.yesterday_input = ui.TextInput(
            label="1. เมื่อวานทำอะไรสำเร็จไปบ้าง? (Yesterday)",
            style=discord.TextStyle.paragraph,
            placeholder="เช่น เคลียร์งาน #42, ออกแบบ UI, ตรวจสอบ Code Review...",
            max_length=500,
            required=True,
        )
        self.today_input = ui.TextInput(
            label="2. วันนี้วางแผนจะทำอะไรต่อไป? (Today)",
            style=discord.TextStyle.paragraph,
            placeholder="เช่น พัฒนาระบบ #45, ทดสอบ API, ประชุมทีม...",
            max_length=500,
            required=True,
        )
        self.blockers_input = ui.TextInput(
            label="3. มีอุปสรรคติดขัดตรงไหนไหม? (Blockers)",
            style=discord.TextStyle.paragraph,
            placeholder="ระบุปัญหาที่ต้องการให้เพื่อนร่วมทีมหรือ Lead ช่วยเหลือ (หรือเว้นว่างถ้าไม่มี)",
            max_length=400,
            required=False,
        )
        self.add_item(self.yesterday_input)
        self.add_item(self.today_input)
        self.add_item(self.blockers_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        y_text = self.yesterday_input.value.strip()
        t_text = self.today_input.value.strip()
        b_text = self.blockers_input.value.strip()

        if not y_text or not t_text:
            await interaction.response.send_message("❌ Yesterday and Today fields cannot be empty.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        try:
            await ensure_user(uid, self.lang)
            await service.submit_standup(
                guild_id=self.guild_id,
                user_id=uid,
                yesterday=y_text,
                today=t_text,
                blockers=b_text or None,
            )
            await interaction.followup.send(
                t("standup_submitted_success", self.lang),
                ephemeral=True,
            )
        except Exception as exc:
            log.error("StandupSubmitModal error: %s", exc, exc_info=True)
            await interaction.followup.send(t("err_db", self.lang), ephemeral=True)


class StandupButtonView(ui.View):
    """View with a single button allowing team members to launch the Standup modal."""

    def __init__(self, guild_id: str = "", lang: str = "th") -> None:
        super().__init__(timeout=None)
        self.guild_id = guild_id
        self.lang = lang

    @ui.button(
        label="📝 Submit Daily Standup",
        style=discord.ButtonStyle.primary,
        custom_id="btn_submit_standup",
    )
    async def btn_submit(self, interaction: discord.Interaction, button: ui.Button) -> None:
        user_lang = await get_user_lang(str(interaction.user.id))
        gid = str(interaction.guild_id or self.guild_id)
        modal = StandupSubmitModal(guild_id=gid, lang=user_lang)
        await interaction.response.send_modal(modal)

