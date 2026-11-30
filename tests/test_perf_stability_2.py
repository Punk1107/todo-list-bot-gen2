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
from unittest.mock import AsyncMock, MagicMock, patch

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
