"""
collaboration/events_service.py — Discord Scheduled Events Auto-Sync Engine.
Syncs strategic milestones and critical high-priority tasks (P6/P7) to Discord Guild Scheduled Events.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Dict, List, Optional

import discord

from core.database import db

log = logging.getLogger(__name__)


def _coerce_utc_datetime(val: Any) -> Optional[datetime]:
    """Parse ISO strings or naive/aware datetimes into a UTC-aware datetime."""
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val.astimezone(timezone.utc)
    if isinstance(val, str):
        raw = val.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return None


async def get_project_synced_events(project_id: int) -> List[Dict[str, Any]]:
    """Retrieve all synced event mappings for a project ordered oldest-first so newest wins."""
    rows = await db.fetchall(
        "SELECT * FROM project_scheduled_events WHERE project_id = $1 ORDER BY synced_at ASC",
        (project_id,),
    )
    return [dict(r) for r in rows]


async def save_synced_event(
    event_id: str,
    guild_id: str,
    project_id: int,
    entity_type: str,
    entity_id: int,
) -> None:
    """Save or replace event mapping in database (keyed uniquely by entity)."""
    await db.execute(
        """
        INSERT INTO project_scheduled_events (event_id, guild_id, project_id, entity_type, entity_id, synced_at)
        VALUES ($1, $2, $3, $4, $5, NOW())
        ON CONFLICT (project_id, entity_type, entity_id) DO UPDATE SET
            event_id = EXCLUDED.event_id,
            guild_id = EXCLUDED.guild_id,
            synced_at = NOW()
        """,
        (event_id, guild_id, project_id, entity_type, entity_id),
    )
    db.query_cache.invalidate_table("project_scheduled_events")


async def sync_project_events(
    project_id: int,
    guild: discord.Guild,
) -> Dict[str, int]:
    """
    Scan project milestones and critical tasks (P6/P7) and synchronize with Discord Scheduled Events.
    Returns counts of created and updated events.
    """
    now = datetime.now(timezone.utc)
    created_count = 0
    updated_count = 0
    mutations = 0
    max_mutations = 15

    # 1. Fetch project details
    proj_row = await db.fetchone(
        "SELECT project_id, name, emoji FROM projects WHERE project_id = $1 AND guild_id = $2",
        (project_id, str(guild.id)),
    )
    if not proj_row:
        return {"created": 0, "updated": 0}

    proj_prefix = f"[{proj_row['name'][:15]}]"

    # 2. Fetch existing mappings and guild events
    synced_mappings = await get_project_synced_events(project_id)
    mapping_by_entity: Dict[tuple[str, int], str] = {
        (m["entity_type"], m["entity_id"]): m["event_id"] for m in synced_mappings
    }
    raw_events = list(getattr(guild, "scheduled_events", []) or [])
    if not raw_events and hasattr(guild, "fetch_scheduled_events"):
        try:
            raw_events = list(await guild.fetch_scheduled_events())
        except Exception:
            raw_events = []
    guild_events: Dict[str, discord.ScheduledEvent] = {
        str(ev.id): ev for ev in raw_events
    }

    # 3. Fetch Milestones
    milestone_rows = await db.fetchall(
        """
        SELECT milestone_id, title, target_date
        FROM project_milestones
        WHERE project_id = $1 AND status = 'active'
        ORDER BY target_date ASC NULLS LAST
        LIMIT 25
        """,
        (project_id,),
    )

    def _event_changed(ev: discord.ScheduledEvent, name: str, start_t: datetime, end_t: datetime, desc: str) -> bool:
        ev_start = getattr(ev, "start_time", None)
        ev_end = getattr(ev, "end_time", None)
        start_same = (
            isinstance(ev_start, datetime)
            and abs((ev_start - start_t).total_seconds()) < 60
        )
        end_same = (
            isinstance(ev_end, datetime)
            and abs((ev_end - end_t).total_seconds()) < 60
        )
        return not (
            getattr(ev, "name", None) == name
            and (getattr(ev, "description", None) or "") == (desc or "")
            and start_same
            and end_same
        )

    for m in milestone_rows:
        if mutations >= max_mutations:
            break
        mid = m["milestone_id"]
        title = m["title"]
        target_dt = _coerce_utc_datetime(m.get("target_date"))
        if target_dt is None:
            continue

        # Scheduled events must start in future (at least +2 mins)
        start_time = max(target_dt, now + timedelta(minutes=2))
        end_time = start_time + timedelta(hours=1)
        event_name = f"{proj_prefix} 🎯 {title[:75]}"
        event_desc = f"Strategic Milestone for Project #{project_id} ({proj_row['name']})"

        mapped_event_id = mapping_by_entity.get(("milestone", mid))
        existing_event = guild_events.get(mapped_event_id) if mapped_event_id else None

        if existing_event and existing_event.status == discord.EventStatus.scheduled:
            if not _event_changed(existing_event, event_name, start_time, end_time, event_desc):
                continue
            try:
                await existing_event.edit(
                    name=event_name,
                    start_time=start_time,
                    end_time=end_time,
                    description=event_desc,
                )
                updated_count += 1
                mutations += 1
            except Exception as exc:
                log.warning("Could not update scheduled event %s: %s", existing_event.id, exc)
        elif not mapped_event_id or not existing_event:
            try:
                new_ev = await guild.create_scheduled_event(
                    name=event_name,
                    start_time=start_time,
                    end_time=end_time,
                    entity_type=discord.EntityType.external,
                    privacy_level=discord.PrivacyLevel.guild_only,
                    location="To-Do List Bot Workboard",
                    description=event_desc,
                    reason=f"Auto-sync milestone #{mid} from project #{project_id}",
                )
                await save_synced_event(str(new_ev.id), str(guild.id), project_id, "milestone", mid)
                mapping_by_entity[("milestone", mid)] = str(new_ev.id)
                created_count += 1
                mutations += 1
            except Exception as exc:
                log.warning("Could not create scheduled event for milestone %s: %s", mid, exc)

    # 4. Fetch Critical Tasks (P6 / P7)
    task_rows = await db.fetchall(
        """
        SELECT task_id, task, priority, deadline
        FROM tasks
        WHERE project_id = $1 AND priority >= 6
          AND status NOT IN ('Completed', 'Cancelled')
          AND COALESCE(is_private, FALSE) = FALSE
          AND is_deleted = FALSE AND deadline IS NOT NULL
        ORDER BY deadline ASC
        LIMIT 25
        """,
        (project_id,),
    )

    for t_item in task_rows:
        if mutations >= max_mutations:
            break
        tid = t_item["task_id"]
        t_name = t_item["task"]
        prio = t_item["priority"]
        deadline = _coerce_utc_datetime(t_item.get("deadline"))
        if deadline is None:
            continue

        start_time = max(deadline, now + timedelta(minutes=2))
        end_time = start_time + timedelta(hours=1)
        event_name = f"{proj_prefix} 🔴 P{prio}: {t_name[:70]}"
        event_desc = f"Critical Deadline for Task #{tid} in Project #{project_id}"

        mapped_event_id = mapping_by_entity.get(("task", tid))
        existing_event = guild_events.get(mapped_event_id) if mapped_event_id else None

        if existing_event and existing_event.status == discord.EventStatus.scheduled:
            if not _event_changed(existing_event, event_name, start_time, end_time, event_desc):
                continue
            try:
                await existing_event.edit(
                    name=event_name,
                    start_time=start_time,
                    end_time=end_time,
                    description=event_desc,
                )
                updated_count += 1
                mutations += 1
            except Exception as exc:
                log.warning("Could not update scheduled event %s: %s", existing_event.id, exc)
        elif not mapped_event_id or not existing_event:
            try:
                new_ev = await guild.create_scheduled_event(
                    name=event_name,
                    start_time=start_time,
                    end_time=end_time,
                    entity_type=discord.EntityType.external,
                    privacy_level=discord.PrivacyLevel.guild_only,
                    location="To-Do List Bot Workboard",
                    description=event_desc,
                    reason=f"Auto-sync critical task #{tid} from project #{project_id}",
                )
                await save_synced_event(str(new_ev.id), str(guild.id), project_id, "task", tid)
                mapping_by_entity[("task", tid)] = str(new_ev.id)
                created_count += 1
                mutations += 1
            except Exception as exc:
                log.warning("Could not create scheduled event for task %s: %s", tid, exc)

    return {"created": created_count, "updated": updated_count}
