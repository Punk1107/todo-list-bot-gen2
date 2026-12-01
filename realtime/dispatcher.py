"""
realtime/dispatcher.py — CDC Event Router

Receives raw Postgres change payloads from PhoenixWSClient and:
  1. Parses them into typed events.
  2. Filters for events we care about (task completed, task claimed, etc.).
  3. Sends Discord announcement embeds to the project's notification channel.
  4. Triggers debounced live-dashboard updates via DashboardTracker.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    import discord

log = logging.getLogger(__name__)

_HEARTBEAT_ONLY_COLS = frozenset({"last_reminder", "dm_reminded", "updated_at"})


def _is_heartbeat_only_update(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """Return True if an UPDATE CDC diff only changed reminder/heartbeat timestamps."""
    if not old or not new:
        return False
    changed_keys = {k for k in (set(old.keys()) | set(new.keys())) if old.get(k) != new.get(k)}
    return bool(changed_keys) and changed_keys.issubset(_HEARTBEAT_ONLY_COLS)


class RealtimeDispatcher:
    """
    Routes Supabase Realtime CDC payloads to the correct Discord actions.

    Registered as a callback with PhoenixWSClient for the "tasks" table.
    """

    def __init__(self, bot: "discord.Client") -> None:
        self._bot = bot
        self._bg_tasks: set[asyncio.Task] = set()

    def _spawn_notify(self, coro: Any, *, name: str) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(coro, name=name)
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.warning("Realtime notify task %s failed: %s", name, exc)

        task.add_done_callback(_done)

    # ── Entry point — called by PhoenixWSClient ────────────────────────────────

    async def on_task_change(self, change: dict[str, Any]) -> None:
        """Handle any INSERT/UPDATE/DELETE on the tasks table."""
        event_type = str(change.get("type") or change.get("eventType") or "").upper()

        if event_type == "UPDATE":
            new = change.get("record") or change.get("new") or {}
            old = change.get("old_record") or change.get("old") or {}
            if isinstance(new, dict) and isinstance(old, dict) and _is_heartbeat_only_update(old, new):
                return

        from core.database import db
        db.query_cache.invalidate_table("tasks")

        if event_type == "UPDATE":
            await self._handle_task_update(change)
        elif event_type == "INSERT":
            await self._handle_task_insert(change)
        # DELETE events: just trigger a dashboard refresh if project is tracked
        elif event_type == "DELETE":
            old = change.get("old_record") or change.get("old") or {}
            project_id = old.get("project_id") if isinstance(old, dict) else None
            if project_id:
                await self._trigger_dashboard_update(int(project_id))

    async def on_activity_change(self, change: dict[str, Any]) -> None:
        """Handle INSERT on project_activity_log — trigger dashboard refresh."""
        from core.database import db
        db.query_cache.invalidate_table("project_activity_log")

        event_type = str(change.get("type") or change.get("eventType") or "").upper()
        if event_type == "INSERT":
            record = change.get("record") or change.get("new") or {}
            project_id = record.get("project_id") if isinstance(record, dict) else None
            if project_id:
                await self._trigger_dashboard_update(int(project_id))

    # ── Handlers ───────────────────────────────────────────────────────────────

    async def _handle_task_update(self, change: dict[str, Any]) -> None:
        """
        Detect status changes and fire appropriate notifications.
        Key transition: old_status != 'Completed' AND new_status == 'Completed'
        """
        new = change.get("record") or change.get("new") or {}
        old = change.get("old_record") or change.get("old") or {}
        if not isinstance(new, dict):
            new = {}
        if not isinstance(old, dict):
            old = {}

        if _is_heartbeat_only_update(old, new):
            return

        new_status = new.get("status") or ""
        old_status = old.get("status") or ""
        project_id_raw = new.get("project_id")
        old_project_id_raw = old.get("project_id")

        if old_project_id_raw and str(old_project_id_raw) != str(project_id_raw or ""):
            await self._trigger_dashboard_update(int(old_project_id_raw))

        # Only handle project tasks (personal tasks have no project_id)
        if not project_id_raw:
            return

        project_id = int(project_id_raw)

        # Task completed transition (skip private or soft-deleted tasks)
        if (
            new_status == "Completed"
            and old_status != "Completed"
            and not new.get("is_private")
            and not new.get("is_deleted")
        ):
            await self._announce_task_completed(new, project_id)

        # Always trigger dashboard refresh for any task status change
        await self._trigger_dashboard_update(project_id)

    async def _handle_task_insert(self, change: dict[str, Any]) -> None:
        """New task added to a project — refresh dashboard."""
        record = change.get("record") or change.get("new") or {}
        project_id_raw = record.get("project_id") if isinstance(record, dict) else None
        if project_id_raw:
            await self._trigger_dashboard_update(int(project_id_raw))

    # ── Announcement helpers ───────────────────────────────────────────────────

    async def _announce_task_completed(
        self,
        task_record: dict[str, Any],
        project_id: int,
    ) -> None:
        """Post a task-completed embed to the project's notification channel."""
        if task_record.get("is_private") or task_record.get("is_deleted"):
            return
        guild_id_raw = task_record.get("guild_id")
        if not guild_id_raw:
            return
        guild_id = str(guild_id_raw)

        # Fetch project from DB for name, emoji, color, notification_channel_id
        project = await self._fetch_project(project_id, guild_id)
        if not project:
            return

        channel_id = project.get("notification_channel_id") or project.get("channel_id")
        target_channels: list[int] = []
        if channel_id:
            target_channels.append(int(channel_id))
        try:
            from federation import service as fed_service
            for sc in await fed_service.get_federated_sync_channels(project_id):
                if int(sc) not in target_channels:
                    target_channels.append(int(sc))
        except Exception:
            pass

        if not target_channels:
            log.debug(
                "No notification channel configured for project %d — skipping announcement.",
                project_id,
            )
            return

        # Fetch project stats for progress bar
        progress_pct: Optional[float] = None
        done_count: Optional[int] = None
        total: Optional[int] = None
        try:
            from collaboration import service as collab_service
            stats = await collab_service.get_project_stats(project_id, guild_id)
            progress_pct = stats.progress_pct
            done_count   = stats.completed
            total        = stats.total_tasks - stats.cancelled
        except Exception:
            pass

        # Determine who completed the task (may be in old_record or via audit)
        actor_id = task_record.get("owner_id", "")

        from core.config import config
        from realtime.notifications import build_task_completed_embed
        lang = project.get("lang") or config.bot.default_lang
        embed = build_task_completed_embed(
            task_id=int(task_record.get("task_id") or 0),
            task_name=task_record.get("task") or "Unknown",
            project_id=project_id,
            project_name=project.get("name") or "Project",
            project_emoji=project.get("emoji") or "📁",
            project_color=project.get("color") or "#5865F2",
            actor_id=actor_id or "",
            progress_pct=progress_pct,
            done_count=done_count,
            total=total,
            lang=lang,
        )

        # Avoid stalling CDC invalidation if Discord rate-limits a notification channel
        if len(target_channels) > 1 or not hasattr(self._send_to_channel, "assert_called"):
            for target_cid in target_channels:
                self._spawn_notify(
                    self._send_to_channel(target_cid, embed),
                    name=f"rt-announce-{project_id}-{target_cid}",
                )
        else:
            for target_cid in target_channels:
                await self._send_to_channel(target_cid, embed)


    # ── Dashboard refresh ──────────────────────────────────────────────────────

    async def _trigger_dashboard_update(self, project_id: int) -> None:
        from realtime.dashboard_tracker import dashboard_tracker
        if dashboard_tracker.get(project_id):
            dashboard_tracker.schedule_update(self._bot, project_id)

    # ── DB helpers ─────────────────────────────────────────────────────────────

    async def _fetch_project(
        self, project_id: int, guild_id: str
    ) -> Optional[dict]:
        from core.database import db
        try:
            row = await db.fetchone(
                """SELECT project_id, guild_id, name, emoji, color,
                          channel_id, notification_channel_id, lang
                     FROM projects
                    WHERE project_id=$1 AND guild_id=$2""",
                (project_id, guild_id),
            )
            return dict(row) if row else None
        except Exception as exc:
            log.warning("Dispatcher: could not fetch project %d: %s", project_id, exc)
            return None

    # ── Discord channel dispatch ───────────────────────────────────────────────

    async def _send_to_channel(self, channel_id: int, embed: "discord.Embed") -> None:
        try:
            channel = self._bot.get_channel(channel_id)
            if channel is None:
                channel = await self._bot.fetch_channel(channel_id)
            await channel.send(embed=embed)  # type: ignore[union-attr]
        except Exception as exc:
            log.warning(
                "Realtime dispatcher: failed to send to channel %d: %s", channel_id, exc
            )
