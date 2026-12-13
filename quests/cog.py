"""
quests/cog.py — Discord Slash Command Cog for Server Co-op Quests and Guild Raids.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Optional
import discord
from discord import app_commands
from discord.ext import commands

from core.database import db
from core.security import rate_limit_check
from locales.i18n import t
from quests import boss_renderer, boss_service, service
from quests.views import build_quest_embed
from utils.helpers import ensure_user, get_user_lang

log = logging.getLogger(__name__)


class QuestsCog(commands.Cog, name="Quests"):
    """Cog for Server Co-op Quests and Guild Raids (Gen 5.0)."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    quest = app_commands.Group(
        name="quest",
        description="⚔️ Server Co-op Quests & Guild Raids (Gen 5.0)",
    )

    @quest.command(
        name="view",
        description="⚔️ ดูความคืบหน้าของภารกิจ Co-op ประจำเซิร์ฟเวอร์ / View current server quest",
    )
    async def quest_view(self, interaction: discord.Interaction) -> None:
        if not interaction.guild_id:
            await interaction.response.send_message(
                "❌ คำสั่งนี้ใช้งานได้เฉพาะในเซิร์ฟเวอร์เท่านั้น / Server only.",
                ephemeral=True,
            )
            return

        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        guild_id = str(interaction.guild_id)

        active = await service.get_active_quest(guild_id)
        if not active:
            msg = t("quest_no_active", lang)
            await interaction.response.send_message(msg, ephemeral=True)
            return

        participants = await service.get_quest_participants(active.quest_id, limit=10)
        embed = build_quest_embed(active, participants, lang=lang)
        await interaction.response.send_message(embed=embed)

    @quest.command(
        name="create",
        description="👑 สร้างภารกิจ Co-op Raid Quest ใหม่สำหรับกิลด์ / Create a new guild quest",
    )
    @app_commands.describe(
        title="ชื่อภารกิจ เช่น เคลียร์งานสปรินต์ร่วมกัน 150 งาน",
        target_tasks="จำนวนงานเป้าหมายทั้งหมด เช่น 150",
        days="ระยะเวลาเควส (วัน) เช่น 7",
        min_tasks="เกณฑ์ขั้นต่ำต่อคนเพื่อรับรางวัล เช่น 3",
        exp_reward="โบนัส EXP เมื่อทำสำเร็จ เช่น 500",
        badge_reward="ชื่อเหรียญตราพิเศษ เช่น Guild Raid Hero",
        description="คำอธิบายรายละเอียดภารกิจ (Optional)",
    )
    async def quest_create(
        self,
        interaction: discord.Interaction,
        title: str,
        target_tasks: int,
        days: Optional[int] = 7,
        min_tasks: Optional[int] = 3,
        exp_reward: Optional[int] = 500,
        badge_reward: Optional[str] = "Guild Raid Hero",
        description: Optional[str] = None,
    ) -> None:
        if not interaction.guild_id:
            await interaction.response.send_message(
                "❌ คำสั่งนี้ใช้งานได้เฉพาะในเซิร์ฟเวอร์เท่านั้น / Server only.",
                ephemeral=True,
            )
            return

        # Check permissions: Admin or Manage Guild
        perms = interaction.permissions if interaction.permissions else None
        is_admin = perms and (perms.administrator or perms.manage_guild)
        if not is_admin:
            await interaction.response.send_message(
                "❌ คุณต้องมีสิทธิ์ Administrator หรือ Manage Server เพื่อสร้างภารกิจ Co-op Quest",
                ephemeral=True,
            )
            return

        uid = str(interaction.user.id)
        await ensure_user(uid)
        lang = await get_user_lang(uid)
        guild_id = str(interaction.guild_id)

        try:
            new_quest = await service.create_quest(
                guild_id=guild_id,
                creator_id=uid,
                title=title,
                target_tasks=target_tasks,
                days=days or 7,
                min_tasks_per_member=min_tasks or 3,
                exp_reward=exp_reward or 500,
                badge_reward=badge_reward or "Guild Raid Hero",
                description=description,
            )
        except ValueError as val_err:
            await interaction.response.send_message(f"❌ {val_err}", ephemeral=True)
            return

        embed = build_quest_embed(new_quest, [], lang=lang)
        created_msg = t("quest_created_msg", lang, title=new_quest.title)
        await interaction.response.send_message(content=created_msg, embed=embed)

    @quest.command(
        name="list",
        description="📜 ดูประวัติภารกิจ Co-op Quest ทั้งหมดของเซิร์ฟเวอร์ / List guild quests",
    )
    async def quest_list(self, interaction: discord.Interaction) -> None:
        if not interaction.guild_id:
            await interaction.response.send_message(
                "❌ คำสั่งนี้ใช้งานได้เฉพาะในเซิร์ฟเวอร์เท่านั้น / Server only.",
                ephemeral=True,
            )
            return

        guild_id = str(interaction.guild_id)
        quests = await service.list_guild_quests(guild_id, limit=5)

        if not quests:
            await interaction.response.send_message("📭 ยังไม่มีประวัติเควสในเซิร์ฟเวอร์นี้", ephemeral=True)
            return

        embed = discord.Embed(
            title="📜 ประวัติภารกิจ Server Co-op Quests",
            color=discord.Color.purple(),
        )
        now_utc = datetime.now(timezone.utc)
        for q in quests:
            end_dt = q.end_date
            if isinstance(end_dt, str):
                try:
                    end_dt = datetime.fromisoformat(end_dt)
                except ValueError:
                    end_dt = None
            if end_dt is not None and end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=timezone.utc)
            is_expired = bool(end_dt is not None and end_dt <= now_utc)
            if q.is_completed:
                status_icon = "✅ สำเร็จแล้ว"
            elif q.status == "active" and not is_expired:
                status_icon = "⏳ กำลังดำเนินอยู่"
            else:
                status_icon = "❌ หมดเวลา"
            embed.add_field(
                name=f"#{q.quest_id} {q.title}"[:256],
                value=(
                    f"• สถานะ: **{status_icon}**\n"
                    f"• ความคืบหน้า: `{q.completed_tasks:,}/{q.target_tasks:,}` ({q.progress_pct}%)\n"
                    f"• รางวัล: `+{q.exp_reward:,} EXP` · 🏅 {q.badge_reward}"
                ),
                inline=False,
            )
        await interaction.response.send_message(embed=embed)

    # ─────────────────────────────────────────────────────────────────────────
    # Feature 36: Turn-Based Weekly Guild Boss Raids (/quest boss)
    # ─────────────────────────────────────────────────────────────────────────

    @quest.command(
        name="boss",
        description="🐉 Turn-based Weekly Guild Boss Raid with HP phases, 2x Crits & Battle Card PNG",
    )
    @app_commands.describe(
        action="View live boss battle card, spawn a new weekly boss (Admin), or strike now",
        name="Optional custom boss name (when spawning)",
        archetype="Boss archetype: dragon, golem, hydra, or leviathan",
        hp="Boss max HP (200-50000, default: 2500)",
        weakness_tags="Comma-separated weakness tags for 2x Critical hits (e.g. urgent,backend)",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="⚔️ View Boss Battle Card", value="view"),
            app_commands.Choice(name="🔥 Strike Active Boss", value="attack"),
            app_commands.Choice(name="🐉 Spawn Weekly Boss (Admin)", value="spawn"),
        ],
        archetype=[
            app_commands.Choice(name="🐉 Procrastination Dragon", value="dragon"),
            app_commands.Choice(name="🗿 Tech-Debt Golem", value="golem"),
            app_commands.Choice(name="🐍 Scope-Creep Hydra", value="hydra"),
            app_commands.Choice(name="🦑 Deadline Leviathan", value="leviathan"),
        ],
    )
    @rate_limit_check("command")
    async def quest_boss(
        self,
        interaction: discord.Interaction,
        action: str = "view",
        name: Optional[str] = None,
        archetype: str = "dragon",
        hp: int = 2500,
        weakness_tags: str = "urgent,backend,bugfix",
    ) -> None:
        if not interaction.guild_id:
            await interaction.response.send_message(
                "❌ คำสั่งนี้ใช้งานได้เฉพาะในเซิร์ฟเวอร์เท่านั้น / Server only.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        gid = str(interaction.guild_id)

        if action == "spawn":
            perms = interaction.permissions if interaction.permissions else None
            if not (perms and (perms.administrator or perms.manage_guild)):
                await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                return
            boss = await boss_service.spawn_boss(
                gid,
                uid,
                name=name,
                archetype=archetype,
                max_hp=hp,
                weakness_tags_csv=weakness_tags,
            )
            png = await asyncio.to_thread(boss_renderer.render_boss_battle_card, boss)
            embed = discord.Embed(
                title=f"🐉 {t('boss_spawned_title', lang)} — {boss.name}",
                description=(
                    f"**HP:** `{boss.current_hp:,}/{boss.max_hp:,}` · **{boss.phase_label}**\n"
                    f"**Weaknesses (2x CRIT):** `{', '.join(boss.weakness_tags) or 'P5-P7'}`\n"
                    f"**Bounty Pool (Shapley F123):** `+{boss.reward_coins:,} Coins` + `+{boss.reward_exp:,} EXP`"
                ),
                color=0xED4245,
            )
            embed.set_image(url="attachment://boss_battle.png")
            await interaction.followup.send(embed=embed, file=discord.File(png, filename="boss_battle.png"))
            return

        if action == "attack":
            active_boss = await boss_service.get_active_boss(gid)
            if not active_boss:
                await interaction.followup.send(t("boss_no_active", lang), ephemeral=True)
                return
            last_hit = await db.fetchone(
                """
                SELECT created_at
                  FROM guild_boss_damage_log
                 WHERE boss_id = $1 AND user_id = $2 AND reason LIKE 'Direct Raid Strike%'
                 ORDER BY created_at DESC
                 LIMIT 1
                """,
                (active_boss.boss_id, uid),
            )
            if last_hit and last_hit.get("created_at") is not None:
                last_dt = last_hit["created_at"]
                if isinstance(last_dt, str):
                    last_dt = datetime.fromisoformat(last_dt.replace("Z", "+00:00"))
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                elapsed = datetime.now(timezone.utc) - last_dt
                cooldown = timedelta(minutes=60)
                if elapsed < cooldown:
                    rem_mins = max(1, int((cooldown - elapsed).total_seconds() // 60) + 1)
                    await interaction.followup.send(
                        f"⏳ คุณเพิ่งโจมตีบอสโดยตรงไปเมื่อสักครู่ กรุณารออีกประมาณ **{rem_mins} นาที** "
                        f"/ Direct Raid Strike is on cooldown. Please wait about **{rem_mins} min**.",
                        ephemeral=True,
                    )
                    return

            hit = await boss_service.strike_active_boss(
                gid,
                uid,
                priority=4,
                task_tags="",
                reason=f"Direct Raid Strike by {interaction.user.display_name}",
            )
            if hit is None:
                await interaction.followup.send(t("boss_no_active", lang), ephemeral=True)
                return
            crit_s = " 💥 **CRITICAL 2x!**" if hit["is_crit"] else ""
            msg = t(
                "boss_strike_hit",
                lang,
                boss=hit["boss_name"],
                damage=hit["damage"],
                hp=hit["remaining_hp"],
                max_hp=hit["max_hp"],
            ) + crit_s
            if hit["defeated"]:
                msg += "\n🏆 " + t("boss_defeated_msg", lang, boss=hit["boss_name"], raiders=len(hit["payouts"]))
            await interaction.followup.send(msg)
            return

        # Default: view live Boss Battle Card PNG
        boss = await boss_service.get_active_boss(gid)
        if not boss:
            await interaction.followup.send(t("boss_no_active", lang), ephemeral=True)
            return
        png = await asyncio.to_thread(boss_renderer.render_boss_battle_card, boss)
        embed = discord.Embed(
            title=f"🐉 {boss.name} — {boss.phase_label}",
            description=(
                f"**HP:** `{boss.current_hp:,} / {boss.max_hp:,}` ({boss.hp_pct:.1f}%)\n"
                f"**Ends:** <t:{int(boss.ends_at.timestamp())}:R> · "
                f"**Shapley Bounty Pool:** `{boss.reward_coins:,} Coins` + `{boss.reward_exp:,} EXP`"
            ),
            color=0xED4245 if boss.phase >= 2 else 0x9B59B6,
        )
        embed.set_image(url="attachment://boss_battle.png")
        await interaction.followup.send(embed=embed, file=discord.File(png, filename="boss_battle.png"))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(QuestsCog(bot))

