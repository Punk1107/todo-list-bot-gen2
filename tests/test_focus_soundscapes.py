"""
tests/test_focus_soundscapes.py — Comprehensive verification for Gen 6.0 Pillar 5.

Covers:
  - Schema v54 & _KNOWN_TABLES registration
  - Feature 23: Pure Math 48kHz Stereo PCM Ring-Buffer Ambient Soundscapes (5 modes + live switch + binaural L!=R + clean shutdown)
  - Feature 24: Co-Working Pomodoro Lobby (+25% Co-op EXP Bonus & embed rendering)
  - Feature 25: Flow-State Auto-Extend (+15m buffer & max extension guard)
  - Feature 26: Adaptive Focus Profiles (4 presets + custom validation)
  - Feature 27 & Feature 106: Distraction classification, Shannon Entropy Fragmentation Index & Weekly Embed hook
  - Feature 28: Deep-Work Hour Milestones (10h, 50h, 100h, 500h) & Continuous Focus Streak state machine
"""
from __future__ import annotations

from array import array
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
import math
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from analytics.models import WeeklyMetrics
from analytics.service import build_weekly_snapshot_embed
from core.database import SCHEMA_VERSION, _KNOWN_TABLES
from focus.audio_synth import (
    FRAME_SIZE,
    VALID_AMBIENT_MODES,
    AmbientSoundscapeSource,
)
from focus.cog import _completed_work_seconds
from focus.service import (
    FOCUS_PRESETS,
    MAX_FLOW_EXTENSIONS,
    FocusLobbyState,
    classify_distraction_category,
    compute_fragmentation_entropy,
    compute_milestone_update,
    coop_exp_for_round,
    extend_focus_session,
    save_user_focus_profile,
)
from focus.views import build_ambient_embed, build_lobby_embed


# ── 1. Schema v54 Verification ───────────────────────────────────────────────

def test_schema_v54_tables_registered() -> None:
    assert SCHEMA_VERSION >= 54
    for tbl in (
        "focus_profiles",
        "focus_lobbies",
        "focus_lobby_members",
        "focus_distractions",
        "focus_guard_settings",
        "user_focus_milestones",
    ):
        assert tbl in _KNOWN_TABLES


# ── 2. Feature 23: Pure-Math 48kHz Stereo PCM Ring-Buffer DSP ────────────────

@pytest.mark.parametrize("mode", sorted(VALID_AMBIENT_MODES))
def test_ambient_soundscape_all_5_modes_produce_valid_20ms_stereo_pcm(mode: str) -> None:
    src = AmbientSoundscapeSource(mode=mode, volume=0.45, ring_capacity=6, seed=42)
    try:
        assert src.is_opus() is False
        frames = [src.read() for _ in range(8)]
        for frame in frames:
            assert len(frame) == FRAME_SIZE
        # Verify non-silence RMS and valid 16-bit PCM decoding
        samples = array("h")
        samples.frombytes(b"".join(frames))
        rms = math.sqrt(sum(s * s for s in samples) / len(samples))
        assert rms > 100.0, f"Mode {mode} produced near-silent RMS={rms}"

        # Binaural modes MUST emit distinct Left vs Right waveforms (200Hz vs 240Hz/210Hz)
        if mode.startswith("binaural_"):
            left = samples[0::2]
            right = samples[1::2]
            diff_energy = sum(abs(l - r) for l, r in zip(left, right)) / len(left)
            assert diff_energy > 500.0, f"Binaural {mode} L/R channels not distinct (diff={diff_energy})"
    finally:
        src.cleanup()
    assert not src._producer.is_alive()
    assert src.read() == b""


def test_ambient_live_mode_and_volume_switch() -> None:
    src = AmbientSoundscapeSource(mode="brown", volume=0.35, ring_capacity=6, seed=7)
    try:
        assert src.mode == "brown"
        src.set_mode("rain")
        assert src.mode == "rain"
        assert len(src.read()) == FRAME_SIZE

        new_vol = src.set_volume(1.5)  # clamped to 0.85
        assert new_vol == 0.85
        low_vol = src.set_volume(0.0)  # clamped to 0.05
        assert low_vol == 0.05
        assert len(src.read()) == FRAME_SIZE

        embed = build_ambient_embed("Deep-Work", src.mode, src.volume)
        assert "Raindrops" in (embed.description or "")
    finally:
        src.cleanup()


# ── 3. Feature 24: Co-Working Pomodoro Lobby (+25% Co-op EXP) ────────────────

def test_coop_exp_bonus_and_lobby_embed() -> None:
    assert coop_exp_for_round(1) == 20
    assert coop_exp_for_round(2) == 25
    assert coop_exp_for_round(5) == 25

    now = datetime.now(timezone.utc)
    lobby = FocusLobbyState(
        lobby_id=7,
        guild_id="100",
        channel_id="200",
        message_id="300",
        host_id="u1",
        topic="Sprint Ship Party",
        work_minutes=25,
        break_minutes=5,
        phase="work",
        current_round=1,
        phase_started_at=now,
        phase_ends_at=now + timedelta(minutes=25),
        members=("u1", "u2"),
    )
    emb = build_lobby_embed(lobby)
    assert "+25 EXP" in (emb.description or "")
    assert "+25% Co-op Bonus" in (emb.description or "")
    assert "<@u1>" in (emb.description or "") and "<@u2>" in (emb.description or "")


# ── 4. Feature 25: Flow-State Auto-Extend (+15m Buffer) ──────────────────────

@pytest.mark.asyncio
async def test_flow_state_auto_extend_and_max_cap() -> None:
    now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    fake_conn = MagicMock()
    fake_conn.fetchrow = AsyncMock(
        return_value={
            "session_id": 10,
            "user_id": "u1",
            "status": "active",
            "phase": "break",
            "extended_minutes": 0,
            "extension_count": 0,
            "task": "Refactor Auth",
        }
    )
    fake_conn.execute = AsyncMock()

    @asynccontextmanager
    async def _fake_tx():
        yield

    fake_conn.transaction = _fake_tx

    @asynccontextmanager
    async def _fake_acq():
        yield fake_conn

    with patch("focus.service.db.acquire", _fake_acq), patch("focus.service.db.query_cache.invalidate_table"):
        res = await extend_focus_session(10, "u1", extra_minutes=15, now=now)
        assert res.session_id == 10
        assert res.extra_minutes == 15
        assert res.extended_minutes == 15
        assert res.extension_count == 1
        assert res.new_ends_at == now + timedelta(minutes=15)

        # Reject once MAX_FLOW_EXTENSIONS reached
        fake_conn.fetchrow = AsyncMock(
            return_value={
                "session_id": 10,
                "user_id": "u1",
                "status": "active",
                "phase": "break",
                "extended_minutes": 60,
                "extension_count": MAX_FLOW_EXTENSIONS,
                "task": "Refactor Auth",
            }
        )
        with pytest.raises(ValueError, match="Maximum flow extensions"):
            await extend_focus_session(10, "u1", extra_minutes=15, now=now)


def test_completed_work_seconds_supports_custom_profile_durations() -> None:
    start = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
    end_50 = start + timedelta(minutes=50)
    assert _completed_work_seconds(start, end_50, start + timedelta(minutes=45)) == 2700
    assert _completed_work_seconds(start, end_50, end_50 + timedelta(minutes=10)) == 3000


# ── 5. Feature 26: Adaptive Focus Profiles ───────────────────────────────────

@pytest.mark.asyncio
async def test_adaptive_focus_profiles_presets_and_validation() -> None:
    assert FOCUS_PRESETS["classic"][:2] == (25, 5)
    assert FOCUS_PRESETS["deep_work"][:2] == (50, 10)
    assert FOCUS_PRESETS["ultradian"][:2] == (90, 20)
    assert FOCUS_PRESETS["micro_sprint"][:2] == (15, 3)

    with (
        patch("focus.service.db.fetchone", new=AsyncMock(return_value=None)),
        patch("focus.service.db.aexecute", new=AsyncMock()),
        patch("focus.service.db.query_cache.invalidate_table"),
    ):
        prof = await save_user_focus_profile("u1", preset="deep_work", daily_goal_minutes=50)
        assert prof.work_minutes == 50
        assert prof.break_minutes == 10
        assert prof.daily_goal_minutes == 50

        custom = await save_user_focus_profile("u1", preset="custom", work_minutes=45, break_minutes=7)
        assert custom.work_minutes == 45 and custom.break_minutes == 7

        with pytest.raises(ValueError):
            await save_user_focus_profile("u1", preset="custom", work_minutes=3, break_minutes=5)


# ── 6. Feature 27 & Feature 106: Distraction & Shannon Entropy Fragmentation ─

def test_distraction_classification_and_shannon_entropy_f106() -> None:
    assert classify_distraction_category("ประชุมด่วนกับลูกค้า") == "meeting"
    assert classify_distraction_category("สมาธิหลุด ไถมือถือ") == "lost_focus"
    assert classify_distraction_category("งานอื่นแทรก hotfix") == "urgent_task"

    # 0 distractions -> Laser Focused, H = 0
    r0 = compute_fragmentation_entropy({}, focus_hours=5.0)
    assert r0.entropy_bits == 0.0
    assert r0.normalized_entropy == 0.0
    assert r0.level == "Laser Focused"

    # Single category -> H = 0
    r1 = compute_fragmentation_entropy({"meeting": 4}, focus_hours=6.0)
    assert r1.entropy_bits == 0.0
    assert r1.top_category == "meeting"

    # Uniform 4 categories -> exact H = log2(4) = 2.0 bits, H_norm = 1.0
    r4 = compute_fragmentation_entropy(
        {"meeting": 2, "lost_focus": 2, "urgent_task": 2, "notification": 2},
        focus_hours=3.0,
    )
    assert abs(r4.entropy_bits - 2.0) < 1e-6
    assert abs(r4.normalized_entropy - 1.0) < 1e-6
    assert r4.level == "High Fragmentation"

    # Weekly snapshot embed surfaces F106 field when distractions > 0
    wm = WeeklyMetrics(
        user_id="u1",
        start_date="2026-12-03",
        end_date="2026-12-10",
        total_tasks=10,
        completed_count=8,
        completed_on_time_count=7,
        completed_overdue_count=1,
        pending_count=2,
        cancelled_count=0,
        on_time_rate_percent=87.5,
        completion_rate_percent=80.0,
        productivity_score=84,
        daily_completions=[1, 1, 2, 1, 1, 1, 1],
        priority_breakdown={5: 4},
        top_categories=[],
        distraction_count_7d=6,
        fragmentation_entropy=0.82,
        fragmentation_level="High Fragmentation",
        top_distraction_category="meeting",
    )
    emb = build_weekly_snapshot_embed(wm, lang="en")
    field_names = [f.name for f in emb.fields]
    assert any("Fragmentation" in n for n in field_names)


# ── 7. Feature 28: Deep-Work Hour Milestones & Continuous Focus Streak ───────

def test_deep_work_milestones_and_focus_streak_progression() -> None:
    d1 = date(2026, 12, 1)
    d2 = date(2026, 12, 2)
    d5 = date(2026, 12, 5)  # gap of 3 days -> streak resets

    # Day 1: 15m (below 25m daily goal -> streak still 0)
    tot, st, best, today_s, last_d, badges, newly = compute_milestone_update(
        prev_total_seconds=0,
        prev_streak_days=0,
        prev_longest_streak=0,
        prev_today_seconds=0,
        prev_last_date=None,
        prev_badges=[],
        added_seconds=15 * 60,
        local_today=d1,
        daily_goal_minutes=25,
    )
    assert st == 0 and today_s == 900 and badges == []

    # Day 1: +15m more (30m >= 25m -> streak becomes 1)
    tot, st, best, today_s, last_d, badges, newly = compute_milestone_update(
        prev_total_seconds=tot,
        prev_streak_days=st,
        prev_longest_streak=best,
        prev_today_seconds=today_s,
        prev_last_date=last_d,
        prev_badges=badges,
        added_seconds=15 * 60,
        local_today=d1,
        daily_goal_minutes=25,
    )
    assert st == 1 and best == 1

    # Day 2 consecutive: +10h -> streak becomes 2 AND unlocks 10h badge!
    tot, st, best, today_s, last_d, badges, newly = compute_milestone_update(
        prev_total_seconds=tot,
        prev_streak_days=st,
        prev_longest_streak=best,
        prev_today_seconds=today_s,
        prev_last_date=last_d,
        prev_badges=badges,
        added_seconds=10 * 3600,
        local_today=d2,
        daily_goal_minutes=25,
    )
    assert st == 2 and best == 2
    assert "10h" in badges and newly == ["10h"]

    # Day 5 (gap > 1 day): +500h -> streak resets to 1 (best stays 2), unlocks 50h, 100h, 500h!
    tot, st, best, today_s, last_d, badges, newly = compute_milestone_update(
        prev_total_seconds=tot,
        prev_streak_days=st,
        prev_longest_streak=best,
        prev_today_seconds=today_s,
        prev_last_date=last_d,
        prev_badges=badges,
        added_seconds=500 * 3600,
        local_today=d5,
        daily_goal_minutes=25,
    )
    assert st == 1 and best == 2
    assert set(badges) == {"10h", "50h", "100h", "500h"}
    assert newly == ["50h", "100h", "500h"]
