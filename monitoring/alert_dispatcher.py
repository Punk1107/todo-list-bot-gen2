"""
monitoring/alert_dispatcher.py — Send error & health alerts to an Admin Discord channel.

Usage:
    from monitoring.alert_dispatcher import AlertDispatcher
    dispatcher = AlertDispatcher(bot, channel_id=1234567890)
    await dispatcher.start()

    # In on_app_command_error:
    await dispatcher.dispatch_error(exc, level=logging.ERROR, command="task add", user_id="123")

    # After health check:
    await dispatcher.dispatch_health_alert(snapshot)

Design:
  - Fully non-blocking: uses asyncio.Queue + consumer task.
  - Rate-limiting: same error type cannot trigger an alert more than once per
    ALERT_RATE_LIMIT_SEC (default 300 = 5 min), preventing spam.
  - Gracefully skips sending if channel is not found or not configured.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import logging
import time
from typing import Optional

import discord

from monitoring.health_monitor import HealthSnapshot

log = logging.getLogger(__name__)


class AlertDispatcher:
    """
    Queue-based alert dispatcher.
    All sends happen on a background consumer task — callers never block.
    """

    def __init__(
        self,
        bot: discord.Client,
        channel_id: Optional[int],
        rate_limit_sec: int = 300,
    ) -> None:
        self._bot            = bot
        self._default_channel_id = channel_id
        self._rate_limit_sec = rate_limit_sec
        # Queue contains tuples of (target_channel_id, embed)
        self._queue: asyncio.Queue[tuple[int, discord.Embed]] = asyncio.Queue(maxsize=100)
        self._last_alert: OrderedDict[str, float] = OrderedDict()   # error_type:guild_id → monotonic last sent time
        self._last_alert_max: int = 500
        self._task: Optional[asyncio.Task] = None
        self._stopped: bool = False
        self._guild_channels: OrderedDict[str, int] = OrderedDict()  # bounded LRU: guild_id -> channel_id
        self._guild_channels_max: int = 2000
        self._guild_rate_limits: OrderedDict[str, int] = OrderedDict()  # bounded LRU: guild_id -> cooldown sec
        self._missing_guild_channels: OrderedDict[str, float] = OrderedDict()  # guild_id -> monotonic expiry
        self._guild_mon_enabled: OrderedDict[str, tuple[bool, float]] = OrderedDict()  # guild_id -> (enabled, expiry)
        self._negative_cache_ttl: float = 60.0

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def _ensure_consumer_started(self) -> None:
        if self._stopped:
            return
        if self._task is None or self._task.done():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._task = loop.create_task(self._consumer(), name="alert_dispatcher")

    async def start(self) -> None:
        """Start the background sender task."""
        self._stopped = False
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._consumer(), name="alert_dispatcher")
            log.info("AlertDispatcher consumer started")

    def update_guild_channel(self, guild_id: str, channel_id: int) -> None:
        """Hot-update a specific guild's alert channel."""
        self._missing_guild_channels.pop(guild_id, None)
        self._guild_channels[guild_id] = channel_id
        self._guild_channels.move_to_end(guild_id)
        while len(self._guild_channels) > self._guild_channels_max:
            self._guild_channels.popitem(last=False)
        log.info("AlertDispatcher: guild %s channel updated to %s", guild_id, channel_id)
        self._ensure_consumer_started()

    def update_guild_rate_limit(self, guild_id: str, rate_limit_sec: int) -> None:
        """Hot-update a specific guild's error alert cooldown without mutating other guilds."""
        clamped = max(30, min(3600, int(rate_limit_sec)))
        self._guild_rate_limits[guild_id] = clamped
        self._guild_rate_limits.move_to_end(guild_id)
        while len(self._guild_rate_limits) > self._guild_channels_max:
            self._guild_rate_limits.popitem(last=False)
        log.info("AlertDispatcher: guild %s rate limit updated to %ds", guild_id, clamped)

    def get_rate_limit_for_guild(self, guild_id: str) -> int:
        if guild_id in self._guild_rate_limits:
            self._guild_rate_limits.move_to_end(guild_id)
            return self._guild_rate_limits[guild_id]
        return self._rate_limit_sec

    def update_channel(self, channel_id: int) -> None:
        """Hot-update the fallback/default alert channel."""
        self._default_channel_id = channel_id
        log.info("AlertDispatcher: default channel updated to %s", channel_id)
        self._ensure_consumer_started()

    def stop(self) -> None:
        self._stopped = True
        if self._task and not self._task.done():
            self._task.cancel()

    # ── Channel Resolution ───────────────────────────────────────────────────

    async def get_channel_for_guild(self, guild_id: str) -> Optional[int]:
        """Find the configured channel for a guild, from memory, Supabase, or default."""
        if guild_id in self._guild_channels:
            self._guild_channels.move_to_end(guild_id)
            return self._guild_channels[guild_id]

        now = time.monotonic()
        neg_exp = self._missing_guild_channels.get(guild_id)
        if neg_exp is not None:
            if now < neg_exp:
                self._missing_guild_channels.move_to_end(guild_id)
                return self._default_channel_id
            self._missing_guild_channels.pop(guild_id, None)

        if guild_id and guild_id != "DM":
            try:
                from core.database import db
                ch_val = await db.get_guild_setting(guild_id, "admin_log_channel_id")
                if ch_val:
                    cid = int(ch_val)
                    self._guild_channels[guild_id] = cid
                    self._guild_channels.move_to_end(guild_id)
                    while len(self._guild_channels) > self._guild_channels_max:
                        self._guild_channels.popitem(last=False)
                    return cid
                # Short-TTL negative cache so unconfigured guilds don't hammer DB on error storms
                self._missing_guild_channels[guild_id] = now + self._negative_cache_ttl
                self._missing_guild_channels.move_to_end(guild_id)
                while len(self._missing_guild_channels) > self._guild_channels_max:
                    self._missing_guild_channels.popitem(last=False)
            except Exception as exc:
                log.debug("AlertDispatcher: DB channel lookup failed for guild %s: %s", guild_id, exc)

        return self._default_channel_id

    # ── Public dispatch API ──────────────────────────────────────────────────

    async def dispatch_error(
        self,
        error: BaseException,
        *,
        level: int = logging.ERROR,
        command: str = "-",
        user_id: str = "-",
        guild_id: str = "-",
    ) -> None:
        """
        Enqueue an error alert embed for the specific guild's admin channel.
        Rate-limited: same error type per guild skipped within self._rate_limit_sec.
        Reserves the rate-limit slot before any await so concurrent error bursts cannot storm.
        """
        error_type = type(error).__name__
        rate_key = f"{error_type}:{guild_id}"
        now = time.monotonic()
        effective_limit = self.get_rate_limit_for_guild(guild_id)

        # Rate limit check + synchronous reservation BEFORE any await
        last_ts = self._last_alert.get(rate_key)
        if last_ts is not None and (now - last_ts) < effective_limit:
            log.debug("AlertDispatcher: rate-limiting alert for %s in guild %s", error_type, guild_id)
            return

        # Prune expired + LRU-evict excess rate-limit keys to bound memory strictly
        if len(self._last_alert) >= self._last_alert_max:
            cutoff = now - max(self._rate_limit_sec, effective_limit)
            for k in [k for k, v in self._last_alert.items() if v < cutoff]:
                self._last_alert.pop(k, None)
            while len(self._last_alert) >= self._last_alert_max:
                self._last_alert.popitem(last=False)

        self._last_alert[rate_key] = now
        self._last_alert.move_to_end(rate_key)

        is_db_outage_err = isinstance(error, (OSError, TimeoutError, asyncio.TimeoutError, ConnectionError)) or (
            "postgres" in type(error).__module__.lower() or "asyncpg" in type(error).__module__.lower()
        )

        if guild_id and guild_id != "DM" and guild_id != "-":
            cached_mon = self._guild_mon_enabled.get(guild_id)
            if cached_mon is not None and now < cached_mon[1]:
                self._guild_mon_enabled.move_to_end(guild_id)
                if not cached_mon[0]:
                    return
            elif not is_db_outage_err:
                try:
                    from core.database import db
                    mon_enabled = await db.get_guild_setting(guild_id, "monitoring_enabled")
                    enabled_bool = not (isinstance(mon_enabled, str) and mon_enabled.strip().lower() == "false")
                    self._guild_mon_enabled[guild_id] = (enabled_bool, now + self._negative_cache_ttl)
                    self._guild_mon_enabled.move_to_end(guild_id)
                    while len(self._guild_mon_enabled) > self._guild_channels_max:
                        self._guild_mon_enabled.popitem(last=False)
                    if not enabled_bool:
                        return
                except Exception:
                    pass

        if is_db_outage_err:
            target_ch_id = self._guild_channels.get(guild_id) or self._default_channel_id
        else:
            target_ch_id = await self.get_channel_for_guild(guild_id)
        if not target_ch_id:
            return

        is_operator_channel = (
            self._default_channel_id is not None and target_ch_id == self._default_channel_id
        )
        embed = self._build_error_embed(
            error, level=level, command=command,
            user_id=user_id, guild_id=guild_id,
            include_traceback=is_operator_channel,
        )
        await self._enqueue(target_ch_id, embed)


    async def dispatch_health_alert(self, snapshot: HealthSnapshot) -> None:
        """
        Enqueue a health degradation alert to the default/global admin channel.
        Only fires when DB is unreachable or memory is critically high.
        """
        target_ch_id = self._default_channel_id
        if not target_ch_id:
            # Never leak host-wide health metrics into a tenant guild's admin log channel
            return

        if snapshot.is_healthy:
            return   # No alert needed

        rate_key = "health_alert:global"
        now = time.monotonic()
        last_ts = self._last_alert.get(rate_key)
        if last_ts is not None and (now - last_ts) < self._rate_limit_sec:
            return

        self._last_alert[rate_key] = now
        self._last_alert.move_to_end(rate_key)
        while len(self._last_alert) > self._last_alert_max:
            self._last_alert.popitem(last=False)
        embed = self._build_health_alert_embed(snapshot)
        await self._enqueue(target_ch_id, embed)

    # ── Internal helpers ─────────────────────────────────────────────────────

    async def _enqueue(self, channel_id: int, embed: discord.Embed) -> None:
        try:
            self._queue.put_nowait((channel_id, embed))
        except asyncio.QueueFull:
            log.warning("AlertDispatcher: queue full — dropping alert embed")

    def _evict_dead_channel(self, channel_id: int) -> None:
        now = time.monotonic()
        if self._default_channel_id == channel_id:
            self._default_channel_id = None
        dead_guilds = [gid for gid, cid in list(self._guild_channels.items()) if cid == channel_id]
        for gid in dead_guilds:
            self._guild_channels.pop(gid, None)
            self._missing_guild_channels[gid] = now + max(self._negative_cache_ttl, 300.0)
            self._missing_guild_channels.move_to_end(gid)
            while len(self._missing_guild_channels) > self._guild_channels_max:
                self._missing_guild_channels.popitem(last=False)

    async def _consumer(self) -> None:
        """Background task: drain the queue and send embeds to their respective channels."""
        while True:
            target_ch_id, embed = await self._queue.get()
            try:
                channel = self._bot.get_channel(target_ch_id)
                if channel is None:
                    channel = await self._bot.fetch_channel(target_ch_id)
                if isinstance(channel, discord.abc.Messageable):
                    await channel.send(embed=embed)
                else:
                    log.warning("AlertDispatcher: channel %s is not messageable", target_ch_id)
            except discord.Forbidden:
                log.error("AlertDispatcher: no permission to send in channel %s — evicting", target_ch_id)
                self._evict_dead_channel(target_ch_id)
            except discord.NotFound:
                log.error("AlertDispatcher: channel %s not found — evicting", target_ch_id)
                self._evict_dead_channel(target_ch_id)
            except Exception as exc:
                log.error("AlertDispatcher: failed to send alert to channel %s: %s", target_ch_id, exc)
            finally:
                self._queue.task_done()
            # Small delay between sends to avoid Discord rate limits
            await asyncio.sleep(1)

    # ── Embed builders ────────────────────────────────────────────────────────

    @staticmethod
    def _build_error_embed(
        error: BaseException,
        *,
        level: int,
        command: str,
        user_id: str,
        guild_id: str,
        include_traceback: bool = True,
    ) -> discord.Embed:
        import traceback

        level_meta = {
            logging.CRITICAL: ("🆘 CRITICAL ERROR", 0x8B0000),
            logging.ERROR:    ("❌ Error Detected", 0xE74C3C),
            logging.WARNING:  ("⚠️ Warning",         0xF39C12),
        }
        title, color = level_meta.get(level, ("⚠️ Bot Alert", 0xF39C12))

        if include_traceback:
            tb = "".join(traceback.format_exception(type(error), error, error.__traceback__))
            if len(tb) > 900:
                tb = "...\n" + tb[-900:]
            desc = f"**`{type(error).__name__}`**: {str(error)[:300]}"
        else:
            tb = ""
            desc = f"**`{type(error).__name__}`** occurred while executing `{command}`."

        embed = discord.Embed(
            title=title,
            description=desc,
            color=color,
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="📌 Command", value=f"`{command}`", inline=True)
        embed.add_field(name="👤 User ID", value=f"`{user_id}`", inline=True)
        embed.add_field(name="🏠 Guild ID", value=f"`{guild_id}`", inline=True)
        if include_traceback and tb:
            embed.add_field(name="🔍 Traceback", value=f"```py\n{tb}\n```", inline=False)
        embed.set_footer(text="monitoring/alert_dispatcher.py")
        return embed

    @staticmethod
    def _build_health_alert_embed(snapshot: HealthSnapshot) -> discord.Embed:
        issues = []
        if not snapshot.is_db_healthy:
            issues.append(f"🗄️ DB unreachable or high latency ({snapshot.db_latency_ms:.0f} ms)")
        if not snapshot.is_memory_ok:
            issues.append(f"💾 Memory critical: {snapshot.memory_mb:.0f} MB ({snapshot.memory_percent:.0f}%)")

        embed = discord.Embed(
            title="🚑 Health Alert — Bot Degraded",
            description="\n".join(issues) or "Unknown degradation",
            color=0xE74C3C,
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="⏱️ Uptime", value=f"{int(snapshot.uptime_s)}s", inline=True)
        embed.add_field(name="🌐 Guilds", value=str(snapshot.guilds), inline=True)
        embed.add_field(
            name="📡 Discord Latency",
            value=f"{snapshot.discord_latency_ms:.0f} ms",
            inline=True,
        )
        embed.set_footer(text="monitoring/alert_dispatcher.py")
        return embed
