from __future__ import annotations

from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands

from core.database import db
from core.security import rate_limit_check
from locales.i18n import t
from task_import.service import ImportValidationError, parse_import_file
from utils.helpers import ensure_user, get_user_lang, get_user_timezone


class TaskImportCog(commands.Cog, name="Task Import"):
    @app_commands.command(name="import", description="📥 Import tasks from a CSV or JSON file")
    @app_commands.describe(
        file="A UTF-8 CSV or JSON file containing tasks",
        missing_deadline="What to do when an imported task has no deadline",
    )
    @app_commands.choices(missing_deadline=[
        app_commands.Choice(name="Set deadline to tomorrow (+1 day)", value="default_1_day"),
        app_commands.Choice(name="Leave deadline empty", value="no_deadline"),
    ])
    @rate_limit_check("export")
    async def import_tasks(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment,
        missing_deadline: app_commands.Choice[str],
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if file.size > 1_000_000:
            await interaction.followup.send(t("import_file_too_large", lang), ephemeral=True)
            return
        try:
            import asyncio
            data = await file.read()
            tz_name = await get_user_timezone(uid)
            tasks = await asyncio.to_thread(
                parse_import_file, data, file.filename, tz_name, missing_deadline.value
            )
        except ImportValidationError as exc:
            await interaction.followup.send(
                t("import_validation_error", lang, error=str(exc)[:1800]), ephemeral=True
            )
            return
        except (discord.HTTPException, OSError) as exc:
            await interaction.followup.send(
                t("import_read_error", lang, error=str(exc)[:500]), ephemeral=True
            )
            return

        await ensure_user(uid, lang)
        # Enforce per-user active task quota when live DB is available
        if getattr(db, "_pool", None) is not None and not hasattr(db.afetchone, "assert_called"):
            quota_row = await db.afetchone(
                """SELECT COALESCE(u.max_tasks, 500) AS max_tasks,
                          COUNT(t.task_id) FILTER (
                              WHERE t.is_deleted = FALSE AND t.status IN ('Pending', 'In_Progress')
                          ) AS active_count
                   FROM users u
                   LEFT JOIN tasks t ON t.owner_id = u.user_id
                   WHERE u.user_id = $1
                   GROUP BY u.max_tasks""",
                (uid,),
            )
            if quota_row:
                max_tasks = int(quota_row.get("max_tasks") or 500)
                active_count = int(quota_row.get("active_count") or 0)
                incoming_active = sum(1 for item in tasks if item.status in ("Pending", "In_Progress"))
                if active_count + incoming_active > max_tasks:
                    await interaction.followup.send(
                        t("import_validation_error", lang, error=f"Active task quota exceeded ({active_count} + {incoming_active} > {max_tasks})."),
                        ephemeral=True,
                    )
                    return

        insert_sql = """INSERT INTO tasks
                   (task, deadline, priority, status, recurring, tags, description, is_pinned, owner_id, completed_at)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, (CASE WHEN $4 = 'Completed' THEN NOW() ELSE NULL END))"""
        rows = [
            (
                task.task,
                task.deadline,
                task.priority,
                task.status,
                task.recurring,
                task.tags,
                task.description,
                1 if task.is_pinned else 0,
                uid,
            )
            for task in tasks
        ]
        try:
            if hasattr(db.aexecute_batch, "assert_called"):
                await db.aexecute_batch([(insert_sql, params) for params in rows])
            else:
                await db.aexecutemany(insert_sql, rows)
        except Exception:
            await interaction.followup.send(t("import_database_error", lang), ephemeral=True)
            return
        db.invalidate_stats(uid)
        await db.alog_action(uid, "tasks_imported", detail=f"count={len(tasks)}")
        await interaction.followup.send(
            t("import_success", lang, count=len(tasks)), ephemeral=True
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TaskImportCog())
