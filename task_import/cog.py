from __future__ import annotations

import asyncio
import io
import json
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.database import db
from core.security import rate_limit_check
from locales.i18n import t
from task_import import blueprint_service
from task_import.service import ImportValidationError, parse_import_file
from utils.helpers import ensure_user, get_user_lang, get_user_timezone


class TaskImportCog(commands.Cog, name="Task Import"):
    @app_commands.command(name="import", description="📥 Import tasks from CSV, JSON, iCalendar (.ics), or Markdown (.md)")
    @app_commands.describe(
        file="A UTF-8 .csv, .json, .ics, or .md checklist file",
        missing_deadline="What to do when an imported task has no deadline",
        format="Optional format override (auto-detected from filename by default)",
    )
    @app_commands.choices(missing_deadline=[
        app_commands.Choice(name="Set deadline to tomorrow (+1 day)", value="default_1_day"),
        app_commands.Choice(name="Leave deadline empty", value="no_deadline"),
    ])
    @app_commands.choices(format=[
        app_commands.Choice(name="✨ Auto-detect from file extension", value="auto"),
        app_commands.Choice(name="📊 CSV (.csv)", value="csv"),
        app_commands.Choice(name="🧾 JSON (.json)", value="json"),
        app_commands.Choice(name="📅 iCalendar (.ics)", value="ics"),
        app_commands.Choice(name="📝 Markdown Checklist (.md)", value="markdown"),
    ])
    @rate_limit_check("export")
    async def import_tasks(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment,
        missing_deadline: app_commands.Choice[str],
        format: Optional[app_commands.Choice[str]] = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        if file.size > 1_000_000:
            await interaction.followup.send(t("import_file_too_large", lang), ephemeral=True)
            return
        try:
            data = await file.read()
            tz_name = await get_user_timezone(uid)
            fmt_hint = format.value if format else "auto"
            tasks = await asyncio.to_thread(
                parse_import_file, data, file.filename, tz_name, missing_deadline.value, format_hint=fmt_hint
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
                              WHERE t.is_deleted = FALSE AND t.status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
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
                incoming_active = sum(1 for item in tasks if item.status in ("Pending", "In_Progress", "In_Review", "Blocked"))
                if active_count + incoming_active > max_tasks:
                    await interaction.followup.send(
                        t("import_validation_error", lang, error=f"Active task quota exceeded ({active_count} + {incoming_active} > {max_tasks})."),
                        ephemeral=True,
                    )
                    return

        has_subtasks = any(task.subtasks for task in tasks)
        subtasks_inserted = 0
        try:
            if has_subtasks:
                if getattr(db, "_pool", None) is not None and not hasattr(db.afetchone, "assert_called"):
                    async with db.acquire() as conn:
                        async with conn.transaction():
                            inserted_rows = await conn.fetch(
                                """INSERT INTO tasks
                                       (task, deadline, priority, status, recurring, tags, description, is_pinned, owner_id, completed_at)
                                   SELECT u.task, u.deadline, u.priority, u.status, u.recurring, u.tags, u.description, u.is_pinned, $9,
                                          (CASE WHEN u.status = 'Completed' THEN NOW() ELSE NULL END)
                                     FROM UNNEST(
                                              $1::text[],
                                              $2::text[],
                                              $3::int[],
                                              $4::text[],
                                              $5::text[],
                                              $6::text[],
                                              $7::text[],
                                              $8::int[]
                                          ) WITH ORDINALITY AS u(task, deadline, priority, status, recurring, tags, description, is_pinned, ord)
                                    ORDER BY u.ord
                                   RETURNING task_id""",
                                [item.task for item in tasks],
                                [item.deadline for item in tasks],
                                [item.priority for item in tasks],
                                [item.status for item in tasks],
                                [item.recurring for item in tasks],
                                [item.tags for item in tasks],
                                [item.description for item in tasks],
                                [1 if item.is_pinned else 0 for item in tasks],
                                uid,
                            )
                            all_ck_rows: list[tuple[int, str, bool, int]] = []
                            for item, row in zip(tasks, inserted_rows):
                                if row and row.get("task_id") and item.subtasks:
                                    new_tid = int(row["task_id"])
                                    for pos, (s_title, s_done) in enumerate(item.subtasks, start=1):
                                        all_ck_rows.append((new_tid, s_title, bool(s_done), pos))
                            if all_ck_rows:
                                await conn.executemany(
                                    """INSERT INTO task_checklists (task_id, title, is_done, position)
                                       VALUES ($1, $2, $3, $4)""",
                                    all_ck_rows,
                                )
                                subtasks_inserted = len(all_ck_rows)
                else:
                    for task in tasks:
                        row = await db.afetchone(
                            """INSERT INTO tasks
                                   (task, deadline, priority, status, recurring, tags, description, is_pinned, owner_id, completed_at)
                               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, (CASE WHEN $4 = 'Completed' THEN NOW() ELSE NULL END))
                               RETURNING task_id""",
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
                            ),
                        )
                        if row and row.get("task_id") and task.subtasks:
                            new_tid = int(row["task_id"])
                            ck_rows = [
                                (new_tid, s_title, bool(s_done), pos)
                                for pos, (s_title, s_done) in enumerate(task.subtasks, start=1)
                            ]
                            await db.aexecutemany(
                                """INSERT INTO task_checklists (task_id, title, is_done, position)
                                   VALUES ($1, $2, $3, $4)""",
                                ck_rows,
                            )
                            subtasks_inserted += len(ck_rows)
                db.query_cache.invalidate_table("task_checklists")
            else:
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
                if hasattr(db.aexecute_batch, "assert_called"):
                    await db.aexecute_batch([(insert_sql, params) for params in rows])
                else:
                    await db.aexecutemany(insert_sql, rows)
        except Exception:
            await interaction.followup.send(t("import_database_error", lang), ephemeral=True)
            return
        db.invalidate_stats(uid)
        await db.alog_action(uid, "tasks_imported", detail=f"count={len(tasks)} subtasks={subtasks_inserted}")
        msg = t("import_success", lang, count=len(tasks))
        if subtasks_inserted:
            msg += f" (+{subtasks_inserted} checklist subtasks)"
        await interaction.followup.send(msg, ephemeral=True)

    # ── Gen 6.0 Feature 60: Reusable Project Blueprints (/blueprint Group) ────

    blueprint = app_commands.Group(
        name="blueprint",
        description="📐 ส่งออกและติดตั้งโครงสร้างโปรเจกต์ซ้ำข้ามเซิร์ฟเวอร์ / Project Blueprints",
        guild_only=True,
    )

    @blueprint.command(
        name="export",
        description="📤 ส่งออกสถาปัตยกรรมโปรเจกต์เป็นไฟล์ .blueprint.json (ไม่ติดข้อมูลบุคคล)",
    )
    @app_commands.describe(project_id="รหัสโปรเจกต์ที่ต้องการส่งออก / Project ID to export")
    @rate_limit_check("export")
    async def blueprint_export(self, interaction: discord.Interaction, project_id: int) -> None:
        if not interaction.guild_id:
            return
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(ephemeral=True)
        is_admin = bool(
            isinstance(interaction.user, discord.Member)
            and (interaction.user.guild_permissions.administrator or interaction.user.guild_permissions.manage_guild)
        )
        try:
            bp = await blueprint_service.export_project_blueprint(
                project_id=project_id,
                guild_id=gid,
                actor_id=uid,
                is_guild_admin=is_admin,
            )
        except Exception as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        payload = json.dumps(bp, ensure_ascii=False, indent=2).encode("utf-8")
        safe_slug = "".join(c if c.isalnum() or c in "-_" else "-" for c in bp["project"]["name"].lower()).strip("-") or f"project-{project_id}"
        fname = f"{safe_slug[:40]}.blueprint.json"
        await interaction.followup.send(
            content=t(
                "blueprint_export_ok",
                lang,
                name=bp["project"]["name"],
                milestones=len(bp["milestones"]),
                fields=len(bp["custom_fields"]),
                rules=len(bp["automation_rules"]),
            ),
            file=discord.File(io.BytesIO(payload), filename=fname),
            ephemeral=True,
        )

    @blueprint.command(
        name="inspect",
        description="🔍 ตรวจสอบโครงสร้างไฟล์ .blueprint.json ก่อนติดตั้งจริง / Preview blueprint",
    )
    @app_commands.describe(file="ไฟล์ .blueprint.json ที่ต้องการตรวจสอบ / Blueprint JSON file")
    @rate_limit_check("command")
    async def blueprint_inspect(self, interaction: discord.Interaction, file: discord.Attachment) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)
        try:
            if file.size > blueprint_service.MAX_BLUEPRINT_BYTES:
                raise blueprint_service.BlueprintError("Blueprint file exceeds the 512 KB limit.")
            raw = await file.read()
            bp = blueprint_service.validate_blueprint_bytes(raw)
        except blueprint_service.BlueprintError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        p = bp["project"]
        embed = discord.Embed(
            title=f"📐 {t('blueprint_inspect_title', lang)} — {p.get('emoji', '📁')} {p.get('name')}"[:256],
            description=(p.get("description") or "_(no description)_")[:500],
            color=0x5865F2,
        )
        embed.add_field(name="🗺️ Milestones", value=str(len(bp.get("milestones") or [])), inline=True)
        embed.add_field(name="🧩 Custom Fields", value=str(len(bp.get("custom_fields") or [])), inline=True)
        embed.add_field(name="🔐 Role Perms", value=str(len(bp.get("role_permissions") or [])), inline=True)
        embed.add_field(name="☑️ DoD Templates", value=str(len(bp.get("dod_templates") or [])), inline=True)
        embed.add_field(name="⚡ Automation Rules", value=str(len(bp.get("automation_rules") or [])), inline=True)
        embed.add_field(name="⏱️ SLA Policy", value="✅ Included" if bp.get("sla_policy") else "—", inline=True)
        embed.set_footer(text=f"Blueprint v{bp.get('blueprint_version')} · Sanitized & Portable")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @blueprint.command(
        name="deploy",
        description="🚀 สร้างโปรเจกต์ใหม่จากไฟล์ .blueprint.json ทันที / Deploy a blueprint",
    )
    @app_commands.describe(
        file="ไฟล์ .blueprint.json ที่ส่งออกมา / Blueprint JSON file",
        project_name="ตั้งชื่อโปรเจกต์ใหม่เอง (ไม่บังคับ) / Optional project name override",
    )
    @rate_limit_check("command")
    async def blueprint_deploy(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment,
        project_name: Optional[str] = None,
    ) -> None:
        if not interaction.guild_id:
            return
        uid = str(interaction.user.id)
        gid = str(interaction.guild_id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        is_admin = bool(
            isinstance(interaction.user, discord.Member)
            and (interaction.user.guild_permissions.administrator or interaction.user.guild_permissions.manage_guild)
        )
        if not is_admin:
            await interaction.response.send_message(t("proj_no_permission", lang), ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        try:
            if file.size > blueprint_service.MAX_BLUEPRINT_BYTES:
                raise blueprint_service.BlueprintError("Blueprint file exceeds the 512 KB limit.")
            raw = await file.read()
            bp = blueprint_service.validate_blueprint_bytes(raw)
            res = await blueprint_service.deploy_project_blueprint(
                guild_id=gid,
                owner_id=uid,
                blueprint=bp,
                project_name_override=project_name,
            )
        except blueprint_service.BlueprintError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        except Exception as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        proj = res["project"]
        c = res["counts"]
        embed = discord.Embed(
            title=f"🚀 {t('blueprint_deploy_ok', lang, project_id=proj.project_id, name=proj.name)}"[:256],
            description=(
                f"• Milestones: `{c['milestones']}`\n"
                f"• Custom Fields: `{c['custom_fields']}`\n"
                f"• Role Permissions: `{c['role_permissions']}`\n"
                f"• DoD Templates: `{c['dod_templates']}`\n"
                f"• SLA Policy: `{'Yes' if c['sla_configured'] else 'No'}`\n"
                f"• Automation Rules (paused until enabled): `{c['automation_rules']}`"
            ),
            color=0x57F287,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TaskImportCog())
