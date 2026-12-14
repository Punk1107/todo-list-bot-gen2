"""
handlers/reminders_cog.py — Background loops v7 (PostgreSQL + per-user TZ digest)
Changes over v6:
  - daily_digest_loop: upgraded to per-user timezone precision scheduler (every 1 min)
  - daily_digest_loop: guards with last_digest_date in DB (survives restarts)
  - Added DailyDigestView (interactive buttons on digest messages)
  - Added _build_digest_embed() shared helper (used by loop + /digest command)
  - completed_at=NOW() added to all task completion updates
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import Optional

import discord
from discord.ext import commands, tasks
import pytz

from core.database import db
from core.config import config
from locales.i18n import t
from utils.helpers import (
    format_deadline, time_left_str, urgency_color,
)
from recurrence.rules import decode_rule, next_deadline

log = logging.getLogger(__name__)

UTC = pytz.utc

# Priority icons: index = priority value (0=lowest → 7=highest)
_PRIO_ICONS = ["⬜", "🟦", "🟩", "🟨", "🟧", "🟥", "🔴", "🆘"]


# ── Shared helpers (used by both daily_digest_loop and /digest command) ────────

async def _build_digest_embed(
    uid: str,
    lang: str,
    tz_name: str,
    local_now: datetime,
    utc_now: datetime,
    *,
    public_guild_id: Optional[str] = None,
) -> discord.Embed:
    """
    Build the rich Daily Digest embed for a user.
    Shared between the scheduled loop and the on-demand /digest slash command.
    When ``public_guild_id`` is provided (posting to a guild channel), private
    tasks and tasks from other guilds are excluded to avoid leaking sensitive info.
    """
    day_start    = local_now.replace(hour=0, minute=0, second=0).astimezone(UTC).isoformat()
    day_end      = local_now.replace(hour=23, minute=59, second=59).astimezone(UTC).isoformat()
    upcoming_end = (local_now + timedelta(days=3)).replace(
        hour=23, minute=59, second=59
    ).astimezone(UTC).isoformat()

    scope_sql = (
        " AND COALESCE(is_private, FALSE)=FALSE AND guild_id=$4"
        if public_guild_id is not None
        else ""
    )
    count_scope_sql = (
        " AND COALESCE(is_private, FALSE)=FALSE AND guild_id=$3"
        if public_guild_id is not None
        else ""
    )
    today_params = (uid, day_start, day_end, public_guild_id) if public_guild_id is not None else (uid, day_start, day_end)
    count_params = (uid, utc_now.isoformat(), public_guild_id) if public_guild_id is not None else (uid, utc_now.isoformat())
    upcoming_params = (uid, day_end, upcoming_end, public_guild_id) if public_guild_id is not None else (uid, day_end, upcoming_end)

    (
        today_tasks,
        counts_row,
        upcoming_tasks,
    ) = await asyncio.gather(
        db.afetchall(
            f"""SELECT task_id, task, deadline, priority
               FROM tasks
               WHERE owner_id=$1 AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') AND is_deleted=FALSE
                 AND deadline BETWEEN $2 AND $3{scope_sql}
               ORDER BY priority DESC, deadline ASC LIMIT 10""",
            today_params,
        ),
        db.afetchone(
            f"""SELECT COUNT(*) AS pending_total,
                      COUNT(*) FILTER (WHERE deadline < $2) AS overdue_count
               FROM tasks
               WHERE owner_id=$1 AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') AND is_deleted=FALSE{count_scope_sql}""",
            count_params,
        ),
        db.afetchall(
            f"""SELECT task_id, task, deadline, priority
               FROM tasks
               WHERE owner_id=$1 AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') AND is_deleted=FALSE
                 AND deadline > $2 AND deadline <= $3{scope_sql}
               ORDER BY deadline ASC LIMIT 3""",
            upcoming_params,
        ),
    )

    overdue_count = 0
    pending_total = 0
    if counts_row:
        if hasattr(counts_row, "get"):
            overdue_count = counts_row.get("overdue_count", counts_row.get("c", 0))
            pending_total = counts_row.get("pending_total", counts_row.get("c", 0))
        else:
            try:
                overdue_count = counts_row["overdue_count"]
            except (KeyError, TypeError):
                overdue_count = counts_row["c"] if "c" in counts_row else 0
            try:
                pending_total = counts_row["pending_total"]
            except (KeyError, TypeError):
                pending_total = counts_row["c"] if "c" in counts_row else 0

    # Motivational message & color
    if overdue_count > 0:
        motivational = t("digest_motivational_overdue", lang, overdue=overdue_count)
        digest_color = 0xED4245
    elif not today_tasks and pending_total == 0:
        motivational = t("digest_motivational_clean", lang)
        digest_color = 0x57F287
    else:
        motivational = t("digest_motivational_busy", lang, count=len(today_tasks))
        digest_color = 0x5865F2

    date_str = local_now.strftime("%d/%m/%Y")
    embed = discord.Embed(
        title=t("digest_title", lang, date=date_str),
        description=(
            f"> {motivational}\n\n"
            f"{t('digest_stats_line', lang, pending=pending_total, overdue=overdue_count)}"
        ),
        color=digest_color,
    )

    if today_tasks:
        lines = []
        for r in today_tasks:
            line = (
                f"{_PRIO_ICONS[min(r['priority'], 7)]} `#{r['task_id']}` "
                f"**{r['task'][:50]}**\n   ╰ 📅 `{format_deadline(r['deadline'], tz_name)}`"
                f"  ·  ⏱️ `{time_left_str(r['deadline'])}`"
            )
            # Ensure total embed field value does not exceed 1000 characters
            current_len = sum(len(x) + 1 for x in lines)
            if current_len + len(line) + 30 > 1000:
                remaining = len(today_tasks) - len(lines)
                lines.append(t("and_more_tasks", lang, count=remaining))
                break
            lines.append(line)
        embed.add_field(
            name=f"📅 {t('digest_today_tasks', lang)} ({len(today_tasks)})",
            value="\n".join(lines),
            inline=False,
        )
    else:
        embed.add_field(
            name=f"📅 {t('digest_today_tasks', lang)}",
            value=f"> ✅ {t('digest_no_tasks', lang)}",
            inline=False,
        )

    if upcoming_tasks:
        up_lines = [
            (
                f"{_PRIO_ICONS[min(r['priority'], 7)]} `#{r['task_id']}` "
                f"**{r['task'][:50]}** — `{format_deadline(r['deadline'], tz_name)}`"
            )
            for r in upcoming_tasks
        ]
        embed.add_field(
            name=t("digest_upcoming_title", lang),
            value="\n".join(up_lines),
            inline=False,
        )

    if overdue_count > 0:
        embed.add_field(
            name=t("tasks_filter_overdue", lang),
            value=(
                f"**{overdue_count}** {t('cat_task_count', lang, count=overdue_count)}"
                f" — `/overdue`"
            ),
            inline=False,
        )

    embed.set_footer(text=t("footer_text", lang))
    return embed


class DailyDigestView(discord.ui.View):
    """Interactive buttons attached to daily digest messages."""

    def __init__(self, lang: str) -> None:
        super().__init__(timeout=300)  # buttons expire after 5 min
        self.lang = lang
        # Add Refresh button — List and Add are plain link-style (no callback needed)
        self._add_buttons()

    def _add_buttons(self) -> None:
        lang = self.lang

        # [📋 View All Tasks] — triggers /list equivalent (ephemeral tip)
        list_btn = discord.ui.Button(
            label=t("digest_btn_list", lang),
            style=discord.ButtonStyle.secondary,
            custom_id="digest_btn_list",
            row=0,
        )
        list_btn.callback = self._list_callback
        self.add_item(list_btn)

        # [🔄 Refresh] — resend the digest embed with fresh data
        refresh_btn = discord.ui.Button(
            label=t("digest_btn_refresh", lang),
            style=discord.ButtonStyle.primary,
            custom_id="digest_btn_refresh",
            row=0,
        )
        refresh_btn.callback = self._refresh_callback
        self.add_item(refresh_btn)

    async def _list_callback(self, interaction: discord.Interaction) -> None:
        from utils.helpers import get_user_lang, get_user_timezone, build_task_list_embed
        from handlers.task_views import TaskListView
        from core.database import db
        uid     = str(interaction.user.id)
        lang    = await get_user_lang(interaction.user.id)
        tz_name = await get_user_timezone(interaction.user.id)
        await interaction.response.defer(ephemeral=True)

        view = TaskListView(uid, lang, tz_name, "Pending")
        tasks, page, tot = await view._fetch_page()
        filter_label = t("tasks_filter_Pending", lang)
        now_iso = datetime.now(UTC).isoformat()
        counts_row = await db.afetchone(
            """SELECT COUNT(*) AS total_count,
                      COUNT(*) FILTER (WHERE status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') AND deadline<$2) AS overdue_count
               FROM tasks
               WHERE owner_id=$1 AND parent_task_id IS NULL AND is_deleted=FALSE""",
            (uid, now_iso),
        )
        total_count   = int(counts_row["total_count"] or 0) if counts_row else 0
        overdue_count = int(counts_row["overdue_count"] or 0) if counts_row else 0
        embed = build_task_list_embed(
            tasks, page, tot, lang, tz_name, filter_label,
            total_count=total_count, overdue_count=overdue_count,
        )
        view._update_nav_buttons(page, tot)
        view._update_quickaction(tasks)
        sent_msg = await interaction.followup.send(embed=embed, view=view, ephemeral=True, wait=True)
        view._message = sent_msg

    async def _refresh_callback(self, interaction: discord.Interaction) -> None:
        from utils.helpers import get_user_lang, get_user_timezone
        uid     = str(interaction.user.id)
        lang    = await get_user_lang(interaction.user.id)
        tz_name = await get_user_timezone(interaction.user.id)
        now     = datetime.now(UTC)
        try:
            local_tz  = pytz.timezone(tz_name)
            local_now = now.astimezone(local_tz)
        except Exception:
            tz_name   = "UTC"
            local_now = now

        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            embed = await _build_digest_embed(uid, lang, tz_name, local_now, now)
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as exc:
            log.error("DigestView refresh error: %s", exc)
            await interaction.followup.send(t("refresh_failed", lang), ephemeral=True)


class RemindersCog(commands.Cog, name="Reminders"):
    """Background task loops: reminders, recurring, backup, cache, digest, WAL."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._digest_sent_today: set[tuple[str, str]] = set()
        self._digest_day: str = ""

        # Configure intervals from config
        self.reminder_loop.change_interval(
            minutes=config.notifications.reminder_interval_minutes
        )
        self.recurring_loop.change_interval(
            minutes=config.notifications.recurring_check_interval_minutes
        )
        self.deadline_dm_loop.change_interval(
            minutes=config.notifications.dm_reminder_interval_minutes
        )

        self.reminder_loop.start()
        self.recurring_loop.start()
        self.cleanup_loop.start()
        self.daily_digest_loop.start()
        self.deadline_dm_loop.start()
        self.weekly_retrospective_loop.start()
        self.janitor_loop.start()
        self.dnd_flush_loop.start()

        log.info(
            "RemindersCog started — reminder=%dmin recurring=%dmin dm_reminder=%dmin",
            config.notifications.reminder_interval_minutes,
            config.notifications.recurring_check_interval_minutes,
            config.notifications.dm_reminder_interval_minutes,
        )

    def cog_unload(self) -> None:
        self.reminder_loop.cancel()
        self.recurring_loop.cancel()
        self.cleanup_loop.cancel()
        self.daily_digest_loop.cancel()
        self.deadline_dm_loop.cancel()
        self.weekly_retrospective_loop.cancel()
        self.janitor_loop.cancel()
        self.dnd_flush_loop.cancel()

    # ── Reminder loop ─────────────────────────────────────────────────────────

    @tasks.loop(minutes=30)
    async def reminder_loop(self) -> None:
        """Send reminders for tasks due soon or overdue (respects notify_enabled).
        Uses compound index idx_tasks_compound_status_dl for fast filtering.
        Processes up to 100 tasks per run (was 50).
        """
        try:
            now            = datetime.now(UTC)
            soon_threshold = (now + timedelta(hours=24)).isoformat()
            remind_cutoff  = (now - timedelta(hours=config.notifications.overdue_remind_hours)).replace(tzinfo=None)

            rows = await db.afetchall(
                """SELECT t.task_id, t.task, t.deadline, t.is_pinned, t.priority,
                          COALESCE(t.is_private, FALSE) AS is_private, t.guild_id,
                          u.user_id, u.channel_id, u.timezone, u.lang, u.notify_enabled,
                          COALESCE(u.dnd_enabled, FALSE) AS dnd_enabled,
                          COALESCE(u.dnd_start, '22:00') AS dnd_start,
                          COALESCE(u.dnd_end, '07:30') AS dnd_end
                   FROM tasks t
                   JOIN users u ON t.owner_id = u.user_id
                   WHERE t.status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                     AND t.is_deleted = FALSE
                     AND t.deadline <= $1
                     AND t.deadline > $2
                     AND u.notify_enabled = 1
                     AND u.channel_id IS NOT NULL
                     AND (t.last_reminder IS NULL OR t.last_reminder < $3)
                   ORDER BY t.deadline ASC
                   LIMIT 100""",
                (soon_threshold, (now - timedelta(days=30)).isoformat(), remind_cutoff),
            )

            # Batch-update last_reminder timestamps incrementally (every 15 sends) + per-run fetch_user cache
            reminder_updates: list[tuple[str, tuple]] = []
            fetched_users: dict[int, Optional[discord.User]] = {}

            async def _flush_reminder_updates() -> None:
                if not reminder_updates:
                    return
                batch = reminder_updates[:]
                reminder_updates.clear()
                try:
                    await db.aexecute_batch(batch)
                except Exception as exc:
                    log.error("Batch reminder update failed: %s", exc)

            sem = asyncio.Semaphore(5)

            async def _send_one_reminder(row) -> None:
                tid     = row["task_id"]
                channel = self.bot.get_channel(row["channel_id"])
                if not channel:
                    # Prevent Head-of-Line blocking: if channel is deleted, inaccessible,
                    # or bot removed from guild, advance last_reminder so dead tasks do not
                    # permanently stall the LIMIT 100 query window.
                    reminder_updates.append((
                        "UPDATE tasks SET last_reminder=NOW() WHERE task_id=$1",
                        (tid,),
                    ))
                    log.debug("Reminder channel missing (cid=%s) for task_id=%d; advancing last_reminder",
                              row["channel_id"], tid)
                    return

                lang    = row["lang"] or config.bot.default_lang
                tz_name = row["timezone"] or config.bot.default_timezone

                async with sem:
                    try:
                        dt = datetime.fromisoformat(row["deadline"])
                        if dt.tzinfo is None:
                            dt = UTC.localize(dt)
                        is_overdue = dt < now

                        if is_overdue:
                            msg   = t("reminder_overdue", lang,
                                      task=row["task"], deadline=format_deadline(row["deadline"], tz_name))
                            icon  = "🚨"
                        else:
                            msg   = t("reminder_due_soon", lang,
                                      task=row["task"], time_left=time_left_str(row["deadline"]))
                            icon  = "⏰"

                        color = urgency_color(row["deadline"], "Overdue" if is_overdue else "Pending")
                        pin_note  = " 📌" if row["is_pinned"] else ""
                        prio_icon = _PRIO_ICONS[min(row["priority"], 7)]

                        embed = discord.Embed(
                            title=f"{icon} {t('reminder_title', lang)}{pin_note}",
                            description=msg,
                            color=color,
                        )
                        embed.add_field(
                            name=t("reminder_field_deadline", lang),
                            value=f"`{format_deadline(row['deadline'], tz_name)}`  ({time_left_str(row['deadline'])})",
                            inline=True,
                        )
                        embed.add_field(
                            name=t("reminder_field_priority", lang),
                            value=prio_icon,
                            inline=True,
                        )
                        embed.add_field(
                            name=t("reminder_field_task_id", lang),
                            value=f"`#{tid}` — `/task {tid}`",
                            inline=True,
                        )
                        # Action hint — tell user how to stop reminders
                        hint = t("reminder_action_hint", lang, task_id=tid)
                        embed.add_field(name="\u200B", value=f"> 💡 {hint}", inline=False)
                        embed.set_footer(text=t("footer_text", lang))

                        channel_guild = getattr(channel, "guild", None)
                        is_private_task = bool(row.get("is_private")) if hasattr(row, "get") else False
                        task_gid = row.get("guild_id") if hasattr(row, "get") else None
                        must_dm_only = (
                            channel_guild is not None
                            and (
                                is_private_task
                                or not task_gid
                                or str(task_gid) != str(channel_guild.id)
                            )
                        )
                        if must_dm_only:
                            uid_str = str(row["user_id"] or "").strip()
                            if not uid_str.isdigit():
                                reminder_updates.append((
                                    "UPDATE tasks SET last_reminder=NOW() WHERE task_id=$1",
                                    (tid,),
                                ))
                                return
                            uid_int = int(uid_str)
                            if uid_int in fetched_users:
                                dm_user = fetched_users[uid_int]
                            else:
                                dm_user = self.bot.get_user(uid_int)
                                if dm_user is None:
                                    dm_user = await self.bot.fetch_user(uid_int)
                                fetched_users[uid_int] = dm_user
                            if dm_user is None:
                                return
                            from discord_native import dnd_service
                            if dnd_service.is_in_quiet_hours(
                                enabled=bool(row.get("dnd_enabled")) if hasattr(row, "get") else False,
                                start_hhmm=str(row.get("dnd_start") or "22:00") if hasattr(row, "get") else "22:00",
                                end_hhmm=str(row.get("dnd_end") or "07:30") if hasattr(row, "get") else "07:30",
                                tz_name=tz_name,
                                now_utc=now,
                            ):
                                await dnd_service.queue_dnd_notification(
                                    uid_str,
                                    embed.title or "Task Reminder",
                                    msg,
                                    category="reminder",
                                    task_id=tid,
                                )
                            else:
                                await dm_user.send(embed=embed)
                        else:
                            await channel.send(f"<@{row['user_id']}>", embed=embed)

                        # Queue last_reminder update and flush every 15 sends
                        reminder_updates.append((
                            "UPDATE tasks SET last_reminder=NOW() WHERE task_id=$1",
                            (tid,),
                        ))
                        if len(reminder_updates) >= 15:
                            await _flush_reminder_updates()
                        log.debug("Reminder sent: task_id=%d user=%s", tid, row["user_id"])
                    except (discord.Forbidden, discord.NotFound) as perm_exc:
                        log.warning("Cannot send reminder in channel %s (task_id=%d): %s",
                                    row["channel_id"], tid, perm_exc)
                        reminder_updates.append((
                            "UPDATE tasks SET last_reminder=NOW() WHERE task_id=$1",
                            (tid,),
                        ))
                    except discord.HTTPException as http_exc:
                        if http_exc.status in (429, 500, 502, 503, 504):
                            log.warning("Transient Discord HTTP %s sending reminder task_id=%d; will retry", http_exc.status, tid)
                        else:
                            log.error("Discord HTTP %s reminder error task_id=%d: %s", http_exc.status, tid, http_exc)
                            reminder_updates.append((
                                "UPDATE tasks SET last_reminder=NOW() WHERE task_id=$1",
                                (tid,),
                            ))
                    except Exception as exc:
                        log.error("Reminder error task_id=%d: %s", tid, exc)

            if rows:
                await asyncio.gather(*(_send_one_reminder(r) for r in rows), return_exceptions=True)

            # Flush remaining last_reminder updates as a batch
            await _flush_reminder_updates()
        except Exception as loop_exc:
            log.error("Unexpected error in reminder_loop: %s", loop_exc, exc_info=True)

    @reminder_loop.before_loop
    async def before_reminder(self) -> None:
        await self.bot.wait_until_ready()

    # ── Recurring loop ────────────────────────────────────────────────────────

    @staticmethod
    def _parse_utc_dt(iso_str: str) -> Optional[datetime]:
        try:
            raw = str(iso_str).strip()
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC)
        except Exception:
            return None

    @tasks.loop(minutes=60)
    async def recurring_loop(self) -> None:
        """Renew due recurring tasks under row locks to prevent duplicate copies."""
        now_dt = datetime.now(UTC)
        now    = now_dt.isoformat()
        changed_owners: set[str] = set()
        try:
            async with db.acquire() as conn:
                async with conn.transaction():
                    expired = await conn.fetch(
                        """SELECT * FROM tasks
                           WHERE status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                             AND is_deleted = FALSE
                             AND (recurring IS NOT NULL OR recurrence_rule IS NOT NULL)
                             AND NULLIF(TRIM(deadline), '') IS NOT NULL
                             AND deadline < $1
                           ORDER BY deadline ASC
                           LIMIT 100
                           FOR UPDATE SKIP LOCKED""",
                        now,
                    )
                    complete_ids: list[int] = []
                    insert_rows: list[tuple] = []
                    for row in expired:
                        try:
                            rule = decode_rule(row["recurrence_rule"])
                            nxt = next_deadline(row["deadline"], row["recurring"], rule)
                        except (TypeError, ValueError) as exc:
                            log.error("Invalid recurring rule task_id=%d: %s", row["task_id"], exc)
                            continue
                        if not nxt:
                            log.error("Could not calculate next deadline for recurring task_id=%d", row["task_id"])
                            continue

                        # Compare UTC-aware datetimes (not ISO strings) and fast-forward fixed intervals in O(1)
                        nxt_dt = self._parse_utc_dt(nxt)
                        if nxt_dt is not None and nxt_dt <= now_dt:
                            step_days: Optional[int] = None
                            if isinstance(rule, dict):
                                kind = rule.get("type") or rule.get("kind")
                                interval = int(rule.get("interval") or 1)
                                if kind == "every_n_days" and interval > 0:
                                    step_days = interval
                                elif kind == "every_n_weeks" and interval > 0:
                                    step_days = interval * 7
                            elif row["recurring"] == "daily":
                                step_days = 1
                            elif row["recurring"] == "weekly":
                                step_days = 7

                            if step_days and step_days > 0:
                                delta_days = (now_dt - nxt_dt).days
                                jumps = (delta_days // step_days) + 1
                                nxt_dt = nxt_dt + timedelta(days=jumps * step_days)
                                nxt = nxt_dt.isoformat()
                            else:
                                iterations = 0
                                while nxt_dt is not None and nxt_dt <= now_dt and iterations < 100:
                                    nxt_after = next_deadline(nxt, row["recurring"], rule)
                                    if not nxt_after or nxt_after == nxt:
                                        break
                                    nxt = nxt_after
                                    nxt_dt = self._parse_utc_dt(nxt)
                                    iterations += 1

                        encoded_rule = json.dumps(rule) if rule is not None else None
                        row_dict = dict(row)
                        proj_id = row_dict.get("project_id")
                        guild_id = row_dict.get("guild_id")
                        is_pinned = int(row_dict.get("is_pinned") or 0)
                        is_private = bool(row_dict.get("is_private") or False)
                        complete_ids.append(int(row["task_id"]))
                        insert_rows.append((
                            row["task"], nxt, row["priority"], row["recurring"], encoded_rule,
                            row["category_id"], row["tags"], row["description"], row["owner_id"],
                            proj_id, guild_id, is_pinned, is_private,
                        ))
                        changed_owners.add(row["owner_id"])
                        log.info("Recurring task renewed: id=%d owner=%s next=%s project=%s",
                                 row["task_id"], row["owner_id"], nxt[:16], proj_id)

                    if complete_ids:
                        if getattr(db, "_pool", None) is not None and hasattr(conn, "executemany"):
                            await conn.execute(
                                """UPDATE tasks
                                   SET status='Completed', completed_at=NOW(), updated_at=NOW()
                                   WHERE task_id = ANY($1::int[]) AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')""",
                                complete_ids,
                            )
                            await conn.executemany(
                                """INSERT INTO tasks
                                   (task, deadline, priority, status, recurring, recurrence_rule,
                                    category_id, tags, description, owner_id, project_id, guild_id, is_pinned, is_private)
                                   VALUES ($1,$2,$3,'Pending',$4,$5::jsonb,$6,$7,$8,$9,$10,$11,$12,$13)""",
                                insert_rows,
                            )
                        else:
                            for tid_c, ins in zip(complete_ids, insert_rows):
                                await conn.execute(
                                    """UPDATE tasks
                                       SET status='Completed', completed_at=NOW(), updated_at=NOW()
                                       WHERE task_id=$1 AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')""",
                                    tid_c,
                                )
                                await conn.execute(
                                    """INSERT INTO tasks
                                       (task, deadline, priority, status, recurring, recurrence_rule,
                                        category_id, tags, description, owner_id, project_id, guild_id, is_pinned, is_private)
                                       VALUES ($1,$2,$3,'Pending',$4,$5::jsonb,$6,$7,$8,$9,$10,$11,$12,$13)""",
                                    *ins,
                                )
            for owner_id in changed_owners:
                db.invalidate_stats(owner_id)
            if changed_owners:
                db.query_cache.invalidate_table("tasks")
        except Exception as exc:
            log.exception("Recurring renewal batch failed: %s", exc)

    @recurring_loop.before_loop
    async def before_recurring(self) -> None:
        await self.bot.wait_until_ready()

    # ── Daily digest ──────────────────────────────────────────────────────────

    @tasks.loop(minutes=1)
    async def daily_digest_loop(self) -> None:
        """
        Precision per-user timezone scheduler — checks every minute.
        Fires the daily digest when a user's LOCAL time hits 08:00 (or their
        configured digest_hour).  Guards against double-sending with both
        an in-memory set (_digest_sent_today) AND the persisted
        last_digest_date column in the users table (survives restarts).
        """
        try:
            if not config.notifications.daily_summary_enabled:
                return

            now = datetime.now(UTC)

            # Prune in-memory keys older than 2 days (safe across all UTC-12..UTC+14 offsets)
            cutoff_date = (now - timedelta(days=2)).strftime("%Y-%m-%d")
            today_key = now.strftime("%Y-%m-%d")
            if self._digest_day != today_key:
                self._digest_sent_today = {
                    entry for entry in self._digest_sent_today
                    if isinstance(entry, tuple) and len(entry) == 2 and entry[1] >= cutoff_date
                }
                self._digest_day = today_key

            # Short-circuit minutes where no IANA timezone is at :00 (offsets are multiples of 15m)
            if now.minute not in (0, 15, 30, 45):
                return

            # Pre-cache pytz timezone objects once to avoid 596 lookups/min
            tz_cache = getattr(self, "_all_pytz_cache", None)
            if tz_cache is None:
                tz_cache = []
                for tz_name in pytz.all_timezones:
                    try:
                        tz_cache.append((tz_name, pytz.timezone(tz_name)))
                    except Exception:
                        continue
                self._all_pytz_cache = tz_cache

            # Build paired (tz, hour, local_date) arrays so each user is checked against THEIR own
            # local date & hour (prevents skipping eastern-hemisphere users every other day)
            matching_tzs: list[str] = []
            matching_hours: list[int] = []
            matching_dates: list[str] = []
            for tz_candidate, tz_obj in tz_cache:
                try:
                    l_now = now.astimezone(tz_obj)
                    if l_now.minute == 0:
                        matching_tzs.append(tz_candidate)
                        matching_hours.append(l_now.hour)
                        matching_dates.append(l_now.strftime("%Y-%m-%d"))
                except Exception:
                    continue
            if not matching_tzs:
                return

            users = await db.afetchall(
                """SELECT u.user_id, u.channel_id, u.timezone, u.lang, u.last_digest_date,
                          COALESCE(u.digest_hour, 8) AS digest_hour
                   FROM users u
                   JOIN UNNEST($1::text[], $2::int[], $3::text[]) AS m(tz, hr, dt)
                     ON COALESCE(u.timezone, 'Asia/Bangkok') = m.tz
                    AND COALESCE(u.digest_hour, 8) = m.hr
                   WHERE u.daily_digest=1 AND u.notify_enabled=1 AND u.channel_id IS NOT NULL
                     AND (u.last_digest_date IS NULL OR u.last_digest_date <> m.dt)
                   ORDER BY u.user_id ASC
                   LIMIT 500""",
                (matching_tzs, matching_hours, matching_dates),
            )

            due_items: list[tuple[str, str, str, datetime, str, discord.abc.Messageable]] = []
            dead_digest_updates: list[tuple[str, tuple]] = []
            for user in users:
                uid        = str(user["user_id"])
                tz_name    = user["timezone"] or "Asia/Bangkok"
                raw_hour   = user["digest_hour"]
                digest_hour = int(raw_hour) if raw_hour is not None else 8

                try:
                    local_tz  = pytz.timezone(tz_name)
                    local_now = now.astimezone(local_tz)
                except Exception:
                    continue

                if local_now.hour != digest_hour or local_now.minute != 0:
                    continue

                today_local_str = local_now.strftime("%Y-%m-%d")
                sent_key = (uid, today_local_str)
                if sent_key in self._digest_sent_today:
                    continue

                last_sent = user["last_digest_date"]
                if last_sent == today_local_str:
                    self._digest_sent_today.add(sent_key)
                    continue

                channel = self.bot.get_channel(user["channel_id"])
                if not channel:
                    # Advance last_digest_date so dead channels don't head-of-line block LIMIT 500
                    self._digest_sent_today.add(sent_key)
                    dead_digest_updates.append((
                        "UPDATE users SET last_digest_date=$1 WHERE user_id=$2",
                        (today_local_str, uid),
                    ))
                    continue

                lang = user["lang"] or "th"
                due_items.append((uid, lang, tz_name, local_now, today_local_str, channel))

            if not due_items and not dead_digest_updates:
                return

            sem = asyncio.Semaphore(5)
            digest_updates: list[tuple[str, tuple]] = list(dead_digest_updates)

            async def _send_one_digest(
                uid: str,
                lang: str,
                tz_name: str,
                local_now: datetime,
                today_local_str: str,
                channel: discord.abc.Messageable,
            ) -> None:
                async with sem:
                    try:
                        pub_gid = str(channel.guild.id) if getattr(channel, "guild", None) else None
                        embed = await _build_digest_embed(
                            uid, lang, tz_name, local_now, now, public_guild_id=pub_gid
                        )
                        view  = DailyDigestView(lang)
                        await channel.send(f"<@{uid}>", embed=embed, view=view)
                        self._digest_sent_today.add((uid, today_local_str))
                        digest_updates.append((
                            "UPDATE users SET last_digest_date=$1 WHERE user_id=$2",
                            (today_local_str, uid),
                        ))
                        log.info("Daily digest sent: uid=%s tz=%s local=%s",
                                 uid, tz_name, local_now.strftime("%H:%M"))
                    except (discord.Forbidden, discord.NotFound):
                        # Advance last_digest_date to avoid repeatedly hitting dead/forbidden channels
                        self._digest_sent_today.add((uid, today_local_str))
                        digest_updates.append((
                            "UPDATE users SET last_digest_date=$1 WHERE user_id=$2",
                            (today_local_str, uid),
                        ))
                        log.warning("Digest: no send permission or missing channel %s for user %s",
                                    getattr(channel, "id", "?"), uid)
                    except Exception as exc:
                        log.error("Daily digest error uid=%s: %s", uid, exc)

            if due_items:
                await asyncio.gather(*(_send_one_digest(*item) for item in due_items), return_exceptions=True)
            if digest_updates:
                try:
                    await db.aexecute_batch(digest_updates)
                except Exception as exc:
                    log.error("Batch daily digest last_digest_date update failed: %s", exc)
        except Exception as loop_exc:
            log.error("Unexpected error in daily_digest_loop: %s", loop_exc, exc_info=True)

    @daily_digest_loop.before_loop
    async def before_digest(self) -> None:
        await self.bot.wait_until_ready()
        # Sleep until the next whole minute (:00s) for precision alignment
        now     = datetime.now(UTC)
        wait_s  = 60 - now.second
        if wait_s < 60:
            await asyncio.sleep(wait_s)

    # ── Weekly Retrospective loop (Sunday 20:00 local time) ───────────────────

    @tasks.loop(minutes=1)
    async def weekly_retrospective_loop(self) -> None:
        """
        Sunday Evening Retrospective DM loop (20:00 local time per user).
        Fires weekly summary with completion rate %, snooze bottleneck analysis,
        and coaching tip.
        """
        try:
            # Temporal guard: Sunday 20:00 local time anywhere on Earth can only occur
            # when UTC weekday is Saturday (5), Sunday (6), or Monday (0).
            # On Tue-Fri UTC, skip scanning the database entirely to save thousands of queries/week.
            now_utc = datetime.now(UTC)
            if now_utc.weekday() not in (5, 6, 0) or now_utc.minute not in (0, 15, 30, 45):
                return

            # Pre-filter IANA timezones where it is currently Sunday 20:00 (cached TzInfo objects)
            tz_cache = getattr(self, "_all_pytz_cache", None)
            if tz_cache is None:
                tz_cache = []
                for tz_name in pytz.all_timezones:
                    try:
                        tz_cache.append((tz_name, pytz.timezone(tz_name)))
                    except Exception:
                        continue
                self._all_pytz_cache = tz_cache

            matching_tzs: list[str] = []
            matching_weeks: set[str] = set()
            for tz_candidate, tz_obj in tz_cache:
                try:
                    l_now = now_utc.astimezone(tz_obj)
                    if l_now.weekday() == 6 and l_now.hour == 20 and l_now.minute == 0:
                        matching_tzs.append(tz_candidate)
                        matching_weeks.add((l_now - timedelta(days=l_now.weekday())).strftime("%Y-W%W"))
                except Exception:
                    continue
            if not matching_tzs:
                return

            users = await db.afetchall(
                """SELECT user_id, timezone, lang, last_retrospective_date
                   FROM users
                   WHERE weekly_retrospective = 1
                     AND COALESCE(timezone, 'UTC') = ANY($1::text[])
                     AND (last_retrospective_date IS NULL OR NOT (last_retrospective_date = ANY($2::text[])))
                   ORDER BY user_id ASC
                   LIMIT 500""",
                (matching_tzs, list(matching_weeks)),
            )
            if not users:
                return

            from history_reporting import service as history_service

            due_uids: list[str] = []
            for user in users:
                uid = str(user["user_id"])
                tz_name = user["timezone"] or "UTC"
                try:
                    user_tz = pytz.timezone(tz_name)
                except Exception:
                    user_tz = UTC

                local_now = datetime.now(user_tz)

                # Check if Sunday (weekday 6) and hour is 20:00
                if local_now.weekday() != 6:
                    continue
                if local_now.hour != 20 or local_now.minute != 0:
                    continue

                current_week_str = (local_now - timedelta(days=local_now.weekday())).strftime("%Y-W%W")
                if user.get("last_retrospective_date") == current_week_str:
                    continue
                due_uids.append(uid)

            if due_uids:
                sem = asyncio.Semaphore(5)

                async def _send_one_retro(uid: str) -> None:
                    async with sem:
                        try:
                            await history_service.send_weekly_retrospective_dm(self.bot, uid)
                        except Exception as exc:
                            log.error("weekly_retrospective_loop error uid=%s: %s", uid, exc)

                await asyncio.gather(*(_send_one_retro(u) for u in due_uids), return_exceptions=True)
        except Exception as loop_exc:
            log.error("Unexpected error in weekly_retrospective_loop: %s", loop_exc, exc_info=True)

    @weekly_retrospective_loop.before_loop
    async def before_weekly_retrospective(self) -> None:
        await self.bot.wait_until_ready()
        now = datetime.now(UTC)
        wait_s = 60 - now.second
        if wait_s < 60:
            await asyncio.sleep(wait_s)

    # ── Cache + rate-limiter cleanup ──────────────────────────────────────────

    @tasks.loop(minutes=10)
    async def cleanup_loop(self) -> None:
        try:
            from core.security import rate_limiter
            from core.feature_flags import purge_expired_flags_cache
            rate_limiter.cleanup()
            counts = db.purge_all_caches()
            flags_purged = purge_expired_flags_cache()
            total_removed = sum(counts.values()) + flags_purged
            if total_removed:
                log.debug("Cache cleanup: %s flags_cache=%d", counts, flags_purged)

            # Purge expired soft-deleted tasks older than 30 days
            from recovery import service as recovery_service
            purged = await recovery_service.purge_expired_trash(days=30)
            if purged:
                log.info("Auto-purged %d expired soft-deleted tasks from Recycle Bin", purged)
        except Exception as exc:
            log.error("Unexpected error in cleanup_loop: %s", exc, exc_info=True)

    @cleanup_loop.before_loop
    async def before_cleanup(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(hours=24)
    async def janitor_loop(self) -> None:
        """Daily Self-Healing Janitor: archive >90d tasks, purge >30d trash, compact >180d audit logs."""
        try:
            from recovery import janitor
            report = await janitor.run_janitor_cycle(archive_days=90, trash_days=30, audit_days=180)
            if report.archived_tasks or report.purged_trash or report.compacted_audit_logs:
                log.info(
                    "Janitor daily cycle complete: archived=%d purged_trash=%d compacted_audit=%d",
                    report.archived_tasks, report.purged_trash, report.compacted_audit_logs,
                )
        except Exception as exc:
            log.error("Unexpected error in janitor_loop: %s", exc, exc_info=True)

    @janitor_loop.before_loop
    async def before_janitor(self) -> None:
        await self.bot.wait_until_ready()

    # ── Deadline DM Reminder loop ────────────────────────────────────────────

    # Bitmask constants for dm_reminded column
    _DM_BIT_24H = 1  # bit 0
    _DM_BIT_3H  = 2  # bit 1
    _DM_BIT_1H  = 4  # bit 2

    @tasks.loop(minutes=15)
    async def deadline_dm_loop(self) -> None:
        """
        Send a DM directly to the task owner at 3 thresholds before deadline:
          24 h  (window: 20 h – 26 h before deadline)
           3 h  (window:  2.5 h – 3.5 h before deadline)
           1 h  (window: 45 min – 75 min before deadline)

        Uses dm_reminded bitmask to guarantee each threshold fires exactly once.
        Works even if the user has not configured a notification channel.
        """
        try:
            now = datetime.now(UTC)

            # Define (bit, label_key, lower_mins, upper_mins, color)
            thresholds = [
                (self._DM_BIT_24H, "dm_reminder_24h",  20 * 60,  26 * 60, 0x5865F2),  # blurple
                (self._DM_BIT_3H,  "dm_reminder_3h",   150,      210,     0xE67E22),  # orange
                (self._DM_BIT_1H,  "dm_reminder_1h",    45,       75,     0xED4245),  # red
            ]

            fetched_users: dict[int, Optional[discord.User]] = {}
            for bit, label_key, lower_mins, upper_mins, color in thresholds:
                lower_dt = (now + timedelta(minutes=lower_mins)).isoformat()
                upper_dt = (now + timedelta(minutes=upper_mins)).isoformat()

                rows = await db.afetchall(
                    """SELECT t.task_id, t.task, t.deadline, t.dm_reminded,
                              u.user_id, u.timezone, u.lang, u.notify_enabled,
                              COALESCE(u.dnd_enabled, FALSE) AS dnd_enabled,
                              COALESCE(u.dnd_start, '22:00') AS dnd_start,
                              COALESCE(u.dnd_end, '07:30') AS dnd_end
                       FROM tasks t
                       JOIN users u ON t.owner_id = u.user_id
                       WHERE t.status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                         AND t.is_deleted = FALSE
                         AND t.deadline BETWEEN $1 AND $2
                         AND (t.dm_reminded & $3) = 0
                         AND u.notify_enabled = 1
                       LIMIT 200""",
                    (lower_dt, upper_dt, bit),
                )

                if not rows:
                    continue

                dm_updates: list[tuple[str, tuple]] = []

                async def _flush_dm_updates() -> None:
                    if not dm_updates:
                        return
                    batch = dm_updates[:]
                    dm_updates.clear()
                    try:
                        await db.aexecute_batch(batch)
                    except Exception as exc:
                        log.error("deadline_dm_loop batch update failed: %s", exc)

                def _queue_dm_bit(task_id_val: int, dl_val: str) -> None:
                    # Atomic bitmask OR guarded by deadline equality so snoozed tasks are never clobbered
                    dm_updates.append((
                        "UPDATE tasks SET dm_reminded = COALESCE(dm_reminded, 0) | $1 WHERE task_id=$2 AND deadline=$3",
                        (bit, task_id_val, dl_val),
                    ))

                sem = asyncio.Semaphore(5)

                async def _send_one_dm(row) -> None:
                    uid     = row["user_id"]
                    lang    = row["lang"] or config.bot.default_lang
                    tz_name = row["timezone"] or config.bot.default_timezone
                    tid     = row["task_id"]
                    dl_raw  = row["deadline"]

                    uid_str = str(uid or "").strip()
                    if not uid_str.isdigit():
                        log.debug(
                            "deadline_dm_loop: skipping non-numeric user_id %r for task_id=%d",
                            uid, tid,
                        )
                        _queue_dm_bit(tid, dl_raw)
                        return

                    async with sem:
                        # Fetch the Discord user object — per-run cache, bot cache, then API
                        uid_int = int(uid_str)
                        if uid_int in fetched_users:
                            user = fetched_users[uid_int]
                            if user is None:
                                _queue_dm_bit(tid, dl_raw)
                                return
                        else:
                            user = self.bot.get_user(uid_int)
                            if user is None:
                                try:
                                    user = await self.bot.fetch_user(uid_int)
                                except (discord.NotFound, discord.HTTPException) as user_exc:
                                    log.debug("deadline_dm_loop: could not fetch user %s: %s; setting bitmask to prevent retry hammer", uid, user_exc)
                                    fetched_users[uid_int] = None
                                    _queue_dm_bit(tid, dl_raw)
                                    return
                                except Exception as exc:
                                    log.debug("deadline_dm_loop: unexpected error fetching user %s: %s", uid, exc)
                                    fetched_users[uid_int] = None
                                    _queue_dm_bit(tid, dl_raw)
                                    return
                            fetched_users[uid_int] = user

                        try:
                            tl = time_left_str(dl_raw)
                            dl_fmt = format_deadline(dl_raw, tz_name)

                            body = t(label_key, lang, task=row["task"][:80], time_left=tl)
                            footer = t("dm_reminder_footer", lang, task_id=tid)

                            embed = discord.Embed(
                                title=t("dm_reminder_title", lang),
                                description=body,
                                color=color,
                            )
                            embed.add_field(
                                name=t("reminder_field_deadline", lang),
                                value=f"`{dl_fmt}`",
                                inline=True,
                            )
                            embed.add_field(
                                name=t("dm_reminder_field_time_left", lang),
                                value=f"`{tl}`",
                                inline=True,
                            )
                            embed.add_field(
                                name=t("reminder_field_task_id", lang),
                                value=f"`#{tid}`",
                                inline=True,
                            )
                            embed.set_footer(text=footer)

                            from discord_native import dnd_service
                            if dnd_service.is_in_quiet_hours(
                                enabled=bool(row.get("dnd_enabled")) if hasattr(row, "get") else False,
                                start_hhmm=str(row.get("dnd_start") or "22:00") if hasattr(row, "get") else "22:00",
                                end_hhmm=str(row.get("dnd_end") or "07:30") if hasattr(row, "get") else "07:30",
                                tz_name=tz_name,
                                now_utc=now,
                            ):
                                await dnd_service.queue_dnd_notification(
                                    uid_str,
                                    embed.title or "Deadline Reminder",
                                    body,
                                    category="deadline_dm",
                                    task_id=tid,
                                )
                            else:
                                await user.send(embed=embed)
                                log.debug(
                                    "DM reminder (%s) sent: task_id=%d user=%s", label_key, tid, uid
                                )

                            # Mark this bit as sent and flush every 15 sends
                            _queue_dm_bit(tid, dl_raw)
                            if len(dm_updates) >= 15:
                                await _flush_dm_updates()

                        except (discord.Forbidden, discord.NotFound):
                            log.debug("DM blocked/not found for user %s", uid)
                            # Permanent failure: mark as sent so we don't keep retrying closed DMs
                            _queue_dm_bit(tid, dl_raw)
                        except discord.HTTPException as http_exc:
                            if http_exc.status in (429, 500, 502, 503, 504):
                                log.warning("Transient Discord HTTP %s in deadline_dm_loop task_id=%d; will retry", http_exc.status, tid)
                            else:
                                log.error("deadline_dm_loop HTTP %s task_id=%d: %s", http_exc.status, tid, http_exc)
                                _queue_dm_bit(tid, dl_raw)
                        except Exception as exc:
                            log.error("deadline_dm_loop error task_id=%d: %s", tid, exc)

                if rows:
                    await asyncio.gather(*(_send_one_dm(r) for r in rows), return_exceptions=True)

                await _flush_dm_updates()

                # Brief sleep between threshold iterations to avoid Discord rate-limit
                # bursts when many tasks fire across multiple thresholds simultaneously.
                await asyncio.sleep(0.1)
        except Exception as loop_exc:
            log.error("Unexpected error in deadline_dm_loop: %s", loop_exc, exc_info=True)

    @deadline_dm_loop.before_loop
    async def before_deadline_dm(self) -> None:
        await self.bot.wait_until_ready()

    # ── Quiet Hours / DND Summary Flush loop (Feature 71) ────────────────────

    @tasks.loop(minutes=5)
    async def dnd_flush_loop(self) -> None:
        """Deliver bundled Quiet Hours Summary DMs once users exit their DND window."""
        try:
            from discord_native import dnd_service
            sent = await dnd_service.flush_due_dnd_summaries(self.bot)
            if sent:
                log.info("DND Quiet Summary delivered to %d user(s)", sent)
        except Exception as exc:
            log.error("Unexpected error in dnd_flush_loop: %s", exc, exc_info=True)

    @dnd_flush_loop.before_loop
    async def before_dnd_flush(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(RemindersCog(bot))
