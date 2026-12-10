"""
tests/test_analytics.py — Comprehensive Unit & Integration Tests for Gen 6.0 Pillar 1

Tests:
  1. WeeklyMetrics & SnapshotConfig data models
  2. Legacy external cleanup (no Edge Function / QuickChart / aiohttp) & Schema v50
  3. Pure Python Math Engines:
       - Feature 116: Cosinor Harmonic Regression (fit_cosinor_24h)
       - Feature 117: Streaming P² Quantile Estimator (P2QuantileEstimator)
       - Feature 105: Modified Z-Score / MAD Outlier Detection (detect_mad_outliers)
  4. Pure Pillow PNG Renderers (Snapshot 4-panel, 24h Polar Rose, Flow Control Chart) + <300ms latency
  5. Local PostgreSQL Analytics Services (snapshot, DM digest idempotency, peak-hours, flow + auth)
  6. AnalyticsCog slash commands (/analytics snapshot, weekly, sparkline, peak-hours, flow) & scheduler loop
  7. 9-Language i18n key parity regression
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
import random
import time
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from PIL import Image
import pytest

from analytics.math_stats import (
    P2QuantileEstimator,
    compute_p2_quantiles,
    detect_mad_outliers,
    fit_cosinor_24h,
)
from analytics.models import (
    FlowControlAnalysis,
    FlowMetricStats,
    FlowSample,
    PeakHoursAnalysis,
    SnapshotConfig,
    WeeklyMetrics,
)
from analytics.renderer import (
    render_flow_control_chart,
    render_peak_hours_polar_chart,
    render_weekly_snapshot_card,
)
from analytics import service as analytics_service


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _make_metrics_dict(score: int = 75) -> dict:
    return {
        "userId": "123456789",
        "startDate": "2026-09-06",
        "endDate": "2026-09-12",
        "totalTasks": 20,
        "completedCount": 15,
        "completedOnTimeCount": 12,
        "completedOverdueCount": 3,
        "pendingCount": 4,
        "cancelledCount": 1,
        "onTimeRatePercent": 80.0,
        "completionRatePercent": 75.0,
        "productivityScore": score,
        "dailyCompletions": [1, 2, 3, 2, 3, 2, 2],
        "priorityBreakdown": {"0": 5, "1": 8, "2": 7},
        "topCategories": [{"name": "Work", "count": 10}, {"name": "Personal", "count": 5}],
        "focusMinutes7d": 150,
        "focusSessions7d": 6,
        "timeLoggedHours7d": 12.5,
        "streakDays": 9,
        "longestStreak": 21,
        "timezone": "Asia/Bangkok",
    }


def _make_interaction(user_id: int = 123456789, guild_id: int | None = 555) -> MagicMock:
    inter = MagicMock(spec=discord.Interaction)
    inter.user = MagicMock(id=user_id, display_name="TestUser")
    inter.guild_id = guild_id
    inter.response = MagicMock()
    inter.response.defer = AsyncMock()
    inter.followup = MagicMock()
    inter.followup.send = AsyncMock()
    return inter


# ─────────────────────────────────────────────────────────────────────────────
# 1. Data Models
# ─────────────────────────────────────────────────────────────────────────────

class TestWeeklyMetrics:
    def test_from_dict_basic_parsing(self):
        m = WeeklyMetrics.from_dict(_make_metrics_dict(score=75))
        assert m.user_id == "123456789"
        assert m.total_tasks == 20
        assert m.completed_count == 15
        assert m.pending_count == 4
        assert m.cancelled_count == 1
        assert m.on_time_rate_percent == 80.0
        assert m.productivity_score == 75
        assert m.daily_completions == [1, 2, 3, 2, 3, 2, 2]
        assert m.focus_minutes_7d == 150
        assert m.time_logged_hours_7d == 12.5
        assert m.streak_days == 9
        assert m.longest_streak == 21

    def test_from_dict_priority_breakdown_keys_are_ints(self):
        m = WeeklyMetrics.from_dict(_make_metrics_dict())
        assert all(isinstance(k, int) for k in m.priority_breakdown.keys())
        assert m.priority_breakdown[0] == 5
        assert m.priority_breakdown[1] == 8

    def test_from_dict_top_categories(self):
        m = WeeklyMetrics.from_dict(_make_metrics_dict())
        assert len(m.top_categories) == 2
        assert m.top_categories[0]["name"] == "Work"

    def test_productivity_emoji_tiers(self):
        assert WeeklyMetrics.from_dict(_make_metrics_dict(score=85)).productivity_emoji == "🏆"
        assert WeeklyMetrics.from_dict(_make_metrics_dict(score=65)).productivity_emoji == "⭐"
        assert WeeklyMetrics.from_dict(_make_metrics_dict(score=45)).productivity_emoji == "📈"
        assert WeeklyMetrics.from_dict(_make_metrics_dict(score=20)).productivity_emoji == "💪"


class TestSnapshotConfig:
    def test_defaults(self):
        cfg = SnapshotConfig(user_id="999")
        assert cfg.enabled is True
        assert cfg.lang == "en"
        assert cfg.send_dm is True
        assert cfg.digest_day == "monday"

    def test_custom_values(self):
        cfg = SnapshotConfig(user_id="111", enabled=False, lang="th", send_dm=False, digest_day="sunday")
        assert cfg.enabled is False
        assert cfg.lang == "th"
        assert cfg.send_dm is False
        assert cfg.digest_day == "sunday"


# ─────────────────────────────────────────────────────────────────────────────
# 2. Legacy External Cleanup & Schema v50
# ─────────────────────────────────────────────────────────────────────────────

class TestLegacyCleanupAndSchemaV50:
    def test_legacy_edge_function_files_removed(self):
        root = Path(__file__).resolve().parents[1]
        assert not (root / "analytics" / "client.py").exists()
        assert not (root / "supabase" / "functions" / "weekly-analytics").exists()

    def test_analytics_package_has_zero_external_http_dependencies(self):
        root = Path(__file__).resolve().parents[1] / "analytics"
        for py_file in root.glob("*.py"):
            src = py_file.read_text(encoding="utf-8")
            assert "aiohttp" not in src, f"{py_file.name} should not depend on aiohttp"
            assert "quickchart.io" not in src.lower(), f"{py_file.name} should not call quickchart.io"
            assert "SUPABASE_URL" not in src, f"{py_file.name} should not require SUPABASE_URL"

    def test_schema_v50_migration_and_heartbeat_cols(self):
        from core.database import MIGRATIONS, SCHEMA_VERSION, _HEARTBEAT_COLS, _split_sql_statements

        assert SCHEMA_VERSION >= 50
        assert "last_weekly_digest_date" in _HEARTBEAT_COLS

        v50_sql = next((sql for ver, sql in MIGRATIONS if ver == 50), None)
        assert v50_sql is not None
        stmts = _split_sql_statements(v50_sql)
        assert any("last_weekly_digest_date" in s for s in stmts)
        assert any("weekly_digest_day" in s for s in stmts)
        assert any("started_at" in s for s in stmts)
        assert any("completed_work_cycles" in s for s in stmts)
        assert "INSERT INTO schema_version VALUES (50)" in stmts[-1]


# ─────────────────────────────────────────────────────────────────────────────
# 3. Mathematical Engines (Features 116, 117, 105)
# ─────────────────────────────────────────────────────────────────────────────

class TestMathEngines:
    def test_cosinor_recovers_known_circadian_peak(self):
        # Pure 24h + 12h harmonic peaking cleanly at hour 10
        omega = 2.0 * math.pi / 24.0
        signal = [
            5.0 + 3.0 * math.cos(omega * (h - 10)) + 1.0 * math.cos(2.0 * omega * (h - 10))
            for h in range(24)
        ]
        fit = fit_cosinor_24h(signal, sample_size=50)
        assert fit.peak_hour == 10
        assert fit.r_squared > 0.99
        assert abs(fit.mesor - 5.0) < 1e-3
        assert len(fit.golden_windows) >= 1
        # Primary golden window must contain peak hour 10
        gw0 = fit.golden_windows[0]
        window_hours = {(gw0.start_hour + i) % 24 for i in range(3)}
        assert 10 in window_hours

    def test_cosinor_handles_zero_and_sparse_inputs_safely(self):
        empty_fit = fit_cosinor_24h([0.0] * 24, sample_size=0)
        assert empty_fit.mesor == 0.0
        assert empty_fit.golden_windows == []
        assert all(math.isfinite(v) for v in empty_fit.fitted_curve)

        sparse = [0.0] * 24
        sparse[14] = 2.0
        sparse_fit = fit_cosinor_24h(sparse, sample_size=2)
        assert 0.0 < sparse_fit.shrinkage_weight < 1.0
        assert sparse_fit.peak_hour == 14
        assert all(v >= 0.0 and math.isfinite(v) for v in sparse_fit.fitted_curve)

    def test_cosinor_rejects_invalid_length(self):
        with pytest.raises(ValueError):
            fit_cosinor_24h([1.0] * 12)

    def test_p2_streaming_quantiles_accuracy_and_monotonicity(self):
        rng = random.Random(42)
        stream = [rng.expovariate(1.0 / 12.0) for _ in range(1000)]
        p50, p85, p95 = compute_p2_quantiles(stream)

        sorted_s = sorted(stream)
        exact_50 = sorted_s[500]
        exact_85 = sorted_s[850]
        exact_95 = sorted_s[950]

        assert p50 <= p85 <= p95
        # P² should track exact quantiles closely on N=1000
        assert abs(p50 - exact_50) / exact_50 < 0.08
        assert abs(p85 - exact_85) / exact_85 < 0.08
        assert abs(p95 - exact_95) / exact_95 < 0.10

    def test_p2_small_sample_and_empty_fallbacks(self):
        assert compute_p2_quantiles([]) == (0.0, 0.0, 0.0)
        p50, p85, p95 = compute_p2_quantiles([1.0, 2.0, 3.0, 4.0])
        assert p50 == 2.5
        assert p50 <= p85 <= p95

        est = P2QuantileEstimator(0.5)
        est.update(float("nan"))
        est.update(10.0)
        assert est.count == 1
        assert est.value == 10.0

    def test_mad_outlier_detection_and_zero_mad_edge_cases(self):
        res = detect_mad_outliers([2.0, 2.5, 3.0, 2.8, 2.2, 2.6, 120.0], threshold=3.5)
        assert 6 in res.outlier_indices
        assert res.scores[6] > 3.5
        assert 0 not in res.outlier_indices

        # MAD == 0 (>50% identical) must use MeanAD fallback without ZeroDivisionError
        tied = detect_mad_outliers([5.0, 5.0, 5.0, 5.0, 5.0, 50.0], threshold=3.5)
        assert tied.mad == 0.0
        assert 5 in tied.outlier_indices

        # Constant series -> all zeros, no outliers
        const = detect_mad_outliers([4.0, 4.0, 4.0, 4.0], threshold=3.5)
        assert const.outlier_indices == []
        assert all(z == 0.0 for z in const.scores)


# ─────────────────────────────────────────────────────────────────────────────
# 4. Pure Pillow PNG Renderers
# ─────────────────────────────────────────────────────────────────────────────

class TestPillowRenderers:
    def test_render_weekly_snapshot_card_png_and_speed(self):
        m = WeeklyMetrics.from_dict(_make_metrics_dict(score=88))
        t0 = time.perf_counter()
        buf = render_weekly_snapshot_card(m, username="Alice")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        data = buf.getvalue()
        assert data.startswith(b"\x89PNG\r\n\x1a\n")
        img = Image.open(buf)
        assert img.size == (960, 560)
        assert elapsed_ms < 300.0, f"Snapshot card render took {elapsed_ms:.1f}ms (>= 300ms)"

    def test_render_peak_hours_polar_chart_rich_and_empty(self):
        scores = [0.0] * 24
        scores[9] = 6.0
        scores[10] = 8.0
        scores[11] = 5.0
        scores[20] = 4.0
        analysis = PeakHoursAnalysis(
            user_id="u1",
            timezone="Asia/Bangkok",
            window_days=90,
            task_hourly_counts=[int(s) for s in scores],
            focus_hourly_counts=[0] * 24,
            weighted_hourly_scores=scores,
            total_task_events=23,
            total_focus_events=0,
            cosinor=fit_cosinor_24h(scores, sample_size=23),
        )
        t0 = time.perf_counter()
        buf = render_peak_hours_polar_chart(analysis, username="สมชาย")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert buf.getvalue().startswith(b"\x89PNG\r\n\x1a\n")
        assert Image.open(buf).size == (880, 560)
        assert elapsed_ms < 300.0

        # Empty state renders cleanly without crashing
        empty = PeakHoursAnalysis(
            user_id="u1", timezone="UTC", window_days=30,
            task_hourly_counts=[0] * 24, focus_hourly_counts=[0] * 24,
            weighted_hourly_scores=[0.0] * 24, total_task_events=0, total_focus_events=0,
            cosinor=fit_cosinor_24h([0.0] * 24, sample_size=0),
        )
        empty_buf = render_peak_hours_polar_chart(empty, username="EmptyUser")
        assert empty_buf.getvalue().startswith(b"\x89PNG\r\n\x1a\n")

    def test_render_flow_control_chart_rich_and_empty(self):
        samples = [
            FlowSample(1, "Task A", "2026-12-01T10:00:00+00:00", 4.0, 1.5, 0.0, 0.0, False, False, "started_at"),
            FlowSample(2, "Task B", "2026-12-03T10:00:00+00:00", 5.0, 2.0, 0.2, 0.3, False, False, "started_at"),
            FlowSample(3, "Task C", "2026-12-05T10:00:00+00:00", 4.5, None, 0.1, 0.0, False, False, "none"),
            FlowSample(4, "Huge Bottleneck", "2026-12-07T10:00:00+00:00", 140.0, 36.0, 18.5, 9.2, True, True, "audit_log"),
        ]
        analysis = FlowControlAnalysis(
            user_id="u1",
            window_days=60,
            project_id=None,
            project_name=None,
            lead_stats=FlowMetricStats(4, 4.75, 79.0, 119.0, 4.75, 0.5, 38.38, 1),
            cycle_stats=FlowMetricStats(3, 2.0, 25.8, 32.6, 2.0, 0.5, 13.17, 1),
            samples=samples,
            measured_cycle_count=3,
        )
        buf = render_flow_control_chart(analysis, username="Alice")
        assert buf.getvalue().startswith(b"\x89PNG\r\n\x1a\n")
        assert Image.open(buf).size == (920, 540)

        empty = FlowControlAnalysis(
            user_id="u1", window_days=60, project_id=None, project_name=None,
            lead_stats=FlowMetricStats(0, 0, 0, 0, 0, 0, 0, 0),
            cycle_stats=FlowMetricStats(0, 0, 0, 0, 0, 0, 0, 0),
            samples=[], measured_cycle_count=0,
        )
        assert render_flow_control_chart(empty).getvalue().startswith(b"\x89PNG\r\n\x1a\n")

    def test_visualization_reexports_new_renderers(self):
        import visualization
        assert visualization.render_weekly_snapshot_card is render_weekly_snapshot_card
        assert visualization.render_peak_hours_polar_chart is render_peak_hours_polar_chart
        assert visualization.render_flow_control_chart is render_flow_control_chart


# ─────────────────────────────────────────────────────────────────────────────
# 5. Local PostgreSQL Analytics Services
# ─────────────────────────────────────────────────────────────────────────────

class TestLocalAnalyticsServices:
    @pytest.mark.asyncio
    async def test_compute_weekly_snapshot_pure_sql_aggregation(self):
        ref_now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        user_row = {"timezone": "Asia/Bangkok", "lang": "th", "streak_days": 5}
        task_rows = [
            {
                "task_id": 1, "status": "Completed", "priority": 6,
                "deadline": "2026-12-10T10:00:00+00:00",
                "created_at": datetime(2026, 12, 8, 8, 0),
                "completed_at": datetime(2026, 12, 9, 9, 0),  # On time!
                "updated_at": datetime(2026, 12, 9, 9, 0),
                "category_name": "Work",
            },
            {
                "task_id": 2, "status": "Completed", "priority": 2,
                "deadline": "2026-12-08T10:00:00+00:00",
                "created_at": datetime(2026, 12, 7, 8, 0),
                "completed_at": datetime(2026, 12, 9, 15, 0),  # Late!
                "updated_at": datetime(2026, 12, 9, 15, 0),
                "category_name": "Work",
            },
            {
                "task_id": 3, "status": "Pending", "priority": 4,
                "deadline": "2026-12-12T10:00:00+00:00",
                "created_at": datetime(2026, 12, 9, 8, 0),
                "completed_at": None,
                "updated_at": datetime(2026, 12, 9, 8, 0),
                "category_name": "Study",
            },
        ]
        comp_events = [
            {"task_id": 1, "completed_at": datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc)},
            {"task_id": 2, "completed_at": datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)},
        ]
        focus_rows = [
            {"phase_started_at": ref_now - timedelta(hours=3), "phase_ends_at": ref_now - timedelta(hours=2), "updated_at": ref_now - timedelta(hours=2), "completed_work_cycles": 3, "total_work_seconds": 4500},
        ]
        time_row = {"total_hours": 6.5}
        streak_rows = [
            {"completed_at": datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)},
            {"completed_at": datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)},
            {"completed_at": datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)},
        ]

        with (
            patch.object(analytics_service.db, "afetchone", new=AsyncMock(side_effect=[user_row, time_row])),
            patch.object(analytics_service.db, "afetchall", new=AsyncMock(side_effect=[task_rows, comp_events, focus_rows, streak_rows])),
        ):
            m = await analytics_service.compute_weekly_snapshot("12345", now_utc=ref_now)

        assert m.total_tasks == 3
        assert m.completed_count == 2
        assert m.completed_on_time_count == 1
        assert m.completed_overdue_count == 1
        assert m.pending_count == 1
        assert m.on_time_rate_percent == 50.0
        assert round(m.completion_rate_percent, 1) == 66.7
        assert sum(m.daily_completions) == 2
        assert m.focus_minutes_7d == 75
        assert m.focus_sessions_7d == 3
        assert m.time_logged_hours_7d == 6.5
        assert m.streak_days == 5
        assert m.longest_streak == 5

    @pytest.mark.asyncio
    async def test_deliver_weekly_digest_dm_idempotency_and_forbidden(self):
        ref_now = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)  # Mon 08:00 Asia/Bangkok
        week_key = "2026-W51"
        fake_metrics = WeeklyMetrics.from_dict(_make_metrics_dict(score=82))

        bot = MagicMock()
        user_obj = MagicMock(display_name="Bob")
        user_obj.send = AsyncMock()
        bot.get_user = MagicMock(return_value=user_obj)

        # 1. Disabled user -> skipped
        with patch.object(analytics_service.db, "afetchone", new=AsyncMock(return_value={"weekly_digest": 0, "last_weekly_digest_date": None, "timezone": "Asia/Bangkok", "lang": "th"})):
            sent, m, buf, status = await analytics_service.deliver_weekly_digest_dm(bot, "101", force=False, expected_week=week_key, now_utc=ref_now)
            assert not sent and status == "disabled"

        # 2. Already sent this week -> idempotent skip
        with patch.object(analytics_service.db, "afetchone", new=AsyncMock(return_value={"weekly_digest": 1, "last_weekly_digest_date": week_key, "timezone": "Asia/Bangkok", "lang": "th"})):
            sent, m, buf, status = await analytics_service.deliver_weekly_digest_dm(bot, "101", force=False, expected_week=week_key, now_utc=ref_now)
            assert not sent and status == "already_sent"

        # 3. Happy path automated send -> DM sent + last_weekly_digest_date persisted
        with (
            patch.object(analytics_service.db, "afetchone", new=AsyncMock(return_value={"weekly_digest": 1, "last_weekly_digest_date": None, "timezone": "Asia/Bangkok", "lang": "th"})),
            patch.object(analytics_service, "compute_weekly_snapshot", new=AsyncMock(return_value=fake_metrics)),
            patch.object(analytics_service.db, "aexecute", new=AsyncMock()) as mock_exec,
        ):
            sent, m, buf, status = await analytics_service.deliver_weekly_digest_dm(bot, "101", force=False, expected_week=week_key, now_utc=ref_now)
            assert sent and status == "sent"
            user_obj.send.assert_awaited_once()
            mock_exec.assert_awaited_once()

        # 4. Forbidden DMs -> returns dm_disabled AND preserves png_buf for inline fallback
        user_obj.send = AsyncMock(side_effect=discord.Forbidden(MagicMock(), "DMs closed"))
        with (
            patch.object(analytics_service.db, "afetchone", new=AsyncMock(return_value={"weekly_digest": 1, "last_weekly_digest_date": None, "timezone": "Asia/Bangkok", "lang": "th"})),
            patch.object(analytics_service, "compute_weekly_snapshot", new=AsyncMock(return_value=fake_metrics)),
        ):
            sent, m, buf, status = await analytics_service.deliver_weekly_digest_dm(bot, "101", force=True, now_utc=ref_now)
            assert not sent and status == "dm_disabled"
            assert buf is not None and buf.getvalue().startswith(b"\x89PNG")

    @pytest.mark.asyncio
    async def test_compute_peak_hours_timezone_binning_and_cosinor(self):
        # 03:00 UTC == 10:00 Asia/Bangkok (UTC+7)
        t_utc = datetime(2026, 12, 9, 3, 15, tzinfo=timezone.utc)
        comp_events = [{"task_id": i, "completed_at": t_utc} for i in range(1, 11)]
        audit_focus = [{"created_at": t_utc.replace(tzinfo=None)} for _ in range(4)]

        with (
            patch.object(analytics_service.db, "afetchone", new=AsyncMock(return_value={"timezone": "Asia/Bangkok"})),
            patch.object(analytics_service.db, "afetchall", new=AsyncMock(side_effect=[comp_events, [], audit_focus, []])),
        ):
            res = await analytics_service.compute_peak_hours("u1", days=90)

        assert res.timezone == "Asia/Bangkok"
        assert res.task_hourly_counts[10] == 10
        assert res.focus_hourly_counts[10] == 4
        assert res.weighted_hourly_scores[10] == 16.0  # 10*1.0 + 4*1.5
        assert res.cosinor.peak_hour == 10

    @pytest.mark.asyncio
    async def test_compute_flow_metrics_personal_and_project_auth_guard(self):
        # 1. Unauthorized project access raises PermissionError
        with patch.object(analytics_service.db, "afetchone", new=AsyncMock(return_value={"project_id": 7, "name": "Secret", "guild_id": "999", "is_member": False})):
            with pytest.raises(PermissionError):
                await analytics_service.compute_flow_metrics("u1", days=60, project_id=7, guild_id="999")

        # 2. Personal flow metrics with started_at + audit_log fallback + extreme MAD outlier
        base = datetime(2026, 12, 1, 0, 0)
        task_rows = [
            {"task_id": i, "task": f"Normal {i}", "created_at": base + timedelta(days=i), "started_at": (base + timedelta(days=i, hours=1)).replace(tzinfo=timezone.utc), "completed_at": base + timedelta(days=i, hours=4), "project_id": None}
            for i in range(1, 7)
        ] + [
            {"task_id": 99, "task": "Stuck Task", "created_at": base, "started_at": None, "completed_at": base + timedelta(hours=120), "project_id": None}
        ]
        audit_rows = [{"target_id": "99", "first_start": base + timedelta(hours=100)}]

        with patch.object(analytics_service.db, "afetchall", new=AsyncMock(side_effect=[task_rows, audit_rows, [], []])):
            flow = await analytics_service.compute_flow_metrics("u1", days=60)

        assert flow.lead_stats.sample_size == 7
        assert flow.cycle_stats.sample_size == 7
        assert flow.lead_stats.outlier_count == 1
        outlier = next(s for s in flow.samples if s.task_id == 99)
        assert outlier.is_lead_outlier is True
        assert outlier.cycle_source == "audit_log"
        assert outlier.cycle_time_hours == 20.0


# ─────────────────────────────────────────────────────────────────────────────
# 6. AnalyticsCog Registration, Slash Commands & Scheduler Loop
# ─────────────────────────────────────────────────────────────────────────────

class TestAnalyticsCogRegistration:
    def test_main_registers_analytics_cog(self):
        main_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(main_path.read_text(encoding="utf-8"))
        cogs = next(
            node.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "COGS" for target in node.targets)
        )
        assert any(
            isinstance(item, ast.Constant) and item.value == "analytics.cog"
            for item in cogs.elts
        )

    @pytest.mark.asyncio
    async def test_setup_registers_all_five_analytics_subcommands_cleanly(self):
        from discord.ext import commands
        from analytics.cog import setup

        bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        await setup(bot)

        cmd_map = {cmd.name: cmd for cmd in bot.tree.get_commands()}
        assert "analytics" in cmd_map
        sub_names = {c.name for c in cmd_map["analytics"].commands}
        assert sub_names == {"snapshot", "weekly", "sparkline", "peak-hours", "flow", "wrapped"}

        # Clean up cog / background loop
        cog = bot.get_cog("Analytics")
        assert cog is not None
        await bot.remove_cog("Analytics")
        import asyncio
        await asyncio.sleep(0)
        assert cog.weekly_digest_loop.is_being_cancelled() or not cog.weekly_digest_loop.is_running()

    @pytest.mark.asyncio
    async def test_snapshot_command_sends_dm_and_falls_back_when_dm_closed(self):
        from analytics.cog import AnalyticsCog

        cog = AnalyticsCog(MagicMock())
        inter = _make_interaction()
        fake_metrics = WeeklyMetrics.from_dict(_make_metrics_dict(score=90))
        fake_png = render_weekly_snapshot_card(fake_metrics, "TestUser")

        # 1. DM sent successfully
        with (
            patch("analytics.cog.get_user_lang", new=AsyncMock(return_value="th")),
            patch("analytics.cog.analytics_service.deliver_weekly_digest_dm", new=AsyncMock(return_value=(True, fake_metrics, fake_png, "sent"))),
        ):
            await cog.analytics_snapshot.callback(cog, inter)
            inter.followup.send.assert_awaited_once()
            assert "embed" in inter.followup.send.call_args.kwargs

        # 2. DMs disabled -> falls back to attaching PNG ephemerally
        inter2 = _make_interaction()
        with (
            patch("analytics.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("analytics.cog.analytics_service.deliver_weekly_digest_dm", new=AsyncMock(return_value=(False, fake_metrics, fake_png, "dm_disabled"))),
        ):
            await cog.analytics_snapshot.callback(cog, inter2)
            inter2.followup.send.assert_awaited_once()
            kwargs = inter2.followup.send.call_args.kwargs
            assert kwargs.get("ephemeral") is True
            assert isinstance(kwargs.get("file"), discord.File)

    @pytest.mark.asyncio
    async def test_weekly_command_persists_day_and_enabled_without_supabase_env(self):
        from analytics.cog import AnalyticsCog

        cog = AnalyticsCog(MagicMock())
        inter = _make_interaction()
        with (
            patch("analytics.cog.get_user_lang", new=AsyncMock(return_value="th")),
            patch("analytics.cog.ensure_user", new=AsyncMock()),
            patch.object(analytics_service.db, "execute", new=AsyncMock()) as mock_exec,
        ):
            await cog.analytics_weekly.callback(cog, inter, enabled=True, day="sunday")
            mock_exec.assert_awaited_once()
            sql, params = mock_exec.call_args.args
            assert "weekly_digest_day" in sql
            assert params == (1, "sunday", "123456789")

    @pytest.mark.asyncio
    async def test_peak_hours_and_flow_commands_attach_png(self):
        from analytics.cog import AnalyticsCog

        cog = AnalyticsCog(MagicMock())
        inter_peak = _make_interaction()
        fake_peak = PeakHoursAnalysis(
            user_id="123456789", timezone="Asia/Bangkok", window_days=90,
            task_hourly_counts=[0] * 10 + [8] + [0] * 13,
            focus_hourly_counts=[0] * 24,
            weighted_hourly_scores=[0.0] * 10 + [8.0] + [0.0] * 13,
            total_task_events=8, total_focus_events=0,
            cosinor=fit_cosinor_24h([0.0] * 10 + [8.0] + [0.0] * 13, sample_size=8),
        )
        with (
            patch("analytics.cog.get_user_lang", new=AsyncMock(return_value="th")),
            patch("analytics.cog.analytics_service.compute_peak_hours", new=AsyncMock(return_value=fake_peak)),
        ):
            await cog.analytics_peak_hours.callback(cog, inter_peak, days=90)
            kwargs = inter_peak.followup.send.call_args.kwargs
            assert isinstance(kwargs.get("file"), discord.File)
            assert kwargs["file"].filename == "peak_hours_clock.png"

        inter_flow = _make_interaction()
        fake_flow = FlowControlAnalysis(
            user_id="123456789", window_days=60, project_id=None, project_name=None,
            lead_stats=FlowMetricStats(2, 5.0, 8.0, 9.0, 5.0, 1.0, 6.0, 0),
            cycle_stats=FlowMetricStats(1, 2.0, 2.0, 2.0, 2.0, 0.0, 2.0, 0),
            samples=[FlowSample(1, "Alpha", "2026-12-08T10:00:00+00:00", 5.0, 2.0)],
            measured_cycle_count=1,
        )
        with (
            patch("analytics.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("analytics.cog.analytics_service.compute_flow_metrics", new=AsyncMock(return_value=fake_flow)),
        ):
            await cog.analytics_flow.callback(cog, inter_flow, days=60, project_id=None)
            kwargs = inter_flow.followup.send.call_args.kwargs
            assert isinstance(kwargs.get("file"), discord.File)
            assert kwargs["file"].filename == "flow_control_chart.png"

    @pytest.mark.asyncio
    async def test_weekly_digest_loop_dispatches_on_local_monday_morning(self):
        from analytics.cog import AnalyticsCog

        cog = AnalyticsCog(MagicMock())
        # Monday 2026-12-14 01:00 UTC == Monday 08:00 Asia/Bangkok
        fake_now_utc = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)

        class _FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fake_now_utc if tz is None else fake_now_utc.astimezone(tz)

        due_user = {
            "user_id": "777",
            "timezone": "Asia/Bangkok",
            "lang": "th",
            "last_weekly_digest_date": None,
        }

        with (
            patch("analytics.cog.datetime", _FakeDatetime),
            patch.object(analytics_service.db, "afetchall", new=AsyncMock(return_value=[due_user])),
            patch("analytics.cog.analytics_service.deliver_weekly_digest_dm", new=AsyncMock(return_value=(True, None, None, "sent"))) as mock_deliver,
        ):
            await cog.weekly_digest_loop.coro(cog)
            mock_deliver.assert_awaited_once()
            assert mock_deliver.call_args.args[1] == "777"
            assert mock_deliver.call_args.kwargs["force"] is False


# ─────────────────────────────────────────────────────────────────────────────
# 7. Lang Support Regression Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestLangSupportRegression:
    """Ensure all 9 supported languages maintain exact key parity."""

    ALL_LANGS = ["th", "en", "zh", "ja", "ko", "es", "ru", "fr", "de"]

    def test_snapshot_config_accepts_all_languages(self):
        for lang in self.ALL_LANGS:
            cfg = SnapshotConfig(user_id="test", lang=lang)
            assert cfg.lang == lang, f"SnapshotConfig rejected lang '{lang}'"

    def test_supported_langs_from_i18n_are_all_present(self):
        import importlib
        from locales.i18n import SUPPORTED_LANGS

        for lang in SUPPORTED_LANGS:
            mod = importlib.import_module(f"locales.{lang}")
            assert hasattr(mod, "STRINGS"), f"locales/{lang}.py missing STRINGS"
            assert len(mod.STRINGS) >= 100, f"locales/{lang}.py has fewer than 100 keys"

    def test_all_locales_have_same_keys_as_en(self):
        import importlib
        from locales.i18n import SUPPORTED_LANGS

        en_keys = set(importlib.import_module("locales.en").STRINGS.keys())
        for lang in SUPPORTED_LANGS:
            if lang == "en":
                continue
            lang_keys = set(importlib.import_module(f"locales.{lang}").STRINGS.keys())
            missing = en_keys - lang_keys
            extra = lang_keys - en_keys
            assert not missing, f"[{lang}] Missing keys vs EN: {sorted(missing)}"
            assert not extra, f"[{lang}] Extra keys vs EN: {sorted(extra)}"
