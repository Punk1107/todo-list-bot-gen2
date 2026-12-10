"""
tests/test_pillar9_governance.py — Comprehensive tests for Gen 6.0 Pillar 9:
Engineering & Knowledge Governance, ADRs & Spaced Repetition (Features 49–55).
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from assignments import service as assign_service
from collaboration import service as collab_service
from knowledge_base import adr_service
from knowledge_base import service as doc_service
from knowledge_base.graph_renderer import render_knowledge_graph_png
from knowledge_base.models import DocBacklink, DocType, ProjectDocument
from knowledge_base.views import DocViewerView
from portal.graph_math import compute_louvain_communities, compute_pagerank
from study.sm2_math import (
    compute_retrievability,
    compute_sm2_plus_review,
    extract_flashcards_from_markdown,
)
from task_features import service as tf_service

PNG_SIG = b"\x89PNG\r\n\x1a\n"


# ── Feature 49: Wiki [[slug]] Backlinks & Knowledge Graph ─────────────────────

class TestFeature49WikiBacklinksAndGraph:
    def test_parse_wiki_links_ignores_code_fences_and_extracts_slugs_and_tasks(self):
        md = (
            "See [[API Auth Spec|Auth]] and [[deploy-guide]] plus [[#42]] and [[#105]].\n"
            "```md\n"
            "[[ignored-in-code]] [[#999]]\n"
            "```\n"
            "Duplicate [[deploy-guide]] and [[#42]]."
        )
        slugs, tids = doc_service.parse_wiki_links(md)
        assert slugs == ["api-auth-spec", "deploy-guide"]
        assert tids == [42, 105]

    def test_render_knowledge_graph_png_with_pagerank_and_louvain(self):
        nodes = [
            {"id": "doc:1", "label": "arch-core", "kind": "doc"},
            {"id": "doc:2", "label": "auth-spec", "kind": "doc"},
            {"id": "doc:3", "label": "deploy-sop", "kind": "doc"},
            {"id": "task:42", "label": "Task #42", "kind": "task"},
        ]
        edges = [("doc:2", "doc:1"), ("doc:3", "doc:1"), ("doc:2", "task:42")]
        node_ids = [n["id"] for n in nodes]
        pr = compute_pagerank(node_ids, edges)
        comms, mod = compute_louvain_communities(node_ids, [(u, v, 1.0) for u, v in edges])

        assert pr["doc:1"] > pr["doc:2"]  # Keystone hub receives highest PageRank
        buf = render_knowledge_graph_png("Core Wiki", nodes, edges, pr, comms, modularity=mod)
        assert buf.getvalue().startswith(PNG_SIG)
        buf.seek(0)
        with Image.open(buf) as im:
            assert im.size == (1040, 620)

        # Empty graph renders cleanly
        empty_buf = render_knowledge_graph_png("Empty", [], [], {}, {})
        assert empty_buf.getvalue().startswith(PNG_SIG)

    @pytest.mark.asyncio
    async def test_doc_viewer_renders_referenced_by_backlinks(self):
        doc = ProjectDocument(
            doc_id=10,
            guild_id="g1",
            project_id=1,
            task_id=None,
            title="Auth Core",
            slug="auth-core",
            doc_type="design",
            content_markdown="Central auth architecture.",
            author_id="u1",
        )
        bl = [DocBacklink(source_doc_id=11, source_title="API Gateway", source_slug="api-gateway", raw_target="auth-core")]
        view = DocViewerView(doc=doc, guild_id="g1", user_id="u1", lang="en", backlinks=bl)
        embed = view.make_embed()
        assert any("Referenced By" in f.name and "API Gateway" in f.value for f in embed.fields)


# ── Feature 50: Document Revision History & Diff Rollback ─────────────────────

class TestFeature50DocRevisions:
    @pytest.mark.asyncio
    async def test_get_doc_revision_diff_and_rollback(self):
        now = datetime.now(timezone.utc)
        doc = ProjectDocument(
            doc_id=7,
            guild_id="g1",
            project_id=None,
            task_id=None,
            title="Runbook v2",
            slug="runbook",
            doc_type="sop",
            content_markdown="Line 1\nLine 2 NEW",
            author_id="u1",
            created_at=now,
            updated_at=now,
        )
        rev_rows = [
            {
                "revision_id": 55,
                "doc_id": 7,
                "edited_by": "u1",
                "previous_title": "Runbook v1",
                "new_title": "Runbook v2",
                "previous_content": "Line 1\nLine 2 OLD",
                "new_content": "Line 1\nLine 2 NEW",
                "change_source": "edit",
                "created_at": now,
            }
        ]
        with (
            patch.object(doc_service, "get_document", AsyncMock(return_value=doc)),
            patch.object(doc_service.db, "afetchall", AsyncMock(return_value=rev_rows)),
        ):
            diff_res = await doc_service.get_doc_revision_diff("g1", 7, "u1")

        assert diff_res.can_rollback is True
        assert diff_res.selected_revision.revision_id == 55
        assert diff_res.added_lines == 1
        assert diff_res.removed_lines == 1
        assert "-Line 2 OLD" in diff_res.full_diff
        assert "+Line 2 NEW" in diff_res.full_diff

        # Rollback records compensating snapshot and restores previous content
        restored_row = {
            "doc_id": 7,
            "guild_id": "g1",
            "project_id": None,
            "task_id": None,
            "title": "Runbook v1",
            "slug": "runbook",
            "doc_type": "sop",
            "content_markdown": "Line 1\nLine 2 OLD",
            "author_id": "u1",
            "created_at": now,
            "updated_at": now,
        }
        with (
            patch.object(doc_service, "get_document", AsyncMock(return_value=doc)),
            patch.object(doc_service.db, "afetchone", AsyncMock(side_effect=[rev_rows[0], restored_row])),
            patch.object(doc_service, "record_doc_revision", AsyncMock()) as rec_mock,
            patch.object(doc_service, "sync_doc_backlinks", AsyncMock()),
            patch.object(doc_service.db, "aexecute", AsyncMock()),
            patch.object(doc_service.db, "alog_action", AsyncMock()),
        ):
            rolled = await doc_service.rollback_document("g1", 7, 55, "u1")

        assert rolled.title == "Runbook v1"
        assert "OLD" in rolled.content_markdown
        rec_mock.assert_awaited_once()
        assert rec_mock.await_args.kwargs["change_source"] == "rollback"


# ── Feature 51: Role-Gated Peer Review & Request Changes ──────────────────────

class TestFeature51RoleGatedPeerReview:
    @pytest.mark.asyncio
    async def test_role_gated_approval_blocks_self_review_and_unauthorized_role(self):
        task_row = {"task_id": 88, "task": "Deploy Auth", "status": "In_Review", "owner_id": "dev-1", "project_id": 3, "guild_id": "g1", "is_deleted": False}
        rule_row = {"task_id": 88, "guild_id": "g1", "required_role_id": 777, "require_lead": True, "min_approvals": 1, "created_by": "lead-1"}

        # 1. Author attempting self-approval is rejected
        with (
            patch.object(assign_service.db, "afetchone", AsyncMock(side_effect=[task_row, task_row, rule_row])),
            patch.object(assign_service.db, "afetchall", AsyncMock(return_value=[])),
        ):
            with pytest.raises(assign_service.AssignmentPermissionError):
                await assign_service.approve_task_review(88, "dev-1", guild_id="g1", reviewer_role_ids=[777])

        # 2. User without QA role (777) and not lead is rejected
        fake_proj = SimpleNamespace(project_id=3, guild_id="g1", owner_id="lead-1")
        with (
            patch.object(assign_service.db, "afetchone", AsyncMock(side_effect=[task_row, task_row, rule_row])),
            patch.object(assign_service.db, "afetchall", AsyncMock(return_value=[])),
            patch("collaboration.service.get_project", AsyncMock(return_value=fake_proj)),
            patch("collaboration.service.get_member_role", AsyncMock(return_value="member")),
        ):
            with pytest.raises(assign_service.AssignmentPermissionError):
                await assign_service.approve_task_review(88, "dev-2", guild_id="g1", reviewer_role_ids=[111])

        # 3. QA role holder (777) succeeds and satisfies threshold
        approved_event = [{"review_id": 1, "task_id": 88, "reviewer_id": "qa-1", "decision": "approved", "feedback": None, "created_at": ""}]
        with (
            patch.object(assign_service, "ensure_user", AsyncMock()),
            patch.object(assign_service.db, "afetchone", AsyncMock(side_effect=[task_row, task_row, rule_row, task_row, rule_row])),
            patch.object(assign_service.db, "afetchall", AsyncMock(side_effect=[[], approved_event])),
            patch.object(assign_service.db, "aexecute", AsyncMock()) as exec_mock,
            patch.object(assign_service.db, "alog_action", AsyncMock()),
        ):
            state, met = await assign_service.approve_task_review(88, "qa-1", guild_id="g1", reviewer_role_ids=[777])

        assert met is True
        assert state.approved_by == ["qa-1"]
        exec_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_request_changes_bounces_task_to_in_progress_and_resets_approvals(self):
        task_row = {"task_id": 88, "task": "Deploy Auth", "status": "In_Review", "owner_id": "dev-1", "project_id": 3, "guild_id": "g1", "is_deleted": False}
        bounced_row = dict(task_row, status="In_Progress")
        rule_row = {"task_id": 88, "guild_id": "g1", "required_role_id": 777, "require_lead": True, "min_approvals": 1, "created_by": "lead-1"}
        events_after = [
            {"review_id": 2, "task_id": 88, "reviewer_id": "qa-1", "decision": "changes_requested", "feedback": "Add unit tests", "created_at": ""},
            {"review_id": 1, "task_id": 88, "reviewer_id": "qa-2", "decision": "approved", "feedback": None, "created_at": ""},
        ]
        with (
            patch.object(assign_service, "ensure_user", AsyncMock()),
            patch.object(assign_service.db, "afetchone", AsyncMock(side_effect=[task_row, task_row, rule_row, bounced_row, rule_row])),
            patch.object(assign_service.db, "afetchall", AsyncMock(side_effect=[[], events_after])),
            patch.object(assign_service.db, "aexecute", AsyncMock()) as exec_mock,
            patch.object(assign_service.db, "alog_action", AsyncMock()),
        ):
            state = await assign_service.request_task_changes(
                88, "qa-1", "Add unit tests", guild_id="g1", reviewer_role_ids=[777]
            )

        assert state.task_status == "In_Progress"
        assert state.approved_by == []  # Prior approval cleared by changes_requested
        assert state.is_approved is False
        assert exec_mock.await_count == 3  # UPDATE tasks + INSERT review_events + INSERT task_comments


# ── Feature 52: ADRs & Incident Postmortem ────────────────────────────────────

class TestFeature52ADRAndPostmortem:
    def test_parse_adr_number_variants(self):
        assert adr_service.parse_adr_number("ADR-007") == 7
        assert adr_service.parse_adr_number("#12") == 12
        assert adr_service.parse_adr_number("3") == 3
        assert adr_service.parse_adr_number("not-an-adr") is None

    @pytest.mark.asyncio
    async def test_generate_incident_postmortem_assembles_chronological_report(self):
        t0 = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
        t1 = datetime(2026, 12, 10, 10, 30, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 10, 11, 15, tzinfo=timezone.utc)

        task_row = {
            "task_id": 99,
            "task": "Prod DB Pool Exhausted",
            "owner_id": "u1",
            "status": "Completed",
            "priority": 7,
            "description": "Connection leak under spike",
            "created_at": t0,
            "project_id": 2,
        }
        audits = [{"user_id": "u1", "action": "task_completed", "detail": "Fixed leak", "created_at": t2}]
        comments = [{"comment_id": 5, "parent_comment_id": None, "user_id": "u2", "content": "Restarted worker pool", "created_at": t1}]
        reviews = [{"reviewer_id": "u3", "decision": "approved", "feedback": "Verified metrics", "created_at": t2}]

        with (
            patch("history_reporting.service._fetch_accessible_task_row", AsyncMock(return_value=task_row)),
            patch.object(adr_service.db, "afetchall", AsyncMock(side_effect=[audits, comments, reviews])),
        ):
            report = await adr_service.generate_incident_postmortem(99, "g1", "u1")

        assert report["task_id"] == 99
        assert report["ttr"] == "1h 15m"
        assert set(report["participants"]) == {"u1", "u2", "u3"}
        assert "Prod DB Pool Exhausted" in report["markdown"]
        assert "Restarted worker pool" in report["markdown"]
        assert "Chronological Incident Timeline" in report["markdown"]


# ── Feature 53: SM-2+ & Ebbinghaus Study Flashcards ───────────────────────────

class TestFeature53StudySM2Plus:
    def test_ebbinghaus_retrievability_decays_exponentially(self):
        assert compute_retrievability(0.0, 10.0) == pytest.approx(1.0)
        r_half = compute_retrievability(10.0, 10.0)
        assert r_half == pytest.approx(0.3679, abs=1e-3)
        assert compute_retrievability(20.0, 10.0) < r_half

    def test_sm2_plus_growth_lapse_and_ease_floor(self):
        now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        # First Good review -> 1 day
        r1 = compute_sm2_plus_review(
            repetitions=0, interval_days=0.0, ease_factor=2.5, stability=1.0, lapses=0, quality=4, now=now
        )
        assert r1.repetitions == 1
        assert r1.interval_days == pytest.approx(1.0)
        assert r1.stability > 5.0

        # Second Good review -> 6 days
        r2 = compute_sm2_plus_review(
            repetitions=r1.repetitions, interval_days=r1.interval_days, ease_factor=r1.ease_factor,
            stability=r1.stability, lapses=0, quality=4, days_elapsed=1.0, now=now
        )
        assert r2.repetitions == 2
        assert r2.interval_days == pytest.approx(6.0)

        # Third Easy review -> larger interval with ease bonus
        r3 = compute_sm2_plus_review(
            repetitions=r2.repetitions, interval_days=r2.interval_days, ease_factor=r2.ease_factor,
            stability=r2.stability, lapses=0, quality=5, days_elapsed=6.0, now=now
        )
        assert r3.repetitions == 3
        assert r3.interval_days > 15.0
        assert r3.ease_factor > r2.ease_factor

        # Lapse (Again q=1) resets repetitions, increments lapses, halves stability, enforces EF >= 1.3
        rl = compute_sm2_plus_review(
            repetitions=3, interval_days=20.0, ease_factor=1.35, stability=50.0, lapses=0, quality=1, days_elapsed=10.0, now=now
        )
        assert rl.repetitions == 0
        assert rl.lapses == 1
        assert rl.interval_days == pytest.approx(1.0)
        assert rl.ease_factor == pytest.approx(1.3)
        assert rl.stability == pytest.approx(25.0)

    def test_extract_flashcards_from_markdown_headings(self):
        md = (
            "# CAP Theorem\n"
            "Consistency, Availability, Partition Tolerance.\n\n"
            "## Raft Consensus\n"
            "Leader election + log replication.\n"
            "```python\n"
            "# Not a heading inside code fence\n"
            "x = 1\n"
            "```\n"
            "### Empty Heading\n\n"
            "## MVCC\n"
            "Multi-Version Concurrency Control in PostgreSQL."
        )
        cards = extract_flashcards_from_markdown(md, doc_title="Distributed Systems")
        assert len(cards) == 3
        assert cards[0][0] == "[Distributed Systems] CAP Theorem"
        assert "Leader election" in cards[1][1]
        assert "# Not a heading" in cards[1][1]
        assert cards[2][0].endswith("MVCC")


# ── Feature 54: Threaded Comments & @Mention DM Ping ──────────────────────────

class TestFeature54ThreadedCommentsAndMentions:
    def test_extract_mentioned_user_ids_dedupes_and_excludes_author(self):
        txt = "Hey <@111111111111111111> and <@!222222222222222222>, cc <@111111111111111111> & <@333333333333333333>"
        ids = tf_service.extract_mentioned_user_ids(txt, exclude_user_id="333333333333333333")
        assert ids == ["111111111111111111", "222222222222222222"]

    @pytest.mark.asyncio
    async def test_threaded_reply_validates_parent_belongs_to_task(self):
        with (
            patch.object(tf_service, "get_accessible_task", AsyncMock(return_value={"task_id": 7})),
            patch.object(tf_service, "ensure_user", AsyncMock()),
            patch.object(tf_service.db, "afetchone", AsyncMock(return_value=None)),
        ):
            with pytest.raises(tf_service.InvalidComment):
                await tf_service.add_comment(7, "u1", "Reply text", parent_comment_id=999)

        with (
            patch.object(tf_service, "get_accessible_task", AsyncMock(return_value={"task_id": 7})),
            patch.object(tf_service, "ensure_user", AsyncMock()),
            patch.object(tf_service.db, "afetchone", AsyncMock(return_value={"comment_id": 12})),
            patch.object(tf_service.db, "aexecute", AsyncMock()) as exec_mock,
            patch.object(tf_service.db, "alog_action", AsyncMock()),
        ):
            await tf_service.add_comment(7, "u1", "Threaded reply!", parent_comment_id=12)
            assert exec_mock.await_args.args[1] == (7, "u1", "Threaded reply!", 12)

    @pytest.mark.asyncio
    async def test_mention_dm_blocks_unauthorized_private_task_recipients(self):
        fake_user = MagicMock()
        fake_user.send = AsyncMock()
        fake_bot = MagicMock()
        fake_bot.get_user = MagicMock(return_value=fake_user)

        async def _access(tid, uid, minimum_role="viewer"):
            if uid == "111111111111111111":
                return {"task_id": tid}
            raise tf_service.TaskAccessDenied(tid)

        with (
            patch.object(tf_service, "get_accessible_task", AsyncMock(side_effect=_access)),
            patch("utils.helpers.get_user_lang", AsyncMock(return_value="en")),
        ):
            sent = await tf_service.dispatch_comment_mention_dms(
                fake_bot,
                7,
                "Secret Incident",
                "999999999999999999",
                "Ping <@111111111111111111> and <@222222222222222222>",
                parent_comment_id=12,
            )

        assert sent == 1
        fake_user.send.assert_awaited_once()


# ── Feature 55: Project Onboarding Handbook Auto-DM ───────────────────────────

class TestFeature55OnboardingAutoDM:
    @pytest.mark.asyncio
    async def test_send_project_onboarding_dm_sends_handbook_and_essential_docs(self):
        fake_user = MagicMock()
        fake_user.id = 424242
        fake_user.send = AsyncMock()
        fake_project = SimpleNamespace(project_id=5, guild_id="g1", name="Apollo", emoji="🚀")

        onboarding_doc = ProjectDocument(
            doc_id=1, guild_id="g1", project_id=5, task_id=None,
            title="Welcome to Apollo", slug="welcome-apollo",
            doc_type=DocType.ONBOARDING.value,
            content_markdown="Step 1: Setup env\nStep 2: Read SOP",
            author_id="lead-1",
        )
        sop_doc = ProjectDocument(
            doc_id=2, guild_id="g1", project_id=5, task_id=None,
            title="Deploy SOP", slug="deploy-sop",
            doc_type=DocType.SOP.value,
            content_markdown="Deploy instructions",
            author_id="lead-1",
        )

        with patch.object(
            doc_service,
            "get_project_onboarding_bundle",
            AsyncMock(return_value={"onboarding_docs": [onboarding_doc], "essential_docs": [sop_doc]}),
        ):
            ok = await collab_service.send_project_onboarding_dm(fake_user, fake_project, lang="en")

        assert ok is True
        fake_user.send.assert_awaited_once()
        sent_embed = fake_user.send.await_args.kwargs["embed"]
        assert "Apollo" in sent_embed.title
        assert "Welcome to Apollo" in sent_embed.description
        assert any("Deploy SOP" in f.value for f in sent_embed.fields)

    @pytest.mark.asyncio
    async def test_send_project_onboarding_dm_skips_when_no_onboarding_docs(self):
        fake_user = MagicMock()
        fake_user.id = 424242
        fake_user.send = AsyncMock()
        fake_project = SimpleNamespace(project_id=5, guild_id="g1", name="Empty", emoji="📁")

        with patch.object(
            doc_service,
            "get_project_onboarding_bundle",
            AsyncMock(return_value={"onboarding_docs": [], "essential_docs": []}),
        ):
            ok = await collab_service.send_project_onboarding_dm(fake_user, fake_project, lang="en")

        assert ok is False
        fake_user.send.assert_not_awaited()
