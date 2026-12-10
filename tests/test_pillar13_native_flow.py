"""
tests/test_pillar13_native_flow.py — Comprehensive tests for Gen 6.0 Pillar 13:
Native DAG Workflow Automation Studio (Features 73–98 + 24/7 Autonomous Runtime).
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from core.database import MIGRATIONS, SCHEMA_VERSION, _KNOWN_TABLES, _split_sql_statements
from native_flow import (
    blueprints,
    daemon,
    engine as nf_engine,
    event_bus,
    math_nodes,
    renderer,
    sandbox,
    store as nf_store,
    validator as nf_validator,
)
from native_flow.models import CapabilityManifest, EdgeDef, NodeDef, WorkflowDef


# ── Schema v61 Integrity ──────────────────────────────────────────────────────

def test_schema_v61_migration_and_known_tables():
    assert SCHEMA_VERSION >= 61
    expected = {
        "native_workflows", "workflow_versions", "workflow_runs", "workflow_suspended_runs",
        "workflow_dlq", "workflow_static_data", "workflow_trigger_panels",
        "workflow_exec_queue", "workflow_pin_fixtures", "workflow_signals",
    }
    assert not (expected - _KNOWN_TABLES)
    versions = {v: s for v, s in MIGRATIONS}
    assert 61 in versions
    joined = "\n".join(_split_sql_statements(versions[61]))
    for tbl in expected:
        assert tbl in joined


# ── Feature 77: Strict AST Expression Sandbox ─────────────────────────────────

class TestFeature77AstSandbox:
    def test_evaluates_n8n_style_expressions_and_builtins(self):
        now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
        val = sandbox.evaluate_expression(
            "$json.priority * 2 + $node['Fetch'].count + clamp($vars.bonus, 0, 5)",
            item={"priority": 6},
            nodes={"Fetch": [{"id": 1}, {"id": 2}]},
            variables={"bonus": 99},
            now_utc=now,
        )
        assert val == 19.0

        rendered = sandbox.render_sandbox_value(
            "Task {{ upper($json.tag) }} due {{ $now.add_days(3)[:10] }}",
            item={"tag": "hotfix"},
            now_utc=now,
        )
        assert rendered == "Task HOTFIX due 2026-12-13"

    def test_blocks_dunder_eval_and_oversized_ast(self):
        for evil in (
            "().__class__.__bases__",
            "eval('1+1')",
            "__import__('os')",
            "$json._secret",
        ):
            with pytest.raises(sandbox.SandboxSecurityError):
                sandbox.evaluate_expression(evil, item={"_secret": "x"})

        huge = " + ".join(["1"] * 220)
        with pytest.raises(sandbox.SandboxSecurityError):
            sandbox.evaluate_expression(huge)


# ── Features 85 & 97: Static DAG Validator & Zero-Trust Capability Manifest ───

class TestFeature85And97ValidatorAndManifest:
    def test_detects_cycles_with_kahn_and_tarjan_and_orphans(self):
        wf_cycle = WorkflowDef(
            workflow_id=1, guild_id="g1", owner_id="u1", name="Cyclic",
            nodes=[
                NodeDef(id="a", kind="trigger_manual", name="A"),
                NodeDef(id="b", kind="set", name="B"),
                NodeDef(id="c", kind="set", name="C"),
                NodeDef(id="orphan", kind="set", name="Orphan"),
            ],
            edges=[
                EdgeDef("a", "b"),
                EdgeDef("b", "c"),
                EdgeDef("c", "b"),
            ],
        )
        rep = nf_validator.validate_workflow(wf_cycle)
        assert rep.valid is False
        assert len(rep.cycles) == 1
        assert set(rep.cycles[0]) == {"b", "c"}
        assert "orphan" in rep.orphan_nodes

    def test_manifest_blocks_unauthorized_channel_and_role_mutation(self):
        wf = WorkflowDef(
            workflow_id=2, guild_id="g1", owner_id="u1", name="Restricted",
            nodes=[
                NodeDef(id="t", kind="trigger_manual", name="Start"),
                NodeDef(id="d", kind="action_discord", name="Post", config={"op": "send_embed", "channel_id": "99999"}),
            ],
            edges=[EdgeDef("t", "d")],
            manifest=CapabilityManifest(allowed_channels=["11111"]),
        )
        rep = nf_validator.validate_workflow(wf)
        assert rep.valid is False
        assert any("Manifest violation" in e for e in rep.errors)

        with pytest.raises(PermissionError):
            nf_validator.check_runtime_manifest(CapabilityManifest(allow_role_mutations=False), role_id="55", is_role_mutation=True)


# ── Features 84, 88, 90, 92, 94: Pure-Python Math, Flow-Control & Utilities ───

class TestMathFlowControlAndUtilities:
    def test_bloom_filter_token_bucket_and_debounce(self):
        bf = math_nodes.BloomFilterDeduplicator(num_bits=1024, num_hashes=4)
        assert bf.seen_or_add("evt-1") is False
        assert bf.seen_or_add("evt-1") is True

        tb = math_nodes.TokenBucketLimiter()
        assert tb.allow("k1", capacity=2, refill_per_sec=0.5, now=100.0) is True
        assert tb.allow("k1", capacity=2, refill_per_sec=0.5, now=100.0) is True
        assert tb.allow("k1", capacity=2, refill_per_sec=0.5, now=100.0) is False
        assert tb.allow("k1", capacity=2, refill_per_sec=0.5, now=103.0) is True

        db_c = math_nodes.DebounceCoalescer()
        ok1, _ = db_c.check("task:42", window_sec=20.0, now=10.0)
        ok2, sup2 = db_c.check("task:42", window_sec=20.0, now=15.0)
        ok3, sup3 = db_c.check("task:42", window_sec=20.0, now=35.0)
        assert ok1 is True and ok2 is False and sup2 == 1 and ok3 is True and sup3 == 1

    def test_hungarian_assign_finds_exact_minimum_cost(self):
        cost = [
            [9.0, 2.0, 7.0],
            [6.0, 4.0, 3.0],
            [5.0, 8.0, 1.0],
        ]
        pairs, total = math_nodes.hungarian_assign(cost)
        # Optimal: (0,1)=2 + (1,0)=6 + (2,2)=1 -> 9.0
        assert total == 9.0
        assert pairs == [(0, 1), (1, 0), (2, 2)]

    def test_code_free_utility_suite(self):
        items = [
            {"id": 1, "text": "BUG-101 Crash", "priority": 4},
            {"id": 2, "text": "BUG-202 Lock", "priority": 7},
            {"id": 2, "text": "BUG-202 Lock", "priority": 7},
        ]
        deduped = math_nodes.run_utility_op("deduplicate", items, {"by": "id"})
        assert len(deduped) == 2
        top1 = math_nodes.run_utility_op("top_k", deduped, {"by": "priority", "k": 1, "desc": True})
        assert top1[0]["id"] == 2
        ext = math_nodes.run_utility_op("regex_extract", top1, {"field": "text", "pattern": r"BUG-(\d+)", "out_field": "num"})
        assert ext[0]["num"] == ["202"]
        md = math_nodes.run_utility_op("serialize_markdown", deduped, {"columns": ["id", "priority"]})
        assert "| id | priority |" in md[0]["markdown"]
        ics = math_nodes.run_utility_op("serialize_ics", deduped, {})
        assert "BEGIN:VCALENDAR" in ics[0]["ics"]
        signed = math_nodes.run_utility_op("sha256_hmac", [{"payload": "hello"}], {"secret": "k"})
        assert len(signed[0]["digest"]) == 64


# ── Features 75, 76, 81, 82, 93, 94, 96: Full DAG Engine, Saga, Parallel & Pin ──

class TestDagExecutionSagaParallelAndAssertions:
    @pytest.mark.asyncio
    async def test_branching_transform_math_and_regression_assertions(self):
        wf = WorkflowDef(
            workflow_id=10, guild_id="g1", owner_id="u1", name="Triage Pipeline",
            nodes=[
                NodeDef("t", "trigger_manual", "Start"),
                NodeDef("f", "if", "High Prio?", {"field": "priority", "op": "gte", "value": 5}),
                NodeDef("s", "set", "Enrich", {"fields": {"score": "{{ $json.priority * 10 }}"}}),
                NodeDef("agg", "aggregate", "Sum Score", {"op": "sum", "field": "score", "out_field": "total_score"}),
            ],
            edges=[
                EdgeDef("t", "f"),
                EdgeDef("f", "s", source_port="true"),
                EdgeDef("s", "agg"),
            ],
        )
        res = await nf_engine.execute_workflow(
            wf,
            items=[{"priority": 6}, {"priority": 2}, {"priority": 7}],
            dry_run=True,
            persist_run=False,
            assertions=[{"expr": "$json.total_score == 130"}],
        )
        assert res.status == "dry_run"
        assert res.final_items[0]["total_score"] == 130.0
        assert res.assertion_results[0]["passed"] is True

    @pytest.mark.asyncio
    async def test_saga_compensating_rollback_on_downstream_failure(self):
        wf = WorkflowDef(
            workflow_id=11, guild_id="g1", owner_id="u1", name="Saga Rollback",
            nodes=[
                NodeDef("t", "trigger_manual", "Start"),
                NodeDef("fsm1", "fsm_transition", "Step1", {"state_key": "st", "initial": "idle", "to": "provisioning", "transitions": {"idle": ["provisioning"]}}),
                NodeDef("fsm_bad", "fsm_transition", "Step2 Fail", {"state_key": "st", "to": "invalid_state", "transitions": {"provisioning": ["live"]}}),
            ],
            edges=[EdgeDef("t", "fsm1"), EdgeDef("fsm1", "fsm_bad")],
        )
        res = await nf_engine.execute_workflow(wf, items=[{}], dry_run=True, persist_run=False)
        assert res.status == "compensated"
        assert "fsm1" in res.compensated_nodes

    @pytest.mark.asyncio
    async def test_continue_on_fail_routes_to_error_port_and_parallel_quorum(self):
        wf = WorkflowDef(
            workflow_id=12, guild_id="g1", owner_id="u1", name="Error & Quorum",
            nodes=[
                NodeDef("t", "trigger_manual", "Start"),
                NodeDef("bad", "utility", "Bad Op", {"op": "nonexistent_op"}, continue_on_fail=True),
                NodeDef("err_h", "set", "Handle Error", {"fields": {"recovered": True}}),
                NodeDef("par", "parallel", "Quorum 2/3", {
                    "mode": "quorum", "quorum_n": 2,
                    "branches": [{"name": "lead1", "value": True}, {"name": "lead2", "value": True}, {"name": "lead3", "value": False}],
                }),
            ],
            edges=[
                EdgeDef("t", "bad"),
                EdgeDef("bad", "err_h", source_port="error"),
                EdgeDef("err_h", "par"),
            ],
        )
        res = await nf_engine.execute_workflow(wf, items=[{}], dry_run=True, persist_run=False)
        assert res.status == "dry_run"
        assert res.final_items[0]["quorum_met"] is True
        assert res.final_items[0]["approvals"] == 2

    @pytest.mark.asyncio
    async def test_causal_loop_hop_guard_blocks_above_4(self):
        wf = WorkflowDef(workflow_id=13, guild_id="g1", owner_id="u1", name="Loop", nodes=[NodeDef("t", "trigger_manual", "T")])
        res = await nf_engine.execute_workflow(wf, hop_count=5, dry_run=True, persist_run=False)
        assert res.status == "failed"
        assert "Causal loop protection" in (res.error_message or "")


# ── Features 73, 86, 87, 98 & 24/7 Daemon: Blueprints, NL Synth, Renderers & Self-Heal ──

class TestBlueprintsSynthesizerRendererAndDaemon:
    def test_all_12_blueprints_pass_dag_validator_and_export_import(self):
        assert len(blueprints.BUILT_IN_BLUEPRINTS) >= 12
        for bp in blueprints.BUILT_IN_BLUEPRINTS:
            wf = WorkflowDef(
                workflow_id=1, guild_id="g1", owner_id="u1", name=bp.name,
                nodes=[NodeDef.from_dict(n) for n in bp.nodes],
                edges=[EdgeDef.from_dict(e) for e in bp.edges],
            )
            rep = nf_validator.validate_workflow(wf)
            assert rep.valid is True, f"Blueprint {bp.key} invalid: {rep.errors}"

        sample = WorkflowDef(
            workflow_id=7, guild_id="g1", owner_id="u1", name="ExportMe",
            nodes=[
                NodeDef("t", "trigger_event", "T", {"event": "task.created"}),
                NodeDef("a", "action_discord", "A", {"op": "send_embed", "channel_id": "123456"}),
            ],
            edges=[EdgeDef("t", "a")],
        )
        exported = blueprints.export_workflow_json(sample)
        assert "123456" not in exported
        assert "__REMAP_CHANNEL_ID__" in exported
        imported = blueprints.parse_imported_flow_json(exported, guild_id="g2", owner_id="u2", channel_remap="999888")
        assert imported.nodes[1].config["channel_id"] == "999888"

    def test_deterministic_thai_english_nl_to_dag_synthesizer(self):
        wf = blueprints.synthesize_dag_from_text(
            "เมื่อ task:p7 -> ถ้า overdue > 2h -> แจ้ง #ops + รอ approve @Lead -> assign hungarian",
            guild_id="g1", owner_id="u1",
        )
        kinds = [n.kind for n in wf.nodes]
        assert "trigger_event" in kinds
        assert "if" in kinds
        assert "approval" in kinds
        assert "math_hungarian" in kinds
        assert nf_validator.validate_workflow(wf).valid is True

    def test_pillow_dag_png_and_portal_svg_html_renderers(self):
        wf = blueprints.synthesize_dag_from_text("when task:p6 -> if overdue > 1h -> notify #ops", guild_id="g1", owner_id="u1")
        wf.workflow_id = 42
        png = renderer.render_workflow_dag_png(wf)
        assert png.getvalue()[:8] == b"\x89PNG\r\n\x1a\n"

        html_doc = renderer.render_portal_flow_html(wf)
        assert "<svg" in html_doc and "Node Inspector" in html_doc and "cdn" not in html_doc.lower()

    def test_structural_version_diff(self):
        d1 = {"nodes": [{"id": "t", "kind": "trigger_manual", "name": "T"}], "edges": []}
        d2 = {
            "nodes": [
                {"id": "t", "kind": "trigger_manual", "name": "T"},
                {"id": "a", "kind": "set", "name": "A"},
            ],
            "edges": [{"source": "t", "source_port": "main", "target": "a"}],
        }
        diff = nf_store.compute_dag_diff(d1, d2)
        assert diff["added_nodes"] == ["a"]
        assert diff["added_edges"] == ["t:main->a"]

    @pytest.mark.asyncio
    async def test_24_7_self_healing_watchdog_heals_half_open_circuit(self):
        wf = WorkflowDef(
            workflow_id=99, guild_id="g1", owner_id="u1", name="AutoHeal",
            status="circuit_open",
            nodes=[NodeDef("t", "trigger_manual", "Start"), NodeDef("s", "set", "Ok", {"fields": {"ok": True}})],
            edges=[EdgeDef("t", "s")],
        )
        with (
            patch.object(daemon.db, "afetchall", new=AsyncMock(return_value=[])),
            patch.object(nf_store, "list_half_open_candidates", new=AsyncMock(return_value=[wf])),
            patch.object(nf_store, "set_workflow_status", new=AsyncMock(return_value=wf)) as mock_set,
            patch.object(nf_store, "list_pending_dlq", new=AsyncMock(return_value=[])),
        ):
            stats = await daemon.run_self_healing_watchdog_tick(None)
        assert stats["circuits_healed"] == 1
        mock_set.assert_awaited_once_with(99, "active")

    @pytest.mark.asyncio
    async def test_event_bus_signal_fanout_respects_hop_limit(self):
        blocked = await event_bus.emit_signal(None, guild_id="g1", topic="release.ready", payload={}, hop_count=5)
        assert blocked == 0
