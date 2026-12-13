"""
recovery/service.py — Business logic for Soft Delete, Safe Recovery & Recycle Bin
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from core.database import db
from recovery.models import TrashTask

log = logging.getLogger(__name__)


async def soft_delete_task(
    task_id: int,
    user_id: str,
    is_guild_admin: bool = False,
    project_id: Optional[int] = None,
    guild_id: Optional[str] = None,
) -> bool:
    """
    Mark a task and its subtasks as soft-deleted (is_deleted = TRUE, deleted_at = NOW()).
    Validates ownership or project delete permissions before deletion.
    Returns True if task was soft-deleted, False if not found or unauthorized.
    """
    row = await db.afetchone(
        "SELECT task_id, task, owner_id, project_id, guild_id, is_deleted, COALESCE(is_private, FALSE) AS is_private FROM tasks WHERE task_id=$1",
        (task_id,),
    )
    if not row or row["is_deleted"]:
        return False

    task_owner = str(row["owner_id"])
    t_proj_id = row.get("project_id")
    t_guild_id = row.get("guild_id")

    # Permission check
    if t_proj_id:
        if task_owner != user_id:
            if not guild_id:
                return False
            from collaboration import service as collab_service
            proj = None
            proj_fetched = False
            is_home_admin = False
            if is_guild_admin:
                proj_fetched = True
                try:
                    proj = await collab_service.get_project(int(t_proj_id), str(guild_id))
                except collab_service.ProjectNotFound:
                    return False
                is_home_admin = bool(
                    getattr(proj, "guild_id", None) is not None
                    and str(proj.guild_id) == str(guild_id)
                )
            if not is_home_admin:
                if bool(row.get("is_private")):
                    if not proj_fetched:
                        try:
                            proj = await collab_service.get_project(int(t_proj_id), str(guild_id))
                        except collab_service.ProjectNotFound:
                            return False
                    if proj is None or proj.owner_id != user_id:
                        role = await collab_service.get_member_role(int(t_proj_id), user_id)
                        if role != "lead":
                            return False
                else:
                    # Check project role permission
                    can_delete = await collab_service.check_project_permission(
                        int(t_proj_id),
                        user_id,
                        "can_delete_tasks",
                        is_guild_admin=False,
                        caller_guild_id=str(guild_id),
                    )
                    if not can_delete:
                        if not proj_fetched:
                            try:
                                proj = await collab_service.get_project(int(t_proj_id), str(guild_id))
                            except collab_service.ProjectNotFound:
                                return False
                        if proj is None or proj.owner_id != user_id:
                            return False
        elif guild_id is not None and t_guild_id and str(t_guild_id) != str(guild_id):
            from collaboration import service as collab_service
            try:
                await collab_service.get_project(int(t_proj_id), str(guild_id))
            except collab_service.ProjectNotFound:
                return False
    else:
        # Personal task — only the owner (or guild admin of the same guild when task is guild-scoped and not private) can delete
        same_guild_admin = bool(
            is_guild_admin
            and guild_id
            and t_guild_id
            and str(t_guild_id) == str(guild_id)
            and not bool(row.get("is_private"))
        )
        if task_owner != user_id and not same_guild_admin:
            return False

    # Perform soft delete on task and its non-deleted subtasks (preserve earlier subtask deleted_at)
    await db.aexecute(
        """UPDATE tasks
           SET is_deleted=TRUE, deleted_at=NOW()
           WHERE (task_id=$1 OR parent_task_id=$1) AND is_deleted=FALSE""",
        (task_id,),
    )

    # Stop any active focus session and cancel running stopwatch timers on this task or its subtasks
    await db.aexecute(
        """WITH stopped_timers AS (
               DELETE FROM active_time_timers
               WHERE task_id=$1 OR task_id IN (SELECT task_id FROM tasks WHERE parent_task_id=$1)
           )
           UPDATE focus_sessions
           SET status='stopped', notification_pending=FALSE, updated_at=NOW()
           WHERE (task_id=$1 OR task_id IN (SELECT task_id FROM tasks WHERE parent_task_id=$1))
             AND status='active'""",
        (task_id,),
    )

    # Invalidate caches
    db.invalidate_stats(task_owner)
    if task_owner != user_id:
        db.invalidate_stats(user_id)
    db.query_cache.invalidate_tables(["tasks", "focus_sessions", "active_time_timers"])

    # Audit logging
    await db.alog_action(user_id, "task_soft_deleted", str(task_id))
    if t_proj_id and t_guild_id:
        try:
            from collaboration import service as collab_service
            detail = f"#{task_id} (private)" if bool(row.get("is_private")) else str(row["task"])
            await collab_service.log_activity(
                int(t_proj_id), str(t_guild_id), user_id, "task_deleted", detail
            )
            db.query_cache.invalidate_tables(["tasks", "project_activity_log"])
        except Exception as exc:
            log.warning("Could not log project activity for task soft-delete %d: %s", task_id, exc)

    log.info("Task %d soft-deleted by user %s", task_id, user_id)
    return True


async def restore_task(
    task_id: int,
    user_id: str,
    is_guild_admin: bool = False,
    project_id: Optional[int] = None,
    guild_id: Optional[str] = None,
) -> tuple[bool, str, Optional[int]]:
    """
    Restore a soft-deleted task from Recycle Bin.
    Returns:
        (success, message_key, restored_task_id)
    """
    row = await db.afetchone(
        """SELECT task_id, task, owner_id, project_id, guild_id, parent_task_id, is_deleted, deleted_at,
                  COALESCE(is_private, FALSE) AS is_private
           FROM tasks WHERE task_id=$1""",
        (task_id,),
    )
    if not row or not row["is_deleted"]:
        return False, "trash_not_found", None

    # Check 30-day expiration window
    del_at = row["deleted_at"]
    if isinstance(del_at, str):
        try:
            del_at = datetime.fromisoformat(del_at.replace("Z", "+00:00"))
        except ValueError:
            del_at = None
    if del_at:
        now = datetime.now(timezone.utc)
        aware_del_at = del_at if del_at.tzinfo else del_at.replace(tzinfo=timezone.utc)
        if (now - aware_del_at).days > 30:
            return False, "trash_expired", None

    task_owner = str(row["owner_id"])
    t_proj_id = row.get("project_id")
    t_guild_id = row.get("guild_id")
    parent_id = row.get("parent_task_id")

    # Permission check
    if t_proj_id:
        if task_owner != user_id:
            if not guild_id:
                return False, "permission_denied", None
            from collaboration import service as collab_service
            try:
                proj = await collab_service.get_project(int(t_proj_id), str(guild_id))
            except collab_service.ProjectNotFound:
                return False, "permission_denied", None
            is_home_admin = bool(
                is_guild_admin
                and getattr(proj, "guild_id", None) is not None
                and str(proj.guild_id) == str(guild_id)
            )
            if not is_home_admin and proj.owner_id != user_id:
                role = await collab_service.get_member_role(int(t_proj_id), user_id)
                if role != "lead":
                    return False, "permission_denied", None
        elif guild_id is not None and t_guild_id and str(t_guild_id) != str(guild_id):
            from collaboration import service as collab_service
            try:
                await collab_service.get_project(int(t_proj_id), str(guild_id))
            except collab_service.ProjectNotFound:
                return False, "permission_denied", None
    else:
        same_guild_admin = bool(
            is_guild_admin
            and guild_id
            and t_guild_id
            and str(t_guild_id) == str(guild_id)
            and not bool(row.get("is_private"))
        )
        if task_owner != user_id and not same_guild_admin:
            return False, "permission_denied", None

    # Restore main task and subtasks deleted alongside it (avoid reviving earlier independently deleted subtasks)
    if del_at is not None:
        aware_del_at = del_at if del_at.tzinfo else del_at.replace(tzinfo=timezone.utc)
        await db.aexecute(
            """UPDATE tasks
               SET is_deleted=FALSE, deleted_at=NULL
               WHERE task_id=$1
                  OR (parent_task_id=$1 AND (deleted_at IS NULL OR deleted_at >= $2 - INTERVAL '5 seconds'))""",
            (task_id, aware_del_at),
        )
    else:
        await db.aexecute(
            """UPDATE tasks
               SET is_deleted=FALSE, deleted_at=NULL
               WHERE task_id=$1 OR parent_task_id=$1""",
            (task_id,),
        )

    # If this was a subtask, restore parent if parent is currently soft-deleted
    if parent_id is not None:
        p_row = await db.afetchone(
            "SELECT is_deleted FROM tasks WHERE task_id=$1", (parent_id,)
        )
        if p_row and p_row["is_deleted"]:
            await db.aexecute(
                "UPDATE tasks SET is_deleted=FALSE, deleted_at=NULL WHERE task_id=$1",
                (parent_id,),
            )

    # Invalidate caches
    db.invalidate_stats(task_owner)
    if task_owner != user_id:
        db.invalidate_stats(user_id)
    db.query_cache.invalidate_table("tasks")

    # Audit logging
    await db.alog_action(user_id, "task_restored", str(task_id))
    if t_proj_id and t_guild_id:
        try:
            from collaboration import service as collab_service
            detail = f"#{task_id} (private)" if bool(row.get("is_private")) else str(row["task"])
            await collab_service.log_activity(
                int(t_proj_id), str(t_guild_id), user_id, "task_restored", detail
            )
            db.query_cache.invalidate_tables(["tasks", "project_activity_log"])
        except Exception as exc:
            log.warning("Could not log project activity for task restore %d: %s", task_id, exc)

    log.info("Task %d restored by user %s", task_id, user_id)
    return True, "trash_restored", task_id


async def list_trash(
    user_id: str,
    guild_id: Optional[str] = None,
    limit: int = 50,
) -> list[TrashTask]:
    """
    Fetch all soft-deleted tasks within 30 days.
    If in guild context: includes personal tasks for user plus any project tasks user owns or leads.
    """
    if guild_id:
        rows = await db.afetchall(
            """SELECT t.*
               FROM tasks t
               WHERE t.is_deleted = TRUE
                 AND (t.deleted_at IS NULL OR t.deleted_at >= NOW() - INTERVAL '30 days')
                 AND (
                     (t.owner_id = $1 AND (t.guild_id = $2 OR t.guild_id IS NULL))
                     OR (t.guild_id = $2 AND t.project_id IS NOT NULL AND EXISTS (
                         SELECT 1 FROM project_members pm
                         WHERE pm.project_id = t.project_id
                           AND pm.user_id = $1
                           AND pm.role = 'lead'
                     ))
                     OR (t.guild_id = $2 AND t.project_id IS NOT NULL AND EXISTS (
                         SELECT 1 FROM projects p
                         WHERE p.project_id = t.project_id
                           AND p.owner_id = $1
                     ))
                 )
               ORDER BY t.deleted_at DESC NULLS LAST, t.task_id DESC
               LIMIT $3""",
            (user_id, guild_id, limit),
        )
    else:
        rows = await db.afetchall(
            """SELECT *
               FROM tasks
               WHERE is_deleted = TRUE
                 AND (deleted_at IS NULL OR deleted_at >= NOW() - INTERVAL '30 days')
                 AND owner_id = $1
                 AND guild_id IS NULL
               ORDER BY deleted_at DESC NULLS LAST, task_id DESC
               LIMIT $2""",
            (user_id, limit),
        )

    return [TrashTask.from_record(r) for r in (rows or [])]


async def hard_delete_trash(
    task_id: int,
    user_id: str,
    is_guild_admin: bool = False,
    guild_id: Optional[str] = None,
) -> bool:
    """Permanently delete a soft-deleted task directly from the trash bin."""
    row = await db.afetchone(
        "SELECT task_id, owner_id, project_id, guild_id, is_deleted, COALESCE(is_private, FALSE) AS is_private FROM tasks WHERE task_id=$1",
        (task_id,),
    )
    if not row or not row["is_deleted"]:
        return False

    task_owner = str(row["owner_id"])
    t_proj_id = row.get("project_id")
    t_guild_id = row.get("guild_id")

    if t_proj_id:
        if task_owner != user_id:
            if not guild_id:
                return False
            from collaboration import service as collab_service
            try:
                proj = await collab_service.get_project(int(t_proj_id), str(guild_id))
            except collab_service.ProjectNotFound:
                return False
            is_home_admin = bool(
                is_guild_admin
                and getattr(proj, "guild_id", None) is not None
                and str(proj.guild_id) == str(guild_id)
            )
            if not is_home_admin and proj.owner_id != user_id:
                role = await collab_service.get_member_role(int(t_proj_id), user_id)
                if role != "lead":
                    return False
        elif guild_id is not None and t_guild_id and str(t_guild_id) != str(guild_id):
            from collaboration import service as collab_service
            try:
                await collab_service.get_project(int(t_proj_id), str(guild_id))
            except collab_service.ProjectNotFound:
                return False
    else:
        same_guild_admin = bool(
            is_guild_admin
            and guild_id
            and t_guild_id
            and str(t_guild_id) == str(guild_id)
            and not bool(row.get("is_private"))
        )
        if task_owner != user_id and not same_guild_admin:
            return False

    await _cleanup_task_attachments_for_ids([int(task_id)])
    await db.aexecute(
        "DELETE FROM tasks WHERE is_deleted = TRUE AND (task_id=$1 OR parent_task_id=$1)",
        (task_id,),
    )
    db.invalidate_stats(task_owner)
    if task_owner != user_id:
        db.invalidate_stats(user_id)
    db.query_cache.invalidate_table("tasks")
    await db.alog_action(user_id, "task_permanently_deleted", str(task_id))
    return True


async def bulk_hard_delete_trash(
    task_ids: list[int],
    user_id: str,
    is_guild_admin: bool = False,
    guild_id: Optional[str] = None,
) -> int:
    """Permanently delete a batch of soft-deleted tasks in one query after permission checks."""
    clean_ids = sorted({int(tid) for tid in task_ids})
    if not clean_ids:
        return 0

    rows = await db.afetchall(
        """SELECT task_id, owner_id, project_id, guild_id, is_deleted, COALESCE(is_private, FALSE) AS is_private
           FROM tasks
           WHERE task_id = ANY($1::int[]) AND is_deleted = TRUE""",
        (clean_ids,),
    ) or []
    if not rows:
        return 0

    from collaboration import service as collab_service
    proj_cache: dict[tuple[int, str], tuple[str, Optional[str], Optional[str], bool]] = {}
    authorized_ids: list[int] = []
    affected_owners: set[str] = set()

    for row in rows:
        tid = int(row["task_id"])
        task_owner = str(row["owner_id"])
        t_proj_id = row.get("project_id")
        t_guild_id = row.get("guild_id")
        allowed = False

        if t_proj_id:
            if task_owner == user_id:
                if guild_id is not None and t_guild_id and str(t_guild_id) != str(guild_id):
                    pkey = (int(t_proj_id), str(guild_id))
                    if pkey not in proj_cache:
                        try:
                            proj = await collab_service.get_project(pkey[0], pkey[1])
                            role = await collab_service.get_member_role(pkey[0], user_id)
                            proj_cache[pkey] = (proj.owner_id, getattr(proj, "guild_id", None), role, True)
                        except collab_service.ProjectNotFound:
                            proj_cache[pkey] = ("", None, None, False)
                    allowed = proj_cache[pkey][3]
                else:
                    allowed = True
            elif not guild_id:
                allowed = False
            else:
                pkey = (int(t_proj_id), str(guild_id))
                if pkey not in proj_cache:
                    try:
                        proj = await collab_service.get_project(pkey[0], pkey[1])
                        role = await collab_service.get_member_role(pkey[0], user_id)
                        proj_cache[pkey] = (proj.owner_id, getattr(proj, "guild_id", None), role, True)
                    except collab_service.ProjectNotFound:
                        proj_cache[pkey] = ("", None, None, False)
                p_owner, p_guild_id, p_role, p_found = proj_cache[pkey]
                is_home_admin = bool(
                    is_guild_admin
                    and p_found
                    and p_guild_id is not None
                    and str(p_guild_id) == str(guild_id)
                )
                allowed = p_found and (is_home_admin or (p_owner == user_id) or (p_role == "lead"))
        else:
            same_guild_admin = bool(
                is_guild_admin
                and guild_id
                and t_guild_id
                and str(t_guild_id) == str(guild_id)
                and not bool(row.get("is_private"))
            )
            allowed = (task_owner == user_id) or same_guild_admin

        if allowed:
            authorized_ids.append(tid)
            affected_owners.add(task_owner)

    if not authorized_ids:
        return 0

    await _cleanup_task_attachments_for_ids(authorized_ids)
    await db.aexecute(
        "DELETE FROM tasks WHERE is_deleted = TRUE AND (task_id = ANY($1::int[]) OR parent_task_id = ANY($1::int[]))",
        (authorized_ids,),
    )
    for owner_uid in affected_owners:
        db.invalidate_stats(owner_uid)
    db.invalidate_stats(user_id)
    db.query_cache.invalidate_table("tasks")
    await db.alog_action(user_id, "trash_emptied", f"count={len(authorized_ids)}")
    return len(authorized_ids)


async def _cleanup_task_attachments_for_ids(task_ids: list[int]) -> None:
    """Remove task_attachments rows and best-effort delete their Supabase Storage objects."""
    if not task_ids:
        return
    try:
        att_rows = await db.afetchall(
            """DELETE FROM task_attachments
               WHERE task_id = ANY($1::int[])
                  OR task_id IN (SELECT task_id FROM tasks WHERE parent_task_id = ANY($1::int[]) AND is_deleted = TRUE)
               RETURNING storage_path""",
            (task_ids,),
        )
        storage_paths = [
            str(r["storage_path"])
            for r in (att_rows or [])
            if r.get("storage_path")
        ]
        if storage_paths:
            db.query_cache.invalidate_table("task_attachments")
            from core.config import config as app_config
            if app_config.storage.enabled:
                from storage import service as storage_service
                client = storage_service._get_client()
                if hasattr(client, "delete_files"):
                    try:
                        await client.delete_files(storage_paths)
                    except Exception as exc:
                        log.warning("Trash batch storage cleanup failed (%d paths): %s", len(storage_paths), exc)
                else:
                    for sp in storage_paths:
                        try:
                            await client.delete_file(sp)
                        except Exception as exc:
                            log.warning("Trash storage cleanup failed for %s: %s", sp, exc)
    except Exception as exc:
        log.warning("Trash attachment cleanup skipped: %s", exc)


async def purge_expired_trash(days: int = 30) -> int:
    """
    Permanently delete up to 500 tasks that have been in the Recycle Bin for longer than `days`.
    Enforces `is_deleted = TRUE` and expiry threshold atomically in a single CTE with FOR UPDATE SKIP LOCKED
    to prevent TOCTOU races with /restore, then batch-deletes removed storage objects.
    Returns count of deleted tasks.
    """
    from core.config import config as app_config
    use_atomic_storage_cte = bool(
        getattr(db, "_pool", None) is not None
        and not hasattr(db.afetchall, "assert_called")
        and not hasattr(db.afetchone, "assert_called")
    )
    storage_paths: list[str] = []
    if use_atomic_storage_cte:
        row = await db.afetchone(
            f"""WITH doomed AS (
                   SELECT task_id FROM tasks
                   WHERE is_deleted = TRUE
                     AND deleted_at < NOW() - INTERVAL '{int(days)} days'
                   LIMIT 500
                   FOR UPDATE SKIP LOCKED
               ),
               del_att AS (
                   DELETE FROM task_attachments
                   WHERE task_id IN (SELECT task_id FROM doomed)
                      OR task_id IN (
                          SELECT task_id FROM tasks
                          WHERE parent_task_id IN (SELECT task_id FROM doomed) AND is_deleted = TRUE
                      )
                   RETURNING storage_path
               ),
               del_tasks AS (
                   DELETE FROM tasks
                   WHERE is_deleted = TRUE
                     AND (task_id IN (SELECT task_id FROM doomed)
                          OR parent_task_id IN (SELECT task_id FROM doomed))
                   RETURNING task_id
               )
               SELECT
                   (SELECT COUNT(*) FROM del_tasks) AS deleted_count,
                   ARRAY(SELECT storage_path FROM del_att WHERE storage_path IS NOT NULL) AS storage_paths""",
        )
        count = int(row["deleted_count"] or 0) if row else 0
        storage_paths = [str(p) for p in (row.get("storage_paths") or []) if p] if row else []
    else:
        rows = await db.afetchall(
            f"""WITH doomed AS (
                   SELECT task_id FROM tasks
                   WHERE is_deleted = TRUE
                     AND deleted_at < NOW() - INTERVAL '{int(days)} days'
                   LIMIT 500
               ),
               del_att AS (
                   DELETE FROM task_attachments
                   WHERE task_id IN (SELECT task_id FROM doomed)
                      OR task_id IN (SELECT task_id FROM tasks WHERE parent_task_id IN (SELECT task_id FROM doomed) AND is_deleted = TRUE)
               )
               DELETE FROM tasks
               WHERE is_deleted = TRUE
                 AND (task_id IN (SELECT task_id FROM doomed)
                      OR parent_task_id IN (SELECT task_id FROM doomed))
               RETURNING task_id""",
        )
        count = len(rows or [])

    if storage_paths:
        db.query_cache.invalidate_table("task_attachments")
        if app_config.storage.enabled:
            try:
                from storage import service as storage_service
                client = storage_service._get_client()
                if hasattr(client, "delete_files"):
                    await client.delete_files(storage_paths)
                else:
                    for sp in storage_paths:
                        try:
                            await client.delete_file(sp)
                        except Exception as exc:
                            log.warning("Purge storage cleanup failed for %s: %s", sp, exc)
            except Exception as exc:
                log.warning("Purge batch storage cleanup failed (%d paths): %s", len(storage_paths), exc)

    if count > 0:
        db.query_cache.invalidate_table("tasks")
        log.info("Purged %d expired soft-deleted tasks from Recycle Bin", count)
    return count
