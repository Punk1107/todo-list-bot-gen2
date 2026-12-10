"""
tests/test_goals_habits.py — Comprehensive verification suite for Gen 6.0 Pillar 6.

Covers:
  - Schema v55 & _KNOWN_TABLES registration
  - Feature 112: OLS Trajectory Forecasting & Pace Classification
  - Feature 129: Exact Spearman Rank Correlation (ρ) with Average-Rank Tie Handling
  - Features 29 & 30: Multi-Tier OKRs, 4 KR types & Auto-Linked Live Telemetry
  - Features 31–33: Habit Tracker 2.0 (Positive/Quit, Daily/Weekdays/Weekly Quota, Stacking Cycle Guard, Grace Tokens & Rest Days)
  - Feature 34: Pillow Monthly Habit Calendar Matrix PNG
  - Feature 35: Quarterly & Yearly 'Productivity Wrapped' Poster PNG (/analytics wrapped)
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, patch

from PIL import Image
import pytest

from analytics.models import WrappedReport
from analytics.renderer import render_wrapped_poster
from analytics.service import compute_wrapped_report
from core.database import SCHEMA_VERSION, _KNOWN_TABLES
from goals_habits.habit_service import (
    compute_habit_streak,
    parse_weekdays_csv,
    would_create_stack_cycle,
)
from goals_habits.math_stats import (
    classify_correlation_strength,
    compute_ols_trajectory,
    compute_spearman_rho,
)
from goals_habits.models import (
    HabitCalendarMatrix,
    HabitCalendarRow,
    KeyResultItem,
)
from goals_habits.okr_service import (
    compute_kr_progress_pct,
    compute_weighted_objective_progress,
    evaluate_telemetry_value,
)
from goals_habits.renderer import render_habit_calendar_png


# ── 1. Schema v55 Verification ───────────────────────────────────────────────

def test_schema_v55_tables_registered() -> None:
    assert SCHEMA_VERSION >= 55
    for tbl in (
        "goal_objectives",
        "goal_key_results",
        "goal_kr_history",
        "user_habits",
        "habit_logs",
    ):
        assert tbl in _KNOWN_TABLES


# ── 2. Feature 112: OLS Trajectory Forecasting ───────────────────────────────

def test_ols_trajectory_perfect_pace_and_off_track() -> None:
    start = date(2026, 10, 1)
    end = date(2026, 10, 11)  # 10-day cycle
    today = date(2026, 10, 6)  # day 5

    # Perfect linear growth: 12% per day -> projected 120% by day 10 -> Ahead!
    pts = [(0.0, 0.0), (2.0, 24.0), (4.0, 48.0), (5.0, 60.0)]
    traj = compute_ols_trajectory(pts, start_date=start, end_date=end, today=today, current_pct=60.0)
    assert abs(traj.slope_per_day - 12.0) < 1e-3
    assert abs(traj.r_squared - 1.0) < 1e-4
    assert traj.projected_end_pct == 120.0
    assert traj.status == "Ahead"
    assert traj.estimated_hit_date == date(2026, 10, 10)

    # Slow progress: 2% per day -> projected 20% -> Off Track
    slow = compute_ols_trajectory(
        [(0.0, 0.0), (5.0, 10.0)],
        start_date=start,
        end_date=end,
        today=today,
        current_pct=10.0,
    )
    assert slow.status == "Off Track"
    assert slow.projected_end_pct == 20.0

    # Zero-history fallback does not crash
    empty_t = compute_ols_trajectory([], start_date=start, end_date=end, today=start, current_pct=0.0)
    assert empty_t.sample_count == 0


# ── 3. Feature 129: Exact Spearman Rank Correlation (ρ) ──────────────────────

def test_spearman_rank_correlation_monotonic_ties_and_constant() -> None:
    assert compute_spearman_rho([1, 2, 3, 4, 5], [10, 20, 35, 80, 999]) == 1.0
    assert compute_spearman_rho([1, 2, 3, 4, 5], [50, 40, 30, 20, 10]) == -1.0
    # Tied binary habit vector strongly aligned with task output
    rho_tie = compute_spearman_rho([0, 0, 1, 1, 1, 0], [1, 2, 5, 6, 7, 1])
    assert rho_tie > 0.75
    assert classify_correlation_strength(rho_tie) == "Strong Positive"
    # Constant vector -> safe 0.0
    assert compute_spearman_rho([1, 1, 1, 1], [1, 2, 3, 4]) == 0.0
    assert compute_spearman_rho([1, 2], [2, 3]) == 0.0


# ── 4. Features 29 & 30: OKRs & Auto-Linked Live Telemetry ───────────────────

def test_kr_progress_types_and_weighted_rollup() -> None:
    assert compute_kr_progress_pct("numeric", 0, 50, 25) == 50.0
    assert compute_kr_progress_pct("percentage", 0, 100, 78.5) == 78.5
    assert compute_kr_progress_pct("binary", 0, 1, 0) == 0.0
    assert compute_kr_progress_pct("binary", 0, 1, 1) == 100.0
    assert compute_kr_progress_pct("time_budget", 0, 40, 30) == 75.0

    krs = [
        KeyResultItem(1, 1, "KR1", "numeric", 0, 10, 10, "", 2.0, 100.0),
        KeyResultItem(2, 1, "KR2", "numeric", 0, 10, 5, "", 1.0, 50.0),
    ]
    # Weighted: (100*2 + 50*1) / 3 = 83.3%
    assert compute_weighted_objective_progress(krs) == 83.3


@pytest.mark.asyncio
async def test_auto_linked_kr_telemetry_sources() -> None:
    s_d, e_d = date(2026, 10, 1), date(2026, 12, 31)

    with patch("goals_habits.okr_service.db.fetchone", new=AsyncMock(return_value={"done_cnt": 15, "total_cnt": 20})):
        pct = await evaluate_telemetry_value("project_tasks", "percentage", {"project_id": 1}, owner_id="u1", start_date=s_d, end_date=e_d)
        cnt = await evaluate_telemetry_value("project_tasks", "numeric", {"project_id": 1}, owner_id="u1", start_date=s_d, end_date=e_d)
        assert pct == 75.0
        assert cnt == 15.0

    with patch("goals_habits.okr_service.db.fetchone", new=AsyncMock(return_value={"secs": 36000})):
        hrs = await evaluate_telemetry_value("focus_hours", "time_budget", {}, owner_id="u1", start_date=s_d, end_date=e_d)
        assert hrs == 10.0

    with patch("goals_habits.okr_service.db.fetchone", new=AsyncMock(return_value={"cnt": 12})):
        kudos = await evaluate_telemetry_value("peer_kudos", "numeric", {"guild_id": "g1"}, owner_id="u1", start_date=s_d, end_date=e_d)
        assert kudos == 12.0


# ── 5. Features 31–33: Habit Tracker 2.0 (Streaks, Stacking, Grace & Rest) ───

def test_habit_streaks_daily_weekdays_quota_rest_and_grace_tokens() -> None:
    assert parse_weekdays_csv("mon,wed,fri") == (0, 2, 4)
    assert parse_weekdays_csv("จ,พ,ศ") == (0, 2, 4)

    # Daily habit with Sunday (6) as Rest Day & Wednesday covered by Grace Skip Token
    # Dec 7 (Mon)=done, Dec 8 (Tue)=done, Dec 9 (Wed)=skipped, Dec 10 (Thu)=done
    logs_daily = {
        date(2026, 12, 6): "done",     # Sun
        date(2026, 12, 7): "done",     # Mon
        date(2026, 12, 8): "done",     # Tue
        date(2026, 12, 9): "skipped",  # Wed (Grace Token preserves streak!)
        date(2026, 12, 10): "done",    # Thu
    }
    cur, best = compute_habit_streak(
        freq_type="daily",
        target_weekdays=(0, 1, 2, 3, 4, 5, 6),
        weekly_quota=7,
        rest_weekdays=(6,),
        logs_by_date=logs_daily,
        today=date(2026, 12, 10),
    )
    assert cur == 4 and best == 4

    # Specific Weekdays (Mon/Wed/Fri): Tue & Thu unlogged do NOT break streak!
    logs_wd = {
        date(2026, 12, 7): "done",   # Mon
        date(2026, 12, 9): "done",   # Wed
        date(2026, 12, 11): "done",  # Fri
    }
    cur_wd, _ = compute_habit_streak(
        freq_type="weekdays",
        target_weekdays=(0, 2, 4),
        weekly_quota=3,
        rest_weekdays=(),
        logs_by_date=logs_wd,
        today=date(2026, 12, 11),
    )
    assert cur_wd == 3

    # Weekly Quota (3x/week across 2 consecutive ISO weeks)
    logs_wq = {
        date(2026, 11, 30): "done", date(2026, 12, 2): "done", date(2026, 12, 4): "done",  # Week 49: 3 hits
        date(2026, 12, 7): "done", date(2026, 12, 8): "done", date(2026, 12, 10): "skipped",  # Week 50: 3 hits
    }
    cur_wq, best_wq = compute_habit_streak(
        freq_type="weekly_quota",
        target_weekdays=(0, 1, 2, 3, 4, 5, 6),
        weekly_quota=3,
        rest_weekdays=(),
        logs_by_date=logs_wq,
        today=date(2026, 12, 10),
    )
    assert cur_wq == 2 and best_wq == 2


def test_habit_stacking_cycle_detection() -> None:
    # Existing chain: 1 -> 2 -> 3
    next_map: dict[int, int | None] = {1: 2, 2: 3, 3: None, 4: None}
    assert would_create_stack_cycle(next_map, 3, 4) is False
    assert would_create_stack_cycle(next_map, 3, 1) is True  # cycle 1->2->3->1
    assert would_create_stack_cycle(next_map, 2, 2) is True  # self-loop
    assert would_create_stack_cycle(next_map, 3, None) is False


# ── 6. Feature 34: Pillow Monthly Habit Calendar Matrix PNG ──────────────────

def test_render_habit_calendar_matrix_png() -> None:
    states = ("done", "stacked", "skip", "rest", "missed") + ("future",) * 26
    matrix = HabitCalendarMatrix(
        user_id="u1",
        year=2026,
        month=12,
        month_label="December 2026",
        days_in_month=31,
        today_day=10,
        rows=(
            HabitCalendarRow(1, "Morning Coffee", "☕", "positive", 12, 1, 88.0, states),
            HabitCalendarRow(2, "No Late Sugar", "🚫", "quit", 7, 2, 92.0, states),
        ),
        overall_consistency_pct=90.0,
    )
    buf = render_habit_calendar_png(matrix, username="Alice")
    raw = buf.getvalue()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    img = Image.open(buf)
    assert img.size[0] >= 800 and img.size[1] >= 200


# ── 7. Feature 35: Quarterly / Yearly "Productivity Wrapped" Poster ──────────

@pytest.mark.asyncio
async def test_compute_and_render_wrapped_poster() -> None:
    ref_now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    comp_rows = [
        {"completed_at": datetime(2026, 10, 5, 3, 0, tzinfo=timezone.utc)},
        {"completed_at": datetime(2026, 11, 10, 3, 15, tzinfo=timezone.utc)},
        {"completed_at": datetime(2026, 11, 11, 3, 30, tzinfo=timezone.utc)},
        {"completed_at": datetime(2026, 11, 12, 3, 45, tzinfo=timezone.utc)},
    ]
    tag_rows = [{"tags": "backend, api"}, {"tags": "backend"}]

    with (
        patch(
            "analytics.service.db.afetchone",
            new=AsyncMock(
                side_effect=[
                    {"timezone": "Asia/Bangkok", "streak_days": 5},
                    {"secs": 54000},
                    {"level": 18, "title": "Sprint Paladin", "exp": 6420},
                    {"peer_id": "999", "cnt": 9},
                    {"cnt": 42},
                ]
            ),
        ),
        patch(
            "analytics.service.db.afetchall",
            new=AsyncMock(side_effect=[comp_rows, tag_rows]),
        ),
    ):
        report = await compute_wrapped_report("u1", period="quarterly", now_utc=ref_now)

    assert isinstance(report, WrappedReport)
    assert report.period_label == "Q4 2026 WRAPPED"
    assert report.total_completed == 4
    assert report.top_month_label == "Nov" and report.top_month_count == 3
    assert report.golden_hour == 10  # 03:xx UTC == 10:xx Asia/Bangkok
    assert report.total_focus_hours == 15.0
    assert report.most_used_tag == "#backend"
    assert report.rpg_level == 18
    assert report.top_collaborator_id == "999" and report.top_collaborator_count == 9
    assert report.habit_checkins == 42

    poster_buf = render_wrapped_poster(report, username="Alice", collaborator_name="Bob")
    raw = poster_buf.getvalue()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    img = Image.open(poster_buf)
    assert img.size == (960, 1200)
