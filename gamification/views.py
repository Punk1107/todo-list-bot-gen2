"""
gamification/views.py — Interactive Discord Views for Pillar 7 (Talents, Bounties & Duels).
"""
from __future__ import annotations

import discord

from gamification import economy
from locales.i18n import t
from utils.helpers import ensure_user, get_user_lang


# ── Feature 38: Talent Skill Tree Interactive Allocation ──────────────────────

def build_talent_embed(tal: economy.TalentAllocation) -> discord.Embed:
    lines = []
    for key, (emoji, label, per_lvl, desc) in economy.TALENT_BRANCHES.items():
        lvl = int(getattr(tal, key, 0))
        pips = "🟩" * lvl + "⬛" * (5 - lvl)
        bonus_pct = int(round(lvl * per_lvl * 100))
        lines.append(f"{emoji} **{label}** (`{lvl}/5` · `+{bonus_pct}%`)\n{pips} — _{desc}_")

    embed = discord.Embed(
        title="🌟 Productivity RPG Talent Skill Tree",
        description=(
            f"**RPG Level:** `Lv.{tal.rpg_level}` · "
            f"**Available Points:** `{tal.available_points}` (Spent `{tal.spent_points}/{tal.total_points}`)\n\n"
            + "\n\n".join(lines)
        ),
        color=0xF0B232,
    )
    embed.set_footer(text="Earn +1 Talent Point every time you Level Up!")
    return embed


class TalentTreeView(discord.ui.View):
    def __init__(self, user_id: str, tal: economy.TalentAllocation) -> None:
        super().__init__(timeout=600)
        self.user_id = str(user_id)
        disabled_all = tal.available_points <= 0
        for key, (emoji, label, _, _) in economy.TALENT_BRANCHES.items():
            lvl = int(getattr(tal, key, 0))
            btn = _TalentUpgradeButton(
                branch=key,
                label=f"{label} +1",
                emoji=emoji,
                disabled=(disabled_all or lvl >= 5),
            )
            self.add_item(btn)


class _TalentUpgradeButton(discord.ui.Button):
    def __init__(self, *, branch: str, label: str, emoji: str, disabled: bool) -> None:
        super().__init__(label=label, emoji=emoji, style=discord.ButtonStyle.primary, disabled=disabled)
        self.branch = branch

    async def callback(self, interaction: discord.Interaction) -> None:
        view: TalentTreeView = self.view  # type: ignore[assignment]
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if uid != view.user_id:
            await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
            return
        try:
            updated = await economy.upgrade_talent(uid, self.branch)
        except ValueError as exc:
            await interaction.response.send_message(f"⚠️ {exc}", ephemeral=True)
            return
        new_view = TalentTreeView(uid, updated)
        await interaction.response.edit_message(embed=build_talent_embed(updated), view=new_view)


# ── Feature 39: Procedural Bounty Board Claim View ────────────────────────────

def build_bounty_embed(bounties: list[economy.BountyItem], coins_balance: int) -> discord.Embed:
    lines = []
    for b in bounties:
        prefix = "🏆 [WEEKLY]" if b.is_weekly else "📜 [DAILY]"
        if b.claimed:
            st = "✅ CLAIMED"
        elif b.is_complete:
            st = "🎁 READY TO CLAIM!"
        else:
            st = f"⏳ `{b.current}/{b.target}`"
        lines.append(
            f"{prefix} **{b.title}** — {st}\n"
            f"   └ Reward: `+{b.exp_reward} EXP` · `+{b.coin_reward} Focus Coins`"
        )
    embed = discord.Embed(
        title="📜 Procedural Daily & Weekly Bounty Board",
        description=f"🪙 **Your Focus Coins:** `{coins_balance:,}`\n\n" + "\n\n".join(lines),
        color=0x5865F2,
    )
    embed.set_footer(text="Bounties refresh daily & weekly deterministically per user.")
    return embed


class BountyBoardView(discord.ui.View):
    def __init__(self, user_id: str, can_claim: bool) -> None:
        super().__init__(timeout=600)
        self.user_id = str(user_id)
        self.btn_claim.disabled = not can_claim

    @discord.ui.button(label="Claim Completed Bounties", emoji="🎁", style=discord.ButtonStyle.success)
    async def btn_claim(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if uid != self.user_id:
            await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
            return
        res = await economy.claim_completed_bounties(uid)
        board = await economy.get_user_bounty_board(uid)
        bal = await economy.get_user_coin_balance(uid)
        self.btn_claim.disabled = not any(b.is_complete and not b.claimed for b in board)
        embed = build_bounty_embed(board, bal)
        if res["claimed_count"] > 0:
            embed.set_footer(
                text=f"Claimed {res['claimed_count']} bounty(s): +{res['total_exp']} EXP & +{res['total_coins']} Focus Coins!"
            )
        await interaction.response.edit_message(embed=embed, view=self)


# ── Feature 43: Opt-In Productivity Duel Challenge View ───────────────────────

class DuelChallengeView(discord.ui.View):
    def __init__(self, duel_id: int, challenger_id: str, opponent_id: str, duration_hours: int) -> None:
        super().__init__(timeout=3600)
        self.duel_id = int(duel_id)
        self.challenger_id = str(challenger_id)
        self.opponent_id = str(opponent_id)
        self.duration_hours = int(duration_hours)

    @discord.ui.button(label="Accept Duel", emoji="⚔️", style=discord.ButtonStyle.success)
    async def btn_accept(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if uid != self.opponent_id:
            await interaction.response.send_message(t("duel_opponent_only", lang), ephemeral=True)
            return
        await ensure_user(uid, lang)
        try:
            duel = await economy.accept_duel(self.duel_id, uid)
        except ValueError as exc:
            await interaction.response.send_message(f"⚠️ {exc}", ephemeral=True)
            return
        for c in self.children:
            if isinstance(c, discord.ui.Button):
                c.disabled = True
        ends_ts = int(duel["ends_at"].timestamp())
        embed = discord.Embed(
            title=f"⚔️ Productivity Duel #{self.duel_id} — LIVE!",
            description=(
                f"<@{self.challenger_id}> vs <@{self.opponent_id}>\n"
                f"**Duration:** `{self.duration_hours}h` · **Ends:** <t:{ends_ts}:R>\n"
                f"**Scoring:** `10 + 5×Priority` per completed task + `0.5 × Focus Minutes`\n"
                f"**Rating:** Glicko-2 (F114) · Winner earns `+80 Focus Coins` + `+60 EXP`!"
            ),
            color=0x23A55A,
        )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Decline", emoji="❌", style=discord.ButtonStyle.danger)
    async def btn_decline(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if uid != self.opponent_id:
            await interaction.response.send_message(t("duel_opponent_only", lang), ephemeral=True)
            return
        await economy.decline_duel(self.duel_id, uid)
        for c in self.children:
            if isinstance(c, discord.ui.Button):
                c.disabled = True
        embed = discord.Embed(
            title=f"❌ Productivity Duel #{self.duel_id} Declined",
            description=f"<@{self.opponent_id}> declined the challenge from <@{self.challenger_id}>.",
            color=0x80848E,
        )
        await interaction.response.edit_message(embed=embed, view=self)
