"""
goals_habits/views.py — Interactive Discord Views for Habit Stacking Chains & OKR Telemetry Sync.
"""
from __future__ import annotations

import logging
from typing import Optional

import discord

from goals_habits import habit_service, okr_service
from goals_habits.models import GoalObjectiveItem, UserHabit
from locales.i18n import t
from utils.helpers import get_user_lang, get_user_timezone

log = logging.getLogger(__name__)


# ── Habit Check-In & Stacking Chain View (Features 31, 32, 33) ────────────────

def build_habit_board_embed(
    habits: list[UserHabit],
    *,
    highlighted_habit_id: Optional[int] = None,
    banner_note: str = "",
) -> discord.Embed:
    lines: list[str] = []
    by_id = {h.habit_id: h for h in habits}
    for h in habits[:15]:
        st_icon = (
            "✅" if h.today_status == "done"
            else ("🛡️" if h.today_status == "skipped" else ("❌" if h.today_status == "relapsed" else "⬜"))
        )
        kind_tag = " `[Quit]`" if h.habit_type == "quit" else ""
        chain_txt = ""
        if h.stack_next_habit_id and h.stack_next_habit_id in by_id:
            nxt = by_id[h.stack_next_habit_id]
            chain_txt = f" ➔ ⛓️ `{nxt.name}`"
        hl = " 👈 **NEXT IN STACK!**" if highlighted_habit_id == h.habit_id else ""
        lines.append(
            f"{st_icon} **#{h.habit_id}** {h.emoji} **{h.name}**{kind_tag} · "
            f"🔥 `{h.current_streak}` · 🛡️ Grace `{h.grace_remaining}/{h.grace_tokens_per_month}`{chain_txt}{hl}"
        )

    desc = "\n".join(lines) if lines else "_No active habits yet. Use `/habit create` to start!_"
    if banner_note:
        desc = f"{banner_note}\n\n{desc}"

    embed = discord.Embed(
        title="✨ Daily Micro-Habit Check-In & Stacking Chains",
        description=desc[:4000],
        color=0x57F287 if highlighted_habit_id is None else 0x5865F2,
    )
    embed.set_footer(text="Tap any habit button below to check in. Linked stack chains auto-highlight next!")
    return embed


class _HabitButton(discord.ui.Button):
    def __init__(self, habit: UserHabit, *, is_next_highlight: bool = False) -> None:
        prefix = f"{habit.emoji} " if habit.emoji else ""
        if is_next_highlight:
            label = f"⛓️ Next: {prefix}{habit.name}"[:80]
            style = discord.ButtonStyle.primary
        elif habit.today_status == "done":
            label = f"✅ {prefix}{habit.name}"[:80]
            style = discord.ButtonStyle.success
        else:
            label = f"{prefix}{habit.name}"[:80]
            style = discord.ButtonStyle.secondary
        super().__init__(
            label=label,
            style=style,
        )
        self.habit_id = habit.habit_id
        self.via_stack = is_next_highlight

    async def callback(self, interaction: discord.Interaction) -> None:
        view: HabitCheckView = self.view  # type: ignore[assignment]
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if uid != view.user_id:
            await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
            return
        tz = await get_user_timezone(uid)
        try:
            res = await habit_service.check_in_habit(
                uid,
                self.habit_id,
                status="done",
                via_stack=self.via_stack,
                tz_name=tz,
            )
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return

        habits = await habit_service.list_user_habits(uid, tz_name=tz)
        next_id = (
            res.next_in_stack.habit_id
            if (res.next_in_stack is not None and res.next_in_stack.today_status != "done")
            else None
        )
        banner = t(
            "habit2_checked_in",
            lang,
            name=res.habit.name,
            streak=res.habit.current_streak,
        )
        if next_id is not None and res.next_in_stack is not None:
            banner += "\n" + t("habit2_stack_next_hint", lang, next_name=res.next_in_stack.name)

        new_view = HabitCheckView(uid, habits, highlighted_habit_id=next_id)
        embed = build_habit_board_embed(habits, highlighted_habit_id=next_id, banner_note=banner)
        await interaction.response.edit_message(embed=embed, view=new_view)


class HabitCheckView(discord.ui.View):
    def __init__(
        self,
        user_id: str,
        habits: list[UserHabit],
        *,
        highlighted_habit_id: Optional[int] = None,
    ) -> None:
        super().__init__(timeout=900)
        self.user_id = str(user_id)
        # Put highlighted next-in-stack habit button FIRST for instant 1-tap flow
        ordered = sorted(
            habits[:12],
            key=lambda h: (0 if h.habit_id == highlighted_habit_id else 1, h.habit_id),
        )
        for h in ordered:
            self.add_item(_HabitButton(h, is_next_highlight=(h.habit_id == highlighted_habit_id)))


# ── OKR Objective Dashboard Embed & Live Telemetry Sync View ──────────────────

def build_okr_embed(obj: GoalObjectiveItem) -> discord.Embed:
    filled = int(round(obj.overall_progress_pct / 10.0))
    bar = "█" * filled + "░" * (10 - filled)

    traj = obj.trajectory
    pace_icon = {
        "Ahead": "🚀",
        "On Track": "🟢",
        "At Risk": "🟡",
        "Off Track": "🔴",
    }.get(traj.status if traj else "On Track", "🟢")
    color = {
        "Ahead": 0x57F287,
        "On Track": 0x5865F2,
        "At Risk": 0xF0B232,
        "Off Track": 0xED4245,
    }.get(traj.status if traj else "On Track", 0x5865F2)

    traj_line = ""
    if traj is not None:
        hit_str = f" · Est. 100%: `{traj.estimated_hit_date.isoformat()}`" if traj.estimated_hit_date else ""
        traj_line = (
            f"\n**OLS Trajectory (F112):** {pace_icon} **{traj.status}** · "
            f"Projected `{traj.projected_end_pct:.1f}%` by `{obj.end_date.isoformat()}` "
            f"(Slope `{traj.slope_per_day:+.2f}%/d`, $R^2={traj.r_squared:.2f}$){hit_str}"
        )

    embed = discord.Embed(
        title=f"🎯 Objective #{obj.objective_id} [{obj.scope_type.upper()}] — {obj.title}",
        description=(
            f"**Cycle:** `{obj.cycle_type}` (`{obj.start_date.isoformat()}` → `{obj.end_date.isoformat()}`)\n"
            f"**Overall Progress:** `[{bar}]` **{obj.overall_progress_pct:.1f}%**"
            f"{traj_line}"
        ),
        color=color,
    )

    if obj.key_results:
        kr_lines: list[str] = []
        for kr in obj.key_results[:10]:
            k_bar_n = int(round(kr.progress_pct / 20.0))
            k_bar = "▓" * k_bar_n + "░" * (5 - k_bar_n)
            link_tag = f" 🔗 `{kr.link_type}`" if kr.link_type else ""
            u = f" {kr.unit}" if kr.unit else ""
            kr_lines.append(
                f"• **KR#{kr.kr_id}** {kr.title} (`{kr.kr_type}`){link_tag}\n"
                f"  `[{k_bar}]` **{kr.progress_pct:.1f}%** ({kr.current_value:g}/{kr.target_value:g}{u})"
            )
        embed.add_field(name="Key Results", value="\n".join(kr_lines)[:1024], inline=False)
    else:
        embed.add_field(
            name="Key Results",
            value="_No Key Results yet — add one with `/goal kr objective_id:{}`_".format(obj.objective_id),
            inline=False,
        )

    if obj.top_habit_impacts:
        imp_lines = [
            f"{imp.habit_emoji} **{imp.habit_name}**: `ρ = {imp.spearman_rho:+.2f}` ({imp.strength})"
            for imp in obj.top_habit_impacts
        ]
        embed.add_field(
            name="🧬 Habit Impact Correlation (Spearman F129)",
            value="\n".join(imp_lines)[:1024],
            inline=False,
        )

    embed.set_footer(text="Multi-Tier OKR Engine · OLS Trajectory (F112) & Spearman Correlation (F129)")
    return embed


class GoalOkrView(discord.ui.View):
    def __init__(
        self,
        user_id: str,
        objective_id: int,
        *,
        guild_id: Optional[str] = None,
        is_guild_admin: bool = False,
    ) -> None:
        super().__init__(timeout=600)
        self.user_id = str(user_id)
        self.objective_id = int(objective_id)
        self.guild_id = guild_id
        self.is_guild_admin = bool(is_guild_admin)

    @discord.ui.button(label="Sync Live Telemetry", emoji="🔄", style=discord.ButtonStyle.primary)
    async def btn_sync(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(t("permission_denied", "en"), ephemeral=True)
            return
        await interaction.response.defer()
        objs = await okr_service.get_objectives_dashboard(
            self.user_id,
            objective_id=self.objective_id,
            guild_id=self.guild_id,
            sync_telemetry=True,
            is_guild_admin=self.is_guild_admin,
        )
        if not objs:
            return
        await interaction.edit_original_response(embed=build_okr_embed(objs[0]), view=self)
