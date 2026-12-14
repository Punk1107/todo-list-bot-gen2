"""
handlers/task_views.py — Discord UI Views and Modals v4 (PostgreSQL)
Changes over v3:
  - SQL placeholders: ? → $N (PostgreSQL/asyncpg)
  - CURRENT_TIMESTAMP → NOW()
  - AddTaskModal: INSERT ... RETURNING task_id (replaces cur.lastrowid)
  - TaskListView._fetch_page: ? → $N in dynamic query + LIMIT/OFFSET
  - LanguageView: UPDATE uses $1, $2 placeholders
v5 additions (Conflict Resolution & Defensive Programming):
  - validate_deadline_defensive: enhanced deadline checks with timezone-aware errors
  - check_duplicate_task / suggest_unique_task_name: duplicate detection + auto-rename
  - TaskConflictView: 4-option conflict resolution UI
  - calculate_defensive_snooze: overdue-safe snooze
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import logging
from datetime import datetime
from typing import Optional

import discord
from discord import ui
import pytz

from core.database import db
from core.security import rate_limiter, validator
from core.config import config
from locales.i18n import t
from utils.helpers import (
    get_user_lang, get_user_timezone, parse_deadline,
    build_task_embed, build_task_list_embed,
    ensure_user, format_deadline,
)
from utils.conflict_resolver import (
    check_duplicate_task,
    suggest_unique_task_name,
    validate_deadline_defensive,
    calculate_defensive_snooze,
    DeadlineValidationError,
)
from task_features import service as task_features_service
from task_features.views import TaskCommentsView, TaskProgressModal
from gamification import service as gamification_service

log = logging.getLogger(__name__)

_BG_TASKS: set[asyncio.Task] = set()


def _spawn_bg_task(coro, *, name: str = "task_views_bg") -> asyncio.Task:
    """Create a tracked background task with done-callback exception logging."""
    task = asyncio.create_task(coro, name=name)
    _BG_TASKS.add(task)

    def _on_done(done_task: asyncio.Task) -> None:
        _BG_TASKS.discard(done_task)
        if done_task.cancelled():
            return
        exc = done_task.exception()
        if exc is not None:
            log.error("TaskViews background task %s failed: %s", name, exc, exc_info=exc)

    task.add_done_callback(_on_done)
    return task

TASKS_PER_PAGE = 6


# ─────────────────────────────────────────────────────────────────────────────
# Helper: safe respond
# ─────────────────────────────────────────────────────────────────────────────

async def _safe_respond(
    interaction: discord.Interaction, content: str, ephemeral: bool = True
) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(content, ephemeral=ephemeral)
        else:
            await interaction.response.send_message(content, ephemeral=ephemeral)
    except Exception as exc:
        log.warning("safe_respond failed: %s", exc)


async def _send_dm(
    user: discord.User | discord.Member,
    content: str = "",
    embed: discord.Embed | None = None,
) -> None:
    """Send a DM silently (respecting Quiet Hours / DND when DB pool is active)."""
    try:
        if getattr(db, "_pool", None) is not None and not hasattr(db.afetchone, "assert_called"):
            from discord_native import dnd_service
            await dnd_service.deliver_or_queue_dm(
                None,
                str(user.id),
                title=(embed.title if embed and embed.title else "Notification"),
                body=(embed.description if embed and embed.description else content)[:400],
                category="general",
                content=content or None,
                embed=embed,
                user_obj=user,
            )
            return
        if embed:
            await user.send(content=content or None, embed=embed)
        else:
            await user.send(content=content)
    except discord.Forbidden:
        log.debug("DM to %s blocked (DMs disabled)", user.id)
    except Exception as exc:
        log.warning("_send_dm failed for %s: %s", user.id, exc)


def _disable_all(view: ui.View) -> None:
    """Disable every item in a view."""
    for item in view.children:
        try:
            item.disabled = True  # type: ignore[attr-defined]
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# Priority constants — single source of truth for labels + colors
# ─────────────────────────────────────────────────────────────────────────────

# (value, emoji, color_name) — used by AddTaskModal, PrioritySelect, and PriorityEditSelect
_PRIORITY_OPTIONS = [
    (0, "⬜", "priority_0"),
    (1, "🟦", "priority_1"),
    (2, "🟩", "priority_2"),
    (3, "🟨", "priority_3"),
    (4, "🟧", "priority_4"),
    (5, "🟥", "priority_5"),
    (6, "🔴", "priority_6"),
    (7, "🆘", "priority_7"),
]


def _build_priority_options(lang: str, current: int = -1) -> list[discord.SelectOption]:
    """Build the 8 priority SelectOptions with label + description from i18n."""
    return [
        discord.SelectOption(
            label=t(f"priority_{v}", lang),
            description=t(f"priority_{v}_desc", lang)[:100],
            value=str(v),
            emoji=emoji,
            default=(v == current),
        )
        for v, emoji, _ in _PRIORITY_OPTIONS
    ]


# ─────────────────────────────────────────────────────────────────────────────
# Modals
# ─────────────────────────────────────────────────────────────────────────────

class AddTaskModal(ui.Modal):
    """Modal for creating a new task (or subtask).
    Priority is chosen via PrioritySelectView BEFORE this modal opens.
    """

    def __init__(
        self,
        lang: str,
        priority: int = 0,
        category_id: Optional[int] = None,
        parent_task_id: Optional[int] = None,
    ) -> None:
        title_key = "subtask_add_title" if parent_task_id else "task_add_title"
        super().__init__(title=t(title_key, lang))
        self.lang           = lang
        self.priority       = priority
        self.category_id    = category_id
        self.parent_task_id = parent_task_id

        self.task_name = ui.TextInput(
            label=t("task_name_label", lang),
            placeholder=t("task_name_placeholder", lang),
            max_length=200, required=True,
        )
        self.deadline = ui.TextInput(
            label=t("task_deadline_label", lang),
            placeholder=t("task_deadline_placeholder", lang),
            max_length=50, required=True,
        )
        self.description = ui.TextInput(
            label=t("task_desc_label", lang),
            placeholder=t("task_desc_placeholder", lang),
            style=discord.TextStyle.paragraph,
            max_length=1000, required=False,
        )
        self.tags = ui.TextInput(
            label=t("task_tags_label", lang),
            placeholder=t("task_tags_placeholder", lang),
            max_length=200, required=False,
        )
        self.priority_select = ui.Select(
            placeholder=t("priority_select_placeholder", lang),
            options=_build_priority_options(lang, current=self.priority),
            min_values=1,
            max_values=1,
        )
        self.priority_label = ui.Label(
            text=t("task_priority_label", lang),
            component=self.priority_select,
        )
        self.add_item(self.task_name)
        self.add_item(self.deadline)
        self.add_item(self.description)
        self.add_item(self.tags)
        self.add_item(self.priority_label)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        uid  = str(interaction.user.id)
        lang = self.lang

        # ── Rate-limit ──────────────────────────────────────────────────────
        if rate_limiter.check_task_creation(uid):
            secs = rate_limiter.remaining_block_seconds(uid)
            await _safe_respond(
                interaction,
                t("task_rate_limited", lang, limit=config.rate_limit.tasks_per_hour, seconds=secs),
            )
            return

        # ── Validate name ───────────────────────────────────────────────────
        ok, name_or_err = validator.validate_task_name(self.task_name.value)
        if not ok:
            err_msg = t(name_or_err, lang, detail=t("task_name_label", lang))
            await _safe_respond(interaction, err_msg)
            if interaction.guild is not None:
                await _send_dm(interaction.user, f"⚠️ **Input Error**\n{err_msg}")
            return
        task_name = name_or_err

        # ── Priority from modal dropdown (or fallback to initial priority) ───
        if hasattr(self, "priority_select") and self.priority_select.values:
            try:
                priority = int(self.priority_select.values[0])
            except (ValueError, TypeError):
                priority = self.priority
        else:
            priority = self.priority

        # ── Validate description ─────────────────────────────────────────────
        description: Optional[str] = None
        if self.description.value:
            ok_d, desc_or_err = validator.validate_description(self.description.value)
            if not ok_d:
                await _safe_respond(interaction, t(desc_or_err, lang))
                return
            description = desc_or_err

        # ── Validate tags ───────────────────────────────────────────────────────────────
        tags: Optional[str] = None
        if self.tags.value:
            ts = validator.sanitize(self.tags.value, 200)
            if validator.is_suspicious(ts):
                await _safe_respond(interaction, t("err_suspicious", lang))
                return
            tags = ts

        # ── Validate deadline (defensive: past + year range + subtask hierarchy) ────────────────
        tz_name = await get_user_timezone(uid)
        # Fetch parent deadline for subtask hierarchy check
        parent_deadline_iso: Optional[str] = None
        if self.parent_task_id:
            parent_row = await db.afetchone(
                "SELECT deadline, status FROM tasks WHERE task_id=$1 AND is_deleted=FALSE", (self.parent_task_id,)
            )
            if parent_row:
                if parent_row["status"] in ("Completed", "Cancelled"):
                    await _safe_respond(interaction, t("subtask_parent_closed", lang))
                    return
                parent_deadline_iso = parent_row["deadline"]

        try:
            dt = validate_deadline_defensive(
                self.deadline.value, tz_name,
                parent_deadline_iso=parent_deadline_iso,
            )
        except DeadlineValidationError as e:
            err_msg = t(e.i18n_key, lang, **e.kwargs)
            await _safe_respond(interaction, err_msg)
            if e.i18n_key == "task_invalid_deadline" and interaction.guild is not None:
                await _send_dm(
                    interaction.user,
                    f"⚠️ **Invalid Deadline**\n{err_msg}\n"
                    "💡 Format: `DD/MM/YYYY HH:MM` e.g. `31/12/2026 23:59`",
                )
            return

        # ── Duplicate task name check ──────────────────────────────────────────────────────────
        await ensure_user(uid, lang)
        conflict_row = await check_duplicate_task(
            uid, task_name, parent_task_id=self.parent_task_id
        )
        if conflict_row is not None:
            # Show conflict resolution UI instead of inserting
            suggested_name = await suggest_unique_task_name(
                uid, task_name, parent_task_id=self.parent_task_id
            )
            conflict_view = TaskConflictView(
                uid=uid,
                lang=lang,
                tz_name=tz_name,
                task_name=task_name,
                suggested_name=suggested_name,
                validated_dt=dt,
                priority=priority,
                description=description,
                tags=tags,
                category_id=self.category_id,
                parent_task_id=self.parent_task_id,
                conflict_row=conflict_row,
            )
            existing_dl_str = format_deadline(conflict_row["deadline"], tz_name)
            conflict_embed = discord.Embed(
                title=t("conflict_duplicate_title", lang),
                description=t(
                    "conflict_duplicate_desc", lang,
                    existing_name=conflict_row["task"],
                    existing_id=conflict_row["task_id"],
                    existing_deadline=existing_dl_str,
                ),
                color=0xFEE75C,
            )
            conflict_embed.set_footer(text="To-Do List Bot Gen 2")
            if interaction.message:
                await interaction.response.edit_message(
                    content=None, embed=conflict_embed, view=conflict_view,
                )
            else:
                await interaction.response.send_message(
                    embed=conflict_embed, view=conflict_view, ephemeral=True,
                )
            conflict_view.message = await interaction.original_response()
            return

        # ── Insert (no conflict, proceed directly) ───────────────────────────
        try:
            # RETURNING lets us get the new ID without lastrowid (not supported by asyncpg)
            row = await db.afetchone(
                """INSERT INTO tasks
                   (task, deadline, priority, description, tags,
                    category_id, parent_task_id, owner_id)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
                   RETURNING task_id""",
                (task_name, dt.isoformat(), priority, description, tags,
                 self.category_id, self.parent_task_id, uid),
            )
            task_id = row["task_id"]
            await db.alog_action(uid, "task_created", str(task_id), task_name)
            db.invalidate_stats(uid)
            try:
                from heuristics.tag_suggester import record_task_taxonomy
                from search_recommendation.local_nlp import upsert_task_tfidf_index
                if self.category_id is not None or tags:
                    await record_task_taxonomy(
                        uid, task_name, category_id=self.category_id, tags=tags,
                        guild_id=str(interaction.guild_id) if interaction.guild_id else None,
                    )
                await upsert_task_tfidf_index(
                    task_id, uid, f"{task_name} {tags or ''} {description or ''}",
                    guild_id=str(interaction.guild_id) if interaction.guild_id else None,
                )
            except Exception:
                pass
        except Exception as exc:
            log.error("Task insert failed: %s", exc)
            await _safe_respond(interaction, t("err_db", lang))
            return

        row = await db.afetchone("SELECT * FROM tasks WHERE task_id=$1", (task_id,))
        embed = build_task_embed(row, lang, tz_name)
        view  = TaskActionView(task_id, uid, lang,
                               current_priority=priority)
        success_key = "subtask_created" if self.parent_task_id else "task_created"
        success_msg = t(success_key, lang, task_id=task_id)

        if interaction.message:
            # Replaces the public Dropdown message with the Task Details!
            await interaction.response.edit_message(
                content=success_msg, embed=embed, view=view,
            )
        else:
            await interaction.response.send_message(
                success_msg, embed=embed, view=view,
            )
        if interaction.guild is not None:
            dm_embed = discord.Embed(
                title="✅ " + t("task_created_title", lang),
                description=f"**#{task_id} — {task_name[:80]}**",
                color=0x57F287,
            )
            dm_embed.set_footer(text="To-Do List Bot Gen 2")
            await _send_dm(interaction.user, embed=dm_embed)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error("AddTaskModal.on_error: %s", error, exc_info=True)
        lang = await get_user_lang(interaction.user.id)
        await _safe_respond(interaction, t("err_generic", lang))


class EditTaskModal(ui.Modal):
    """Modal for editing an existing task — pre-fills current values."""

    def __init__(self, task_row, lang: str, tz_name: str = "Asia/Bangkok") -> None:
        super().__init__(title=t("task_edit_title", lang, task_id=task_row["task_id"])[:45])
        self.lang    = lang
        self.task_id           = task_row["task_id"]
        self.uid               = task_row["owner_id"]
        self._current_priority = task_row["priority"]  # kept from DB; changed via PriorityEditSelect
        self._has_recurrence   = bool(task_row["recurring"] or task_row["recurrence_rule"])

        # Pre-fill deadline in user-friendly format using the caller-supplied timezone
        current_dl = format_deadline(task_row["deadline"], tz_name) if task_row["deadline"] else ""
        self._initial_deadline_str = current_dl
        self._initial_deadline_raw = task_row["deadline"]
        self._initial_description  = task_row["description"]

        self.task_name = ui.TextInput(
            label=t("task_name_label", lang),
            default=task_row["task"], max_length=200,
        )
        self.deadline = ui.TextInput(
            label=t("task_deadline_label", lang),
            default=current_dl,
            placeholder=t("task_deadline_placeholder", lang),
            max_length=50,
            required=False,
        )
        self.priority = ui.TextInput(
            label=t("task_priority_label", lang),
            default=str(task_row["priority"]), max_length=1,
        )
        self.description = ui.TextInput(
            label=t("task_desc_label", lang),
            default=(task_row["description"] or "")[:1000],
            style=discord.TextStyle.paragraph,
            max_length=1000, required=False,
        )
        self.tags = ui.TextInput(
            label=t("task_tags_label", lang),
            default=(task_row["tags"] or "")[:200],
            max_length=200, required=False,
        )
        self.add_item(self.task_name)
        self.add_item(self.deadline)
        self.add_item(self.priority)
        self.add_item(self.description)
        self.add_item(self.tags)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        uid  = str(interaction.user.id)
        lang = self.lang

        if str(self.uid) != uid:
            await _safe_respond(interaction, t("task_not_owned", lang))
            return

        ok, name_or_err = validator.validate_task_name(self.task_name.value)
        if not ok:
            await _safe_respond(interaction, t(name_or_err, lang, detail=t("task_name_label", lang)))
            return

        prio_raw = self.priority.value.strip()
        if not prio_raw.isascii() or not prio_raw.isdigit() or int(prio_raw) not in range(8):
            await _safe_respond(interaction, t("task_invalid_priority", lang))
            return
        prio_val = int(prio_raw)

        tz_name = await get_user_timezone(uid)
        # Defensive deadline validation (preserves unchanged past deadline on edit)
        deadline_value = self.deadline.value.strip()
        dt = None
        deadline_changed = False
        if deadline_value:
            if deadline_value == self._initial_deadline_str:
                if self._initial_deadline_raw:
                    try:
                        dt = datetime.fromisoformat(self._initial_deadline_raw)
                    except Exception:
                        dt = None
            else:
                try:
                    dt = validate_deadline_defensive(deadline_value, tz_name)
                    deadline_changed = True
                except DeadlineValidationError as e:
                    err_msg = t(e.i18n_key, lang, **e.kwargs)
                    await _safe_respond(interaction, err_msg)
                    return
        elif self._has_recurrence:
            await _safe_respond(interaction, t("task_deadline_required_for_recurring", lang))
            return
        elif self._initial_deadline_str:
            deadline_changed = True

        description: Optional[str] = None
        if self.description.value:
            ok_d, desc_or_err = validator.validate_description(self.description.value)
            if not ok_d:
                await _safe_respond(interaction, t(desc_or_err, lang))
                return
            description = desc_or_err

        tags: Optional[str] = None
        if self.tags.value:
            ts = validator.sanitize(self.tags.value, 200)
            if validator.is_suspicious(ts):
                await _safe_respond(interaction, t("err_suspicious", lang))
                return
            tags = ts

        # ── Duplicate name check (excluding current task) ────────────────────
        conflict_row = await check_duplicate_task(
            uid, name_or_err, exclude_task_id=self.task_id
        )
        if conflict_row is not None:
            existing_dl_str = format_deadline(conflict_row["deadline"], tz_name)
            conflict_embed = discord.Embed(
                title=t("conflict_duplicate_title", lang),
                description=t(
                    "conflict_duplicate_desc", lang,
                    existing_name=conflict_row["task"],
                    existing_id=conflict_row["task_id"],
                    existing_deadline=existing_dl_str,
                ),
                color=0xFEE75C,
            )
            conflict_embed.set_footer(text="To-Do List Bot Gen 2")
            if interaction.response.is_done():
                await interaction.followup.send(embed=conflict_embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=conflict_embed, ephemeral=True)
            return

        try:
            if deadline_changed:
                res = await db.aexecute(
                    """UPDATE tasks SET task=$1, deadline=$2, priority=$3, description=$4,
                       tags=$5, dm_reminded=0, last_reminder=NULL, updated_at=NOW()
                       WHERE task_id=$6 AND owner_id=$7 AND is_deleted=FALSE""",
                    (name_or_err, dt.isoformat() if dt else None, prio_val,
                     description, tags, self.task_id, uid),
                )
            else:
                res = await db.aexecute(
                    """UPDATE tasks SET task=$1, deadline=$2, priority=$3, description=$4,
                       tags=$5, updated_at=NOW()
                       WHERE task_id=$6 AND owner_id=$7 AND is_deleted=FALSE""",
                    (name_or_err, dt.isoformat() if dt else None, prio_val,
                     description, tags, self.task_id, uid),
                )
            if isinstance(res, str) and res.endswith(" 0"):
                await _safe_respond(interaction, t("task_not_found", lang, task_id=self.task_id))
                return
            await db.alog_action(uid, "task_edited", str(self.task_id), name_or_err)
            if (self._initial_description or "") != (description or ""):
                from history_reporting.service import record_task_revision
                await record_task_revision(
                    task_id=self.task_id,
                    edited_by=uid,
                    previous_description=self._initial_description,
                    new_description=description,
                    change_source="edit",
                )
            db.invalidate_stats(uid)
        except Exception as exc:
            log.error("Task edit failed: %s", exc)
            await _safe_respond(interaction, t("err_db", lang))
            return

        row   = await db.afetchone("SELECT * FROM tasks WHERE task_id=$1 AND is_deleted=FALSE", (self.task_id,))
        if not row:
            await _safe_respond(interaction, t("task_not_found", lang, task_id=self.task_id))
            return
        embed = build_task_embed(row, lang, tz_name)
        view  = TaskActionView(self.task_id, uid, lang,
                               current_priority=prio_val)
        is_private = bool(row.get("is_private")) if hasattr(row, "get") else False
        await interaction.response.send_message(
            t("task_edit_success", lang), embed=embed, view=view, ephemeral=is_private,
        )
        if interaction.guild is not None:
            dm_embed = discord.Embed(
                title="✏️ " + t("task_updated_title", lang),
                description=f"**#{self.task_id} — {name_or_err[:80]}**",
                color=0x5865F2,
            )
            dm_embed.set_footer(text="To-Do List Bot Gen 2")
            await _send_dm(interaction.user, embed=dm_embed)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error("EditTaskModal.on_error: %s", error, exc_info=True)
        lang = await get_user_lang(interaction.user.id)
        await _safe_respond(interaction, t("err_generic", lang))


# ─────────────────────────────────────────────────────────────────────────────
# Delete Confirmation
# ─────────────────────────────────────────────────────────────────────────────

class DeleteConfirmView(ui.View):
    """60-second confirmation dialog before permanent deletion."""

    def __init__(
        self,
        task_id: int,
        uid: str,
        lang: str,
        parent_view: Optional[ui.View] = None,
    ) -> None:
        super().__init__(timeout=60)
        self.task_id     = task_id
        self.uid         = uid
        self.lang        = lang
        self.parent_view = parent_view
        self._message: Optional[discord.Message] = None
        self.confirm.label = t("btn_confirm_delete", lang)
        self.cancel_btn.label = t("cancel", lang)

    async def on_timeout(self) -> None:
        _disable_all(self)
        if self._message:
            try:
                await self._message.edit(
                    content=t("confirm_timed_out", self.lang),
                    view=self,
                )
            except Exception:
                pass

    @ui.button(label="🗑️ Confirm Delete", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: ui.Button) -> None:
        # Defer immediately — DB delete + DM send can exceed 3-second window
        await interaction.response.defer(ephemeral=True)
        if str(interaction.user.id) != self.uid:
            await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
            return
        try:
            from recovery import service as recovery_service
            is_admin = interaction.user.guild_permissions.administrator if interaction.guild else False
            deleted = await recovery_service.soft_delete_task(
                self.task_id,
                self.uid,
                is_guild_admin=is_admin,
                guild_id=str(interaction.guild.id) if interaction.guild else None,
            )
            if not deleted:
                await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
                return
        except Exception as exc:
            log.error("Task soft delete failed: %s", exc)
            await interaction.followup.send(t("err_db", self.lang), ephemeral=True)
            return
        self.stop()
        if self.parent_view is not None:
            self.parent_view.stop()
        # Edit the original confirm message via followup since we already deferred
        try:
            await interaction.edit_original_response(
                content=t("task_deleted", self.lang, task_id=self.task_id),
                embed=None, view=None,
            )
        except Exception:
            await interaction.followup.send(
                t("task_deleted", self.lang, task_id=self.task_id), ephemeral=True
            )
        if interaction.guild is not None:
            dm_embed = discord.Embed(
                title=t("task_deleted", self.lang, task_id=self.task_id),
                color=0xED4245,
            )
            dm_embed.set_footer(text=t("footer_text", self.lang))
            await _send_dm(interaction.user, embed=dm_embed)

    @ui.button(label="✖ Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        self.stop()
        await interaction.response.edit_message(
            content=t("cancel", self.lang), embed=None, view=None,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:  # type: ignore[override]
        log.error("DeleteConfirmView error (task_id=%s): %s", self.task_id, error, exc_info=True)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(t("err_generic", self.lang), ephemeral=True)
            else:
                await interaction.response.send_message(t("err_generic", self.lang), ephemeral=True)
        except Exception:
            pass


class SnoozeConfirmView(ui.View):
    """Confirmation dialog before postponing a task deadline by 1 day."""

    def __init__(self, task_id: int, uid: str, lang: str, new_deadline_iso: str, tz_name: str) -> None:
        super().__init__(timeout=60)
        self.task_id = task_id
        self.uid = uid
        self.lang = lang
        self.new_deadline_iso = new_deadline_iso
        self.tz_name = tz_name
        self.confirm.label = t("btn_confirm_snooze", lang)
        self.cancel_btn.label = t("cancel", lang)

    @ui.button(label="⏰ Confirm (+1 Day)", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        if str(interaction.user.id) != self.uid:
            await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
            return

        try:
            res = await db.aexecute(
                """UPDATE tasks
                   SET deadline=$1, dm_reminded=0, last_reminder=NULL, updated_at=NOW()
                   WHERE task_id=$2 AND owner_id=$3
                     AND is_deleted=FALSE
                     AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')""",
                (self.new_deadline_iso, self.task_id, self.uid),
            )
            if isinstance(res, str) and res.endswith(" 0"):
                await interaction.followup.send(t("task_not_found", self.lang, task_id=self.task_id), ephemeral=True)
                return
            await db.alog_action(self.uid, "task_snoozed", str(self.task_id), f"new_dl={self.new_deadline_iso}")
            db.query_cache.invalidate_tables(["tasks"])
            db.invalidate_stats(self.uid)
        except Exception as exc:
            log.error("Task snooze failed: %s", exc)
            await interaction.followup.send(t("err_db", self.lang), ephemeral=True)
            return

        self.stop()
        new_dl_str = format_deadline(self.new_deadline_iso, self.tz_name)
        await interaction.edit_original_response(
            content=t("task_snoozed", self.lang, deadline=new_dl_str),
            embed=None, view=None,
        )

    @ui.button(label="✖ Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        self.stop()
        await interaction.response.edit_message(
            content=t("cancel", self.lang), embed=None, view=None,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:  # type: ignore[override]
        log.error("SnoozeConfirmView error (task_id=%s): %s", self.task_id, error, exc_info=True)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(t("err_generic", self.lang), ephemeral=True)
            else:
                await interaction.response.send_message(t("err_generic", self.lang), ephemeral=True)
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# TaskConflictView — Conflict Resolution UI (shown on duplicate task name)
# ─────────────────────────────────────────────────────────────────────────────

class TaskConflictView(ui.View):
    """
    Shown when a duplicate task name is detected during creation (/add or subtask).
    Presents 4 resolution options:
      1. 🏷️ Auto-Rename  — save with a unique suffix e.g. "Task (2)"
      2. ⚡ Force Create — save with the original (duplicate) name
      3. 🔍 View Existing — show the existing conflicting task embed
      4. ❌ Cancel        — discard the new task
    """

    def __init__(
        self,
        uid: str,
        lang: str,
        tz_name: str,
        task_name: str,
        suggested_name: str,
        validated_dt: datetime,
        priority: int,
        description: Optional[str],
        tags: Optional[str],
        category_id: Optional[int],
        parent_task_id: Optional[int],
        conflict_row: dict,
    ) -> None:
        super().__init__(timeout=120)
        self.uid            = uid
        self.lang           = lang
        self.tz_name        = tz_name
        self.task_name      = task_name
        self.suggested_name = suggested_name
        self.validated_dt   = validated_dt
        self.priority       = priority
        self.description    = description
        self.tags           = tags
        self.category_id    = category_id
        self.parent_task_id = parent_task_id
        self.conflict_row   = conflict_row
        self.message: Optional[discord.Message] = None

        # Set dynamic button label for auto-rename (max 80 chars in Discord)
        label = t("btn_conflict_autorename", lang, new_name=suggested_name)
        self.btn_autorename.label = label[:80]
        self.btn_force.label      = t("btn_conflict_force", lang)
        self.btn_view.label       = t("btn_conflict_view", lang)
        self.btn_cancel.label     = t("btn_conflict_cancel", lang)

    async def _do_insert(
        self,
        interaction: discord.Interaction,
        final_name: str,
        success_msg_key: str = "task_created",
        **success_kwargs,
    ) -> None:
        """Insert the task with the given name and show the result."""
        lang     = self.lang
        tz_name  = self.tz_name
        uid      = self.uid
        dt       = self.validated_dt
        priority = self.priority

        try:
            row = await db.afetchone(
                """INSERT INTO tasks
                   (task, deadline, priority, description, tags,
                    category_id, parent_task_id, owner_id)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
                   RETURNING task_id""",
                (final_name, dt.isoformat(), priority, self.description, self.tags,
                 self.category_id, self.parent_task_id, uid),
            )
            task_id = row["task_id"]
            await db.alog_action(uid, "task_created", str(task_id), final_name)
            db.invalidate_stats(uid)
        except Exception as exc:
            log.error("TaskConflictView insert failed: %s", exc)
            await interaction.followup.send(t("err_db", lang), ephemeral=True)
            return

        task_row = await db.afetchone("SELECT * FROM tasks WHERE task_id=$1", (task_id,))
        embed    = build_task_embed(task_row, lang, tz_name)
        view     = TaskActionView(task_id, uid, lang, current_priority=priority)
        success_msg = t(success_msg_key, lang, task_id=task_id, **success_kwargs)
        self.stop()
        await interaction.edit_original_response(
            content=success_msg, embed=embed, view=view,
        )
        if interaction.guild is not None:
            dm_embed = discord.Embed(
                title="✅ " + t("task_created_title", lang),
                description=f"**#{task_id} — {final_name[:80]}**",
                color=0x57F287,
            )
            dm_embed.set_footer(text="To-Do List Bot Gen 2")
            await _send_dm(interaction.user, embed=dm_embed)

    async def on_timeout(self) -> None:
        _disable_all(self)
        if self.message:
            try:
                await self.message.edit(
                    content=t("timed_out", self.lang),
                    view=self,
                )
            except Exception:
                pass

    # ── Button 1: Auto-Rename ─────────────────────────────────────────────────

    @ui.button(style=discord.ButtonStyle.primary, row=0, custom_id="conflict_autorename")
    async def btn_autorename(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.defer()
        if str(interaction.user.id) != self.uid:
            await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
            return
        await self._do_insert(
            interaction,
            final_name=self.suggested_name,
            success_msg_key="conflict_autorename_done",
            new_name=self.suggested_name,
        )

    # ── Button 2: Force Create (keep duplicate name) ──────────────────────────

    @ui.button(style=discord.ButtonStyle.secondary, row=0, custom_id="conflict_force")
    async def btn_force(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.defer()
        if str(interaction.user.id) != self.uid:
            await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
            return
        await self._do_insert(
            interaction,
            final_name=self.task_name,
            success_msg_key="task_created",
        )

    # ── Button 3: View Existing Task ──────────────────────────────────────────

    @ui.button(style=discord.ButtonStyle.secondary, row=1, custom_id="conflict_view")
    async def btn_view(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        if str(interaction.user.id) != self.uid:
            await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
            return
        lang    = self.lang
        tz_name = self.tz_name
        try:
            row = await db.afetchone(
                "SELECT * FROM tasks WHERE task_id=$1 AND is_deleted=FALSE", (self.conflict_row["task_id"],)
            )
            if not row:
                await interaction.followup.send(t("task_not_found", lang, task_id=self.conflict_row["task_id"]), ephemeral=True)
                return
            embed = build_task_embed(row, lang, tz_name)
            view  = TaskActionView(row["task_id"], self.uid, lang,
                                   current_priority=row["priority"])
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        except Exception as exc:
            log.error("TaskConflictView.btn_view error: %s", exc)
            await interaction.followup.send(t("err_generic", lang), ephemeral=True)

    # ── Button 4: Cancel ──────────────────────────────────────────────────────

    @ui.button(style=discord.ButtonStyle.danger, row=1, custom_id="conflict_cancel")
    async def btn_cancel(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        self.stop()
        await interaction.response.edit_message(
            content=t("conflict_cancelled", self.lang),
            embed=None, view=None,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:  # type: ignore[override]
        log.error("TaskConflictView error: %s", error, exc_info=True)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(t("err_generic", self.lang), ephemeral=True)
            else:
                await interaction.response.send_message(t("err_generic", self.lang), ephemeral=True)
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# PrioritySelectView  (shown BEFORE AddTaskModal — step 1 of /add flow)
# ─────────────────────────────────────────────────────────────────────────────

class _PriorityForAddSelect(ui.Select):
    """Priority dropdown used in PrioritySelectView (step 1 of /add)."""

    def __init__(self, author_id: str, lang: str, category_id: Optional[int], parent_task_id: Optional[int]) -> None:
        super().__init__(
            placeholder=t("priority_select_placeholder", lang),
            options=_build_priority_options(lang, current=-1),
            min_values=1,
            max_values=1,
            row=0,
        )
        self.author_id      = author_id
        self.lang           = lang
        self.category_id    = category_id
        self.parent_task_id = parent_task_id

    async def callback(self, interaction: discord.Interaction) -> None:
        if str(interaction.user.id) != self.author_id:
            await _safe_respond(interaction, t("permission_denied", self.lang))
            return

        priority = int(self.values[0])
        # Open AddTaskModal with the chosen priority
        await interaction.response.send_modal(
            AddTaskModal(self.lang, priority=priority,
                         category_id=self.category_id,
                         parent_task_id=self.parent_task_id)
        )
        # Stop the view so it doesn't trigger on_timeout and overwrite the message later!
        self.view.stop()


class PrioritySelectView(ui.View):
    """
    Step 1 of the /add flow: show a rich Priority dropdown.
    After the user selects a priority, AddTaskModal opens automatically.
    """

    def __init__(self, author_id: str, lang: str,
                 category_id: Optional[int] = None,
                 parent_task_id: Optional[int] = None) -> None:
        super().__init__(timeout=120)
        self.lang = lang
        self.author_id = author_id
        self.add_item(_PriorityForAddSelect(author_id, lang, category_id, parent_task_id))

    @staticmethod
    def build_embed(lang: str) -> discord.Embed:
        """Build the rich embed with inline priority guide shown before the dropdown."""
        embed = discord.Embed(
            title=t("priority_select_title", lang),
            description=f"> {t('priority_select_desc', lang)}\n",
            color=0x5865F2,
        )
        low_prio = "\n".join(f"{emoji} **{t(f'priority_{v}', lang)}**" for v, emoji, _ in _PRIORITY_OPTIONS[:4])
        high_prio = "\n".join(f"{emoji} **{t(f'priority_{v}', lang)}**" for v, emoji, _ in _PRIORITY_OPTIONS[4:])
        embed.add_field(name="Standard (P0 - P3)", value=low_prio, inline=True)
        embed.add_field(name="High Priority (P4 - P7)", value=high_prio, inline=True)
        embed.set_footer(text=t("footer_text", lang))
        return embed

    async def on_timeout(self) -> None:
        # Disable all items and edit the message to indicate timeout
        for child in self.children:
            child.disabled = True
        if hasattr(self, "message") and self.message:
            try:
                await self.message.edit(
                    content=t("priority_timeout", self.lang),
                    view=self,
                )
            except Exception:
                pass

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:  # type: ignore[override]
        log.error("PrioritySelectView error: %s", error, exc_info=True)
        lang = self.lang
        try:
            if interaction.response.is_done():
                await interaction.followup.send(t("err_generic", lang), ephemeral=True)
            else:
                await interaction.response.send_message(t("err_generic", lang), ephemeral=True)
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# PriorityEditSelect  (shown inside TaskActionView — change priority inline)
# ─────────────────────────────────────────────────────────────────────────────

class PriorityEditSelect(ui.Select):
    """
    Inline priority dropdown inside TaskActionView.
    Immediately updates the task's priority in the DB when the user picks a level.
    Shown on row 3 (below the Subtask button).
    """

    def __init__(self, task_id: int, current_priority: int, lang: str) -> None:
        super().__init__(
            custom_id=f"task_{task_id}_psel",
            placeholder=t("priority_select_placeholder", lang),
            options=_build_priority_options(lang, current=current_priority),
            min_values=1,
            max_values=1,
            row=3,
        )
        self.lang = lang

    async def callback(self, interaction: discord.Interaction) -> None:
        # Defer immediately — DB write must not race against 3-second window
        await interaction.response.defer(ephemeral=True)
        view: TaskActionView = self.view  # type: ignore[assignment]
        lang = self.lang
        if str(interaction.user.id) != view.uid:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return

        new_priority = int(self.values[0])
        try:
            res = await db.aexecute(
                "UPDATE tasks SET priority=$1, updated_at=NOW() WHERE task_id=$2 AND owner_id=$3 AND is_deleted=FALSE",
                (new_priority, view.task_id, view.uid),
            )
            if isinstance(res, str) and res.endswith(" 0"):
                await interaction.followup.send(t("task_not_found", lang, task_id=view.task_id), ephemeral=True)
                return
            await db.alog_action(view.uid, "task_priority_changed",
                                 str(view.task_id), str(new_priority))
            db.invalidate_stats(view.uid)
        except Exception as exc:
            log.error("Priority update failed task_id=%d: %s", view.task_id, exc)
            await interaction.followup.send(t("err_db", lang), ephemeral=True)
            return

        prio_label = t(f"priority_{new_priority}", lang)
        await interaction.followup.send(
            t("priority_changed", lang, task_id=view.task_id, priority=prio_label),
            ephemeral=True,
        )


# ─────────────────────────────────────────────────────────────────────────────
# Category Select  (shown inside TaskActionView)
# ─────────────────────────────────────────────────────────────────────────────

class CategorySelect(ui.Select):
    """Dropdown to quickly reassign a task's category."""

    def __init__(self, task_id: int, categories: list, current_cat_id: Optional[int], lang: str) -> None:
        options = [
            discord.SelectOption(
                label=t("cat_no_category", lang),
                value="0",
                default=(current_cat_id is None),
            )
        ]
        for cat in categories[:24]:   # Discord max 25 options
            options.append(
                discord.SelectOption(
                    label=f"{cat['emoji']} {cat['name']}"[:100],
                    value=str(cat["category_id"]),
                    default=(cat["category_id"] == current_cat_id),
                )
            )
        placeholder = t("cat_select_placeholder", lang)
        super().__init__(
            custom_id=f"task_{task_id}_csel",
            placeholder=placeholder, options=options,
            row=2, min_values=1, max_values=1,
        )
        self.lang = lang

    async def callback(self, interaction: discord.Interaction) -> None:
        # Defer immediately — DB write must not race against 3-second window
        await interaction.response.defer(ephemeral=True)
        view: TaskActionView = self.view  # type: ignore[assignment]
        lang = self.lang
        if str(interaction.user.id) != view.uid:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        new_cat = int(self.values[0])
        cat_val: Optional[int] = None if new_cat == 0 else new_cat
        try:
            res = await db.aexecute(
                "UPDATE tasks SET category_id=$1, updated_at=NOW() WHERE task_id=$2 AND owner_id=$3 AND is_deleted=FALSE",
                (cat_val, view.task_id, view.uid),
            )
            if isinstance(res, str) and res.endswith(" 0"):
                await interaction.followup.send(t("task_not_found", lang, task_id=view.task_id), ephemeral=True)
                return
            await db.alog_action(view.uid, "task_category_changed", str(view.task_id), str(cat_val))
        except Exception as exc:
            log.error("Category update failed: %s", exc)
            await interaction.followup.send(t("err_db", lang), ephemeral=True)
            return
        msg = t("cat_changed_success", lang)
        await interaction.followup.send(msg, ephemeral=True)


# ─────────────────────────────────────────────────────────────────────────────
# Task Action View
# ─────────────────────────────────────────────────────────────────────────────

class TaskActionView(ui.View):
    """
    Full-featured action view attached to a task embed.
    Row 0: Done | Edit | Pin/Unpin | Subtask
    Row 1: Delete | Snooze | Files
    Row 2: Category Select
    Row 3: Priority Select
    Row 4: Progress | Comments
    """

    _ACTIVE_VIEWS: "OrderedDict[int, TaskActionView]" = OrderedDict()
    _MAX_ACTIVE_VIEWS: int = 1000

    def __init__(
        self,
        task_id: int,
        uid: str,
        lang: str,
        is_pinned: bool = False,
        categories: Optional[list] = None,
        current_cat_id: Optional[int] = None,
        current_priority: int = 0,
        timeout: Optional[float] = None,
    ) -> None:
        super().__init__(timeout=timeout)  # Persistent by default; callers may pass finite timeout for ephemeral previews
        self.task_id   = task_id
        self.uid       = uid
        self.lang      = lang
        self.is_pinned = is_pinned

        # Track live persistent views per task_id to prevent unbounded ViewStore leaks
        if timeout is None:
            prev = self._ACTIVE_VIEWS.get(task_id)
            if prev is not None and prev is not self:
                try:
                    prev.stop()
                except Exception:
                    pass
            self._ACTIVE_VIEWS[task_id] = self
            self._ACTIVE_VIEWS.move_to_end(task_id)
            while len(self._ACTIVE_VIEWS) > self._MAX_ACTIVE_VIEWS:
                _, evicted = self._ACTIVE_VIEWS.popitem(last=False)
                if evicted is not self:
                    try:
                        evicted.stop()
                    except Exception:
                        pass

        # Priority edit dropdown — always shown on row 3
        # Must be add_item()-ed BEFORE the prefix loop so it receives the task_id prefix.
        self.add_item(PriorityEditSelect(task_id, current_priority, lang))

        # Category select on row 2 — only when categories provided
        if categories is not None:
            self.add_item(CategorySelect(task_id, categories, current_cat_id, lang))

        # Encode task_id into every button/select's custom_id so interactions survive bot restarts.
        # This loop runs AFTER all add_item() calls so it covers both @ui.button items and
        # dynamically-added selects. Items (e.g. PriorityEditSelect, CategorySelect) that already
        # have the full prefix baked into their constructor are skipped to avoid double-prefixing.
        _prefix = f"task_{task_id}_"
        for child in self.children:
            if hasattr(child, "custom_id") and child.custom_id:
                if not child.custom_id.startswith(_prefix):
                    child.custom_id = f"{_prefix}{child.custom_id}"

        self._update_pin_label()
        for item in self.children:
            custom_id = getattr(item, "custom_id", None)
            if not custom_id:
                continue
            if custom_id.endswith("_done"):
                item.label = t("btn_mark_done", lang)  # type: ignore[attr-defined]
            elif custom_id.endswith("_edit"):
                item.label = t("btn_edit", lang)  # type: ignore[attr-defined]
            elif custom_id.endswith("_del"):
                item.label = t("btn_delete", lang)  # type: ignore[attr-defined]
            elif custom_id.endswith("_snz"):
                item.label = t("btn_snooze", lang)  # type: ignore[attr-defined]
            elif custom_id.endswith("_sub"):
                item.label = t("btn_subtask", lang)  # type: ignore[attr-defined]
            elif custom_id.endswith("_files"):
                item.label = t("btn_files", lang)  # type: ignore[attr-defined]
            elif custom_id == f"task_{task_id}_progress":
                item.label = t("btn_progress", lang)  # type: ignore[attr-defined]
            elif custom_id == f"task_{task_id}_comments":
                item.label = t("btn_comments", lang)  # type: ignore[attr-defined]
            elif custom_id == f"task_{task_id}_checklist":
                item.label = t("btn_checklist", lang)  # type: ignore[attr-defined]


    def _update_pin_label(self) -> None:
        pin_cid = f"task_{self.task_id}_pin"
        for item in self.children:
            if getattr(item, "custom_id", None) == pin_cid:
                item.label = t("btn_unpin", self.lang) if self.is_pinned else t("btn_pin", self.lang)  # type: ignore[attr-defined]

    async def on_timeout(self) -> None:
        pass  # timeout=None — persistent views never expire; kept as no-op for safety

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:  # type: ignore[override]
        """Catch unhandled exceptions in button/select callbacks and reply gracefully."""
        log.error("TaskActionView error (task_id=%s item=%s): %s",
                  self.task_id, getattr(item, 'custom_id', '?'), error, exc_info=True)
        lang = self.lang
        try:
            if interaction.response.is_done():
                await interaction.followup.send(t("err_generic", lang), ephemeral=True)
            else:
                await interaction.response.send_message(t("err_generic", lang), ephemeral=True)
        except Exception:
            pass

    def _check_owner(self, interaction: discord.Interaction) -> bool:
        return str(interaction.user.id) == self.uid

    # ── Mark Done ─────────────────────────────────────────────────────────────

    @ui.button(label="✅ Mark Done", style=discord.ButtonStyle.success, row=0, custom_id="done")
    async def mark_done(self, interaction: discord.Interaction, button: ui.Button) -> None:
        # Defer immediately so Discord doesn't time out while we query the DB
        await interaction.response.defer(ephemeral=True)
        lang = await get_user_lang(interaction.user.id)
        actor_id = str(interaction.user.id)
        row = await db.afetchone(
            "SELECT task, status, is_deleted, project_id, guild_id FROM tasks WHERE task_id=$1",
            (self.task_id,),
        )
        if not row:
            await interaction.followup.send(t("task_not_found", lang, task_id=self.task_id), ephemeral=True)
            return
        is_role_authorized = False
        if not self._check_owner(interaction):
            task_gid = row.get("guild_id")
            if task_gid is not None and (not interaction.guild_id or str(interaction.guild_id) != str(task_gid)):
                await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                return
            from assignments import service as assign_service
            if not await assign_service.is_user_assigned_to_task(self.task_id, actor_id, []):
                actor_roles = [
                    r.id for r in getattr(interaction.user, "roles", [])
                    if not (callable(getattr(r, "is_default", None)) and r.is_default())
                ]
                if not actor_roles or not await assign_service.is_user_assigned_to_task(self.task_id, actor_id, actor_roles):
                    await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                    return
                is_role_authorized = True
        if row.get("is_deleted"):
            await interaction.followup.send(t("task_already_in_trash", lang, task_id=self.task_id), ephemeral=True)
            return
        if row["status"] == "Completed":
            await interaction.followup.send(t("task_already_done", lang), ephemeral=True)
            return
        if row["status"] == "Cancelled":
            await interaction.followup.send(t("task_already_cancelled", lang), ephemeral=True)
            return

        if row.get("project_id") is not None:
            blocker_row = await db.afetchone(
                """SELECT d.blocked_by_task_id, bt.task, COALESCE(bt.is_private, FALSE) AS is_private, bt.owner_id
                   FROM project_task_dependencies d
                   JOIN tasks bt ON bt.task_id = d.blocked_by_task_id
                   WHERE d.task_id=$1
                     AND bt.is_deleted=FALSE
                     AND bt.status NOT IN ('Completed', 'Cancelled')
                   LIMIT 1""",
                (self.task_id,),
            )
            if blocker_row is not None:
                blocker_title = (
                    "🔒 Private Task"
                    if bool(blocker_row.get("is_private"))
                    and str(blocker_row.get("owner_id") or "") != actor_id
                    else blocker_row["task"]
                )
                blocker_label = f"#{blocker_row['blocked_by_task_id']} {blocker_title}"
                await interaction.followup.send(
                    t("proj_task_blocked", lang, blockers=blocker_label),
                    ephemeral=True,
                )
                return

        from routine_workflows import service as routine_service
        from routine_workflows.views import DoDForceConfirmView

        pending_items = await routine_service.get_pending_checklists(self.task_id)
        if pending_items:
            confirm_view = DoDForceConfirmView(
                task_id=self.task_id,
                task_name=row["task"],
                user_id=actor_id,
                lang=lang,
                pending_items=pending_items,
                origin_view=self,
            )
            await interaction.followup.send(
                embed=confirm_view.make_embed(),
                view=confirm_view,
                ephemeral=True,
            )
            return

        from assignments import service as assign_service
        from assignments.cog import _resolve_role_member_ids

        review_ok, review_state = await assign_service.is_review_gate_satisfied(self.task_id)
        if not review_ok:
            done_cnt = len(review_state.approved_by) if review_state is not None else 0
            req_cnt = review_state.required_approvals if review_state is not None else 1
            await interaction.followup.send(
                f"🛡️ {t('review_gate_blocked', lang, task_id=self.task_id, done=done_cnt, total=req_cnt)}",
                ephemeral=True,
            )
            return

        summary_pre = await assign_service.get_assignment_summary(self.task_id)
        target_guild = interaction.guild
        task_gid = row.get("guild_id")
        if summary_pre.role_ids and (target_guild is None or (task_gid and str(target_guild.id) != str(task_gid))):
            if task_gid and str(task_gid).isdigit() and getattr(interaction, "client", None):
                target_guild = interaction.client.get_guild(int(task_gid))
            if target_guild is None and summary_pre.assignment_mode == "all_signoff":
                await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                return
        role_members = _resolve_role_member_ids(target_guild, summary_pre.role_ids)
        try:
            signoff_res = await assign_service.handle_task_completion_attempt(
                self.task_id, actor_id, role_member_ids=role_members, summary=summary_pre
            )
        except assign_service.AssignmentPermissionError:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        if not signoff_res.completed:
            waiting = ", ".join(f"<@{u}>" for u in signoff_res.pending_users) or "—"
            await interaction.followup.send(
                f"✍️ {t('assign_signoff_pending', lang, done=len(signoff_res.signed_users), total=len(signoff_res.signed_users) + len(signoff_res.pending_users), waiting=waiting)}",
                ephemeral=True,
            )
            return

        completed = await gamification_service.complete_personal_task(
            self.task_id, actor_id, allow_assigned=True, role_authorized=is_role_authorized
        )
        if completed is None:
            await interaction.followup.send(t("task_already_done", lang), ephemeral=True)
            return
        await db.alog_action(actor_id, "task_completed", str(self.task_id))
        if row.get("project_id") is not None:
            from automation import engine as auto_engine
            _spawn_bg_task(
                auto_engine.dispatch_dependency_handoff(interaction.client, self.task_id, actor_id=actor_id),
                name=f"dep_handoff_{self.task_id}",
            )
        button.disabled = True
        button.style    = discord.ButtonStyle.secondary
        if interaction.message:
            try:
                is_ephemeral = bool(getattr(getattr(interaction.message, "flags", None), "ephemeral", False))
                if is_ephemeral:
                    await interaction.followup.edit_message(interaction.message.id, view=self)
                else:
                    await interaction.message.edit(view=self)
            except Exception:
                try:
                    await interaction.edit_original_response(view=self)
                except Exception:
                    pass
        self._ACTIVE_VIEWS.pop(self.task_id, None)
        self.stop()
        await interaction.followup.send(t("task_done_with_name", lang, task_id=self.task_id, task_name=row["task"]), ephemeral=True)
        if interaction.guild is not None:
            dm_embed = discord.Embed(
                title=t("task_done_with_name", lang, task_id=self.task_id, task_name=row["task"]),
                color=0x57F287,
            )
            dm_embed.set_footer(text=t("footer_text", lang))
            await _send_dm(interaction.user, embed=dm_embed)

    # ── Edit ──────────────────────────────────────────────────────────────────

    @ui.button(label="✏️ Edit", style=discord.ButtonStyle.blurple, row=0, custom_id="edit")
    async def edit(self, interaction: discord.Interaction, button: ui.Button) -> None:
        # Fetch data BEFORE responding — send_modal must be the first response
        lang = await get_user_lang(interaction.user.id)
        if not self._check_owner(interaction):
            await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
            return
        row = await db.afetchone("SELECT * FROM tasks WHERE task_id=$1 AND is_deleted=FALSE", (self.task_id,))
        if not row:
            await interaction.response.send_message(t("task_not_found", lang, task_id=self.task_id), ephemeral=True)
            return
        # Fetch the user's timezone so EditTaskModal can pre-fill the deadline correctly
        tz_name = await get_user_timezone(str(interaction.user.id))
        await interaction.response.send_modal(EditTaskModal(row, lang, tz_name=tz_name))

    # ── Pin / Unpin ───────────────────────────────────────────────────────────

    @ui.button(label="📍 Pin", style=discord.ButtonStyle.secondary, row=0, custom_id="pin")
    async def pin_toggle(self, interaction: discord.Interaction, button: ui.Button) -> None:
        # Defer immediately so Discord doesn't time out while we query the DB
        await interaction.response.defer(ephemeral=True)
        lang = await get_user_lang(interaction.user.id)
        if not self._check_owner(interaction):
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        # Re-fetch current pin state from DB — self.is_pinned can be stale after bot restart
        pin_row = await db.afetchone(
            "SELECT is_pinned FROM tasks WHERE task_id=$1 AND owner_id=$2 AND is_deleted=FALSE",
            (self.task_id, self.uid),
        )
        if not pin_row:
            await interaction.followup.send(t("task_not_found", lang, task_id=self.task_id), ephemeral=True)
            return
        current_pinned = bool(pin_row["is_pinned"])
        new_val = 0 if current_pinned else 1
        res = await db.aexecute(
            "UPDATE tasks SET is_pinned=$1, updated_at=NOW() WHERE task_id=$2 AND owner_id=$3 AND is_deleted=FALSE",
            (new_val, self.task_id, self.uid),
        )
        if isinstance(res, str) and res.endswith(" 0"):
            await interaction.followup.send(t("task_not_found", lang, task_id=self.task_id), ephemeral=True)
            return
        self.is_pinned = bool(new_val)
        db.invalidate_stats(self.uid)
        action_str = "task_pinned" if self.is_pinned else "task_unpinned"
        await db.alog_action(self.uid, action_str, str(self.task_id))
        self._update_pin_label()
        msg_key = "task_pinned" if self.is_pinned else "task_unpinned"
        await interaction.followup.send(t(msg_key, lang, task_id=self.task_id), ephemeral=True)
        if interaction.guild is not None:
            pin_label = t("task_pinned_badge", lang) if self.is_pinned else t("task_unpinned_badge", lang)
            dm_embed = discord.Embed(
                title=pin_label,
                description=f"Task **#{self.task_id}**",
                color=0xFEE75C,
            )
            dm_embed.set_footer(text="To-Do List Bot Gen 2")
            await _send_dm(interaction.user, embed=dm_embed)

    # ── Delete ────────────────────────────────────────────────────────────────

    @ui.button(label="🗑️ Delete", style=discord.ButtonStyle.danger, row=1, custom_id="del")
    async def delete(self, interaction: discord.Interaction, button: ui.Button) -> None:
        # Fetch task name BEFORE responding (send_message must be the first response)
        lang = await get_user_lang(interaction.user.id)
        if not self._check_owner(interaction):
            await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
            return
        row = await db.afetchone("SELECT task FROM tasks WHERE task_id=$1 AND is_deleted=FALSE", (self.task_id,))
        if not row:
            await interaction.response.send_message(t("task_not_found", lang, task_id=self.task_id), ephemeral=True)
            return
        # Show a rich embed confirm instead of plain text
        confirm = DeleteConfirmView(self.task_id, self.uid, lang, parent_view=self)
        confirm_embed = discord.Embed(
            title=t("delete_confirm_title", lang),
            description=t("delete_confirm_desc", lang, task_name=row["task"]),
            color=0xED4245,
        )
        confirm_embed.set_footer(text=t("footer_text", lang))
        await interaction.response.send_message(
            embed=confirm_embed, view=confirm, ephemeral=True,
        )
        try:
            confirm._message = await interaction.original_response()
        except Exception:
            pass

    # ── Snooze — Preset Selector ──────────────────────────────────────────────

    @ui.button(label="⏰ Snooze", style=discord.ButtonStyle.secondary, row=1, custom_id="snz")
    async def snooze(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        lang = await get_user_lang(interaction.user.id)
        if not self._check_owner(interaction):
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        row = await db.afetchone(
            "SELECT task, deadline, status, is_deleted FROM tasks WHERE task_id=$1", (self.task_id,)
        )
        if not row:
            await interaction.followup.send(t("task_not_found", lang, task_id=self.task_id), ephemeral=True)
            return
        if row.get("is_deleted"):
            await interaction.followup.send(t("task_already_in_trash", lang, task_id=self.task_id), ephemeral=True)
            return
        if row["status"] not in ("Pending", "In_Progress", "In_Review", "Blocked"):
            await interaction.followup.send(
                t("task_already_done", lang) if row["status"] == "Completed" else t("task_already_cancelled", lang),
                ephemeral=True,
            )
            return
        try:
            tz_name = await get_user_timezone(self.uid)
            preset_view = SnoozePresetView(self.task_id, self.uid, lang, row["deadline"], tz_name)
            await interaction.followup.send(
                t("snooze_confirm_title", lang),
                view=preset_view,
                ephemeral=True,
            )
        except Exception as exc:
            log.error("Snooze failed task_id=%d: %s", self.task_id, exc)
            await interaction.followup.send(t("err_generic", lang), ephemeral=True)

    # ── Add Subtask ───────────────────────────────────────────────────────────

    @ui.button(label="➕ Subtask", style=discord.ButtonStyle.secondary, row=0, custom_id="sub")
    async def add_subtask(self, interaction: discord.Interaction, button: ui.Button) -> None:
        # Fetch data BEFORE responding (send_message must be the first response)
        lang = await get_user_lang(interaction.user.id)
        if not self._check_owner(interaction):
            await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
            return
        row = await db.afetchone(
            "SELECT parent_task_id, status FROM tasks WHERE task_id=$1 AND is_deleted=FALSE", (self.task_id,)
        )
        if not row:
            await interaction.response.send_message(t("task_not_found", lang, task_id=self.task_id), ephemeral=True)
            return
        if row["parent_task_id"] is not None:
            await interaction.response.send_message(t("subtask_no_nested", lang), ephemeral=True)
            return
        # Defensive: prevent adding subtasks to completed or cancelled parent tasks
        if row and row["status"] in ("Completed", "Cancelled"):
            await interaction.response.send_message(t("subtask_parent_closed", lang), ephemeral=True)
            return

        uid = str(interaction.user.id)
        # Open priority selector first, then modal
        view = PrioritySelectView(uid, lang, parent_task_id=self.task_id)
        embed = discord.Embed(
            title=t("priority_select_title", lang),
            description=t("priority_select_desc", lang),
            color=0x5865F2,
        )
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    # ── File Attachments ──────────────────────────────────────────────────────

    @ui.button(label="📎 Files", style=discord.ButtonStyle.secondary, row=1, custom_id="files")
    async def view_files(self, interaction: discord.Interaction, button: ui.Button) -> None:
        """Open the file attachments view for this task."""
        await interaction.response.defer(ephemeral=True)
        lang = await get_user_lang(interaction.user.id)

        from core.config import config as bot_config
        if not bot_config.storage.enabled:
            await interaction.followup.send(t("storage_disabled", lang), ephemeral=True)
            return

        from storage import service as storage_svc
        from storage.views import build_attachments_embed, TaskAttachmentsView

        task_row = await db.afetchone(
            "SELECT task_id, task, owner_id, project_id, guild_id, COALESCE(is_private, FALSE) AS is_private, is_deleted FROM tasks WHERE task_id=$1", (self.task_id,)
        )
        if not task_row:
            await interaction.followup.send(t("task_not_found", lang, task_id=self.task_id), ephemeral=True)
            return
        if task_row.get("is_deleted"):
            await interaction.followup.send(t("task_already_in_trash", lang, task_id=self.task_id), ephemeral=True)
            return
        uid = str(interaction.user.id)
        if task_row.get("owner_id") is not None or task_row.get("project_id") is not None:
            from routine_workflows import service as routine_service
            guild_id = str(interaction.guild.id) if interaction.guild else None
            is_admin = bool(
                interaction.guild
                and getattr(interaction.user, "guild_permissions", None)
                and interaction.user.guild_permissions.administrator
            )
            try:
                await routine_service._verify_task_checklist_access(
                    task_row, uid, guild_id=guild_id, is_guild_admin=is_admin
                )
            except PermissionError:
                await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                return
        elif uid != str(self.uid):
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        task_name = task_row["task"]

        files = await storage_svc.get_attachments(self.task_id)
        embed = build_attachments_embed(self.task_id, task_name, files, lang)
        view  = TaskAttachmentsView(self.task_id, task_name, files, uid, lang)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    @ui.button(label="📈 Progress", style=discord.ButtonStyle.primary, row=4, custom_id="progress")
    async def update_progress(self, interaction: discord.Interaction, button: ui.Button) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        try:
            task = await task_features_service.get_accessible_task(
                self.task_id, uid, minimum_role="member"
            )
        except task_features_service.TaskNotFound:
            await interaction.response.send_message(
                t("task_not_found", lang, task_id=self.task_id), ephemeral=True
            )
            return
        except task_features_service.TaskAccessDenied:
            await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
            return

        await interaction.response.send_modal(
            TaskProgressModal(
                self.task_id,
                uid,
                lang,
                int(task["progress_pct"] or 0),
                interaction.message,
            )
        )

    @ui.button(label="💬 Comments", style=discord.ButtonStyle.secondary, row=4, custom_id="comments")
    async def view_comments(self, interaction: discord.Interaction, button: ui.Button) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            task, comments, total = await task_features_service.get_comments(
                self.task_id, uid, 0
            )
        except task_features_service.TaskNotFound:
            await interaction.followup.send(
                t("task_not_found", lang, task_id=self.task_id), ephemeral=True
            )
            return
        except task_features_service.TaskAccessDenied:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return

        view = TaskCommentsView(
            self.task_id, uid, lang, task["task"], 0, total
        )
        await interaction.followup.send(
            embed=view.make_embed(comments),
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @ui.button(label="☑️ Checklist", style=discord.ButtonStyle.secondary, row=4, custom_id="checklist")
    async def view_checklist(self, interaction: discord.Interaction, button: ui.Button) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True, thinking=True)
        from routine_workflows import service as routine_service
        from routine_workflows.views import TaskChecklistView

        task_row = await db.afetchone(
            "SELECT task_id, task, owner_id, project_id, guild_id, COALESCE(is_private, FALSE) AS is_private, is_deleted FROM tasks WHERE task_id=$1", (self.task_id,)
        )
        if not task_row:
            await interaction.followup.send(t("task_not_found", lang, task_id=self.task_id), ephemeral=True)
            return
        if task_row.get("is_deleted"):
            await interaction.followup.send(t("task_already_in_trash", lang, task_id=self.task_id), ephemeral=True)
            return
        if task_row.get("owner_id") is not None or task_row.get("project_id") is not None:
            guild_id = str(interaction.guild.id) if interaction.guild else None
            is_admin = bool(
                interaction.guild
                and getattr(interaction.user, "guild_permissions", None)
                and interaction.user.guild_permissions.administrator
            )
            try:
                await routine_service._verify_task_checklist_access(
                    task_row, uid, guild_id=guild_id, is_guild_admin=is_admin
                )
            except PermissionError:
                await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                return
        elif uid != str(self.uid):
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        task_name = task_row["task"]
        items = await routine_service.get_checklists(self.task_id)
        view = TaskChecklistView(self.task_id, task_name, uid, lang, items)
        await interaction.followup.send(
            embed=view.make_embed(),
            view=view,
            ephemeral=True,
        )

    @ui.button(label="📜 History", style=discord.ButtonStyle.secondary, row=4, custom_id="history")
    async def view_history(self, interaction: discord.Interaction, button: ui.Button) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True, thinking=True)
        from history_reporting import service as history_service
        from history_reporting.views import TaskHistoryView

        gid = str(interaction.guild.id) if interaction.guild else None
        is_admin = bool(
            interaction.guild
            and getattr(interaction.user, "guild_permissions", None)
            and interaction.user.guild_permissions.administrator
        )
        history = await history_service.get_task_audit_history(
            self.task_id, uid, is_guild_admin=is_admin, guild_id=gid
        )
        if not history:
            await interaction.followup.send(t("history_not_found_or_denied", lang), ephemeral=True)
            return

        view = TaskHistoryView(
            history=history,
            user_id=uid,
            lang=lang,
            origin_message=interaction.message,
            guild_id=gid,
        )
        await interaction.followup.send(
            embed=view.make_embed(),
            view=view,
            ephemeral=True,
        )

    @ui.button(label="🧩 Fields", style=discord.ButtonStyle.secondary, row=4, custom_id="custom_fields")
    async def view_custom_fields(self, interaction: discord.Interaction, button: ui.Button) -> None:
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True, thinking=True)
        row = await db.afetchone(
            "SELECT task_id, task, owner_id, project_id, guild_id, COALESCE(is_private, FALSE) AS is_private, custom_fields, is_deleted FROM tasks WHERE task_id=$1",
            (self.task_id,),
        )
        if not row or row.get("is_deleted"):
            await interaction.followup.send(t("task_not_found", lang, task_id=self.task_id), ephemeral=True)
            return
        proj_id = row.get("project_id")
        guild_id = row.get("guild_id")
        if not proj_id or not guild_id:
            await interaction.followup.send(t("field_project_task_required", lang), ephemeral=True)
            return
        from routine_workflows import service as routine_service
        inter_guild_id = str(interaction.guild.id) if interaction.guild else None
        is_admin = bool(
            interaction.guild
            and getattr(interaction.user, "guild_permissions", None)
            and interaction.user.guild_permissions.administrator
        )
        try:
            await routine_service._verify_task_checklist_access(
                row, uid, guild_id=inter_guild_id, is_guild_admin=is_admin
            )
        except PermissionError:
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        from custom_fields import service as field_service
        from custom_fields.models import parse_custom_fields_json
        from custom_fields.views import TaskCustomFieldsView

        defs = await field_service.list_field_definitions(int(proj_id), str(guild_id))
        panel = TaskCustomFieldsView(
            task_id=self.task_id,
            task_title=str(row["task"]),
            project_id=int(proj_id),
            guild_id=str(guild_id),
            field_defs=defs,
            current_values=parse_custom_fields_json(row.get("custom_fields")),
            lang=lang,
        )
        await interaction.followup.send(embed=panel.make_embed(), view=panel, ephemeral=True)


# ─────────────────────────────────────────────────────────────────────────────
# Task Filter Select
# ─────────────────────────────────────────────────────────────────────────────

class TaskFilterSelect(ui.Select):
    """Dropdown to switch the active filter in a TaskListView."""

    def __init__(self, lang: str, current: str, row: int = 0) -> None:
        options = [
            discord.SelectOption(
                label=t("tasks_filter_pending", lang), value="Pending",
                emoji="⏳", default=(current == "Pending"),
            ),
            discord.SelectOption(
                label=t("tasks_filter_done", lang), value="Completed",
                emoji="✅", default=(current == "Completed"),
            ),
            discord.SelectOption(
                label=t("tasks_filter_overdue", lang), value="overdue",
                emoji="🚨", default=(current == "overdue"),
            ),
            discord.SelectOption(
                label=t("tasks_filter_today", lang), value="today",
                emoji="📅", default=(current == "today"),
            ),
            discord.SelectOption(
                label=t("tasks_filter_pinned", lang), value="pinned",
                emoji="📌", default=(current == "pinned"),
            ),
            discord.SelectOption(
                label=t("tasks_filter_all", lang), value="all",
                emoji="📋", default=(current == "all"),
            ),
        ]
        super().__init__(
            placeholder=t("list_filter_placeholder", lang),
            options=options, row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view: TaskListView = self.view  # type: ignore[assignment]
        if str(interaction.user.id) != view.uid:
            await _safe_respond(interaction, t("permission_denied", view.lang))
            return
        view.filter_status = self.values[0]
        view.page = 1
        for opt in self.options:
            opt.default = (opt.value == view.filter_status)
        await interaction.response.defer()
        await view.update_message(interaction)


# ─────────────────────────────────────────────────────────────────────────────
# Task List View
# ─────────────────────────────────────────────────────────────────────────────

class TaskListView(ui.View):
    """Paginated task list with filter Select menu and enhanced nav buttons."""

    def __init__(
        self,
        uid: str,
        lang: str,
        tz_name: str,
        filter_status: str = "Pending",
        role_ids: Optional[list[int]] = None,
        guild_id: Optional[str] = None,
    ) -> None:
        super().__init__(timeout=600)
        self.uid           = uid
        self.lang          = lang
        self.tz_name       = tz_name
        self.filter_status = filter_status
        self.role_ids      = role_ids or []
        self.guild_id      = guild_id
        self.page          = 1
        self._message: Optional[discord.Message] = None  # set by caller after send
        self._filter_select = TaskFilterSelect(lang, filter_status, row=0)
        self.add_item(self._filter_select)
        self.refresh.label = t("btn_refresh", lang)
        # Initialize page indicator correctly before first render
        self.page_indicator.label = t("page_indicator", lang, page=1, total=1)
        self._update_nav_buttons(1, 1)

    async def on_timeout(self) -> None:
        _disable_all(self)
        # Edit the message so the user sees disabled controls instead of
        # interactive ones that will raise an error when clicked.
        try:
            if hasattr(self, "_message") and self._message:
                await self._message.edit(view=self)
        except Exception:
            pass

    async def _fetch_page(self) -> tuple[list, int, int]:
        now = datetime.now(pytz.utc).isoformat()
        fs  = self.filter_status

        owner_clauses = [
            "owner_id=$1",
            "EXISTS (SELECT 1 FROM task_assignees ta WHERE ta.task_id=tasks.task_id AND ta.user_id=$1)",
            "EXISTS (SELECT 1 FROM task_assignments ta2 WHERE ta2.task_id=tasks.task_id AND ta2.user_id=$1)",
        ]
        if fs == "overdue":
            params: list = [self.uid, now]
            cond = "status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') AND NULLIF(TRIM(deadline), '') IS NOT NULL AND deadline<$2"
        elif fs == "today":
            try:
                local_tz  = pytz.timezone(self.tz_name)
                local_now = datetime.now(pytz.utc).astimezone(local_tz)
                today_start = local_now.replace(hour=0,  minute=0,  second=0,  microsecond=0).astimezone(pytz.utc).isoformat()
                today_end   = local_now.replace(hour=23, minute=59, second=59, microsecond=0).astimezone(pytz.utc).isoformat()
            except Exception:
                # Fallback to UTC if timezone is invalid
                today_start = datetime.now(pytz.utc).replace(hour=0,  minute=0,  second=0,  microsecond=0).isoformat()
                today_end   = datetime.now(pytz.utc).replace(hour=23, minute=59, second=59).isoformat()
            params = [self.uid, today_start, today_end]
            cond = "status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') AND deadline BETWEEN $2 AND $3"
        elif fs == "pinned":
            params = [self.uid]
            cond = "is_pinned=1"
        elif fs == "all":
            params = [self.uid]
            cond = "TRUE"
        elif fs == "Pending":
            params = [self.uid]
            cond = "status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')"
        else:
            params = [self.uid, fs]
            cond = "status=$2"

        if self.role_ids and self.guild_id:
            gid_idx = len(params) + 1
            rid_idx = len(params) + 2
            params.extend([self.guild_id, self.role_ids])
            owner_clauses.append(
                f"EXISTS (SELECT 1 FROM task_role_assignments tra "
                f"WHERE tra.task_id=tasks.task_id AND tra.guild_id=${gid_idx} AND tra.role_id=ANY(${rid_idx}::BIGINT[]))"
            )

        scope_sql = f"({' OR '.join(owner_clauses)})"
        base = f"SELECT * FROM tasks WHERE {scope_sql} AND parent_task_id IS NULL AND is_deleted=FALSE AND {cond}"

        # COUNT uses a subquery so param indices are independent
        count_row   = await db.afetchone(f"SELECT COUNT(*) AS c FROM ({base}) sub", params)
        total       = count_row["c"] if count_row else 0
        total_pages = max(1, (total + TASKS_PER_PAGE - 1) // TASKS_PER_PAGE)
        self.page   = max(1, min(self.page, total_pages))
        offset      = (self.page - 1) * TASKS_PER_PAGE
        # Append LIMIT/OFFSET as the next positional params
        limit_idx  = len(params) + 1
        offset_idx = len(params) + 2
        tasks = await db.afetchall(
            f"{base} ORDER BY is_pinned DESC, priority DESC, deadline ASC LIMIT ${limit_idx} OFFSET ${offset_idx}",
            params + [TASKS_PER_PAGE, offset],
        )
        return tasks, self.page, total_pages

    def _update_nav_buttons(self, page: int, total_pages: int) -> None:
        for item in self.children:
            if isinstance(item, ui.Button):
                cid = getattr(item, "custom_id", None)
                if cid == "lv_first":
                    item.disabled = (page <= 1)
                elif cid == "lv_prev":
                    item.disabled = (page <= 1)
                elif cid == "lv_page":
                    item.label = t("page_indicator", self.lang, page=page, total=total_pages)
                elif cid == "lv_next":
                    item.disabled = (page >= total_pages)
                elif cid == "lv_last":
                    item.disabled = (page >= total_pages)
                elif cid == "lv_refresh":
                    item.label = t("btn_refresh", self.lang)

    def _update_quickaction(self, tasks: list) -> None:
        """Update or insert the TaskQuickActionSelect dropdown on row 1."""
        for item in list(self.children):
            if isinstance(item, TaskQuickActionSelect):
                self.remove_item(item)
        if tasks:
            self.add_item(TaskQuickActionSelect(tasks, self.uid, self.lang, self.tz_name, row=1))

    async def update_message(self, interaction: discord.Interaction) -> None:
        tasks, page, total_pages = await self._fetch_page()
        fs = self.filter_status
        # Build filter label — map special values to i18n keys
        filter_key_map = {
            "overdue": "tasks_filter_overdue",
            "today":   "tasks_filter_today",
            "pinned":  "tasks_filter_pinned",
            "all":     "tasks_filter_all",
            "Pending":   "tasks_filter_Pending",
            "Completed": "tasks_filter_Completed",
        }
        filter_label = t(filter_key_map.get(fs, f"tasks_filter_{fs}"), self.lang)

        # Fetch total + overdue counts for summary line (matches TasksCog.list_tasks scope)
        now_iso = datetime.now(pytz.utc).isoformat()
        stats_row = await db.afetchone(
            """SELECT COUNT(*) AS total_count,
                      COUNT(*) FILTER (WHERE status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') AND NULLIF(TRIM(deadline), '') IS NOT NULL AND deadline < $2) AS overdue_count
               FROM tasks
               WHERE (
                   owner_id=$1
                   OR EXISTS (SELECT 1 FROM task_assignees ta WHERE ta.task_id=tasks.task_id AND ta.user_id=$1)
                   OR EXISTS (SELECT 1 FROM task_assignments ta2 WHERE ta2.task_id=tasks.task_id AND ta2.user_id=$1)
               ) AND parent_task_id IS NULL AND is_deleted=FALSE""",
            (self.uid, now_iso),
        )
        total_count   = stats_row["total_count"]   if stats_row else 0
        overdue_count = stats_row["overdue_count"] if stats_row else 0
        from utils.helpers import get_user_display_mode
        display_mode  = await get_user_display_mode(self.uid)

        embed = build_task_list_embed(
            tasks, page, total_pages, self.lang, self.tz_name, filter_label,
            total_count=total_count, overdue_count=overdue_count,
            display_mode=display_mode,
        )
        self._update_nav_buttons(page, total_pages)
        self._update_quickaction(tasks)
        await interaction.edit_original_response(embed=embed, view=self)

    @ui.button(label="🔄 Refresh", style=discord.ButtonStyle.secondary, custom_id="lv_refresh", row=3)
    async def refresh(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await _safe_respond(interaction, t("permission_denied", self.lang))
            return
        await interaction.response.defer()
        await self.update_message(interaction)

    @ui.button(emoji="⏮", style=discord.ButtonStyle.secondary, custom_id="lv_first", row=2)
    async def first_page(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await _safe_respond(interaction, t("permission_denied", self.lang))
            return
        await interaction.response.defer()
        self.page = 1
        await self.update_message(interaction)

    @ui.button(emoji="◀", style=discord.ButtonStyle.primary, custom_id="lv_prev", row=2)
    async def prev_page(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await _safe_respond(interaction, t("permission_denied", self.lang))
            return
        await interaction.response.defer()
        self.page -= 1
        await self.update_message(interaction)

    @ui.button(label="📄 Page 1 / 1", style=discord.ButtonStyle.secondary, disabled=True, custom_id="lv_page", row=2)
    async def page_indicator(self, interaction: discord.Interaction, button: ui.Button) -> None:
        pass

    @ui.button(emoji="▶", style=discord.ButtonStyle.primary, custom_id="lv_next", row=2)
    async def next_page(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await _safe_respond(interaction, t("permission_denied", self.lang))
            return
        await interaction.response.defer()
        self.page += 1
        await self.update_message(interaction)

    @ui.button(emoji="⏭", style=discord.ButtonStyle.secondary, custom_id="lv_last", row=2)
    async def last_page(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await _safe_respond(interaction, t("permission_denied", self.lang))
            return
        await interaction.response.defer()
        self.page = 999_999
        await self.update_message(interaction)


# ─────────────────────────────────────────────────────────────────────────────
# Language Select
# ─────────────────────────────────────────────────────────────────────────────

class LanguageSelect(ui.Select):
    """Dropdown that lists all 9 supported languages."""

    def __init__(self, current_lang: str) -> None:
        from locales.i18n import SUPPORTED_LANGS, get_flag, get_lang_name
        options = []
        _LANG_LABELS = {
            "th": "ไทย",
            "en": "English",
            "zh": "简体中文",
            "ja": "日本語",
            "ko": "한국어",
            "es": "Español",
            "ru": "Русский",
            "fr": "Français",
            "de": "Deutsch",
        }
        for lang_code in SUPPORTED_LANGS:
            flag  = get_flag(lang_code)
            label = _LANG_LABELS.get(lang_code, lang_code.upper())
            options.append(
                discord.SelectOption(
                    label=f"{flag}  {label}",
                    value=lang_code,
                    default=(lang_code == current_lang),
                )
            )
        super().__init__(
            placeholder="🌐 Select your language...",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="language_select",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        new_lang = self.values[0]
        uid = str(interaction.user.id)
        await ensure_user(uid)
        await db.aexecute("UPDATE users SET lang=$1 WHERE user_id=$2", (new_lang, uid))
        db.user_cache.invalidate(uid)
        await db.alog_action(uid, "lang_changed", detail=new_lang)
        self.view.stop()
        # Reply immediately in the newly chosen language
        await interaction.response.edit_message(
            content=t("lang_changed", new_lang),
            embed=None,
            view=None,
        )


class LanguageView(ui.View):
    """Language selection view — contains a 9-language Select Menu."""

    def __init__(self, current_lang: str) -> None:
        super().__init__(timeout=120)
        self.current_lang = current_lang
        self._message: Optional[discord.Message] = None  # set by caller after send
        self.add_item(LanguageSelect(current_lang))

    async def on_timeout(self) -> None:
        _disable_all(self)
        try:
            if self._message:
                await self._message.edit(view=self)
        except Exception:
            pass



# ─────────────────────────────────────────────────────────────────────────────
# Snooze Preset View  (replaces single-step +1 Day confirm)
# ─────────────────────────────────────────────────────────────────────────────

class _SnoozePresetSelect(ui.Select):
    """Dropdown with snooze duration options (1h / 3h / 1d / 3d / next Monday)."""

    def __init__(self, task_id: int, uid: str, lang: str, current_deadline: str, tz_name: str) -> None:
        from datetime import datetime, timedelta
        import pytz as _pytz

        self.task_id   = task_id
        self.uid       = uid
        self.lang      = lang
        self.tz_name   = tz_name
        self.current_deadline = current_deadline

        # Pre-compute preset values
        try:
            cur_dt = datetime.fromisoformat(current_deadline)
            if cur_dt.tzinfo is None:
                cur_dt = _pytz.utc.localize(cur_dt)
        except Exception:
            cur_dt = datetime.now(_pytz.utc)
        now = datetime.now(_pytz.utc)
        base = max(cur_dt, now)   # if overdue, snooze from now

        try:
            local_tz = _pytz.timezone(tz_name)
        except Exception:
            local_tz = _pytz.utc

        def _next_monday_local(now_utc_dt, base_utc_dt):
            now_local = now_utc_dt.astimezone(local_tz)
            base_local = base_utc_dt.astimezone(local_tz)
            days = (7 - now_local.weekday()) % 7
            if days == 0:
                days = 7
            target_date = (now_local + timedelta(days=days)).date()
            naive_target = datetime(
                target_date.year, target_date.month, target_date.day,
                base_local.hour, base_local.minute,
            )
            return local_tz.localize(naive_target).astimezone(_pytz.utc)

        self._presets = {
            "1h":   base + timedelta(hours=1),
            "3h":   base + timedelta(hours=3),
            "1d":   base + timedelta(days=1),
            "3d":   base + timedelta(days=3),
            "mon":  _next_monday_local(now, base),
        }

        options = [
            discord.SelectOption(label=t("snooze_preset_1h",   lang), value="1h",  emoji="⏰"),
            discord.SelectOption(label=t("snooze_preset_3h",   lang), value="3h",  emoji="⏰"),
            discord.SelectOption(label=t("snooze_preset_1d",   lang), value="1d",  emoji="📅"),
            discord.SelectOption(label=t("snooze_preset_3d",   lang), value="3d",  emoji="📅"),
            discord.SelectOption(label=t("snooze_preset_next_week", lang), value="mon", emoji="📅"),
        ]
        super().__init__(
            placeholder=t("snooze_preset_placeholder", lang),
            options=options,
            min_values=1, max_values=1, row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if str(interaction.user.id) != self.uid:
            await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
            return

        preset = self.values[0]
        new_dl = self._presets[preset]
        try:
            res = await db.aexecute(
                "UPDATE tasks SET deadline=$1, dm_reminded=0, last_reminder=NULL, updated_at=NOW() "
                "WHERE task_id=$2 AND owner_id=$3 AND is_deleted=FALSE AND status NOT IN ('Completed', 'Cancelled')",
                (new_dl.isoformat(), self.task_id, self.uid),
            )
            if isinstance(res, str) and res.endswith(" 0"):
                await interaction.followup.send(t("task_not_found", self.lang, task_id=self.task_id), ephemeral=True)
                return
            await db.alog_action(self.uid, "task_snoozed", str(self.task_id), f"preset={preset}")
            db.invalidate_stats(self.uid)
        except Exception as exc:
            log.error("Snooze preset failed task_id=%d: %s", self.task_id, exc)
            await interaction.followup.send(t("err_db", self.lang), ephemeral=True)
            return

        new_dl_str = format_deadline(new_dl.isoformat(), self.tz_name)
        self.view.stop()
        await interaction.edit_original_response(
            content=t("task_snoozed", self.lang, deadline=new_dl_str),
            embed=None, view=None,
        )


class SnoozePresetView(ui.View):
    """View shown when user clicks 'Snooze' in TaskActionView — shows preset options."""

    def __init__(self, task_id: int, uid: str, lang: str, current_deadline: str, tz_name: str) -> None:
        super().__init__(timeout=60)
        self._select = _SnoozePresetSelect(task_id, uid, lang, current_deadline, tz_name)
        self.add_item(self._select)

    async def on_timeout(self) -> None:
        _disable_all(self)


# ─────────────────────────────────────────────────────────────────────────────
# Quick Action Select for TaskListView / TodayView / OverdueView
# ─────────────────────────────────────────────────────────────────────────────

class TaskQuickActionSelect(ui.Select):
    """
    Dropdown for quick actions on tasks shown in a list view.
    Options: Mark Done · Pin/Unpin · Snooze +1d · View Detail
    """

    def __init__(self, tasks: list, uid: str, lang: str, tz_name: str, row: int = 0) -> None:
        self.uid     = uid
        self.lang    = lang
        self.tz_name = tz_name

        options = [
            discord.SelectOption(
                label=f"#{r['task_id']} — {r['task'][:40]}",
                value=str(r["task_id"]),
                description=format_deadline(r.get("deadline"), tz_name)[:50] if r.get("deadline") else "",
            )
            for r in tasks[:25]
        ]
        if not options:
            options = [discord.SelectOption(label=t("quickaction_none", lang), value="0")]

        super().__init__(
            placeholder=t("quickaction_placeholder", lang),
            options=options,
            min_values=1, max_values=1,
            row=row,
        )
        self._tasks_by_id = {str(r["task_id"]): r for r in tasks}

    async def callback(self, interaction: discord.Interaction) -> None:
        if str(interaction.user.id) != self.uid:
            await _safe_respond(interaction, t("permission_denied", self.lang))
            return
        task_id_str = self.values[0]
        if task_id_str == "0":
            await _safe_respond(interaction, t("quickaction_select_hint", self.lang))
            return

        task_id = int(task_id_str)
        row = await db.afetchone("SELECT * FROM tasks WHERE task_id=$1 AND is_deleted=FALSE", (task_id,))
        if not row:
            await _safe_respond(interaction, t("task_not_found", self.lang, task_id=task_id))
            return

        # Build a sub-menu ephemeral message with 4 buttons for the chosen task
        action_view = _QuickActionButtons(task_id, self.uid, self.lang, self.tz_name, row)
        embed = discord.Embed(
            title=f"⚡ {row['task'][:60]}",
            description=t("quickaction_select_hint", self.lang),
            color=0x5865F2,
        )
        embed.set_footer(text=t("footer_text", self.lang))
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, view=action_view, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, view=action_view, ephemeral=True)


class _QuickActionButtons(ui.View):
    """Ephemeral view with 4 quick-action buttons for a selected task."""

    def __init__(self, task_id: int, uid: str, lang: str, tz_name: str, row_data) -> None:
        super().__init__(timeout=60)
        self.task_id  = task_id
        self.uid      = uid
        self.lang     = lang
        self.tz_name  = tz_name
        self.row_data = row_data
        self.quick_done.label = t("btn_mark_done", lang)
        self.quick_pin.label = t("btn_pin", lang)
        self.quick_snooze.label = t("btn_quick_snooze_1d", lang)
        self.quick_detail.label = t("btn_detail", lang)

    @ui.button(label="✅ Done", style=discord.ButtonStyle.success)
    async def quick_done(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        actor_id = str(interaction.user.id)
        r = await db.afetchone(
            "SELECT owner_id, task, status, is_deleted, project_id, guild_id FROM tasks WHERE task_id=$1",
            (self.task_id,),
        )
        if not r:
            await interaction.followup.send(
                t("task_not_found", self.lang, task_id=self.task_id), ephemeral=True
            )
            return
        is_role_authorized = False
        task_owner = str(r.get("owner_id") or "") if "owner_id" in r else self.uid
        if actor_id != task_owner:
            task_gid = r.get("guild_id")
            if task_gid is not None and (not interaction.guild_id or str(interaction.guild_id) != str(task_gid)):
                await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
                return
            from assignments import service as assign_service
            if not await assign_service.is_user_assigned_to_task(self.task_id, actor_id, []):
                actor_roles = [
                    role.id for role in getattr(interaction.user, "roles", [])
                    if not (callable(getattr(role, "is_default", None)) and role.is_default())
                ]
                if not actor_roles or not await assign_service.is_user_assigned_to_task(self.task_id, actor_id, actor_roles):
                    await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
                    return
                is_role_authorized = True
        if r.get("is_deleted"):
            await interaction.followup.send(
                t("task_already_in_trash", self.lang, task_id=self.task_id), ephemeral=True
            )
            return
        if r["status"] == "Completed":
            await interaction.followup.send(t("task_already_done", self.lang), ephemeral=True)
            return
        if r["status"] == "Cancelled":
            await interaction.followup.send(t("task_already_cancelled", self.lang), ephemeral=True)
            return

        if r.get("project_id") is not None:
            blocker_row = await db.afetchone(
                """SELECT d.blocked_by_task_id, bt.task, COALESCE(bt.is_private, FALSE) AS is_private, bt.owner_id
                   FROM project_task_dependencies d
                   JOIN tasks bt ON bt.task_id = d.blocked_by_task_id
                   WHERE d.task_id=$1
                     AND bt.is_deleted=FALSE
                     AND bt.status NOT IN ('Completed', 'Cancelled')
                   LIMIT 1""",
                (self.task_id,),
            )
            if blocker_row is not None:
                blocker_title = (
                    "🔒 Private Task"
                    if bool(blocker_row.get("is_private"))
                    and str(blocker_row.get("owner_id") or "") != actor_id
                    else blocker_row["task"]
                )
                blocker_label = f"#{blocker_row['blocked_by_task_id']} {blocker_title}"
                await interaction.followup.send(
                    t("proj_task_blocked", self.lang, blockers=blocker_label),
                    ephemeral=True,
                )
                return

        from routine_workflows import service as routine_service
        from routine_workflows.views import DoDForceConfirmView

        pending_items = await routine_service.get_pending_checklists(self.task_id)
        if pending_items:
            confirm_view = DoDForceConfirmView(
                task_id=self.task_id,
                task_name=r["task"],
                user_id=actor_id,
                lang=self.lang,
                pending_items=pending_items,
                origin_view=self,
            )
            await interaction.followup.send(
                embed=confirm_view.make_embed(),
                view=confirm_view,
                ephemeral=True,
            )
            return

        from assignments import service as assign_service
        from assignments.cog import _resolve_role_member_ids

        review_ok, review_state = await assign_service.is_review_gate_satisfied(self.task_id)
        if not review_ok:
            done_cnt = len(review_state.approved_by) if review_state is not None else 0
            req_cnt = review_state.required_approvals if review_state is not None else 1
            await interaction.followup.send(
                f"🛡️ {t('review_gate_blocked', self.lang, task_id=self.task_id, done=done_cnt, total=req_cnt)}",
                ephemeral=True,
            )
            return

        summary_pre = await assign_service.get_assignment_summary(self.task_id)
        target_guild = interaction.guild
        task_gid = r.get("guild_id")
        if summary_pre.role_ids and (target_guild is None or (task_gid and str(target_guild.id) != str(task_gid))):
            if task_gid and str(task_gid).isdigit() and getattr(interaction, "client", None):
                target_guild = interaction.client.get_guild(int(task_gid))
            if target_guild is None and summary_pre.assignment_mode == "all_signoff":
                await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
                return
        role_members = _resolve_role_member_ids(target_guild, summary_pre.role_ids)
        try:
            signoff_res = await assign_service.handle_task_completion_attempt(
                self.task_id, actor_id, role_member_ids=role_members, summary=summary_pre
            )
        except assign_service.AssignmentPermissionError:
            await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
            return
        if not signoff_res.completed:
            waiting = ", ".join(f"<@{u}>" for u in signoff_res.pending_users) or "—"
            await interaction.followup.send(
                f"✍️ {t('assign_signoff_pending', self.lang, done=len(signoff_res.signed_users), total=len(signoff_res.signed_users) + len(signoff_res.pending_users), waiting=waiting)}",
                ephemeral=True,
            )
            return

        completed = await gamification_service.complete_personal_task(
            self.task_id, actor_id, allow_assigned=True, role_authorized=is_role_authorized
        )
        if completed is None:
            await interaction.followup.send(t("task_already_done", self.lang), ephemeral=True)
            return
        await db.alog_action(actor_id, "task_completed", str(self.task_id))
        if r.get("project_id") is not None:
            from automation import engine as auto_engine
            _spawn_bg_task(
                auto_engine.dispatch_dependency_handoff(interaction.client, self.task_id, actor_id=actor_id),
                name=f"dep_handoff_{self.task_id}",
            )
        self.stop()
        await interaction.followup.send(
            t("task_done_with_name", self.lang, task_id=self.task_id, task_name=r["task"]),
            ephemeral=True,
        )

    @ui.button(label="📌 Pin", style=discord.ButtonStyle.secondary)
    async def quick_pin(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        actor_id = str(interaction.user.id)
        if actor_id != self.uid:
            await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
            return
        pin_row = await db.afetchone("SELECT owner_id, is_pinned, is_deleted FROM tasks WHERE task_id=$1", (self.task_id,))
        if not pin_row:
            await interaction.followup.send(t("task_not_found", self.lang, task_id=self.task_id), ephemeral=True)
            return
        if pin_row.get("is_deleted"):
            await interaction.followup.send(
                t("task_already_in_trash", self.lang, task_id=self.task_id), ephemeral=True
            )
            return
        if pin_row.get("owner_id") is not None and str(pin_row["owner_id"]) != actor_id:
            await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
            return
        new_val = 0 if pin_row["is_pinned"] else 1
        await db.aexecute(
            "UPDATE tasks SET is_pinned=$1 WHERE task_id=$2 AND owner_id=$3 AND is_deleted=FALSE",
            (new_val, self.task_id, actor_id),
        )
        await db.alog_action(self.uid, "task_pinned" if new_val else "task_unpinned", str(self.task_id))
        db.invalidate_stats(self.uid)
        msg_key = "task_pinned" if new_val else "task_unpinned"
        await interaction.followup.send(t(msg_key, self.lang, task_id=self.task_id), ephemeral=True)

    @ui.button(label="⏰ Snooze +1d", style=discord.ButtonStyle.secondary)
    async def quick_snooze(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        actor_id = str(interaction.user.id)
        if actor_id != self.uid:
            await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
            return
        r = await db.afetchone("SELECT owner_id, status, deadline, is_deleted FROM tasks WHERE task_id=$1", (self.task_id,))
        if not r:
            await interaction.followup.send(t("task_not_found", self.lang, task_id=self.task_id), ephemeral=True)
            return
        if r.get("is_deleted"):
            await interaction.followup.send(
                t("task_already_in_trash", self.lang, task_id=self.task_id), ephemeral=True
            )
            return
        if r.get("owner_id") is not None and str(r["owner_id"]) != actor_id:
            await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
            return
        if r.get("status") == "Completed":
            await interaction.followup.send(t("task_already_done", self.lang), ephemeral=True)
            return
        if r.get("status") == "Cancelled":
            await interaction.followup.send(t("task_already_cancelled", self.lang), ephemeral=True)
            return
        new_dl = calculate_defensive_snooze(r["deadline"])
        res = await db.aexecute(
            "UPDATE tasks SET deadline=$1, dm_reminded=0, last_reminder=NULL, updated_at=NOW() WHERE task_id=$2 AND owner_id=$3 AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') AND is_deleted=FALSE",
            (new_dl, self.task_id, actor_id),
        )
        if isinstance(res, str) and res.endswith(" 0"):
            await interaction.followup.send(t("task_not_found", self.lang, task_id=self.task_id), ephemeral=True)
            return
        await db.alog_action(self.uid, "task_snoozed", str(self.task_id))
        db.invalidate_stats(self.uid)
        await interaction.followup.send(
            t("task_snoozed", self.lang, deadline=format_deadline(new_dl, self.tz_name)),
            ephemeral=True,
        )

    @ui.button(label="🔍 Detail", style=discord.ButtonStyle.blurple)
    async def quick_detail(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        if str(interaction.user.id) != self.uid:
            await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
            return
        from utils.helpers import build_task_embed
        r = await db.afetchone("SELECT *, is_deleted FROM tasks WHERE task_id=$1", (self.task_id,))
        if not r:
            await interaction.followup.send(t("task_not_found", self.lang, task_id=self.task_id), ephemeral=True)
            return
        if r.get("is_deleted"):
            await interaction.followup.send(
                t("task_already_in_trash", self.lang, task_id=self.task_id), ephemeral=True
            )
            return
        owner_uid = str(r.get("owner_id") or self.uid)
        embed = build_task_embed(r, self.lang, self.tz_name)
        view  = TaskActionView(self.task_id, owner_uid, self.lang,
                               is_pinned=bool(r.get("is_pinned", 0)),
                               current_priority=r.get("priority", 0),
                               timeout=900.0)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)


# ─────────────────────────────────────────────────────────────────────────────
# TodayView — interactive /today embed with Refresh + Quick Actions
# ─────────────────────────────────────────────────────────────────────────────

class TodayView(ui.View):
    """Interactive view for /today — refresh + quick action dropdown."""

    def __init__(self, uid: str, lang: str, tz_name: str, tasks: list) -> None:
        super().__init__(timeout=300)
        self.uid     = uid
        self.lang    = lang
        self.tz_name = tz_name
        self._tasks  = tasks
        self.refresh.label = t("btn_refresh", lang)
        self.view_all.label = t("btn_view_all", lang)
        if tasks:
            self.add_item(TaskQuickActionSelect(tasks, uid, lang, tz_name, row=0))

    @ui.button(label="🔄 Refresh", style=discord.ButtonStyle.secondary, row=1)
    async def refresh(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await _safe_respond(interaction, t("permission_denied", self.lang))
            return
        await interaction.response.defer()
        embed, new_view = await _build_today_embed_and_view(self.uid, self.lang, self.tz_name)
        self.stop()
        await interaction.edit_original_response(embed=embed, view=new_view)

    @ui.button(label="📋 View All", style=discord.ButtonStyle.blurple, row=1)
    async def view_all(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await _safe_respond(interaction, t("permission_denied", self.lang))
            return
        await interaction.response.defer(ephemeral=True)
        from utils.helpers import build_task_list_embed, get_user_display_mode
        view = TaskListView(self.uid, self.lang, self.tz_name, "today")
        tasks, page, tot = await view._fetch_page()
        display_mode = await get_user_display_mode(self.uid)
        embed = build_task_list_embed(tasks, page, tot, self.lang, self.tz_name,
                                      t("tasks_filter_today", self.lang),
                                      display_mode=display_mode)
        view._update_nav_buttons(page, tot)
        view._update_quickaction(tasks)
        sent_msg = await interaction.followup.send(embed=embed, view=view, ephemeral=True, wait=True)
        view._message = sent_msg

    async def on_timeout(self) -> None:
        _disable_all(self)


async def _build_today_embed_and_view(uid: str, lang: str, tz_name: str):
    """Helper that (re-)builds the Today embed + TodayView."""
    from utils.helpers import format_deadline, time_left_str, get_user_display_mode, _compact_deadline_label
    now_utc  = datetime.now(pytz.utc)
    display_mode = await get_user_display_mode(uid)
    is_compact = display_mode == "compact"
    try:
        local_tz = pytz.timezone(tz_name)
    except Exception:
        local_tz = pytz.utc
    local_now = now_utc.astimezone(local_tz)
    start = local_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(pytz.utc).isoformat()
    end   = local_now.replace(hour=23, minute=59, second=59, microsecond=0).astimezone(pytz.utc).isoformat()

    tasks, overdue_row = await asyncio.gather(
        db.afetchall(
            "SELECT * FROM tasks WHERE owner_id=$1 AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') AND is_deleted=FALSE AND deadline BETWEEN $2 AND $3 ORDER BY deadline ASC LIMIT 100",
            (uid, start, end),
        ),
        db.afetchone(
            "SELECT COUNT(*) AS c FROM tasks WHERE owner_id=$1 AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') AND is_deleted=FALSE AND NULLIF(TRIM(deadline), '') IS NOT NULL AND deadline < $2",
            (uid, now_utc.isoformat()),
        ),
    )
    overdue_c = overdue_row["c"] if overdue_row else 0

    from locales.i18n import t as _t
    color = 0xED4245 if overdue_c > 0 else (0xE67E22 if any(r["priority"] >= 4 for r in tasks) else 0x5865F2)
    local_date = local_now.strftime("%d/%m/%Y")
    embed = discord.Embed(
        title=f"{_t('today_view_title', lang)} — {local_date}",
        color=color,
    )
    if not tasks:
        embed.description = "> " + _t("tasks_empty", lang)
    else:
        lines = [f"**{_t('today_summary', lang, count=len(tasks), overdue=overdue_c)}**\n"]
        for r in tasks:
            try:
                dt = datetime.fromisoformat(r["deadline"])
                if dt.tzinfo is None:
                    dt = pytz.utc.localize(dt)
                is_overdue = dt < now_utc
            except Exception:
                is_overdue = False
            icon = "🚨" if is_overdue else "⏳"
            if is_compact:
                short_dl = _compact_deadline_label(r["deadline"], tz_name)
                line = f"{icon} `#{r['task_id']}` {r['task'][:30]} · `{short_dl}`"
            else:
                tl   = time_left_str(r["deadline"])
                dl   = format_deadline(r["deadline"], tz_name)
                line = f"{icon} `#{r['task_id']}` **{r['task'][:50]}**\n   ╰ 📅 `{dl}`  ·  ⏱️ `{tl}`"
            current_len = sum(len(x) + 1 for x in lines)
            if current_len + len(line) + 30 > 3900:
                remaining = len(tasks) - (len(lines) - 1)
                lines.append(f"\n{_t('and_more_tasks', lang, count=remaining)}")
                break
            lines.append(line)
        embed.description = "\n".join(lines)
        footer_txt = (
            f"{_t('today_footer_count', lang, count=len(tasks))}"
            if is_compact
            else f"{_t('today_footer_count', lang, count=len(tasks))}  |  {_t('footer_text', lang)}"
        )
        embed.set_footer(text=footer_txt)

    view = TodayView(uid, lang, tz_name, list(tasks))
    return embed, view


# ─────────────────────────────────────────────────────────────────────────────
# OverdueView — interactive /overdue embed with Refresh + Quick Actions
# ─────────────────────────────────────────────────────────────────────────────

class OverdueView(ui.View):
    """Interactive view for /overdue — refresh + quick action dropdown."""

    def __init__(self, uid: str, lang: str, tz_name: str, tasks: list) -> None:
        super().__init__(timeout=300)
        self.uid     = uid
        self.lang    = lang
        self.tz_name = tz_name
        self._tasks  = tasks
        self.refresh.label = t("btn_refresh", lang)
        self.view_all.label = t("btn_view_all", lang)
        if tasks:
            self.add_item(TaskQuickActionSelect(tasks, uid, lang, tz_name, row=0))

    @ui.button(label="🔄 Refresh", style=discord.ButtonStyle.secondary, row=1)
    async def refresh(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await _safe_respond(interaction, t("permission_denied", self.lang))
            return
        await interaction.response.defer()
        embed, new_view = await _build_overdue_embed_and_view(self.uid, self.lang, self.tz_name)
        self.stop()
        await interaction.edit_original_response(embed=embed, view=new_view)

    @ui.button(label="📋 View All", style=discord.ButtonStyle.blurple, row=1)
    async def view_all(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if str(interaction.user.id) != self.uid:
            await _safe_respond(interaction, t("permission_denied", self.lang))
            return
        await interaction.response.defer(ephemeral=True)
        from utils.helpers import build_task_list_embed, get_user_display_mode
        view = TaskListView(self.uid, self.lang, self.tz_name, "overdue")
        tasks, page, tot = await view._fetch_page()
        display_mode = await get_user_display_mode(self.uid)
        embed = build_task_list_embed(tasks, page, tot, self.lang, self.tz_name,
                                      t("tasks_filter_overdue", self.lang),
                                      display_mode=display_mode)
        view._update_nav_buttons(page, tot)
        view._update_quickaction(tasks)
        sent_msg = await interaction.followup.send(embed=embed, view=view, ephemeral=True, wait=True)
        view._message = sent_msg

    async def on_timeout(self) -> None:
        _disable_all(self)


async def _build_overdue_embed_and_view(uid: str, lang: str, tz_name: str):
    """Helper that (re-)builds the Overdue embed + OverdueView."""
    from utils.helpers import format_deadline, time_left_str, get_user_display_mode, _compact_deadline_label
    from locales.i18n import t as _t
    display_mode = await get_user_display_mode(uid)
    is_compact = display_mode == "compact"
    now = datetime.now(pytz.utc).isoformat()
    tasks = await db.afetchall(
        "SELECT * FROM tasks WHERE owner_id=$1 AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') AND is_deleted=FALSE AND NULLIF(TRIM(deadline), '') IS NOT NULL AND deadline<$2 ORDER BY deadline ASC LIMIT 100",
        (uid, now),
    )
    embed = discord.Embed(title=_t("overdue_view_title", lang), color=0xED4245)
    if not tasks:
        embed.description = "> ✅ " + _t("overdue_none", lang)
    else:
        summary = _t("overdue_summary", lang, total=len(tasks))
        lines   = [f"**{summary}**"] if is_compact else [f"**{summary}**\n> *{_t('overdue_note', lang)}*\n"]
        for r in tasks:
            if is_compact:
                short_dl = _compact_deadline_label(r["deadline"], tz_name)
                line = f"🚨 `#{r['task_id']}` {r['task'][:30]} · `{short_dl}`"
            else:
                line = (
                    f"🚨 `#{r['task_id']}` **{r['task'][:50]}**\n"
                    f"   ╰─ 📅 `{format_deadline(r['deadline'], tz_name)}`  (⏱️ `{time_left_str(r['deadline'])}`)"
                )
            current_len = sum(len(x) + 1 for x in lines)
            if current_len + len(line) + 30 > 3900:
                remaining = len(tasks) - (len(lines) - 1)
                lines.append(f"\n{_t('and_more_tasks', lang, count=remaining)}")
                break
            lines.append(line)
        embed.description = "\n".join(lines)
        footer_txt = (
            f"{_t('overdue_footer_count', lang, count=len(tasks))}"
            if is_compact
            else f"{_t('overdue_footer_count', lang, count=len(tasks))}  |  {_t('footer_text', lang)}"
        )
        embed.set_footer(text=footer_txt)
    view = OverdueView(uid, lang, tz_name, list(tasks))
    return embed, view


# ─────────────────────────────────────────────────────────────────────────────
# Startup: Re-register all persistent task views
# ─────────────────────────────────────────────────────────────────────────────

async def register_all_persistent_views(bot: discord.Client) -> None:
    """
    Re-register a TaskActionView for every task in the DB so that buttons on
    old Discord messages continue to work after a bot restart.

    How it works:
      - Each button's custom_id encodes the task_id (e.g. "task_42_done").
      - bot.add_view(view) without message_id tells discord.py to match ANY
        incoming component interaction whose custom_id equals one of the
        view children's custom_ids.
      - Result: every task's buttons stay interactive indefinitely.

    Call this once from setup_hook() — before the bot is marked as ready.
    """
    from core.database import db as _db

    limit = getattr(config.bot, "persistent_views_limit", 500)
    max_days = getattr(config.bot, "persistent_views_max_days", 30)
    rows = await _db.afetchall(
        """SELECT t.task_id, t.owner_id, t.priority, t.is_pinned,
                  COALESCE(u.lang, $1) AS lang
           FROM tasks t
           LEFT JOIN users u ON t.owner_id = u.user_id
           WHERE t.status != 'Cancelled'
             AND t.is_deleted = FALSE
             AND (t.status != 'Completed' OR t.updated_at >= NOW() - ($2 || ' days')::INTERVAL)
           ORDER BY t.task_id DESC
           LIMIT $3""",
        (config.bot.default_lang, str(max_days), limit),
    )

    # Pre-fetch all categories once (system + per-user) to avoid N+1 queries
    all_categories = await _db.afetchall(
        "SELECT * FROM categories ORDER BY owner_id, name"
    )
    # Group by owner_id for quick lookup: {owner_id: [cat_rows], 'system': [cat_rows]}
    from collections import defaultdict
    cats_by_owner: dict = defaultdict(list)
    system_cats: list = []
    for cat in all_categories:
        if cat["owner_id"] == "system":
            system_cats.append(cat)
        else:
            cats_by_owner[cat["owner_id"]].append(cat)

    count = 0
    for row in rows:
        try:
            uid = row["owner_id"]
            # Merge system categories + user's own categories
            user_cats = system_cats + cats_by_owner.get(uid, [])
            view = TaskActionView(
                task_id=row["task_id"],
                uid=uid,
                lang=row["lang"],
                is_pinned=bool(row["is_pinned"]) if row["is_pinned"] is not None else False,
                categories=user_cats if user_cats else None,
                current_priority=row["priority"] if row["priority"] is not None else 0,
            )
            bot.add_view(view)
            count += 1
        except Exception as exc:
            log.warning("Persistent view registration failed task_id=%s: %s", row["task_id"], exc)
    log.info("✓ Registered %d persistent task views (post-restart button coverage)", count)
