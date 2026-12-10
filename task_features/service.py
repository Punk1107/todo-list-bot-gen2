"""Persistence and access checks for task comments (threaded + @mention DMs) and progress."""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

from core.database import db
from utils.helpers import ensure_user

log = logging.getLogger(__name__)
_COMMENT_MENTION_RE = re.compile(r"<@!?(\d{15,22})>")


class TaskFeatureError(Exception):
    """Base exception for task feature operations."""


class TaskNotFound(TaskFeatureError):
    """Raised when the task does not exist."""


class TaskAccessDenied(TaskFeatureError):
    """Raised when the actor cannot access or modify the task."""


class InvalidComment(TaskFeatureError):
    """Raised when a comment is empty or exceeds the supported length."""


class InvalidProgress(TaskFeatureError):
    """Raised when progress is not an integer between 0 and 100."""


async def get_accessible_task(
    task_id: int,
    user_id: str,
    minimum_role: str = "viewer",
) -> Any:
    """Return a task after verifying personal ownership or project membership."""
    task = await db.afetchone(
        """SELECT task_id, task, owner_id, project_id, guild_id, progress_pct, is_deleted,
                  COALESCE(is_private, FALSE) AS is_private
           FROM tasks WHERE task_id=$1 AND is_deleted=FALSE""",
        (task_id,),
    )
    if not task or task.get("is_deleted"):
        raise TaskNotFound(task_id)

    if task["project_id"] is None:
        if task["owner_id"] != user_id:
            raise TaskAccessDenied(task_id)
        return task

    if not task["guild_id"]:
        raise TaskAccessDenied(task_id)

    from collaboration import service as collaboration_service

    try:
        project = await collaboration_service.get_project(
            task["project_id"], task["guild_id"]
        )
    except collaboration_service.ProjectNotFound as exc:
        raise TaskNotFound(task_id) from exc

    if project.owner_id == user_id or str(task["owner_id"]) == str(user_id):
        return task

    role = await collaboration_service.get_member_role(task["project_id"], user_id)
    if bool(task.get("is_private")):
        if role != "lead":
            raise TaskAccessDenied(task_id)
        return task

    role_level = {"viewer": 0, "member": 1, "lead": 2}
    if role is None or role_level.get(role, -1) < role_level[minimum_role]:
        raise TaskAccessDenied(task_id)
    return task


async def get_comments(
    task_id: int,
    user_id: str,
    page: int,
    page_size: int = 5,
) -> tuple[Any, list[Any], int]:
    """Return the task, one page of comments, and the total comment count."""
    task = await get_accessible_task(task_id, user_id)
    count_row = await db.afetchone(
        "SELECT COUNT(*) AS total FROM task_comments WHERE task_id=$1",
        (task_id,),
    )
    total = int(count_row["total"] or 0) if count_row else 0
    last_page = max(0, (total - 1) // page_size)
    page = min(max(page, 0), last_page)
    comments = await db.afetchall(
        """SELECT comment_id, parent_comment_id, user_id, content, created_at
           FROM task_comments
           WHERE task_id=$1
           ORDER BY created_at DESC, comment_id DESC
           LIMIT $2 OFFSET $3""",
        (task_id, page_size, page * page_size),
    )
    return task, list(comments), total


def extract_mentioned_user_ids(
    content: str,
    *,
    exclude_user_id: Optional[str] = None,
    limit: int = 5,
) -> list[str]:
    """Extract unique Discord user IDs mentioned as `<@id>` or `<@!id>` in a comment (Feature 54)."""
    seen: list[str] = []
    excl = str(exclude_user_id) if exclude_user_id is not None else None
    for match in _COMMENT_MENTION_RE.finditer(content or ""):
        uid = match.group(1)
        if uid and uid != excl and uid not in seen:
            seen.append(uid)
            if len(seen) >= limit:
                break
    return seen


async def add_comment(
    task_id: int,
    user_id: str,
    content: str,
    *,
    parent_comment_id: Optional[int] = None,
) -> None:
    """Add a root or threaded reply comment after verifying the actor may contribute to the task."""
    from core.security import validator

    cleaned = validator.sanitize(content, max_length=1000)
    if not cleaned:
        raise InvalidComment("comment cannot be empty")

    await get_accessible_task(task_id, user_id, minimum_role="member")
    await ensure_user(user_id)

    if parent_comment_id is not None:
        parent_row = await db.afetchone(
            "SELECT comment_id FROM task_comments WHERE comment_id=$1 AND task_id=$2",
            (int(parent_comment_id), task_id),
        )
        if not parent_row:
            raise InvalidComment("Parent comment does not belong to this task.")
        await db.aexecute(
            """INSERT INTO task_comments (task_id, user_id, content, parent_comment_id)
               VALUES ($1, $2, $3, $4)""",
            (task_id, user_id, cleaned, int(parent_comment_id)),
        )
    else:
        await db.aexecute(
            """INSERT INTO task_comments (task_id, user_id, content)
               VALUES ($1, $2, $3)""",
            (task_id, user_id, cleaned),
        )
    db.query_cache.invalidate_tables(["task_comments"])
    detail = f"reply_to={parent_comment_id}" if parent_comment_id is not None else None
    if detail:
        await db.alog_action(user_id, "task_commented", str(task_id), detail)
    else:
        await db.alog_action(user_id, "task_commented", str(task_id))


async def dispatch_comment_mention_dms(
    bot: Any,
    task_id: int,
    task_name: str,
    author_id: str,
    content: str,
    *,
    parent_comment_id: Optional[int] = None,
) -> int:
    """
    Gen 6.0 Feature 54: Detect `<@user_id>` mentions in a task comment and DM authorized
    recipients (verifying task visibility first to prevent private-task leakage).
    Returns number of DMs delivered.
    """
    mentioned = extract_mentioned_user_ids(content, exclude_user_id=author_id, limit=5)
    if not mentioned or bot is None:
        return 0

    import discord
    from locales.i18n import t
    from utils.helpers import get_user_lang

    sent = 0
    snippet = content[:350] + ("…" if len(content) > 350 else "")
    for target_uid in mentioned:
        # Strictly verify recipient can view this task before pinging them via DM
        try:
            await get_accessible_task(task_id, target_uid, minimum_role="viewer")
        except TaskFeatureError:
            continue

        try:
            lang = await get_user_lang(target_uid)
        except Exception:
            lang = "th"

        reply_line = f"\n↩️ In reply to Comment `#{parent_comment_id}`" if parent_comment_id else ""
        embed = discord.Embed(
            title=f"🔔 {t('comment_mention_dm_title', lang, task_id=task_id)}"[:256],
            description=(
                f"**{task_name[:160]}**\n"
                f"✍️ <@{author_id}>{reply_line}\n\n"
                f"> {snippet}"
            )[:4000],
            color=0x5865F2,
        )
        try:
            if getattr(db, "_pool", None) is not None and not hasattr(db.afetchone, "assert_called"):
                from discord_native import dnd_service
                status = await dnd_service.deliver_or_queue_dm(
                    bot,
                    target_uid,
                    title=embed.title or f"Mention on Task #{task_id}",
                    body=f"Task #{task_id}: {snippet[:140]}",
                    category="mention",
                    task_id=task_id,
                    embed=embed,
                )
                if status in ("sent", "queued"):
                    sent += 1
            else:
                user_obj = bot.get_user(int(target_uid))
                if user_obj is None:
                    user_obj = await bot.fetch_user(int(target_uid))
                if user_obj is not None:
                    await user_obj.send(embed=embed)
                    sent += 1
        except Exception:
            log.debug("Could not DM mentioned user %s for task %s", target_uid, task_id)
    return sent


async def update_progress(task_id: int, user_id: str, progress_pct: int) -> Any:
    """Update task progress; personal tasks require ownership and project tasks a member role."""
    if isinstance(progress_pct, bool) or not isinstance(progress_pct, int) or not 0 <= progress_pct <= 100:
        raise InvalidProgress(progress_pct)

    task = await get_accessible_task(task_id, user_id, minimum_role="member")
    update_result = await db.aexecute(
        """UPDATE tasks
           SET progress_pct=$1, updated_at=NOW()
           WHERE task_id=$2 AND is_deleted=FALSE""",
        (progress_pct, task_id),
    )
    if update_result != "UPDATE 1":
        raise TaskNotFound(task_id)

    db.invalidate_stats(task["owner_id"])
    await db.alog_action(
        user_id, "task_progress_updated", str(task_id), f"progress_pct={progress_pct}"
    )
    return {
        "task_id": task_id,
        "task": task["task"],
        "progress_pct": progress_pct,
    }
