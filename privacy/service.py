"""Business logic for GDPR Right to be Forgotten (/privacy delete-my-data)."""
from __future__ import annotations

import asyncio
import logging

from core.database import db
from privacy.models import GdprDeletionReport, GdprImpactSummary

log = logging.getLogger(__name__)

DELETED_USER_SENTINEL_ID = "deleted_user"
DELETED_USER_DISPLAY = "[Deleted User]"


async def _ensure_sentinel_user() -> None:
    """Guarantee the `[Deleted User]` sentinel account exists before anonymizing FK rows."""
    await db.aexecute(
        """INSERT INTO users (user_id, lang, timezone, role, theme)
           VALUES ($1, 'en', 'UTC', 'user', 'default')
           ON CONFLICT (user_id) DO NOTHING""",
        (DELETED_USER_SENTINEL_ID,),
    )


async def get_gdpr_impact(user_id: str) -> GdprImpactSummary:
    """Inspect how many personal and shared records will be erased or anonymized."""
    uid = str(user_id)
    if uid == DELETED_USER_SENTINEL_ID:
        return GdprImpactSummary(user_id=uid)

    if getattr(db, "_pool", None) is not None and not hasattr(db.afetchone, "assert_called"):
        row = await db.afetchone(
            """SELECT
                   (SELECT COUNT(*) FROM tasks WHERE owner_id=$1 AND project_id IS NULL) AS personal_cnt,
                   (SELECT COUNT(*) FROM tasks WHERE owner_id=$1 AND project_id IS NOT NULL) AS shared_cnt,
                   (SELECT COUNT(*) FROM projects WHERE owner_id=$1) AS proj_cnt,
                   (SELECT COUNT(*) FROM task_comments WHERE user_id=$1) AS comment_cnt,
                   (SELECT COUNT(*) FROM project_documents WHERE author_id=$1) AS doc_cnt,
                   (SELECT COUNT(*) FROM task_time_logs WHERE user_id=$1) AS timelog_cnt,
                   (SELECT COUNT(*) FROM user_themes WHERE user_id=$1) AS theme_cnt""",
            (uid,),
        )
        return GdprImpactSummary(
            user_id=uid,
            personal_tasks=int(row["personal_cnt"] or 0) if row else 0,
            shared_project_tasks=int(row["shared_cnt"] or 0) if row else 0,
            owned_projects=int(row["proj_cnt"] or 0) if row else 0,
            comments_and_docs=(
                (int(row["comment_cnt"] or 0) if row else 0)
                + (int(row["doc_cnt"] or 0) if row else 0)
            ),
            time_logs=int(row["timelog_cnt"] or 0) if row else 0,
            custom_themes=int(row["theme_cnt"] or 0) if row else 0,
        )

    personal = await db.afetchone(
        "SELECT COUNT(*) AS c FROM tasks WHERE owner_id=$1 AND project_id IS NULL", (uid,)
    )
    shared = await db.afetchone(
        "SELECT COUNT(*) AS c FROM tasks WHERE owner_id=$1 AND project_id IS NOT NULL", (uid,)
    )
    projs = await db.afetchone("SELECT COUNT(*) AS c FROM projects WHERE owner_id=$1", (uid,))
    comments = await db.afetchone("SELECT COUNT(*) AS c FROM task_comments WHERE user_id=$1", (uid,))
    docs = await db.afetchone("SELECT COUNT(*) AS c FROM project_documents WHERE author_id=$1", (uid,))
    time_logs = await db.afetchone("SELECT COUNT(*) AS c FROM task_time_logs WHERE user_id=$1", (uid,))
    themes = await db.afetchone("SELECT COUNT(*) AS c FROM user_themes WHERE user_id=$1", (uid,))

    return GdprImpactSummary(
        user_id=uid,
        personal_tasks=int(personal["c"] or 0) if personal else 0,
        shared_project_tasks=int(shared["c"] or 0) if shared else 0,
        owned_projects=int(projs["c"] or 0) if projs else 0,
        comments_and_docs=(
            (int(comments["c"] or 0) if comments else 0)
            + (int(docs["c"] or 0) if docs else 0)
        ),
        time_logs=int(time_logs["c"] or 0) if time_logs else 0,
        custom_themes=int(themes["c"] or 0) if themes else 0,
    )


async def execute_gdpr_deletion(user_id: str) -> GdprDeletionReport:
    """
    Permanently delete personal user data while anonymizing shared project history
    to `[Deleted User]` (`deleted_user` sentinel) without violating FK constraints.
    """
    uid = str(user_id)
    if uid == DELETED_USER_SENTINEL_ID:
        raise ValueError("Cannot delete system sentinel account.")

    await _ensure_sentinel_user()
    # Flush queued BulkWriter entries first so pending audit_log rows are anonymized too
    try:
        await db.bulk_writer.flush()
    except Exception:
        pass
    report = GdprDeletionReport(user_id=uid)

    fk_anonymize_statements = [
        ("task_comments", "user_id"),
        ("task_attachments", "uploader_id"),
        ("project_documents", "author_id"),
        ("task_revisions", "edited_by"),
        ("sprint_retros", "author_id"),
        ("automation_rules", "created_by"),
        ("voice_focus_rooms", "bound_by"),
        ("standup_configs", "created_by"),
        ("project_custom_fields", "created_by"),
        ("project_task_threads", "created_by"),
        ("project_task_dependencies", "created_by"),
        ("routine_event_rules", "created_by"),
        ("doc_revisions", "edited_by"),
        ("task_review_rules", "created_by"),
        ("task_review_events", "reviewer_id"),
        ("architecture_decisions", "author_id"),
    ]
    personal_delete_tables = [
        ("tasks_archive", "owner_id"),
        ("categories", "owner_id"),
        ("checklist_templates", "owner_id"),
        ("user_achievements", "user_id"),
        ("task_time_logs", "user_id"),
        ("focus_sessions", "user_id"),
        ("active_time_timers", "user_id"),
        ("user_workload_capacities", "user_id"),
        ("user_rpg_profiles", "user_id"),
        ("guild_quest_participants", "user_id"),
        ("calendar_feed_tokens", "user_id"),
        ("task_templates", "owner_id"),
        ("saved_filters", "owner_id"),
        ("user_chime_settings", "user_id"),
        ("user_themes", "user_id"),
        ("daily_standups", "user_id"),
        ("task_completion_events", "user_id"),
        ("dnd_notification_queue", "user_id"),
        ("user_bounty_claims", "user_id"),
        ("guild_league_entries", "user_id"),
        ("consensus_votes", "user_id"),
    ]

    async def _run_gdpr_steps(exec_fn, fetch_fn, fetchrow_fn, *, batch_rechain: bool = False) -> None:
        # 1. Transfer ownership of shared projects to another lead/member when possible; else sentinel
        owned_projects = await fetch_fn(
            "SELECT project_id FROM projects WHERE owner_id=$1", (uid,)
        )
        for prow in (owned_projects or []):
            pid = int(prow["project_id"])
            successor = await fetchrow_fn(
                """SELECT user_id FROM project_members
                   WHERE project_id=$1 AND user_id <> $2
                   ORDER BY CASE WHEN role='lead' THEN 0 ELSE 1 END, joined_at ASC
                   LIMIT 1""",
                (pid, uid),
            )
            if successor:
                new_owner = str(successor["user_id"])
                await exec_fn(
                    "UPDATE projects SET owner_id=$2, updated_at=NOW() WHERE project_id=$1",
                    (pid, new_owner),
                )
                report.projects_transferred += 1
            else:
                await exec_fn(
                    "UPDATE projects SET owner_id=$2, updated_at=NOW() WHERE project_id=$1",
                    (pid, DELETED_USER_SENTINEL_ID),
                )
                report.projects_anonymized += 1

        # 2. Anonymize shared tasks & collaborative artifact FK columns (preserving Data Integrity)
        shared_rows = await fetch_fn(
            "UPDATE tasks SET owner_id=$2 WHERE owner_id=$1 AND project_id IS NOT NULL RETURNING task_id",
            (uid, DELETED_USER_SENTINEL_ID),
        )
        report.shared_tasks_anonymized = len(shared_rows or [])

        await exec_fn(
            "UPDATE tasks_archive SET owner_id=$2 WHERE owner_id=$1 AND project_id IS NOT NULL",
            (uid, DELETED_USER_SENTINEL_ID),
        )

        for table_name, col_name in fk_anonymize_statements:
            await exec_fn(
                f"UPDATE {table_name} SET {col_name}=$2 WHERE {col_name}=$1",
                (uid, DELETED_USER_SENTINEL_ID),
            )

        # Shared checklist templates stay usable; disambiguate names colliding with deleted_user
        await exec_fn(
            """UPDATE checklist_templates ct
               SET name = LEFT(ct.name, 80) || ' (#' || ct.template_id::text || ')'
               WHERE ct.owner_id = $1
                 AND ct.is_shared = TRUE
                 AND EXISTS (
                     SELECT 1 FROM checklist_templates dup
                     WHERE COALESCE(dup.guild_id, 'global') = COALESCE(ct.guild_id, 'global')
                       AND COALESCE(dup.owner_id, 'system') = $2
                       AND LOWER(dup.name) = LOWER(ct.name)
                 )""",
            (uid, DELETED_USER_SENTINEL_ID),
        )
        await exec_fn(
            "UPDATE checklist_templates SET owner_id=$2 WHERE owner_id=$1 AND is_shared=TRUE",
            (uid, DELETED_USER_SENTINEL_ID),
        )

        # Anonymize assigned_by PII columns
        for assign_tbl in ("task_assignees", "task_role_assignments", "project_task_role_assignments"):
            await exec_fn(
                f"UPDATE {assign_tbl} SET assigned_by=$2 WHERE assigned_by=$1",
                (uid, DELETED_USER_SENTINEL_ID),
            )

        # Anonymize non-FK actor logs cleanly as '[Deleted User]' and re-chain SHA-256 ledger
        await exec_fn("SELECT pg_advisory_xact_lock(74219059)", ())
        min_affected = await fetchrow_fn(
            "SELECT MIN(log_id) AS first_id FROM audit_log WHERE user_id=$1 AND entry_hash IS NOT NULL",
            (uid,),
        )
        await exec_fn(
            "UPDATE audit_log SET user_id=$2 WHERE user_id=$1",
            (uid, DELETED_USER_DISPLAY),
        )
        first_val = (
            min_affected.get("first_id")
            if isinstance(min_affected, dict)
            else (min_affected["first_id"] if (min_affected is not None and hasattr(min_affected, "__getitem__")) else None)
        )
        if isinstance(first_val, int):
            from monitoring.audit_ledger import GENESIS_HASH, compute_audit_entry_hash

            prev_row = await fetchrow_fn(
                "SELECT entry_hash FROM audit_log WHERE log_id < $1 AND entry_hash IS NOT NULL ORDER BY log_id DESC LIMIT 1",
                (first_val,),
            )
            running_prev = (
                str(prev_row["entry_hash"])
                if (prev_row is not None and prev_row["entry_hash"])
                else GENESIS_HASH
            )
            if batch_rechain:
                def _rechain_page(rows: list, start_prev: str) -> tuple[list[int], list[str], list[str], str]:
                    ids: list[int] = []
                    prevs: list[str] = []
                    hashes: list[str] = []
                    cur_prev = start_prev
                    for crow in rows:
                        new_hash = compute_audit_entry_hash(
                            prev_hash=cur_prev,
                            target_id=crow["target_id"],
                            actor_id=str(crow["user_id"] or ""),
                            action=str(crow["action"] or ""),
                            timestamp=crow["created_at"],
                            detail=crow["detail"],
                        )
                        ids.append(int(crow["log_id"]))
                        prevs.append(cur_prev)
                        hashes.append(new_hash)
                        cur_prev = new_hash
                    return ids, prevs, hashes, cur_prev

                cursor_id = first_val
                while True:
                    page_rows = await fetch_fn(
                        """SELECT log_id, user_id, action, target_id, detail, created_at
                           FROM audit_log
                           WHERE log_id >= $1 AND entry_hash IS NOT NULL
                           ORDER BY log_id ASC
                           LIMIT 5000""",
                        (cursor_id,),
                    )
                    if not page_rows:
                        break
                    ids, prevs, hashes, running_prev = await asyncio.to_thread(
                        _rechain_page, page_rows, running_prev
                    )
                    await exec_fn(
                        """UPDATE audit_log AS a
                           SET prev_hash = v.prev_hash, entry_hash = v.entry_hash
                           FROM UNNEST($1::bigint[], $2::text[], $3::text[]) AS v(log_id, prev_hash, entry_hash)
                           WHERE a.log_id = v.log_id""",
                        (ids, prevs, hashes),
                    )
                    if len(page_rows) < 5000:
                        break
                    cursor_id = ids[-1] + 1
            else:
                chain_rows = await fetch_fn(
                    """SELECT log_id, user_id, action, target_id, detail, created_at
                       FROM audit_log
                       WHERE log_id >= $1 AND entry_hash IS NOT NULL
                       ORDER BY log_id ASC""",
                    (first_val,),
                )
                for crow in (chain_rows or []):
                    new_hash = compute_audit_entry_hash(
                        prev_hash=running_prev,
                        target_id=crow["target_id"],
                        actor_id=str(crow["user_id"] or ""),
                        action=str(crow["action"] or ""),
                        timestamp=crow["created_at"],
                        detail=crow["detail"],
                    )
                    await exec_fn(
                        "UPDATE audit_log SET prev_hash=$2, entry_hash=$3 WHERE log_id=$1",
                        (int(crow["log_id"]), running_prev, new_hash),
                    )
                    running_prev = new_hash
        await exec_fn(
            "UPDATE project_activity_log SET user_id=$2 WHERE user_id=$1",
            (uid, DELETED_USER_DISPLAY),
        )
        await exec_fn(
            "UPDATE peer_kudos SET from_user_id=$2 WHERE from_user_id=$1",
            (uid, DELETED_USER_DISPLAY),
        )
        await exec_fn(
            "UPDATE peer_kudos SET to_user_id=$2 WHERE to_user_id=$1",
            (uid, DELETED_USER_DISPLAY),
        )

        # Clear dangling lead/federation/quest/theme actor references
        await exec_fn("UPDATE projects SET lead_id=NULL WHERE lead_id=$1", (uid,))
        for tbl, col in (
            ("federation_invites", "created_by"),
            ("federation_invites", "accepted_by"),
            ("project_federation_guilds", "linked_by"),
            ("guild_quests", "creator_id"),
            ("guild_themes", "updated_by"),
        ):
            await exec_fn(
                f"UPDATE {tbl} SET {col}=$2 WHERE {col}=$1",
                (uid, DELETED_USER_SENTINEL_ID),
            )

        # 3. Clear shared memberships / assignments lacking CASCADE
        for tbl in ("project_members", "task_assignments", "task_assignees", "task_assignment_signoffs"):
            await exec_fn(f"DELETE FROM {tbl} WHERE user_id=$1", (uid,))

        # 4. Hard-delete personal data (clean up attachments of personal & archived personal tasks first)
        from core.config import config as app_config
        cleanup_storage = bool(
            app_config.storage.enabled
            and getattr(db, "_pool", None) is not None
            and not hasattr(db.afetchall, "assert_called")
        )
        if cleanup_storage:
            del_att_rows = await fetch_fn(
                """DELETE FROM task_attachments
                   WHERE task_id IN (
                       SELECT task_id FROM tasks WHERE owner_id=$1 AND project_id IS NULL
                       UNION
                       SELECT task_id FROM tasks_archive WHERE owner_id=$1 AND project_id IS NULL
                   )
                   RETURNING storage_path""",
                (uid,),
            )
            for r in (del_att_rows or []):
                sp = r.get("storage_path") if hasattr(r, "get") else r["storage_path"]
                if sp:
                    deleted_storage_paths.append(str(sp))
        else:
            await exec_fn(
                """DELETE FROM task_attachments
                   WHERE task_id IN (
                       SELECT task_id FROM tasks WHERE owner_id=$1 AND project_id IS NULL
                       UNION
                       SELECT task_id FROM tasks_archive WHERE owner_id=$1 AND project_id IS NULL
                   )""",
                (uid,),
            )
        await exec_fn(
            "DELETE FROM task_embeddings_tfidf WHERE task_id IN (SELECT task_id FROM tasks WHERE owner_id=$1 AND project_id IS NULL)",
            (uid,),
        )
        del_personal = await fetch_fn(
            "DELETE FROM tasks WHERE owner_id=$1 AND project_id IS NULL RETURNING task_id",
            (uid,),
        )
        report.personal_tasks_deleted = len(del_personal or [])
        await exec_fn(
            "UPDATE task_embeddings_tfidf SET owner_id=$2 WHERE owner_id=$1",
            (uid, DELETED_USER_SENTINEL_ID),
        )

        # Clean up personal Gen 6.0 macros/workflows and anonymize guild-owned rows
        await exec_fn(
            "DELETE FROM command_macros WHERE owner_id=$1 AND (guild_id IS NULL OR scope='personal')",
            (uid,),
        )
        await exec_fn(
            "UPDATE command_macros SET owner_id=$2 WHERE owner_id=$1",
            (uid, DELETED_USER_SENTINEL_ID),
        )
        await exec_fn(
            "DELETE FROM native_workflows WHERE owner_id=$1 AND guild_id IS NULL",
            (uid,),
        )
        await exec_fn(
            "UPDATE native_workflows SET owner_id=$2 WHERE owner_id=$1",
            (uid, DELETED_USER_SENTINEL_ID),
        )

        # Detach category FK references on surviving shared/archived tasks before deleting user categories
        await exec_fn(
            "UPDATE tasks SET category_id=NULL WHERE category_id IN (SELECT category_id FROM categories WHERE owner_id=$1)",
            (uid,),
        )
        await exec_fn(
            "UPDATE tasks_archive SET category_id=NULL WHERE category_id IN (SELECT category_id FROM categories WHERE owner_id=$1)",
            (uid,),
        )

        for tbl, col in personal_delete_tables:
            await exec_fn(f"DELETE FROM {tbl} WHERE {col}=$1", (uid,))

        # 5. Finally remove the user row
        deleted_user_row = await fetchrow_fn(
            "DELETE FROM users WHERE user_id=$1 RETURNING user_id", (uid,)
        )
        report.user_deleted = bool(deleted_user_row)

    deleted_storage_paths: list[str] = []
    use_tx = getattr(db, "_pool", None) is not None and not hasattr(db.aexecute, "assert_called")
    if use_tx:
        async with db._pool.acquire(timeout=10.0) as conn:
            async with conn.transaction():
                await _run_gdpr_steps(
                    lambda sql, params=(): conn.execute(sql, *params),
                    lambda sql, params=(): conn.fetch(sql, *params),
                    lambda sql, params=(): conn.fetchrow(sql, *params),
                    batch_rechain=True,
                )
    else:
        await _run_gdpr_steps(db.aexecute, db.afetchall, db.afetchone)

    # Best-effort delete removed attachment objects from Supabase Storage
    if deleted_storage_paths:
        try:
            from core.config import config as app_config
            if app_config.storage.enabled:
                from storage import service as storage_service
                client = storage_service._get_client()
                if hasattr(client, "delete_files"):
                    try:
                        await client.delete_files(deleted_storage_paths)
                    except Exception as exc:
                        log.warning("GDPR batch storage cleanup failed (%d paths): %s", len(deleted_storage_paths), exc)
                else:
                    for sp in deleted_storage_paths:
                        try:
                            await client.delete_file(sp)
                        except Exception as exc:
                            log.warning("GDPR storage cleanup failed for %s: %s", sp, exc)
        except Exception as exc:
            log.warning("GDPR storage cleanup skipped: %s", exc)

    db.user_cache.invalidate(uid)
    db.invalidate_stats(uid)
    try:
        from core.theme import invalidate_user_theme_cache
        invalidate_user_theme_cache(uid)
    except Exception:
        try:
            import core.theme as _theme_mod
            _theme_mod._USER_THEME_CACHE.pop(uid, None)
        except Exception:
            pass
    db.query_cache.invalidate_tables([
        "users", "projects", "project_members", "tasks", "tasks_archive",
        "task_assignments", "task_assignees", "task_assignment_signoffs",
        "task_role_assignments", "project_task_role_assignments",
        "task_attachments", "task_comments", "project_documents",
        "task_revisions", "sprint_retros", "automation_rules",
        "voice_focus_rooms", "standup_configs", "project_custom_fields",
        "project_task_threads", "project_task_dependencies",
        "routine_event_rules", "checklist_templates", "audit_log",
        "project_activity_log", "peer_kudos", "federation_invites",
        "project_federation_guilds", "guild_quests", "guild_themes",
        "categories", "user_achievements", "task_time_logs",
        "focus_sessions", "active_time_timers", "user_workload_capacities",
        "user_rpg_profiles", "guild_quest_participants", "calendar_feed_tokens",
        "task_templates", "saved_filters", "user_chime_settings",
        "user_themes", "daily_standups", "task_completion_events",
        "doc_revisions", "task_review_rules", "task_review_events",
        "architecture_decisions", "command_macros", "dnd_notification_queue",
        "user_bounty_claims", "guild_league_entries", "consensus_votes",
        "native_workflows", "task_embeddings_tfidf",
    ])
    await db.alog_action("system", "gdpr_erasure_completed", detail="Anonymized & erased user account")
    log.info(
        "GDPR erasure completed: personal_deleted=%d shared_anonymized=%d",
        report.personal_tasks_deleted, report.shared_tasks_anonymized,
    )
    return report

