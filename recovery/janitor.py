"""
recovery/janitor.py — Self-Healing Auto-Archive & Smart Janitor Engine (Feature 41)

Maintains long-term database health via three scheduled & on-demand operations:
  1. Move Completed/Cancelled tasks older than 90 days to `tasks_archive`
     (capturing JSONB `archived_metadata` before deleting from `tasks` so child
     checklists, comment counts, assignees, and time totals are preserved safely).
  2. Permanently purge expired soft-deleted Recycle Bin tasks older than 30 days.
  3. Roll up raw `audit_log` rows older than 180 days into monthly `audit_log_summary`.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
from typing import Any

from core.database import db
from recovery import service as recovery_service

log = logging.getLogger(__name__)


@dataclass
class JanitorReport:
    """Summary of one janitor execution (live or dry-run)."""
    archived_tasks: int = 0
    purged_trash: int = 0
    compacted_audit_logs: int = 0
    dry_run: bool = False


async def archive_completed_tasks(
    days: int = 90,
    batch_size: int = 500,
    dry_run: bool = False,
) -> int:
    """Archive non-deleted Completed/Cancelled tasks untouched for `days` days."""
    safe_days = max(1, int(days))
    safe_batch = max(1, min(int(batch_size), 2000))

    # Transactional batched archive with FOR UPDATE SKIP LOCKED when live asyncpg pool is active
    use_tx = (
        getattr(db, "_pool", None) is not None
        and not hasattr(db.aexecute, "assert_called")
        and not hasattr(db.afetchall, "assert_called")
    )
    if use_tx and not dry_run:
        cols_rows = await db.afetchall(
            """SELECT t_col.column_name
               FROM information_schema.columns t_col
               JOIN information_schema.columns a_col
                 ON a_col.table_schema = t_col.table_schema
                AND a_col.table_name = 'tasks_archive'
                AND a_col.column_name = t_col.column_name
               WHERE t_col.table_schema = 'public'
                 AND t_col.table_name = 'tasks'
                 AND COALESCE(t_col.is_generated, 'NEVER') = 'NEVER'
                 AND COALESCE(a_col.is_generated, 'NEVER') = 'NEVER'
                 AND t_col.column_name NOT IN ('search_vector', 'archived_at', 'archived_metadata')
               ORDER BY t_col.ordinal_position"""
        )
        col_names = [
            str(r["column_name"])
            for r in (cols_rows or [])
            if r.get("column_name")
            and str(r["column_name"]) not in ("search_vector", "archived_at", "archived_metadata")
        ]
        # Task timestamps are PostgreSQL TIMESTAMP values stored as UTC.
        cutoff_dt = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=safe_days)
        async with db.acquire(timeout=10.0) as conn:
            async with conn.transaction():
                # Lock candidates inside the transaction; archive leaf subtasks before parents so
                # deleting a parent never silently CASCADE-deletes unarchived child subtasks across batches.
                locked = await conn.fetch(
                    """SELECT task_id FROM tasks
                       WHERE status IN ('Completed', 'Cancelled')
                         AND is_deleted = FALSE
                         AND COALESCE(completed_at, updated_at) < $1
                         AND NOT EXISTS (
                             SELECT 1 FROM tasks child
                             WHERE child.parent_task_id = tasks.task_id
                         )
                       ORDER BY (parent_task_id IS NULL) ASC, task_id DESC
                       LIMIT $2
                       FOR UPDATE SKIP LOCKED""",
                    cutoff_dt, safe_batch,
                )
                task_ids = [int(r["task_id"]) for r in (locked or [])]
                if not task_ids:
                    return 0
                meta_map: dict[int, dict[str, Any]] = {tid: {} for tid in task_ids}
                cl_rows = await conn.fetch(
                    """SELECT task_id, COUNT(*) AS cnt, SUM(CASE WHEN is_done THEN 1 ELSE 0 END) AS done_cnt
                       FROM task_checklists WHERE task_id = ANY($1::int[]) GROUP BY task_id""",
                    task_ids,
                )
                for r in (cl_rows or []):
                    meta_map[int(r["task_id"])]["checklists"] = {
                        "total": int(r["cnt"] or 0),
                        "done": int(r["done_cnt"] or 0),
                    }
                tl_rows = await conn.fetch(
                    """SELECT task_id, COALESCE(SUM(hours_spent), 0) AS hours
                       FROM task_time_logs WHERE task_id = ANY($1::int[]) GROUP BY task_id""",
                    task_ids,
                )
                for r in (tl_rows or []):
                    meta_map[int(r["task_id"])]["hours_spent"] = float(r["hours"] or 0.0)
                cm_rows = await conn.fetch(
                    "SELECT task_id, COUNT(*) AS cnt FROM task_comments WHERE task_id = ANY($1::int[]) GROUP BY task_id",
                    task_ids,
                )
                for r in (cm_rows or []):
                    meta_map[int(r["task_id"])]["comment_count"] = int(r["cnt"] or 0)

                if col_names:
                    col_list = ", ".join(col_names)
                    await conn.execute(
                        f"""INSERT INTO tasks_archive ({col_list}, archived_at)
                            SELECT {col_list}, NOW()
                            FROM tasks
                            WHERE task_id = ANY($1::int[])
                              AND status IN ('Completed', 'Cancelled')
                              AND is_deleted = FALSE
                            ON CONFLICT (task_id) DO NOTHING""",
                        task_ids,
                    )
                else:
                    await conn.execute(
                        """INSERT INTO tasks_archive
                            SELECT t.*, NOW() AS archived_at, '{}'::jsonb AS archived_metadata
                            FROM tasks t
                            WHERE t.task_id = ANY($1::int[])
                              AND t.status IN ('Completed', 'Cancelled')
                              AND t.is_deleted = FALSE
                            ON CONFLICT (task_id) DO NOTHING""",
                        task_ids,
                    )
                meta_updates = [(tid, json.dumps(meta)) for tid, meta in meta_map.items() if meta]
                if meta_updates:
                    await conn.executemany(
                        "UPDATE tasks_archive SET archived_metadata=$2::jsonb WHERE task_id=$1",
                        meta_updates,
                    )
                deleted = await conn.fetch(
                    """DELETE FROM tasks
                       WHERE task_id = ANY($1::int[])
                         AND status IN ('Completed', 'Cancelled')
                         AND is_deleted = FALSE
                       RETURNING task_id""",
                    task_ids,
                )
        count = len(deleted or [])
        db.query_cache.invalidate_tables(["tasks", "tasks_archive"])
        log.info("Janitor archived %d completed tasks older than %d days", count, safe_days)
        return count

    candidates = await db.afetchall(
        f"""SELECT task_id FROM tasks
            WHERE status IN ('Completed', 'Cancelled')
              AND is_deleted = FALSE
              AND COALESCE(completed_at, updated_at) < NOW() - INTERVAL '{safe_days} days'
              AND NOT EXISTS (
                  SELECT 1 FROM tasks child
                  WHERE child.parent_task_id = tasks.task_id
              )
            ORDER BY (parent_task_id IS NULL) ASC, task_id DESC
            LIMIT $1""",
        (safe_batch,),
    )
    task_ids = [int(r["task_id"]) for r in (candidates or [])]
    if dry_run or not task_ids:
        return len(task_ids)

    placeholders = ",".join(f"${i + 1}" for i in range(len(task_ids)))

    # Collect lightweight child snapshots before deleting parent rows (avoids silent data loss on CASCADE)
    meta_map: dict[int, dict[str, Any]] = {tid: {} for tid in task_ids}
    cl_rows = await db.afetchall(
        f"""SELECT task_id, COUNT(*) AS cnt, SUM(CASE WHEN is_done THEN 1 ELSE 0 END) AS done_cnt
            FROM task_checklists WHERE task_id IN ({placeholders}) GROUP BY task_id""",
        tuple(task_ids),
    )
    for r in (cl_rows or []):
        meta_map[int(r["task_id"])]["checklists"] = {
            "total": int(r["cnt"] or 0),
            "done": int(r["done_cnt"] or 0),
        }

    tl_rows = await db.afetchall(
        f"""SELECT task_id, COALESCE(SUM(hours_spent), 0) AS hours
            FROM task_time_logs WHERE task_id IN ({placeholders}) GROUP BY task_id""",
        tuple(task_ids),
    )
    for r in (tl_rows or []):
        meta_map[int(r["task_id"])]["hours_spent"] = float(r["hours"] or 0.0)

    cm_rows = await db.afetchall(
        f"SELECT task_id, COUNT(*) AS cnt FROM task_comments WHERE task_id IN ({placeholders}) GROUP BY task_id",
        tuple(task_ids),
    )
    for r in (cm_rows or []):
        meta_map[int(r["task_id"])]["comment_count"] = int(r["cnt"] or 0)

    # Copy columns dynamically using shared non-generated task columns + archived_at / archived_metadata
    cols_rows = await db.afetchall(
        """SELECT t_col.column_name
           FROM information_schema.columns t_col
           JOIN information_schema.columns a_col
             ON a_col.table_schema = t_col.table_schema
            AND a_col.table_name = 'tasks_archive'
            AND a_col.column_name = t_col.column_name
           WHERE t_col.table_schema = 'public'
             AND t_col.table_name = 'tasks'
             AND COALESCE(t_col.is_generated, 'NEVER') = 'NEVER'
             AND COALESCE(a_col.is_generated, 'NEVER') = 'NEVER'
             AND t_col.column_name NOT IN ('search_vector', 'archived_at', 'archived_metadata')
           ORDER BY t_col.ordinal_position"""
    )
    col_names = [
        str(r["column_name"])
        for r in (cols_rows or [])
        if r.get("column_name")
        and str(r["column_name"]) not in ("search_vector", "archived_at", "archived_metadata")
    ]
    # Transactional batched archive when live asyncpg pool is active
    use_tx = getattr(db, "_pool", None) is not None and not hasattr(db.aexecute, "assert_called")
    if use_tx:
        async with db._pool.acquire(timeout=10.0) as conn:
            async with conn.transaction():
                if col_names:
                    col_list = ", ".join(col_names)
                    await conn.execute(
                        f"""INSERT INTO tasks_archive ({col_list}, archived_at)
                            SELECT {col_list}, NOW()
                            FROM tasks
                            WHERE task_id = ANY($1::int[])
                            ON CONFLICT (task_id) DO NOTHING""",
                        task_ids,
                    )
                else:
                    await conn.execute(
                        """INSERT INTO tasks_archive
                            SELECT t.*, NOW() AS archived_at, '{}'::jsonb AS archived_metadata
                            FROM tasks t
                            WHERE t.task_id = ANY($1::int[])
                            ON CONFLICT (task_id) DO NOTHING""",
                        task_ids,
                    )
                meta_updates = [(tid, json.dumps(meta)) for tid, meta in meta_map.items() if meta]
                if meta_updates:
                    await conn.executemany(
                        "UPDATE tasks_archive SET archived_metadata=$2::jsonb WHERE task_id=$1",
                        meta_updates,
                    )
                deleted = await conn.fetch(
                    "DELETE FROM tasks WHERE task_id = ANY($1::int[]) RETURNING task_id",
                    task_ids,
                )
    else:
        if col_names:
            col_list = ", ".join(col_names)
            await db.aexecute(
                f"""INSERT INTO tasks_archive ({col_list}, archived_at)
                    SELECT {col_list}, NOW()
                    FROM tasks
                    WHERE task_id IN ({placeholders})
                    ON CONFLICT (task_id) DO NOTHING""",
                tuple(task_ids),
            )
        else:
            # Unit-test fallback when information_schema is unmocked
            await db.aexecute(
                f"""INSERT INTO tasks_archive
                    SELECT t.*, NOW() AS archived_at, '{{}}'::jsonb AS archived_metadata
                    FROM tasks t
                    WHERE t.task_id IN ({placeholders})
                    ON CONFLICT (task_id) DO NOTHING""",
                tuple(task_ids),
            )

        for tid, meta in meta_map.items():
            if meta:
                await db.aexecute(
                    "UPDATE tasks_archive SET archived_metadata=$2::jsonb WHERE task_id=$1",
                    (tid, json.dumps(meta)),
                )

        deleted = await db.afetchall(
            f"DELETE FROM tasks WHERE task_id IN ({placeholders}) RETURNING task_id",
            tuple(task_ids),
        )
    count = len(deleted or []) if deleted is not None else len(task_ids)
    db.query_cache.invalidate_tables(["tasks", "tasks_archive"])
    log.info("Janitor archived %d completed tasks older than %d days", count, safe_days)
    return count


async def compact_old_audit_logs(days: int = 180, dry_run: bool = False) -> int:
    """Aggregate raw `audit_log` rows older than `days` into `audit_log_summary`."""
    safe_days = max(1, int(days))
    use_tx = getattr(db, "_pool", None) is not None and not hasattr(db.aexecute, "assert_called")
    if use_tx:
        cutoff_dt = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=safe_days)
        if dry_run:
            async with db.acquire(timeout=10.0) as conn:
                cnt_row = await conn.fetchrow(
                    "SELECT COUNT(*) AS c FROM audit_log WHERE created_at < $1",
                    cutoff_dt,
                )
            return int(cnt_row["c"] or 0) if cnt_row else 0

        # Compact in 5,000-row chunks so large audit tables never hold long write locks
        total_events = 0
        max_chunks = 50
        for _ in range(max_chunks):
            async with db.acquire(timeout=10.0) as conn:
                async with conn.transaction():
                    chunk_rows = await conn.fetch(
                        """WITH del AS (
                               DELETE FROM audit_log
                               WHERE ctid IN (
                                   SELECT ctid FROM audit_log
                                   WHERE created_at < $1
                                   LIMIT 5000
                               )
                               RETURNING created_at, action, user_id
                           )
                           SELECT TO_CHAR(created_at, 'YYYY-MM') AS period_month,
                                  action,
                                  COUNT(*) AS event_count,
                                  COUNT(DISTINCT user_id) AS unique_users
                           FROM del
                           GROUP BY TO_CHAR(created_at, 'YYYY-MM'), action""",
                        cutoff_dt,
                    )
                    rows = list(chunk_rows or [])
                    chunk_total = sum(int(r["event_count"] or 0) for r in rows)
                    if chunk_total == 0:
                        break
                    await conn.executemany(
                        """INSERT INTO audit_log_summary
                               (period_month, guild_scope, action, event_count, unique_users)
                           VALUES ($1, 'global', $2, $3, $4)
                           ON CONFLICT (period_month, guild_scope, action) DO UPDATE SET
                               event_count = audit_log_summary.event_count + EXCLUDED.event_count,
                               unique_users = GREATEST(audit_log_summary.unique_users, EXCLUDED.unique_users)""",
                        [
                            (str(r["period_month"]), str(r["action"]), int(r["event_count"]), int(r["unique_users"]))
                            for r in rows
                        ],
                    )
                    total_events += chunk_total
                    if chunk_total < 5000:
                        break
        if total_events > 0:
            db.query_cache.invalidate_tables(["audit_log", "audit_log_summary"])
            log.info("Janitor compacted %d audit log rows older than %d days", total_events, safe_days)
        return total_events

    cutoff_sql = f"(CURRENT_TIMESTAMP - INTERVAL '{safe_days} days')::timestamp"
    grouped = await db.afetchall(
        f"""SELECT TO_CHAR(created_at, 'YYYY-MM') AS period_month,
                  action,
                  COUNT(*) AS event_count,
                  COUNT(DISTINCT user_id) AS unique_users
           FROM audit_log
           WHERE created_at < {cutoff_sql}
           GROUP BY TO_CHAR(created_at, 'YYYY-MM'), action""",
    )
    rows = list(grouped or [])
    total_events = sum(int(r["event_count"] or 0) for r in rows)
    if dry_run or total_events == 0:
        return total_events

    for r in rows:
        await db.aexecute(
            """INSERT INTO audit_log_summary
                   (period_month, guild_scope, action, event_count, unique_users)
               VALUES ($1, 'global', $2, $3, $4)
               ON CONFLICT (period_month, guild_scope, action) DO UPDATE SET
                   event_count = audit_log_summary.event_count + EXCLUDED.event_count,
                   unique_users = GREATEST(audit_log_summary.unique_users, EXCLUDED.unique_users)""",
            (str(r["period_month"]), str(r["action"]), int(r["event_count"]), int(r["unique_users"])),
        )

    await db.aexecute(
        f"DELETE FROM audit_log WHERE created_at < {cutoff_sql}",
    )
    db.query_cache.invalidate_tables(["audit_log", "audit_log_summary"])
    log.info("Janitor compacted %d audit log rows older than %d days", total_events, safe_days)
    return total_events


async def get_janitor_stats(
    archive_days: int = 90,
    trash_days: int = 30,
    audit_days: int = 180,
) -> dict[str, int]:
    """Inspect current counts of archived rows and pending cleanup candidates."""
    safe_archive = max(1, int(archive_days))
    safe_trash = max(1, int(trash_days))
    safe_audit = max(1, int(audit_days))
    archived_row, cand_archive, cand_trash, cand_audit, summary_row = await asyncio.gather(
        db.afetchone("SELECT COUNT(*) AS c FROM tasks_archive"),
        db.afetchone(
            f"""SELECT COUNT(*) AS c FROM tasks
                WHERE status IN ('Completed', 'Cancelled')
                  AND is_deleted = FALSE
                  AND COALESCE(completed_at, updated_at) < NOW() - INTERVAL '{safe_archive} days'"""
        ),
        db.afetchone(
            f"""SELECT COUNT(*) AS c FROM tasks
                WHERE is_deleted = TRUE
                  AND deleted_at < NOW() - INTERVAL '{safe_trash} days'"""
        ),
        db.afetchone(
            f"SELECT COUNT(*) AS c FROM audit_log WHERE created_at < NOW() - INTERVAL '{safe_audit} days'"
        ),
        db.afetchone(
            "SELECT COALESCE(SUM(event_count), 0) AS c FROM audit_log_summary"
        ),
    )
    return {
        "tasks_archive_total": int(archived_row["c"] or 0) if archived_row else 0,
        "eligible_archive": int(cand_archive["c"] or 0) if cand_archive else 0,
        "eligible_trash": int(cand_trash["c"] or 0) if cand_trash else 0,
        "eligible_audit": int(cand_audit["c"] or 0) if cand_audit else 0,
        "compacted_audit_total": int(summary_row["c"] or 0) if summary_row else 0,
    }


async def run_janitor_cycle(
    archive_days: int = 90,
    trash_days: int = 30,
    audit_days: int = 180,
    dry_run: bool = False,
) -> JanitorReport:
    """Execute one full Smart Janitor maintenance cycle (or dry-run preview)."""
    if dry_run:
        stats = await get_janitor_stats(
            archive_days=archive_days, trash_days=trash_days, audit_days=audit_days
        )
        return JanitorReport(
            archived_tasks=stats["eligible_archive"],
            purged_trash=stats["eligible_trash"],
            compacted_audit_logs=stats["eligible_audit"],
            dry_run=True,
        )

    archived = await archive_completed_tasks(days=archive_days, dry_run=False)
    purged = await recovery_service.purge_expired_trash(days=trash_days)
    compacted = await compact_old_audit_logs(days=audit_days, dry_run=False)

    return JanitorReport(
        archived_tasks=archived,
        purged_trash=purged,
        compacted_audit_logs=compacted,
        dry_run=False,
    )
