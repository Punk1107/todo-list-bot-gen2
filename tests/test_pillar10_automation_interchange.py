"""
tests/test_pillar10_automation_interchange.py — Comprehensive tests for Gen 6.0 Pillar 10:
Hyper-Automation 2.0, Native Cron Engine & Data Interchange (Features 56–62).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from automation import engine as auto_engine
from automation.business_hours import (
    BusinessHoursConfig,
    add_business_hours,
    business_seconds_between,
    is_business_time,
    parse_work_days,
    shift_to_next_business_day,
)
from automation.cron_parser import CronSyntaxError, parse_cron
from recurrence.rules import next_deadline
from task_import import blueprint_service
from task_import.ics_parser import parse_ics_records
from task_import.markdown_io import export_tasks_to_markdown, parse_markdown_records
from task_import.service import parse_import_file


# ── Feature 56: Native 5-Field Cron Parser & Scheduler ────────────────────────

class TestFeature56NativeCron:
    def test_cron_parser_supports_steps_ranges_and_weekday_names(self):
        sched = parse_cron("*/15 9-17 * * MON-FRI")
        assert sched.minutes == frozenset({0, 15, 30, 45})
        assert sched.hours == frozenset(range(9, 18))
        assert sched.dows == frozenset({1, 2, 3, 4, 5})

        # Monday 2026-12-07 09:30 UTC matches; Sunday 2026-12-06 09:30 UTC does not
        mon_ok = datetime(2026, 12, 7, 9, 30, tzinfo=timezone.utc)
        sun_no = datetime(2026, 12, 6, 9, 30, tzinfo=timezone.utc)
        assert sched.matches(mon_ok) is True
        assert sched.matches(sun_no) is False

        # Next run after Sunday 09:30 -> Monday 09:00
        nxt = sched.next_run_after(sun_no)
        assert nxt == datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)

    def test_cron_parser_rejects_invalid_expressions(self):
        with pytest.raises(CronSyntaxError):
            parse_cron("0 9 * *")  # only 4 fields
        with pytest.raises(CronSyntaxError):
            parse_cron("65 9 * * *")  # minute out of range
        with pytest.raises(CronSyntaxError):
            parse_cron("*/0 * * * *")  # step 0

    @pytest.mark.asyncio
    async def test_evaluate_due_cron_rules_fires_and_deduplicates_same_minute(self):
        now = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)  # Monday 09:00 UTC
        due_row = {
            "rule_id": 11,
            "guild_id": "100",
            "name": "Monday Standup",
            "trigger_event": "cron",
            "condition_json": {},
            "action_json": [{"notify_channel": {"channel_id": "555", "message": "Monday kickoff!"}}],
            "is_active": True,
            "created_by": "u1",
            "cron_expr": "0 9 * * 1",
            "cron_tz": "UTC",
            "last_run_at": None,
        }
        already_ran_row = dict(due_row, rule_id=12, last_run_at=now)

        fake_ch = MagicMock()
        fake_ch.guild = SimpleNamespace(id=100)
        fake_ch.send = AsyncMock()
        fake_bot = MagicMock()
        fake_bot.get_guild = MagicMock(return_value=SimpleNamespace(id=100))
        fake_bot.get_channel = MagicMock(return_value=fake_ch)

        with (
            patch.object(auto_engine.db, "fetchall", AsyncMock(return_value=[due_row, already_ran_row])),
            patch.object(auto_engine.db, "execute", AsyncMock()),
        ):
            fired = await auto_engine.evaluate_due_cron_rules(fake_bot, now_utc=now)

        assert len(fired) == 1
        assert fired[0]["rule_id"] == 11
        fake_ch.send.assert_awaited_once()


# ── Feature 57: Multi-Step Chained Actions & Execution History Log ────────────

class TestFeature57ChainedActionsAndHistory:
    @pytest.mark.asyncio
    async def test_multi_step_chained_actions_pass_created_task_id_to_next_step(self):
        fake_ch = MagicMock()
        fake_ch.guild = SimpleNamespace(id=100)
        fake_ch.send = AsyncMock()
        fake_bot = MagicMock()
        fake_bot.get_channel = MagicMock(return_value=fake_ch)
        fake_guild = SimpleNamespace(id=100)

        chain = [
            {"create_task": {"title": "Sprint Review Prep", "priority": 5, "tags": "sprint"}},
            {"notify_channel": {"channel_id": "999", "message": "Created #{task_id}: {task}"}},
        ]
        with (
            patch("utils.helpers.ensure_user", AsyncMock()),
            patch.object(auto_engine.db, "fetchone", AsyncMock(return_value={"task_id": 777})),
        ):
            res = await auto_engine.execute_actions(
                fake_bot,
                chain,
                {"rule_created_by": "u1", "guild_id": "100"},
                guild=fake_guild,
            )

        assert len(res) == 2
        assert "#777" in res[0]
        sent_msg = fake_ch.send.await_args.args[0]
        assert "Created #777: Sprint Review Prep" == sent_msg


# ── Feature 58: Bidirectional .ics Calendar Importer ──────────────────────────

class TestFeature58IcsImporter:
    def test_ics_parser_handles_vevent_vtodo_folding_priority_and_rrule(self):
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "BEGIN:VEVENT\r\n"
            "SUMMARY:Quarterly Architecture\r\n"
            "  Review\r\n"
            "DESCRIPTION:Bring diagrams\\, metrics\\nAll leads\r\n"
            "DTSTART:20261215T090000Z\r\n"
            "PRIORITY:1\r\n"
            "CATEGORIES:arch,backend\r\n"
            "RRULE:FREQ=WEEKLY;INTERVAL=1\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VTODO\r\n"
            "SUMMARY:Rotate API keys\r\n"
            "DUE:20261220T170000Z\r\n"
            "STATUS:COMPLETED\r\n"
            "PRIORITY:5\r\n"
            "END:VTODO\r\n"
            "END:VCALENDAR\r\n"
        )
        recs = parse_ics_records(ics, tz_name="UTC")
        assert len(recs) == 2
        assert recs[0]["task"] == "Quarterly Architecture Review"
        assert "Bring diagrams, metrics\nAll leads" in recs[0]["description"]
        assert recs[0]["priority"] == 7
        assert recs[0]["recurring"] == "weekly"
        assert recs[0]["tags"] == "arch,backend"

        assert recs[1]["task"] == "Rotate API keys"
        assert recs[1]["status"] == "Completed"
        assert recs[1]["priority"] == 4

        # End-to-end through parse_import_file
        tasks = parse_import_file(ics.encode("utf-8"), "calendar.ics", "UTC", "no_deadline", format_hint="ics")
        assert len(tasks) == 2
        assert tasks[0].priority == 7
        assert tasks[1].status == "Completed"


# ── Feature 59: Markdown Checklist Import & Export ────────────────────────────

class TestFeature59MarkdownChecklistIO:
    def test_markdown_checklist_import_and_roundtrip_export(self):
        md = (
            "# Sprint Checklist\n"
            "- [ ] Implement OAuth2 !p6 #security #backend\n"
            "  - [x] Configure JWKS endpoint\n"
            "  - [ ] Add refresh token rotation\n"
            "- [x] Update README !p2 #docs\n"
        )
        recs = parse_markdown_records(md)
        assert len(recs) == 2
        assert recs[0]["task"] == "Implement OAuth2"
        assert recs[0]["priority"] == 6
        assert recs[0]["tags"] == "security,backend"
        assert recs[0]["subtasks"] == [
            ("Configure JWKS endpoint", True),
            ("Add refresh token rotation", False),
        ]
        assert recs[1]["status"] == "Completed"

        imported = parse_import_file(md.encode("utf-8"), "sprint.md", "UTC", "no_deadline", format_hint="markdown")
        assert len(imported) == 2
        assert len(imported[0].subtasks) == 2

        # Round-trip export
        exported_md = export_tasks_to_markdown(
            [
                {"task_id": 1, "task": imported[0].task, "status": imported[0].status, "priority": imported[0].priority, "tags": imported[0].tags},
                {"task_id": 2, "task": imported[1].task, "status": imported[1].status, "priority": imported[1].priority, "tags": imported[1].tags},
            ],
            checklists_by_task={
                1: [{"title": "Configure JWKS endpoint", "is_done": True}, {"title": "Add refresh token rotation", "is_done": False}]
            },
        )
        reparsed = parse_markdown_records(exported_md)
        assert len(reparsed) == 2
        assert reparsed[0]["priority"] == 6
        assert len(reparsed[0]["subtasks"]) == 2
        assert reparsed[1]["status"] == "Completed"


# ── Feature 60: Reusable Project Blueprints ───────────────────────────────────

class TestFeature60ProjectBlueprints:
    def test_sanitize_automation_actions_strips_cross_guild_ids_and_roles(self):
        raw = [
            {"assign_role": {"role_id": "9999", "target_user_id": "1234"}},
            {"notify_channel": {"channel_id": "8888", "message": "Alert #{task_id}"}},
            {"add_tag": {"tag": "triaged"}},
        ]
        cleaned = blueprint_service.sanitize_automation_actions(raw)
        assert isinstance(cleaned, list)
        assert len(cleaned) == 2  # assign_role completely stripped
        assert cleaned[0]["notify_channel"]["channel_id"] == "__TARGET_CHANNEL__"
        assert cleaned[0]["notify_channel"]["message"] == "Alert #{task_id}"
        assert cleaned[1] == {"add_tag": {"tag": "triaged"}}

    @pytest.mark.asyncio
    async def test_export_validate_and_deploy_blueprint(self):
        now = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        fake_proj = SimpleNamespace(
            project_id=5, guild_id="g1", name="Core API", description="Backend service",
            color="#5865F2", emoji="🚀", owner_id="u1", created_at=now,
        )
        with (
            patch("collaboration.service.get_project", AsyncMock(return_value=fake_proj)),
            patch("collaboration.service.require_role", AsyncMock()),
            patch("collaboration.service.get_project_wip_limit", AsyncMock(return_value=5)),
            patch.object(
                blueprint_service.db,
                "afetchall",
                AsyncMock(side_effect=[
                    [{"title": "Beta Launch", "target_date": datetime(2026, 12, 15, tzinfo=timezone.utc), "status": "active"}],
                    [{"field_key": "env", "field_label": "Environment", "field_type": "select", "options_json": ["dev", "prod"], "is_required": True}],
                    [{"role": "member", "permission": "can_create_tasks", "is_allowed": True}],
                    [{"name": "PR Checklist", "description": "Standard PR", "items": ["Tests pass", "Lint clean"]}],
                    [{"name": "Tag Bugs", "trigger_event": "task_created", "condition_json": {"project_id": 5, "has_tag": "bug"}, "action_json": {"add_tag": {"tag": "triage"}}, "cron_expr": None, "cron_tz": "UTC"}],
                ]),
            ),
            patch.object(
                blueprint_service.db,
                "afetchone",
                AsyncMock(return_value={"p7_hours": 2.0, "p6_hours": 8.0, "p5_hours": 24.0, "p4_hours": 48.0, "is_active": True}),
            ),
        ):
            bp = await blueprint_service.export_project_blueprint(5, "g1", "u1", is_guild_admin=True)

        raw = json.dumps(bp).encode("utf-8")
        validated = blueprint_service.validate_blueprint_bytes(raw)
        assert validated["project"]["name"] == "Core API"
        assert validated["milestones"][0]["relative_offset_days"] == 14
        assert "project_id" not in validated["automation_rules"][0]["condition_json"]
        assert "owner_id" not in validated["project"]

        new_proj = SimpleNamespace(project_id=99, name="Cloned API")
        with (
            patch("task_import.blueprint_service.ensure_user", AsyncMock()),
            patch("collaboration.service.create_project", AsyncMock(return_value=new_proj)),
            patch("collaboration.service.set_project_wip_limit", AsyncMock()),
            patch("automation.engine.upsert_project_sla_policy", AsyncMock()),
            patch.object(blueprint_service.db, "aexecute", AsyncMock()),
            patch.object(blueprint_service.db, "alog_action", AsyncMock()),
        ):
            deployed = await blueprint_service.deploy_project_blueprint(
                "g2", "u2", validated, project_name_override="Cloned API"
            )

        assert deployed["project"].project_id == 99
        assert deployed["counts"]["milestones"] == 1
        assert deployed["counts"]["custom_fields"] == 1
        assert deployed["counts"]["role_permissions"] == 1
        assert deployed["counts"]["dod_templates"] == 1
        assert deployed["counts"]["sla_configured"] is True
        assert deployed["counts"]["automation_rules"] == 1


# ── Feature 61: Business Hours & Guild Holidays (SLA + Recurrence) ────────────

class TestFeature61BusinessHoursAndHolidays:
    def test_add_business_hours_skips_nights_weekends_and_holidays(self):
        cfg = BusinessHoursConfig.from_parts(
            "g1",
            timezone_name="UTC",
            work_days=parse_work_days("mon-fri"),
            start_hour=9,
            end_hour=17,
            holidays=[date(2026, 12, 14)],  # Monday Dec 14 is a holiday!
        )
        # Friday 2026-12-11 16:00 UTC + 3 business hours:
        #   Fri 16:00-17:00 = 1h (Sat/Sun skipped, Mon Dec 14 holiday skipped!)
        #   Tue Dec 15 09:00-11:00 = 2h -> Tue 2026-12-15 11:00 UTC
        start = datetime(2026, 12, 11, 16, 0, tzinfo=timezone.utc)
        target = add_business_hours(start, 3.0, cfg)
        assert target == datetime(2026, 12, 15, 11, 0, tzinfo=timezone.utc)
        assert business_seconds_between(start, target, cfg) == pytest.approx(3.0 * 3600.0)
        assert is_business_time(datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc), cfg) is False
        assert is_business_time(datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc), cfg) is True

    def test_recurrence_next_deadline_shifts_past_guild_holiday(self):
        cfg = BusinessHoursConfig.from_parts(
            "g1",
            timezone_name="UTC",
            work_days=[0, 1, 2, 3, 4],
            start_hour=9,
            end_hour=18,
            holidays=[date(2026, 12, 14)],  # Monday Dec 14 is a holiday
        )
        # Friday Dec 11 + weekdays rule would normally land on Mon Dec 14 -> shifts to Tue Dec 15!
        shifted = shift_to_next_business_day(datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc), cfg)
        assert shifted == datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)

        nxt_iso = next_deadline(
            datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc),
            rule={"type": "weekdays"},
            business_hours=cfg,
        )
        assert nxt_iso.startswith("2026-12-15T10:00:00")


# ── Feature 62: Dependency Predecessor-to-Successor Auto Handoff ──────────────

class TestFeature62AutoHandoff:
    @pytest.mark.asyncio
    async def test_dispatch_dependency_handoff_pings_unblocked_assignees_and_skips_private_channel(self):
        fake_user = MagicMock()
        fake_user.send = AsyncMock()
        fake_channel = MagicMock()
        fake_channel.send = AsyncMock()
        fake_bot = MagicMock()
        fake_bot.get_user = MagicMock(return_value=fake_user)
        fake_bot.get_channel = MagicMock(return_value=fake_channel)

        unlocked_public = {
            "task_id": 20, "task": "Deploy Frontend", "priority": 5, "status": "Pending",
            "owner_id": "u2", "project_id": 1, "guild_id": "g1", "is_private": False,
            "project_name": "Apollo", "channel_id": "700",
        }
        unlocked_private = {
            "task_id": 21, "task": "Secret Audit", "priority": 7, "status": "Pending",
            "owner_id": "u3", "project_id": 1, "guild_id": "g1", "is_private": True,
            "project_name": "Apollo", "channel_id": "700",
        }
        with (
            patch.object(auto_engine.db, "fetchone", AsyncMock(return_value={"task_id": 10, "task": "Build API"})),
            patch.object(
                auto_engine.db,
                "fetchall",
                AsyncMock(side_effect=[
                    [unlocked_public, unlocked_private],
                    [{"task_id": 20, "user_id": "2002"}, {"task_id": 21, "user_id": "3003"}],
                ]),
            ),
            patch.object(auto_engine.db, "alog_action", AsyncMock()),
        ):
            res = await auto_engine.dispatch_dependency_handoff(fake_bot, 10, actor_id="1001")

        assert len(res) == 2
        assert fake_channel.send.await_count == 1  # Only public task pinged in channel, NEVER private!
        assert fake_user.send.await_count >= 2
