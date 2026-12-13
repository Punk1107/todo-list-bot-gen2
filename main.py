"""
main.py — Entry point for To-Do List Bot Gen 2 v3
Changes over v2:
  - uvloop guard: uses uvloop on Linux/macOS for 2-4x faster event loop
  - BulkWriter started in setup_hook (requires running event loop)
  - Webserver upgraded to aiohttp async — started via create_task
  - last_active update via on_interaction hook (background, non-blocking)
  - Graceful shutdown: BulkWriter flushed before DB close
  - Startup banner extended with pool/cache config summary
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import time
from pathlib import Path
from typing import Optional

import discord
from discord.ext import commands

# ── Bootstrap: project root on sys.path ──────────────────────────────────────
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# ── uvloop: opt-in faster event loop (Linux/macOS only) ──────────────────────
try:
    import uvloop  # type: ignore
    # On Python < 3.12, set event loop policy. On Python 3.12+ (PEP 689), event loop policies
    # are deprecated and slated for removal in Python 3.16. We create uvloop directly in __main__.
    if sys.version_info < (3, 12):
        asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
    _UVLOOP = True
except ImportError:
    _UVLOOP = False   # Windows or package not installed — silently fall back

# ── Config (validates .env — exits if DISCORD_TOKEN missing) ──────────────────
from core.config import config

# ── Logging (structured, multi-file) ─────────────────────────────────────────
from monitoring.logger_setup import setup_logging
setup_logging()

log = logging.getLogger("main")

if _UVLOOP:
    log.info("uvloop active — using high-performance event loop")

# ── Bot setup ─────────────────────────────────────────────────────────────────
intents = discord.Intents.default()
intents.message_content = True
intents.members = True

# ── Cog list ──────────────────────────────────────────────────────────────────
# Define BEFORE TodoBot so setup_hook() can reference it without NameError.
COGS = [
    "handlers.tasks_cog",
    "focus.cog",                            # /focus — persistent Pomodoro timer
    "handlers.settings_cog",
    "handlers.reminders_cog",
    "handlers.monitoring_cog",              # admin /health /errors /cmdstats
    "collaboration.cog",                    # /project group — Shared Projects (Collaboration)
    "storage.cog",                          # /attach /attachments — Task File Storage
    "search_recommendation.cog",            # /search (FTS) + /recommend (task prioritization)
    "analytics.cog",                        # /analytics snapshot + /analytics weekly
    "gamification.cog",                     # /streak /habits /leaderboard
    "discord_native.bulk_cog",              # /bulk actions
    "calendar_feed.cog",                    # /calendar feed management
    "task_import.cog",                      # /import CSV/JSON task files
    "routine_workflows.cog",                # /template & /routine workflows
    "recovery.cog",                         # /trash & /restore — Recycle Bin safe recovery
    "organization.cog",                     # /matrix & /filter — Eisenhower Matrix & Smart Lists
    "history_reporting.cog",                # /history & /retrospective — Audit Trail & Weekly Retrospective
    "agile.cog",                            # /sprint, /poker, /epic — Agile & Scrum Full Suite (Gen 5.0)
    "cpm_roadmap.cog",                      # /roadmap, /project critical-path, /project gantt (Gen 5.0)
    "discord_native.reaction_cog",          # One-Click Reaction Task Capture & Quick Complete (Gen 5.0)
    "standup.cog",                          # /standup — Asynchronous Daily Standup & Digest (Gen 5.0)
    "time_tracking.cog",                    # /time, /workload — Time Tracking, Capacity & Estimation (Gen 5.0)
    "automation.cog",                       # /automation, /sla — ECA Automations, Escalations & SLA (Gen 5.0)
    "day_planner.cog",                      # /dayplan — Smart Daily Time-Blocker & Ergonomic Optimizer (Gen 5.0)
    "quests.cog",                           # /quest — Server Co-op Quests & Guild Raids (Gen 5.0)
    "kudos.cog",                            # /kudos — Peer Kudos & Gratitude Leaderboard (Gen 5.0)
    "knowledge_base.cog",                   # /doc — Markdown Wiki Docs & FTS Search (Gen 5.0)
    "custom_fields.cog",                    # /field — Custom Dynamic Meta-Fields JSONB EAV (Gen 5.0)
    "changelog.cog",                        # /changelog — Automated Semantic Release Notes (Gen 5.0)
    "federation.cog",                       # /federation — Cross-Guild Project Federation (Gen 5.0)
    "assignments.cog",                      # /assign — Multi-Assignees & Role Collective Sign-Off (Gen 5.0)
    "privacy.cog",                          # /privacy — GDPR Right to be Forgotten Compliance (Gen 5.0)
    "forecasting.cog",                      # /forecast — Monte Carlo, What-If, Drift & Smart Due (Gen 6.0)
    "portal.cog",                           # /portal — Pure In-Process Micro-Portal & Signed Web Views (Gen 6.0)
    "goals_habits.cog",                     # /goal & /habit — Multi-Tier OKRs & Dedicated Habit Tracker 2.0 (Gen 6.0)
    "study.cog",                            # /study — Spaced Repetition Flashcards SM-2+ & Ebbinghaus (Gen 6.0)
    "discord_native.ux_cog",                # /macro, /inbox, /vote, /my — Discord UI/UX Polish & Macros (Gen 6.0)
    "native_flow.cog",                      # /flow — Native DAG Workflow Automation Studio & 24/7 Daemon (Gen 6.0)
    "math_engine.cog",                      # /optimize — Applied Math, Statistics, Graph & OR Engine (Gen 6.0)
]
CORE_COGS = {
    "handlers.tasks_cog",
    "handlers.settings_cog",
    "handlers.reminders_cog",
}


class TodoBot(commands.Bot):
    """Bot subclass that syncs slash commands in setup_hook.

    setup_hook() runs after login (application_id is known) but before
    on_ready, making it the correct place for one-time async setup.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._webserver_runner = None  # hold reference for graceful shutdown
        self._bg_tasks: set[asyncio.Task] = set()
        self._close_event: Optional[asyncio.Event] = None

    async def setup_hook(self) -> None:  # noqa: D102
        # Load cogs here so they are registered before sync
        failed = 0
        failed_core: list[str] = []
        for cog in COGS:
            try:
                await self.load_extension(cog)
                log.info("[OK] Loaded cog: %s", cog)
            except Exception as exc:
                failed += 1
                log.error("[FAIL] Failed to load cog %s: %s", cog, exc, exc_info=True)
                if cog in CORE_COGS:
                    failed_core.append(cog)

        if failed_core:
            raise RuntimeError(
                "Required core cogs failed to load; refusing partial startup: "
                + ", ".join(failed_core)
            )
        if failed:
            log.warning("%d optional cog(s) failed to load; continuing in degraded feature mode", failed)

        # Initialize database (async — creates asyncpg pool and runs migrations)
        from core.database import db
        await db.initialize()

        # Start BulkWriter (requires a running event loop)
        db.start_bulk_writer()

        # Re-register persistent task views so buttons on old messages stay interactive
        # after a bot restart. Must run after BulkWriter start and DB is ready.
        from handlers.task_views import register_all_persistent_views
        await register_all_persistent_views(self)

        # Start async webserver (no daemon thread — pure coroutine)
        from utils.webserver import start_async
        self._webserver_runner = await start_async()

        # ── Monitoring system ────────────────────────────────────────────────
        if config.monitoring.enabled:
            # Start error tracker auto-reset (24 h)
            from monitoring.error_tracker import error_tracker
            error_tracker.start()

            # Start background health monitor
            from monitoring.health_monitor import health_monitor
            health_monitor._interval = config.monitoring.health_check_interval_min * 60
            await health_monitor.start(self)

            # Start alert dispatcher (sends to admin channel if configured)
            from monitoring.alert_dispatcher import AlertDispatcher
            self._alert_dispatcher = AlertDispatcher(
                bot=self,
                channel_id=config.monitoring.admin_log_channel_id,
                rate_limit_sec=config.monitoring.alert_rate_limit_sec,
            )
            await self._alert_dispatcher.start()

            log.info(
                "Monitoring enabled — health_interval=%dmin  alert_channel=%s",
                config.monitoring.health_check_interval_min,
                config.monitoring.admin_log_channel_id or "not set",
            )
        else:
            self._alert_dispatcher = None

        # Sync slash commands — application_id is available here
        debug_guild_id = os.getenv("DEBUG_GUILD_ID")
        try:
            if debug_guild_id:
                guild = discord.Object(id=int(debug_guild_id))
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                log.info("Synced %d commands to debug guild %s", len(synced), debug_guild_id)
            else:
                synced = await self.tree.sync()
                log.info("Synced %d commands globally", len(synced))
        except Exception as exc:
            log.error("Slash command sync failed: %s", exc)

        # ── Supabase Storage — ensure bucket exists ────────────────────────────────
        try:
            from storage import service as storage_svc
            await storage_svc.initialize()
        except Exception as exc:
            log.warning("Storage initialisation warning (non-fatal): %s", exc)

        # ── Supabase Realtime — start WebSocket listener ────────────────────────
        try:
            from realtime.service import setup_realtime
            await setup_realtime(self)
        except Exception as exc:
            log.warning("Realtime startup warning (non-fatal): %s", exc)

    async def close(self) -> None:
        """Graceful shutdown: stop Realtime/monitoring, close bot, close HTTP clients, flush DB."""
        if getattr(self, "_is_closing", False):
            close_ev = getattr(self, "_close_event", None)
            if close_ev is not None:
                await close_ev.wait()
            return
        self._is_closing = True
        close_ev = asyncio.Event()
        self._close_event = close_ev

        try:
            # 1. Closing the bot unloads cogs and cancels their loops before external clients and DB.
            await super().close()

            # 2. Stop Supabase Realtime WebSocket + pending dashboard tracker tasks
            try:
                from realtime.service import stop_realtime
                await stop_realtime()
            except Exception as exc:
                log.warning("Realtime shutdown error: %s", exc)

            # 3. Stop & await monitoring background tasks
            if config.monitoring.enabled:
                try:
                    from monitoring.error_tracker import error_tracker
                    from monitoring.health_monitor import health_monitor
                    bg_tasks = []
                    for svc in (error_tracker, health_monitor, self._alert_dispatcher):
                        if svc is None:
                            continue
                        svc.stop()
                        t_ref = getattr(svc, "_task", None)
                        if t_ref and not t_ref.done():
                            bg_tasks.append(t_ref)
                    if bg_tasks:
                        await asyncio.gather(*bg_tasks, return_exceptions=True)
                except Exception as exc:
                    log.warning("Monitoring shutdown error: %s", exc)

            # Cancel any tracked fire-and-forget tasks on bot (excluding current task)
            curr_task = asyncio.current_task()
            pending_bg = [
                t_ref for t_ref in list(getattr(self, "_bg_tasks", ()))
                if t_ref is not curr_task and not t_ref.done()
            ]
            for t_ref in pending_bg:
                t_ref.cancel()
            if pending_bg:
                await asyncio.gather(*pending_bg, return_exceptions=True)

            # 4. Close Supabase Storage aiohttp session
            try:
                from storage import service as storage_svc
                await storage_svc.close_client()
            except Exception as exc:
                log.warning("Storage shutdown error: %s", exc)

            if self._webserver_runner:
                try:
                    await self._webserver_runner.cleanup()
                    log.info("Webserver stopped")
                except Exception as exc:
                    log.warning("Webserver shutdown error: %s", exc)

            from core.database import db
            log.info("Flushing BulkWriter before shutdown...")
            await db.close()

            # Stop async log QueueListener cleanly after final log flush
            try:
                from monitoring.logger_setup import stop_logging
                stop_logging()
            except Exception:
                pass
            try:
                from monitoring.commands_log import commands_logger
                commands_logger.close()
            except Exception:
                pass
        finally:
            close_ev.set()


class _FeatureFlagCommandTree(discord.app_commands.CommandTree):
    """CommandTree subclass enforcing Per-Guild Modular Feature Flags (Gen 6.0 Feature 66)."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id and interaction.command is not None:
            qname = getattr(interaction.command, "qualified_name", None) or getattr(interaction.command, "name", "")
            root_cmd = str(qname).split(" ", 1)[0].strip().lower()
            from core.feature_flags import MODULE_BY_KEY, is_command_enabled_for_guild
            allowed, disabled_mod = await is_command_enabled_for_guild(str(interaction.guild_id), root_cmd)
            if not allowed and disabled_mod is not None:
                if interaction.type is discord.InteractionType.autocomplete:
                    if not interaction.response.is_done():
                        await interaction.response.autocomplete([])
                    return False
                try:
                    from utils.helpers import get_user_lang
                    from locales.i18n import t
                    lang = await get_user_lang(str(interaction.user.id))
                    mdef = MODULE_BY_KEY.get(disabled_mod)
                    mod_label = (mdef.label_th if lang == "th" else mdef.label_en) if mdef else disabled_mod
                    msg = t("module_disabled_notice", lang, module=mod_label)
                except Exception:
                    msg = f"🚫 Module `{disabled_mod}` is disabled on this server."
                if not interaction.response.is_done():
                    await interaction.response.send_message(msg, ephemeral=True)
                return False
        return True


bot = TodoBot(
    command_prefix=commands.when_mentioned,   # slash-only — prefix ignored
    intents=intents,
    help_command=None,
    description="To-Do List Bot Gen 2",
    tree_cls=_FeatureFlagCommandTree,
)

# ── Internal state defaults ────────────────────────────────────────────────────
bot._alert_dispatcher = None   # set in setup_hook if monitoring is enabled

# ── Cog list (defined above TodoBot — kept here as a comment reference) ───────

# ── Events ────────────────────────────────────────────────────────────────────

@bot.event
async def on_ready() -> None:
    from core.database import db
    log.info("━" * 60)
    log.info("  To-Do List Bot Gen 2 v3 — Online")
    log.info("  User     : %s (ID: %s)", bot.user, bot.user.id)
    log.info("  Guilds   : %d", len(bot.guilds))
    log.info("  Latency  : %.1f ms", bot.latency * 1000)
    log.info("  DB pool  : %d conns | schema v%d",
             config.db.pool_size, db.metrics["schema_version"])
    log.info("  QCache   : TTL %.0fs | max %d entries",
             config.db.query_cache_ttl, 2048)
    log.info("  uvloop   : %s", "✓ active" if _UVLOOP else "✗ not available")
    log.info("━" * 60)

    # ── Load guild-specific monitoring settings from Supabase (batched) ───────
    if config.monitoring.enabled and bot._alert_dispatcher and bot.guilds:
        try:
            guild_ids = [str(g.id) for g in bot.guilds]
            guild_names = {str(g.id): g.name for g in bot.guilds}
            rows = await db.afetchall(
                """SELECT guild_id, key, value FROM guild_settings
                   WHERE key IN ('admin_log_channel_id', 'alert_rate_limit_sec')
                     AND value IS NOT NULL
                     AND guild_id = ANY($1::text[])""",
                (guild_ids,),
            )
            for row in rows or []:
                gid = str(row["guild_id"])
                key = row["key"]
                val = str(row["value"] or "").strip()
                if not val:
                    continue
                try:
                    if key == "admin_log_channel_id":
                        ch_id = int(val)
                        bot._alert_dispatcher.update_guild_channel(gid, ch_id)
                        log.info(
                            "Monitoring: loaded admin_log_channel_id=%s for guild %s (%s)",
                            ch_id, gid, guild_names.get(gid, ""),
                        )
                    elif key == "alert_rate_limit_sec" and hasattr(bot._alert_dispatcher, "update_guild_rate_limit"):
                        bot._alert_dispatcher.update_guild_rate_limit(gid, int(val))
                except Exception as exc:
                    log.warning("Monitoring: invalid %s for guild %s: %s", key, gid, exc)
        except Exception as exc:
            log.warning("Monitoring: could not batch-load guild settings: %s", exc)

    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType.watching,
            name="📝 /help | To-Do Bot Gen 2",
        )
    )


from collections import OrderedDict

_last_active_cache: OrderedDict[str, float] = OrderedDict()
_LAST_ACTIVE_DEBOUNCE_SEC = 300.0  # 5 minutes
_LAST_ACTIVE_MAX_SIZE = 10000
_BG_TASKS: set[asyncio.Task] = set()


def _track_bg_task(coro, *, name: str) -> asyncio.Task:
    """Create a background task with strong reference tracking & exception logging."""
    task = asyncio.create_task(coro, name=name)
    _BG_TASKS.add(task)
    bot_tasks = getattr(bot, "_bg_tasks", None)
    if isinstance(bot_tasks, set):
        bot_tasks.add(task)

    def _on_done(t: asyncio.Task) -> None:
        _BG_TASKS.discard(t)
        if isinstance(bot_tasks, set):
            bot_tasks.discard(t)
        if not t.cancelled():
            exc = t.exception()
            if exc is not None:
                log.debug("Background task %s failed: %s", name, exc)

    task.add_done_callback(_on_done)
    return task


@bot.event
async def on_interaction(interaction: discord.Interaction) -> None:
    """Update last_active timestamp non-blocking via BulkWriter.
    Debounced to at most once per 5 minutes per user to avoid autocomplete spam.
    Uses a bounded O(1) OrderedDict LRU cache so bursts never degrade to O(N) scans.
    """
    from core.database import db
    # Guard: do not enqueue before the DB pool is initialised (e.g. during reconnect)
    if db._pool is None:
        return

    uid = str(interaction.user.id)
    now = time.monotonic()
    last = _last_active_cache.get(uid)
    if last is not None and (now - last) < _LAST_ACTIVE_DEBOUNCE_SEC:
        _last_active_cache.move_to_end(uid)
        return
    _last_active_cache[uid] = now
    _last_active_cache.move_to_end(uid)

    # Evict oldest entries in O(1) amortized time
    while len(_last_active_cache) > _LAST_ACTIVE_MAX_SIZE:
        _last_active_cache.popitem(last=False)

    # Update last_active for existing users only (never resurrect GDPR-deleted users or bypass locale auto-detect)
    db.bulk_writer.enqueue(
        "UPDATE users SET last_active=NOW() WHERE user_id=$1",
        (uid,),
    )



async def on_app_command_error(
    interaction: discord.Interaction,
    error: discord.app_commands.AppCommandError,
) -> None:
    from utils.helpers import get_user_lang
    from locales.i18n import t
    # get_user_lang is async; guard against DB errors so the error handler never fails
    try:
        lang = await get_user_lang(interaction.user.id)
    except Exception:
        lang = config.bot.default_lang

    actual_error = getattr(error, "original", error)

    if isinstance(actual_error, discord.app_commands.CommandOnCooldown) or isinstance(error, discord.app_commands.CommandOnCooldown):
        err = actual_error if isinstance(actual_error, discord.app_commands.CommandOnCooldown) else error
        msg = t("rate_limited", lang, seconds=err.retry_after)
    elif isinstance(actual_error, discord.app_commands.MissingPermissions) or isinstance(error, discord.app_commands.MissingPermissions):
        msg = t("permission_denied", lang)
    elif isinstance(actual_error, discord.app_commands.BotMissingPermissions) or isinstance(error, discord.app_commands.BotMissingPermissions):
        msg = t("bot_missing_permissions", lang)
    elif isinstance(actual_error, discord.app_commands.NoPrivateMessage) or isinstance(error, discord.app_commands.NoPrivateMessage):
        msg = t("err_dm_not_allowed", lang)
    elif isinstance(actual_error, discord.app_commands.CommandNotFound) or isinstance(error, discord.app_commands.CommandNotFound):
        return   # Silently ignore — can happen during deploy
    elif isinstance(actual_error, discord.app_commands.CheckFailure) or isinstance(error, discord.app_commands.CheckFailure):
        if interaction.response.is_done():
            return
        msg = t("permission_denied", lang)
    else:
        # ── Record & dispatch unhandled errors ──────────────────────────────
        if interaction.command:
            qname = getattr(interaction.command, "qualified_name", None)
            cmd_name = qname if isinstance(qname, str) and qname else str(getattr(interaction.command, "name", "-"))
        else:
            cmd_name = "-"
        uid      = str(interaction.user.id)
        gid      = str(interaction.guild_id or "DM")

        log.error(
            "Unhandled app_command_error: %s",
            actual_error,
            exc_info=True,
            extra={"guild_id": gid, "user_id": uid, "command": cmd_name},
        )

        # Record into error tracker
        if config.monitoring.enabled:
            from monitoring.error_tracker import error_tracker
            error_tracker.record(actual_error, command=cmd_name, user_id=uid)

            # Dispatch alert to admin channel (rate-limited, tracked background task)
            if bot._alert_dispatcher:
                _track_bg_task(
                    bot._alert_dispatcher.dispatch_error(
                        actual_error,
                        level=logging.ERROR,
                        command=cmd_name,
                        user_id=uid,
                        guild_id=gid,
                    ),
                    name="alert_dispatch",
                )

            # Log the command as failed
            from monitoring.commands_log import commands_logger
            commands_logger.log_command(
                cmd_name,
                user_id=uid,
                guild_id=gid,
                success=False,
                error_type=type(actual_error).__name__,
            )

        msg = t("err_generic", lang)

    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.InteractionResponded:
        pass   # interaction already responded — safe to ignore
    except Exception as exc:
        log.debug("on_app_command_error: could not reply: %s", exc)


@bot.event
async def on_app_command_completion(
    interaction: discord.Interaction,
    command: discord.app_commands.Command | discord.app_commands.ContextMenu,
) -> None:
    """Record successful slash command executions for /cmdstats."""
    if not config.monitoring.enabled:
        return
    try:
        from monitoring.commands_log import commands_logger
        commands_logger.log_command(
            getattr(command, "qualified_name", getattr(command, "name", "-")),
            user_id=str(interaction.user.id),
            guild_id=str(interaction.guild_id or "DM"),
            success=True,
        )
    except Exception as exc:
        log.debug("on_app_command_completion log failed: %s", exc)


bot.tree.on_error = on_app_command_error


@bot.event
async def on_error(event: str, *args, **kwargs) -> None:
    log.error("Unhandled event error in '%s'", event, exc_info=True)


# ── Main entry ────────────────────────────────────────────────────────────────

async def main() -> None:
    async with bot:
        # setup_hook() handles everything: cogs, BulkWriter, webserver, slash sync
        await bot.start(config.bot.token)


if __name__ == "__main__":
    if _UVLOOP:
        loop = uvloop.new_event_loop()
    else:
        loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def _schedule_close() -> None:
        log.info("Shutdown signal received — scheduling graceful bot close")
        _track_bg_task(bot.close(), name="graceful_shutdown")

    def _shutdown(_signum, _frame):
        """Signal-safe handler: never call logging directly inside C signal context."""
        if not loop.is_closed():
            loop.call_soon_threadsafe(_schedule_close)

    for _sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(_sig, _schedule_close)
        except (NotImplementedError, RuntimeError):
            signal.signal(_sig, _shutdown)

    try:
        loop.run_until_complete(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("Bot stopped")
    except Exception as exc:
        log.critical("Fatal error: %s", exc, exc_info=True)
        sys.exit(1)
    finally:
        # db.close() was already called inside TodoBot.close() — do NOT call it again here
        # or asyncpg will raise an error on a double-close of the pool.
        if not loop.is_closed():
            loop.close()
        log.info("Event loop closed — goodbye")
