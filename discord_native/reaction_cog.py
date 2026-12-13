"""
discord_native/reaction_cog.py — One-Click Reaction Task Capture & Quick Complete.

Reaction Triggers:
  📌 or 📝 on any message in server -> Instantly captures text and creates a private task with source jump link.
  ✅ on bot notification embed -> Marks the referenced task as completed immediately.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Optional

import discord
from discord.ext import commands

from core.database import db
from locales.i18n import t
from utils.helpers import ensure_user, get_user_lang

log = logging.getLogger(__name__)

# Match #123 task references while excluding Discord channel mentions (<#123456789012345678>)
TASK_ID_RE = re.compile(r"(?<![<@&!])#(\d{1,9})\b")
_MAX_INT32 = 2_147_483_647


class ReactionCog(commands.Cog, name="ReactionTriggers"):
    """Discord native reaction listeners for instant task creation and completion."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _get_cached_message(self, message_id: int) -> Optional[discord.Message]:
        cached = getattr(self.bot, "cached_messages", None)
        if not isinstance(cached, (list, tuple, deque)):
            return None
        for m in cached:
            if getattr(m, "id", None) == message_id:
                return m
        return None

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        """Process incoming emoji reactions for task capture or quick completion."""
        # 1. Ignore bot reactions (own or other bots)
        if self.bot.user and payload.user_id == self.bot.user.id:
            return
        if getattr(getattr(payload, "member", None), "bot", False):
            return

        emoji_str = str(payload.emoji.name)
        uid = str(payload.user_id)

        # 2. Trigger: 📌 or 📝 -> One-Click Reaction Task Capture
        if emoji_str in ("📌", "📝"):
            await self._handle_task_capture(payload, uid)
            return

        # 3. Trigger: ✅ -> Quick Complete on Bot Task Notification Embed
        if emoji_str == "✅":
            await self._handle_quick_complete(payload, uid)
            return

    async def _handle_task_capture(
        self,
        payload: discord.RawReactionActionEvent,
        user_id: str,
    ) -> None:
        """Extract message text and create private task with source jump URL."""
        from core.security import rate_limiter, validator

        if rate_limiter.check_command(user_id) or rate_limiter.check_task_creation(user_id):
            log.debug("Reaction capture rate-limited for user %s", user_id)
            return

        message: discord.Message | None = self._get_cached_message(payload.message_id)
        if message is None:
            channel = self.bot.get_channel(payload.channel_id)
            if not channel or not isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
                try:
                    channel = await self.bot.fetch_channel(payload.channel_id)  # type: ignore[assignment]
                except Exception:
                    return

            try:
                message = await channel.fetch_message(payload.message_id)  # type: ignore[union-attr]
            except Exception as exc:
                log.debug("Could not fetch message %s for reaction capture: %s", payload.message_id, exc)
                return

        # Extract task title from message text or attachments
        task_text = message.clean_content.strip() if message.clean_content else ""
        if not task_text and message.attachments:
            task_text = f"Review attachment: {message.attachments[0].filename}"

        if not task_text:
            return

        lang = await get_user_lang(user_id)
        await ensure_user(user_id, lang)

        # Truncate and sanitize title for DB column, full text in description
        title = validator.sanitize(task_text, max_length=120) or "Captured Task"
        jump_link = message.jump_url
        raw_desc = f"{t('context_source_message', lang)}: {jump_link}\n\n{task_text}"
        description = validator.sanitize(raw_desc, max_length=1000)

        default_deadline = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        row = await db.fetchone(
            """
            INSERT INTO tasks (owner_id, task, deadline, description, source_message_url, status, priority, is_private)
            VALUES ($1, $2, $3, $4, $5, 'Pending', 3, TRUE)
            RETURNING task_id
            """,
            (user_id, title, default_deadline, description, jump_link),
        )

        if row:
            tid = row["task_id"]
            db.invalidate_stats(user_id)
            db.query_cache.invalidate_table("tasks")

            # Acknowledge user via DM or reaction
            try:
                user = self.bot.get_user(int(user_id)) or await self.bot.fetch_user(int(user_id))
                dm_text = (
                    f"{t('context_task_created', lang, task_id=tid)}\n"
                    f"📝 **{title}**\n"
                    f"🔗 {jump_link}"
                )
                await user.send(dm_text)
            except discord.Forbidden:
                # If DMs closed, add eyes reaction on message
                try:
                    await message.add_reaction("👀")
                except Exception:
                    pass
            except discord.HTTPException as exc:
                log.debug("Could not send reaction capture DM to %s: %s", user_id, exc)

    async def _handle_quick_complete(
        self,
        payload: discord.RawReactionActionEvent,
        user_id: str,
    ) -> None:
        """Mark task completed when user reacts ✅ on a bot task notification."""
        if not self.bot.user:
            return

        # Fast short-circuit BEFORE any REST fetch_message: ignore non-bot messages
        msg_author_id = getattr(payload, "message_author_id", None)
        if isinstance(msg_author_id, int) and msg_author_id != self.bot.user.id:
            return

        from core.security import rate_limiter
        if rate_limiter.check_command(user_id):
            log.debug("Reaction quick-complete rate-limited for user %s", user_id)
            return

        message: discord.Message | None = self._get_cached_message(payload.message_id)
        if message is None:
            channel = self.bot.get_channel(payload.channel_id)
            if not channel or not hasattr(channel, "fetch_message"):
                try:
                    channel = await self.bot.fetch_channel(payload.channel_id)  # type: ignore[assignment]
                except Exception:
                    return

            try:
                message = await channel.fetch_message(payload.message_id)  # type: ignore[union-attr]
            except Exception:
                return

        # Must be sent by bot and contain task embeds
        if message.author.id != self.bot.user.id or not message.embeds:
            return

        embed = message.embeds[0]
        title_text = embed.title or ""
        footer_text = getattr(getattr(embed, "footer", None), "text", "") or ""
        # Match single-task embed: title #ID first, else fallback to dedicated ID field/footer (reminder/DM embeds)
        match = TASK_ID_RE.search(title_text)
        if not match:
            for fld in embed.fields:
                fname_l = (fld.name or "").lower()
                if "id" in fname_l or "task" in fname_l:
                    match = TASK_ID_RE.search(fld.value or "")
                    if match:
                        break
        if not match and footer_text:
            match = TASK_ID_RE.search(footer_text)
        if not match:
            return
        # Exclude Subtasks field when checking for multi-task list embeds (e.g. /list or /leaderboard)
        non_subtask_fields = " ".join(
            f"{f.name} {f.value}"
            for f in embed.fields
            if "subtask" not in (f.name or "").lower() and "งานย่อย" not in (f.name or "")
        )
        search_corpus = f"{title_text} {embed.description or ''} {non_subtask_fields}"
        distinct_ids = {m.group(1) for m in TASK_ID_RE.finditer(search_corpus)}
        if len(distinct_ids) > 1:
            return

        task_id = int(match.group(1))
        if task_id <= 0 or task_id > _MAX_INT32:
            return
        guild_id_raw = getattr(payload, "guild_id", None)
        if isinstance(guild_id_raw, int):
            guild_clause = "AND (guild_id IS NULL OR guild_id = $3)"
            params: tuple = (task_id, user_id, str(guild_id_raw))
        else:
            # In DM, allow quick-completing any task the user owns or is directly assigned to
            guild_clause = ""
            params = (task_id, user_id)

        where_conditions = f"""
            WHERE task_id = $1
              AND is_deleted = FALSE
              AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
              {guild_clause}
              AND COALESCE(assignment_mode, 'first_wins') != 'all_signoff'
              AND NOT EXISTS (
                  SELECT 1 FROM task_checklists tc
                  WHERE tc.task_id = tasks.task_id AND tc.is_done = FALSE
              )
              AND NOT EXISTS (
                  SELECT 1 FROM project_task_dependencies d
                  JOIN tasks bt ON bt.task_id = d.blocked_by_task_id
                  WHERE d.task_id = tasks.task_id
                    AND bt.is_deleted = FALSE
                    AND bt.status NOT IN ('Completed', 'Cancelled')
              )
              AND (
                  owner_id = $2
                  OR EXISTS (SELECT 1 FROM task_assignees ta WHERE ta.task_id = tasks.task_id AND ta.user_id = $2)
                  OR EXISTS (SELECT 1 FROM task_assignments ta2 WHERE ta2.task_id = tasks.task_id AND ta2.user_id = $2)
              )
        """

        if getattr(db, "_pool", None) is not None:
            eligible = await db.afetchone(
                f"SELECT task_id FROM tasks {where_conditions}",
                params,
            )
            if not eligible:
                return
            from gamification import service as gamification_service
            awarded = await gamification_service.complete_personal_task(
                task_id, user_id, allow_assigned=True
            )
            if awarded is not None:
                await db.alog_action(user_id, "task_completed", str(task_id))
                try:
                    await message.add_reaction("🎉")
                except Exception:
                    pass
            return

        res = await db.execute(
            f"""
            UPDATE tasks
            SET status = 'Completed', completed_at = NOW(), updated_at = NOW()
            {where_conditions}
            """,
            params,
        )
        if res and "UPDATE 1" in res:
            db.invalidate_stats(user_id)
            db.query_cache.invalidate_table("tasks")
            try:
                await message.add_reaction("🎉")
            except Exception:
                pass


async def setup(bot: commands.Bot) -> None:
    """Setup hook to register ReactionCog."""
    await bot.add_cog(ReactionCog(bot))
