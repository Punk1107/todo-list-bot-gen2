"""
focus/views.py — Interactive Discord UI Views & Modals for Gen 6.0 Pillar 5.

Provides:
  - AmbientControlView      (Feature 23: Live soundscape mode switcher + volume + stop)
  - CoWorkingLobbyView      (Feature 24: Join/Leave/Start/Close Co-op Pomodoro Lobby)
  - FlowExtendView          (Feature 25: "🌊 Keep Flowing (+15m)" Flow-State Auto-Extend)
  - DistractionReasonModal  (Feature 27: Capture interruption reason -> F106 Entropy analytics)
  - DistractionPromptView   (Feature 27: 1-click quick reason buttons + custom modal trigger)
"""
from __future__ import annotations

import logging
from typing import Optional

import discord

from focus import audio_synth, service as focus_service, voice_service
from locales.i18n import t
from utils.helpers import ensure_user, get_user_lang

log = logging.getLogger(__name__)


# ── Feature 23: Ambient Soundscape Live Control Panel ─────────────────────────

def build_ambient_embed(channel_name: str, mode: str, volume: float) -> discord.Embed:
    info = audio_synth.AMBIENT_MODES.get(mode, audio_synth.AMBIENT_MODES["brown"])
    vol_pct = int(round(volume * 100))
    embed = discord.Embed(
        title=f"{info['emoji']} Synthetic Ambient Soundscape — {channel_name}",
        description=(
            f"**Mode:** {info['emoji']} **{info['label']}**\n"
            f"_{info['desc']}_\n\n"
            f"**Volume:** `{vol_pct}%` · **Engine:** `48kHz Stereo PCM Ring-Buffer (Zero FFmpeg)`"
        ),
        color=0x5865F2,
    )
    embed.set_footer(text="Switch soundscapes seamlessly below without disconnecting voice.")
    return embed


class AmbientControlView(discord.ui.View):
    def __init__(self, guild_id: int, channel_name: str) -> None:
        super().__init__(timeout=3600)
        self.guild_id = guild_id
        self.channel_name = channel_name

    async def _switch(self, interaction: discord.Interaction, mode: str) -> None:
        state = voice_service.switch_ambient_mode(self.guild_id, mode)
        if state is None:
            lang = await get_user_lang(str(interaction.user.id))
            await interaction.response.send_message(t("focus_ambient_not_active", lang), ephemeral=True)
            return
        embed = build_ambient_embed(self.channel_name, state.source.mode, state.source.volume)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Brown", emoji="🌊", style=discord.ButtonStyle.secondary, row=0)
    async def btn_brown(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._switch(interaction, "brown")

    @discord.ui.button(label="Pink", emoji="🌸", style=discord.ButtonStyle.secondary, row=0)
    async def btn_pink(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._switch(interaction, "pink")

    @discord.ui.button(label="Gamma 40Hz", emoji="🧠", style=discord.ButtonStyle.secondary, row=0)
    async def btn_gamma(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._switch(interaction, "binaural_gamma")

    @discord.ui.button(label="Alpha 10Hz", emoji="😌", style=discord.ButtonStyle.secondary, row=0)
    async def btn_alpha(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._switch(interaction, "binaural_alpha")

    @discord.ui.button(label="Rain", emoji="🌧️", style=discord.ButtonStyle.secondary, row=0)
    async def btn_rain(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._switch(interaction, "rain")

    @discord.ui.button(label="Vol -", emoji="🔉", style=discord.ButtonStyle.primary, row=1)
    async def btn_vol_down(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        new_vol = voice_service.adjust_ambient_volume(self.guild_id, -0.10)
        state = voice_service.get_active_ambient_state(self.guild_id)
        if new_vol is None or state is None:
            lang = await get_user_lang(str(interaction.user.id))
            await interaction.response.send_message(t("focus_ambient_not_active", lang), ephemeral=True)
            return
        embed = build_ambient_embed(self.channel_name, state.source.mode, new_vol)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Vol +", emoji="🔊", style=discord.ButtonStyle.primary, row=1)
    async def btn_vol_up(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        new_vol = voice_service.adjust_ambient_volume(self.guild_id, 0.10)
        state = voice_service.get_active_ambient_state(self.guild_id)
        if new_vol is None or state is None:
            lang = await get_user_lang(str(interaction.user.id))
            await interaction.response.send_message(t("focus_ambient_not_active", lang), ephemeral=True)
            return
        embed = build_ambient_embed(self.channel_name, state.source.mode, new_vol)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Stop Soundscape", emoji="⏹️", style=discord.ButtonStyle.danger, row=1)
    async def btn_stop(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        guild = interaction.guild
        if guild is not None:
            await voice_service.stop_ambient_stream(guild, disconnect=True)
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        lang = await get_user_lang(str(interaction.user.id))
        embed = discord.Embed(
            title="⏹️ Ambient Soundscape Stopped",
            description=t("focus_ambient_stopped", lang),
            color=0x80848E,
        )
        await interaction.response.edit_message(embed=embed, view=self)


# ── Feature 24: Synchronized Co-Working Pomodoro Lobby ────────────────────────

def build_lobby_embed(lobby: focus_service.FocusLobbyState) -> discord.Embed:
    phase_meta = {
        "waiting": ("🪑 Waiting for Co-Workers", 0x5865F2),
        "work": (f"🍅 Focusing Together — Round #{lobby.current_round}", 0x23A55A),
        "break": (f"☕ Shared Break — Round #{lobby.current_round}", 0xF0B232),
        "closed": ("🏁 Lobby Closed", 0x80848E),
    }
    phase_label, color = phase_meta.get(lobby.phase, ("🪑 Lobby", 0x5865F2))
    member_cnt = len(lobby.members)
    exp_reward = focus_service.coop_exp_for_round(member_cnt)
    bonus_tag = " (+25% Co-op Bonus Active!)" if member_cnt >= 2 else " (Need 2+ members for +25% Co-op EXP)"
    roster = ", ".join(f"<@{uid}>" for uid in lobby.members) if lobby.members else "_No one seated yet_"
    ends_txt = f"<t:{int(lobby.phase_ends_at.timestamp())}:R>" if lobby.phase_ends_at else "—"

    embed = discord.Embed(
        title=f"🧑‍🤝‍🧑 Co-Working Lobby #{lobby.lobby_id} — {lobby.topic}",
        description=(
            f"**Status:** {phase_label}\n"
            f"**Schedule:** `{lobby.work_minutes}m Work / {lobby.break_minutes}m Break`\n"
            f"**Phase Ends:** {ends_txt}\n"
            f"**Reward per Round:** `+{exp_reward} EXP`{bonus_tag}\n\n"
            f"**Body-Doubling Roster ({member_cnt}):**\n{roster}"
        ),
        color=color,
    )
    embed.set_footer(text=f"Hosted by User {lobby.host_id} · Synchronized Co-Working Body-Doubling")
    return embed


class CoWorkingLobbyView(discord.ui.View):
    def __init__(self, lobby_id: int) -> None:
        super().__init__(timeout=7200)
        self.lobby_id = int(lobby_id)

    @discord.ui.button(label="Join Co-op", emoji="🪑", style=discord.ButtonStyle.success)
    async def btn_join(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        state = await focus_service.join_lobby(self.lobby_id, uid)
        if state is None:
            await interaction.response.send_message(t("focus_lobby_closed", lang), ephemeral=True)
            return
        await interaction.response.edit_message(embed=build_lobby_embed(state), view=self)

    @discord.ui.button(label="Leave", emoji="🚪", style=discord.ButtonStyle.secondary)
    async def btn_leave(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        uid = str(interaction.user.id)
        state = await focus_service.leave_lobby(self.lobby_id, uid)
        if state is None:
            await interaction.response.defer()
            return
        await interaction.response.edit_message(embed=build_lobby_embed(state), view=self)

    @discord.ui.button(label="Start Round", emoji="▶️", style=discord.ButtonStyle.primary)
    async def btn_start(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        cur = await focus_service.get_lobby(self.lobby_id)
        if cur is None or cur.phase == "closed":
            await interaction.response.send_message(t("focus_lobby_closed", lang), ephemeral=True)
            return
        if uid not in cur.members:
            await focus_service.join_lobby(self.lobby_id, uid)
        started = await focus_service.start_lobby_round(self.lobby_id)
        if started is None:
            await interaction.response.send_message(t("focus_lobby_already_running", lang), ephemeral=True)
            return
        await interaction.response.edit_message(embed=build_lobby_embed(started), view=self)

    @discord.ui.button(label="Close Lobby", emoji="⏹️", style=discord.ButtonStyle.danger)
    async def btn_close(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        cur = await focus_service.get_lobby(self.lobby_id)
        if cur is None:
            await interaction.response.send_message(t("focus_lobby_closed", lang), ephemeral=True)
            return
        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.manage_guild
        if uid != cur.host_id and not is_admin:
            await interaction.response.send_message(t("focus_lobby_host_only", lang), ephemeral=True)
            return
        await focus_service.close_lobby(self.lobby_id)
        closed = await focus_service.get_lobby(self.lobby_id)
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        if closed is not None:
            await interaction.response.edit_message(embed=build_lobby_embed(closed), view=self)
        else:
            await interaction.response.send_message(t("focus_lobby_closed", lang), ephemeral=True)


# ── Feature 25: Flow-State Auto-Extend ("Keep Going" +15m) ────────────────────

class FlowExtendView(discord.ui.View):
    def __init__(self, session_id: int, user_id: str) -> None:
        super().__init__(timeout=900)
        self.session_id = int(session_id)
        self.user_id = str(user_id)

    @discord.ui.button(label="🌊 Keep Flowing (+15m)", style=discord.ButtonStyle.primary)
    async def btn_keep_flowing(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if uid != self.user_id:
            await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
            return
        try:
            res = await focus_service.extend_focus_session(
                self.session_id,
                uid,
                extra_minutes=focus_service.FLOW_EXTEND_MINUTES,
            )
        except ValueError as exc:
            await interaction.response.send_message(f"⚠️ {exc}", ephemeral=True)
            return

        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        await interaction.response.edit_message(
            content=t(
                "focus_flow_extended",
                lang,
                task=res.task_name,
                extra=res.extra_minutes,
                total_ext=res.extended_minutes,
                ends=f"<t:{int(res.new_ends_at.timestamp())}:R>",
            ),
            view=self,
        )


# ── Feature 27: Distraction Log Modal & Quick Prompt ──────────────────────────

class DistractionReasonModal(discord.ui.Modal, title="Log Focus Interruption / Distraction"):
    reason_input = discord.ui.TextInput(
        label="What interrupted your focus?",
        placeholder="e.g. ประชุมด่วน / สมาธิหลุด / งานอื่นแทรก / Urgent call",
        style=discord.TextStyle.short,
        required=True,
        max_length=250,
    )

    def __init__(
        self,
        user_id: str,
        *,
        source: str = "manual",
        session_id: Optional[int] = None,
        elapsed_seconds: int = 0,
    ) -> None:
        super().__init__()
        self.user_id = str(user_id)
        self.source = source
        self.session_id = session_id
        self.elapsed_seconds = elapsed_seconds

    async def on_submit(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        reason_text = str(self.reason_input.value).strip()
        cat = focus_service.classify_distraction_category(reason_text)
        await focus_service.log_distraction(
            uid,
            reason=reason_text,
            category=cat,
            source=self.source,
            session_id=self.session_id,
            elapsed_seconds=self.elapsed_seconds,
        )
        emoji, label = focus_service.DISTRACTION_CATEGORIES.get(cat, ("📝", "Other"))
        await interaction.response.send_message(
            t("focus_distraction_logged", lang, category=f"{emoji} {label}", reason=reason_text),
            ephemeral=True,
        )


class DistractionPromptView(discord.ui.View):
    def __init__(
        self,
        user_id: str,
        *,
        source: str = "stop_early",
        session_id: Optional[int] = None,
        elapsed_seconds: int = 0,
    ) -> None:
        super().__init__(timeout=600)
        self.user_id = str(user_id)
        self.source = source
        self.session_id = session_id
        self.elapsed_seconds = elapsed_seconds

    async def _quick_log(self, interaction: discord.Interaction, category: str, default_reason: str) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await focus_service.log_distraction(
            uid,
            reason=default_reason,
            category=category,
            source=self.source,
            session_id=self.session_id,
            elapsed_seconds=self.elapsed_seconds,
        )
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        emoji, label = focus_service.DISTRACTION_CATEGORIES.get(category, ("📝", "Other"))
        await interaction.response.edit_message(
            content=t("focus_distraction_logged", lang, category=f"{emoji} {label}", reason=default_reason),
            view=self,
        )

    @discord.ui.button(label="ประชุมด่วน", emoji="📅", style=discord.ButtonStyle.secondary)
    async def btn_meeting(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._quick_log(interaction, "meeting", "ประชุมด่วน / Urgent Meeting")

    @discord.ui.button(label="สมาธิหลุด", emoji="💭", style=discord.ButtonStyle.secondary)
    async def btn_drift(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._quick_log(interaction, "lost_focus", "สมาธิหลุด / Lost Focus")

    @discord.ui.button(label="งานอื่นแทรก", emoji="🚨", style=discord.ButtonStyle.secondary)
    async def btn_urgent(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._quick_log(interaction, "urgent_task", "งานอื่นแทรก / Urgent Interrupt")

    @discord.ui.button(label="กรอกเหตุผลเอง...", emoji="📝", style=discord.ButtonStyle.primary)
    async def btn_custom(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_modal(
            DistractionReasonModal(
                self.user_id,
                source=self.source,
                session_id=self.session_id,
                elapsed_seconds=self.elapsed_seconds,
            )
        )
