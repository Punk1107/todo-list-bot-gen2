"""
tests/test_gamification_v3.py — Comprehensive verification suite for Gen 6.0 Pillar 7.

Covers:
  - Schema v56 & 12 new _KNOWN_TABLES
  - Feature 114a: Logistic Sigmoid Anti-Inflation Curve
  - Feature 123:  Shapley Value Cooperative Allocator (Efficiency, Symmetry, Monotonicity)
  - Feature 113:  Wilson Score Lower Bound
  - Feature 114b: Mark Glickman Glicko-2 Rating System
  - Feature 36:   Turn-Based Guild Boss Raids (Phases 1-3, 2x Crits, Paladin bonus, Pillow Battle Card PNG)
  - Feature 38:   RPG Talent Skill Tree Multipliers & Point Budget
  - Feature 39:   Deterministic Procedural Daily Bounties
  - Feature 42:   Pillow RPG Character & 6-Axis Radar Stats Card PNG
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from PIL import Image

from core.database import SCHEMA_VERSION, _KNOWN_TABLES
from gamification.card_renderer import render_rpg_character_card
from gamification.economy import TalentAllocation, select_daily_bounty_templates
from gamification.math_engines import (
    Glicko2Rating,
    anti_inflation_multiplier,
    apply_anti_inflation_coins,
    compute_shapley_shares,
    update_glicko2_single_match,
    wilson_lower_bound,
)
from quests.boss_renderer import render_boss_battle_card
from quests.boss_service import (
    BossHitLog,
    GuildBossState,
    compute_boss_attack_damage,
)


# ── 1. Schema v56 Verification ───────────────────────────────────────────────

def test_schema_v56_tables_registered() -> None:
    assert SCHEMA_VERSION >= 56
    for tbl in (
        "guild_boss_raids",
        "guild_boss_damage_log",
        "guild_shop_items",
        "user_shop_purchases",
        "coin_transactions",
        "user_rpg_talents",
        "user_bounty_claims",
        "guild_league_seasons",
        "guild_league_entries",
        "guild_trophy_roles",
        "productivity_duels",
        "duel_ratings",
    ):
        assert tbl in _KNOWN_TABLES


# ── 2. Mathematical Engines (F114, F123, F113) ───────────────────────────────

def test_logistic_sigmoid_anti_inflation_curve() -> None:
    m0 = anti_inflation_multiplier(0)
    m_mid = anti_inflation_multiplier(250)
    m_high = anti_inflation_multiplier(1000)

    assert m0 > 0.95
    assert abs(m_mid - 0.60) < 0.02  # midpoint = 0.20 + 0.80/2 = 0.60
    assert 0.20 <= m_high <= 0.21
    assert m0 > m_mid > m_high

    c_low, _ = apply_anti_inflation_coins(100, earned_today=0)
    c_high, _ = apply_anti_inflation_coins(100, earned_today=1000)
    assert c_low > c_high >= 20


def test_shapley_value_efficiency_symmetry_and_monotonicity() -> None:
    # Exact enumeration (n=3)
    shares = compute_shapley_shares({"alice": 100.0, "bob": 100.0, "carol": 300.0}, total_pool=500.0)
    assert abs(sum(shares.values()) - 500.0) < 1e-6  # Efficiency
    assert shares["alice"] == shares["bob"]         # Symmetry
    assert shares["carol"] > shares["alice"]        # Monotonicity

    # Larger coalition (n=10 -> deterministic MC branch) still satisfies Efficiency
    big = {f"u{i}": float(i + 1) * 10.0 for i in range(10)}
    big_shares = compute_shapley_shares(big, total_pool=1000.0)
    assert abs(sum(big_shares.values()) - 1000.0) < 1e-6
    assert big_shares["u9"] > big_shares["u0"]


def test_wilson_score_lower_bound_fairness() -> None:
    assert wilson_lower_bound(0, 0) == 0.0
    w_small = wilson_lower_bound(1, 1)
    w_proven = wilson_lower_bound(20, 20)
    assert 0.0 < w_small < w_proven < 1.0
    assert w_proven > 0.80


def test_glicko2_rating_updates() -> None:
    p1 = Glicko2Rating(rating=1500.0, rd=200.0, volatility=0.06)
    p2 = Glicko2Rating(rating=1500.0, rd=200.0, volatility=0.06)

    p1_win = update_glicko2_single_match(p1, p2, 1.0)
    p2_loss = update_glicko2_single_match(p2, p1, 0.0)
    assert p1_win.rating > 1500.0
    assert p2_loss.rating < 1500.0
    assert p1_win.rd < p1.rd  # uncertainty shrinks after match

    # Drawing against a stronger opponent increases rating
    strong = Glicko2Rating(rating=1800.0, rd=80.0, volatility=0.06)
    p1_draw_strong = update_glicko2_single_match(p1, strong, 0.5)
    assert p1_draw_strong.rating > 1500.0


# ── 3. Feature 36: Turn-Based Guild Boss Raids & Battle Card PNG ─────────────

def test_boss_phases_crit_math_and_battle_card_png() -> None:
    # Normal hit (P2, no matching tag): 25 + 15*2 = 55
    dmg_norm, crit_norm = compute_boss_attack_damage(2, "docs", ("backend", "urgent"))
    assert dmg_norm == 55 and crit_norm is False

    # Critical hit via Weakness Tag (2x): 55 * 2 = 110
    dmg_tag, crit_tag = compute_boss_attack_damage(2, "backend,api", ("backend", "urgent"))
    assert dmg_tag == 110 and crit_tag is True

    # Critical hit via P6 + Guild Paladin Lv.5 (+40%): (25 + 90) * 2 * 1.4 = 322
    dmg_pal, crit_pal = compute_boss_attack_damage(6, "", (), paladin_level=5)
    assert dmg_pal == 322 and crit_pal is True

    now = datetime.now(timezone.utc)
    boss = GuildBossState(
        boss_id=1,
        guild_id="g1",
        name="Procrastination Dragon",
        archetype="dragon",
        max_hp=3000,
        current_hp=900,  # 30% -> Phase 3 Desperation
        weakness_tags=("backend", "urgent"),
        reward_coins=600,
        reward_exp=600,
        status="active",
        ends_at=now + timedelta(days=5),
        top_raiders=(("100001", 1400, 5), ("100002", 700, 2)),
        recent_hits=(BossHitLog("100001", 230, True, "Fixed P6 API outage", now),),
    )
    assert boss.phase == 3
    buf = render_boss_battle_card(boss)
    assert buf.getvalue()[:8] == b"\x89PNG\r\n\x1a\n"
    assert Image.open(buf).size == (920, 560)


# ── 4. Features 38, 39, 42: Talents, Procedural Bounties & RPG Card PNG ──────

def test_talent_tree_budget_and_procedural_bounties() -> None:
    tal = TalentAllocation(user_id="u1", rpg_level=8, sprinter=3, deep_monk=2, guild_paladin=0, knowledge_sage=1)
    assert tal.total_points == 7
    assert tal.spent_points == 6
    assert tal.available_points == 1
    assert tal.multiplier_for("sprinter") == 1.18
    assert tal.multiplier_for("deep_monk") == 1.16

    # Deterministic daily bounties: same user+date -> identical 3 bounties
    d1 = date(2026, 12, 10)
    b_a = select_daily_bounty_templates("u1", d1)
    b_b = select_daily_bounty_templates("u1", d1)
    assert len(b_a) == 3
    assert [x["key"] for x in b_a] == [x["key"] for x in b_b]
    assert len({x["key"] for x in b_a}) == 3


def test_render_rpg_6axis_character_card_png() -> None:
    buf = render_rpg_character_card(
        username="Sleepless",
        title="Sprint Paladin",
        level=24,
        total_exp=12450,
        current_level_exp=420,
        next_level_exp=1175,
        progress_pct=35.7,
        focus_coins=890,
        streak_days=19,
        duel_rating=1642.5,
        stats_6axis={"Speed": 82, "Focus": 90, "Consistency": 76, "Teamwork": 68, "Quality": 88, "Boss": 74},
        talents={"sprinter": 4, "deep_monk": 5, "guild_paladin": 3, "knowledge_sage": 2},
        badges=("100h", "p7_slayer", "Guild Raid Hero"),
    )
    assert buf.getvalue()[:8] == b"\x89PNG\r\n\x1a\n"
    assert Image.open(buf).size == (920, 560)
