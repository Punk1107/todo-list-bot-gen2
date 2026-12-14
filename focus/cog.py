"""
focus/cog.py — Pomodoro Focus Timer, Synthetic Ambient Soundscapes, Co-Working Lobbies,
Flow-State Auto-Extend, Adaptive Profiles, Distraction Guard & Deep-Work Milestones.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Optional

import asyncpg
import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.database import db
from focus import service as focus_service, views as focus_views, voice_service
from locales.i18n import t
from utils.helpers import ensure_user, format_deadline, get_user_lang, get_user_timezone

log = logging.getLogger(__name__)

WORK_MINUTES = 25
BREAK_MINUTES = 5
WORK_SECONDS = WORK_MINUTES * 60


def _completed_work_seconds(
    started_at: datetime,
    ends_at: datetime,
    now: datetime,
    max_seconds: Optional[int] = None,
) -> int:
    """Return only elapsed work time, capped at the scheduled focus interval."""
    scheduled = max(0, int((ends_at - started_at).total_seconds()))
    cap = WORK_SECONDS if max_seconds is None and scheduled <= WORK_SECONDS else (
        max_seconds if max_seconds is not None else scheduled
    )
    return max(0, min(int((min(now, ends_at) - started_at).total_seconds()), cap))


class FocusCog(commands.Cog, name="Focus"):
    """Persistent work/break timers, math-synthesized ambient soundscapes & co-working lobbies."""

    focus = app_commands.Group(name="focus", description="Pomodoro focus timer, ambient audio & co-working")
    voice = app_commands.Group(name="voice", description="Virtual Focus Room voice channel sync", parent=focus)
    chime = app_commands.Group(name="chime", description="Harmonic bell audio alerts", parent=focus)

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._last_room_status: dict[str, Optional[str]] = {}
        self._bound_voice_channels: Optional[set[str]] = None
        self._bg_tasks: set[asyncio.Task] = set()
        self.session_loop.start()
        self.voice_room_loop.start()
        self.lobby_loop.start()

    def cog_unload(self) -> None:
        self.session_loop.cancel()
        self.voice_room_loop.cancel()
        self.lobby_loop.cancel()
        voice_service.cleanup_all_ambient_sources()
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()

    def _spawn_bg(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def _update_room_status_if_changed(
        self,
        channel: discord.VoiceChannel,
        status_text: Optional[str],
    ) -> None:
        cid = str(channel.id)
        if cid in self._last_room_status and self._last_room_status[cid] == status_text:
            return
        ok = await voice_service.update_voice_channel_status(channel, status_text)
        if ok or status_text is None:
            self._last_room_status[cid] = status_text

    @staticmethod
    async def _maybe_defer(interaction: discord.Interaction, *, ephemeral: bool = True) -> bool:
        import inspect
        defer_fn = getattr(getattr(interaction, "response", None), "defer", None)
        if inspect.iscoroutinefunction(defer_fn):
            await defer_fn(ephemeral=ephemeral)
            return True
        return False

    @staticmethod
    async def _send_reply(interaction: discord.Interaction, deferred: bool, *args, **kwargs):
        if deferred:
            return await interaction.followup.send(*args, **kwargs)
        return await interaction.response.send_message(*args, **kwargs)

    # ─────────────────────────────────────────────────────────────────────────
    # Core Pomodoro Commands (/focus start, stop, status)
    # ─────────────────────────────────────────────────────────────────────────

    @focus.command(name="start", description="Start a Pomodoro timer for a task")
    @app_commands.describe(task_id="Pending task to focus on")
    async def start(self, interaction: discord.Interaction, task_id: int) -> None:
        deferred = await self._maybe_defer(interaction, ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        now = datetime.now(timezone.utc)
        work_mins = WORK_MINUTES
        break_mins = BREAK_MINUTES

        task_name: Optional[str] = None
        active = False

        try:
            async with db.acquire() as conn:
                async with conn.transaction():
                    task = await conn.fetchrow(
                        """SELECT task FROM tasks
                           WHERE task_id=$1 AND owner_id=$2
                             AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                             AND is_deleted=FALSE""",
                        task_id, uid,
                    )
                    if task is None:
                        task_name = None
                    else:
                        task_name = task["task"]
                        active = await conn.fetchval(
                            "SELECT EXISTS(SELECT 1 FROM focus_sessions WHERE user_id=$1 AND status='active')",
                            uid,
                        )
                        if not active:
                            prof_row = await conn.fetchrow(
                                "SELECT work_minutes, break_minutes FROM focus_profiles WHERE user_id=$1",
                                uid,
                            )
                            if prof_row:
                                work_mins = int(prof_row.get("work_minutes") or WORK_MINUTES)
                                break_mins = int(prof_row.get("break_minutes") or BREAK_MINUTES)
                            await conn.execute(
                                """INSERT INTO focus_sessions
                                   (user_id, task_id, phase, phase_started_at, phase_ends_at, work_minutes, break_minutes)
                                   VALUES ($1,$2,'work',$3,$4,$5,$6)""",
                                uid, task_id, now, now + timedelta(minutes=work_mins), work_mins, break_mins,
                            )
                            await conn.execute(
                                "UPDATE tasks SET started_at=COALESCE(started_at, NOW()) WHERE task_id=$1 AND started_at IS NULL",
                                task_id,
                            )
            if task_name is None:
                await self._send_reply(
                    interaction, deferred, t("focus_task_unavailable", lang), ephemeral=True
                )
                return
            if active:
                await self._send_reply(
                    interaction, deferred, t("focus_already_active", lang), ephemeral=True
                )
                return
            db.query_cache.invalidate_table("focus_sessions")
            await self._send_reply(
                interaction, deferred,
                t("focus_started", lang, task=task_name, minutes=work_mins),
                ephemeral=True,
            )
        except asyncpg.UniqueViolationError:
            await self._send_reply(
                interaction, deferred, t("focus_already_active", lang), ephemeral=True
            )
        except Exception as exc:
            log.exception("Could not start focus session for user=%s task=%d: %s", uid, task_id, exc)
            await self._send_reply(interaction, deferred, t("err_db", lang), ephemeral=True)

    @focus.command(name="stop", description="Stop your active Pomodoro timer")
    async def stop(self, interaction: discord.Interaction) -> None:
        deferred = await self._maybe_defer(interaction, ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        now = datetime.now(timezone.utc)
        elapsed_seconds = 0
        scheduled_seconds = WORK_SECONDS
        task_name: Optional[str] = None
        stopped_session_id: Optional[int] = None
        stopped_during_work = False

        try:
            async with db.acquire() as conn:
                async with conn.transaction():
                    row = await conn.fetchrow(
                        """SELECT fs.session_id, fs.task_id, fs.phase,
                                  fs.phase_started_at, fs.phase_ends_at,
                                  COALESCE(fs.work_minutes, 25) AS work_minutes,
                                  t.task
                           FROM focus_sessions fs
                           JOIN tasks t ON t.task_id=fs.task_id
                           WHERE fs.user_id=$1 AND fs.status='active'
                           FOR UPDATE OF fs""",
                        uid,
                    )
                    if row is None:
                        task_name = None
                    else:
                        task_name = row["task"]
                        stopped_session_id = int(row["session_id"])
                        if row["phase"] == "work":
                            stopped_during_work = True
                            scheduled_seconds = max(
                                60,
                                int((row["phase_ends_at"] - row["phase_started_at"]).total_seconds()),
                            )
                            elapsed_seconds = _completed_work_seconds(
                                row["phase_started_at"],
                                row["phase_ends_at"],
                                now,
                                max_seconds=scheduled_seconds,
                            )
                            if elapsed_seconds:
                                await conn.execute(
                                    """UPDATE tasks
                                       SET actual_hours=COALESCE(actual_hours, 0)+$1
                                       WHERE task_id=$2""",
                                    elapsed_seconds / 3600, row["task_id"],
                                )
                        await conn.execute(
                            """UPDATE focus_sessions
                               SET status='stopped', notification_pending=FALSE,
                                   total_work_seconds=COALESCE(total_work_seconds, 0) + $2,
                                   completed_work_cycles=COALESCE(completed_work_cycles, 0) + $3,
                                   updated_at=NOW()
                               WHERE session_id=$1""",
                            row["session_id"], int(elapsed_seconds), 1 if elapsed_seconds >= 300 else 0,
                        )
            if task_name is None:
                await self._send_reply(
                    interaction, deferred, t("focus_no_active", lang), ephemeral=True
                )
                return

            milestone_note = ""
            if elapsed_seconds:
                if elapsed_seconds >= 300 and row is not None:
                    try:
                        await db.alog_action(uid, "focus_work_completed", str(row["task_id"]), f"seconds={int(elapsed_seconds)}")
                    except Exception:
                        pass
                try:
                    tz_name = await get_user_timezone(uid)
                    snap = await focus_service.record_focus_completion(uid, elapsed_seconds, tz_name=tz_name)
                    if snap.newly_unlocked:
                        milestone_note = "\n🏅 " + t(
                            "focus_milestone_unlocked", lang, badges=", ".join(snap.newly_unlocked)
                        )
                except Exception as exc:
                    log.debug("Could not update focus milestones on stop: %s", exc)
                db.invalidate_stats(uid)
                db.query_cache.invalidate_tables(["focus_sessions", "tasks"])
            else:
                db.query_cache.invalidate_table("focus_sessions")

            msg = t("focus_stopped", lang, task=task_name, minutes=elapsed_seconds // 60) + milestone_note
            # Feature 27: Offer 1-click distraction logging if stopped early (< 80% of scheduled work)
            stopped_early = stopped_during_work and elapsed_seconds < int(scheduled_seconds * 0.8)
            if stopped_early:
                guard_enabled, _ = await focus_service.get_guard_settings(uid)
                if guard_enabled:
                    prompt_view = focus_views.DistractionPromptView(
                        uid,
                        source="stop_early",
                        session_id=stopped_session_id,
                        elapsed_seconds=elapsed_seconds,
                    )
                    await self._send_reply(
                        interaction,
                        deferred,
                        f"{msg}\n\n{t('focus_distraction_prompt', lang)}",
                        view=prompt_view,
                        ephemeral=True,
                    )
                    return

            await self._send_reply(interaction, deferred, msg, ephemeral=True)
        except Exception as exc:
            log.exception("Could not stop focus session for user=%s: %s", uid, exc)
            await self._send_reply(interaction, deferred, t("err_db", lang), ephemeral=True)

    @focus.command(name="status", description="Show your active Pomodoro timer")
    async def status(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)
        row = await db.afetchone(
            """SELECT fs.phase, fs.phase_ends_at, COALESCE(fs.extended_minutes, 0) AS extended_minutes, t.task
               FROM focus_sessions fs
               JOIN tasks t ON t.task_id=fs.task_id
               WHERE fs.user_id=$1 AND fs.status='active' AND t.is_deleted=FALSE""",
            (uid,),
        )
        if row is None:
            await interaction.response.send_message(t("focus_no_active", lang), ephemeral=True)
            return
        phase_key = "focus_phase_work" if row["phase"] == "work" else "focus_phase_break"
        ext = int(row.get("extended_minutes") or 0)
        extra_note = f"\n🌊 Flow Extended: `+{ext}m`" if ext > 0 else ""
        await interaction.response.send_message(
            t(
                "focus_status",
                lang,
                phase=t(phase_key, lang),
                task=row["task"],
                end_time=format_deadline(row["phase_ends_at"], tz_name),
            ) + extra_note,
            ephemeral=True,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Feature 23: /focus ambient — Pure-Math 48kHz PCM Ambient Soundscapes
    # ─────────────────────────────────────────────────────────────────────────

    @focus.command(
        name="ambient",
        description="🎧 Stream 48kHz math-synthesized ambient soundscapes in voice (Zero FFmpeg)",
    )
    @app_commands.describe(
        mode="Soundscape mode (brown, pink, binaural_gamma, binaural_alpha, rain, or stop)",
        volume="Initial volume percentage (10-85, default: 35)",
    )
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="🌊 Brownian Noise (Warm Masking)", value="brown"),
            app_commands.Choice(name="🌸 Pink Noise (Voss-McCartney)", value="pink"),
            app_commands.Choice(name="🧠 40Hz Gamma Focus (Binaural)", value="binaural_gamma"),
            app_commands.Choice(name="😌 10Hz Alpha Relax (Binaural)", value="binaural_alpha"),
            app_commands.Choice(name="🌧️ Stochastic Raindrops", value="rain"),
            app_commands.Choice(name="⏹️ Stop & Disconnect", value="stop"),
        ]
    )
    async def ambient(
        self,
        interaction: discord.Interaction,
        mode: str = "brown",
        volume: Optional[int] = 35,
    ) -> None:
        await interaction.response.defer(ephemeral=False)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.followup.send(t("proj_guild_only", lang), ephemeral=True)
            return

        if mode == "stop":
            stopped = await voice_service.stop_ambient_stream(interaction.guild, disconnect=True)
            msg_key = "focus_ambient_stopped" if stopped else "focus_ambient_not_active"
            await interaction.followup.send(t(msg_key, lang), ephemeral=True)
            return

        vstate = interaction.user.voice
        if not vstate or not isinstance(vstate.channel, discord.VoiceChannel):
            await interaction.followup.send(t("focus_ambient_join_voice", lang), ephemeral=True)
            return

        vol_float = max(0.10, min(0.85, (volume if volume is not None else 35) / 100.0))
        try:
            state = await voice_service.start_ambient_stream(
                vstate.channel,
                mode=mode,
                volume=vol_float,
                started_by=uid,
            )
        except PermissionError:
            await interaction.followup.send(t("bot_missing_permissions", lang), ephemeral=True)
            return
        except Exception as exc:
            log.warning("Could not start ambient stream in guild %s: %s", interaction.guild.id, exc)
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        embed = focus_views.build_ambient_embed(vstate.channel.name, state.source.mode, state.source.volume)
        ctrl = focus_views.AmbientControlView(interaction.guild.id, vstate.channel.name)
        await interaction.followup.send(embed=embed, view=ctrl)

    # ─────────────────────────────────────────────────────────────────────────
    # Feature 24: /focus lobby — Synchronized Co-Working Pomodoro Lobbies
    # ─────────────────────────────────────────────────────────────────────────

    @focus.command(
        name="lobby",
        description="🧑‍🤝‍🧑 Create or manage a synchronized Co-Working Pomodoro Lobby (+25% Co-op EXP)",
    )
    @app_commands.describe(
        action="Create a new lobby, inspect active lobby, or close it",
        topic="Optional co-working session topic",
        work_minutes="Work duration per round in minutes (5-180, default: 25)",
        break_minutes="Break duration per round in minutes (1-60, default: 5)",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Create Co-Working Lobby", value="create"),
            app_commands.Choice(name="Show Active Lobby", value="status"),
            app_commands.Choice(name="Close Active Lobby", value="close"),
        ]
    )
    async def lobby(
        self,
        interaction: discord.Interaction,
        action: str = "create",
        topic: Optional[str] = None,
        work_minutes: Optional[int] = 25,
        break_minutes: Optional[int] = 5,
    ) -> None:
        await interaction.response.defer(ephemeral=(action != "create"))
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        if not interaction.guild or interaction.channel is None:
            await interaction.followup.send(t("proj_guild_only", lang), ephemeral=True)
            return

        gid = str(interaction.guild.id)
        if action == "status":
            cur = await focus_service.get_active_guild_lobby(gid)
            if not cur:
                await interaction.followup.send(t("focus_lobby_none", lang), ephemeral=True)
                return
            await interaction.followup.send(
                embed=focus_views.build_lobby_embed(cur),
                view=focus_views.CoWorkingLobbyView(cur.lobby_id),
                ephemeral=True,
            )
            return

        if action == "close":
            cur = await focus_service.get_active_guild_lobby(gid)
            if not cur:
                await interaction.followup.send(t("focus_lobby_none", lang), ephemeral=True)
                return
            is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.manage_guild
            if uid != cur.host_id and not is_admin:
                await interaction.followup.send(t("focus_lobby_host_only", lang), ephemeral=True)
                return
            await focus_service.close_lobby(cur.lobby_id)
            await interaction.followup.send(t("focus_lobby_closed", lang), ephemeral=True)
            return

        # Create a new co-working lobby
        existing = await focus_service.get_active_guild_lobby(gid)
        if existing is not None:
            await interaction.followup.send(
                embed=focus_views.build_lobby_embed(existing),
                view=focus_views.CoWorkingLobbyView(existing.lobby_id),
            )
            return

        wm = work_minutes if work_minutes is not None else 25
        bm = break_minutes if break_minutes is not None else 5
        state = await focus_service.create_lobby(
            gid,
            str(interaction.channel.id),
            uid,
            topic=topic or "Co-Working Focus Session",
            work_minutes=wm,
            break_minutes=bm,
        )
        msg = await interaction.followup.send(
            embed=focus_views.build_lobby_embed(state),
            view=focus_views.CoWorkingLobbyView(state.lobby_id),
            wait=True,
        )
        if msg is not None:
            await focus_service.set_lobby_message_id(state.lobby_id, str(msg.id))

    # ─────────────────────────────────────────────────────────────────────────
    # Feature 26: /focus profile — Adaptive Focus Profiles
    # ─────────────────────────────────────────────────────────────────────────

    @focus.command(
        name="profile",
        description="⚙️ Configure your adaptive Pomodoro work/break & daily focus goal profile",
    )
    @app_commands.describe(
        preset="Preset rhythm (classic, deep_work, ultradian, micro_sprint, or custom)",
        work_minutes="Custom work minutes (5-180, required when preset is custom)",
        break_minutes="Custom break minutes (1-60, required when preset is custom)",
        daily_goal_minutes="Daily focus goal in minutes for continuous Focus Streak (10-480)",
    )
    @app_commands.choices(
        preset=[
            app_commands.Choice(name="🍅 Classic Pomodoro (25/5)", value="classic"),
            app_commands.Choice(name="🧠 Deep Work (50/10)", value="deep_work"),
            app_commands.Choice(name="🌊 Ultradian Rhythm (90/20)", value="ultradian"),
            app_commands.Choice(name="⚡ Micro-Sprint (15/3)", value="micro_sprint"),
            app_commands.Choice(name="🛠️ Custom Work/Break", value="custom"),
        ]
    )
    async def profile(
        self,
        interaction: discord.Interaction,
        preset: Optional[str] = None,
        work_minutes: Optional[int] = None,
        break_minutes: Optional[int] = None,
        daily_goal_minutes: Optional[int] = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        if preset is None and work_minutes is None and break_minutes is None and daily_goal_minutes is None:
            cur = await focus_service.get_user_focus_profile(uid)
            embed = discord.Embed(
                title=f"⚙️ {t('focus_profile_title', lang)}",
                description=(
                    f"• **Preset:** `{cur.preset}`\n"
                    f"• **Work / Break:** `{cur.work_minutes}m / {cur.break_minutes}m`\n"
                    f"• **Daily Streak Goal:** `{cur.daily_goal_minutes}m / day`"
                ),
                color=0x5865F2,
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        chosen_preset = preset or ("custom" if (work_minutes is not None or break_minutes is not None) else "classic")
        try:
            saved = await focus_service.save_user_focus_profile(
                uid,
                preset=chosen_preset,
                work_minutes=work_minutes,
                break_minutes=break_minutes,
                daily_goal_minutes=daily_goal_minutes,
            )
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        await interaction.followup.send(
            t(
                "focus_profile_saved",
                lang,
                preset=saved.preset,
                work=saved.work_minutes,
                rest=saved.break_minutes,
                goal=saved.daily_goal_minutes,
            ),
            ephemeral=True,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Feature 27: /focus guard — Distraction Log, Voice AFK Guard & Entropy (F106)
    # ─────────────────────────────────────────────────────────────────────────

    @focus.command(
        name="guard",
        description="🛡️ Configure Voice AFK Guard, log distractions & view Entropy Fragmentation",
    )
    @app_commands.describe(
        action="Inspect 7-day Entropy stats, toggle AFK guard, or log a distraction",
        grace_seconds="Voice AFK grace window in seconds (15-600, default: 60)",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="📊 Status & 7d Entropy Report", value="status"),
            app_commands.Choice(name="🔁 Toggle Voice AFK Guard", value="toggle"),
            app_commands.Choice(name="📝 Log Distraction Now", value="log"),
        ]
    )
    async def guard(
        self,
        interaction: discord.Interaction,
        action: str = "status",
        grace_seconds: Optional[int] = None,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        if action == "log":
            await interaction.response.send_modal(
                focus_views.DistractionReasonModal(uid, source="manual")
            )
            return

        await interaction.response.defer(ephemeral=True)
        enabled, grace = await focus_service.get_guard_settings(uid)

        if action == "toggle":
            enabled, grace = await focus_service.set_guard_settings(
                uid,
                enabled=not enabled,
                afk_grace_seconds=grace_seconds,
            )
            key = "focus_guard_enabled" if enabled else "focus_guard_disabled"
            await interaction.followup.send(t(key, lang, grace=grace), ephemeral=True)
            return

        if grace_seconds is not None:
            enabled, grace = await focus_service.set_guard_settings(uid, afk_grace_seconds=grace_seconds)

        report = await focus_service.get_weekly_distraction_summary(uid, days=7)
        cat_lines = []
        for cat, cnt in sorted(report.category_counts.items(), key=lambda kv: (-kv[1], kv[0])):
            emoji, lbl = focus_service.DISTRACTION_CATEGORIES.get(cat, ("📝", cat))
            cat_lines.append(f"{emoji} **{lbl}:** `{cnt}`")
        breakdown = "\n".join(cat_lines) if cat_lines else "_No distractions logged in the last 7 days!_"

        color = (
            0x23A55A if report.level == "Laser Focused"
            else (0xF0B232 if report.level == "Moderate Switching" else 0xED4245)
        )
        embed = discord.Embed(
            title=f"🛡️ {t('focus_guard_title', lang)}",
            description=(
                f"• **Voice AFK Guard:** `{'ON ✅' if enabled else 'OFF ❌'}` (grace `{grace}s`)\n"
                f"• **7-Day Fragmentation:** **{report.level}**\n"
                f"• **Shannon Entropy (F106):** `H = {report.entropy_bits:.3f} bits` "
                f"(Normalized `H_norm = {report.normalized_entropy:.2f}`)\n"
                f"• **Interruptions / Focus Hour:** `{report.interruptions_per_hour:.2f}/hr` "
                f"(`{report.total_distractions}` total)"
            ),
            color=color,
        )
        embed.add_field(name="Breakdown (7 Days)", value=breakdown, inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ─────────────────────────────────────────────────────────────────────────
    # Feature 28: /focus milestones — Deep-Work Hours & Continuous Focus Streak
    # ─────────────────────────────────────────────────────────────────────────

    @focus.command(
        name="milestones",
        description="🏅 View your Deep-Work Hour Milestones (10h-500h) & Continuous Focus Streak",
    )
    async def milestones(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        tz_name = await get_user_timezone(uid)

        snap = await focus_service.get_user_milestones(uid, tz_name=tz_name)
        today_mins = snap.today_focus_seconds // 60
        goal_pct = min(100.0, round((today_mins / max(1, snap.daily_goal_minutes)) * 100.0, 1))

        nxt = snap.next_milestone
        if nxt is not None:
            _, req_h, m_emoji, m_title = nxt
            pct = min(100.0, round((snap.total_hours / req_h) * 100.0, 1))
            filled = int(round(pct / 10.0))
            bar = "█" * filled + "░" * (10 - filled)
            next_txt = f"{m_emoji} **{m_title}**\n`[{bar}]` {snap.total_hours:.1f}h / {req_h}h ({pct:.1f}%)"
        else:
            next_txt = "💎 All Deep-Work Hour Milestones unlocked!"

        unlocked_set = set(snap.unlocked_badges)
        shelf = []
        for code, _, emoji, label in focus_service.DEEP_WORK_MILESTONES:
            mark = "✅" if code in unlocked_set else "🔒"
            shelf.append(f"{mark} {emoji} {label}")

        embed = discord.Embed(
            title=f"🏅 {t('focus_milestones_title', lang)}",
            description=(
                f"• **Lifetime Deep Work:** `{snap.total_hours:.2f} hours`\n"
                f"• **Continuous Focus Streak:** 🔥 `{snap.focus_streak_days} day(s)` "
                f"(Best: `{snap.longest_focus_streak}d`)\n"
                f"• **Today's Focus Goal:** `{today_mins}m / {snap.daily_goal_minutes}m` (`{goal_pct:.0f}%`)"
            ),
            color=0xF0B232,
        )
        embed.add_field(name="Next Milestone", value=next_txt, inline=False)
        embed.add_field(name="Badge Shelf", value="\n".join(shelf), inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ─────────────────────────────────────────────────────────────────────────
    # Background Session Loop (Upgraded with Profile Durations, Flow-Extend & Milestones)
    # ─────────────────────────────────────────────────────────────────────────

    @tasks.loop(seconds=15)
    async def session_loop(self) -> None:
        try:
            now = datetime.now(timezone.utc)
            due = await db.afetchall(
                """SELECT session_id FROM focus_sessions
                   WHERE status='active'
                     AND (phase_ends_at <= $1 OR notification_pending=TRUE)
                   LIMIT 100""",
                (now,),
            )
            if due:
                sem = asyncio.Semaphore(5)

                async def _run_one(sid: int) -> None:
                    async with sem:
                        await self._advance_or_notify(sid, now)

                await asyncio.gather(
                    *(_run_one(due_row["session_id"]) for due_row in due),
                    return_exceptions=True,
                )
        except Exception as exc:
            log.error("Unexpected error in focus session_loop: %s", exc, exc_info=True)

    @session_loop.before_loop
    async def before_session_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _advance_or_notify(self, session_id: int, now: datetime) -> None:
        changed_task: Optional[tuple[str, int, int]] = None  # (user_id, task_id, work_seconds)
        notice: Optional[tuple[str, str, str, int, bool]] = None  # (uid, key, task, dur, show_flow_btn)
        stopped_early = False
        try:
            async with db.acquire() as conn:
                async with conn.transaction():
                    row = await conn.fetchrow(
                        """SELECT fs.session_id, fs.user_id, fs.task_id, fs.phase,
                                  fs.phase_started_at, fs.phase_ends_at,
                                  fs.notification_pending,
                                  COALESCE(fs.work_minutes, 25) AS work_minutes,
                                  COALESCE(fs.break_minutes, 5) AS break_minutes,
                                  COALESCE(fs.extension_count, 0) AS extension_count,
                                  t.task, t.is_deleted, t.status AS task_status
                           FROM focus_sessions fs
                           JOIN tasks t ON t.task_id=fs.task_id
                           WHERE fs.session_id=$1 AND fs.status='active'
                           FOR UPDATE OF fs""",
                        session_id,
                    )
                    if row is None:
                        return

                    sess_work_m = int(row.get("work_minutes") or WORK_MINUTES)
                    sess_break_m = int(row.get("break_minutes") or BREAK_MINUTES)

                    if row.get("is_deleted") or row.get("task_status") in ("Completed", "Cancelled"):
                        await conn.execute(
                            """UPDATE focus_sessions
                               SET status='stopped', notification_pending=FALSE, updated_at=NOW()
                               WHERE session_id=$1""",
                            session_id,
                        )
                        stopped_early = True
                    elif row["phase_ends_at"] <= now:
                        next_phase = "break" if row["phase"] == "work" else "work"
                        duration = sess_break_m if next_phase == "break" else sess_work_m
                        work_elapsed = 0
                        if row["phase"] == "work":
                            sched_sec = max(
                                60,
                                int((row["phase_ends_at"] - row["phase_started_at"]).total_seconds()),
                            )
                            elapsed_seconds = _completed_work_seconds(
                                row["phase_started_at"],
                                row["phase_ends_at"],
                                now,
                                max_seconds=sched_sec,
                            )
                            if elapsed_seconds:
                                work_elapsed = int(elapsed_seconds)
                                await conn.execute(
                                    """UPDATE tasks
                                       SET actual_hours=COALESCE(actual_hours, 0)+$1
                                       WHERE task_id=$2""",
                                    elapsed_seconds / 3600, row["task_id"],
                                )
                                changed_task = (row["user_id"], row["task_id"], work_elapsed)
                        await conn.execute(
                            """UPDATE focus_sessions
                               SET phase=$1, phase_started_at=$2, phase_ends_at=$3,
                                   notification_pending=TRUE,
                                   completed_work_cycles=COALESCE(completed_work_cycles, 0) + $5,
                                   total_work_seconds=COALESCE(total_work_seconds, 0) + $6,
                                   updated_at=NOW()
                               WHERE session_id=$4""",
                            next_phase, now, now + timedelta(minutes=duration), session_id,
                            1 if work_elapsed > 0 else 0, work_elapsed,
                        )
                        notice_key = "focus_work_finished" if next_phase == "break" else "focus_break_finished"
                        can_extend = (
                            next_phase == "break"
                            and int(row.get("extension_count") or 0) < focus_service.MAX_FLOW_EXTENSIONS
                        )
                        notice = (row["user_id"], notice_key, row["task"], duration, can_extend)
                    elif row["notification_pending"]:
                        notice_key = "focus_work_finished" if row["phase"] == "break" else "focus_break_finished"
                        notice_duration = sess_break_m if row["phase"] == "break" else sess_work_m
                        can_extend = (
                            row["phase"] == "break"
                            and int(row.get("extension_count") or 0) < focus_service.MAX_FLOW_EXTENSIONS
                        )
                        notice = (row["user_id"], notice_key, row["task"], notice_duration, can_extend)

            milestone_extra = ""
            if changed_task:
                uid_done, tid_done, secs_done = changed_task
                try:
                    await db.alog_action(
                        uid_done,
                        "focus_work_completed",
                        str(tid_done),
                        f"seconds={secs_done}",
                    )
                except Exception:
                    pass
                try:
                    from gamification.rpg import award_exp, EXP_POMODORO
                    await award_exp(uid_done, EXP_POMODORO, reason="Pomodoro focus session completed")
                except Exception as exc:
                    log.warning("Could not award pomodoro EXP: %s", exc)
                try:
                    tz_name = await get_user_timezone(uid_done)
                    snap = await focus_service.record_focus_completion(uid_done, secs_done, tz_name=tz_name)
                    if snap.newly_unlocked:
                        lang_u = await get_user_lang(uid_done)
                        milestone_extra = "\n🏅 " + t(
                            "focus_milestone_unlocked", lang_u, badges=", ".join(snap.newly_unlocked)
                        )
                except Exception as exc:
                    log.debug("Could not record focus milestone completion: %s", exc)
                db.invalidate_stats(uid_done)
            if changed_task:
                db.query_cache.invalidate_tables(["focus_sessions", "tasks"])
            elif stopped_early or notice:
                db.query_cache.invalidate_table("focus_sessions")
            if notice:
                lang = await get_user_lang(notice[0])
                content = t(notice[1], lang, task=notice[2], minutes=notice[3]) + milestone_extra
                view = focus_views.FlowExtendView(session_id, notice[0]) if notice[4] else None
                await self._deliver_notice(session_id, notice[0], content, view=view)
        except Exception as exc:
            log.exception("Focus timer advance failed for session=%d: %s", session_id, exc)

    async def _deliver_notice(
        self,
        session_id: int,
        user_id: str,
        content: str,
        *,
        view: Optional[discord.ui.View] = None,
    ) -> None:
        try:
            user = self.bot.get_user(int(user_id))
            if user is None:
                user = await self.bot.fetch_user(int(user_id))
            if view is not None:
                await user.send(content, view=view)
            else:
                await user.send(content)
        except discord.Forbidden:
            log.warning("Cannot DM focus notification to user=%s session=%d; stopping AFK session", user_id, session_id)
            await self._stop_undeliverable_session(session_id)
        except discord.NotFound:
            log.warning("Focus notification recipient not found: user=%s session=%d; stopping session", user_id, session_id)
            await self._stop_undeliverable_session(session_id)
        except discord.HTTPException as exc:
            if exc.status in (429, 500, 502, 503, 504):
                log.warning("Transient Discord HTTP %s delivering focus notice session=%d; will retry", exc.status, session_id)
            else:
                log.warning("Focus notification failed for user=%s session=%d: %s", user_id, session_id, exc)
                await self._clear_pending_notice(session_id)
        except Exception:
            log.exception("Unexpected focus notification failure for session=%d", session_id)
        else:
            await self._clear_pending_notice(session_id)

    @staticmethod
    async def _stop_undeliverable_session(session_id: int) -> None:
        await db.aexecute(
            """UPDATE focus_sessions SET status='stopped', notification_pending=FALSE, updated_at=NOW()
               WHERE session_id=$1 AND status='active'""",
            (session_id,),
        )
        db.query_cache.invalidate_table("focus_sessions")

    @staticmethod
    async def _clear_pending_notice(session_id: int) -> None:
        await db.aexecute(
            """UPDATE focus_sessions SET notification_pending=FALSE, updated_at=NOW()
               WHERE session_id=$1 AND status='active'""",
            (session_id,),
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Feature 24: Co-Working Lobby Background Loop (+25% Co-op EXP Bonus)
    # ─────────────────────────────────────────────────────────────────────────

    @tasks.loop(seconds=15)
    async def lobby_loop(self) -> None:
        try:
            due_lobbies = await focus_service.get_due_active_lobbies()
            reward_sem = asyncio.Semaphore(5)
            edit_sem = asyncio.Semaphore(5)
            pending_edits: list[tuple[discord.abc.Messageable, Any]] = []

            for lobby in due_lobbies:
                if not lobby.members:
                    await focus_service.close_lobby(lobby.lobby_id)
                    continue
                res = await focus_service.advance_lobby_phase(lobby.lobby_id, lobby.phase)
                if res is None:
                    continue
                updated, completed_phase = res
                channel = self.bot.get_channel(int(updated.channel_id)) if updated.channel_id.isdigit() else None

                if completed_phase == "work":
                    exp_each = focus_service.coop_exp_for_round(len(updated.members))
                    work_sec = updated.work_minutes * 60
                    from gamification.rpg import award_exp

                    async def _reward_member(uid: str, _exp: int = exp_each, _sec: int = work_sec) -> None:
                        async with reward_sem:
                            try:
                                await award_exp(uid, _exp, reason="Co-Working Pomodoro Lobby round completed")
                            except Exception as exc:
                                log.debug("Could not award co-op lobby EXP to %s: %s", uid, exc)
                            try:
                                tz_name = await get_user_timezone(uid)
                                await focus_service.record_focus_completion(uid, _sec, tz_name=tz_name)
                            except Exception as exc:
                                log.debug("Could not record lobby milestone for %s: %s", uid, exc)

                    await asyncio.gather(
                        *(_reward_member(uid) for uid in updated.members),
                        return_exceptions=True,
                    )

                    if isinstance(channel, discord.abc.Messageable):
                        mentions = " ".join(f"<@{u}>" for u in updated.members)
                        bonus_note = " (+25% Co-op Bonus!)" if len(updated.members) >= 2 else ""
                        try:
                            await channel.send(
                                f"🎉 **Co-Working Round #{updated.current_round} Complete!** "
                                f"{mentions}\nEarned `+{exp_each} EXP` each{bonus_note} · "
                                f"☕ Enjoy your `{updated.break_minutes}m` shared break!"
                            )
                        except Exception:
                            pass
                elif isinstance(channel, discord.abc.Messageable):
                    mentions = " ".join(f"<@{u}>" for u in updated.members)
                    try:
                        await channel.send(
                            f"🍅 **Co-Working Round #{updated.current_round} Started!** "
                            f"{mentions} — `{updated.work_minutes}m` deep focus begins now!"
                        )
                    except Exception:
                        pass

                # Collect pinned lobby embed refreshes to run concurrently
                if isinstance(channel, discord.abc.Messageable) and updated.message_id and updated.message_id.isdigit():
                    pending_edits.append((channel, updated))

            if pending_edits:
                async def _edit_lobby_message(ch: discord.abc.Messageable, upd: Any) -> None:
                    async with edit_sem:
                        try:
                            msg = await ch.fetch_message(int(upd.message_id))
                            await msg.edit(
                                embed=focus_views.build_lobby_embed(upd),
                                view=focus_views.CoWorkingLobbyView(upd.lobby_id),
                            )
                        except Exception:
                            pass

                await asyncio.gather(
                    *(_edit_lobby_message(ch, upd) for ch, upd in pending_edits),
                    return_exceptions=True,
                )
        except Exception as exc:
            log.error("Unexpected error in focus lobby_loop: %s", exc, exc_info=True)

    @lobby_loop.before_loop
    async def before_lobby_loop(self) -> None:
        await self.bot.wait_until_ready()

    # ─────────────────────────────────────────────────────────────────────────
    # Virtual Focus Room: /focus voice & /focus chime
    # ─────────────────────────────────────────────────────────────────────────

    @voice.command(name="bind", description="ผูกห้อง Voice Channel เข้ากับระบบ Virtual Focus Room")
    @app_commands.describe(
        channel="Voice channel to bind as Virtual Focus Room",
        work_minutes="ระยะเวลาทำงานต่อรอบ (default: 25 นาที)",
        break_minutes="ระยะเวลาพักต่อรอบ (default: 5 นาที)",
    )
    async def voice_bind(
        self,
        interaction: discord.Interaction,
        channel: discord.VoiceChannel,
        work_minutes: Optional[int] = 25,
        break_minutes: Optional[int] = 5,
    ) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        if not interaction.guild:
            await interaction.response.send_message(t("proj_guild_only", lang), ephemeral=True)
            return

        perms = interaction.user.guild_permissions if isinstance(interaction.user, discord.Member) else None
        if not perms or not (perms.administrator or perms.manage_guild or perms.manage_channels):
            await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
            return

        wm = min(240, work_minutes) if work_minutes and work_minutes > 0 else 25
        bm = min(120, break_minutes) if break_minutes and break_minutes > 0 else 5
        guild_id = str(interaction.guild.id)
        cid = str(channel.id)

        await voice_service.bind_voice_room(guild_id, cid, uid, wm, bm)
        if self._bound_voice_channels is not None:
            self._bound_voice_channels.add(cid)
        self._last_room_status.pop(cid, None)
        await interaction.response.send_message(
            t("focus_voice_bound", lang, channel=channel.mention, work=wm, rest=bm),
            ephemeral=False,
        )

    @voice.command(name="unbind", description="ยกเลิกการผูกห้อง Voice Channel ออกจากระบบ Focus Room")
    @app_commands.describe(channel="Voice channel to unbind")
    async def voice_unbind(self, interaction: discord.Interaction, channel: discord.VoiceChannel) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        if not interaction.guild:
            await interaction.response.send_message(t("proj_guild_only", lang), ephemeral=True)
            return

        perms = interaction.user.guild_permissions if isinstance(interaction.user, discord.Member) else None
        if not perms or not (perms.administrator or perms.manage_guild or perms.manage_channels):
            await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
            return

        cid = str(channel.id)
        ok = await voice_service.unbind_voice_room(cid)
        if ok:
            if self._bound_voice_channels is not None:
                self._bound_voice_channels.discard(cid)
            self._last_room_status.pop(cid, None)
            await voice_service.update_voice_channel_status(channel, None)
            await interaction.response.send_message(
                t("focus_voice_unbound", lang, channel=channel.mention),
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                t("focus_voice_not_found", lang, channel=channel.mention),
                ephemeral=True,
            )

    @voice.command(name="status", description="ตรวจสอบสถานะรอบโฟกัสของห้อง Voice")
    @app_commands.describe(channel="Voice channel to inspect")
    async def voice_status(self, interaction: discord.Interaction, channel: discord.VoiceChannel) -> None:
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        cid = str(channel.id)

        room = await voice_service.get_voice_room(cid)
        if not room:
            await interaction.followup.send(
                t("focus_voice_not_found", lang, channel=channel.mention),
                ephemeral=True,
            )
            return

        phase_str = room["current_phase"]
        round_num = room["current_round"]
        ends_at = room.get("phase_ends_at")
        if isinstance(ends_at, str):
            try:
                ends_at = datetime.fromisoformat(ends_at)
            except ValueError:
                ends_at = None
        if isinstance(ends_at, datetime) and ends_at.tzinfo is None:
            ends_at = ends_at.replace(tzinfo=timezone.utc)
        rem_str = f"<t:{int(ends_at.timestamp())}:R>" if isinstance(ends_at, datetime) else "—"

        embed = discord.Embed(
            title=f"🎙️ Focus Room: {channel.name}",
            description=(
                f"• **Status:** `{phase_str.upper()}`\n"
                f"• **Round:** `Round {round_num}`\n"
                f"• **Work/Break:** `{room['work_minutes']}m / {room['break_minutes']}m`\n"
                f"• **Phase Ends:** {rem_str}\n"
                f"• **Members in Room:** `{len([m for m in channel.members if not m.bot])} คน`"
            ),
            color=0x57F287 if phase_str == "work" else (0xFEE75C if phase_str == "break" else 0x5865F2),
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @chime.command(name="toggle", description="เปิดหรือปิดเสียงระฆังสมาธิ (Focus Chimes) ส่วนตัว")
    async def chime_toggle(self, interaction: discord.Interaction) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        new_val = await voice_service.toggle_user_chime(uid)
        msg_key = "focus_chime_enabled" if new_val else "focus_chime_disabled"
        await interaction.response.send_message(t(msg_key, lang), ephemeral=True)

    # ─────────────────────────────────────────────────────────────────────────
    # Voice State Event Listener & Background Room Loop
    # ─────────────────────────────────────────────────────────────────────────

    async def _send_voice_afk_prompt(self, member: discord.Member, channel_name: str) -> None:
        try:
            uid = str(member.id)
            guard_on, _ = await focus_service.get_guard_settings(uid)
            if not guard_on:
                return
            lang = await get_user_lang(uid)
            await ensure_user(uid, lang)
            view = focus_views.DistractionPromptView(uid, source="voice_afk")
            await member.send(
                t("focus_voice_afk_dm", lang, channel=channel_name),
                view=view,
            )
        except Exception:
            pass

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Auto-start Focus Room on join, auto-reset & stop ambient when empty, trigger Voice AFK Guard."""
        if self.bot.user and member.id == self.bot.user.id and after.channel is None:
            try:
                await voice_service.stop_ambient_stream(member.guild, disconnect=False)
            except Exception as exc:
                log.debug("Failed stopping ambient stream after bot voice disconnect: %s", exc)
            return

        if member.bot:
            return

        try:
            now = datetime.now(timezone.utc)
            # Check channel joined
            if after.channel and after.channel != before.channel:
                cid = str(after.channel.id)
                if self._bound_voice_channels is None or cid in self._bound_voice_channels:
                    room = await voice_service.get_voice_room(cid)
                    if room and room["current_phase"] == "idle":
                        wm = room["work_minutes"]
                        ends_at = now + timedelta(minutes=wm)
                        started = await voice_service.start_room_from_idle(cid, ends_at)
                        if started:
                            await self._update_room_status_if_changed(
                                after.channel, f"🍅 Focus Round 1 (เหลืออีก {wm} นาที)"
                            )
                            if room.get("chime_enabled", True):
                                self._spawn_bg(voice_service.play_chime_in_voice(after.channel, "work"))

            # Check channel left
            if before.channel and before.channel != after.channel:
                cid = str(before.channel.id)
                non_bot_count = len([m for m in before.channel.members if not m.bot])

                # Auto-disconnect ambient soundscape when last human leaves
                ambient_state = voice_service.get_active_ambient_state(member.guild.id)
                if ambient_state and ambient_state.channel_id == before.channel.id and non_bot_count == 0:
                    self._spawn_bg(voice_service.stop_ambient_stream(member.guild, disconnect=True))

                if self._bound_voice_channels is None or cid in self._bound_voice_channels:
                    room = await voice_service.get_voice_room(cid)
                    if room:
                        # Feature 27: Voice AFK Guard when leaving mid-work phase
                        if room.get("current_phase") == "work":
                            self._spawn_bg(self._send_voice_afk_prompt(member, before.channel.name))
                        if non_bot_count == 0:
                            await voice_service.reset_room_to_idle(cid)
                            await self._update_room_status_if_changed(before.channel, None)
        except Exception as exc:
            log.error("Error in FocusCog.on_voice_state_update: %s", exc, exc_info=True)

    @tasks.loop(seconds=20)
    async def voice_room_loop(self) -> None:
        """Periodic loop to advance active Focus Room phases and update channel statuses."""
        try:
            voice_service.sweep_orphaned_ambient_streams(self.bot)
        except Exception as exc:
            log.debug("sweep_orphaned_ambient_streams failed: %s", exc)
        try:
            now = datetime.now(timezone.utc)
            rooms = await voice_service.get_all_active_voice_rooms()
            self._bound_voice_channels = {
                str(r.get("channel_id") or "").strip()
                for r in (rooms or [])
                if str(r.get("channel_id") or "").strip()
            }
            for stale_cid in list(self._last_room_status.keys()):
                if stale_cid not in self._bound_voice_channels:
                    self._last_room_status.pop(stale_cid, None)
        except Exception as exc:
            log.error("Unexpected error fetching active voice rooms: %s", exc, exc_info=True)
            return

        room_sem = asyncio.Semaphore(5)

        async def _advance_room(r: dict) -> None:
            async with room_sem:
                try:
                    cid = str(r.get("channel_id") or "").strip()
                    phase = r.get("current_phase")
                    if phase == "idle" or not cid.isdigit():
                        return

                    channel = self.bot.get_channel(int(cid))
                    if not isinstance(channel, discord.VoiceChannel):
                        return

                    non_bot_count = len([m for m in channel.members if not m.bot])
                    if non_bot_count == 0:
                        await voice_service.reset_room_to_idle(cid)
                        await self._update_room_status_if_changed(channel, None)
                        return

                    ends_at = r.get("phase_ends_at")
                    if not ends_at:
                        return
                    if isinstance(ends_at, str):
                        ends_at = datetime.fromisoformat(ends_at)
                    if ends_at.tzinfo is None:
                        ends_at = ends_at.replace(tzinfo=timezone.utc)

                    if ends_at <= now:
                        if phase == "work":
                            bm = r["break_minutes"]
                            next_ends = now + timedelta(minutes=bm)
                            advanced = await voice_service.update_room_phase(
                                cid, "break", r["current_round"], next_ends, expected_phase="work"
                            )
                            if not advanced:
                                return
                            await self._update_room_status_if_changed(channel, f"☕ Break Time ({bm} นาที)")
                            if r.get("chime_enabled", True):
                                self._spawn_bg(voice_service.play_chime_in_voice(channel, "break"))
                        else:
                            next_round = r["current_round"] + 1
                            wm = r["work_minutes"]
                            next_ends = now + timedelta(minutes=wm)
                            advanced = await voice_service.update_room_phase(
                                cid, "work", next_round, next_ends, expected_phase=phase
                            )
                            if not advanced:
                                return
                            await self._update_room_status_if_changed(
                                channel, f"🍅 Focus Round {next_round} (เหลืออีก {wm} นาที)"
                            )
                            if r.get("chime_enabled", True):
                                self._spawn_bg(voice_service.play_chime_in_voice(channel, "work"))
                    else:
                        rem_mins = max(1, int((ends_at - now).total_seconds() // 60))
                        if phase == "work":
                            status_str = f"🍅 Focus Round {r['current_round']} (เหลืออีก {rem_mins} นาที)"
                        else:
                            status_str = f"☕ Break Time (เหลืออีก {rem_mins} นาที)"
                        await self._update_room_status_if_changed(channel, status_str)
                except Exception as room_exc:
                    log.error("Error advancing voice focus room %s: %s", r.get("channel_id"), room_exc, exc_info=True)

        if rooms:
            await asyncio.gather(*(_advance_room(r) for r in rooms), return_exceptions=True)

    @voice_room_loop.before_loop
    async def before_voice_room_loop(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(FocusCog(bot))
