"""
handlers/tasks_cog.py — Slash commands for task management v4 (PostgreSQL)
Changes over v3:
  - SQL placeholders: ? → $N (PostgreSQL/asyncpg)
  - CURRENT_TIMESTAMP → NOW()
  - _async_build_task_embed: uses $1, $2 placeholders
"""
from __future__ import annotations

import asyncio
import logging
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
import pytz

from core.database import db
from core.security import rate_limit_check, rate_limiter, validator
from core.config import config
from locales.i18n import t
from utils.helpers import (
    get_user_lang, get_user_timezone, get_user_display_mode, ensure_user,
    build_task_embed, build_task_list_embed, build_stats_embed, build_csv_export,
    format_deadline, time_left_str, build_task_stats_embed,
)
from utils.conflict_resolver import validate_deadline_defensive, DeadlineValidationError
from handlers.task_views import (
    AddTaskModal, TaskActionView, TaskListView, DeleteConfirmView,
    TASKS_PER_PAGE, _send_dm,
    TodayView, OverdueView, SnoozePresetView,
    _build_today_embed_and_view, _build_overdue_embed_and_view,
)
from recurrence.rules import validate_rule
from gamification import service as gamification_service
from heuristics.dedup import find_potential_duplicate

log = logging.getLogger(__name__)

_BG_TASKS: set[asyncio.Task] = set()


def _spawn_bg_task(coro, *, name: str = "tasks_bg") -> asyncio.Task:
    """Create a tracked background task with done-callback exception logging."""
    task = asyncio.create_task(coro, name=name)
    _BG_TASKS.add(task)

    def _on_done(done_task: asyncio.Task) -> None:
        _BG_TASKS.discard(done_task)
        if done_task.cancelled():
            return
        exc = done_task.exception()
        if exc is not None:
            log.error("Tasks background task %s failed: %s", name, exc, exc_info=exc)

    task.add_done_callback(_on_done)
    return task


async def _async_build_task_embed(row, lang: str, tz_name: str) -> discord.Embed:
    """Async wrapper: fetches subtasks + category then builds the embed."""
    task_id = row["task_id"]

    cat_id = row.get("category_id") if hasattr(row, "get") else row["category_id"]
    subtasks_coro = db.afetchall(
        "SELECT task_id, task, status FROM tasks WHERE parent_task_id=$1 AND status != 'Cancelled' AND is_deleted = FALSE ORDER BY task_id ASC",
        (task_id,),
    )
    if cat_id:
        subtasks, category = await asyncio.gather(
            subtasks_coro,
            db.afetchone(
                "SELECT name, emoji FROM categories WHERE category_id=$1",
                (cat_id,),
            ),
        )
    else:
        subtasks = await subtasks_coro
        category = None

    raw_cf = row.get("custom_fields") if hasattr(row, "get") else None
    proj_id = row.get("project_id") if hasattr(row, "get") else None
    guild_id = row.get("guild_id") if hasattr(row, "get") else None
    cf_pairs = None
    if raw_cf:
        from custom_fields import service as field_service
        cf_pairs = await field_service.get_task_custom_fields_for_embed(
            proj_id, guild_id, raw_cf
        )

    assign_summary = None
    try:
        from assignments import service as assign_service
        assign_summary = await assign_service.get_assignment_summary(task_id)
    except Exception:
        assign_summary = None

    return build_task_embed(row, lang, tz_name,
                            subtasks=subtasks or None,
                            category=category,
                            custom_fields=cf_pairs or None,
                            assignment_summary=assign_summary)


# ─────────────────────────────────────────────────────────────────────────────
# Autocomplete helpers
# ─────────────────────────────────────────────────────────────────────────────

async def task_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[int]]:
    """Autocomplete pending/in-progress tasks for task_id parameters.
    Returns up to 25 matching choices in format: '#ID — Task name (time_left)'.
    Filter is pushed into SQL via ILIKE so results are not limited by a pre-fetch cap.
    """
    uid = str(interaction.user.id)
    # Quantize to minute to allow QueryCache hits during active user typing while honoring parameterized query requirements
    now_iso = datetime.now(timezone.utc).replace(second=0, microsecond=0).isoformat()
    try:
        if current:
            rows = await db.afetchall(
                """SELECT task_id, task, deadline, status
               FROM tasks
               WHERE owner_id=$1
                 AND is_deleted = FALSE
                 AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                 AND parent_task_id IS NULL
                 AND (task ILIKE $2 OR CAST(task_id AS TEXT) ILIKE $2)
               ORDER BY
                 CASE WHEN deadline < $3 THEN 0 ELSE 1 END,
                 deadline ASC NULLS LAST
               LIMIT 25""",
                (uid, f"%{current}%", now_iso),
            )
        else:
            rows = await db.afetchall(
                """SELECT task_id, task, deadline, status
               FROM tasks
               WHERE owner_id=$1
                 AND is_deleted = FALSE
                 AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                 AND parent_task_id IS NULL
               ORDER BY
                 CASE WHEN deadline < $2 THEN 0 ELSE 1 END,
                 deadline ASC NULLS LAST
               LIMIT 25""",
                (uid, now_iso),
            )
    except Exception as exc:
        log.warning("task_autocomplete error: %s", exc)
        return []

    choices = []
    for row in rows:
        tid   = row["task_id"]
        name  = row["task"][:50]
        tl    = time_left_str(row["deadline"]) if row["deadline"] else "—"
        label = f"#{tid} — {name} ({tl})"
        choices.append(app_commands.Choice(name=label[:100], value=tid))
    return choices[:25]


class TasksCog(commands.Cog, name="Tasks"):
    """All task-related slash commands."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.message_to_task = app_commands.ContextMenu(
            name="Add to To-Do",
            callback=self.add_message_to_todo,
        )
        self.extract_actions_menu = app_commands.ContextMenu(
            name="Extract Action Items",
            callback=self.extract_action_items_from_message,
        )

    async def cog_load(self) -> None:
        self.bot.tree.add_command(self.message_to_task)
        self.bot.tree.add_command(self.extract_actions_menu)

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(
            self.message_to_task.name,
            type=self.message_to_task.type,
        )
        self.bot.tree.remove_command(
            self.extract_actions_menu.name,
            type=self.extract_actions_menu.type,
        )

    async def extract_action_items_from_message(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        """Message Context Menu: extract bullets/action items and confirm batch task creation (Feature 14)."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)
        await ensure_user(uid, lang)

        text = (message.content or "").strip()
        if not text:
            await interaction.followup.send(t("context_task_empty", lang), ephemeral=True)
            return

        from heuristics.action_extractor import ActionItemsConfirmView, extract_action_items

        items = extract_action_items(text, tz_name=tz_name, max_items=10)
        if not items:
            await interaction.followup.send(t("context_task_empty", lang), ephemeral=True)
            return

        lines = []
        for idx, it in enumerate(items, start=1):
            dl_s = f" · 📅 `{it.deadline_raw}`" if it.deadline_raw else ""
            asgn_s = f" · 👥 {', '.join(f'<@{a}>' for a in it.assignee_ids[:2])}" if it.assignee_ids else ""
            lines.append(f"**{idx}.** `P{it.priority}` {it.title[:70]}{dl_s}{asgn_s}")

        embed = discord.Embed(
            title=f"🪄 {t('extract_preview_title', lang, count=len(items))}",
            description="\n".join(lines),
            color=0x5865F2,
        )
        embed.set_footer(text=t("nlp_local_footer", lang))
        view = ActionItemsConfirmView(
            items=items,
            uid=uid,
            lang=lang,
            source_url=getattr(message, "jump_url", ""),
            guild_id=str(interaction.guild_id) if interaction.guild_id else None,
        )
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    async def add_message_to_todo(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        """Create a personal task from a selected Discord message."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)
        await ensure_user(uid, lang)

        text = (message.content or "").strip()
        if not text:
            await interaction.followup.send(
                t("context_task_empty", lang), ephemeral=True
            )
            return
        ok, name_or_err = validator.validate_task_name(text)
        if not ok:
            await interaction.followup.send(t(name_or_err, lang, detail=t("task_name_label", lang)), ephemeral=True)
            return
        if rate_limiter.check_task_creation(uid):
            seconds = rate_limiter.remaining_block_seconds(uid)
            await interaction.followup.send(
                t("task_rate_limited", lang,
                  limit=config.rate_limit.tasks_per_hour, seconds=seconds),
                ephemeral=True,
            )
            return
        try:
            deadline = validate_deadline_defensive("+1d", tz_name)
        except DeadlineValidationError as exc:
            await interaction.followup.send(
                t(exc.i18n_key, lang, **exc.kwargs), ephemeral=True
            )
            return
        try:
            row = await db.afetchone(
                """INSERT INTO tasks (task, deadline, priority, owner_id, source_message_url)
                   VALUES ($1,$2,0,$3,$4) RETURNING task_id""",
                (name_or_err, deadline.isoformat(), uid, message.jump_url),
            )
            if row is None:
                raise RuntimeError("Task insert returned no task_id")
            task_id = row["task_id"]
            db.query_cache.invalidate_tables(["tasks"])
            await db.alog_action(uid, "task_created", str(task_id), name_or_err)
            db.invalidate_stats(uid)
        except Exception as exc:
            log.error("Context-menu task creation failed: %s", exc, exc_info=True)
            await interaction.followup.send(t("err_db", lang), ephemeral=True)
            return

        await interaction.followup.send(
            t("context_task_created", lang, task_id=task_id), ephemeral=True
        )

    # ─────────────────────────────────────────────────────────────────────
    # /add  — 1-step quick add OR modal
    # ─────────────────────────────────────────────────────────────────────

    @app_commands.command(name="add", description="➕ เพิ่ม Task ใหม่ / Add a new task")
    @app_commands.describe(
        task="Task name (skip to open full modal)",
        deadline="Deadline: tomorrow 5pm · next monday · friday noon · in 3 days",
        priority="Priority 0–7 (0=Normal, 3=Medium, 5=Important, 7=Critical)",
    )
    @rate_limit_check("command")
    async def add(
        self,
        interaction: discord.Interaction,
        task: Optional[str] = None,
        deadline: Optional[str] = None,
        priority: Optional[int] = None,
    ) -> None:
        uid     = str(interaction.user.id)
        lang    = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)
        await ensure_user(uid, lang)

        # Validate priority if specified
        if priority is not None and not (0 <= priority <= 7):
            await interaction.response.send_message(
                t("add_invalid_priority_choice", lang), ephemeral=True
            )
            return

        # ── 1-step quick add: task name provided as slash param ────────────────────────
        if task is not None:
            # Validate inputs
            ok, name_or_err = validator.validate_task_name(task)
            if not ok:
                await interaction.response.send_message(t(name_or_err, lang, detail=t("task_name_label", lang)), ephemeral=True)
                return
            task_name = name_or_err

            # Validate deadline if given; default to +1 day end-of-day if omitted
            deadline_str = deadline or "+1d"
            try:
                dt = validate_deadline_defensive(deadline_str, tz_name)
            except DeadlineValidationError as e:
                await interaction.response.send_message(
                    t(e.i18n_key, lang, **e.kwargs), ephemeral=True
                )
                return

            # Rate limit
            if rate_limiter.check_task_creation(uid):
                secs = rate_limiter.remaining_block_seconds(uid)
                await interaction.response.send_message(
                    t("task_rate_limited", lang,
                      limit=config.rate_limit.tasks_per_hour, seconds=secs),
                    ephemeral=True,
                )
                return

            await interaction.response.defer(thinking=False)

            prio = priority if priority is not None else 0
            try:
                row = await db.afetchone(
                    """INSERT INTO tasks (task, deadline, priority, owner_id)
                       VALUES ($1,$2,$3,$4) RETURNING task_id""",
                    (task_name, dt.isoformat(), prio, uid),
                )
                if row is None:
                    raise RuntimeError("Task insert returned no task_id")
                task_id = row["task_id"]
                await db.alog_action(uid, "task_created", str(task_id), task_name)
                db.invalidate_stats(uid)
            except Exception as exc:
                log.error("Quick-add insert failed: %s", exc)
                await interaction.followup.send(t("err_db", lang), ephemeral=True)
                return

            full_row = await db.afetchone("SELECT * FROM tasks WHERE task_id=$1", (task_id,))
            if full_row is None:
                tl = time_left_str(dt.isoformat())
                await interaction.followup.send(
                    t("add_quick_created", lang, task_name=task_name, task_id=task_id, time_left=tl),
                    ephemeral=True,
                )
                return
            embed = build_task_embed(full_row, lang, tz_name)

            # Check potential duplicate task (>= 80% similarity)
            dup = await find_potential_duplicate(
                task_name=task_name,
                owner_id=uid,
                guild_id=str(interaction.guild_id) if interaction.guild_id else None,
                threshold=0.80,
                exclude_task_id=task_id,
                include_private=(interaction.guild is None),
            )
            if dup and dup["task_id"] != task_id:
                dup_msg = t(
                    "dedup_warning_msg",
                    lang,
                    task_id=dup["task_id"],
                    existing_title=dup["task"],
                    pct=dup["similarity_pct"],
                )
                embed.add_field(name="💡 Potential Duplicate Task Warning", value=dup_msg, inline=False)

            view  = TaskActionView(task_id, uid, lang, current_priority=prio)
            if dup and dup["task_id"] != task_id:
                from heuristics.merge_service import DedupMergeButton
                view.add_item(DedupMergeButton(source_id=task_id, target_id=dup["task_id"], uid=uid, lang=lang, row=1))

            # Feature 15: Adaptive Naive Bayes Tag & Category Auto-Suggestion
            try:
                from heuristics.tag_suggester import QuickSuggestionButton, suggest_taxonomy
                suggestion = await suggest_taxonomy(
                    uid,
                    task_name,
                    guild_id=str(interaction.guild_id) if interaction.guild_id else None,
                )
                if suggestion.has_any:
                    s_parts = []
                    if suggestion.suggested_tags:
                        s_parts.append(" ".join(f"`#{tg}`" for tg, _ in suggestion.suggested_tags))
                    if suggestion.category_name:
                        s_parts.append(f"📁 **{suggestion.category_name}**")
                    embed.add_field(
                        name=f"🏷️ {t('tag_suggest_field', lang)}",
                        value=" · ".join(s_parts),
                        inline=False,
                    )
                    view.add_item(
                        QuickSuggestionButton(
                            task_id=task_id, uid=uid, lang=lang,
                            suggestion=suggestion, task_title=task_name, row=1,
                        )
                    )
            except Exception as exc:
                log.debug("Quick taxonomy suggestion skipped: %s", exc)

            # Lazily index task into BM25+ / MinHash JSONB store
            try:
                from search_recommendation.local_nlp import upsert_task_tfidf_index
                await upsert_task_tfidf_index(
                    task_id, uid, task_name,
                    guild_id=str(interaction.guild_id) if interaction.guild_id else None,
                )
            except Exception:
                pass

            tl    = time_left_str(dt.isoformat())
            await interaction.followup.send(
                t("add_quick_created", lang, task_name=task_name, task_id=task_id, time_left=tl),
                embed=embed, view=view,
            )
            return

        # ── Modal path: no args — open AddTaskModal directly (priority defaults to 0) ───
        modal = AddTaskModal(lang, priority=priority or 0)
        await interaction.response.send_modal(modal)

    # ─────────────────────────────────────────────────────────────────────────
    # /quick  (Deterministic Shorthand Quick-Parser — Gen 6.0 Feature 13)
    # ─────────────────────────────────────────────────────────────────────────

    @app_commands.command(
        name="quick",
        description="⚡ สร้างงานด่วนแบบ Shorthand (!p @date #tag ~2h //) / Quick shorthand task parser",
    )
    @app_commands.describe(
        text="ข้อความ Shorthand (แยกหลายงานด้วย // สูงสุด 10 งาน) / Shorthand text (use // for batch)",
        project_id="รหัสโปรเจกต์ที่ต้องการสร้างงานลงไป (ไม่บังคับ) / Optional target project ID",
    )
    @rate_limit_check("command")
    async def quick_add(
        self,
        interaction: discord.Interaction,
        text: str,
        project_id: Optional[int] = None,
    ) -> None:
        """Deterministic Shorthand Quick-Parser creating up to 10 structured tasks in one shot."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)
        await ensure_user(uid, lang)

        if rate_limiter.check_task_creation(uid):
            seconds = rate_limiter.remaining_block_seconds(uid)
            await interaction.followup.send(
                t("task_rate_limited", lang, limit=config.rate_limit.tasks_per_hour, seconds=seconds),
                ephemeral=True,
            )
            return

        from heuristics.quick_parser import parse_quick_batch

        parsed_items = parse_quick_batch(text, tz_name=tz_name)
        if not parsed_items:
            await interaction.followup.send(t("quick_parse_empty", lang), ephemeral=True)
            return

        guild_id: Optional[str] = str(interaction.guild_id) if interaction.guild_id else None
        resolved_pid: Optional[int] = None
        if project_id is not None:
            if not guild_id:
                await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                return
            from collaboration import service as collab_service
            is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
            try:
                proj = await collab_service.get_project(int(project_id), guild_id)
            except collab_service.ProjectNotFound:
                await interaction.followup.send(t("proj_not_found", lang, project_id=project_id), ephemeral=True)
                return
            is_home_admin = is_admin and str(proj.guild_id) == str(guild_id)
            if not is_home_admin and proj.owner_id != uid:
                role = await collab_service.get_member_role(int(project_id), uid)
                if role not in ("owner", "lead", "member"):
                    await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
                    return
            resolved_pid = int(project_id)

        default_dl = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        created_lines: list[str] = []

        validated_items = []
        for item in parsed_items:
            ok, clean_name = validator.validate_task_name(item.title)
            if ok:
                validated_items.append((item, clean_name))

        # Pre-fetch referenced sprints and epics in at most 2 queries when project_id is set
        sprint_map: dict[str, int] = {}
        epic_map: dict[str, int] = {}
        if resolved_pid is not None and validated_items:
            sprint_refs = list({str(item.sprint_ref) for item, _ in validated_items if item.sprint_ref})
            if sprint_refs:
                sprint_refs_lower = [r.lower() for r in sprint_refs]
                s_rows = await db.afetchall(
                    """SELECT sprint_id, name FROM sprints
                       WHERE project_id=$1
                         AND (CAST(sprint_id AS TEXT) = ANY($2::text[]) OR LOWER(name) = ANY($3::text[]))""",
                    (resolved_pid, sprint_refs, sprint_refs_lower),
                )
                for sr in (s_rows or []):
                    sid = int(sr["sprint_id"])
                    sprint_map[str(sid)] = sid
                    if sr["name"]:
                        sprint_map[str(sr["name"]).lower()] = sid

            epic_refs = list({str(item.epic_ref) for item, _ in validated_items if item.epic_ref})
            if epic_refs:
                epic_refs_lower = [r.lower() for r in epic_refs]
                e_rows = await db.afetchall(
                    """SELECT epic_id, name FROM epics
                       WHERE project_id=$1
                         AND (CAST(epic_id AS TEXT) = ANY($2::text[]) OR LOWER(name) = ANY($3::text[]))""",
                    (resolved_pid, epic_refs, epic_refs_lower),
                )
                for er in (e_rows or []):
                    eid = int(er["epic_id"])
                    epic_map[str(eid)] = eid
                    if er["name"]:
                        epic_map[str(er["name"]).lower()] = eid

        prepared = []
        for item, clean_name in validated_items:
            dl_iso = item.deadline.isoformat() if item.deadline else default_dl
            tags_str = ", ".join(item.tags) if item.tags else None
            sprint_id_val: Optional[int] = (
                sprint_map.get(str(item.sprint_ref)) or sprint_map.get(str(item.sprint_ref).lower())
                if (resolved_pid is not None and item.sprint_ref)
                else None
            )
            epic_id_val: Optional[int] = (
                epic_map.get(str(item.epic_ref)) or epic_map.get(str(item.epic_ref).lower())
                if (resolved_pid is not None and item.epic_ref)
                else None
            )
            prepared.append((item, clean_name, dl_iso, tags_str, sprint_id_val, epic_id_val))

        created_pairs = []
        eff_task_guild = guild_id if resolved_pid is not None else None
        if getattr(db, "_pool", None) is not None and len(prepared) > 1:
            ins_rows = await db.afetchall(
                """WITH inp AS (
                       SELECT *
                       FROM UNNEST(
                           $1::text[], $2::text[], $3::int[], $4::text[],
                           $5::double precision[], $6::int[], $7::int[]
                       ) WITH ORDINALITY AS t(
                           task, deadline, priority, tags, estimated_hours, sprint_id, epic_id, ord
                       )
                   )
                   INSERT INTO tasks
                       (task, deadline, priority, tags, estimated_hours, owner_id,
                        project_id, guild_id, sprint_id, epic_id)
                   SELECT
                       inp.task, inp.deadline, inp.priority, inp.tags, inp.estimated_hours,
                       $8, $9, $10, inp.sprint_id, inp.epic_id
                   FROM inp
                   ORDER BY inp.ord
                   RETURNING task_id""",
                (
                    [p[1] for p in prepared],
                    [p[2] for p in prepared],
                    [p[0].priority for p in prepared],
                    [p[3] for p in prepared],
                    [p[0].estimated_hours for p in prepared],
                    [p[4] for p in prepared],
                    [p[5] for p in prepared],
                    uid,
                    resolved_pid,
                    eff_task_guild,
                ),
            )
            for row, p in zip(ins_rows or [], prepared):
                if row:
                    created_pairs.append((int(row["task_id"]), p))
        else:
            for p in prepared:
                item, clean_name, dl_iso, tags_str, sprint_id_val, epic_id_val = p
                row = await db.afetchone(
                    """INSERT INTO tasks
                           (task, deadline, priority, tags, estimated_hours, owner_id,
                            project_id, guild_id, sprint_id, epic_id)
                       VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
                       RETURNING task_id""",
                    (
                        clean_name, dl_iso, item.priority, tags_str, item.estimated_hours,
                        uid, resolved_pid, eff_task_guild,
                        sprint_id_val, epic_id_val,
                    ),
                )
                if row:
                    created_pairs.append((int(row["task_id"]), p))

        if created_pairs:
            created_ids = [tid for tid, _ in created_pairs]
            await db.alog_action(uid, "task_created_batch", str(created_ids[0]), f"count={len(created_ids)}")

            async def _index_quick_tasks(entries: list[tuple[int, str, Optional[str]]]) -> None:
                try:
                    from heuristics.tag_suggester import record_task_taxonomy
                    from search_recommendation.local_nlp import upsert_task_tfidf_index
                    for _tid, _name, _tags in entries:
                        if _tags:
                            await record_task_taxonomy(uid, _name, tags=_tags, guild_id=guild_id)
                        await upsert_task_tfidf_index(
                            _tid, uid, f"{_name} {_tags or ''}",
                            guild_id=eff_task_guild,
                        )
                except Exception:
                    pass

            _spawn_bg_task(
                _index_quick_tasks([(tid, p[1], p[3]) for tid, p in created_pairs]),
                name=f"quick_index_{uid}",
            )

            for tid, p in created_pairs:
                item, clean_name = p[0], p[1]
                meta_parts = [f"`P{item.priority}`"]
                if item.deadline_raw:
                    meta_parts.append(f"📅 `{item.deadline_raw}`")
                if item.estimated_hours:
                    meta_parts.append(f"⏱️ `{item.estimated_hours:.1f}h`")
                if item.tags:
                    meta_parts.append(" ".join(f"`#{tg}`" for tg in item.tags[:3]))
                created_lines.append(f"• `#{tid}` **{clean_name[:55]}** — {' · '.join(meta_parts)}")

        db.invalidate_stats(uid)
        db.query_cache.invalidate_table("tasks")

        embed = discord.Embed(
            title=f"⚡ {t('quick_created_title', lang, count=len(created_lines))}",
            description="\n".join(created_lines) or t("quick_parse_empty", lang),
            color=0x57F287 if created_lines else 0xED4245,
        )
        embed.set_footer(text=t("nlp_local_footer", lang))
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ─────────────────────────────────────────────────────────────────────────
    # /list
    # ─────────────────────────────────────────────────────────────────────────

    @app_commands.command(name="list", description="📋 ดูรายการ Task / View your tasks")
    @rate_limit_check("command")
    async def list_tasks(self, interaction: discord.Interaction) -> None:
        is_guild = interaction.guild is not None
        await interaction.response.defer(ephemeral=is_guild)
        uid     = str(interaction.user.id)
        lang    = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)
        await ensure_user(uid, lang)

        view = TaskListView(
            uid,
            lang,
            tz_name,
            "Pending",
            role_ids=[r.id for r in getattr(interaction.user, "roles", [])] or None,
            guild_id=str(interaction.guild_id) if interaction.guild_id else None,
        )
        tasks, page, tot = await view._fetch_page()
        filter_label     = t("tasks_filter_Pending", lang)

        # Single combined query for total and overdue counts via SQL FILTER
        now_iso = datetime.now(timezone.utc).isoformat()
        stats_row = await db.afetchone(
            """SELECT COUNT(*) AS total_count,
                      COUNT(*) FILTER (WHERE status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') AND NULLIF(TRIM(deadline), '') IS NOT NULL AND deadline < $2) AS overdue_count
               FROM tasks
               WHERE (
                   owner_id=$1
                   OR EXISTS (SELECT 1 FROM task_assignees ta WHERE ta.task_id=tasks.task_id AND ta.user_id=$1)
                   OR EXISTS (SELECT 1 FROM task_assignments ta2 WHERE ta2.task_id=tasks.task_id AND ta2.user_id=$1)
               ) AND parent_task_id IS NULL AND is_deleted=FALSE""",
            (uid, now_iso),
        )
        total_count   = stats_row["total_count"]   if stats_row else 0
        overdue_count = stats_row["overdue_count"] if stats_row else 0
        display_mode  = await get_user_display_mode(uid)

        embed = build_task_list_embed(
            tasks, page, tot, lang, tz_name, filter_label,
            total_count=total_count, overdue_count=overdue_count,
            display_mode=display_mode,
        )
        view._update_nav_buttons(page, tot)
        view._update_quickaction(tasks)
        await interaction.followup.send(embed=embed, view=view, ephemeral=is_guild)
        # Store message so on_timeout can edit it with disabled buttons
        try:
            view._message = await interaction.original_response()
        except Exception:
            pass

    # ─────────────────────────────────────────────────────────────────────────
    # /today
    # ─────────────────────────────────────────────────────────────────────────

    @app_commands.command(name="today", description="📅 ดู Task วันนี้ / Tasks due today")
    @rate_limit_check("command")
    async def today(self, interaction: discord.Interaction) -> None:
        is_guild = interaction.guild is not None
        await interaction.response.defer(ephemeral=is_guild)
        uid     = str(interaction.user.id)
        lang    = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)
        await ensure_user(uid, lang)
        embed, view = await _build_today_embed_and_view(uid, lang, tz_name)
        await interaction.followup.send(embed=embed, view=view, ephemeral=is_guild)

    # ─────────────────────────────────────────────────────────────────────────
    # /overdue
    # ─────────────────────────────────────────────────────────────────────────

    @app_commands.command(name="overdue", description="🚨 Task เกินกำหนด / Overdue tasks")
    @rate_limit_check("command")
    async def overdue(self, interaction: discord.Interaction) -> None:
        is_guild = interaction.guild is not None
        await interaction.response.defer(ephemeral=is_guild)
        uid     = str(interaction.user.id)
        lang    = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)
        await ensure_user(uid, lang)
        embed, view = await _build_overdue_embed_and_view(uid, lang, tz_name)
        await interaction.followup.send(embed=embed, view=view, ephemeral=is_guild)

    # ─────────────────────────────────────────────────────────────────────────
    # /task — detail view by ID
    # ─────────────────────────────────────────────────────────────────────────

    @app_commands.command(name="task", description="📌 ดู Task ตาม ID / View task by ID")
    @app_commands.describe(task_id="Task ID number")
    @app_commands.autocomplete(task_id=task_autocomplete)
    @rate_limit_check("command")
    async def task_detail(self, interaction: discord.Interaction, task_id: int) -> None:
        uid     = str(interaction.user.id)
        lang    = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)
        await interaction.response.defer(ephemeral=True)

        row = await db.afetchone("SELECT * FROM tasks WHERE task_id=$1", (task_id,))
        if not row:
            await interaction.followup.send(
                t("task_not_found", lang, task_id=task_id), ephemeral=True
            )
            return
        if row["owner_id"] != uid:
            from assignments import service as assign_service
            actor_roles = [r.id for r in getattr(interaction.user, "roles", [])]
            if not await assign_service.is_user_assigned_to_task(task_id, uid, actor_roles):
                await interaction.followup.send(t("task_not_owned", lang), ephemeral=True)
                return
        if row.get("is_deleted"):
            await interaction.followup.send(
                t("task_already_in_trash", lang, task_id=task_id), ephemeral=True
            )
            return

        owner_uid = str(row["owner_id"]) if "owner_id" in row.keys() and row["owner_id"] else uid
        # Fetch categories for the Category Select dropdown (owner-only to avoid leaking owner's private categories)
        categories = None
        if owner_uid == uid:
            cat_rows = await db.afetchall(
                "SELECT * FROM categories WHERE owner_id=$1 OR owner_id='system' ORDER BY name",
                (owner_uid,),
            )
            categories = list(cat_rows)

        embed = await _async_build_task_embed(row, lang, tz_name)
        view  = TaskActionView(
            task_id, owner_uid, lang,
            is_pinned=bool(row["is_pinned"]) if "is_pinned" in row.keys() else False,
            categories=categories,
            current_cat_id=row["category_id"],
            current_priority=row["priority"] if "priority" in row.keys() else 0,
            timeout=900.0,
        )
        if owner_uid == uid:
            try:
                from heuristics.tag_suggester import QuickSuggestionButton, suggest_taxonomy
                suggestion = await suggest_taxonomy(
                    owner_uid,
                    str(row["task"] or ""),
                    guild_id=str(interaction.guild_id) if interaction.guild_id else None,
                    current_category_id=row["category_id"],
                    current_tags=row.get("tags") if hasattr(row, "get") else None,
                )
                if suggestion.has_any:
                    view.add_item(
                        QuickSuggestionButton(
                            task_id=task_id, uid=owner_uid, lang=lang,
                            suggestion=suggestion, task_title=str(row["task"] or ""), row=1,
                        )
                    )
            except Exception as exc:
                log.debug("Task view taxonomy suggestion skipped: %s", exc)
        await interaction.followup.send(embed=embed, view=view)

    # ─────────────────────────────────────────────────────────────────────────
    # /done
    # ─────────────────────────────────────────────────────────────────────────

    @app_commands.command(name="done", description="✅ ทำเครื่องหมาย Task เสร็จแล้ว / Mark task done")
    @app_commands.describe(task_id="Task ID number", force="Force complete even if checklist items are incomplete")
    @app_commands.autocomplete(task_id=task_autocomplete)
    @rate_limit_check("command")
    async def done(self, interaction: discord.Interaction, task_id: int, force: bool = False) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await interaction.response.defer(ephemeral=True)

        row = await db.afetchone(
            "SELECT task, status, owner_id, project_id, guild_id, is_deleted FROM tasks WHERE task_id=$1",
            (task_id,),
        )
        if not row:
            await interaction.followup.send(
                t("task_not_found", lang, task_id=task_id), ephemeral=True
            )
            return
        task_gid = row.get("guild_id")
        is_owner = str(row["owner_id"]) == uid
        role_authorized = False
        if not is_owner:
            from assignments import service as assign_service
            if task_gid is not None and (
                not interaction.guild_id or str(interaction.guild_id) != str(task_gid)
            ):
                await interaction.followup.send(t("task_not_owned", lang), ephemeral=True)
                return
            actor_roles = [r.id for r in getattr(interaction.user, "roles", [])]
            is_direct = await assign_service.is_user_assigned_to_task(task_id, uid, [])
            if not is_direct:
                if not actor_roles or not await assign_service.is_user_assigned_to_task(task_id, uid, actor_roles):
                    await interaction.followup.send(t("task_not_owned", lang), ephemeral=True)
                    return
                role_authorized = True
        if row.get("is_deleted"):
            await interaction.followup.send(
                t("task_already_in_trash", lang, task_id=task_id), ephemeral=True
            )
            return
        if row["status"] == "Completed":
            await interaction.followup.send(t("task_already_done", lang), ephemeral=True)
            return
        if row["status"] == "Cancelled":
            await interaction.followup.send(t("task_already_cancelled", lang), ephemeral=True)
            return

        if row.get("project_id") is not None:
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
                await interaction.followup.send(
                    f"⛔ Task **#{task_id}** is blocked by incomplete task **#{blocker_row['blocked_by_task_id']}**.",
                    ephemeral=True,
                )
                return

        if not force:
            from routine_workflows import service as routine_service
            from routine_workflows.views import DoDForceConfirmView

            pending_items = await routine_service.get_pending_checklists(task_id)
            if pending_items:
                confirm_view = DoDForceConfirmView(
                    task_id=task_id,
                    task_name=row["task"],
                    user_id=uid,
                    lang=lang,
                    pending_items=pending_items,
                )
                await interaction.followup.send(
                    embed=confirm_view.make_embed(),
                    view=confirm_view,
                    ephemeral=True,
                )
                return

        from assignments import service as assign_service
        from assignments.cog import _resolve_role_member_ids

        summary_pre = await assign_service.get_assignment_summary(task_id)
        if (
            summary_pre.assignment_mode == "all_signoff"
            and summary_pre.role_ids
            and (
                interaction.guild is None
                or (task_gid is not None and str(interaction.guild_id) != str(task_gid))
            )
        ):
            await interaction.followup.send(t("permission_denied", lang), ephemeral=True)
            return
        role_members = _resolve_role_member_ids(interaction.guild, summary_pre.role_ids)
        is_guild_admin = bool(
            interaction.guild
            and getattr(getattr(interaction.user, "guild_permissions", None), "administrator", False) is True
        )
        is_same_guild_admin = bool(
            is_guild_admin
            and task_gid is not None
            and str(interaction.guild_id) == str(task_gid)
        )
        is_home_admin = False
        if force and is_guild_admin:
            if row.get("project_id") is not None:
                proj_row = await db.afetchone(
                    "SELECT guild_id FROM projects WHERE project_id=$1",
                    (int(row["project_id"]),),
                )
                proj_gid = proj_row.get("guild_id") if proj_row else None
                is_home_admin = bool(
                    proj_gid is not None and str(proj_gid) == str(interaction.guild_id)
                )
            else:
                is_home_admin = is_same_guild_admin
        allow_force_signoff = bool(force and (is_owner or is_home_admin))
        allow_force_review = bool(force and is_home_admin)
        if not allow_force_review:
            review_ok, review_state = await assign_service.is_review_gate_satisfied(task_id)
            if not review_ok and review_state is not None:
                await interaction.followup.send(
                    f"🛡️ {t('review_gate_blocked', lang, task_id=task_id, done=len(review_state.approved_by), total=review_state.required_approvals)}",
                    ephemeral=True,
                )
                return
        signoff_res = await assign_service.handle_task_completion_attempt(
            task_id, uid, role_member_ids=role_members, force=allow_force_signoff, summary=summary_pre
        )
        if not signoff_res.completed:
            waiting = ", ".join(f"<@{u}>" for u in signoff_res.pending_users) or "—"
            await interaction.followup.send(
                f"✍️ {t('assign_signoff_pending', lang, done=len(signoff_res.signed_users), total=len(signoff_res.signed_users) + len(signoff_res.pending_users), waiting=waiting)}",
                ephemeral=True,
            )
            return

        awarded = await gamification_service.complete_personal_task(
            task_id, uid, allow_assigned=True, role_authorized=role_authorized
        )
        if awarded is None:
            await interaction.followup.send(t("task_already_done", lang), ephemeral=True)
            return
        await db.alog_action(uid, "task_completed", str(task_id))
        if row.get("project_id") is not None:
            from automation import engine as auto_engine
            _spawn_bg_task(
                auto_engine.dispatch_dependency_handoff(self.bot, task_id, actor_id=uid),
                name=f"dep_handoff_{task_id}",
            )

        done_msg = t("task_done_with_name", lang, task_id=task_id, task_name=row["task"])[:256]
        embed = discord.Embed(
            title=done_msg,
            color=0x57F287,
        )
        embed.set_footer(text=t("footer_text", lang))
        await interaction.followup.send(embed=embed)
        dm_embed = discord.Embed(
            title=done_msg,
            color=0x57F287,
        )
        dm_embed.set_footer(text=t("footer_text", lang))
        await _send_dm(interaction.user, embed=dm_embed)

    # ─────────────────────────────────────────────────────────────────────────
    # /delete
    # ─────────────────────────────────────────────────────────────────────────

    @staticmethod
    async def _maybe_defer(interaction: discord.Interaction, *, ephemeral: bool = True) -> bool:
        import inspect
        defer_fn = getattr(getattr(interaction, "response", None), "defer", None)
        if inspect.iscoroutinefunction(defer_fn):
            await defer_fn(ephemeral=ephemeral)
            return True
        return False

    @staticmethod
    async def _send_reply(interaction: discord.Interaction, deferred: bool, *args, **kwargs):
        if deferred:
            return await interaction.followup.send(*args, **kwargs)
        kwargs.pop("wait", None)
        return await interaction.response.send_message(*args, **kwargs)

    @app_commands.command(name="delete", description="🗑️ ลบ Task / Delete a task")
    @app_commands.describe(task_id="Task ID to delete")
    @app_commands.autocomplete(task_id=task_autocomplete)
    @rate_limit_check("command")
    async def delete(self, interaction: discord.Interaction, task_id: int) -> None:
        deferred = await self._maybe_defer(interaction, ephemeral=True)
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        row = await db.afetchone("SELECT task, owner_id, is_deleted FROM tasks WHERE task_id=$1", (task_id,))
        if not row:
            await self._send_reply(
                interaction, deferred, t("task_not_found", lang, task_id=task_id), ephemeral=True
            )
            return
        if row["owner_id"] != uid:
            await self._send_reply(interaction, deferred, t("task_not_owned", lang), ephemeral=True)
            return
        if row.get("is_deleted"):
            await self._send_reply(
                interaction, deferred, t("task_already_in_trash", lang, task_id=task_id), ephemeral=True
            )
            return

        view = DeleteConfirmView(task_id, uid, lang)
        confirm_embed = discord.Embed(
            title=t("delete_confirm_title", lang),
            description=t("delete_confirm_desc", lang, task_name=row["task"]),
            color=0xED4245,
        )
        confirm_embed.set_footer(text=t("footer_text", lang))
        msg = await self._send_reply(
            interaction, deferred, embed=confirm_embed, view=view, ephemeral=True, wait=True,
        )
        if msg is not None:
            view._message = msg
        else:
            try:
                view._message = await interaction.original_response()
            except Exception:
                pass

    # ─────────────────────────────────────────────────────────────────────────
    # /pin  /unpin
    # ─────────────────────────────────────────────────────────────────────────

    @app_commands.command(name="pin", description="📌 ปักหมุด Task / Pin a task")
    @app_commands.describe(task_id="Task ID to pin")
    @app_commands.autocomplete(task_id=task_autocomplete)
    @rate_limit_check("command")
    async def pin(self, interaction: discord.Interaction, task_id: int) -> None:
        deferred = await self._maybe_defer(interaction, ephemeral=True)
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        row  = await db.afetchone("SELECT owner_id, is_pinned, is_deleted FROM tasks WHERE task_id=$1", (task_id,))
        if not row or row["owner_id"] != uid:
            await self._send_reply(
                interaction, deferred, t("task_not_found", lang, task_id=task_id), ephemeral=True
            )
            return
        if row.get("is_deleted"):
            await self._send_reply(
                interaction, deferred, t("task_already_in_trash", lang, task_id=task_id), ephemeral=True
            )
            return
        await db.aexecute("UPDATE tasks SET is_pinned=1 WHERE task_id=$1 AND owner_id=$2 AND is_deleted=FALSE", (task_id, uid))
        await db.alog_action(uid, "task_pinned", str(task_id))
        db.invalidate_stats(uid)
        await self._send_reply(
            interaction, deferred, t("task_pinned", lang, task_id=task_id), ephemeral=True
        )

    @app_commands.command(name="unpin", description="📌 เลิกปักหมุด Task / Unpin a task")
    @app_commands.describe(task_id="Task ID to unpin")
    @app_commands.autocomplete(task_id=task_autocomplete)
    @rate_limit_check("command")
    async def unpin(self, interaction: discord.Interaction, task_id: int) -> None:
        deferred = await self._maybe_defer(interaction, ephemeral=True)
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        row  = await db.afetchone(
            "SELECT owner_id, is_pinned, is_deleted FROM tasks WHERE task_id=$1", (task_id,)
        )
        if not row or row["owner_id"] != uid:
            await self._send_reply(
                interaction, deferred, t("task_not_found", lang, task_id=task_id), ephemeral=True
            )
            return
        if row.get("is_deleted"):
            await self._send_reply(
                interaction, deferred, t("task_already_in_trash", lang, task_id=task_id), ephemeral=True
            )
            return
        await db.aexecute("UPDATE tasks SET is_pinned=0 WHERE task_id=$1 AND owner_id=$2 AND is_deleted=FALSE", (task_id, uid))
        await db.alog_action(uid, "task_unpinned", str(task_id))
        db.invalidate_stats(uid)
        await self._send_reply(
            interaction, deferred, t("task_unpinned", lang, task_id=task_id), ephemeral=True
        )

    # ─────────────────────────────────────────────────────────────────────────
    # /recurring
    # ─────────────────────────────────────────────────────────────────────────

    @app_commands.command(name="recurring", description="🔄 ตั้งการทำซ้ำ / Set task recurring")
    @app_commands.describe(
        task_id="Task ID",
        interval="Repeat rule",
        every="Interval for every_n_days or every_n_weeks",
        days_of_month="Comma-separated days for monthly_dates (e.g. 1,16)",
    )
    @app_commands.autocomplete(task_id=task_autocomplete)
    @app_commands.choices(interval=[
        app_commands.Choice(name="🔄 Daily / ทุกวัน",       value="daily"),
        app_commands.Choice(name="🔄 Weekly / ทุกสัปดาห์",  value="weekly"),
        app_commands.Choice(name="🔄 Monthly / ทุกเดือน",   value="monthly"),
        app_commands.Choice(name="📅 Weekdays / จันทร์–ศุกร์", value="weekdays"),
        app_commands.Choice(name="📆 Every N days", value="every_n_days"),
        app_commands.Choice(name="📆 Every N weeks", value="every_n_weeks"),
        app_commands.Choice(name="🗓️ Monthly dates (1,16)", value="monthly_dates"),
        app_commands.Choice(name="❌ None / ไม่ทำซ้ำ",       value="none"),
    ])
    @rate_limit_check("command")
    async def recurring(
        self,
        interaction: discord.Interaction,
        task_id: int,
        interval: str,
        every: Optional[int] = None,
        days_of_month: Optional[str] = None,
    ) -> None:
        deferred = await self._maybe_defer(interaction, ephemeral=True)
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        row  = await db.afetchone("SELECT owner_id, deadline FROM tasks WHERE task_id=$1 AND is_deleted=FALSE", (task_id,))
        if not row or row["owner_id"] != uid:
            await self._send_reply(
                interaction, deferred, t("task_not_found", lang, task_id=task_id), ephemeral=True
            )
            return
        if interval != "none" and row["deadline"] is None:
            await self._send_reply(
                interaction, deferred, t("task_deadline_required_for_recurring", lang), ephemeral=True
            )
            return

        rule = None
        try:
            if interval == "weekdays":
                if every is not None or days_of_month:
                    raise ValueError("Advanced recurrence options do not apply to weekdays.")
                rule = validate_rule({"type": "weekdays"})
            elif interval in {"every_n_days", "every_n_weeks"}:
                if days_of_month:
                    raise ValueError("Month days do not apply to this interval.")
                if every is None:
                    raise ValueError("An interval is required.")
                rule = validate_rule({"type": interval, "interval": every})
            elif interval == "monthly_dates":
                if every is not None:
                    raise ValueError("An interval does not apply to monthly dates.")
                if not days_of_month:
                    raise ValueError("At least one month day is required.")
                days = [int(value.strip()) for value in days_of_month.split(",")]
                rule = validate_rule({"type": "monthly_dates", "days": days})
            elif every is not None or days_of_month:
                raise ValueError("Advanced recurrence options do not apply to this interval.")
        except ValueError:
            await self._send_reply(
                interaction, deferred, t("recurrence_invalid", lang), ephemeral=True
            )
            return

        new_val: Optional[str] = interval if interval in {"daily", "weekly", "monthly"} else None
        encoded_rule = json.dumps(rule) if rule is not None else None
        await db.aexecute(
            """UPDATE tasks SET recurring=$1, recurrence_rule=$2::jsonb, updated_at=NOW()
               WHERE task_id=$3 AND owner_id=$4 AND is_deleted=FALSE""",
            (new_val, encoded_rule, task_id, uid),
        )
        await db.alog_action(uid, "task_recurring_set", str(task_id), interval)
        db.invalidate_stats(uid)
        if interval in {"every_n_days", "every_n_weeks"}:
            key = "recurring_every_days" if interval == "every_n_days" else "recurring_every_weeks"
            label = t(key, lang, count=every)
        elif interval == "monthly_dates" and rule is not None:
            label = t("recurring_monthly_dates", lang, dates=", ".join(map(str, rule["days"])))
        else:
            label = t(f"recurring_{interval}", lang) if interval != "none" else t("recurring_none", lang)
        await self._send_reply(
            interaction, deferred, t("task_recurring_updated", lang, task_id=task_id, interval=label), ephemeral=True
        )


    # ─────────────────────────────────────────────────────────────────────────
    # /stats
    # ─────────────────────────────────────────────────────────────────────────

    stats_group = app_commands.Group(
        name="stats",
        description="📊 สถิติและการวิเคราะห์ / Task statistics & analytics",
    )

    @stats_group.command(name="overview", description="📊 สถิติของคุณ / Your task statistics")
    @rate_limit_check("command")
    async def stats(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)

        stats = await db.user_task_stats(uid)
        avatar_url = interaction.user.display_avatar.url if interaction.user.display_avatar else None
        embed = build_stats_embed(stats, lang, interaction.user.display_name, avatar_url=avatar_url)
        await interaction.followup.send(embed=embed)

    @stats_group.command(
        name="estimation",
        description="🎯 วิเคราะห์ความแม่นยำในการประเมินเวลา / Estimation Accuracy & Variance",
    )
    @app_commands.describe(
        project_id="Optional project ID to filter analytics",
        member="Optional team member to filter analytics",
    )
    @rate_limit_check("command")
    async def stats_estimation(
        self,
        interaction: discord.Interaction,
        project_id: Optional[int] = None,
        member: Optional[discord.Member] = None,
    ) -> None:
        from time_tracking import service as tt_service
        from time_tracking.views import build_estimation_analytics_embed

        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        lang = await get_user_lang(uid)
        target_uid = str(member.id) if member else None
        gid = str(interaction.guild_id) if interaction.guild_id else None

        is_admin = bool(
            interaction.guild
            and getattr(getattr(interaction.user, "guild_permissions", None), "administrator", False) is True
        )
        is_home_admin = False
        query_guild_id = gid
        if project_id is not None:
            if not gid:
                await interaction.followup.send(t("proj_guild_only", lang), ephemeral=True)
                return
            from collaboration import service as collab_service
            try:
                proj = await collab_service.get_project(project_id, gid)
            except collab_service.ProjectNotFound:
                await interaction.followup.send(
                    t("proj_not_found", lang, project_id=project_id), ephemeral=True
                )
                return
            is_home_admin = is_admin and str(proj.guild_id) == str(gid)
            if not is_home_admin and proj.owner_id != uid:
                role = await collab_service.get_member_role(project_id, uid)
                if role is None:
                    await interaction.followup.send(t("proj_no_permission", lang), ephemeral=True)
                    return
            query_guild_id = str(proj.guild_id)

        if not gid and not target_uid:
            target_uid = uid

        scope_title = (
            f"Project #{project_id}"
            if project_id
            else (
                f"Member: {member.display_name}"
                if member
                else (interaction.guild.name if interaction.guild else "Personal Tasks")
            )
        )
        data = await tt_service.calculate_estimation_accuracy(
            project_id=project_id,
            user_id=target_uid,
            guild_id=query_guild_id,
            viewer_id=uid,
            is_guild_admin=(is_home_admin if project_id is not None else is_admin),
        )
        embed = build_estimation_analytics_embed(data, scope_title=scope_title, lang=lang)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @stats_group.command(
        name="radar",
        description="🕸️ Render 6-Axis Productivity Radar Chart PNG comparing this month vs last month",
    )
    @app_commands.describe(
        member="Optional server member to inspect (defaults to yourself)",
    )
    @rate_limit_check("command")
    async def stats_radar(
        self,
        interaction: discord.Interaction,
        member: Optional[discord.Member] = None,
    ) -> None:
        from visualization import service as viz_service
        from visualization.studio_renderers import RADAR_AXES, render_productivity_radar_png

        await interaction.response.defer(ephemeral=True, thinking=True)
        target = member or interaction.user
        uid = str(target.id)
        caller_uid = str(interaction.user.id)
        lang = await get_user_lang(caller_uid)
        if uid == caller_uid and not getattr(target, "bot", False):
            await ensure_user(uid, lang)

        cur_scores, prev_scores = await viz_service.compute_6axis_radar_comparison(uid)
        png_buf = await asyncio.to_thread(
            render_productivity_radar_png,
            target.display_name,
            cur_scores,
            prev_scores,
        )
        cur_avg = sum(cur_scores[a] for a in RADAR_AXES) / 6.0
        prev_avg = sum(prev_scores[a] for a in RADAR_AXES) / 6.0
        embed = discord.Embed(
            title=f"🕸️ {t('viz_radar_title', lang)} — {target.display_name}",
            description=(
                f"**Composite Index:** `{cur_avg:.1f}/100` (`{cur_avg - prev_avg:+.1f}` vs last month)\n"
                + " · ".join(f"**{a.split()[0]}:** `{cur_scores[a]:.0f}`" for a in RADAR_AXES)
            ),
            color=0x5865F2,
        )
        embed.set_image(url="attachment://productivity_radar.png")
        await interaction.followup.send(
            embed=embed,
            file=discord.File(png_buf, filename="productivity_radar.png"),
            ephemeral=True,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # /export
    # ─────────────────────────────────────────────────────────────────────────

    @app_commands.command(
        name="export",
        description="📤 ส่งออก Task เป็น HTML, CSV, Markdown หรือ Backup (.zip) / Export tasks",
    )
    @app_commands.describe(
        format="รูปแบบไฟล์ที่ต้องการส่งออก / Export file format (html, csv, markdown, backup)",
        scope="ขอบเขตสำรองข้อมูล (เฉพาะเมื่อเลือก Full Backup .zip) / Backup scope",
    )
    @app_commands.choices(format=[
        app_commands.Choice(name="📄 Interactive HTML (Dashboard ออฟไลน์ ติ๊กถูกได้)", value="html"),
        app_commands.Choice(name="📊 CSV (Spreadsheet / Excel)", value="csv"),
        app_commands.Choice(name="📝 Markdown Checklist (.md — พร้อม Subtasks)", value="markdown"),
        app_commands.Choice(name="📦 Full Backup Bundle (.zip: JSON+CSV+Wiki+Files+HTML)", value="backup"),
    ])
    @app_commands.choices(scope=[
        app_commands.Choice(name="👤 Personal (เฉพาะงานของคุณ)", value="me"),
        app_commands.Choice(name="🏰 Server Archive (ทั้งเซิร์ฟเวอร์ — Admin เท่านั้น)", value="server"),
    ])
    @rate_limit_check("export")
    async def export(
        self,
        interaction: discord.Interaction,
        format: Optional[app_commands.Choice[str]] = None,
        scope: Optional[app_commands.Choice[str]] = None,
    ) -> None:
        uid     = str(interaction.user.id)
        lang    = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)

        export_format = format.value if format else "html"
        export_scope = scope.value if scope else "me"

        if export_format == "backup":
            if export_scope == "server":
                if not interaction.guild_id:
                    await interaction.response.send_message(t("proj_guild_only", lang), ephemeral=True)
                    return
                is_admin = isinstance(interaction.user, discord.Member) and (
                    interaction.user.guild_permissions.administrator
                    or interaction.user.guild_permissions.manage_guild
                )
                if not is_admin:
                    await interaction.response.send_message(t("permission_denied", lang), ephemeral=True)
                    return

            await interaction.response.defer(ephemeral=True, thinking=True)
            from history_reporting.backup import build_backup_bundle
            guild_limit = (
                getattr(interaction.guild, "filesize_limit", 24 * 1024 * 1024)
                if interaction.guild else 24 * 1024 * 1024
            )
            bundle = await build_backup_bundle(
                uid,
                guild_id=str(interaction.guild_id) if interaction.guild_id else None,
                scope=export_scope,
                tz_name=tz_name,
                lang=lang,
                max_zip_bytes=max(1024 * 1024, guild_limit - 512 * 1024),
            )
            if bundle.task_count == 0 and bundle.doc_count == 0:
                await interaction.followup.send(t("export_empty", lang), ephemeral=True)
                return
            await db.alog_action(uid, "task_exported", detail=f"{bundle.task_count} tasks (zip:{bundle.scope})")
            await interaction.followup.send(
                t(
                    "backup_bundle_ready",
                    lang,
                    filename=bundle.filename,
                    tasks=bundle.task_count,
                    docs=bundle.doc_count,
                    files=bundle.attachment_files_included,
                ),
                file=discord.File(bundle.zip_bytes, filename=bundle.filename),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        tasks = await db.afetchall(
            "SELECT * FROM tasks WHERE owner_id=$1 AND is_deleted=FALSE ORDER BY created_at DESC LIMIT 2000", (uid,)
        )
        if not tasks:
            await interaction.followup.send(t("export_empty", lang), ephemeral=True)
            return

        import asyncio
        if export_format == "csv":
            csv_bytes = await asyncio.to_thread(build_csv_export, tasks, tz_name)
            fname = f"tasks_{uid}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.csv"
            await db.alog_action(uid, "task_exported", detail=f"{len(tasks)} tasks (csv)")
            await interaction.followup.send(
                t("export_success", lang, filename=fname),
                file=discord.File(csv_bytes, filename=fname),
                ephemeral=True,
            )
        elif export_format == "markdown":
            import io
            from task_import.markdown_io import export_tasks_to_markdown
            task_ids = [int(r["task_id"]) for r in tasks if r.get("task_id") is not None]
            ck_map: dict[int, list[dict]] = {}
            if task_ids:
                ck_rows = await db.afetchall(
                    """SELECT task_id, title, is_done
                       FROM task_checklists
                       WHERE task_id = ANY($1::INTEGER[])
                       ORDER BY position ASC, checklist_id ASC""",
                    (task_ids,),
                )
                for cr in (ck_rows or []):
                    ck_map.setdefault(int(cr["task_id"]), []).append(dict(cr))
            md_text = await asyncio.to_thread(export_tasks_to_markdown, tasks, ck_map)
            fname = f"tasks_{uid}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.md"
            await db.alog_action(uid, "task_exported", detail=f"{len(tasks)} tasks (markdown)")
            await interaction.followup.send(
                t("export_success", lang, filename=fname),
                file=discord.File(io.BytesIO(md_text.encode("utf-8")), filename=fname),
                ephemeral=True,
            )
        else:
            from history_reporting import service as history_service
            cats = await db.afetchall(
                "SELECT * FROM categories WHERE owner_id IN ($1, 'system')", (uid,)
            )
            html_bytes = await asyncio.to_thread(
                history_service.build_html_export_bytes,
                tasks=tasks,
                categories=cats or [],
                user_id=uid,
                tz_name=tz_name,
                lang=lang,
            )
            fname = f"tasks_report_{uid}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.html"
            await db.alog_action(uid, "task_exported", detail=f"{len(tasks)} tasks (html)")
            await interaction.followup.send(
                t("export_success_html", lang, filename=fname),
                file=discord.File(html_bytes, filename=fname),
                ephemeral=True,
            )

    # ───────────────────────────────────────────────────────────────────────────
    # /task-stats
    # ───────────────────────────────────────────────────────────────────────────

    @app_commands.command(
        name="task-stats",
        description="📊 Productivity Dashboard — ดูสถิติประสิทธิภาพการทำงานของคุณ",
    )
    @rate_limit_check("command")
    async def task_stats(self, interaction: discord.Interaction) -> None:
        uid  = str(interaction.user.id)
        lang = await get_user_lang(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(thinking=True)

        data       = await db.get_user_productivity_analytics(uid)
        avatar_url = interaction.user.display_avatar.url if interaction.user.display_avatar else None
        username   = interaction.user.display_name

        embed = build_task_stats_embed(data, lang, username, avatar_url, view_mode="overview")
        view  = TaskStatsView(data, lang, username, avatar_url, owner_id=uid)
        await interaction.followup.send(embed=embed, view=view)
        await db.alog_action(uid, "task_stats_viewed")

    # ───────────────────────────────────────────────────────────────────────────
    # /digest
    # ───────────────────────────────────────────────────────────────────────────

    @app_commands.command(
        name="digest",
        description="☀️ ดูสรุป Task วันนี้ทันที / View your today's task summary instantly",
    )
    @rate_limit_check("command")
    async def digest(self, interaction: discord.Interaction) -> None:
        """On-demand Daily Digest — shows what the scheduled digest would send."""
        from handlers.reminders_cog import _build_digest_embed, DailyDigestView
        import pytz as _pytz

        uid     = str(interaction.user.id)
        lang    = await get_user_lang(uid)
        tz_name = await get_user_timezone(uid)
        await ensure_user(uid, lang)
        await interaction.response.defer(thinking=True, ephemeral=True)

        _UTC = _pytz.utc
        now  = datetime.now(timezone.utc)
        try:
            local_tz  = _pytz.timezone(tz_name)
            local_now = now.astimezone(local_tz)
        except Exception:
            import pytz
            local_now = now.astimezone(pytz.utc)
            tz_name   = "UTC"

        try:
            embed = await _build_digest_embed(uid, lang, tz_name, local_now, now)
            view  = DailyDigestView(lang)
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)
            await db.alog_action(uid, "digest_viewed_ondemand")
        except Exception as exc:
            log.error("On-demand digest error uid=%s: %s", uid, exc, exc_info=True)
            await interaction.followup.send(
                t("err_db", lang),
                ephemeral=True,
            )


# ───────────────────────────────────────────────────────────────────────────
# TaskStatsView — interactive tab switcher for /task-stats
# ───────────────────────────────────────────────────────────────────────────

class TaskStatsView(discord.ui.View):
    """
    Interactive View for /task-stats:
      📊 Overview tab | ⏱️ Speed & Timeliness tab | 🔄 Refresh button
    """

    def __init__(
        self,
        data: dict,
        lang: str,
        username: str,
        avatar_url: Optional[str],
        owner_id: Optional[str] = None,
    ) -> None:
        super().__init__(timeout=300)
        self._data       = data
        self._lang       = lang
        self._username   = username
        self._avatar_url = avatar_url
        self._owner_id   = str(owner_id) if owner_id is not None else None
        self._view_mode  = "overview"  # current active tab
        # Localize button labels at init so they start in the user's language
        self.btn_overview.label = t("btn_overview_tab", lang)
        self.btn_speed.label    = t("btn_speed_tab", lang)
        self.btn_refresh.label  = t("btn_stats_refresh", lang)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self._owner_id is not None and str(interaction.user.id) != self._owner_id:
            await interaction.response.send_message(t("permission_denied", self._lang), ephemeral=True)
            return False
        return True

    @discord.ui.button(label="📊 Overview", style=discord.ButtonStyle.primary)
    async def btn_overview(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        button.label = t("btn_overview_tab", self._lang)
        self._view_mode = "overview"
        embed = build_task_stats_embed(
            self._data, self._lang, self._username,
            self._avatar_url, view_mode="overview",
        )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="⏱️ Speed & Timeliness",
                       style=discord.ButtonStyle.secondary)
    async def btn_speed(self, interaction: discord.Interaction,
                        button: discord.ui.Button) -> None:
        button.label = t("btn_speed_tab", self._lang)
        self._view_mode = "speed"
        embed = build_task_stats_embed(
            self._data, self._lang, self._username,
            self._avatar_url, view_mode="speed",
        )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🔄 Refresh", style=discord.ButtonStyle.secondary)
    async def btn_refresh(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        uid = str(interaction.user.id)
        if self._owner_id is not None and uid != self._owner_id:
            await interaction.response.send_message(t("permission_denied", self._lang), ephemeral=True)
            return
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            # Invalidate cache so we get fresh data
            db.stats_cache.invalidate(f"analytics:{uid}")
            fresh_data = await db.get_user_productivity_analytics(uid)
            self._data = fresh_data
            embed = build_task_stats_embed(
                fresh_data, self._lang, self._username,
                self._avatar_url, view_mode=self._view_mode,
            )
            # Edit original message with fresh embed + updated view
            if interaction.message:
                try:
                    await interaction.message.edit(embed=embed, view=self)
                except discord.HTTPException as edit_exc:
                    log.debug("TaskStatsView message edit failed: %s", edit_exc)
            await interaction.followup.send(
                t("stats_refreshed", self._lang), ephemeral=True
            )
        except Exception as exc:
            log.error("TaskStatsView refresh error uid=%s: %s", uid, exc, exc_info=True)
            await interaction.followup.send(t("err_db", self._lang), ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TasksCog(bot))
