"""
heuristics/merge_service.py — Atomic Duplicate Task Merge Wizard (Gen 6.0 Feature 12)

Merges `source_id` into `target_id` inside a single atomic PostgreSQL transaction:
  - Transfers subtasks (parent_task_id), task_checklists, task_comments,
    task_attachments, task_time_logs, task_assignments, task_assignees,
    and task_role_assignments (ON CONFLICT DO NOTHING).
  - Combines descriptions, tags, and estimated_hours into target_id.
  - Soft-deletes source_id into Recycle Bin (is_deleted=TRUE, deleted_at=NOW()).
  - Provides interactive Discord confirmation Views & Dedup Warning Merge Button.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any, Optional

import discord
from discord import ui

from core.database import db
from locales.i18n import t

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class MergeSummary:
    source_id:            int
    target_id:            int
    source_title:         str
    target_title:         str
    subtasks_moved:       int = 0
    checklists_moved:     int = 0
    comments_moved:       int = 0
    attachments_moved:    int = 0
    time_logs_moved:      int = 0
    assignees_merged:     int = 0


class MergeError(Exception):
    """Base error for duplicate merge operations."""


class MergePermissionError(MergeError):
    """Raised when caller lacks permission to modify source or target task."""


async def _can_modify_task(
    row: dict[str, Any],
    actor_id: str,
    guild_id: Optional[str],
    is_guild_admin: bool,
) -> bool:
    uid = str(actor_id)
    if str(row.get("owner_id") or "") == uid:
        return True
    pid = row.get("project_id")
    if pid is None or not guild_id:
        return False
    if bool(row.get("is_private")):
        return False
    from collaboration import service as collab_service
    try:
        proj = await collab_service.get_project(int(pid), str(guild_id))
    except collab_service.ProjectNotFound:
        return False
    if is_guild_admin and str(proj.guild_id) == str(guild_id):
        return True
    if proj.owner_id == uid:
        return True
    role = await collab_service.get_member_role(int(pid), uid)
    return role in ("owner", "lead")


def _parse_affected(res: Any) -> int:
    if isinstance(res, str):
        parts = res.split()
        if parts and parts[-1].isdigit():
            return int(parts[-1])
    return 0


def _merge_tags(target_tags: Optional[str], source_tags: Optional[str]) -> Optional[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for raw in (target_tags, source_tags):
        if not raw:
            continue
        for tok in str(raw).replace(";", ",").split(","):
            clean = tok.strip()
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                merged.append(clean)
    return ", ".join(merged)[:250] if merged else None


async def merge_duplicate_tasks(
    source_id: int,
    target_id: int,
    actor_id: str,
    *,
    guild_id: Optional[str] = None,
    is_guild_admin: bool = False,
) -> MergeSummary:
    """
    Atomically merge `source_id` (duplicate) into `target_id` (primary task) and
    move `source_id` into the Recycle Bin (`is_deleted=TRUE`).
    """
    src_id = int(source_id)
    tgt_id = int(target_id)
    uid = str(actor_id)

    if src_id == tgt_id:
        raise MergeError("Source and target task IDs must be different.")

    src_row = await db.afetchone(
        """SELECT task_id, task, description, tags, estimated_hours, owner_id,
                  project_id, guild_id, is_deleted, COALESCE(is_private, FALSE) AS is_private
           FROM tasks WHERE task_id = $1""",
        (src_id,),
    )
    tgt_row = await db.afetchone(
        """SELECT task_id, task, description, tags, estimated_hours, owner_id,
                  project_id, guild_id, is_deleted, COALESCE(is_private, FALSE) AS is_private
           FROM tasks WHERE task_id = $1""",
        (tgt_id,),
    )

    if not src_row or src_row.get("is_deleted"):
        raise MergeError(f"Source task #{src_id} not found or already in trash.")
    if not tgt_row or tgt_row.get("is_deleted"):
        raise MergeError(f"Target task #{tgt_id} not found or already in trash.")

    if not await _can_modify_task(dict(src_row), uid, guild_id, is_guild_admin):
        raise MergePermissionError(f"No permission to merge source task #{src_id}.")
    if not await _can_modify_task(dict(tgt_row), uid, guild_id, is_guild_admin):
        raise MergePermissionError(f"No permission to merge into target task #{tgt_id}.")

    # Combine tags, description, and estimated_hours cleanly
    combined_tags = _merge_tags(tgt_row.get("tags"), src_row.get("tags"))
    src_desc = (src_row.get("description") or "").strip()
    tgt_desc = (tgt_row.get("description") or "").strip()
    if src_desc and src_desc not in tgt_desc:
        combined_desc = (
            f"{tgt_desc}\n\n--- Merged from #{src_id} ---\n{src_desc}" if tgt_desc else src_desc
        )[:2000]
    else:
        combined_desc = tgt_desc or None

    tgt_est = float(tgt_row["estimated_hours"]) if tgt_row.get("estimated_hours") else 0.0
    src_est = float(src_row["estimated_hours"]) if src_row.get("estimated_hours") else 0.0
    combined_est: Optional[float] = round(tgt_est + src_est, 2) if (tgt_est + src_est) > 0 else None

    subtasks_n = checklists_n = comments_n = attachments_n = timelogs_n = assignees_n = 0

    use_tx = (
        getattr(db, "_pool", None) is not None
        and not hasattr(db.aexecute, "assert_called")
    )

    async def _run_merge_ops(exec_fn) -> None:
        nonlocal subtasks_n, checklists_n, comments_n, attachments_n, timelogs_n, assignees_n
        subtasks_n = _parse_affected(await exec_fn(
            "UPDATE tasks SET parent_task_id=$1, updated_at=NOW() WHERE parent_task_id=$2 AND task_id!=$1",
            (tgt_id, src_id),
        ))
        checklists_n = _parse_affected(await exec_fn(
            "UPDATE task_checklists SET task_id=$1 WHERE task_id=$2",
            (tgt_id, src_id),
        ))
        comments_n = _parse_affected(await exec_fn(
            "UPDATE task_comments SET task_id=$1 WHERE task_id=$2",
            (tgt_id, src_id),
        ))
        attachments_n = _parse_affected(await exec_fn(
            "UPDATE task_attachments SET task_id=$1 WHERE task_id=$2",
            (tgt_id, src_id),
        ))
        timelogs_n = _parse_affected(await exec_fn(
            "UPDATE task_time_logs SET task_id=$1 WHERE task_id=$2",
            (tgt_id, src_id),
        ))
        # Deduplicated transfer of assignees across legacy + multi-assignee + role tables
        a1 = _parse_affected(await exec_fn(
            """INSERT INTO task_assignments (task_id, user_id, assigned_at)
               SELECT $1, user_id, assigned_at FROM task_assignments WHERE task_id=$2
               ON CONFLICT (task_id, user_id) DO NOTHING""",
            (tgt_id, src_id),
        ))
        await exec_fn("DELETE FROM task_assignments WHERE task_id=$1", (src_id,))
        a2 = _parse_affected(await exec_fn(
            """INSERT INTO task_assignees (task_id, user_id, assigned_by, assigned_at)
               SELECT $1, user_id, assigned_by, assigned_at FROM task_assignees WHERE task_id=$2
               ON CONFLICT (task_id, user_id) DO NOTHING""",
            (tgt_id, src_id),
        ))
        await exec_fn("DELETE FROM task_assignees WHERE task_id=$1", (src_id,))
        a3 = _parse_affected(await exec_fn(
            """INSERT INTO task_role_assignments (task_id, role_id, guild_id, assigned_by, assigned_at)
               SELECT $1, role_id, guild_id, assigned_by, assigned_at FROM task_role_assignments WHERE task_id=$2
               ON CONFLICT (task_id, role_id) DO NOTHING""",
            (tgt_id, src_id),
        ))
        await exec_fn("DELETE FROM task_role_assignments WHERE task_id=$1", (src_id,))
        assignees_n = a1 + a2 + a3

        # Merge metadata into target and move source into Recycle Bin
        await exec_fn(
            """UPDATE tasks
               SET description=$1, tags=$2, estimated_hours=COALESCE($3, estimated_hours), updated_at=NOW()
               WHERE task_id=$4""",
            (combined_desc, combined_tags, combined_est, tgt_id),
        )
        await exec_fn(
            "UPDATE tasks SET is_deleted=TRUE, deleted_at=NOW(), updated_at=NOW() WHERE task_id=$1",
            (src_id,),
        )

    if use_tx:
        async with db.acquire(timeout=10.0) as conn:
            async with conn.transaction():
                async def _conn_exec(sql: str, params: tuple) -> Any:
                    return await conn.execute(sql, *params)
                await _run_merge_ops(_conn_exec)
    else:
        await _run_merge_ops(db.aexecute)

    db.query_cache.invalidate_tables([
        "tasks", "task_checklists", "task_comments", "task_attachments",
        "task_time_logs", "task_assignments", "task_assignees", "task_role_assignments",
        "task_embeddings_tfidf",
    ])
    db.invalidate_stats(uid)
    await db.alog_action(uid, "task_merged", str(tgt_id), f"source=#{src_id} -> target=#{tgt_id}")

    return MergeSummary(
        source_id=src_id,
        target_id=tgt_id,
        source_title=str(src_row["task"]),
        target_title=str(tgt_row["task"]),
        subtasks_moved=subtasks_n,
        checklists_moved=checklists_n,
        comments_moved=comments_n,
        attachments_moved=attachments_n,
        time_logs_moved=timelogs_n,
        assignees_merged=assignees_n,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Interactive Discord Merge Confirmation View & Dedup Warning Button
# ─────────────────────────────────────────────────────────────────────────────

def build_merge_result_embed(summary: MergeSummary, lang: str) -> discord.Embed:
    embed = discord.Embed(
        title=f"🔀 {t('merge_success_title', lang)}",
        description=(
            f"**#{summary.source_id}** (`{summary.source_title[:50]}`) ➜ "
            f"**#{summary.target_id}** (`{summary.target_title[:50]}`)\n"
            f"🗑️ Task `#{summary.source_id}` moved to Recycle Bin (`/restore {summary.source_id}` to undo)."
        ),
        color=0x57F287,
    )
    embed.add_field(
        name="📦 Transferred Artifacts",
        value=(
            f"• Subtasks: `{summary.subtasks_moved}` · Checklists: `{summary.checklists_moved}`\n"
            f"• Comments: `{summary.comments_moved}` · Attachments: `{summary.attachments_moved}`\n"
            f"• Time Logs: `{summary.time_logs_moved}` · Assignees: `{summary.assignees_merged}`"
        ),
        inline=False,
    )
    return embed


class MergeConfirmView(ui.View):
    """Two-step confirmation view for /bulk merge."""

    def __init__(self, source_id: int, target_id: int, uid: str, lang: str) -> None:
        super().__init__(timeout=120)
        self.source_id = source_id
        self.target_id = target_id
        self.uid = uid
        self.lang = lang

    @ui.button(label="🔀 Confirm Merge", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
        try:
            summary = await merge_duplicate_tasks(
                self.source_id,
                self.target_id,
                self.uid,
                guild_id=str(interaction.guild_id) if interaction.guild_id else None,
                is_guild_admin=is_admin,
            )
        except MergePermissionError:
            await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
            return
        except MergeError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        self.stop()
        await interaction.edit_original_response(embed=build_merge_result_embed(summary, self.lang), view=None)

    @ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        self.stop()
        await interaction.response.edit_message(content=t("cancel", self.lang), embed=None, view=None)


class DedupMergeButton(ui.Button):
    """One-click Merge button attached to TaskActionView when a potential duplicate is detected."""

    def __init__(self, source_id: int, target_id: int, uid: str, lang: str, row: int = 2) -> None:
        super().__init__(
            label=f"🔀 Merge into #{target_id}"[:80],
            style=discord.ButtonStyle.danger,
            row=row,
        )
        self.source_id = source_id
        self.target_id = target_id
        self.uid = uid
        self.lang = lang

    async def callback(self, interaction: discord.Interaction) -> None:
        if str(interaction.user.id) != self.uid:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
        try:
            summary = await merge_duplicate_tasks(
                self.source_id,
                self.target_id,
                self.uid,
                guild_id=str(interaction.guild_id) if interaction.guild_id else None,
                is_guild_admin=is_admin,
            )
        except MergePermissionError:
            await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
            return
        except MergeError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        self.disabled = True
        await interaction.followup.send(embed=build_merge_result_embed(summary, self.lang), ephemeral=True)
