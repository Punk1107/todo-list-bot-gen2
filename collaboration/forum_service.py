"""
collaboration/forum_service.py — Discord Forum Channel Kanban Integration.
Transforms a Discord Forum Channel into a real-time Kanban Task Board using Forum Tags and Threaded Posts.
"""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Dict, List, Optional

import discord

from core.database import db

log = logging.getLogger(__name__)


def _coerce_utc_datetime(val: Any) -> Optional[datetime]:
    """Parse ISO strings or naive/aware datetimes into a UTC-aware datetime."""
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val.astimezone(timezone.utc)
    if isinstance(val, str):
        raw = val.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return None

TAG_NAMES = {
    "Pending": "⏳ Pending",
    "In_Progress": "🏃 In Progress",
    "In_Review": "🔎 In Review",
    "Blocked": "⛔ Blocked",
    "Completed": "✅ Completed",
    "Critical": "🔴 P6/P7",
}


async def get_project_forum_config(project_id: int) -> Optional[Dict[str, Any]]:
    """Retrieve forum channel binding for a project."""
    row = await db.fetchone(
        "SELECT * FROM project_forum_configs WHERE project_id = $1 AND is_active = TRUE",
        (project_id,),
    )
    return dict(row) if row else None


async def set_project_forum_config(
    project_id: int,
    guild_id: str,
    forum_channel_id: str,
) -> None:
    """Save or update forum channel binding for a project."""
    await db.execute(
        """
        INSERT INTO project_forum_configs (project_id, guild_id, forum_channel_id, is_active)
        VALUES ($1, $2, $3, TRUE)
        ON CONFLICT (project_id) DO UPDATE SET
            guild_id = EXCLUDED.guild_id,
            forum_channel_id = EXCLUDED.forum_channel_id,
            is_active = TRUE
        """,
        (project_id, guild_id, forum_channel_id),
    )
    db.query_cache.invalidate_table("project_forum_configs")


async def ensure_forum_kanban_tags(
    forum_channel: discord.ForumChannel,
) -> Dict[str, discord.ForumTag]:
    """
    Ensure the standard 4 Kanban tags exist on the Forum Channel.
    Creates missing tags if bot has manage_channels permission.
    Returns mapping from status key ('Pending', 'In_Progress', 'Completed', 'Critical') to ForumTag.
    """
    tag_map: Dict[str, discord.ForumTag] = {}
    existing_by_name = {t.name.lower(): t for t in forum_channel.available_tags}
    guild = getattr(forum_channel, "guild", None)
    bot_member = getattr(guild, "me", None) if guild is not None else None
    can_manage_channels = (
        forum_channel.permissions_for(bot_member).manage_channels
        if bot_member is not None and hasattr(forum_channel, "permissions_for")
        else True
    )

    current_tag_count = len(forum_channel.available_tags)
    for key, target_name in TAG_NAMES.items():
        matched = existing_by_name.get(target_name.lower())
        if matched:
            tag_map[key] = matched
        elif can_manage_channels and current_tag_count < 20:
            try:
                new_tag = await forum_channel.create_tag(name=target_name)
                tag_map[key] = new_tag
                current_tag_count += 1
            except Exception as exc:
                log.warning("Could not create tag '%s' in forum %s: %s", target_name, forum_channel.id, exc)

    return tag_map


async def sync_task_to_forum(
    task_id: int,
    project_id: int,
    bot: discord.Client,
) -> Optional[str]:
    """
    Sync a project task to its corresponding Forum Post / Thread.
    Updates tags in real-time or creates a new post if not present.
    Returns the thread jump URL if synced.
    """
    forum_cfg = await get_project_forum_config(project_id)
    if not forum_cfg:
        return None

    forum_id = int(forum_cfg["forum_channel_id"])
    forum_channel = bot.get_channel(forum_id)
    if forum_channel is None and hasattr(bot, "fetch_channel"):
        try:
            forum_channel = await bot.fetch_channel(forum_id)
        except Exception as exc:
            log.debug("Could not fetch forum channel %s: %s", forum_id, exc)
            return None
    if not isinstance(forum_channel, discord.ForumChannel):
        return None

    task_row = await db.fetchone(
        """SELECT task_id, task, status, priority, description, deadline,
                  COALESCE(is_private, FALSE) AS is_private
           FROM tasks WHERE task_id = $1 AND is_deleted = FALSE""",
        (task_id,),
    )
    if not task_row or task_row.get("is_private"):
        return None

    tag_map = await ensure_forum_kanban_tags(forum_channel)
    task_status = task_row["status"]
    priority = task_row.get("priority", 0)

    # Determine applied tags
    applied_tags: List[discord.ForumTag] = []
    status_tag = tag_map.get(task_status)
    if status_tag:
        applied_tags.append(status_tag)
    if priority >= 6 and "Critical" in tag_map:
        applied_tags.append(tag_map["Critical"])

    # Check existing post mapping
    post_row = await db.fetchone(
        "SELECT thread_id FROM task_forum_posts WHERE task_id = $1",
        (task_id,),
    )

    thread: Optional[discord.Thread] = None
    if post_row:
        thread_id = int(post_row["thread_id"])
        thread = bot.get_channel(thread_id)  # type: ignore[assignment]
        if thread is None:
            try:
                thread = await bot.fetch_channel(thread_id)  # type: ignore[assignment]
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                log.debug("Forum thread %s unavailable for task %s (%s); will recreate", thread_id, task_id, exc)
                thread = None

    if thread and isinstance(thread, discord.Thread):
        # Update existing post tags and name (unarchive first if archived to avoid HTTP 400)
        try:
            name_str = f"#{task_id} {task_row['task'][:80]}"
            edit_kwargs: dict[str, Any] = {"name": name_str, "applied_tags": applied_tags}
            if getattr(thread, "archived", False):
                edit_kwargs["archived"] = False
            await thread.edit(**edit_kwargs)
            return thread.jump_url
        except Exception as exc:
            log.warning("Could not edit forum thread %s: %s", thread.id, exc)
    else:
        # Create new Forum Post
        try:
            name_str = f"#{task_id} {task_row['task'][:80]}"
            content_lines = [
                f"📋 **Task #{task_id}: {task_row['task']}**",
                f"• **Status:** `{task_status}`",
                f"• **Priority:** `P{priority}`",
            ]
            dl_dt = _coerce_utc_datetime(task_row.get("deadline"))
            if dl_dt is not None:
                ts = int(dl_dt.timestamp())
                content_lines.append(f"• **Deadline:** <t:{ts}:D> (<t:{ts}:R>)")
            if task_row.get("description"):
                content_lines.append(f"\n**Details:**\n{task_row['description']}")

            content_body = "\n".join(content_lines)
            if len(content_body) > 2000:
                content_body = content_body[:1997] + "..."
            result = await forum_channel.create_thread(
                name=name_str,
                content=content_body,
                applied_tags=applied_tags,
                reason=f"Kanban mode: auto-create task #{task_id}",
            )
            created_thread = result[0] if isinstance(result, tuple) else result
            await db.execute(
                """
                INSERT INTO task_forum_posts (task_id, thread_id, forum_channel_id)
                VALUES ($1, $2, $3)
                ON CONFLICT (task_id) DO UPDATE SET
                    thread_id = EXCLUDED.thread_id,
                    forum_channel_id = EXCLUDED.forum_channel_id,
                    synced_at = NOW()
                """,
                (task_id, str(created_thread.id), str(forum_channel.id)),
            )
            db.query_cache.invalidate_table("task_forum_posts")
            return created_thread.jump_url
        except Exception as exc:
            log.warning("Could not create forum thread for task %s: %s", task_id, exc)

    return None

