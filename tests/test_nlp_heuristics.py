"""
tests/test_nlp_heuristics.py — Comprehensive Unit & Integration Tests for Gen 6.0 Pillar 3

Tests:
  1. Schema v52 (4 new tables in _KNOWN_TABLES, SQL split) & Protocol conformance
  2. Feature 10: Thai/EN Mixed Word + Char N-Gram Tokenizer, Okapi BM25+, RRF (F110),
                 LocalTfidfEmbeddingProvider, HybridSearchEngine (/search mode:semantic/hybrid)
  3. Feature 11: Local Knowledge Base Passage Q&A (Markdown chunking, BM25+ ranking, highlighting, /doc ask)
  4. Feature 12: MinHash + LSH Banding (F111) & Atomic Duplicate Merge Wizard (/bulk merge)
  5. Feature 13: Deterministic Shorthand Quick-Parser (!p, @date, #tags, ~duration, +sprint/+epic, // batch)
  6. Feature 14: Message Action-Item Extractor (bullets, TH/EN verbs, <@mention>, deadlines, Context Menu)
  7. Feature 15: Multinomial Naive Bayes Tag & Category Auto-Suggester
  8. Feature 16: MWU + Thompson Sampling/UCB1 Bandit (F120) + WSJF (F99) & /recommend rebalance
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from heuristics.action_extractor import extract_action_items
from heuristics.dedup import (
    compute_minhash_signature,
    lsh_candidate_ids,
    minhash_jaccard,
)
from heuristics.merge_service import MergeError, MergePermissionError, merge_duplicate_tasks
from heuristics.quick_parser import parse_quick_batch, parse_quick_segment
from heuristics.tag_suggester import predict_multinomial_nb, suggest_taxonomy
from knowledge_base import service as doc_service
from knowledge_base.models import ProjectDocument
from search_recommendation.adaptive_weights import (
    compute_wsjf_score,
    mwu_update_weights,
    select_bandit_arm,
    update_bandit_state,
)
from search_recommendation.local_nlp import (
    HybridSearchEngine,
    LocalTfidfEmbeddingProvider,
    bm25_plus_rank,
    build_token_tf_map,
    reciprocal_rank_fusion,
    tokenize_mixed,
)
from search_recommendation.models import SearchFilter, SearchMode, SearchQuery, WeightConfig
from search_recommendation.protocols import EmbeddingProviderProtocol, SearchEngineProtocol


# ─────────────────────────────────────────────────────────────────────────────
# 1. Schema v52 & Protocol Conformance
# ─────────────────────────────────────────────────────────────────────────────

class TestSchemaV52AndProtocols:
    def test_schema_v52_tables_and_migration(self):
        from core.database import MIGRATIONS, SCHEMA_VERSION, _KNOWN_TABLES, _split_sql_statements

        assert SCHEMA_VERSION >= 52
        for tbl in (
            "task_embeddings_tfidf",
            "nlp_tag_cooccurrence",
            "user_recommendation_weights",
            "recommendation_feedback",
        ):
            assert tbl in _KNOWN_TABLES

        v52_sql = next((sql for ver, sql in MIGRATIONS if ver == 52), None)
        assert v52_sql is not None
        stmts = _split_sql_statements(v52_sql)
        assert "INSERT INTO schema_version VALUES (52)" in stmts[-1]

    @pytest.mark.asyncio
    async def test_local_providers_satisfy_runtime_protocols(self):
        provider = LocalTfidfEmbeddingProvider(dim=64)
        engine = HybridSearchEngine()
        assert isinstance(provider, EmbeddingProviderProtocol)
        assert isinstance(engine, SearchEngineProtocol)

        vec = await provider.embed_text("Fix authentication error")
        assert len(vec) == 64
        batch = await provider.batch_embed(["Task one", "งานทดสอบ"])
        assert len(batch) == 2 and len(batch[0]) == 64


# ─────────────────────────────────────────────────────────────────────────────
# 2. Feature 10: BM25+ & Char N-Gram + RRF Hybrid Search
# ─────────────────────────────────────────────────────────────────────────────

class TestLocalNlpAndBm25Hybrid:
    def test_thai_unspaced_and_typo_resilient_bm25_plus(self):
        docs_raw = [
            (1, "แก้ไขบัคระบบล็อกอิน Authentication 500 backend"),
            (2, "อัปเดตเอกสารคู่มือการใช้งาน Deployment Guide"),
            (3, "ออกแบบหน้าจอ Dashboard รายงานยอดขาย"),
        ]
        docs = [(tid, *build_token_tf_map(txt)) for tid, txt in docs_raw]

        # 1. Typo query ("authntication" -> matches "Authentication")
        res_typo = bm25_plus_rank("authntication", docs)
        assert res_typo and res_typo[0][0] == 1

        # 2. Unspaced Thai substring query ("ระบบล็อกอิน")
        res_th = bm25_plus_rank("ระบบล็อกอิน", docs)
        assert res_th and res_th[0][0] == 1

        # 3. Thai compound query ("คู่มือการใช้งาน")
        res_doc = bm25_plus_rank("คู่มือการใช้งาน", docs)
        assert res_doc and res_doc[0][0] == 2

    def test_reciprocal_rank_fusion_combines_multiple_rankers(self):
        fused = reciprocal_rank_fusion([[10, 20, 30], [20, 40, 10]], k=60)
        ids = [doc_id for doc_id, _ in fused]
        # 10 and 20 appear in both lists so they must beat single-list items 30 & 40
        assert set(ids[:2]) == {10, 20}

    @pytest.mark.asyncio
    async def test_hybrid_search_engine_semantic_mode(self):
        engine = HybridSearchEngine()
        fake_rows = [
            {
                "task_id": 11, "task": "Fix OAuth2 Authentication bug", "deadline": "", "priority": 5,
                "status": "Pending", "tags": "backend", "description": "token refresh fails",
                "note": None, "owner_id": "u1", "guild_id": None, "project_id": None,
                "is_pinned": 0, "created_at": None, "updated_at": None, "completed_at": None,
                "token_weights": None, "doc_length": None,
            },
            {
                "task_id": 12, "task": "Buy groceries", "deadline": "", "priority": 1,
                "status": "Pending", "tags": "home", "description": "milk and bread",
                "note": None, "owner_id": "u1", "guild_id": None, "project_id": None,
                "is_pinned": 0, "created_at": None, "updated_at": None, "completed_at": None,
                "token_weights": None, "doc_length": None,
            },
        ]
        q = SearchQuery(text="authentcation refresh", filter=SearchFilter(owner_id="u1"), mode=SearchMode.SEMANTIC)
        with patch("search_recommendation.local_nlp.db.afetchall", new=AsyncMock(return_value=fake_rows)):
            page = await engine.search(q)
        assert page.total == 1
        assert page.items[0].task_id == 11


# ─────────────────────────────────────────────────────────────────────────────
# 3. Feature 11: Local Knowledge Base Passage Q&A (/doc ask)
# ─────────────────────────────────────────────────────────────────────────────

class TestKnowledgeBasePassageQA:
    def test_markdown_chunking_splits_by_headings_and_paragraphs(self):
        md = (
            "# Deployment Runbook\n\n"
            "Always run pytest before deploying.\n\n"
            "## Rollback Procedure\n"
            "Use git revert and restart systemd service to rollback production safely.\n\n"
            "## Database Backup\n"
            "Daily pg_dump runs at 03:00 UTC.\n"
        )
        chunks = doc_service.chunk_markdown_passages(md, doc_title="Ops")
        assert len(chunks) == 3
        assert chunks[1][0] == "Rollback Procedure"
        assert "pg_dump" in chunks[2][1]

    @pytest.mark.asyncio
    async def test_ask_documents_returns_top_ranked_passages_with_highlights(self):
        doc = ProjectDocument(
            doc_id=7,
            guild_id="g1",
            project_id=1,
            task_id=None,
            title="Production SOP",
            slug="production-sop",
            doc_type="sop",
            content_markdown=(
                "# Intro\nGeneral welcome text.\n\n"
                "## Rollback Steps\nTo rollback production quickly run `kubectl rollout undo` and notify SRE.\n\n"
                "## Billing\nInvoices are sent monthly.\n"
            ),
            author_id="u1",
        )
        with patch.object(doc_service, "list_or_search_documents", new=AsyncMock(return_value=[doc])):
            answers = await doc_service.ask_documents("g1", "u1", "how to rollback production", top_k=3)

        assert len(answers) >= 1
        assert answers[0]["heading"] == "Rollback Steps"
        assert answers[0]["slug"] == "production-sop"
        assert "**rollback**" in answers[0]["highlighted"].lower()


# ─────────────────────────────────────────────────────────────────────────────
# 4. Feature 12: MinHash + LSH & Atomic Duplicate Merge Wizard
# ─────────────────────────────────────────────────────────────────────────────

class TestMinHashLshAndAtomicMerge:
    def test_minhash_and_lsh_detect_near_duplicates(self):
        s1 = compute_minhash_signature("Fix authentication timeout on login page")
        s2 = compute_minhash_signature("Fix authentication timeout on login screen")
        s3 = compute_minhash_signature("Prepare Q4 marketing budget slides")

        assert minhash_jaccard(s1, s2) > 0.65
        assert minhash_jaccard(s1, s3) < 0.25

        cands = lsh_candidate_ids(s1, {10: s2, 20: s3}, bands=16, rows_per_band=4)
        assert 10 in cands
        assert 20 not in cands

    @pytest.mark.asyncio
    async def test_merge_duplicate_tasks_transfers_artifacts_and_enforces_auth(self):
        src = {"task_id": 42, "task": "Fix auth", "description": "Stack trace", "tags": "api, urgent", "estimated_hours": 2.0, "owner_id": "u1", "project_id": None, "guild_id": None, "is_deleted": False, "is_private": False}
        tgt = {"task_id": 15, "task": "Fix auth 500", "description": "Initial note", "tags": "backend", "estimated_hours": 3.0, "owner_id": "u1", "project_id": None, "guild_id": None, "is_deleted": False, "is_private": False}

        with (
            patch("heuristics.merge_service.db.afetchone", new=AsyncMock(side_effect=[src, tgt])),
            patch("heuristics.merge_service.db.aexecute", new=AsyncMock(side_effect=[
                "UPDATE 2", "UPDATE 3", "UPDATE 1", "UPDATE 1", "UPDATE 2",
                "INSERT 0 1", "DELETE 1", "INSERT 0 0", "DELETE 0", "INSERT 0 0", "DELETE 0",
                "UPDATE 1", "UPDATE 1",
            ])) as mock_exec,
            patch("heuristics.merge_service.db.alog_action", new=AsyncMock()),
        ):
            summary = await merge_duplicate_tasks(42, 15, "u1")

        assert summary.subtasks_moved == 2
        assert summary.checklists_moved == 3
        assert summary.comments_moved == 1
        assert summary.attachments_moved == 1
        assert summary.time_logs_moved == 2
        assert summary.assignees_merged == 1
        assert any("is_deleted=TRUE" in call.args[0] for call in mock_exec.call_args_list)

        # Unauthorized merge rejected
        other_src = dict(src, owner_id="u_other")
        with patch("heuristics.merge_service.db.afetchone", new=AsyncMock(side_effect=[other_src, tgt])):
            with pytest.raises(MergePermissionError):
                await merge_duplicate_tasks(42, 15, "u1")

        # Self-merge rejected
        with pytest.raises(MergeError):
            await merge_duplicate_tasks(15, 15, "u1")


# ─────────────────────────────────────────────────────────────────────────────
# 5. Feature 13: Deterministic Shorthand Quick-Parser (/quick)
# ─────────────────────────────────────────────────────────────────────────────

class TestQuickShorthandParser:
    def test_parses_all_shorthand_tokens_and_batch_limit(self):
        ref = datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)  # Thu 10:00 Asia/Bangkok
        raw = (
            "แก้ Auth 500 !p6 @tomorrow 17:00 #backend #api ~2h +sprint:S4 +epic:Core"
            " // อัปเดต Docs !p3 @fri ~30m"
        )
        items = parse_quick_batch(raw, tz_name="Asia/Bangkok", now=ref)
        assert len(items) == 2

        t1, t2 = items[0], items[1]
        assert t1.title == "แก้ Auth 500"
        assert t1.priority == 6
        assert t1.tags == ["backend", "api"]
        assert t1.estimated_hours == 2.0
        assert t1.sprint_ref == "S4"
        assert t1.epic_ref == "Core"
        assert t1.deadline is not None

        assert t2.title == "อัปเดต Docs"
        assert t2.priority == 3
        assert t2.estimated_hours == 0.5
        assert t2.deadline is not None

        # Enforces max 10 items per batch
        huge = " // ".join(f"Task {i} !p2" for i in range(15))
        assert len(parse_quick_batch(huge, tz_name="UTC", now=ref)) == 10


# ─────────────────────────────────────────────────────────────────────────────
# 6. Feature 14: Message Action-Item Extractor
# ─────────────────────────────────────────────────────────────────────────────

class TestMessageActionItemExtractor:
    def test_extracts_bullets_mentions_verbs_and_deadlines(self):
        ref = datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)
        msg = (
            "Meeting summary:\n"
            "- Fix payment webhook timeout <@123456789012345678> by tomorrow 17:00 urgent\n"
            "• ฝากอัปเดตคู่มือ API ภายใน ศุกร์\n"
            "Just chatting about lunch today.\n"
            "1. Review PR #442 before 2026-12-15\n"
        )
        items = extract_action_items(msg, tz_name="Asia/Bangkok", now=ref)
        assert len(items) == 3
        assert "123456789012345678" in items[0].assignee_ids
        assert items[0].priority == 6
        assert items[0].deadline is not None
        assert items[1].deadline is not None
        assert items[2].deadline is not None


# ─────────────────────────────────────────────────────────────────────────────
# 7. Feature 15: Multinomial Naive Bayes Tag & Category Auto-Suggester
# ─────────────────────────────────────────────────────────────────────────────

class TestNaiveBayesTagSuggester:
    def test_multinomial_nb_predicts_category_and_tags_accurately(self):
        cooc = [
            {"token": "docker", "target_value": "devops", "hit_count": 12},
            {"token": "nginx", "target_value": "devops", "hit_count": 9},
            {"token": "deploy", "target_value": "devops", "hit_count": 10},
            {"token": "figma", "target_value": "design", "hit_count": 11},
            {"token": "banner", "target_value": "design", "hit_count": 8},
        ]
        preds = predict_multinomial_nb(["docker", "deploy", "server"], cooc)
        assert preds and preds[0][0] == "devops"
        assert preds[0][1] > 0.70

        # Unseen unrelated tokens -> no blind suggestion
        assert predict_multinomial_nb(["zzzz_unseen"], cooc) == []

    @pytest.mark.asyncio
    async def test_suggest_taxonomy_resolves_category_and_excludes_existing_tags(self):
        cooc_rows = [
            {"token": "docker", "target_type": "category", "target_value": "5", "hit_count": 10},
            {"token": "docker", "target_type": "tag", "target_value": "devops", "hit_count": 10},
            {"token": "docker", "target_type": "tag", "target_value": "infra", "hit_count": 6},
        ]
        with (
            patch("heuristics.tag_suggester.db.afetchall", new=AsyncMock(return_value=cooc_rows)),
            patch("heuristics.tag_suggester.db.afetchone", new=AsyncMock(return_value={"category_id": 5, "name": "Infrastructure"})),
        ):
            sug = await suggest_taxonomy("u1", "Fix docker build", current_tags="infra")
        assert sug.category_id == 5
        assert sug.category_name == "Infrastructure"
        assert [t for t, _ in sug.suggested_tags] == ["devops"]


# ─────────────────────────────────────────────────────────────────────────────
# 8. Feature 16: MWU + Thompson Sampling/UCB1 Bandit + WSJF
# ─────────────────────────────────────────────────────────────────────────────

class TestAdaptiveRecommendationRebalancer:
    def test_mwu_preserves_simplex_sum_and_floor(self):
        base = WeightConfig.default()
        # High urgency & overdue task completed -> should boost urgency & overdue weights
        updated = mwu_update_weights(
            base,
            {"priority": 20.0, "urgency": 100.0, "overdue": 95.0, "age": 10.0, "assignment": 50.0, "status": 50.0},
            reward=1.0,
        )
        total = updated.priority + updated.urgency + updated.overdue + updated.age + updated.assignment + updated.status
        assert abs(total - 1.0) < 0.001
        assert updated.urgency > base.urgency
        assert all(
            getattr(updated, k) >= 0.03
            for k in ("priority", "urgency", "overdue", "age", "assignment", "status")
        )

    def test_bandit_and_wsjf_behavior(self):
        state = {}
        for _ in range(10):
            state = update_bandit_state(state, "wsjf", 1.0)
        for _ in range(10):
            state = update_bandit_state(state, "urgency", -0.5)
        arm, stats = select_bandit_arm(state, seed=42)
        wsjf_stat = next(a for a in stats if a.arm == "wsjf")
        urg_stat = next(a for a in stats if a.arm == "urgency")
        assert wsjf_stat.thompson_mean > urg_stat.thompson_mean

        # Shorter high-cost-of-delay task scores strictly higher on WSJF than huge task
        small_urgent = compute_wsjf_score(90.0, 95.0, 80.0, estimated_hours=1.0)
        huge_urgent = compute_wsjf_score(90.0, 95.0, 80.0, estimated_hours=40.0)
        assert small_urgent > huge_urgent

    @pytest.mark.asyncio
    async def test_cogs_register_all_pillar3_commands_and_context_menu(self):
        from discord.ext import commands
        from discord_native.bulk_cog import setup as setup_bulk
        from handlers.tasks_cog import setup as setup_tasks
        from knowledge_base.cog import setup as setup_kb
        from search_recommendation.cog import setup as setup_sr

        bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        await setup_sr(bot)
        await setup_kb(bot)
        await setup_bulk(bot)
        await setup_tasks(bot)

        cmd_map = {c.name: c for c in bot.tree.get_commands()}
        assert "quick" in cmd_map
        assert "Extract Action Items" in cmd_map
        assert "ask" in {c.name for c in cmd_map["doc"].commands}
        assert "merge" in {c.name for c in cmd_map["bulk"].commands}
        assert {c.name for c in cmd_map["recommend"].commands} == {"tasks", "rebalance"}

        # Execute /quick callback directly to verify timedelta/DB flow end-to-end
        tasks_cog = bot.get_cog("Tasks")
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=555, display_name="Tester")
        inter.guild_id = None
        inter.response = MagicMock(defer=AsyncMock())
        inter.followup = MagicMock(send=AsyncMock())
        with (
            patch("handlers.tasks_cog.get_user_lang", new=AsyncMock(return_value="th")),
            patch("handlers.tasks_cog.get_user_timezone", new=AsyncMock(return_value="Asia/Bangkok")),
            patch("handlers.tasks_cog.ensure_user", new=AsyncMock()),
            patch("handlers.tasks_cog.rate_limiter.check_task_creation", return_value=False),
            patch("handlers.tasks_cog.db.afetchone", new=AsyncMock(return_value={"task_id": 701})),
            patch("handlers.tasks_cog.db.alog_action", new=AsyncMock()),
            patch("heuristics.tag_suggester.record_task_taxonomy", new=AsyncMock()),
            patch("search_recommendation.local_nlp.upsert_task_tfidf_index", new=AsyncMock()),
        ):
            await tasks_cog.quick_add.callback(tasks_cog, inter, text="ทดสอบงานด่วน !p4 #dev ~1h", project_id=None)
            inter.followup.send.assert_awaited_once()
        await bot.close()
