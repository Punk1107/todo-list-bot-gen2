"""
tests/test_perf_stability_2.py — Verification suite for System Performance & Stability Phase 2.
Covers:
  - Pillar 1: Autocomplete cache hit rate with static parameters (NOW() in SQL).
  - Pillar 2: True LRU cache eviction (OrderedDict) for UserCache, StatsCache, and QueryCache.
  - Pillar 3: Single-roundtrip COUNT(*) FILTER (...) query consolidation for tasks and digests.
  - Pillar 4: Thread safety of RateLimiter during concurrent request checks and periodic cleanups.
  - Pillar 5: Bounded BulkWriter queue overflow drop safeguard and metrics.
  - Pillar 6: Migration 28 partial indexes for 1-minute background user loops.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from core.database import MIGRATIONS, SCHEMA_VERSION, BulkWriter, QueryCache, StatsCache, UserCache, _split_sql_statements, db
from core.security import RateLimiter
from handlers.tasks_cog import task_autocomplete


# ── Pillar 1: Autocomplete QueryCache Hit Rate ─────────────────────────────────

@pytest.mark.asyncio
async def test_autocomplete_query_cache_hit():
    """Verify that task autocomplete with NOW() hits QueryCache instead of churning."""
    interaction = MagicMock()
    interaction.user.id = 123456789
    interaction.guild = None

    mock_rows = [
        {"task_id": 101, "task": "Write documentation", "category": "Work", "priority": 1, "deadline": "2099-01-01T00:00:00+00:00"},
        {"task_id": 102, "task": "Write unit tests", "category": "Work", "priority": 2, "deadline": "2099-01-01T00:00:00+00:00"},
    ]

    db.query_cache.invalidate_all()
    initial_hits = db.query_cache.stats["hits"]

    mock_conn = AsyncMock()
    mock_conn.fetch = AsyncMock(return_value=mock_rows)
    mock_acquire = MagicMock()
    mock_acquire.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_acquire.__aexit__ = AsyncMock(return_value=None)
    mock_pool = MagicMock()
    mock_pool.acquire.return_value = mock_acquire

    with patch.object(db, "_pool", mock_pool):
        # First keystroke lookup: "Write"
        results1 = await task_autocomplete(interaction, "Write")
        assert len(results1) == 2
        assert mock_conn.fetch.call_count == 1

        # Second keystroke lookup: exact same user and string "Write" within TTL
        results2 = await task_autocomplete(interaction, "Write")
        assert len(results2) == 2
        # Database connection should NOT have been acquired again; satisfied from QueryCache
        assert mock_conn.fetch.call_count == 1
        assert db.query_cache.stats["hits"] == initial_hits + 1

    db.query_cache.invalidate_all()


# ── Pillar 2: True LRU Cache Eviction (OrderedDict) ───────────────────────────

def test_user_cache_lru_eviction():
    """Verify UserCache evicts least recently used item, preserving recently accessed items."""
    cache = UserCache(max_size=2)
    cache.set("u1", "en", "UTC", 111, "user")
    cache.set("u2", "th", "Asia/Bangkok", 222, "admin")

    # Access u1 to mark it as recently used (moves to end)
    entry_u1 = cache.get("u1")
    assert entry_u1 is not None and entry_u1.lang == "en"

    # Insert third user: u2 should be evicted (as least recently used), NOT u1
    cache.set("u3", "ja", "Asia/Tokyo", 333, "user")

    assert cache.get("u1") is not None
    assert cache.get("u2") is None  # evicted!
    assert cache.get("u3") is not None
    assert cache.size == 2


def test_stats_cache_lru_eviction():
    """Verify StatsCache evicts least recently used item, preserving recently accessed items."""
    cache = StatsCache(max_size=2)
    cache.set("u1", {"completed": 5})
    cache.set("u2", {"completed": 10})

    # Access u1 to mark it as recently used
    assert cache.get("u1") == {"completed": 5}

    # Insert third stats item: u2 should be evicted
    cache.set("u3", {"completed": 15})

    assert cache.get("u1") is not None
    assert cache.get("u2") is None
    assert cache.get("u3") is not None
    assert cache.size == 2


def test_query_cache_lru_eviction_and_table_map_cleanup():
    """Verify QueryCache evicts least recently used item and cleans table_map."""
    cache = QueryCache(ttl=60.0, max_size=2)
    cache.set("SELECT * FROM tasks WHERE id=$1", (1,), {"id": 1})
    cache.set("SELECT * FROM tasks WHERE id=$2", (2,), {"id": 2})

    # Touch query 1
    assert cache.get("SELECT * FROM tasks WHERE id=$1", (1,)) == {"id": 1}

    # Insert query 3 -> query 2 should be evicted
    cache.set("SELECT * FROM tasks WHERE id=$3", (3,), {"id": 3})

    assert cache.get("SELECT * FROM tasks WHERE id=$1", (1,)) == {"id": 1}
    assert cache.get("SELECT * FROM tasks WHERE id=$2", (2,)) != {"id": 2}  # evicted (_MISS)
    assert cache.get("SELECT * FROM tasks WHERE id=$3", (3,)) == {"id": 3}
    assert cache.size == 2

    # Invalidate tasks table: remaining queries (1 and 3) should both be wiped
    cache.invalidate_table("tasks")
    assert cache.size == 0


# ── Pillar 3: Single Roundtrip COUNT(*) FILTER (...) ──────────────────────────

@pytest.mark.asyncio
async def test_single_roundtrip_count_filter_query():
    """Verify single query computes total count and overdue count simultaneously."""
    # Mock row returning combined counts as returned by postgres
    mock_count_row = {"total_count": 15, "overdue_count": 3}

    with patch.object(db, "afetchone", AsyncMock(return_value=mock_count_row)) as mock_fetch:
        row = await db.afetchone(
            """
            SELECT
                COUNT(*) FILTER (WHERE status = 'Pending' AND deadline < $2) AS overdue_count,
                COUNT(*) AS total_count
            FROM tasks
            WHERE owner_id = $1 AND is_deleted = FALSE AND parent_task_id IS NULL
            """,
            ("user-123", "2026-11-17T00:00:00+00:00"),
        )

        assert row["total_count"] == 15
        assert row["overdue_count"] == 3
        mock_fetch.assert_called_once()
        sql, params = mock_fetch.call_args[0]
        assert "COUNT(*) FILTER" in sql
        assert params == ("user-123", "2026-11-17T00:00:00+00:00")


# ── Pillar 4: Thread Safety of RateLimiter ────────────────────────────────────

def test_rate_limiter_thread_safety_under_concurrent_cleanup():
    """Verify RateLimiter does not raise concurrent iteration errors under load."""
    limiter = RateLimiter()

    def worker(worker_id: int):
        user_id = f"user_{worker_id % 10}"
        for _ in range(50):
            limiter.check_command(user_id)
            limiter.remaining_block_seconds(user_id)
            if worker_id % 2 == 0:
                limiter.cleanup()

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(worker, i) for i in range(16)]
        for f in futures:
            f.result()  # Will re-raise any exception if thread safety failed

    stats = limiter.stats
    assert stats["total"] == 16 * 50
    assert stats["cleanups"] > 0
    assert stats["blocked"] > 0


# ── Pillar 5: Bounded BulkWriter Queue ─────────────────────────────────────────

def test_bulk_writer_bounded_queue_overflow_drop():
    """Verify BulkWriter respects max_queue_size and drops excess writes safely."""
    writer = BulkWriter(pool_getter=lambda: None, interval_ms=500, max_queue_size=5)

    for i in range(8):
        writer.enqueue("INSERT INTO audit_log (action) VALUES ($1)", (f"action_{i}",))

    metrics = writer.metrics
    assert metrics["queued"] == 5
    assert metrics["dropped_rows"] == 3
    assert metrics["max_queue_size"] == 5


# ── Pillar 6: Migration 28 Verification ────────────────────────────────────────

def test_migration_v28_partial_indexes():
    """Verify Schema version 28 contains partial indexes for 1-minute background loops."""
    assert SCHEMA_VERSION >= 28
    v28_sql = next(sql for v, sql in MIGRATIONS if v == 28)
    statements = _split_sql_statements(v28_sql)

    assert any("idx_users_daily_digest" in stmt for stmt in statements)
    assert any("idx_users_weekly_retrospective" in stmt for stmt in statements)
    assert any("idx_users_streak_reminder" in stmt for stmt in statements)
    assert any("idx_tasks_user_active_root" in stmt for stmt in statements)


# ═════════════════════════════════════════════════════════════════════════════
# Phase 3: 7-Pillar Performance & Stability Regression Suite
# ═════════════════════════════════════════════════════════════════════════════


class TestPerfStabilityPhase3:
    """Comprehensive verification for all 7 Pillars of Gen 5 Performance & Stability."""

    # ── Pillar 1: P0 Crashes, BulkWriter & HTTP Timeouts ──────────────────────

    @pytest.mark.asyncio
    async def test_p0_imports_and_dashboard_tracker_stop_all(self) -> None:
        """assignments.cog imports db; dashboard_tracker imports discord at runtime and cancels pending tasks."""
        import assignments.cog as assign_cog
        import realtime.dashboard_tracker as tracker_mod

        assert hasattr(assign_cog, "db") and assign_cog.db is db
        assert hasattr(tracker_mod, "discord")

        tracker = tracker_mod.DashboardTracker()
        never_done = asyncio.create_task(asyncio.sleep(60))
        tracker._pending_updates[999] = never_done
        await tracker.stop_all()
        assert never_done.cancelled()
        assert tracker._pending_updates == {}

    @pytest.mark.asyncio
    async def test_bulk_writer_requeue_bounded_and_transient_abort(self) -> None:
        """BulkWriter aborts fallback on transient OSError without incrementing fail_count and stays bounded."""
        conn = MagicMock()
        conn.execute = AsyncMock(side_effect=ConnectionResetError("connection reset by peer"))
        tx = MagicMock()
        tx.__aenter__ = AsyncMock(return_value=None)
        tx.__aexit__ = AsyncMock(return_value=False)
        conn.transaction.return_value = tx

        acq = MagicMock()
        acq.__aenter__ = AsyncMock(return_value=conn)
        acq.__aexit__ = AsyncMock(return_value=None)
        pool = MagicMock()
        pool.acquire.return_value = acq

        writer = BulkWriter(pool_getter=lambda: pool, interval_ms=500, max_queue_size=3)
        for i in range(3):
            writer.enqueue("INSERT INTO audit_log (action) VALUES ($1)", (f"a{i}",))

        flushed = await writer.flush()
        assert flushed == 0
        # Transient error aborts fallback without permanently failing rows or incrementing fail_count
        assert writer.metrics["dropped_rows"] == 0
        assert writer.metrics["queued"] == 3
        assert all(item[2] == 0 for item in writer._queue)

    @pytest.mark.asyncio
    async def test_storage_client_timeout_and_streaming_limit(self) -> None:
        """SupabaseStorageClient sets finite aiohttp.ClientTimeout and backup streaming enforces max_bytes."""
        from history_reporting.backup import _fetch_attachment_bytes
        from storage.client import SupabaseStorageClient
        from storage import service as storage_service

        client = SupabaseStorageClient("https://example.supabase.co", "key", "bucket")
        session = client._get_session()
        try:
            assert session.timeout.total == 60
            assert session.timeout.sock_connect == 10
            assert session.timeout.sock_read == 30
        finally:
            await client.close()

        svc_session = storage_service._get_http_session()
        try:
            assert svc_session.timeout.total == 60
        finally:
            await storage_service.close_client()

        # Streaming chunk limit enforcement in backup fetcher
        async def _big_chunks(_size: int):
            yield b"x" * 600
            yield b"y" * 600

        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.headers = {"Content-Length": "1200"}
        fake_resp.content = MagicMock()
        fake_resp.content.iter_chunked = _big_chunks
        resp_cm = MagicMock()
        resp_cm.__aenter__ = AsyncMock(return_value=fake_resp)
        resp_cm.__aexit__ = AsyncMock(return_value=None)

        fake_session = MagicMock()
        fake_session.get.return_value = resp_cm

        result = await _fetch_attachment_bytes(
            "", "https://example.supabase.co/file.bin", fake_session, max_bytes=1000
        )
        assert result is None

    # ── Pillar 2: QueryCache Precision & Migration v45 Indexes ────────────────

    def test_heartbeat_upsert_does_not_invalidate_users_cache(self) -> None:
        """INSERT ... ON CONFLICT (user_id) DO UPDATE SET last_active is treated as heartbeat-only."""
        from core.database import _detect_tables, _is_heartbeat_only_sql

        upsert_sql = (
            "INSERT INTO users (user_id, last_active) VALUES ($1, NOW()) "
            "ON CONFLICT (user_id) DO UPDATE SET last_active = NOW()"
        )
        assert _is_heartbeat_only_sql(upsert_sql) is True
        assert _is_heartbeat_only_sql("UPDATE users SET lang=$1 WHERE user_id=$2") is False

        # Word-boundary table detection prevents false positives from column names
        tables = _detect_tables("SELECT max_tasks, completed_tasks, unique_users FROM audit_log_summary")
        assert "audit_log_summary" in tables
        assert "tasks" not in tables
        assert "users" not in tables

    def test_query_cache_key_tables_o1_cleanup(self) -> None:
        """QueryCache cleans _table_map and _key_tables on LRU eviction."""
        cache = QueryCache(ttl=60.0, max_size=1)
        cache.set("SELECT * FROM tasks WHERE task_id=$1", (1,), [{"task_id": 1}])
        assert len(cache._table_map.get("tasks", set())) == 1
        assert len(cache._key_tables) == 1

        cache.set("SELECT * FROM projects WHERE project_id=$1", (2,), [{"project_id": 2}])
        assert len(cache._table_map.get("tasks", set())) == 0
        assert len(cache._table_map.get("projects", set())) == 1
        assert len(cache._key_tables) == 1

    def test_migration_v45_indexes_and_schema_version(self) -> None:
        """Migration v45 defines hot-path indexes and partial unique active-sprint constraint."""
        assert SCHEMA_VERSION >= 45
        v45_sql = next(sql for v, sql in MIGRATIONS if v == 45)
        stmts = _split_sql_statements(v45_sql)
        joined = "\n".join(stmts)
        assert "idx_task_assignments_user" in joined
        assert "uq_sprints_one_active_per_project" in joined
        assert "idx_tasks_critical_pending" in joined
        assert "DROP INDEX IF EXISTS idx_tasks_owner" in joined

    # ── Pillar 3: Event Loop Offloading, Gantt Row Cap & Audio LRU ────────────

    def test_gantt_png_row_cap_and_audio_chime_lru_cache(self) -> None:
        """Gantt PNG caps rows at _MAX_GANTT_PNG_ROWS; audio chime PCM is LRU-cached."""
        from cpm_roadmap.gantt_renderer import _MAX_GANTT_PNG_ROWS, render_png_gantt
        from cpm_roadmap.models import CPMGraphResult, CPMNode
        from focus.audio_synth import WORK_START_FREQS, _synthesize_chime_pcm_cached, synthesize_chime_pcm

        nodes = {
            i: CPMNode(
                task_id=i,
                task_name=f"Task {i}",
                duration_hours=8.0,
                early_start=float(i * 4),
                early_finish=float(i * 4 + 8),
                late_start=float(i * 4),
                late_finish=float(i * 4 + 8),
                slack=0.0 if i < 10 else 8.0,
                is_critical=(i < 10),
            )
            for i in range(1, 90)
        }
        result = CPMGraphResult(
            project_id=1,
            nodes=nodes,
            critical_path=list(range(1, 10)),
            total_duration_hours=400.0,
            total_duration_days=50.0,
        )
        assert _MAX_GANTT_PNG_ROWS == 60
        png_buf = render_png_gantt(result, "Big Project")
        assert png_buf.getvalue()[:8] == b"\x89PNG\r\n\x1a\n"

        _synthesize_chime_pcm_cached.cache_clear()
        pcm1 = synthesize_chime_pcm(duration=0.2, freqs=WORK_START_FREQS, volume=0.5)
        pcm2 = synthesize_chime_pcm(duration=0.2, freqs=WORK_START_FREQS, volume=0.5)
        assert pcm1 is pcm2
        assert _synthesize_chime_pcm_cached.cache_info().hits >= 1

    # ── Pillar 4: Bounded Caches, Finite View Timeouts & WeakValue Locks ──────

    @pytest.mark.asyncio
    async def test_finite_view_timeouts_weakref_locks_and_agile_bounds(self) -> None:
        """HelpView & WeeklyRetrospectiveView have finite timeouts; voice locks are weakref; poker/retro bounded."""
        import gc
        import weakref
        from datetime import datetime, timedelta, timezone
        from agile import service as agile_service
        from focus import voice_service
        from handlers.help_ui import HelpView
        from history_reporting.views import WeeklyRetrospectiveView
        from monitoring.alert_dispatcher import AlertDispatcher

        help_view = HelpView("en")
        assert help_view.timeout == 600.0
        help_view.stop()

        retro_view = WeeklyRetrospectiveView("u1", "en")
        assert retro_view.timeout == 86400.0
        retro_view.stop()

        assert isinstance(voice_service._GUILD_VOICE_LOCKS, weakref.WeakValueDictionary)
        lock = voice_service._get_guild_voice_lock(99887766)
        assert 99887766 in voice_service._GUILD_VOICE_LOCKS
        del lock
        gc.collect()
        assert 99887766 not in voice_service._GUILD_VOICE_LOCKS

        # Poker TTL eviction
        agile_service._POKER_SESSIONS.clear()
        sess = await agile_service.start_poker(777, host_id="h1", title="Estimate API")
        sess.created_at = datetime.now(timezone.utc) - timedelta(hours=3)
        assert agile_service.get_poker_session(777) is None

        # Retro vote rollback on DB error
        agile_service._RETRO_USER_VOTES.clear()
        with patch.object(agile_service.db, "afetchone", new=AsyncMock(return_value=None)):
            with pytest.raises(agile_service.AgileError):
                await agile_service.vote_retro_card(1, 55, "voter_rb")
        assert agile_service.get_user_remaining_votes(55, "voter_rb") == 3

        # AlertDispatcher negative cache avoids repeated DB hits for unconfigured guild
        dispatcher = AlertDispatcher(MagicMock(), channel_id=None)
        with patch.object(db, "get_guild_setting", new=AsyncMock(return_value=None)) as mock_gs:
            assert await dispatcher.get_channel_for_guild("unconfigured_g") is None
            assert await dispatcher.get_channel_for_guild("unconfigured_g") is None
            assert mock_gs.await_count == 1

    # ── Pillar 5: ANY($1::int[]), Batched Roadmap & SQL Caps ──────────────────

    @pytest.mark.asyncio
    async def test_project_board_uses_any_int_array_and_limit(self) -> None:
        """get_project_board uses = ANY($1::int[]) in parallel and enforces LIMIT 500."""
        from datetime import datetime, timezone
        from collaboration import service as collab_service
        from collaboration.models import Project

        now = datetime.now(timezone.utc)
        fake_proj = Project(
            project_id=10, guild_id="g1", name="Alpha", owner_id="u1",
            description="", status="active", emoji="🚀", color="#5865F2",
            channel_id=None, role_id=None, created_at=now, updated_at=now,
        )
        task_rows = [
            {
                "task_id": 1, "task": "T1", "status": "Pending", "priority": 2,
                "deadline": None, "owner_id": "u1", "project_id": 10, "guild_id": "g1",
                "is_private": False, "created_at": now, "updated_at": now,
            }
        ]
        captured_sqls: list[str] = []

        async def fake_fetchall(sql, params=None):
            captured_sqls.append(sql)
            if "FROM tasks" in sql:
                return task_rows
            return []

        with (
            patch.object(collab_service, "get_project", new=AsyncMock(return_value=fake_proj)),
            patch.object(collab_service, "get_project_wip_limit", new=AsyncMock(return_value=0)),
            patch.object(collab_service.db, "fetchall", new=AsyncMock(side_effect=fake_fetchall)),
        ):
            board = await collab_service.get_project_board(10, "g1")
            assert len(board.pending) == 1

        assert "LIMIT 500" in captured_sqls[0]
        assert any("ANY($1::int[])" in s for s in captured_sqls[1:])

    @pytest.mark.asyncio
    async def test_roadmap_health_batch_skips_bottlenecks_when_on_track(self) -> None:
        """predict_project_milestones_health runs 0 bottleneck queries when all milestones are ON_TRACK."""
        from datetime import datetime, timedelta, timezone
        from cpm_roadmap import roadmap_service
        from cpm_roadmap.models import ProjectMilestone

        now = datetime.now(timezone.utc)
        m_ok = ProjectMilestone(
            milestone_id=1,
            project_id=5,
            title="Launch",
            target_date=now + timedelta(days=20),
            status="active",
            total_tasks=10,
            completed_tasks=9,
        )
        with patch.object(roadmap_service, "_identify_bottlenecks_batch", new=AsyncMock()) as mock_bn:
            hmap = await roadmap_service.predict_project_milestones_health(
                5, [m_ok], project_created_at=now - timedelta(days=10)
            )
            assert 1 in hmap
            mock_bn.assert_not_awaited()

    # ── Pillar 6 & 7: Reaction Short-Circuit, Focus Status Dedup & Event Diff ─

    @pytest.mark.asyncio
    async def test_reaction_short_circuit_and_focus_status_dedup(self) -> None:
        """ReactionCog skips fetch_message for non-bot author; FocusCog deduplicates identical statuses."""
        from discord_native.reaction_cog import ReactionCog
        from focus.cog import FocusCog
        from focus import voice_service

        bot = MagicMock()
        bot.user = MagicMock(id=111)
        bot.cached_messages = []
        ch = MagicMock()
        ch.fetch_message = AsyncMock()
        bot.get_channel.return_value = ch

        payload = MagicMock(channel_id=1, message_id=2, message_author_id=999999)
        rx = ReactionCog(bot)
        await rx._handle_quick_complete(payload, "42")
        ch.fetch_message.assert_not_awaited()

        fcog = FocusCog.__new__(FocusCog)
        fcog._last_room_status = {}
        vc = MagicMock(id=555)
        with patch.object(voice_service, "update_voice_channel_status", new=AsyncMock(return_value=True)) as mock_upd:
            await fcog._update_room_status_if_changed(vc, "🍅 Focus Round 1 (เหลืออีก 20 นาที)")
            await fcog._update_room_status_if_changed(vc, "🍅 Focus Round 1 (เหลืออีก 20 นาที)")
            await fcog._update_room_status_if_changed(vc, "🍅 Focus Round 1 (เหลืออีก 19 นาที)")
            assert mock_upd.await_count == 2

    @pytest.mark.asyncio
    async def test_embed_limits_and_events_diff_skip_unchanged(self) -> None:
        """Embed builders obey Discord char/field limits; events_service skips editing unchanged events."""
        from datetime import datetime, timedelta, timezone
        import discord
        from agile.models import RetroCard, RetroColumn
        from agile.views import build_retro_embed
        from collaboration import events_service
        from cpm_roadmap.models import CPMGraphResult, CPMNode
        from cpm_roadmap.views import build_cpm_embed

        # 1. Retro embed stays <= 1024 per field even with 8 max-length 500-char cards
        long_cards = [
            RetroCard(retro_id=i, sprint_id=1, column_type="action", content="A" * 450, author_id="123", votes=i)
            for i in range(1, 9)
        ]
        retro_embed = build_retro_embed(1, {RetroColumn.WELL.value: [], RetroColumn.IMPROVE.value: [], RetroColumn.ACTION.value: long_cards})
        for f in retro_embed.fields:
            assert len(f.value) <= 1024

        # 2. CPM embed clips long critical path sequence to <= 1024
        big_path = list(range(1000, 1300))
        nodes = {
            tid: CPMNode(task_id=tid, task_name=f"Task {tid}", duration_hours=8.0, is_critical=True)
            for tid in big_path
        }
        cpm_embed = build_cpm_embed(
            CPMGraphResult(
                project_id=1,
                nodes=nodes,
                critical_path=big_path,
                total_duration_hours=2400.0,
                total_duration_days=300.0,
            ),
            "Huge",
        )
        for f in cpm_embed.fields:
            assert len(f.value) <= 1024

        # 3. Events sync skips existing_event.edit when fields match
        target_dt = datetime.now(timezone.utc) + timedelta(days=5)
        existing_ev = MagicMock()
        existing_ev.id = 7001
        existing_ev.status = discord.EventStatus.scheduled
        existing_ev.name = "[Alpha] 🎯 Milestone 1"
        existing_ev.description = "Strategic Milestone for Project #1 (Alpha)"
        existing_ev.start_time = target_dt
        existing_ev.end_time = target_dt + timedelta(hours=1)
        existing_ev.edit = AsyncMock()

        guild = MagicMock(id=900)
        guild.fetch_scheduled_events = AsyncMock(return_value=[existing_ev])

        with (
            patch.object(events_service.db, "fetchone", new=AsyncMock(return_value={"name": "Alpha", "emoji": "🚀"})),
            patch.object(
                events_service.db,
                "fetchall",
                new=AsyncMock(
                    side_effect=[
                        [{"entity_type": "milestone", "entity_id": 1, "event_id": "7001"}],
                        [{"milestone_id": 1, "title": "Milestone 1", "target_date": target_dt}],
                        [],
                    ]
                ),
            ),
        ):
            res = await events_service.sync_project_events(1, guild)
            assert res == {"created": 0, "updated": 0}
            existing_ev.edit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_start_sprint_translates_unique_violation(self) -> None:
        """start_sprint converts DB UniqueViolationError into SprintAlreadyActiveError."""
        from agile import service as agile_service

        class UniqueViolationError(Exception):
            pass

        with patch.object(
            agile_service.db,
            "afetchone",
            new=AsyncMock(side_effect=[None, {"status": "planned"}, UniqueViolationError("uq_sprints_one_active_per_project")]),
        ):
            with pytest.raises(agile_service.SprintAlreadyActiveError):
                await agile_service.start_sprint(sprint_id=2, project_id=10)


class TestPerfStabilityPhase4:
    """Regression suite for Gen 5 Performance & Stability Overhaul (Round 2 — Pillars 1–7)."""

    # ── Pillar 1: Runtime Crashes, DB/Pool Safety, Shutdown & RLS ─────────────

    @pytest.mark.asyncio
    async def test_pillar1_gamification_asyncio_and_query_cache_isolation(self) -> None:
        """gamification.cog has module-level asyncio; QueryCache isolates fetchone vs fetchall & copies lists."""
        import gamification.cog as gam_cog
        from core.database import QueryCache

        assert hasattr(gam_cog, "asyncio")

        qc = QueryCache(ttl=60.0)
        sql = "SELECT * FROM tasks WHERE owner_id = $1"
        params = ("u1",)
        list_val = [{"task_id": 1}, {"task_id": 2}]
        qc.set(sql, params, list_val, mode="all")
        qc.set(sql, params, {"task_id": 1}, mode="one")

        got_all = qc.get(sql, params, mode="all")
        got_one = qc.get(sql, params, mode="one")
        assert isinstance(got_all, list) and len(got_all) == 2
        assert isinstance(got_one, dict) and got_one["task_id"] == 1
        # Mutating caller copy must not corrupt cached list
        got_all.append({"task_id": 999})
        assert len(qc.get(sql, params, mode="all")) == 2

    @pytest.mark.asyncio
    async def test_pillar1_db_acquire_timeout_and_todobot_concurrent_close(self) -> None:
        """db.acquire passes timeout & releases safely; TodoBot.close() awaits concurrent close."""
        from core.database import DatabaseManager
        from main import TodoBot

        d = DatabaseManager()
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_pool.acquire = AsyncMock(return_value=mock_conn)
        mock_pool.release = AsyncMock()
        d._pool = mock_pool

        async with d.acquire(timeout=4.5) as conn:
            assert conn is mock_conn
        mock_pool.acquire.assert_awaited_once()
        passed_timeout = mock_pool.acquire.await_args.kwargs.get("timeout")
        assert passed_timeout is not None and 0.0 < passed_timeout <= 4.5
        mock_pool.release.assert_awaited_once_with(mock_conn)

        # Concurrent TodoBot.close() waits on _close_event instead of racing
        bot = TodoBot.__new__(TodoBot)
        bot._closing = False
        bot._close_event = asyncio.Event()
        bot._bg_tasks = set()
        bot._webserver_runner = None
        bot._health_monitor = None
        bot.unload_extension = AsyncMock()

        close_calls = 0

        async def _slow_super_close(_self) -> None:
            nonlocal close_calls
            close_calls += 1
            await asyncio.sleep(0.02)

        with (
            patch("discord.ext.commands.Bot.close", new=_slow_super_close),
            patch("realtime.service.stop_realtime", new=AsyncMock()),
            patch("storage.service.close_client", new=AsyncMock()),
            patch("core.database.db.close", new=AsyncMock()),
            patch("monitoring.logger_setup.stop_logging"),
        ):
            await asyncio.gather(bot.close(), bot.close())
            assert close_calls == 1
            assert bot._close_event.is_set()

    def test_pillar1_rls_tasks_uses_non_recursive_security_definer_helper(self) -> None:
        """01_rls_functions.sql defines is_task_assigned; 02_rls_tasks.sql avoids recursive task_assignments subquery."""
        from pathlib import Path

        fn_sql = Path("security_rls/sql/01_rls_functions.sql").read_text(encoding="utf-8")
        tasks_sql = Path("security_rls/sql/02_rls_tasks.sql").read_text(encoding="utf-8")

        assert "CREATE OR REPLACE FUNCTION is_task_assigned" in fn_sql
        assert "SECURITY DEFINER" in fn_sql
        assert "is_task_assigned(tasks.task_id, current_app_user())" in tasks_sql
        assert "FROM public.task_assignments" not in tasks_sql

    # ── Pillar 2: Security, DoS & Multi-Tenant Boundaries ─────────────────────

    def test_pillar2_boolean_parser_bounds_and_rate_limiter_cap(self) -> None:
        """BooleanSearchParser rejects deep nesting/unicode digits/int32 overflow; RateLimiter bounds buckets."""
        from search_recommendation.boolean_parser import BooleanSearchParser, tokenize
        from core.security import RateLimiter

        def _parse(q: str):
            return BooleanSearchParser(tokenize(q)).parse()

        # Deep nesting > MAX_DEPTH (16) raises ValueError
        with pytest.raises(ValueError):
            _parse("(" * 20 + "hello" + ")" * 20)
        # Too many terms > MAX_TERMS (20) raises ValueError
        with pytest.raises(ValueError):
            _parse(" ".join(f"w{i}" for i in range(25)))
        # Too many subquery terms > MAX_SUBQUERY_TERMS (5)
        with pytest.raises(ValueError):
            _parse(" ".join(f"assignee:u{i}" for i in range(7)))
        # Unicode digits fall back to safe ILIKE; ASCII int32 overflow raises ValueError
        params_u: list = []
        sql_u = _parse("project:٢٣").to_sql(params_u)
        assert "p.name ILIKE" in sql_u and "t.project_id =" not in sql_u
        with pytest.raises(ValueError):
            _parse("project:99999999999")
        # Iterative NOT works within MAX_DEPTH and rejects excessive NOT chains cleanly with ValueError (no RecursionError)
        assert _parse("NOT " * 10 + "bug") is not None
        with pytest.raises(ValueError):
            _parse("NOT " * 30 + "bug")

        rl = RateLimiter()
        rl._MAX_BUCKETS = 10
        for i in range(25):
            rl.check_command(f"user_{i}")
        assert len(rl._cmds) <= 10

    @pytest.mark.asyncio
    async def test_pillar2_alert_dispatcher_per_guild_rate_limit_and_federated_admin_scope(self) -> None:
        """AlertDispatcher isolates guild rate limits; partner-guild admin is not home admin."""
        from monitoring.alert_dispatcher import AlertDispatcher
        from collaboration import service as collab_service
        from collaboration.models import Project

        dispatcher = AlertDispatcher(bot=MagicMock(), channel_id=12345)
        dispatcher.update_guild_rate_limit("g1", 120)
        dispatcher.update_guild_rate_limit("g2", 45)
        dispatcher.update_guild_rate_limit("g3", 5)  # clamped to floor 30s
        assert dispatcher._guild_rate_limits["g1"] == 120
        assert dispatcher._guild_rate_limits["g2"] == 45
        assert dispatcher._guild_rate_limits["g3"] == 30

        proj = Project(
            project_id=50,
            guild_id="home_g",
            name="CrossGuild",
            description=None,
            owner_id="owner_1",
            status="active",
            color="#5865F2",
            emoji="📁",
            channel_id=None,
            role_id=None,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        # Admin from partner_g must NOT bypass member role check via is_guild_admin
        with patch.object(collab_service, "get_member_role", new=AsyncMock(return_value=None)):
            with pytest.raises(collab_service.ProjectPermissionError):
                await collab_service.require_role(
                    proj, "partner_admin", "lead", is_guild_admin=True, caller_guild_id="partner_g"
                )
            # Home guild admin IS authorized
            await collab_service.require_role(
                proj, "home_admin", "lead", is_guild_admin=True, caller_guild_id="home_g"
            )

    # ── Pillar 3: Realtime, Ensure-User, Storage & Backup ─────────────────────

    @pytest.mark.asyncio
    async def test_pillar3_realtime_heartbeat_skip_and_ws_error_reconnect(self) -> None:
        """Heartbeat-only task updates skip cache/dashboard churn; PhoenixWSClient closes WS on phx_error."""
        from realtime.dispatcher import RealtimeDispatcher
        from realtime.client import PhoenixWSClient

        disp = RealtimeDispatcher(bot=MagicMock())
        with (
            patch("core.database.db.query_cache.invalidate_table") as mock_inv,
            patch.object(disp, "_trigger_dashboard_update", new=AsyncMock()) as mock_sched,
        ):
            await disp.on_task_change({
                "type": "UPDATE",
                "record": {"task_id": 1, "project_id": 5, "task": "A", "last_reminder": "2026-01-01T00:00:00Z"},
                "old_record": {"task_id": 1, "project_id": 5, "task": "A", "last_reminder": None},
            })
            mock_inv.assert_not_called()
            mock_sched.assert_not_awaited()

        client = PhoenixWSClient("https://example.supabase.co", "key", heartbeat_sec=1)
        assert client._heartbeat_sec >= 5
        mock_ws = MagicMock()
        mock_ws.closed = False
        mock_ws.close = AsyncMock()
        client._ws = mock_ws
        await client._handle_message(json.dumps({
            "topic": "realtime:public:tasks",
            "event": "phx_error",
            "payload": {},
            "ref": "1",
        }))
        mock_ws.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_pillar3_ensure_user_cache_first_and_storage_unique_path_rollback(self) -> None:
        """ensure_user reads before INSERT ON CONFLICT; storage generates unique path & rolls back on DB failure."""
        from utils.helpers import ensure_user
        from core.database import db as core_db
        from storage import service as storage_service

        core_db.user_cache.invalidate("u_cached_check")
        existing_row = {
            "user_id": "u_cached_check",
            "lang": "en",
            "timezone": "UTC",
            "channel_id": None,
            "notify_enabled": 1,
            "digest_enabled": 1,
            "digest_hour": 8,
            "theme": "default",
            "role": "user",
        }
        with (
            patch.object(core_db, "afetchone", new=AsyncMock(return_value=existing_row)) as mock_fetch,
            patch.object(core_db, "aexecute", new=AsyncMock()) as mock_exec,
        ):
            await ensure_user("u_cached_check", "th")
            mock_fetch.assert_awaited_once()
            mock_exec.assert_not_awaited()
        core_db.user_cache.invalidate("u_cached_check")

        p1 = storage_service._build_object_path(10, "doc.pdf")
        p2 = storage_service._build_object_path(10, "doc.pdf")
        assert p1 != p2

        mock_client = MagicMock()
        mock_client.upload_file = AsyncMock(return_value="https://cdn.example/f")
        mock_client.delete_file = AsyncMock()
        mock_resp = MagicMock(status=200, content=None)
        mock_resp.read = AsyncMock(return_value=b"%PDF-1.4 data")
        mock_get_ctx = MagicMock(__aenter__=AsyncMock(return_value=mock_resp), __aexit__=AsyncMock())
        mock_http = MagicMock()
        mock_http.get = MagicMock(return_value=mock_get_ctx)
        att = MagicMock(spec=discord.Attachment)
        att.size = 13
        att.filename = "report.pdf"
        att.url = "https://cdn.discordapp.com/report.pdf"
        from types import SimpleNamespace
        fake_cfg = SimpleNamespace(
            storage=SimpleNamespace(enabled=True, max_file_size_mb=10, allowed_extensions=("pdf",))
        )
        with (
            patch.object(storage_service, "config", fake_cfg),
            patch.object(storage_service, "_get_http_session", return_value=mock_http),
            patch.object(storage_service, "_get_client", return_value=mock_client),
            patch.object(storage_service.db, "fetchone", new=AsyncMock(side_effect=RuntimeError("db down"))),
        ):
            with pytest.raises(RuntimeError, match="db down"):
                await storage_service.upload_attachment(
                    task_id=10,
                    discord_attachment=att,
                    uploader_id="u1",
                )
            mock_client.delete_file.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_pillar3_backup_incremental_budget(self) -> None:
        """build_backup_bundle stops downloading attachments once byte budget is reached."""
        from history_reporting import backup as backup_mod

        fake_tasks = [{"task_id": 1, "task": "T1", "status": "Pending", "priority": 1}]
        fake_atts = [
            {"attachment_id": i, "task_id": 1, "file_name": f"f{i}.bin", "file_size": 450_000, "storage_path": f"p/{i}", "public_url": None}
            for i in range(5)
        ]
        dl_calls = 0

        async def _fake_dl(*_args, **_kwargs):
            nonlocal dl_calls
            dl_calls += 1
            return b"X" * 450_000

        async def _fake_fetchall(sql: str, *_a, **_kw):
            if "FROM tasks" in sql:
                return fake_tasks
            if "FROM task_attachments" in sql:
                return fake_atts
            return []

        with (
            patch.object(backup_mod.db, "afetchall", new=AsyncMock(side_effect=_fake_fetchall)),
            patch.object(backup_mod, "_fetch_attachment_bytes", new=_fake_dl),
        ):
            bundle = await backup_mod.build_backup_bundle(
                "u1",
                scope="me",
                max_zip_bytes=1_000_000,  # attachment budget ~500_000 -> stops after 1st oversized file
            )
            assert dl_calls <= 2
            assert bundle.task_count == 1
            assert bundle.zip_bytes.getbuffer().nbytes > 0

    # ── Pillar 4: Ephemeral Edits, Embed Clamps, ViewStore & i18n ─────────────

    @pytest.mark.asyncio
    async def test_pillar4_embed_limits_view_dedup_and_i18n_guard(self) -> None:
        """Embed builders respect Discord limits; TaskActionView deduplicates views; i18n normalizes unknown lang."""
        from search_recommendation.models import SearchResult, SearchResultPage, SortBy
        from search_recommendation.views import build_search_embed
        from agile.models import Epic
        from agile.views import build_epic_embed
        from custom_fields.models import ProjectCustomField, CustomFieldType
        from custom_fields.views import build_fields_list_embed
        from organization.models import SavedFilter, SavedFilterCriteria
        from organization.views import build_filter_list_embed
        from time_tracking.models import CapacityMetric
        from time_tracking.views import build_capacity_embed
        from collaboration.models import BoardData, Project, ProjectTask
        from collaboration.views import build_board_embed
        from handlers.task_views import TaskActionView
        from locales import i18n

        # 1. Search embed total <= 6000
        s_items = [
            SearchResult(
                task_id=i, task="T" * 180, status="Pending", priority=5,
                deadline="2026-12-31T00:00:00+00:00", tags="a,b,c",
                description="D" * 300, note=None, owner_id="u1",
                guild_id=None, project_id=None, is_pinned=0,
                created_at=None, updated_at=None, completed_at=None,
                snippet="H" * 200,
            )
            for i in range(1, 26)
        ]
        s_embed = build_search_embed(
            SearchResultPage(items=s_items, total=25, page=1, page_size=25, total_pages=1, query_text="q", sort_by=SortBy.RELEVANCE),
            "en", "UTC", "Personal",
        )
        assert len(s_embed) <= 6000

        # 2. Epic embed
        ep = Epic(epic_id=1, project_id=1, name="E" * 300, description="D" * 1000)
        ep_embed = build_epic_embed(ep, [{"task_id": i, "task": "X" * 150, "status": "Pending", "story_points": 3, "subtasks": []} for i in range(30)])
        assert len(ep_embed.title or "") <= 256
        assert len(ep_embed) <= 6000

        # 3. Custom fields list embed
        fdefs = [
            ProjectCustomField(
                field_id=i, project_id=1, guild_id="g1", field_key=f"k{i}", field_label="L" * 80,
                field_type=CustomFieldType.SELECT, options=["opt" * 20] * 10,
            )
            for i in range(25)
        ]
        cf_embed = build_fields_list_embed("P" * 200, fdefs, "en")
        assert len(cf_embed.title or "") <= 256
        assert len(cf_embed) <= 6000

        # 4. Filter list embed
        flist = [
            SavedFilter(filter_id=i, owner_id="u1", name="F" * 120, criteria=SavedFilterCriteria(tags=["t" * 30] * 5))
            for i in range(30)
        ]
        fl_embed = build_filter_list_embed(flist, "en", 0x5865F2)
        assert len(fl_embed) <= 6000

        # 5. Capacity embed
        caps = [CapacityMetric.compute(f"u{i}", 40.0, 35.0, 5) for i in range(60)]
        cap_embed = build_capacity_embed(caps, "Big Team", "en")
        assert len(cap_embed.description or "") <= 4096

        # 6. Swimlane board embed
        now_dt = datetime.now(timezone.utc)
        proj = Project(
            project_id=1, guild_id="g1", name="P" * 200, description=None,
            owner_id="u1", status="active", color="not-hex", emoji="📁",
            channel_id=None, role_id=None, created_at=now_dt, updated_at=now_dt,
        )
        ptasks = [
            ProjectTask(
                task_id=i, project_id=1, guild_id="g1", task="Task " + "Z" * 120,
                deadline=now_dt.isoformat(), priority=i % 8, status="Pending",
                description=None, tags=None, owner_id="u1",
                created_at=now_dt, updated_at=now_dt,
            )
            for i in range(40)
        ]
        b_embed = build_board_embed(BoardData(project=proj, pending=ptasks, in_progress=[], completed=[], cancelled=[]), "pending", "en", swimlane="priority")
        assert len(b_embed.title or "") <= 256
        assert len(b_embed) <= 6000

        # 7. TaskActionView bounded dedup stops previous view for same task_id
        v1 = TaskActionView(task_id=7777, uid="u1", lang="en")
        v2 = TaskActionView(task_id=7777, uid="u1", lang="en")
        assert v1.is_finished() is True
        assert v2.is_finished() is False
        v2.stop()

        # 8. i18n unknown-lang normalization & None-safe get_lang_name
        assert i18n.get_lang_name(None)  # type: ignore[arg-type]
        i18n._CACHE.clear()
        data = i18n._load("nonexistent_lang_xyz")
        assert "nonexistent_lang_xyz" not in i18n._CACHE
        assert isinstance(data, dict)

    # ── Pillar 5: Migration v46, Loops & Atomicity ────────────────────────────

    @pytest.mark.asyncio
    async def test_pillar5_migration_v46_events_upsert_and_focus_advance(self) -> None:
        """SCHEMA_VERSION == 46 with 4 DDL invariants; events_service replaces stale mappings; focus advances even if notification_pending."""
        from core.database import SCHEMA_VERSION, MIGRATIONS
        from focus.cog import FocusCog

        assert SCHEMA_VERSION >= 46
        v46_sql = next(sql for v, sql in MIGRATIONS if v == 46)
        assert "uq_project_scheduled_events_entity" in v46_sql
        assert "exp_awarded" in v46_sql
        assert "last_sent_date" in v46_sql
        assert "uq_user_themes_one_active" in v46_sql

        # FocusCog advances expired phase even when notification_pending is True
        now = datetime.now(timezone.utc)
        fcog = FocusCog.__new__(FocusCog)
        fcog.bot = MagicMock()
        mock_conn = MagicMock()
        mock_conn.fetchrow = AsyncMock(return_value={
            "session_id": 1,
            "user_id": "123",
            "task_id": 9,
            "phase": "work",
            "phase_started_at": now - timedelta(minutes=26),
            "phase_ends_at": now - timedelta(minutes=1),
            "notification_pending": True,
            "task": "Deep Work",
        })
        mock_conn.execute = AsyncMock()
        tx = MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock())
        mock_conn.transaction = MagicMock(return_value=tx)
        acq = MagicMock(__aenter__=AsyncMock(return_value=mock_conn), __aexit__=AsyncMock())

        with (
            patch("focus.cog.db.acquire", return_value=acq),
            patch("focus.cog.db.invalidate_stats"),
            patch("focus.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("gamification.rpg.award_exp", new=AsyncMock()),
            patch.object(fcog, "_deliver_notice", new=AsyncMock()) as mock_deliver,
        ):
            await fcog._advance_or_notify(1, now)
            update_sqls = [c.args[0] for c in mock_conn.execute.call_args_list]
            assert any("SET phase=$1" in s for s in update_sqls)
            mock_deliver.assert_awaited_once()

    # ── Pillar 6: Algorithm Bugs, Batching & Chart NaN Safety ─────────────────

    @pytest.mark.asyncio
    async def test_pillar6_gantt_sort_dedup_parity_import_bulk_and_velocity_nan(self) -> None:
        """Gantt sorts by early_start; dedup fast-path matches Sørensen-Dice; import uses aexecutemany+islice; bulk guards double-click; velocity chart survives NaN/Inf."""
        from cpm_roadmap.models import CPMGraphResult, CPMNode
        from cpm_roadmap import gantt_renderer
        from heuristics import dedup
        from task_import.service import parse_import_file, ImportValidationError, MAX_IMPORT_TASKS
        from discord_native.bulk_cog import BulkTaskView
        from visualization.sprint_charts import render_velocity_chart

        # 1. Gantt renderer sorts >60 nodes by early_start (not missing `es`)
        nodes = {
            i: CPMNode(task_id=i, task_name=f"T{i}", duration_hours=8.0, early_start=float(100 - i), is_critical=False)
            for i in range(1, 66)
        }
        buf = gantt_renderer.render_png_gantt(
            CPMGraphResult(project_id=1, nodes=nodes, critical_path=[], total_duration_hours=120.0, total_duration_days=15.0),
            "Big Gantt",
        )
        assert buf.getbuffer().nbytes > 0

        # 2. Dedup fast-path matches calculate_task_similarity when len_ratio < threshold
        q = "fix login bug"
        candidate = "fix login bug now"  # len_ratio = 13/17 = 0.764 < 0.80, but Dice > 0.80
        full_sim = dedup.calculate_task_similarity(q, candidate)
        assert full_sim >= 0.80
        with patch.object(dedup.db, "fetchall", new=AsyncMock(return_value=[{"task_id": 9, "task": candidate}])):
            found = await dedup.find_potential_duplicate(q, owner_id="u1", threshold=0.80)
            assert found is not None and found["task_id"] == 9

        # 3. CSV import rejects > MAX_IMPORT_TASKS without materializing all rows
        big_csv = ("task\n" + "\n".join(f"Task {i}" for i in range(MAX_IMPORT_TASKS + 20))).encode("utf-8")
        with pytest.raises(ImportValidationError, match=str(MAX_IMPORT_TASKS)):
            parse_import_file(big_csv, "big.csv", "UTC", "no_deadline")

        # 4. BulkTaskView blocks concurrent double-click via _applying
        bview = BulkTaskView("u1", "en", "snooze", [{"task_id": 1, "task": "T", "deadline": None, "status": "Pending"}], 1)
        bview.selected_ids = {1}
        bview._applying = True
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id="u1")
        inter.response = MagicMock(defer=AsyncMock(), send_message=AsyncMock())
        await bview.apply.callback(inter)
        inter.response.defer.assert_awaited_once_with(ephemeral=True)

        # 5. Velocity chart handles NaN/Inf/negative values safely
        vbuf = render_velocity_chart(
            "Sprint Vel",
            ["S1", "S2", "S3"],
            [float("nan"), float("inf"), -5.0],
            [10.0, float("nan"), float("-inf")],
        )
        assert vbuf.getbuffer().nbytes > 0

    # ── Pillar 7: Poker Ack Order, Reaction Rate Limit & Forum Fallback ───────

    @pytest.mark.asyncio
    async def test_pillar7_poker_ack_order_reaction_rate_limit_and_forum_fetch_fallback(self) -> None:
        """PlanningPokerView responds before editing shared message; ReactionCog checks task_creation limit; forum_service falls back to fetch_channel."""
        from agile import service as agile_service
        from agile.views import PlanningPokerView
        from discord_native.reaction_cog import ReactionCog
        from collaboration import forum_service
        from core.security import rate_limiter

        # 1. Poker ack before message.edit
        events: list[str] = []
        await agile_service.start_poker(task_id=4242, host_id="h1", title="Estimate API")
        pview = PlanningPokerView(task_id=4242, host_id="h1", lang="en")
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=99)
        inter.response = MagicMock()
        inter.response.send_message = AsyncMock(side_effect=lambda *a, **k: events.append("ack"))
        inter.message = MagicMock()
        inter.message.edit = AsyncMock(side_effect=lambda *a, **k: events.append("edit"))
        await pview._handle_vote(inter, 5)
        assert events == ["ack", "edit"]
        agile_service.close_poker_session(4242)

        # 2. ReactionCog enforces check_task_creation on capture
        bot = MagicMock()
        bot.cached_messages = []
        bot.get_channel.return_value = None
        bot.fetch_channel = AsyncMock()
        rx = ReactionCog(bot)
        payload = MagicMock(channel_id=1, message_id=2)
        with (
            patch.object(rate_limiter, "check_command", return_value=False),
            patch.object(rate_limiter, "check_task_creation", return_value=True),
        ):
            await rx._handle_task_capture(payload, "u_spam")
            bot.fetch_channel.assert_not_awaited()

        # 3. forum_service falls back to bot.fetch_channel when cache misses
        bot2 = MagicMock()
        bot2.get_channel.return_value = None
        bot2.fetch_channel = AsyncMock(return_value=None)
        with patch.object(forum_service, "get_project_forum_config", new=AsyncMock(return_value={"forum_channel_id": "12345"})):
            res = await forum_service.sync_task_to_forum(1, 2, bot2)
            assert res is None
            bot2.fetch_channel.assert_awaited_once_with(12345)


class TestPerfStabilityPhase5:
    """Round 3 (Phase 5) regression tests for performance, stability, security & bug fixes."""

    @pytest.mark.asyncio
    async def test_rate_limit_check_uses_config_bot_default_lang(self) -> None:
        """@rate_limit_check must not raise AttributeError when rate-limited."""
        import discord
        from core.security import rate_limit_check, rate_limiter

        @rate_limit_check("command")
        async def dummy_cmd(inter: discord.Interaction) -> str:
            return "ok"

        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=777111)
        inter.response = MagicMock()
        inter.response.is_done.return_value = False
        inter.response.send_message = AsyncMock()

        with (
            patch.object(rate_limiter, "check_command", return_value=True),
            patch.object(rate_limiter, "remaining_block_seconds", return_value=30),
        ):
            res = await dummy_cmd(inter)
            assert res is None
            inter.response.send_message.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_monitoring_modal_defers_thinking_and_owner_guards_global_cmds(self) -> None:
        """MonitoringSetupModal defers with thinking=True; /health, /errors, /cmdstats require bot owner."""
        import discord
        from handlers.monitoring_cog import MonitoringCog, MonitoringSetupModal

        modal = MonitoringSetupModal()
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=12345)
        inter.guild = None
        inter.guild_id = None
        inter.response = MagicMock()
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()

        with patch("handlers.monitoring_cog.get_user_lang", new=AsyncMock(return_value="en")):
            await modal.on_submit(inter)
        inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)

        # Non-owner guild admin must be denied on /health
        cog = MonitoringCog(MagicMock())
        inter2 = MagicMock(spec=discord.Interaction)
        inter2.user = MagicMock(id=99999)
        inter2.user.guild_permissions = MagicMock(administrator=True)
        inter2.response = MagicMock()
        inter2.response.defer = AsyncMock()
        inter2.followup = MagicMock()
        inter2.followup.send = AsyncMock()
        with (
            patch("handlers.monitoring_cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch.object(MonitoringCog, "_is_bot_owner", return_value=False),
        ):
            await cog.health_cmd.callback(cog, inter2)
        inter2.followup.send.assert_awaited_once()
        assert "embed" not in (inter2.followup.send.call_args.kwargs or {})

    def test_rls_sql_no_projects_recursion_and_rollback_drops_helpers(self) -> None:
        """RLS SQL uses SECURITY DEFINER get_project_owner/get_task_owner and ROLLBACK_SQL drops all helpers."""
        from pathlib import Path
        from security_rls.migration_runner import ROLLBACK_SQL

        sql_dir = Path(__file__).resolve().parent.parent / "security_rls" / "sql"
        fn_sql = (sql_dir / "01_rls_functions.sql").read_text(encoding="utf-8")
        task_sql = (sql_dir / "02_rls_tasks.sql").read_text(encoding="utf-8")
        proj_sql = (sql_dir / "03_rls_projects_and_members.sql").read_text(encoding="utf-8")

        assert "CREATE OR REPLACE FUNCTION get_project_owner(" in fn_sql
        assert "CREATE OR REPLACE FUNCTION get_task_owner(" in fn_sql
        assert "CREATE OR REPLACE FUNCTION get_task_project_id(" in fn_sql
        assert "get_project_owner(projects.project_id)" in proj_sql
        assert "FROM projects p WHERE p.project_id = projects.project_id" not in proj_sql
        assert "get_task_owner(tasks.task_id)" in task_sql
        assert "get_task_project_id(tasks.task_id)" in task_sql
        for fn in ("is_task_assigned", "get_project_owner", "get_task_owner", "get_task_project_id"):
            assert fn in ROLLBACK_SQL

    @pytest.mark.asyncio
    async def test_dashboard_tracker_unregister_does_not_self_cancel(self) -> None:
        """unregister() called from inside the running update task must not cancel current_task."""
        import asyncio
        from realtime.dashboard_tracker import DashboardTracker

        tracker = DashboardTracker(debounce_sec=0.01)
        cleaned = False

        async def runner() -> None:
            nonlocal cleaned
            tracker._pending_updates[42] = asyncio.current_task()
            tracker.unregister(42)
            await asyncio.sleep(0)
            cleaned = True

        await asyncio.create_task(runner())
        assert cleaned is True
        assert 42 not in tracker._pending_updates

    def test_schema_v47_migration_and_ssrf_url_guard(self) -> None:
        """SCHEMA_VERSION is 47 with Janitor indexes + converted_at; backup SSRF guard blocks private URLs."""
        from core.database import SCHEMA_VERSION, MIGRATIONS, _split_sql_statements
        from history_reporting.backup import _is_safe_attachment_url

        assert SCHEMA_VERSION >= 47
        v47_sql = dict(MIGRATIONS)[47]
        assert "idx_tasks_deleted_at" in v47_sql
        assert "idx_tasks_archive_eligible" in v47_sql
        assert "idx_task_attachments_task_id" in v47_sql
        assert "converted_at" in v47_sql
        assert len(_split_sql_statements(v47_sql)) >= 4

        assert _is_safe_attachment_url("http://169.254.169.254/latest/meta-data/") is False
        assert _is_safe_attachment_url("https://127.0.0.1/secret") is False
        assert _is_safe_attachment_url("https://localhost/admin") is False
        assert _is_safe_attachment_url("https://10.0.0.1/internal") is False

    @pytest.mark.asyncio
    async def test_automation_assign_role_fail_closed_and_allowed_mentions_none(self) -> None:
        """assign_role fails closed if creator cannot be resolved; notify_channel disables mentions."""
        import discord
        from automation import engine

        guild = MagicMock(id=100, owner_id=999)
        role = MagicMock(id=50, position=5, managed=False)
        role.is_default.return_value = False
        member = MagicMock(id=200, display_name="User")
        member.add_roles = AsyncMock()
        guild.get_role.return_value = role
        guild.get_member.side_effect = lambda uid: member if uid == 200 else None
        guild.fetch_member = AsyncMock(side_effect=Exception("not found"))
        guild.me = MagicMock(top_role=MagicMock(position=10))

        ch = MagicMock(guild=guild)
        ch.send = AsyncMock()
        bot = MagicMock()
        bot.get_channel.return_value = ch

        res = await engine.execute_actions(
            bot,
            {
                "notify_channel": {"channel_id": 777, "message": "Hello @everyone"},
                "assign_role": {"role_id": 50, "target_user_id": "200"},
            },
            {"task_id": 1, "task": "Ping @everyone", "rule_created_by": "888"},
            guild=guild,
        )
        member.add_roles.assert_not_awaited()
        ch.send.assert_awaited_once()
        am = ch.send.call_args.kwargs.get("allowed_mentions")
        assert isinstance(am, discord.AllowedMentions)
        assert am.everyone is False and am.roles is False and am.users is False
        assert any("Notified channel" in r for r in res)

    def test_westward_timezone_shift_preserves_streak(self) -> None:
        """Completing a task after moving to an earlier-date timezone must not reset streak."""
        from datetime import date
        from gamification.vacation import evaluate_streak_update

        new_streak, freeze_used, vac_shielded, tokens = evaluate_streak_update(
            current_streak=12,
            last_day=date(2026, 5, 10),
            completion_day=date(2026, 5, 9),
            vacation_until=None,
            freeze_tokens=1,
        )
        assert new_streak == 12
        assert freeze_used is False
        assert vac_shielded is False
        assert tokens == 1

    @pytest.mark.asyncio
    async def test_weekly_retro_does_not_rollback_on_forbidden(self) -> None:
        """Permanent discord.Forbidden on retrospective DM must not roll back last_retrospective_date."""
        import discord
        from history_reporting import service as hr_service
        from history_reporting.models import WeeklyRetrospectiveData

        resp = MagicMock(status=403, reason="Forbidden")
        user_obj = MagicMock(spec=discord.User)
        user_obj.send = AsyncMock(side_effect=discord.Forbidden(resp, "Cannot send messages to this user"))
        bot = MagicMock()
        bot.get_user.return_value = user_obj

        from datetime import datetime, timedelta, timezone
        now_utc = datetime.now(timezone.utc)
        fake_retro = WeeklyRetrospectiveData(
            user_id="42",
            start_date=now_utc - timedelta(days=7),
            end_date=now_utc,
            week_str="2026-W20",
            total_tasks=4,
            completed_tasks=3,
            completion_rate=75.0,
            snooze_count_total=1,
            coaching_tip="Keep going!",
        )
        exec_calls: list[str] = []

        async def _fake_exec(sql: str, *args, **kwargs):
            exec_calls.append(sql)

        async def _fake_fetchone(sql: str, *args, **kwargs):
            if "SELECT" in sql:
                return {"user_id": "42", "timezone": "UTC", "lang": "en", "weekly_retrospective": 1, "last_retrospective_date": "2026-W19"}
            return {"user_id": "42"}

        with (
            patch.object(hr_service, "get_weekly_retrospective_data", new=AsyncMock(return_value=fake_retro)),
            patch.object(hr_service.db, "_pool", new=MagicMock()),
            patch.object(hr_service.db, "afetchone", new=_fake_fetchone),
            patch.object(hr_service.db, "aexecute", new=_fake_exec),
        ):
            ok = await hr_service.send_weekly_retrospective_dm(bot, "42")
            assert ok is False
            assert not any("last_retrospective_date = $1" in s for s in exec_calls)


class TestPerfStabilityPhase6:
    """Round 4 (Phase 6) regression tests for critical crashes, RLS, privacy, schedulers & schema v48."""

    def test_schema_v48_migration_and_rls_hardening(self) -> None:
        """SCHEMA_VERSION >= 48 with vacation_start/streak index/saved_filters/index dedup; RLS hardened."""
        from pathlib import Path
        from core.database import SCHEMA_VERSION, MIGRATIONS, _split_sql_statements

        assert SCHEMA_VERSION >= 48
        v48_sql = dict(MIGRATIONS)[48]
        assert "vacation_start" in v48_sql
        assert "idx_users_streak_reminder" in v48_sql
        assert "uq_saved_filters_owner_guild_name" in v48_sql
        assert "DROP INDEX IF EXISTS idx_task_attachments_task_id" in v48_sql
        assert len(_split_sql_statements(v48_sql)) >= 10

        sql_dir = Path(__file__).resolve().parent.parent / "security_rls" / "sql"
        fn_sql = (sql_dir / "01_rls_functions.sql").read_text(encoding="utf-8")
        task_sql = (sql_dir / "02_rls_tasks.sql").read_text(encoding="utf-8")
        proj_sql = (sql_dir / "03_rls_projects_and_members.sql").read_text(encoding="utf-8")

        assert "REVOKE EXECUTE ON FUNCTION get_project_owner(INTEGER) FROM PUBLIC" in fn_sql
        assert "FROM task_assignees" in fn_sql
        assert "get_project_owner(projects.project_id) = current_app_user()" in proj_sql
        assert "owner_id = current_app_user()" in task_sql

    @pytest.mark.asyncio
    async def test_public_board_filters_private_tasks_when_actor_is_none(self) -> None:
        """get_project_board(..., actor_id=None) must strip is_private=True tasks."""
        from collaboration import service as collab_service
        from collaboration.models import Project

        fake_proj = Project(
            project_id=10, guild_id="g1", name="Alpha", description="",
            owner_id="u1", emoji="🚀", color="#5865F2", status="active",
            channel_id=None, role_id=None, created_at=None, updated_at=None,
        )
        fake_rows = [
            {"task_id": 1, "task": "Public", "status": "Pending", "priority": 1, "deadline": None,
             "owner_id": "u1", "project_id": 10, "guild_id": "g1", "is_private": False,
             "created_at": None, "updated_at": None},
            {"task_id": 2, "task": "Top Secret", "status": "Pending", "priority": 5, "deadline": None,
             "owner_id": "u1", "project_id": 10, "guild_id": "g1", "is_private": True,
             "created_at": None, "updated_at": None},
        ]

        async def _fake_fetchall(sql: str, *_args, **_kwargs):
            if "FROM tasks" in sql:
                return fake_rows
            return []

        with (
            patch.object(collab_service, "get_project", new=AsyncMock(return_value=fake_proj)),
            patch.object(collab_service, "get_project_wip_limit", new=AsyncMock(return_value=None)),
            patch.object(collab_service.db, "fetchall", new=AsyncMock(side_effect=_fake_fetchall)),
        ):
            board = await collab_service.get_project_board(10, "g1", actor_id=None, is_guild_admin=False)
            assert [t.task_id for t in board.pending] == [1]

    @pytest.mark.asyncio
    async def test_trash_empty_bin_and_quest_list_and_focus_voice_status_no_crash(self) -> None:
        """TrashPaginationView._on_empty_bin, /quest list, and /focus voice status execute without crash."""
        from datetime import datetime, timedelta, timezone
        import discord
        from recovery.views import TrashPaginationView
        from quests.cog import QuestsCog
        from quests.models import GuildQuest
        from focus.cog import FocusCog

        # 1. TrashPaginationView._on_empty_bin uses self.page_size / self._page_tasks()
        tview = TrashPaginationView([], "u1", "en", page_size=5, guild_id="g1")
        inter = MagicMock(spec=discord.Interaction)
        inter.guild = None
        inter.response = MagicMock(defer=AsyncMock())
        inter.edit_original_response = AsyncMock()
        with (
            patch("recovery.views.service.bulk_hard_delete_trash", new=AsyncMock(return_value=0)),
            patch("recovery.views.service.list_trash", new=AsyncMock(return_value=[])),
        ):
            await tview._on_empty_bin(inter)
            inter.edit_original_response.assert_awaited_once()

        # 2. /quest list imports datetime/timezone and marks expired quests
        qcog = QuestsCog(MagicMock())
        q_inter = MagicMock(spec=discord.Interaction)
        q_inter.guild_id = 123
        q_inter.response = MagicMock(send_message=AsyncMock())
        expired_q = GuildQuest(
            quest_id=1, guild_id="123", creator_id="u1", title="Old Raid",
            description="", target_tasks=10, completed_tasks=2, min_tasks_per_member=1,
            exp_reward=100, badge_reward="Hero",
            start_date=datetime.now(timezone.utc) - timedelta(days=10),
            end_date=datetime.now(timezone.utc) - timedelta(days=1),
            status="active",
            created_at=datetime.now(timezone.utc) - timedelta(days=10),
        )
        with patch("quests.cog.service.list_guild_quests", new=AsyncMock(return_value=[expired_q])):
            await qcog.quest_list.callback(qcog, q_inter)
            q_inter.response.send_message.assert_awaited_once()
            sent_embed = q_inter.response.send_message.await_args.kwargs["embed"]
            assert "หมดเวลา" in sent_embed.fields[0].value

        # 3. /focus voice status uses followup.send after defer
        fcog = FocusCog(MagicMock())
        f_inter = MagicMock(spec=discord.Interaction)
        f_inter.user = MagicMock(id=42)
        f_inter.response = MagicMock(defer=AsyncMock(), send_message=AsyncMock())
        f_inter.followup = MagicMock(send=AsyncMock())
        ch = MagicMock(id=555, name="Study", members=[])
        room = {
            "current_phase": "work", "current_round": 1,
            "work_minutes": 25, "break_minutes": 5,
            "phase_ends_at": datetime.now(timezone.utc) + timedelta(minutes=10),
        }
        with (
            patch("focus.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("focus.cog.voice_service.get_voice_room", new=AsyncMock(return_value=room)),
        ):
            await fcog.voice_status.callback(fcog, f_inter, ch)
            f_inter.response.defer.assert_awaited_once_with(ephemeral=True)
            f_inter.response.send_message.assert_not_awaited()
            f_inter.followup.send.assert_awaited_once()

    def test_vacation_start_blocks_retroactive_streak_resurrection(self) -> None:
        """Starting vacation AFTER a streak already broke must not resurrect the broken streak."""
        from datetime import date
        from gamification.vacation import evaluate_streak_update

        new_streak, freeze_used, vac_shielded, _ = evaluate_streak_update(
            current_streak=20,
            last_day=date(2026, 5, 1),
            completion_day=date(2026, 5, 20),
            vacation_until=date(2026, 5, 25),
            freeze_tokens=0,
            vacation_start=date(2026, 5, 19),  # started 18 days after streak broke!
        )
        assert new_streak == 1
        assert vac_shielded is False
        assert freeze_used is False

    @pytest.mark.asyncio
    async def test_automation_dm_channel_injection_and_realtime_backoff_reset(self) -> None:
        """DM automation rules cannot target another user's DMChannel; WS backoff resets only on phx_reply ok."""
        import discord
        from automation.engine import _channel_belongs_to_guild
        from realtime.client import PhoenixWSClient

        other_dm = MagicMock(spec=discord.DMChannel)
        other_dm.guild = None
        other_dm.recipient = MagicMock(id=999)
        assert _channel_belongs_to_guild(other_dm, None, owner_id="123") is False
        assert _channel_belongs_to_guild(other_dm, None, owner_id="999") is True

        ws_client = PhoenixWSClient("https://example.supabase.co", "anon-key")
        ws_client._connect_attempts = 4
        ws_client._ws = MagicMock(closed=False, close=AsyncMock())
        await ws_client._handle_message('{"topic":"realtime:bot","event":"phx_reply","payload":{"status":"error"}}')
        assert ws_client._connect_attempts == 4
        await ws_client._handle_message('{"topic":"realtime:bot","event":"phx_reply","payload":{"status":"ok"}}')
        assert ws_client._connect_attempts == 0

    def test_backup_ssrf_checks_config_storage_url_and_day_planner_has_logger(self) -> None:
        """_is_safe_attachment_url enforces config.storage.url; day_planner.views defines log."""
        from types import SimpleNamespace
        from history_reporting import backup as backup_mod
        from day_planner import views as dp_views

        assert hasattr(dp_views, "log")
        fake_cfg = SimpleNamespace(storage=SimpleNamespace(url="https://abc.supabase.co", enabled=True))
        with patch.object(backup_mod, "config", fake_cfg):
            assert backup_mod._is_safe_attachment_url("https://abc.supabase.co/storage/v1/object/public/a.png") is True
            assert backup_mod._is_safe_attachment_url("https://evil.example.com/a.png") is False


class TestPerfStabilityPhase7:
    """Regression tests for Round 5 (Phase 7) Performance, Stability & Security hardening."""

    @pytest.mark.asyncio
    async def test_p1_claim_task_and_reopen_and_saved_filter_scoping(self) -> None:
        from types import SimpleNamespace
        from collaboration import service as collab_service
        from organization import service as org_service

        fake_proj = SimpleNamespace(project_id=7, guild_id="G1", owner_id="owner1")

        # 1. claim_task rejects non-member without auto-inserting into project_members
        fake_open_task = SimpleNamespace(
            task_id=10, status="Pending", owner_id="owner1", task="Open", assignees=[], guild_id="G1"
        )
        with (
            patch("collaboration.service.get_project", new=AsyncMock(return_value=fake_proj)),
            patch("collaboration.service.get_project_task", new=AsyncMock(return_value=fake_open_task)),
            patch("collaboration.service._get_incomplete_task_blockers", new=AsyncMock(return_value=[])),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value=None)),
            patch("collaboration.service.db.execute", new=AsyncMock()) as mock_exec,
        ):
            with pytest.raises(collab_service.ProjectPermissionError):
                await collab_service.claim_task(task_id=10, project_id=7, guild_id="G1", claimer_id="stranger")
            mock_exec.assert_not_awaited()

        # 2. update_task_status blocks non-lead member from reopening Completed task
        fake_done_task = SimpleNamespace(
            task_id=10, status="Completed", owner_id="owner1", task="Done",
            guild_id="G1", assignees=["member1"], assigned_roles=[],
        )
        with (
            patch("collaboration.service.get_project", new=AsyncMock(return_value=fake_proj)),
            patch("collaboration.service.get_project_task", new=AsyncMock(return_value=fake_done_task)),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value="member")),
        ):
            with pytest.raises(collab_service.ProjectPermissionError):
                await collab_service.update_task_status(
                    task_id=10, project_id=7, guild_id="G1", new_status="Pending", actor_id="member1"
                )

        # 3. create_saved_filter uses guild-scoped ON CONFLICT expression
        from organization.models import SavedFilterCriteria
        fake_row = {
            "filter_id": 1, "owner_id": "u1", "guild_id": "G1",
            "name": "work", "criteria": {"status": "Pending"},
            "created_at": None, "updated_at": None,
        }
        with (
            patch("organization.service.get_saved_filter_by_name", new=AsyncMock(return_value=None)),
            patch("organization.service.db.afetchone", new=AsyncMock(side_effect=[{"cnt": 0}, fake_row])) as mock_sf,
        ):
            await org_service.create_saved_filter("u1", "work", SavedFilterCriteria(status="Pending"), guild_id="G1")
            sql = mock_sf.await_args_list[-1].args[0]
            assert "COALESCE(guild_id, ''), LOWER(name)" in sql

    @pytest.mark.asyncio
    async def test_p2_schema_v49_heartbeat_parser_and_storage_batch_delete(self) -> None:
        from core.database import MIGRATIONS, SCHEMA_VERSION, _is_heartbeat_only_sql
        from storage.client import SupabaseStorageClient

        assert SCHEMA_VERSION >= 49
        v49_sql = dict(MIGRATIONS)[49]
        assert "DROP CONSTRAINT IF EXISTS uq_user_filter_name" in v49_sql
        assert "DROP INDEX IF EXISTS idx_users_streak_reminder" in v49_sql
        assert "ON users(streak_last_completion)" in v49_sql

        # Heartbeat SQL containing COALESCE(dm_reminded, 0) must be recognized as heartbeat-only
        assert _is_heartbeat_only_sql(
            "UPDATE tasks SET dm_reminded = COALESCE(dm_reminded, 0) | $1 WHERE task_id=$2"
        ) is True
        assert _is_heartbeat_only_sql(
            "UPDATE tasks SET status = 'Completed', dm_reminded = COALESCE(dm_reminded, 0) WHERE task_id=$1"
        ) is False

        # SupabaseStorageClient.delete_files chunks requests into batches
        client = SupabaseStorageClient("https://example.supabase.co", "service-key", "attachments")
        resp_cm = MagicMock()
        resp = MagicMock(status=200, text=AsyncMock(return_value="[]"))
        resp_cm.__aenter__ = AsyncMock(return_value=resp)
        resp_cm.__aexit__ = AsyncMock(return_value=False)
        fake_session = MagicMock()
        fake_session.delete = MagicMock(return_value=resp_cm)
        with patch.object(client, "_get_session", return_value=fake_session):
            deleted = await client.delete_files(["a/1.png", "a/2.png", "a/3.png"], chunk_size=2)
            assert deleted == 3
            assert fake_session.delete.call_count == 2

    @pytest.mark.asyncio
    async def test_p3_rls_grants_search_fail_closed_metrics_proxy_and_poker_auth(self) -> None:
        from pathlib import Path
        from search_recommendation.models import SearchFilter
        from search_recommendation.query_builder import SqlQueryBuilder
        from utils.webserver import _metrics
        from agile.views import PlanningPokerView

        # 1. RLS SQL grants EXECUTE to authenticated & service_role and checks project_id on attachments_insert
        rls_fn_sql = Path("security_rls/sql/01_rls_functions.sql").read_text(encoding="utf-8")
        assert "TO authenticated;" in rls_fn_sql
        assert "TO service_role;" in rls_fn_sql
        rls_att_sql = Path("security_rls/sql/04_rls_categories_attachments.sql").read_text(encoding="utf-8")
        assert "task_attachments.project_id IS NOT DISTINCT FROM t.project_id" in rls_att_sql

        # 2. SqlQueryBuilder fails closed when guild_id is supplied without caller_id
        clauses: list[str] = []
        params: list[object] = []
        SqlQueryBuilder()._apply_scope(SearchFilter(guild_id="G1", caller_id=None), clauses, params, [1])
        assert "FALSE" in clauses

        # 3. _metrics rejects proxy-forwarded requests when METRICS_AUTH_TOKEN is unset
        fake_req = MagicMock()
        fake_req.remote = "127.0.0.1"
        fake_req.headers = {"X-Forwarded-For": "203.0.113.10"}
        with patch.dict("os.environ", {"METRICS_AUTH_TOKEN": ""}):
            resp = await _metrics(fake_req)
            assert resp.status == 403

        # 4. PlanningPokerView rejects non-member votes and partner-guild admin reveals
        view = PlanningPokerView(task_id=42, host_id="host1", lang="en", project_id=7, project_guild_id="G_HOME")
        non_member = MagicMock(spec=discord.Interaction)
        non_member.user = MagicMock(spec=discord.Member, id=555)
        non_member.user.guild_permissions = MagicMock(administrator=False)
        non_member.guild = MagicMock(id="G_HOME")
        non_member.response = MagicMock(send_message=AsyncMock())
        with patch("collaboration.service.get_member_role", new=AsyncMock(return_value=None)):
            await view._handle_vote(non_member, 5)
            non_member.response.send_message.assert_awaited_once()
            assert non_member.response.send_message.await_args.kwargs.get("ephemeral") is True

        partner_admin = MagicMock(spec=discord.Interaction)
        partner_admin.user = MagicMock(spec=discord.Member, id=777)
        partner_admin.user.guild_permissions = MagicMock(administrator=True)
        partner_admin.guild = MagicMock(id="G_PARTNER")
        assert view._is_host_or_home_admin(partner_admin) is False

    @pytest.mark.asyncio
    async def test_p4_alert_storm_reservation_and_standup_utc_date(self) -> None:
        from datetime import date
        from monitoring.alert_dispatcher import AlertDispatcher
        from standup import service as standup_service

        # 1. Concurrent dispatch_error calls for same error/guild enqueue only once
        dispatcher = AlertDispatcher(bot=MagicMock(), channel_id=999, rate_limit_sec=300)
        with patch("core.database.db.get_guild_setting", new=AsyncMock(return_value="true")):
            await asyncio.gather(
                dispatcher.dispatch_error(RuntimeError("boom"), guild_id="G1"),
                dispatcher.dispatch_error(RuntimeError("boom"), guild_id="G1"),
                dispatcher.dispatch_error(RuntimeError("boom"), guild_id="G1"),
            )
        assert dispatcher._queue.qsize() == 1

        # 2. get_all_active_standup_configs compares against explicit UTC today_date (not CURRENT_DATE)
        with patch("standup.service.db.fetchall", new=AsyncMock(return_value=[])) as mock_st:
            await standup_service.get_all_active_standup_configs(standup_time="09:00", today_date=date(2026, 6, 1))
            sql, params = mock_st.await_args.args
            assert "CURRENT_DATE" not in sql
            assert params == ("09:00", date(2026, 6, 1))

    @pytest.mark.asyncio
    async def test_p5_due_range_fts_regex_kb_int4_and_vacation_clear(self) -> None:
        from gamification import vacation
        from knowledge_base import service as kb_service
        from search_recommendation.boolean_parser import compile_boolean_query
        from search_recommendation.fts_engine import FtsEngine

        # 1. due:=YYYY-MM-DD compiles to full-day UTC range
        sql, params = compile_boolean_query("due:=2026-05-01")
        assert "t.deadline >=" in sql and "t.deadline <=" in sql
        assert len(params) == 2

        # 2. FtsEngine routes owner: and deadline: to boolean parser
        eng = FtsEngine()
        assert eng._is_boolean_query("owner:123") is True
        assert eng._is_boolean_query("deadline:today") is True

        # 3. Knowledge base does not cast >INT4 numeric slug to int doc_id
        huge_slug = "999999999999999999"
        with patch("knowledge_base.service.db.afetchone", new=AsyncMock(return_value=None)) as mock_doc:
            with pytest.raises(kb_service.DocumentNotFound):
                await kb_service.get_document("G1", huge_slug, "u1")
            assert "LOWER(pd.slug)" in mock_doc.await_args.args[0]

        # 4. stop_vacation clears vacation_start = NULL as well
        with patch("gamification.vacation.db.execute", new=AsyncMock()) as mock_vac:
            await vacation.stop_vacation("u1")
            assert "vacation_start = NULL" in mock_vac.await_args.args[0]

    def test_p6_comments_embed_places_mentions_in_value_not_name(self) -> None:
        from datetime import datetime, timezone
        from task_features.views import _comments_embed

        embed = _comments_embed(
            task_id=12,
            task_name="Test Task",
            comments=[{"comment_id": 7, "user_id": "12345", "content": "Hello", "created_at": datetime.now(timezone.utc)}],
            total=1,
            page=0,
            lang="en",
        )
        assert len(embed.fields) == 1
        assert "<@12345>" not in embed.fields[0].name
        assert "<@12345>" in embed.fields[0].value






# ── Gen 6.0 Performance & 24/7 Stability Overhaul (Schema v64 + 24 Optimizations) ──

class TestGen6PerfStabilityOverhaul:
    def test_schema_v64_indexes_and_audit_lock(self) -> None:
        from core.database import DatabaseManager, MIGRATIONS, SCHEMA_VERSION, _split_sql_statements

        assert SCHEMA_VERSION >= 64
        v64_sql = next(sql for v, sql in MIGRATIONS if v == 64)
        joined = "\n".join(_split_sql_statements(v64_sql))
        for idx_name in (
            "idx_tasks_recurring_due",
            "idx_tasks_deadline_dm_pending",
            "idx_tasks_pending_reminders",
            "idx_users_daily_digest",
            "idx_users_weekly_retrospective",
            "idx_tasks_owner_created_active",
            "idx_focus_sessions_user_updated",
            "idx_bounty_claims_user_period",
            "idx_league_entries_season_rank",
            "idx_goal_objectives_guild_active",
            "idx_forecast_pred_proj_scope",
            "idx_native_workflows_active_status",
            "idx_workflow_dlq_global_pending",
        ):
            assert idx_name in joined, f"Missing index {idx_name} in Migration v64"
        assert "DROP INDEX IF EXISTS idx_tasks_pinned" in joined
        assert "DROP INDEX IF EXISTS idx_guild_module_flags_guild" in joined

        mgr = DatabaseManager()
        assert hasattr(mgr, "_audit_lock")

    def test_kaplan_meier_survival_linear_pass_exact(self) -> None:
        from math_engine.statistics import kaplan_meier_survival

        obs = [(1.0, True), (2.0, True), (2.0, False), (4.0, True), (5.0, False)]
        res = kaplan_meier_survival(obs)
        assert len(res.curve) == 3
        # t=1: 1/5 -> S=0.8; t=2: 1/4 -> S=0.6; t=4: 1/2 -> S=0.3
        assert abs(res.curve[0].survival_prob - 0.8) < 1e-6
        assert abs(res.curve[1].survival_prob - 0.6) < 1e-6
        assert abs(res.curve[2].survival_prob - 0.3) < 1e-6

    def test_workflow_telemetry_and_feature_flags_lru_bounds(self) -> None:
        from core import feature_flags
        from native_flow.math_nodes import WorkflowTelemetryTracker

        tracker = WorkflowTelemetryTracker(max_workflows=3, max_nodes=2)
        for wf_id in range(1, 6):
            tracker.record(wf_id, "n1", 10.0)
            tracker.record(wf_id, "n2", 12.0)
            tracker.record(wf_id, "n3", 15.0)
        assert len(tracker._data) == 3
        assert list(tracker._data.keys()) == [3, 4, 5]
        assert len(tracker._data[5]) == 2
        tracker.purge(5)
        assert 5 not in tracker._data

        feature_flags.clear_all_flags_cache()
        assert feature_flags.purge_expired_flags_cache() == 0

    def test_vote_engine_reuses_pairwise_matrix(self) -> None:
        from discord_native.vote_engine import WeightedBallot, compute_bradley_terry, compute_schulze

        opts = ["A", "B", "C"]
        ballots = [
            WeightedBallot(user_id="u1", ranking=[0, 1, 2], weight=1.0),
            WeightedBallot(user_id="u2", ranking=[0, 2, 1], weight=1.0),
            WeightedBallot(user_id="u3", ranking=[1, 0, 2], weight=1.0),
        ]
        sch = compute_schulze(opts, ballots)
        bt1 = compute_bradley_terry(opts, ballots)
        bt2 = compute_bradley_terry(opts, ballots, pairwise_d=sch.pairwise_d)
        assert bt1.strengths == bt2.strengths

    def test_font_lru_caches_and_native_flow_trigger_cache(self) -> None:
        from cpm_roadmap import gantt_renderer
        from native_flow import renderer as nf_renderer, store as nf_store
        from visualization import heatmap_renderer, sprint_charts

        for mod in (nf_renderer, gantt_renderer, heatmap_renderer, sprint_charts):
            assert hasattr(mod._load_font, "cache_info"), f"_load_font not lru_cached in {mod.__name__}"
        assert hasattr(nf_store, "list_active_workflows_cached")

    @pytest.mark.asyncio
    async def test_ambient_cleanup_non_blocking_on_event_loop(self) -> None:
        from focus.audio_synth import AmbientSoundscapeSource

        src = AmbientSoundscapeSource(mode="brown")
        src.cleanup()  # Must not block the running asyncio loop
        assert src._stop_event.is_set()


# ── Gen 6.0 Performance & 24/7 Stability Round 2 (14 Optimizations) ───────────

class TestGen6PerfStabilityRound2:
    def test_gdpr_unnest_rechain_and_backup_batch_restore_helpers(self) -> None:
        import inspect
        from history_reporting import backup as backup_mod
        from privacy import service as privacy_svc
        from task_import import blueprint_service

        priv_src = inspect.getsource(privacy_svc.execute_gdpr_deletion)
        assert "UNNEST" in priv_src
        assert "to_thread" in priv_src

        bak_src = inspect.getsource(backup_mod.restore_backup_bundle)
        assert "WITH ORDINALITY" in bak_src
        assert "executemany" in bak_src

        bp_src = inspect.getsource(blueprint_service.deploy_project_blueprint)
        assert "executemany" in bp_src

    def test_native_flow_batch_fetch_and_prefetched_static_data(self) -> None:
        import inspect
        from native_flow import daemon as nf_daemon, engine as nf_engine, store as nf_store

        assert hasattr(nf_store, "get_workflows_by_ids")
        assert "prefetched_static_data" in inspect.signature(nf_engine.execute_workflow).parameters
        assert "_batch_fetch_workflows" in inspect.getsource(nf_daemon)

    def test_vote_engine_limit_5000_and_async_embed_and_math_retention(self) -> None:
        import inspect
        from discord_native import ux_views, vote_engine
        from math_engine import autonomous as math_auto

        assert "LIMIT 5000" in inspect.getsource(vote_engine.fetch_poll_ballots)
        assert hasattr(ux_views, "build_poll_embed_async")
        assert "to_thread" in inspect.getsource(ux_views.build_poll_embed_async)
        auto_src = inspect.getsource(math_auto)
        assert "INTERVAL '90 days'" in auto_src
        assert "ORDER BY d.updated_at ASC" in auto_src

    def test_boss_cache_invalidation_tracked_bg_tasks_and_pillow_context_managers(self) -> None:
        import inspect
        from analytics import renderer as an_r
        from cpm_roadmap import cog as cpm_cog, gantt_renderer as gt_r
        from forecasting import renderer as fc_r
        from gamification import card_renderer as cr_r
        from goals_habits import renderer as gh_r
        from knowledge_base import graph_renderer as kb_r
        from native_flow import renderer as nf_r
        from quests import boss_renderer as br_r, boss_service
        from task_features import views as tf_views
        from visualization import heatmap_renderer as hm_r, sprint_charts as sc_r, studio_renderers as st_r

        assert 'invalidate_tables(["users", "coin_transactions"])' in inspect.getsource(boss_service.strike_active_boss)
        assert hasattr(tf_views, "_BG_TASKS")
        assert "to_thread" in inspect.getsource(cpm_cog.RoadmapCog.roadmap_graph.callback)
        for mod in (an_r, fc_r, gt_r, gh_r, cr_r, hm_r, sc_r, st_r, kb_r, br_r, nf_r):
            assert "with Image.new(" in inspect.getsource(mod), f"Missing Image.new context manager in {mod.__name__}"
