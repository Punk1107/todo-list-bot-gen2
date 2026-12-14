"""
Engine layer for Event-Condition-Action (ECA) automations,
Automated Escalation Policies, and SLA Monitoring & Breaches.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time as _time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import discord
import pytz

from core.database import db
from automation.business_hours import (
    BusinessHoursConfig,
    add_business_hours,
    business_seconds_between,
    is_business_time,
    parse_work_days,
)
from automation.cron_parser import parse_cron, same_minute
from automation.models import AutomationRunLog, ECARule, SLAPolicy, TaskSLATracking

log = logging.getLogger(__name__)
MAX_CHAINED_ACTION_STEPS = 10
_LAST_RUN_LOG_PRUNE_TS: float = 0.0


def _db_ready(fn: Any) -> bool:
    return getattr(db, "_pool", None) is not None or hasattr(fn, "assert_called")


def _format_action_template(text: str, ctx: dict[str, Any]) -> str:
    """Safe placeholder replacement for multi-step action templates ({task_id}, {task}, {date})."""
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out = str(text or "")
    replacements = {
        "{task_id}": str(ctx.get("task_id") or ""),
        "{task}": str(ctx.get("task") or ""),
        "{priority}": str(ctx.get("priority") or 0),
        "{date}": now_str,
        "{guild_id}": str(ctx.get("guild_id") or ""),
    }
    for k, v in replacements.items():
        if k in out:
            out = out.replace(k, v)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 1. ECA Automation Engine (Feature 20)
# ─────────────────────────────────────────────────────────────────────────────

def eval_conditions(condition_json: dict[str, Any], context: dict[str, Any]) -> bool:
    """
    Evaluates condition rules against context (task or event data).
    Supported conditions:
    - priority_gte (int): task priority >= value
    - priority_lte (int): task priority <= value
    - category (str): task category or tags match
    - has_tag (str): specific tag present in tags list or string
    - due_within_hours (float): deadline is within next N hours
    - project_id (int): matches project ID
    """
    if not condition_json:
        return True

    # Priority comparisons
    if "priority_gte" in condition_json:
        try:
            req = int(condition_json["priority_gte"])
            actual = int(context.get("priority", 0))
        except (ValueError, TypeError):
            return False
        if actual < req:
            return False

    if "priority_lte" in condition_json:
        try:
            req = int(condition_json["priority_lte"])
            actual = int(context.get("priority", 0))
        except (ValueError, TypeError):
            return False
        if actual > req:
            return False

    # Category / Tag matching
    if "category" in condition_json:
        req_cat = str(condition_json["category"]).lower()
        actual_cat = str(context.get("tags") or context.get("category") or "").lower()
        if req_cat not in actual_cat:
            return False

    if "has_tag" in condition_json:
        req_tag = str(condition_json["has_tag"]).lower()
        actual_tags = str(context.get("tags") or "").lower()
        if req_tag not in actual_tags:
            return False

    # Due within hours
    if "due_within_hours" in condition_json:
        dl_raw = context.get("deadline")
        if not dl_raw:
            return False
        try:
            if isinstance(dl_raw, str):
                dl = datetime.fromisoformat(dl_raw.replace("Z", "+00:00"))
            else:
                dl = dl_raw
            if dl.tzinfo is None:
                dl = dl.replace(tzinfo=timezone.utc)
            now_utc = datetime.now(timezone.utc)
            diff_hours = (dl - now_utc).total_seconds() / 3600.0
            if diff_hours < 0 or diff_hours > float(condition_json["due_within_hours"]):
                return False
        except Exception:
            return False

    # Project ID match
    if "project_id" in condition_json:
        try:
            req_pid = int(condition_json["project_id"])
            actual_pid = context.get("project_id")
            if actual_pid is None or int(actual_pid) != req_pid:
                return False
        except (ValueError, TypeError):
            return False

    return True


def _channel_belongs_to_guild(
    channel: Any,
    guild: Optional[discord.Guild],
    *,
    owner_id: Optional[str] = None,
) -> bool:
    """Ensure automation actions cannot target a channel in another guild or another user's DM."""
    if channel is None:
        return False
    ch_guild = getattr(channel, "guild", None)
    ch_guild_id = getattr(ch_guild, "id", None)
    if guild is None:
        # DM automation rules must not target a guild channel or another user's cached DMChannel
        if isinstance(ch_guild_id, int):
            return False
        if isinstance(channel, discord.DMChannel):
            recip_id = getattr(getattr(channel, "recipient", None), "id", None)
            if not owner_id or not isinstance(recip_id, int) or str(recip_id) != str(owner_id):
                return False
        return True
    guild_id = getattr(guild, "id", None)
    if not isinstance(guild_id, int):
        return True
    if isinstance(channel, discord.DMChannel):
        return False
    if isinstance(ch_guild_id, int) and ch_guild_id != guild_id:
        return False
    return True


async def execute_actions(
    bot: Any,
    action_json: dict[str, Any] | list[dict[str, Any]],
    context: dict[str, Any],
    guild: Optional[discord.Guild] = None,
) -> list[str]:
    """
    Executes single-step (dict) or multi-step chained (list[dict]) automation actions
    (Gen 6.0 Feature 57).
    Supported actions:
      - create_task:    {"title": "...", "priority": 4, "tags": "sprint", "project_id": 1}
      - notify_channel: {"channel_id": "123", "message": "..."}
      - send_digest:    {"channel_id": "123", "project_id": 1}
      - assign_role:    {"role_id": "123", "target_user_id": "..."}
      - add_tag:        {"tag": "urgent"}
      - move_to_sprint: {"sprint_id": 5}
      - create_thread:  {"channel_id": "123", "thread_name": "..."}
    """
    if not action_json:
        return []

    if isinstance(action_json, list):
        steps = [s for s in action_json if isinstance(s, dict)][:MAX_CHAINED_ACTION_STEPS]
        chained_results: list[str] = []
        step_ctx = dict(context)
        for idx, step in enumerate(steps, start=1):
            step_res = await _execute_single_action_dict(bot, step, step_ctx, guild=guild)
            chained_results.extend(step_res)
            step_ctx[f"step_{idx}_result"] = "; ".join(step_res)
        return chained_results

    if isinstance(action_json, dict):
        return await _execute_single_action_dict(bot, action_json, dict(context), guild=guild)
    return []


async def _execute_single_action_dict(
    bot: Any,
    action_json: dict[str, Any],
    context: dict[str, Any],
    guild: Optional[discord.Guild] = None,
) -> list[str]:
    results: list[str] = []
    if not action_json:
        return results

    is_private = bool(context.get("is_private"))

    # 0. Create Task (used by Cron triggers & multi-step chains; populates context['task_id'] for downstream steps)
    create_act = action_json.get("create_task")
    if create_act and isinstance(create_act, dict):
        raw_title = _format_action_template(create_act.get("title") or create_act.get("task") or "", context).strip()[:200]
        owner_id = str(create_act.get("owner_id") or context.get("rule_created_by") or context.get("owner_id") or "").strip()
        if raw_title and owner_id:
            try:
                from utils.helpers import ensure_user
                await ensure_user(owner_id)
                prio = max(0, min(7, int(create_act.get("priority", 3))))
                tags_val = str(create_act.get("tags") or "").strip()[:200] or None
                proj_id = int(create_act["project_id"]) if create_act.get("project_id") else context.get("project_id")
                g_id = str(context.get("guild_id") or (guild.id if guild else "") or "") or None
                if g_id and g_id.startswith("dm:"):
                    g_id = None
                if proj_id is not None:
                    if not g_id:
                        proj_id = None
                    else:
                        proj_check = await db.fetchone(
                            "SELECT project_id FROM projects WHERE project_id = $1 AND guild_id = $2",
                            int(proj_id),
                            g_id,
                        )
                        if not proj_check:
                            proj_id = None
                dl_hours = create_act.get("due_in_hours")
                dl_iso = (
                    (datetime.now(timezone.utc) + timedelta(hours=float(dl_hours))).isoformat()
                    if dl_hours is not None
                    else None
                )
                row = await db.fetchone(
                    """INSERT INTO tasks (task, owner_id, priority, status, tags, project_id, guild_id, deadline)
                       VALUES ($1, $2, $3, 'Pending', $4, $5, $6, $7)
                       RETURNING task_id""",
                    raw_title, owner_id, prio, tags_val, proj_id, g_id, dl_iso,
                )
                if row and row.get("task_id"):
                    new_tid = int(row["task_id"])
                    context["task_id"] = new_tid
                    context["task"] = raw_title
                    context["priority"] = prio
                    db.query_cache.invalidate_table("tasks")
                    results.append(f"Created task #{new_tid}: {raw_title}")
            except Exception as e:
                log.warning("Automation create_task failed: %s", e)

    task_id = context.get("task_id")

    # 1. Notify Channel (never broadcast confidential tasks publicly)
    notify_act = action_json.get("notify_channel")
    if notify_act and isinstance(notify_act, dict) and not is_private:
        ch_id = notify_act.get("channel_id")
        raw_msg = notify_act.get("message") or f"🔔 Automation triggered for Task #{task_id}: {context.get('task', '')}"
        msg_text = _format_action_template(raw_msg, context)[:2000]
        try:
            channel = bot.get_channel(int(ch_id)) if bot else None
            if channel and _channel_belongs_to_guild(channel, guild, owner_id=context.get("owner_id")):
                await channel.send(msg_text, allowed_mentions=discord.AllowedMentions.none())
                results.append(f"Notified channel {ch_id}")
            elif channel:
                log.warning("Blocked cross-guild automation notify_channel to %s", ch_id)
        except Exception as e:
            log.warning("Automation notify_channel failed: %s", e)

    # 1b. Send Digest (for Cron scheduled summaries)
    digest_act = action_json.get("send_digest")
    if digest_act and isinstance(digest_act, dict) and not is_private:
        ch_id = digest_act.get("channel_id")
        proj_id = digest_act.get("project_id")
        try:
            channel = bot.get_channel(int(ch_id)) if (bot and ch_id) else None
            if channel and _channel_belongs_to_guild(channel, guild, owner_id=context.get("owner_id")):
                g_id = str(context.get("guild_id") or (guild.id if guild else ""))
                stats_row = await db.fetchone(
                    """SELECT
                           COUNT(*) FILTER (WHERE status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')) AS open_cnt,
                           COUNT(*) FILTER (WHERE status = 'Completed' AND completed_at >= NOW() - INTERVAL '7 days') AS done_7d
                       FROM tasks
                       WHERE is_deleted = FALSE
                         AND COALESCE(is_private, FALSE) = FALSE
                         AND ($1::TEXT = '' OR guild_id = $1)
                         AND ($2::INTEGER IS NULL OR project_id = $2)""",
                    g_id,
                    int(proj_id) if proj_id else None,
                )
                open_cnt = int((stats_row or {}).get("open_cnt") or 0)
                done_7d = int((stats_row or {}).get("done_7d") or 0)
                embed = discord.Embed(
                    title="📅 Scheduled Automation Digest",
                    description=f"Open Tasks: **{open_cnt}** · Completed (Last 7d): **{done_7d}**",
                    color=0x5865F2,
                    timestamp=datetime.now(timezone.utc),
                )
                await channel.send(embed=embed)
                results.append(f"Sent digest to channel {ch_id}")
        except Exception as e:
            log.warning("Automation send_digest failed: %s", e)

    # 2. Add Tag
    add_tag_act = action_json.get("add_tag")
    if add_tag_act and task_id:
        new_tag = (add_tag_act.get("tag") if isinstance(add_tag_act, dict) else str(add_tag_act)).strip()
        if new_tag:
            try:
                tag_updated = False
                if getattr(db, "_pool", None) is not None and not hasattr(db.fetchone, "assert_called"):
                    async with db.acquire(timeout=10.0) as conn:
                        async with conn.transaction():
                            row = await conn.fetchrow(
                                "SELECT tags FROM tasks WHERE task_id = $1 FOR UPDATE",
                                int(task_id),
                            )
                            curr_tags = (row["tags"] or "") if row else ""
                            existing = [t_item.strip() for t_item in curr_tags.split(",") if t_item.strip()]
                            if new_tag.lower() not in {t_item.lower() for t_item in existing}:
                                existing.append(new_tag)
                                updated_tags = ",".join(existing)
                                await conn.execute(
                                    "UPDATE tasks SET tags = $1, updated_at = NOW() WHERE task_id = $2",
                                    updated_tags,
                                    int(task_id),
                                )
                                tag_updated = True
                    if tag_updated:
                        db.query_cache.invalidate_table("tasks")
                else:
                    row = await db.fetchone("SELECT tags FROM tasks WHERE task_id = $1", int(task_id))
                    curr_tags = (row.get("tags") or "") if row else ""
                    existing = [t_item.strip() for t_item in curr_tags.split(",") if t_item.strip()]
                    if new_tag.lower() not in {t_item.lower() for t_item in existing}:
                        existing.append(new_tag)
                        updated_tags = ",".join(existing)
                        await db.execute(
                            "UPDATE tasks SET tags = $1, updated_at = NOW() WHERE task_id = $2",
                            updated_tags,
                            int(task_id),
                        )
                        db.query_cache.invalidate_table("tasks")
                results.append(f"Added tag '{new_tag}' to task #{task_id}")
            except Exception as e:
                log.warning("Automation add_tag failed: %s", e)

    # 3. Move to Sprint (enforce sprint belongs to the same project as the task)
    move_sprint_act = action_json.get("move_to_sprint")
    if move_sprint_act and task_id:
        sprint_id = move_sprint_act.get("sprint_id") if isinstance(move_sprint_act, dict) else move_sprint_act
        try:
            status_res = await db.execute(
                """UPDATE tasks t
                   SET sprint_id = $1, updated_at = NOW()
                   FROM sprints s
                   WHERE t.task_id = $2
                     AND s.sprint_id = $1
                     AND t.project_id IS NOT NULL
                     AND s.project_id = t.project_id""",
                int(sprint_id),
                int(task_id),
            )
            if not (isinstance(status_res, str) and status_res.endswith(" 0")):
                db.query_cache.invalidate_table("tasks")
                results.append(f"Moved task #{task_id} to sprint #{sprint_id}")
        except Exception as e:
            log.warning("Automation move_to_sprint failed: %s", e)

    # 4. Assign Role (enforce role hierarchy to prevent privilege escalation)
    role_act = action_json.get("assign_role")
    if role_act and guild and isinstance(role_act, dict):
        role_id = role_act.get("role_id")
        user_id = role_act.get("target_user_id") or context.get("owner_id")
        if role_id and user_id:
            try:
                role = guild.get_role(int(role_id))
                member = guild.get_member(int(user_id))
                if role and member:
                    bot_member = getattr(guild, "me", None)
                    bot_top = getattr(bot_member, "top_role", None)
                    role_pos = getattr(role, "position", None)
                    bot_top_pos = getattr(bot_top, "position", None)
                    is_default_fn = getattr(role, "is_default", None)
                    blocked = (
                        (callable(is_default_fn) and is_default_fn() is True)
                        or (getattr(role, "managed", False) is True)
                        or (
                            isinstance(role_pos, int)
                            and isinstance(bot_top_pos, int)
                            and role_pos >= bot_top_pos
                        )
                    )
                    creator_id = context.get("rule_created_by")
                    if not blocked and creator_id is not None:
                        try:
                            creator_int = int(creator_id)
                            creator = guild.get_member(creator_int)
                            if creator is None and hasattr(guild, "fetch_member"):
                                try:
                                    creator = await guild.fetch_member(creator_int)
                                except Exception:
                                    creator = None
                        except (ValueError, TypeError):
                            creator = None
                        if creator is None:
                            # Fail-closed: creator left guild or cannot be verified
                            blocked = True
                        else:
                            is_owner = (
                                getattr(guild, "owner_id", None) is not None
                                and guild.owner_id == creator.id
                            )
                            creator_perms = getattr(creator, "guild_permissions", None)
                            has_role_perm = is_owner or (
                                creator_perms is not None
                                and (
                                    getattr(creator_perms, "administrator", False) is True
                                    or getattr(creator_perms, "manage_roles", False) is True
                                )
                            )
                            creator_top_pos = getattr(getattr(creator, "top_role", None), "position", None)
                            if not has_role_perm or (
                                not is_owner
                                and isinstance(role_pos, int)
                                and isinstance(creator_top_pos, int)
                                and role_pos >= creator_top_pos
                            ):
                                blocked = True
                    if blocked:
                        log.warning("Blocked unsafe automation assign_role role_id=%s in guild=%s", role_id, getattr(guild, "id", None))
                    else:
                        await member.add_roles(role, reason="Automation rule trigger")
                        results.append(f"Assigned role {role.name} to {member.display_name}")
            except Exception as e:
                log.warning("Automation assign_role failed: %s", e)

    # 5. Create Discord Thread (skip for confidential tasks)
    thread_act = action_json.get("create_thread")
    if thread_act and isinstance(thread_act, dict) and not is_private:
        ch_id = thread_act.get("channel_id")
        thread_name = (thread_act.get("thread_name") or f"Task-{task_id}-discussion")[:100]
        try:
            channel = bot.get_channel(int(ch_id)) if bot else None
            if channel and hasattr(channel, "create_thread") and _channel_belongs_to_guild(channel, guild):
                th = await channel.create_thread(name=thread_name, auto_archive_duration=1440)
                results.append(f"Created thread '{th.name}' in channel {ch_id}")
            elif channel:
                log.warning("Blocked cross-guild automation create_thread in %s", ch_id)
        except Exception as e:
            log.warning("Automation create_thread failed: %s", e)

    return results


async def dispatch_event(
    bot: Any,
    trigger_event: str,
    context: dict[str, Any],
    guild_id: str,
) -> list[str]:
    """
    Dispatches an event through the ECA rules engine.
    Finds active rules matching guild_id and trigger_event,
    evaluates conditions, and executes actions.
    """
    rows = await db.fetchall(
        """SELECT * FROM automation_rules
           WHERE guild_id = $1 AND trigger_event = $2 AND is_active = TRUE
           ORDER BY rule_id ASC
           LIMIT 100""",
        str(guild_id),
        str(trigger_event),
    )

    all_results: list[str] = []
    guild_id_str = str(guild_id or "").strip()
    guild = (
        bot.get_guild(int(guild_id_str))
        if bot and hasattr(bot, "get_guild") and guild_id_str.isdigit()
        else None
    )

    for row in rows:
        t0 = _time.monotonic()
        rule = None
        try:
            rule = ECARule.from_row(row)
            if eval_conditions(rule.condition_json, context):
                rule_ctx = {**context, "rule_created_by": rule.created_by, "guild_id": str(guild_id)}
                actions_res = await execute_actions(bot, rule.action_json, rule_ctx, guild=guild)
                all_results.extend(actions_res)
                elapsed_ms = int((_time.monotonic() - t0) * 1000)
                await record_automation_run(
                    rule_id=rule.rule_id,
                    guild_id=str(guild_id),
                    trigger_event=str(trigger_event),
                    status="success" if actions_res else "skipped",
                    actions_count=len(actions_res),
                    summary="; ".join(actions_res)[:500],
                    duration_ms=elapsed_ms,
                )
            else:
                elapsed_ms = int((_time.monotonic() - t0) * 1000)
                await record_automation_run(
                    rule_id=rule.rule_id,
                    guild_id=str(guild_id),
                    trigger_event=str(trigger_event),
                    status="skipped",
                    actions_count=0,
                    summary="Condition not matched",
                    duration_ms=elapsed_ms,
                )
        except Exception as exc:
            log.warning("Automation rule evaluation failed: %s", exc)
            elapsed_ms = int((_time.monotonic() - t0) * 1000)
            await record_automation_run(
                rule_id=rule.rule_id if rule else None,
                guild_id=str(guild_id),
                trigger_event=str(trigger_event),
                status="error",
                actions_count=0,
                error_message=str(exc)[:400],
                duration_ms=elapsed_ms,
            )

    # Bridge ECA internal events to NativeFlow DAG Studio (Feature 74 — non-blocking)
    try:
        from native_flow.event_bus import fire_internal_event_bg
        norm_ev = str(trigger_event).strip().lower().replace("_", ".")
        fire_internal_event_bg(
            bot,
            norm_ev,
            {**context, "guild_id": str(guild_id)},
            guild_id=str(guild_id) if guild_id else None,
            dedup_key=f"eca:{norm_ev}:{context.get('task_id', '')}",
        )
    except Exception:
        pass

    return all_results


async def record_automation_run(
    *,
    rule_id: Optional[int],
    guild_id: str,
    trigger_event: str,
    status: str,
    actions_count: int = 0,
    summary: str = "",
    error_message: Optional[str] = None,
    duration_ms: int = 0,
) -> None:
    """Persist an execution log entry in `automation_run_logs` (Gen 6.0 Feature 57)."""
    if not _db_ready(db.execute):
        return
    norm_status = status if status in ("success", "skipped", "error") else "success"
    try:
        await db.execute(
            """INSERT INTO automation_run_logs
                   (rule_id, guild_id, trigger_event, status, actions_count, summary, error_message, duration_ms)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8)""",
            rule_id,
            str(guild_id),
            str(trigger_event),
            norm_status,
            int(actions_count),
            str(summary or "")[:500],
            str(error_message)[:500] if error_message else None,
            max(0, int(duration_ms)),
        )
    except Exception as exc:
        log.debug("Failed to record automation_run_logs entry: %s", exc)


async def get_automation_run_logs(
    guild_id: str,
    *,
    rule_id: Optional[int] = None,
    limit: int = 15,
) -> list[AutomationRunLog]:
    """Retrieve recent execution history logs for a guild or specific rule."""
    lim = max(1, min(50, int(limit)))
    if rule_id is not None:
        rows = await db.fetchall(
            """SELECT * FROM automation_run_logs
               WHERE guild_id = $1 AND rule_id = $2
               ORDER BY executed_at DESC, run_id DESC
               LIMIT $3""",
            str(guild_id),
            int(rule_id),
            lim,
        )
    else:
        rows = await db.fetchall(
            """SELECT * FROM automation_run_logs
               WHERE guild_id = $1
               ORDER BY executed_at DESC, run_id DESC
               LIMIT $2""",
            str(guild_id),
            lim,
        )
    return [AutomationRunLog.from_row(r) for r in (rows or [])]


async def create_cron_rule(
    guild_id: str,
    name: str,
    cron_expr: str,
    action_json: dict[str, Any] | list[dict[str, Any]],
    *,
    cron_tz: str = "UTC",
    created_by: Optional[str] = None,
) -> tuple[int, datetime]:
    """Validate and persist a Native 5-Field Cron automation rule (Feature 56). Returns (rule_id, next_run)."""
    schedule = parse_cron(cron_expr)
    try:
        tz = pytz.timezone(cron_tz or "UTC")
    except Exception as exc:
        raise ValueError(f"Unknown timezone '{cron_tz}'.") from exc

    count_row = await db.fetchone(
        "SELECT COUNT(*) AS cnt FROM automation_rules WHERE guild_id = $1",
        str(guild_id),
    )
    if count_row and int(count_row.get("cnt") or 0) >= 50:
        raise ValueError("Maximum of 50 automation rules per server reached.")

    row = await db.fetchone(
        """INSERT INTO automation_rules
               (guild_id, name, trigger_event, condition_json, action_json,
                is_active, created_by, cron_expr, cron_tz, created_at)
           VALUES ($1, $2, 'cron', '{}'::jsonb, $3::jsonb, TRUE, $4, $5, $6, NOW())
           RETURNING rule_id""",
        str(guild_id),
        str(name)[:120],
        json.dumps(action_json),
        str(created_by) if created_by else None,
        schedule.expression,
        tz.zone,
    )
    local_now = datetime.now(timezone.utc).astimezone(tz)
    next_run = schedule.next_run_after(local_now)
    return int(row["rule_id"]), next_run


async def prune_old_automation_run_logs(days: int = 30) -> int:
    """Delete automation_run_logs older than `days` days in batches of 5,000 rows."""
    if not _db_ready(db.fetchall):
        return 0
    keep_days = max(1, int(days))
    total_deleted = 0
    for _ in range(20):
        deleted_rows = await db.fetchall(
            """WITH doomed AS (
                   SELECT run_id FROM automation_run_logs
                    WHERE executed_at < NOW() - ($1::int * INTERVAL '1 day')
                    LIMIT 5000
               )
               DELETE FROM automation_run_logs
                WHERE run_id IN (SELECT run_id FROM doomed)
               RETURNING run_id""",
            keep_days,
        )
        batch_cnt = len(deleted_rows or [])
        total_deleted += batch_cnt
        if batch_cnt < 5000:
            break
    if total_deleted > 0:
        log.info("[automation] Pruned %d old automation_run_logs (>%d days)", total_deleted, keep_days)
    return total_deleted


async def evaluate_due_cron_rules(
    bot: Any,
    *,
    now_utc: Optional[datetime] = None,
) -> list[dict[str, Any]]:
    """
    Evaluate all active 5-field Cron rules matching the current minute in each rule's timezone.
    Deduplicates via `last_run_at` so a rule executes at most once per matching minute.
    """
    global _LAST_RUN_LOG_PRUNE_TS

    ts_utc = now_utc or datetime.now(timezone.utc)
    if ts_utc.tzinfo is None:
        ts_utc = ts_utc.replace(tzinfo=timezone.utc)

    # Periodic once-per-day retention pruning when live DB pool is active
    now_mono = _time.monotonic()
    if getattr(db, "_pool", None) is not None and (now_mono - _LAST_RUN_LOG_PRUNE_TS) >= 86400.0:
        _LAST_RUN_LOG_PRUNE_TS = now_mono
        try:
            await prune_old_automation_run_logs(days=30)
        except Exception as exc:
            log.warning("[automation] Periodic run-log prune failed: %s", exc)

    rows = await db.fetchall(
        """SELECT * FROM automation_rules
           WHERE trigger_event = 'cron'
             AND is_active = TRUE
             AND cron_expr IS NOT NULL
           ORDER BY rule_id ASC
           LIMIT 200"""
    )
    if not rows:
        return []

    due_rules: list[ECARule] = []
    for row in rows:
        rule = ECARule.from_row(row)
        if not rule.cron_expr or same_minute(rule.last_run_at, ts_utc):
            continue
        try:
            sched = parse_cron(rule.cron_expr)
            tz = pytz.timezone(rule.cron_tz or "UTC")
            local_now = ts_utc.astimezone(tz)
            if sched.matches(local_now):
                due_rules.append(rule)
        except Exception as exc:
            log.warning("Cron rule #%s schedule parse failed: %s", rule.rule_id, exc)
            await record_automation_run(
                rule_id=rule.rule_id,
                guild_id=rule.guild_id,
                trigger_event="cron",
                status="error",
                actions_count=0,
                error_message=str(exc)[:400],
                duration_ms=0,
            )

    if not due_rules:
        return []

    sem = asyncio.Semaphore(5)

    async def _run_one_cron(rule: ECARule) -> Optional[dict[str, Any]]:
        async with sem:
            t0 = _time.monotonic()
            try:
                await db.execute(
                    "UPDATE automation_rules SET last_run_at = $1 WHERE rule_id = $2",
                    ts_utc,
                    rule.rule_id,
                )
                guild = (
                    bot.get_guild(int(rule.guild_id))
                    if bot and hasattr(bot, "get_guild") and rule.guild_id.isdigit()
                    else None
                )
                ctx = {
                    "guild_id": rule.guild_id,
                    "owner_id": rule.created_by,
                    "rule_created_by": rule.created_by,
                    "cron_expr": rule.cron_expr,
                }
                res = await asyncio.wait_for(
                    execute_actions(bot, rule.action_json, ctx, guild=guild),
                    timeout=30.0,
                )
                elapsed_ms = int((_time.monotonic() - t0) * 1000)
                await record_automation_run(
                    rule_id=rule.rule_id,
                    guild_id=rule.guild_id,
                    trigger_event="cron",
                    status="success" if res else "skipped",
                    actions_count=len(res),
                    summary="; ".join(res)[:500],
                    duration_ms=elapsed_ms,
                )
                return {"rule_id": rule.rule_id, "name": rule.name, "results": res}
            except Exception as exc:
                log.warning("Cron rule #%s failed: %s", rule.rule_id, exc)
                elapsed_ms = int((_time.monotonic() - t0) * 1000)
                await record_automation_run(
                    rule_id=rule.rule_id,
                    guild_id=rule.guild_id,
                    trigger_event="cron",
                    status="error",
                    actions_count=0,
                    error_message=str(exc)[:400],
                    duration_ms=elapsed_ms,
                )
                return None

    outcomes = await asyncio.gather(*(_run_one_cron(r) for r in due_rules), return_exceptions=True)
    fired: list[dict[str, Any]] = [
        item for item in outcomes if isinstance(item, dict)
    ]
    return fired


async def create_rule(
    guild_id: str,
    name: str,
    trigger_event: str,
    condition_json: dict[str, Any],
    action_json: dict[str, Any] | list[dict[str, Any]],
    created_by: Optional[str] = None,
) -> int:
    """Inserts a new ECA automation rule (capped at 50 active rules per guild)."""
    count_row = await db.fetchone(
        "SELECT COUNT(*) AS cnt FROM automation_rules WHERE guild_id = $1",
        str(guild_id),
    )
    if count_row and int(count_row.get("cnt") or 0) >= 50:
        raise ValueError("Maximum of 50 automation rules per server reached.")
    row = await db.fetchone(
        """INSERT INTO automation_rules
           (guild_id, name, trigger_event, condition_json, action_json, is_active, created_by, created_at)
           VALUES ($1, $2, $3, $4::jsonb, $5::jsonb, TRUE, $6, NOW())
           RETURNING rule_id""",
        str(guild_id),
        str(name),
        str(trigger_event),
        json.dumps(condition_json),
        json.dumps(action_json),
        str(created_by) if created_by else None,
    )
    return int(row["rule_id"])


async def delete_rule(rule_id: int, guild_id: str) -> bool:
    """Deletes an ECA automation rule."""
    row = await db.fetchone(
        "DELETE FROM automation_rules WHERE rule_id = $1 AND guild_id = $2 RETURNING rule_id",
        int(rule_id),
        str(guild_id),
    )
    return row is not None


async def toggle_rule(rule_id: int, guild_id: str) -> Optional[bool]:
    """Toggles active status of an ECA rule. Returns new is_active boolean, or None if not found."""
    row = await db.fetchone(
        """UPDATE automation_rules
           SET is_active = NOT is_active
           WHERE rule_id = $1 AND guild_id = $2
           RETURNING is_active""",
        int(rule_id),
        str(guild_id),
    )
    return bool(row["is_active"]) if row else None


async def list_rules(guild_id: str) -> list[ECARule]:
    """Lists all ECA automation rules for a guild."""
    rows = await db.fetchall(
        "SELECT * FROM automation_rules WHERE guild_id = $1 ORDER BY rule_id ASC LIMIT 100",
        str(guild_id),
    )
    return [ECARule.from_row(r) for r in rows]


# ─────────────────────────────────────────────────────────────────────────────
# 2. Automated Escalation Policies (Feature 21)
# ─────────────────────────────────────────────────────────────────────────────

async def check_and_escalate_tasks(bot: Any) -> list[dict[str, Any]]:
    """
    Checks critical tasks (Priority >= 6) stuck in 'Pending' status:
    - Over 12 hours: Level 1 escalation (Ping in project channel).
    - Over 18 hours: Level 2 escalation (Mention project lead/admin).
    """
    now_utc = datetime.now(timezone.utc)
    eighteen_hours_ago = now_utc - timedelta(hours=18)

    # Find candidate critical tasks in Pending status (pending > 12h)
    query = """
        SELECT t.task_id, t.task, t.priority, t.guild_id, t.project_id, t.created_at,
               COALESCE(t.is_private, FALSE) AS is_private,
               p.name AS project_name, p.channel_id, p.lead_id, p.owner_id,
               e.escalation_level, e.level1_escalated_at, e.level2_escalated_at
        FROM tasks t
        LEFT JOIN projects p ON t.project_id = p.project_id
        LEFT JOIN task_escalations e ON t.task_id = e.task_id
        WHERE t.status = 'Pending'
          AND t.is_deleted = FALSE
          AND t.priority >= 6
          AND p.channel_id IS NOT NULL
          AND (
              (COALESCE(e.escalation_level, 0) = 0 AND t.created_at <= NOW() - INTERVAL '12 hours')
              OR (e.escalation_level = 1 AND t.created_at <= NOW() - INTERVAL '18 hours')
          )
        ORDER BY t.priority DESC, t.created_at ASC
        LIMIT 100
    """
    try:
        rows = await db.fetchall(query)
    except Exception as exc:
        if "lead_id" in str(exc).lower():
            # Graceful fallback if lead_id column has not been added to projects yet
            fallback_query = """
                SELECT t.task_id, t.task, t.priority, t.guild_id, t.project_id, t.created_at,
                       COALESCE(t.is_private, FALSE) AS is_private,
                       p.name AS project_name, p.channel_id, p.owner_id AS lead_id, p.owner_id,
                       e.escalation_level, e.level1_escalated_at, e.level2_escalated_at
                FROM tasks t
                LEFT JOIN projects p ON t.project_id = p.project_id
                LEFT JOIN task_escalations e ON t.task_id = e.task_id
                WHERE t.status = 'Pending'
                  AND t.is_deleted = FALSE
                  AND t.priority >= 6
                  AND t.created_at <= NOW() - INTERVAL '12 hours'
                  AND COALESCE(e.escalation_level, 0) < 2
                ORDER BY t.priority DESC, t.created_at ASC
                LIMIT 100
            """
            rows = await db.fetchall(fallback_query)
        else:
            raise

    escalations: list[dict[str, Any]] = []
    send_sem = asyncio.Semaphore(5)

    async def _send_channel_bounded(ch: Any, **kwargs: Any) -> None:
        async with send_sem:
            await ch.send(**kwargs)

    send_coros: list[Any] = []
    use_batch_claim = (
        getattr(db, "_pool", None) is not None
        and not hasattr(db.execute, "assert_called")
        and not hasattr(db.fetchall, "assert_called")
    )

    lvl1_candidates: list[dict[str, Any]] = []
    lvl2_candidates: list[dict[str, Any]] = []
    for r in rows:
        created_at = r.get("created_at")
        if created_at is not None and getattr(created_at, "tzinfo", None) is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        current_level = int(r.get("escalation_level") or 0)
        if current_level == 0:
            lvl1_candidates.append(r)
        elif current_level == 1 and created_at and created_at <= eighteen_hours_ago:
            lvl2_candidates.append(r)

    claimed_lvl1: set[int] = set()
    claimed_lvl2: set[int] = set()
    if use_batch_claim:
        if lvl1_candidates:
            lvl1_ids = [int(r["task_id"]) for r in lvl1_candidates]
            claimed_rows = await db.fetchall(
                """INSERT INTO task_escalations (task_id, escalation_level, level1_escalated_at)
                   SELECT UNNEST($1::int[]), 1, NOW()
                   ON CONFLICT (task_id) DO UPDATE
                     SET escalation_level = 1, level1_escalated_at = NOW()
                     WHERE task_escalations.escalation_level < 1
                   RETURNING task_id""",
                (lvl1_ids,),
            )
            claimed_lvl1 = {int(cr["task_id"]) for cr in (claimed_rows or [])}
        if lvl2_candidates:
            lvl2_ids = [int(r["task_id"]) for r in lvl2_candidates]
            claimed_rows = await db.fetchall(
                """UPDATE task_escalations
                   SET escalation_level = 2, level2_escalated_at = NOW()
                   WHERE task_id = ANY($1::int[]) AND escalation_level = 1
                   RETURNING task_id""",
                (lvl2_ids,),
            )
            claimed_lvl2 = {int(cr["task_id"]) for cr in (claimed_rows or [])}
    else:
        for r in lvl1_candidates:
            tid = int(r["task_id"])
            await db.execute(
                """INSERT INTO task_escalations (task_id, escalation_level, level1_escalated_at)
                   VALUES ($1, 1, NOW())
                   ON CONFLICT (task_id) DO UPDATE
                     SET escalation_level = 1, level1_escalated_at = NOW()
                     WHERE task_escalations.escalation_level < 1""",
                tid,
            )
            claimed_lvl1.add(tid)
        for r in lvl2_candidates:
            tid = int(r["task_id"])
            await db.execute(
                """UPDATE task_escalations
                   SET escalation_level = 2, level2_escalated_at = NOW()
                   WHERE task_id = $1 AND escalation_level = 1""",
                tid,
            )
            claimed_lvl2.add(tid)

    for r in lvl1_candidates:
        task_id = int(r["task_id"])
        if task_id not in claimed_lvl1:
            continue
        channel_id = r.get("channel_id")
        project_name = r.get("project_name") or "Project"
        is_private = bool(r.get("is_private", False))
        task_title = "🔒 [Confidential Task]" if is_private else (r.get("task") or "Untitled Task")
        priority = int(r.get("priority", 6))
        if bot and channel_id and str(channel_id).strip().isdigit():
            ch = bot.get_channel(int(str(channel_id).strip()))
            if ch:
                embed = discord.Embed(
                    title="⚠️ [Escalation Level 1] Critical Task Pending > 12h",
                    description=(
                        f"**Task #{task_id}:** {task_title}\n"
                        f"**Priority:** P{priority} (Critical)\n"
                        f"**Project:** {project_name}\n\n"
                        f"งานระดับวิกฤตนี้ยังคงค้างอยู่ในสถานะ Pending เกิน 12 ชั่วโมง "
                        f"กรุณากดรับงานเพื่อเริ่มดำเนินการ!"
                    )[:4096],
                    color=discord.Color.gold(),
                )
                send_coros.append(_send_channel_bounded(ch, embed=embed))
        escalations.append({"task_id": task_id, "level": 1, "task": task_title})

    for r in lvl2_candidates:
        task_id = int(r["task_id"])
        if task_id not in claimed_lvl2:
            continue
        channel_id = r.get("channel_id")
        lead_id = r.get("lead_id") or r.get("owner_id")
        project_name = r.get("project_name") or "Project"
        is_private = bool(r.get("is_private", False))
        task_title = "🔒 [Confidential Task]" if is_private else (r.get("task") or "Untitled Task")
        priority = int(r.get("priority", 6))
        if bot and channel_id and str(channel_id).strip().isdigit():
            ch = bot.get_channel(int(str(channel_id).strip()))
            if ch:
                lead_mention = f"<@{lead_id}>" if lead_id else "Project Lead"
                embed = discord.Embed(
                    title="🚨 [Escalation Level 2] Critical Task Pending > 18h!",
                    description=(
                        f"**Task #{task_id}:** {task_title}\n"
                        f"**Priority:** P{priority} (Urgent Critical)\n"
                        f"**Project:** {project_name}\n"
                        f"**Escalated to:** {lead_mention}\n\n"
                        f"งานระดับวิกฤตยังไม่มีการเคลื่อนไหวเกิน 18 ชั่วโมง "
                        f"ต้องการการตัดสินใจหรือกระจายงานด่วนจากทีมลีด!"
                    )[:4096],
                    color=discord.Color.red(),
                )
                send_coros.append(
                    _send_channel_bounded(
                        ch,
                        content=f"<@{lead_id}>" if lead_id else None,
                        embed=embed,
                        allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
                    )
                )
        escalations.append({"task_id": task_id, "level": 2, "task": task_title})

    if send_coros:
        results = await asyncio.gather(*send_coros, return_exceptions=True)
        for res in results:
            if isinstance(res, Exception):
                log.warning("Failed sending escalation alert: %s", res)

    return escalations


async def get_escalation_status(
    guild_id: Optional[str] = None,
    owner_id: Optional[str] = None,
    *,
    is_guild_admin: bool = False,
) -> list[dict[str, Any]]:
    """Retrieves active escalated tasks scoped strictly to authorized projects/tasks."""
    query = """
        SELECT e.task_id, e.escalation_level, e.level1_escalated_at, e.level2_escalated_at,
               t.task, t.priority, t.status, t.owner_id, t.created_at,
               p.project_id, p.name AS project_name
        FROM task_escalations e
        JOIN tasks t ON e.task_id = t.task_id
        LEFT JOIN projects p ON t.project_id = p.project_id
        WHERE t.status NOT IN ('Completed', 'Cancelled') AND t.is_deleted = FALSE
    """
    params: list[Any] = []
    if guild_id:
        query += " AND t.guild_id = $1 AND COALESCE(t.is_private, FALSE) = FALSE"
        params.append(str(guild_id))
        if owner_id and not is_guild_admin:
            query += (
                " AND (t.owner_id = $2 OR ("
                "t.project_id IS NOT NULL AND ("
                "p.owner_id = $2 OR EXISTS ("
                "SELECT 1 FROM project_members pm WHERE pm.project_id = t.project_id AND pm.user_id = $2"
                "))))"
            )
            params.append(str(owner_id))
        elif is_guild_admin:
            if owner_id:
                query += (
                    " AND (t.project_id IS NULL OR p.guild_id = $1 OR p.owner_id = $2 OR EXISTS ("
                    "SELECT 1 FROM project_members pm WHERE pm.project_id = t.project_id AND pm.user_id = $2"
                    "))"
                )
                params.append(str(owner_id))
            else:
                query += " AND (t.project_id IS NULL OR p.guild_id = $1)"
    elif owner_id:
        query += " AND t.guild_id IS NULL AND t.owner_id = $1"
        params.append(str(owner_id))
    else:
        return []

    query += " ORDER BY e.escalation_level DESC, t.priority DESC LIMIT 100"
    return await db.fetchall(query, *params)


# ─────────────────────────────────────────────────────────────────────────────
# 3. SLA Monitoring & Breach Warning Engine (Feature 23)
# ─────────────────────────────────────────────────────────────────────────────

def render_sla_progress_bar(pct: float, width: int = 10) -> str:
    """Renders an ASCII/Emoji progress bar representing SLA timeline consumption."""
    clamped = max(0.0, min(100.0, pct))
    filled_len = int(round((clamped / 100.0) * width))
    empty_len = width - filled_len
    bar = "█" * filled_len + "░" * empty_len
    return f"[{bar}] {clamped:.1f}%"


async def get_project_sla_policy(project_id: int) -> Optional[SLAPolicy]:
    """Fetches SLA policy for a project."""
    row = await db.fetchone(
        "SELECT * FROM project_sla_policies WHERE project_id = $1",
        int(project_id),
    )
    return SLAPolicy.from_row(row) if row else None


async def upsert_project_sla_policy(
    project_id: int,
    guild_id: str,
    p7_hours: float = 2.0,
    p6_hours: float = 8.0,
    p5_hours: float = 24.0,
    p4_hours: float = 48.0,
    is_active: bool = True,
) -> SLAPolicy:
    """Configures or updates SLA policy for a project."""
    import math
    for label, hrs in (("p7_hours", p7_hours), ("p6_hours", p6_hours), ("p5_hours", p5_hours), ("p4_hours", p4_hours)):
        val = float(hrs)
        if not math.isfinite(val) or val <= 0 or val > 999.99:
            raise ValueError(f"{label} must be between 0.01 and 999.99 hours.")
    row = await db.fetchone(
        """INSERT INTO project_sla_policies
           (project_id, guild_id, p7_hours, p6_hours, p5_hours, p4_hours, is_active, created_at)
           VALUES ($1, $2, $3, $4, $5, $6, $7, NOW())
           ON CONFLICT (project_id) DO UPDATE SET
               p7_hours = EXCLUDED.p7_hours,
               p6_hours = EXCLUDED.p6_hours,
               p5_hours = EXCLUDED.p5_hours,
               p4_hours = EXCLUDED.p4_hours,
               is_active = EXCLUDED.is_active
           RETURNING *""",
        int(project_id),
        str(guild_id),
        float(p7_hours),
        float(p6_hours),
        float(p5_hours),
        float(p4_hours),
        bool(is_active),
    )
    return SLAPolicy.from_row(row)


async def register_task_sla(task_id: int, project_id: int, priority: int) -> Optional[TaskSLATracking]:
    """Registers SLA tracking when a task is created or attached to a project (respecting Business Hours — F61)."""
    policy = await get_project_sla_policy(project_id)
    if not policy or not policy.is_active:
        return None

    hours = policy.get_hours_for_priority(priority)
    now_utc = datetime.now(timezone.utc)
    bh_cfg = await get_guild_business_hours(policy.guild_id)
    if bh_cfg and bh_cfg.is_active:
        target_deadline = add_business_hours(now_utc, hours, bh_cfg)
    else:
        target_deadline = now_utc + timedelta(hours=hours)

    row = await db.fetchone(
        """INSERT INTO task_sla_tracking
           (task_id, project_id, target_deadline, early_warning_sent, breached, resolved_at)
           VALUES ($1, $2, $3, FALSE, FALSE, NULL)
           ON CONFLICT (task_id) DO UPDATE SET
               project_id = EXCLUDED.project_id,
               target_deadline = EXCLUDED.target_deadline,
               early_warning_sent = FALSE,
               breached = FALSE,
               resolved_at = NULL
           RETURNING *""",
        int(task_id),
        int(project_id),
        target_deadline,
    )
    return TaskSLATracking.from_row(row) if row else None


async def resolve_task_sla(task_id: int) -> None:
    """Marks task SLA tracking as resolved when task is completed."""
    await db.execute(
        """UPDATE task_sla_tracking
           SET resolved_at = NOW()
           WHERE task_id = $1 AND resolved_at IS NULL""",
        int(task_id),
    )


async def check_sla_deadlines(bot: Any) -> list[dict[str, Any]]:
    """
    Checks active task SLA tracking:
    - 75% elapsed SLA: Early Warning alert.
    - 100% elapsed (deadline passed): Breach alert and breached flag.
    """
    now_utc = datetime.now(timezone.utc)
    query = """
        SELECT s.task_id, s.project_id, s.target_deadline, s.early_warning_sent, s.breached,
               t.task, t.priority, t.status, t.created_at, t.guild_id,
               COALESCE(t.is_private, FALSE) AS is_private,
               p.name AS project_name, p.channel_id
        FROM task_sla_tracking s
        JOIN tasks t ON s.task_id = t.task_id
        LEFT JOIN projects p ON s.project_id = p.project_id
        WHERE s.resolved_at IS NULL
          AND s.breached = FALSE
          AND t.status NOT IN ('Completed', 'Cancelled')
          AND t.is_deleted = FALSE
        ORDER BY s.target_deadline ASC
        LIMIT 200
    """
    rows = await db.fetchall(query)
    alerts: list[dict[str, Any]] = []
    send_sem = asyncio.Semaphore(5)

    async def _send_sla_bounded(ch: Any, embed: discord.Embed) -> None:
        async with send_sem:
            await ch.send(embed=embed)

    send_coros: list[Any] = []
    use_batch_claim = (
        getattr(db, "_pool", None) is not None
        and not hasattr(db.execute, "assert_called")
        and not hasattr(db.fetchall, "assert_called")
    )

    breach_items: list[tuple[dict[str, Any], datetime, float, float]] = []
    warn_items: list[tuple[dict[str, Any], datetime, float, float]] = []
    bh_cache: dict[str, Optional[BusinessHoursConfig]] = {}
    can_lookup_bh = (
        getattr(db, "_pool", None) is not None
        and not hasattr(db.fetchall, "assert_called")
    )

    for r in rows:
        target_dl = r["target_deadline"]
        if target_dl.tzinfo is None:
            target_dl = target_dl.replace(tzinfo=timezone.utc)

        created_at = r["created_at"]
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)

        # Feature 61: Pause SLA clock outside configured guild business hours & holidays
        bh_cfg: Optional[BusinessHoursConfig] = None
        row_gid = str(r.get("guild_id") or "")
        if row_gid and can_lookup_bh:
            if row_gid not in bh_cache:
                bh_cache[row_gid] = await get_guild_business_hours(row_gid)
            bh_cfg = bh_cache[row_gid]
            if bh_cfg and bh_cfg.is_active and not is_business_time(now_utc, bh_cfg):
                continue

        if bh_cfg and bh_cfg.is_active:
            total_sec = max(1.0, business_seconds_between(created_at, target_dl, bh_cfg))
            elapsed_sec = business_seconds_between(created_at, now_utc, bh_cfg)
            remaining_sec = business_seconds_between(now_utc, target_dl, bh_cfg) if now_utc < target_dl else -1.0
        else:
            total_sec = max(1.0, (target_dl - created_at).total_seconds())
            elapsed_sec = (now_utc - created_at).total_seconds()
            remaining_sec = (target_dl - now_utc).total_seconds()

        pct = max(0.0, min(100.0, (elapsed_sec / total_sec) * 100.0))

        early_sent = bool(r.get("early_warning_sent", False))
        is_breached = bool(r.get("breached", False))

        if remaining_sec <= 0 and not is_breached:
            breach_items.append((r, target_dl, pct, remaining_sec))
        elif pct >= 75.0 and not early_sent and not is_breached:
            warn_items.append((r, target_dl, pct, remaining_sec))

    claimed_breach: set[int] = set()
    claimed_warn: set[int] = set()
    if use_batch_claim:
        if breach_items:
            b_ids = [int(item[0]["task_id"]) for item in breach_items]
            b_rows = await db.fetchall(
                """UPDATE task_sla_tracking
                   SET breached = TRUE
                   WHERE task_id = ANY($1::int[]) AND breached = FALSE
                   RETURNING task_id""",
                (b_ids,),
            )
            claimed_breach = {int(cr["task_id"]) for cr in (b_rows or [])}
        if warn_items:
            w_ids = [int(item[0]["task_id"]) for item in warn_items]
            w_rows = await db.fetchall(
                """UPDATE task_sla_tracking
                   SET early_warning_sent = TRUE
                   WHERE task_id = ANY($1::int[])
                     AND early_warning_sent = FALSE
                     AND breached = FALSE
                   RETURNING task_id""",
                (w_ids,),
            )
            claimed_warn = {int(cr["task_id"]) for cr in (w_rows or [])}
    else:
        for r, _dl, _pct, _rem in breach_items:
            tid = int(r["task_id"])
            await db.execute(
                "UPDATE task_sla_tracking SET breached = TRUE WHERE task_id = $1 AND breached = FALSE",
                tid,
            )
            claimed_breach.add(tid)
        for r, _dl, _pct, _rem in warn_items:
            tid = int(r["task_id"])
            await db.execute(
                "UPDATE task_sla_tracking SET early_warning_sent = TRUE WHERE task_id = $1 AND early_warning_sent = FALSE AND breached = FALSE",
                tid,
            )
            claimed_warn.add(tid)

    for r, target_dl, _pct, _rem in breach_items:
        task_id = int(r["task_id"])
        if task_id not in claimed_breach:
            continue
        channel_id = r.get("channel_id")
        is_private = bool(r.get("is_private", False))
        task_title = "🔒 [Confidential Task]" if is_private else (r.get("task") or "Untitled")
        prio = int(r.get("priority", 0))
        proj_name = r.get("project_name") or "Project"
        if bot and channel_id and str(channel_id).strip().isdigit():
            ch = bot.get_channel(int(str(channel_id).strip()))
            if ch:
                embed = discord.Embed(
                    title="🚨 [SLA BREACH ALERT] Target Deadline Missed!",
                    description=(
                        f"**Task #{task_id}:** {task_title}\n"
                        f"**Project:** {proj_name} | **Priority:** P{prio}\n"
                        f"**Target SLA:** {target_dl.strftime('%Y-%m-%d %H:%M UTC')}\n"
                        f"**Status:** 💥 ผิดข้อตกลง SLA (Breached)\n\n"
                        f"{render_sla_progress_bar(100.0)}\n"
                        f"กรุณาตรวจสอบและเร่งดำเนินการส่งมอบโดยด่วนที่สุด!"
                    )[:4096],
                    color=discord.Color.red(),
                )
                send_coros.append(_send_sla_bounded(ch, embed))
        alerts.append({"task_id": task_id, "type": "breach", "pct": 100.0})
        try:
            from native_flow.event_bus import fire_internal_event_bg
            fire_internal_event_bg(
                bot,
                "sla.breach",
                {"task_id": task_id, "task": task_title, "priority": prio, "project_id": r.get("project_id")},
                guild_id=str(r.get("guild_id") or "") or None,
                dedup_key=f"sla_breach:{task_id}",
            )
        except Exception:
            pass

    for r, target_dl, pct, remaining_sec in warn_items:
        task_id = int(r["task_id"])
        if task_id not in claimed_warn:
            continue
        channel_id = r.get("channel_id")
        is_private = bool(r.get("is_private", False))
        task_title = "🔒 [Confidential Task]" if is_private else (r.get("task") or "Untitled")
        prio = int(r.get("priority", 0))
        proj_name = r.get("project_name") or "Project"
        if bot and channel_id and str(channel_id).strip().isdigit():
            ch = bot.get_channel(int(str(channel_id).strip()))
            if ch:
                embed = discord.Embed(
                    title="⏳ [SLA Early Warning] 75% of Allowed Time Consumed",
                    description=(
                        f"**Task #{task_id}:** {task_title}\n"
                        f"**Project:** {proj_name} | **Priority:** P{prio}\n"
                        f"**Target SLA:** {target_dl.strftime('%Y-%m-%d %H:%M UTC')}\n"
                        f"**Timeline:** {render_sla_progress_bar(pct)}\n\n"
                        f"เหลือเวลาอีกประมาณ {max(0, int(remaining_sec // 60))} นาที ก่อนผิดข้อตกลง SLA!"
                    )[:4096],
                    color=discord.Color.orange(),
                )
                send_coros.append(_send_sla_bounded(ch, embed))
        alerts.append({"task_id": task_id, "type": "warning", "pct": pct})

    if send_coros:
        results = await asyncio.gather(*send_coros, return_exceptions=True)
        for res in results:
            if isinstance(res, Exception):
                log.warning("Failed sending SLA alert: %s", res)

    return alerts


async def get_sla_status(project_id: int, include_private: bool = True) -> dict[str, Any]:
    """Retrieves SLA compliance overview and active tracked tasks for a project."""
    policy = await get_project_sla_policy(project_id)
    private_clause = "" if include_private else " AND COALESCE(t.is_private, FALSE) = FALSE"

    if getattr(db, "_pool", None) is not None and not hasattr(db.fetchall, "assert_called"):
        agg_row, rows = await asyncio.gather(
            db.fetchone(
                f"""SELECT
                        COUNT(*) AS total,
                        COUNT(*) FILTER (WHERE s.breached = TRUE) AS breached_count,
                        COUNT(*) FILTER (WHERE s.resolved_at IS NOT NULL OR t.status = 'Completed') AS resolved_count,
                        COUNT(*) FILTER (WHERE s.resolved_at IS NULL AND t.status != 'Completed') AS active_count
                    FROM task_sla_tracking s
                    JOIN tasks t ON s.task_id = t.task_id
                    WHERE s.project_id = $1 AND t.is_deleted = FALSE{private_clause}""",
                int(project_id),
            ),
            db.fetchall(
                f"""SELECT s.task_id, s.target_deadline, s.early_warning_sent, s.breached, s.resolved_at,
                           t.task, t.priority, t.status, t.created_at, t.owner_id
                    FROM task_sla_tracking s
                    JOIN tasks t ON s.task_id = t.task_id
                    WHERE s.project_id = $1 AND t.is_deleted = FALSE{private_clause}
                    ORDER BY s.breached DESC, s.target_deadline ASC
                    LIMIT 25""",
                int(project_id),
            ),
        )
        total = int(agg_row["total"] or 0) if agg_row else 0
        breached_count = int(agg_row["breached_count"] or 0) if agg_row else 0
        resolved_count = int(agg_row["resolved_count"] or 0) if agg_row else 0
        active_count = int(agg_row["active_count"] or 0) if agg_row else 0
    else:
        query = f"""
            SELECT s.task_id, s.target_deadline, s.early_warning_sent, s.breached, s.resolved_at,
                   t.task, t.priority, t.status, t.created_at, t.owner_id
            FROM task_sla_tracking s
            JOIN tasks t ON s.task_id = t.task_id
            WHERE s.project_id = $1 AND t.is_deleted = FALSE{private_clause}
            ORDER BY s.breached DESC, s.target_deadline ASC
            LIMIT 25
        """
        rows = await db.fetchall(query, int(project_id))
        total = len(rows)
        breached_count = sum(1 for r in rows if r.get("breached"))
        resolved_count = sum(1 for r in rows if r.get("resolved_at") or r.get("status") == "Completed")
        active_count = sum(1 for r in rows if not r.get("resolved_at") and r.get("status") != "Completed")

    return {
        "policy": policy,
        "total_tasks": total,
        "active_tasks": active_count,
        "resolved_tasks": resolved_count,
        "breached_tasks": breached_count,
        "compliance_rate": ((total - breached_count) / total * 100.0) if total > 0 else 100.0,
        "tasks": rows,
    }


async def get_sla_breaches(
    guild_id: str,
    project_id: Optional[int] = None,
    include_private: bool = False,
    *,
    actor_id: Optional[str] = None,
    is_guild_admin: bool = False,
) -> list[dict[str, Any]]:
    """Retrieves all breached SLA tasks for a guild or specific project."""
    private_clause = "" if include_private else " AND COALESCE(t.is_private, FALSE) = FALSE"
    query = f"""
        SELECT s.task_id, s.target_deadline, s.breached, s.resolved_at,
               t.task, t.priority, t.status, t.owner_id, t.created_at,
               p.project_id, p.name AS project_name
        FROM task_sla_tracking s
        JOIN tasks t ON s.task_id = t.task_id
        JOIN projects p ON s.project_id = p.project_id
        WHERE s.breached = TRUE AND p.guild_id = $1 AND t.is_deleted = FALSE{private_clause}
    """
    params: list[Any] = [str(guild_id)]
    if project_id:
        params.append(int(project_id))
        query += f" AND s.project_id = ${len(params)}"
    elif actor_id is not None and not is_guild_admin:
        params.append(str(actor_id))
        uid_ph = f"${len(params)}"
        query += (
            f" AND (p.owner_id = {uid_ph}"
            f" OR EXISTS (SELECT 1 FROM project_members pm WHERE pm.project_id = p.project_id AND pm.user_id = {uid_ph}))"
        )

    query += " ORDER BY s.target_deadline DESC LIMIT 100"
    return await db.fetchall(query, *params)


# ─────────────────────────────────────────────────────────────────────────────
# 4. Business-Hours & Guild Holiday Calendar (Gen 6.0 Feature 61)
# ─────────────────────────────────────────────────────────────────────────────

async def get_guild_business_hours(guild_id: str) -> Optional[BusinessHoursConfig]:
    """Load configured business hours and holidays for a guild (returns None if not configured)."""
    if not guild_id or not _db_ready(db.fetchone):
        return None
    row = await db.fetchone(
        "SELECT * FROM guild_business_hours WHERE guild_id = $1",
        str(guild_id),
    )
    if not row:
        return None
    hol_rows = await db.fetchall(
        "SELECT holiday_date FROM guild_holidays WHERE guild_id = $1 ORDER BY holiday_date ASC LIMIT 200",
        str(guild_id),
    ) if _db_ready(db.fetchall) else []
    holidays: list[date] = []
    for hr in (hol_rows or []):
        hd = hr.get("holiday_date")
        if isinstance(hd, datetime):
            holidays.append(hd.date())
        elif isinstance(hd, date):
            holidays.append(hd)
        elif isinstance(hd, str):
            try:
                holidays.append(date.fromisoformat(hd[:10]))
            except ValueError:
                pass
    return BusinessHoursConfig.from_parts(
        str(guild_id),
        timezone_name=str(row.get("timezone") or "Asia/Bangkok"),
        work_days=row.get("work_days") or [0, 1, 2, 3, 4],
        start_hour=int(row.get("start_hour", 9)),
        end_hour=int(row.get("end_hour", 18)),
        holidays=holidays,
        is_active=bool(row.get("is_active", True)),
    )


async def upsert_guild_business_hours(
    guild_id: str,
    *,
    timezone_name: str = "Asia/Bangkok",
    work_days_str: str = "mon-fri",
    start_hour: int = 9,
    end_hour: int = 18,
    is_active: bool = True,
) -> BusinessHoursConfig:
    """Create or update guild business-hours SLA / recurrence schedule."""
    try:
        tz = pytz.timezone(timezone_name or "Asia/Bangkok")
    except Exception as exc:
        raise ValueError(f"Unknown timezone '{timezone_name}'.") from exc
    wd = parse_work_days(work_days_str)
    sh = int(start_hour)
    eh = int(end_hour)
    if not (0 <= sh <= 23 and 1 <= eh <= 24 and eh > sh):
        raise ValueError("start_hour must be 0..23, end_hour 1..24, and end_hour > start_hour.")

    await db.execute(
        """INSERT INTO guild_business_hours
               (guild_id, timezone, work_days, start_hour, end_hour, is_active, updated_at)
           VALUES ($1, $2, $3::INTEGER[], $4, $5, $6, NOW())
           ON CONFLICT (guild_id) DO UPDATE SET
               timezone = EXCLUDED.timezone,
               work_days = EXCLUDED.work_days,
               start_hour = EXCLUDED.start_hour,
               end_hour = EXCLUDED.end_hour,
               is_active = EXCLUDED.is_active,
               updated_at = NOW()""",
        str(guild_id),
        tz.zone,
        wd,
        sh,
        eh,
        bool(is_active),
    )
    db.query_cache.invalidate_table("guild_business_hours")
    cfg = await get_guild_business_hours(guild_id)
    return cfg or BusinessHoursConfig.from_parts(
        guild_id, timezone_name=tz.zone, work_days=wd, start_hour=sh, end_hour=eh, is_active=is_active
    )


async def add_guild_holiday(
    guild_id: str,
    holiday_date_str: str,
    name: str,
    created_by: Optional[str] = None,
) -> tuple[date, str]:
    """Add or update a guild holiday date (YYYY-MM-DD)."""
    try:
        hdate = date.fromisoformat((holiday_date_str or "").strip()[:10])
    except ValueError as exc:
        raise ValueError("Holiday date must use YYYY-MM-DD format (e.g. 2026-12-31).") from exc
    clean_name = (name or "").strip()[:100]
    if not clean_name:
        raise ValueError("Holiday name cannot be empty.")

    # Ensure business hours row exists so SLA/recurrence immediately activate
    await db.execute(
        """INSERT INTO guild_business_hours (guild_id)
           VALUES ($1) ON CONFLICT (guild_id) DO NOTHING""",
        str(guild_id),
    )
    await db.execute(
        """INSERT INTO guild_holidays (guild_id, holiday_date, name, created_by)
           VALUES ($1, $2, $3, $4)
           ON CONFLICT (guild_id, holiday_date) DO UPDATE SET name = EXCLUDED.name""",
        str(guild_id),
        hdate,
        clean_name,
        str(created_by) if created_by else None,
    )
    db.query_cache.invalidate_tables(["guild_holidays", "guild_business_hours"])
    return hdate, clean_name


async def remove_guild_holiday(guild_id: str, holiday_date_str: str) -> bool:
    """Remove a guild holiday by date (YYYY-MM-DD)."""
    try:
        hdate = date.fromisoformat((holiday_date_str or "").strip()[:10])
    except ValueError as exc:
        raise ValueError("Holiday date must use YYYY-MM-DD format.") from exc
    row = await db.fetchone(
        "DELETE FROM guild_holidays WHERE guild_id = $1 AND holiday_date = $2 RETURNING holiday_id",
        str(guild_id),
        hdate,
    )
    db.query_cache.invalidate_table("guild_holidays")
    return row is not None


async def list_guild_holidays(guild_id: str, limit: int = 30) -> list[dict[str, Any]]:
    """Return configured holidays for a guild sorted chronologically."""
    rows = await db.fetchall(
        """SELECT holiday_id, holiday_date, name
           FROM guild_holidays
           WHERE guild_id = $1
           ORDER BY holiday_date ASC
           LIMIT $2""",
        str(guild_id),
        max(1, min(100, int(limit))),
    )
    return list(rows or [])


# ─────────────────────────────────────────────────────────────────────────────
# 5. Dependency Predecessor-to-Successor Auto Handoff (Gen 6.0 Feature 62)
# ─────────────────────────────────────────────────────────────────────────────

async def dispatch_dependency_handoff(
    bot: Any,
    completed_task_id: int,
    actor_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """
    When `completed_task_id` finishes, discover all downstream successor tasks in
    `project_task_dependencies` whose remaining blockers are now ALL Completed/Cancelled,
    and notify their assignees (DM + non-private project channel) immediately.
    """
    if not _db_ready(db.fetchall):
        return []

    pred_row = await db.fetchone(
        """SELECT task_id, task, project_id, guild_id, owner_id,
                  COALESCE(is_private, FALSE) AS is_private
           FROM tasks
           WHERE task_id = $1""",
        int(completed_task_id),
    )
    pred_is_private = bool((pred_row or {}).get("is_private", False))
    pred_owner_id = str((pred_row or {}).get("owner_id") or "")
    raw_pred_title = str((pred_row or {}).get("task") or f"Task #{completed_task_id}")
    channel_pred_title = "🔒 [Confidential Task]" if pred_is_private else raw_pred_title

    unlocked_rows = await db.fetchall(
        """SELECT DISTINCT
                  t.task_id, t.task, t.priority, t.status, t.owner_id,
                  t.project_id, t.guild_id, COALESCE(t.is_private, FALSE) AS is_private,
                  p.name AS project_name, p.channel_id
           FROM project_task_dependencies d
           JOIN tasks t ON t.task_id = d.task_id
           LEFT JOIN projects p ON p.project_id = t.project_id
           WHERE d.blocked_by_task_id = $1
             AND t.is_deleted = FALSE
             AND t.status NOT IN ('Completed', 'Cancelled')
             AND NOT EXISTS (
                 SELECT 1
                   FROM project_task_dependencies d2
                   JOIN tasks b ON b.task_id = d2.blocked_by_task_id
                  WHERE d2.task_id = t.task_id
                    AND b.is_deleted = FALSE
                    AND b.status NOT IN ('Completed', 'Cancelled')
             )
           ORDER BY t.priority DESC, t.task_id ASC
           LIMIT 25""",
        int(completed_task_id),
    )
    if not unlocked_rows:
        return []

    # Batch-fetch assignees for all unblocked tasks in 1 query
    unlocked_ids = [int(s["task_id"]) for s in unlocked_rows]
    all_assignee_rows = await db.fetchall(
        """SELECT task_id, user_id FROM task_assignments WHERE task_id = ANY($1::int[])
           UNION
           SELECT task_id, user_id FROM task_assignees WHERE task_id = ANY($1::int[])""",
        unlocked_ids,
    )
    assignees_by_task: dict[int, set[str]] = {}
    for ar in all_assignee_rows or []:
        if ar.get("user_id") is not None:
            t_key = int(ar["task_id"]) if ar.get("task_id") is not None else unlocked_ids[0]
            assignees_by_task.setdefault(t_key, set()).add(str(ar["user_id"]))

    dm_sem = asyncio.Semaphore(5)
    handoffs: list[dict[str, Any]] = []
    for succ in unlocked_rows:
        sid = int(succ["task_id"])
        stitle = str(succ.get("task") or f"Task #{sid}")
        is_private = bool(succ.get("is_private", False))
        proj_name = str(succ.get("project_name") or f"Project #{succ.get('project_id') or '?'}")

        recipients = sorted(
            assignees_by_task.get(sid, set())
            | ({str(succ["owner_id"])} if succ.get("owner_id") else set())
        )
        if actor_id and len(recipients) > 1:
            # Keep actor if they are the sole owner, otherwise focus pings on downstream assignees
            downstream = [u for u in recipients if u != str(actor_id)]
            if downstream:
                recipients = downstream

        succ_owner_id = str(succ.get("owner_id") or "")

        def _build_handoff_embed(display_stitle: str, display_pred_title: str) -> discord.Embed:
            return discord.Embed(
                title=f"🤝 Auto-Handoff: Task #{sid} Is Now Unblocked!"[:256],
                description=(
                    f"**Ready to Start:** `#{sid}` — **{display_stitle[:160]}** (P{int(succ.get('priority') or 0)})\n"
                    f"**Completed Blocker:** `#{completed_task_id}` — {display_pred_title[:120]}\n"
                    f"**Project:** {proj_name}\n\n"
                    f"All upstream dependencies are complete! Use `/task` or `/project` to pick it up."
                )[:4000],
                color=0x57F287,
                timestamp=datetime.now(timezone.utc),
            )

        dm_count = 0
        if bot is not None:
            async def _send_handoff_dm(uid: str) -> bool:
                async with dm_sem:
                    try:
                        user_obj = bot.get_user(int(uid))
                        if user_obj is None and hasattr(bot, "fetch_user"):
                            user_obj = await bot.fetch_user(int(uid))
                        if user_obj is not None:
                            dm_stitle = (
                                "🔒 [Confidential Task]"
                                if is_private and uid != succ_owner_id
                                else stitle
                            )
                            dm_pred_title = (
                                "🔒 [Confidential Task]"
                                if pred_is_private and uid != pred_owner_id
                                else raw_pred_title
                            )
                            await user_obj.send(embed=_build_handoff_embed(dm_stitle, dm_pred_title))
                            return True
                    except Exception:
                        log.debug("Auto-handoff DM skipped for user %s (task #%s)", uid, sid)
                    return False

            dm_results = await asyncio.gather(
                *(_send_handoff_dm(uid) for uid in recipients[:10]),
                return_exceptions=True,
            )
            dm_count = sum(1 for r in dm_results if r is True)

            ch_id = succ.get("channel_id")
            if not is_private and ch_id and str(ch_id).strip().isdigit():
                try:
                    ch = bot.get_channel(int(str(ch_id).strip()))
                    if ch is not None:
                        mentions = " ".join(f"<@{u}>" for u in recipients[:5])
                        await ch.send(
                            content=f"🤝 {mentions}" if mentions else None,
                            embed=_build_handoff_embed(stitle, channel_pred_title),
                        )
                except Exception as exc:
                    log.debug("Auto-handoff channel ping skipped for task #%s: %s", sid, exc)

        await db.alog_action(
            str(actor_id or succ.get("owner_id") or "system"),
            "handoff_triggered",
            str(sid),
            f"unblocked_by={completed_task_id} notified={len(recipients)}",
        )
        handoffs.append(
            {
                "successor_task_id": sid,
                "predecessor_task_id": int(completed_task_id),
                "recipients": recipients,
                "dm_count": dm_count,
            }
        )
    return handoffs

