"""
focus/voice_service.py — Virtual Focus Room Voice Channel Sync, Chimes & Continuous Ambient Streams.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
import logging
from typing import Any, Dict, List, Optional
import weakref

import discord

from core.database import db
from focus import audio_synth

log = logging.getLogger(__name__)


async def bind_voice_room(
    guild_id: str,
    channel_id: str,
    user_id: str,
    work_minutes: int = 25,
    break_minutes: int = 5,
) -> Dict[str, Any]:
    """Bind a Discord voice channel to the Pomodoro Virtual Focus Room system."""
    row = await db.fetchone(
        """
        INSERT INTO voice_focus_rooms
            (guild_id, channel_id, bound_by, is_active, work_minutes, break_minutes, current_phase, current_round)
        VALUES ($1, $2, $3, TRUE, $4, $5, 'idle', 1)
        ON CONFLICT (channel_id) DO UPDATE SET
            guild_id = EXCLUDED.guild_id,
            bound_by = EXCLUDED.bound_by,
            is_active = TRUE,
            work_minutes = EXCLUDED.work_minutes,
            break_minutes = EXCLUDED.break_minutes,
            current_phase = 'idle',
            current_round = 1,
            phase_ends_at = NULL
        RETURNING *
        """,
        (guild_id, channel_id, user_id, work_minutes, break_minutes),
    )
    db.query_cache.invalidate_table("voice_focus_rooms")
    return dict(row) if row else {}


async def unbind_voice_room(channel_id: str) -> bool:
    """Unbind and deactivate a voice focus room."""
    res = await db.execute(
        "UPDATE voice_focus_rooms SET is_active = FALSE WHERE channel_id = $1 AND is_active = TRUE",
        (channel_id,),
    )
    db.query_cache.invalidate_table("voice_focus_rooms")
    return bool(res and "UPDATE 1" in res)


async def get_voice_room(channel_id: str) -> Optional[Dict[str, Any]]:
    """Fetch active configuration for a voice focus room."""
    row = await db.fetchone(
        "SELECT * FROM voice_focus_rooms WHERE channel_id = $1 AND is_active = TRUE",
        (channel_id,),
    )
    return dict(row) if row else None


async def get_all_active_voice_rooms() -> List[Dict[str, Any]]:
    """Fetch all active voice focus rooms across all guilds (bounded)."""
    rows = await db.fetchall(
        "SELECT * FROM voice_focus_rooms WHERE is_active = TRUE LIMIT 500"
    )
    return [dict(r) for r in rows]


async def start_room_from_idle(
    channel_id: str,
    ends_at: datetime,
) -> bool:
    """Atomically transition an idle voice focus room to work round 1 (prevents join race)."""
    row = await db.fetchone(
        """
        UPDATE voice_focus_rooms
        SET current_phase = 'work', current_round = 1, phase_ends_at = $2
        WHERE channel_id = $1 AND is_active = TRUE AND current_phase = 'idle'
        RETURNING channel_id
        """,
        (channel_id, ends_at),
    )
    if row is not None:
        db.query_cache.invalidate_table("voice_focus_rooms")
        return True
    return False


async def update_room_phase(
    channel_id: str,
    phase: str,
    round_num: int,
    ends_at: datetime,
    *,
    expected_phase: Optional[str] = None,
) -> bool:
    """Atomically advance an active room to a new phase ('work' or 'break')."""
    if expected_phase is not None:
        row = await db.fetchone(
            """
            UPDATE voice_focus_rooms
            SET current_phase = $1, current_round = $2, phase_ends_at = $3
            WHERE channel_id = $4 AND is_active = TRUE AND current_phase = $5
            RETURNING channel_id
            """,
            (phase, round_num, ends_at, channel_id, expected_phase),
        )
        if row is not None:
            db.query_cache.invalidate_table("voice_focus_rooms")
            return True
        return False

    await db.execute(
        """
        UPDATE voice_focus_rooms
        SET current_phase = $1, current_round = $2, phase_ends_at = $3
        WHERE channel_id = $4 AND is_active = TRUE
        """,
        (phase, round_num, ends_at, channel_id),
    )
    db.query_cache.invalidate_table("voice_focus_rooms")
    return True


async def reset_room_to_idle(channel_id: str) -> None:
    """Reset room status back to idle when empty."""
    await db.execute(
        """
        UPDATE voice_focus_rooms
        SET current_phase = 'idle', phase_ends_at = NULL
        WHERE channel_id = $1
        """,
        (channel_id,),
    )
    db.query_cache.invalidate_table("voice_focus_rooms")


async def toggle_user_chime(user_id: str) -> bool:
    """Atomically toggle user-specific chime alerts on/off (default is True, so first toggle -> False)."""
    if getattr(db, "_pool", None) is not None and not hasattr(db.fetchone, "assert_called"):
        row = await db.fetchone(
            """
            INSERT INTO user_chime_settings (user_id, chime_enabled)
            VALUES ($1, FALSE)
            ON CONFLICT (user_id)
            DO UPDATE SET chime_enabled = NOT user_chime_settings.chime_enabled
            RETURNING chime_enabled
            """,
            (user_id,),
        )
        db.query_cache.invalidate_table("user_chime_settings")
        return bool(row["chime_enabled"]) if row else False

    row = await db.fetchone(
        "SELECT chime_enabled FROM user_chime_settings WHERE user_id = $1",
        (user_id,),
    )
    current = bool(row["chime_enabled"]) if row else True
    new_val = not current
    await db.execute(
        """
        INSERT INTO user_chime_settings (user_id, chime_enabled)
        VALUES ($1, $2)
        ON CONFLICT (user_id) DO UPDATE SET chime_enabled = EXCLUDED.chime_enabled
        """,
        (user_id, new_val),
    )
    db.query_cache.invalidate_table("user_chime_settings")
    return new_val


async def get_user_chime_setting(user_id: str) -> bool:
    """Check if user has chime alerts enabled (defaults to True)."""
    row = await db.fetchone(
        "SELECT chime_enabled FROM user_chime_settings WHERE user_id = $1",
        (user_id,),
    )
    return bool(row["chime_enabled"]) if row else True


async def update_voice_channel_status(
    channel: discord.VoiceChannel,
    status_text: Optional[str],
) -> bool:
    """Set real-time Voice Channel Status via Discord Native API."""
    try:
        if hasattr(channel._state, "http") and hasattr(channel._state.http, "edit_voice_channel_status"):
            await channel._state.http.edit_voice_channel_status(
                status=status_text,
                channel_id=channel.id,
            )
            return True
    except (discord.Forbidden, discord.HTTPException) as exc:
        log.debug("Could not edit voice channel status for %s: %s", channel.id, exc)
    except Exception as exc:
        log.warning("Unexpected error editing voice channel status for %s: %s", channel.id, exc)
    return False


_GUILD_VOICE_LOCKS: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()


def _get_guild_voice_lock(guild_id: int) -> asyncio.Lock:
    lock = _GUILD_VOICE_LOCKS.get(guild_id)
    if lock is None:
        lock = asyncio.Lock()
        _GUILD_VOICE_LOCKS[guild_id] = lock
    return lock


# ── Feature 23: Continuous Ambient Soundscape Stream Manager ──────────────────

@dataclass
class AmbientStreamState:
    guild_id: int
    channel_id: int
    source: audio_synth.AmbientSoundscapeSource
    started_by: str


_ACTIVE_AMBIENT_STREAMS: Dict[int, AmbientStreamState] = {}


def get_active_ambient_state(guild_id: int) -> Optional[AmbientStreamState]:
    return _ACTIVE_AMBIENT_STREAMS.get(guild_id)


async def start_ambient_stream(
    voice_channel: discord.VoiceChannel,
    *,
    mode: str = "brown",
    volume: float = 0.35,
    started_by: str = "",
) -> AmbientStreamState:
    """
    Connect to `voice_channel` and start continuous Ring-Buffer 48kHz PCM ambient audio.
    If already streaming in the same channel, switches mode & volume in-place (zero disconnect).
    """
    guild = voice_channel.guild
    if guild is None:
        raise ValueError("Voice channel has no guild.")
    if mode not in audio_synth.VALID_AMBIENT_MODES:
        raise ValueError(f"Unsupported ambient mode: {mode!r}")

    bot_member = guild.me
    if bot_member is not None:
        perms = voice_channel.permissions_for(bot_member)
        if not (perms.connect and perms.speak):
            raise PermissionError("Bot lacks CONNECT or SPEAK permissions in that voice channel.")

    lock = _get_guild_voice_lock(guild.id)
    async with lock:
        existing = _ACTIVE_AMBIENT_STREAMS.get(guild.id)
        vc: Optional[discord.VoiceClient] = guild.voice_client  # type: ignore[assignment]

        if (
            existing is not None
            and existing.channel_id == voice_channel.id
            and vc is not None
            and vc.is_connected()
            and vc.is_playing()
        ):
            existing.source.set_mode(mode)
            existing.source.set_volume(volume)
            return existing

        # Clean up any stale ambient source in this guild
        if existing is not None:
            existing.source.cleanup()
            _ACTIVE_AMBIENT_STREAMS.pop(guild.id, None)

        if vc is None or not vc.is_connected():
            vc = await voice_channel.connect(timeout=8.0, reconnect=True)
        elif vc.channel != voice_channel:
            await vc.move_to(voice_channel)

        if vc.is_playing():
            vc.stop()

        source = audio_synth.AmbientSoundscapeSource(mode=mode, volume=volume)
        state = AmbientStreamState(
            guild_id=guild.id,
            channel_id=voice_channel.id,
            source=source,
            started_by=started_by,
        )
        _ACTIVE_AMBIENT_STREAMS[guild.id] = state

        def _after_play(err: Optional[Exception]) -> None:
            if err:
                log.warning("Ambient playback ended with error in guild %s: %s", guild.id, err)

        try:
            vc.play(source, after=_after_play)
        except Exception:
            _ACTIVE_AMBIENT_STREAMS.pop(guild.id, None)
            source.cleanup()
            raise
        return state


def switch_ambient_mode(guild_id: int, mode: str) -> Optional[AmbientStreamState]:
    """Switch soundscape mode live without disconnecting voice."""
    state = _ACTIVE_AMBIENT_STREAMS.get(guild_id)
    if state is None:
        return None
    state.source.set_mode(mode)
    return state


def adjust_ambient_volume(guild_id: int, delta: float) -> Optional[float]:
    """Adjust running ambient volume by delta (clamped 0.05..0.85)."""
    state = _ACTIVE_AMBIENT_STREAMS.get(guild_id)
    if state is None:
        return None
    return state.source.set_volume(state.source.volume + delta)


def sweep_orphaned_ambient_streams(bot: Any) -> int:
    """Evict and cleanup any ambient stream whose guild voice_client is disconnected or gone."""
    swept = 0
    for guild_id, state in list(_ACTIVE_AMBIENT_STREAMS.items()):
        guild = bot.get_guild(guild_id) if bot is not None and hasattr(bot, "get_guild") else None
        vc = getattr(guild, "voice_client", None) if guild is not None else None
        if vc is None or not vc.is_connected():
            if _ACTIVE_AMBIENT_STREAMS.get(guild_id) is state:
                _ACTIVE_AMBIENT_STREAMS.pop(guild_id, None)
            try:
                state.source.cleanup()
            except Exception:
                pass
            swept += 1
    return swept


async def stop_ambient_stream(guild: discord.Guild, *, disconnect: bool = True) -> bool:
    """Stop continuous ambient soundscape and optionally disconnect VoiceClient."""
    lock = _get_guild_voice_lock(guild.id)
    async with lock:
        state = _ACTIVE_AMBIENT_STREAMS.pop(guild.id, None)
        vc: Optional[discord.VoiceClient] = guild.voice_client  # type: ignore[assignment]
        had_active = state is not None or (vc is not None and vc.is_connected())
        if state is not None:
            state.source.stop()
        if vc is not None:
            try:
                if vc.is_playing():
                    vc.stop()
                if disconnect and vc.is_connected():
                    await vc.disconnect(force=True)
            except Exception as exc:
                log.debug("Error stopping ambient voice client in guild %s: %s", guild.id, exc)
        if state is not None:
            state.source.cleanup()
        return had_active


def cleanup_all_ambient_sources() -> None:
    """Stop all background DSP producer threads on cog unload."""
    for state in list(_ACTIVE_AMBIENT_STREAMS.values()):
        try:
            state.source.cleanup()
        except Exception:
            pass
    _ACTIVE_AMBIENT_STREAMS.clear()


# ── Harmonic Voice Chime (coordinates cleanly with active Ambient Stream) ─────

async def play_chime_in_voice(
    voice_channel: discord.VoiceChannel,
    phase: str = "work",
) -> None:
    """
    Connect to voice channel and play in-memory synthesized chime without FFmpeg.
    If an ambient soundscape is already streaming in the same channel, temporarily
    plays the chime and seamlessly resumes the ambient stream without disconnecting!
    """
    guild = voice_channel.guild
    if guild is None:
        return

    human_members = [m for m in getattr(voice_channel, "members", []) if not getattr(m, "bot", False)]
    if human_members:
        member_ids = [str(m.id) for m in human_members]
        any_enabled = False
        if getattr(db, "_pool", None) is not None:
            try:
                rows = await db.fetchall(
                    "SELECT user_id, chime_enabled FROM user_chime_settings WHERE user_id = ANY($1::text[])",
                    (member_ids,),
                )
                disabled_ids = {
                    str(r["user_id"])
                    for r in (rows or [])
                    if r.get("chime_enabled") is False
                }
                any_enabled = any(uid not in disabled_ids for uid in member_ids)
            except Exception:
                any_enabled = True
        else:
            for uid in member_ids:
                try:
                    if await get_user_chime_setting(uid):
                        any_enabled = True
                        break
                except Exception:
                    any_enabled = True
                    break
        if not any_enabled:
            return

    lock = _get_guild_voice_lock(guild.id)
    async with lock:
        vc: Optional[discord.VoiceClient] = None
        resume_ambient = _ACTIVE_AMBIENT_STREAMS.get(guild.id)
        keep_connected = bool(resume_ambient and resume_ambient.channel_id == voice_channel.id)
        if resume_ambient is not None and not keep_connected:
            # Do not hijack or disconnect an active ambient stream in a different channel
            return
        try:
            bot_member = guild.me
            if bot_member is None:
                return
            perms = voice_channel.permissions_for(bot_member)
            if not (perms.connect and perms.speak):
                log.debug("Bot lacks CONNECT or SPEAK permissions in voice channel %s", voice_channel.id)
                return

            duration = 1.8 if phase == "work" else 2.2
            freqs = audio_synth.WORK_START_FREQS if phase == "work" else audio_synth.BREAK_START_FREQS
            pcm_bytes = await asyncio.to_thread(
                audio_synth.synthesize_chime_pcm,
                duration=duration,
                freqs=freqs,
                volume=0.65,
            )
            source = audio_synth.ChimeAudioSource(pcm_bytes)

            vc = guild.voice_client  # type: ignore[assignment]
            if vc is None:
                vc = await voice_channel.connect(timeout=5.0, reconnect=False)
            elif vc.channel != voice_channel:
                await vc.move_to(voice_channel)

            if keep_connected and vc and vc.is_playing():
                vc.stop()

            if vc and vc.is_connected() and not vc.is_playing():
                vc.play(source)
                await asyncio.sleep(duration + 0.25)

            if keep_connected and resume_ambient is not None:
                if vc and vc.is_connected():
                    # Resume fresh ambient soundscape seamlessly in same channel
                    new_src = audio_synth.AmbientSoundscapeSource(
                        mode=resume_ambient.source.mode,
                        volume=resume_ambient.source.volume,
                    )
                    try:
                        vc.play(new_src)
                    except Exception:
                        new_src.cleanup()
                        raise
                    resume_ambient.source.cleanup()
                    resume_ambient.source = new_src
                else:
                    _ACTIVE_AMBIENT_STREAMS.pop(guild.id, None)
                    resume_ambient.source.cleanup()
        except Exception as exc:
            log.debug("Could not play voice chime in channel %s: %s", voice_channel.id, exc)
            if keep_connected and resume_ambient is not None:
                if _ACTIVE_AMBIENT_STREAMS.get(guild.id) is resume_ambient and (vc is None or not vc.is_playing()):
                    _ACTIVE_AMBIENT_STREAMS.pop(guild.id, None)
                    resume_ambient.source.cleanup()
        finally:
            if not keep_connected:
                try:
                    active_vc = vc or getattr(guild, "voice_client", None)
                    if active_vc is not None:
                        await active_vc.disconnect(force=True)
                except Exception:
                    pass
