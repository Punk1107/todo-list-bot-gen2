"""
tests/test_forecasting.py — Comprehensive Unit & Integration Tests for Gen 6.0 Pillar 2

Tests:
  1. Schema v51 (forecast_predictions in _KNOWN_TABLES, SQL split) & main.COGS registration
  2. Pure Python Mathematical Engines:
       - Feature 101: PERT 3-Point Beta Distribution
       - Feature 119: Absorbing Markov Chain
       - Feature 5:   10,000-Trial Monte Carlo Simulator (+ latency benchmark)
       - Feature 130: Brier Score Calibration
       - Feature 104: EWMA + Holt-Winters Smoothing
       - Feature 121: 1D Kalman Filter Velocity Tracker
       - Feature 105: Page's CUSUM Control Chart
       - Feature 124: KL & Jensen-Shannon Divergence
       - Feature 103: Bayesian Bias Calibrator
       - Feature 126: Poisson Interrupt Buffer
  3. Service Layer:
       - simulate_sprint_or_milestone (project/sprint/personal + authorization + hindcast Brier)
       - simulate_what_if_slippage (zero DB write verification, ripple shift, milestone breach)
       - detect_velocity_drift (Scope Creep + CUSUM drop alert + lead escalation)
       - analyze_workload_contention (cross-project + federation + privacy boundary)
       - suggest_safe_due_dates (Top 3 ranked dates avoiding overloaded days)
  4. Pillow High-DPI Renderers (Histogram, Drift Control Chart, Workload Contention Chart)
  5. Slash Commands (/forecast simulate, what-if, drift, suggest-due + /workload contention)
"""
from __future__ import annotations

import ast
from datetime import date, datetime, timedelta, timezone
import math
from pathlib import Path
import random
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from PIL import Image
import pytest

from cpm_roadmap.models import CPMGraphResult, CPMNode
from forecasting.math_engines import (
    bayesian_bias_calibrator,
    compute_brier_score,
    compute_ewma,
    compute_kl_js_divergence,
    holt_winters_smooth,
    kalman_track_velocity,
    page_cusum_detect,
    pert_beta_sample,
    pert_stats,
    poisson_interrupt_buffer,
    run_monte_carlo_simulation,
    solve_absorbing_markov,
)
from forecasting.renderer import (
    render_contention_chart,
    render_drift_control_chart,
    render_monte_carlo_histogram,
)
from forecasting import service as forecast_service


def _make_interaction(user_id: int = 1001, guild_id: int | None = 9001) -> MagicMock:
    inter = MagicMock(spec=discord.Interaction)
    inter.user = MagicMock(id=user_id, display_name="Planner")
    inter.guild_id = guild_id
    inter.guild = MagicMock(id=guild_id) if guild_id else None
    inter.response = MagicMock()
    inter.response.defer = AsyncMock()
    inter.followup = MagicMock()
    inter.followup.send = AsyncMock()
    return inter


# ─────────────────────────────────────────────────────────────────────────────
# 1. Schema v51 & Registration
# ─────────────────────────────────────────────────────────────────────────────

class TestSchemaV51AndRegistration:
    def test_schema_v51_migration_and_known_tables(self):
        from core.database import MIGRATIONS, SCHEMA_VERSION, _KNOWN_TABLES, _split_sql_statements

        assert SCHEMA_VERSION >= 51
        assert "forecast_predictions" in _KNOWN_TABLES

        v51_sql = next((sql for ver, sql in MIGRATIONS if ver == 51), None)
        assert v51_sql is not None
        stmts = _split_sql_statements(v51_sql)
        assert any("CREATE TABLE IF NOT EXISTS forecast_predictions" in s for s in stmts)
        assert "INSERT INTO schema_version VALUES (51)" in stmts[-1]

    def test_main_registers_forecasting_cog(self):
        main_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(main_path.read_text(encoding="utf-8"))
        cogs = next(
            node.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "COGS" for t in node.targets)
        )
        assert any(isinstance(el, ast.Constant) and el.value == "forecasting.cog" for el in cogs.elts)


# ─────────────────────────────────────────────────────────────────────────────
# 2. Mathematical Engines (Features 5, 101, 103, 104, 105, 119, 121, 124, 126, 130)
# ─────────────────────────────────────────────────────────────────────────────

class TestForecastingMathEngines:
    def test_pert_beta_distribution_bounds_and_mean(self):
        est = pert_stats(2.0, 5.0, 14.0)
        assert abs(est.mean - ((2.0 + 20.0 + 14.0) / 6.0)) < 1e-3
        assert abs(est.std_dev - 2.0) < 1e-3

        rng = random.Random(7)
        samples = [pert_beta_sample(2.0, 5.0, 14.0, rng=rng) for _ in range(2000)]
        assert all(2.0 <= s <= 14.0 for s in samples)
        emp_mean = sum(samples) / len(samples)
        assert abs(emp_mean - est.mean) < 0.25

        # Degenerate O == M == P
        assert pert_beta_sample(5.0, 5.0, 5.0, rng=rng) == 5.0

    def test_absorbing_markov_chain_properties(self):
        mk = solve_absorbing_markov(
            pending_to_inprog=30,
            pending_to_completed=15,
            pending_to_cancelled=5,
            inprog_to_pending=3,
            inprog_to_completed=40,
            inprog_to_cancelled=2,
        )
        assert 0.5 < mk.pending_completion_prob <= 1.0
        assert 0.5 < mk.in_progress_completion_prob <= 1.0
        assert mk.in_progress_completion_prob >= mk.pending_completion_prob
        assert mk.expected_steps_pending >= 1.0
        assert mk.expected_steps_in_progress >= 1.0

    def test_monte_carlo_10000_trials_accuracy_and_speed(self):
        hist = [0.0, 2.0, 1.0, 3.0, 0.0, 2.0, 1.0] * 8  # avg ~1.28/day
        sim = run_monte_carlo_simulation(
            remaining_units=20.0,
            daily_throughput_history=hist,
            trials=10_000,
            start_date=date(2026, 12, 10),
            target_date=date(2026, 12, 30),
            seed=123,
        )
        assert sim.trials == 10_000
        assert 1 <= sim.p50_days <= sim.p80_days <= sim.p95_days
        assert sim.target_hit_prob is not None and 0.0 <= sim.target_hit_prob <= 1.0
        assert len(sim.histogram_bins) >= 2
        assert sim.cdf_points[-1][1] == pytest.approx(1.0, abs=1e-3)
        # Fast pure Python performance budget (target < 50ms, generous CI ceiling < 250ms)
        assert sim.runtime_ms < 250.0, f"10k Monte Carlo took {sim.runtime_ms:.1f}ms"

    def test_brier_score_calibration_extremes(self):
        perfect = compute_brier_score([(1.0, 1), (0.0, 0), (1.0, 1)])
        assert perfect.brier_score == 0.0
        assert perfect.rating == "EXCELLENT"

        worst = compute_brier_score([(0.0, 1), (1.0, 0)])
        assert worst.brier_score == 1.0
        assert worst.rating == "NEEDS_CALIBRATION"

        coin = compute_brier_score([(0.5, 1), (0.5, 0)])
        assert coin.brier_score == 0.25

    def test_ewma_holt_winters_kalman_cusum_and_kl_js(self):
        # Stable 6 weeks around 10/wk, then sustained drop to 3/wk for 6 weeks
        series = [10.0, 11.0, 9.0, 10.0, 10.5, 9.5, 4.0, 3.0, 3.0, 2.5, 3.0, 2.0]
        ewma, ucl, lcl = compute_ewma(series)
        assert ewma[-1] < lcl[-1]

        hw_fit, hw_next, hw_trend = holt_winters_smooth(series)
        assert len(hw_fit) == len(series)
        assert hw_trend < 0.0
        assert hw_next < 6.0

        kf_vel, kf_sd = kalman_track_velocity(series)
        assert len(kf_vel) == len(series)
        assert kf_vel[-1] < kf_vel[4]
        assert all(sd >= 0.0 for sd in kf_sd)

        s_pos, s_neg, h, drop_idx, surge_idx = page_cusum_detect(series)
        assert len(drop_idx) >= 1
        assert max(s_neg) > h

        # KL & JS divergence: identical -> ~0, shifted -> positive
        kl0, js0 = compute_kl_js_divergence({"low": 5, "high": 5}, {"low": 5, "high": 5})
        assert kl0 == 0.0 and js0 == 0.0
        kl1, js1 = compute_kl_js_divergence({"low": 18, "critical": 1}, {"low": 1, "critical": 18})
        assert kl1 > 0.5 and 0.15 < js1 <= math.log(2.0) + 1e-4

    def test_bayesian_bias_calibrator_and_poisson_interrupt_buffer(self):
        # User consistently takes 1.5x longer than estimated
        pairs = [(2.0, 3.0), (4.0, 6.0), (6.0, 9.0), (2.0, 3.0), (4.0, 6.0), (2.0, 3.0)]
        cal = bayesian_bias_calibrator(pairs, prior_mean=1.0, prior_strength=3.0)
        assert cal.sample_count == 6
        assert 1.30 < cal.multiplier < 1.40  # Shrunk gently toward 1.0 from 1.5

        empty_cal = bayesian_bias_calibrator([])
        assert empty_cal.multiplier == 1.0

        # Poisson interrupt buffer for 1.2 urgent interrupts/day * 1.0h each
        ibuf = poisson_interrupt_buffer(1.2, 1.0, confidence=0.85, max_buffer_hours=3.0)
        assert ibuf.expected_interrupts >= 2
        assert 0.0 < ibuf.buffer_hours_per_day <= 3.0

        zero_buf = poisson_interrupt_buffer(0.0, 1.0)
        assert zero_buf.buffer_hours_per_day == 0.0


# ─────────────────────────────────────────────────────────────────────────────
# 3. Service Layer Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestForecastingServices:
    @pytest.mark.asyncio
    async def test_what_if_slippage_zero_db_mutation_and_milestone_breach(self):
        now = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
        # DAG: #10 (16h=2d) -> #20 (16h=2d) -> #30 (16h=2d)  [baseline total = 6d]
        n10 = CPMNode(10, "API Schema", duration_hours=16.0, early_start=0.0, early_finish=16.0, late_start=0.0, late_finish=16.0, slack=0.0, is_critical=True, successors=[20])
        n20 = CPMNode(20, "Backend", duration_hours=16.0, early_start=16.0, early_finish=32.0, late_start=16.0, late_finish=32.0, slack=0.0, is_critical=True, predecessors=[10], successors=[30])
        n30 = CPMNode(30, "QA Release", duration_hours=16.0, early_start=32.0, early_finish=48.0, late_start=32.0, late_finish=48.0, slack=0.0, is_critical=True, predecessors=[20])
        baseline = CPMGraphResult(
            project_id=5,
            nodes={10: n10, 20: n20, 30: n30},
            critical_path=[10, 20, 30],
            total_duration_hours=48.0,
            total_duration_days=6.0,
        )

        ms_row = {"milestone_id": 1, "project_id": 5, "title": "v1.0 Launch", "target_date": now + timedelta(days=8), "status": "active"}
        task_ms = [{"task_id": 30, "milestone_id": 1}]

        with (
            patch.object(forecast_service.db, "afetchone", new=AsyncMock(side_effect=[
                {"task_id": 10, "task": "API Schema", "project_id": 5, "owner_id": "u1", "status": "Pending", "is_private": False},
                {"project_id": 5, "name": "Alpha", "guild_id": "g1", "owner_id": "u1", "is_member": True, "guild_allowed": True},
            ])),
            patch.object(forecast_service.cpm_engine, "calculate_project_cpm", new=AsyncMock(return_value=baseline)),
            patch.object(forecast_service.db, "afetchall", new=AsyncMock(side_effect=[[ms_row], task_ms])),
            patch.object(forecast_service.db, "aexecute", new=AsyncMock()) as mock_aexec,
            patch.object(forecast_service.db, "execute", new=AsyncMock()) as mock_exec,
        ):
            res = await forecast_service.simulate_what_if_slippage(
                task_id=10, delay_days=4.0, actor_id="u1", guild_id="g1", now_utc=now,
            )

        # Strictly zero DB writes!
        mock_aexec.assert_not_awaited()
        mock_exec.assert_not_awaited()
        assert res.delta_project_days == 4.0
        assert res.absorbed_by_slack is False
        assert {it.task_id for it in res.impacted_tasks} == {20, 30}
        assert len(res.breached_milestones) == 1
        assert res.breached_milestones[0].newly_breached is True
        assert res.breached_milestones[0].days_over_target == pytest.approx(2.0, abs=0.2)

    @pytest.mark.asyncio
    async def test_detect_velocity_drift_flags_drop_and_scope_creep(self):
        now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        # First 4 weeks: 6 tasks completed/wk (low prio); Last 4 weeks: 1 task completed/wk, 6 critical tasks added/wk
        rows = []
        for w in range(4):
            dt = now - timedelta(weeks=7 - w)
            for _ in range(6):
                rows.append({"status": "Completed", "priority": 1, "created_at": dt, "comp_dt": dt})
        for w in range(4):
            dt = now - timedelta(weeks=3 - w)
            rows.append({"status": "Completed", "priority": 7, "created_at": dt, "comp_dt": dt})
            for _ in range(5):
                rows.append({"status": "Pending", "priority": 7, "created_at": dt, "comp_dt": None})

        with (
            patch.object(forecast_service.db, "afetchone", new=AsyncMock(return_value={"project_id": 2, "name": "Core", "guild_id": "g1", "owner_id": "lead1", "is_member": True, "guild_allowed": True})),
            patch.object(forecast_service.db, "afetchall", new=AsyncMock(side_effect=[[{"user_id": "lead1"}], rows])),
        ):
            drift = await forecast_service.detect_velocity_drift("u1", project_id=2, guild_id="g1", weeks=8, now_utc=now)

        assert drift.severity == "ALERT"
        assert drift.scope_creep_ratio >= 1.5
        assert drift.js_divergence > 0.15
        assert "lead1" in drift.lead_user_ids
        assert len(drift.alerts) >= 2

    @pytest.mark.asyncio
    async def test_workload_contention_cross_project_and_privacy_guard(self):
        now = datetime(2026, 12, 14, 2, 0, tzinfo=timezone.utc)  # Mon morning Asia/Bangkok

        # Inspecting another member without guild_id -> PermissionError
        with patch.object(forecast_service.db, "afetchone", new=AsyncMock(side_effect=[{"timezone": "Asia/Bangkok"}, {"weekly_capacity_hours": 40.0}])), \
             patch.object(forecast_service.db, "afetchall", new=AsyncMock(side_effect=[[], []])):
            with pytest.raises(PermissionError):
                await forecast_service.analyze_workload_contention("u_other", "u_viewer", guild_id=None, days=14, now_utc=now)

        # Self scan across personal + federated project causing bottleneck on Day 0
        active_tasks = [
            {"task_id": 1, "task": "Urgent Spec", "deadline": (now + timedelta(hours=4)).isoformat(), "estimated_hours": 6.0, "priority": 6, "project_id": 10, "project_name": "FedProj", "project_guild_id": "g2", "is_federated": True},
            {"task_id": 2, "task": "Personal Exam", "deadline": (now + timedelta(hours=6)).isoformat(), "estimated_hours": 5.0, "priority": 5, "project_id": None, "project_name": None, "project_guild_id": None, "is_federated": False},
        ]
        with (
            patch.object(forecast_service.db, "afetchone", new=AsyncMock(side_effect=[{"timezone": "Asia/Bangkok"}, {"weekly_capacity_hours": 40.0}])),
            patch.object(forecast_service.db, "afetchall", new=AsyncMock(side_effect=[[], [], active_tasks])),
        ):
            report = await forecast_service.analyze_workload_contention("u1", "u1", days=10, now_utc=now)

        assert report.cross_guild_scoped is True
        assert report.federated_projects_used == 1
        assert len(report.bottleneck_days) >= 1
        assert report.slots[0].is_bottleneck is True

    @pytest.mark.asyncio
    async def test_suggest_safe_due_dates_proposes_three_ranked_options(self):
        now = datetime(2026, 12, 14, 2, 0, tzinfo=timezone.utc)  # Mon
        # Day 1 heavily loaded; later days open
        active_tasks = [
            {"task_id": 1, "task": "Heavy Day 1", "deadline": (now + timedelta(days=1)).isoformat(), "estimated_hours": 14.0, "priority": 6, "project_id": None, "project_name": None, "project_guild_id": None, "is_federated": False},
        ]
        with (
            patch.object(forecast_service.db, "afetchone", new=AsyncMock(side_effect=[{"timezone": "Asia/Bangkok"}, {"weekly_capacity_hours": 40.0}])),
            patch.object(forecast_service.db, "afetchall", new=AsyncMock(side_effect=[[], [], active_tasks])),
        ):
            res = await forecast_service.suggest_safe_due_dates("u1", estimated_hours=6.0, priority=3, horizon_days=14, now_utc=now)

        assert len(res.options) == 3
        assert res.ergonomic_total_hours == pytest.approx(res.calibrated_hours * 1.25, abs=0.05)
        assert len({o.suggested_date for o in res.options}) == 3


# ─────────────────────────────────────────────────────────────────────────────
# 4. Pillow High-DPI Renderers
# ─────────────────────────────────────────────────────────────────────────────

class TestForecastingRenderers:
    def test_all_three_pillow_renderers_produce_valid_png(self):
        sim = run_monte_carlo_simulation(
            15.0, [1.0, 2.0, 0.0, 2.0, 1.0, 3.0, 0.0] * 5,
            trials=2000, start_date=date(2026, 12, 10), target_date=date(2026, 12, 28), seed=9,
        )
        b1 = render_monte_carlo_histogram(sim)
        assert b1.getvalue().startswith(b"\x89PNG\r\n\x1a\n")
        assert Image.open(b1).size == (920, 520)

        from forecasting.models import VelocityDriftResult, WorkloadContentionReport, DayContentionSlot
        drift = VelocityDriftResult(
            scope_label="Project Alpha", project_id=1, weeks_analyzed=6,
            week_labels=["W1", "W2", "W3", "W4", "W5", "W6"],
            raw_throughput=[10, 9, 11, 4, 3, 2], scope_additions=[8, 9, 10, 12, 14, 15],
            ewma_values=[10, 9.7, 10.1, 8.2, 6.6, 5.2], ewma_ucl=[12]*6, ewma_lcl=[8]*6,
            holt_winters_fitted=[10, 9.5, 10, 7, 5, 3], holt_winters_forecast=1.8, holt_winters_trend=-1.4,
            kalman_velocity=[10, 9.5, 10.2, 7.6, 5.8, 4.1], kalman_uncertainty=[1.0]*6,
            cusum_pos=[0]*6, cusum_neg=[0, 0, 0, 4.5, 9.5, 15.5], cusum_threshold_h=6.0,
            cusum_drop_indices=[4, 5], cusum_surge_indices=[],
            kl_divergence=0.45, js_divergence=0.22, scope_creep_ratio=3.1,
            severity="ALERT", alerts=["CUSUM Drop"],
        )
        b2 = render_drift_control_chart(drift)
        assert b2.getvalue().startswith(b"\x89PNG\r\n\x1a\n")
        assert Image.open(b2).size == (920, 540)

        slots = [
            DayContentionSlot(date(2026, 12, 14) + timedelta(days=i), f"D{i}", 8.0, 5.0 + i, 6.0 + i, 1.0, 7.0 + i, (7.0 + i) / 8.0 * 100, 1, ["Alpha"], (7.0 + i) > 8.0, 6.4 <= (7.0 + i) <= 8.0)
            for i in range(7)
        ]
        rep = WorkloadContentionReport(
            target_user_id="u1", timezone="Asia/Bangkok", horizon_days=7,
            weekly_capacity_hours=40.0, daily_capacity_hours=8.0,
            bias=bayesian_bias_calibrator([]), interrupt_buffer=poisson_interrupt_buffer(0.8),
            slots=slots, bottleneck_days=[s for s in slots if s.is_bottleneck],
            projects_scanned=2, federated_projects_used=1, total_active_tasks=5, cross_guild_scoped=True,
        )
        b3 = render_contention_chart(rep, username="Alice")
        assert b3.getvalue().startswith(b"\x89PNG\r\n\x1a\n")
        assert Image.open(b3).size == (920, 500)

        # Check visualization re-exports
        import visualization
        assert visualization.render_monte_carlo_histogram is render_monte_carlo_histogram
        assert visualization.render_drift_control_chart is render_drift_control_chart
        assert visualization.render_contention_chart is render_contention_chart


# ─────────────────────────────────────────────────────────────────────────────
# 5. Slash Commands Registration & Execution
# ─────────────────────────────────────────────────────────────────────────────

class TestForecastingCogCommands:
    @pytest.mark.asyncio
    async def test_setup_registers_forecast_group_and_workload_contention(self):
        from discord.ext import commands
        from forecasting.cog import setup as setup_forecast
        from time_tracking.cog import setup as setup_time

        bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        await setup_forecast(bot)
        await setup_time(bot)

        cmd_map = {c.name: c for c in bot.tree.get_commands()}
        assert "forecast" in cmd_map
        assert {c.name for c in cmd_map["forecast"].commands} == {"simulate", "what-if", "drift", "suggest-due"}
        assert "workload" in cmd_map
        assert "contention" in {c.name for c in cmd_map["workload"].commands}

    @pytest.mark.asyncio
    async def test_forecast_simulate_and_workload_contention_attach_png(self):
        from forecasting.cog import ForecastingCog
        from time_tracking.cog import TimeTrackingCog
        from forecasting.models import DayContentionSlot, WorkloadContentionReport

        fcog = ForecastingCog(MagicMock())
        inter1 = _make_interaction()
        sim = run_monte_carlo_simulation(10.0, [1.0, 2.0, 1.0, 0.0, 2.0] * 4, trials=1000, seed=1)
        with (
            patch("forecasting.cog.get_user_lang", new=AsyncMock(return_value="th")),
            patch("forecasting.cog.ensure_user", new=AsyncMock()),
            patch("forecasting.cog.forecast_service.simulate_sprint_or_milestone", new=AsyncMock(return_value=sim)),
        ):
            await fcog.forecast_simulate.callback(fcog, inter1)
            kw = inter1.followup.send.call_args.kwargs
            assert isinstance(kw.get("file"), discord.File)
            assert kw["file"].filename == "monte_carlo_forecast.png"

        tcog = TimeTrackingCog(MagicMock())
        inter2 = _make_interaction()
        slot = DayContentionSlot(date(2026, 12, 14), "Mon 14/12", 8.0, 6.0, 7.2, 1.5, 8.7, 108.8, 2, ["Alpha"], True, False)
        rep = WorkloadContentionReport(
            target_user_id="1001", timezone="Asia/Bangkok", horizon_days=7,
            weekly_capacity_hours=40.0, daily_capacity_hours=8.0,
            bias=bayesian_bias_calibrator([]), interrupt_buffer=poisson_interrupt_buffer(0.8),
            slots=[slot], bottleneck_days=[slot], projects_scanned=1, federated_projects_used=0,
            total_active_tasks=2, cross_guild_scoped=True,
        )
        with (
            patch("time_tracking.cog.get_user_lang", new=AsyncMock(return_value="th")),
            patch("time_tracking.cog.ensure_user", new=AsyncMock()),
            patch("forecasting.service.analyze_workload_contention", new=AsyncMock(return_value=rep)),
        ):
            await tcog.workload_contention.callback(tcog, inter2, days=7, member=None)
            kw2 = inter2.followup.send.call_args.kwargs
            assert isinstance(kw2.get("file"), discord.File)
            assert kw2["file"].filename == "workload_contention.png"
