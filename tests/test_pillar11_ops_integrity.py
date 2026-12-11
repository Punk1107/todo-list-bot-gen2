"""
tests/test_pillar11_ops_integrity.py — Comprehensive tests for Gen 6.0 Pillar 11:
Cryptographic Audit Integrity, Feature Flags & Operations (Features 63–67).
"""
from __future__ import annotations

from datetime import datetime, timezone
import io
import json
from unittest.mock import AsyncMock, patch
import zipfile

import pytest

from core import feature_flags
from core.database import QueryCache
from history_reporting import backup as backup_mod
from monitoring.audit_ledger import (
    GENESIS_HASH,
    compute_audit_entry_hash,
    verify_hash_chain,
)
from monitoring.profiler import AIMDController, CountMinSketch, LiveQueryProfiler
from recovery import janitor


# ── Feature 63: SHA-256 Hash-Chained Audit Ledger ─────────────────────────────

class TestFeature63AuditHashChain:
    def _make_chain(self, count: int = 4) -> list[dict]:
        rows: list[dict] = []
        prev = GENESIS_HASH
        for i in range(1, count + 1):
            ts = datetime(2026, 12, 10, 10, i, 0, tzinfo=timezone.utc)
            h = compute_audit_entry_hash(
                prev_hash=prev,
                target_id=str(i * 10),
                actor_id="u1",
                action="task_completed",
                timestamp=ts,
                detail=f"entry-{i}",
            )
            rows.append(
                {
                    "log_id": i,
                    "user_id": "u1",
                    "action": "task_completed",
                    "target_id": str(i * 10),
                    "detail": f"entry-{i}",
                    "created_at": ts,
                    "prev_hash": prev,
                    "entry_hash": h,
                }
            )
            prev = h
        return rows

    def test_valid_chain_passes_and_counts_legacy_rows(self):
        legacy = [{"log_id": 0, "user_id": "u0", "action": "old", "target_id": None, "detail": None, "created_at": None, "prev_hash": None, "entry_hash": None}]
        chain = self._make_chain(4)
        report = verify_hash_chain(legacy + chain)
        assert report.valid is True
        assert report.total_checked == 4
        assert report.legacy_unchained == 1
        assert report.head_hash == chain[-1]["entry_hash"]
        assert report.broken_links == []

    def test_tampered_detail_is_detected(self):
        chain = self._make_chain(4)
        chain[2]["detail"] = "TAMPERED!"
        report = verify_hash_chain(chain)
        assert report.valid is False
        assert any(b["log_id"] == 3 and b["reason"] == "hash_mismatch" for b in report.broken_links)

    def test_deleted_middle_row_breaks_prev_hash_link(self):
        chain = self._make_chain(4)
        del chain[1]  # Delete log_id=2
        report = verify_hash_chain(chain)
        assert report.valid is False
        assert any(b["log_id"] == 3 and b["reason"] == "broken_prev_link" for b in report.broken_links)


# ── Feature 64: Full .zip Backup Bundle Dry-Run & Restore ─────────────────────

class TestFeature64BackupBundleRestore:
    def _build_zip(self, payload: dict) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("tasks.json", json.dumps(payload).encode("utf-8"))
        return buf.getvalue()

    def test_parse_zip_rejects_path_traversal_and_missing_manifest(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("../evil.txt", b"boom")
        with pytest.raises(backup_mod.BundleRestoreError):
            backup_mod.parse_backup_bundle_zip(buf.getvalue())

        buf2 = io.BytesIO()
        with zipfile.ZipFile(buf2, "w") as zf:
            zf.writestr("README.txt", b"no tasks.json")
        with pytest.raises(backup_mod.BundleRestoreError):
            backup_mod.parse_backup_bundle_zip(buf2.getvalue())

    @pytest.mark.asyncio
    async def test_dry_run_and_idempotent_restore(self):
        payload = {
            "scope": "server",
            "categories": [
                {"category_id": 1, "name": "ExistingCat", "color": "#111111", "emoji": "📌"},
                {"category_id": 2, "name": "BrandNewCat", "color": "#222222", "emoji": "🚀"},
            ],
            "tasks": [
                {
                    "task_id": 10,
                    "task": "Already Exists",
                    "deadline": "2026-12-20T09:00:00+00:00",
                    "priority": 4,
                    "status": "Pending",
                    "category_id": 1,
                    "checklists": [],
                },
                {
                    "task_id": 11,
                    "task": "New Restored Task",
                    "deadline": "2026-12-25T09:00:00+00:00",
                    "priority": 6,
                    "status": "Pending",
                    "category_id": 2,
                    "checklists": [{"title": "Step A", "is_done": False}, {"title": "Step B", "is_done": True}],
                },
            ],
            "wiki_docs": [
                {"title": "Deploy Guide", "slug": "deploy-guide", "doc_type": "sop", "content_markdown": "# Deploy"},
            ],
        }
        parsed = backup_mod.parse_backup_bundle_zip(self._build_zip(payload))

        existing_tasks = [{"task": "Already Exists", "deadline": "2026-12-20T09:00:00+00:00"}]
        existing_cats = [{"category_id": 50, "lname": "existingcat"}]
        existing_docs = []

        # Dry-run writes nothing
        with (
            patch.object(backup_mod.db, "afetchall", AsyncMock(side_effect=[existing_tasks, existing_cats, existing_docs])),
            patch.object(backup_mod.db, "afetchone", AsyncMock()) as fo_mock,
            patch.object(backup_mod.db, "aexecute", AsyncMock()) as ex_mock,
        ):
            dry = await backup_mod.restore_backup_bundle(parsed, "u1", guild_id="g1", dry_run=True)

        assert dry.dry_run is True
        assert dry.tasks_new == 1 and dry.tasks_duplicate == 1
        assert dry.checklists_new == 2
        assert dry.categories_new == 1 and dry.categories_duplicate == 1
        assert dry.docs_new == 1 and dry.docs_duplicate == 0
        fo_mock.assert_not_awaited()
        ex_mock.assert_not_awaited()

        # Live restore remaps category & inserts new task + 2 checklists + 1 doc
        with (
            patch("utils.helpers.ensure_user", AsyncMock()),
            patch.object(backup_mod.db, "afetchall", AsyncMock(side_effect=[existing_tasks, existing_cats, existing_docs])),
            patch.object(backup_mod.db, "afetchone", AsyncMock(side_effect=[{"category_id": 51}, {"task_id": 901}])),
            patch.object(backup_mod.db, "aexecutemany", AsyncMock()) as em_mock,
            patch.object(backup_mod.db, "aexecute", AsyncMock()) as ex_mock2,
            patch.object(backup_mod.db, "alog_action", AsyncMock()),
        ):
            live = await backup_mod.restore_backup_bundle(parsed, "u1", guild_id="g1", dry_run=False)

        assert live.dry_run is False
        assert live.tasks_new == 1
        assert live.checklists_new == 2
        em_mock.assert_awaited_once()
        ex_mock2.assert_awaited_once()


# ── Feature 65: Archive Time-Travel Search & One-Click Unarchive ──────────────

class TestFeature65ArchiveTimeTravel:
    @pytest.mark.asyncio
    async def test_search_and_unarchive_preserves_custom_fields(self):
        archived_row = {
            "task_id": 300,
            "task": "Legacy OAuth Migration",
            "status": "Completed",
            "priority": 6,
            "owner_id": "u1",
            "project_id": 2,
            "guild_id": "g1",
            "tags": "auth,backend",
            "description": "Migrated tokens",
            "deadline": None,
            "recurring": None,
            "is_pinned": 0,
            "is_private": False,
            "custom_fields": {"env": "prod", "ticket": "SEC-42"},
            "archived_at": datetime(2026, 8, 1, tzinfo=timezone.utc),
            "archived_metadata": {"hours_spent": 4.5, "checklists": {"total": 3, "done": 3}},
        }

        with patch.object(janitor.db, "afetchall", AsyncMock(return_value=[archived_row])):
            found = await janitor.search_archived_tasks("u1", guild_id="g1", query="OAuth")

        assert len(found) == 1
        assert found[0]["custom_fields"]["ticket"] == "SEC-42"
        assert found[0]["archived_metadata"]["hours_spent"] == 4.5

        with (
            patch.object(janitor.db, "afetchone", AsyncMock(side_effect=[archived_row, {"task_id": 300}])),
            patch.object(janitor.db, "aexecute", AsyncMock()) as del_mock,
            patch.object(janitor.db, "alog_action", AsyncMock()),
        ):
            ok, msg_key, restored_id = await janitor.unarchive_task(300, "u1", guild_id="g1")

        assert ok is True
        assert msg_key == "archive_unarchived_ok"
        assert restored_id == 300
        del_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unarchive_denies_unauthorized_user_on_private_task(self):
        priv_row = {
            "task_id": 301,
            "task": "Secret Personal Note",
            "owner_id": "owner-1",
            "project_id": None,
            "guild_id": "g1",
            "priority": 5,
            "deadline": None,
            "tags": None,
            "description": None,
            "recurring": None,
            "is_pinned": 0,
            "is_private": True,
            "custom_fields": {},
        }
        with patch.object(janitor.db, "afetchone", AsyncMock(return_value=priv_row)):
            ok, msg_key, restored_id = await janitor.unarchive_task(301, "intruder", guild_id="g1", is_guild_admin=True)

        assert ok is False
        assert msg_key == "permission_denied"
        assert restored_id is None


# ── Feature 66: Per-Guild Modular Feature Flags ───────────────────────────────

class TestFeature66ModularFeatureFlags:
    @pytest.mark.asyncio
    async def test_toggle_module_blocks_module_commands_but_never_core_commands(self):
        feature_flags.clear_all_flags_cache()
        assert feature_flags.resolve_module_for_command("admin") is None
        assert feature_flags.resolve_module_for_command("add") is None
        assert feature_flags.resolve_module_for_command("duel") == "gamification"
        assert feature_flags.resolve_module_for_command("sprint") == "agile"

        with (
            patch.object(feature_flags.db, "aexecute", AsyncMock()),
            patch.object(feature_flags.db, "alog_action", AsyncMock()),
            patch.object(
                feature_flags.db,
                "afetchall",
                AsyncMock(return_value=[{"module_key": "gamification", "is_enabled": False}]),
            ),
        ):
            flags = await feature_flags.set_guild_module_flag("g-corp", "gamification", False, "admin-1")
            assert flags["gamification"] is False
            assert flags["agile"] is True

            allowed_duel, mod = await feature_flags.is_command_enabled_for_guild("g-corp", "duel")
            assert allowed_duel is False and mod == "gamification"

            allowed_core, mod_core = await feature_flags.is_command_enabled_for_guild("g-corp", "add")
            assert allowed_core is True and mod_core is None

            allowed_dm, _ = await feature_flags.is_command_enabled_for_guild(None, "duel")
            assert allowed_dm is True


# ── Feature 67: Live Query Profiler, Count-Min Sketch, AIMD & Cache Telemetry ─

class TestFeature67LiveQueryProfiler:
    def test_count_min_sketch_tracks_heavy_hitters(self):
        cms = CountMinSketch(width=128, depth=4)
        for _ in range(50):
            cms.add("task")
        for _ in range(15):
            cms.add("search")
        for _ in range(3):
            cms.add("portal")
        assert cms.estimate("task") >= 50
        assert cms.estimate("search") >= 15
        top = cms.heavy_hitters(top_k=2)
        assert top[0][0] == "task"
        assert top[1][0] == "search"

    def test_aimd_controller_additive_increase_and_multiplicative_decrease(self):
        aimd = AIMDController(initial_cwnd=32.0, min_cwnd=4.0, max_cwnd=128.0, mult_beta=0.5, target_p95_ms=200.0)
        w1 = aimd.observe(40.0, error=False)
        assert w1 > 32.0
        w2 = aimd.observe(450.0, error=False)  # Congestion -> multiplicative drop
        assert w2 == pytest.approx(round(w1 * 0.5, 2))
        w3 = aimd.observe(20.0, error=True)    # Error -> another multiplicative drop
        assert w3 < w2

    def test_live_query_profiler_and_per_table_query_cache_telemetry(self):
        prof = LiveQueryProfiler()
        for ms in [10, 15, 20, 25, 30, 35, 40, 45, 50, 120, 280]:
            prof.record_command("task", float(ms), success=True)
        prof.record_command("search", 350.0, success=False)

        snap = prof.snapshot(top_n=5)
        assert snap["global"]["count"] == 12
        assert snap["global"]["errors"] == 1
        assert snap["global"]["p50_ms"] <= snap["global"]["p95_ms"] <= snap["global"]["p99_ms"]
        assert snap["heavy_hitters"][0][0] == "task"

        qc = QueryCache(ttl=60.0, max_size=64)
        assert qc.get("SELECT * FROM tasks WHERE owner_id=$1", ("u1",)) is not None  # miss sentinel
        qc.set("SELECT * FROM tasks WHERE owner_id=$1", ("u1",), [{"task_id": 1}])
        assert qc.get("SELECT * FROM tasks WHERE owner_id=$1", ("u1",)) == [{"task_id": 1}]
        tstats = qc.table_stats()
        assert len(tstats) == 1
        assert tstats[0]["table"] == "tasks"
        assert tstats[0]["hits"] == 1
        assert tstats[0]["misses"] == 1
        assert tstats[0]["hit_rate_pct"] == 50.0
