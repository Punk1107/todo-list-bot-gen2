"""Slash commands and local-time streak reminders."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.database import db
from gamification import card_renderer, economy, rpg, service, vacation, views as gamify_views
from locales.i18n import t
from utils.helpers import get_user_lang, ensure_user
from visualization import render_block_sparkline, render_braille_wave, render_streak_heatmap
from visualization import service as viz_service

log = logging.getLogger(__name__)


class GamificationCog(commands.Cog, name="Gamification"):
    """Expose streaks, habit summaries, achievements, and guild leaderboards."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.streak_reminder_loop.start()
        self.duel_settlement_loop.start()

    def cog_unload(self) -> None:
        self.streak_reminder_loop.cancel()
        self.duel_settlement_loop.cancel()

    @app_commands.command(
        name="streak",
        description="🔥 View your task-completion streak and 365-day contribution heatmap",
    )
    @app_commands.describe(heatmap="สร้างและส่งภาพกราฟิก 365-Day Contribution Heatmap / Generate 365-day heatmap image")
    async def streak(self, interaction: discord.Interaction, heatmap: bool = False) -> None:
        await interaction.response.defer(ephemeral=True)
        user_id = str(interaction.user.id)
        lang = await get_user_lang(user_id)
        wave = render_braille_wave(count=6)

        if not heatmap:
            summary, activity_7d = await asyncio.gather(
                service.get_habit_summary(user_id),
                viz_service.get_user_7day_activity(user_id),
            )
            streak_days = summary.get("streak_days", 0)
            sparkline = render_block_sparkline(activity_7d) or "       "
            embed = discord.Embed(
                title=f"🔥 Task Completion Streak: {streak_days} Days",
                description=(
                    f"**Current Streak:** {streak_days} days {wave}\n"
                    f"**7-Day Trend:** `{sparkline}`\n\n"
                    f"💡 *ใช้ `/streak heatmap:True` เพื่อดูภาพตาราง 365-Day Heatmap ฉบับเต็ม!*"
                ),
                color=0xF1C40F,
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        summary, counts = await asyncio.gather(
            service.get_habit_summary(user_id),
            viz_service.get_user_365_day_completions(user_id),
        )
        streak_days = summary.get("streak_days", 0)
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        today_utc = _dt.now(_tz.utc).date()
        activity_7d = [int(counts.get((today_utc - _td(days=d)).isoformat(), 0)) for d in range(6, -1, -1)]
        sparkline = render_block_sparkline(activity_7d) or "       "
        buf = await asyncio.to_thread(
            render_streak_heatmap,
            completion_counts=counts,
            title="365-Day Contribution Heatmap",
            username=interaction.user.display_name,
            streak_days=streak_days,
            longest_streak=max(streak_days, summary.get("longest_streak", streak_days)),
        )
        file = discord.File(fp=buf, filename="streak_heatmap.png")
        embed = discord.Embed(
            title=f"🔥 365-Day Contribution Heatmap — {interaction.user.display_name}",
            description=f"**Current Streak:** {streak_days} days · **7-Day Trend:** `{sparkline}`",
            color=0x2ECC71,
        )
        embed.set_image(url="attachment://streak_heatmap.png")
        await interaction.followup.send(embed=embed, file=file, ephemeral=True)

    @app_commands.command(name="habits", description="📊 View your task habits and achievements")
    async def habits(self, interaction: discord.Interaction) -> None:
        user_id = str(interaction.user.id)
        lang = await get_user_lang(user_id)
        summary = await service.get_habit_summary(user_id)
        embed = discord.Embed(
            title=t("habit_summary_title", lang),
            color=0xF1C40F,
        )
        embed.add_field(
            name=t("habit_streak_heading", lang),
            value=t("habit_streak_value", lang, streak_days=summary["streak_days"]),
            inline=True,
        )
        embed.add_field(
            name=t("habit_today_heading", lang),
            value=t("habit_today_value", lang, count=summary["today_completions"]),
            inline=True,
        )
        badges = summary["badges"]
        badge_text = "\n".join(
            f"• {t(service.BADGE_KEYS.get(badge['type'], badge['type']), lang)}"
            for badge in badges
        ) or t("habit_no_badges", lang)
        embed.add_field(name=t("habit_badges_heading", lang), value=badge_text[:1024], inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="leaderboard", description="🏆 View this server's shared-task leaderboard")
    @app_commands.guild_only()
    @app_commands.choices(period=[
        app_commands.Choice(name="Week (last 7 days)", value="week"),
        app_commands.Choice(name="Month (last 30 days)", value="month"),
    ])
    async def leaderboard(
        self, interaction: discord.Interaction, period: app_commands.Choice[str]
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                t("permission_denied", await get_user_lang(interaction.user.id)),
                ephemeral=True,
            )
            return
        lang = await get_user_lang(interaction.user.id)
        rows = await service.get_guild_leaderboard(str(interaction.guild.id), period.value)
        title_key = "leaderboard_week_title" if period.value == "week" else "leaderboard_month_title"
        embed = discord.Embed(title=t(title_key, lang), color=0xF1C40F)
        if rows:
            lines = [
                t(
                    "leaderboard_entry",
                    lang,
                    rank=index,
                    user=f"<@{row['user_id']}>",
                    completed=row["completed"],
                    score=row["score"],
                )
                for index, row in enumerate(rows[:10], start=1)
            ]
            embed.description = "\n".join(lines)
            embed.set_footer(text=t("leaderboard_score_note", lang))
        else:
            embed.description = t("leaderboard_empty", lang)
        await interaction.response.send_message(embed=embed)

    # ─────────────────────────────────────────────────────────────────────────
    # Feature 30: Productivity RPG & Leveling Progression (/level & /rpg)
    # ─────────────────────────────────────────────────────────────────────────

    @app_commands.command(
        name="level",
        description="⚔️ ดูเลเวลและฉายา Productivity RPG / View your Productivity RPG Level & Title",
    )
    @app_commands.describe(member="สมาชิกที่ต้องการดูสถิติ (Target member, default: you)")
    async def level(
        self,
        interaction: discord.Interaction,
        member: Optional[discord.Member] = None,
    ) -> None:
        await interaction.response.defer()
        target = member or interaction.user
        uid = str(target.id)
        caller_uid = str(interaction.user.id)
        if uid == caller_uid and not getattr(target, "bot", False):
            await ensure_user(uid)
        lang = await get_user_lang(caller_uid)

        profile = await rpg.get_user_rpg_profile(uid)
        embed = self._build_rpg_embed(profile, target.display_name, lang)
        await interaction.followup.send(embed=embed)

    rpg_group = app_commands.Group(
        name="rpg",
        description="⚔️ Productivity RPG Leveling & Leaderboard (Gen 5.0)",
    )

    @rpg_group.command(
        name="status",
        description="📊 ดูสถานะเลเวล ฉายา และแต้ม EXP / View RPG status, level, and EXP",
    )
    @app_commands.describe(member="สมาชิกที่ต้องการดูสถิติ (Target member, default: you)")
    async def rpg_status(
        self,
        interaction: discord.Interaction,
        member: Optional[discord.Member] = None,
    ) -> None:
        await self.level.callback(self, interaction, member)

    @rpg_group.command(
        name="leaderboard",
        description="🏆 อันดับเลเวลและ EXP สูงสุดในเซิร์ฟเวอร์ / Server RPG Level & EXP Leaderboard",
    )
    @app_commands.guild_only()
    async def rpg_leaderboard(self, interaction: discord.Interaction) -> None:
        lang = await get_user_lang(str(interaction.user.id))
        if not interaction.guild_id:
            await interaction.response.send_message(t("proj_guild_only", lang), ephemeral=True)
            return
        guild_id = str(interaction.guild_id)

        leaders = await rpg.get_rpg_leaderboard(guild_id, limit=10)
        title = t("rpg_leaderboard_title", lang)
        embed = discord.Embed(title=title, color=discord.Color.gold())

        if leaders:
            lines = []
            for rank, u in enumerate(leaders, start=1):
                medal = "🥇" if rank == 1 else "🥈" if rank == 2 else "🥉" if rank == 3 else f"`#{rank}`"
                lines.append(
                    f"{medal} <@{u['user_id']}> — **Lv.{u['level']}** {u['title']}\n"
                    f"   └ `{u['total_exp']:,} EXP` · 🔥 Streak: {u['streak_days']}d"
                )
            embed.description = "\n".join(lines)
        else:
            embed.description = t("leaderboard_empty", lang)

        await interaction.response.send_message(embed=embed)

    # ── Feature 38: /rpg talents ──────────────────────────────────────────────

    @rpg_group.command(
        name="talents",
        description="🌟 View & allocate RPG Talent Points across 4 specialization skill branches",
    )
    async def rpg_talents(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        tal = await economy.get_user_talents(uid)
        view = gamify_views.TalentTreeView(uid, tal)
        await interaction.followup.send(embed=gamify_views.build_talent_embed(tal), view=view, ephemeral=True)

    # ── Feature 42: /rpg card (Pillow 6-Axis Character Card PNG) ──────────────

    @rpg_group.command(
        name="card",
        description="🃏 Render your shareable Pillow RPG Character & 6-Axis Radar Stats Card PNG",
    )
    @app_commands.describe(member="Optional server member whose RPG card to display")
    async def rpg_card(
        self,
        interaction: discord.Interaction,
        member: Optional[discord.Member] = None,
    ) -> None:
        await interaction.response.defer(thinking=True)
        target = member or interaction.user
        uid = str(target.id)
        caller = str(interaction.user.id)
        if uid == caller and not getattr(target, "bot", False):
            await ensure_user(uid)

        profile = await rpg.get_user_rpg_profile(uid)
        tal = await economy.get_user_talents(uid)
        coins = await economy.get_user_coin_balance(uid)
        duel_r = await economy.get_duel_rating(uid)

        u_extra = await db.fetchone(
            "SELECT custom_rpg_title FROM users WHERE user_id = $1",
            (uid,),
        )
        display_title = (
            str(u_extra["custom_rpg_title"])
            if (u_extra and u_extra.get("custom_rpg_title"))
            else str(profile.get("title") or "Task Initiate")
        )
        f_row = await db.fetchone(
            "SELECT COALESCE(total_focus_seconds, 0) AS secs FROM user_focus_milestones WHERE user_id = $1",
            (uid,),
        )
        k_row = await db.fetchone(
            "SELECT COUNT(*) AS cnt FROM peer_kudos WHERE from_user_id = $1 OR to_user_id = $1",
            (uid,),
        )
        b_row = await db.fetchone(
            "SELECT COALESCE(SUM(damage), 0) AS dmg FROM guild_boss_damage_log WHERE user_id = $1",
            (uid,),
        )

        tot_comp = int(profile.get("total_completed") or 0)
        high_comp = int(profile.get("p7_count") or 0) + int(profile.get("p5_p6_count") or 0)
        focus_hrs = float((f_row or {}).get("secs") or 0) / 3600.0
        kudos_cnt = int((k_row or {}).get("cnt") or 0)
        boss_dmg = int((b_row or {}).get("dmg") or 0)

        stats_6axis = {
            "Speed": min(100.0, 20.0 + tot_comp * 1.5),
            "Focus": min(100.0, 18.0 + focus_hrs * 4.0),
            "Consistency": min(100.0, 18.0 + int(profile.get("streak_days") or 0) * 4.5),
            "Teamwork": min(100.0, 18.0 + kudos_cnt * 6.0),
            "Quality": min(100.0, 25.0 + high_comp * 3.5),
            "Boss": min(100.0, 15.0 + boss_dmg / 40.0),
        }
        badge_names = [str(b.get("type") if isinstance(b, dict) else b) for b in (profile.get("badges") or [])]

        png_buf = await asyncio.to_thread(
            card_renderer.render_rpg_character_card,
            username=target.display_name,
            title=display_title,
            level=int(profile["level"]),
            total_exp=int(profile["total_exp"]),
            current_level_exp=int(profile["current_level_exp"]),
            next_level_exp=int(profile["next_level_exp"]),
            progress_pct=float(profile["progress_pct"]),
            focus_coins=coins,
            streak_days=int(profile["streak_days"]),
            duel_rating=duel_r.rating,
            stats_6axis=stats_6axis,
            talents={
                "sprinter": tal.sprinter,
                "deep_monk": tal.deep_monk,
                "guild_paladin": tal.guild_paladin,
                "knowledge_sage": tal.knowledge_sage,
            },
            badges=badge_names,
        )
        embed = discord.Embed(
            title=f"🃏 {target.display_name} — Lv.{profile['level']} {display_title}",
            description=f"🪙 `{coins:,} Focus Coins` · 🔥 `{profile['streak_days']}d Streak` · ⚔️ `{duel_r.rating:.0f} Duel Elo`",
            color=0x5865F2,
        )
        embed.set_image(url="attachment://rpg_card.png")
        await interaction.followup.send(embed=embed, file=discord.File(png_buf, filename="rpg_card.png"))

    # ── Feature 41: /rpg trophy-role (Guild Trophy Role Auto-Sync) ────────────

    @rpg_group.command(
        name="trophy-role",
        description="🎖️ Map RPG Levels or Achievement Badges to auto-synced Discord Roles (Admin)",
    )
    @app_commands.describe(
        action="Set mapping, list mappings, remove mapping, or sync your roles now",
        trigger_type="Unlock condition type: rpg_level or achievement_badge",
        trigger_value="Required level number (e.g. 10) or badge name (e.g. 100h)",
        role="Discord role to grant automatically",
        mapping_id="Mapping ID to remove (when action is remove)",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="➕ Set Trophy Role Mapping (Admin)", value="set"),
            app_commands.Choice(name="📋 List Server Trophy Roles", value="list"),
            app_commands.Choice(name="🗑️ Remove Mapping (Admin)", value="remove"),
            app_commands.Choice(name="🔄 Sync My Trophy Roles Now", value="sync"),
        ],
        trigger_type=[
            app_commands.Choice(name="RPG Level Threshold", value="rpg_level"),
            app_commands.Choice(name="Achievement / Focus Badge", value="achievement_badge"),
        ],
    )
    @app_commands.guild_only()
    async def rpg_trophy_role(
        self,
        interaction: discord.Interaction,
        action: str = "list",
        trigger_type: Optional[str] = None,
        trigger_value: Optional[str] = None,
        role: Optional[discord.Role] = None,
        mapping_id: Optional[int] = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.followup.send(t("proj_guild_only", lang), ephemeral=True)
            return

        gid = str(interaction.guild.id)
        if action == "sync":
            granted = await economy.sync_member_trophy_roles(interaction.guild, interaction.user)
            if granted:
                await interaction.followup.send(
                    t("trophy_roles_synced", lang, roles=", ".join(granted)),
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(t("trophy_roles_none_new", lang), ephemeral=True)
            return

        if action == "list":
            rows = await economy.list_trophy_role_mappings(gid)
            if not rows:
                await interaction.followup.send(t("trophy_roles_empty", lang), ephemeral=True)
                return
            lines = [
                f"`#{r['mapping_id']}` **{r['trigger_type']}** = `{r['trigger_value']}` ➔ <@&{r['role_id']}>"
                for r in rows
            ]
            embed = discord.Embed(title="🎖️ Guild Trophy Role Mappings", description="\n".join(lines), color=0xF0B232)
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        perms = interaction.user.guild_permissions
        if not (perms.administrator or perms.manage_roles):
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return

        if action == "remove":
            if mapping_id is None:
                await interaction.followup.send("❌ Please specify `mapping_id`.", ephemeral=True)
                return
            ok = await economy.remove_trophy_role_mapping(gid, mapping_id)
            await interaction.followup.send(
                t("trophy_role_removed" if ok else "trophy_roles_empty", lang),
                ephemeral=True,
            )
            return

        if not trigger_type or not trigger_value or role is None:
            await interaction.followup.send(
                "❌ Please specify `trigger_type`, `trigger_value`, and `role`.",
                ephemeral=True,
            )
            return
        if not economy._is_safe_trophy_role(role):
            await interaction.followup.send(
                "❌ Cannot bind `@everyone`, managed/bot roles, or roles with privileged permissions as trophy roles.",
                ephemeral=True,
            )
            return
        bot_member = getattr(interaction.guild, "me", None)
        bot_top_role = getattr(bot_member, "top_role", None) if bot_member is not None else None
        if economy._role_at_or_above(role, bot_top_role):
            await interaction.followup.send(
                "❌ Cannot bind a role that is higher than or equal to my highest role.",
                ephemeral=True,
            )
            return
        if interaction.user.id != interaction.guild.owner_id and economy._role_at_or_above(
            role, getattr(interaction.user, "top_role", None)
        ):
            await interaction.followup.send(
                "❌ Cannot bind a role that is higher than or equal to your highest role.",
                ephemeral=True,
            )
            return
        try:
            row = await economy.set_trophy_role_mapping(gid, trigger_type, trigger_value, role.id, uid)
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        await interaction.followup.send(
            t("trophy_role_saved", lang, trigger=f"{row['trigger_type']}={row['trigger_value']}", role=role.mention),
            ephemeral=True,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Feature 37: Focus Coins Economy & Guild Reward Store (/shop Group)
    # ─────────────────────────────────────────────────────────────────────────

    shop_group = app_commands.Group(
        name="shop",
        description="🪙 Focus Coins economy & server reward store (Sigmoid Anti-Inflation)",
    )

    @shop_group.command(
        name="browse",
        description="🛒 Browse Focus Coins store items and check your coin balance",
    )
    async def shop_browse(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        gid = str(interaction.guild_id) if interaction.guild_id else "global"

        bal = await economy.get_user_coin_balance(uid)
        items = await economy.list_shop_items(gid)
        header = f"🪙 **Your Balance:** `{bal:,} Focus Coins`\n\n"
        desc_parts: list[str] = []
        current_len = len(header)
        shown = 0
        for it in items:
            stock_s = f" · Stock `{it['stock']}`" if it.get("stock") is not None else ""
            entry = (
                f"**ID `{it['item_id']}`** — **{it['name']}** (`🪙 {int(it['price']):,}`{stock_s})\n"
                f"   └ _{it.get('description') or 'Server Reward'}_"
            )
            sep_len = 2 if desc_parts else 0
            if current_len + sep_len + len(entry) > 3900:
                break
            desc_parts.append(entry)
            current_len += sep_len + len(entry)
            shown += 1
        remaining = len(items) - shown
        body = "\n\n".join(desc_parts)
        if remaining > 0:
            body += f"\n… (+{remaining} more)"
        embed = discord.Embed(
            title=f"🛒 {t('shop_title', lang)}",
            description=header + body,
            color=0xF0B232,
        )
        embed.set_footer(text="Use /shop buy item_id:<id> to redeem rewards!")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @shop_group.command(
        name="buy",
        description="💳 Purchase an item from the Guild Reward Store using Focus Coins",
    )
    @app_commands.describe(
        item_id="Store Item ID to purchase (use -1 for Streak Freeze, -2 for Custom Title)",
        custom_title="Custom RPG Title text (required when buying item -2)",
    )
    async def shop_buy(
        self,
        interaction: discord.Interaction,
        item_id: int,
        custom_title: Optional[str] = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        gid = str(interaction.guild_id) if interaction.guild_id else "global"
        try:
            res = await economy.purchase_shop_item(uid, gid, item_id, custom_title=custom_title)
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        await interaction.followup.send(
            t(
                "shop_purchased",
                lang,
                item=res["item_name"],
                price=res["price_paid"],
                balance=res["remaining_coins"],
            ),
            ephemeral=True,
        )

    @shop_group.command(
        name="add-item",
        description="➕ Add a custom reward item to this server's Focus Coins store (Admin)",
    )
    @app_commands.describe(
        name="Reward item display name",
        price="Cost in Focus Coins (1-100000)",
        description="Short reward description",
        stock="Optional limited stock count",
    )
    @app_commands.guild_only()
    async def shop_add_item(
        self,
        interaction: discord.Interaction,
        name: str,
        price: int,
        description: str = "",
        stock: Optional[int] = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.followup.send(t("proj_guild_only", lang), ephemeral=True)
            return
        if not (interaction.user.guild_permissions.administrator or interaction.user.guild_permissions.manage_guild):
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        try:
            row = await economy.add_guild_shop_item(
                str(interaction.guild.id),
                uid,
                name,
                price,
                description=description,
                stock=stock,
            )
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        await interaction.followup.send(
            t("shop_item_added", lang, item_id=row["item_id"], name=row["name"], price=row["price"]),
            ephemeral=True,
        )

    @shop_group.command(
        name="inventory",
        description="🎒 View your purchased store rewards & Focus Coins balance",
    )
    async def shop_inventory(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        bal = await economy.get_user_coin_balance(uid)
        rows = await economy.get_user_inventory(uid)
        lines = [
            f"• **{r['item_name']}** (`-{r['price_paid']} Coins`)"
            for r in rows
        ] or ["_No purchased rewards yet._"]
        embed = discord.Embed(
            title=f"🎒 {t('shop_inventory_title', lang)}",
            description=f"🪙 **Balance:** `{bal:,} Focus Coins`\n\n" + "\n".join(lines),
            color=0x5865F2,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ─────────────────────────────────────────────────────────────────────────
    # Feature 39: Procedural Daily & Weekly Bounty Board (/bounty)
    # ─────────────────────────────────────────────────────────────────────────

    @app_commands.command(
        name="bounty",
        description="📜 Open your procedural Daily & Weekly Bounty Board to earn EXP + Focus Coins",
    )
    async def bounty(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        board = await economy.get_user_bounty_board(uid)
        bal = await economy.get_user_coin_balance(uid)
        can_claim = any(b.is_complete and not b.claimed for b in board)
        view = gamify_views.BountyBoardView(uid, can_claim)
        await interaction.followup.send(
            embed=gamify_views.build_bounty_embed(board, bal),
            view=view,
            ephemeral=True,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Feature 40: Seasonal Guild Leagues & Soft-Reset Divisions (/league Group)
    # ─────────────────────────────────────────────────────────────────────────

    league_group = app_commands.Group(
        name="league",
        description="🏆 Seasonal 4-week Guild Leagues & Divisions ranked by Wilson Score (F113)",
    )

    @league_group.command(
        name="standings",
        description="📊 View current Season Guild League divisions & Wilson Score standings",
    )
    @app_commands.guild_only()
    async def league_standings(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not interaction.guild_id:
            await interaction.followup.send(t("proj_guild_only", lang), ephemeral=True)
            return
        season, standings = await economy.refresh_guild_league_standings(str(interaction.guild_id))
        lines = []
        for idx, row in enumerate(standings[:15], start=1):
            div = str(row["division"])
            d_em = economy.DIVISION_EMOJI.get(div, "🥉")
            lines.append(
                f"`#{idx}` {d_em} **{div}** <@{row['user_id']}> — "
                f"**{float(row['points']):.1f} pts** (Wilson `{float(row['wilson_score']):.2f}`, "
                f"`{row['wins_or_hits']}/{row['total_trials']}`)"
            )
        ends_ts = int(season["ends_at"].timestamp()) if hasattr(season["ends_at"], "timestamp") else 0
        embed = discord.Embed(
            title=f"🏆 {t('league_title', lang)} — Season #{season['season_num']}",
            description=(
                (f"Ends <t:{ends_ts}:R> · Ranked via Wilson Score Lower Bound (F113)\n\n" if ends_ts else "")
                + ("\n".join(lines) if lines else "_No activity in this season yet._")
            ),
            color=0xF0B232,
        )
        await interaction.followup.send(embed=embed)

    @league_group.command(
        name="advance",
        description="🔄 Run weekly Promotion/Demotion & Soft-Reset into next Season (Admin)",
    )
    @app_commands.guild_only()
    async def league_advance(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.followup.send(t("proj_guild_only", lang), ephemeral=True)
            return
        if not (interaction.user.guild_permissions.administrator or interaction.user.guild_permissions.manage_guild):
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        res = await economy.advance_league_season_soft_reset(str(interaction.guild.id))
        await interaction.followup.send(
            t(
                "league_advanced",
                lang,
                season=res["new_season_num"],
                promoted=res["promoted"],
                demoted=res["demoted"],
            ),
            ephemeral=True,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Feature 43: Opt-In Productivity Duels & Glicko-2 Ratings (/duel Group)
    # ─────────────────────────────────────────────────────────────────────────

    duel_group = app_commands.Group(
        name="duel",
        description="⚔️ Opt-in Productivity Duels (24h/72h) with Glicko-2 Skill Ratings (F114)",
    )

    @duel_group.command(
        name="challenge",
        description="⚔️ Challenge another member to a 24h or 72h Opt-In Productivity Duel",
    )
    @app_commands.describe(
        opponent="Server member to challenge",
        duration="Duel duration: 24 hours or 72 hours",
    )
    @app_commands.choices(
        duration=[
            app_commands.Choice(name="⚡ 24-Hour Blitz Duel", value=24),
            app_commands.Choice(name="🔥 72-Hour Endurance Duel", value=72),
        ]
    )
    @app_commands.guild_only()
    async def duel_challenge(
        self,
        interaction: discord.Interaction,
        opponent: discord.Member,
        duration: int = 24,
    ) -> None:
        await interaction.response.defer()
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        if not interaction.guild or interaction.channel is None:
            await interaction.followup.send(t("proj_guild_only", lang), ephemeral=True)
            return
        if opponent.bot:
            await interaction.followup.send("❌ You cannot challenge a bot to a duel!", ephemeral=True)
            return
        try:
            duel = await economy.create_duel_challenge(
                str(interaction.guild.id),
                str(interaction.channel.id),
                uid,
                str(opponent.id),
                duration_hours=duration,
            )
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        view = gamify_views.DuelChallengeView(int(duel["duel_id"]), uid, str(opponent.id), duration)
        embed = discord.Embed(
            title=f"⚔️ Productivity Duel Challenge #{duel['duel_id']}",
            description=(
                f"{interaction.user.mention} challenges {opponent.mention} to a **{duration}-hour Productivity Duel**!\n"
                f"Compete on Weighted Score (`10 + 5×Priority` + `0.5×Focus Min`) for **Glicko-2 Rating** & `+80 Focus Coins`."
            ),
            color=0xED4245,
        )
        await interaction.followup.send(content=opponent.mention, embed=embed, view=view)

    @duel_group.command(
        name="view",
        description="📊 View your active Productivity Duels & live weighted scores",
    )
    async def duel_view(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        rows = await db.fetchall(
            """
            SELECT * FROM productivity_duels
             WHERE (challenger_id = $1 OR opponent_id = $1)
               AND status IN ('pending', 'active')
             ORDER BY duel_id DESC
             LIMIT 5
            """,
            (uid,),
        )
        if not rows:
            await interaction.followup.send(t("duel_none", lang), ephemeral=True)
            return
        now = datetime.now(timezone.utc)
        lines = []
        for d in rows:
            if d["status"] == "active" and d.get("started_at"):
                c_sc = await economy.compute_weighted_duel_score(str(d["challenger_id"]), d["started_at"], now)
                o_sc = await economy.compute_weighted_duel_score(str(d["opponent_id"]), d["started_at"], now)
                ends_ts = int(d["ends_at"].timestamp())
                lines.append(
                    f"⚔️ **Duel #{d['duel_id']}** (LIVE · ends <t:{ends_ts}:R>)\n"
                    f"   <@{d['challenger_id']}> **`{c_sc}`** vs **`{o_sc}`** <@{d['opponent_id']}>"
                )
            else:
                lines.append(
                    f"⏳ **Duel #{d['duel_id']}** (Pending) — <@{d['challenger_id']}> vs <@{d['opponent_id']}> (`{d['duration_hours']}h`)"
                )
        embed = discord.Embed(title="⚔️ Your Active Productivity Duels", description="\n\n".join(lines), color=0x5865F2)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @duel_group.command(
        name="leaderboard",
        description="🏆 View Glicko-2 Productivity Duel rating rankings",
    )
    async def duel_leaderboard(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        rows = await economy.get_duel_leaderboard(limit=10)
        lines = [
            f"`#{i}` <@{r['user_id']}> — **{float(r['rating']):.0f} Elo** (±{float(r['rd']):.0f}) · "
            f"`{r['wins']}W-{r['losses']}L-{r['draws']}D`"
            for i, r in enumerate(rows, start=1)
        ] or ["_No completed duels yet — start one with `/duel challenge`!_"]
        embed = discord.Embed(
            title="🏆 Productivity Duel Leaderboard (Glicko-2 F114)",
            description="\n".join(lines),
            color=0xF0B232,
        )
        await interaction.followup.send(embed=embed)

    def _build_rpg_embed(self, profile: dict, name: str, lang: str) -> discord.Embed:
        title = t("rpg_status_title", lang, user=name)
        desc = (
            f"**{profile['title']}**\n"
            f"**Level {profile['level']}** · `{profile['total_exp']:,}` Total EXP\n"
            f"Progress: `{profile['current_level_exp']:,} / {profile['next_level_exp']:,} EXP` ({profile['progress_pct']}%)\n"
            f"`{profile['progress_bar']}`"
        )
        embed = discord.Embed(title=title, description=desc, color=discord.Color.gold())

        v_until = profile.get("vacation_until")
        is_vacation_active = False
        if v_until is not None:
            from datetime import date as _date, datetime as _dt, timezone as _tz
            today_utc = _dt.now(_tz.utc).date()
            if isinstance(v_until, _dt):
                is_vacation_active = v_until.date() >= today_utc
            elif isinstance(v_until, _date):
                is_vacation_active = v_until >= today_utc
            elif isinstance(v_until, str):
                try:
                    is_vacation_active = _date.fromisoformat(v_until[:10]) >= today_utc
                except ValueError:
                    is_vacation_active = False
        v_str = f"🌴 Active (until {v_until})" if is_vacation_active else "💼 Normal"
        embed.add_field(
            name="🔥 Streak & Balance",
            value=(
                f"• Streak: **{profile['streak_days']}** days\n"
                f"• Freeze Tokens: **{profile['streak_freeze_tokens']} / 3** 🧊\n"
                f"• Vacation: **{v_str}**"
            ),
            inline=True,
        )

        embed.add_field(
            name="📊 Cleared Tasks",
            value=(
                f"• Total: **{profile['total_completed']}** tasks\n"
                f"• P7 (Critical): **{profile['p7_count']}**\n"
                f"• P5-P6 (High): **{profile['p5_p6_count']}**\n"
                f"• P0-P4: **{profile['p3_p4_count'] + profile['p0_p2_count']}**"
            ),
            inline=True,
        )
        return embed

    # ─────────────────────────────────────────────────────────────────────────
    # Feature 32: Vacation Mode & Streak Freeze Tokens (/vacation)
    # ─────────────────────────────────────────────────────────────────────────

    vacation_group = app_commands.Group(
        name="vacation",
        description="🌴 Vacation Mode & Streak Protection (Gen 5.0)",
    )

    @vacation_group.command(
        name="start",
        description="🌴 เปิดโหมดพักร้อนเพื่อรักษาสถิติ Streak ชั่วคราว / Start Vacation Mode to freeze streak",
    )
    @app_commands.describe(
        days="จำนวนวันที่ต้องการพักร้อน (1 - 90 วัน)",
        reason="เหตุผลการลา เช่น ไปต่างจังหวัด / พักฟื้น (Optional)",
    )
    async def vacation_start(
        self,
        interaction: discord.Interaction,
        days: int,
        reason: Optional[str] = None,
    ) -> None:
        uid = str(interaction.user.id)
        await ensure_user(uid)
        lang = await get_user_lang(uid)

        res = await vacation.start_vacation(uid, days, reason)
        msg = t(
            "vacation_started_msg",
            lang,
            days=res["days"],
            until=res["vacation_until"].strftime("%Y-%m-%d"),
        )
        await interaction.response.send_message(msg, ephemeral=True)

    @vacation_group.command(
        name="stop",
        description="💼 ยกเลิกโหมดพักร้อนและกลับมาทำงานตามปกติ / End vacation mode early",
    )
    async def vacation_stop(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        await ensure_user(uid)
        lang = await get_user_lang(uid)

        await vacation.stop_vacation(uid)
        msg = t("vacation_stopped_msg", lang)
        await interaction.response.send_message(msg, ephemeral=True)

    @vacation_group.command(
        name="status",
        description="🧊 ตรวจสอบสถานะวันลาและ Streak Freeze Tokens / View vacation status & freeze tokens",
    )
    async def vacation_status(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        await ensure_user(uid)
        lang = await get_user_lang(uid)

        st = await vacation.get_vacation_status(uid)
        title = t("vacation_status_title", lang)
        embed = discord.Embed(title=title, color=discord.Color.teal())

        v_text = (
            f"🌴 **โหมดพักร้อนกำลังทำงาน (Active)**\n"
            f"• วันที่สิ้นสุด: `{st['vacation_until']}` (เหลืออีก {st['days_remaining']} วัน)\n"
            f"• เหตุผล: {st['reason'] or '-'}"
            if st["is_on_vacation"] else
            "💼 **สถานะปกติ (Active Working)**\n• คุณไม่ได้เปิดโหมดพักร้อนอยู่ในขณะนี้"
        )
        embed.add_field(name="🌴 Vacation Status", value=v_text, inline=False)
        embed.add_field(
            name="🧊 Streak Freeze Tokens",
            value=(
                f"• คุณมีโทเคน: **{st['freeze_tokens']} / 3** ชิ้น 🧊\n"
                f"• ระบบจะใช้โทเคนอัตโนมัติหากคุณลืมเคลียร์งาน 1 วัน\n"
                f"• สะสมเพิ่มได้ทุกๆ สถิติ Streak ต่อเนื่อง 14 วัน"
            ),
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @tasks.loop(minutes=1)
    async def streak_reminder_loop(self) -> None:
        try:
            rows = await db.afetchall(
                """SELECT user_id, timezone, lang, streak_days, streak_last_completion,
                          vacation_until, streak_reminder_date
                   FROM users
                   WHERE notify_enabled=1 AND streak_days > 0
                     AND streak_last_completion IS NOT NULL
                     AND streak_last_completion BETWEEN (CURRENT_DATE - INTERVAL '2 days') AND CURRENT_DATE
                     AND (vacation_until IS NULL OR vacation_until < CURRENT_DATE + INTERVAL '1 day')
                     AND (streak_reminder_date IS NULL OR streak_reminder_date <= CURRENT_DATE)
                   LIMIT 1000"""
            )
            now = datetime.now(timezone.utc)
            candidates: list[tuple[str, Any, Optional[str], int]] = []
            for row in rows or []:
                try:
                    user_tz = ZoneInfo(row["timezone"] or "UTC")
                except ZoneInfoNotFoundError:
                    log.warning(
                        "Unknown timezone %r for streak reminder user %s; using UTC",
                        row["timezone"], row["user_id"],
                    )
                    user_tz = timezone.utc
                local_now = now.astimezone(user_tz)
                if local_now.hour != 20:
                    continue
                local_day = local_now.date()
                rem_date = row.get("streak_reminder_date") if hasattr(row, "get") else None
                if rem_date is not None and rem_date >= local_day:
                    continue
                vac_until = row.get("vacation_until") if hasattr(row, "get") else None
                if vac_until is not None and vac_until >= local_day:
                    continue
                if row["streak_last_completion"] != local_day - timedelta(days=1):
                    continue
                uid_str = str(row["user_id"] or "").strip()
                if not uid_str.isdigit():
                    continue
                row_lang = row.get("lang") if hasattr(row, "get") else None
                candidates.append((uid_str, local_day, row_lang, int(row["streak_days"])))

            if not candidates:
                return

            sem = asyncio.Semaphore(5)

            async def _send_one(uid_str: str, local_day: Any, row_lang: Optional[str], streak_days: int) -> None:
                async with sem:
                    if not await service.claim_streak_reminder(uid_str, local_day):
                        return
                    try:
                        uid_int = int(uid_str)
                        user = self.bot.get_user(uid_int)
                        if user is None:
                            user = await self.bot.fetch_user(uid_int)
                        lang = row_lang or await get_user_lang(uid_str)
                        await user.send(
                            t("streak_reminder", lang, streak_days=streak_days)
                        )
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                        log.warning("Could not send streak reminder to %s: %s", uid_str, exc)

            await asyncio.gather(*(_send_one(*c) for c in candidates), return_exceptions=True)
        except Exception as loop_exc:
            log.error("Unexpected error in streak_reminder_loop: %s", loop_exc, exc_info=True)

    @streak_reminder_loop.before_loop
    async def before_streak_reminder_loop(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=2)
    async def duel_settlement_loop(self) -> None:
        try:
            settled = await economy.settle_due_duels()
            for res in settled:
                cid = res.get("channel_id", "")
                ch = self.bot.get_channel(int(cid)) if cid.isdigit() else None
                if isinstance(ch, discord.abc.Messageable):
                    win_txt = (
                        f"🏆 Winner: <@{res['winner_id']}> (`+80 Focus Coins` + `+60 EXP`)"
                        if res["winner_id"]
                        else "🤝 Draw!"
                    )
                    try:
                        await ch.send(
                            f"⚔️ **Productivity Duel #{res['duel_id']} Finished!**\n"
                            f"<@{res['challenger_id']}> `{res['challenger_score']}` (Elo `{res['c_rating']:.0f}`) vs "
                            f"`{res['opponent_score']}` <@{res['opponent_id']}> (Elo `{res['o_rating']:.0f}`)\n{win_txt}"
                        )
                    except Exception:
                        pass
        except Exception as exc:
            log.error("Unexpected error in duel_settlement_loop: %s", exc, exc_info=True)

    @duel_settlement_loop.before_loop
    async def before_duel_settlement_loop(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(GamificationCog(bot))
