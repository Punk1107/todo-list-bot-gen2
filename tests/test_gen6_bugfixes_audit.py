"""Regression test suite for the Full-Codebase Gen 6.0 Bug Audit (26 bug groups)."""
from __future__ import annotations

from datetime import datetime, timezone
import inspect
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import zipfile

import discord
import pytest


# ── 1. Math Engine (Pillar 14) ─────────────────────────────────────────────────

class TestMathEngineAuditFixes:
    def test_solve_general_absorbing_markov_exact(self):
        from math_engine.statistics import solve_general_absorbing_markov

        q_mat = [[0.5, 0.3], [0.0, 0.4]]
        r_mat = [[0.1, 0.1], [0.5, 0.1]]
        res = solve_general_absorbing_markov(q_mat, r_mat)
        assert res.singular is False
        assert len(res.expected_steps) == 2
        assert len(res.completion_probs) == 2
        assert abs(res.expected_steps[1] - (1.0 / 0.6)) < 1e-4
        assert abs(res.completion_probs[1] - (0.5 / 0.6)) < 1e-4
        assert abs(res.expected_steps[0] - 3.0) < 1e-4

    def test_math_service_uses_real_schema_columns_and_exists(self):
        from math_engine import service as math_svc

        src = inspect.getsource(math_svc)
        assert "predecessor_id" not in src
        assert "successor_id" not in src
        assert "blocked_by_task_id" in src
        assert "source_doc_id" in src
        assert "target_doc_id" in src
        assert "EXISTS (" in src

    @pytest.mark.asyncio
    async def test_optimize_score_blocks_cross_guild_idor(self):
        from math_engine.cog import MathEngineCog

        cog = object.__new__(MathEngineCog)
        cog.bot = MagicMock()
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=42, guild_permissions=SimpleNamespace(administrator=False))
        inter.guild = MagicMock(id=200)
        inter.guild_id = 200
        inter.response = MagicMock(defer=AsyncMock(), send_message=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())

        with (
            patch("math_engine.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("math_engine.cog.ensure_user", new=AsyncMock()),
            patch("math_engine.cog.verify_project_access", new=AsyncMock(side_effect=PermissionError("denied"))),
            patch("math_engine.cog.math_service.compute_wsjf_rankings", new=AsyncMock()) as mock_wsjf,
        ):
            await cog.opt_score.callback(cog, inter, project_id=999)
            mock_wsjf.assert_not_awaited()
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True


# ── 2. NativeFlow & Portal (Pillar 13 & Pillar 4) ──────────────────────────────

class TestNativeFlowAndPortalAuditFixes:
    def test_node_telemetry_reads_p2_value_property(self):
        from native_flow.math_nodes import WorkflowTelemetryTracker

        reg = WorkflowTelemetryTracker()
        for ms in (10.0, 12.0, 15.0, 18.0, 20.0, 25.0):
            reg.record(1, "n1", ms)
        snap = reg.snapshot(1)
        assert "n1" in snap
        assert isinstance(snap["n1"].p50_ms, float)
        assert isinstance(snap["n1"].p95_ms, float)
        assert snap["n1"].p50_ms > 0

    @pytest.mark.asyncio
    async def test_dm_is_never_guild_admin_and_blocks_guild_workflow(self):
        from native_flow.cog import NativeFlowCog
        from native_flow.models import WorkflowDef

        cog = object.__new__(NativeFlowCog)
        cog.bot = MagicMock()

        dm_inter = MagicMock(spec=discord.Interaction)
        dm_inter.guild = None
        dm_inter.guild_id = None
        dm_inter.user = MagicMock(id=777)
        dm_inter.followup = MagicMock(send=AsyncMock())
        assert NativeFlowCog._is_guild_admin(dm_inter) is False

        guild_wf = WorkflowDef(workflow_id=10, guild_id="100", owner_id="999", name="GuildFlow")
        with patch("native_flow.cog.nf_store.get_workflow", new=AsyncMock(return_value=guild_wf)):
            res = await cog._require_workflow_access(dm_inter, 10, "en")
            assert res is None

        personal_wf = WorkflowDef(workflow_id=11, guild_id=None, owner_id="999", name="OtherPersonal")
        with patch("native_flow.cog.nf_store.get_workflow", new=AsyncMock(return_value=personal_wf)):
            res2 = await cog._require_workflow_access(dm_inter, 11, "en")
            assert res2 is None

        own_personal = WorkflowDef(workflow_id=12, guild_id=None, owner_id="777", name="MyPersonal")
        with patch("native_flow.cog.nf_store.get_workflow", new=AsyncMock(return_value=own_personal)):
            res3 = await cog._require_workflow_access(dm_inter, 12, "en")
            assert res3 is own_personal

    def test_sandbox_blocks_reverse_int_mul_string_oom(self):
        from native_flow.sandbox import SandboxSecurityError, evaluate_expression

        with pytest.raises(SandboxSecurityError):
            evaluate_expression("1000000 * 'A'")
        with pytest.raises(SandboxSecurityError):
            evaluate_expression("'A' * 1000000")

    def test_renderer_escapes_html_in_drawer(self):
        from native_flow import renderer

        src = inspect.getsource(renderer)
        assert "escHtml" in src

    @pytest.mark.asyncio
    async def test_engine_skips_dlq_enqueue_on_dlq_auto_retry(self):
        from native_flow import engine as nf_engine
        from native_flow.models import EdgeDef, NodeDef, WorkflowDef

        wf = WorkflowDef(
            workflow_id=5,
            guild_id="100",
            owner_id="1",
            name="RetryTest",
            status="active",
            nodes=[
                NodeDef(id="t1", kind="trigger_manual", name="Start"),
                NodeDef(id="n2", kind="nonexistent_node_type_xyz", name="Boom"),
            ],
            edges=[EdgeDef(source="t1", target="n2", source_port="main")],
        )
        with (
            patch("native_flow.store.load_all_static_data", new=AsyncMock(return_value={})),
            patch("native_flow.store.record_workflow_failure", new=AsyncMock(return_value=1)),
            patch("native_flow.store.enqueue_dlq", new=AsyncMock()) as mock_dlq,
        ):
            await nf_engine.execute_workflow(
                wf,
                items=[{"msg": "retry"}],
                trigger_type="dlq_auto_retry",
                dry_run=False,
                persist_run=False,
            )
            mock_dlq.assert_not_awaited()

    def test_portal_routes_render_error_html_arg_order(self):
        from portal import routes as portal_routes

        src = inspect.getsource(portal_routes._portal_flow)
        assert "render_error_html(40" not in src
        assert "render_error_html(41" not in src


# ── 3. FeatureFlag Autocomplete & Gamification / Review Gate / GDPR ────────────

class TestCoreSecurityAndIntegrityFixes:
    @pytest.mark.asyncio
    async def test_feature_flag_tree_handles_autocomplete_without_send_message(self):
        from main import _FeatureFlagCommandTree

        tree = object.__new__(_FeatureFlagCommandTree)
        inter = MagicMock(spec=discord.Interaction)
        inter.guild = MagicMock(id=123)
        inter.guild_id = 123
        inter.command = MagicMock()
        inter.command.qualified_name = "shop list"
        inter.command.name = "shop"
        inter.type = discord.InteractionType.autocomplete
        inter.response = MagicMock(
            autocomplete=AsyncMock(),
            send_message=AsyncMock(),
            is_done=MagicMock(return_value=False),
        )

        with patch("core.feature_flags.is_command_enabled_for_guild", new=AsyncMock(return_value=(False, "economy"))):
            allowed = await _FeatureFlagCommandTree.interaction_check(tree, inter)

        assert allowed is False
        inter.response.autocomplete.assert_awaited_once_with([])
        inter.response.send_message.assert_not_awaited()

    def test_gamification_allows_completing_in_review_tasks(self):
        from gamification import service as g_svc

        src = inspect.getsource(g_svc)
        assert "'In_Review'" in src
        assert "IN ('Pending','In_Progress')" not in src

    @pytest.mark.asyncio
    async def test_bounty_claim_is_atomic_before_awarding_coins(self):
        from gamification import economy as econ

        fake_bounty = SimpleNamespace(
            bounty_key="clear_3",
            title="Clear 3",
            description="Clear 3 tasks",
            target=3,
            current=3,
            is_complete=True,
            coin_reward=50,
            exp_reward=40,
            period_key="2026-12-11",
            claimed=False,
        )
        fake_tal = MagicMock(multiplier_for=MagicMock(return_value=1.0))
        with (
            patch("gamification.economy.get_user_bounty_board", new=AsyncMock(return_value=[fake_bounty])),
            patch("gamification.economy.get_user_talents", new=AsyncMock(return_value=fake_tal)),
            patch.object(econ.db, "fetchone", new=AsyncMock(return_value=None)),
            patch("gamification.economy.award_focus_coins", new=AsyncMock()) as mock_coins,
            patch("gamification.rpg.award_exp", new=AsyncMock()) as mock_exp,
        ):
            res = await econ.claim_completed_bounties("u1")
            assert res["claimed_count"] == 0
            assert res["total_coins"] == 0 and res["total_exp"] == 0
            mock_coins.assert_not_awaited()
            mock_exp.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_backup_me_scope_never_restores_wiki_docs(self):
        from history_reporting import backup as backup_mod

        payload = {
            "scope": "me",
            "categories": [],
            "tasks": [],
            "wiki_docs": [
                {"title": "Injected SOP", "slug": "injected-sop", "doc_type": "sop", "content_markdown": "# Pwn"}
            ],
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("tasks.json", json.dumps(payload))
        parsed = backup_mod.parse_backup_bundle_zip(buf.getvalue())

        with (
            patch("utils.helpers.ensure_user", new=AsyncMock()),
            patch.object(backup_mod.db, "afetchall", new=AsyncMock(return_value=[])),
            patch.object(backup_mod.db, "aexecute", new=AsyncMock()) as mock_exec,
            patch.object(backup_mod.db, "alog_action", new=AsyncMock()),
        ):
            rep = await backup_mod.restore_backup_bundle(parsed, "u1", guild_id="g1", dry_run=False)
            assert rep.docs_new == 0
            mock_exec.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_gdpr_erasure_rechains_audit_log_hashes(self):
        from monitoring.audit_ledger import GENESIS_HASH, compute_audit_entry_hash
        from privacy import service as privacy_service

        ts1 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        ts2 = datetime(2026, 12, 1, 10, 5, tzinfo=timezone.utc)
        updates: list[tuple[int, str, str]] = []

        async def _rec_exec(sql: str, params=()):
            if "UPDATE audit_log SET prev_hash=$2, entry_hash=$3" in sql:
                updates.append((params[0], params[1], params[2]))

        with (
            patch.object(
                privacy_service.db,
                "afetchall",
                side_effect=[
                    [],  # owned projects
                    [],  # shared tasks
                    [
                        {"log_id": 10, "user_id": "[Deleted User]", "action": "task_done", "target_id": "1", "detail": None, "created_at": ts1},
                        {"log_id": 11, "user_id": "u_other", "action": "task_add", "target_id": "2", "detail": None, "created_at": ts2},
                    ],  # audit_log chain_rows
                    [],  # personal tasks
                ],
            ),
            patch.object(
                privacy_service.db,
                "afetchone",
                side_effect=[
                    {"first_id": 10},       # min affected
                    None,                   # prev row before 10 -> GENESIS_HASH
                    {"user_id": "u_del"},   # deleted user row
                ],
            ),
            patch.object(privacy_service.db, "aexecute", side_effect=_rec_exec),
            patch.object(privacy_service.db, "alog_action", new=AsyncMock()),
        ):
            await privacy_service.execute_gdpr_deletion("u_del")

        assert len(updates) == 2
        h1 = compute_audit_entry_hash(
            prev_hash=GENESIS_HASH, target_id="1", actor_id="[Deleted User]", action="task_done", timestamp=ts1, detail=None
        )
        h2 = compute_audit_entry_hash(
            prev_hash=h1, target_id="2", actor_id="u_other", action="task_add", timestamp=ts2, detail=None
        )
        assert updates[0] == (10, GENESIS_HASH, h1)
        assert updates[1] == (11, h1, h2)

    @pytest.mark.asyncio
    async def test_dod_force_confirm_enforces_review_gate(self):
        from routine_workflows.views import DoDForceConfirmView

        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=10)
        inter.response = MagicMock(defer=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())

        view = DoDForceConfirmView(task_id=77, task_name="Prod Release", user_id="10", lang="en", pending_items=[])
        fake_review = SimpleNamespace(approved_by=[], required_approvals=1)
        with (
            patch(
                "routine_workflows.views.db.afetchone",
                new=AsyncMock(return_value={"project_id": 5, "guild_id": "100", "owner_id": "10", "is_private": False, "assignment_mode": "any"}),
            ),
            patch("assignments.service.is_review_gate_satisfied", new=AsyncMock(return_value=(False, fake_review))),
            patch("gamification.service.complete_personal_task", new=AsyncMock()) as mock_complete,
        ):
            await view.force_complete.callback(inter)
            mock_complete.assert_not_awaited()
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True

    def test_recommendation_setter_dsp_lock_chained_automation_and_locales(self):
        import importlib
        from automation.models import ECARule
        from automation.views import build_rules_embed
        from focus.audio_synth import AmbientSoundscapeSource
        from locales.i18n import SUPPORTED_LANGS
        from search_recommendation.models import ScoreBreakdown, TaskRecommendation

        # 1. TaskRecommendation.total_score setter
        rec = TaskRecommendation(
            rank=1,
            task_id=1,
            task="Test",
            deadline="",
            priority=3,
            status="Pending",
            owner_id="u1",
            guild_id="g1",
            project_id=None,
            breakdown=ScoreBreakdown(
                priority=1.0, urgency=1.0, overdue=0.0, age=0.0, assignment=0.0, status=0.0, total_score=10.0
            ),
            action_hint="rec_action_start",
        )
        rec.total_score = 42.5
        assert rec.total_score == 42.5
        assert rec.breakdown.total_score == 42.5

        # 2. AmbientSoundscapeSource has _dsp_lock
        src = AmbientSoundscapeSource(mode="brown")
        assert hasattr(src, "_dsp_lock")
        src.cleanup()

        # 3. automation/views.py handles list[dict] action_json
        rule = ECARule(
            rule_id=1,
            guild_id="100",
            name="Chained",
            trigger_event="task_created",
            condition_json={},
            action_json=[{"action": "send_dm"}, {"action": "add_tag"}],
            is_active=True,
        )
        emb = build_rules_embed([rule], "en")
        assert emb is not None

        # 4. All 9 locales have perm_short_edit
        assert len(SUPPORTED_LANGS) == 9
        for lang_code in SUPPORTED_LANGS:
            mod = importlib.import_module(f"locales.{lang_code}")
            assert "perm_short_edit" in mod.STRINGS, f"Missing perm_short_edit in {lang_code}"


# ── 4. Round 3 Audit Fixes (32 bugs — reused existing test file) ───────────────

class TestRound3AuditFixes:
    def test_roadmap_graph_calls_calculate_project_cpm(self):
        from cpm_roadmap.cog import RoadmapCog

        src = inspect.getsource(RoadmapCog.roadmap_graph.callback)
        assert "build_project_cpm_graph" not in src
        assert "calculate_project_cpm" in src

    @pytest.mark.asyncio
    async def test_event_bus_fails_closed_when_guild_and_owner_missing(self):
        from native_flow import event_bus

        with patch("native_flow.store.list_workflows", new=AsyncMock()) as mock_list:
            cnt = await event_bus.dispatch_event(
                None, guild_id=None, trigger_kind="trigger_event", event_type="task.created", payload={"task_id": 1}
            )
            assert cnt == 0
            mock_list.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_action_engagement_award_coins_requires_admin_and_manifest(self):
        from native_flow.models import CapabilityManifest, NodeDef, WorkflowDef
        from native_flow.nodes import ExecutionContext, execute_node

        wf = WorkflowDef(
            workflow_id=1,
            guild_id="100",
            owner_id="42",
            name="CoinMint",
            manifest=CapabilityManifest(allow_economy_rewards=False),
        )
        ctx = ExecutionContext(workflow=wf, bot=None, correlation_id="r3-coin", dry_run=False)
        node = NodeDef(id="e1", kind="action_engagement", name="Mint", config={"op": "award_coins", "amount": 500})
        with pytest.raises(PermissionError):
            await execute_node(node, [{}], ctx)

    def test_portal_non_ascii_token_raises_portal_token_error(self):
        from portal.tokens import PortalTokenError, verify_ephemeral_token

        with pytest.raises(PortalTokenError):
            verify_ephemeral_token("ไม่ถูกต้อง.ลายเซ็น", "board")

    def test_portal_normalize_status_and_badges_privacy(self):
        from portal import service as portal_svc

        assert portal_svc._normalize_status("In_Review") == "In_Review"
        badge_src = inspect.getsource(portal_svc.build_badge_metric)
        assert "COALESCE(is_private, FALSE) = FALSE" in badge_src

    def test_ambient_soundscape_cleanup_safe_after_failed_init(self):
        from focus.audio_synth import AmbientSoundscapeSource

        with pytest.raises(ValueError):
            AmbientSoundscapeSource(mode="invalid_mode_xyz")
        # Trigger GC/cleanup on a partially-initialized instance directly
        partial = object.__new__(AmbientSoundscapeSource)
        partial.cleanup()  # Must not raise AttributeError

    @pytest.mark.asyncio
    async def test_habit_grace_tokens_zero_preserved(self):
        from goals_habits import habit_service

        fake_row = {
            "habit_id": 1,
            "user_id": "u1",
            "name": "No Excuses",
            "emoji": "🔥",
            "habit_type": "positive",
            "frequency_type": "daily",
            "weekdays": [],
            "weekly_quota": 7,
            "grace_tokens_per_month": 0,
            "current_streak": 0,
            "longest_streak": 0,
            "is_active": True,
            "stack_parent_id": None,
            "stack_order": 0,
        }
        with (
            patch.object(habit_service.db, "fetchall", new=AsyncMock(side_effect=[[fake_row], []])),
            patch.object(habit_service.db, "fetchone", new=AsyncMock(return_value=None)),
        ):
            habits = await habit_service.list_user_habits("u1")
            assert len(habits) == 1
            assert habits[0].grace_tokens_per_month == 0

    def test_backup_restore_preserves_is_private_and_collab_redacts_activity(self):
        from collaboration import service as collab_svc
        from history_reporting import backup as backup_mod
        from recovery import service as rec_svc

        assert "is_private" in inspect.getsource(backup_mod.restore_backup_bundle)
        assert "(private)" in inspect.getsource(collab_svc.delete_project_task)
        assert "(private)" in inspect.getsource(rec_svc.soft_delete_task)

    def test_routine_workflows_uses_is_home_admin(self):
        from routine_workflows import service as rw_svc

        src = inspect.getsource(rw_svc._verify_task_checklist_access)
        assert "is_home_admin" in src


# ── 5. Round 4 Audit Fixes (25 bugs — reused existing test file) ───────────────

class TestRound4AuditFixes:
    def test_schema_v63_allows_blocked_status(self):
        from core import database as db_mod

        assert db_mod.SCHEMA_VERSION >= 63
        src = inspect.getsource(db_mod)
        assert "'Blocked'" in src
        assert "tasks_status_check" in src

    @pytest.mark.asyncio
    async def test_sub_workflow_blocks_inactive_and_non_admin_calling_admin_workflow(self):
        from native_flow.models import NodeDef, WorkflowDef
        from native_flow.nodes import ExecutionContext, execute_node

        caller_wf = WorkflowDef(workflow_id=1, guild_id="100", owner_id="42", name="Caller")
        admin_sub = WorkflowDef(workflow_id=2, guild_id="100", owner_id="999", name="AdminFlow", status="active")
        paused_sub = WorkflowDef(workflow_id=3, guild_id="100", owner_id="42", name="PausedFlow", status="paused")

        ctx = ExecutionContext(workflow=caller_wf, bot=None, correlation_id="r4-sub", dry_run=False)
        node_admin = NodeDef(id="s1", kind="sub_workflow", name="CallAdmin", config={"workflow_id": 2})
        node_paused = NodeDef(id="s2", kind="sub_workflow", name="CallPaused", config={"workflow_id": 3})

        with patch("native_flow.store.get_workflow", new=AsyncMock(return_value=admin_sub)):
            with pytest.raises(PermissionError):
                await execute_node(node_admin, [{}], ctx)

        with patch("native_flow.store.get_workflow", new=AsyncMock(return_value=paused_sub)):
            with pytest.raises(PermissionError):
                await execute_node(node_paused, [{}], ctx)

    @pytest.mark.asyncio
    async def test_send_dm_blocks_cross_user_in_personal_workflow(self):
        from native_flow.models import NodeDef, WorkflowDef
        from native_flow.nodes import ExecutionContext, execute_node

        wf = WorkflowDef(workflow_id=1, guild_id=None, owner_id="42", name="PersonalDM")
        ctx = ExecutionContext(workflow=wf, bot=MagicMock(), correlation_id="r4-dm", dry_run=False)
        node = NodeDef(
            id="d1", kind="action_discord", name="DM",
            config={"op": "send_dm", "user_id": "999", "content": "spam"},
        )
        with pytest.raises(PermissionError):
            await execute_node(node, [{}], ctx)

    @pytest.mark.asyncio
    async def test_wait_and_approval_clamp_extreme_durations(self):
        from native_flow.models import NodeDef, WorkflowDef
        from native_flow.nodes import ExecutionContext, execute_node

        wf = WorkflowDef(workflow_id=1, guild_id="100", owner_id="42", name="ClampFlow")
        ctx = ExecutionContext(workflow=wf, bot=None, correlation_id="r4-clamp", dry_run=True)
        node = NodeDef(id="w1", kind="wait", name="HugeWait", config={"delay_minutes": 1e12})
        out = await execute_node(node, [{}], ctx)
        assert "main" in out.ports

    @pytest.mark.asyncio
    async def test_adr_get_fails_closed_on_document_validation_error(self):
        from knowledge_base import adr_service
        from knowledge_base.service import DocumentValidationError

        fake_row = {
            "adr_id": 1,
            "guild_id": "100",
            "project_id": 5,
            "adr_number": 1,
            "title": "Secret ADR",
            "status": "accepted",
            "context": "",
            "options": "",
            "decision": "",
            "consequences": "",
            "author_id": "999",
            "superseded_by": None,
            "created_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
            "updated_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
        }
        with (
            patch.object(adr_service.db, "afetchone", new=AsyncMock(return_value=fake_row)),
            patch("knowledge_base.adr_service._verify_scope_access", new=AsyncMock(side_effect=DocumentValidationError("revoked"))),
        ):
            with pytest.raises(adr_service.ADRAccessDenied):
                await adr_service.get_adr("100", 1, user_id="42", is_guild_admin=False)

    def test_privacy_filters_in_calendar_okr_agile_cpm_and_workload(self):
        from agile import service as agile_svc
        from calendar_feed import service as cal_svc
        from cpm_roadmap import roadmap_service
        from goals_habits import okr_service
        from time_tracking import service as tt_svc

        assert "is_private" in inspect.getsource(cal_svc.build_calendar_feed)
        assert "is_private" in inspect.getsource(okr_service.evaluate_telemetry_value)
        assert "is_private" in inspect.getsource(agile_svc.get_sprint)
        assert "is_private" in inspect.getsource(roadmap_service.get_milestone)
        assert "COALESCE(t.is_private, FALSE) = FALSE" in inspect.getsource(tt_svc.calculate_members_workload_capacity)

    def test_backup_valid_statuses_includes_blocked_and_actor_roles_excludes_everyone(self):
        from assignments.views import _actor_role_ids
        from history_reporting import backup as backup_mod

        assert '"Blocked"' in inspect.getsource(backup_mod.restore_backup_bundle)

        everyone = MagicMock(id=100, is_default=MagicMock(return_value=True))
        qa_role = MagicMock(id=200, is_default=MagicMock(return_value=False))
        member = MagicMock(spec=discord.Member, roles=[everyone, qa_role])
        inter = MagicMock(spec=discord.Interaction, user=member)
        assert _actor_role_ids(inter) == [200]


# ── 6. Round 5 Audit Fixes (21 bugs — reused existing test file) ───────────────

class TestRound5AuditFixes:
    def test_trophy_role_rejects_admin_managed_and_default_roles(self):
        from gamification.economy import _is_safe_trophy_role

        admin_role = MagicMock(
            managed=False,
            is_default=MagicMock(return_value=False),
            permissions=SimpleNamespace(
                administrator=True, manage_guild=False, manage_roles=False,
                ban_members=False, kick_members=False, manage_channels=False,
                manage_webhooks=False, mention_everyone=False,
            ),
        )
        everyone_role = MagicMock(managed=False, is_default=MagicMock(return_value=True))
        cosmetic_role = MagicMock(
            managed=False,
            is_default=MagicMock(return_value=False),
            permissions=SimpleNamespace(
                administrator=False, manage_guild=False, manage_roles=False,
                ban_members=False, kick_members=False, manage_channels=False,
                manage_webhooks=False, mention_everyone=False,
            ),
        )
        assert _is_safe_trophy_role(admin_role) is False
        assert _is_safe_trophy_role(everyone_role) is False
        assert _is_safe_trophy_role(cosmetic_role) is True

    def test_utility_sort_top_k_puts_none_last_when_desc(self):
        from native_flow.math_nodes import run_utility_op

        items = [{"task": "no_prio"}, {"task": "p7", "priority": 7}, {"task": "p2", "priority": 2}]
        top = run_utility_op("top_k", items, {"by": "priority", "k": 1, "desc": True})
        assert top == [{"task": "p7", "priority": 7}]
        sorted_desc = run_utility_op("sort", items, {"by": "priority", "desc": True})
        assert [x["task"] for x in sorted_desc] == ["p7", "p2", "no_prio"]

    @pytest.mark.asyncio
    async def test_merge_inner_join_single_branch_returns_empty(self):
        from native_flow.models import NodeDef, WorkflowDef
        from native_flow.nodes import ExecutionContext, execute_node

        wf = WorkflowDef(workflow_id=1, guild_id="100", owner_id="42", name="MergeTest")
        ctx = ExecutionContext(workflow=wf, bot=None, correlation_id="r5-merge", dry_run=True)
        node = NodeDef(id="m1", kind="merge", name="Join", config={"mode": "inner_join", "key": "id"})
        out = await execute_node(node, [{"id": 1}], ctx)
        assert out.ports.get("main") == []

    def test_boolean_parser_supports_in_review_and_blocked(self):
        from search_recommendation.boolean_parser import compile_boolean_query

        sql_rev, params_rev = compile_boolean_query("status:in_review")
        assert params_rev == ["In_Review"]
        sql_blk, params_blk = compile_boolean_query("status:blocked")
        assert params_blk == ["Blocked"]

    def test_help_registry_has_no_orphan_analytics_category_and_blocked_consistent(self):
        from collaboration.forum_service import TAG_NAMES
        from gamification import service as g_svc
        from handlers.help_registry import CATEGORY_MAP, HELP_COMMANDS
        from utils.helpers import _status_label

        for meta in HELP_COMMANDS:
            assert meta.category in CATEGORY_MAP, f"Orphan category {meta.category} on {meta.name}"
        assert "Blocked" in TAG_NAMES
        assert "'Blocked'" in inspect.getsource(g_svc)
        assert "Review" in _status_label("In_Review", "en")
        assert "Blocked" in _status_label("Blocked", "en")

    def test_cancelled_blockers_do_not_deadlock_and_profiler_is_owner_only(self):
        from collaboration import service as collab_svc
        from handlers.monitoring_cog import MonitoringCog
        from routine_workflows.views import DoDForceConfirmView

        assert "NOT IN ('Completed', 'Cancelled')" in inspect.getsource(collab_svc._get_incomplete_task_blockers)
        assert "NOT IN ('Completed', 'Cancelled')" in inspect.getsource(DoDForceConfirmView.force_complete)
        prof_src = inspect.getsource(MonitoringCog.monitoring_profiler.callback)
        assert "_is_bot_owner" in prof_src
        assert "_has_admin_permission" not in prof_src


# ── 7. Round 6 Audit Fixes (8 bugs — reused existing test file) ────────────────

class TestRound6AuditFixes:
    @pytest.mark.asyncio
    async def test_list_pending_dlq_filters_by_guild_and_owner_together(self):
        from native_flow import store as nf_store

        with patch.object(nf_store.db, "afetchall", new=AsyncMock(return_value=[])) as mock_fetch:
            await nf_store.list_pending_dlq("100", limit=15, owner_id="42")
            sql, params = mock_fetch.await_args.args
            assert "d.guild_id=$1" in sql
            assert "w.owner_id=$2" in sql
            assert params == ("100", "42", 15)

    def test_handlers_done_and_reaction_blockers_and_force_review_gate(self):
        from discord_native import reaction_cog
        from handlers import task_views, tasks_cog

        tv_src = inspect.getsource(task_views.TaskActionView.mark_done)
        assert "NOT IN ('Completed', 'Cancelled')" in tv_src
        assert "🔒 Private Task" in tv_src

        done_src = inspect.getsource(tasks_cog.TasksCog.done.callback)
        assert "NOT IN ('Completed', 'Cancelled')" in done_src
        assert "allow_force_review" in done_src

        assert "'Blocked'" in inspect.getsource(reaction_cog)

    @pytest.mark.asyncio
    async def test_federated_partner_admin_blocked_in_peer_review_and_recovery(self):
        from assignments import service as assign_svc
        from recovery import service as rec_svc

        # Task created in Partner Guild B for a federated project owned by Home Guild A
        fed_task = {
            "task_id": 91,
            "owner_id": "owner_1",
            "guild_id": "200",  # Partner Guild B
            "project_id": 7,
            "is_deleted": False,
            "is_private": True,
            "status": "In_Progress",
            "task": "Confidential Federated Task",
        }
        home_proj = SimpleNamespace(project_id=7, guild_id="100", owner_id="owner_1")

        # 1. Peer review submit_for_review denies Partner-Guild Admin
        with (
            patch("assignments.service._fetch_task_row", new=AsyncMock(return_value=fed_task)),
            patch("assignments.service.is_user_assigned_to_task", new=AsyncMock(return_value=False)),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=home_proj)),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value=None)),
            patch("collaboration.service.check_project_permission", new=AsyncMock(return_value=False)),
        ):
            with pytest.raises((PermissionError, assign_svc.AssignmentPermissionError)):
                await assign_svc.submit_for_review(
                    task_id=91, actor_id="partner_admin", guild_id="200", is_guild_admin=True
                )

        # 2. Recovery soft_delete_task denies Partner-Guild Admin on private federated project task
        with (
            patch.object(rec_svc.db, "afetchone", new=AsyncMock(return_value=fed_task)),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=home_proj)),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value=None)),
            patch.object(rec_svc.db, "aexecute", new=AsyncMock()) as mock_exec,
        ):
            ok = await rec_svc.soft_delete_task(91, "partner_admin", guild_id="200", is_guild_admin=True)
            assert ok is False
            mock_exec.assert_not_awaited()


# ── 8. Round 7 Audit Fixes (10 bugs — reused existing test file) ───────────────

class TestRound7AuditFixes:
    @pytest.mark.asyncio
    async def test_native_flow_action_discord_blocks_everyone_and_managed_roles(self):
        from native_flow.models import CapabilityManifest, NodeDef, WorkflowDef
        from native_flow.nodes import ExecutionContext, execute_node

        everyone_role = MagicMock(id=100, managed=False, is_default=MagicMock(return_value=True))
        owner_member = MagicMock(
            id=42,
            guild_permissions=SimpleNamespace(administrator=True, manage_roles=True),
            top_role=MagicMock(),
        )
        target_member = MagicMock(id=55, add_roles=AsyncMock())
        guild = MagicMock(
            id=100,
            owner_id=42,
            me=MagicMock(top_role=MagicMock()),
            get_role=MagicMock(return_value=everyone_role),
            get_member=MagicMock(side_effect=lambda uid: owner_member if uid == 42 else target_member),
        )
        bot = MagicMock(get_guild=MagicMock(return_value=guild))
        wf = WorkflowDef(
            workflow_id=1,
            guild_id="100",
            owner_id="42",
            name="RoleFlow",
            manifest=CapabilityManifest(allow_role_mutations=True, allowed_roles=["100"]),
        )
        ctx = ExecutionContext(workflow=wf, bot=bot, correlation_id="r7-role", dry_run=False)
        node = NodeDef(
            id="r1", kind="action_discord", name="AddEveryone",
            config={"op": "add_role", "user_id": "55", "role_id": "100"},
        )
        with pytest.raises(PermissionError):
            await execute_node(node, [{}], ctx)
        target_member.add_roles.assert_not_awaited()

    def test_cancelled_blockers_and_federated_home_admin_isolation_round7(self):
        from automation import engine as auto_eng
        from discord_native import bulk_cog, macro_service
        from handlers import tasks_cog
        from history_reporting import backup as backup_mod
        from portal import service as portal_svc
        from recovery import janitor as jan_mod
        from time_tracking import service as tt_svc

        assert "NOT IN ('Completed', 'Cancelled')" in inspect.getsource(bulk_cog)
        assert "NOT IN ('Completed', 'Cancelled')" in inspect.getsource(portal_svc.build_status_page_data)
        assert "is_home_admin" in inspect.getsource(macro_service.execute_macro)
        assert "is_home_admin" in inspect.getsource(tasks_cog.TasksCog.done.callback)
        assert "p.guild_id =" in inspect.getsource(backup_mod.build_backup_bundle)
        assert "p.guild_id =" in inspect.getsource(jan_mod.search_archived_tasks)
        assert "p.guild_id =" in inspect.getsource(tt_svc.get_user_timesheet)
        assert "p.guild_id =" in inspect.getsource(auto_eng.get_escalation_status)


# ── 9. Round 8 Audit Fixes (3 final bugs — reused existing test file) ──────────

class TestRound8AuditFixes:
    @pytest.mark.asyncio
    async def test_verify_project_access_require_write_blocks_viewer(self):
        from portal import service as portal_svc

        proj_row = {
            "project_id": 7,
            "guild_id": "100",
            "name": "Alpha",
            "description": "",
            "owner_id": "owner_1",
            "lead_id": None,
            "status": "active",
            "color": "#5865F2",
            "emoji": "📁",
            "budget": None,
            "currency": "USD",
        }
        with patch.object(
            portal_svc.db,
            "fetchone",
            new=AsyncMock(side_effect=[proj_row, {"role": "viewer"}]),
        ):
            with pytest.raises(PermissionError):
                await portal_svc.verify_project_access(
                    7, "viewer_u", guild_id="100", is_guild_admin=False, require_write=True
                )

    def test_native_flow_create_and_goal_create_pass_require_write(self):
        from goals_habits.cog import GoalsHabitsCog
        from native_flow import nodes as nf_nodes

        assert "require_write=True" in inspect.getsource(nf_nodes._exec_action_task)
        assert "require_write=True" in inspect.getsource(GoalsHabitsCog.goal_create.callback)

    def test_collaboration_update_task_status_blocks_cross_guild_role_all_signoff(self):
        from collaboration import service as collab_svc

        src = inspect.getsource(collab_svc.update_task_status)
        assert "summary_pre.role_ids" in src
        assert "str(guild_id) != str(target_guild)" in src
