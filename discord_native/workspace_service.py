"""
discord_native/workspace_service.py — Cross-Guild Unified "My Workspace" Hub
(Gen 6.0 Feature 72 — /my).

Aggregates a user's complete cross-server command center in parallel:
  1. Active tasks across ALL guilds & projects (including Federated Projects)
  2. Active Stopwatch Timer (time_tracking)
  3. Active Pomodoro Focus Session (focus_sessions)
  4. Pending Daily Habits (goals_habits)
  5. Daily Bounties (gamification) & Active Guild Quests (quests)
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
from typing import Optional

from core.database import db

log = logging.getLogger(__name__)


@dataclass
class WorkspaceTaskRow:
    task_id: int
    task: str
    priority: int
    status: str
    deadline: Optional[str]
    project_id: Optional[int]
    project_name: Optional[str]
    guild_id: Optional[str]
    is_federated: bool = False
    is_private: bool = False


@dataclass
class ActivePomodoroSummary:
    session_id: int
    task_id: Optional[int]
    task_title: Optional[str]
    phase: str
    remaining_seconds: int
    work_minutes: int


@dataclass
class ActiveStopwatchSummary:
    task_id: int
    task_title: Optional[str]
    elapsed_seconds: int
    note: Optional[str] = None


@dataclass
class WorkspaceHabitSummary:
    habit_id: int
    name: str
    emoji: str
    habit_type: str
    current_streak: int
    today_status: Optional[str]


@dataclass
class WorkspaceBountySummary:
    key: str
    title: str
    progress: int
    target: int
    claimed: bool
    coins: int
    exp: int


@dataclass
class WorkspaceQuestSummary:
    quest_id: int
    guild_id: str
    title: str
    current_count: int
    target_count: int


@dataclass
class WorkspaceSnapshot:
    user_id: str
    tz_name: str
    tasks: list[WorkspaceTaskRow] = field(default_factory=list)
    overdue_count: int = 0
    federated_project_count: int = 0
    distinct_guild_count: int = 0
    stopwatch: Optional[ActiveStopwatchSummary] = None
    pomodoro: Optional[ActivePomodoroSummary] = None
    habits_pending: list[WorkspaceHabitSummary] = field(default_factory=list)
    habits_done_today: int = 0
    bounties: list[WorkspaceBountySummary] = field(default_factory=list)
    quests: list[WorkspaceQuestSummary] = field(default_factory=list)
    inbox_gap_count: int = 0


def _parse_iso(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


async def _fetch_cross_guild_tasks(uid: str, limit: int = 30) -> tuple[list[WorkspaceTaskRow], int, set[str], set[int]]:
    """Fetch active tasks across every guild & federated project owned by or assigned to ``uid``."""
    rows = await db.afetchall(
        """SELECT t.task_id, t.task, t.priority, t.status, t.deadline,
                  t.project_id, t.guild_id, COALESCE(t.is_private, FALSE) AS is_private,
                  p.name AS project_name,
                  EXISTS (
                      SELECT 1 FROM project_federation_guilds pfg
                      WHERE pfg.project_id = t.project_id
                  ) AS is_federated
           FROM tasks t
           LEFT JOIN projects p ON p.project_id = t.project_id
           WHERE t.is_deleted = FALSE
             AND t.status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
             AND (
                   t.owner_id = $1
                   OR EXISTS (
                       SELECT 1 FROM task_assignees ta
                       WHERE ta.task_id = t.task_id AND ta.user_id = $1
                   )
             )
           ORDER BY t.priority DESC, t.deadline ASC NULLS LAST, t.task_id ASC
           LIMIT $2""",
        (uid, int(limit)),
    )
    now = datetime.now(timezone.utc)
    items: list[WorkspaceTaskRow] = []
    overdue = 0
    guilds: set[str] = set()
    fed_projs: set[int] = set()

    for r in rows or []:
        dl = r.get("deadline")
        dl_dt = _parse_iso(dl)
        if dl_dt is not None and dl_dt < now:
            overdue += 1
        gid = str(r["guild_id"]) if r.get("guild_id") else None
        if gid:
            guilds.add(gid)
        pid = int(r["project_id"]) if r.get("project_id") is not None else None
        is_fed = bool(r.get("is_federated"))
        if is_fed and pid is not None:
            fed_projs.add(pid)
        items.append(
            WorkspaceTaskRow(
                task_id=int(r["task_id"]),
                task=str(r.get("task") or ""),
                priority=int(r.get("priority") or 0),
                status=str(r.get("status") or "Pending"),
                deadline=str(dl) if dl else None,
                project_id=pid,
                project_name=str(r["project_name"]) if r.get("project_name") else None,
                guild_id=gid,
                is_federated=is_fed,
                is_private=bool(r.get("is_private")),
            )
        )
    return items, overdue, guilds, fed_projs


async def _fetch_active_stopwatch(uid: str) -> Optional[ActiveStopwatchSummary]:
    try:
        from time_tracking import service as tt_service
        timer = await tt_service.get_active_timer(uid)
        if not timer:
            return None
        return ActiveStopwatchSummary(
            task_id=int(timer.task_id),
            task_title=timer.task_title,
            elapsed_seconds=int(timer.elapsed_seconds()),
            note=timer.note,
        )
    except Exception as exc:
        log.debug("workspace stopwatch fetch skipped: %s", exc)
        return None


async def _fetch_active_pomodoro(uid: str) -> Optional[ActivePomodoroSummary]:
    try:
        row = await db.afetchone(
            """SELECT fs.session_id, fs.task_id, fs.phase, fs.phase_ends_at,
                      COALESCE(fs.work_minutes, 25) AS work_minutes,
                      t.task AS task_title
               FROM focus_sessions fs
               LEFT JOIN tasks t ON t.task_id = fs.task_id
               WHERE fs.user_id=$1 AND fs.status='active'
               ORDER BY fs.phase_started_at DESC
               LIMIT 1""",
            (uid,),
        )
        if not row:
            return None
        ends_at = row.get("phase_ends_at")
        rem = 0
        if isinstance(ends_at, datetime):
            e_dt = ends_at if ends_at.tzinfo else ends_at.replace(tzinfo=timezone.utc)
            rem = max(0, int((e_dt - datetime.now(timezone.utc)).total_seconds()))
        return ActivePomodoroSummary(
            session_id=int(row["session_id"]),
            task_id=int(row["task_id"]) if row.get("task_id") is not None else None,
            task_title=str(row["task_title"]) if row.get("task_title") else None,
            phase=str(row.get("phase") or "work"),
            remaining_seconds=rem,
            work_minutes=int(row.get("work_minutes") or 25),
        )
    except Exception as exc:
        log.debug("workspace pomodoro fetch skipped: %s", exc)
        return None


async def _fetch_daily_habits(uid: str, tz_name: str) -> tuple[list[WorkspaceHabitSummary], int]:
    try:
        from goals_habits import habit_service
        habits = await habit_service.list_user_habits(uid, tz_name=tz_name)
        pending: list[WorkspaceHabitSummary] = []
        done_cnt = 0
        for h in habits:
            if h.today_status in ("done", "skipped"):
                done_cnt += 1
            else:
                pending.append(
                    WorkspaceHabitSummary(
                        habit_id=h.habit_id,
                        name=h.name,
                        emoji=h.emoji,
                        habit_type=h.habit_type,
                        current_streak=h.current_streak,
                        today_status=h.today_status,
                    )
                )
        return pending, done_cnt
    except Exception as exc:
        log.debug("workspace habits fetch skipped: %s", exc)
        return [], 0


async def _fetch_bounties(uid: str) -> list[WorkspaceBountySummary]:
    try:
        from gamification import economy as econ
        items = await econ.get_user_bounty_board(uid)
        out: list[WorkspaceBountySummary] = []
        for b in items:
            cur_val = getattr(b, "current", None)
            if cur_val is None:
                cur_val = getattr(b, "progress", 0)
            coins_val = getattr(b, "coin_reward", None)
            if coins_val is None:
                coins_val = getattr(b, "reward_coins", 0)
            exp_val = getattr(b, "exp_reward", None)
            if exp_val is None:
                exp_val = getattr(b, "reward_exp", 0)
            out.append(
                WorkspaceBountySummary(
                    key=str(getattr(b, "bounty_key", None) or getattr(b, "key", "")),
                    title=str(getattr(b, "title_en", None) or getattr(b, "title", "Bounty")),
                    progress=int(cur_val),
                    target=int(getattr(b, "target", 1)),
                    claimed=bool(getattr(b, "claimed", False)),
                    coins=int(coins_val),
                    exp=int(exp_val),
                )
            )
        return out
    except Exception as exc:
        log.debug("workspace bounties fetch skipped: %s", exc)
        return []


async def _fetch_active_quests(guild_ids: set[str]) -> list[WorkspaceQuestSummary]:
    if not guild_ids:
        return []
    try:
        from quests import service as quest_service
        gids = sorted(guild_ids)[:6]
        results = await asyncio.gather(
            *(quest_service.get_active_quest(gid) for gid in gids),
            return_exceptions=True,
        )
        out: list[WorkspaceQuestSummary] = []
        for gid, q in zip(gids, results):
            if isinstance(q, Exception) or q is None:
                continue
            comp_val = getattr(q, "completed_tasks", None)
            if comp_val is None:
                comp_val = getattr(q, "current_count", 0)
            tgt_val = getattr(q, "target_tasks", None)
            if tgt_val is None:
                tgt_val = getattr(q, "target_count", 1)
            out.append(
                WorkspaceQuestSummary(
                    quest_id=int(getattr(q, "quest_id", 0)),
                    guild_id=gid,
                    title=str(getattr(q, "title", "Guild Quest")),
                    current_count=int(comp_val),
                    target_count=int(tgt_val),
                )
            )
        return out
    except Exception as exc:
        log.debug("workspace quests fetch skipped: %s", exc)
        return []


async def _count_inbox_gaps(uid: str) -> int:
    try:
        row = await db.afetchone(
            """SELECT COUNT(*) AS c FROM tasks
               WHERE owner_id=$1 AND is_deleted=FALSE
                 AND status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                 AND (
                       NULLIF(TRIM(COALESCE(deadline, '')), '') IS NULL
                       OR COALESCE(priority, 0) = 0
                       OR category_id IS NULL
                 )""",
            (uid,),
        )
        return int(row["c"]) if row else 0
    except Exception:
        return 0


async def build_workspace_snapshot(
    user_id: str,
    *,
    tz_name: str = "Asia/Bangkok",
    current_guild_id: Optional[str] = None,
) -> WorkspaceSnapshot:
    """Gather all cross-guild workspace sections concurrently."""
    uid = str(user_id)
    (
        (tasks, overdue, guilds, fed_projs),
        stopwatch,
        pomodoro,
        (habits_pending, habits_done),
        bounties,
        inbox_cnt,
    ) = await asyncio.gather(
        _fetch_cross_guild_tasks(uid),
        _fetch_active_stopwatch(uid),
        _fetch_active_pomodoro(uid),
        _fetch_daily_habits(uid, tz_name),
        _fetch_bounties(uid),
        _count_inbox_gaps(uid),
    )

    if current_guild_id:
        guilds.add(str(current_guild_id))
    quests = await _fetch_active_quests(guilds)

    return WorkspaceSnapshot(
        user_id=uid,
        tz_name=tz_name,
        tasks=tasks,
        overdue_count=overdue,
        federated_project_count=len(fed_projs),
        distinct_guild_count=len(guilds),
        stopwatch=stopwatch,
        pomodoro=pomodoro,
        habits_pending=habits_pending,
        habits_done_today=habits_done,
        bounties=bounties,
        quests=quests,
        inbox_gap_count=inbox_cnt,
    )
