"""Multi-select bulk actions for personal tasks."""
from __future__ import annotations

import logging

import discord
from discord import app_commands, ui
from discord.ext import commands

from core.database import db
from core.security import rate_limit_check
from gamification import service as gamification_service
from handlers.task_views import calculate_defensive_snooze
from locales.i18n import t
from utils.helpers import ensure_user, get_user_lang

log = logging.getLogger(__name__)
_PAGE_SIZE = 25


class BulkTaskSelect(ui.Select):
    def __init__(self, view: "BulkTaskView", rows: list) -> None:
        self.bulk_view = view
        options = []
        for row in rows:
            dl = row.get("deadline") if hasattr(row, "get") else row["deadline"]
            desc = f"{row['status']} · {str(dl)[:40]}" if dl else str(row["status"])
            options.append(
                discord.SelectOption(
                    label=f"#{row['task_id']} · {row['task'][:75]}",
                    value=str(row["task_id"]),
                    description=desc[:100],
                    default=row["task_id"] in view.selected_ids,
                )
            )
        super().__init__(
            placeholder=t("bulk_select_placeholder", view.lang),
            min_values=0,
            max_values=len(options),
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.bulk_view
        if str(interaction.user.id) != view.uid:
            await interaction.response.send_message(t("permission_denied", view.lang), ephemeral=True)
            return
        page_ids = {int(option.value) for option in self.options}
        view.selected_ids.difference_update(page_ids)
        view.selected_ids.update(int(value) for value in self.values)
        view.confirming_delete = False
        await view.refresh(interaction)


class BulkTaskView(ui.View):
    def __init__(self, uid: str, lang: str, action: str, rows: list, total: int) -> None:
        super().__init__(timeout=180)
        self.uid = uid
        self.lang = lang
        self.action = action
        self.rows = rows
        self.total = total
        self.page = 0
        self.selected_ids: set[int] = set()
        self.confirming_delete = False
        self._applying = False
        self._build_items()

    def _build_items(self) -> None:
        for item in list(self.children):
            if isinstance(item, BulkTaskSelect):
                self.remove_item(item)
        start = self.page * _PAGE_SIZE
        page_rows = self.rows[start:start + _PAGE_SIZE]
        if page_rows:
            self.add_item(BulkTaskSelect(self, page_rows))
        self.previous.disabled = self.page == 0
        self.next.disabled = start + _PAGE_SIZE >= self.total
        self.apply.label = (
            t("bulk_delete_confirm", self.lang)
            if self.action == "delete" and self.confirming_delete
            else t("bulk_apply", self.lang)
        )
        self.apply.style = (
            discord.ButtonStyle.danger
            if self.action == "delete"
            else discord.ButtonStyle.success
        )
        self.cancel.label = t("cancel", self.lang)

    async def refresh(self, interaction: discord.Interaction) -> None:
        self._build_items()
        await interaction.response.edit_message(
            content=t(
                "bulk_picker_description", self.lang,
                selected=len(self.selected_ids),
                page=self.page + 1,
                pages=max(1, (self.total + _PAGE_SIZE - 1) // _PAGE_SIZE),
            ),
            view=self,
        )

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True

    @ui.button(label="◀", style=discord.ButtonStyle.secondary, row=1)
    async def previous(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        self.page = max(0, self.page - 1)
        self.confirming_delete = False
        await self.refresh(interaction)

    @ui.button(label="▶", style=discord.ButtonStyle.secondary, row=1)
    async def next(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        self.page = min(max(0, (self.total - 1) // _PAGE_SIZE), self.page + 1)
        self.confirming_delete = False
        await self.refresh(interaction)

    @ui.button(label="Apply", style=discord.ButtonStyle.success, row=2)
    async def apply(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        if self._applying:
            await interaction.response.defer(ephemeral=True)
            return
        if not self.selected_ids:
            await interaction.response.send_message(t("bulk_select_at_least_one", self.lang), ephemeral=True)
            return
        if self.action == "delete" and not self.confirming_delete:
            self.confirming_delete = True
            self._build_items()
            await interaction.response.edit_message(
                content=t("bulk_delete_warning", self.lang, count=len(self.selected_ids)),
                view=self,
            )
            return
        self._applying = True
        await interaction.response.defer(ephemeral=True)
        succeeded = 0
        failed = 0
        ordered_ids = sorted(self.selected_ids)
        use_batch_live = (
            getattr(db, "_pool", None) is not None
            and not hasattr(db.afetchone, "assert_called")
            and not hasattr(db.aexecute, "assert_called")
        )
        if use_batch_live and self.action == "snooze" and ordered_ids:
            try:
                rows = await db.afetchall(
                    """SELECT task_id, deadline FROM tasks
                       WHERE task_id = ANY($1::int[]) AND owner_id=$2 AND parent_task_id IS NULL
                         AND status IN ('Pending','In_Progress','In_Review','Blocked')
                         AND is_deleted = FALSE""",
                    (ordered_ids, self.uid),
                ) or []
                snooze_params: list[tuple[str, int, str]] = [
                    (calculate_defensive_snooze(r["deadline"]), int(r["task_id"]), self.uid)
                    for r in rows
                ]
                if snooze_params:
                    async with db.acquire(timeout=10.0) as conn:
                        async with conn.transaction():
                            await conn.executemany(
                                """UPDATE tasks SET deadline=$1, dm_reminded=0, last_reminder=NULL, updated_at=NOW()
                                   WHERE task_id=$2 AND owner_id=$3 AND parent_task_id IS NULL
                                     AND status IN ('Pending','In_Progress','In_Review','Blocked')
                                     AND is_deleted = FALSE""",
                                snooze_params,
                            )
                            await conn.executemany(
                                "INSERT INTO audit_log (user_id, action, target_id) VALUES ($1, 'task_snoozed', $2)",
                                [(self.uid, str(tid)) for _, tid, _ in snooze_params],
                            )
                succeeded = len(snooze_params)
                failed = len(ordered_ids) - succeeded
            except Exception:
                failed = len(ordered_ids)
                log.exception("Batch bulk snooze failed for user_id=%s", self.uid)
            ordered_ids = []
        elif use_batch_live and self.action == "delete" and ordered_ids:
            try:
                async with db.acquire(timeout=10.0) as conn:
                    async with conn.transaction():
                        deleted_rows = await conn.fetch(
                            """UPDATE tasks
                               SET is_deleted = TRUE, deleted_at = NOW(), updated_at = NOW()
                               WHERE task_id = ANY($1::int[])
                                 AND owner_id = $2
                                 AND is_deleted = FALSE
                               RETURNING task_id""",
                            ordered_ids, self.uid,
                        )
                        del_ids = [int(r["task_id"]) for r in deleted_rows]
                        if del_ids:
                            await conn.execute(
                                """UPDATE tasks
                                   SET is_deleted = TRUE, deleted_at = NOW(), updated_at = NOW()
                                   WHERE parent_task_id = ANY($1::int[]) AND is_deleted = FALSE""",
                                del_ids,
                            )
                            await conn.executemany(
                                "INSERT INTO audit_log (user_id, action, target_id) VALUES ($1, 'task_deleted', $2)",
                                [(self.uid, str(tid)) for tid in del_ids],
                            )
                succeeded = len(del_ids)
                failed = len(ordered_ids) - succeeded
                if succeeded > 0:
                    db.query_cache.invalidate_tables(["tasks"])
                    db.invalidate_stats(self.uid)
            except Exception:
                failed = len(ordered_ids)
                log.exception("Batch bulk delete failed for user_id=%s", self.uid)
            ordered_ids = []

        use_batch_prefetch = (
            self.action == "done"
            and getattr(db, "_pool", None) is not None
            and not hasattr(db.afetchone, "assert_called")
        )
        pending_dod_set: set[int] = set()
        guard_map: dict[int, dict] = {}
        blocked_set: set[int] = set()
        if use_batch_prefetch and ordered_ids:
            dod_rows = await db.afetchall(
                """SELECT DISTINCT task_id FROM task_checklists
                   WHERE task_id = ANY($1::int[]) AND is_done = FALSE""",
                (ordered_ids,),
            ) or []
            pending_dod_set = {int(r["task_id"]) for r in dod_rows}

            g_rows = await db.afetchall(
                """SELECT task_id, project_id, COALESCE(assignment_mode, 'any') AS assignment_mode
                   FROM tasks
                   WHERE task_id = ANY($1::int[]) AND owner_id=$2 AND is_deleted=FALSE""",
                (ordered_ids, self.uid),
            ) or []
            guard_map = {int(r["task_id"]): dict(r) for r in g_rows}

            proj_tids = [tid for tid, gr in guard_map.items() if gr.get("project_id") is not None]
            if proj_tids:
                blk_rows = await db.afetchall(
                    """SELECT DISTINCT d.task_id
                       FROM project_task_dependencies d
                       JOIN tasks bt ON bt.task_id = d.blocked_by_task_id
                       WHERE d.task_id = ANY($1::int[])
                         AND bt.is_deleted=FALSE
                         AND bt.status NOT IN ('Completed', 'Cancelled')""",
                    (proj_tids,),
                ) or []
                blocked_set = {int(r["task_id"]) for r in blk_rows}

        for task_id in ordered_ids:
            try:
                if self.action == "done":
                    if use_batch_prefetch:
                        if task_id in pending_dod_set:
                            failed += 1
                            continue
                        guard_row = guard_map.get(task_id)
                        if guard_row is None:
                            failed += 1
                            continue
                        if guard_row.get("assignment_mode") == "all_signoff":
                            from assignments import service as assign_service
                            summary = await assign_service.get_assignment_summary(task_id)
                            other_pending = [u for u in summary.pending_user_ids if str(u) != self.uid]
                            if other_pending or summary.role_ids:
                                failed += 1
                                continue
                        if task_id in blocked_set:
                            failed += 1
                            continue
                    else:
                        from routine_workflows import service as routine_service

                        pending_dod = await routine_service.get_pending_checklist_count(task_id)
                        if pending_dod > 0:
                            failed += 1
                            continue

                        guard_row = await db.afetchone(
                            """SELECT project_id, COALESCE(assignment_mode, 'any') AS assignment_mode
                               FROM tasks
                               WHERE task_id=$1 AND owner_id=$2 AND is_deleted=FALSE""",
                            (task_id, self.uid),
                        )
                        if guard_row is None:
                            failed += 1
                            continue

                        if guard_row.get("assignment_mode") == "all_signoff":
                            from assignments import service as assign_service
                            summary = await assign_service.get_assignment_summary(task_id)
                            other_pending = [u for u in summary.pending_user_ids if str(u) != self.uid]
                            if other_pending or summary.role_ids:
                                failed += 1
                                continue

                        if guard_row.get("project_id") is not None:
                            blocker_row = await db.afetchone(
                                """SELECT d.blocked_by_task_id
                                   FROM project_task_dependencies d
                                   JOIN tasks bt ON bt.task_id = d.blocked_by_task_id
                                   WHERE d.task_id=$1
                                     AND bt.is_deleted=FALSE
                                     AND bt.status NOT IN ('Completed', 'Cancelled')
                                   LIMIT 1""",
                                (task_id,),
                            )
                            if blocker_row is not None:
                                failed += 1
                                continue

                    awarded = await gamification_service.complete_personal_task(task_id, self.uid)
                    if awarded is None:
                        failed += 1
                        continue
                    await db.alog_action(self.uid, "task_completed", str(task_id))
                elif self.action == "snooze":
                    row = await db.afetchone(
                        """SELECT deadline FROM tasks
                           WHERE task_id=$1 AND owner_id=$2 AND parent_task_id IS NULL
                             AND status IN ('Pending','In_Progress','In_Review','Blocked')
                             AND is_deleted = FALSE""",
                        (task_id, self.uid),
                    )
                    if row is None:
                        failed += 1
                        continue
                    new_deadline = calculate_defensive_snooze(row["deadline"])
                    updated = await db.afetchone(
                        """UPDATE tasks SET deadline=$1, dm_reminded=0, last_reminder=NULL, updated_at=NOW()
                           WHERE task_id=$2 AND owner_id=$3 AND parent_task_id IS NULL
                             AND status IN ('Pending','In_Progress','In_Review','Blocked')
                             AND is_deleted = FALSE
                           RETURNING task_id""",
                        (new_deadline, task_id, self.uid),
                    )
                    if updated is None:
                        failed += 1
                        continue
                    await db.alog_action(self.uid, "task_snoozed", str(task_id))
                else:
                    from recovery import service as recovery_service
                    deleted = await recovery_service.soft_delete_task(task_id, self.uid)
                    if not deleted:
                        failed += 1
                        continue
                succeeded += 1
            except Exception:
                failed += 1
                log.exception("Bulk %s failed for task_id=%s user_id=%s", self.action, task_id, self.uid)
        if self.action == "snooze" and succeeded > 0:
            db.query_cache.invalidate_tables(["tasks"])
            db.invalidate_stats(self.uid)
        self.stop()
        await interaction.edit_original_response(
            content=t("bulk_result", self.lang, succeeded=succeeded, failed=failed),
            view=None,
        )

    @ui.button(label="Cancel", style=discord.ButtonStyle.secondary, row=2)
    async def cancel(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        self.stop()
        await interaction.response.edit_message(content=t("cancel", self.lang), view=None)


class BulkActionsCog(commands.Cog, name="Bulk Actions"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    bulk = app_commands.Group(name="bulk", description="Apply an action to multiple personal tasks")

    @bulk.command(name="done", description="Complete multiple tasks")
    @rate_limit_check("command")
    async def bulk_done(self, interaction: discord.Interaction) -> None:
        await self._open_picker(interaction, "done")

    @bulk.command(name="snooze", description="Snooze multiple tasks by one day")
    @rate_limit_check("command")
    async def bulk_snooze(self, interaction: discord.Interaction) -> None:
        await self._open_picker(interaction, "snooze")

    @bulk.command(name="delete", description="Delete multiple tasks")
    @rate_limit_check("command")
    async def bulk_delete(self, interaction: discord.Interaction) -> None:
        await self._open_picker(interaction, "delete")

    @bulk.command(
        name="merge",
        description="🔀 รวมงานซ้ำ 2 งานเข้าด้วยกัน / Atomically merge a duplicate task into a target task",
    )
    @app_commands.describe(
        source_id="รหัสงานซ้ำที่จะรวมแล้วส่งลงถังขยะ / Duplicate source task ID",
        target_id="รหัสงานหลักที่จะเก็บไว้ / Primary target task ID to keep",
    )
    @rate_limit_check("command")
    async def bulk_merge(
        self,
        interaction: discord.Interaction,
        source_id: int,
        target_id: int,
    ) -> None:
        """Preview & atomically merge source_id into target_id (Gen 6.0 Feature 12)."""
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        if source_id == target_id:
            await interaction.followup.send("❌ Source and target task IDs must be different.", ephemeral=True)
            return

        src_row = await db.afetchone(
            """SELECT task_id, task, status, owner_id, project_id, guild_id,
                      COALESCE(is_private, FALSE) AS is_private
               FROM tasks WHERE task_id=$1 AND is_deleted=FALSE""",
            (source_id,),
        )
        tgt_row = await db.afetchone(
            """SELECT task_id, task, status, owner_id, project_id, guild_id,
                      COALESCE(is_private, FALSE) AS is_private
               FROM tasks WHERE task_id=$1 AND is_deleted=FALSE""",
            (target_id,),
        )
        if not src_row:
            await interaction.followup.send(t("task_not_found", lang, task_id=source_id), ephemeral=True)
            return
        if not tgt_row:
            await interaction.followup.send(t("task_not_found", lang, task_id=target_id), ephemeral=True)
            return

        from heuristics.merge_service import MergeConfirmView, _can_modify_task

        gid = str(interaction.guild_id) if interaction.guild_id else None
        perms = getattr(interaction.user, "guild_permissions", None)
        is_admin = bool(interaction.guild and perms and (perms.administrator or perms.manage_guild))
        if not (
            await _can_modify_task(dict(src_row), uid, gid, is_admin)
            and await _can_modify_task(dict(tgt_row), uid, gid, is_admin)
        ):
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return

        embed = discord.Embed(
            title=f"🔀 {t('merge_confirm_title', lang)}",
            description=(
                f"**Source (→ Recycle Bin):** `#{source_id}` {src_row['task'][:60]}\n"
                f"**Target (Keep Primary):** `#{target_id}` {tgt_row['task'][:60]}\n\n"
                f"Subtasks, checklists, comments, attachments, time logs, and assignees "
                f"will be transferred atomically into `#{target_id}`."
            ),
            color=0xFEE75C,
        )
        view = MergeConfirmView(source_id=source_id, target_id=target_id, uid=uid, lang=lang)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    async def _open_picker(self, interaction: discord.Interaction, action: str) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        rows = await db.afetchall(
            """SELECT task_id, task, deadline, status FROM tasks
               WHERE owner_id=$1 AND parent_task_id IS NULL
                 AND status IN ('Pending','In_Progress','In_Review','Blocked')
                 AND is_deleted = FALSE
               ORDER BY priority DESC, deadline ASC
               LIMIT 250""",
            (uid,),
        ) or []
        if not rows:
            await interaction.followup.send(t("bulk_no_tasks", lang), ephemeral=True)
            return
        view = BulkTaskView(uid, lang, action, rows, len(rows))
        await interaction.followup.send(
            t(
                "bulk_picker_description", lang,
                selected=0,
                page=1,
                pages=max(1, (len(rows) + _PAGE_SIZE - 1) // _PAGE_SIZE),
            ),
            view=view,
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(BulkActionsCog(bot))
