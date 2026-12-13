"""
tests/test_gen5_bugfixes.py — Regression tests for the 5 bug categories fixed during Gen 5.0 hardening:
  1. ensure_user validation (blocks username-as-lang CheckViolationError & cache poisoning + keeps fast path)
  2. IDOR / Cross-guild security checks in StorageCog (/attach, /attachments) & AutomationCog (/sla, /automation)
  3. Soft-delete (is_deleted = FALSE) enforcement across Bulk, Dedup, Automation, Visualization, TaskFeatures, BooleanParser
  4. Double-emoji & prefix deduplication in embed titles/labels
  5. Avoiding duplicate DM echoes when interacting inside DMs + naive/aware datetime normalization
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, cast
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from core.config import config
from core.database import db
from utils.helpers import (
    build_stats_embed,
    build_task_list_embed,
    ensure_user,
)


def _cb(cmd: Any) -> Callable[..., Any]:
    """Return an app_commands.Command callback typed as Callable[..., Any] for direct test invocation."""
    return cast(Callable[..., Any], cmd.callback)


class TestEnsureUserValidationAndCache:
    @pytest.mark.asyncio
    async def test_ensure_user_ignores_invalid_lang_like_username(self) -> None:
        uid = "777000111222333"
        db.user_cache.invalidate(uid)
        with patch.object(db, "aexecute", new=AsyncMock()) as mock_exec:
            await ensure_user(uid, "SleeplessUserName")

        mock_exec.assert_awaited_once()
        sql_args = mock_exec.call_args.args[1]
        assert sql_args[2] == config.bot.default_lang
        cached = db.user_cache.get(uid)
        assert cached is not None
        assert cached.lang == config.bot.default_lang
        db.user_cache.invalidate(uid)

    @pytest.mark.asyncio
    async def test_ensure_user_uses_cache_fast_path_even_when_lang_passed(self) -> None:
        uid = "777000111222444"
        db.user_cache.set(uid, lang="th", timezone="Asia/Bangkok", channel_id=None, role="user")
        with patch.object(db, "aexecute", new=AsyncMock()) as mock_exec:
            await ensure_user(uid, "th")

        mock_exec.assert_not_awaited()
        db.user_cache.invalidate(uid)


class TestStorageSecurityAndSoftDelete:
    @pytest.mark.asyncio
    async def test_attachments_rejects_deleted_and_unauthorized_personal_tasks(self) -> None:
        from storage.cog import StorageCog

        cog = StorageCog(MagicMock())
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(spec=discord.User, id=999)
        inter.guild = None
        inter.response = MagicMock()
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()

        with (
            patch("storage.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch(
                "core.database.db.fetchone",
                new=AsyncMock(
                    return_value={
                        "task_id": 10,
                        "task": "Deleted task",
                        "project_id": None,
                        "guild_id": None,
                        "owner_id": "999",
                        "is_deleted": True,
                    }
                ),
            ),
        ):
            await cog.attachments_list.callback(cog, inter, task_id=10)
            assert "10" in inter.followup.send.call_args.args[0]

        inter.followup.send.reset_mock()
        with (
            patch("storage.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch(
                "core.database.db.fetchone",
                new=AsyncMock(
                    return_value={
                        "task_id": 11,
                        "task": "Private secret task",
                        "project_id": None,
                        "guild_id": None,
                        "owner_id": "111",
                        "is_deleted": False,
                    }
                ),
            ),
            patch("assignments.service.is_user_assigned_to_task", new=AsyncMock(return_value=False)),
        ):
            await cog.attachments_list.callback(cog, inter, task_id=11)
            assert "permission" in inter.followup.send.call_args.args[0].lower()

    @pytest.mark.asyncio
    async def test_soft_delete_filters_present_in_bulk_dedup_automation_viz_and_features(self) -> None:
        from automation import engine as auto_engine
        from discord_native.bulk_cog import BulkActionsCog
        from heuristics.dedup import find_potential_duplicate
        from search_recommendation.boolean_parser import compile_boolean_query
        from task_features import service as tf_service
        from visualization import service as viz_service

        # 1. Boolean parser has:subtasks filters deleted subtasks
        sql, _ = compile_boolean_query("has:subtasks")
        assert "is_deleted = FALSE" in sql

        # 2. TaskFeatures raises TaskNotFound if deleted
        with patch.object(tf_service.db, "afetchone", new=AsyncMock(return_value=None)) as mock_tf:
            with pytest.raises(tf_service.TaskNotFound):
                await tf_service.get_accessible_task(42, "u1")
            assert "is_deleted=FALSE" in mock_tf.call_args.args[0]

        # 3. Dedup excludes soft-deleted tasks
        with patch.object(db, "fetchall", new=AsyncMock(return_value=[])) as mock_dd:
            await find_potential_duplicate("Launch API", "u1")
            assert "is_deleted = FALSE" in mock_dd.call_args.args[0]

        # 4. Automation escalation & SLA exclude soft-deleted tasks
        with patch.object(auto_engine.db, "fetchall", new=AsyncMock(return_value=[])) as mock_ae:
            await auto_engine.get_escalation_status("g1")
            assert "is_deleted = FALSE" in mock_ae.call_args.args[0]

        # 5. Visualization excludes soft-deleted tasks
        with (
            patch.object(viz_service.db, "fetchone", new=AsyncMock(return_value={"sprint_id": 1, "name": "S1", "total_points": 10})),
            patch.object(viz_service.db, "fetchall", new=AsyncMock(return_value=[])) as mock_viz,
        ):
            await viz_service.get_sprint_burndown_data(1)
            assert "is_deleted = FALSE" in mock_viz.call_args.args[0]

        # 6. Bulk picker excludes soft-deleted tasks
        cog = BulkActionsCog(MagicMock())
        inter = MagicMock()
        inter.user.id = 123
        inter.response.defer = AsyncMock()
        inter.followup.send = AsyncMock()
        with (
            patch("discord_native.bulk_cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("discord_native.bulk_cog.ensure_user", new=AsyncMock()),
            patch.object(db, "afetchall", new=AsyncMock(return_value=[])) as mock_bulk,
        ):
            await cog._open_picker(inter, "done")
            assert "is_deleted = FALSE" in mock_bulk.call_args.args[0]


class TestDoubleEmojiAndDMFixes:
    @pytest.mark.asyncio
    async def test_no_double_emoji_prefixes_in_embeds(self) -> None:
        from handlers.task_views import _build_overdue_embed_and_view, _build_today_embed_and_view

        list_embed = build_task_list_embed([], 1, 1, "th", "UTC", "รอดำเนินการ")
        assert list_embed.title is not None
        assert "📋 📋" not in list_embed.title

        stats_embed = build_stats_embed({"total": 0, "done": 0, "pending": 0, "overdue": 0, "high_done": 0}, "en", "User")
        assert stats_embed.title is not None
        assert "📊 📊" not in stats_embed.title

        with (
            patch("utils.helpers.get_user_display_mode", new=AsyncMock(return_value="standard")),
            patch.object(db, "afetchall", new=AsyncMock(return_value=[])),
            patch.object(db, "afetchone", new=AsyncMock(return_value={"c": 0})),
        ):
            today_embed, _ = await _build_today_embed_and_view("u1", "th", "Asia/Bangkok")
            assert "📅 📅" not in (today_embed.title or "")

            overdue_embed, _ = await _build_overdue_embed_and_view("u1", "th", "Asia/Bangkok")
            assert "🚨 🚨" not in (overdue_embed.title or "")

    @pytest.mark.asyncio
    async def test_no_duplicate_dm_echo_when_already_in_dm(self) -> None:
        from handlers.task_views import AddTaskModal

        modal = AddTaskModal("en", priority=1)
        modal.task_name._value = "Study Linear Algebra"
        modal.deadline._value = "+2d"
        modal.description._value = ""
        modal.tags._value = ""

        dm_inter = MagicMock(spec=discord.Interaction)
        dm_inter.guild = None
        dm_inter.message = None
        dm_inter.user = MagicMock(id=555)
        dm_inter.response = MagicMock()
        dm_inter.response.send_message = AsyncMock()

        created_row = {
            "task_id": 88,
            "task": "Study Linear Algebra",
            "deadline": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
            "priority": 1,
            "status": "Pending",
            "owner_id": "555",
            "is_pinned": 0,
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        }

        with (
            patch("handlers.task_views.get_user_lang", new=AsyncMock(return_value="en")),
            patch("handlers.task_views.get_user_timezone", new=AsyncMock(return_value="UTC")),
            patch("handlers.task_views.ensure_user", new=AsyncMock()),
            patch("handlers.task_views.check_duplicate_task", new=AsyncMock(return_value=None)),
            patch("handlers.task_views._send_dm", new=AsyncMock()) as mock_send_dm,
            patch.object(db, "afetchone", new=AsyncMock(side_effect=[{"task_id": 88}, created_row])),
            patch.object(db, "alog_action", new=AsyncMock()),
            patch.object(db, "invalidate_stats"),
        ):
            await modal.on_submit(dm_inter)

        mock_send_dm.assert_not_awaited()



# ─────────────────────────────────────────────────────────────────────────────
# Round 2 Bugfix Regression Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestRound2ViewAndDatetimeFixes:
    @pytest.mark.asyncio
    async def test_retro_dot_vote_select_stores_lang(self) -> None:
        from agile.models import RetroCard
        from agile.views import RetroDotVoteSelect

        card = RetroCard(retro_id=1, sprint_id=2, column_type="well", content="Great sprint", votes=0)
        sel = RetroDotVoteSelect(2, [card], lang="en")
        assert sel.lang == "en"

    @pytest.mark.asyncio
    async def test_quick_done_no_nameerror_for_pending_signoff(self) -> None:
        from assignments.models import SignoffResult
        from handlers.task_views import _QuickActionButtons

        view = _QuickActionButtons(task_id=55, uid="u1", lang="en", tz_name="UTC", row_data={"task": "Shared Task"})
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=999, roles=[])
        inter.guild = None
        inter.response = MagicMock()
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()

        with (
            patch("assignments.service.is_user_assigned_to_task", new=AsyncMock(return_value=True)),
            patch.object(db, "afetchone", new=AsyncMock(return_value={"task": "Shared Task", "status": "Pending", "is_deleted": False})),
            patch("routine_workflows.service.get_pending_checklists", new=AsyncMock(return_value=[])),
            patch("assignments.service.get_assignment_summary", new=AsyncMock(return_value=MagicMock(role_ids=[]))),
            patch(
                "assignments.service.handle_task_completion_attempt",
                new=AsyncMock(return_value=SignoffResult(task_id=55, completed=False, mode="all_signoff", signed_users=["999"], pending_users=["100"])),
            ),
        ):
            await view.quick_done.callback(inter)

        inter.followup.send.assert_awaited_once()
        sent = inter.followup.send.call_args.args[0]
        assert "100" in sent

    @pytest.mark.asyncio
    async def test_agile_cog_poker_start_awaits_service_and_checks_guild(self) -> None:
        from agile import service as agile_service
        from agile.cog import AgileCog
        from collaboration.service import ProjectNotFound

        bot = MagicMock()
        cog = AgileCog(bot)
        inter = MagicMock(spec=discord.Interaction)
        inter.guild = MagicMock(id=777)
        inter.user = MagicMock(id=123)
        inter.response = MagicMock()
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()

        with (
            patch("agile.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("agile.cog.ensure_user", new=AsyncMock()),
            patch.object(db, "fetchone", new=AsyncMock(return_value={"task_id": 12, "task": "Poker Task", "owner_id": "123", "project_id": None, "guild_id": "777"})),
            patch.object(agile_service, "start_poker", new=AsyncMock(return_value=MagicMock(task_id=12, task_title="Poker Task", votes={}, is_revealed=False, voter_count=0, host_id="123"))) as mock_poker,
        ):
            await cog.poker_start.callback(cog, inter, task_id=12)
            mock_poker.assert_awaited_once_with(12, "123", guild_id="777", title="Poker Task")

        # Cross-guild sprint_view blocked
        inter.followup.send.reset_mock()
        with (
            patch("agile.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch.object(agile_service, "get_sprint", new=AsyncMock(return_value=MagicMock(sprint_id=9, project_id=99))),
            patch("agile.cog.collab_service.get_project", new=AsyncMock(side_effect=ProjectNotFound(99))),
        ):
            await cog.sprint_view.callback(cog, inter, sprint_id=9)
            inter.followup.send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_text_deadline_parsed_in_cpm_events_forum_and_roadmap(self) -> None:
        from cpm_roadmap import cpm_engine, roadmap_service
        from collaboration import events_service, forum_service

        past_iso = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        created_naive = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=5)

        # 1. CPM handles TEXT ISO deadlines & naive created_at
        with patch.object(
            db,
            "afetchone",
            new=AsyncMock(return_value={"project_id": 1, "name": "Proj", "created_at": created_naive}),
        ), patch.object(
            db,
            "afetchall",
            new=AsyncMock(
                side_effect=[
                    [{"task_id": 1, "task": "Task A", "status": "Pending", "estimated_hours": None, "deadline": past_iso, "created_at": created_naive}],
                    [],
                ]
            ),
        ):
            res = await cpm_engine.calculate_project_cpm(1)
            assert res.is_at_risk is True
            assert res.critical_path == [1]

        # 2. Roadmap predict_milestone_health fallback uses timedelta instead of int subtraction
        ms_row = {
            "milestone_id": 9,
            "project_id": 1,
            "title": "Alpha",
            "target_date": datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=10),
            "status": "active",
            "total_tasks": 2,
            "completed_tasks": 1,
            "total_points": 5,
            "completed_points": 2,
        }
        with (
            patch.object(db, "afetchone", new=AsyncMock(side_effect=[ms_row, None])),
            patch.object(db, "afetchall", new=AsyncMock(return_value=[])),
        ):
            health = await roadmap_service.predict_milestone_health(9)
            assert health.milestone_id == 9

        # 3. Events sync parses TEXT ISO deadlines on P6/P7 tasks without AttributeError
        fake_guild = MagicMock(spec=discord.Guild)
        fake_guild.id = 123
        fake_guild.scheduled_events = []
        fake_guild.create_scheduled_event = AsyncMock(return_value=MagicMock(id=999))
        future_iso = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
        with (
            patch.object(db, "fetchone", new=AsyncMock(return_value={"project_id": 1, "name": "Proj", "emoji": "🚀"})),
            patch.object(
                db,
                "fetchall",
                new=AsyncMock(
                    side_effect=[
                        [],
                        [],
                        [{"task_id": 7, "task": "Critical Task", "priority": 7, "deadline": future_iso}],
                    ]
                ),
            ),
            patch.object(db, "execute", new=AsyncMock()),
        ):
            sync_res = await events_service.sync_project_events(1, fake_guild)
            assert sync_res["created"] == 1

        # 4. Forum sync parses TEXT ISO deadlines & includes is_deleted = FALSE
        fake_forum = MagicMock(spec=discord.ForumChannel)
        fake_forum.id = 888
        fake_forum.available_tags = []
        fake_forum.create_tag = AsyncMock(return_value=MagicMock(name="tag"))
        fake_forum.create_thread = AsyncMock(return_value=MagicMock(id=777, jump_url="https://discord.com/t/777"))
        fake_bot = MagicMock()
        fake_bot.get_channel = MagicMock(return_value=fake_forum)
        with (
            patch.object(
                db,
                "fetchone",
                new=AsyncMock(
                    side_effect=[
                        {"project_id": 1, "forum_channel_id": "888", "is_active": True},
                        {"task_id": 1, "task": "Forum Task", "status": "Pending", "priority": 2, "description": "desc", "deadline": future_iso},
                        None,
                    ]
                ),
            ) as mock_forum_fetch,
            patch.object(db, "execute", new=AsyncMock()),
        ):
            url = await forum_service.sync_task_to_forum(1, 1, fake_bot)
            assert url == "https://discord.com/t/777"
            task_sql = mock_forum_fetch.call_args_list[1].args[0]
            assert "is_deleted = FALSE" in task_sql


class TestRound2PermissionsSignoffAndI18n:
    @pytest.mark.asyncio
    async def test_complete_personal_task_allows_assignees(self) -> None:
        from gamification import service as gam_service

        mock_conn = MagicMock()
        mock_conn.fetchrow = AsyncMock(
            return_value={
                "task_id": 10,
                "task": "Assigned work",
                "priority": 1,
                "deadline": None,
                "project_id": None,
                "guild_id": None,
                "completed_at": datetime.now(timezone.utc),
                "owner_id": "owner_1",
            }
        )
        mock_conn.execute = AsyncMock()
        mock_conn.transaction = MagicMock(return_value=AsyncMock())
        mock_conn.transaction.return_value.__aenter__ = AsyncMock()
        mock_conn.transaction.return_value.__aexit__ = AsyncMock()

        mock_acquire = MagicMock()
        mock_acquire.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_acquire.return_value.__aexit__ = AsyncMock()

        with (
            patch("gamification.service.db.acquire", mock_acquire),
            patch("gamification.service._record_completion", new=AsyncMock(return_value=[])),
            patch("gamification.service.db.invalidate_stats") as mock_inv,
        ):
            res = await gam_service.complete_personal_task(10, "assignee_2", allow_assigned=True)
            assert res == []
            assert mock_inv.call_count == 2

    @pytest.mark.asyncio
    async def test_cross_guild_admin_escalation_blocked(self) -> None:
        from assignments import service as assign_service
        from collaboration.service import ProjectNotFound
        from routine_workflows import service as routine_service

        # Guild admin in guild B trying to manage someone else's personal task
        with pytest.raises(assign_service.AssignmentPermissionError):
            await assign_service._require_manage_permission(
                {"task_id": 1, "owner_id": "victim", "project_id": None, "guild_id": None},
                actor_id="attacker_admin",
                guild_id="guild_B",
                is_guild_admin=True,
            )

        # Guild admin in guild B trying to apply DoD template to guild A's project task
        with (
            patch.object(db, "afetchone", new=AsyncMock(return_value={"task_id": 2, "owner_id": "victim", "project_id": 99, "guild_id": "guild_A"})),
            patch("collaboration.service.get_project", new=AsyncMock(side_effect=ProjectNotFound(99))),
        ):
            with pytest.raises(PermissionError):
                await routine_service.apply_checklist_template(
                    2, "Code Review DoD", "attacker_admin", guild_id="guild_B", is_guild_admin=True
                )

    @pytest.mark.asyncio
    async def test_kudos_ignores_foreign_guild_task_and_estimation_filters_guild(self) -> None:
        from kudos import service as kudos_service
        from time_tracking import service as tt_service

        now = datetime.now(timezone.utc)
        inserted = {
            "kudos_id": 5,
            "guild_id": "G1",
            "from_user_id": "U1",
            "to_user_id": "U2",
            "task_id": None,
            "reason": "Thanks",
            "points": 30,
            "created_at": now,
        }
        with (
            patch.object(
                db,
                "fetchone",
                side_effect=[
                    {"count": 0},
                    {"task": "Secret Foreign Task", "owner_id": "U999", "guild_id": "G_OTHER"},
                    inserted,
                ],
            ),
            patch("kudos.service.award_exp", new=AsyncMock()),
        ):
            k = await kudos_service.send_kudos("G1", "U1", "U2", "Thanks", task_id=999)
            assert k.task_title is None

        with patch.object(db, "fetchall", new=AsyncMock(return_value=[])) as mock_tt:
            await tt_service.calculate_estimation_accuracy(guild_id="G1")
            assert "t.guild_id" in mock_tt.call_args.args[0]

    @pytest.mark.asyncio
    async def test_automation_and_focus_voice_require_manage_permissions(self) -> None:
        from automation.cog import AutomationCog
        from focus.cog import FocusCog

        bot = MagicMock()
        bot.loop = MagicMock()
        auto_cog = AutomationCog.__new__(AutomationCog)
        auto_cog.bot = bot

        non_admin_member = MagicMock(spec=discord.Member)
        non_admin_member.id = 123
        non_admin_member.guild_permissions = discord.Permissions.none()

        inter = MagicMock(spec=discord.Interaction)
        inter.user = non_admin_member
        inter.guild_id = 111
        inter.guild = MagicMock(id=111)
        inter.response = MagicMock()
        inter.response.send_message = AsyncMock()
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()

        with (
            patch("automation.cog.ensure_user", new=AsyncMock()),
            patch("automation.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("automation.cog.engine.create_rule", new=AsyncMock()) as mock_create,
        ):
            choice = MagicMock(value="task_created")
            await _cb(auto_cog.auto_create)(auto_cog, inter, "Test Rule", choice)
            mock_create.assert_not_awaited()
            inter.response.send_message.assert_awaited_once()

        focus_cog = FocusCog.__new__(FocusCog)
        focus_cog.bot = bot
        inter.response.send_message.reset_mock()
        with (
            patch("focus.cog.ensure_user", new=AsyncMock()),
            patch("focus.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("focus.cog.voice_service.bind_voice_room", new=AsyncMock()) as mock_bind,
        ):
            await _cb(focus_cog.voice_bind)(focus_cog, inter, MagicMock(spec=discord.VoiceChannel, id=55))
            mock_bind.assert_not_awaited()
            inter.response.send_message.assert_awaited_once()

    def test_i18n_placeholders_render_cleanly(self) -> None:
        from locales.i18n import t

        for lang in ("th", "en"):
            ev_msg = t("proj_events_synced", lang, count=3, project_id=1, created=2, updated=1)
            assert "{count}" not in ev_msg
            fm_msg = t("proj_forum_mode_enabled", lang, forum="<#123>", project_id=1, tag_count=4)
            assert "{forum}" not in fm_msg
            err_msg = t("err_input_invalid", lang, detail="0-100")
            assert "{detail}" not in err_msg


# ─────────────────────────────────────────────────────────────────────────────
# Round 3 Bugfix Regression Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestRound3SchemaEmbedAndSecurityFixes:
    @pytest.mark.asyncio
    async def test_sprints_table_and_completed_points_aggregation_in_viz_and_routine(self) -> None:
        from visualization import service as viz_service

        now_utc = datetime.now(timezone.utc)
        # Real DB sprint row has no total_points or completed_points column
        sprint_row = {
            "sprint_id": 7,
            "name": "Sprint 7",
            "start_date": now_utc - timedelta(days=2),
            "end_date": now_utc + timedelta(days=5),
            "status": "active",
        }
        tasks = [
            {"task_id": 1, "status": "Completed", "story_points": 8},
            {"task_id": 2, "status": "Pending", "story_points": 12},
        ]
        with (
            patch.object(viz_service.db, "fetchone", new=AsyncMock(return_value=sprint_row)) as mock_one,
            patch.object(viz_service.db, "fetchall", new=AsyncMock(return_value=tasks)),
        ):
            data = await viz_service.get_sprint_burndown_data(7)
            assert data is not None
            assert "FROM sprints" in mock_one.call_args.args[0]
            assert "project_sprints" not in mock_one.call_args.args[0]
            assert data["total_points"] == 20.0
            # Remaining points on latest day should reflect 20 - 8 = 12
            assert data["actual_burn"][-1] == 12.0

            cfd = await viz_service.get_sprint_cfd_data(7)
            assert cfd is not None
            assert "FROM sprints" in mock_one.call_args.args[0]

        with (
            patch.object(viz_service.db, "fetchone", new=AsyncMock(return_value={"name": "P1"})),
            patch.object(viz_service.db, "fetchall", new=AsyncMock(return_value=[])) as mock_vel,
        ):
            await viz_service.get_project_velocity_history(1)
            sql_vel = mock_vel.call_args.args[0]
            assert "FROM sprints" in sql_vel
            assert "project_sprints" not in sql_vel
            assert "story_points" in sql_vel

    @pytest.mark.asyncio
    async def test_privacy_delete_my_data_uses_saved_filters_owner_id(self) -> None:
        from privacy import service as privacy_service

        executed_sqls: list[str] = []

        async def _capture_exec(sql: str, params=()):
            executed_sqls.append(sql)
            return "DELETE 1"

        with (
            patch.object(privacy_service.db, "afetchall", new=AsyncMock(return_value=[])),
            patch.object(privacy_service.db, "afetchone", new=AsyncMock(return_value={"user_id": "u1"})),
            patch.object(privacy_service.db, "aexecute", side_effect=_capture_exec),
            patch.object(privacy_service.db, "alog_action", new=AsyncMock()),
            patch.object(privacy_service.db, "invalidate_stats"),
            patch.object(privacy_service.db.user_cache, "invalidate"),
            patch.object(privacy_service.db.query_cache, "invalidate_all"),
        ):
            await privacy_service.execute_gdpr_deletion("u1")

        saved_filter_deletes = [s for s in executed_sqls if "saved_filters" in s]
        assert saved_filter_deletes == ["DELETE FROM saved_filters WHERE owner_id=$1"]

    def test_build_search_embed_non_empty_field_name_and_chunks_over_1024_chars(self) -> None:
        from search_recommendation.models import SearchResult, SearchResultPage, SortBy
        from search_recommendation.views import build_search_embed

        items = [
            SearchResult(
                task_id=i,
                task="A" * 55,
                deadline="2099-12-31T23:59:00+00:00",
                priority=5,
                status="Pending",
                tags=None,
                description=None,
                note=None,
                owner_id="u1",
                guild_id=None,
                project_id=None,
                is_pinned=1,
                created_at=None,
                updated_at=None,
                completed_at=None,
                rank_score=0.95,
                snippet="B" * 70,
            )
            for i in range(1, 20)
        ]
        page = SearchResultPage(
            items=items,
            total=19,
            page=1,
            page_size=20,
            total_pages=1,
            query_text="test",
            sort_by=SortBy.RELEVANCE,
        )
        embed = build_search_embed(page, "en", "UTC")
        assert len(embed.fields) >= 2
        for f in embed.fields:
            assert f.name is not None and len(f.name) >= 1
            assert f.value is not None and len(f.value) <= 1024

    def test_query_builder_filters_private_tasks_in_guild_scope(self) -> None:
        from search_recommendation.models import SearchFilter, SortBy
        from search_recommendation.query_builder import SqlQueryBuilder

        qb = SqlQueryBuilder()
        sql_search, _ = qb.build_filter_query(
            search_filter=SearchFilter(guild_id="g1"),
            sort_by=SortBy.RELEVANCE,
            page=1,
            page_size=10,
        )
        assert "COALESCE(t.is_private, FALSE) = FALSE" in sql_search

        sql_rec, params_rec = qb.build_recommendation_candidates_query("u1", "g1", limit=25)
        assert "COALESCE(t.is_private, FALSE) = FALSE" in sql_rec
        assert "u1" in params_rec

    @pytest.mark.asyncio
    async def test_task_action_view_blocks_unauthorized_files_checklist_and_fields(self) -> None:
        from handlers.task_views import TaskActionView

        view = TaskActionView(task_id=99, uid="owner_1", lang="en")
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=22222)
        inter.guild = None
        inter.response = MagicMock()
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()

        personal_row = {
            "task_id": 99,
            "task": "Owner Task",
            "owner_id": "owner_1",
            "project_id": None,
            "guild_id": None,
            "is_deleted": False,
        }
        with (
            patch("handlers.task_views.get_user_lang", new=AsyncMock(return_value="en")),
            patch.object(db, "afetchone", new=AsyncMock(return_value=personal_row)),
            patch("assignments.service.is_user_assigned_to_task", new=AsyncMock(return_value=False)),
        ):
            await view.view_checklist.callback(inter)
            assert inter.followup.send.await_count == 1
            inter.followup.send.reset_mock()

            await view.view_files.callback(inter)
            assert inter.followup.send.await_count == 1

    @pytest.mark.asyncio
    async def test_reaction_quick_complete_restricts_to_owner_or_assignee(self) -> None:
        from discord_native.reaction_cog import ReactionCog

        bot = MagicMock()
        bot.user = MagicMock(id=111)
        cog = ReactionCog(bot)

        msg = MagicMock()
        msg.author.id = 111
        embed = discord.Embed(title="Task #42", description="Do work")
        msg.embeds = [embed]
        msg.add_reaction = AsyncMock()

        ch = MagicMock()
        ch.fetch_message = AsyncMock(return_value=msg)
        bot.get_channel.return_value = ch

        payload = MagicMock()
        payload.channel_id = 10
        payload.message_id = 20

        with patch.object(db, "execute", new=AsyncMock(return_value="UPDATE 0")) as mock_exec:
            await cog._handle_quick_complete(payload, "intruder_99")
            sql_called = mock_exec.call_args.args[0]
            assert "OR is_private = FALSE" not in sql_called
            assert "is_deleted = FALSE" in sql_called
            assert "owner_id = $2" in sql_called

    @pytest.mark.asyncio
    async def test_agile_convert_action_items_populates_guild_id_and_uses_sql_now(self) -> None:
        from agile import service as agile_service

        with (
            patch.object(
                agile_service.db,
                "afetchall",
                new=AsyncMock(return_value=[{"content": "Fix flaky CI"}]),
            ),
            patch.object(
                agile_service.db,
                "afetchone",
                new=AsyncMock(return_value={"guild_id": "guild_777"}),
            ),
            patch.object(agile_service.db, "aexecute", new=AsyncMock()) as mock_exec,
            patch.object(agile_service.db, "invalidate_stats"),
            patch.object(agile_service.db.query_cache, "invalidate_table"),
        ):
            count = await agile_service.convert_action_items_to_tasks(1, 10, "u1")
            assert count == 1
            sql_insert, params = mock_exec.call_args.args
            assert "guild_id" in sql_insert
            assert "NOW()" in sql_insert
            assert params == ("Fix flaky CI", 10, "guild_777", "u1")

    @pytest.mark.asyncio
    async def test_recovery_blocks_cross_guild_admin_and_other_users_personal_tasks(self) -> None:
        from recovery import service as recovery_service

        personal_deleted = {
            "task_id": 50,
            "task": "Secret DM Task",
            "owner_id": "victim_1",
            "project_id": None,
            "guild_id": None,
            "parent_task_id": None,
            "is_deleted": True,
            "deleted_at": datetime.now(timezone.utc).isoformat(),
        }
        with patch.object(recovery_service.db, "afetchone", new=AsyncMock(return_value=personal_deleted)):
            ok, key, _ = await recovery_service.restore_task(
                50, "attacker_admin", is_guild_admin=True, guild_id="attacker_guild"
            )
            assert ok is False
            assert key == "permission_denied"

            purged = await recovery_service.hard_delete_trash(
                50, "attacker_admin", is_guild_admin=True, guild_id="attacker_guild"
            )
            assert purged is False


# ─────────────────────────────────────────────────────────────────────────────
# Round 4 (/done Self-Deadlock, Timeout Retry Cap & QuickAction Ownership) Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestCommandDoneDeadlockAndResilienceFixes:
    @pytest.mark.asyncio
    async def test_complete_personal_task_awards_exp_only_after_transaction_commits(self) -> None:
        from contextlib import asynccontextmanager
        from gamification import service as gam_service

        in_transaction = False
        exp_called_outside_tx = False

        class _TxTrackedConn:
            @asynccontextmanager
            async def transaction(self):
                nonlocal in_transaction
                in_transaction = True
                try:
                    yield
                finally:
                    in_transaction = False

            async def fetchrow(self, query: str, *params):
                if "UPDATE tasks" in query:
                    return {
                        "task_id": 28,
                        "task": "SPD445 - Business plan report",
                        "priority": 5,
                        "deadline": "2026-12-01T12:00:00+00:00",
                        "project_id": None,
                        "guild_id": "g1",
                        "completed_at": datetime.now(timezone.utc),
                        "owner_id": "u1",
                    }
                if "FROM users WHERE user_id=$1 FOR UPDATE" in query:
                    return {
                        "timezone": "Asia/Bangkok",
                        "streak_days": 3,
                        "streak_last_completion": None,
                        "streak_freeze_tokens": 0,
                        "vacation_until": None,
                    }
                if "INSERT INTO user_achievements" in query:
                    return None
                return None

            async def execute(self, query: str, *params):
                return "UPDATE 1"

            async def fetchval(self, query: str, *params):
                return True

        @asynccontextmanager
        async def _fake_acquire():
            yield _TxTrackedConn()

        async def _check_award_exp(uid: str, exp: int, reason: str = ""):
            nonlocal exp_called_outside_tx
            assert in_transaction is False, "award_exp must NOT run while conn.transaction() holds FOR UPDATE lock!"
            exp_called_outside_tx = True
            return {"exp_awarded": exp, "did_level_up": False}

        async def _check_quest_contrib(gid: str, uid: str):
            assert in_transaction is False, "record_task_contribution must NOT run inside conn.transaction()!"
            return None

        with (
            patch.object(gam_service.db, "acquire", side_effect=_fake_acquire),
            patch.object(gam_service, "award_exp", side_effect=_check_award_exp),
            patch("quests.service.record_task_contribution", side_effect=_check_quest_contrib),
            patch.object(gam_service.db, "invalidate_stats"),
            patch.object(gam_service.db.query_cache, "invalidate_tables"),
        ):
            res = await gam_service.complete_personal_task(28, "u1", allow_assigned=True)
            assert res == []
            assert exp_called_outside_tx is True

    @pytest.mark.asyncio
    async def test_db_execute_caps_timeout_error_retries_and_formats_blank_exc_name(self) -> None:
        mock_pool = MagicMock()
        mock_conn = MagicMock()
        mock_conn.execute = AsyncMock(side_effect=TimeoutError())

        class _PoolAcquireCtx:
            async def __aenter__(self):
                return mock_conn

            async def __aexit__(self, exc_type, exc, tb):
                return False

        mock_pool.acquire = MagicMock(return_value=_PoolAcquireCtx())

        assert db._format_exc(TimeoutError()) == "TimeoutError"
        assert db._max_attempts_for_error(TimeoutError()) == 2

        with (
            patch.object(db, "_pool", mock_pool),
            patch.object(db, "_retry_delay", return_value=0.001),
        ):
            with pytest.raises(TimeoutError):
                await db.execute("INSERT INTO users (user_id) VALUES ($1) ON CONFLICT (user_id) DO NOTHING", "u1")

        # Must stop after 2 attempts (1 retry) instead of hanging for 5 attempts (150s)
        assert mock_conn.execute.await_count == 2

    @pytest.mark.asyncio
    async def test_done_command_in_dm_sends_both_ephemeral_and_persistent_message_and_reuses_summary(self) -> None:
        from assignments.models import AssignmentSummary
        from handlers.tasks_cog import TasksCog

        cog = TasksCog(MagicMock())
        dm_inter = MagicMock(spec=discord.Interaction)
        dm_inter.user = MagicMock(id=777, roles=[])
        dm_inter.guild = None
        dm_inter.response = MagicMock()
        dm_inter.response.defer = AsyncMock()
        dm_inter.followup = MagicMock()
        dm_inter.followup.send = AsyncMock()

        task_row = {
            "task": "SPD445 - Public Health Policy",
            "status": "Pending",
            "owner_id": "777",
            "is_deleted": False,
        }
        fake_summary = AssignmentSummary(task_id=34, assignment_mode="first_wins")

        with (
            patch("handlers.tasks_cog.get_user_lang", new=AsyncMock(return_value="th")),
            patch.object(db, "afetchone", new=AsyncMock(return_value=task_row)),
            patch("routine_workflows.service.get_pending_checklists", new=AsyncMock(return_value=[])),
            patch("assignments.service.get_assignment_summary", new=AsyncMock(return_value=fake_summary)) as mock_sum,
            patch.object(gamification_service := __import__("gamification.service", fromlist=["complete_personal_task"]), "complete_personal_task", new=AsyncMock(return_value=[])),
            patch.object(db, "alog_action", new=AsyncMock()),
            patch("handlers.tasks_cog._send_dm", new=AsyncMock()) as mock_send_dm,
        ):
            await cog.done.callback(cog, dm_inter, task_id=34, force=False)

        # get_assignment_summary called only once (reused by handle_task_completion_attempt)
        assert mock_sum.await_count == 1
        # Sends both the ephemeral slash-command followup AND the persistent non-ephemeral DM embed
        dm_inter.response.defer.assert_awaited_once_with(ephemeral=True)
        dm_inter.followup.send.assert_awaited_once()
        mock_send_dm.assert_awaited_once()
        assert mock_send_dm.call_args.kwargs["embed"].title.startswith("✅")

    @pytest.mark.asyncio
    async def test_quick_action_buttons_prevent_assignee_from_pinning_or_snoozing_owners_task(self) -> None:
        from handlers.task_views import _QuickActionButtons

        view = _QuickActionButtons(
            task_id=88,
            uid="assignee_2",
            lang="en",
            tz_name="UTC",
            row_data={"task": "Shared Task", "owner_id": "owner_1"},
        )
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id="assignee_2")
        inter.response = MagicMock()
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()

        with (
            patch.object(
                db,
                "afetchone",
                new=AsyncMock(return_value={"owner_id": "owner_1", "is_pinned": 0, "deadline": "2026-12-01T00:00:00+00:00", "is_deleted": False}),
            ),
            patch.object(db, "aexecute", new=AsyncMock()) as mock_exec,
        ):
            await view.quick_pin.callback(inter)
            mock_exec.assert_not_awaited()

            await view.quick_snooze.callback(inter)
            mock_exec.assert_not_awaited()


# ─────────────────────────────────────────────────────────────────────────────
# Round 4 System-Wide Audit Bugfix Tests (7 Categories)
# ─────────────────────────────────────────────────────────────────────────────

class TestRound4SystemWideBugfixes:
    @pytest.mark.asyncio
    async def test_janitor_archive_completed_tasks_excludes_generated_search_vector(self) -> None:
        from recovery import janitor

        async def _fake_fetchall(sql: str, params=()):
            if "SELECT task_id FROM tasks" in sql:
                return [{"task_id": 101}]
            if "information_schema.columns" in sql:
                assert "is_generated" in sql
                assert "tasks_archive" in sql
                return [
                    {"column_name": "task_id"},
                    {"column_name": "task"},
                    {"column_name": "search_vector"},
                    {"column_name": "archived_at"},
                ]
            if "DELETE FROM tasks" in sql:
                return [{"task_id": 101}]
            return []

        with (
            patch.object(janitor.db, "afetchall", side_effect=_fake_fetchall),
            patch.object(janitor.db, "aexecute", new=AsyncMock()) as mock_exec,
            patch.object(janitor.db.query_cache, "invalidate_tables"),
        ):
            count = await janitor.archive_completed_tasks(days=90)
            assert count == 1
            insert_sql = mock_exec.call_args_list[0].args[0]
            assert "INSERT INTO tasks_archive (task_id, task, archived_at)" in insert_sql
            assert "search_vector" not in insert_sql

    @pytest.mark.asyncio
    async def test_assign_task_handles_none_wip_limit_without_type_error(self) -> None:
        from collaboration import service as collab_service

        fake_task = MagicMock(
            task_id=55,
            task="Implement OAuth",
            status="Pending",
            project_id=10,
            guild_id="g1",
        )

        with (
            patch.object(collab_service, "get_project", new=AsyncMock(return_value=MagicMock(owner_id="u1"))),
            patch.object(collab_service, "require_role", new=AsyncMock()),
            patch.object(collab_service, "get_project_task", new=AsyncMock(return_value=fake_task)),
            patch.object(collab_service, "_get_incomplete_task_blockers", new=AsyncMock(return_value=[])),
            patch("utils.helpers.ensure_user", new=AsyncMock()),
            patch.object(collab_service, "get_project_wip_limit", new=AsyncMock(return_value=None)),
            patch.object(collab_service.db, "execute", new=AsyncMock()),
            patch.object(collab_service.db, "fetchone", new=AsyncMock(return_value={"estimated_hours": 0})),
            patch.object(collab_service.db.query_cache, "invalidate_tables"),
            patch.object(collab_service, "log_activity", new=AsyncMock()),
            patch("time_tracking.service.check_burnout_shield", new=AsyncMock(return_value={"exceeded": False})),
        ):
            res_task = await collab_service.assign_task(55, 10, "g1", "u2", "u1")
            assert res_task.task_id == 55

    @pytest.mark.asyncio
    async def test_import_tasks_converts_is_pinned_to_int_and_fills_none_deadline(self) -> None:
        from discord import app_commands
        from task_import.cog import TaskImportCog
        from task_import.service import ImportedTask

        cog = TaskImportCog()
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=12345)
        inter.response = MagicMock()
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()

        attachment = MagicMock(spec=discord.Attachment)
        attachment.size = 120
        attachment.filename = "tasks.csv"
        attachment.read = AsyncMock(return_value=b"task\nSample")

        choice = app_commands.Choice(name="Leave deadline empty", value="no_deadline")
        parsed = [
            ImportedTask(
                task="Sample Task",
                deadline=None,
                priority=3,
                status="Pending",
                recurring="none",
                tags="work",
                description="desc",
                is_pinned=True,
            )
        ]

        with (
            patch("task_import.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("task_import.cog.get_user_timezone", new=AsyncMock(return_value="UTC")),
            patch("task_import.cog.parse_import_file", return_value=parsed),
            patch("task_import.cog.ensure_user", new=AsyncMock()),
            patch.object(db, "aexecute_batch", new=AsyncMock()) as mock_batch,
            patch.object(db, "invalidate_stats"),
            patch.object(db, "alog_action", new=AsyncMock()),
        ):
            await cog.import_tasks.callback(cog, inter, attachment, choice)
            mock_batch.assert_awaited_once()
            statements = mock_batch.call_args.args[0]
            _, params = statements[0]
            # params[1] preserves None under no_deadline; params[7] is is_pinned (must be int 1, not bool)
            assert params[1] is None
            assert params[7] == 1 and type(params[7]) is int

    @pytest.mark.asyncio
    async def test_stats_estimation_and_timesheet_enforce_tenant_and_privacy_isolation(self) -> None:
        from handlers.tasks_cog import TasksCog
        from time_tracking import service as tt_service

        cog = TasksCog(MagicMock())
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=111)
        inter.guild_id = 999
        inter.guild = MagicMock(name="Guild 999")
        inter.response = MagicMock()
        inter.response.send_message = AsyncMock()
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()

        from types import SimpleNamespace
        with (
            patch("handlers.tasks_cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=SimpleNamespace(guild_id="999", owner_id="111"))) as mock_get_proj,
            patch("time_tracking.service.calculate_estimation_accuracy", new=AsyncMock(return_value={"total_analyzed": 0})) as mock_calc,
            patch("time_tracking.views.build_estimation_analytics_embed", return_value=discord.Embed(title="Est")),
        ):
            await cog.stats_estimation.callback(cog, inter, project_id=7, member=None)
            mock_get_proj.assert_awaited_once_with(7, "999")
            inter.response.defer.assert_awaited_once_with(ephemeral=True)
            mock_calc.assert_awaited_once_with(
                project_id=7, user_id=None, guild_id="999", viewer_id="111", is_guild_admin=False
            )

        with patch.object(tt_service.db, "fetchall", new=AsyncMock(return_value=[])) as mock_fetchall:
            await tt_service.get_user_timesheet("target_u", period="week", guild_id="999", viewer_id="caller_u")
            sql_called, params_called = mock_fetchall.call_args.args
            assert "t.is_deleted = FALSE" in sql_called
            assert "t.guild_id = $3" in sql_called
            assert "COALESCE(t.is_private, FALSE) = FALSE" in sql_called
            assert params_called[0] == "target_u"
            assert params_called[2] == "999"

    @pytest.mark.asyncio
    async def test_soft_delete_stops_active_time_timers_and_admin_stats_excludes_deleted(self) -> None:
        from recovery import service as recovery_service

        row = {
            "task_id": 44,
            "task": "Timer Task",
            "owner_id": "u1",
            "project_id": None,
            "guild_id": None,
            "is_deleted": False,
        }
        with (
            patch.object(recovery_service.db, "afetchone", new=AsyncMock(return_value=row)),
            patch.object(recovery_service.db, "aexecute", new=AsyncMock()) as mock_exec,
            patch.object(recovery_service.db, "invalidate_stats"),
            patch.object(recovery_service.db.query_cache, "invalidate_tables") as mock_inv,
            patch.object(recovery_service.db, "alog_action", new=AsyncMock()),
        ):
            ok = await recovery_service.soft_delete_task(44, "u1")
            assert ok is True
            executed_sqls = [c.args[0] for c in mock_exec.call_args_list]
            assert any("DELETE FROM active_time_timers" in s for s in executed_sqls)
            mock_inv.assert_called_with(["tasks", "focus_sessions", "active_time_timers"])

    @pytest.mark.asyncio
    async def test_voice_room_loop_normalizes_naive_ends_at_and_standup_uses_utc_date(self) -> None:
        from focus.cog import FocusCog
        from standup import service as standup_service

        bot = MagicMock()
        cog_dummy = MagicMock(bot=bot)

        member = MagicMock(bot=False)
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.members = [member]
        bot.get_channel.return_value = channel

        naive_past = datetime(2020, 1, 1, 0, 0, 0)  # naive datetime
        room_row = {
            "channel_id": "555",
            "current_phase": "work",
            "phase_ends_at": naive_past,
            "break_minutes": 5,
            "work_minutes": 25,
            "current_round": 1,
            "chime_enabled": False,
        }
        with (
            patch("focus.voice_service.get_all_active_voice_rooms", new=AsyncMock(return_value=[room_row])),
            patch("focus.voice_service.update_room_phase", new=AsyncMock()) as mock_update_phase,
            patch("focus.voice_service.update_voice_channel_status", new=AsyncMock()),
        ):
            await FocusCog.voice_room_loop.coro(cog_dummy)
            mock_update_phase.assert_awaited_once()

        with patch.object(standup_service.db, "fetchall", new=AsyncMock(return_value=[])) as mock_fetchall:
            await standup_service.get_daily_standups("g1")
            _, params = mock_fetchall.call_args.args
            assert params[1] == datetime.now(timezone.utc).date()

    @pytest.mark.asyncio
    async def test_retro_convert_disables_button_and_saved_filter_hides_private_tasks(self) -> None:
        from agile.views import RetroBoardView
        from organization import service as org_service
        from organization.models import SavedFilter, SavedFilterCriteria

        view = RetroBoardView(sprint_id=1, project_id=2, lang="en")
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=101)
        inter.guild = MagicMock(id=500)
        inter.message = MagicMock()
        inter.message.edit = AsyncMock()
        inter.response = MagicMock()
        inter.response.send_message = AsyncMock()
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()

        from types import SimpleNamespace
        with (
            patch("collaboration.service.get_project", new=AsyncMock(return_value=SimpleNamespace(owner_id="101"))),
            patch("agile.service.convert_action_items_to_tasks", new=AsyncMock(return_value=2)),
        ):
            await view.btn_convert_actions.callback(inter)
            assert view.btn_convert_actions.disabled is True
            inter.message.edit.assert_awaited_once_with(view=view)

        sf = MagicMock(spec=SavedFilter)
        sf.criteria = SavedFilterCriteria(project_id=10)
        with patch.object(org_service.db, "afetchall", new=AsyncMock(return_value=[])) as mock_fetch:
            await org_service.execute_saved_filter(sf, user_id="u1", guild_id="g1")
            sql_called, params = mock_fetch.call_args.args
            assert "t.guild_id = $2" in sql_called
            assert "COALESCE(t.is_private, FALSE) = FALSE OR t.owner_id = $3" in sql_called
            assert params[:3] == (10, "g1", "u1")


# ─────────────────────────────────────────────────────────────────────────────
# Round 5 System-Wide Audit Bugfix Tests (7 Categories)
# ─────────────────────────────────────────────────────────────────────────────

class TestRound5SystemWideBugfixes:
    @pytest.mark.asyncio
    async def test_reaction_task_capture_sets_non_null_deadline(self) -> None:
        from discord_native.reaction_cog import ReactionCog

        bot = MagicMock()
        bot.user = MagicMock(id=111)
        user_mock = MagicMock()
        user_mock.send = AsyncMock()
        bot.get_user.return_value = user_mock

        msg = MagicMock()
        msg.clean_content = "Fix production webhook timeout"
        msg.attachments = []
        msg.jump_url = "https://discord.com/channels/1/2/3"

        ch = MagicMock(spec=discord.TextChannel)
        ch.fetch_message = AsyncMock(return_value=msg)
        bot.get_channel.return_value = ch

        payload = MagicMock()
        payload.channel_id = 2
        payload.message_id = 3

        cog = ReactionCog(bot)
        with (
            patch("discord_native.reaction_cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("discord_native.reaction_cog.ensure_user", new=AsyncMock()),
            patch.object(db, "fetchone", new=AsyncMock(return_value={"task_id": 701})) as mock_fetch,
            patch.object(db, "invalidate_stats"),
            patch.object(db.query_cache, "invalidate_table"),
        ):
            await cog._handle_task_capture(payload, "999")
            mock_fetch.assert_awaited_once()
            sql_called, params = mock_fetch.call_args.args
            assert "deadline" in sql_called
            assert isinstance(params[2], str) and len(params[2]) >= 10

    @pytest.mark.asyncio
    async def test_history_blocks_cross_guild_admin_and_hides_private_in_autocomplete(self) -> None:
        from history_reporting import service as history_service
        from history_reporting.cog import _history_task_autocomplete

        personal_row = {
            "task_id": 88,
            "task": "Personal DM Secret",
            "owner_id": "victim_1",
            "status": "Pending",
            "priority": 3,
            "deadline": None,
            "description": "Secret description",
            "is_deleted": False,
            "created_at": datetime.now(timezone.utc),
            "project_id": None,
            "guild_id": None,
            "category_name": "Personal",
        }
        other_guild_row = {
            **personal_row,
            "task_id": 89,
            "guild_id": "guild_victim",
            "project_id": 5,
        }

        with patch.object(history_service.db, "afetchone", new=AsyncMock(return_value=personal_row)):
            assert await history_service.get_task_audit_history(
                88, "attacker_admin", is_guild_admin=True, guild_id="guild_attacker"
            ) is None
            ok, key = await history_service.rollback_task_description(
                88, 1, "attacker_admin", is_guild_admin=True, guild_id="guild_attacker"
            )
            assert ok is False and key == "history_not_found_or_denied"

        with patch.object(history_service.db, "afetchone", new=AsyncMock(return_value=other_guild_row)):
            assert await history_service.get_revision_diff(
                89, "attacker_admin", is_guild_admin=True, guild_id="guild_attacker"
            ) is None

        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=555)
        inter.guild = MagicMock(id=999)
        with patch.object(db, "afetchall", new=AsyncMock(return_value=[])) as mock_ac:
            await _history_task_autocomplete(inter, "")
            sql_called = mock_ac.call_args.args[0]
            assert "COALESCE(is_private, FALSE) = FALSE" in sql_called

    @pytest.mark.asyncio
    async def test_monitoring_setup_rejects_foreign_guild_channel(self) -> None:
        from handlers.monitoring_cog import MonitoringSetupModal

        modal = MonitoringSetupModal()
        modal.log_channel._value = "999888777"
        modal.health_interval._value = ""
        modal.alert_cooldown._value = ""
        modal.monitoring_enabled._value = ""

        foreign_ch = MagicMock(spec=discord.TextChannel)
        foreign_ch.id = 999888777
        foreign_ch.guild = MagicMock(id=222222)  # different guild

        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=101)
        inter.guild_id = 111111
        inter.guild = MagicMock(id=111111)
        inter.guild.get_channel.return_value = None
        inter.client = MagicMock()
        inter.client.fetch_channel = AsyncMock(return_value=foreign_ch)
        inter.response = MagicMock()
        inter.response.send_message = AsyncMock()
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()

        with (
            patch("handlers.monitoring_cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch.object(db, "set_guild_setting", new=AsyncMock()) as mock_set,
        ):
            await modal.on_submit(inter)
            mock_set.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_dedup_excludes_other_users_private_tasks_and_cancelled_tasks(self) -> None:
        from heuristics.dedup import find_potential_duplicate

        with patch("heuristics.dedup.db.fetchall", new=AsyncMock(return_value=[])) as mock_fetch:
            await find_potential_duplicate("Fix billing", owner_id="u1", guild_id="g1")
            sql_called = mock_fetch.call_args.args[0]
            assert "COALESCE(is_private, FALSE) = FALSE" in sql_called
            assert "Cancelled" in sql_called

    @pytest.mark.asyncio
    async def test_checklist_prevents_exp_farming_and_enforces_user_check(self) -> None:
        from routine_workflows import service as rw_service
        from routine_workflows.models import ChecklistItem
        from routine_workflows.views import TaskChecklistView

        # 1. Toggling an already-awarded checklist item back to done must NOT award EXP again
        toggle_curr = {"task_id": 50, "is_done": False, "already_awarded": True}
        toggle_row = {
            "checklist_id": 9,
            "task_id": 50,
            "title": "Code review",
            "is_done": True,
            "position": 0,
            "created_at": datetime.now(timezone.utc),
            "completed_at": datetime.now(timezone.utc),
        }
        with (
            patch.object(rw_service.db, "afetchone", new=AsyncMock(side_effect=[toggle_curr, toggle_row])),
            patch.object(rw_service, "get_pending_checklist_count", new=AsyncMock(return_value=0)),
            patch.object(rw_service.db, "alog_action", new=AsyncMock()),
            patch("gamification.rpg.award_exp", new=AsyncMock()) as mock_exp,
        ):
            res = await rw_service.toggle_checklist_item(9, "u1")
            assert res is not None
            mock_exp.assert_not_awaited()

        # 2. Stranger cannot toggle checklist items in TaskChecklistView
        items = [ChecklistItem(checklist_id=9, task_id=50, title="Code review", is_done=False, position=0)]
        view = TaskChecklistView(task_id=50, task_name="Task", user_id="owner_1", lang="en", items=items)
        select = next(c for c in view.children if isinstance(c, discord.ui.Select))
        select._values.clear()
        select._values.append("9")
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=999999)
        inter.response = MagicMock()
        inter.response.send_message = AsyncMock()
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()
        with patch("routine_workflows.service.toggle_checklist_item", new=AsyncMock()) as mock_toggle:
            await select.callback(inter)
            mock_toggle.assert_not_awaited()
            inter.response.send_message.assert_awaited_once()

    def test_snooze_next_monday_preserves_user_local_time(self) -> None:
        import pytz
        from handlers.task_views import _SnoozePresetSelect

        # 18:30 Asia/Bangkok = 11:30 UTC
        bkk = pytz.timezone("Asia/Bangkok")
        dl_utc = bkk.localize(datetime(2099, 11, 27, 18, 30)).astimezone(pytz.utc)
        sel = _SnoozePresetSelect(1, "u1", "th", dl_utc.isoformat(), "Asia/Bangkok")
        mon_utc = sel._presets["mon"]
        mon_local = mon_utc.astimezone(bkk)
        assert mon_local.weekday() == 0
        assert (mon_local.hour, mon_local.minute) == (18, 30)

    @pytest.mark.asyncio
    async def test_vacation_expired_does_not_shield_forever_and_skips_active_vacation_reminder(self) -> None:
        from datetime import date
        from gamification.vacation import evaluate_streak_update
        from gamification.cog import GamificationCog

        # Expired vacation from Jan 1-3 must NOT shield a completion on July 1
        streak, freeze_used, vac_used, tokens = evaluate_streak_update(
            current_streak=20,
            last_day=date(2026, 1, 1),
            completion_day=date(2026, 7, 1),
            vacation_until=date(2026, 1, 3),
            freeze_tokens=0,
        )
        assert streak == 1
        assert vac_used is False

        # Active vacation should still be skipped by streak_reminder_loop
        now_20 = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)
        row = {
            "user_id": "12345",
            "timezone": "UTC",
            "streak_days": 10,
            "streak_last_completion": date(2026, 11, 26),
            "vacation_until": date(2026, 12, 5),
        }
        bot = MagicMock()
        dummy_cog = MagicMock(bot=bot)
        with (
            patch("gamification.cog.db.afetchall", new=AsyncMock(return_value=[row])),
            patch("gamification.cog.datetime") as mock_dt,
            patch("gamification.cog.service.claim_streak_reminder", new=AsyncMock(return_value=True)) as mock_claim,
        ):
            mock_dt.now.return_value = now_20
            await GamificationCog.streak_reminder_loop.coro(dummy_cog)
            mock_claim.assert_not_awaited()


# ─────────────────────────────────────────────────────────────────────────────
# Round 6 System-Wide Audit Bugfix Tests (8 Categories)
# ─────────────────────────────────────────────────────────────────────────────

class TestRound6SystemWideBugfixes:
    @pytest.mark.asyncio
    async def test_automation_blocks_cross_guild_channel_and_dm_escalation_leak(self) -> None:
        from automation import engine as auto_engine

        # 1. Cross-guild channel hijack blocked in execute_actions
        bot = MagicMock()
        foreign_channel = AsyncMock()
        foreign_channel.guild = MagicMock(id=222)
        bot.get_channel.return_value = foreign_channel

        home_guild = MagicMock(id=111)
        res = await auto_engine.execute_actions(
            bot,
            {
                "notify_channel": {"channel_id": "999", "message": "Hijack"},
                "create_thread": {"channel_id": "999", "thread_name": "Evil"},
            },
            {"task_id": 1, "task": "Demo"},
            guild=home_guild,
        )
        assert res == []
        foreign_channel.send.assert_not_awaited()
        foreign_channel.create_thread.assert_not_awaited()

        # 2. DM get_escalation_status never dumps all guilds
        assert await auto_engine.get_escalation_status(None) == []
        with patch.object(auto_engine.db, "fetchall", new=AsyncMock(return_value=[])) as mock_fetch:
            await auto_engine.get_escalation_status(None, owner_id="u_dm")
            sql_dm, param_dm = mock_fetch.call_args.args
            assert "t.guild_id IS NULL AND t.owner_id = $1" in sql_dm
            assert param_dm == "u_dm"

        # 3. Private task title redacted in public escalation alert
        now_utc = datetime.now(timezone.utc)
        priv_row = {
            "task_id": 91,
            "task": "Top Secret Acquisition",
            "priority": 7,
            "guild_id": "111",
            "project_id": 1,
            "created_at": now_utc - timedelta(hours=14),
            "is_private": True,
            "project_name": "Core",
            "channel_id": "555",
            "lead_id": "u_lead",
            "escalation_level": 0,
        }
        pub_ch = AsyncMock()
        bot.get_channel.return_value = pub_ch
        with (
            patch.object(auto_engine.db, "fetchall", new=AsyncMock(return_value=[priv_row])),
            patch.object(auto_engine.db, "execute", new=AsyncMock()),
        ):
            out = await auto_engine.check_and_escalate_tasks(bot)
            assert len(out) == 1
            sent_embed = pub_ch.send.call_args.kwargs["embed"]
            assert "Top Secret Acquisition" not in (sent_embed.description or "")
            assert "Confidential" in (sent_embed.description or "")

    @pytest.mark.asyncio
    async def test_storage_enforces_project_membership_private_and_cross_guild_delete(self) -> None:
        from storage.cog import StorageCog
        from storage import service as storage_service
        from storage.views import TaskAttachmentsView

        cog = StorageCog(MagicMock())
        inter = MagicMock(spec=discord.Interaction)
        inter.guild = MagicMock(id=100)
        inter.user = MagicMock(spec=discord.Member, id=500)
        inter.user.guild_permissions = MagicMock(administrator=False)
        inter.followup = MagicMock(send=AsyncMock())

        priv_proj_task = {
            "task_id": 77,
            "task": "Confidential Spec",
            "project_id": 9,
            "guild_id": "100",
            "owner_id": "999",
            "is_private": True,
            "is_deleted": False,
        }
        fake_proj = MagicMock(owner_id="999")

        with (
            patch.object(db, "fetchone", new=AsyncMock(return_value=priv_proj_task)),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=fake_proj)),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value="viewer")),
        ):
            # Viewer cannot upload (require_write=True) or view private task of another owner
            assert await cog._resolve_authorized_task(inter, 77, "500", "en", require_write=True) is None
            assert await cog._resolve_authorized_task(inter, 77, "500", "en", require_write=False) is None

        # Cross-guild admin cannot delete attachment belonging to another guild
        att_row = {
            "attachment_id": 3,
            "task_id": 77,
            "uploader_id": "999",
            "storage_path": "tasks/77/a.pdf",
            "task_guild_id": "200",
        }
        with patch.object(storage_service.db, "fetchone", new=AsyncMock(return_value=att_row)):
            with pytest.raises(storage_service.AttachmentPermissionError):
                await storage_service.delete_attachment(
                    3, actor_id="admin_100", is_guild_admin=True, guild_id="100"
                )

        # Bystander cannot close another user's TaskAttachmentsView
        view = TaskAttachmentsView(77, "Demo", [], uid="111", lang="en")
        bystander = MagicMock(spec=discord.Interaction)
        bystander.user = MagicMock(id=222)
        bystander.response = MagicMock(send_message=AsyncMock(), edit_message=AsyncMock())
        await view.close_btn.callback(bystander)
        bystander.response.send_message.assert_awaited_once()
        bystander.response.edit_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_quests_atomic_completion_prevents_double_reward_distribution(self) -> None:
        from quests import service as quest_service
        from quests.models import GuildQuest

        now = datetime.now(timezone.utc)
        active_row = {
            "quest_id": 5,
            "guild_id": "G1",
            "creator_id": "U1",
            "title": "Raid",
            "description": None,
            "target_tasks": 10,
            "completed_tasks": 9,
            "min_tasks_per_member": 3,
            "exp_reward": 500,
            "badge_reward": "Hero",
            "start_date": now,
            "end_date": now + timedelta(days=3),
            "status": "active",
            "created_at": now,
        }

        # Concurrent second caller gets None from guarded UPDATE ... WHERE status = 'active'
        with (
            patch("quests.service.db.fetchone", side_effect=[active_row, None]),
            patch("gamification.rpg.award_exp", new_callable=AsyncMock) as mock_award,
        ):
            res = await quest_service.record_task_contribution("G1", "U2")
            assert res is None
            mock_award.assert_not_awaited()

        # If participant claim returns UPDATE 0, award_exp must be skipped
        quest_obj = GuildQuest.from_row(active_row)
        with (
            patch("quests.service.db.execute", side_effect=["UPDATE 1", "UPDATE 0"]),
            patch("quests.service.db.fetchall", new=AsyncMock(return_value=[{"user_id": "U1", "tasks_contributed": 5}])),
            patch("gamification.rpg.award_exp", new_callable=AsyncMock) as mock_award,
        ):
            await quest_service._complete_quest_and_award_rewards(quest_obj)
            mock_award.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_kudos_blocks_private_dm_tasks_bots_and_cross_guild_history(self) -> None:
        from kudos import service as kudos_service
        from kudos.cog import KudosCog

        # 1. Private task belonging to recipient cannot be exposed via send_kudos
        with patch(
            "kudos.service.db.fetchone",
            side_effect=[
                {"count": 0},
                {"task": "Secret Salary Review", "owner_id": "U2", "guild_id": "G1", "is_private": True},
            ],
        ):
            with pytest.raises(ValueError, match="private task"):
                await kudos_service.send_kudos("G1", "U1", "U2", "Great job!", task_id=88)

        # 2. DM personal task belonging to recipient cannot be exposed via send_kudos
        with patch(
            "kudos.service.db.fetchone",
            side_effect=[
                {"count": 0},
                {"task": "Personal Therapy Note", "owner_id": "U2", "guild_id": None, "is_private": False},
            ],
        ):
            with pytest.raises(ValueError, match="personal DM task"):
                await kudos_service.send_kudos("G1", "U1", "U2", "Great job!", task_id=89)

        # 3. get_user_recent_kudos filters by guild_id when passed
        with patch("kudos.service.db.fetchall", new=AsyncMock(return_value=[])) as mock_fetch:
            await kudos_service.get_user_recent_kudos("U2", days=30, limit=10, guild_id="G1")
            sql_q, params_q = mock_fetch.call_args.args
            assert "pk.guild_id = $3" in sql_q
            assert params_q[2] == "G1"

        # 4. /kudos send rejects bot recipients
        cog = KudosCog(MagicMock())
        inter = MagicMock(spec=discord.Interaction)
        inter.guild_id = 100
        inter.user = MagicMock(id=1)
        inter.response = MagicMock(send_message=AsyncMock())
        bot_target = MagicMock(id=2, bot=True)
        with patch("kudos.cog.service.send_kudos", new=AsyncMock()) as mock_send:
            await _cb(cog.kudos_send)(cog, inter, to=bot_target, reason="Good bot")
            mock_send.assert_not_awaited()
            inter.response.send_message.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_eisenhower_matrix_enforces_guild_scope_and_project_membership(self) -> None:
        from organization import service as org_service

        # DM cannot query a guild project matrix
        dm_matrix = await org_service.get_eisenhower_matrix("u1", guild_id=None, project_id=5)
        assert dm_matrix.total_tasks == 0

        # Non-member in guild gets empty matrix without even querying tasks
        with (
            patch("collaboration.service.get_project", new=AsyncMock(return_value=MagicMock(owner_id="other"))),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value=None)),
            patch.object(org_service.db, "afetchall", new=AsyncMock()) as mock_fetch,
        ):
            res = await org_service.get_eisenhower_matrix("u1", guild_id="g1", project_id=5, is_guild_admin=False)
            assert res.total_tasks == 0
            mock_fetch.assert_not_awaited()

        # Admin query includes guild/federation isolation in SQL
        with patch.object(org_service.db, "afetchall", new=AsyncMock(return_value=[])) as mock_fetch:
            await org_service.get_eisenhower_matrix("u_admin", guild_id="g1", project_id=5, is_guild_admin=True)
            sql_q, params_q = mock_fetch.call_args.args
            assert "p.guild_id = $2" in sql_q
            assert params_q == (5, "g1")

    @pytest.mark.asyncio
    async def test_custom_fields_honors_permission_revocation_and_hides_private_tasks(self) -> None:
        from types import SimpleNamespace
        from collaboration import service as collab_service
        from custom_fields import service as cf_service
        from custom_fields.models import CustomFieldType, ProjectCustomField

        # 1. Explicit can_edit_tasks=False is honored (no fallback to member role)
        task_row = {
            "task_id": 50,
            "task": "API Key Rotation",
            "owner_id": "owner_1",
            "project_id": 4,
            "guild_id": "g1",
            "custom_fields": {},
            "is_private": False,
            "is_deleted": False,
        }
        with (
            patch.object(cf_service.db, "afetchone", new=AsyncMock(return_value=task_row)),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=SimpleNamespace(
                project_id=4, guild_id="g1", owner_id="owner_1",
            ))),
            patch("collaboration.service.require_project_permission", side_effect=collab_service.ProjectPermissionError("can_edit_tasks")),
        ):
            with pytest.raises(cf_service.CustomFieldAccessDenied):
                await cf_service._fetch_task_for_field_write(50, "g1", actor_id="member_2", is_guild_admin=False)

        # 2. filter_tasks_by_custom_field excludes private tasks for regular members
        fake_proj = MagicMock(project_id=4, guild_id="g1", owner_id="owner_1")
        fdef = ProjectCustomField(1, 4, "g1", "env", "Environment", CustomFieldType.SELECT.value, ["Prod"])
        with (
            patch("collaboration.service.get_project", new=AsyncMock(return_value=fake_proj)),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value="member")),
            patch("custom_fields.service.list_field_definitions", new=AsyncMock(return_value=[fdef])),
            patch.object(cf_service.db, "afetchall", new=AsyncMock(return_value=[])) as mock_fetch,
        ):
            await cf_service.filter_tasks_by_custom_field(4, "g1", "env", "Prod", actor_id="member_2")
            sql_q, params_q = mock_fetch.call_args.args
            assert "COALESCE(is_private, FALSE) = FALSE OR owner_id = $4" in sql_q
            assert params_q[3] == "member_2"

    @pytest.mark.asyncio
    async def test_kb_dm_isolation_changelog_private_filter_and_federation_viewer_role(self) -> None:
        from changelog import service as cl_service
        from federation import service as fed_service
        from knowledge_base import service as kb_service

        # 1. Knowledge Base blocks even guild admin from accessing another user's DM task
        dm_task = {
            "task_id": 60,
            "owner_id": "victim_u",
            "project_id": None,
            "guild_id": None,
            "is_private": False,
            "is_deleted": False,
        }
        with patch.object(kb_service.db, "afetchone", new=AsyncMock(return_value=dm_task)):
            with pytest.raises(kb_service.DocumentAccessDenied):
                await kb_service._verify_scope_access(
                    guild_id="g1", user_id="admin_u", task_id=60, is_guild_admin=True
                )

        # 2. Changelog excludes is_private = TRUE tasks
        fake_proj = MagicMock(project_id=9, guild_id="g1", owner_id="u1", name="Core")
        with (
            patch("collaboration.service.get_project", new=AsyncMock(return_value=fake_proj)),
            patch.object(cl_service.db, "afetchall", new=AsyncMock(return_value=[])) as mock_fetch,
        ):
            await cl_service.generate_changelog(project_id=9, guild_id="g1", actor_id="u1")
            sql_cl = mock_fetch.call_args.args[0]
            assert "COALESCE(is_private, FALSE) = FALSE" in sql_cl

        # 3. Federation viewer invite enrolls as 'viewer' (never escalated to 'member') and blocks double claim
        exp = datetime.now(timezone.utc) + timedelta(hours=12)
        invite_row = {
            "invite_code": "VIEW1234",
            "project_id": 7,
            "home_guild_id": "100",
            "target_guild_id": "200",
            "created_by": "u1",
            "default_role": "viewer",
            "expires_at": exp,
            "accepted_at": None,
        }
        link_row = {
            "project_id": 7,
            "guild_id": "200",
            "role_scope": "viewer",
            "status": "active",
            "sync_channel_id": None,
            "linked_by": "u2",
        }
        with (
            patch.object(fed_service.db, "fetchone", side_effect=[invite_row, link_row]),
            patch.object(fed_service.db, "execute", new=AsyncMock(side_effect=["UPDATE 1", "INSERT 1"])) as mock_exec,
            patch("utils.helpers.ensure_user", new=AsyncMock()),
            patch("collaboration.service.log_activity", new=AsyncMock()),
        ):
            await fed_service.accept_federation_invite("VIEW1234", "200", "u2", is_guild_admin=True)
            member_insert_params = mock_exec.call_args_list[1].args[1]
            assert member_insert_params[2] == "viewer"

        with (
            patch.object(fed_service.db, "fetchone", new=AsyncMock(return_value=invite_row)),
            patch.object(fed_service.db, "execute", new=AsyncMock(return_value="UPDATE 0")),
            patch("utils.helpers.ensure_user", new=AsyncMock()),
        ):
            with pytest.raises(fed_service.FederationInviteNotFound):
                await fed_service.accept_federation_invite("VIEW1234", "200", "u2", is_guild_admin=True)

    @pytest.mark.asyncio
    async def test_gdpr_category_detach_boolean_not_null_and_signoff_guild_check(self) -> None:
        from assignments.cog import AssignmentsCog
        from privacy import service as privacy_service
        from search_recommendation.boolean_parser import TokenType, compile_boolean_query, tokenize

        # 1. GDPR clears tasks.category_id before DELETE FROM categories and nulls projects.lead_id
        executed_sqls: list[str] = []

        async def _record_exec(sql: str, *args, **kwargs):
            executed_sqls.append(sql)

        with (
            patch.object(privacy_service.db, "afetchall", side_effect=[[], [], []]),
            patch.object(privacy_service.db, "afetchone", side_effect=[{"first_id": None}, {"user_id": "u_del"}]),
            patch.object(privacy_service.db, "aexecute", side_effect=_record_exec),
            patch.object(privacy_service.db, "alog_action", new=AsyncMock()),
        ):
            await privacy_service.execute_gdpr_deletion("u_del")

        detach_idx = next(i for i, s in enumerate(executed_sqls) if "UPDATE tasks SET category_id=NULL" in s)
        del_cat_idx = next(i for i, s in enumerate(executed_sqls) if "DELETE FROM categories WHERE owner_id=$1" in s)
        assert detach_idx < del_cat_idx
        assert any("UPDATE projects SET lead_id=NULL" in s for s in executed_sqls)

        # 2. Boolean parser handles NOT with COALESCE(..., FALSE) and quoted attribute values
        sql_not, params_not = compile_boolean_query("NOT tag:urgent")
        assert "NOT COALESCE(t.tags ILIKE $1, FALSE)" in sql_not
        assert params_not == ["%urgent%"]

        toks = tokenize('project:"Core Engine" AND status:pending')
        assert toks[0].type == TokenType.ATTR
        assert toks[0].value == 'project:"Core Engine"'
        sql_proj, params_proj = compile_boolean_query('project:"Core Engine"')
        assert params_proj == ["%Core Engine%"]

        # 3. /assign signoff rejects cross-guild/DM invocation on guild-scoped task
        cog = AssignmentsCog(MagicMock())
        dm_inter = MagicMock(spec=discord.Interaction)
        dm_inter.user = MagicMock(id=10, roles=[])
        dm_inter.guild = None
        dm_inter.guild_id = None
        dm_inter.response = MagicMock(defer=AsyncMock())
        dm_inter.followup = MagicMock(send=AsyncMock())

        guild_task = {"task_id": 42, "owner_id": "10", "status": "Pending", "guild_id": "G_HOME"}
        with (
            patch("assignments.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("assignments.cog.ensure_user", new=AsyncMock()),
            patch("assignments.cog.service._fetch_task_row", new=AsyncMock(return_value=guild_task)),
            patch("assignments.cog.service.handle_task_completion_attempt", new=AsyncMock()) as mock_attempt,
        ):
            await cog.assign_signoff_cmd.callback(cog, dm_inter, task_id=42)
            mock_attempt.assert_not_awaited()
            dm_inter.followup.send.assert_awaited_once()







class TestRound7SystemWideBugfixes:
    """Round 7 regression tests covering all 8 system-wide bug categories."""

    @pytest.mark.asyncio
    async def test_events_forum_and_realtime_block_private_and_cancelled_tasks(self) -> None:
        from collaboration import events_service, forum_service
        from realtime.dispatcher import RealtimeDispatcher

        # 1. events_service imports Optional and excludes Cancelled & is_private tasks
        assert events_service._coerce_utc_datetime(None) is None
        guild = MagicMock(id=999, scheduled_events=[])
        guild.create_scheduled_event = AsyncMock()
        captured_sqls: list[str] = []

        async def _fake_fetchall(sql: str, *args, **kwargs):
            captured_sqls.append(sql)
            return []

        with (
            patch.object(events_service.db, "fetchone", new=AsyncMock(return_value={"project_id": 1, "name": "Alpha", "emoji": "🚀"})),
            patch.object(events_service.db, "fetchall", side_effect=_fake_fetchall),
        ):
            res = await events_service.sync_project_events(1, guild)
            assert res == {"created": 0, "updated": 0}
            task_sql = next(s for s in captured_sqls if "FROM tasks" in s)
            assert "Cancelled" in task_sql
            assert "COALESCE(is_private, FALSE) = FALSE" in task_sql

        # 2. forum_service skips private tasks and recovers from discord.NotFound on stale thread
        forum_ch = MagicMock(spec=discord.ForumChannel)
        forum_ch.id = 555
        forum_ch.available_tags = []
        created_thread = MagicMock(id=888, jump_url="https://discord.com/channels/1/888")
        forum_ch.create_thread = AsyncMock(return_value=(created_thread, MagicMock()))

        bot = MagicMock()
        bot.get_channel.side_effect = lambda cid: forum_ch if cid == 555 else None
        bot.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Channel"))

        with (
            patch.object(forum_service, "get_project_forum_config", new=AsyncMock(return_value={"forum_channel_id": "555"})),
            patch.object(
                forum_service.db,
                "fetchone",
                new=AsyncMock(return_value={
                    "task_id": 10, "task": "Secret CEO plan", "status": "Pending",
                    "priority": 7, "description": "Confidential", "deadline": None, "is_private": True,
                }),
            ),
        ):
            assert await forum_service.sync_task_to_forum(10, 1, bot) is None
            forum_ch.create_thread.assert_not_awaited()

        with (
            patch.object(forum_service, "get_project_forum_config", new=AsyncMock(return_value={"forum_channel_id": "555"})),
            patch.object(forum_service, "ensure_forum_kanban_tags", new=AsyncMock(return_value={})),
            patch.object(
                forum_service.db,
                "fetchone",
                new=AsyncMock(side_effect=[
                    {
                        "task_id": 11, "task": "Public Feature", "status": "Pending",
                        "priority": 3, "description": "", "deadline": None, "is_private": False,
                    },
                    {"thread_id": "777"},
                ]),
            ),
            patch.object(forum_service.db, "execute", new=AsyncMock()),
            patch.object(forum_service.db.query_cache, "invalidate_table"),
        ):
            url = await forum_service.sync_task_to_forum(11, 1, bot)
            assert url == "https://discord.com/channels/1/888"
            forum_ch.create_thread.assert_awaited_once()

        # 3. RealtimeDispatcher does not announce private or soft-deleted tasks
        dispatcher = RealtimeDispatcher(MagicMock())
        dispatcher._announce_task_completed = AsyncMock()
        dispatcher._trigger_dashboard_update = AsyncMock()

        await dispatcher._handle_task_update({
            "old_record": {"status": "In_Progress"},
            "record": {"task_id": 1, "project_id": 2, "status": "Completed", "is_private": True},
        })
        await dispatcher._handle_task_update({
            "old_record": {"status": "In_Progress"},
            "record": {"task_id": 2, "project_id": 2, "status": "Completed", "is_deleted": True},
        })
        dispatcher._announce_task_completed.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reminder_loops_handle_sentinel_users_and_prevent_public_channel_leaks(self) -> None:
        from datetime import datetime, timedelta
        import pytz
        from handlers.reminders_cog import RemindersCog

        bot = MagicMock()
        bot.wait_until_ready = AsyncMock()
        dm_user = MagicMock(send=AsyncMock())
        bot.get_user.side_effect = lambda uid: dm_user if uid == 123456 else None
        bot.fetch_user = AsyncMock(return_value=dm_user)

        guild_channel = MagicMock(spec=discord.TextChannel)
        guild_channel.guild = MagicMock(id=900)
        guild_channel.send = AsyncMock()
        bot.get_channel.return_value = guild_channel

        with patch("discord.ext.tasks.Loop.start"):
            cog = RemindersCog(bot)

        now = datetime.now(pytz.UTC)
        soon_iso = (now + timedelta(hours=2)).isoformat()

        # 1. deadline_dm_loop skips 'deleted_user' without ValueError and still notifies valid user
        dm_rows = [
            {"task_id": 1, "task": "Anon Task", "deadline": soon_iso, "dm_reminded": 0, "user_id": "deleted_user", "timezone": "UTC", "lang": "en", "notify_enabled": 1},
            {"task_id": 2, "task": "Valid Task", "deadline": soon_iso, "dm_reminded": 0, "user_id": "123456", "timezone": "UTC", "lang": "en", "notify_enabled": 1},
        ]
        with (
            patch("handlers.reminders_cog.db.afetchall", new=AsyncMock(side_effect=[dm_rows, [], []])),
            patch("handlers.reminders_cog.db.aexecute_batch", new=AsyncMock()) as mock_batch,
            patch("handlers.reminders_cog.asyncio.sleep", new=AsyncMock()),
        ):
            await cog.deadline_dm_loop()
            dm_user.send.assert_awaited_once()
            mock_batch.assert_awaited_once()
            batch_ops = mock_batch.await_args.args[0]
            assert len(batch_ops) == 2

        # 2. reminder_loop redirects private & cross-guild tasks to DM instead of guild TextChannel
        dm_user.send.reset_mock()
        rem_rows = [
            {
                "task_id": 10, "task": "Private Secret", "deadline": soon_iso, "is_pinned": False,
                "priority": 1, "is_private": True, "guild_id": "900",
                "user_id": "123456", "channel_id": 500, "timezone": "UTC", "lang": "en", "notify_enabled": 1,
            },
            {
                "task_id": 11, "task": "Other Guild Task", "deadline": soon_iso, "is_pinned": False,
                "priority": 1, "is_private": False, "guild_id": "999",
                "user_id": "123456", "channel_id": 500, "timezone": "UTC", "lang": "en", "notify_enabled": 1,
            },
            {
                "task_id": 12, "task": "Same Guild Public", "deadline": soon_iso, "is_pinned": False,
                "priority": 1, "is_private": False, "guild_id": "900",
                "user_id": "123456", "channel_id": 500, "timezone": "UTC", "lang": "en", "notify_enabled": 1,
            },
        ]
        with (
            patch("handlers.reminders_cog.db.afetchall", new=AsyncMock(return_value=rem_rows)),
            patch("handlers.reminders_cog.db.aexecute_batch", new=AsyncMock()),
            patch("handlers.reminders_cog.asyncio.sleep", new=AsyncMock()),
        ):
            await cog.reminder_loop()
            assert dm_user.send.await_count == 2
            assert guild_channel.send.await_count == 1

    @pytest.mark.asyncio
    async def test_task_features_and_routine_workflows_enforce_private_and_manage_guild(self) -> None:
        from types import SimpleNamespace
        from task_features import service as tf_service
        from routine_workflows import service as rw_service
        from routine_workflows.cog import RoutineWorkflowsCog

        private_proj_task = {
            "task_id": 77, "task": "Confidential Salary Review", "owner_id": "owner_u",
            "project_id": 5, "guild_id": "g1", "progress_pct": 10, "is_deleted": False, "is_private": True,
        }
        fake_proj = SimpleNamespace(owner_id="proj_owner")

        # 1. task_features blocks normal member/viewer from private project task, allows lead
        with (
            patch.object(tf_service.db, "afetchone", new=AsyncMock(return_value=private_proj_task)),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=fake_proj)),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value="member")),
        ):
            with pytest.raises(tf_service.TaskAccessDenied):
                await tf_service.get_accessible_task(77, "other_member")

        with (
            patch.object(tf_service.db, "afetchone", new=AsyncMock(return_value=private_proj_task)),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=fake_proj)),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value="lead")),
        ):
            res = await tf_service.get_accessible_task(77, "lead_u")
            assert res["task_id"] == 77

        # 2. routine_workflows blocks regular member from private project task checklists
        with (
            patch("collaboration.service.get_project", new=AsyncMock(return_value=fake_proj)),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value="member")),
        ):
            with pytest.raises(PermissionError):
                await rw_service._verify_task_checklist_access(private_proj_task, "other_member", guild_id="g1")

        # 3. routine_rule_list rejects user without manage_guild/administrator at runtime
        cog = RoutineWorkflowsCog(MagicMock())
        inter = MagicMock(spec=discord.Interaction)
        inter.guild_id = 100
        inter.user = MagicMock(id=55, guild_permissions=SimpleNamespace(manage_guild=False, administrator=False))
        inter.response = MagicMock(send_message=AsyncMock(), defer=AsyncMock())
        with patch("routine_workflows.cog.get_user_lang", new=AsyncMock(return_value="en")):
            await cog.routine_rule_list.callback(cog, inter)
            inter.response.send_message.assert_awaited_once()
            inter.response.defer.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_time_tracking_blocks_viewer_writes_private_exposure_and_non_members(self) -> None:
        from types import SimpleNamespace
        from time_tracking.cog import TimeTrackingCog

        cog = TimeTrackingCog(MagicMock())
        viewer_member = MagicMock(spec=discord.Member)
        viewer_member.id = 200
        viewer_member.roles = []
        viewer_member.guild_permissions = SimpleNamespace(administrator=False)

        inter = MagicMock(spec=discord.Interaction)
        inter.user = viewer_member
        inter.guild = MagicMock(id=10, name="Guild")
        inter.guild_id = 10
        inter.response = MagicMock(send_message=AsyncMock())

        proj_task = {
            "task_id": 30, "task": "Public Project Task", "owner_id": "100",
            "project_id": 7, "guild_id": "10", "is_private": False,
        }
        fake_proj = SimpleNamespace(owner_id="100")

        # 1. viewer cannot write time (require_write=True)
        with (
            patch("time_tracking.cog.db.fetchone", new=AsyncMock(return_value=proj_task)),
            patch("assignments.service.is_user_assigned_to_task", new=AsyncMock(return_value=False)),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=fake_proj)),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value="viewer")),
        ):
            row, err = await cog._get_authorized_task(inter, 30, require_write=True)
            assert row is None and err == "denied"

        # 2. /time log on private task sends ephemeral=True
        owner_inter = MagicMock(spec=discord.Interaction)
        owner_inter.user = MagicMock(id=100, roles=[], display_name="Owner")
        owner_inter.guild_id = 10
        owner_inter.response = MagicMock(send_message=AsyncMock())
        private_task = {**proj_task, "is_private": True}
        fake_entry = SimpleNamespace(hours_spent=1.5, is_billable=False, note=None)

        with (
            patch("time_tracking.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("time_tracking.cog.ensure_user", new=AsyncMock()),
            patch.object(cog, "_get_authorized_task", new=AsyncMock(return_value=(private_task, None))),
            patch("time_tracking.cog.service.log_time", new=AsyncMock(return_value=fake_entry)),
        ):
            await _cb(cog.time_log)(cog, owner_inter, task_id=30, hours=1.5)
            assert owner_inter.response.send_message.await_args.kwargs.get("ephemeral") is True

        # 3. /time estimation denies non-member for project_id
        with (
            patch("time_tracking.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=fake_proj)),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value=None)),
            patch("time_tracking.cog.service.calculate_estimation_accuracy", new=AsyncMock()) as mock_est,
        ):
            await _cb(cog.time_estimation)(cog, inter, project_id=7)
            mock_est.assert_not_awaited()
            assert inter.response.send_message.await_args.kwargs.get("ephemeral") is True

    @pytest.mark.asyncio
    async def test_agile_sprint_owner_access_private_poker_block_and_backlog_filtering(self) -> None:
        from types import SimpleNamespace
        from agile.cog import AgileCog, _verify_task_guild_access
        from agile import service as agile_service

        cog = AgileCog(MagicMock())

        # 1. Project owner not in project_members can create a sprint
        owner_member = MagicMock(spec=discord.Member)
        owner_member.id = 500
        owner_member.guild_permissions = SimpleNamespace(administrator=False)
        inter = MagicMock(spec=discord.Interaction)
        inter.user = owner_member
        inter.guild = MagicMock(id=50)
        inter.response = MagicMock(defer=AsyncMock(), send_message=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())

        fake_proj = SimpleNamespace(owner_id="500", emoji="🚀", name="Alpha")
        fake_sprint = SimpleNamespace(sprint_id=9, name="Sprint 1")
        with (
            patch("agile.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("agile.cog.ensure_user", new=AsyncMock()),
            patch("agile.cog.collab_service.get_project", new=AsyncMock(return_value=fake_proj)),
            patch("agile.cog.collab_service.get_member_role", new=AsyncMock(return_value=None)),
            patch("agile.cog.service.create_sprint", new=AsyncMock(return_value=fake_sprint)) as mock_create,
            patch("agile.cog.build_sprint_embed", return_value=discord.Embed(title="S1")),
        ):
            await cog.sprint_create.callback(cog, inter, project_id=1, name="Sprint 1")
            mock_create.assert_awaited_once()

        # 2. _verify_task_guild_access rejects private task for public poker (allow_private=False)
        #    and rejects non-owner guild member on personal guild task
        other_member = MagicMock(spec=discord.Member)
        other_member.id = 600
        other_member.guild_permissions = SimpleNamespace(administrator=False)
        other_inter = MagicMock(spec=discord.Interaction)
        other_inter.user = other_member
        other_inter.guild = MagicMock(id=50)
        other_inter.followup = MagicMock(send=AsyncMock())

        with patch("agile.cog.db.fetchone", new=AsyncMock(return_value={
            "task_id": 12, "task": "Secret Personal", "owner_id": "500",
            "project_id": None, "guild_id": "50", "is_private": True,
        })):
            assert await _verify_task_guild_access(inter, 12, "en", allow_private=False) is None

        with patch("agile.cog.db.fetchone", new=AsyncMock(return_value={
            "task_id": 13, "task": "Other Guild Task", "owner_id": "500",
            "project_id": None, "guild_id": "50", "is_private": False,
        })):
            assert await _verify_task_guild_access(other_inter, 13, "en", allow_private=True) is None

        # 3. get_backlog_tasks & get_sprint_tasks exclude Cancelled and is_private by default
        with patch.object(agile_service.db, "afetchall", new=AsyncMock(return_value=[])) as mock_all:
            await agile_service.get_backlog_tasks(1)
            sql_backlog = mock_all.await_args.args[0]
            assert "Cancelled" in sql_backlog
            assert "COALESCE(is_private, FALSE) = FALSE" in sql_backlog

            await agile_service.get_sprint_tasks(9)
            sql_sprint = mock_all.await_args.args[0]
            assert "COALESCE(is_private, FALSE) = FALSE" in sql_sprint

    @pytest.mark.asyncio
    async def test_cpm_roadmap_membership_privacy_and_velocity_latest_6_sprints(self) -> None:
        from types import SimpleNamespace
        from cpm_roadmap.cog import RoadmapCog
        from cpm_roadmap import cpm_engine, roadmap_service
        from visualization import service as viz_service

        # 1. /roadmap view denies non-members
        cog = RoadmapCog(MagicMock())
        outsider = MagicMock(spec=discord.Member)
        outsider.id = 777
        outsider.guild_permissions = SimpleNamespace(administrator=False)
        inter = MagicMock(spec=discord.Interaction)
        inter.user = outsider
        inter.guild = MagicMock(id=70)
        inter.response = MagicMock(defer=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())

        with (
            patch("cpm_roadmap.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("cpm_roadmap.cog.ensure_user", new=AsyncMock()),
            patch("cpm_roadmap.cog.collab_service.get_project", new=AsyncMock(return_value=SimpleNamespace(owner_id="1", emoji="🗺️", name="Road"))),
            patch("cpm_roadmap.cog.collab_service.get_member_role", new=AsyncMock(return_value=None)),
            patch("cpm_roadmap.cog.roadmap_service.get_project_milestones", new=AsyncMock()) as mock_ms,
        ):
            await cog.roadmap_view.callback(cog, inter, project_id=3)
            mock_ms.assert_not_awaited()
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True

        # 2. _identify_bottlenecks & calculate_project_cpm exclude Cancelled and is_private
        with patch.object(roadmap_service.db, "afetchall", new=AsyncMock(return_value=[])) as mock_bn:
            await roadmap_service._identify_bottlenecks(3, 1)
            sql_bn = mock_bn.await_args.args[0]
            assert "Cancelled" in sql_bn
            assert "COALESCE(t.is_private, FALSE) = FALSE" in sql_bn

        with (
            patch.object(cpm_engine.db, "afetchone", new=AsyncMock(return_value={"project_id": 3, "name": "Road", "created_at": None})),
            patch.object(cpm_engine.db, "afetchall", new=AsyncMock(return_value=[])) as mock_cpm,
        ):
            await cpm_engine.calculate_project_cpm(3)
            sql_cpm = mock_cpm.await_args.args[0]
            assert "status != 'Cancelled'" in sql_cpm
            assert "COALESCE(is_private, FALSE) = FALSE" in sql_cpm

        # 3. get_project_velocity_history queries latest 6 (DESC LIMIT 6) and sorts ASC chronologically
        desc_rows = [
            {"sprint_id": 8, "name": "Sprint 8", "total_points": 30, "completed_points": 28},
            {"sprint_id": 7, "name": "Sprint 7", "total_points": 25, "completed_points": 20},
            {"sprint_id": 6, "name": "Sprint 6", "total_points": 20, "completed_points": 18},
        ]
        with (
            patch.object(viz_service.db, "fetchone", new=AsyncMock(return_value={"name": "Alpha"})),
            patch.object(viz_service.db, "fetchall", new=AsyncMock(return_value=desc_rows)) as mock_vel,
        ):
            res = await viz_service.get_project_velocity_history(1)
            assert "ORDER BY s.sprint_id DESC" in mock_vel.await_args.args[0]
            assert res["sprint_names"] == ["Sprint 6", "Sprint 7", "Sprint 8"]

    @pytest.mark.asyncio
    async def test_settings_autocomplete_lang_and_runtime_admin_guards(self) -> None:
        from types import SimpleNamespace
        from handlers.settings_cog import SettingsCog, CustomThemeBuilderView
        from handlers.monitoring_cog import MonitoringCog, MonitoringSetupModal

        # 1. _quick_autocomplete_lang reads cached.lang (not cached.language)
        scog = SettingsCog(MagicMock())
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=42, guild_permissions=SimpleNamespace(manage_guild=False, administrator=False))
        inter.locale = "en-US"
        inter.guild_id = 10
        inter.guild = MagicMock(id=10)
        inter.response = MagicMock(send_message=AsyncMock(), send_modal=AsyncMock(), defer=AsyncMock())

        with patch("handlers.settings_cog.db.user_cache.get", return_value=SimpleNamespace(lang="ja")):
            assert scog._quick_autocomplete_lang(inter) == "ja"

        # 2. /theme guild & CustomThemeBuilderView._on_save reject non-manage_guild users
        with patch("handlers.settings_cog.get_user_lang", new=AsyncMock(return_value="en")):
            await scog.theme_guild.callback(scog, inter)
            inter.response.send_modal.assert_not_awaited()
            assert inter.response.send_message.await_args.kwargs.get("ephemeral") is True

        view = CustomThemeBuilderView(
            user_id="42", lang="en", name="GuildTheme",
            primary_color="#5865F2", success_color="#57F287", warning_color="#FEE75C",
            danger_color="#ED4245", guild_id="10", is_guild_scope=True,
        )
        inter.response.send_message.reset_mock()
        with patch("handlers.settings_cog.save_guild_theme", new=AsyncMock()) as mock_save:
            await view._on_save(inter)
            mock_save.assert_not_awaited()
            assert inter.response.send_message.await_args.kwargs.get("ephemeral") is True

        # 3. MonitoringCog commands & MonitoringSetupModal reject non-admin/non-owner users at runtime
        mcog = MonitoringCog(MagicMock())
        inter.followup = MagicMock(send=AsyncMock())
        inter.response.defer.reset_mock()
        with patch("handlers.monitoring_cog.get_user_lang", new=AsyncMock(return_value="en")):
            await _cb(mcog.health_cmd)(mcog, inter)
            inter.response.defer.assert_awaited_once_with(ephemeral=True)
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True

            modal = MonitoringSetupModal()
            inter.followup.send.reset_mock()
            inter.response.defer.reset_mock()
            await modal.on_submit(inter)
            inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True

    @pytest.mark.asyncio
    async def test_bulk_done_enforces_dod_signoff_blockers_and_formats_null_deadline(self) -> None:
        from types import SimpleNamespace
        from discord_native.bulk_cog import BulkTaskSelect, BulkTaskView

        # 1. BulkTaskSelect renders status cleanly without 'None' when deadline is None
        rows = [{"task_id": 1, "task": "No deadline task", "deadline": None, "status": "Pending"}]
        view = BulkTaskView("42", "en", "done", rows, 1)
        select = next(item for item in view.children if isinstance(item, BulkTaskSelect))
        assert "None" not in (select.options[0].description or "")
        assert select.options[0].description == "Pending"

        # 2. /bulk done rejects tasks with pending DoD, incomplete all_signoff, or active blockers
        bulk_view = BulkTaskView(
            "42", "en", "done",
            [
                {"task_id": 101, "task": "Has DoD", "deadline": None, "status": "Pending"},
                {"task_id": 102, "task": "Collective Signoff", "deadline": None, "status": "Pending"},
                {"task_id": 103, "task": "Blocked Task", "deadline": None, "status": "Pending"},
            ],
            3,
        )
        bulk_view.selected_ids = {101, 102, 103}

        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=42)
        inter.response = MagicMock(defer=AsyncMock())
        inter.edit_original_response = AsyncMock()

        async def _fake_dod(tid: int) -> int:
            return 2 if tid == 101 else 0

        async def _fake_afetchone(sql: str, params: tuple):
            tid = params[0]
            if "FROM tasks" in sql:
                if tid == 102:
                    return {"project_id": None, "assignment_mode": "all_signoff"}
                if tid == 103:
                    return {"project_id": 5, "assignment_mode": "any"}
            if "project_task_dependencies" in sql and tid == 103:
                return {"blocked_by_task_id": 99}
            return None

        with (
            patch("routine_workflows.service.get_pending_checklist_count", side_effect=_fake_dod),
            patch("discord_native.bulk_cog.db.afetchone", side_effect=_fake_afetchone),
            patch(
                "assignments.service.get_assignment_summary",
                new=AsyncMock(return_value=SimpleNamespace(pending_user_ids=["42", "99"], role_ids=[])),
            ),
            patch("discord_native.bulk_cog.gamification_service.complete_personal_task", new=AsyncMock()) as mock_complete,
        ):
            await bulk_view.apply.callback(inter)
            mock_complete.assert_not_awaited()
            result_content = inter.edit_original_response.await_args.kwargs.get("content", "")
            assert "0" in result_content and "3" in result_content


class TestRound8SystemWideBugfixes:
    """Round 8 regression tests covering all 8 system-wide bug categories."""

    @pytest.mark.asyncio
    async def test_storage_attach_and_attachments_protect_private_tasks(self) -> None:
        from types import SimpleNamespace
        from storage.cog import StorageCog

        cog = StorageCog(MagicMock())
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=42)
        inter.guild = MagicMock(id=100)
        inter.response = MagicMock(defer=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())

        private_row = {
            "task_id": 7, "task": "Secret Plan", "project_id": 3,
            "guild_id": "100", "owner_id": "42", "is_private": True, "is_deleted": False,
        }
        fake_att = SimpleNamespace(
            task_id=7, file_name="secret.pdf", size_human="12 KB",
            public_url="https://example.com/secret.pdf", display_name="secret.pdf",
            uploader_id="42", is_image=False,
        )
        fake_file = MagicMock(spec=discord.Attachment)

        with (
            patch("storage.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("storage.cog.ensure_user", new=AsyncMock()),
            patch.object(cog, "_resolve_authorized_task", new=AsyncMock(return_value=private_row)),
            patch("storage.cog.storage_service.upload_attachment", new=AsyncMock(return_value=fake_att)),
            patch.object(cog, "_notify_project_attachment", new=AsyncMock()) as mock_notify,
        ):
            await cog.attach.callback(cog, inter, task_id=7, file=fake_file)
            assert inter.response.defer.await_args.kwargs.get("ephemeral") is True
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True
            mock_notify.assert_not_awaited()

        inter.response.defer.reset_mock()
        inter.followup.send.reset_mock()
        with (
            patch("storage.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch.object(cog, "_resolve_authorized_task", new=AsyncMock(return_value=private_row)),
            patch("storage.cog.config", SimpleNamespace(storage=SimpleNamespace(enabled=True))),
            patch("storage.cog.storage_service.get_attachments", new=AsyncMock(return_value=[])),
            patch("storage.cog.build_attachments_embed", return_value=discord.Embed(title="Files")),
            patch("storage.cog.TaskAttachmentsView", return_value=MagicMock()),
        ):
            await cog.attachments_list.callback(cog, inter, task_id=7)
            assert inter.response.defer.await_args.kwargs.get("ephemeral") is True
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True

    @pytest.mark.asyncio
    async def test_automation_dm_dispatch_private_block_cancelled_sla_and_ephemeral_sla_cmds(self) -> None:
        from types import SimpleNamespace
        from automation import engine
        from automation.cog import AutomationCog

        # 1. dispatch_event handles dm:<uid> without ValueError
        bot = MagicMock()
        bot.get_guild = MagicMock()
        with patch.object(engine.db, "fetchall", new=AsyncMock(return_value=[])):
            res = await engine.dispatch_event(bot, "task_created", {"task_id": 1}, "dm:12345")
            assert res == []
            bot.get_guild.assert_not_called()

        # 2. execute_actions blocks notify_channel and create_thread on private tasks
        ch = MagicMock(send=AsyncMock(), create_thread=AsyncMock())
        bot.get_channel.return_value = ch
        actions = {
            "notify_channel": {"channel_id": "555", "message": "Secret"},
            "create_thread": {"channel_id": "555", "thread_name": "SecretThread"},
        }
        out = await engine.execute_actions(bot, actions, {"task_id": 9, "is_private": True})
        assert out == []
        ch.send.assert_not_awaited()
        ch.create_thread.assert_not_awaited()

        # 3. check_sla_deadlines & get_escalation_status exclude Cancelled tasks
        with patch.object(engine.db, "fetchall", new=AsyncMock(return_value=[])) as mock_all:
            await engine.check_sla_deadlines(bot)
            assert "Cancelled" in mock_all.await_args.args[0]
            await engine.get_escalation_status(guild_id="100")
            assert "Cancelled" in mock_all.await_args.args[0]
            await engine.get_sla_breaches("100", None, include_private=False, actor_id="u1", is_guild_admin=False)
            assert "project_members" in mock_all.await_args.args[0]

        # 4. /sla status sends ephemeral=True when is_priv=True
        with patch("discord.ext.tasks.Loop.start"):
            acog = AutomationCog(MagicMock())
        admin_member = MagicMock(spec=discord.Member)
        admin_member.id = 1
        admin_member.guild_permissions = SimpleNamespace(administrator=True, manage_guild=True)
        inter = MagicMock(spec=discord.Interaction)
        inter.user = admin_member
        inter.guild = MagicMock(id=100, name="Guild")
        inter.guild_id = 100
        inter.response = MagicMock(send_message=AsyncMock())

        with (
            patch("automation.cog.ensure_user", new=AsyncMock()),
            patch("automation.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("automation.cog.db.fetchone", new=AsyncMock(return_value={"name": "Alpha", "owner_id": "1", "lead_id": None})),
            patch("automation.cog.engine.get_sla_status", new=AsyncMock(return_value={"total_tasks": 0, "tasks": []})),
            patch("automation.cog.build_sla_status_embed", return_value=discord.Embed(title="SLA")),
        ):
            await _cb(acog.sla_status_cmd)(acog, inter, project_id=5)
            assert inter.response.send_message.await_args.kwargs.get("ephemeral") is True

    @pytest.mark.asyncio
    async def test_saved_filters_membership_and_personal_views_are_ephemeral(self) -> None:
        from datetime import datetime, timezone
        from organization import service as org_service
        from organization.models import SavedFilter, SavedFilterCriteria
        from day_planner.cog import DayPlannerCog
        from search_recommendation.cog import SearchRecommendationCog

        # 1. execute_saved_filter blocks DM access to project_id and enforces project_members in SQL
        sf = SavedFilter(
            filter_id=1, owner_id="u1", guild_id="g1", name="Spy",
            criteria=SavedFilterCriteria(project_id=99),
            created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
        )
        assert await org_service.execute_saved_filter(sf, user_id="u1", guild_id=None) == []

        with patch.object(org_service.db, "afetchall", new=AsyncMock(return_value=[])) as mock_all:
            await org_service.execute_saved_filter(sf, user_id="u1", guild_id="g1")
            assert "project_members" in mock_all.await_args.args[0]

            sf_guild = SavedFilter(
                filter_id=2, owner_id="u1", guild_id="g1", name="GuildAll",
                criteria=SavedFilterCriteria(),
                created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
            )
            await org_service.execute_saved_filter(sf_guild, user_id="u1", guild_id="g1")
            assert "project_members" in mock_all.await_args.args[0]

        # 2. /dayplan and /search (personal) defer with ephemeral=True in guild channels
        dp_cog = DayPlannerCog(MagicMock())
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=42)
        inter.guild = MagicMock(id=100)
        inter.guild_id = 100
        inter.response = MagicMock(defer=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())
        inter.original_response = AsyncMock(return_value=MagicMock())

        with (
            patch("day_planner.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("day_planner.cog.ensure_user", new=AsyncMock()),
            patch("day_planner.cog.get_user_timezone", new=AsyncMock(return_value="UTC")),
            patch("day_planner.cog.optimize_day_schedule", new=AsyncMock(return_value=MagicMock(first_task_id=None, first_task_title=None))),
            patch("day_planner.cog.build_day_plan_embed", return_value=discord.Embed(title="Day")),
            patch("day_planner.cog.DayPlanActionView", return_value=MagicMock()),
        ):
            await _cb(dp_cog.dayplan)(dp_cog, inter)
            assert inter.response.defer.await_args.kwargs.get("ephemeral") is True
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True

        sr_cog = SearchRecommendationCog(MagicMock())
        inter.response.defer.reset_mock()
        inter.followup.send.reset_mock()
        with (
            patch("search_recommendation.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("search_recommendation.cog.get_user_timezone", new=AsyncMock(return_value="UTC")),
            patch("search_recommendation.cog.ensure_user", new=AsyncMock()),
            patch("search_recommendation.cog.search_svc.search", new=AsyncMock(return_value=MagicMock())),
            patch("search_recommendation.cog.build_search_embed", return_value=discord.Embed(title="Search")),
            patch("search_recommendation.cog.SearchResultsView", return_value=MagicMock()),
        ):
            await sr_cog.search.callback(sr_cog, inter, query="secret")
            assert inter.response.defer.await_args.kwargs.get("ephemeral") is True
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True

    @pytest.mark.asyncio
    async def test_history_blocks_private_tasks_fixes_html_entities_and_cancelled_overdue(self) -> None:
        from types import SimpleNamespace
        from history_reporting import service as hr_service
        from history_reporting.cog import HistoryReportingCog

        private_task = {
            "task_id": 50, "task": "Private Audit", "owner_id": "owner_1",
            "status": "Pending", "priority": 3, "deadline": None, "description": "secret",
            "is_deleted": False, "created_at": None, "project_id": 4, "guild_id": "g1",
            "is_private": True, "category_name": None,
        }
        fake_proj = SimpleNamespace(owner_id="proj_owner")

        # 1. Regular member denied read and edit on private project task
        with (
            patch.object(hr_service.db, "afetchone", new=AsyncMock(return_value=private_task)),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=fake_proj)),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value="member")),
        ):
            assert await hr_service._fetch_accessible_task_row(50, "member_2", guild_id="g1") is None
            assert await hr_service._can_edit_task(private_task, "member_2", guild_id="g1") is False

        # 2. Cancelled task with past deadline is NOT marked overdue in HTML export
        html_out = hr_service.generate_interactive_html(
            tasks=[{"task_id": 1, "task": "Old Cancelled", "status": "Cancelled", "priority": 2, "deadline": "2020-01-01T00:00:00+00:00"}],
            categories=[],
            user_id="u1",
        )
        assert 'data-status="cancelled"' in html_out
        assert 'data-overdue="false"' in html_out

        # 3. /retrospective uses Unicode — and • instead of &mdash; / &bull;
        hcog = HistoryReportingCog(MagicMock())
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=42)
        inter.response = MagicMock(defer=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())
        fake_retro = SimpleNamespace(
            week_str="2026-W48", coaching_tip="Great job!", completed_tasks=3, total_tasks=4,
            completion_rate=75.0, snooze_count_total=2,
            top_snoozed_tasks=[{"name": "Hard Task", "snooze_count": 2}],
            overdue_carryover_tasks=[],
            category_distribution={"Work": 3, "Home": 1},
        )
        with (
            patch("history_reporting.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("history_reporting.cog.ensure_user", new=AsyncMock()),
            patch("history_reporting.cog.history_service.get_weekly_retrospective_data", new=AsyncMock(return_value=fake_retro)),
            patch("history_reporting.cog.WeeklyRetrospectiveView", return_value=MagicMock()),
        ):
            await hcog.retrospective_cmd.callback(hcog, inter)
            sent_embed = inter.followup.send.await_args.kwargs["embed"]
            joined_values = " ".join((f.value or "") for f in sent_embed.fields)
            assert "&mdash;" not in joined_values
            assert "&bull;" not in joined_values

    @pytest.mark.asyncio
    async def test_autocomplete_membership_doc_ephemeral_and_federation_list_guard(self) -> None:
        from types import SimpleNamespace
        from custom_fields.cog import CustomFieldsCog, _field_key_autocomplete
        from changelog.cog import _sprint_autocomplete
        from federation.cog import FederationCog
        from collaboration.service import ProjectNotFound

        non_admin = MagicMock(id=88, guild_permissions=SimpleNamespace(administrator=False, manage_guild=False))
        inter = MagicMock(spec=discord.Interaction)
        inter.user = non_admin
        inter.guild = MagicMock(id=100)
        inter.guild_id = 100
        inter.namespace = SimpleNamespace(project_id=5)
        inter.response = MagicMock(defer=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())

        # 1. _field_key_autocomplete & _sprint_autocomplete enforce project_members for non-admins
        with patch("custom_fields.cog.db.afetchall", new=AsyncMock(return_value=[])) as mock_cf:
            await _field_key_autocomplete(inter, "env")
            assert "project_members" in mock_cf.await_args.args[0]

        with patch("changelog.cog.db.afetchall", new=AsyncMock(return_value=[])) as mock_cl:
            await _sprint_autocomplete(inter, "sprint")
            assert "project_members" in mock_cl.await_args.args[0]

        # 2. field_delete catches ProjectNotFound cleanly
        cf_cog = CustomFieldsCog(MagicMock())
        with (
            patch("custom_fields.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("custom_fields.cog.ensure_user", new=AsyncMock()),
            patch("custom_fields.cog.field_service.delete_field_definition", new=AsyncMock(side_effect=ProjectNotFound(999))),
        ):
            await cf_cog.field_delete.callback(cf_cog, inter, project_id=999, field_key="env")
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True

        # 3. federation_list denies non-members
        fed_cog = FederationCog(MagicMock())
        inter.followup.send.reset_mock()
        with (
            patch("federation.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("federation.cog.service.has_federated_access", new=AsyncMock(return_value=True)),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=SimpleNamespace(owner_id="1"))),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value=None)),
            patch("federation.cog.service.get_project_federation_links", new=AsyncMock()) as mock_links,
        ):
            await fed_cog.federation_list.callback(fed_cog, inter, project_id=5)
            mock_links.assert_not_awaited()
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True

    @pytest.mark.asyncio
    async def test_reaction_quick_complete_enforces_dod_signoff_blockers_and_ignores_bots(self) -> None:
        from types import SimpleNamespace
        from discord_native.reaction_cog import ReactionCog

        bot = MagicMock(user=MagicMock(id=111))
        cog = ReactionCog(bot)

        # 1. Bot member reaction is ignored completely
        bot_payload = MagicMock(user_id=222, member=SimpleNamespace(bot=True), emoji=SimpleNamespace(name="✅"))
        cog._handle_quick_complete = AsyncMock()
        await cog.on_raw_reaction_add(bot_payload)
        cog._handle_quick_complete.assert_not_awaited()

        # 2. _handle_quick_complete SQL enforces DoD checklists, all_signoff, blockers & guild_id
        cog2 = ReactionCog(bot)
        msg = MagicMock(author=MagicMock(id=111), embeds=[discord.Embed(title="Task #42")], add_reaction=AsyncMock())
        ch = MagicMock(fetch_message=AsyncMock(return_value=msg))
        bot.get_channel.return_value = ch
        payload = MagicMock(channel_id=10, message_id=20, guild_id=999)

        with patch("discord_native.reaction_cog.db.execute", new=AsyncMock(return_value="UPDATE 0")) as mock_exec:
            await cog2._handle_quick_complete(payload, "42")
            sql_called, params = mock_exec.await_args.args
            assert "task_checklists" in sql_called
            assert "all_signoff" in sql_called
            assert "project_task_dependencies" in sql_called
            assert "guild_id = $3" in sql_called
            assert params == (42, "42", "999")

    @pytest.mark.asyncio
    async def test_background_loops_resilience_and_focus_in_progress(self) -> None:
        from datetime import date, datetime, timezone
        from gamification.cog import GamificationCog
        from focus.cog import FocusCog
        from standup.cog import StandupCog

        # 1. streak_reminder_loop skips 'deleted_user' without crashing
        bot = MagicMock()
        bot.wait_until_ready = AsyncMock()
        with patch("discord.ext.tasks.Loop.start"):
            gcog = GamificationCog(bot)

        fake_now = datetime(2026, 11, 29, 20, 5, tzinfo=timezone.utc)
        yesterday = date(2026, 11, 28)
        rows = [
            {"user_id": "deleted_user", "timezone": "UTC", "streak_days": 5, "streak_last_completion": yesterday, "vacation_until": None},
        ]
        with (
            patch("gamification.cog.db.afetchall", new=AsyncMock(return_value=rows)),
            patch("gamification.cog.datetime") as mock_dt,
            patch("gamification.cog.service.claim_streak_reminder", new=AsyncMock()) as mock_claim,
        ):
            mock_dt.now.return_value = fake_now
            await gcog.streak_reminder_loop()
            mock_claim.assert_not_awaited()

        # 2. focus session_loop, voice_room_loop & standup_schedule_loop catch transient DB errors
        with patch("discord.ext.tasks.Loop.start"):
            fcog = FocusCog(bot)
            scog = StandupCog(bot)

        with patch("focus.cog.db.afetchall", new=AsyncMock(side_effect=RuntimeError("DB timeout"))):
            await fcog.session_loop()
        with patch("focus.cog.voice_service.get_all_active_voice_rooms", new=AsyncMock(side_effect=RuntimeError("DB timeout"))):
            await fcog.voice_room_loop()
        with patch("standup.cog.service.get_all_active_standup_configs", new=AsyncMock(side_effect=RuntimeError("DB timeout"))):
            await scog.standup_schedule_loop()

    @pytest.mark.asyncio
    async def test_kudos_blocks_private_and_non_member_project_tasks_and_quests_bounds(self) -> None:
        from types import SimpleNamespace
        from kudos import service as kudos_service
        from quests import service as quests_service

        # 1. kudos blocks attaching sender's own private task to public kudos
        with (
            patch.object(kudos_service.db, "fetchone", new=AsyncMock(side_effect=[
                {"count": 0},
                {"task": "My Secret", "owner_id": "u1", "guild_id": "g1", "project_id": None, "is_private": True},
            ])),
        ):
            with pytest.raises(ValueError, match="private"):
                await kudos_service.send_kudos("g1", "u1", "u2", "Thanks!", task_id=10)

        # 2. kudos blocks attaching project task from a project sender is not a member of
        with (
            patch.object(kudos_service.db, "fetchone", new=AsyncMock(side_effect=[
                {"count": 0},
                {"task": "Proj Task", "owner_id": "u9", "guild_id": "g1", "project_id": 5, "is_private": False},
            ])),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=SimpleNamespace(owner_id="u9"))),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value=None)),
        ):
            with pytest.raises(ValueError, match="member"):
                await kudos_service.send_kudos("g1", "u1", "u2", "Thanks!", task_id=11)

        # 3. quests.create_quest rejects blank title and clamps exp_reward <= 5000
        with pytest.raises(ValueError, match="empty"):
            await quests_service.create_quest("g1", "u1", "   ", target_tasks=10)

        captured_params: tuple | None = None

        async def _fake_quest_fetchone(sql: str, params: tuple):
            nonlocal captured_params
            captured_params = params
            return {
                "quest_id": 1, "guild_id": "g1", "creator_id": "u1", "title": "Raid",
                "description": None, "target_tasks": 10, "completed_tasks": 0,
                "min_tasks_per_member": 1, "exp_reward": params[6], "badge_reward": params[7],
                "start_date": params[8], "end_date": params[9], "status": "active", "created_at": params[8],
            }

        with (
            patch.object(quests_service.db, "fetchone", side_effect=_fake_quest_fetchone),
            patch.object(quests_service.db.query_cache, "invalidate_table"),
        ):
            q = await quests_service.create_quest("g1", "u1", "Raid", target_tasks=10, exp_reward=999999)
            assert captured_params is not None
            assert captured_params[6] == 5000
            assert q.exp_reward == 5000



class TestRound9SystemWideBugfixes:
    """Regression tests for Round 9 system-wide view/modal auth, privacy & crash bugfixes."""

    @pytest.mark.asyncio
    async def test_agile_views_retro_auth_hex_color_and_sprint_close_error(self) -> None:
        from types import SimpleNamespace
        from agile.models import Epic
        from agile.views import RetroBoardView, SprintCloseConfirmView, build_epic_embed

        # 1. Malformed hex color on Epic falls back cleanly to 0x5865F2
        bad_epic = Epic(epic_id=1, project_id=5, name="Alpha", color="#xyz")
        embed = build_epic_embed(bad_epic, [], lang="en")
        assert embed.color is not None and embed.color.value == 0x5865F2

        # 2. RetroBoardView.btn_convert_actions denies non-member
        non_member = MagicMock(id=77, guild_permissions=SimpleNamespace(administrator=False))
        inter = MagicMock(spec=discord.Interaction)
        inter.user = non_member
        inter.guild = MagicMock(id=100)
        inter.response = MagicMock(send_message=AsyncMock(), defer=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())

        retro_view = RetroBoardView(sprint_id=10, project_id=5, lang="en")
        with (
            patch("collaboration.service.get_project", new=AsyncMock(return_value=SimpleNamespace(owner_id="1"))),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value=None)),
            patch("agile.views.service.convert_action_items_to_tasks", new=AsyncMock()) as mock_conv,
        ):
            await retro_view.btn_convert_actions.callback(inter)
            mock_conv.assert_not_awaited()
            assert inter.response.send_message.await_args.kwargs.get("ephemeral") is True

        # 3. SprintCloseConfirmView.btn_backlog catches close_sprint errors cleanly
        close_view = SprintCloseConfirmView(sprint_id=10, project_id=5, lang="en")
        with patch("agile.views.service.close_sprint", new=AsyncMock(side_effect=RuntimeError("Sprint already closed"))):
            await close_view.btn_backlog.callback(inter)
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True
            assert "Sprint already closed" in inter.followup.send.await_args.args[0]

    @pytest.mark.asyncio
    async def test_knowledge_base_modal_ephemeral_and_viewer_auth(self) -> None:
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from knowledge_base.models import ProjectDocument
        from knowledge_base import service as doc_service
        from knowledge_base.views import DocCreateModal, DocViewerView

        doc = ProjectDocument(
            doc_id=7,
            guild_id="100",
            project_id=5,
            task_id=42,
            title="Secret Runbook",
            slug="secret-runbook",
            content_markdown="Top secret notes",
            doc_type="runbook",
            author_id="1",
            updated_at=datetime.now(timezone.utc),
        )

        # 1. DocCreateModal sends ephemeral=True when linked to a task
        modal = DocCreateModal(guild_id="100", lang="en", project_id=5, task_id=42)
        modal.doc_title._value = "Secret Runbook"
        modal.doc_slug._value = "secret-runbook"
        modal.doc_content._value = "Top secret notes"

        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=1, guild_permissions=SimpleNamespace(administrator=False))
        inter.guild = MagicMock(id=100)
        inter.response = MagicMock(send_message=AsyncMock(), send_modal=AsyncMock())

        with patch("knowledge_base.views.doc_service.create_document", new=AsyncMock(return_value=doc)):
            await modal.on_submit(inter)
            assert inter.response.send_message.await_args.kwargs.get("ephemeral") is True

        # 2. DocViewerView export_btn & edit_btn block unauthorized user via _verify_scope_access
        viewer = DocViewerView(doc=doc, guild_id="100", user_id="1", lang="en")
        outsider_inter = MagicMock(spec=discord.Interaction)
        outsider_inter.user = MagicMock(id=99, guild_permissions=SimpleNamespace(administrator=False))
        outsider_inter.guild = MagicMock(id=100)
        outsider_inter.response = MagicMock(send_message=AsyncMock(), send_modal=AsyncMock())

        with patch(
            "knowledge_base.views.doc_service._verify_scope_access",
            new=AsyncMock(side_effect=doc_service.DocumentAccessDenied("permission_denied")),
        ):
            await viewer.export_btn.callback(outsider_inter)
            assert outsider_inter.response.send_message.await_args.kwargs.get("ephemeral") is True
            assert "file" not in outsider_inter.response.send_message.await_args.kwargs

            outsider_inter.response.send_message.reset_mock()
            await viewer.edit_btn.callback(outsider_inter)
            outsider_inter.response.send_modal.assert_not_awaited()
            assert outsider_inter.response.send_message.await_args.kwargs.get("ephemeral") is True

    @pytest.mark.asyncio
    async def test_time_tracking_timesheet_ephemeral_and_csv_export_owner_check(self) -> None:
        from time_tracking.cog import TimeTrackingCog
        from time_tracking.models import TimesheetSummary
        from time_tracking.views import TimesheetExportView

        ts = TimesheetSummary(
            user_id="10",
            period="week",
            total_hours=5.0,
            billable_hours=5.0,
            non_billable_hours=0.0,
            entries=[],
            project_hours={},
        )

        # 1. /time timesheet responds ephemerally and passes caller_id to TimesheetExportView
        cog = TimeTrackingCog(MagicMock())
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=20, display_name="Caller")
        inter.guild_id = 100
        inter.response = MagicMock(defer=AsyncMock(), send_message=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())
        target = MagicMock(id=10, display_name="TargetUser")

        with (
            patch("time_tracking.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("time_tracking.cog.ensure_user", new=AsyncMock()),
            patch("time_tracking.cog.service.get_user_timesheet", new=AsyncMock(return_value=ts)),
        ):
            await _cb(cog.time_timesheet)(cog, inter, member=target, period=None)
            inter.response.defer.assert_awaited_once_with(ephemeral=True)
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True
            view_sent = inter.followup.send.await_args.kwargs["view"]
            assert isinstance(view_sent, TimesheetExportView)
            assert view_sent.caller_id == "20"

        # 2. TimesheetExportView.export_button blocks another user
        stranger_inter = MagicMock(spec=discord.Interaction)
        stranger_inter.user = MagicMock(id=999)
        stranger_inter.response = MagicMock(send_message=AsyncMock())
        view = TimesheetExportView(ts, "TargetUser", lang="en", caller_id="20")
        with patch("time_tracking.views.service.export_timesheet_csv") as mock_csv:
            await view.export_button.callback(stranger_inter)
            mock_csv.assert_not_called()
            assert stranger_inter.response.send_message.await_args.kwargs.get("ephemeral") is True

    @pytest.mark.asyncio
    async def test_task_views_edit_private_ephemeral_delete_guild_id_and_snooze_guards(self) -> None:
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace
        from handlers.task_views import DeleteConfirmView, EditTaskModal, SnoozeConfirmView

        future_dt = datetime.now(timezone.utc) + timedelta(days=5)
        future_str = future_dt.strftime("%d/%m/%Y %H:%M")

        # 1. EditTaskModal.on_submit sends ephemeral=True for a private task
        row = {
            "task_id": 55,
            "task": "Secret Task",
            "deadline": future_dt.isoformat(),
            "priority": 1,
            "description": "old desc",
            "tags": "",
            "status": "Pending",
            "owner_id": "10",
            "is_private": True,
            "is_pinned": False,
            "recurring": False,
            "recurrence_rule": None,
        }
        modal = EditTaskModal(task_row=row, lang="en", tz_name="UTC")
        modal.task_name._value = "Secret Task Updated"
        modal.deadline._value = future_str
        modal.priority._value = "1"
        modal.description._value = "old desc"
        modal.tags._value = ""

        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=10, guild_permissions=SimpleNamespace(administrator=False))
        inter.guild = MagicMock(id=100)
        inter.response = MagicMock(send_message=AsyncMock(), defer=AsyncMock(), is_done=MagicMock(return_value=False))
        inter.followup = MagicMock(send=AsyncMock())
        inter.edit_original_response = AsyncMock()

        with (
            patch("handlers.task_views.get_user_timezone", new=AsyncMock(return_value="UTC")),
            patch("handlers.task_views.check_duplicate_task", new=AsyncMock(return_value=None)),
            patch("handlers.task_views.db.aexecute", new=AsyncMock(return_value="UPDATE 1")),
            patch("handlers.task_views.db.alog_action", new=AsyncMock()),
            patch("handlers.task_views.db.invalidate_stats"),
            patch("handlers.task_views.db.afetchone", new=AsyncMock(return_value=row)),
            patch("handlers.task_views.build_task_embed", return_value=discord.Embed(title="Secret")),
            patch("handlers.task_views._send_dm", new=AsyncMock()),
        ):
            await modal.on_submit(inter)
            assert inter.response.send_message.await_args.kwargs.get("ephemeral") is True

        # 2. DeleteConfirmView.confirm passes guild_id to soft_delete_task
        del_view = DeleteConfirmView(task_id=55, uid="10", lang="en")
        with (
            patch("recovery.service.soft_delete_task", new=AsyncMock(return_value=True)) as mock_del,
            patch("handlers.task_views._send_dm", new=AsyncMock()),
        ):
            await del_view.confirm.callback(inter)
            assert mock_del.await_args.kwargs.get("guild_id") == "100"

        # 3. SnoozeConfirmView.confirm guards is_deleted=FALSE & active status, and invalidates tasks cache
        snz_view = SnoozeConfirmView(
            task_id=55, uid="10", lang="en", new_deadline_iso=future_dt.isoformat(), tz_name="UTC"
        )
        with (
            patch("handlers.task_views.db.aexecute", new=AsyncMock(return_value="UPDATE 1")) as mock_snz,
            patch("handlers.task_views.db.alog_action", new=AsyncMock()),
            patch("handlers.task_views.db.query_cache.invalidate_tables") as mock_inv,
            patch("handlers.task_views.db.invalidate_stats"),
        ):
            await snz_view.confirm.callback(inter)
            sql = mock_snz.await_args.args[0]
            assert "is_deleted=FALSE" in sql
            assert "status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')" in sql
            mock_inv.assert_called_once_with(["tasks"])

        # Also check UPDATE 0 returns task_not_found instead of claiming success
        inter.followup.send.reset_mock()
        with patch("handlers.task_views.db.aexecute", new=AsyncMock(return_value="UPDATE 0")):
            await snz_view.confirm.callback(inter)
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True

    @pytest.mark.asyncio
    async def test_collaboration_dropdown_auth_safe_hex_and_ephemeral_board(self) -> None:
        from types import SimpleNamespace
        from collaboration.cog import CollaborationCog
        from collaboration.models import BoardData, Project
        from collaboration.views import ProjectSelectDropdown, _safe_hex_color

        # 1. _safe_hex_color handles invalid hex cleanly
        assert _safe_hex_color("#zzz") == 0x5865F2
        assert _safe_hex_color("#FF00AA") == 0xFF00AA

        # 2. ProjectSelectDropdown denies non-member
        from datetime import datetime, timezone
        now_utc = datetime.now(timezone.utc)
        proj = Project(
            project_id=5,
            guild_id="100",
            name="SecretProj",
            description="Secret",
            owner_id="1",
            status="active",
            emoji="📁",
            color="#badhex",
            channel_id=None,
            role_id=None,
            created_at=now_utc,
            updated_at=now_utc,
        )
        dd = ProjectSelectDropdown([proj], uid="88", lang="en")
        dd._values.clear()
        dd._values.append("5")

        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=88, guild_permissions=SimpleNamespace(administrator=False))
        inter.guild = MagicMock(id=100)
        inter.response = MagicMock(defer=AsyncMock(), send_message=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())
        inter.original_response = AsyncMock(return_value=MagicMock())

        with (
            patch("collaboration.views.service.get_project", new=AsyncMock(return_value=proj)),
            patch("collaboration.views.service.get_member_role", new=AsyncMock(return_value=None)),
            patch("collaboration.views.service.get_project_stats", new=AsyncMock()) as mock_stats,
        ):
            await dd.callback(inter)
            mock_stats.assert_not_awaited()
            assert inter.response.send_message.await_args.kwargs.get("ephemeral") is True

        # 3. /project board defers and responds ephemerally
        cog = CollaborationCog(MagicMock())
        inter.response.defer.reset_mock()
        inter.followup.send.reset_mock()
        fake_board = BoardData(project=proj, pending=[], in_progress=[], completed=[], cancelled=[])
        with (
            patch("collaboration.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("collaboration.cog.service.get_project", new=AsyncMock(return_value=proj)),
            patch("collaboration.cog.service.require_role", new=AsyncMock()),
            patch("collaboration.cog.service.get_project_board", new=AsyncMock(return_value=fake_board)),
        ):
            await cog.project_board.callback(cog, inter, project_id=5, swimlane=None)
            assert inter.response.defer.await_args.kwargs.get("ephemeral") is True
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True

    @pytest.mark.asyncio
    async def test_dod_force_confirm_blocks_all_signoff_and_active_blockers(self) -> None:
        from types import SimpleNamespace
        from routine_workflows.views import DoDForceConfirmView

        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=10)
        inter.response = MagicMock(defer=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())

        view = DoDForceConfirmView(task_id=42, task_name="Deploy", user_id="10", lang="en", pending_items=[])

        # 1. Blocks when all_signoff still has pending assignees
        with (
            patch(
                "routine_workflows.views.db.afetchone",
                new=AsyncMock(return_value={"project_id": 5, "assignment_mode": "all_signoff"}),
            ),
            patch(
                "assignments.service.get_assignment_summary",
                new=AsyncMock(return_value=SimpleNamespace(pending_user_ids=["20"], role_ids=[])),
            ),
            patch("gamification.service.complete_personal_task", new=AsyncMock()) as mock_complete,
        ):
            await view.force_complete.callback(inter)
            mock_complete.assert_not_awaited()
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True

        # 2. Blocks when active project_task_dependencies blockers exist
        inter.followup.send.reset_mock()
        with (
            patch(
                "assignments.service.is_review_gate_satisfied",
                new=AsyncMock(return_value=(True, "")),
            ),
            patch(
                "routine_workflows.views.db.afetchone",
                new=AsyncMock(side_effect=[
                    {"project_id": 5, "assignment_mode": "any"},
                    {"blocked_by_task_id": 41, "task": "Prereq"},
                ]),
            ),
            patch("gamification.service.complete_personal_task", new=AsyncMock()) as mock_complete2,
        ):
            await view.force_complete.callback(inter)
            mock_complete2.assert_not_awaited()
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True

    @pytest.mark.asyncio
    async def test_history_view_no_html_entity_and_search_select_membership(self) -> None:
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from history_reporting.models import TaskAuditEvent, TaskAuditHistory
        from history_reporting.views import TaskHistoryView
        from search_recommendation.views import TaskSelectFromSearch

        # 1. TaskHistoryView.make_embed uses bullet • instead of literal &bull;
        ev = TaskAuditEvent(
            log_id=1,
            user_id="10",
            action="task_created",
            target_id="42",
            detail="Created",
            created_at=datetime.now(timezone.utc),
        )
        history = TaskAuditHistory(
            task_id=42,
            task_name="Demo",
            owner_id="10",
            current_status="Pending",
            current_priority=1,
            category_name="Work",
            creator_id="10",
            created_at=datetime.now(timezone.utc),
            snooze_count=0,
            events=[ev],
        )
        hview = TaskHistoryView(history=history, user_id="10", lang="en")
        embed = hview.make_embed()
        assert len(embed.fields) == 1
        field_name = embed.fields[0].name or ""
        assert "&bull;" not in field_name
        assert "•" in field_name

        # 2. TaskSelectFromSearch.callback blocks non-member on a project task
        item = SimpleNamespace(task_id=42, task="Proj Secret", deadline=None)
        select = TaskSelectFromSearch([item], uid="88", lang="en", tz_name="UTC")
        select._values.clear()
        select._values.append("42")

        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=88, guild_permissions=SimpleNamespace(administrator=False))
        inter.guild = MagicMock(id=100)
        inter.response = MagicMock(defer=AsyncMock(), send_message=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())

        proj_task_row = {
            "task_id": 42,
            "task": "Proj Secret",
            "owner_id": "1",
            "project_id": 5,
            "guild_id": "100",
            "is_private": False,
            "priority": 1,
            "is_pinned": False,
        }
        with (
            patch("core.database.db.afetchone", new=AsyncMock(return_value=proj_task_row)),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=SimpleNamespace(owner_id="1", guild_id="100"))),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value=None)),
        ):
            await select.callback(inter)
            inter.response.defer.assert_awaited_once_with(ephemeral=True)
            assert inter.followup.send.await_args.kwargs.get("ephemeral") is True
            assert "embed" not in inter.followup.send.await_args.kwargs

    @pytest.mark.asyncio
    async def test_standup_ensure_user_and_cpm_roadmap_modal_gantt_guards(self) -> None:
        from types import SimpleNamespace
        from cpm_roadmap.models import CPMGraphResult
        from cpm_roadmap.views import GanttSwitchView, MilestoneCreateModal
        from standup.views import StandupSubmitModal

        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=77, guild_permissions=SimpleNamespace(administrator=False))
        inter.guild = MagicMock(id=100)
        inter.response = MagicMock(send_message=AsyncMock(), defer=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())

        # 1. StandupSubmitModal rejects blank fields and calls ensure_user before submit_standup
        smodal = StandupSubmitModal(guild_id="100", lang="en")
        smodal.yesterday_input._value = "   "
        smodal.today_input._value = "Work"
        smodal.blockers_input._value = ""
        with patch("standup.views.service.submit_standup", new=AsyncMock()) as mock_sub:
            await smodal.on_submit(inter)
            mock_sub.assert_not_awaited()
            assert inter.response.send_message.await_args.kwargs.get("ephemeral") is True

        smodal.yesterday_input._value = "Finished #1"
        with (
            patch("standup.views.ensure_user", new=AsyncMock()) as mock_ensure,
            patch("standup.views.service.submit_standup", new=AsyncMock()) as mock_sub2,
        ):
            await smodal.on_submit(inter)
            mock_ensure.assert_awaited_once_with("77", "en")
            mock_sub2.assert_awaited_once()

        # 2. MilestoneCreateModal rejects blank title and blocks non-member/viewer
        mmodal = MilestoneCreateModal(project_id=5, lang="en")
        mmodal.title_input._value = "   "
        mmodal.date_input._value = "2026-12-31"
        with patch("cpm_roadmap.views.roadmap_service.create_milestone", new=AsyncMock()) as mock_ms:
            await mmodal.on_submit(inter)
            mock_ms.assert_not_awaited()

        mmodal.title_input._value = "Beta Release"
        with (
            patch("collaboration.service.get_project", new=AsyncMock(return_value=SimpleNamespace(owner_id="1"))),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value="viewer")),
            patch("cpm_roadmap.views.roadmap_service.create_milestone", new=AsyncMock()) as mock_ms2,
        ):
            await mmodal.on_submit(inter)
            mock_ms2.assert_not_awaited()
            assert inter.response.send_message.await_args.kwargs.get("ephemeral") is True

        # 3. GanttSwitchView.btn_cpm blocks non-member
        cpm = CPMGraphResult(
            project_id=5,
            nodes={},
            critical_path=[],
            total_duration_hours=0.0,
            total_duration_days=0.0,
        )
        gview = GanttSwitchView(cpm_result=cpm, project_name="Proj", lang="en")
        inter.response.send_message.reset_mock()
        with (
            patch("collaboration.service.get_project", new=AsyncMock(return_value=SimpleNamespace(owner_id="1"))),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value=None)),
        ):
            await gview.btn_cpm.callback(inter)
            assert inter.response.send_message.await_args.kwargs.get("ephemeral") is True
            assert "embed" not in inter.response.send_message.await_args.kwargs



class TestRound10SystemWideBugfixes:
    """Regression tests for Round 10 system-wide bugfixes across all 8 categories."""

    def test_postgres_config_reads_documented_environment_variables(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from core.config import DatabaseConfig

        values = {
            "SUPABASE_HOST": "db.example.test",
            "SUPABASE_PORT": "6543",
            "SUPABASE_DB": "appdb",
            "SUPABASE_USER": "app_user",
            "SUPABASE_PASSWORD": "safe-placeholder",
        }
        for key, value in values.items():
            monkeypatch.setenv(key, value)

        db_config = DatabaseConfig.from_env()
        assert db_config.host == values["SUPABASE_HOST"]
        assert db_config.port == 6543
        assert db_config.database == values["SUPABASE_DB"]
        assert db_config.user == values["SUPABASE_USER"]
        assert db_config.password == values["SUPABASE_PASSWORD"]

        monkeypatch.setenv("SUPABASE_PASSWORD", "")
        with pytest.raises(SystemExit):
            DatabaseConfig.from_env()

    @pytest.mark.asyncio
    async def test_janitor_audit_cutoff_uses_database_timestamp_type(self) -> None:
        from recovery.janitor import compact_old_audit_logs

        grouped_rows = [{
            "period_month": "2026-01",
            "action": "task_completed",
            "event_count": 2,
            "unique_users": 1,
        }]
        with (
            patch("recovery.janitor.db.afetchall", new=AsyncMock(return_value=grouped_rows)) as mock_fetch,
            patch("recovery.janitor.db.aexecute", new=AsyncMock()) as mock_execute,
            patch("recovery.janitor.db.query_cache.invalidate_tables") as mock_invalidate,
        ):
            assert await compact_old_audit_logs(days=180) == 2

        select_sql = mock_fetch.await_args.args[0]
        delete_sql = mock_execute.await_args_list[-1].args[0]
        expected_cutoff = "(CURRENT_TIMESTAMP - INTERVAL '180 days')::timestamp"
        assert expected_cutoff in select_sql
        assert expected_cutoff in delete_sql
        assert len(mock_fetch.await_args.args) == 1
        assert len(mock_execute.await_args_list[-1].args) == 1
        mock_invalidate.assert_called_once_with(["audit_log", "audit_log_summary"])

    @pytest.mark.asyncio
    async def test_db_write_cache_bypass_ensure_user_no_poison_and_rls_sql(self) -> None:
        from pathlib import Path
        from core.database import _is_heartbeat_only_sql, _is_write_sql

        # 1. _is_write_sql detects INSERT/UPDATE/DELETE ... RETURNING & mutating CTEs
        assert _is_write_sql("UPDATE sprint_retros SET votes = votes + 1 RETURNING votes") is True
        assert _is_write_sql("INSERT INTO tasks (task) VALUES ($1) RETURNING task_id") is True
        assert _is_write_sql("WITH del AS (DELETE FROM audit_log RETURNING *) SELECT * FROM del") is True
        assert _is_write_sql("SELECT * FROM tasks WHERE task_id = $1") is False

        # 2. _is_heartbeat_only_sql does NOT skip real task edits/snoozes resetting last_reminder=NULL
        assert _is_heartbeat_only_sql("UPDATE tasks SET last_reminder=NOW() WHERE task_id=$1") is True
        assert _is_heartbeat_only_sql(
            "UPDATE tasks SET deadline=$1, dm_reminded=0, last_reminder=NULL, updated_at=NOW() WHERE task_id=$2"
        ) is False

        # 3. ensure_user does not poison UserCache when ON CONFLICT DO NOTHING returns INSERT 0 0
        uid = "round10_existing_user"
        db.user_cache.invalidate(uid)
        with patch.object(db, "aexecute", new=AsyncMock(return_value="INSERT 0 0")):
            await ensure_user(uid, "en")
        assert db.user_cache.get(uid) is None

        # 4. 01_rls_functions.sql has valid SQL comments (no Python triple quotes) and SET search_path
        sql_text = Path("security_rls/sql/01_rls_functions.sql").read_text(encoding="utf-8")
        assert '"""' not in sql_text
        assert "SET search_path = public, pg_temp" in sql_text

    @pytest.mark.asyncio
    async def test_runtime_crashes_rpg_status_kanban_wip_discussion_and_signed_url(self) -> None:
        from types import SimpleNamespace
        from collaboration.models import BoardData, Project, ProjectTask
        from collaboration.views import TaskDiscussionView, build_board_embed
        from gamification.cog import GamificationCog
        from storage.client import SupabaseStorageClient

        # 1. /rpg status invokes level.callback cleanly instead of crashing on Command object
        bot = MagicMock()
        bot.wait_until_ready = AsyncMock()
        with patch("discord.ext.tasks.Loop.start"):
            gcog = GamificationCog(bot)
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=10, display_name="Hero")
        inter.guild_id = None
        inter.response = MagicMock(send_message=AsyncMock())
        with patch.object(gcog.level, "_callback", new=AsyncMock()) as mock_level_cb:
            await _cb(gcog.rpg_status)(gcog, inter, None)
            mock_level_cb.assert_awaited_once_with(gcog, inter, None)

        # /rpg leaderboard rejects DMs
        with patch("gamification.cog.get_user_lang", new=AsyncMock(return_value="en")):
            await _cb(gcog.rpg_leaderboard)(gcog, inter)
            assert inter.response.send_message.await_args.kwargs.get("ephemeral") is True

        # 2. build_board_embed handles wip_limit=None on in_progress column without TypeError
        now_utc = datetime.now(timezone.utc)
        proj = Project(
            project_id=5, guild_id="100", name="Proj", description="", owner_id="1",
            status="active", emoji="📁", color="#5865F2", channel_id=None, role_id=None,
            created_at=now_utc, updated_at=now_utc,
        )
        board = BoardData(project=proj, pending=[], in_progress=[], completed=[], cancelled=[])
        board.wip_limit = None  # type: ignore[assignment]
        embed = build_board_embed(board, "en", "in_progress")
        assert embed.title is not None

        # 3. TaskDiscussionView binds callback to task_select (not public_thread button)
        pt = ProjectTask(
            task_id=42, project_id=5, guild_id="100", task="Discuss", status="Pending",
            priority=1, deadline="", owner_id="1", description=None, tags=None,
            created_at=now_utc, updated_at=now_utc,
        )
        dview = TaskDiscussionView(5, "100", "en", "1", [pt])
        assert dview.public_thread.callback != dview._select_task
        dview.task_select._values.clear()
        dview.task_select._values.append("42")
        sel_inter = MagicMock(spec=discord.Interaction)
        sel_inter.user = MagicMock(id=1)
        sel_inter.response = MagicMock(edit_message=AsyncMock(), send_message=AsyncMock())
        await dview._select_task(sel_inter)
        assert dview.selected_task_id == 42

        # 4. get_signed_url prepends /storage/v1 when Supabase returns /object/sign/...
        client = SupabaseStorageClient("https://demo.supabase.co", "key", "bucket")
        fake_resp = MagicMock(status=200, json=AsyncMock(return_value={"signedURL": "/object/sign/bucket/a.png?token=xyz"}))
        fake_ctx = MagicMock(__aenter__=AsyncMock(return_value=fake_resp), __aexit__=AsyncMock(return_value=False))
        fake_session = MagicMock(post=MagicMock(return_value=fake_ctx))
        with patch.object(client, "_get_session", return_value=fake_session):
            signed = await client.get_signed_url("a.png")
            assert signed == "https://demo.supabase.co/storage/v1/object/sign/bucket/a.png?token=xyz"

    @pytest.mark.asyncio
    async def test_security_permissions_federation_gamification_eca_and_audit_filter(self) -> None:
        from types import SimpleNamespace
        from automation.cog import AutomationCog
        from automation import engine as auto_engine
        from collaboration.models import DEFAULT_ROLE_PERMISSIONS, PROJECT_PERMISSIONS, Project
        from collaboration import service as collab_service
        from gamification import service as gam_service
        from history_reporting import service as hr_service

        # 1. custom_fields._fetch_task_for_field_write allows project member (not blocked by non-existent can_edit_tasks)
        from custom_fields import service as cf_service
        now_utc = datetime.now(timezone.utc)
        proj = Project(
            project_id=5, guild_id="HOME_GUILD", name="HomeProj", description="", owner_id="owner1",
            status="active", emoji="📁", color="#5865F2", channel_id=None, role_id=None,
            created_at=now_utc, updated_at=now_utc,
        )
        shared_row = {
            "task_id": 10, "project_id": 5, "guild_id": "HOME_GUILD",
            "owner_id": "owner1", "is_private": False, "custom_fields": {},
        }
        with (
            patch("custom_fields.service.db.afetchone", new=AsyncMock(return_value=shared_row)),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=proj)),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value="member")),
            patch("collaboration.service.check_project_permission", new=AsyncMock(return_value=True)),
        ):
            fetched = await cf_service._fetch_task_for_field_write(10, "HOME_GUILD", "member_2")
            assert fetched["task_id"] == 10

        # 2. Partner-guild admin cannot bypass require_role on federated project
        with patch("collaboration.service.get_member_role", new=AsyncMock(return_value="viewer")):
            with pytest.raises(collab_service.ProjectPermissionError):
                await collab_service.require_role(
                    proj, "partner_admin", "lead", is_guild_admin=True, caller_guild_id="PARTNER_GUILD"
                )

        # 3. complete_personal_task(allow_assigned=True) uses real assignment EXISTS (not tautology)
        mock_conn = MagicMock()
        mock_conn.fetchrow = AsyncMock(return_value=None)
        mock_conn.transaction = MagicMock(return_value=AsyncMock(__aenter__=AsyncMock(), __aexit__=AsyncMock()))
        mock_acquire = MagicMock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=mock_conn), __aexit__=AsyncMock()))
        with patch("gamification.service.db.acquire", mock_acquire):
            await gam_service.complete_personal_task(99, "u2", allow_assigned=True)
            sql_used = mock_conn.fetchrow.await_args.args[0]
            assert "$2::text IS NOT NULL" not in sql_used
            assert "task_assignments" in sql_used

        # 4. Automation /automation create blocks assign_role escalation above actor's top_role
        auto_bot = MagicMock()
        auto_bot.wait_until_ready = AsyncMock()
        with patch("discord.ext.tasks.Loop.start"):
            acog = AutomationCog(auto_bot)
        admin_role = MagicMock(id=999, position=50, managed=False, is_default=MagicMock(return_value=False))
        mod_inter = MagicMock(spec=discord.Interaction)
        mod_inter.user = MagicMock(
            id=12,
            guild_permissions=SimpleNamespace(administrator=False, manage_guild=True),
            top_role=SimpleNamespace(position=10),
        )
        mod_inter.guild_id = 100
        mod_inter.guild = MagicMock(
            id=100, owner_id=1, get_role=MagicMock(return_value=admin_role),
            me=SimpleNamespace(top_role=SimpleNamespace(position=100)),
        )
        mod_inter.response = MagicMock(send_message=AsyncMock())
        choice = MagicMock(value="task_created")
        with (
            patch("automation.cog.ensure_user", new=AsyncMock()),
            patch("automation.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("automation.cog.engine.create_rule", new=AsyncMock()) as mock_create_rule,
        ):
            await _cb(acog.auto_create)(
                acog, mod_inter, "Escalate", choice, "{}", '{"assign_role": {"role_id": "999", "target_user_id": "12"}}'
            )
            mock_create_rule.assert_not_awaited()
            assert mod_inter.response.send_message.await_args.kwargs.get("ephemeral") is True

        # eval_conditions handles malformed int values safely
        assert auto_engine.eval_conditions({"priority_gte": "not_a_number"}, {"priority": 5}) is False

        # 5. get_task_audit_history filters audit_log by task-scoped actions
        with (
            patch("history_reporting.service._fetch_accessible_task_row", new=AsyncMock(return_value={
                "task_id": 5, "task": "Demo", "owner_id": "u1", "status": "Pending",
                "priority": 1, "deadline": None, "category_name": None, "created_at": now_utc, "is_deleted": False,
            })),
            patch("history_reporting.service.db.afetchall", new=AsyncMock(return_value=[])) as mock_audit,
        ):
            await hr_service.get_task_audit_history(5, "u1")
            audit_sql = mock_audit.await_args.args[0]
            assert "action LIKE 'task_%'" in audit_sql

    @pytest.mark.asyncio
    async def test_task_privacy_dedup_stats_refresh_reminders_and_recommend(self) -> None:
        from types import SimpleNamespace
        from handlers.reminders_cog import _build_digest_embed
        from handlers.task_views import EditTaskModal, TaskConflictView
        from handlers.tasks_cog import TaskStatsView
        from heuristics import dedup
        from search_recommendation.query_builder import SqlQueryBuilder

        # 1. EditTaskModal rejects clearing deadline on recurring task and rejects Unicode digit priority
        future_dt = datetime.now(timezone.utc) + timedelta(days=3)
        rec_row = {
            "task_id": 10, "task": "Daily", "deadline": future_dt.isoformat(),
            "priority": 1, "description": "", "tags": "", "status": "Pending",
            "owner_id": "1", "recurring": "daily", "recurrence_rule": None,
        }
        emodal = EditTaskModal(task_row=rec_row, lang="en", tz_name="UTC")
        emodal.task_name._value = "Daily"
        emodal.priority._value = "1"
        emodal.deadline._value = ""
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=1)
        inter.response = MagicMock(send_message=AsyncMock(), is_done=MagicMock(return_value=False))
        with patch("handlers.task_views.get_user_timezone", new=AsyncMock(return_value="UTC")):
            await emodal.on_submit(inter)
            assert inter.response.send_message.await_args.kwargs.get("ephemeral") is True

        # 2. TaskConflictView.btn_view blocks stranger
        cview = TaskConflictView(
            uid="1", lang="en", tz_name="UTC", task_name="T", suggested_name="T (2)",
            validated_dt=future_dt, priority=1, description=None, tags=None,
            category_id=None, parent_task_id=None, conflict_row={"task_id": 1},
        )
        stranger = MagicMock(spec=discord.Interaction)
        stranger.user = MagicMock(id=999)
        stranger.response = MagicMock(defer=AsyncMock())
        stranger.followup = MagicMock(send=AsyncMock())
        await cview.btn_view.callback(stranger)
        assert stranger.followup.send.await_args.kwargs.get("ephemeral") is True

        # 3. find_potential_duplicate excludes self via exclude_task_id and filters project_members
        with patch("heuristics.dedup.db.fetchall", new=AsyncMock(return_value=[
            {"task_id": 100, "task": "Deploy API", "status": "Pending", "priority": 1, "created_at": future_dt},
            {"task_id": 99, "task": "Deploy API", "status": "Pending", "priority": 1, "created_at": future_dt},
        ])) as mock_dedup:
            match = await dedup.find_potential_duplicate("Deploy API", "u1", guild_id="g1", exclude_task_id=100)
            assert match is not None and match["task_id"] == 99
            assert "project_members" in mock_dedup.await_args.args[0]

        # 4. TaskStatsView.btn_refresh blocks another user from overwriting stats
        sview = TaskStatsView({}, "en", "Owner", None, owner_id="1")
        stranger2 = MagicMock(spec=discord.Interaction)
        stranger2.user = MagicMock(id=999)
        stranger2.response = MagicMock(send_message=AsyncMock(), defer=AsyncMock())
        await sview.btn_refresh.callback(stranger2)
        assert stranger2.response.send_message.await_args.kwargs.get("ephemeral") is True

        # 5. _build_digest_embed scopes public guild channel & includes In_Progress
        now_utc = datetime.now(timezone.utc)
        with (
            patch("handlers.reminders_cog.db.afetchall", new=AsyncMock(return_value=[])) as mock_dg_all,
            patch("handlers.reminders_cog.db.afetchone", new=AsyncMock(return_value={"pending_total": 0, "overdue_count": 0})),
        ):
            await _build_digest_embed("u1", "en", "UTC", now_utc, now_utc, public_guild_id="G1")
            dg_sql = mock_dg_all.await_args_list[0].args[0]
            assert "In_Progress" in dg_sql
            assert "COALESCE(is_private, FALSE)=FALSE" in dg_sql

        # 6. Recommendation query enforces project_members in guild mode
        rec_sql, _ = SqlQueryBuilder().build_recommendation_candidates_query("u1", guild_id="G1")
        assert "project_members" in rec_sql

    @pytest.mark.asyncio
    async def test_collab_agile_kb_and_changelog_integrity(self) -> None:
        from types import SimpleNamespace
        from agile import service as agile_service
        from changelog import service as cl_service
        from collaboration import service as collab_service
        from knowledge_base import service as kb_service

        # 1. viewer cannot update_project_manual_progress
        now_utc = datetime.now(timezone.utc)
        fake_proj = SimpleNamespace(project_id=5, guild_id="100", owner_id="owner1")
        with (
            patch("collaboration.service.get_project", new=AsyncMock(return_value=fake_proj)),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value="viewer")),
        ):
            with pytest.raises(collab_service.ProjectPermissionError):
                await collab_service.update_project_manual_progress(5, "100", 50, "viewer1")

        # 2. attach_task_to_epic rejects cross-project epic_id
        with (
            patch("agile.service.get_epic", new=AsyncMock(return_value=SimpleNamespace(epic_id=7, project_id=999))),
            patch("agile.service.db.aexecute", new=AsyncMock()) as mock_attach_exec,
        ):
            ok = await agile_service.attach_task_to_epic(task_id=10, epic_id=7, project_id=5)
            assert ok is False
            mock_attach_exec.assert_not_awaited()

        # 3. close_sprint rejects mismatched project_id before mutating any tasks
        with (
            patch("agile.service.get_sprint", new=AsyncMock(return_value=SimpleNamespace(sprint_id=3, project_id=999))),
            patch("agile.service.db.aexecute", new=AsyncMock()) as mock_close_exec,
        ):
            with pytest.raises(agile_service.SprintNotFoundError):
                await agile_service.close_sprint(sprint_id=3, project_id=5, user_id="u1")
            mock_close_exec.assert_not_awaited()

        # 4. _ensure_unique_slug handles 60-char duplicate slugs without colliding
        slug60 = "a" * 60
        with patch("knowledge_base.service.db.afetchall", new=AsyncMock(return_value=[{"doc_id": 1, "slug": slug60}])):
            unique_slug = await kb_service._ensure_unique_slug("100", 5, slug60)
            assert unique_slug != slug60
            assert len(unique_slug) <= 60
            assert unique_slug.endswith("-2")

        # 5. changelog.set_release_channel does NOT overwrite guild-wide releases_channel_id
        with (
            patch("collaboration.service.get_project", new=AsyncMock(return_value=fake_proj)),
            patch("collaboration.service.require_role", new=AsyncMock()),
            patch("changelog.service.db.aexecute", new=AsyncMock()),
            patch("changelog.service.db.set_guild_setting", new=AsyncMock()) as mock_guild_set,
        ):
            await cl_service.set_release_channel(5, "100", 555, "owner1")
            mock_guild_set.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_time_tracking_focus_day_planner_and_standup_fixes(self) -> None:
        from datetime import date
        from types import SimpleNamespace
        from day_planner.optimizer import optimize_day_schedule
        from focus import voice_service
        from standup.models import DailyStandupEntry
        from standup.views import build_standup_digest_embed
        from time_tracking import service as tt_service

        # 1. log_time rejects NaN/Inf and clamps >9999.99
        with pytest.raises(ValueError):
            await tt_service.log_time(1, "u1", float("nan"))

        # 2. calculate_member_workload_capacity uses EXISTS (no LEFT JOIN task_assignments duplication)
        with (
            patch("time_tracking.service.get_user_capacity", new=AsyncMock(return_value=40.0)),
            patch("time_tracking.service.db.fetchone", new=AsyncMock(return_value={"task_count": 1, "total_est": 8.0})) as mock_cap,
        ):
            await tt_service.calculate_member_workload_capacity("G1", "u1")
            cap_sql = mock_cap.await_args.args[0]
            assert "LEFT JOIN task_assignments" not in cap_sql
            assert "EXISTS (SELECT 1 FROM task_assignments" in cap_sql
            assert "task_assignees" in cap_sql

        # 3. toggle_user_chime first toggle (no row yet, default True) switches to False
        with (
            patch("focus.voice_service.db.fetchone", new=AsyncMock(return_value=None)),
            patch("focus.voice_service.db.execute", new=AsyncMock()),
        ):
            assert await voice_service.toggle_user_chime("u1") is False

        # 4. day_planner schedules a pre-lunch focus block when starting at 10:30 with focus_mins=120
        with patch("day_planner.optimizer.org_service.get_eisenhower_matrix", new=AsyncMock(return_value=SimpleNamespace(
            q1_tasks=[], q2_tasks=[], q3_tasks=[], q4_tasks=[],
        ))):
            sched = await optimize_day_schedule("u1", "UTC", start_time="10:30", end_time="15:00", focus_mins=120, break_mins=15)
            assert sched.blocks[0].start_str == "10:30"
            assert sched.blocks[0].end_str == "12:00"
            assert sched.blocks[0].block_type == "FOCUS"

        # 5. build_standup_digest_embed truncates long entries <= 1024 and caps fields <= 25
        entries = [
            DailyStandupEntry(
                standup_id=i, guild_id="G1", user_id=str(i), standup_date=date(2026, 11, 29),
                yesterday_text="Y" * 500, today_text="T" * 500, blockers_text="B" * 400,
            )
            for i in range(30)
        ]
        embed = build_standup_digest_embed("Guild", date(2026, 11, 29), entries, lang="en")
        assert len(embed.fields) <= 25
        for f in embed.fields:
            assert len(f.value or "") <= 1024

    @pytest.mark.asyncio
    async def test_realtime_privacy_routine_and_visualization_fixes(self) -> None:
        from realtime.client import PhoenixWSClient
        from routine_workflows import service as rw_service
        from visualization import service as vis_service
        from visualization.sprint_charts import render_velocity_chart

        # 1. PhoenixWSClient._join_channels sends a single phx_join with per-table subscriptions (not 3x duplicates)
        rc = PhoenixWSClient("wss://demo.supabase.co/realtime/v1/websocket", "key")
        rc.subscribe("public", "tasks", AsyncMock())
        rc.subscribe("public", "project_activity_log", AsyncMock())
        sent_msgs: list[str] = []

        async def _fake_send(msg: str) -> None:
            sent_msgs.append(msg)

        with patch.object(rc, "_send", side_effect=_fake_send):
            await rc._join_channels()
        assert len(sent_msgs) == 1
        assert '"table": "tasks"' in sent_msgs[0]
        assert '"table": "project_activity_log"' in sent_msgs[0]

        # 2. create_template_from_task strips guild_id when source task is private
        priv_task = {
            "task_id": 12, "task": "Secret", "owner_id": "u1", "guild_id": "G1",
            "project_id": None, "is_private": True, "priority": 2, "tags": "ops",
            "description": "classified", "created_at": datetime.now(timezone.utc), "deadline": None,
        }
        with (
            patch("routine_workflows.service.db.afetchone", new=AsyncMock(return_value=priv_task)),
            patch("routine_workflows.service.get_checklists", new=AsyncMock(return_value=[])),
            patch("routine_workflows.service.db.afetchall", new=AsyncMock(return_value=[])),
            patch("routine_workflows.service.create_custom_template", new=AsyncMock()) as mock_create_tpl,
        ):
            await rw_service.create_template_from_task(12, "SecretTpl", "u1", guild_id="G1")
            assert mock_create_tpl.await_args.kwargs.get("guild_id") is None

        # 3. get_sprint_cfd_data final pending_series[-1] matches exact pending_cnt
        with (
            patch("visualization.service.db.fetchone", new=AsyncMock(return_value={
                "sprint_id": 1, "name": "S1", "start_date": datetime.now(timezone.utc) - timedelta(days=10),
                "created_at": datetime.now(timezone.utc) - timedelta(days=10),
            })),
            patch("visualization.service.db.fetchall", new=AsyncMock(return_value=[
                {"task_id": i, "status": "Pending", "created_at": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc)}
                for i in range(10)
            ])),
        ):
            cfd = await vis_service.get_sprint_cfd_data(1)
            assert cfd["pending_series"][-1] == 10

        # 4. render_velocity_chart handles negative points without Pillow ValueError crash
        buf = render_velocity_chart("Proj", ["S1", "S2"], [-5.0, 10.0], [-2.0, 8.0])
        assert len(buf.getvalue()) > 0

    @pytest.mark.asyncio
    async def test_reaction_import_calendar_janitor_csv_and_conflict_fixes(self) -> None:
        from calendar_feed.service import render_icalendar
        from discord_native.reaction_cog import TASK_ID_RE
        from recovery import janitor
        from task_import.service import parse_import_file
        from utils.conflict_resolver import check_duplicate_task
        from utils.helpers import build_csv_export

        # 1. TASK_ID_RE ignores Discord channel mention snowflakes (<#1234567890123456789>)
        assert TASK_ID_RE.search("See <#1234567890123456789>") is None
        m = TASK_ID_RE.search("Task #42 completed")
        assert m is not None and m.group(1) == "42"

        # 2. CSV import accepts blank priority cell "" and keeps deadline=None under no_deadline
        csv_bytes = b"task,priority,deadline\nWrite docs,,\n"
        imported = parse_import_file(csv_bytes, "tasks.csv", "UTC", "no_deadline")
        assert len(imported) == 1
        assert imported[0].priority == 0
        assert imported[0].deadline is None

        # 3. render_icalendar skips malformed deadlines instead of crashing the whole feed
        ics = render_icalendar([
            {"task_id": 1, "task": "Bad", "deadline": "not-a-date", "description": None, "updated_at": None},
            {"task_id": 2, "task": "Good", "deadline": "2026-12-31T10:00:00+00:00", "description": None, "updated_at": None},
        ])
        assert "SUMMARY:Good" in ics
        assert "SUMMARY:Bad" not in ics

        # 4. janitor.archive_completed_tasks excludes parents with non-eligible child subtasks
        with patch("recovery.janitor.db.afetchall", new=AsyncMock(return_value=[])) as mock_jan:
            await janitor.archive_completed_tasks(days=90, dry_run=True)
            assert "NOT EXISTS" in mock_jan.await_args.args[0]
            assert "parent_task_id" in mock_jan.await_args.args[0]

        # 5. build_csv_export sanitizes leading-space/tab formula injection & handles dict-less rows
        class _MiniRow:
            def __init__(self, d: dict) -> None:
                self._d = d
            def keys(self):
                return self._d.keys()
            def __getitem__(self, k: str):
                return self._d[k]

        csv_out = build_csv_export([_MiniRow({
            "task_id": 1, "task": " =CMD|'/C calc'!A0", "status": "Pending", "priority": 1,
            "deadline": None, "recurring": None, "category_id": None, "tags": "\t+1+1",
            "description": "\n=HYPERLINK(\"evil\")", "is_pinned": 0, "created_at": "2026-11-29",
        })], "UTC").getvalue().decode("utf-8-sig")
        assert "' =CMD" in csv_out
        assert "'\t+1+1" in csv_out

        # 6. check_duplicate_task pushes task_id != $N into SQL
        with patch("utils.conflict_resolver.db.afetchone", new=AsyncMock(return_value=None)) as mock_dup:
            await check_duplicate_task("u1", "My Task", exclude_task_id=42)
            assert "task_id!=$3" in mock_dup.await_args.args[0]
            assert mock_dup.await_args.args[1][2] == 42


# ═════════════════════════════════════════════════════════════════════════════
# Round 12 System-Wide Bugfix Regression Tests
# ═════════════════════════════════════════════════════════════════════════════

class TestRound12SystemWideBugfixes:
    """Regression suite covering all 8 Round 12 system-wide bugfix categories."""

    @pytest.mark.asyncio
    async def test_core_security_helpers_analytics_monitoring_and_calendar_fixes(self) -> None:
        from calendar_feed.service import escape_ical
        from core.database import BulkWriter, QueryCache
        from core.security import InputValidator, RateLimiter
        from monitoring.alert_dispatcher import AlertDispatcher
        from monitoring.health_monitor import HealthSnapshot
        from utils.helpers import build_task_embed, parse_deadline

        # 1. _SUSPICIOUS_RE word boundary: normal words with "on...=" are not falsely blocked
        assert InputValidator.is_suspicious("content=hello config=prod done=true") is False
        assert InputValidator.is_suspicious("onerror=alert(1)") is True

        # 2. RateLimiter._check enforces _blocked across task/search/export buckets
        rl = RateLimiter()
        rl._blocked["u_blocked"] = 10**12  # far future monotonic
        assert rl.check_task_creation("u_blocked") is True
        assert rl.check_search("u_blocked") is True
        assert rl.check_export("u_blocked") is True

        # 3. parse_deadline parses Thai Buddhist Era leap day (29/02/2571 -> 2028-02-29)
        dt = parse_deadline("29/02/2571 14:30", "Asia/Bangkok")
        assert dt is not None
        assert (dt.year, dt.month, dt.day) == (2028, 2, 29)

        # 4. build_task_embed ignores comma-only tags (no empty value="" crash) & clamps long description
        emb = build_task_embed(
            {
                "task_id": 1,
                "task": "Embed Test",
                "status": "In_Progress",
                "priority": 3,
                "deadline": None,
                "tags": " , ,   ",
                "description": "\n".join(["line"] * 400),
            },
            lang="en",
            tz_name="UTC",
        )
        assert all((f.value or "") != "" for f in emb.fields)
        assert all(len(f.value or "") <= 1024 for f in emb.fields)

        # 5. BulkWriter.flush invalidates QueryCache for flushed tables
        qc = QueryCache()
        qc.set("SELECT * FROM tasks WHERE owner_id=$1", ("u1",), [{"task_id": 1}])
        fake_conn = MagicMock()
        fake_conn.execute = AsyncMock()
        tx_cm = MagicMock()
        tx_cm.__aenter__ = AsyncMock(return_value=None)
        tx_cm.__aexit__ = AsyncMock(return_value=False)
        fake_conn.transaction.return_value = tx_cm
        acq_cm = MagicMock()
        acq_cm.__aenter__ = AsyncMock(return_value=fake_conn)
        acq_cm.__aexit__ = AsyncMock(return_value=False)
        fake_pool = MagicMock()
        fake_pool.acquire.return_value = acq_cm

        bw = BulkWriter(pool_getter=lambda: fake_pool, query_cache=qc)
        bw.enqueue("UPDATE tasks SET status='Completed' WHERE task_id=$1", (1,))
        flushed = await bw.flush()
        assert flushed == 1
        assert qc.size == 0

        # 6. AlertDispatcher.dispatch_health_alert never leaks host alerts to tenant guild channels
        disp = AlertDispatcher(bot=MagicMock(), channel_id=None)
        disp.update_guild_channel("G_TENANT", 999999)
        snap = HealthSnapshot(is_db_healthy=False)
        with patch.object(disp, "_enqueue", new=AsyncMock()) as mock_enq:
            await disp.dispatch_health_alert(snap)
            mock_enq.assert_not_awaited()

        # 7. escape_ical strips RFC 5545 control chars
        assert "\x00" not in escape_ical("Title\x00\x07;ok,yes\nline2")
        assert "\\;" in escape_ical("a;b")

    @pytest.mark.asyncio
    async def test_reminders_tasks_reactions_bulk_and_recovery_fixes(self) -> None:
        from discord_native.bulk_cog import BulkTaskView
        from discord_native.reaction_cog import ReactionCog
        from handlers.reminders_cog import RemindersCog
        from recovery import service as rec_service

        # 1. recurring_loop updates both Pending and In_Progress (no infinite duplicate bomb)
        fake_conn = MagicMock()
        fake_conn.fetch = AsyncMock(return_value=[
            {
                "task_id": 55, "task": "Weekly Standup", "deadline": "2026-01-01T10:00:00+00:00",
                "priority": 2, "status": "In_Progress", "recurring": "weekly", "recurrence_rule": None,
                "category_id": None, "tags": None, "description": None, "owner_id": "u1",
                "project_id": None, "guild_id": None, "is_pinned": 0, "is_private": False,
            }
        ])
        fake_conn.execute = AsyncMock()
        tx_cm = MagicMock()
        tx_cm.__aenter__ = AsyncMock(return_value=None)
        tx_cm.__aexit__ = AsyncMock(return_value=False)
        fake_conn.transaction.return_value = tx_cm
        acq_cm = MagicMock()
        acq_cm.__aenter__ = AsyncMock(return_value=fake_conn)
        acq_cm.__aexit__ = AsyncMock(return_value=False)

        rcog = RemindersCog.__new__(RemindersCog)
        rcog.bot = MagicMock()
        with (
            patch("handlers.reminders_cog.db.acquire", return_value=acq_cm),
            patch("handlers.reminders_cog.db.invalidate_stats"),
            patch("handlers.reminders_cog.db.query_cache.invalidate_table") as mock_inv,
        ):
            await rcog.recurring_loop.coro(rcog)
            upd_sql = fake_conn.execute.await_args_list[0].args[0]
            assert "status IN ('Pending', 'In_Progress', 'In_Review', 'Blocked')" in upd_sql
            mock_inv.assert_called_with("tasks")

        # 2. ReactionCog._handle_quick_complete routes through gamification_service & scopes DM to guild_id IS NULL
        bot = MagicMock()
        bot.user = MagicMock(id=999)
        msg = MagicMock()
        msg.author = MagicMock(id=999)
        msg.embeds = [discord.Embed(title="Reminder #42")]
        msg.add_reaction = AsyncMock()
        ch = MagicMock()
        ch.fetch_message = AsyncMock(return_value=msg)
        bot.get_channel.return_value = ch
        payload = MagicMock(channel_id=1, message_id=2, guild_id=None)

        rx = ReactionCog(bot)
        with (
            patch.object(db, "_pool", MagicMock()),
            patch("discord_native.reaction_cog.db.afetchone", new=AsyncMock(return_value={"task_id": 42})) as mock_elig,
            patch("gamification.service.complete_personal_task", new=AsyncMock(return_value=[])) as mock_comp,
            patch("discord_native.reaction_cog.db.alog_action", new=AsyncMock()),
        ):
            await rx._handle_quick_complete(payload, "u1")
            elig_sql = mock_elig.await_args.args[0]
            assert "owner_id = $2" in elig_sql
            assert "NOT IN ('Completed', 'Cancelled')" in elig_sql
            mock_comp.assert_awaited_once_with(42, "u1", allow_assigned=True)

        # 3. BulkTaskView resets confirming_delete on page navigation
        view = BulkTaskView("u1", "en", "delete", [{"task_id": i, "task": f"T{i}", "deadline": None, "status": "Pending"} for i in range(30)], 30)
        view.confirming_delete = True
        inter = MagicMock()
        inter.user = MagicMock(id="u1")
        inter.response = MagicMock(edit_message=AsyncMock(), send_message=AsyncMock())
        await view.next.callback(inter)
        assert view.confirming_delete is False

        # 4. recovery.soft_delete_task respects revoked can_delete_tasks even for project lead
        task_row = {"task_id": 77, "task": "Proj Task", "owner_id": "other", "project_id": 9, "guild_id": "G1", "is_deleted": False}
        fake_proj = MagicMock(owner_id="owner_x")
        with (
            patch("recovery.service.db.afetchone", new=AsyncMock(return_value=task_row)),
            patch("collaboration.service.check_project_permission", new=AsyncMock(return_value=False)),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=fake_proj)),
        ):
            ok = await rec_service.soft_delete_task(77, "lead_user", is_guild_admin=False, guild_id="G1")
            assert ok is False

    @pytest.mark.asyncio
    async def test_assignments_collaboration_agile_and_roadmap_fixes(self) -> None:
        from agile import service as agile_service
        from assignments.cog import AssignmentsCog
        from collaboration.views import ProjectDashboardView
        from cpm_roadmap.models import ProjectMilestone
        from cpm_roadmap.views import build_roadmap_embed

        # 1. /assign signoff passes role_authorized=True for role-assigned user & checks awarded is not None
        acog = AssignmentsCog(MagicMock())
        inter = MagicMock()
        inter.user = MagicMock(id=101, roles=[MagicMock(id=555)])
        inter.guild_id = 999
        inter.guild = MagicMock(id=999, get_role=MagicMock(return_value=None))
        inter.response = MagicMock(defer=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())
        task_row = {"task_id": 88, "owner_id": "owner_1", "status": "Pending", "guild_id": "999", "project_id": None}
        fake_summary = MagicMock(role_ids=[555])
        fake_res = MagicMock(completed=True, signed_users=["101"], pending_users=[])
        with (
            patch("assignments.cog.get_user_lang", new=AsyncMock(return_value="en")),
            patch("assignments.cog.ensure_user", new=AsyncMock()),
            patch("assignments.cog.service._fetch_task_row", new=AsyncMock(return_value=task_row)),
            patch("assignments.cog.service.get_assignment_summary", new=AsyncMock(return_value=fake_summary)),
            patch("assignments.cog.service.is_user_assigned_to_task", new=AsyncMock(side_effect=[True, False])),
            patch("assignments.cog.service.handle_task_completion_attempt", new=AsyncMock(return_value=fake_res)),
            patch("assignments.cog.gamification_service.complete_personal_task", new=AsyncMock(return_value=[])) as mock_complete,
        ):
            await _cb(acog.assign_signoff_cmd)(acog, inter, task_id=88)
            assert mock_complete.await_args.kwargs.get("role_authorized") is True

        # 2. agile.start_sprint refuses to reopen closed sprint
        with (
            patch("agile.service.db.afetchone", new=AsyncMock(side_effect=[None, {"status": "closed"}])),
            pytest.raises(agile_service.AgileError, match="closed"),
        ):
            await agile_service.start_sprint(sprint_id=10, project_id=1)

        # 3. build_roadmap_embed caps fields at <= 25 for large milestone lists
        ms_list = [
            ProjectMilestone(
                milestone_id=i, project_id=1, title=f"M{i}",
                target_date=datetime.now(timezone.utc) + timedelta(days=i + 1),
                status="active", total_tasks=5, completed_tasks=2, total_points=10, completed_points=4,
            )
            for i in range(30)
        ]
        rm_embed = build_roadmap_embed("MegaProject", 1, ms_list, {})
        assert len(rm_embed.fields) <= 25

        # 4. ProjectDashboardView.btn_board sends ephemerally when board contains private tasks
        pview = ProjectDashboardView(1, "G1", "en", MagicMock())
        b_inter = MagicMock()
        b_inter.user = MagicMock(id=202)
        b_inter.response = MagicMock(defer=AsyncMock())
        b_inter.followup = MagicMock(send=AsyncMock())
        b_inter.message = MagicMock(edit=AsyncMock())
        priv_task = MagicMock(
            task_id=1, task="Secret", status="Pending", priority=3, deadline=None,
            is_private=True, owner_id="202", assignees=[],
        )
        fake_board = MagicMock(
            project=MagicMock(project_id=1, name="P", emoji="📁", color="#5865F2", guild_id="G1", owner_id="202"),
            pending=[priv_task], in_progress=[], completed=[],
        )
        with (
            patch("collaboration.views.service.get_project", new=AsyncMock(return_value=fake_board.project)),
            patch("collaboration.views.service.require_role", new=AsyncMock(return_value=True)),
            patch("collaboration.views.service.get_project_board", new=AsyncMock(return_value=fake_board)),
            patch("collaboration.views.build_board_embed", return_value=discord.Embed(title="Board")),
        ):
            await pview.btn_board.callback(b_inter)
            b_inter.message.edit.assert_not_awaited()
            assert b_inter.followup.send.await_args.kwargs.get("ephemeral") is True

    @pytest.mark.asyncio
    async def test_search_org_kb_history_routines_and_automation_fixes(self) -> None:
        from automation.engine import _channel_belongs_to_guild, upsert_project_sla_policy
        from organization.service import SavedFilter, SavedFilterCriteria, execute_saved_filter
        from routine_workflows import service as rw_service
        from search_recommendation.boolean_parser import compile_boolean_query
        from search_recommendation.models import SearchFilter, SortBy
        from search_recommendation.query_builder import SqlQueryBuilder

        # 1. Search guild scope enforces project membership/ownership when caller_id is set
        qb = SqlQueryBuilder()
        sql, params = qb.build_fts_query(
            "",
            SearchFilter(guild_id="G1", caller_id="u_nonmember", is_guild_admin=False),
            SortBy.RELEVANCE,
            1,
            10,
        )
        assert "project_members" in sql
        assert "u_nonmember" in params

        # 2. Boolean parser assignee: includes task_assignees and task_assignments
        b_sql, _b_params = compile_boolean_query("assignee:12345")
        assert "task_assignees" in b_sql and "task_assignments" in b_sql

        # 3. execute_saved_filter does not leak other users' standalone guild tasks (no t.project_id IS NULL OR)
        sf = SavedFilter(filter_id=1, owner_id="u1", guild_id="G1", name="F", criteria=SavedFilterCriteria())
        with patch("organization.service.db.afetchall", new=AsyncMock(return_value=[])) as mock_filt:
            await execute_saved_filter(sf, "u1", guild_id="G1")
            filt_sql = mock_filt.await_args.args[0]
            assert "t.project_id IS NULL OR" not in filt_sql
            assert "t.project_id IS NOT NULL" in filt_sql

        # 4. create_custom_template rejects built-in template names (prevents hijack)
        with pytest.raises(ValueError, match="reserved"):
            await rw_service.create_custom_template("onboarding", {}, owner_id="u1", guild_id="G1")

        # 5. _channel_belongs_to_guild blocks DM rules from targeting real guild channels
        guild_ch = MagicMock()
        guild_ch.guild = MagicMock(id=123456)
        assert _channel_belongs_to_guild(guild_ch, None) is False

        # 6. upsert_project_sla_policy rejects invalid/overflow SLA hours
        with pytest.raises(ValueError):
            await upsert_project_sla_policy(1, "G1", p7_hours=0.0)
        with pytest.raises(ValueError):
            await upsert_project_sla_policy(1, "G1", p7_hours=5000.0)

    @pytest.mark.asyncio
    async def test_storage_realtime_privacy_time_kudos_quests_standup_and_viz_fixes(self) -> None:
        from datetime import date
        from gamification.cog import GamificationCog
        from gamification.vacation import evaluate_streak_update
        from kudos import service as kudos_service
        from quests.models import GuildQuest
        from quests.views import build_quest_embed
        from realtime.dispatcher import RealtimeDispatcher
        from standup.models import DailyStandupEntry
        from standup.views import build_standup_digest_embed
        from storage.service import _sanitise_filename
        from time_tracking.models import TimeLogEntry, TimesheetSummary
        from time_tracking.service import export_timesheet_csv, start_timer
        from visualization.sprint_charts import render_burndown_chart, render_cfd_chart

        # 1. _sanitise_filename produces pure ASCII keys for Thai filenames
        safe_name = _sanitise_filename("รายงานสรุป ประจำสัปดาห์.pdf")
        assert safe_name.isascii() and safe_name.endswith(".pdf")

        # 2. RealtimeDispatcher invalidates query_cache and refreshes old project on project move
        disp = RealtimeDispatcher(MagicMock())
        with (
            patch("core.database.db.query_cache.invalidate_table") as mock_qc_inv,
            patch.object(disp, "_trigger_dashboard_update", new=AsyncMock()) as mock_trig,
        ):
            await disp.on_task_change({
                "type": "UPDATE",
                "record": {"task_id": 1, "project_id": 20, "status": "Pending"},
                "old_record": {"task_id": 1, "project_id": 10, "status": "Pending"},
            })
            mock_qc_inv.assert_called_with("tasks")
            called_pids = [c.args[0] for c in mock_trig.await_args_list]
            assert 10 in called_pids and 20 in called_pids

        # 3. export_timesheet_csv neutralizes formula injection & start_timer blocks soft-deleted tasks
        ts = TimesheetSummary(
            user_id="u1", period="week", total_hours=1.0, billable_hours=1.0, non_billable_hours=0.0,
            entries=[TimeLogEntry(
                log_id=1, task_id=2, user_id="u1", hours_spent=1.0,
                logged_at=datetime.now(timezone.utc), note="=CMD|calc", is_billable=True,
                task_title="+SUM(1,2)", project_name="@proj",
            )],
            project_hours={"@proj": 1.0},
        )
        csv_text = export_timesheet_csv(ts)
        assert "'=CMD|calc" in csv_text and "'+SUM(1,2)" in csv_text
        with (
            patch("time_tracking.service.db.fetchone", new=AsyncMock(return_value={"task": "Old", "is_deleted": True})),
            pytest.raises(ValueError, match="deleted"),
        ):
            await start_timer("u1", 99)

        # 4. kudos.send_kudos rejects cross-guild task leak (drops task_id) & clamps reason <= 300
        with (
            patch("kudos.service.db.fetchone", new=AsyncMock(side_effect=[
                {"count": 0},
                {"task": "Other Guild Secret", "owner_id": "u1", "guild_id": "G_OTHER", "project_id": None, "is_private": False},
                {"kudos_id": 1, "guild_id": "G1", "from_user_id": "u1", "to_user_id": "u2", "task_id": None, "reason": "x" * 300, "points": 30, "created_at": datetime.now(timezone.utc)},
            ])),
            patch("kudos.service.award_exp", new=AsyncMock()),
            patch("kudos.service.db.query_cache.invalidate_table"),
        ):
            k = await kudos_service.send_kudos("G1", "u1", "u2", "x" * 600, task_id=50)
            assert k.task_id is None
            assert len(k.reason) <= 300

        # 5. build_quest_embed marks expired quest as EXPIRED and uses dynamic min_tasks_per_member
        expired_q = GuildQuest(
            quest_id=1, guild_id="G1", creator_id="u1", title="Old Quest", description="D" * 2000,
            target_tasks=10, completed_tasks=3, min_tasks_per_member=5, exp_reward=200,
            badge_reward="Hero", start_date=datetime.now(timezone.utc) - timedelta(days=10),
            end_date=datetime.now(timezone.utc) - timedelta(days=1), status="active",
            created_at=datetime.now(timezone.utc) - timedelta(days=10),
        )
        q_emb = build_quest_embed(expired_q, [])
        assert "EXPIRED" in (q_emb.description or "")
        assert "5 งาน" in (q_emb.footer.text or "")

        # 6. Standup model parses ISO string dates & embed renders clickable <@uid> in field value
        entry = DailyStandupEntry.from_row({
            "standup_id": 1, "guild_id": "G1", "user_id": "12345",
            "standup_date": "2026-05-10", "yesterday_text": "Did A", "today_text": "Do B",
        })
        assert entry.standup_date == date(2026, 5, 10)
        st_emb = build_standup_digest_embed("Guild", date(2026, 5, 10), [entry])
        assert "<@12345>" in (st_emb.fields[0].value or "")

        # 7. Gamification RPG embed does not display expired vacation as Active & vacation cannot resurrect ancient streak
        gcog = GamificationCog.__new__(GamificationCog)
        rpg_emb = gcog._build_rpg_embed(
            {
                "title": "Novice", "level": 1, "total_exp": 10, "current_level_exp": 10,
                "next_level_exp": 100, "progress_pct": 10, "progress_bar": "█░░░░",
                "streak_days": 2, "streak_freeze_tokens": 1,
                "vacation_until": date(2020, 1, 1),
                "total_completed": 1, "p7_count": 0, "p5_p6_count": 0, "p3_p4_count": 1, "p0_p2_count": 0,
            },
            "Tester", "en",
        )
        assert "🌴 Active" not in (rpg_emb.fields[0].value or "")
        new_streak, _, used_vac, _ = evaluate_streak_update(
            current_streak=50,
            last_day=date(2025, 1, 1),
            completion_day=date(2026, 6, 1),
            vacation_until=date(2026, 6, 5),
            freeze_tokens=3,
        )
        assert used_vac is False and new_streak == 1

        # 8. Visualization charts handle NaN/oversized series and 1-day CFD without crash
        bd_buf = render_burndown_chart("S1", 10.0, [10.0, float("nan"), 5.0], [10.0, float("inf"), 1.0], ["D1", "D2"])
        assert len(bd_buf.getvalue()) > 0
        cfd_buf = render_cfd_chart("S1", ["Nov 01"], [3], [2], [1])
        assert len(cfd_buf.getvalue()) > 0

