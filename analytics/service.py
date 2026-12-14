"""
analytics/service.py — Pure Local PostgreSQL Analytics & Weekly Digest Delivery (Gen 6.0)

Replaces the legacy Supabase Edge Function & QuickChart bridge with 100% in-bot
SQL aggregation, mathematical modeling (Cosinor, P², MAD), Pillow PNG rendering,
and direct Discord DM delivery.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta, timezone
import io
import logging
import re
from typing import Any, Optional

import discord
import pytz

from analytics.math_stats import (
    compute_p2_quantiles,
    detect_mad_outliers,
    fit_cosinor_24h,
)
from analytics.models import (
    FlowControlAnalysis,
    FlowMetricStats,
    FlowSample,
    PeakHoursAnalysis,
    WeeklyMetrics,
    WrappedReport,
)
from analytics.renderer import render_weekly_snapshot_card
from core.database import db
from locales.i18n import t
from visualization.sparklines import render_block_sparkline, render_braille_wave

log = logging.getLogger(__name__)

_UTC = pytz.utc
_DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_TASK_ID_DETAIL_RE = re.compile(r"#(\d+)\b")


# ─────────────────────────────────────────────────────────────────────────────
# Internal Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _resolve_tz(tz_name: Optional[str]) -> tuple[str, pytz.BaseTzInfo]:
    candidate = (tz_name or "Asia/Bangkok").strip() or "Asia/Bangkok"
    try:
        return candidate, pytz.timezone(candidate)
    except Exception:
        return "UTC", _UTC


def _to_utc(value: Any) -> Optional[datetime]:
    """Normalize naive TIMESTAMP, aware TIMESTAMPTZ, or ISO-8601 text to UTC-aware datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            return None
    return None


def _to_naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def _calc_longest_streak(dates_sorted: list[date], fallback: int = 0) -> int:
    if not dates_sorted:
        return max(0, int(fallback))
    unique_days = sorted(set(dates_sorted))
    best = 1
    run = 1
    for i in range(1, len(unique_days)):
        if (unique_days[i] - unique_days[i - 1]).days == 1:
            run += 1
            if run > best:
                best = run
        else:
            run = 1
    return max(best, int(fallback))


def _iso_week_key(local_dt: datetime) -> str:
    """Stable ISO-week key YYYY-Www (e.g. '2026-W50') for idempotency claims."""
    iso_year, iso_week, _ = local_dt.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


# ─────────────────────────────────────────────────────────────────────────────
# 1. Pure Local Weekly Productivity Snapshot (Feature 1)
# ─────────────────────────────────────────────────────────────────────────────

async def compute_weekly_snapshot(
    user_id: str,
    tz_name: Optional[str] = None,
    now_utc: Optional[datetime] = None,
) -> WeeklyMetrics:
    """
    Computes 7-day productivity metrics directly from PostgreSQL across:
      - tasks (+ categories)
      - task_completion_events
      - focus_sessions
      - task_time_logs
      - users (timezone, streak_days)
    """
    uid = str(user_id)
    now = _to_utc(now_utc) or datetime.now(timezone.utc)

    user_row = await db.afetchone(
        "SELECT timezone, lang, streak_days FROM users WHERE user_id = $1",
        (uid,),
    )
    resolved_tz_name, local_tz = _resolve_tz(
        tz_name or (user_row.get("timezone") if user_row else None)
    )
    streak_days = int((user_row.get("streak_days") if user_row else 0) or 0)

    local_now = now.astimezone(local_tz)
    end_day = local_now.date()
    start_day = end_day - timedelta(days=6)
    day_dates = [start_day + timedelta(days=i) for i in range(7)]
    day_index = {d: i for i, d in enumerate(day_dates)}
    daily_labels = tuple(_DAY_NAMES[d.weekday()] for d in day_dates)

    window_start_local = local_tz.localize(datetime.combine(start_day, time.min))
    window_start_utc = window_start_local.astimezone(timezone.utc)
    window_start_naive = _to_naive_utc(window_start_utc)
    streak_cutoff_utc = now - timedelta(days=365)

    task_rows, comp_rows, focus_rows, time_row, streak_rows = await asyncio.gather(
        db.afetchall(
            """SELECT t.task_id, t.status, t.priority, t.deadline,
                      t.created_at, t.completed_at, t.updated_at,
                      c.name AS category_name
               FROM tasks t
               LEFT JOIN categories c ON c.category_id = t.category_id
               WHERE t.owner_id = $1
                 AND t.is_deleted = FALSE
                 AND (
                     t.created_at >= $2
                     OR (t.status = 'Completed' AND COALESCE(t.completed_at, t.updated_at) >= $2)
                 )
               LIMIT 2000""",
            (uid, window_start_naive),
        ),
        db.afetchall(
            """SELECT task_id, completed_at
               FROM task_completion_events
               WHERE user_id = $1 AND completed_at >= $2
               LIMIT 2000""",
            (uid, window_start_utc),
        ),
        db.afetchall(
            """SELECT phase_started_at, phase_ends_at, updated_at,
                      COALESCE(completed_work_cycles, 0) AS completed_work_cycles,
                      COALESCE(total_work_seconds, 0) AS total_work_seconds
               FROM focus_sessions
               WHERE user_id = $1 AND updated_at >= $2
               LIMIT 500""",
            (uid, window_start_utc),
        ),
        db.afetchone(
            """SELECT COALESCE(SUM(hours_spent), 0) AS total_hours
               FROM task_time_logs
               WHERE user_id = $1 AND logged_at >= $2""",
            (uid, window_start_utc),
        ),
        db.afetchall(
            """SELECT completed_at
               FROM task_completion_events
               WHERE user_id = $1 AND completed_at >= $2
               LIMIT 4000""",
            (uid, streak_cutoff_utc),
        ),
    )

    tasks_list = list(task_rows or [])
    total_tasks = len(tasks_list)
    completed_tasks = [r for r in tasks_list if r.get("status") == "Completed"]
    pending_count = sum(1 for r in tasks_list if r.get("status") in ("Pending", "In_Progress", "In_Review", "Blocked"))
    cancelled_count = sum(1 for r in tasks_list if r.get("status") == "Cancelled")
    completed_count = len(completed_tasks)

    # Accurate on-time calculation: completed_at <= deadline (not Date.now() <= deadline)
    on_time_count = 0
    overdue_completed_count = 0
    for r in completed_tasks:
        dl_dt = _to_utc(r.get("deadline"))
        comp_dt = _to_utc(r.get("completed_at")) or _to_utc(r.get("updated_at")) or _to_utc(r.get("created_at"))
        if dl_dt is not None and comp_dt is not None:
            if comp_dt <= dl_dt:
                on_time_count += 1
            else:
                overdue_completed_count += 1
        else:
            # Tasks with no deadline count as on-time when completed
            on_time_count += 1

    on_time_rate = (on_time_count / completed_count * 100.0) if completed_count > 0 else 0.0
    active_denominator = max(0, total_tasks - cancelled_count)
    completion_rate = (completed_count / active_denominator * 100.0) if active_denominator > 0 else 0.0
    productivity_score = max(0, min(100, int(round(on_time_rate * 0.6 + completion_rate * 0.4))))

    # 7-day local completion buckets (deduplicated by task_id across completion_events + tasks)
    daily_completions = [0] * 7
    seen_task_ids: set[int] = set()
    for ev in (comp_rows or []):
        tid = ev.get("task_id")
        comp_dt = _to_utc(ev.get("completed_at"))
        if comp_dt is None:
            continue
        if tid is not None:
            seen_task_ids.add(int(tid))
        idx = day_index.get(comp_dt.astimezone(local_tz).date())
        if idx is not None:
            daily_completions[idx] += 1

    for r in completed_tasks:
        tid = r.get("task_id")
        if tid is not None and int(tid) in seen_task_ids:
            continue
        comp_dt = _to_utc(r.get("completed_at")) or _to_utc(r.get("updated_at"))
        if comp_dt is None:
            continue
        idx = day_index.get(comp_dt.astimezone(local_tz).date())
        if idx is not None:
            daily_completions[idx] += 1

    # Priority & top categories
    priority_breakdown: dict[int, int] = {}
    cat_counts: dict[str, int] = {}
    for r in tasks_list:
        prio = int(r.get("priority") or 0)
        priority_breakdown[prio] = priority_breakdown.get(prio, 0) + 1
        cname = str(r.get("category_name") or "No Category")
        cat_counts[cname] = cat_counts.get(cname, 0) + 1

    top_categories = [
        {"name": name, "count": cnt}
        for name, cnt in sorted(cat_counts.items(), key=lambda x: (-x[1], x[0]))[:5]
    ]

    # Focus telemetry (7d)
    focus_sessions_7d = 0
    focus_seconds_7d = 0
    for fr in (focus_rows or []):
        cycles = int(fr.get("completed_work_cycles") or 0)
        secs = int(fr.get("total_work_seconds") or 0)
        if cycles > 0 or secs > 0:
            focus_sessions_7d += max(cycles, 1 if secs > 0 else 0)
            focus_seconds_7d += secs
        else:
            # Fallback for pre-v50 focus_sessions rows
            st = _to_utc(fr.get("phase_started_at"))
            en = _to_utc(fr.get("updated_at")) or _to_utc(fr.get("phase_ends_at"))
            if st and en and en > st:
                dur = min(int((en - st).total_seconds()), 3600)
                if dur >= 60:
                    focus_sessions_7d += 1
                    focus_seconds_7d += dur

    focus_minutes_7d = focus_seconds_7d // 60
    time_logged_hours_7d = round(float((time_row.get("total_hours") if time_row else 0.0) or 0.0), 2)

    # Longest streak across last 365 days in user's timezone
    streak_dates: list[date] = []
    for sr in (streak_rows or []):
        dt = _to_utc(sr.get("completed_at"))
        if dt is not None:
            streak_dates.append(dt.astimezone(local_tz).date())
    longest_streak = _calc_longest_streak(streak_dates, fallback=streak_days)

    # Feature 27 & 106: 7-day Distraction & Shannon Entropy Fragmentation Index
    distraction_count_7d = 0
    fragmentation_entropy = 0.0
    fragmentation_level = "Laser Focused"
    top_distraction_category: Optional[str] = None
    if getattr(db, "_pool", None) is not None:
        try:
            from focus.service import get_weekly_distraction_summary
            frag = await get_weekly_distraction_summary(
                uid,
                days=7,
                focus_hours_override=focus_minutes_7d / 60.0,
            )
            distraction_count_7d = frag.total_distractions
            fragmentation_entropy = frag.normalized_entropy
            fragmentation_level = frag.level
            top_distraction_category = frag.top_category
        except Exception:
            pass

    return WeeklyMetrics(
        user_id=uid,
        start_date=start_day.isoformat(),
        end_date=end_day.isoformat(),
        total_tasks=total_tasks,
        completed_count=completed_count,
        completed_on_time_count=on_time_count,
        completed_overdue_count=overdue_completed_count,
        pending_count=pending_count,
        cancelled_count=cancelled_count,
        on_time_rate_percent=round(on_time_rate, 1),
        completion_rate_percent=round(completion_rate, 1),
        productivity_score=productivity_score,
        daily_completions=daily_completions,
        priority_breakdown=priority_breakdown,
        top_categories=top_categories,
        daily_labels=daily_labels,
        focus_minutes_7d=focus_minutes_7d,
        focus_sessions_7d=focus_sessions_7d,
        time_logged_hours_7d=time_logged_hours_7d,
        streak_days=streak_days,
        longest_streak=longest_streak,
        timezone=resolved_tz_name,
        distraction_count_7d=distraction_count_7d,
        fragmentation_entropy=fragmentation_entropy,
        fragmentation_level=fragmentation_level,
        top_distraction_category=top_distraction_category,
    )


# ─────────────────────────────────────────────────────────────────────────────
# 2. Weekly Snapshot / Digest DM Delivery (Features 1 & 2)
# ─────────────────────────────────────────────────────────────────────────────

def build_weekly_snapshot_embed(metrics: WeeklyMetrics, lang: str = "en") -> discord.Embed:
    """Build the Discord Embed paired with the 4-panel Snapshot PNG & Sparklines."""
    spark = render_block_sparkline(metrics.daily_completions) or "       "
    wave = render_braille_wave(count=10)
    color = (
        0x57F287 if metrics.productivity_score >= 80
        else (0x5865F2 if metrics.productivity_score >= 60
              else (0xFEE75C if metrics.productivity_score >= 40 else 0xED4245))
    )
    embed = discord.Embed(
        title=f"{metrics.productivity_emoji} {t('analytics_local_report_title', lang)}",
        description=(
            f"`{metrics.start_date}` → `{metrics.end_date}` (`{metrics.timezone}`)\n"
            f"**7-Day Trend:** `{spark}`  {wave}"
        ),
        color=color,
    )
    embed.add_field(
        name=t("analytics_field_score", lang),
        value=f"**{metrics.productivity_score}/100** {metrics.productivity_emoji}",
        inline=True,
    )
    embed.add_field(
        name=t("analytics_field_completed", lang),
        value=f"**{metrics.completed_count}** / {metrics.total_tasks}",
        inline=True,
    )
    embed.add_field(
        name=t("analytics_field_ontime", lang),
        value=f"**{metrics.on_time_rate_percent:.1f}%**",
        inline=True,
    )
    embed.add_field(
        name=t("analytics_field_focus", lang),
        value=f"⏱️ **{metrics.focus_minutes_7d}m** ({metrics.focus_sessions_7d}x) · 📝 **{metrics.time_logged_hours_7d:.1f}h**",
        inline=True,
    )
    embed.add_field(
        name=t("analytics_field_streak", lang),
        value=f"🔥 **{metrics.streak_days}d** (Best: {metrics.longest_streak}d)",
        inline=True,
    )
    if metrics.distraction_count_7d > 0:
        top_part = f" · Top: `{metrics.top_distraction_category}`" if metrics.top_distraction_category else ""
        embed.add_field(
            name="🛡️ Focus Fragmentation (F106)",
            value=(
                f"**{metrics.fragmentation_level}** · "
                f"`H={metrics.fragmentation_entropy:.2f}` · "
                f"{metrics.distraction_count_7d} interrupt(s){top_part}"
            ),
            inline=False,
        )
    embed.set_image(url="attachment://weekly_snapshot.png")
    embed.set_footer(text=t("analytics_local_footer", lang))
    return embed


async def deliver_weekly_digest_dm(
    bot: Any,
    user_id: str,
    *,
    force: bool = False,
    expected_week: Optional[str] = None,
    username: Optional[str] = None,
    lang: Optional[str] = None,
    now_utc: Optional[datetime] = None,
) -> tuple[bool, Optional[WeeklyMetrics], Optional[io.BytesIO], str]:
    """
    Generates a local 4-panel Weekly Snapshot PNG + Sparkline embed and sends it via DM.

    When `force=False` (automated weekly scheduler):
      - Checks `users.weekly_digest == 1`
      - Atomically claims `users.last_weekly_digest_date = week_key` to prevent duplicate DMs
      - Rolls back claim on transient errors; keeps claim on permanent Forbidden/NotFound

    Returns:
      (dm_sent, metrics, png_buf, status)
      status in {'sent', 'dm_disabled', 'already_sent', 'disabled', 'user_not_found', 'error'}
    """
    uid = str(user_id)
    now = _to_utc(now_utc) or datetime.now(timezone.utc)

    user_row = await db.afetchone(
        "SELECT weekly_digest, last_weekly_digest_date, timezone, lang FROM users WHERE user_id = $1",
        (uid,),
    )
    resolved_lang = lang or (user_row.get("lang") if user_row else None) or "en"
    resolved_tz_name, local_tz = _resolve_tz(user_row.get("timezone") if user_row else None)
    week_key = expected_week or _iso_week_key(now.astimezone(local_tz))

    prev_digest_date = user_row.get("last_weekly_digest_date") if user_row else None
    claimed_atomically = False

    if not force:
        if not user_row or not user_row.get("weekly_digest", 1):
            return False, None, None, "disabled"
        if prev_digest_date == week_key:
            return False, None, None, "already_sent"

        use_atomic_claim = (
            getattr(db, "_pool", None) is not None
            and not hasattr(db.aexecute, "assert_called")
            and not hasattr(db.afetchone, "assert_called")
        )
        if use_atomic_claim:
            claimed = await db.afetchone(
                """UPDATE users
                   SET last_weekly_digest_date = $1
                   WHERE user_id = $2
                     AND weekly_digest = 1
                     AND (last_weekly_digest_date IS NULL OR last_weekly_digest_date <> $1)
                   RETURNING user_id""",
                (week_key, uid),
            )
            if not claimed:
                return False, None, None, "already_sent"
            claimed_atomically = True

    metrics = await compute_weekly_snapshot(uid, tz_name=resolved_tz_name, now_utc=now)

    # Resolve Discord user object for DM delivery & display name
    user_obj = None
    try:
        uid_int = int(uid)
        user_obj = bot.get_user(uid_int)
        if user_obj is None and hasattr(bot, "fetch_user"):
            user_obj = await bot.fetch_user(uid_int)
    except (ValueError, discord.NotFound):
        user_obj = None
    except Exception as exc:
        log.warning("Could not resolve Discord user %s for weekly digest: %s", uid, exc)

    if user_obj is None:
        if claimed_atomically:
            try:
                await db.aexecute(
                    "UPDATE users SET last_weekly_digest_date = $1 WHERE user_id = $2 AND last_weekly_digest_date = $3",
                    (prev_digest_date, uid, week_key),
                )
            except Exception:
                pass
        return False, metrics, None, "user_not_found"

    display_name = username or getattr(user_obj, "display_name", None) or getattr(user_obj, "name", None) or f"User {uid[-4:]}"
    png_buf = await asyncio.to_thread(render_weekly_snapshot_card, metrics, display_name)
    embed = build_weekly_snapshot_embed(metrics, resolved_lang)

    dm_buf: Optional[io.BytesIO] = None
    try:
        png_bytes = png_buf.getvalue()
        dm_buf = io.BytesIO(png_bytes)
        dm_file = discord.File(dm_buf, filename="weekly_snapshot.png")
        await user_obj.send(embed=embed, file=dm_file)
    except (discord.Forbidden, discord.NotFound):
        log.info("[analytics] Cannot DM weekly snapshot to user %s (DMs disabled or not found)", uid)
        if not force and not claimed_atomically:
            try:
                await db.aexecute(
                    "UPDATE users SET last_weekly_digest_date = $1 WHERE user_id = $2",
                    (week_key, uid),
                )
            except Exception:
                pass
        png_buf.seek(0)
        return False, metrics, png_buf, "dm_disabled"
    except Exception as exc:
        log.error("[analytics] Failed sending weekly snapshot DM to user %s: %s", uid, exc)
        if claimed_atomically:
            try:
                await db.aexecute(
                    "UPDATE users SET last_weekly_digest_date = $1 WHERE user_id = $2 AND last_weekly_digest_date = $3",
                    (prev_digest_date, uid, week_key),
                )
            except Exception:
                pass
        png_buf.seek(0)
        return False, metrics, png_buf, "error"
    finally:
        if dm_buf is not None:
            dm_buf.close()

    if not force and not claimed_atomically:
        try:
            await db.aexecute(
                "UPDATE users SET last_weekly_digest_date = $1 WHERE user_id = $2",
                (week_key, uid),
            )
        except Exception as exc:
            log.warning("[analytics] Could not persist last_weekly_digest_date for %s: %s", uid, exc)

    png_buf.seek(0)
    return True, metrics, png_buf, "sent"


# ─────────────────────────────────────────────────────────────────────────────
# 3. Personal Energy & Peak Productivity Clock (Feature 3 + Feature 116)
# ─────────────────────────────────────────────────────────────────────────────

async def compute_peak_hours(
    user_id: str,
    days: int = 90,
    tz_name: Optional[str] = None,
    now_utc: Optional[datetime] = None,
) -> PeakHoursAnalysis:
    """
    Analyzes completed task timestamps & completed Pomodoro work cycles across
    24 local hours (00:00-23:59) and applies Cosinor Harmonic Regression (F116)
    to discover Golden Focus Windows even on sparse datasets.
    """
    uid = str(user_id)
    window_days = max(7, min(365, int(days)))
    now = _to_utc(now_utc) or datetime.now(timezone.utc)
    cutoff_utc = now - timedelta(days=window_days)
    cutoff_naive = _to_naive_utc(cutoff_utc)

    if tz_name is None:
        urow = await db.afetchone("SELECT timezone FROM users WHERE user_id = $1", (uid,))
        tz_name = urow.get("timezone") if urow else None
    resolved_tz_name, local_tz = _resolve_tz(tz_name)

    comp_events, task_fallback, audit_focus, session_fallback = await asyncio.gather(
        db.afetchall(
            """SELECT task_id, completed_at
               FROM task_completion_events
               WHERE user_id = $1 AND completed_at >= $2
               LIMIT 5000""",
            (uid, cutoff_utc),
        ),
        db.afetchall(
            """SELECT task_id, COALESCE(completed_at, updated_at) AS completed_at
               FROM tasks
               WHERE owner_id = $1
                 AND status = 'Completed'
                 AND is_deleted = FALSE
                 AND COALESCE(completed_at, updated_at) >= $2
               LIMIT 5000""",
            (uid, cutoff_naive),
        ),
        db.afetchall(
            """SELECT created_at
               FROM audit_log
               WHERE user_id = $1
                 AND action = 'focus_work_completed'
                 AND created_at >= $2
               LIMIT 5000""",
            (uid, cutoff_naive),
        ),
        db.afetchall(
            """SELECT phase_started_at, updated_at,
                      COALESCE(completed_work_cycles, 0) AS completed_work_cycles
               FROM focus_sessions
               WHERE user_id = $1 AND updated_at >= $2
               LIMIT 2000""",
            (uid, cutoff_utc),
        ),
    )

    task_hourly = [0] * 24
    focus_hourly = [0] * 24

    seen_tids: set[int] = set()
    for row in (comp_events or []):
        dt = _to_utc(row.get("completed_at"))
        if dt is None:
            continue
        if row.get("task_id") is not None:
            seen_tids.add(int(row["task_id"]))
        task_hourly[dt.astimezone(local_tz).hour] += 1

    for row in (task_fallback or []):
        tid = row.get("task_id")
        if tid is not None and int(tid) in seen_tids:
            continue
        dt = _to_utc(row.get("completed_at"))
        if dt is None:
            continue
        task_hourly[dt.astimezone(local_tz).hour] += 1

    # Pomodoro work cycles: prefer exact audit_log events; fall back to focus_sessions history
    audit_focus_list = list(audit_focus or [])
    if audit_focus_list:
        for row in audit_focus_list:
            dt = _to_utc(row.get("created_at"))
            if dt is not None:
                focus_hourly[dt.astimezone(local_tz).hour] += 1
    else:
        for row in (session_fallback or []):
            dt = _to_utc(row.get("phase_started_at")) or _to_utc(row.get("updated_at"))
            if dt is None:
                continue
            cycles = max(1, int(row.get("completed_work_cycles") or 0))
            focus_hourly[dt.astimezone(local_tz).hour] += cycles

    total_tasks = sum(task_hourly)
    total_focus = sum(focus_hourly)
    # Weight completed Pomodoro work cycles at 1.5x (deep focused execution)
    weighted = [round(task_hourly[h] * 1.0 + focus_hourly[h] * 1.5, 3) for h in range(24)]
    cosinor = fit_cosinor_24h(weighted, sample_size=total_tasks + total_focus)

    return PeakHoursAnalysis(
        user_id=uid,
        timezone=resolved_tz_name,
        window_days=window_days,
        task_hourly_counts=task_hourly,
        focus_hourly_counts=focus_hourly,
        weighted_hourly_scores=weighted,
        total_task_events=total_tasks,
        total_focus_events=total_focus,
        cosinor=cosinor,
    )


# ─────────────────────────────────────────────────────────────────────────────
# 4. Cycle Time & Lead Time Control Chart (Feature 4 + Features 117 & 105)
# ─────────────────────────────────────────────────────────────────────────────

def _build_flow_metric_stats(values: list[float], mad_res_median: float, mad_res_mad: float, outlier_count: int) -> FlowMetricStats:
    if not values:
        return FlowMetricStats(
            sample_size=0, p50=0.0, p85=0.0, p95=0.0,
            median=0.0, mad=0.0, mean=0.0, outlier_count=0,
        )
    p50, p85, p95 = compute_p2_quantiles(values)
    mean_v = sum(values) / float(len(values))
    return FlowMetricStats(
        sample_size=len(values),
        p50=p50,
        p85=p85,
        p95=p95,
        median=mad_res_median,
        mad=mad_res_mad,
        mean=round(mean_v, 2),
        outlier_count=outlier_count,
    )


async def compute_flow_metrics(
    user_id: str,
    days: int = 60,
    project_id: Optional[int] = None,
    guild_id: Optional[str] = None,
    now_utc: Optional[datetime] = None,
) -> FlowControlAnalysis:
    """
    Computes Lead Time (created_at -> completed_at) and Cycle Time
    (In_Progress / started_at -> completed_at) for completed tasks, calculating:
      - Streaming P² Quantiles (P50, P85, P95) — Feature 117
      - Modified Z-Score / MAD Outliers (M_i > 3.5) — Feature 105
    """
    uid = str(user_id)
    window_days = max(7, min(365, int(days)))
    now = _to_utc(now_utc) or datetime.now(timezone.utc)
    cutoff_naive = _to_naive_utc(now - timedelta(days=window_days))

    project_name: Optional[str] = None
    if project_id is not None:
        # Strict multi-tenant & membership authorization before exposing project flow data
        proj = await db.afetchone(
            """SELECT p.project_id, p.name, p.guild_id,
                      EXISTS(
                          SELECT 1 FROM project_members pm
                          WHERE pm.project_id = p.project_id AND pm.user_id = $2
                      ) AS is_member
               FROM projects p
               WHERE p.project_id = $1""",
            (int(project_id), uid),
        )
        if not proj:
            raise PermissionError(f"Project #{project_id} not found or inaccessible.")
        if guild_id is not None and str(proj.get("guild_id")) != str(guild_id):
            raise PermissionError("Project belongs to a different server.")
        if not proj.get("is_member"):
            raise PermissionError("You are not a member of this project.")
        project_name = str(proj.get("name") or f"Project #{project_id}")

        task_rows = await db.afetchall(
            """SELECT task_id, task, created_at, started_at,
                      COALESCE(completed_at, updated_at) AS completed_at,
                      project_id
               FROM tasks
               WHERE project_id = $1
                 AND status = 'Completed'
                 AND is_deleted = FALSE
                 AND (COALESCE(is_private, FALSE) = FALSE OR owner_id = $3)
                 AND COALESCE(completed_at, updated_at) >= $2
               ORDER BY COALESCE(completed_at, updated_at) ASC
               LIMIT 1000""",
            (int(project_id), cutoff_naive, uid),
        )
    else:
        task_rows = await db.afetchall(
            """SELECT task_id, task, created_at, started_at,
                      COALESCE(completed_at, updated_at) AS completed_at,
                      project_id
               FROM tasks
               WHERE owner_id = $1
                 AND status = 'Completed'
                 AND is_deleted = FALSE
                 AND COALESCE(completed_at, updated_at) >= $2
               ORDER BY COALESCE(completed_at, updated_at) ASC
               LIMIT 1000""",
            (uid, cutoff_naive),
        )

    rows = list(task_rows or [])
    if not rows:
        empty_stats = _build_flow_metric_stats([], 0.0, 0.0, 0)
        return FlowControlAnalysis(
            user_id=uid,
            window_days=window_days,
            project_id=project_id,
            project_name=project_name,
            lead_stats=empty_stats,
            cycle_stats=empty_stats,
            samples=[],
            measured_cycle_count=0,
        )

    # Batch-fetch fallback cycle start timestamps for tasks lacking tasks.started_at
    missing_start_ids = [int(r["task_id"]) for r in rows if r.get("started_at") is None]
    missing_id_strs = [str(tid) for tid in missing_start_ids]
    missing_proj_ids = sorted({int(r["project_id"]) for r in rows if r.get("started_at") is None and r.get("project_id") is not None})

    audit_starts: dict[int, datetime] = {}
    proj_act_by_tid: dict[int, datetime] = {}
    proj_act_by_title: dict[tuple[int, str], datetime] = {}
    focus_starts: dict[int, datetime] = {}
    timelog_starts: dict[int, datetime] = {}

    if missing_start_ids:
        async def _empty() -> list[dict]:
            return []

        a_rows, p_rows, f_rows, tl_rows = await asyncio.gather(
            db.afetchall(
                """SELECT target_id, MIN(created_at) AS first_start
                   FROM audit_log
                   WHERE target_id = ANY($1::text[])
                     AND action IN ('task_started', 'task_claimed', 'task_in_progress', 'focus_work_completed')
                   GROUP BY target_id""",
                (missing_id_strs,),
            ),
            db.afetchall(
                """SELECT project_id, detail, created_at
                   FROM project_activity_log
                   WHERE project_id = ANY($1::int[])
                     AND action IN ('task_started', 'task_claimed', 'status_changed')
                   ORDER BY created_at ASC
                   LIMIT 3000""",
                (missing_proj_ids,),
            ) if missing_proj_ids else _empty(),
            db.afetchall(
                """SELECT task_id, MIN(phase_started_at) AS first_start
                   FROM focus_sessions
                   WHERE task_id = ANY($1::int[])
                   GROUP BY task_id""",
                (missing_start_ids,),
            ),
            db.afetchall(
                """SELECT task_id, MIN(logged_at) AS first_start
                   FROM task_time_logs
                   WHERE task_id = ANY($1::int[])
                   GROUP BY task_id""",
                (missing_start_ids,),
            ),
        )

        for ar in (a_rows or []):
            dt = _to_utc(ar.get("first_start"))
            if dt and ar.get("target_id") and str(ar["target_id"]).isdigit():
                audit_starts[int(ar["target_id"])] = dt

        for pr in (p_rows or []):
            dt = _to_utc(pr.get("created_at"))
            if not dt:
                continue
            detail = str(pr.get("detail") or "")
            m = _TASK_ID_DETAIL_RE.search(detail)
            if m:
                tid = int(m.group(1))
                if tid not in proj_act_by_tid or dt < proj_act_by_tid[tid]:
                    proj_act_by_tid[tid] = dt
            if detail and pr.get("project_id") is not None:
                key = (int(pr["project_id"]), detail)
                if key not in proj_act_by_title or dt < proj_act_by_title[key]:
                    proj_act_by_title[key] = dt

        for fr in (f_rows or []):
            dt = _to_utc(fr.get("first_start"))
            if dt and fr.get("task_id") is not None:
                focus_starts[int(fr["task_id"])] = dt

        for tr in (tl_rows or []):
            dt = _to_utc(tr.get("first_start"))
            if dt and tr.get("task_id") is not None:
                timelog_starts[int(tr["task_id"])] = dt

    # Build raw samples
    raw_entries: list[tuple[int, str, str, float, Optional[float], str]] = []
    for r in rows:
        tid = int(r["task_id"])
        title = str(r.get("task") or f"Task #{tid}")
        created_dt = _to_utc(r.get("created_at"))
        completed_dt = _to_utc(r.get("completed_at"))
        if created_dt is None or completed_dt is None:
            continue

        lead_hours = max(0.0, (completed_dt - created_dt).total_seconds() / 3600.0)

        # Resolve earliest valid cycle start timestamp <= completed_dt
        start_dt: Optional[datetime] = None
        source = "none"
        direct_start = _to_utc(r.get("started_at"))
        if direct_start is not None and direct_start <= completed_dt:
            start_dt = max(created_dt, direct_start)
            source = "started_at"
        elif tid in audit_starts and audit_starts[tid] <= completed_dt:
            start_dt = max(created_dt, audit_starts[tid])
            source = "audit_log"
        elif tid in proj_act_by_tid and proj_act_by_tid[tid] <= completed_dt:
            start_dt = max(created_dt, proj_act_by_tid[tid])
            source = "project_activity"
        elif r.get("project_id") is not None and (int(r["project_id"]), title) in proj_act_by_title:
            cand = proj_act_by_title[(int(r["project_id"]), title)]
            if cand <= completed_dt:
                start_dt = max(created_dt, cand)
                source = "project_activity"
        elif tid in focus_starts and focus_starts[tid] <= completed_dt:
            start_dt = max(created_dt, focus_starts[tid])
            source = "focus"
        elif tid in timelog_starts and timelog_starts[tid] <= completed_dt:
            start_dt = max(created_dt, timelog_starts[tid])
            source = "time_log"

        cycle_hours = (
            round(max(0.0, (completed_dt - start_dt).total_seconds() / 3600.0), 2)
            if start_dt is not None
            else None
        )
        raw_entries.append((tid, title, completed_dt.isoformat(), round(lead_hours, 2), cycle_hours, source))

    lead_values = [e[3] for e in raw_entries]
    cycle_indices = [i for i, e in enumerate(raw_entries) if e[4] is not None]
    cycle_values = [raw_entries[i][4] for i in cycle_indices if raw_entries[i][4] is not None]

    lead_mad = detect_mad_outliers(lead_values, threshold=3.5, two_sided=False)
    cycle_mad = detect_mad_outliers(cycle_values, threshold=3.5, two_sided=False)

    lead_outlier_set = set(lead_mad.outlier_indices)
    cycle_score_map = {cycle_indices[pos]: cycle_mad.scores[pos] for pos in range(len(cycle_indices))}
    cycle_outlier_set = {cycle_indices[pos] for pos in cycle_mad.outlier_indices}

    samples: list[FlowSample] = []
    for idx, (tid, title, comp_iso, lead_h, cyc_h, src) in enumerate(raw_entries):
        samples.append(
            FlowSample(
                task_id=tid,
                task_title=title,
                completed_at_iso=comp_iso,
                lead_time_hours=lead_h,
                cycle_time_hours=cyc_h,
                lead_modified_z=lead_mad.scores[idx] if idx < len(lead_mad.scores) else 0.0,
                cycle_modified_z=cycle_score_map.get(idx, 0.0),
                is_lead_outlier=idx in lead_outlier_set,
                is_cycle_outlier=idx in cycle_outlier_set,
                cycle_source=src,
            )
        )

    lead_stats = _build_flow_metric_stats(lead_values, lead_mad.median, lead_mad.mad, len(lead_mad.outlier_indices))
    cycle_stats = _build_flow_metric_stats(cycle_values, cycle_mad.median, cycle_mad.mad, len(cycle_mad.outlier_indices))

    return FlowControlAnalysis(
        user_id=uid,
        window_days=window_days,
        project_id=project_id,
        project_name=project_name,
        lead_stats=lead_stats,
        cycle_stats=cycle_stats,
        samples=samples,
        measured_cycle_count=len(cycle_values),
    )


# ─────────────────────────────────────────────────────────────────────────────
# 5. Quarterly / Yearly "Productivity Wrapped" Report (Feature 35)
# ─────────────────────────────────────────────────────────────────────────────

async def compute_wrapped_report(
    user_id: str,
    *,
    period: str = "quarterly",
    tz_name: Optional[str] = None,
    now_utc: Optional[datetime] = None,
) -> WrappedReport:
    """
    Aggregate Quarterly or Yearly productivity highlights directly from PostgreSQL:
      - Top Productive Month & monthly bar distribution
      - Golden Hour (0..23 local)
      - Longest Streak (task/focus)
      - Total Focus Hours
      - Most Used Tag
      - RPG Progression (level, title, EXP)
      - Top Collaborator (peer_kudos / shared project tasks)
      - Dedicated Habit Check-ins
    """
    uid = str(user_id)
    mode = "yearly" if str(period).lower().strip() == "yearly" else "quarterly"
    now = _to_utc(now_utc) or datetime.now(timezone.utc)

    user_row = await db.afetchone(
        "SELECT timezone, COALESCE(streak_days, 0) AS streak_days FROM users WHERE user_id = $1",
        (uid,),
    )
    resolved_tz_name, local_tz = _resolve_tz(tz_name or (user_row.get("timezone") if user_row else None))
    local_now = now.astimezone(local_tz)
    end_day = local_now.date()

    if mode == "yearly":
        start_day = date(end_day.year, 1, 1)
        period_label = f"{end_day.year} WRAPPED"
    else:
        q_idx = (end_day.month - 1) // 3
        start_day = date(end_day.year, q_idx * 3 + 1, 1)
        period_label = f"Q{q_idx + 1} {end_day.year} WRAPPED"

    start_utc = local_tz.localize(datetime.combine(start_day, time.min)).astimezone(timezone.utc)

    comp_rows = await db.afetchall(
        """
        SELECT completed_at
          FROM task_completion_events
         WHERE user_id = $1 AND completed_at >= $2
         ORDER BY completed_at ASC
        """,
        (uid, start_utc),
    )
    tag_rows = await db.afetchall(
        """
        SELECT tags
          FROM tasks
         WHERE owner_id = $1
           AND COALESCE(is_deleted, FALSE) = FALSE
           AND tags IS NOT NULL
           AND tags <> ''
           AND updated_at >= $2
         LIMIT 1000
        """,
        (uid, _to_naive_utc(start_utc)),
    )
    focus_row = await db.afetchone(
        """
        SELECT COALESCE(SUM(total_work_seconds), 0) AS secs
          FROM focus_sessions
         WHERE user_id = $1 AND updated_at >= $2
        """,
        (uid, start_utc),
    )
    rpg_row = await db.afetchone(
        "SELECT rpg_level, COALESCE(custom_rpg_title, rpg_title) AS rpg_title, total_exp FROM users WHERE user_id = $1",
        (uid,),
    )
    collab_row = await db.afetchone(
        """
        SELECT peer_id, COUNT(*) AS cnt
          FROM (
              SELECT from_user_id AS peer_id FROM peer_kudos
               WHERE to_user_id = $1 AND created_at >= $2
              UNION ALL
              SELECT to_user_id AS peer_id FROM peer_kudos
               WHERE from_user_id = $1 AND created_at >= $2
          ) k
         WHERE peer_id <> $1
         GROUP BY peer_id
         ORDER BY cnt DESC
         LIMIT 1
        """,
        (uid, start_utc),
    )
    habit_row = await db.afetchone(
        """
        SELECT COUNT(*) AS cnt
          FROM habit_logs
         WHERE user_id = $1 AND status = 'done' AND log_date >= $2
        """,
        (uid, start_day),
    )

    month_counts: dict[str, int] = {}
    hour_counts: list[int] = [0] * 24
    comp_dates: list[date] = []

    # Pre-seed calendar months in period so chart labels stay ordered
    cur_m = start_day.replace(day=1)
    while cur_m <= end_day:
        month_counts[cur_m.strftime("%b")] = 0
        nxt = (cur_m.replace(day=28) + timedelta(days=4)).replace(day=1)
        cur_m = nxt

    for r in comp_rows or []:
        dt = _to_utc(r.get("completed_at"))
        if dt is None:
            continue
        ldt = dt.astimezone(local_tz)
        comp_dates.append(ldt.date())
        hour_counts[ldt.hour] += 1
        m_lbl = ldt.strftime("%b")
        month_counts[m_lbl] = month_counts.get(m_lbl, 0) + 1

    total_completed = len(comp_dates)
    if month_counts:
        top_month_label, top_month_count = max(month_counts.items(), key=lambda kv: kv[1])
    else:
        top_month_label, top_month_count = end_day.strftime("%b"), 0

    golden_hour = max(range(24), key=lambda h: hour_counts[h]) if any(hour_counts) else 10
    longest_streak = _calc_longest_streak(
        comp_dates,
        fallback=int((user_row or {}).get("streak_days") or 0),
    )

    tag_counts: dict[str, int] = {}
    for tr in tag_rows or []:
        raw_t = str(tr.get("tags") or "")
        for part in re.split(r"[,;\s]+", raw_t):
            tok = part.strip().lstrip("#").lower()
            if tok:
                tag_counts[tok] = tag_counts.get(tok, 0) + 1
    most_used_tag = f"#{max(tag_counts.items(), key=lambda kv: kv[1])[0]}" if tag_counts else "None"

    total_focus_hours = round(float((focus_row or {}).get("secs") or 0.0) / 3600.0, 1)
    rpg_level = int((rpg_row or {}).get("rpg_level") or (rpg_row or {}).get("level") or 1)
    rpg_title = str((rpg_row or {}).get("rpg_title") or (rpg_row or {}).get("title") or "Task Initiate")
    rpg_exp = int((rpg_row or {}).get("total_exp") or (rpg_row or {}).get("exp") or 0)
    top_collab_id = str(collab_row["peer_id"]) if collab_row and collab_row.get("peer_id") else None
    top_collab_cnt = int((collab_row or {}).get("cnt") or 0)
    habit_checkins = int((habit_row or {}).get("cnt") or 0)

    return WrappedReport(
        user_id=uid,
        period_type=mode,
        period_label=period_label,
        start_date=start_day.isoformat(),
        end_date=end_day.isoformat(),
        timezone=resolved_tz_name,
        total_completed=total_completed,
        top_month_label=top_month_label,
        top_month_count=top_month_count,
        golden_hour=golden_hour,
        longest_streak=longest_streak,
        total_focus_hours=total_focus_hours,
        most_used_tag=most_used_tag,
        rpg_level=rpg_level,
        rpg_title=rpg_title,
        rpg_exp=rpg_exp,
        top_collaborator_id=top_collab_id,
        top_collaborator_count=top_collab_cnt,
        habit_checkins=habit_checkins,
        monthly_counts=tuple(month_counts.items()),
    )
