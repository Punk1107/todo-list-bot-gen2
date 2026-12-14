"""
discord_native/dnd_service.py — Timezone-Aware Quiet Hours / Do Not Disturb
(Gen 6.0 Feature 71 — /settings dnd).

Allows each user to configure local Quiet Hours (e.g. 22:00–07:30 in their IANA
timezone). Automated DM notifications arriving during Quiet Hours are deferred into
`dnd_notification_queue` and delivered as a single bundled "Quiet Hours Summary"
DM once Quiet Hours end.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import re
import time
from typing import Optional

import discord
import pytz

from core.database import db
from locales.i18n import t

log = logging.getLogger(__name__)

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_LAST_DND_PRUNE_MONO: float = 0.0
_DND_PRUNE_INTERVAL_SEC: float = 86400.0


@dataclass(frozen=True)
class DndConfig:
    user_id: str
    enabled: bool = False
    start: str = "22:00"
    end: str = "07:30"
    timezone: str = "Asia/Bangkok"
    lang: str = "th"


def parse_hhmm(raw: str) -> tuple[int, int]:
    """Validate and parse a 24-hour ``HH:MM`` string."""
    s = (raw or "").strip()
    m = _HHMM_RE.match(s)
    if not m:
        raise ValueError(f"Invalid time '{raw}'. Expected 24-hour format HH:MM (e.g. 22:00 or 07:30).")
    return int(m.group(1)), int(m.group(2))


def is_in_quiet_hours(
    *,
    enabled: bool,
    start_hhmm: str,
    end_hhmm: str,
    tz_name: str = "Asia/Bangkok",
    now_utc: Optional[datetime] = None,
) -> bool:
    """
    Determine whether ``now_utc`` falls inside the user's local Quiet Hours window.
    Supports both same-day windows (e.g. 13:00–15:00) and overnight wraparound
    windows (e.g. 22:00–07:30).
    """
    if not enabled:
        return False
    try:
        sh, sm = parse_hhmm(start_hhmm)
        eh, em = parse_hhmm(end_hhmm)
    except ValueError:
        return False

    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    if start_min == end_min:
        return False

    utc_dt = now_utc or datetime.now(timezone.utc)
    if utc_dt.tzinfo is None:
        utc_dt = utc_dt.replace(tzinfo=timezone.utc)
    try:
        local_tz = pytz.timezone(tz_name or "Asia/Bangkok")
    except Exception:
        local_tz = pytz.utc
    local_dt = utc_dt.astimezone(local_tz)
    cur_min = local_dt.hour * 60 + local_dt.minute

    if start_min < end_min:
        return start_min <= cur_min < end_min
    # Overnight wraparound (e.g., 22:00 -> 07:30)
    return cur_min >= start_min or cur_min < end_min


async def get_user_dnd_config(user_id: str) -> DndConfig:
    uid = str(user_id)
    row = await db.afetchone(
        """SELECT COALESCE(dnd_enabled, FALSE) AS dnd_enabled,
                  COALESCE(dnd_start, '22:00') AS dnd_start,
                  COALESCE(dnd_end, '07:30') AS dnd_end,
                  COALESCE(timezone, 'Asia/Bangkok') AS timezone,
                  COALESCE(lang, 'th') AS lang
           FROM users WHERE user_id=$1""",
        (uid,),
    )
    if not row:
        return DndConfig(user_id=uid)
    return DndConfig(
        user_id=uid,
        enabled=bool(row.get("dnd_enabled")),
        start=str(row.get("dnd_start") or "22:00"),
        end=str(row.get("dnd_end") or "07:30"),
        timezone=str(row.get("timezone") or "Asia/Bangkok"),
        lang=str(row.get("lang") or "th"),
    )


async def set_user_dnd_config(
    user_id: str,
    *,
    enabled: Optional[bool] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> DndConfig:
    """Update a user's Quiet Hours settings in PostgreSQL."""
    uid = str(user_id)
    cur = await get_user_dnd_config(uid)
    new_enabled = cur.enabled if enabled is None else bool(enabled)
    new_start = cur.start
    new_end = cur.end

    if start is not None:
        sh, sm = parse_hhmm(start)
        new_start = f"{sh:02d}:{sm:02d}"
    if end is not None:
        eh, em = parse_hhmm(end)
        new_end = f"{eh:02d}:{em:02d}"

    await db.aexecute(
        """UPDATE users
           SET dnd_enabled=$1, dnd_start=$2, dnd_end=$3
           WHERE user_id=$4""",
        (new_enabled, new_start, new_end, uid),
    )
    db.user_cache.invalidate(uid)
    db.query_cache.invalidate_table("users")
    return DndConfig(
        user_id=uid,
        enabled=new_enabled,
        start=new_start,
        end=new_end,
        timezone=cur.timezone,
        lang=cur.lang,
    )


async def get_pending_queue_count(user_id: str) -> int:
    row = await db.afetchone(
        "SELECT COUNT(*) AS c FROM dnd_notification_queue WHERE user_id=$1 AND delivered_at IS NULL",
        (str(user_id),),
    )
    return int(row["c"]) if row else 0


async def queue_dnd_notification(
    user_id: str,
    title: str,
    body: str,
    *,
    category: str = "general",
    task_id: Optional[int] = None,
) -> int:
    """Store a deferred notification in `dnd_notification_queue` for later Quiet Summary delivery."""
    row = await db.afetchone(
        """INSERT INTO dnd_notification_queue (user_id, category, title, body, task_id)
           VALUES ($1, $2, $3, $4, $5)
           RETURNING queue_id""",
        (
            str(user_id),
            (category or "general")[:40],
            (title or "Notification")[:180],
            (body or "")[:600],
            int(task_id) if task_id is not None else None,
        ),
    )
    db.query_cache.invalidate_table("dnd_notification_queue")
    return int(row["queue_id"]) if row else 0


async def deliver_or_queue_dm(
    bot: Optional[discord.Client],
    user_id: str,
    *,
    title: str,
    body: str,
    category: str = "general",
    task_id: Optional[int] = None,
    content: Optional[str] = None,
    embed: Optional[discord.Embed] = None,
    view: Optional[discord.ui.View] = None,
    user_obj: Optional[discord.abc.Messageable] = None,
    now_utc: Optional[datetime] = None,
) -> str:
    """
    Centralized Quiet-Hours-aware DM gateway.
    Returns:
      - ``"queued"``  if the user is inside Quiet Hours (stored in `dnd_notification_queue`)
      - ``"sent"``    if delivered immediately via Discord DM
      - ``"blocked"`` if the user has DMs closed / user not found
      - ``"failed"``  on transient error
    """
    uid = str(user_id).strip()
    try:
        cfg = await get_user_dnd_config(uid)
        if is_in_quiet_hours(
            enabled=cfg.enabled,
            start_hhmm=cfg.start,
            end_hhmm=cfg.end,
            tz_name=cfg.timezone,
            now_utc=now_utc,
        ):
            await queue_dnd_notification(
                uid, title, body, category=category, task_id=task_id
            )
            log.debug("DND active for uid=%s (%s-%s %s): queued %s", uid, cfg.start, cfg.end, cfg.timezone, category)
            return "queued"
    except Exception as exc:
        log.debug("DND check failed for uid=%s (proceeding with direct DM): %s", uid, exc)

    target = user_obj
    if target is None and bot is not None and uid.isdigit():
        uid_int = int(uid)
        target = bot.get_user(uid_int)
        if target is None:
            try:
                target = await bot.fetch_user(uid_int)
            except (discord.NotFound, discord.Forbidden):
                return "blocked"
            except Exception as exc:
                log.debug("deliver_or_queue_dm fetch_user failed uid=%s: %s", uid, exc)
                return "failed"

    if target is None:
        return "blocked"

    try:
        send_kwargs: dict = {}
        if content:
            send_kwargs["content"] = content
        if embed is not None:
            send_kwargs["embed"] = embed
        if view is not None:
            send_kwargs["view"] = view
        if not send_kwargs:
            send_kwargs["content"] = f"**{title}**\n{body}"[:2000]
        await target.send(**send_kwargs)
        return "sent"
    except (discord.Forbidden, discord.NotFound):
        return "blocked"
    except Exception as exc:
        log.warning("deliver_or_queue_dm send failed uid=%s: %s", uid, exc)
        return "failed"


def build_quiet_summary_embed(
    items: list[dict],
    *,
    lang: str = "th",
    tz_name: str = "Asia/Bangkok",
    window_label: str = "22:00–07:30",
) -> discord.Embed:
    """Build a single consolidated Quiet Hours Summary embed for queued notifications."""
    cat_icons = {
        "deadline_dm": "⏰",
        "reminder": "🔔",
        "mention": "💬",
        "retrospective": "📊",
        "general": "📌",
    }
    try:
        local_tz = pytz.timezone(tz_name or "Asia/Bangkok")
    except Exception:
        local_tz = pytz.utc

    lines: list[str] = []
    for item in items[:20]:
        icon = cat_icons.get(str(item.get("category") or "general"), "📌")
        ts_str = ""
        created = item.get("created_at")
        if isinstance(created, datetime):
            c_dt = created if created.tzinfo else created.replace(tzinfo=timezone.utc)
            ts_str = f"`{c_dt.astimezone(local_tz).strftime('%H:%M')}` "
        title_txt = str(item.get("title") or "").strip()[:80]
        body_txt = str(item.get("body") or "").strip().replace("\n", " ")[:120]
        tid_suffix = f" (`#{item['task_id']}`)" if item.get("task_id") else ""
        lines.append(f"{icon} {ts_str}**{title_txt}**{tid_suffix}\n   ╰ {body_txt}")

    if len(items) > 20:
        lines.append(f"… +{len(items) - 20} more notification(s)")

    embed = discord.Embed(
        title=t("dnd_summary_title", lang)[:256],
        description=(
            f"{t('dnd_summary_desc', lang, count=len(items), window=window_label)}\n\n"
            + "\n".join(lines)
        )[:4096],
        color=0x5865F2,
    )
    embed.set_footer(text=t("footer_text", lang))
    return embed


async def _maybe_prune_old_delivered_dnd() -> None:
    """Daily 30-day retention prune for delivered dnd_notification_queue rows."""
    if getattr(db, "_pool", None) is None:
        return
    global _LAST_DND_PRUNE_MONO
    now_mono = time.monotonic()
    if _LAST_DND_PRUNE_MONO == 0.0 or (now_mono - _LAST_DND_PRUNE_MONO) >= _DND_PRUNE_INTERVAL_SEC:
        _LAST_DND_PRUNE_MONO = now_mono
        try:
            await db.aexecute(
                """DELETE FROM dnd_notification_queue
                   WHERE delivered_at IS NOT NULL
                     AND delivered_at < NOW() - INTERVAL '30 days'""",
                (),
            )
        except Exception as exc:
            log.debug("dnd_notification_queue daily prune skipped: %s", exc)


async def flush_due_dnd_summaries(
    bot: discord.Client,
    *,
    now_utc: Optional[datetime] = None,
    limit_users: int = 200,
) -> int:
    """
    Deliver consolidated Quiet Summary DMs to users who have queued items and
    have now exited their Quiet Hours window. Returns count of summaries delivered.
    """
    now = now_utc or datetime.now(timezone.utc)
    user_rows = await db.afetchall(
        """SELECT DISTINCT q.user_id,
                  COALESCE(u.dnd_enabled, FALSE) AS dnd_enabled,
                  COALESCE(u.dnd_start, '22:00') AS dnd_start,
                  COALESCE(u.dnd_end, '07:30') AS dnd_end,
                  COALESCE(u.timezone, 'Asia/Bangkok') AS timezone,
                  COALESCE(u.lang, 'th') AS lang
           FROM dnd_notification_queue q
           LEFT JOIN users u ON u.user_id = q.user_id
           WHERE q.delivered_at IS NULL
           LIMIT $1""",
        (int(limit_users),),
    )
    if not user_rows:
        await _maybe_prune_old_delivered_dnd()
        return 0

    ready_users: list[dict] = []
    for urow in user_rows:
        tz_name = str(urow.get("timezone") or "Asia/Bangkok")
        start_s = str(urow.get("dnd_start") or "22:00")
        end_s = str(urow.get("dnd_end") or "07:30")
        enabled = bool(urow.get("dnd_enabled"))

        # Wait until user exits Quiet Hours (or disables DND)
        if is_in_quiet_hours(
            enabled=enabled,
            start_hhmm=start_s,
            end_hhmm=end_s,
            tz_name=tz_name,
            now_utc=now,
        ):
            continue
        ready_users.append(dict(urow))

    if not ready_users:
        await _maybe_prune_old_delivered_dnd()
        return 0

    ready_ids = [str(u["user_id"]) for u in ready_users]
    all_items = await db.afetchall(
        """SELECT queue_id, user_id, category, title, body, task_id, created_at
           FROM dnd_notification_queue
           WHERE user_id = ANY($1::text[]) AND delivered_at IS NULL
           ORDER BY user_id ASC, created_at ASC""",
        (ready_ids,),
    )

    items_by_user: dict[str, list[dict]] = {}
    fallback_uid = ready_ids[0] if len(ready_ids) == 1 else None
    for raw_it in all_items or []:
        it = dict(raw_it)
        it_uid = str(it["user_id"]) if it.get("user_id") is not None else fallback_uid
        if it_uid is None:
            continue
        bucket = items_by_user.setdefault(it_uid, [])
        if len(bucket) < 50:
            bucket.append(it)

    sem = asyncio.Semaphore(5)

    async def _deliver_one(urow: dict) -> tuple[bool, list[int]]:
        uid = str(urow["user_id"])
        items = items_by_user.get(uid)
        if not items:
            return False, []
        queue_ids = [int(it["queue_id"]) for it in items]
        tz_name = str(urow.get("timezone") or "Asia/Bangkok")
        start_s = str(urow.get("dnd_start") or "22:00")
        end_s = str(urow.get("dnd_end") or "07:30")
        lang = str(urow.get("lang") or "th")
        embed = build_quiet_summary_embed(
            items,
            lang=lang,
            tz_name=tz_name,
            window_label=f"{start_s}–{end_s}",
        )

        sent_ok = False
        mark_done = False
        async with sem:
            if uid.isdigit():
                uid_int = int(uid)
                user_obj = bot.get_user(uid_int)
                if user_obj is None:
                    try:
                        user_obj = await bot.fetch_user(uid_int)
                    except (discord.NotFound, discord.Forbidden):
                        mark_done = True
                    except Exception as exc:
                        log.debug("dnd_flush fetch_user failed uid=%s: %s", uid, exc)
                if user_obj is not None:
                    try:
                        await user_obj.send(embed=embed)
                        sent_ok = True
                        mark_done = True
                    except (discord.Forbidden, discord.NotFound):
                        mark_done = True
                    except Exception as exc:
                        log.warning("dnd_flush DM failed uid=%s: %s", uid, exc)
            else:
                mark_done = True

        return sent_ok, (queue_ids if mark_done else [])

    results = await asyncio.gather(*(_deliver_one(u) for u in ready_users), return_exceptions=True)

    delivered_users = 0
    all_done_ids: list[int] = []
    for res in results:
        if isinstance(res, Exception):
            log.warning("dnd_flush user delivery error: %s", res)
            continue
        sent_ok, done_ids = res
        if sent_ok:
            delivered_users += 1
        if done_ids:
            all_done_ids.extend(done_ids)

    if all_done_ids:
        await db.aexecute(
            """UPDATE dnd_notification_queue
               SET delivered_at = NOW()
               WHERE queue_id = ANY($1::int[])""",
            (all_done_ids,),
        )
        db.query_cache.invalidate_table("dnd_notification_queue")

    await _maybe_prune_old_delivered_dnd()
    return delivered_users
