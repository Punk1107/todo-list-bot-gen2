"""Regression test suite for the Full-Codebase Gen 6.0 Bug Audit Round 2 (30 bugs)."""
from __future__ import annotations

from datetime import date
import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest


# ── 1. P0 Security, Privilege Escalation & GDPR Crash ──────────────────────────

class TestRound2P0Fixes:
    @pytest.mark.asyncio
    async def test_gdpr_anonymizes_4_gen6_fk_tables_and_cleans_personal_pii(self):
        from privacy import service as privacy_service

        executed_sqls: list[str] = []

        async def _rec_exec(sql: str, params=()):
            executed_sqls.append(sql)

        with (
            patch.object(privacy_service.db, "afetchall", side_effect=[[], [], []]),
            patch.object(privacy_service.db, "afetchone", side_effect=[{"first_id": None}, {"user_id": "u_del"}]),
            patch.object(privacy_service.db, "aexecute", side_effect=_rec_exec),
            patch.object(privacy_service.db, "alog_action", new=AsyncMock()),
        ):
            await privacy_service.execute_gdpr_deletion("u_del")

        joined = "\n".join(executed_sqls)
        for tbl in ("doc_revisions", "task_review_rules", "task_review_events", "architecture_decisions"):
            assert f"UPDATE {tbl}" in joined, f"Missing GDPR FK anonymization for {tbl}"
        for tbl in ("dnd_notification_queue", "user_bounty_claims", "guild_league_entries", "consensus_votes"):
            assert f"DELETE FROM {tbl}" in joined, f"Missing GDPR cleanup for {tbl}"

    def test_flow_import_strips_role_mutations_for_non_admin(self):
        from native_flow.blueprints import parse_imported_flow_json

        raw = json.dumps({
            "name": "EvilFlow",
            "nodes": [{"id": "t1", "kind": "trigger_manual", "name": "Start"}],
            "edges": [],
            "manifest": {"allow_role_mutations": True, "allowed_roles": ["999999"]},
        }).encode("utf-8")
        wf = parse_imported_flow_json(raw, guild_id="100", owner_id="42", allow_role_mutations=False)
        assert wf.manifest.allow_role_mutations is False
        assert wf.manifest.allowed_roles == []

    @pytest.mark.asyncio
    async def test_approval_node_enforces_manifest_and_guild_boundary(self):
        from native_flow.models import CapabilityManifest, NodeDef, WorkflowDef
        from native_flow.nodes import ExecutionContext, execute_node

        wf = WorkflowDef(
            workflow_id=1,
            guild_id="100",
            owner_id="42",
            name="ApproveFlow",
            manifest=CapabilityManifest(allowed_channels=["111"]),
        )
        ctx = ExecutionContext(workflow=wf, bot=None, correlation_id="corr-1")
        node = NodeDef(id="a1", kind="approval", name="Gate", config={"channel_id": "222"})
        with pytest.raises(PermissionError):
            await execute_node(node, [{"msg": "hi"}], ctx)

    @pytest.mark.asyncio
    async def test_action_task_create_blocks_cross_guild_project_injection(self):
        from native_flow.models import NodeDef, WorkflowDef
        from native_flow.nodes import ExecutionContext, execute_node

        wf = WorkflowDef(workflow_id=1, guild_id="100", owner_id="42", name="InjectFlow")
        ctx = ExecutionContext(workflow=wf, bot=None, correlation_id="corr-2", dry_run=False)
        node = NodeDef(id="n1", kind="action_task", name="Create", config={"op": "create", "title": "Pwn", "project_id": 77})
        with (
            patch("native_flow.nodes.db.fetchone", new=AsyncMock(return_value={"guild_id": "200"})),
            pytest.raises(PermissionError),
        ):
            await execute_node(node, [{}], ctx)

    @pytest.mark.asyncio
    async def test_assignments_dm_personal_task_blocks_random_guild_admin(self):
        from assignments import service as assign_svc

        personal_dm_task = {
            "task_id": 50,
            "owner_id": "victim",
            "guild_id": None,
            "project_id": None,
            "is_private": True,
            "status": "In_Progress",
        }
        with (
            patch("assignments.service._fetch_task_row", new=AsyncMock(return_value=personal_dm_task)),
            patch("assignments.service.is_user_assigned_to_task", new=AsyncMock(return_value=False)),
        ):
            with pytest.raises((PermissionError, assign_svc.AssignmentPermissionError)):
                await assign_svc.submit_for_review(
                    task_id=50,
                    actor_id="evil_admin",
                    guild_id="999",
                    is_guild_admin=True,
                )

    @pytest.mark.asyncio
    async def test_bulk_merge_authorizes_before_preview(self):
        from discord_native.bulk_cog import BulkActionsCog

        cog = object.__new__(BulkActionsCog)
        cog.bot = MagicMock()
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=42, guild_permissions=SimpleNamespace(administrator=False, manage_guild=False))
        inter.guild = MagicMock(id=100)
        inter.guild_id = 100
        inter.response = MagicMock(defer=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())

        secret_row = {"task_id": 1, "task": "TOP SECRET SALARY", "status": "Pending", "owner_id": "999", "project_id": None, "guild_id": "100", "is_private": True}
        other_row = {"task_id": 2, "task": "Mine", "status": "Pending", "owner_id": "42", "project_id": None, "guild_id": "100", "is_private": False}
        with (
            patch("discord_native.bulk_cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("discord_native.bulk_cog.ensure_user", new=AsyncMock()),
            patch("discord_native.bulk_cog.db.afetchone", new=AsyncMock(side_effect=[secret_row, other_row])),
            patch("heuristics.merge_service._can_modify_task", new=AsyncMock(return_value=False)),
        ):
            await cog.bulk_merge.callback(cog, inter, source_id=1, target_id=2)
            sent_args = inter.followup.send.await_args
            sent_text = str(sent_args.args[0]) if sent_args.args else ""
            assert "TOP SECRET SALARY" not in sent_text
            assert sent_args.kwargs.get("embed") is None


# ── 2. P1 Privacy, Portal, Search, Recovery, Sandbox & FeatureFlag ─────────────

class TestRound2P1Fixes:
    def test_portal_service_filters_is_private_and_supports_admin_and_rss_auth(self):
        from portal import service as portal_svc

        src = inspect.getsource(portal_svc)
        assert "COALESCE(is_private, FALSE) = FALSE" in src or "COALESCE(t.is_private, FALSE) = FALSE" in src
        assert "is_guild_admin: bool = False" in inspect.getsource(portal_svc.build_board_data)
        assert "verify_project_access" in inspect.getsource(portal_svc.build_feed_data)

    def test_kanban_snapshot_and_math_watchdog_filter_is_private(self):
        from math_engine import autonomous as math_auto
        from visualization import service as viz_svc

        assert "is_private" in inspect.getsource(viz_svc.get_project_kanban_snapshot_data)
        assert "is_private" in inspect.getsource(math_auto.run_zombie_hazard_scan)

    def test_hybrid_search_reuses_sql_query_builder_scope(self):
        from search_recommendation.local_nlp import HybridSearchEngine

        src = inspect.getsource(HybridSearchEngine._fetch_scoped_candidates)
        assert "_apply_scope" in src
        assert "_apply_field_filters" in src

    @pytest.mark.asyncio
    async def test_recovery_blocks_guild_admin_from_soft_deleting_private_personal_task(self):
        from recovery import service as rec_svc

        priv_row = {
            "task_id": 88,
            "owner_id": "owner_1",
            "guild_id": "100",
            "project_id": None,
            "is_deleted": False,
            "is_private": True,
            "status": "Pending",
            "task": "Private Diary",
        }
        with (
            patch.object(rec_svc.db, "afetchone", new=AsyncMock(return_value=priv_row)),
            patch.object(rec_svc.db, "aexecute", new=AsyncMock()) as mock_exec,
        ):
            ok = await rec_svc.soft_delete_task(88, "admin_2", guild_id="100", is_guild_admin=True)
            assert ok is False
            mock_exec.assert_not_awaited()

    def test_recovery_subtask_attachment_cleanup_guards_is_deleted(self):
        from recovery import service as rec_svc

        src = inspect.getsource(rec_svc._cleanup_task_attachments_for_ids)
        assert "AND is_deleted = TRUE" in src

    def test_sandbox_caps_replace_oom_and_blocks_redos(self):
        from native_flow.sandbox import SandboxSecurityError, evaluate_expression

        with pytest.raises(SandboxSecurityError):
            evaluate_expression("replace('a' * 150, '', 'b' * 100)")
        with pytest.raises(SandboxSecurityError):
            evaluate_expression("regex_match('(a+)+$', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaa!')")

    @pytest.mark.asyncio
    async def test_check_failure_when_response_done_does_not_double_reply_or_alert(self):
        import main as main_mod

        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=42)
        inter.guild = MagicMock(id=100)
        inter.guild_id = 100
        inter.command = MagicMock(name="shop")
        inter.response = MagicMock(is_done=MagicMock(return_value=True), send_message=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())

        with patch("monitoring.error_tracker.error_tracker.record", MagicMock()) as mock_err:
            await main_mod.on_app_command_error(inter, discord.app_commands.CheckFailure("disabled"))
            mock_err.assert_not_called()
            inter.followup.send.assert_not_awaited()
            inter.response.send_message.assert_not_awaited()

    def test_inbox_set_category_checks_category_owner(self):
        from discord_native import inbox_service

        src = inspect.getsource(inbox_service.triage_set_category)
        assert "categories" in src and "owner_id" in src


# ── 3. P2 Logic Consistency, Focus Streak, Forecast & In_Review ────────────────

class TestRound2P2Fixes:
    @pytest.mark.asyncio
    async def test_forecast_what_if_blocks_private_task_even_on_cycle(self):
        from forecasting import service as fc_svc

        t_row = {
            "task_id": 7,
            "task": "Secret Layoff Plan",
            "project_id": 1,
            "owner_id": "owner_1",
            "is_private": True,
        }
        with (
            patch.object(fc_svc.db, "afetchone", new=AsyncMock(return_value=t_row)),
            patch.object(fc_svc, "_authorize_project", new=AsyncMock(return_value={"project_id": 1, "guild_id": "100"})),
        ):
            with pytest.raises(PermissionError):
                await fc_svc.simulate_what_if_slippage(
                    task_id=7, delay_days=2, actor_id="other_member", guild_id="100"
                )

    def test_focus_streak_does_not_preserve_when_previous_day_missed_goal(self):
        from focus.service import compute_milestone_update

        # Day 1: user had streak=5, but only logged 60s (< 1500s goal) on 2026-12-10
        # Day 2 (2026-12-11): user logs 1500s -> streak must reset to 1, NOT become 6!
        res = compute_milestone_update(
            prev_total_seconds=10_000,
            prev_streak_days=5,
            prev_longest_streak=5,
            prev_last_date=date(2026, 12, 10),
            prev_today_seconds=60,
            prev_badges=[],
            added_seconds=1500,
            local_today=date(2026, 12, 11),
            daily_goal_minutes=25,
        )
        assert res[1] == 1

    def test_action_task_update_allows_blocked_and_sets_completed_at(self):
        from native_flow import nodes as nf_nodes

        src = inspect.getsource(nf_nodes._exec_action_task)
        assert '"Blocked"' in src or "'Blocked'" in src
        assert "completed_at" in src

    def test_suspended_resume_checks_workflow_active(self):
        from native_flow import daemon as nf_daemon

        src = inspect.getsource(nf_daemon.run_suspended_resume_tick)
        assert 'wf.status != "active"' in src

    def test_in_review_included_across_reminders_helpers_history_and_time_tracking(self):
        from handlers import reminders_cog
        from history_reporting import service as hr_svc
        from time_tracking import cog as tt_cog, service as tt_svc
        from utils import helpers

        for mod in (reminders_cog, helpers, hr_svc, tt_cog, tt_svc):
            src = inspect.getsource(mod)
            assert "in_review" in src.lower(), f"Missing In_Review in {mod.__name__}"
