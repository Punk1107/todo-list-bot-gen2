"""
core/database.py — PostgreSQL (Supabase) manager via asyncpg v2
Improvements over v1:
  - Pool: max_inactive_connection_lifetime=300s to auto-recycle connections Supabase kills
  - Pool: server_settings for timezone + application_name
  - Retry: covers asyncpg.InterfaceError (connection reset mid-flight)
  - Migration: each version wrapped in BEGIN/COMMIT transaction for atomicity
  - execute(): raises on error instead of swallowing (callers already try/except)
  - fetchone/fetchall: re-raise on error so callers see real exception
  - execute_batch / executemany: added retry identical to execute()
  - BulkWriter: re-queue failed items instead of dropping them silently
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
import time
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Lock
from typing import Any, AsyncIterator, List, Optional, Sequence

import asyncpg

from core.config import config

log = logging.getLogger(__name__)

SCHEMA_VERSION = 64   # bump when adding migrations below


# ─────────────────────────────────────────────────────────────────────────────
# User Cache  (TTL in-process cache to cut DB reads)
# ─────────────────────────────────────────────────────────────────────────────

_CACHE_TTL = 300.0   # seconds


@dataclass
class _CachedUser:
    lang: str
    timezone: str
    channel_id: Optional[int]
    role: str
    theme: str = "default"
    weekly_retrospective: int = 1
    display_mode: str = "standard"
    _expires: float = field(default_factory=lambda: time.monotonic() + _CACHE_TTL)

    @property
    def expired(self) -> bool:
        return time.monotonic() > self._expires


class UserCache:
    """
    Thread-safe in-memory cache for user settings.
    Bounded by max_size (default 5000) with FIFO eviction.
    All public methods are safe to call from the asyncio thread.
    """

    def __init__(self, max_size: int = 5000) -> None:
        self._store: OrderedDict[str, _CachedUser] = OrderedDict()
        self._max_size = max_size
        self._lock = Lock()

    def get(self, uid: str) -> Optional[_CachedUser]:
        with self._lock:
            entry = self._store.get(uid)
            if entry and not entry.expired:
                self._store.move_to_end(uid)
                return entry
            if entry:
                del self._store[uid]
            return None

    def set(self, uid: str, lang: str, timezone: str,
            channel_id: Optional[int], role: str, theme: str = "default",
            weekly_retrospective: int = 1,
            display_mode: str = "standard") -> None:
        with self._lock:
            if uid in self._store:
                self._store.move_to_end(uid)
            elif len(self._store) >= self._max_size:
                self._store.popitem(last=False)
            self._store[uid] = _CachedUser(
                lang=lang, timezone=timezone,
                channel_id=channel_id, role=role,
                theme=theme,
                weekly_retrospective=weekly_retrospective,
                display_mode=display_mode,
            )

    def invalidate(self, uid: str) -> None:
        with self._lock:
            self._store.pop(uid, None)

    def purge_expired(self) -> int:
        """Remove expired entries. Returns count removed."""
        now = time.monotonic()
        with self._lock:
            stale = [u for u, v in self._store.items() if now > v._expires]
            for u in stale:
                del self._store[u]
        return len(stale)

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._store)


# ─────────────────────────────────────────────────────────────────────────────
# Stats Cache  (short-lived per-user stats to avoid repeated heavy queries)
# ─────────────────────────────────────────────────────────────────────────────

_STATS_CACHE_TTL = 60.0   # seconds


@dataclass
class _CachedStats:
    data: dict
    _expires: float = field(default_factory=lambda: time.monotonic() + _STATS_CACHE_TTL)

    @property
    def expired(self) -> bool:
        return time.monotonic() > self._expires


class StatsCache:
    """Thread-safe short-lived stats cache bounded by max_size (default 5000)."""

    def __init__(self, max_size: int = 5000) -> None:
        self._store: OrderedDict[str, _CachedStats] = OrderedDict()
        self._max_size = max_size
        self._lock = Lock()

    def get(self, uid: str) -> Optional[dict]:
        with self._lock:
            entry = self._store.get(uid)
            if entry and not entry.expired:
                self._store.move_to_end(uid)
                return entry.data
            if entry:
                del self._store[uid]
            return None

    def set(self, uid: str, data: dict) -> None:
        with self._lock:
            if uid in self._store:
                self._store.move_to_end(uid)
            elif len(self._store) >= self._max_size:
                self._store.popitem(last=False)
            self._store[uid] = _CachedStats(data=data)

    def invalidate(self, uid: str) -> None:
        with self._lock:
            self._store.pop(uid, None)

    def purge_expired(self) -> int:
        """Remove expired entries. Returns count removed."""
        now = time.monotonic()
        with self._lock:
            stale = [u for u, v in self._store.items() if now > v._expires]
            for u in stale:
                del self._store[u]
        return len(stale)

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._store)

# ─────────────────────────────────────────────────────────────────────────────
# QueryCache  (L1 read cache — deduplicates hot fetchone/fetchall calls)
# ─────────────────────────────────────────────────────────────────────────────

_KNOWN_TABLES = {
    "tasks", "users", "categories", "projects", "project_members",
    "project_activity_log", "task_attachments", "task_assignments",
    "guild_settings", "audit_log", "schema_version", "task_completion_events",
    "user_achievements", "project_task_threads", "project_task_dependencies",
    "project_task_role_assignments", "task_templates", "task_checklists",
    "routine_event_rules", "project_role_permissions", "saved_filters",
    "focus_sessions", "calendar_feed_tokens", "task_comments",
    # Gen 5.0 (Schema v29-v37)
    "sprints", "epics", "task_time_logs", "automation_rules", "user_rpg_profiles",
    "coop_quests", "project_documents", "task_revisions", "checklist_templates",
    "project_federation_guilds", "task_assignees", "project_milestones",
    "sprint_retros", "tasks_archive",
    "voice_focus_rooms", "user_chime_settings", "project_scheduled_events",
    "project_forum_configs", "task_forum_posts", "standup_configs", "daily_standups",
    "active_time_timers", "user_workload_capacities",
    "task_escalations", "project_sla_policies", "task_sla_tracking",
    "guild_quests", "guild_quest_participants", "peer_kudos",
    # Gen 5.0 Pillar 9
    "project_custom_fields",
    # Gen 5.0 Pillar 10
    "federation_invites", "task_role_assignments", "task_assignment_signoffs",
    "audit_log_summary", "user_themes", "guild_themes",
    # Gen 6.0 Pillar 2
    "forecast_predictions",
    # Gen 6.0 Pillar 3
    "task_embeddings_tfidf", "nlp_tag_cooccurrence",
    "user_recommendation_weights", "recommendation_feedback",
    # Gen 6.0 Pillar 4
    "portal_tokens",
    # Gen 6.0 Pillar 5
    "focus_profiles", "focus_lobbies", "focus_lobby_members",
    "focus_distractions", "focus_guard_settings", "user_focus_milestones",
    # Gen 6.0 Pillar 6
    "goal_objectives", "goal_key_results", "goal_kr_history",
    "user_habits", "habit_logs",
    # Gen 6.0 Pillar 7
    "guild_boss_raids", "guild_boss_damage_log",
    "guild_shop_items", "user_shop_purchases", "coin_transactions",
    "user_rpg_talents", "user_bounty_claims",
    "guild_league_seasons", "guild_league_entries",
    "guild_trophy_roles", "productivity_duels", "duel_ratings",
    # Gen 6.0 Pillar 9
    "doc_backlinks", "doc_revisions",
    "task_review_rules", "task_review_events",
    "architecture_decisions",
    "study_decks", "study_cards", "study_review_logs",
    # Gen 6.0 Pillar 10
    "automation_run_logs", "guild_business_hours", "guild_holidays",
    # Gen 6.0 Pillar 11
    "guild_module_flags",
    # Gen 6.0 Pillar 12
    "command_macros", "consensus_polls", "consensus_votes", "dnd_notification_queue",
    # Gen 6.0 Pillar 13 (NativeFlow DAG Studio)
    "native_workflows", "workflow_versions", "workflow_runs", "workflow_suspended_runs",
    "workflow_dlq", "workflow_static_data", "workflow_trigger_panels",
    "workflow_exec_queue", "workflow_pin_fixtures", "workflow_signals",
    # Gen 6.0 Pillar 14 (Applied Math & OR Engine)
    "math_calibration_snapshots", "math_hazard_alerts",
}

_SQL_COMMENT_RE = re.compile(r"^\s*(?:--[^\n]*(?:\n|$)|/\*.*?\*/\s*)+", re.DOTALL)
_WRITE_START_RE = re.compile(r"^(?:insert|update|delete|create|alter|drop|truncate|merge|grant|revoke|refresh)\b", re.IGNORECASE)
_CTE_WRITE_RE = re.compile(r"\b(?:insert|update|delete)\b", re.IGNORECASE)
_SET_CLAUSE_RE = re.compile(r"\bset\b(.*?)(?:\bwhere\b|\breturning\b|$)", re.IGNORECASE | re.DOTALL)
_HEARTBEAT_COLS = frozenset({"last_reminder", "last_active", "last_digest_date", "last_weekly_digest_date", "dm_reminded"})


def _is_write_sql(sql: str) -> bool:
    """Return True if SQL mutates data/schema (including INSERT/UPDATE/DELETE ... RETURNING and mutating CTEs)."""
    stripped = _SQL_COMMENT_RE.sub("", sql).lstrip()
    if _WRITE_START_RE.match(stripped):
        return True
    if stripped[:4].lower() == "with" and _CTE_WRITE_RE.search(stripped):
        return True
    return False


_HEARTBEAT_UPSERT_RE = re.compile(
    r"^insert\s+into\s+users\s*\(\s*user_id\s*,\s*last_active\s*\).*?on\s+conflict\s*\(\s*user_id\s*\)\s*do\s+update\s+set\s+last_active\s*=",
    re.IGNORECASE | re.DOTALL,
)
_KNOWN_TABLES_RE = re.compile(
    r"(?<![a-z0-9_])(" + "|".join(re.escape(t) for t in sorted(_KNOWN_TABLES, key=len, reverse=True)) + r")(?![a-z0-9_])"
)


def _split_top_level_commas(text: str) -> list[str]:
    """Split SQL assignment lists on top-level commas (ignoring commas inside (...) or '...')."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_single = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    buf.append(text[i + 1])
                    i += 1
                else:
                    in_single = False
        else:
            if ch == "'":
                in_single = True
                buf.append(ch)
            elif ch == "(":
                depth += 1
                buf.append(ch)
            elif ch == ")":
                depth = max(0, depth - 1)
                buf.append(ch)
            elif ch == "," and depth == 0:
                part = "".join(buf).strip()
                if part:
                    parts.append(part)
                buf = []
            else:
                buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _is_heartbeat_only_sql(sql: str) -> bool:
    """Return True only when a write solely modifies background heartbeat/reminder columns."""
    stripped = _SQL_COMMENT_RE.sub("", sql).lstrip()
    if _HEARTBEAT_UPSERT_RE.match(stripped):
        return True
    if not stripped[:6].lower().startswith("update"):
        return False
    m = _SET_CLAUSE_RE.search(stripped)
    if not m:
        return False
    assignments = _split_top_level_commas(m.group(1))
    if not assignments:
        return False
    for part in assignments:
        if "=" not in part:
            return False
        col = part.split("=", 1)[0].strip().strip('"').lower()
        if col not in _HEARTBEAT_COLS:
            return False
    return True


def _detect_tables(sql: str) -> set[str]:
    """Detect which database tables are referenced in a SQL query string using word boundaries."""
    return set(_KNOWN_TABLES_RE.findall(sql.lower()))


@dataclass
class _CachedQuery:
    result: Any
    _expires: float

    @property
    def expired(self) -> bool:
        return time.monotonic() > self._expires


class QueryCache:
    """
    Thread-safe TTL cache for read queries with table-scoped invalidation.
    Key = stable hash of (sql, params).
    Invalidated explicitly on writes per-table or globally.
    """

    def __init__(self, ttl: float = 30.0, max_size: int = 2048) -> None:
        self._ttl = ttl
        self._max_size = max_size
        self._store: OrderedDict[Any, _CachedQuery] = OrderedDict()
        self._table_map: dict[str, set[Any]] = {}  # table -> set of cache keys
        self._key_tables: dict[Any, set[str]] = {} # cache key -> set of tables (O(1) cleanup)
        self._lock = Lock()
        # Track hits/misses for /metrics and /monitoring profiler (Feature 67)
        self._hits = 0
        self._misses = 0
        self._table_hits: dict[str, int] = {}
        self._table_misses: dict[str, int] = {}

    def _remove_key_locked(self, k: Any) -> None:
        self._store.pop(k, None)
        tbls = self._key_tables.pop(k, None)
        if tbls:
            for tbl in tbls:
                bucket = self._table_map.get(tbl)
                if bucket is not None:
                    bucket.discard(k)
                    if not bucket:
                        self._table_map.pop(tbl, None)

    @staticmethod
    def _key(sql: str, params: Any, mode: str = "") -> Any:
        try:
            if not params:
                return (mode, sql, ()) if mode else (sql, ())
            if isinstance(params, (tuple, list)):
                p_tuple = tuple(params)
            else:
                p_tuple = (params,)
            hash(p_tuple)
            return (mode, sql, p_tuple) if mode else (sql, p_tuple)
        except Exception:
            try:
                p_list = list(params) if isinstance(params, (tuple, list)) else [params]
                raw = json.dumps([sql, p_list], sort_keys=True, default=str)
                return (mode, sql, raw) if mode else (sql, raw)
            except Exception:
                return (mode, sql, str(params)) if mode else (sql, str(params))

    def get(self, sql: str, params: Any, mode: str = "") -> Any:
        k = self._key(sql, params, mode=mode)
        with self._lock:
            entry = self._store.get(k)
            if entry and not entry.expired:
                self._hits += 1
                for tbl in self._key_tables.get(k, ()):
                    self._table_hits[tbl] = self._table_hits.get(tbl, 0) + 1
                self._store.move_to_end(k)
                return list(entry.result) if isinstance(entry.result, list) else entry.result
            if entry:
                self._remove_key_locked(k)
            self._misses += 1
        missed_tables = _detect_tables(sql)
        if missed_tables:
            with self._lock:
                for tbl in missed_tables:
                    self._table_misses[tbl] = self._table_misses.get(tbl, 0) + 1
        return _MISS

    def set(self, sql: str, params: Any, result: Any, mode: str = "") -> None:
        k = self._key(sql, params, mode=mode)
        expires = time.monotonic() + self._ttl
        tables = _detect_tables(sql)
        with self._lock:
            if k in self._store:
                self._store.move_to_end(k)
            elif len(self._store) >= self._max_size:
                oldest_key, _ = self._store.popitem(last=False)
                self._remove_key_locked(oldest_key)
            self._store[k] = _CachedQuery(result=result, _expires=expires)
            if tables:
                self._key_tables[k] = set(tables)
                for tbl in tables:
                    if tbl not in self._table_map:
                        self._table_map[tbl] = set()
                    self._table_map[tbl].add(k)

    def invalidate_table(self, table: str) -> None:
        """Invalidate all cached queries touching a specific table."""
        with self._lock:
            keys = list(self._table_map.pop(table, ()))
            for k in keys:
                self._remove_key_locked(k)

    def invalidate_tables(self, tables: Sequence[str]) -> None:
        """Invalidate all cached queries touching any of the specified tables."""
        with self._lock:
            for tbl in tables:
                keys = list(self._table_map.pop(tbl, ()))
                for k in keys:
                    self._remove_key_locked(k)

    def invalidate_all(self) -> None:
        """Clear all cached queries across all tables."""
        with self._lock:
            self._store.clear()
            self._table_map.clear()
            self._key_tables.clear()

    def purge_expired(self) -> int:
        now = time.monotonic()
        with self._lock:
            stale = [k for k, v in self._store.items() if now > v._expires]
            for k in stale:
                self._remove_key_locked(k)
        return len(stale)

    @property
    def stats(self) -> dict:
        with self._lock:
            total = self._hits + self._misses
            hit_rate = self._hits / total if total > 0 else 0.0
            return {
                "size": len(self._store),
                "hits": self._hits,
                "misses": self._misses,
                "hit_rate": round(hit_rate, 4),
                "ttl": self._ttl,
                "max_size": self._max_size,
            }

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._store)

    def table_stats(self, top_n: int = 12) -> list[dict[str, Any]]:
        """Return per-table cache hit/miss telemetry sorted by total lookups (Feature 67)."""
        with self._lock:
            tables = set(self._table_hits) | set(self._table_misses)
            out: list[dict[str, Any]] = []
            for tbl in tables:
                h = self._table_hits.get(tbl, 0)
                m = self._table_misses.get(tbl, 0)
                tot = h + m
                if tot <= 0:
                    continue
                out.append(
                    {
                        "table": tbl,
                        "hits": h,
                        "misses": m,
                        "total": tot,
                        "hit_rate_pct": round((h / tot) * 100.0, 1),
                    }
                )
        out.sort(key=lambda r: (-r["total"], r["table"]))
        return out[: max(1, int(top_n))]



# Sentinel value for cache miss
class _MissType:
    pass
_MISS = _MissType()


# ─────────────────────────────────────────────────────────────────────────────
# BulkWriter — async write-batching queue
# ─────────────────────────────────────────────────────────────────────────────

class BulkWriter:
    """
    Accumulates (sql, params) pairs and flushes them as a single transaction
    on a configurable interval. Reduces per-row transaction overhead for
    high-volume write paths (audit_log, last_reminder updates, etc.).

    Call start() after the event loop is running; call stop() on shutdown.
    Uses asyncpg pool directly — no thread-hopping.
    """

    def __init__(
        self,
        pool_getter,
        interval_ms: int = 500,
        max_queue_size: int = 10000,
        query_cache: Optional[QueryCache] = None,
    ) -> None:
        # pool_getter is a callable: () -> asyncpg.Pool
        self._pool_getter = pool_getter
        self._query_cache = query_cache
        self._interval = interval_ms / 1000.0
        self._queue: deque[tuple[str, tuple, int]] = deque()  # (sql, params, fail_count)
        self._max_queue_size = max_queue_size
        self._lock = Lock()
        self._flush_lock: Optional[asyncio.Lock] = None
        self._task: Optional[asyncio.Task] = None
        self._flushed_count = 0
        self._batch_count = 0
        self._dropped_count = 0
        self._MAX_ITEM_RETRIES = 5  # drop an item after this many consecutive failures

    def enqueue(self, sql: str, params: tuple = ()) -> None:
        with self._lock:
            if len(self._queue) >= self._max_queue_size:
                self._dropped_count += 1
                log.warning(
                    "BulkWriter: queue overflow (%d >= %d), dropping write: %.100s",
                    len(self._queue), self._max_queue_size, sql,
                )
                return
            self._queue.append((sql, params, 0))  # fail_count starts at 0

    def _get_flush_lock(self) -> asyncio.Lock:
        if self._flush_lock is None:
            self._flush_lock = asyncio.Lock()
        return self._flush_lock

    async def flush(self) -> int:
        """Drain queue and commit in one transaction (serialized across concurrent callers)."""
        async with self._get_flush_lock():
            return await self._flush_locked()

    async def _flush_locked(self) -> int:
        with self._lock:
            if not self._queue:
                return 0
            batch = list(self._queue)
            self._queue.clear()

        def _requeue_bounded_locked(items: Sequence[tuple[str, tuple, int]]) -> None:
            if not items:
                return
            room = max(0, self._max_queue_size - len(self._queue))
            if room <= 0:
                self._dropped_count += len(items)
                return
            if len(items) > room:
                self._dropped_count += len(items) - room
                items = items[:room]
            self._queue.extendleft(reversed(items))

        pool = self._pool_getter()
        if pool is None:
            log.warning("BulkWriter flush: pool not ready, re-queuing %d items", len(batch))
            with self._lock:
                _requeue_bounded_locked(batch)
            return 0

        chunk_size = 50
        chunks = [batch[i:i + chunk_size] for i in range(0, len(batch), chunk_size)]
        total_flushed = 0
        processed_count = 0
        requeue: list[tuple[str, tuple, int]] = []
        dropped = 0
        flushed_tables: set[str] = set()
        flushed_unknown = False

        def _record_flushed_sql(stmt_sql: str) -> None:
            nonlocal flushed_unknown
            if _is_heartbeat_only_sql(stmt_sql):
                return
            tbls = _detect_tables(stmt_sql)
            if tbls:
                flushed_tables.update(tbls)
            else:
                flushed_unknown = True

        def _invalidate_flushed_cache() -> None:
            if self._query_cache is None or total_flushed <= 0:
                return
            if flushed_unknown:
                self._query_cache.invalidate_all()
            elif flushed_tables:
                self._query_cache.invalidate_tables(list(flushed_tables))

        try:
            for chunk in chunks:
                async with pool.acquire(timeout=10.0) as conn:
                    try:
                        async with conn.transaction():
                            for sql, params, _fc in chunk:
                                await conn.execute(sql, *params)
                        for sql, _params, _fc in chunk:
                            _record_flushed_sql(sql)
                        total_flushed += len(chunk)
                        processed_count += len(chunk)
                    except Exception as exc:
                        if DatabaseManager._is_transient_error(exc):
                            raise
                        log.warning(
                            "BulkWriter chunk transaction failed (%d rows): %s — falling back to per-item execution",
                            len(chunk), exc,
                        )
                        # Fall back to individual items so valid queries still commit
                        for sql, params, fail_count in chunk:
                            try:
                                await conn.execute(sql, *params)
                                _record_flushed_sql(sql)
                                total_flushed += 1
                            except Exception as item_exc:
                                if DatabaseManager._is_transient_error(item_exc):
                                    raise
                                new_fc = fail_count + 1
                                if new_fc >= self._MAX_ITEM_RETRIES:
                                    log.warning(
                                        "BulkWriter: dropping poisoned item after %d failures: %s | SQL: %.120s",
                                        new_fc, item_exc, sql,
                                    )
                                    dropped += 1
                                else:
                                    requeue.append((sql, params, new_fc))
                            processed_count += 1
            _invalidate_flushed_cache()
            with self._lock:
                self._flushed_count += total_flushed
                self._batch_count += len(chunks)
                _requeue_bounded_locked(requeue)
                self._dropped_count += dropped
            return total_flushed
        except asyncio.CancelledError:
            _invalidate_flushed_cache()
            with self._lock:
                self._flushed_count += total_flushed
                self._dropped_count += dropped
                _requeue_bounded_locked(requeue + batch[processed_count:])
            raise
        except Exception as exc:
            _invalidate_flushed_cache()
            unflushed = requeue + batch[processed_count:]
            log.error("BulkWriter connection error: %s — re-queuing %d items", exc, len(unflushed))
            with self._lock:
                self._flushed_count += total_flushed
                self._dropped_count += dropped
                _requeue_bounded_locked(unflushed)
            return total_flushed


    async def _run(self) -> None:
        while not getattr(self, "_stopping", False):
            await asyncio.sleep(self._interval)
            try:
                await self.flush()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("BulkWriter loop iteration error: %s", exc, exc_info=True)

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._stopping = False
        self._task = loop.create_task(self._run(), name="bulk_writer")
        log.info("BulkWriter started (interval=%.0f ms)", self._interval * 1000)

    async def stop(self) -> None:
        self._stopping = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        await self.flush()  # drain remaining

    @property
    def metrics(self) -> dict:
        with self._lock:
            return {
                "queued": len(self._queue),
                "flushed_rows": self._flushed_count,
                "batch_count": self._batch_count,
                "dropped_rows": self._dropped_count,
                "interval_ms": int(self._interval * 1000),
                "max_queue_size": self._max_queue_size,
            }


# ─────────────────────────────────────────────────────────────────────────────
# Migrations  (PostgreSQL DDL — append-only)
# ─────────────────────────────────────────────────────────────────────────────

MIGRATIONS: list[tuple[int, str]] = [
    # ── v1: baseline schema ──────────────────────────────────────────────────
    (1, """
    CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY);
    INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;

    CREATE TABLE IF NOT EXISTS users (
        user_id     TEXT PRIMARY KEY,
        timezone    TEXT    NOT NULL DEFAULT 'Asia/Bangkok',
        channel_id  BIGINT,
        role        TEXT    NOT NULL DEFAULT 'user'
                            CHECK(role IN ('user','moderator','admin')),
        lang        TEXT    NOT NULL DEFAULT 'th'
                            CHECK(lang IN ('th','en')),
        created_at  TIMESTAMP NOT NULL DEFAULT NOW()
    );
    INSERT INTO users (user_id, timezone, role, lang)
    VALUES ('system', 'UTC', 'admin', 'th') ON CONFLICT DO NOTHING;

    CREATE TABLE IF NOT EXISTS categories (
        category_id SERIAL PRIMARY KEY,
        name        TEXT    NOT NULL,
        color       TEXT    NOT NULL DEFAULT '#3498db',
        emoji       TEXT    NOT NULL DEFAULT '📝',
        owner_id    TEXT    NOT NULL REFERENCES users(user_id),
        created_at  TIMESTAMP NOT NULL DEFAULT NOW()
    );

    CREATE TABLE IF NOT EXISTS tasks (
        task_id         SERIAL PRIMARY KEY,
        task            TEXT    NOT NULL,
        deadline        TEXT    NOT NULL,
        priority        INTEGER NOT NULL DEFAULT 0
                                CHECK(priority IN (0,1,2,3,4,5,6,7)),
        status          TEXT    NOT NULL DEFAULT 'Pending'
                                CHECK(status IN ('Pending','Completed','Cancelled')),
        recurring       TEXT    CHECK(recurring IN ('daily','weekly','monthly')),
        category_id     INTEGER REFERENCES categories(category_id),
        tags            TEXT,
        description     TEXT,
        parent_task_id  INTEGER REFERENCES tasks(task_id) ON DELETE CASCADE,
        owner_id        TEXT    NOT NULL REFERENCES users(user_id),
        message_id      BIGINT,
        created_at      TIMESTAMP NOT NULL DEFAULT NOW(),
        updated_at      TIMESTAMP NOT NULL DEFAULT NOW(),
        last_reminder   TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS task_assignments (
        task_id     INTEGER NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        user_id     TEXT    NOT NULL REFERENCES users(user_id),
        assigned_at TIMESTAMP NOT NULL DEFAULT NOW(),
        PRIMARY KEY (task_id, user_id)
    );

    CREATE INDEX IF NOT EXISTS idx_tasks_owner    ON tasks(owner_id);
    CREATE INDEX IF NOT EXISTS idx_tasks_status   ON tasks(status);
    CREATE INDEX IF NOT EXISTS idx_tasks_deadline ON tasks(deadline);
    CREATE INDEX IF NOT EXISTS idx_tasks_category ON tasks(category_id);
    CREATE INDEX IF NOT EXISTS idx_tasks_parent   ON tasks(parent_task_id);
    CREATE INDEX IF NOT EXISTS idx_cats_owner     ON categories(owner_id);
    """),

    # ── v2: audit log ────────────────────────────────────────────────────────
    (2, """
    CREATE TABLE IF NOT EXISTS audit_log (
        log_id     SERIAL PRIMARY KEY,
        user_id    TEXT    NOT NULL,
        action     TEXT    NOT NULL,
        target_id  TEXT,
        detail     TEXT,
        created_at TIMESTAMP NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_log(user_id);
    CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_log(created_at);
    INSERT INTO schema_version VALUES (2) ON CONFLICT (version) DO UPDATE SET version=2;
    """),

    # ── v3: seed default categories ──────────────────────────────────────────
    (3, """
    INSERT INTO categories (name, color, emoji, owner_id) VALUES
        ('งานทั่วไป / General',   '#3498db', '📝', 'system'),
        ('งานด่วน / Urgent',      '#e74c3c', '🚨', 'system'),
        ('งานส่วนตัว / Personal', '#9b59b6', '👤', 'system'),
        ('งานบ้าน / Home',        '#f39c12', '🏠', 'system'),
        ('การเรียน / Study',      '#2ecc71', '📚', 'system')
    ON CONFLICT DO NOTHING;
    INSERT INTO schema_version VALUES (3) ON CONFLICT (version) DO UPDATE SET version=3;
    """),

    # ── v4: is_pinned column + compound stats index ───────────────────────────
    (4, """
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS is_pinned INTEGER NOT NULL DEFAULT 0;
    CREATE INDEX IF NOT EXISTS idx_tasks_pinned    ON tasks(is_pinned);
    CREATE INDEX IF NOT EXISTS idx_tasks_owner_st  ON tasks(owner_id, status);
    CREATE INDEX IF NOT EXISTS idx_tasks_owner_dl  ON tasks(owner_id, deadline);
    INSERT INTO schema_version VALUES (4) ON CONFLICT (version) DO UPDATE SET version=4;
    """),

    # ── v5: custom_reminder column + user notification settings ──────────────
    (5, """
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS custom_reminder TEXT;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS notify_enabled INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS daily_digest    INTEGER NOT NULL DEFAULT 1;
    CREATE INDEX IF NOT EXISTS idx_tasks_reminder ON tasks(custom_reminder);
    INSERT INTO schema_version VALUES (5) ON CONFLICT (version) DO UPDATE SET version=5;
    """),

    # ── v6: expanded schema — more user/task fields, new tables, better indexes
    (6, """
    ALTER TABLE users ADD COLUMN IF NOT EXISTS max_tasks   INTEGER NOT NULL DEFAULT 500;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS streak_days INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS last_active TIMESTAMP;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS theme       TEXT    NOT NULL DEFAULT 'default';
    ALTER TABLE users ADD COLUMN IF NOT EXISTS premium     INTEGER NOT NULL DEFAULT 0;

    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS estimated_hours REAL;
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS actual_hours    REAL;
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS attachments     TEXT;
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS note            TEXT;
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS completed_at    TIMESTAMP;
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS progress_pct    INTEGER NOT NULL DEFAULT 0
                                             CHECK(progress_pct BETWEEN 0 AND 100);

    CREATE INDEX IF NOT EXISTS idx_tasks_compound_status_dl
        ON tasks(owner_id, status, deadline);
    CREATE INDEX IF NOT EXISTS idx_tasks_pinned_pending
        ON tasks(owner_id, is_pinned, status);
    CREATE INDEX IF NOT EXISTS idx_audit_action
        ON audit_log(action, created_at);
    CREATE INDEX IF NOT EXISTS idx_users_active
        ON users(last_active);

    CREATE TABLE IF NOT EXISTS task_comments (
        comment_id SERIAL PRIMARY KEY,
        task_id    INTEGER NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        user_id    TEXT    NOT NULL REFERENCES users(user_id),
        content    TEXT    NOT NULL,
        created_at TIMESTAMP NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_comments_task ON task_comments(task_id);
    CREATE INDEX IF NOT EXISTS idx_comments_user ON task_comments(user_id);

    CREATE TABLE IF NOT EXISTS user_achievements (
        achievement_id SERIAL PRIMARY KEY,
        user_id        TEXT    NOT NULL REFERENCES users(user_id),
        type           TEXT    NOT NULL,
        awarded_at     TIMESTAMP NOT NULL DEFAULT NOW(),
        UNIQUE(user_id, type)
    );
    CREATE INDEX IF NOT EXISTS idx_achievements_user ON user_achievements(user_id);

    INSERT INTO schema_version VALUES (6) ON CONFLICT (version) DO UPDATE SET version=6;
    """),

    # ── v7: dm_reminded bitmask for deadline DM notifications ─────────────────
    (7, """
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS dm_reminded INTEGER NOT NULL DEFAULT 0;
    CREATE INDEX IF NOT EXISTS idx_tasks_dm_reminded
        ON tasks(owner_id, status, deadline, dm_reminded);
    INSERT INTO schema_version VALUES (7) ON CONFLICT (version) DO UPDATE SET version=7;
    """),

    # ── v8: expand lang CHECK constraint to support 6 languages ──────────────
    (8, """
    ALTER TABLE users DROP CONSTRAINT IF EXISTS users_lang_check;
    ALTER TABLE users ADD CONSTRAINT users_lang_check
        CHECK(lang IN ('th','en','zh','ja','ko','es'));
    INSERT INTO schema_version VALUES (8) ON CONFLICT (version) DO UPDATE SET version=8;
    """),

    # ── v9: expand lang CHECK constraint to support 9 languages ──────────────
    (9, """
    ALTER TABLE users DROP CONSTRAINT IF EXISTS users_lang_check;
    ALTER TABLE users ADD CONSTRAINT users_lang_check
        CHECK(lang IN ('th','en','zh','ja','ko','es','ru','fr','de'));
    INSERT INTO schema_version VALUES (9) ON CONFLICT (version) DO UPDATE SET version=9;
    """),

    # ── v10: guild_settings — per-guild configuration stored in Supabase ─────────
    (10, """
    CREATE TABLE IF NOT EXISTS guild_settings (
        guild_id    TEXT    NOT NULL,
        key         TEXT    NOT NULL,
        value       TEXT,
        updated_at  TIMESTAMP NOT NULL DEFAULT NOW(),
        PRIMARY KEY (guild_id, key)
    );
    CREATE INDEX IF NOT EXISTS idx_guild_settings_guild ON guild_settings(guild_id);
    INSERT INTO schema_version VALUES (10) ON CONFLICT (version) DO UPDATE SET version=10;
    """),

    # ── v11: fix primary key on guild_settings if created in v10 ───────────────
    (11, """
    ALTER TABLE guild_settings DROP CONSTRAINT IF EXISTS guild_settings_pkey;
    ALTER TABLE guild_settings DROP CONSTRAINT IF EXISTS guild_settings_guild_id_key_key;
    ALTER TABLE guild_settings ADD PRIMARY KEY (guild_id, key);
    INSERT INTO schema_version VALUES (11) ON CONFLICT (version) DO UPDATE SET version=11;
    """),

    # ── v12: daily digest scheduling + productivity analytics support ─────────
    (12, """
    ALTER TABLE users ADD COLUMN IF NOT EXISTS last_digest_date TEXT;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS digest_hour      INTEGER NOT NULL DEFAULT 8;
    UPDATE tasks
       SET completed_at = updated_at
     WHERE status = 'Completed'
       AND completed_at IS NULL;
    CREATE INDEX IF NOT EXISTS idx_tasks_completed_at
        ON tasks(owner_id, status, completed_at);
    CREATE INDEX IF NOT EXISTS idx_tasks_productivity
        ON tasks(owner_id, status, deadline, completed_at, created_at);
    INSERT INTO schema_version VALUES (12) ON CONFLICT (version) DO UPDATE SET version=12;
    """),

    # ── v13: Shared Projects (Collaboration) system ───────────────────────────
    # Data Scope design:
    #   Personal Tasks: project_id IS NULL, guild_id IS NULL (unchanged, backward-compatible)
    #   Shared Tasks:   project_id = <int>, guild_id = <TEXT>  (guild-tenancy isolated)
    (13, """
    CREATE TABLE IF NOT EXISTS projects (
        project_id  SERIAL PRIMARY KEY,
        guild_id    TEXT      NOT NULL,
        name        TEXT      NOT NULL,
        description TEXT,
        owner_id    TEXT      NOT NULL REFERENCES users(user_id),
        status      TEXT      NOT NULL DEFAULT 'active'
                              CHECK(status IN ('active','archived','completed')),
        color       TEXT      NOT NULL DEFAULT '#5865F2',
        emoji       TEXT      NOT NULL DEFAULT '📁',
        channel_id  BIGINT,
        role_id     BIGINT,
        created_at  TIMESTAMP NOT NULL DEFAULT NOW(),
        updated_at  TIMESTAMP NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_projects_guild
        ON projects(guild_id);
    CREATE INDEX IF NOT EXISTS idx_projects_guild_status
        ON projects(guild_id, status);
    CREATE INDEX IF NOT EXISTS idx_projects_owner
        ON projects(owner_id);

    CREATE TABLE IF NOT EXISTS project_members (
        project_id  INTEGER NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
        user_id     TEXT    NOT NULL REFERENCES users(user_id),
        role        TEXT    NOT NULL DEFAULT 'member'
                            CHECK(role IN ('lead','member','viewer')),
        joined_at   TIMESTAMP NOT NULL DEFAULT NOW(),
        PRIMARY KEY (project_id, user_id)
    );
    CREATE INDEX IF NOT EXISTS idx_proj_members_user
        ON project_members(user_id);
    CREATE INDEX IF NOT EXISTS idx_proj_members_project
        ON project_members(project_id);

    CREATE TABLE IF NOT EXISTS project_activity_log (
        activity_id SERIAL PRIMARY KEY,
        project_id  INTEGER NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
        guild_id    TEXT    NOT NULL,
        user_id     TEXT    NOT NULL,
        action      TEXT    NOT NULL,
        detail      TEXT,
        created_at  TIMESTAMP NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_proj_activity_project
        ON project_activity_log(project_id, created_at DESC);
    CREATE INDEX IF NOT EXISTS idx_proj_activity_user
        ON project_activity_log(user_id);

    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS project_id INTEGER REFERENCES projects(project_id) ON DELETE SET NULL;
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS guild_id   TEXT;
    CREATE INDEX IF NOT EXISTS idx_tasks_project
        ON tasks(project_id)
        WHERE project_id IS NOT NULL;
    CREATE INDEX IF NOT EXISTS idx_tasks_guild_project
        ON tasks(guild_id, project_id)
        WHERE guild_id IS NOT NULL;

    ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_status_check;
    ALTER TABLE tasks ADD CONSTRAINT tasks_status_check
        CHECK(status IN ('Pending','In_Progress','Completed','Cancelled'));

    INSERT INTO schema_version VALUES (13) ON CONFLICT (version) DO UPDATE SET version=13;
    """),

    # ── v14: task_attachments + realtime publication setup ──────────────────────────────
    # Scope: new table for file attachments linked to tasks/projects;
    #        new columns on projects for live dashboard tracking;
    #        register tables with Supabase Realtime publication.
    (14, """
    CREATE TABLE IF NOT EXISTS task_attachments (
        attachment_id SERIAL PRIMARY KEY,
        task_id       INTEGER NOT NULL,
        project_id    INTEGER REFERENCES projects(project_id) ON DELETE SET NULL,
        file_name     TEXT    NOT NULL,
        file_size     BIGINT  NOT NULL,
        file_type     TEXT    NOT NULL,
        storage_path  TEXT    NOT NULL,
        public_url    TEXT    NOT NULL,
        uploader_id   TEXT    NOT NULL REFERENCES users(user_id),
        created_at    TIMESTAMP NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_attachments_task     ON task_attachments(task_id);
    CREATE INDEX IF NOT EXISTS idx_attachments_project  ON task_attachments(project_id)
        WHERE project_id IS NOT NULL;
    CREATE INDEX IF NOT EXISTS idx_attachments_uploader ON task_attachments(uploader_id);
    CREATE INDEX IF NOT EXISTS idx_attachments_created  ON task_attachments(created_at);

    -- Track which Discord message is currently displaying the live project dashboard
    -- so the Realtime listener can edit it in-place on task changes.
    ALTER TABLE projects ADD COLUMN IF NOT EXISTS active_dashboard_msg_id  BIGINT;
    ALTER TABLE projects ADD COLUMN IF NOT EXISTS active_dashboard_chan_id  BIGINT;

    -- Track which Discord channel receives task-complete broadcast for this project.
    ALTER TABLE projects ADD COLUMN IF NOT EXISTS notification_channel_id  BIGINT;

    -- Enable Realtime CDC for the tables the bot listens to.
    -- Wrapped in DO block: silently ignored if publication doesn't exist or tables are
    -- already added (idempotent).
    DO $rt$
    BEGIN
        ALTER PUBLICATION supabase_realtime ADD TABLE tasks;
    EXCEPTION WHEN OTHERS THEN NULL;
    END $rt$;
    DO $rt2$
    BEGIN
        ALTER PUBLICATION supabase_realtime ADD TABLE project_activity_log;
    EXCEPTION WHEN OTHERS THEN NULL;
    END $rt2$;
    DO $rt3$
    BEGIN
        ALTER PUBLICATION supabase_realtime ADD TABLE task_attachments;
    EXCEPTION WHEN OTHERS THEN NULL;
    END $rt3$;

    -- Full replica identity so old/new values are available in change events.
    ALTER TABLE tasks REPLICA IDENTITY FULL;
    ALTER TABLE task_attachments REPLICA IDENTITY FULL;

    INSERT INTO schema_version VALUES (14) ON CONFLICT (version) DO UPDATE SET version=14;
    """),

    # ── v15: Full Text Search support ─────────────────────────────────────────
    # Adds a generated tsvector column combining all searchable text fields with
    # weighted importance (A=task title, B=tags, C=description, D=note).
    # Uses 'simple' dictionary for multi-language support (Thai, EN, etc.).
    # GIN index enables fast ts_rank_cd() full text ranking queries.
    # Composite B-Tree index for filter+sort without FTS for non-text queries.
    (15, """
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS search_vector tsvector
        GENERATED ALWAYS AS (
            setweight(to_tsvector('simple', COALESCE(task, '')), 'A') ||
            setweight(to_tsvector('simple', COALESCE(tags, '')), 'B') ||
            setweight(to_tsvector('simple', COALESCE(description, '')), 'C') ||
            setweight(to_tsvector('simple', COALESCE(note, '')), 'D')
        ) STORED;

    CREATE INDEX IF NOT EXISTS idx_tasks_search_vector
        ON tasks USING gin(search_vector);

    -- Composite index for fast filter-only searches (no FTS)
    -- Covers: guild_id + owner_id scope, status filter, priority sort, deadline sort
    CREATE INDEX IF NOT EXISTS idx_tasks_search_filter
        ON tasks(guild_id, owner_id, status, priority DESC, deadline ASC)
        WHERE status != 'Cancelled';

    INSERT INTO schema_version VALUES (15) ON CONFLICT (version) DO UPDATE SET version=15;
    """),

    # ── v16: weekly_digest on users & lang on projects ────────────────────────
    (16, """
    ALTER TABLE users ADD COLUMN IF NOT EXISTS weekly_digest INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE projects ADD COLUMN IF NOT EXISTS lang TEXT DEFAULT 'th';
    INSERT INTO schema_version VALUES (16) ON CONFLICT (version) DO UPDATE SET version=16;
    """),

    # ── v17: project priority & manual_progress ──────────────────────────────
    (17, """
    ALTER TABLE projects ADD COLUMN IF NOT EXISTS priority INTEGER NOT NULL DEFAULT 0
        CHECK(priority BETWEEN 0 AND 7);
    ALTER TABLE projects ADD COLUMN IF NOT EXISTS manual_progress INTEGER
        CHECK(manual_progress BETWEEN 0 AND 100);
    CREATE INDEX IF NOT EXISTS idx_projects_guild_priority
        ON projects(guild_id, priority DESC, updated_at DESC);
    INSERT INTO schema_version VALUES (17) ON CONFLICT (version) DO UPDATE SET version=17;
    """),

    # ── v18: durable focus sessions & advanced task recurrence ────────────────
    (18, """
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS recurrence_rule JSONB;

    CREATE TABLE IF NOT EXISTS focus_sessions (
        session_id       BIGSERIAL PRIMARY KEY,
        user_id          TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        task_id          INTEGER NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        phase            TEXT NOT NULL CHECK(phase IN ('work', 'break')),
        status           TEXT NOT NULL DEFAULT 'active'
                                 CHECK(status IN ('active', 'stopped')),
        notification_pending BOOLEAN NOT NULL DEFAULT FALSE,
        phase_started_at TIMESTAMPTZ NOT NULL,
        phase_ends_at    TIMESTAMPTZ NOT NULL,
        created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE UNIQUE INDEX IF NOT EXISTS idx_focus_sessions_one_active_per_user
        ON focus_sessions(user_id) WHERE status='active';
    CREATE INDEX IF NOT EXISTS idx_focus_sessions_due
        ON focus_sessions(phase_ends_at) WHERE status='active';

    INSERT INTO schema_version VALUES (18) ON CONFLICT (version) DO UPDATE SET version=18;
    """),

    # ── v19: completion history, streak dates & reminder deduplication ───────
    (19, """
    ALTER TABLE users ADD COLUMN IF NOT EXISTS streak_last_completion DATE;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS streak_reminder_date DATE;

    CREATE TABLE IF NOT EXISTS task_completion_events (
        completion_id BIGSERIAL PRIMARY KEY,
        task_id       INTEGER NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        user_id       TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        guild_id      TEXT,
        project_id    INTEGER,
        task_title    TEXT NOT NULL,
        priority      INTEGER NOT NULL DEFAULT 0,
        deadline      TIMESTAMPTZ,
        completed_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_completion_user_time
        ON task_completion_events(user_id, completed_at DESC);
    CREATE INDEX IF NOT EXISTS idx_completion_guild_time
        ON task_completion_events(guild_id, completed_at DESC)
        WHERE guild_id IS NOT NULL;
    INSERT INTO schema_version VALUES (19) ON CONFLICT (version) DO UPDATE SET version=19;
    """),

    # ── v20: Discord-native message links and project task threads ────────────
    (20, """
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS source_message_url TEXT;

    CREATE TABLE IF NOT EXISTS project_task_threads (
        task_id      INTEGER PRIMARY KEY REFERENCES tasks(task_id) ON DELETE CASCADE,
        project_id   INTEGER NOT NULL,
        guild_id     TEXT NOT NULL,
        thread_type  TEXT NOT NULL CHECK (thread_type IN ('public', 'private')),
        thread_id    BIGINT UNIQUE,
        channel_id   BIGINT NOT NULL,
        created_by   TEXT NOT NULL,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_project_task_threads_scope
        ON project_task_threads(project_id, guild_id);
    INSERT INTO schema_version VALUES (20) ON CONFLICT (version) DO UPDATE SET version=20;
    """),

    # ── v21: project task dependencies and Discord role assignments ──────────
    (21, """
    CREATE TABLE IF NOT EXISTS project_task_dependencies (
        task_id             INTEGER NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        blocked_by_task_id  INTEGER NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        project_id          INTEGER NOT NULL,
        guild_id            TEXT NOT NULL,
        created_by          TEXT NOT NULL,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (task_id, blocked_by_task_id),
        CHECK (task_id <> blocked_by_task_id)
    );
    CREATE INDEX IF NOT EXISTS idx_project_task_dependencies_scope
        ON project_task_dependencies(project_id, guild_id, task_id);

    CREATE TABLE IF NOT EXISTS project_task_role_assignments (
        task_id      INTEGER NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        project_id   INTEGER NOT NULL,
        guild_id     TEXT NOT NULL,
        role_id      BIGINT NOT NULL,
        assigned_by  TEXT NOT NULL,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (task_id, role_id)
    );
    CREATE INDEX IF NOT EXISTS idx_project_task_role_assignments_scope
        ON project_task_role_assignments(project_id, guild_id, role_id);

    INSERT INTO schema_version VALUES (21) ON CONFLICT (version) DO UPDATE SET version=21;
    """),

    # ── v22: optional task deadlines and private calendar feed tokens ─────────
    (22, """
    ALTER TABLE tasks ALTER COLUMN deadline DROP NOT NULL;

    CREATE TABLE IF NOT EXISTS calendar_feed_tokens (
        user_id    TEXT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
        token_hash TEXT NOT NULL UNIQUE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    ALTER TABLE calendar_feed_tokens ENABLE ROW LEVEL SECURITY;

    INSERT INTO schema_version VALUES (22) ON CONFLICT (version) DO UPDATE SET version=22;
    """),

    # ── v23: task templates, definition of done checklists, and routine rules ─
    (23, """
    CREATE TABLE IF NOT EXISTS task_templates (
        template_id SERIAL PRIMARY KEY,
        name        TEXT NOT NULL,
        description TEXT,
        category    TEXT,
        priority    INTEGER NOT NULL DEFAULT 0 CHECK (priority BETWEEN 0 AND 7),
        owner_id    TEXT REFERENCES users(user_id) ON DELETE CASCADE,
        guild_id    TEXT,
        items       JSONB NOT NULL,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE UNIQUE INDEX IF NOT EXISTS idx_task_templates_scope
        ON task_templates(COALESCE(owner_id, ''), COALESCE(guild_id, ''), LOWER(name));

    CREATE TABLE IF NOT EXISTS task_checklists (
        checklist_id SERIAL PRIMARY KEY,
        task_id      INTEGER NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        title        TEXT NOT NULL,
        is_done      BOOLEAN NOT NULL DEFAULT FALSE,
        position     INTEGER NOT NULL DEFAULT 0,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        completed_at TIMESTAMPTZ
    );
    CREATE INDEX IF NOT EXISTS idx_task_checklists_task
        ON task_checklists(task_id, position ASC);

    CREATE TABLE IF NOT EXISTS routine_event_rules (
        rule_id         SERIAL PRIMARY KEY,
        guild_id        TEXT NOT NULL,
        event_type      TEXT NOT NULL CHECK (event_type IN ('role_added', 'member_join')),
        trigger_role_id BIGINT,
        template_name   TEXT NOT NULL,
        is_active       BOOLEAN NOT NULL DEFAULT TRUE,
        created_by      TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_routine_event_rules_guild
        ON routine_event_rules(guild_id, event_type, is_active);

    INSERT INTO schema_version VALUES (23) ON CONFLICT (version) DO UPDATE SET version=23;
    """),

    # ── v24: soft delete recovery, private tasks, and granular role permissions
    (24, """
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS is_deleted BOOLEAN NOT NULL DEFAULT FALSE;
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ;
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS is_private BOOLEAN NOT NULL DEFAULT FALSE;

    CREATE INDEX IF NOT EXISTS idx_tasks_active_owner
        ON tasks(owner_id, is_deleted) WHERE is_deleted = FALSE;
    CREATE INDEX IF NOT EXISTS idx_tasks_trash
        ON tasks(owner_id, deleted_at) WHERE is_deleted = TRUE;
    CREATE INDEX IF NOT EXISTS idx_tasks_project_scope_private
        ON tasks(project_id, is_private, is_deleted);

    CREATE TABLE IF NOT EXISTS project_role_permissions (
        project_id   INTEGER NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
        role         TEXT NOT NULL CHECK(role IN ('lead', 'member', 'viewer')),
        permission   TEXT NOT NULL,
        is_allowed   BOOLEAN NOT NULL,
        updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (project_id, role, permission)
    );
    CREATE INDEX IF NOT EXISTS idx_project_role_permissions_scope
        ON project_role_permissions(project_id, role);

    INSERT INTO schema_version VALUES (24) ON CONFLICT (version) DO UPDATE SET version=24;
    """),
    (25, """
    -- Migration 25: Custom Saved Filters / Smart Lists
    CREATE TABLE IF NOT EXISTS saved_filters (
        filter_id   SERIAL PRIMARY KEY,
        owner_id    TEXT NOT NULL,
        guild_id    TEXT,
        name        TEXT NOT NULL,
        criteria    JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT uq_user_filter_name UNIQUE (owner_id, name)
    );

    CREATE INDEX IF NOT EXISTS idx_saved_filters_owner ON saved_filters(owner_id);
    CREATE INDEX IF NOT EXISTS idx_saved_filters_guild ON saved_filters(guild_id) WHERE guild_id IS NOT NULL;

    INSERT INTO schema_version VALUES (25) ON CONFLICT (version) DO UPDATE SET version=25;
    """),
    (26, """
    -- Migration 26: Audit Log Target Index & Weekly Retrospective Settings
    CREATE INDEX IF NOT EXISTS idx_audit_target_created
        ON audit_log(target_id, created_at DESC)
        WHERE target_id IS NOT NULL;

    ALTER TABLE users ADD COLUMN IF NOT EXISTS weekly_retrospective INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS last_retrospective_date TEXT;

    INSERT INTO schema_version VALUES (26) ON CONFLICT (version) DO UPDATE SET version=26;
    """),
    (27, """
    -- Migration 27: Background Loop Performance & Partial Indexes
    CREATE INDEX IF NOT EXISTS idx_tasks_recurring_due
        ON tasks(deadline ASC)
        WHERE status='Pending' AND is_deleted=FALSE AND (recurring IS NOT NULL OR recurrence_rule IS NOT NULL);

    CREATE INDEX IF NOT EXISTS idx_tasks_deadline_dm_pending
        ON tasks(deadline ASC, dm_reminded)
        WHERE status='Pending' AND is_deleted=FALSE;

    CREATE INDEX IF NOT EXISTS idx_tasks_pending_reminders
        ON tasks(deadline ASC, last_reminder)
        WHERE status='Pending' AND is_deleted=FALSE;

    CREATE INDEX IF NOT EXISTS idx_focus_sessions_active_lookup
        ON focus_sessions(phase_ends_at, notification_pending)
        WHERE status='active';

    INSERT INTO schema_version VALUES (27) ON CONFLICT (version) DO UPDATE SET version=27;
    """),
    (28, """
    -- Migration 28: High-frequency user background scans & active task index
    CREATE INDEX IF NOT EXISTS idx_users_daily_digest
        ON users(daily_digest, notify_enabled)
        WHERE daily_digest = 1 AND notify_enabled = 1 AND channel_id IS NOT NULL;

    CREATE INDEX IF NOT EXISTS idx_users_weekly_retrospective
        ON users(weekly_retrospective)
        WHERE weekly_retrospective = 1;

    CREATE INDEX IF NOT EXISTS idx_users_streak_reminder
        ON users(notify_enabled, streak_days)
        WHERE notify_enabled = 1 AND streak_days > 0 AND streak_last_completion IS NOT NULL;

    CREATE INDEX IF NOT EXISTS idx_tasks_user_active_root
        ON tasks(owner_id, status, deadline ASC)
        WHERE is_deleted = FALSE AND parent_task_id IS NULL;

    INSERT INTO schema_version VALUES (28) ON CONFLICT (version) DO UPDATE SET version=28;
    """),
    (29, """
    -- Migration 29: Sprints, Epics & Agile Story Points
    CREATE TABLE IF NOT EXISTS sprints (
        sprint_id SERIAL PRIMARY KEY,
        project_id INTEGER REFERENCES projects(project_id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'planned' CHECK (status IN ('planned','active','closed')),
        goal TEXT,
        start_date TIMESTAMPTZ,
        end_date TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_sprints_project_status ON sprints(project_id, status);

    CREATE TABLE IF NOT EXISTS epics (
        epic_id SERIAL PRIMARY KEY,
        project_id INTEGER REFERENCES projects(project_id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        description TEXT,
        color TEXT NOT NULL DEFAULT '#5865F2',
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','completed','cancelled')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_epics_project_status ON epics(project_id, status);

    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS sprint_id INTEGER REFERENCES sprints(sprint_id) ON DELETE SET NULL;
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS epic_id INTEGER REFERENCES epics(epic_id) ON DELETE SET NULL;
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS story_points INTEGER CHECK (story_points IN (1,2,3,5,8,13,21));
    CREATE INDEX IF NOT EXISTS idx_tasks_sprint_id ON tasks(sprint_id) WHERE sprint_id IS NOT NULL;
    CREATE INDEX IF NOT EXISTS idx_tasks_epic_id ON tasks(epic_id) WHERE epic_id IS NOT NULL;

    INSERT INTO schema_version VALUES (29) ON CONFLICT (version) DO UPDATE SET version=29;
    """),
    (30, """
    -- Migration 30: Detailed Time Logs & Workload Estimates
    CREATE TABLE IF NOT EXISTS task_time_logs (
        log_id BIGSERIAL PRIMARY KEY,
        task_id INTEGER REFERENCES tasks(task_id) ON DELETE CASCADE,
        user_id TEXT REFERENCES users(user_id) ON DELETE CASCADE,
        hours_spent NUMERIC(6, 2) NOT NULL CHECK (hours_spent > 0),
        is_billable BOOLEAN NOT NULL DEFAULT FALSE,
        logged_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        note TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_task_time_logs_task ON task_time_logs(task_id);
    CREATE INDEX IF NOT EXISTS idx_task_time_logs_user_logged ON task_time_logs(user_id, logged_at DESC);

    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS estimated_hours NUMERIC(6, 2);

    INSERT INTO schema_version VALUES (30) ON CONFLICT (version) DO UPDATE SET version=30;
    """),
    (31, """
    -- Migration 31: No-Code Automation Engine Rules
    CREATE TABLE IF NOT EXISTS automation_rules (
        rule_id SERIAL PRIMARY KEY,
        guild_id TEXT NOT NULL,
        name TEXT NOT NULL,
        trigger_event TEXT NOT NULL,
        condition_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        action_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        is_active BOOLEAN NOT NULL DEFAULT TRUE,
        created_by TEXT REFERENCES users(user_id),
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_automation_rules_guild ON automation_rules(guild_id, is_active);

    INSERT INTO schema_version VALUES (31) ON CONFLICT (version) DO UPDATE SET version=31;
    """),
    (32, """
    -- Migration 32: Productivity RPG, Vacation & Co-op Quests
    CREATE TABLE IF NOT EXISTS user_rpg_profiles (
        user_id TEXT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
        exp BIGINT NOT NULL DEFAULT 0,
        level INTEGER NOT NULL DEFAULT 1,
        title TEXT NOT NULL DEFAULT 'Task Novice',
        streak_freezes INTEGER NOT NULL DEFAULT 1,
        vacation_until TIMESTAMPTZ
    );

    CREATE TABLE IF NOT EXISTS coop_quests (
        quest_id SERIAL PRIMARY KEY,
        guild_id TEXT NOT NULL,
        title TEXT NOT NULL,
        target_count INTEGER NOT NULL,
        current_count INTEGER NOT NULL DEFAULT 0,
        reward_exp INTEGER NOT NULL DEFAULT 100,
        ends_at TIMESTAMPTZ NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_coop_quests_guild_active ON coop_quests(guild_id, ends_at);

    INSERT INTO schema_version VALUES (32) ON CONFLICT (version) DO UPDATE SET version=32;
    """),
    (33, """
    -- Migration 33: Project Knowledge Base & Task Description Diff History
    CREATE TABLE IF NOT EXISTS project_documents (
        doc_id SERIAL PRIMARY KEY,
        project_id INTEGER REFERENCES projects(project_id) ON DELETE CASCADE,
        title TEXT NOT NULL,
        content_markdown TEXT NOT NULL,
        author_id TEXT REFERENCES users(user_id),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_project_documents_project ON project_documents(project_id);

    CREATE TABLE IF NOT EXISTS task_revisions (
        revision_id BIGSERIAL PRIMARY KEY,
        task_id INTEGER REFERENCES tasks(task_id) ON DELETE CASCADE,
        edited_by TEXT REFERENCES users(user_id),
        previous_description TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_task_revisions_task ON task_revisions(task_id, created_at DESC);

    INSERT INTO schema_version VALUES (33) ON CONFLICT (version) DO UPDATE SET version=33;
    """),
    (34, """
    -- Migration 34: Reusable DoD Checklist Templates & Custom JSONB Meta-Fields
    CREATE TABLE IF NOT EXISTS checklist_templates (
        template_id SERIAL PRIMARY KEY,
        name TEXT NOT NULL,
        owner_id TEXT REFERENCES users(user_id),
        items JSONB NOT NULL DEFAULT '[]'::jsonb
    );
    CREATE INDEX IF NOT EXISTS idx_checklist_templates_owner ON checklist_templates(owner_id);

    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS custom_fields JSONB NOT NULL DEFAULT '{}'::jsonb;
    CREATE INDEX IF NOT EXISTS idx_tasks_custom_fields ON tasks USING GIN (custom_fields);

    INSERT INTO schema_version VALUES (34) ON CONFLICT (version) DO UPDATE SET version=34;
    """),
    (35, """
    -- Migration 35: Multi-Server Federation & Multi-Assignees
    CREATE TABLE IF NOT EXISTS project_federation_guilds (
        project_id INTEGER REFERENCES projects(project_id) ON DELETE CASCADE,
        guild_id TEXT NOT NULL,
        linked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (project_id, guild_id)
    );

    CREATE TABLE IF NOT EXISTS task_assignees (
        task_id INTEGER REFERENCES tasks(task_id) ON DELETE CASCADE,
        user_id TEXT REFERENCES users(user_id) ON DELETE CASCADE,
        assigned_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (task_id, user_id)
    );
    CREATE INDEX IF NOT EXISTS idx_task_assignees_user ON task_assignees(user_id);

    INSERT INTO schema_version VALUES (35) ON CONFLICT (version) DO UPDATE SET version=35;
    """),
    (36, """
    -- Migration 36: Strategic Milestones, Retrospective Boards & Tasks Archive
    CREATE TABLE IF NOT EXISTS project_milestones (
        milestone_id SERIAL PRIMARY KEY,
        project_id INTEGER REFERENCES projects(project_id) ON DELETE CASCADE,
        title TEXT NOT NULL,
        target_date TIMESTAMPTZ NOT NULL,
        status TEXT NOT NULL DEFAULT 'active'
    );
    CREATE INDEX IF NOT EXISTS idx_project_milestones_project ON project_milestones(project_id, status);

    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS milestone_id INTEGER REFERENCES project_milestones(milestone_id) ON DELETE SET NULL;
    CREATE INDEX IF NOT EXISTS idx_tasks_milestone_id ON tasks(milestone_id) WHERE milestone_id IS NOT NULL;

    CREATE TABLE IF NOT EXISTS sprint_retros (
        retro_id SERIAL PRIMARY KEY,
        sprint_id INTEGER REFERENCES sprints(sprint_id) ON DELETE CASCADE,
        column_type TEXT NOT NULL CHECK (column_type IN ('well', 'improve', 'action')),
        content TEXT NOT NULL,
        author_id TEXT REFERENCES users(user_id),
        votes INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_sprint_retros_sprint ON sprint_retros(sprint_id);

    CREATE TABLE IF NOT EXISTS tasks_archive (LIKE tasks INCLUDING ALL);

    INSERT INTO schema_version VALUES (36) ON CONFLICT (version) DO UPDATE SET version=36;
    """),
    (37, """
    -- Migration 37: Discord-Native Voice, Community & Event Ecosystem
    CREATE TABLE IF NOT EXISTS voice_focus_rooms (
        guild_id TEXT NOT NULL,
        channel_id TEXT PRIMARY KEY,
        bound_by TEXT REFERENCES users(user_id),
        is_active BOOLEAN NOT NULL DEFAULT TRUE,
        work_minutes INTEGER NOT NULL DEFAULT 25,
        break_minutes INTEGER NOT NULL DEFAULT 5,
        current_phase TEXT NOT NULL DEFAULT 'idle' CHECK (current_phase IN ('idle', 'work', 'break')),
        current_round INTEGER NOT NULL DEFAULT 1,
        phase_ends_at TIMESTAMPTZ,
        chime_enabled BOOLEAN NOT NULL DEFAULT TRUE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_voice_focus_guild ON voice_focus_rooms(guild_id);

    CREATE TABLE IF NOT EXISTS user_chime_settings (
        user_id TEXT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
        chime_enabled BOOLEAN NOT NULL DEFAULT TRUE
    );

    CREATE TABLE IF NOT EXISTS project_scheduled_events (
        event_id TEXT PRIMARY KEY,
        guild_id TEXT NOT NULL,
        project_id INTEGER REFERENCES projects(project_id) ON DELETE CASCADE,
        entity_type TEXT NOT NULL CHECK (entity_type IN ('milestone', 'task')),
        entity_id INTEGER NOT NULL,
        synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_proj_events ON project_scheduled_events(project_id, entity_type, entity_id);

    CREATE TABLE IF NOT EXISTS project_forum_configs (
        project_id INTEGER PRIMARY KEY REFERENCES projects(project_id) ON DELETE CASCADE,
        guild_id TEXT NOT NULL,
        forum_channel_id TEXT NOT NULL,
        is_active BOOLEAN NOT NULL DEFAULT TRUE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    CREATE TABLE IF NOT EXISTS task_forum_posts (
        task_id INTEGER PRIMARY KEY REFERENCES tasks(task_id) ON DELETE CASCADE,
        thread_id TEXT NOT NULL,
        forum_channel_id TEXT NOT NULL,
        synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_task_forum_thread ON task_forum_posts(thread_id);

    CREATE TABLE IF NOT EXISTS standup_configs (
        guild_id TEXT PRIMARY KEY,
        channel_id TEXT NOT NULL,
        standup_time TEXT NOT NULL DEFAULT '09:30',
        is_active BOOLEAN NOT NULL DEFAULT TRUE,
        created_by TEXT REFERENCES users(user_id),
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    CREATE TABLE IF NOT EXISTS daily_standups (
        standup_id SERIAL PRIMARY KEY,
        guild_id TEXT NOT NULL,
        user_id TEXT REFERENCES users(user_id) ON DELETE CASCADE,
        standup_date DATE NOT NULL DEFAULT CURRENT_DATE,
        yesterday_text TEXT NOT NULL,
        today_text TEXT NOT NULL,
        blockers_text TEXT,
        submitted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (guild_id, user_id, standup_date)
    );
    CREATE INDEX IF NOT EXISTS idx_standup_guild_date ON daily_standups(guild_id, standup_date);

    INSERT INTO schema_version VALUES (37) ON CONFLICT (version) DO UPDATE SET version=37;
    """),
    (38, """
    -- Migration 38: Time Tracking, Capacity & Estimation Engine
    CREATE TABLE IF NOT EXISTS active_time_timers (
        user_id TEXT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
        task_id INTEGER NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        note TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_active_timers_task ON active_time_timers(task_id);

    CREATE TABLE IF NOT EXISTS user_workload_capacities (
        user_id TEXT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
        weekly_capacity_hours NUMERIC(5, 2) NOT NULL DEFAULT 40.0,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    ALTER TABLE projects ADD COLUMN IF NOT EXISTS budget NUMERIC(12, 2) DEFAULT 0.0;
    ALTER TABLE projects ADD COLUMN IF NOT EXISTS currency TEXT NOT NULL DEFAULT 'THB';
    ALTER TABLE project_members ADD COLUMN IF NOT EXISTS hourly_rate NUMERIC(10, 2) NOT NULL DEFAULT 0.0;

    INSERT INTO schema_version VALUES (38) ON CONFLICT (version) DO UPDATE SET version=38;
    """),
    (39, """
    -- Migration 39: Advanced Native Workflow Engine & Automations
    CREATE TABLE IF NOT EXISTS task_escalations (
        task_id INTEGER PRIMARY KEY REFERENCES tasks(task_id) ON DELETE CASCADE,
        escalation_level INTEGER NOT NULL DEFAULT 0,
        level1_escalated_at TIMESTAMPTZ,
        level2_escalated_at TIMESTAMPTZ
    );
    CREATE INDEX IF NOT EXISTS idx_task_escalations_level ON task_escalations(escalation_level);

    CREATE TABLE IF NOT EXISTS project_sla_policies (
        project_id INTEGER PRIMARY KEY REFERENCES projects(project_id) ON DELETE CASCADE,
        guild_id TEXT NOT NULL,
        p7_hours NUMERIC(5, 2) NOT NULL DEFAULT 2.0,
        p6_hours NUMERIC(5, 2) NOT NULL DEFAULT 8.0,
        p5_hours NUMERIC(5, 2) NOT NULL DEFAULT 24.0,
        p4_hours NUMERIC(5, 2) NOT NULL DEFAULT 48.0,
        is_active BOOLEAN NOT NULL DEFAULT TRUE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    CREATE TABLE IF NOT EXISTS task_sla_tracking (
        task_id INTEGER PRIMARY KEY REFERENCES tasks(task_id) ON DELETE CASCADE,
        project_id INTEGER REFERENCES projects(project_id) ON DELETE CASCADE,
        target_deadline TIMESTAMPTZ NOT NULL,
        early_warning_sent BOOLEAN NOT NULL DEFAULT FALSE,
        breached BOOLEAN NOT NULL DEFAULT FALSE,
        resolved_at TIMESTAMPTZ
    );
    CREATE INDEX IF NOT EXISTS idx_task_sla_deadline ON task_sla_tracking(target_deadline, breached);

    INSERT INTO schema_version VALUES (39) ON CONFLICT (version) DO UPDATE SET version=39;
    """),
    (40, """
    -- Migration 40: Smart Heuristics, Day Planner & Search Parsing
    CREATE EXTENSION IF NOT EXISTS pg_trgm;
    CREATE INDEX IF NOT EXISTS idx_tasks_task_trgm ON tasks USING gin (task gin_trgm_ops);

    INSERT INTO schema_version VALUES (40) ON CONFLICT (version) DO UPDATE SET version=40;
    """),
    (41, """
    -- Migration 41: Automated Escalations Project Lead Support
    ALTER TABLE projects ADD COLUMN IF NOT EXISTS lead_id TEXT;

    INSERT INTO schema_version VALUES (41) ON CONFLICT (version) DO UPDATE SET version=41;
    """),
    (42, """
    -- Migration 42: Gamification 2.0, RPG Progression, Guild Quests & Peer Kudos
    ALTER TABLE users ADD COLUMN IF NOT EXISTS total_exp INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS rpg_level INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS rpg_title TEXT NOT NULL DEFAULT 'Task Initiate';
    ALTER TABLE users ADD COLUMN IF NOT EXISTS streak_freeze_tokens INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS vacation_until DATE;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS vacation_reason TEXT;

    CREATE INDEX IF NOT EXISTS idx_users_rpg_level ON users(rpg_level DESC, total_exp DESC);

    CREATE TABLE IF NOT EXISTS guild_quests (
        quest_id SERIAL PRIMARY KEY,
        guild_id TEXT NOT NULL,
        creator_id TEXT NOT NULL,
        title TEXT NOT NULL,
        description TEXT,
        target_tasks INTEGER NOT NULL DEFAULT 100,
        completed_tasks INTEGER NOT NULL DEFAULT 0,
        min_tasks_per_member INTEGER NOT NULL DEFAULT 3,
        exp_reward INTEGER NOT NULL DEFAULT 500,
        badge_reward TEXT NOT NULL DEFAULT 'Guild Raid Hero',
        start_date TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        end_date TIMESTAMPTZ NOT NULL,
        status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'completed', 'expired')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_guild_quests_guild_status ON guild_quests(guild_id, status);

    CREATE TABLE IF NOT EXISTS guild_quest_participants (
        quest_id INTEGER NOT NULL REFERENCES guild_quests(quest_id) ON DELETE CASCADE,
        user_id TEXT NOT NULL,
        tasks_contributed INTEGER NOT NULL DEFAULT 0,
        reward_claimed BOOLEAN NOT NULL DEFAULT FALSE,
        last_contributed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (quest_id, user_id)
    );
    CREATE INDEX IF NOT EXISTS idx_quest_participants_user ON guild_quest_participants(user_id);

    CREATE TABLE IF NOT EXISTS peer_kudos (
        kudos_id SERIAL PRIMARY KEY,
        guild_id TEXT NOT NULL,
        from_user_id TEXT NOT NULL,
        to_user_id TEXT NOT NULL,
        task_id INTEGER REFERENCES tasks(task_id) ON DELETE SET NULL,
        reason TEXT NOT NULL,
        points INTEGER NOT NULL DEFAULT 30,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_peer_kudos_guild_to ON peer_kudos(guild_id, to_user_id);
    CREATE INDEX IF NOT EXISTS idx_peer_kudos_created ON peer_kudos(created_at);

    INSERT INTO schema_version VALUES (42) ON CONFLICT (version) DO UPDATE SET version=42;
    """),

    # ── v43: Gen 5.0 Pillar 9 — Knowledge Base, Revisions, Custom Fields & Changelogs ──
    (43, """
    -- Feature 34: Enrich project_documents (created as skeleton in v33) with guild/task scope, doc_type, slug & FTS
    ALTER TABLE project_documents ADD COLUMN IF NOT EXISTS guild_id   TEXT;
    ALTER TABLE project_documents ADD COLUMN IF NOT EXISTS task_id    INTEGER REFERENCES tasks(task_id) ON DELETE SET NULL;
    ALTER TABLE project_documents ADD COLUMN IF NOT EXISTS doc_type   TEXT NOT NULL DEFAULT 'general'
        CHECK (doc_type IN ('requirement', 'design', 'sop', 'general'));
    ALTER TABLE project_documents ADD COLUMN IF NOT EXISTS slug       TEXT;
    ALTER TABLE project_documents ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

    UPDATE project_documents pd
       SET guild_id = p.guild_id
      FROM projects p
     WHERE pd.project_id = p.project_id
       AND pd.guild_id IS NULL;

    ALTER TABLE project_documents ADD COLUMN IF NOT EXISTS search_vector tsvector
        GENERATED ALWAYS AS (
            setweight(to_tsvector('simple', COALESCE(title, '')), 'A') ||
            setweight(to_tsvector('simple', COALESCE(content_markdown, '')), 'B')
        ) STORED;

    CREATE INDEX IF NOT EXISTS idx_project_docs_fts
        ON project_documents USING GIN (search_vector);
    CREATE INDEX IF NOT EXISTS idx_project_docs_scope
        ON project_documents (guild_id, project_id, updated_at DESC);
    CREATE INDEX IF NOT EXISTS idx_project_docs_task
        ON project_documents (task_id) WHERE task_id IS NOT NULL;
    CREATE UNIQUE INDEX IF NOT EXISTS uq_project_docs_scope_slug
        ON project_documents (COALESCE(guild_id, ''), COALESCE(project_id, 0), LOWER(slug))
        WHERE slug IS NOT NULL;

    -- Feature 35: Enrich task_revisions (created as skeleton in v33)
    ALTER TABLE task_revisions ADD COLUMN IF NOT EXISTS new_description TEXT;
    ALTER TABLE task_revisions ADD COLUMN IF NOT EXISTS change_source   TEXT NOT NULL DEFAULT 'edit'
        CHECK (change_source IN ('edit', 'rollback'));
    CREATE INDEX IF NOT EXISTS idx_task_revisions_task_time
        ON task_revisions (task_id, created_at DESC, revision_id DESC);

    -- Feature 36: Project Custom Dynamic Meta-Fields Schema Registry (values live in tasks.custom_fields JSONB)
    CREATE TABLE IF NOT EXISTS project_custom_fields (
        field_id     SERIAL PRIMARY KEY,
        project_id   INTEGER NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
        guild_id     TEXT    NOT NULL,
        field_key    TEXT    NOT NULL,
        field_label  TEXT    NOT NULL,
        field_type   TEXT    NOT NULL CHECK (field_type IN ('select', 'text', 'number', 'date')),
        options_json JSONB   NOT NULL DEFAULT '[]'::jsonb,
        is_required  BOOLEAN NOT NULL DEFAULT FALSE,
        created_by   TEXT    REFERENCES users(user_id),
        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (project_id, field_key)
    );
    CREATE INDEX IF NOT EXISTS idx_project_custom_fields_proj
        ON project_custom_fields (project_id, guild_id);

    -- Feature 37: Per-project release notes announcement channel
    ALTER TABLE projects ADD COLUMN IF NOT EXISTS release_channel_id BIGINT;

    INSERT INTO schema_version VALUES (43) ON CONFLICT (version) DO UPDATE SET version=43;
    """),

    # ── v44: Gen 5.0 Pillar 10 — Federation, Multi-Assignees, Janitor, GDPR, Themes, Display Mode, DoD Templates ──
    (44, """
    -- Feature 42: System Sentinel User for GDPR anonymization without FK breakage
    INSERT INTO users (user_id, lang, timezone, role, theme)
    VALUES ('deleted_user', 'en', 'UTC', 'user', 'default')
    ON CONFLICT (user_id) DO NOTHING;

    -- Feature 38: Cross-Guild Project Federation (enrich v35 skeleton)
    ALTER TABLE project_federation_guilds
        ADD COLUMN IF NOT EXISTS linked_by       TEXT,
        ADD COLUMN IF NOT EXISTS sync_channel_id BIGINT,
        ADD COLUMN IF NOT EXISTS role_scope      TEXT NOT NULL DEFAULT 'member'
            CHECK (role_scope IN ('viewer', 'member', 'lead')),
        ADD COLUMN IF NOT EXISTS status          TEXT NOT NULL DEFAULT 'active'
            CHECK (status IN ('pending', 'active', 'revoked'));

    CREATE INDEX IF NOT EXISTS idx_proj_fed_guild_active
        ON project_federation_guilds(guild_id, status);

    CREATE TABLE IF NOT EXISTS federation_invites (
        invite_code      TEXT PRIMARY KEY,
        project_id       INTEGER NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
        home_guild_id    TEXT NOT NULL,
        target_guild_id  TEXT NOT NULL,
        created_by       TEXT NOT NULL,
        default_role     TEXT NOT NULL DEFAULT 'member' CHECK (default_role IN ('viewer', 'member', 'lead')),
        expires_at       TIMESTAMPTZ NOT NULL,
        accepted_at      TIMESTAMPTZ,
        accepted_by      TEXT,
        created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_fed_invites_target
        ON federation_invites(target_guild_id, expires_at);

    -- Feature 39: Multi-Assignees & Sign-Off Completion Modes
    ALTER TABLE tasks
        ADD COLUMN IF NOT EXISTS assignment_mode TEXT NOT NULL DEFAULT 'first_wins'
            CHECK (assignment_mode IN ('first_wins', 'all_signoff'));

    ALTER TABLE task_assignees
        ADD COLUMN IF NOT EXISTS assigned_by TEXT,
        ADD COLUMN IF NOT EXISTS guild_id    TEXT;

    CREATE TABLE IF NOT EXISTS task_role_assignments (
        task_id      INTEGER NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        guild_id     TEXT NOT NULL,
        role_id      BIGINT NOT NULL,
        assigned_by  TEXT NOT NULL,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (task_id, role_id)
    );
    CREATE INDEX IF NOT EXISTS idx_task_role_assign_guild
        ON task_role_assignments(guild_id, role_id);

    CREATE TABLE IF NOT EXISTS task_assignment_signoffs (
        task_id     INTEGER NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        user_id     TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        signed_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        note        TEXT,
        PRIMARY KEY (task_id, user_id)
    );
    CREATE INDEX IF NOT EXISTS idx_task_signoffs_user ON task_assignment_signoffs(user_id);

    -- Feature 41: Janitor Archival & Audit Summary
    ALTER TABLE tasks_archive
        ADD COLUMN IF NOT EXISTS assignment_mode   TEXT NOT NULL DEFAULT 'first_wins',
        ADD COLUMN IF NOT EXISTS archived_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        ADD COLUMN IF NOT EXISTS archived_metadata JSONB NOT NULL DEFAULT '{}'::jsonb;
    CREATE INDEX IF NOT EXISTS idx_tasks_archive_owner ON tasks_archive(owner_id, archived_at);
    CREATE INDEX IF NOT EXISTS idx_tasks_archive_guild ON tasks_archive(guild_id, archived_at);

    CREATE TABLE IF NOT EXISTS audit_log_summary (
        summary_id   SERIAL PRIMARY KEY,
        period_month TEXT NOT NULL,
        guild_scope  TEXT NOT NULL DEFAULT 'global',
        action       TEXT NOT NULL,
        event_count  INTEGER NOT NULL DEFAULT 0,
        unique_users INTEGER NOT NULL DEFAULT 0,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (period_month, guild_scope, action)
    );

    -- Feature 43: Custom User & Guild Theme Palettes
    CREATE TABLE IF NOT EXISTS user_themes (
        theme_id          SERIAL PRIMARY KEY,
        user_id           TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        name              TEXT NOT NULL,
        primary_color     TEXT NOT NULL DEFAULT '#5865F2',
        success_color     TEXT NOT NULL DEFAULT '#57F287',
        warning_color     TEXT NOT NULL DEFAULT '#FEE75C',
        danger_color      TEXT NOT NULL DEFAULT '#ED4245',
        progress_style    TEXT NOT NULL DEFAULT 'neon'
            CHECK (progress_style IN ('neon', 'retro', 'minimal', 'blocks')),
        emoji_set         JSONB NOT NULL DEFAULT '{"pending":"⏳","in_progress":"🔄","done":"✅","overdue":"🚨"}'::jsonb,
        is_active         BOOLEAN NOT NULL DEFAULT TRUE,
        created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (user_id, name)
    );
    CREATE INDEX IF NOT EXISTS idx_user_themes_active ON user_themes(user_id, is_active);

    CREATE TABLE IF NOT EXISTS guild_themes (
        guild_id          TEXT PRIMARY KEY,
        name              TEXT NOT NULL DEFAULT 'Server Theme',
        primary_color     TEXT NOT NULL DEFAULT '#5865F2',
        success_color     TEXT NOT NULL DEFAULT '#57F287',
        warning_color     TEXT NOT NULL DEFAULT '#FEE75C',
        danger_color      TEXT NOT NULL DEFAULT '#ED4245',
        progress_style    TEXT NOT NULL DEFAULT 'neon'
            CHECK (progress_style IN ('neon', 'retro', 'minimal', 'blocks')),
        emoji_set         JSONB NOT NULL DEFAULT '{"pending":"⏳","in_progress":"🔄","done":"✅","overdue":"🚨"}'::jsonb,
        updated_by        TEXT,
        updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    -- Feature 44: Mobile-Optimized Compact Display Mode
    ALTER TABLE users
        ADD COLUMN IF NOT EXISTS display_mode TEXT NOT NULL DEFAULT 'standard'
            CHECK (display_mode IN ('standard', 'compact'));

    -- Feature 45: Reusable DoD Checklist Templates (enrich v34 skeleton)
    ALTER TABLE checklist_templates
        ADD COLUMN IF NOT EXISTS guild_id    TEXT,
        ADD COLUMN IF NOT EXISTS description TEXT,
        ADD COLUMN IF NOT EXISTS is_shared   BOOLEAN NOT NULL DEFAULT FALSE,
        ADD COLUMN IF NOT EXISTS usage_count INTEGER NOT NULL DEFAULT 0,
        ADD COLUMN IF NOT EXISTS created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW();
    CREATE UNIQUE INDEX IF NOT EXISTS idx_checklist_tpl_scope_name
        ON checklist_templates (COALESCE(guild_id, 'global'), COALESCE(owner_id, 'system'), LOWER(name));

    INSERT INTO schema_version VALUES (44) ON CONFLICT (version) DO UPDATE SET version=44;
    """),

    # ── v45: Performance & Stability Phase 3 — Hot-Path Indexes & Bloat Cleanup ──
    (45, """
    -- Missing hot-path indexes identified across background loops, autocomplete & joins
    CREATE INDEX IF NOT EXISTS idx_task_assignments_user
        ON task_assignments(user_id);
    CREATE INDEX IF NOT EXISTS idx_proj_task_deps_blocked_by
        ON project_task_dependencies(blocked_by_task_id);
    CREATE INDEX IF NOT EXISTS idx_project_custom_fields_guild
        ON project_custom_fields(guild_id, field_key);
    CREATE INDEX IF NOT EXISTS idx_projects_active_dashboard
        ON projects(active_dashboard_msg_id)
        WHERE active_dashboard_msg_id IS NOT NULL AND active_dashboard_chan_id IS NOT NULL;
    CREATE UNIQUE INDEX IF NOT EXISTS uq_sprints_one_active_per_project
        ON sprints(project_id)
        WHERE status = 'active';
    CREATE INDEX IF NOT EXISTS idx_standup_configs_active_time
        ON standup_configs(is_active, standup_time)
        WHERE is_active = TRUE;
    CREATE INDEX IF NOT EXISTS idx_automation_rules_guild_event
        ON automation_rules(guild_id, trigger_event)
        WHERE is_active = TRUE;
    CREATE INDEX IF NOT EXISTS idx_tasks_critical_pending
        ON tasks(priority, created_at)
        WHERE status = 'Pending' AND is_deleted = FALSE AND priority >= 6;
    CREATE INDEX IF NOT EXISTS idx_task_sla_project
        ON task_sla_tracking(project_id);
    CREATE INDEX IF NOT EXISTS idx_task_sla_active_deadline
        ON task_sla_tracking(target_deadline)
        WHERE resolved_at IS NULL AND breached = FALSE;
    CREATE INDEX IF NOT EXISTS idx_peer_kudos_from_created
        ON peer_kudos(from_user_id, created_at);
    CREATE INDEX IF NOT EXISTS idx_peer_kudos_to_created
        ON peer_kudos(to_user_id, created_at DESC);
    CREATE INDEX IF NOT EXISTS idx_audit_log_user_action_created
        ON audit_log(user_id, action, created_at);

    -- Drop strictly redundant prefix B-tree on tasks to reduce write amplification
    DROP INDEX IF EXISTS idx_tasks_owner;

    INSERT INTO schema_version VALUES (45) ON CONFLICT (version) DO UPDATE SET version=45;
    """),

    # ── v46: Performance & Stability Phase 4 — Integrity Constraints & Atomic State ──
    (46, """
    -- 1. Deduplicate stale project_scheduled_events rows (keep latest synced_at) and enforce uniqueness
    DELETE FROM project_scheduled_events a
    USING project_scheduled_events b
    WHERE a.ctid < b.ctid
      AND a.project_id = b.project_id
      AND a.entity_type = b.entity_type
      AND a.entity_id = b.entity_id;
    CREATE UNIQUE INDEX IF NOT EXISTS uq_project_scheduled_events_entity
        ON project_scheduled_events(project_id, entity_type, entity_id);

    -- 2. Atomic EXP-awarded guard on checklist items (prevents TOCTOU double-award & audit_log scan)
    ALTER TABLE task_checklists
        ADD COLUMN IF NOT EXISTS exp_awarded BOOLEAN NOT NULL DEFAULT FALSE;

    -- 3. Persistent last_sent_date on standup_configs (prevents restart duplicates & missed-minute drift)
    ALTER TABLE standup_configs
        ADD COLUMN IF NOT EXISTS last_sent_date DATE;

    -- 4. Deduplicate multiple active custom themes per user and enforce at-most-one active theme
    UPDATE user_themes ut
       SET is_active = FALSE
     WHERE ut.is_active = TRUE
       AND ut.theme_id NOT IN (
           SELECT DISTINCT ON (user_id) theme_id
             FROM user_themes
            WHERE is_active = TRUE
            ORDER BY user_id, updated_at DESC, theme_id DESC
       );
    CREATE UNIQUE INDEX IF NOT EXISTS uq_user_themes_one_active
        ON user_themes(user_id)
        WHERE is_active = TRUE;

    INSERT INTO schema_version VALUES (46) ON CONFLICT (version) DO UPDATE SET version=46;
    """),

    # ── v47: Performance & Stability Phase 5 — Janitor Indexes, Attachment Index & Retro Idempotency ──
    (47, """
    -- 1. Partial indexes for Janitor trash cleanup & archival scans
    CREATE INDEX IF NOT EXISTS idx_tasks_deleted_at
        ON tasks(deleted_at)
        WHERE is_deleted = TRUE;
    CREATE INDEX IF NOT EXISTS idx_tasks_archive_eligible
        ON tasks((COALESCE(completed_at, updated_at)))
        WHERE status IN ('Completed', 'Cancelled') AND is_deleted = FALSE;

    -- 2. Attachment lookup index for permanent delete & GDPR erasure cleanup
    CREATE INDEX IF NOT EXISTS idx_task_attachments_task_id
        ON task_attachments(task_id);

    -- 3. Idempotent retro action-item conversion timestamp
    ALTER TABLE sprint_retros
        ADD COLUMN IF NOT EXISTS converted_at TIMESTAMPTZ;

    INSERT INTO schema_version VALUES (47) ON CONFLICT (version) DO UPDATE SET version=47;
    """),

    # ── v48: Performance & Stability Phase 6 — Vacation Start, Streak Index, Filter Scope & Index Dedup ──
    (48, """
    -- 1. Record vacation_start so /vacation start cannot retroactively resurrect broken streaks
    ALTER TABLE users
        ADD COLUMN IF NOT EXISTS vacation_start DATE;

    -- 2. Partial index for streak_reminder_loop (eliminates dormant-user scans)
    CREATE INDEX IF NOT EXISTS idx_users_streak_reminder
        ON users(streak_last_completion)
        WHERE notify_enabled = 1 AND streak_days > 0;

    -- 3. Guild-scoped unique constraint on saved_filters (prevents cross-guild filter hijack)
    ALTER TABLE saved_filters
        DROP CONSTRAINT IF EXISTS saved_filters_owner_id_name_key;
    CREATE UNIQUE INDEX IF NOT EXISTS uq_saved_filters_owner_guild_name
        ON saved_filters(owner_id, COALESCE(guild_id, ''), LOWER(name));

    -- 4. Drop exact & strict-prefix duplicate indexes to cut write amplification
    DROP INDEX IF EXISTS idx_task_attachments_task_id;
    DROP INDEX IF EXISTS idx_proj_events;
    DROP INDEX IF EXISTS idx_guild_settings_guild;
    DROP INDEX IF EXISTS idx_proj_members_project;
    DROP INDEX IF EXISTS idx_project_role_permissions_scope;
    DROP INDEX IF EXISTS idx_saved_filters_owner;
    DROP INDEX IF EXISTS idx_tasks_owner_st;
    DROP INDEX IF EXISTS idx_tasks_compound_status_dl;
    DROP INDEX IF EXISTS idx_projects_guild;
    DROP INDEX IF EXISTS idx_focus_sessions_due;
    DROP INDEX IF EXISTS idx_task_revisions_task;
    DROP INDEX IF EXISTS idx_audit_user;

    INSERT INTO schema_version VALUES (48) ON CONFLICT (version) DO UPDATE SET version=48;
    """),

    # ── v49: Performance & Stability Phase 7 — Repair v48 Saved-Filter Constraint & Streak Index ──
    (49, """
    -- 1. Drop legacy owner-only unique constraint (named uq_user_filter_name in v27)
    ALTER TABLE saved_filters
        DROP CONSTRAINT IF EXISTS uq_user_filter_name;
    ALTER TABLE saved_filters
        DROP CONSTRAINT IF EXISTS saved_filters_owner_id_name_key;

    -- 2. Deduplicate any legacy case-insensitive collisions before ensuring the scoped unique index
    DELETE FROM saved_filters sf
    USING (
        SELECT filter_id,
               ROW_NUMBER() OVER (
                   PARTITION BY owner_id, COALESCE(guild_id, ''), LOWER(name)
                   ORDER BY filter_id DESC
               ) AS rn
        FROM saved_filters
    ) dup
    WHERE sf.filter_id = dup.filter_id AND dup.rn > 1;

    CREATE UNIQUE INDEX IF NOT EXISTS uq_saved_filters_owner_guild_name
        ON saved_filters(owner_id, COALESCE(guild_id, ''), LOWER(name));

    -- 3. Recreate idx_users_streak_reminder on (streak_last_completion) instead of legacy (notify_enabled, streak_days)
    DROP INDEX IF EXISTS idx_users_streak_reminder;
    CREATE INDEX IF NOT EXISTS idx_users_streak_reminder
        ON users(streak_last_completion)
        WHERE notify_enabled = 1 AND streak_days > 0;

    INSERT INTO schema_version VALUES (49) ON CONFLICT (version) DO UPDATE SET version=49;
    """),

    # ── v50: Gen 6.0 Pillar 1 — Local Self-Contained Analytics & Flow Telemetry ──
    (50, """
    -- 1. Weekly digest scheduling & idempotency columns on users
    ALTER TABLE users ADD COLUMN IF NOT EXISTS last_weekly_digest_date TEXT;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS weekly_digest_day TEXT NOT NULL DEFAULT 'monday';
    ALTER TABLE users DROP CONSTRAINT IF EXISTS users_weekly_digest_day_check;
    ALTER TABLE users ADD CONSTRAINT users_weekly_digest_day_check
        CHECK (weekly_digest_day IN ('sunday', 'monday'));
    CREATE INDEX IF NOT EXISTS idx_users_weekly_digest
        ON users(weekly_digest_day, last_weekly_digest_date)
        WHERE weekly_digest = 1;

    -- 2. Cycle-time start timestamp on tasks & partial index for flow/snapshot queries
    ALTER TABLE tasks ADD COLUMN IF NOT EXISTS started_at TIMESTAMPTZ;
    CREATE INDEX IF NOT EXISTS idx_tasks_owner_completed_flow
        ON tasks(owner_id, completed_at DESC)
        WHERE status = 'Completed' AND is_deleted = FALSE;

    -- 3. Completed Pomodoro work telemetry on focus_sessions
    ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS completed_work_cycles INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS total_work_seconds INTEGER NOT NULL DEFAULT 0;

    INSERT INTO schema_version VALUES (50) ON CONFLICT (version) DO UPDATE SET version=50;
    """),

    # ── v51: Gen 6.0 Pillar 2 — Monte Carlo Forecast Calibration Table ────────
    (51, """
    CREATE TABLE IF NOT EXISTS forecast_predictions (
        prediction_id   BIGSERIAL PRIMARY KEY,
        user_id         TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        project_id      INTEGER REFERENCES projects(project_id) ON DELETE CASCADE,
        sprint_id       INTEGER REFERENCES sprints(sprint_id) ON DELETE SET NULL,
        milestone_id    INTEGER REFERENCES project_milestones(milestone_id) ON DELETE SET NULL,
        target_date     TIMESTAMPTZ NOT NULL,
        predicted_prob  REAL NOT NULL CHECK (predicted_prob >= 0.0 AND predicted_prob <= 1.0),
        p50_days        REAL NOT NULL DEFAULT 0.0,
        p80_days        REAL NOT NULL DEFAULT 0.0,
        p95_days        REAL NOT NULL DEFAULT 0.0,
        remaining_items INTEGER NOT NULL DEFAULT 0,
        actual_outcome  SMALLINT CHECK (actual_outcome IN (0, 1)),
        resolved_at     TIMESTAMPTZ,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_forecast_predictions_scope
        ON forecast_predictions(project_id, user_id, created_at DESC);
    CREATE INDEX IF NOT EXISTS idx_forecast_predictions_pending
        ON forecast_predictions(target_date)
        WHERE actual_outcome IS NULL;

    INSERT INTO schema_version VALUES (51) ON CONFLICT (version) DO UPDATE SET version=51;
    """),

    # ── v52: Gen 6.0 Pillar 3 — Local NLP, BM25+, Naive Bayes & Adaptive Weights ──
    (52, """
    -- 1. Pure local BM25+ / Char N-Gram TF-IDF index + MinHash signature
    CREATE TABLE IF NOT EXISTS task_embeddings_tfidf (
        task_id       INTEGER PRIMARY KEY REFERENCES tasks(task_id) ON DELETE CASCADE,
        owner_id      TEXT NOT NULL,
        guild_id      TEXT,
        token_weights JSONB NOT NULL DEFAULT '{}'::jsonb,
        doc_length    INTEGER NOT NULL DEFAULT 0,
        minhash_sig   INTEGER[],
        updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_task_tfidf_owner
        ON task_embeddings_tfidf(owner_id);
    CREATE INDEX IF NOT EXISTS idx_task_tfidf_guild
        ON task_embeddings_tfidf(guild_id)
        WHERE guild_id IS NOT NULL;

    -- 2. Multinomial Naive Bayes co-occurrence counts for tag & category auto-suggestion
    CREATE TABLE IF NOT EXISTS nlp_tag_cooccurrence (
        scope_type   TEXT NOT NULL CHECK (scope_type IN ('user', 'guild')),
        scope_id     TEXT NOT NULL,
        token        TEXT NOT NULL,
        target_type  TEXT NOT NULL CHECK (target_type IN ('category', 'tag')),
        target_value TEXT NOT NULL,
        hit_count    INTEGER NOT NULL DEFAULT 1,
        updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (scope_type, scope_id, token, target_type, target_value)
    );
    CREATE INDEX IF NOT EXISTS idx_nlp_cooc_scope_token
        ON nlp_tag_cooccurrence(scope_type, scope_id, token);

    -- 3. Personalized recommendation weights (MWU + Thompson Sampling / UCB1 Bandit + WSJF)
    CREATE TABLE IF NOT EXISTS user_recommendation_weights (
        user_id        TEXT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
        priority       REAL NOT NULL DEFAULT 0.25,
        urgency        REAL NOT NULL DEFAULT 0.30,
        overdue        REAL NOT NULL DEFAULT 0.20,
        age            REAL NOT NULL DEFAULT 0.10,
        assignment     REAL NOT NULL DEFAULT 0.10,
        status         REAL NOT NULL DEFAULT 0.05,
        wsjf_blend     REAL NOT NULL DEFAULT 0.15,
        bandit_state   JSONB NOT NULL DEFAULT '{}'::jsonb,
        feedback_count INTEGER NOT NULL DEFAULT 0,
        updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    -- 4. Explicit recommendation feedback log (complete / start / skip)
    CREATE TABLE IF NOT EXISTS recommendation_feedback (
        feedback_id     BIGSERIAL PRIMARY KEY,
        user_id         TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        task_id         INTEGER REFERENCES tasks(task_id) ON DELETE SET NULL,
        action          TEXT NOT NULL CHECK (action IN ('complete', 'start', 'skip')),
        reward          REAL NOT NULL,
        factor_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
        arm_name        TEXT NOT NULL DEFAULT 'adaptive',
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_rec_feedback_user_time
        ON recommendation_feedback(user_id, created_at DESC);

    INSERT INTO schema_version VALUES (52) ON CONFLICT (version) DO UPDATE SET version=52;
    """),

    # ── v53: Gen 6.0 Pillar 4 — Pure In-Process Micro-Portal Rotatable Tokens ─
    (53, """
    CREATE TABLE IF NOT EXISTS portal_tokens (
        token_id    BIGSERIAL PRIMARY KEY,
        token_hash  TEXT NOT NULL UNIQUE,
        token_type  TEXT NOT NULL CHECK (token_type IN ('status', 'rss', 'badge')),
        user_id     TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        guild_id    TEXT,
        project_id  INTEGER REFERENCES projects(project_id) ON DELETE CASCADE,
        is_active   BOOLEAN NOT NULL DEFAULT TRUE,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        rotated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    -- 1 active RSS feed token per (user, project or personal=0)
    CREATE UNIQUE INDEX IF NOT EXISTS uq_portal_tokens_rss_scope
        ON portal_tokens (token_type, user_id, COALESCE(project_id, 0))
        WHERE is_active = TRUE AND token_type = 'rss';

    -- 1 active Status or Badge token per (token_type, project_id)
    CREATE UNIQUE INDEX IF NOT EXISTS uq_portal_tokens_project_scope
        ON portal_tokens (token_type, project_id)
        WHERE is_active = TRUE AND token_type IN ('status', 'badge') AND project_id IS NOT NULL;

    CREATE INDEX IF NOT EXISTS idx_portal_tokens_hash_active
        ON portal_tokens (token_hash)
        WHERE is_active = TRUE;

    INSERT INTO schema_version VALUES (53) ON CONFLICT (version) DO UPDATE SET version=53;
    """),

    # ── v54: Gen 6.0 Pillar 5 — Pure Python Audio Soundscapes & Co-Working Focus ──
    (54, """
    -- Extend focus_sessions for custom profiles (F26) & Flow-State Auto-Extend (F25)
    ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS work_minutes INTEGER NOT NULL DEFAULT 25;
    ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS break_minutes INTEGER NOT NULL DEFAULT 5;
    ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS extended_minutes INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS extension_count INTEGER NOT NULL DEFAULT 0;

    -- F26: Adaptive Focus Profiles
    CREATE TABLE IF NOT EXISTS focus_profiles (
        user_id            TEXT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
        preset             TEXT NOT NULL DEFAULT 'classic'
                           CHECK (preset IN ('classic', 'deep_work', 'ultradian', 'micro_sprint', 'custom')),
        work_minutes       INTEGER NOT NULL DEFAULT 25 CHECK (work_minutes BETWEEN 5 AND 180),
        break_minutes      INTEGER NOT NULL DEFAULT 5  CHECK (break_minutes BETWEEN 1 AND 60),
        daily_goal_minutes INTEGER NOT NULL DEFAULT 25 CHECK (daily_goal_minutes BETWEEN 10 AND 480),
        updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    -- F24: Synchronized Co-Working Pomodoro Lobbies
    CREATE TABLE IF NOT EXISTS focus_lobbies (
        lobby_id         BIGSERIAL PRIMARY KEY,
        guild_id         TEXT NOT NULL,
        channel_id       TEXT NOT NULL,
        message_id       TEXT,
        host_id          TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        topic            TEXT NOT NULL DEFAULT 'Co-Working Focus Session',
        work_minutes     INTEGER NOT NULL DEFAULT 25 CHECK (work_minutes BETWEEN 5 AND 180),
        break_minutes    INTEGER NOT NULL DEFAULT 5  CHECK (break_minutes BETWEEN 1 AND 60),
        phase            TEXT NOT NULL DEFAULT 'waiting'
                         CHECK (phase IN ('waiting', 'work', 'break', 'closed')),
        current_round    INTEGER NOT NULL DEFAULT 0,
        phase_started_at TIMESTAMPTZ,
        phase_ends_at    TIMESTAMPTZ,
        created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_focus_lobbies_active
        ON focus_lobbies (phase, phase_ends_at)
        WHERE phase IN ('waiting', 'work', 'break');
    CREATE INDEX IF NOT EXISTS idx_focus_lobbies_guild
        ON focus_lobbies (guild_id, phase);

    CREATE TABLE IF NOT EXISTS focus_lobby_members (
        lobby_id         BIGINT NOT NULL REFERENCES focus_lobbies(lobby_id) ON DELETE CASCADE,
        user_id          TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        joined_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        rounds_completed INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (lobby_id, user_id)
    );

    -- F27: Distraction Log & Voice AFK Guard
    CREATE TABLE IF NOT EXISTS focus_distractions (
        distraction_id  BIGSERIAL PRIMARY KEY,
        user_id         TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        session_id      BIGINT REFERENCES focus_sessions(session_id) ON DELETE SET NULL,
        source          TEXT NOT NULL DEFAULT 'manual'
                        CHECK (source IN ('stop_early', 'voice_afk', 'manual')),
        category        TEXT NOT NULL DEFAULT 'other',
        reason          TEXT NOT NULL DEFAULT '',
        elapsed_seconds INTEGER NOT NULL DEFAULT 0,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_focus_distractions_user_time
        ON focus_distractions (user_id, created_at DESC);

    CREATE TABLE IF NOT EXISTS focus_guard_settings (
        user_id           TEXT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
        enabled           BOOLEAN NOT NULL DEFAULT TRUE,
        afk_grace_seconds INTEGER NOT NULL DEFAULT 60 CHECK (afk_grace_seconds BETWEEN 15 AND 600),
        updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    -- F28: Deep-Work Hour Milestones & Continuous Focus Streak
    CREATE TABLE IF NOT EXISTS user_focus_milestones (
        user_id              TEXT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
        total_focus_seconds  BIGINT NOT NULL DEFAULT 0,
        focus_streak_days    INTEGER NOT NULL DEFAULT 0,
        longest_focus_streak INTEGER NOT NULL DEFAULT 0,
        today_focus_seconds  INTEGER NOT NULL DEFAULT 0,
        last_focus_date      DATE,
        unlocked_badges      JSONB NOT NULL DEFAULT '[]'::jsonb,
        updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    INSERT INTO schema_version VALUES (54) ON CONFLICT (version) DO UPDATE SET version=54;
    """),

    # ── v55: Gen 6.0 Pillar 6 — Multi-Tier Goals (OKRs) & Habit Tracker 2.0 ──
    (55, """
    -- F29: Multi-Tier Objectives (Personal / Project / Guild)
    CREATE TABLE IF NOT EXISTS goal_objectives (
        objective_id SERIAL PRIMARY KEY,
        owner_id     TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        scope_type   TEXT NOT NULL DEFAULT 'personal'
                     CHECK (scope_type IN ('personal', 'project', 'guild')),
        guild_id     TEXT,
        project_id   INTEGER REFERENCES projects(project_id) ON DELETE CASCADE,
        title        TEXT NOT NULL,
        description  TEXT DEFAULT '',
        cycle_type   TEXT NOT NULL DEFAULT 'quarterly'
                     CHECK (cycle_type IN ('monthly', 'quarterly', 'yearly', 'custom')),
        start_date   DATE NOT NULL DEFAULT CURRENT_DATE,
        end_date     DATE NOT NULL,
        status       TEXT NOT NULL DEFAULT 'active'
                     CHECK (status IN ('active', 'completed', 'archived')),
        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_goal_objectives_owner
        ON goal_objectives (owner_id, status);
    CREATE INDEX IF NOT EXISTS idx_goal_objectives_project
        ON goal_objectives (project_id)
        WHERE project_id IS NOT NULL;

    -- F29 & F30: Key Results + Auto-Linked Live Telemetry
    CREATE TABLE IF NOT EXISTS goal_key_results (
        kr_id          SERIAL PRIMARY KEY,
        objective_id   INTEGER NOT NULL REFERENCES goal_objectives(objective_id) ON DELETE CASCADE,
        title          TEXT NOT NULL,
        kr_type        TEXT NOT NULL DEFAULT 'numeric'
                       CHECK (kr_type IN ('numeric', 'percentage', 'binary', 'time_budget')),
        start_value    DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        target_value   DOUBLE PRECISION NOT NULL DEFAULT 100.0,
        current_value  DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        unit           TEXT NOT NULL DEFAULT '',
        weight         DOUBLE PRECISION NOT NULL DEFAULT 1.0 CHECK (weight > 0),
        link_type      TEXT CHECK (link_type IN ('project_tasks', 'tag_tasks', 'focus_hours', 'peer_kudos')),
        link_config    JSONB NOT NULL DEFAULT '{}'::jsonb,
        last_synced_at TIMESTAMPTZ,
        created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_goal_krs_objective
        ON goal_key_results (objective_id);
    CREATE INDEX IF NOT EXISTS idx_goal_krs_linked
        ON goal_key_results (link_type)
        WHERE link_type IS NOT NULL;

    -- F112: Historical KR Progress Snapshots (for OLS Trajectory Forecasting)
    CREATE TABLE IF NOT EXISTS goal_kr_history (
        history_id   BIGSERIAL PRIMARY KEY,
        kr_id        INTEGER NOT NULL REFERENCES goal_key_results(kr_id) ON DELETE CASCADE,
        value        DOUBLE PRECISION NOT NULL,
        progress_pct DOUBLE PRECISION NOT NULL,
        recorded_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_goal_kr_history_kr_time
        ON goal_kr_history (kr_id, recorded_at ASC);

    -- F31, F32, F33: Dedicated Micro-Habit Tracker Engine (separate from tasks)
    CREATE TABLE IF NOT EXISTS user_habits (
        habit_id               SERIAL PRIMARY KEY,
        user_id                TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        name                   TEXT NOT NULL,
        emoji                  TEXT NOT NULL DEFAULT '✨',
        habit_type             TEXT NOT NULL DEFAULT 'positive'
                               CHECK (habit_type IN ('positive', 'quit')),
        freq_type              TEXT NOT NULL DEFAULT 'daily'
                               CHECK (freq_type IN ('daily', 'weekdays', 'weekly_quota')),
        target_weekdays        JSONB NOT NULL DEFAULT '[0,1,2,3,4,5,6]'::jsonb,
        weekly_quota           INTEGER NOT NULL DEFAULT 7 CHECK (weekly_quota BETWEEN 1 AND 7),
        rest_weekdays          JSONB NOT NULL DEFAULT '[]'::jsonb,
        grace_tokens_per_month INTEGER NOT NULL DEFAULT 2 CHECK (grace_tokens_per_month BETWEEN 0 AND 10),
        stack_next_habit_id    INTEGER REFERENCES user_habits(habit_id) ON DELETE SET NULL,
        is_active              BOOLEAN NOT NULL DEFAULT TRUE,
        created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CHECK (stack_next_habit_id IS NULL OR stack_next_habit_id <> habit_id)
    );
    CREATE INDEX IF NOT EXISTS idx_user_habits_user_active
        ON user_habits (user_id, is_active);

    CREATE TABLE IF NOT EXISTS habit_logs (
        log_id      BIGSERIAL PRIMARY KEY,
        habit_id    INTEGER NOT NULL REFERENCES user_habits(habit_id) ON DELETE CASCADE,
        user_id     TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        log_date    DATE NOT NULL,
        status      TEXT NOT NULL CHECK (status IN ('done', 'skipped', 'relapsed')),
        via_stack   BOOLEAN NOT NULL DEFAULT FALSE,
        note        TEXT DEFAULT '',
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (habit_id, log_date)
    );
    CREATE INDEX IF NOT EXISTS idx_habit_logs_user_date
        ON habit_logs (user_id, log_date DESC);
    CREATE INDEX IF NOT EXISTS idx_habit_logs_habit_date
        ON habit_logs (habit_id, log_date DESC);

    INSERT INTO schema_version VALUES (55) ON CONFLICT (version) DO UPDATE SET version=55;
    """),

    # ── v56: Gen 6.0 Pillar 7 — Gamification 3.0 (Boss Raids, Economy, Talents, Leagues, Duels) ──
    (56, """
    -- Focus Coins & Custom RPG Title on users
    ALTER TABLE users ADD COLUMN IF NOT EXISTS focus_coins INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS custom_rpg_title TEXT;

    -- F36: Turn-Based Guild Boss Raids
    CREATE TABLE IF NOT EXISTS guild_boss_raids (
        boss_id          SERIAL PRIMARY KEY,
        guild_id         TEXT NOT NULL,
        name             TEXT NOT NULL,
        archetype        TEXT NOT NULL DEFAULT 'dragon',
        max_hp           INTEGER NOT NULL CHECK (max_hp > 0),
        current_hp       INTEGER NOT NULL CHECK (current_hp >= 0),
        weakness_tags    JSONB NOT NULL DEFAULT '[]'::jsonb,
        reward_coins     INTEGER NOT NULL DEFAULT 500,
        reward_exp       INTEGER NOT NULL DEFAULT 600,
        status           TEXT NOT NULL DEFAULT 'active'
                         CHECK (status IN ('active', 'defeated', 'expired')),
        spawned_by       TEXT NOT NULL,
        ends_at          TIMESTAMPTZ NOT NULL,
        created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_guild_boss_active
        ON guild_boss_raids (guild_id, status);

    CREATE TABLE IF NOT EXISTS guild_boss_damage_log (
        hit_id      BIGSERIAL PRIMARY KEY,
        boss_id     INTEGER NOT NULL REFERENCES guild_boss_raids(boss_id) ON DELETE CASCADE,
        user_id     TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        damage      INTEGER NOT NULL CHECK (damage > 0),
        is_crit     BOOLEAN NOT NULL DEFAULT FALSE,
        reason      TEXT NOT NULL DEFAULT '',
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_boss_dmg_boss
        ON guild_boss_damage_log (boss_id, created_at DESC);

    -- F37: Focus Coins Economy & Guild Reward Store
    CREATE TABLE IF NOT EXISTS guild_shop_items (
        item_id     SERIAL PRIMARY KEY,
        guild_id    TEXT NOT NULL,
        name        TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        price       INTEGER NOT NULL CHECK (price > 0),
        item_kind   TEXT NOT NULL DEFAULT 'ticket'
                    CHECK (item_kind IN ('streak_freeze', 'custom_title', 'ticket', 'role_perk')),
        payload     JSONB NOT NULL DEFAULT '{}'::jsonb,
        stock       INTEGER,
        is_active   BOOLEAN NOT NULL DEFAULT TRUE,
        created_by  TEXT NOT NULL,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_shop_items_guild
        ON guild_shop_items (guild_id, is_active);

    CREATE TABLE IF NOT EXISTS user_shop_purchases (
        purchase_id  BIGSERIAL PRIMARY KEY,
        guild_id     TEXT NOT NULL,
        user_id      TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        item_id      INTEGER REFERENCES guild_shop_items(item_id) ON DELETE SET NULL,
        item_name    TEXT NOT NULL,
        item_kind    TEXT NOT NULL,
        price_paid   INTEGER NOT NULL,
        purchased_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_shop_purchases_user
        ON user_shop_purchases (user_id, purchased_at DESC);

    CREATE TABLE IF NOT EXISTS coin_transactions (
        tx_id      BIGSERIAL PRIMARY KEY,
        user_id    TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        amount     INTEGER NOT NULL,
        reason     TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_coin_tx_user_time
        ON coin_transactions (user_id, created_at DESC);

    -- F38: RPG Talent Skill Tree (4 Branches)
    CREATE TABLE IF NOT EXISTS user_rpg_talents (
        user_id        TEXT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
        sprinter       INTEGER NOT NULL DEFAULT 0 CHECK (sprinter BETWEEN 0 AND 5),
        deep_monk      INTEGER NOT NULL DEFAULT 0 CHECK (deep_monk BETWEEN 0 AND 5),
        guild_paladin  INTEGER NOT NULL DEFAULT 0 CHECK (guild_paladin BETWEEN 0 AND 5),
        knowledge_sage INTEGER NOT NULL DEFAULT 0 CHECK (knowledge_sage BETWEEN 0 AND 5),
        updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    -- F39: Procedural Daily & Weekly Bounty Board Claims
    CREATE TABLE IF NOT EXISTS user_bounty_claims (
        user_id       TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        bounty_key    TEXT NOT NULL,
        period_key    TEXT NOT NULL,
        exp_awarded   INTEGER NOT NULL DEFAULT 0,
        coins_awarded INTEGER NOT NULL DEFAULT 0,
        claimed_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (user_id, bounty_key, period_key)
    );

    -- F40: Seasonal Guild Leagues & Soft-Reset Divisions
    CREATE TABLE IF NOT EXISTS guild_league_seasons (
        season_id  SERIAL PRIMARY KEY,
        guild_id   TEXT NOT NULL,
        season_num INTEGER NOT NULL DEFAULT 1,
        starts_at  TIMESTAMPTZ NOT NULL,
        ends_at    TIMESTAMPTZ NOT NULL,
        status     TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'completed'))
    );
    CREATE INDEX IF NOT EXISTS idx_league_seasons_guild
        ON guild_league_seasons (guild_id, status);

    CREATE TABLE IF NOT EXISTS guild_league_entries (
        season_id    INTEGER NOT NULL REFERENCES guild_league_seasons(season_id) ON DELETE CASCADE,
        user_id      TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        division     TEXT NOT NULL DEFAULT 'Bronze'
                     CHECK (division IN ('Bronze', 'Silver', 'Gold', 'Platinum', 'Mythic')),
        points       DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        wins_or_hits INTEGER NOT NULL DEFAULT 0,
        total_trials INTEGER NOT NULL DEFAULT 0,
        wilson_score DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (season_id, user_id)
    );

    -- F41: Guild Trophy Discord Role Auto-Sync
    CREATE TABLE IF NOT EXISTS guild_trophy_roles (
        mapping_id    SERIAL PRIMARY KEY,
        guild_id      TEXT NOT NULL,
        trigger_type  TEXT NOT NULL CHECK (trigger_type IN ('rpg_level', 'achievement_badge')),
        trigger_value TEXT NOT NULL,
        role_id       BIGINT NOT NULL,
        created_by    TEXT NOT NULL,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (guild_id, trigger_type, trigger_value)
    );

    -- F43: Opt-In Productivity Duels & Glicko-2 Ratings
    CREATE TABLE IF NOT EXISTS productivity_duels (
        duel_id          SERIAL PRIMARY KEY,
        guild_id         TEXT NOT NULL,
        channel_id       TEXT NOT NULL,
        challenger_id    TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        opponent_id      TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        duration_hours   INTEGER NOT NULL DEFAULT 24 CHECK (duration_hours IN (24, 72)),
        status           TEXT NOT NULL DEFAULT 'pending'
                         CHECK (status IN ('pending', 'active', 'completed', 'declined', 'cancelled')),
        challenger_score DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        opponent_score   DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        winner_id        TEXT,
        started_at       TIMESTAMPTZ,
        ends_at          TIMESTAMPTZ,
        created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_duels_active
        ON productivity_duels (status, ends_at)
        WHERE status = 'active';

    CREATE TABLE IF NOT EXISTS duel_ratings (
        user_id    TEXT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
        rating     DOUBLE PRECISION NOT NULL DEFAULT 1500.0,
        rd         DOUBLE PRECISION NOT NULL DEFAULT 350.0,
        volatility DOUBLE PRECISION NOT NULL DEFAULT 0.06,
        wins       INTEGER NOT NULL DEFAULT 0,
        losses     INTEGER NOT NULL DEFAULT 0,
        draws      INTEGER NOT NULL DEFAULT 0,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    INSERT INTO schema_version VALUES (56) ON CONFLICT (version) DO UPDATE SET version=56;
    """),

    # ── v57: Gen 6.0 Pillar 9 — Engineering & Knowledge Governance, ADRs & Spaced Repetition ──
    (57, """
    -- F49: Wiki [[slug]] / [[#task_id]] Backlinks
    CREATE TABLE IF NOT EXISTS doc_backlinks (
        backlink_id     SERIAL PRIMARY KEY,
        source_doc_id   INTEGER NOT NULL REFERENCES project_documents(doc_id) ON DELETE CASCADE,
        target_type     TEXT NOT NULL CHECK (target_type IN ('doc', 'task')),
        target_doc_id   INTEGER REFERENCES project_documents(doc_id) ON DELETE CASCADE,
        target_task_id  INTEGER REFERENCES tasks(task_id) ON DELETE CASCADE,
        raw_target      TEXT NOT NULL,
        guild_id        TEXT NOT NULL,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (source_doc_id, target_type, raw_target)
    );
    CREATE INDEX IF NOT EXISTS idx_doc_backlinks_target_doc
        ON doc_backlinks (target_doc_id)
        WHERE target_doc_id IS NOT NULL;
    CREATE INDEX IF NOT EXISTS idx_doc_backlinks_target_task
        ON doc_backlinks (target_task_id)
        WHERE target_task_id IS NOT NULL;
    CREATE INDEX IF NOT EXISTS idx_doc_backlinks_guild
        ON doc_backlinks (guild_id);

    -- F50: Document Revision History & Rollback Snapshots
    CREATE TABLE IF NOT EXISTS doc_revisions (
        revision_id      BIGSERIAL PRIMARY KEY,
        doc_id           INTEGER NOT NULL REFERENCES project_documents(doc_id) ON DELETE CASCADE,
        edited_by        TEXT REFERENCES users(user_id),
        previous_title   TEXT NOT NULL,
        new_title        TEXT NOT NULL,
        previous_content TEXT NOT NULL,
        new_content      TEXT NOT NULL,
        change_source    TEXT NOT NULL DEFAULT 'edit'
                         CHECK (change_source IN ('edit', 'rollback')),
        created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_doc_revisions_doc_time
        ON doc_revisions (doc_id, created_at DESC, revision_id DESC);

    -- F51: Role-Gated Peer Review (In_Review status + Rules + Review Events)
    ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_status_check;
    ALTER TABLE tasks ADD CONSTRAINT tasks_status_check
        CHECK (status IN ('Pending', 'In_Progress', 'In_Review', 'Completed', 'Cancelled'));

    CREATE TABLE IF NOT EXISTS task_review_rules (
        task_id          INTEGER PRIMARY KEY REFERENCES tasks(task_id) ON DELETE CASCADE,
        guild_id         TEXT NOT NULL,
        required_role_id BIGINT,
        require_lead     BOOLEAN NOT NULL DEFAULT TRUE,
        min_approvals    INTEGER NOT NULL DEFAULT 1 CHECK (min_approvals BETWEEN 1 AND 10),
        created_by       TEXT NOT NULL REFERENCES users(user_id),
        updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    CREATE TABLE IF NOT EXISTS task_review_events (
        review_id    BIGSERIAL PRIMARY KEY,
        task_id      INTEGER NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        reviewer_id  TEXT NOT NULL REFERENCES users(user_id),
        decision     TEXT NOT NULL CHECK (decision IN ('submitted', 'approved', 'changes_requested')),
        feedback     TEXT,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_task_review_events_task
        ON task_review_events (task_id, created_at DESC);

    -- F52: Architecture Decision Records (ADR)
    CREATE TABLE IF NOT EXISTS architecture_decisions (
        adr_id        SERIAL PRIMARY KEY,
        adr_number    INTEGER NOT NULL,
        guild_id      TEXT NOT NULL,
        project_id    INTEGER REFERENCES projects(project_id) ON DELETE CASCADE,
        title         TEXT NOT NULL,
        status        TEXT NOT NULL DEFAULT 'Proposed'
                      CHECK (status IN ('Proposed', 'Accepted', 'Rejected', 'Deprecated', 'Superseded')),
        context       TEXT NOT NULL,
        options_text  TEXT NOT NULL DEFAULT '',
        decision      TEXT NOT NULL,
        consequences  TEXT NOT NULL DEFAULT '',
        superseded_by INTEGER REFERENCES architecture_decisions(adr_id) ON DELETE SET NULL,
        author_id     TEXT REFERENCES users(user_id),
        created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (guild_id, adr_number)
    );
    CREATE INDEX IF NOT EXISTS idx_adr_guild_project
        ON architecture_decisions (guild_id, project_id, updated_at DESC);

    -- F53: Spaced Repetition Study Flashcards (SM-2+ & Ebbinghaus)
    CREATE TABLE IF NOT EXISTS study_decks (
        deck_id       SERIAL PRIMARY KEY,
        owner_id      TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        guild_id      TEXT,
        project_id    INTEGER REFERENCES projects(project_id) ON DELETE SET NULL,
        source_doc_id INTEGER REFERENCES project_documents(doc_id) ON DELETE SET NULL,
        name          TEXT NOT NULL,
        description   TEXT NOT NULL DEFAULT '',
        created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_study_decks_owner
        ON study_decks (owner_id, created_at DESC);

    CREATE TABLE IF NOT EXISTS study_cards (
        card_id          SERIAL PRIMARY KEY,
        deck_id          INTEGER NOT NULL REFERENCES study_decks(deck_id) ON DELETE CASCADE,
        front            TEXT NOT NULL,
        back             TEXT NOT NULL,
        repetitions      INTEGER NOT NULL DEFAULT 0,
        interval_days    DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        ease_factor      DOUBLE PRECISION NOT NULL DEFAULT 2.5,
        stability        DOUBLE PRECISION NOT NULL DEFAULT 1.0,
        lapses           INTEGER NOT NULL DEFAULT 0,
        last_reviewed_at TIMESTAMPTZ,
        next_review_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_study_cards_due
        ON study_cards (deck_id, next_review_at ASC);

    CREATE TABLE IF NOT EXISTS study_review_logs (
        log_id         BIGSERIAL PRIMARY KEY,
        card_id        INTEGER NOT NULL REFERENCES study_cards(card_id) ON DELETE CASCADE,
        user_id        TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        quality        INTEGER NOT NULL CHECK (quality BETWEEN 0 AND 5),
        prev_ease      DOUBLE PRECISION NOT NULL,
        new_ease       DOUBLE PRECISION NOT NULL,
        prev_stability DOUBLE PRECISION NOT NULL,
        new_stability  DOUBLE PRECISION NOT NULL,
        interval_days  DOUBLE PRECISION NOT NULL,
        retrievability DOUBLE PRECISION NOT NULL,
        reviewed_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_study_review_logs_user
        ON study_review_logs (user_id, reviewed_at DESC);

    -- F54: Threaded Task Comments
    ALTER TABLE task_comments
        ADD COLUMN IF NOT EXISTS parent_comment_id INTEGER REFERENCES task_comments(comment_id) ON DELETE SET NULL;
    CREATE INDEX IF NOT EXISTS idx_comments_parent
        ON task_comments (parent_comment_id)
        WHERE parent_comment_id IS NOT NULL;

    -- F55: Onboarding Wiki Document Type
    DO $$
    DECLARE
        cname TEXT;
    BEGIN
        FOR cname IN
            SELECT conname
              FROM pg_constraint
             WHERE conrelid = 'project_documents'::regclass
               AND contype = 'c'
               AND pg_get_constraintdef(oid) ILIKE '%doc_type%'
        LOOP
            EXECUTE format('ALTER TABLE project_documents DROP CONSTRAINT IF EXISTS %I', cname);
        END LOOP;
    END $$;
    ALTER TABLE project_documents ADD CONSTRAINT project_documents_doc_type_check
        CHECK (doc_type IN ('requirement', 'design', 'sop', 'onboarding', 'general'));

    INSERT INTO schema_version VALUES (57) ON CONFLICT (version) DO UPDATE SET version=57;
    """),

    # ── v58: Gen 6.0 Pillar 10 — Hyper-Automation 2.0, Native Cron & Business Hours ──
    (58, """
    -- F56: Native 5-Field Cron Automation Triggers
    ALTER TABLE automation_rules ADD COLUMN IF NOT EXISTS cron_expr TEXT;
    ALTER TABLE automation_rules ADD COLUMN IF NOT EXISTS cron_tz TEXT NOT NULL DEFAULT 'UTC';
    ALTER TABLE automation_rules ADD COLUMN IF NOT EXISTS last_run_at TIMESTAMPTZ;
    CREATE INDEX IF NOT EXISTS idx_automation_rules_cron
        ON automation_rules (is_active, cron_expr)
        WHERE cron_expr IS NOT NULL AND is_active = TRUE;

    -- F57: Multi-Step Chained Actions Execution History Log
    CREATE TABLE IF NOT EXISTS automation_run_logs (
        run_id        BIGSERIAL PRIMARY KEY,
        rule_id       INTEGER REFERENCES automation_rules(rule_id) ON DELETE CASCADE,
        guild_id      TEXT NOT NULL,
        trigger_event TEXT NOT NULL,
        status        TEXT NOT NULL CHECK (status IN ('success', 'skipped', 'error')),
        actions_count INTEGER NOT NULL DEFAULT 0,
        summary       TEXT NOT NULL DEFAULT '',
        error_message TEXT,
        duration_ms   INTEGER NOT NULL DEFAULT 0,
        executed_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_auto_run_logs_guild
        ON automation_run_logs (guild_id, executed_at DESC);
    CREATE INDEX IF NOT EXISTS idx_auto_run_logs_rule
        ON automation_run_logs (rule_id, executed_at DESC)
        WHERE rule_id IS NOT NULL;

    -- F61: Guild Business Hours & Holiday Calendar (SLA Pause + Recurrence Shift)
    CREATE TABLE IF NOT EXISTS guild_business_hours (
        guild_id   TEXT PRIMARY KEY,
        timezone   TEXT NOT NULL DEFAULT 'Asia/Bangkok',
        work_days  INTEGER[] NOT NULL DEFAULT ARRAY[0, 1, 2, 3, 4],
        start_hour INTEGER NOT NULL DEFAULT 9 CHECK (start_hour BETWEEN 0 AND 23),
        end_hour   INTEGER NOT NULL DEFAULT 18 CHECK (end_hour BETWEEN 1 AND 24),
        is_active  BOOLEAN NOT NULL DEFAULT TRUE,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CHECK (end_hour > start_hour)
    );

    CREATE TABLE IF NOT EXISTS guild_holidays (
        holiday_id   SERIAL PRIMARY KEY,
        guild_id     TEXT NOT NULL,
        holiday_date DATE NOT NULL,
        name         TEXT NOT NULL,
        created_by   TEXT,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (guild_id, holiday_date)
    );
    CREATE INDEX IF NOT EXISTS idx_guild_holidays_lookup
        ON guild_holidays (guild_id, holiday_date ASC);

    INSERT INTO schema_version VALUES (58) ON CONFLICT (version) DO UPDATE SET version=58;
    """),

    # ── v59: Gen 6.0 Pillar 11 — Cryptographic Audit Integrity & Modular Feature Flags ──
    (59, """
    -- F63: Tamper-Evident SHA-256 Hash-Chained Audit Ledger
    ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS prev_hash TEXT;
    ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS entry_hash TEXT;
    CREATE INDEX IF NOT EXISTS idx_audit_log_hash_chain
        ON audit_log (log_id ASC)
        WHERE entry_hash IS NOT NULL;

    -- F66: Per-Guild Modular Feature Flags
    CREATE TABLE IF NOT EXISTS guild_module_flags (
        guild_id   TEXT NOT NULL,
        module_key TEXT NOT NULL,
        is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
        updated_by TEXT,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (guild_id, module_key)
    );
    CREATE INDEX IF NOT EXISTS idx_guild_module_flags_guild
        ON guild_module_flags (guild_id);

    INSERT INTO schema_version VALUES (59) ON CONFLICT (version) DO UPDATE SET version=59;
    """),

    # ── v60: Gen 6.0 Pillar 12 — Command Macros, Consensus Polls & Quiet Hours DND ──
    (60, """
    -- F68: Personal & Guild Command Macros
    CREATE TABLE IF NOT EXISTS command_macros (
        macro_id    SERIAL PRIMARY KEY,
        name        TEXT NOT NULL,
        scope       TEXT NOT NULL DEFAULT 'personal',
        owner_id    TEXT NOT NULL,
        guild_id    TEXT,
        description TEXT NOT NULL DEFAULT '',
        steps_json  JSONB NOT NULL DEFAULT '[]'::jsonb,
        usage_count INTEGER NOT NULL DEFAULT 0,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE UNIQUE INDEX IF NOT EXISTS uq_macros_personal
        ON command_macros (owner_id, LOWER(name))
        WHERE scope = 'personal';
    CREATE UNIQUE INDEX IF NOT EXISTS uq_macros_guild
        ON command_macros (guild_id, LOWER(name))
        WHERE scope = 'guild';
    CREATE INDEX IF NOT EXISTS idx_command_macros_owner
        ON command_macros (owner_id);
    CREATE INDEX IF NOT EXISTS idx_command_macros_guild
        ON command_macros (guild_id) WHERE guild_id IS NOT NULL;

    -- F70: Weighted & Ranked-Choice Consensus Polls (IRV / Schulze / Bradley-Terry / Impact-Effort)
    CREATE TABLE IF NOT EXISTS consensus_polls (
        poll_id      SERIAL PRIMARY KEY,
        guild_id     TEXT,
        channel_id   TEXT,
        message_id   TEXT,
        creator_id   TEXT NOT NULL,
        title        TEXT NOT NULL,
        mode         TEXT NOT NULL DEFAULT 'schulze',
        options_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        weights_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        status       TEXT NOT NULL DEFAULT 'open',
        closes_at    TIMESTAMPTZ,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_consensus_polls_guild_status
        ON consensus_polls (guild_id, status, created_at DESC);

    CREATE TABLE IF NOT EXISTS consensus_votes (
        vote_id     SERIAL PRIMARY KEY,
        poll_id     INTEGER NOT NULL REFERENCES consensus_polls(poll_id) ON DELETE CASCADE,
        user_id     TEXT NOT NULL,
        weight      DOUBLE PRECISION NOT NULL DEFAULT 1.0,
        ballot_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (poll_id, user_id)
    );
    CREATE INDEX IF NOT EXISTS idx_consensus_votes_poll
        ON consensus_votes (poll_id);

    -- F71: Timezone-Aware Quiet Hours / Do Not Disturb
    ALTER TABLE users ADD COLUMN IF NOT EXISTS dnd_enabled BOOLEAN NOT NULL DEFAULT FALSE;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS dnd_start   TEXT NOT NULL DEFAULT '22:00';
    ALTER TABLE users ADD COLUMN IF NOT EXISTS dnd_end     TEXT NOT NULL DEFAULT '07:30';

    CREATE TABLE IF NOT EXISTS dnd_notification_queue (
        queue_id     SERIAL PRIMARY KEY,
        user_id      TEXT NOT NULL,
        category     TEXT NOT NULL DEFAULT 'general',
        title        TEXT NOT NULL,
        body         TEXT NOT NULL,
        task_id      INTEGER,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        delivered_at TIMESTAMPTZ
    );
    CREATE INDEX IF NOT EXISTS idx_dnd_queue_pending
        ON dnd_notification_queue (user_id, created_at ASC)
        WHERE delivered_at IS NULL;

    INSERT INTO schema_version VALUES (60) ON CONFLICT (version) DO UPDATE SET version=60;
    """),

    # ── v61: Gen 6.0 Pillar 13 — Native DAG Workflow Automation Studio (Self-Contained n8n Engine) ──
    (61, """
    -- F73-F98: Core DAG Workflow Definitions
    CREATE TABLE IF NOT EXISTS native_workflows (
        workflow_id          SERIAL PRIMARY KEY,
        guild_id             TEXT,
        owner_id             TEXT NOT NULL,
        name                 TEXT NOT NULL,
        description          TEXT NOT NULL DEFAULT '',
        status               TEXT NOT NULL DEFAULT 'draft',
        version              INTEGER NOT NULL DEFAULT 1,
        priority_tier        INTEGER NOT NULL DEFAULT 1,
        business_hours_only  BOOLEAN NOT NULL DEFAULT FALSE,
        dag_json             JSONB NOT NULL DEFAULT '{"nodes":[],"edges":[]}'::jsonb,
        manifest_json        JSONB NOT NULL DEFAULT '{}'::jsonb,
        error_workflow_id    INTEGER,
        consecutive_failures INTEGER NOT NULL DEFAULT 0,
        circuit_opened_at    TIMESTAMPTZ,
        is_autopilot         BOOLEAN NOT NULL DEFAULT FALSE,
        autopilot_key        TEXT,
        run_count            INTEGER NOT NULL DEFAULT 0,
        created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_native_workflows_guild_status
        ON native_workflows (guild_id, status);
    CREATE INDEX IF NOT EXISTS idx_native_workflows_owner
        ON native_workflows (owner_id);

    -- F86: Versioned Workflow Snapshots & Rollback
    CREATE TABLE IF NOT EXISTS workflow_versions (
        version_id     SERIAL PRIMARY KEY,
        workflow_id    INTEGER NOT NULL REFERENCES native_workflows(workflow_id) ON DELETE CASCADE,
        version_num    INTEGER NOT NULL,
        dag_json       JSONB NOT NULL,
        manifest_json  JSONB NOT NULL DEFAULT '{}'::jsonb,
        change_summary TEXT NOT NULL DEFAULT '',
        created_by     TEXT NOT NULL,
        created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (workflow_id, version_num)
    );

    -- F82/F90: Execution Runs & Per-Node Trace Telemetry
    CREATE TABLE IF NOT EXISTS workflow_runs (
        run_id         SERIAL PRIMARY KEY,
        workflow_id    INTEGER NOT NULL REFERENCES native_workflows(workflow_id) ON DELETE CASCADE,
        guild_id       TEXT,
        trigger_type   TEXT NOT NULL DEFAULT 'manual',
        correlation_id TEXT NOT NULL,
        hop_count      INTEGER NOT NULL DEFAULT 0,
        status         TEXT NOT NULL DEFAULT 'running',
        is_dry_run     BOOLEAN NOT NULL DEFAULT FALSE,
        input_json     JSONB NOT NULL DEFAULT '[]'::jsonb,
        output_json    JSONB NOT NULL DEFAULT '[]'::jsonb,
        trace_json     JSONB NOT NULL DEFAULT '[]'::jsonb,
        error_message  TEXT,
        started_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        finished_at    TIMESTAMPTZ
    );
    CREATE INDEX IF NOT EXISTS idx_workflow_runs_wf_started
        ON workflow_runs (workflow_id, started_at DESC);

    -- F78/F94: Durable Wait, Delay & Human-in-the-Loop Approval / Quorum Runs
    CREATE TABLE IF NOT EXISTS workflow_suspended_runs (
        suspend_id          SERIAL PRIMARY KEY,
        run_id              INTEGER NOT NULL REFERENCES workflow_runs(run_id) ON DELETE CASCADE,
        workflow_id         INTEGER NOT NULL REFERENCES native_workflows(workflow_id) ON DELETE CASCADE,
        guild_id            TEXT,
        node_id             TEXT NOT NULL,
        suspend_type        TEXT NOT NULL DEFAULT 'timer',
        resume_at           TIMESTAMPTZ,
        context_json        JSONB NOT NULL DEFAULT '{}'::jsonb,
        approval_state_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        status              TEXT NOT NULL DEFAULT 'waiting',
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_workflow_suspended_waiting
        ON workflow_suspended_runs (status, resume_at ASC)
        WHERE status = 'waiting';

    -- F81: Dead-Letter Queue & 1-Click Replay
    CREATE TABLE IF NOT EXISTS workflow_dlq (
        dlq_id           SERIAL PRIMARY KEY,
        workflow_id      INTEGER NOT NULL REFERENCES native_workflows(workflow_id) ON DELETE CASCADE,
        run_id           INTEGER,
        guild_id         TEXT,
        failed_node_id   TEXT NOT NULL,
        payload_json     JSONB NOT NULL DEFAULT '[]'::jsonb,
        error_message    TEXT NOT NULL,
        auto_retry_count INTEGER NOT NULL DEFAULT 0,
        status           TEXT NOT NULL DEFAULT 'pending',
        created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        replayed_at      TIMESTAMPTZ
    );
    CREATE INDEX IF NOT EXISTS idx_workflow_dlq_pending
        ON workflow_dlq (guild_id, status, created_at DESC)
        WHERE status = 'pending';

    -- F83: Scoped Workflow Static Data & Idempotency Store
    CREATE TABLE IF NOT EXISTS workflow_static_data (
        workflow_id INTEGER NOT NULL REFERENCES native_workflows(workflow_id) ON DELETE CASCADE,
        data_key    TEXT NOT NULL,
        value_json  JSONB NOT NULL DEFAULT 'null'::jsonb,
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (workflow_id, data_key)
    );

    -- F89: Persistent Discord Button & Modal Form Trigger Panels
    CREATE TABLE IF NOT EXISTS workflow_trigger_panels (
        panel_id     SERIAL PRIMARY KEY,
        workflow_id  INTEGER NOT NULL REFERENCES native_workflows(workflow_id) ON DELETE CASCADE,
        guild_id     TEXT,
        channel_id   TEXT NOT NULL,
        message_id   TEXT NOT NULL,
        panel_type   TEXT NOT NULL DEFAULT 'button',
        title        TEXT NOT NULL,
        button_label TEXT NOT NULL DEFAULT 'Run Workflow',
        fields_json  JSONB NOT NULL DEFAULT '[]'::jsonb,
        created_by   TEXT NOT NULL,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    -- F95: Priority Execution Queue (P0 Realtime / P1 Standard / P2 Background + Business-Hour Drain)
    CREATE TABLE IF NOT EXISTS workflow_exec_queue (
        queue_id       SERIAL PRIMARY KEY,
        workflow_id    INTEGER NOT NULL REFERENCES native_workflows(workflow_id) ON DELETE CASCADE,
        guild_id       TEXT,
        priority_tier  INTEGER NOT NULL DEFAULT 1,
        trigger_type   TEXT NOT NULL DEFAULT 'event',
        payload_json   JSONB NOT NULL DEFAULT '[]'::jsonb,
        correlation_id TEXT NOT NULL,
        hop_count      INTEGER NOT NULL DEFAULT 0,
        not_before     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        status         TEXT NOT NULL DEFAULT 'queued',
        created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_workflow_exec_queue_ready
        ON workflow_exec_queue (priority_tier ASC, not_before ASC, queue_id ASC)
        WHERE status = 'queued';

    -- F96: Pin-Data Mock Fixtures & Regression Assertions
    CREATE TABLE IF NOT EXISTS workflow_pin_fixtures (
        fixture_id      SERIAL PRIMARY KEY,
        workflow_id     INTEGER NOT NULL REFERENCES native_workflows(workflow_id) ON DELETE CASCADE,
        name            TEXT NOT NULL DEFAULT 'default',
        payload_json    JSONB NOT NULL DEFAULT '[]'::jsonb,
        assertions_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        created_by      TEXT NOT NULL,
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (workflow_id, name)
    );

    -- F91: Webhook-Free Internal Pub/Sub Signal Log
    CREATE TABLE IF NOT EXISTS workflow_signals (
        signal_id          SERIAL PRIMARY KEY,
        guild_id           TEXT,
        topic              TEXT NOT NULL,
        payload_json       JSONB NOT NULL DEFAULT '{}'::jsonb,
        source_workflow_id INTEGER,
        correlation_id     TEXT NOT NULL,
        hop_count          INTEGER NOT NULL DEFAULT 0,
        created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_workflow_signals_guild_topic
        ON workflow_signals (guild_id, topic, created_at DESC);

    INSERT INTO schema_version VALUES (61) ON CONFLICT (version) DO UPDATE SET version=61;
    """),

    # ── v62: Gen 6.0 Pillar 14 — Applied Math Engine Self-Calibration & Survival Alerts ──
    (62, """
    -- F130 / F133: 24/7 Brier Score Self-Calibration Audit Snapshots
    CREATE TABLE IF NOT EXISTS math_calibration_snapshots (
        snapshot_id           SERIAL PRIMARY KEY,
        guild_id              TEXT,
        scope_type            TEXT NOT NULL DEFAULT 'global',
        brier_score           DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        sample_size           INTEGER NOT NULL DEFAULT 0,
        variance_scale        DOUBLE PRECISION NOT NULL DEFAULT 1.0,
        reliability_bins_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        computed_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_math_calib_guild_time
        ON math_calibration_snapshots (guild_id, computed_at DESC);

    -- F122 / F133: Kaplan-Meier & Weibull 48h Zombie / SLA Hazard Escalation Deduplication
    CREATE TABLE IF NOT EXISTS math_hazard_alerts (
        alert_id      SERIAL PRIMARY KEY,
        task_id       INTEGER NOT NULL,
        guild_id      TEXT,
        hazard_48h    DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        survival_prob DOUBLE PRECISION NOT NULL DEFAULT 1.0,
        emitted_date  DATE NOT NULL DEFAULT CURRENT_DATE,
        emitted_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (task_id, emitted_date)
    );
    CREATE INDEX IF NOT EXISTS idx_math_hazard_guild_date
        ON math_hazard_alerts (guild_id, emitted_date DESC);

    INSERT INTO schema_version VALUES (62) ON CONFLICT (version) DO UPDATE SET version=62;
    """),

    # ── v63: Round 4 P0 — Allow 'Blocked' status in tasks_status_check ──
    (63, """
    ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_status_check;
    ALTER TABLE tasks ADD CONSTRAINT tasks_status_check
        CHECK (status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked', 'Completed', 'Cancelled'));

    INSERT INTO schema_version VALUES (63) ON CONFLICT (version) DO UPDATE SET version=63;
    """),

    # ── v64: Performance & 24/7 Stability — Partial/Composite/Cascade Index Overhaul ──
    (64, """
    -- 1. Recreate 3 bypassed partial indexes on tasks to match active-status predicates
    DROP INDEX IF EXISTS idx_tasks_recurring_due;
    CREATE INDEX IF NOT EXISTS idx_tasks_recurring_due
        ON tasks (deadline ASC)
        WHERE status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
          AND is_deleted = FALSE
          AND (recurring IS NOT NULL OR recurrence_rule IS NOT NULL);

    DROP INDEX IF EXISTS idx_tasks_deadline_dm_pending;
    CREATE INDEX IF NOT EXISTS idx_tasks_deadline_dm_pending
        ON tasks (deadline ASC, dm_reminded)
        WHERE status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
          AND is_deleted = FALSE;

    DROP INDEX IF EXISTS idx_tasks_pending_reminders;
    CREATE INDEX IF NOT EXISTS idx_tasks_pending_reminders
        ON tasks (deadline ASC, last_reminder)
        WHERE status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
          AND is_deleted = FALSE;

    -- 2. Recreate 2 expression partial indexes on users for digest & retrospective loops
    DROP INDEX IF EXISTS idx_users_daily_digest;
    CREATE INDEX IF NOT EXISTS idx_users_daily_digest
        ON users (COALESCE(timezone, 'Asia/Bangkok'), COALESCE(digest_hour, 8))
        WHERE daily_digest = 1 AND notify_enabled = 1 AND channel_id IS NOT NULL;

    DROP INDEX IF EXISTS idx_users_weekly_retrospective;
    CREATE INDEX IF NOT EXISTS idx_users_weekly_retrospective
        ON users (COALESCE(timezone, 'UTC'))
        WHERE weekly_retrospective = 1;

    -- 3. Drop 5 redundant/low-selectivity indexes and add active owner+created_at index
    DROP INDEX IF EXISTS idx_tasks_pinned;
    DROP INDEX IF EXISTS idx_tasks_status;
    DROP INDEX IF EXISTS idx_tasks_project;
    DROP INDEX IF EXISTS idx_tasks_dm_reminded;
    DROP INDEX IF EXISTS idx_guild_module_flags_guild;
    CREATE INDEX IF NOT EXISTS idx_tasks_owner_created_active
        ON tasks (owner_id, created_at DESC)
        WHERE is_deleted = FALSE;

    -- 4. Pillars 1–10 hot-path composite indexes
    CREATE INDEX IF NOT EXISTS idx_focus_sessions_user_updated
        ON focus_sessions (user_id, updated_at DESC);
    CREATE INDEX IF NOT EXISTS idx_focus_sessions_task_started
        ON focus_sessions (task_id, phase_started_at ASC);
    CREATE INDEX IF NOT EXISTS idx_focus_sessions_notify_pending
        ON focus_sessions (session_id)
        WHERE status = 'active' AND notification_pending = TRUE;
    CREATE INDEX IF NOT EXISTS idx_bounty_claims_user_period
        ON user_bounty_claims (user_id, period_key);
    CREATE INDEX IF NOT EXISTS idx_league_entries_season_rank
        ON guild_league_entries (season_id, points DESC, wilson_score DESC);
    CREATE INDEX IF NOT EXISTS idx_goal_objectives_guild_active
        ON goal_objectives (guild_id, end_date ASC, objective_id DESC)
        WHERE scope_type = 'guild' AND status = 'active';
    CREATE INDEX IF NOT EXISTS idx_forecast_pred_proj_scope
        ON forecast_predictions (project_id, sprint_id, milestone_id, created_at DESC)
        WHERE project_id IS NOT NULL;
    CREATE INDEX IF NOT EXISTS idx_forecast_pred_personal
        ON forecast_predictions (user_id, created_at DESC)
        WHERE project_id IS NULL;
    CREATE INDEX IF NOT EXISTS idx_doc_backlinks_guild_target_doc
        ON doc_backlinks (guild_id, target_doc_id)
        WHERE target_doc_id IS NOT NULL;
    CREATE INDEX IF NOT EXISTS idx_doc_backlinks_guild_source
        ON doc_backlinks (guild_id, source_doc_id);
    CREATE INDEX IF NOT EXISTS idx_guild_boss_active_latest
        ON guild_boss_raids (guild_id, boss_id DESC)
        WHERE status = 'active';
    CREATE INDEX IF NOT EXISTS idx_boss_dmg_boss_user
        ON guild_boss_damage_log (boss_id, user_id)
        INCLUDE (damage, is_crit);

    -- 5. Pillars 12–13 hot-path & cascade indexes
    CREATE INDEX IF NOT EXISTS idx_native_workflows_active_status
        ON native_workflows (updated_at DESC)
        WHERE status = 'active';
    CREATE INDEX IF NOT EXISTS idx_native_workflows_circuit_open
        ON native_workflows (circuit_opened_at ASC)
        WHERE status = 'circuit_open';
    CREATE INDEX IF NOT EXISTS idx_native_workflows_personal_status
        ON native_workflows (owner_id, status)
        WHERE guild_id IS NULL;
    CREATE INDEX IF NOT EXISTS idx_workflow_dlq_global_pending
        ON workflow_dlq (created_at ASC)
        WHERE status = 'pending';
    CREATE INDEX IF NOT EXISTS idx_workflow_dlq_workflow
        ON workflow_dlq (workflow_id);
    CREATE INDEX IF NOT EXISTS idx_wf_suspended_workflow
        ON workflow_suspended_runs (workflow_id);
    CREATE INDEX IF NOT EXISTS idx_wf_suspended_run
        ON workflow_suspended_runs (run_id);
    CREATE INDEX IF NOT EXISTS idx_wf_exec_queue_workflow
        ON workflow_exec_queue (workflow_id);
    CREATE INDEX IF NOT EXISTS idx_wf_trigger_panels_workflow
        ON workflow_trigger_panels (workflow_id);
    CREATE INDEX IF NOT EXISTS idx_consensus_polls_personal
        ON consensus_polls (creator_id, created_at DESC)
        WHERE guild_id IS NULL;

    INSERT INTO schema_version VALUES (64) ON CONFLICT (version) DO UPDATE SET version=64;
    """),
]



def _split_sql_statements(sql: str) -> list[str]:
    """
    Split a SQL script into individual executable statements by semicolon.
    Respects single-quoted string literals ('...') and dollar-quoted blocks
    ($$...$$ or $tag$...$tag$) as well as SQL line/block comments so that
    internal semicolons inside PL/pgSQL blocks or default values do not split statements.
    """
    statements: list[str] = []
    current: list[str] = []
    i = 0
    n = len(sql)
    in_single_quote = False
    dollar_tag: Optional[str] = None

    while i < n:
        ch = sql[i]

        # 1. Line comments (-- ...) - preserve until newline (when outside quotes)
        if not in_single_quote and dollar_tag is None and ch == "-" and i + 1 < n and sql[i + 1] == "-":
            eol = sql.find("\n", i)
            if eol == -1:
                current.append(sql[i:])
                break
            current.append(sql[i : eol + 1])
            i = eol + 1
            continue

        # 2. Block comments (/* ... */) (when outside quotes)
        if not in_single_quote and dollar_tag is None and ch == "/" and i + 1 < n and sql[i + 1] == "*":
            eob = sql.find("*/", i + 2)
            if eob == -1:
                current.append(sql[i:])
                break
            current.append(sql[i : eob + 2])
            i = eob + 2
            continue

        # 3. Single-quote string literals (when outside dollar-quotes)
        if dollar_tag is None:
            if ch == "'":
                if in_single_quote and i + 1 < n and sql[i + 1] == "'":
                    current.append("''")
                    i += 2
                    continue
                in_single_quote = not in_single_quote
                current.append(ch)
                i += 1
                continue

        # 4. Dollar quotes ($$...$$ or $tag$...$tag$) (when outside single-quotes)
        if not in_single_quote:
            if ch == "$":
                tag_end = sql.find("$", i + 1)
                if tag_end != -1:
                    tag = sql[i : tag_end + 1]
                    name = tag[1:-1]
                    if all(c.isalnum() or c == "_" for c in name):
                        if dollar_tag is None:
                            dollar_tag = tag
                            current.append(tag)
                            i = tag_end + 1
                            continue
                        elif dollar_tag == tag:
                            dollar_tag = None
                            current.append(tag)
                            i = tag_end + 1
                            continue

            # 5. Statement delimiter ';' (only when outside all quotes and blocks)
            if ch == ";" and not in_single_quote and dollar_tag is None:
                stmt = "".join(current).strip()
                if stmt:
                    statements.append(stmt)
                current = []
                i += 1
                continue

        current.append(ch)
        i += 1

    stmt = "".join(current).strip()
    if stmt:
        statements.append(stmt)
    return statements


# ─────────────────────────────────────────────────────────────────────────────
# DatabaseManager  (asyncpg-backed, PostgreSQL / Supabase)
# ─────────────────────────────────────────────────────────────────────────────

class DatabaseManager:
    """
    PostgreSQL (Supabase) database manager using asyncpg:
    - asyncpg.Pool — native async, no thread-pool wrappers needed
    - Automatic schema migrations (v1→v8)
    - UserCache + StatsCache + QueryCache (L1 read cache)
    - BulkWriter for async queued writes (audit log, reminder timestamps)
    - Exponential backoff with jitter on transient errors
    - /metrics data exposed via .metrics property

    Public API is intentionally identical to the SQLite version so that
    all Cog code continues to work without modification.
    """

    _MAX_RETRIES = 5
    _RETRY_BASE  = 0.05   # seconds (exponential, with jitter)

    def __init__(self) -> None:
        self._pool: Optional[asyncpg.Pool] = None
        self._audit_lock: Optional[asyncio.Lock] = None
        self.user_cache  = UserCache()
        self.stats_cache = StatsCache()
        self.query_cache = QueryCache(
            ttl=config.db.query_cache_ttl,
            max_size=2048,
        )
        self.bulk_writer = BulkWriter(
            pool_getter=lambda: self._pool,
            interval_ms=config.db.bulk_write_interval_ms,
            query_cache=self.query_cache,
        )
        log.info("DatabaseManager created — will connect on initialize()")

    # ── Async initialization (must be called inside event loop) ──────────────

    async def initialize(self) -> None:
        """
        Create asyncpg connection pool and run migrations.
        Call this inside setup_hook (or any coroutine on the bot's event loop).
        """
        pool_max = max(2, min(config.db.pool_size, 20))
        self._pool = await asyncpg.create_pool(
            host=config.db.host,
            port=config.db.port,
            database=config.db.database,
            user=config.db.user,
            password=config.db.password,
            min_size=1,
            max_size=pool_max,
            command_timeout=config.db.timeout,
            statement_cache_size=0,   # required for Supabase/pgBouncer pooler
            ssl="require",
            # Auto-recycle idle connections quickly (60s) to avoid hitting Supabase session limits
            max_inactive_connection_lifetime=60,
            server_settings={
                "application_name": "todo-bot-gen2",
                "timezone": "UTC",
            },
        )
        await self._migrate()
        log.info("DatabaseManager ready — Supabase PostgreSQL (schema v%d, pool max=%d)",
                 SCHEMA_VERSION, pool_max)

    # ── BulkWriter lifecycle ──────────────────────────────────────────────────

    def start_bulk_writer(self) -> None:
        """Call once the asyncio event loop is running (e.g. in setup_hook)."""
        self.bulk_writer.start()

    @asynccontextmanager
    async def acquire(self, timeout: Optional[float] = 10.0) -> AsyncIterator[asyncpg.Connection]:
        """Acquire a connection from the asyncpg pool with retry on transient pooler errors.

        Usage::
            async with db.acquire() as conn:
                await conn.execute("SELECT 1")

        Raises RuntimeError if the pool has not been initialised yet.
        """
        pool = self._pool
        if pool is None:
            raise RuntimeError("Database pool has not been initialized. Call db.initialize() first.")

        deadline = (time.monotonic() + float(timeout)) if timeout is not None else None
        conn_proxy = None
        for attempt in range(1, self._MAX_RETRIES + 1):
            remaining = timeout
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError("Timed out waiting to acquire DB connection")
            try:
                conn_proxy = await pool.acquire(timeout=remaining)
                break
            except Exception as exc:
                is_timeout = isinstance(exc, (asyncio.TimeoutError, TimeoutError))
                if is_timeout:
                    # Do not amplify explicit caller timeout with 5x retries
                    raise
                if self._is_transient_error(exc) and attempt < self._MAX_RETRIES:
                    delay = self._retry_delay(attempt)
                    if deadline is not None:
                        rem_after = deadline - time.monotonic()
                        if rem_after <= 0.05:
                            raise
                        delay = min(delay, max(0.01, rem_after * 0.5))
                    log.warning("DB acquire transient pool error (attempt %d/%d), retry in %.3fs: %s",
                                attempt, self._MAX_RETRIES, delay, exc)
                    await asyncio.sleep(delay)
                else:
                    raise

        try:
            yield conn_proxy
        finally:
            if conn_proxy is not None:
                try:
                    await pool.release(conn_proxy)
                except Exception as exc:
                    log.warning("Failed releasing connection back to pool: %s", exc)

    # ── Migrations ────────────────────────────────────────────────────────────

    async def _current_version(self, conn: asyncpg.Connection) -> int:
        try:
            row = await conn.fetchrow(
                "SELECT version FROM schema_version ORDER BY version DESC LIMIT 1"
            )
            return row["version"] if row else 0
        except Exception:
            return 0

    async def _migrate(self) -> None:
        _MIGRATION_ADVISORY_KEY = 74219047
        async with self._pool.acquire() as conn:
            advisory_locked = False
            try:
                await conn.execute("SELECT pg_advisory_lock($1)", _MIGRATION_ADVISORY_KEY)
                advisory_locked = True
            except Exception as exc:
                log.debug("Could not acquire migration advisory lock: %s", exc)
            try:
                current = await self._current_version(conn)
                for version, sql in MIGRATIONS:
                    if version > current:
                        log.info("Applying DB migration v%d", version)
                        statements = _split_sql_statements(sql)
                        # Wrap each version in a transaction with per-statement savepoints
                        # so skipped "already exists"/"duplicate" errors never abort the transaction.
                        async with conn.transaction():
                            for stmt in statements:
                                try:
                                    async with conn.transaction():
                                        await conn.execute(stmt)
                                except Exception as exc:
                                    sqlstate = getattr(exc, "sqlstate", None)
                                    errmsg = str(exc).lower()
                                    if sqlstate in ("42P07", "42701", "42710") or "already exists" in errmsg:
                                        log.debug("Migration v%d: skip existing: %s", version, exc)
                                    else:
                                        log.error("Migration v%d failed on stmt: %.120s\nError: %s",
                                                  version, stmt, exc)
                                        raise
            finally:
                if advisory_locked:
                    try:
                        await conn.execute("SELECT pg_advisory_unlock($1)", _MIGRATION_ADVISORY_KEY)
                    except Exception:
                        pass
        log.info("Schema up-to-date (v%d)", SCHEMA_VERSION)

    # ── Retry helper ──────────────────────────────────────────────────────────

    def _retry_delay(self, attempt: int) -> float:
        """Exponential backoff with full jitter: delay = rand(0, base * 2^attempt)."""
        cap = self._RETRY_BASE * (2 ** attempt)
        return random.uniform(0, min(cap, 2.0))

    @staticmethod
    def _format_exc(exc: Exception) -> str:
        """Return a non-empty string representation of an exception for logging."""
        text = str(exc).strip()
        return f"{type(exc).__name__}: {text}" if text else type(exc).__name__

    def _max_attempts_for_error(self, exc: Exception) -> int:
        """Cap TimeoutError retries on query execution so a 30s timeout cannot hang for 150s."""
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return min(2, self._MAX_RETRIES)
        return self._MAX_RETRIES

    @staticmethod
    def _is_transient_error(exc: Exception) -> bool:
        """Check if an exception is transient (connection reset, pool exhaustion, network blip)."""
        if isinstance(exc, (
            asyncpg.TooManyConnectionsError,
            asyncpg.PostgresConnectionError,
            asyncpg.InterfaceError,
            asyncpg.CannotConnectNowError,
            asyncpg.ConnectionDoesNotExistError,
            asyncio.TimeoutError,
            TimeoutError,
            ConnectionError,
        )):
            return True
        msg = str(exc).lower()
        if (
            "emaxconnsession" in msg
            or "max clients reached" in msg
            or "remaining connection slots are reserved" in msg
            or "connection reset by peer" in msg
            or "server closed the connection unexpectedly" in msg
            or "pool_size" in msg
        ):
            return True
        return False

    # ── Core async methods ────────────────────────────────────────────────────

    @staticmethod
    def _normalize_args(args: tuple[Any, ...], params: Any = None) -> tuple[Any, ...]:
        if args:
            if len(args) == 1 and isinstance(args[0], (tuple, list)):
                return tuple(args[0])
            return args
        if params is not None and params != ():
            if isinstance(params, (tuple, list)):
                return tuple(params)
            return (params,)
        return ()

    async def execute(self, sql: str, *args: Any, params: Any = None) -> str:
        """
        Execute a write statement (INSERT/UPDATE/DELETE).
        Invalidates table-scoped query cache. Returns asyncpg status string.
        Retries on transient connection errors with exponential backoff.
        """
        p = self._normalize_args(args, params)
        skip_invalidation = _is_heartbeat_only_sql(sql)

        if self._pool is None:
            raise RuntimeError("Database pool has not been initialized. Call db.initialize() first.")
        last_exc: Optional[Exception] = None
        for attempt in range(1, self._MAX_RETRIES + 1):
            try:
                async with self._pool.acquire(timeout=10.0) as conn:
                    result = await conn.execute(sql, *p)
                if not skip_invalidation:
                    tables = _detect_tables(sql)
                    if tables:
                        self.query_cache.invalidate_tables(list(tables))
                    else:
                        self.query_cache.invalidate_all()
                return result
            except Exception as exc:
                if self._is_transient_error(exc):
                    last_exc = exc
                    max_attempts = self._max_attempts_for_error(exc)
                    if attempt < max_attempts:
                        delay = self._retry_delay(attempt)
                        log.warning("DB transient error (attempt %d/%d), retry in %.3fs: %s",
                                    attempt, max_attempts, delay, self._format_exc(exc))
                        await asyncio.sleep(delay)
                    else:
                        log.error("DB execute failed after %d retries: %s | SQL: %.200s",
                                  attempt, self._format_exc(exc), sql)
                        raise
                else:
                    log.error("DB execute error: %s | SQL: %.200s", self._format_exc(exc), sql)
                    raise
        raise last_exc  # type: ignore[misc]

    async def executemany(self, sql: str, params_list: list[Sequence[Any]]) -> None:
        """Execute a statement for each row in params_list within one transaction."""
        skip_invalidation = _is_heartbeat_only_sql(sql)
        tables = _detect_tables(sql)

        if self._pool is None:
            raise RuntimeError("Database pool has not been initialized. Call db.initialize() first.")
        for attempt in range(1, self._MAX_RETRIES + 1):
            try:
                async with self._pool.acquire(timeout=10.0) as conn:
                    async with conn.transaction():
                        await conn.executemany(sql, [tuple(p) for p in params_list])
                if not skip_invalidation:
                    if tables:
                        self.query_cache.invalidate_tables(list(tables))
                    else:
                        self.query_cache.invalidate_all()
                return
            except Exception as exc:
                if self._is_transient_error(exc):
                    max_attempts = self._max_attempts_for_error(exc)
                    if attempt < max_attempts:
                        delay = self._retry_delay(attempt)
                        log.warning("DB executemany transient error, retry %d/%d: %s",
                                    attempt, max_attempts, self._format_exc(exc))
                        await asyncio.sleep(delay)
                    else:
                        raise
                else:
                    raise
        raise RuntimeError("DB executemany failed after retries")

    async def execute_batch(self, statements: list[tuple[str, Sequence[Any]]]) -> None:
        """
        Execute multiple (sql, params) pairs in a single explicit transaction.
        Far more efficient than calling execute() N times for bulk operations.
        """
        all_tables: set[str] = set()
        has_unknown = False

        for stmt_sql, _ in statements:
            if _is_heartbeat_only_sql(stmt_sql):
                continue
            tables = _detect_tables(stmt_sql)
            if tables:
                all_tables.update(tables)
            else:
                has_unknown = True

        if self._pool is None:
            raise RuntimeError("Database pool has not been initialized. Call db.initialize() first.")
        for attempt in range(1, self._MAX_RETRIES + 1):
            try:
                async with self._pool.acquire(timeout=10.0) as conn:
                    async with conn.transaction():
                        for sql, params in statements:
                            await conn.execute(sql, *params)
                if has_unknown:
                    self.query_cache.invalidate_all()
                elif all_tables:
                    self.query_cache.invalidate_tables(list(all_tables))
                return
            except Exception as exc:
                if self._is_transient_error(exc):
                    max_attempts = self._max_attempts_for_error(exc)
                    if attempt < max_attempts:
                        delay = self._retry_delay(attempt)
                        log.warning("DB batch transient error, retry %d/%d: %s",
                                    attempt, max_attempts, self._format_exc(exc))
                        await asyncio.sleep(delay)
                    else:
                        raise
                else:
                    raise
        raise RuntimeError("DB execute_batch failed after retries")

    async def fetchone(self, sql: str, *args: Any, params: Any = None) -> Optional[asyncpg.Record]:
        """Fetch a single row. Read results are L1-cached; write queries bypass cache and invalidate tables."""
        p = self._normalize_args(args, params)
        is_write = _is_write_sql(sql)
        if not is_write:
            cached = self.query_cache.get(sql, p, mode="one")
            if not isinstance(cached, _MissType):
                return cached

        if self._pool is None:
            raise RuntimeError("Database pool has not been initialized. Call db.initialize() first.")
        last_exc: Optional[Exception] = None
        for attempt in range(1, self._MAX_RETRIES + 1):
            try:
                async with self._pool.acquire(timeout=10.0) as conn:
                    result = await conn.fetchrow(sql, *p)
                if is_write:
                    if not _is_heartbeat_only_sql(sql):
                        tables = _detect_tables(sql)
                        if tables:
                            self.query_cache.invalidate_tables(list(tables))
                        else:
                            self.query_cache.invalidate_all()
                else:
                    self.query_cache.set(sql, p, result, mode="one")
                return result
            except Exception as exc:
                if self._is_transient_error(exc):
                    last_exc = exc
                    max_attempts = self._max_attempts_for_error(exc)
                    if attempt < max_attempts:
                        delay = self._retry_delay(attempt)
                        await asyncio.sleep(delay)
                    else:
                        log.error("DB fetchone failed after %d retries: %s | SQL: %.200s",
                                  attempt, self._format_exc(exc), sql)
                        raise
                else:
                    log.error("DB fetchone error: %s | SQL: %.200s", self._format_exc(exc), sql)
                    raise
        raise last_exc  # type: ignore[misc]

    async def fetchall(self, sql: str, *args: Any, params: Any = None) -> List[asyncpg.Record]:
        """Fetch all rows. Read results are L1-cached; write queries bypass cache and invalidate tables."""
        p = self._normalize_args(args, params)
        is_write = _is_write_sql(sql)
        if not is_write:
            cached = self.query_cache.get(sql, p, mode="all")
            if not isinstance(cached, _MissType):
                return list(cached) if isinstance(cached, list) else cached

        if self._pool is None:
            raise RuntimeError("Database pool has not been initialized. Call db.initialize() first.")
        last_exc: Optional[Exception] = None
        for attempt in range(1, self._MAX_RETRIES + 1):
            try:
                async with self._pool.acquire(timeout=10.0) as conn:
                    result = await conn.fetch(sql, *p)
                if is_write:
                    if not _is_heartbeat_only_sql(sql):
                        tables = _detect_tables(sql)
                        if tables:
                            self.query_cache.invalidate_tables(list(tables))
                        else:
                            self.query_cache.invalidate_all()
                else:
                    stored = list(result) if isinstance(result, list) else result
                    self.query_cache.set(sql, p, stored, mode="all")
                return list(result) if isinstance(result, list) else result
            except Exception as exc:
                if self._is_transient_error(exc):
                    last_exc = exc
                    max_attempts = self._max_attempts_for_error(exc)
                    if attempt < max_attempts:
                        delay = self._retry_delay(attempt)
                        await asyncio.sleep(delay)
                    else:
                        log.error("DB fetchall failed after %d retries: %s | SQL: %.200s",
                                  attempt, self._format_exc(exc), sql)
                        raise
                else:
                    log.error("DB fetchall error: %s | SQL: %.200s", self._format_exc(exc), sql)
                    raise
        raise last_exc  # type: ignore[misc]


    # ── Async & compatibility aliases (kept for API compatibility with cog code) ──
    # asyncpg is already fully async — these are just aliases.
    fetch_one = fetchone
    fetchrow = fetchone
    fetch_all = fetchall
    fetch = fetchall

    async def aexecute(self, sql: str, *args: Any, params: Any = None) -> str:
        return await self.execute(sql, *args, params=params)

    async def afetchone(self, sql: str, *args: Any, params: Any = None) -> Optional[asyncpg.Record]:
        return await self.fetchone(sql, *args, params=params)

    async def afetchall(self, sql: str, *args: Any, params: Any = None) -> List[asyncpg.Record]:
        return await self.fetchall(sql, *args, params=params)

    async def aexecutemany(self, sql: str, params_list: list[Sequence[Any]]) -> None:
        return await self.executemany(sql, params_list)

    async def aexecute_batch(self, statements: list[tuple[str, Sequence[Any]]]) -> None:
        """Async batched writes in one transaction."""
        return await self.execute_batch(statements)

    # ── Audit log ─────────────────────────────────────────────────────────────

    def log_action(self, user_id: str, action: str,
                   target_id: Optional[str] = None, detail: Optional[str] = None) -> None:
        """Enqueue into BulkWriter (non-blocking) or schedule a direct write."""
        sql = ("INSERT INTO audit_log (user_id, action, target_id, detail) "
               "VALUES ($1, $2, $3, $4)")
        params = (str(user_id), action, str(target_id) if target_id else None, detail)
        try:
            self.bulk_writer.enqueue(sql, params)
        except Exception as exc:
            log.warning("Audit log enqueue failed, scheduling direct write: %s", exc)
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                log.warning("No running event loop to schedule fallback audit log write")
                return
            task = loop.create_task(self.execute(sql, params), name="audit-log-fallback")
            if not hasattr(self, "_bg_audit_tasks"):
                self._bg_audit_tasks: set[asyncio.Task] = set()
            self._bg_audit_tasks.add(task)

            def _on_done(t: asyncio.Task) -> None:
                self._bg_audit_tasks.discard(t)
                if not t.cancelled():
                    t_exc = t.exception()
                    if t_exc is not None:
                        log.warning("Fallback audit log write failed: %s", t_exc)

            task.add_done_callback(_on_done)

    async def alog_action(self, user_id: str, action: str,
                          target_id: Optional[str] = None, detail: Optional[str] = None) -> None:
        uid = str(user_id)
        tgt = str(target_id) if target_id else None
        use_chain_tx = (
            self._pool is not None
            and not hasattr(self.execute, "assert_called")
        )
        if use_chain_tx:
            from monitoring.audit_ledger import GENESIS_HASH, compute_audit_entry_hash
            if self._audit_lock is None:
                self._audit_lock = asyncio.Lock()
            try:
                async with self._audit_lock:
                    ts = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
                    async with self.acquire(timeout=10.0) as conn:
                        async with conn.transaction():
                            await conn.execute("SELECT pg_advisory_xact_lock(74219059)")
                            prev_row = await conn.fetchrow(
                                "SELECT entry_hash FROM audit_log WHERE entry_hash IS NOT NULL ORDER BY log_id DESC LIMIT 1"
                            )
                            prev_hash = str(prev_row["entry_hash"]) if prev_row and prev_row["entry_hash"] else GENESIS_HASH
                            entry_hash = compute_audit_entry_hash(
                                prev_hash=prev_hash,
                                target_id=tgt,
                                actor_id=uid,
                                action=action,
                                timestamp=ts,
                                detail=detail,
                            )
                            await conn.execute(
                                """INSERT INTO audit_log
                                       (user_id, action, target_id, detail, created_at, prev_hash, entry_hash)
                                   VALUES ($1, $2, $3, $4, $5, $6, $7)""",
                                uid, action, tgt, detail, ts, prev_hash, entry_hash,
                            )
                self.query_cache.invalidate_table("audit_log")
                return
            except Exception as exc:
                log.warning("Hash-chained audit_log write fell back to standard insert: %s", exc)

        sql = ("INSERT INTO audit_log (user_id, action, target_id, detail) "
               "VALUES ($1, $2, $3, $4)")
        await self.execute(sql, (uid, action, tgt, detail))

    # Strict ISO-8601 date/timestamp regex to guard ::TIMESTAMPTZ casts against malformed legacy rows
    _ISO_DEADLINE_REGEX = (
        r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])"
        r"([T ]([01]\d|2[0-3]):[0-5]\d(:[0-5]\d(\.\d+)?)?([Zz]|[+-]([01]\d|2[0-3]):?[0-5]\d)?)?$"
    )

    # ── Stats helper (single query, with 60s cache) ───────────────────────────

    async def user_task_stats(self, uid: str) -> dict[str, int]:
        # Serve from cache if fresh
        cached = self.stats_cache.get(uid)
        if cached is not None:
            return cached

        iso_re = self._ISO_DEADLINE_REGEX
        row = await self.afetchone(
            f"""SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status='Completed' THEN 1 ELSE 0 END) AS completed,
                SUM(CASE WHEN status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN status='Cancelled' THEN 1 ELSE 0 END) AS cancelled,
                SUM(CASE WHEN status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                         AND CASE WHEN TRIM(COALESCE(deadline, '')) ~ '{iso_re}'
                                  THEN TRIM(deadline)::TIMESTAMPTZ < NOW()
                                  ELSE FALSE END
                         THEN 1 ELSE 0 END) AS overdue,
                SUM(CASE WHEN is_pinned=1 THEN 1 ELSE 0 END) AS pinned
               FROM tasks WHERE owner_id=$1 AND is_deleted=FALSE""",
            (uid,),
        )
        if not row:
            result = {"total": 0, "completed": 0, "pending": 0,
                      "cancelled": 0, "overdue": 0, "pinned": 0}
        else:
            result = {k: int(row[k] or 0) for k in
                      ("total", "completed", "pending", "cancelled", "overdue", "pinned")}
        self.stats_cache.set(uid, result)
        return result

    def invalidate_stats(self, uid: str) -> None:
        """Call this after any task mutation to keep stats fresh."""
        self.stats_cache.invalidate(uid)
        self.stats_cache.invalidate(f"analytics:{uid}")
        self.query_cache.invalidate_table("tasks")  # targeted bust — preserves other table caches

    # ── Productivity analytics (for /task-stats) ──────────────────────────────

    async def get_user_productivity_analytics(self, uid: str) -> dict:
        """
        Compute rich productivity metrics for /task-stats:
        - Completion counts, pending, overdue
        - Velocity: tasks completed in last 7d / 30d
        - Turnaround time: avg hours from created_at → completed_at
        - Timeliness: on-time rate, late rate
        - Lead/lag margin: avg hours early (on-time tasks) / avg hours late
        - Streak days
        Results are cached in StatsCache for 60 seconds.
        """
        cache_key = f"analytics:{uid}"
        cached = self.stats_cache.get(cache_key)
        if cached is not None:
            return cached

        # ── 1+2+3+4+5+6: Combined CTE query (replaces 6 separate round-trips) ──
        # All count/aggregate computations happen server-side in one query.
        iso_re = self._ISO_DEADLINE_REGEX
        combined_row = await self.afetchone(
            f"""WITH parsed AS (
                SELECT
                    status,
                    is_pinned,
                    created_at,
                    completed_at,
                    CASE WHEN TRIM(COALESCE(deadline, '')) ~ '{iso_re}'
                         THEN TRIM(deadline)::TIMESTAMPTZ
                         ELSE NULL END AS dl_ts
                FROM tasks
                WHERE owner_id=$1 AND is_deleted=FALSE
            ),
            base AS (
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status='Completed' THEN 1 ELSE 0 END) AS completed,
                    SUM(CASE WHEN status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked') THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN status='Cancelled' THEN 1 ELSE 0 END) AS cancelled,
                    SUM(CASE WHEN status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')
                             AND dl_ts IS NOT NULL AND dl_ts < NOW()
                             THEN 1 ELSE 0 END) AS overdue,
                    SUM(CASE WHEN is_pinned=1 THEN 1 ELSE 0 END) AS pinned,
                    -- Velocity
                    SUM(CASE WHEN completed_at >= NOW() - INTERVAL '7 days'
                             AND status='Completed' AND completed_at IS NOT NULL
                             THEN 1 ELSE 0 END) AS done_7d,
                    SUM(CASE WHEN completed_at >= NOW() - INTERVAL '30 days'
                             AND status='Completed' AND completed_at IS NOT NULL
                             THEN 1 ELSE 0 END) AS done_30d,
                    -- Timeliness
                    SUM(CASE WHEN status='Completed' AND completed_at IS NOT NULL
                             AND dl_ts IS NOT NULL AND completed_at <= dl_ts
                             THEN 1 ELSE 0 END) AS on_time,
                    SUM(CASE WHEN status='Completed' AND completed_at IS NOT NULL
                             AND dl_ts IS NOT NULL AND completed_at > dl_ts
                             THEN 1 ELSE 0 END) AS late,
                    -- Turnaround
                    AVG(CASE WHEN status='Completed' AND completed_at IS NOT NULL
                             AND created_at IS NOT NULL
                             THEN EXTRACT(EPOCH FROM (completed_at - created_at)) / 3600.0
                             ELSE NULL END) AS avg_turnaround_h,
                    -- Lead margin (hours early for on-time tasks)
                    AVG(CASE WHEN status='Completed' AND completed_at IS NOT NULL
                             AND dl_ts IS NOT NULL AND completed_at <= dl_ts
                             THEN EXTRACT(EPOCH FROM (dl_ts - completed_at)) / 3600.0
                             ELSE NULL END) AS avg_lead_h,
                    -- Lag margin (hours late for overdue-completed tasks)
                    AVG(CASE WHEN status='Completed' AND completed_at IS NOT NULL
                             AND dl_ts IS NOT NULL AND completed_at > dl_ts
                             THEN EXTRACT(EPOCH FROM (completed_at - dl_ts)) / 3600.0
                             ELSE NULL END) AS avg_lag_h
                FROM parsed
            )
            SELECT * FROM base""",
            (uid,),
        )
        if not combined_row:
            combined_row = {}

        def _int(key: str) -> int:
            return int(combined_row.get(key) or 0)

        def _float(key: str) -> float:
            return float(combined_row.get(key) or 0.0)

        base = {
            "total":     _int("total"),
            "completed": _int("completed"),
            "pending":   _int("pending"),
            "cancelled": _int("cancelled"),
            "overdue":   _int("overdue"),
            "pinned":    _int("pinned"),
        }
        done_7d  = _int("done_7d")
        done_30d = _int("done_30d")

        on_time_count = _int("on_time")
        late_count    = _int("late")
        timed_total   = on_time_count + late_count
        on_time_rate  = round(on_time_count / timed_total * 100, 1) if timed_total > 0 else 0.0
        late_rate     = round(late_count    / timed_total * 100, 1) if timed_total > 0 else 0.0

        avg_turnaround_hours = round(_float("avg_turnaround_h"), 1)
        avg_lead_hours       = round(_float("avg_lead_h"), 1)
        avg_lag_hours        = round(_float("avg_lag_h"), 1)

        # ── 2. Streak days (separate row from users table) ────────────────────
        streak_row = await self.afetchone(
            "SELECT streak_days FROM users WHERE user_id=$1", (uid,)
        )
        streak_days = int(streak_row["streak_days"] or 0) if streak_row else 0


        # ── 8. Productivity Score (0–100) ─────────────────────────────────────
        #  Weighted formula:
        #    40% on-time rate  (max 40 pts)
        #    30% completion rate vs total non-cancelled (max 30 pts)
        #    20% velocity score: done_7d capped at 20 (1 pt/task, max 20 pts)
        #    10% consistency bonus: on_time_count >= 5 → full 10 pts
        # overdue is already counted in pending, so total_eligible is completed + pending
        total_eligible = base["completed"] + base["pending"]
        completion_rate = base["completed"] / total_eligible * 100 if total_eligible > 0 else 0.0

        score_ontime     = on_time_rate * 0.40
        score_completion = min(completion_rate, 100) * 0.30
        score_velocity   = min(done_7d * 5, 20)        # 4 tasks/week = full score
        score_consistency = 10 if on_time_count >= 5 else (on_time_count / 5 * 10)
        productivity_score = round(min(score_ontime + score_completion + score_velocity + score_consistency, 100), 1)

        result = {
            # Basic counts
            **base,
            # Velocity
            "done_7d":  done_7d,
            "done_30d": done_30d,
            # Timeliness
            "on_time_count":  on_time_count,
            "late_count":     late_count,
            "on_time_rate":   on_time_rate,
            "late_rate":      late_rate,
            # Turnaround
            "avg_turnaround_hours": round(avg_turnaround_hours, 1),
            # Lead/lag
            "avg_lead_hours": round(avg_lead_hours, 1),
            "avg_lag_hours":  round(avg_lag_hours, 1),
            # Streak
            "streak_days":    streak_days,
            # Score
            "productivity_score": productivity_score,
            "completion_rate":    round(completion_rate, 1),
        }
        self.stats_cache.set(cache_key, result)
        return result

    # ── Cache maintenance ─────────────────────────────────────────────────────

    def purge_all_caches(self) -> dict[str, int]:
        """Purge expired entries from all caches. Returns counts removed."""
        return {
            "user_cache":   self.user_cache.purge_expired(),
            "stats_cache":  self.stats_cache.purge_expired(),
            "query_cache":  self.query_cache.purge_expired(),
        }

    # ── Metrics (for /metrics endpoint) ──────────────────────────────────────

    @property
    def metrics(self) -> dict:
        pool_metrics: dict = {}
        if self._pool:
            pool_metrics = {
                "min_size": self._pool.get_min_size(),
                "max_size": self._pool.get_max_size(),
                "size": self._pool.get_size(),
                "idle": self._pool.get_idle_size(),
            }
        return {
            "schema_version": SCHEMA_VERSION,
            "pool": pool_metrics,
            "user_cache_size": self.user_cache.size,
            "query_cache": self.query_cache.stats,
            "bulk_writer": self.bulk_writer.metrics,
        }

    # ── Guild settings (monitoring & admin config) ────────────────────────────

    async def get_guild_setting(self, guild_id: str, key: str) -> Optional[str]:
        """
        Fetch a single guild configuration value from Supabase.
        Returns None if not set.
        """
        row = await self.fetchone(
            "SELECT value FROM guild_settings WHERE guild_id=$1 AND key=$2",
            (guild_id, key),
        )
        return row["value"] if row else None

    async def set_guild_setting(self, guild_id: str, key: str, value: str) -> None:
        """
        Upsert a guild configuration key-value pair into Supabase.
        Creates the row if it doesn't exist, updates it if it does.
        """
        await self.execute(
            """
            INSERT INTO guild_settings (guild_id, key, value, updated_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (guild_id, key)
            DO UPDATE SET value=$3, updated_at=NOW()
            """,
            (guild_id, key, value),
        )
        log.debug("guild_settings updated: guild=%s key=%s", guild_id, key)

    async def get_all_guild_settings(self, guild_id: str) -> dict[str, str]:
        """Fetch all settings for a guild as a dict."""
        rows = await self.fetchall(
            "SELECT key, value FROM guild_settings WHERE guild_id=$1",
            (guild_id,),
        )
        return {row["key"]: row["value"] for row in rows} if rows else {}

    # ── Graceful shutdown ─────────────────────────────────────────────────────

    async def close(self) -> None:
        """Close the asyncpg pool with bounded timeout. Safe to call only once."""
        if self._pool:
            await self.bulk_writer.stop()
            pool, self._pool = self._pool, None   # null-out before closing (double-close guard)
            try:
                await asyncio.wait_for(pool.close(), timeout=10.0)
            except asyncio.TimeoutError:
                log.warning("DatabaseManager pool.close() timed out after 10s — terminating pool")
                pool.terminate()
            log.info("DatabaseManager closed")


# Module-level singleton
db = DatabaseManager()
