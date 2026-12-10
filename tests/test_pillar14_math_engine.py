"""
tests/test_pillar14_math_engine.py — Comprehensive Mathematical Proof & Integration Tests
for Gen 6.0 Pillar 14: Applied Mathematical, Statistical, Graph & Operations Research Engine
(Features 99–136, 100% Pure Python).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from itertools import product
from unittest.mock import AsyncMock, patch

import pytest

from core.database import MIGRATIONS, SCHEMA_VERSION, _KNOWN_TABLES, _split_sql_statements
import math_engine
from math_engine import (
    MATH_ENGINE_CATALOG,
    ConsistentHashRing,
    ParetoCandidate,
    SchedulableJob,
    autonomous,
    detect_stale_wiki_docs,
    ebbinghaus_retention,
    elo_update,
    erlang_c_wip_optimizer,
    fractional_capacity_allocate,
    kaplan_meier_survival,
    knapsack_01_schedule,
    ks_and_wasserstein_drift,
    moore_hodgson_schedule,
    pareto_frontier_4d,
    pert_critical_path_probability,
    shannon_context_entropy,
    sigmoid_anti_inflation_reward,
    simulated_annealing_weekplan,
    skill_affinity_cost_matrix,
    spearman_rank_significance,
    weibull_hazard_risk,
    wsjf_exponential_decay_score,
)


# ── Schema v62 & Unified 38-Engine Facade ─────────────────────────────────────

def test_schema_v62_and_38_engine_catalog():
    assert SCHEMA_VERSION >= 62
    for tbl in ("math_calibration_snapshots", "math_hazard_alerts"):
        assert tbl in _KNOWN_TABLES
    versions = {v: s for v, s in MIGRATIONS}
    assert 62 in versions
    joined = "\n".join(_split_sql_statements(versions[62]))
    assert "math_calibration_snapshots" in joined and "math_hazard_alerts" in joined

    assert len(MATH_ENGINE_CATALOG) == 38
    assert {e.feature_id for e in MATH_ENGINE_CATALOG} == set(range(99, 137))
    # Verify unified namespace re-exports key cross-pillar engines
    for sym in (
        "bayesian_bias_calibrator", "holt_winters_smooth", "kalman_track_velocity",
        "solve_absorbing_markov", "compute_brier_score", "compute_shapley_shares",
        "compute_pagerank", "compute_brandes_betweenness", "compute_louvain_communities",
        "hungarian_assign", "P2QuantileEstimator", "CountMinSketch", "AIMDController",
    ):
        assert hasattr(math_engine, sym)


# ── Feature 99: Exponential-Decay WSJF ────────────────────────────────────────

def test_f99_wsjf_exponential_decay_favors_short_urgent_blockers():
    s_urgent, _, m_urgent = wsjf_exponential_decay_score(
        business_value=80, time_criticality=90, risk_blocker_weight=75,
        calibrated_hours=1.0, hours_until_due=2.0,
    )
    s_far, _, m_far = wsjf_exponential_decay_score(
        business_value=80, time_criticality=90, risk_blocker_weight=75,
        calibrated_hours=1.0, hours_until_due=120.0,
    )
    s_long, _, _ = wsjf_exponential_decay_score(
        business_value=80, time_criticality=90, risk_blocker_weight=75,
        calibrated_hours=8.0, hours_until_due=2.0,
    )
    assert m_urgent > m_far
    assert s_urgent > s_far
    assert s_urgent > s_long * 7.0


# ── Feature 100: 0-1 Knapsack DP & Moore–Hodgson Optimal Scheduler ────────────

def test_f100_knapsack_matches_exact_brute_force_and_moore_hodgson_minimizes_tardy():
    jobs = [
        SchedulableJob(1, "Quick high value", value=60.0, duration_hours=1.0, deadline_hours=2.0),
        SchedulableJob(2, "Giant trap", value=85.0, duration_hours=4.0, deadline_hours=4.0),
        SchedulableJob(3, "Medium A", value=55.0, duration_hours=1.5, deadline_hours=3.0),
        SchedulableJob(4, "Medium B", value=50.0, duration_hours=1.5, deadline_hours=5.0),
    ]
    cap = 4.0
    knap = knapsack_01_schedule(jobs, capacity_hours=cap, slot_minutes=15)

    # Verify exact optimality against exhaustive 2^n brute force
    best_bf = 0.0
    for bits in product((0, 1), repeat=len(jobs)):
        tot_h = sum(j.duration_hours for j, b in zip(jobs, bits) if b)
        tot_v = sum(j.value for j, b in zip(jobs, bits) if b)
        if tot_h <= cap + 1e-9:
            best_bf = max(best_bf, tot_v)
    assert abs(knap.total_value - best_bf) < 1e-6  # Selects 1+3+4 = 165.0 instead of greedy 85.0!

    # Moore-Hodgson: jobs 1(1h,d=2), 3(1.5h,d=3), 4(1.5h,d=5) all finish by t=4 <= 5; only 2(4h,d=4) evicted!
    mh = moore_hodgson_schedule(jobs)
    assert mh.tardy_count == 1
    assert mh.tardy[0].task_id == 2
    assert len(mh.on_time) == 3


# ── Feature 101: PERT 3-Point Probabilistic Critical Path (math.erf) ──────────

def test_f101_pert_critical_path_erf_exact_symmetry():
    cp = [(4.0, 6.0, 14.0), (2.0, 4.0, 6.0)]  # mu = 7 + 4 = 11.0
    at_mean = pert_critical_path_probability(cp, deadline_hours=11.0)
    assert abs(at_mean.mean_hours - 11.0) < 1e-6
    assert abs(at_mean.on_time_probability - 0.5) < 1e-4

    generous = pert_critical_path_probability(cp, deadline_hours=16.0)
    tight = pert_critical_path_probability(cp, deadline_hours=7.0)
    assert generous.on_time_probability > 0.95
    assert tight.on_time_probability < 0.05


# ── Feature 102: Little's Law & Erlang-C Queueing Theory ──────────────────────

def test_f102_erlang_c_and_littles_law():
    rep = erlang_c_wip_optimizer(
        arrival_rate_per_day=4.0,
        service_rate_per_member_day=1.5,
        team_size=4,
        target_cycle_days=2.5,
    )
    assert rep.littles_optimal_wip == 10  # ceil(4.0 * 2.5)
    assert 0.0 < rep.erlang_c_wait_prob < 1.0
    assert rep.status == "HEALTHY"

    sat = erlang_c_wip_optimizer(arrival_rate_per_day=10.0, service_rate_per_member_day=2.0, team_size=3)
    assert sat.status == "SATURATED"
    assert sat.erlang_c_wait_prob == 1.0


# ── Feature 106: Normalized Shannon Entropy ───────────────────────────────────

def test_f106_shannon_entropy_bounds():
    deep = shannon_context_entropy({"Backend": 20})
    assert deep.normalized_entropy == 0.0 and deep.grade == "DEEP_FOCUS"

    frag = shannon_context_entropy({"A": 10, "B": 10, "C": 10, "D": 10})
    assert abs(frag.normalized_entropy - 1.0) < 1e-4 and frag.grade == "FRAGMENTED"


# ── Feature 114, 115, 122, 129, 134: Elo, Ebbinghaus, Survival, Spearman, KS/W1 ─

def test_f114_f115_f122_f129_f134_statistical_engines():
    # F114 Elo & Sigmoid Anti-Inflation
    ra, rb, ea = elo_update(1500, 1500, 1.0, k_factor=32)
    assert ea == 0.5 and ra == 1516.0 and rb == 1484.0
    r_fresh = sigmoid_anti_inflation_reward(20, priority=6, hours=2.0, completed_today=1)
    r_spam = sigmoid_anti_inflation_reward(20, priority=6, hours=2.0, completed_today=25)
    assert r_fresh > r_spam * 5.0

    # F115 Ebbinghaus Wiki Freshness Radar
    assert ebbinghaus_retention(0.0, 30.0) == 1.0
    stale = detect_stale_wiki_docs([
        {"slug": "fresh", "age_days": 5, "stability_days": 45},
        {"slug": "ancient", "age_days": 90, "stability_days": 45},
    ])
    assert len(stale) == 1 and stale[0]["slug"] == "ancient"

    # F122 Kaplan-Meier & Weibull Hazard
    obs = [(12.0, True), (24.0, True), (36.0, False), (48.0, True), (72.0, False), (96.0, True)]
    surv = kaplan_meier_survival(obs)
    assert len(surv.curve) == 4
    # Monotonically non-increasing survival curve
    probs = [pt.survival_prob for pt in surv.curve]
    assert all(probs[i] >= probs[i + 1] for i in range(len(probs) - 1))
    h_inst, r48 = weibull_hazard_risk(40.0, horizon_hours=48.0, beta=surv.weibull_shape_beta, eta=surv.weibull_scale_eta)
    assert h_inst > 0.0 and 0.0 < r48 < 1.0

    # F129 Spearman Rank Correlation + t-statistic
    sp = spearman_rank_significance([1, 2, 3, 4, 5, 6, 7, 8], [2, 3, 5, 6, 8, 9, 11, 14])
    assert sp.rho == 1.0 and sp.is_significant is True and sp.direction == "POSITIVE"

    # F134 KS & Wasserstein-1 Drift
    no_drift = ks_and_wasserstein_drift([1, 2, 3, 4, 5, 6], [1.1, 2.0, 3.1, 4.0, 5.1, 6.0])
    big_drift = ks_and_wasserstein_drift([1, 2, 3, 4, 5, 6], [20, 22, 24, 26, 28, 30])
    assert no_drift.drift_detected is False
    assert big_drift.drift_detected is True and big_drift.wasserstein_1d > 15.0


# ── Feature 125, 131, 132, 135: Simulated Annealing, 4D Pareto, Hash Ring, LP ──

def test_f125_f131_f132_f135_combinatorial_and_distributed():
    # F125 Simulated Annealing Weekplan lowers or preserves energy cleanly
    jobs = [
        SchedulableJob(i, f"Task {i}", value=50.0 + i * 5, duration_hours=2.5, deadline_hours=24.0 * ((i % 3) + 1), category_key=f"c{i % 3}", priority=(i % 7) + 1)
        for i in range(1, 13)
    ]
    plan = simulated_annealing_weekplan(jobs, num_days=5, daily_cap_hours=6.0, iterations=350)
    assert plan.final_energy <= plan.initial_energy
    assert sum(len(d) for d in plan.days) == 12

    # F131 4D Pareto Frontier (NSGA-II Layer 0)
    cands = [
        ParetoCandidate(1, "Dominated", impact=50, effort=5, blocker_relief=1, urgency=40),
        ParetoCandidate(2, "StrictWinner", impact=90, effort=2, blocker_relief=4, urgency=90),
        ParetoCandidate(3, "QuickTiny", impact=30, effort=0.5, blocker_relief=0, urgency=20),  # Best effort -> non-dominated!
    ]
    front = pareto_frontier_4d(cands)
    front_ids = {c.item_id for c in front}
    assert front_ids == {2, 3}

    # F132 Consistent Hash Ring minimal remapping on node addition
    ring = ConsistentHashRing(["w0", "w1", "w2"], replicas=64)
    keys = [f"guild-{i}" for i in range(300)]
    before = {k: ring.get_node(k) for k in keys}
    ring.add_node("w3")
    after = {k: ring.get_node(k) for k in keys}
    moved = sum(1 for k in keys if before[k] != after[k])
    assert 0.10 < (moved / len(keys)) < 0.45  # ~25% theoretical optimal

    # F135 Fractional Capacity Allocator & Skill Affinity Matrix
    alloc = fractional_capacity_allocate([{"id": 1, "value": 100, "hours": 4}, {"id": 2, "value": 60, "hours": 6}], total_hours=7.0)
    assert alloc[0]["allocated_hours"] == 4.0 and alloc[1]["allocated_hours"] == 3.0
    cmat = skill_affinity_cost_matrix(
        [{"tags": "backend,sql", "estimated_hours": 2.0}],
        [{"skills": ["backend", "sql"], "load_hours": 10, "capacity_hours": 40}, {"skills": ["design"], "load_hours": 35, "capacity_hours": 40}],
    )
    assert cmat[0][0] < cmat[0][1]


# ── Bonus Feature 133: 24/7 Self-Calibrating & Survival Watchdog ──────────────

@pytest.mark.asyncio
async def test_f133_autonomous_self_calibration_and_zombie_hazard_scan():
    with (
        patch.object(autonomous.db, "afetchall", new=AsyncMock(return_value=[
            {"predicted_prob": 0.9, "actual_outcome": 0},
            {"predicted_prob": 0.85, "actual_outcome": 0},
            {"predicted_prob": 0.1, "actual_outcome": 1},
        ])),
        patch.object(autonomous.db, "aexecute", new=AsyncMock()) as mock_ins,
    ):
        res = await autonomous.run_self_calibration_cycle()
    assert res["sample_size"] == 3
    assert res["brier_score"] > 0.25
    assert res["variance_scale"] == 1.25  # Auto-widened uncertainty band!
    mock_ins.assert_awaited_once()

    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    fake_rows = [
        {"task_id": 1, "task": "Done fast", "guild_id": "g1", "project_id": 1, "owner_id": "u1", "priority": 4, "status": "Completed", "created_at": now - timedelta(hours=30), "completed_at": now - timedelta(hours=10)},
        {"task_id": 2, "task": "Done fast 2", "guild_id": "g1", "project_id": 1, "owner_id": "u1", "priority": 4, "status": "Completed", "created_at": now - timedelta(hours=40), "completed_at": now - timedelta(hours=15)},
        {"task_id": 99, "task": "Zombie task", "guild_id": "g1", "project_id": 1, "owner_id": "u1", "priority": 6, "status": "Blocked", "created_at": now - timedelta(hours=120), "completed_at": None},
    ]
    with (
        patch.object(autonomous.db, "afetchall", new=AsyncMock(return_value=fake_rows)),
        patch.object(autonomous.db, "afetchone", new=AsyncMock(return_value={"alert_id": 1})),
        patch("native_flow.event_bus.emit_internal_event", new=AsyncMock(return_value=1)) as mock_emit,
    ):
        emitted = await autonomous.run_zombie_hazard_scan(None, hazard_threshold=0.50, now_utc=now)
    assert emitted == 1
    mock_emit.assert_awaited_once()
