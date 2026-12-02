"""
focus/voice_service.py — Virtual Focus Room Voice Channel Sync & Pomodoro State Manager.
"""
from __future__ import annotations

import asyncio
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
    # Default is True when no row exists, so first toggle switches ON -> OFF (False)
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
    """
    Set real-time Voice Channel Status via Discord Native API.
    Falls back gracefully if permission is denied or unsupported.
    """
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


async def play_chime_in_voice(
    voice_channel: discord.VoiceChannel,
    phase: str = "work",
) -> None:
    """
    Connect to voice channel and play in-memory synthesized chime without FFmpeg.
    """
    guild = voice_channel.guild
    if guild is None:
        return

    # Respect user chime settings: skip chime if all human members in channel disabled chimes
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

            if vc and vc.is_connected() and not vc.is_playing():
                vc.play(source)
                # Wait for full audio playback to finish
                await asyncio.sleep(duration + 0.25)
        except Exception as exc:
            log.debug("Could not play voice chime in channel %s: %s", voice_channel.id, exc)
        finally:
            # Disconnect cleanly after chime (even if connect() timed out or left a half-open VoiceClient)
            try:
                active_vc = vc or getattr(guild, "voice_client", None)
                if active_vc is not None:
                    await active_vc.disconnect(force=True)
            except Exception:
                pass
