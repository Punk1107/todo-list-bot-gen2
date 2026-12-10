"""
tests/test_visualization_studio.py — Unit & Integration tests for Gen 6.0 Pillar 8:
Advanced Visualization Studio (Features 44–48) + Mathematical Engines (F99, F102, F107, F131).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from cpm_roadmap.cpm_engine import calculate_cpm_graph
from cpm_roadmap.models import CPMNode
from portal.graph_math import compute_brandes_betweenness
from visualization import (
    render_cpm_dag_png,
    render_eisenhower_matrix_png,
    render_kanban_swimlane_png,
    render_productivity_radar_png,
    render_workload_capacity_png,
)
from visualization import service as viz_service
from visualization.studio_math import (
    compute_littles_law_wip,
    compute_pareto_frontier,
    compute_workload_fairness,
    compute_wsjf_score,
    urgency_score_from_deadline,
)
from visualization.studio_renderers import RADAR_AXES

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def _assert_valid_png(buf, expected_size: tuple[int, int]) -> None:
    raw = buf.getvalue()
    assert raw.startswith(PNG_SIG), "Output buffer is not a valid PNG"
    buf.seek(0)
    with Image.open(buf) as im:
        assert im.format == "PNG"
        assert im.size == expected_size


# ── Mathematical Engines (F99, F131, F102, F107) ──────────────────────────────

class TestStudioMath:
    def test_wsjf_prioritizes_urgent_short_high_value(self):
        urgent_small = compute_wsjf_score(7, hours_until_due=-2.0, estimated_hours=1.0)
        slow_big = compute_wsjf_score(7, hours_until_due=240.0, estimated_hours=8.0)
        low_prio = compute_wsjf_score(1, hours_until_due=48.0, estimated_hours=2.0)
        assert urgent_small == pytest.approx(20.0)
        assert urgent_small > low_prio
        assert urgent_small > slow_big

    def test_urgency_score_from_deadline(self):
        now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        u_none, h_none = urgency_score_from_deadline(None, now=now)
        assert u_none == 20.0 and h_none is None

        u_over, h_over = urgency_score_from_deadline(now - timedelta(hours=3), now=now)
        assert u_over == 100.0 and h_over < 0

        u_12h, _ = urgency_score_from_deadline(now + timedelta(hours=12), now=now)
        u_72h, _ = urgency_score_from_deadline(now + timedelta(hours=72), now=now)
        u_30d, _ = urgency_score_from_deadline(now + timedelta(days=30), now=now)
        assert 100.0 > u_12h > u_72h > u_30d >= 10.0

    def test_pareto_frontier_excludes_dominated_points(self):
        points = {
            1: (10.0, 90.0),  # optimal: high urgency, high wsjf
            2: (5.0, 50.0),   # strictly dominated by #1
            3: (15.0, 40.0),  # optimal trade-off: highest wsjf
            4: (10.0, 90.0),  # tied with #1 -> also non-dominated
            5: (10.0, 80.0),  # dominated by #1 (same x, lower y)
        }
        frontier = compute_pareto_frontier(points)
        assert frontier == {1, 3, 4}
        assert compute_pareto_frontier({}) == set()

    def test_littles_law_wip(self):
        # 60 completed in 30d => lambda = 2.0/day; avg cycle = 48h => W = 2.0 days; L = 4.0
        res = compute_littles_law_wip(60, 48.0, window_days=30)
        assert res.throughput_per_day == pytest.approx(2.0)
        assert res.avg_cycle_days == pytest.approx(2.0)
        assert res.raw_wip == pytest.approx(4.0)
        assert res.recommended_wip == 4

        # Sparse history falls back to min_wip=2
        sparse = compute_littles_law_wip(0, 0.0)
        assert sparse.recommended_wip == 2

        # Extreme throughput clamps to max_wip=20
        heavy = compute_littles_law_wip(500, 120.0)
        assert heavy.recommended_wip == 20

    def test_workload_fairness_jain_and_gini(self):
        equal = compute_workload_fairness([0.8, 0.8, 0.8, 0.8])
        assert equal.jain_index == pytest.approx(1.0)
        assert equal.gini_coeff == pytest.approx(0.0)
        assert equal.balance_label == "Balanced"

        skewed = compute_workload_fairness([1.0, 0.0, 0.0, 0.0])
        assert skewed.jain_index == pytest.approx(0.25)
        assert skewed.gini_coeff == pytest.approx(0.75)
        assert skewed.balance_label == "Over-Concentrated"

        moderate = compute_workload_fairness([1.2, 0.9, 0.5, 0.4])
        assert 0.65 <= moderate.jain_index < 0.95
        assert moderate.gini_coeff > 0.15

        assert compute_workload_fairness([]).jain_index == 1.0
        assert compute_workload_fairness([0.5]).gini_coeff == 0.0


# ── Pillow Studio Renderers (Features 44–48) ──────────────────────────────────

class TestStudioRenderers:
    def test_feature44_eisenhower_matrix_png(self):
        now = datetime.now(timezone.utc)
        mk = lambda tid, title, p, h, est: SimpleNamespace(
            id=tid,
            title=title,
            priority=p,
            deadline=(now + timedelta(hours=h)) if h is not None else None,
            estimated_hours=est,
        )
        matrix = SimpleNamespace(
            q1_tasks=[mk(1, "Fix prod auth 500", 7, 4, 1.5), mk(2, "Patch DB pool", 6, -1, 2.0)],
            q2_tasks=[mk(3, "Refactor search index", 5, 160, 4.0)],
            q3_tasks=[mk(4, "Reply client ticket", 2, 8, 0.5)],
            q4_tasks=[mk(5, "Clean legacy docs", 1, None, 2.0)],
        )
        buf = render_eisenhower_matrix_png(matrix, scope_name="Core Platform", username="Alice")
        _assert_valid_png(buf, (960, 640))

        # Empty matrix renders gracefully
        empty_matrix = SimpleNamespace(q1_tasks=[], q2_tasks=[], q3_tasks=[], q4_tasks=[])
        _assert_valid_png(render_eisenhower_matrix_png(empty_matrix), (960, 640))

    def test_feature45_kanban_swimlane_png(self):
        columns = {
            "pending": [{"task_id": 10, "task": "Write API spec", "priority": 4, "is_overdue": False}],
            "in_progress": [
                {"task_id": 11, "task": "Build studio renderer", "priority": 6, "is_overdue": True},
                {"task_id": 12, "task": "Wire dashboard button", "priority": 5, "is_overdue": False},
            ],
            "blocked": [{"task_id": 13, "task": "Waiting DB review", "priority": 7, "is_overdue": True}],
            "completed": [{"task_id": 9, "task": "Setup CI workflow", "priority": 3, "is_overdue": False}],
        }
        littles = compute_littles_law_wip(45, 36.0)
        buf = render_kanban_swimlane_png("Gen 6 Studio", columns, wip_limit=5, littles_wip=littles)
        _assert_valid_png(buf, (1040, 620))

        # Empty columns render cleanly
        empty_cols = {k: [] for k in ("pending", "in_progress", "blocked", "completed")}
        _assert_valid_png(render_kanban_swimlane_png("Empty", empty_cols), (1040, 620))

    def test_feature46_productivity_radar_png(self):
        cur = {ax: 75.0 + i * 3.0 for i, ax in enumerate(RADAR_AXES)}
        prev = {ax: 55.0 + i * 2.0 for i, ax in enumerate(RADAR_AXES)}
        buf = render_productivity_radar_png("Sleepless", cur, prev)
        _assert_valid_png(buf, (920, 560))

        # Zero scores render cleanly
        zeros = {ax: 0.0 for ax in RADAR_AXES}
        _assert_valid_png(render_productivity_radar_png("NewUser", zeros, zeros), (920, 560))

    def test_feature47_cpm_dag_png_with_cpm_and_betweenness(self):
        nodes = {
            1: CPMNode(task_id=1, task_name="Design Schema", duration_hours=8.0, successors=[2, 3]),
            2: CPMNode(task_id=2, task_name="Build API", duration_hours=16.0, predecessors=[1], successors=[4]),
            3: CPMNode(task_id=3, task_name="Build UI", duration_hours=8.0, predecessors=[1], successors=[4]),
            4: CPMNode(task_id=4, task_name="Integration Hub", duration_hours=12.0, predecessors=[2, 3], successors=[5]),
            5: CPMNode(task_id=5, task_name="Deploy Prod", duration_hours=4.0, predecessors=[4]),
        }
        cpm = calculate_cpm_graph(nodes, project_id=1)
        node_ids = [str(tid) for tid in cpm.nodes]
        edges = [(str(u), str(v)) for u, nd in cpm.nodes.items() for v in nd.successors]
        bet = compute_brandes_betweenness(node_ids, edges)

        buf = render_cpm_dag_png("Apollo Launch", cpm, bet)
        _assert_valid_png(buf, (1040, 600))

        # Empty DAG renders gracefully
        empty_cpm = calculate_cpm_graph({}, project_id=1)
        _assert_valid_png(render_cpm_dag_png("Empty", empty_cpm, {}), (1040, 600))

    def test_feature48_workload_capacity_png(self):
        metrics = [
            SimpleNamespace(user_id="101", open_hours=45.0, weekly_capacity=40.0, active_tasks=7, is_overloaded=True, is_on_vacation=False),
            SimpleNamespace(user_id="102", open_hours=32.0, weekly_capacity=40.0, active_tasks=5, is_overloaded=False, is_on_vacation=False),
            SimpleNamespace(user_id="103", open_hours=12.0, weekly_capacity=40.0, active_tasks=2, is_overloaded=False, is_on_vacation=True),
        ]
        ratios = [m.open_hours / m.weekly_capacity for m in metrics]
        fairness = compute_workload_fairness(ratios)
        buf = render_workload_capacity_png(
            "Backend Squad",
            metrics,
            fairness,
            name_map={"101": "Alice", "102": "Bob", "103": "Charlie"},
        )
        _assert_valid_png(buf, (960, 560))

        # Empty metrics list
        _assert_valid_png(
            render_workload_capacity_png("Empty", [], compute_workload_fairness([])),
            (960, 560),
        )


# ── Service Layer (Async DB Mocking) ──────────────────────────────────────────

class TestVisualizationStudioService:
    @pytest.mark.asyncio
    async def test_compute_6axis_radar_comparison_bounds(self):
        fetchone_side_effects = [
            # Current 30d: comp, focus, collab
            {"total_done": 18, "active_days": 14, "on_time_cnt": 15},
            {"secs": 36000},
            {"kudos_cnt": 4, "shared_done": 5},
            # Previous 30d: comp, focus, collab
            {"total_done": 9, "active_days": 8, "on_time_cnt": 6},
            {"secs": 18000},
            {"kudos_cnt": 1, "shared_done": 2},
        ]
        fetchall_side_effects = [
            [{"estimated_hours": 4.0, "actual_hours": 3.5}, {"estimated_hours": 2.0, "actual_hours": 2.2}],
            [],
        ]
        with (
            patch.object(viz_service.db, "fetchone", AsyncMock(side_effect=fetchone_side_effects)),
            patch.object(viz_service.db, "fetchall", AsyncMock(side_effect=fetchall_side_effects)),
        ):
            cur, prev = await viz_service.compute_6axis_radar_comparison("999")

        assert set(cur.keys()) == set(RADAR_AXES)
        assert set(prev.keys()) == set(RADAR_AXES)
        for ax in RADAR_AXES:
            assert 0.0 <= cur[ax] <= 100.0
            assert 0.0 <= prev[ax] <= 100.0
        assert cur["Completion Speed"] > prev["Completion Speed"]
        assert cur["Deep Focus"] > prev["Deep Focus"]
        assert prev["Estimation Accuracy"] == 50.0  # neutral fallback when no est rows

    @pytest.mark.asyncio
    async def test_get_project_kanban_snapshot_data(self):
        now = datetime.now(timezone.utc)
        proj_row = {"project_id": 42, "name": "Rocket", "wip_limit": 4}
        task_rows = [
            {"task_id": 1, "task": "Pending item", "priority": 3, "status": "Pending", "deadline": None, "created_at": now - timedelta(days=2), "completed_at": None},
            {"task_id": 2, "task": "Active item", "priority": 6, "status": "In Progress", "deadline": now - timedelta(hours=2), "created_at": now - timedelta(days=3), "completed_at": None},
            {"task_id": 3, "task": "Blocked item", "priority": 5, "status": "Blocked", "deadline": None, "created_at": now - timedelta(days=4), "completed_at": None},
            {"task_id": 4, "task": "Done item", "priority": 4, "status": "Completed", "deadline": None, "created_at": now - timedelta(days=3), "completed_at": now - timedelta(days=1)},
        ]
        with (
            patch.object(viz_service.db, "fetchone", AsyncMock(return_value=proj_row)),
            patch.object(viz_service.db, "fetchall", AsyncMock(return_value=task_rows)),
        ):
            snap = await viz_service.get_project_kanban_snapshot_data(42)

        assert snap["project_name"] == "Rocket"
        assert snap["wip_limit"] == 4
        assert len(snap["columns"]["pending"]) == 1
        assert len(snap["columns"]["in_progress"]) == 1
        assert snap["columns"]["in_progress"][0]["is_overdue"] is True
        assert len(snap["columns"]["blocked"]) == 1
        assert len(snap["columns"]["completed"]) == 1
        assert snap["littles_wip"].recommended_wip >= 2
        # End-to-end render of snapshot
        buf = render_kanban_swimlane_png(
            snap["project_name"],
            snap["columns"],
            wip_limit=snap["wip_limit"],
            littles_wip=snap["littles_wip"],
        )
        _assert_valid_png(buf, (1040, 620))
