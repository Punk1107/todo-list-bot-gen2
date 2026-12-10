"""
tests/test_pillar12_ux_macros.py — Comprehensive tests for Gen 6.0 Pillar 12:
Discord UI/UX Polish, Command Macros & Accessibility 2.0 (Features 68–72).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.database import MIGRATIONS, SCHEMA_VERSION, _KNOWN_TABLES, _split_sql_statements
from discord_native import (
    dnd_service,
    inbox_service,
    macro_service,
    ux_views,
    vote_engine,
    workspace_service,
)


# ── Migration v60 Schema Integrity ────────────────────────────────────────────

def test_schema_v60_migration_and_known_tables():
    assert SCHEMA_VERSION >= 60
    for tbl in ("command_macros", "consensus_polls", "consensus_votes", "dnd_notification_queue"):
        assert tbl in _KNOWN_TABLES
    versions = {ver: sql for ver, sql in MIGRATIONS}
    assert 60 in versions
    stmts = _split_sql_statements(versions[60])
    joined = "\n".join(stmts)
    for needle in ("command_macros", "consensus_polls", "consensus_votes", "dnd_notification_queue", "dnd_enabled"):
        assert needle in joined


# ── Feature 68: Personal & Guild Command Macros ───────────────────────────────

class TestFeature68CommandMacros:
    def test_parse_macro_args_and_template_rendering(self):
        parsed = macro_service.parse_macro_args('title:"DB Lock" due:tomorrow priority:6 #urgent #ops')
        assert parsed["title"] == "DB Lock"
        assert parsed["due"] == "tomorrow"
        assert parsed["priority"] == "6"
        assert "urgent" in parsed["tags"] and "ops" in parsed["tags"]

        rendered = macro_service.render_template_str("[HOTFIX] {{title}} ({{today}})", {
            "title": "DB Lock",
            "today": "2026-12-10",
        })
        assert rendered == "[HOTFIX] DB Lock (2026-12-10)"

    def test_normalize_macro_name_validation(self):
        assert macro_service.normalize_macro_name("HotFix Deploy") == "hotfix-deploy"
        with pytest.raises(ValueError):
            macro_service.normalize_macro_name("!!!invalid")

    @pytest.mark.asyncio
    async def test_execute_macro_runs_full_multistep_pipeline(self):
        steps = macro_service.build_macro_steps(
            title_template="[Hotfix] {{title}}",
            priority=6,
            tags="#hotfix,backend",
            project_id=10,
            attach_active_sprint=True,
            dod_template="BugFix",
            assign_role_id=777888999,
        )
        macro = macro_service.CommandMacro(
            macro_id=1,
            name="hotfix",
            scope="guild",
            owner_id="1001",
            guild_id="9001",
            description="Production hotfix pipeline",
            steps=steps,
        )

        fake_proj = MagicMock(owner_id="1001")
        fake_sprint = MagicMock(sprint_id=55, name="Sprint 12")
        fake_tpl = MagicMock(name="BugFix")
        fake_tpl.name = "BugFix"

        with (
            patch.object(macro_service.db, "afetchone", new=AsyncMock(return_value={"task_id": 404})),
            patch.object(macro_service.db, "aexecute", new=AsyncMock()),
            patch.object(macro_service.db, "alog_action", new=AsyncMock()),
            patch.object(macro_service.db, "invalidate_stats"),
            patch("collaboration.service.get_project", new=AsyncMock(return_value=fake_proj)),
            patch("collaboration.service.get_member_role", new=AsyncMock(return_value="admin")),
            patch("agile.service.get_active_sprint", new=AsyncMock(return_value=fake_sprint)),
            patch("agile.service.add_task_to_sprint", new=AsyncMock(return_value=True)),
            patch("routine_workflows.service.apply_checklist_template", new=AsyncMock(return_value=(fake_tpl, 4))),
            patch("assignments.service.assign_role", new=AsyncMock()),
        ):
            res = await macro_service.execute_macro(
                macro,
                actor_id="1001",
                actor_name="Alice",
                guild_id="9001",
                tz_name="Asia/Bangkok",
                raw_args='title:"DB Lock" #p0-incident',
            )

        assert res.created_task_id == 404
        assert res.task_title == "[Hotfix] DB Lock"
        assert len(res.step_logs) == 4
        assert res.warnings == []

    @pytest.mark.asyncio
    async def test_execute_macro_enforces_scope_isolation(self):
        guild_macro = macro_service.CommandMacro(
            macro_id=2, name="ops", scope="guild", owner_id="1001", guild_id="9001", description="", steps=[]
        )
        with pytest.raises(PermissionError):
            await macro_service.execute_macro(
                guild_macro, actor_id="1001", actor_name="Alice", guild_id="9999"
            )


# ── Feature 69: Interactive Triage & Clarification Inbox ──────────────────────

class TestFeature69TriageInbox:
    def test_score_triage_candidate_ranks_urgent_gaps_higher(self):
        now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        urgent_row = {
            "task_id": 1,
            "task": "Fix checkout crash",
            "priority": 6,
            "status": "Pending",
            "deadline": (now + timedelta(hours=3)).isoformat(),
            "category_id": None,
            "project_id": 2,
            "assignee_count": 0,
            "estimated_hours": 1.0,
            "created_at": now - timedelta(days=5),
        }
        low_row = {
            "task_id": 2,
            "task": "Organize bookmarks",
            "priority": 0,
            "status": "Pending",
            "deadline": None,
            "category_id": 3,
            "project_id": None,
            "assignee_count": 0,
            "estimated_hours": 8.0,
            "created_at": now - timedelta(hours=2),
        }
        a = inbox_service.score_triage_candidate(urgent_row, now_utc=now)
        b = inbox_service.score_triage_candidate(low_row, now_utc=now)
        assert "category" in a.missing_fields and "assignee" in a.missing_fields
        assert "deadline" in b.missing_fields and "priority" in b.missing_fields
        assert a.wsjf_score > b.wsjf_score

    @pytest.mark.asyncio
    async def test_triage_presets_and_trash(self):
        with (
            patch.object(inbox_service.db, "aexecute", new=AsyncMock()) as mock_exec,
            patch.object(inbox_service.db, "afetchone", new=AsyncMock(return_value={"task_id": 12})),
            patch.object(inbox_service.db, "alog_action", new=AsyncMock()),
            patch.object(inbox_service.db, "invalidate_stats"),
        ):
            iso_today = await inbox_service.triage_set_deadline_preset(12, "u1", "today", "Asia/Bangkok")
            iso_defer = await inbox_service.triage_set_deadline_preset(12, "u1", "defer_1w", "Asia/Bangkok")
            prio = await inbox_service.triage_set_priority(12, "u1", 5)
            trashed = await inbox_service.triage_trash(12, "u1")

        assert "T" in iso_today and "T" in iso_defer
        assert prio == 5
        assert trashed is True
        assert mock_exec.await_count >= 3


# ── Feature 70: Consensus Polls (IRV, Schulze, Bradley–Terry F127, Impact/Effort) ──

class TestFeature70ConsensusPolls:
    def test_irv_eliminates_lowest_and_transfers_votes(self):
        options = ["Alpha", "Beta", "Gamma"]
        ballots = [
            vote_engine.WeightedBallot("u1", 1.0, [0, 1, 2]),
            vote_engine.WeightedBallot("u2", 1.0, [0, 1, 2]),
            vote_engine.WeightedBallot("u3", 1.0, [1, 2, 0]),
            vote_engine.WeightedBallot("u4", 1.0, [1, 2, 0]),
            vote_engine.WeightedBallot("u5", 1.0, [2, 1, 0]),  # Gamma eliminated -> transfers to Beta!
        ]
        res = vote_engine.compute_irv(options, ballots)
        assert res.winner_index == 1  # Beta wins 3-2 after Gamma transfers
        assert len(res.rounds) == 2
        assert res.rounds[0].eliminated == 2

    def test_schulze_condorcet_and_bradley_terry_f127(self):
        options = ["PostgreSQL", "SQLite", "DuckDB", "JSON"]
        ballots = [
            vote_engine.WeightedBallot("u1", 2.0, [0, 2, 1, 3]),  # Lead weighted 2.0x
            vote_engine.WeightedBallot("u2", 1.0, [0, 1, 2, 3]),
            vote_engine.WeightedBallot("u3", 1.0, [2, 0, 1, 3]),
            vote_engine.WeightedBallot("u4", 1.0, [1, 0, 2, 3]),
        ]
        sch = vote_engine.compute_schulze(options, ballots)
        assert sch.winner_index == 0
        assert sch.condorcet_winner == 0
        assert sch.beatpath_wins[0] == 3

        bt = vote_engine.compute_bradley_terry(options, ballots)
        assert bt.converged is True
        assert bt.ranking[0] == 0
        assert abs(sum(bt.strengths.values()) - 1.0) < 1e-4
        assert bt.top_win_prob_vs_second > 0.5

    def test_schulze_handles_condorcet_cycle_deterministically(self):
        # Classic cycle: A > B > C > A with asymmetric weights (A>B=5, B>C=4, C>A=3)
        options = ["A", "B", "C"]
        ballots = [
            vote_engine.WeightedBallot("v1", 3.0, [0, 1, 2]),
            vote_engine.WeightedBallot("v2", 2.0, [2, 0, 1]),
            vote_engine.WeightedBallot("v3", 1.0, [1, 2, 0]),
        ]
        sch = vote_engine.compute_schulze(options, ballots)
        assert sch.winner_index == 0  # Weakest link C>A breaks, so A wins cleanly
        assert len(sch.ranking) == 3

    def test_impact_effort_scoring_and_quadrants(self):
        options = ["Fix N+1 query", "Rewrite UI in Rust", "Polish tooltip"]
        ballots = [
            vote_engine.WeightedBallot("u1", 2.0, scores={0: (9, 2), 1: (8, 9), 2: (4, 2)}),
            vote_engine.WeightedBallot("u2", 1.0, scores={0: (8, 3), 1: (7, 10), 2: (5, 3)}),
        ]
        ie = vote_engine.compute_impact_effort(options, ballots)
        assert ie.items[0].option_index == 0
        assert ie.items[0].quadrant == "quick_win"
        quad_by_idx = {it.option_index: it.quadrant for it in ie.items}
        assert quad_by_idx[1] == "major_project"
        assert quad_by_idx[2] == "fill_in"

    def test_parse_role_weights_and_voter_weight(self):
        wmap = vote_engine.parse_role_weights("<@&111222333444>:2.5, 555666777888=1.5")
        assert wmap == {"111222333444": 2.5, "555666777888": 1.5}
        assert vote_engine.compute_voter_weight([111222333444, 555666777888], wmap) == 2.5
        assert vote_engine.compute_voter_weight([999], wmap) == 1.0


# ── Feature 71: Timezone-Aware Quiet Hours / Do Not Disturb ───────────────────

class TestFeature71QuietHoursDnd:
    def test_overnight_and_same_day_quiet_windows(self):
        # 22:00 - 07:30 Asia/Bangkok (UTC+7)
        # 16:00 UTC = 23:00 Bangkok -> IN quiet hours
        t_night = datetime(2026, 12, 10, 16, 0, tzinfo=timezone.utc)
        assert dnd_service.is_in_quiet_hours(
            enabled=True, start_hhmm="22:00", end_hhmm="07:30", tz_name="Asia/Bangkok", now_utc=t_night
        ) is True

        # 00:00 UTC = 07:00 Bangkok -> still IN quiet hours
        t_early = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
        assert dnd_service.is_in_quiet_hours(
            enabled=True, start_hhmm="22:00", end_hhmm="07:30", tz_name="Asia/Bangkok", now_utc=t_early
        ) is True

        # 03:00 UTC = 10:00 Bangkok -> OUTSIDE quiet hours
        t_day = datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)
        assert dnd_service.is_in_quiet_hours(
            enabled=True, start_hhmm="22:00", end_hhmm="07:30", tz_name="Asia/Bangkok", now_utc=t_day
        ) is False

        # Same-day window 13:00 - 15:00 UTC
        assert dnd_service.is_in_quiet_hours(
            enabled=True, start_hhmm="13:00", end_hhmm="15:00", tz_name="UTC",
            now_utc=datetime(2026, 12, 10, 14, 15, tzinfo=timezone.utc),
        ) is True

    @pytest.mark.asyncio
    async def test_deliver_or_queue_dm_queues_during_dnd_and_flushes_after(self):
        # 16:00 UTC = 23:00 Bangkok (inside 22:00-07:30)
        night_utc = datetime(2026, 12, 10, 16, 0, tzinfo=timezone.utc)
        morning_utc = datetime(2026, 12, 11, 2, 0, tzinfo=timezone.utc)  # 09:00 Bangkok

        cfg = dnd_service.DndConfig(user_id="12345", enabled=True, start="22:00", end="07:30", timezone="Asia/Bangkok", lang="en")
        mock_user = AsyncMock()
        mock_bot = MagicMock()
        mock_bot.get_user.return_value = mock_user

        with (
            patch.object(dnd_service, "get_user_dnd_config", new=AsyncMock(return_value=cfg)),
            patch.object(dnd_service, "queue_dnd_notification", new=AsyncMock(return_value=77)) as mock_q,
        ):
            status = await dnd_service.deliver_or_queue_dm(
                mock_bot, "12345", title="Deadline 1h", body="Task #9 due soon", category="deadline_dm", task_id=9, now_utc=night_utc
            )
        assert status == "queued"
        mock_q.assert_awaited_once()
        mock_user.send.assert_not_awaited()

        # Now flush at 09:00 Bangkok -> delivers 1 bundled Quiet Summary embed
        with (
            patch.object(
                dnd_service.db,
                "afetchall",
                new=AsyncMock(
                    side_effect=[
                        [{"user_id": "12345", "dnd_enabled": True, "dnd_start": "22:00", "dnd_end": "07:30", "timezone": "Asia/Bangkok", "lang": "en"}],
                        [
                            {"queue_id": 77, "category": "deadline_dm", "title": "Deadline 1h", "body": "Task #9 due soon", "task_id": 9, "created_at": night_utc},
                            {"queue_id": 78, "category": "mention", "title": "Mention", "body": "Alice mentioned you", "task_id": 10, "created_at": night_utc},
                        ],
                    ]
                ),
            ),
            patch.object(dnd_service.db, "aexecute", new=AsyncMock()) as mock_mark,
        ):
            delivered = await dnd_service.flush_due_dnd_summaries(mock_bot, now_utc=morning_utc)
        assert delivered == 1
        mock_user.send.assert_awaited_once()
        mock_mark.assert_awaited_once()


# ── Feature 72: Cross-Guild Unified "My Workspace" Hub ────────────────────────

class TestFeature72MyWorkspaceHub:
    @pytest.mark.asyncio
    async def test_build_workspace_snapshot_aggregates_all_sections_and_renders_tabs(self):
        fake_tasks = [
            workspace_service.WorkspaceTaskRow(
                task_id=101, task="Ship Pillar 12", priority=6, status="In_Progress",
                deadline=None, project_id=5, project_name="Core", guild_id="111", is_federated=True,
            ),
            workspace_service.WorkspaceTaskRow(
                task_id=102, task="Review PR", priority=4, status="Pending",
                deadline=None, project_id=8, project_name="Docs", guild_id="222", is_federated=False,
            ),
        ]
        fake_sw = workspace_service.ActiveStopwatchSummary(task_id=101, task_title="Ship Pillar 12", elapsed_seconds=1845)
        fake_pm = workspace_service.ActivePomodoroSummary(session_id=7, task_id=101, task_title="Ship Pillar 12", phase="work", remaining_seconds=900, work_minutes=25)
        fake_habits = [
            workspace_service.WorkspaceHabitSummary(habit_id=1, name="Read 20 pages", emoji="📖", habit_type="positive", current_streak=5, today_status=None)
        ]
        fake_bounties = [
            workspace_service.WorkspaceBountySummary(key="clear_old", title="Clear an old task", progress=1, target=1, claimed=False, coins=50, exp=100)
        ]
        fake_quests = [
            workspace_service.WorkspaceQuestSummary(quest_id=3, guild_id="111", title="Weekly Sprint Push", current_count=12, target_count=20)
        ]

        with (
            patch.object(workspace_service, "_fetch_cross_guild_tasks", new=AsyncMock(return_value=(fake_tasks, 1, {"111", "222"}, {5}))),
            patch.object(workspace_service, "_fetch_active_stopwatch", new=AsyncMock(return_value=fake_sw)),
            patch.object(workspace_service, "_fetch_active_pomodoro", new=AsyncMock(return_value=fake_pm)),
            patch.object(workspace_service, "_fetch_daily_habits", new=AsyncMock(return_value=(fake_habits, 2))),
            patch.object(workspace_service, "_fetch_bounties", new=AsyncMock(return_value=fake_bounties)),
            patch.object(workspace_service, "_fetch_active_quests", new=AsyncMock(return_value=fake_quests)),
            patch.object(workspace_service, "_count_inbox_gaps", new=AsyncMock(return_value=3)),
        ):
            snap = await workspace_service.build_workspace_snapshot("u1", tz_name="Asia/Bangkok", current_guild_id="111")

        assert snap.distinct_guild_count == 2
        assert snap.federated_project_count == 1
        assert snap.stopwatch is not None and snap.pomodoro is not None
        assert len(snap.habits_pending) == 1 and snap.habits_done_today == 2
        assert len(snap.bounties) == 1 and len(snap.quests) == 1

        for tab in ("overview", "tasks", "timers", "habits", "quests"):
            emb = ux_views.build_workspace_embed(snap, tab=tab, lang="en", username="Alice")
            assert emb.title and "Alice" in emb.title
