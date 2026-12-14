"""
gamification/economy.py — Core Services for Gen 6.0 Pillar 7 (Gamification 3.0).

Implements:
  - Feature 37: Focus Coins Economy (Sigmoid Anti-Inflation F114) & Guild Reward Store
  - Feature 38: Productivity RPG Talent Skill Tree (4 Branches + Multipliers)
  - Feature 39: Procedural Daily & Weekly Bounty Board (Deterministic Seeded Quests)
  - Feature 40: Seasonal Guild Leagues & Soft-Reset Divisions (Wilson Score F113)
  - Feature 41: Guild Trophy Discord Role Auto-Sync
  - Feature 43: Opt-In Productivity Duels & Glicko-2 Ratings (F114)
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging
import random
from typing import Any, Optional

import discord

from core.database import db
from gamification import rpg
from gamification.math_engines import (
    Glicko2Rating,
    apply_anti_inflation_coins,
    update_glicko2_single_match,
    wilson_lower_bound,
)

log = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

TALENT_BRANCHES: dict[str, tuple[str, str, float, str]] = {
    "sprinter": ("⚡", "Sprinter", 0.06, "+6%/lvl EXP & Coins on task clears"),
    "deep_monk": ("🧘", "Deep Monk", 0.08, "+8%/lvl EXP & Coins on Focus sessions"),
    "guild_paladin": ("🛡️", "Guild Paladin", 0.08, "+8%/lvl Boss Damage & Co-op/Kudos"),
    "knowledge_sage": ("📚", "Knowledge Sage", 0.07, "+7%/lvl Wiki, Checklists & Bounties"),
}

DIVISIONS: tuple[str, ...] = ("Bronze", "Silver", "Gold", "Platinum", "Mythic")
DIVISION_EMOJI: dict[str, str] = {
    "Bronze": "🥉",
    "Silver": "🥈",
    "Gold": "🥇",
    "Platinum": "💎",
    "Mythic": "👑",
}

BUILTIN_SHOP_ITEMS: tuple[dict[str, Any], ...] = (
    {
        "item_id": -1,
        "name": "🧊 Streak Freeze Token",
        "description": "Adds +1 Streak Freeze Token (max 3) to protect your daily streak.",
        "price": 120,
        "item_kind": "streak_freeze",
    },
    {
        "item_id": -2,
        "name": "🏷️ Custom RPG Title Pass",
        "description": "Equip your own custom RPG Title displayed on your RPG Card!",
        "price": 250,
        "item_kind": "custom_title",
    },
)

BOUNTY_POOL: tuple[dict[str, Any], ...] = (
    {"key": "clear_2_tasks", "title": "Complete 2 tasks today", "target": 2, "exp": 45, "coins": 35, "metric": "tasks_today"},
    {"key": "clear_high_prio", "title": "Complete 1 High-Priority (P5-P7) task", "target": 1, "exp": 60, "coins": 50, "metric": "high_prio_today"},
    {"key": "clear_stale_task", "title": "Clear 1 stale task (older than 7 days)", "target": 1, "exp": 75, "coins": 65, "metric": "stale_cleared_today"},
    {"key": "focus_25m", "title": "Complete 25+ minutes of Focus today", "target": 25, "exp": 50, "coins": 45, "metric": "focus_mins_today"},
    {"key": "send_kudos", "title": "Send Peer Kudos to a teammate", "target": 1, "exp": 40, "coins": 35, "metric": "kudos_sent_today"},
    {"key": "habit_checkin", "title": "Check in 2 Micro-Habits today", "target": 2, "exp": 45, "coins": 40, "metric": "habits_today"},
)


# ── Dataclasses ───────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class TalentAllocation:
    user_id: str
    rpg_level: int
    sprinter: int = 0
    deep_monk: int = 0
    guild_paladin: int = 0
    knowledge_sage: int = 0

    @property
    def spent_points(self) -> int:
        return self.sprinter + self.deep_monk + self.guild_paladin + self.knowledge_sage

    @property
    def total_points(self) -> int:
        return max(0, self.rpg_level - 1)

    @property
    def available_points(self) -> int:
        return max(0, self.total_points - self.spent_points)

    def multiplier_for(self, branch: str) -> float:
        meta = TALENT_BRANCHES.get(branch)
        if not meta:
            return 1.0
        lvl = int(getattr(self, branch, 0))
        return round(1.0 + lvl * meta[2], 4)


@dataclass(frozen=True)
class BountyItem:
    bounty_key: str
    period_key: str
    title: str
    current: int
    target: int
    exp_reward: int
    coin_reward: int
    claimed: bool
    is_weekly: bool = False

    @property
    def is_complete(self) -> bool:
        return self.current >= self.target


# ── Feature 38: RPG Talent Skill Tree ─────────────────────────────────────────

async def get_user_talents(user_id: str) -> TalentAllocation:
    uid = str(user_id)
    u_row = await db.fetchone("SELECT COALESCE(rpg_level, 1) AS lvl FROM users WHERE user_id = $1", (uid,))
    t_row = await db.fetchone("SELECT * FROM user_rpg_talents WHERE user_id = $1", (uid,))
    lvl = int((u_row or {}).get("lvl") or 1)
    if not t_row:
        return TalentAllocation(user_id=uid, rpg_level=lvl)
    return TalentAllocation(
        user_id=uid,
        rpg_level=lvl,
        sprinter=int(t_row.get("sprinter") or 0),
        deep_monk=int(t_row.get("deep_monk") or 0),
        guild_paladin=int(t_row.get("guild_paladin") or 0),
        knowledge_sage=int(t_row.get("knowledge_sage") or 0),
    )


async def upgrade_talent(user_id: str, branch: str) -> TalentAllocation:
    b = str(branch).lower().strip()
    if b not in TALENT_BRANCHES:
        raise ValueError(f"Unknown talent branch: {branch!r}")
    uid = str(user_id)

    # Atomic transaction path with row-level FOR UPDATE locks when pool is live
    if getattr(db, "_pool", None) is not None:
        async with db.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO user_rpg_talents (user_id) VALUES ($1) ON CONFLICT DO NOTHING",
                    uid,
                )
                u_row = await conn.fetchrow(
                    "SELECT COALESCE(rpg_level, 1) AS lvl FROM users WHERE user_id = $1 FOR UPDATE",
                    uid,
                )
                t_row = await conn.fetchrow(
                    "SELECT sprinter, deep_monk, guild_paladin, knowledge_sage FROM user_rpg_talents WHERE user_id = $1 FOR UPDATE",
                    uid,
                )
                lvl = int(u_row["lvl"] if u_row else 1)
                t_dict = dict(t_row) if t_row else {}
                spent = (
                    int(t_dict.get("sprinter") or 0)
                    + int(t_dict.get("deep_monk") or 0)
                    + int(t_dict.get("guild_paladin") or 0)
                    + int(t_dict.get("knowledge_sage") or 0)
                )
                if spent >= max(0, lvl - 1):
                    raise ValueError("No unspent Talent Points available. Level up your RPG rank to earn more!")
                cur_lvl = int(t_dict.get(b) or 0)
                if cur_lvl >= 5:
                    raise ValueError(f"{TALENT_BRANCHES[b][1]} is already at maximum rank (5/5)!")
                # Safe allowlisted column name (validated against TALENT_BRANCHES)
                await conn.execute(
                    f"UPDATE user_rpg_talents SET {b} = {b} + 1, updated_at = NOW() WHERE user_id = $1",
                    uid,
                )
        db.query_cache.invalidate_table("user_rpg_talents")
        return await get_user_talents(uid)

    # Fallback path for unit tests mocking db.fetchone / db.aexecute without a live pool
    cur = await get_user_talents(uid)
    if cur.available_points <= 0:
        raise ValueError("No unspent Talent Points available. Level up your RPG rank to earn more!")
    cur_lvl = int(getattr(cur, b))
    if cur_lvl >= 5:
        raise ValueError(f"{TALENT_BRANCHES[b][1]} is already at maximum rank (5/5)!")

    # Safe allowlisted column name (validated against TALENT_BRANCHES)
    await db.aexecute(
        f"""
        INSERT INTO user_rpg_talents (user_id, {b}, updated_at)
        VALUES ($1, 1, NOW())
        ON CONFLICT (user_id) DO UPDATE SET
            {b} = LEAST(5, user_rpg_talents.{b} + 1),
            updated_at = NOW()
        """,
        (uid,),
    )
    db.query_cache.invalidate_table("user_rpg_talents")
    return await get_user_talents(uid)


# ── Feature 37: Focus Coins Economy & Guild Reward Store ──────────────────────

async def award_focus_coins(
    user_id: str,
    base_coins: int,
    reason: str = "",
    *,
    talent_branch: Optional[str] = None,
) -> dict[str, Any]:
    """Award Focus Coins scaled by Talent Multiplier (F38) & Logistic Sigmoid Anti-Inflation (F114)."""
    uid = str(user_id)
    raw = max(0, int(base_coins))
    if raw == 0:
        return {"coins_awarded": 0, "multiplier": 1.0}

    mult_talent = 1.0
    if talent_branch in TALENT_BRANCHES:
        tal = await get_user_talents(uid)
        mult_talent = tal.multiplier_for(talent_branch)

    day_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    tx_row = await db.fetchone(
        """
        SELECT COALESCE(SUM(amount), 0) AS earned_today
          FROM coin_transactions
         WHERE user_id = $1 AND amount > 0 AND created_at >= $2
        """,
        (uid, day_start),
    )
    earned_today = int((tx_row or {}).get("earned_today") or 0)
    boosted = int(round(raw * mult_talent))
    final_coins, sig_mult = apply_anti_inflation_coins(boosted, earned_today)

    await db.aexecute(
        "UPDATE users SET focus_coins = COALESCE(focus_coins, 0) + $1 WHERE user_id = $2",
        (final_coins, uid),
    )
    await db.aexecute(
        "INSERT INTO coin_transactions (user_id, amount, reason) VALUES ($1, $2, $3)",
        (uid, final_coins, (reason or "Reward")[:140]),
    )
    db.query_cache.invalidate_tables(["users", "coin_transactions"])
    return {
        "coins_awarded": final_coins,
        "anti_inflation_mult": sig_mult,
        "talent_mult": mult_talent,
        "earned_today": earned_today + final_coins,
    }


async def get_user_coin_balance(user_id: str) -> int:
    row = await db.fetchone("SELECT COALESCE(focus_coins, 0) AS coins FROM users WHERE user_id = $1", (str(user_id),))
    return int((row or {}).get("coins") or 0)


async def add_guild_shop_item(
    guild_id: str,
    created_by: str,
    name: str,
    price: int,
    *,
    description: str = "",
    item_kind: str = "ticket",
    stock: Optional[int] = None,
) -> dict[str, Any]:
    clean_name = (name or "").strip()[:80]
    if not clean_name:
        raise ValueError("Item name cannot be empty.")
    p = max(1, min(100000, int(price)))
    kind = item_kind if item_kind in ("streak_freeze", "custom_title", "ticket", "role_perk") else "ticket"
    row = await db.fetchone(
        """
        INSERT INTO guild_shop_items (guild_id, name, description, price, item_kind, stock, created_by)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        RETURNING *
        """,
        (str(guild_id), clean_name, (description or "").strip()[:240], p, kind, stock, str(created_by)),
    )
    db.query_cache.invalidate_table("guild_shop_items")
    return dict(row)


async def list_shop_items(guild_id: str) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        """
        SELECT item_id, name, description, price, item_kind, stock
          FROM guild_shop_items
         WHERE guild_id = $1 AND is_active = TRUE
         ORDER BY price ASC, item_id ASC
         LIMIT 25
        """,
        (str(guild_id),),
    )
    items = [dict(b) for b in BUILTIN_SHOP_ITEMS]
    for r in rows or []:
        items.append(dict(r))
    return items


async def purchase_shop_item(
    user_id: str,
    guild_id: str,
    item_id: int,
    *,
    custom_title: Optional[str] = None,
) -> dict[str, Any]:
    uid = str(user_id)
    gid = str(guild_id)
    item: Optional[dict[str, Any]] = None
    for b in BUILTIN_SHOP_ITEMS:
        if int(b["item_id"]) == int(item_id):
            item = dict(b)
            break
    if item is None:
        row = await db.fetchone(
            "SELECT * FROM guild_shop_items WHERE item_id = $1 AND guild_id = $2 AND is_active = TRUE",
            (int(item_id), gid),
        )
        if not row:
            raise ValueError(f"Shop item #{item_id} not found in this server.")
        item = dict(row)

    price = int(item["price"])
    kind = str(item["item_kind"])
    if kind == "custom_title":
        clean_title = (custom_title or "").strip()[:48]
        if not clean_title:
            raise ValueError("Please provide `custom_title` when purchasing Custom RPG Title Pass!")
    else:
        clean_title = None

    if item.get("stock") is not None and int(item["stock"]) <= 0:
        raise ValueError("This item is currently out of stock.")

    if getattr(db, "_pool", None) is not None:
        async with db.acquire() as conn:
            async with conn.transaction():
                if kind == "streak_freeze":
                    tok_row = await conn.fetchrow(
                        "SELECT COALESCE(streak_freeze_tokens, 0) AS tok FROM users WHERE user_id = $1 FOR UPDATE",
                        uid,
                    )
                    if tok_row and int(tok_row["tok"]) >= 3:
                        raise ValueError("You already have the maximum 3 Streak Freeze Tokens.")

                if int(item_id) > 0 and item.get("stock") is not None:
                    reserved = await conn.fetchrow(
                        """
                        UPDATE guild_shop_items
                           SET stock = stock - 1
                         WHERE item_id = $1 AND guild_id = $2 AND is_active = TRUE AND stock > 0
                         RETURNING stock
                        """,
                        int(item_id),
                        gid,
                    )
                    if not reserved:
                        raise ValueError("This item is currently out of stock.")

                debited = await conn.fetchrow(
                    """
                    UPDATE users
                       SET focus_coins = focus_coins - $1
                     WHERE user_id = $2 AND COALESCE(focus_coins, 0) >= $1
                     RETURNING focus_coins
                    """,
                    price,
                    uid,
                )
                if not debited:
                    bal_row = await conn.fetchrow(
                        "SELECT COALESCE(focus_coins, 0) AS bal FROM users WHERE user_id = $1",
                        uid,
                    )
                    bal = int(bal_row["bal"] if bal_row else 0)
                    raise ValueError(f"Insufficient Focus Coins (need `{price}`, you have `{bal}`).")

                if kind == "streak_freeze":
                    await conn.execute(
                        "UPDATE users SET streak_freeze_tokens = LEAST(3, COALESCE(streak_freeze_tokens, 0) + 1) WHERE user_id = $1",
                        uid,
                    )
                elif kind == "custom_title" and clean_title:
                    await conn.execute(
                        "UPDATE users SET custom_rpg_title = $1 WHERE user_id = $2",
                        clean_title,
                        uid,
                    )

                await conn.execute(
                    "INSERT INTO coin_transactions (user_id, amount, reason) VALUES ($1, $2, $3)",
                    uid,
                    -price,
                    f"Shop purchase: {item['name']}",
                )
                await conn.execute(
                    """
                    INSERT INTO user_shop_purchases (guild_id, user_id, item_id, item_name, item_kind, price_paid)
                    VALUES ($1, $2, $3, $4, $5, $6)
                    """,
                    gid,
                    uid,
                    int(item_id) if int(item_id) > 0 else None,
                    str(item["name"]),
                    kind,
                    price,
                )
                remaining_coins = int(debited["focus_coins"])
    else:
        # Fallback path for unit tests mocking db.fetchone / db.aexecute without a live pool
        if kind == "streak_freeze":
            tok_row = await db.fetchone(
                "SELECT COALESCE(streak_freeze_tokens, 0) AS tok FROM users WHERE user_id = $1",
                (uid,),
            )
            if tok_row and int(tok_row.get("tok") or 0) >= 3:
                raise ValueError("You already have the maximum 3 Streak Freeze Tokens.")

        debited = await db.fetchone(
            """
            UPDATE users
               SET focus_coins = focus_coins - $1
             WHERE user_id = $2 AND COALESCE(focus_coins, 0) >= $1
             RETURNING focus_coins
            """,
            (price, uid),
        )
        if not debited:
            bal = await get_user_coin_balance(uid)
            raise ValueError(f"Insufficient Focus Coins (need `{price}`, you have `{bal}`).")

        if int(item_id) > 0 and item.get("stock") is not None:
            await db.aexecute(
                "UPDATE guild_shop_items SET stock = GREATEST(0, stock - 1) WHERE item_id = $1",
                (int(item_id),),
            )

        if kind == "streak_freeze":
            await db.aexecute(
                "UPDATE users SET streak_freeze_tokens = LEAST(3, COALESCE(streak_freeze_tokens, 0) + 1) WHERE user_id = $1",
                (uid,),
            )
        elif kind == "custom_title" and clean_title:
            await db.aexecute(
                "UPDATE users SET custom_rpg_title = $1 WHERE user_id = $2",
                (clean_title, uid),
            )

        await db.aexecute(
            "INSERT INTO coin_transactions (user_id, amount, reason) VALUES ($1, $2, $3)",
            (uid, -price, f"Shop purchase: {item['name']}"),
        )
        await db.aexecute(
            """
            INSERT INTO user_shop_purchases (guild_id, user_id, item_id, item_name, item_kind, price_paid)
            VALUES ($1, $2, $3, $4, $5, $6)
            """,
            (gid, uid, int(item_id) if int(item_id) > 0 else None, str(item["name"]), kind, price),
        )
        remaining_coins = int(debited["focus_coins"])

    db.query_cache.invalidate_tables(["users", "guild_shop_items", "user_shop_purchases", "coin_transactions"])
    return {
        "item_name": str(item["name"]),
        "item_kind": kind,
        "price_paid": price,
        "remaining_coins": remaining_coins,
        "custom_title": clean_title,
    }


async def get_user_inventory(user_id: str, limit: int = 12) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        """
        SELECT purchase_id, item_name, item_kind, price_paid, purchased_at
          FROM user_shop_purchases
         WHERE user_id = $1
         ORDER BY purchased_at DESC
         LIMIT $2
        """,
        (str(user_id), limit),
    )
    return [dict(r) for r in (rows or [])]


# ── Feature 39: Procedural Daily & Weekly Bounty Board ────────────────────────

def select_daily_bounty_templates(user_id: str, target_date: date) -> list[dict[str, Any]]:
    """Deterministically pick 3 daily bounties seeded by SHA-256(user_id + YYYY-MM-DD)."""
    digest = hashlib.sha256(f"{user_id}:{target_date.isoformat()}:bounty-v1".encode("utf-8")).digest()
    seed = int.from_bytes(digest[:8], "big")
    rng = random.Random(seed)
    indices = list(range(len(BOUNTY_POOL)))
    rng.shuffle(indices)
    return [dict(BOUNTY_POOL[i]) for i in indices[:3]]


async def get_user_bounty_board(user_id: str, *, today: Optional[date] = None) -> list[BountyItem]:
    uid = str(user_id)
    d = today or datetime.now(timezone.utc).date()
    day_key = d.isoformat()
    iso = d.isocalendar()
    week_key = f"{iso.year}-W{iso.week:02d}"

    day_start = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    day_start_naive = day_start.astimezone(timezone.utc).replace(tzinfo=None)
    week_start = day_start - timedelta(days=d.weekday())

    # Fetch live user progress counters
    t_row = await db.fetchone(
        """
        SELECT
            COUNT(*) AS tasks_today,
            COUNT(*) FILTER (WHERE priority >= 5) AS high_prio_today
          FROM task_completion_events
         WHERE user_id = $1 AND completed_at >= $2
        """,
        (uid, day_start),
    )
    stale_row = await db.fetchone(
        """
        SELECT COUNT(*) AS cnt
          FROM tasks
         WHERE owner_id = $1
           AND status = 'Completed'
           AND is_deleted = FALSE
           AND completed_at >= $2
           AND created_at <= completed_at - INTERVAL '7 days'
        """,
        (uid, day_start_naive),
    )
    f_row = await db.fetchone(
        """
        SELECT COALESCE(SUM(total_work_seconds), 0) AS secs
          FROM focus_sessions
         WHERE user_id = $1 AND updated_at >= $2
        """,
        (uid, day_start),
    )
    k_row = await db.fetchone(
        "SELECT COUNT(*) AS cnt FROM peer_kudos WHERE from_user_id = $1 AND created_at >= $2",
        (uid, day_start),
    )
    h_row = await db.fetchone(
        "SELECT COUNT(*) AS cnt FROM habit_logs WHERE user_id = $1 AND status = 'done' AND log_date = $2",
        (uid, d),
    )
    w_row = await db.fetchone(
        "SELECT COUNT(*) AS cnt FROM task_completion_events WHERE user_id = $1 AND completed_at >= $2",
        (uid, week_start),
    )
    claim_rows = await db.fetchall(
        "SELECT bounty_key, period_key FROM user_bounty_claims WHERE user_id = $1 AND period_key IN ($2, $3)",
        (uid, day_key, week_key),
    )
    claimed_set = {(str(r["bounty_key"]), str(r["period_key"])) for r in (claim_rows or [])}

    metrics = {
        "tasks_today": int((t_row or {}).get("tasks_today") or 0),
        "high_prio_today": int((t_row or {}).get("high_prio_today") or 0),
        "stale_cleared_today": int((stale_row or {}).get("cnt") or 0),
        "focus_mins_today": int((f_row or {}).get("secs") or 0) // 60,
        "kudos_sent_today": int((k_row or {}).get("cnt") or 0),
        "habits_today": int((h_row or {}).get("cnt") or 0),
    }

    bounties: list[BountyItem] = []
    for tpl in select_daily_bounty_templates(uid, d):
        bounties.append(
            BountyItem(
                bounty_key=str(tpl["key"]),
                period_key=day_key,
                title=str(tpl["title"]),
                current=metrics.get(str(tpl["metric"]), 0),
                target=int(tpl["target"]),
                exp_reward=int(tpl["exp"]),
                coin_reward=int(tpl["coins"]),
                claimed=(str(tpl["key"]), day_key) in claimed_set,
                is_weekly=False,
            )
        )

    # Weekly challenge bounty
    bounties.append(
        BountyItem(
            bounty_key="weekly_12_tasks",
            period_key=week_key,
            title="Weekly Challenge: Complete 12 tasks this week",
            current=int((w_row or {}).get("cnt") or 0),
            target=12,
            exp_reward=180,
            coin_reward=150,
            claimed=("weekly_12_tasks", week_key) in claimed_set,
            is_weekly=True,
        )
    )
    return bounties


async def claim_completed_bounties(user_id: str) -> dict[str, Any]:
    uid = str(user_id)
    board = await get_user_bounty_board(uid)
    tal = await get_user_talents(uid)
    sage_mult = tal.multiplier_for("knowledge_sage")

    claimed_titles: list[str] = []
    total_exp = 0
    total_coins = 0

    for b in board:
        if not b.is_complete or b.claimed:
            continue
        exp_val = int(round(b.exp_reward * sage_mult))

        res = await db.fetchone(
            """
            INSERT INTO user_bounty_claims (user_id, bounty_key, period_key, exp_awarded, coins_awarded)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (user_id, bounty_key, period_key) DO NOTHING
            RETURNING bounty_key
            """,
            (uid, b.bounty_key, b.period_key, exp_val, b.coin_reward),
        )
        if not res:
            continue
        coin_res = await award_focus_coins(uid, b.coin_reward, f"Bounty: {b.title}", talent_branch="knowledge_sage")
        coins_val = int(coin_res["coins_awarded"])
        await rpg.award_exp(uid, exp_val, reason=f"Bounty Completed: {b.title}")
        claimed_titles.append(b.title)
        total_exp += exp_val
        total_coins += coins_val

    db.query_cache.invalidate_table("user_bounty_claims")
    return {
        "claimed_count": len(claimed_titles),
        "titles": claimed_titles,
        "total_exp": total_exp,
        "total_coins": total_coins,
    }


# ── Feature 40: Seasonal Guild Leagues & Soft-Reset Divisions (Wilson F113) ───

async def get_or_create_active_season(guild_id: str) -> dict[str, Any]:
    gid = str(guild_id)
    row = await db.fetchone(
        "SELECT * FROM guild_league_seasons WHERE guild_id = $1 AND status = 'active' ORDER BY season_id DESC LIMIT 1",
        (gid,),
    )
    if row:
        return dict(row)
    now = datetime.now(timezone.utc)
    ends = now + timedelta(days=28)
    created = await db.fetchone(
        """
        INSERT INTO guild_league_seasons (guild_id, season_num, starts_at, ends_at, status)
        VALUES ($1, 1, $2, $3, 'active')
        RETURNING *
        """,
        (gid, now, ends),
    )
    db.query_cache.invalidate_table("guild_league_seasons")
    return dict(created)


async def refresh_guild_league_standings(
    guild_id: str,
    limit: Optional[int] = 20,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Compute fair Wilson Score Lower Bound (F113) standings for active 4-week guild season."""
    season = await get_or_create_active_season(guild_id)
    sid = int(season["season_id"])
    starts = season["starts_at"]
    starts_naive = (
        starts.astimezone(timezone.utc).replace(tzinfo=None)
        if isinstance(starts, datetime) and starts.tzinfo is not None
        else starts
    )

    rows = await db.fetchall(
        """
        SELECT t.owner_id AS user_id,
               COUNT(*) FILTER (WHERE t.status = 'Completed') AS done_cnt,
               COUNT(*) FILTER (WHERE t.status <> 'Cancelled') AS total_cnt
          FROM tasks t
         WHERE t.guild_id = $1
           AND COALESCE(t.is_deleted, FALSE) = FALSE
           AND t.updated_at >= $2
         GROUP BY t.owner_id
         LIMIT 50
        """,
        (str(guild_id), starts_naive),
    )

    league_rows: list[tuple[str, float, int, int, float]] = []
    for r in rows or []:
        uid = str(r["user_id"])
        done = int(r.get("done_cnt") or 0)
        tot = max(done, int(r.get("total_cnt") or 0))
        w_score = wilson_lower_bound(done, tot)
        pts = round(w_score * 100.0 + done * 4.0, 2)
        league_rows.append((uid, pts, done, tot, w_score))

    if league_rows and getattr(db, "_pool", None) is not None:
        await db.aexecute(
            """
            INSERT INTO guild_league_entries
                (season_id, user_id, division, points, wins_or_hits, total_trials, wilson_score, updated_at)
            SELECT $1, u.user_id, 'Bronze', u.points, u.wins_or_hits, u.total_trials, u.wilson_score, NOW()
              FROM UNNEST($2::text[], $3::double precision[], $4::int[], $5::int[], $6::double precision[])
                   AS u(user_id, points, wins_or_hits, total_trials, wilson_score)
            ON CONFLICT (season_id, user_id) DO UPDATE SET
                points = GREATEST(guild_league_entries.points, EXCLUDED.points),
                wins_or_hits = EXCLUDED.wins_or_hits,
                total_trials = EXCLUDED.total_trials,
                wilson_score = EXCLUDED.wilson_score,
                updated_at = NOW()
            """,
            (
                sid,
                [x[0] for x in league_rows],
                [x[1] for x in league_rows],
                [x[2] for x in league_rows],
                [x[3] for x in league_rows],
                [x[4] for x in league_rows],
            ),
        )
    else:
        for uid, pts, done, tot, w_score in league_rows:
            await db.aexecute(
                """
                INSERT INTO guild_league_entries (season_id, user_id, division, points, wins_or_hits, total_trials, wilson_score, updated_at)
                VALUES ($1, $2, 'Bronze', $3, $4, $5, $6, NOW())
                ON CONFLICT (season_id, user_id) DO UPDATE SET
                    points = GREATEST(guild_league_entries.points, EXCLUDED.points),
                    wins_or_hits = EXCLUDED.wins_or_hits,
                    total_trials = EXCLUDED.total_trials,
                    wilson_score = EXCLUDED.wilson_score,
                    updated_at = NOW()
                """,
                (sid, uid, pts, done, tot, w_score),
            )

    db.query_cache.invalidate_table("guild_league_entries")
    if limit is None:
        standings = await db.fetchall(
            """
            SELECT user_id, division, points, wins_or_hits, total_trials, wilson_score
              FROM guild_league_entries
             WHERE season_id = $1
             ORDER BY points DESC, wilson_score DESC
            """,
            (sid,),
        )
    else:
        standings = await db.fetchall(
            """
            SELECT user_id, division, points, wins_or_hits, total_trials, wilson_score
              FROM guild_league_entries
             WHERE season_id = $1
             ORDER BY points DESC, wilson_score DESC
             LIMIT $2
            """,
            (sid, int(limit)),
        )
    return season, [dict(s) for s in (standings or [])]


async def advance_league_season_soft_reset(guild_id: str) -> dict[str, Any]:
    """Promote Top 25%, Demote Bottom 20%, and Soft-Reset scores into Season N+1."""
    season, standings = await refresh_guild_league_standings(guild_id, limit=None)
    old_sid = int(season["season_id"])
    next_num = int(season["season_num"]) + 1
    now = datetime.now(timezone.utc)

    n = len(standings)
    promoted = 0
    demoted = 0
    next_entries: list[tuple[str, str, float]] = []

    for idx, entry in enumerate(standings):
        div = str(entry["division"])
        div_idx = DIVISIONS.index(div) if div in DIVISIONS else 0
        if n >= 2 and idx < max(1, int(n * 0.25)):
            new_div = DIVISIONS[min(len(DIVISIONS) - 1, div_idx + 1)]
            if new_div != div:
                promoted += 1
        elif n >= 4 and idx >= n - max(1, int(n * 0.20)):
            new_div = DIVISIONS[max(0, div_idx - 1)]
            if new_div != div:
                demoted += 1
        else:
            new_div = div

        # Soft reset: 50% carry-over toward baseline 50 pts so newcomers catch up fairly
        soft_pts = round(0.5 * float(entry["points"]) + 25.0, 2)
        next_entries.append((str(entry["user_id"]), new_div, soft_pts))

    if getattr(db, "_pool", None) is not None:
        async with db.acquire() as conn:
            async with conn.transaction():
                closed = await conn.fetchrow(
                    """
                    UPDATE guild_league_seasons
                       SET status = 'completed'
                     WHERE season_id = $1 AND status = 'active'
                     RETURNING season_id
                    """,
                    old_sid,
                )
                if not closed:
                    return {
                        "new_season_num": int(season["season_num"]),
                        "participants": 0,
                        "promoted": 0,
                        "demoted": 0,
                        "already_advanced": True,
                    }
                new_season = await conn.fetchrow(
                    """
                    INSERT INTO guild_league_seasons (guild_id, season_num, starts_at, ends_at, status)
                    VALUES ($1, $2, $3, $4, 'active')
                    RETURNING *
                    """,
                    str(guild_id),
                    next_num,
                    now,
                    now + timedelta(days=28),
                )
                new_sid = int(new_season["season_id"])
                if next_entries:
                    await conn.execute(
                        """
                        INSERT INTO guild_league_entries
                            (season_id, user_id, division, points, wins_or_hits, total_trials, wilson_score)
                        SELECT $1, u.user_id, u.division, u.points, 0, 0, 0.0
                          FROM UNNEST($2::text[], $3::text[], $4::double precision[])
                               AS u(user_id, division, points)
                        """,
                        new_sid,
                        [x[0] for x in next_entries],
                        [x[1] for x in next_entries],
                        [x[2] for x in next_entries],
                    )
    else:
        closed = await db.fetchone(
            """
            UPDATE guild_league_seasons
               SET status = 'completed'
             WHERE season_id = $1 AND status = 'active'
             RETURNING season_id
            """,
            (old_sid,),
        )
        if not closed:
            return {
                "new_season_num": int(season["season_num"]),
                "participants": 0,
                "promoted": 0,
                "demoted": 0,
                "already_advanced": True,
            }
        new_season = await db.fetchone(
            """
            INSERT INTO guild_league_seasons (guild_id, season_num, starts_at, ends_at, status)
            VALUES ($1, $2, $3, $4, 'active')
            RETURNING *
            """,
            (str(guild_id), next_num, now, now + timedelta(days=28)),
        )
        new_sid = int(new_season["season_id"])
        for uid_str, new_div, soft_pts in next_entries:
            await db.aexecute(
                """
                INSERT INTO guild_league_entries (season_id, user_id, division, points, wins_or_hits, total_trials, wilson_score)
                VALUES ($1, $2, $3, $4, 0, 0, 0.0)
                """,
                (new_sid, uid_str, new_div, soft_pts),
            )

    db.query_cache.invalidate_tables(["guild_league_seasons", "guild_league_entries"])
    return {
        "new_season_num": next_num,
        "participants": n,
        "promoted": promoted,
        "demoted": demoted,
    }


# ── Feature 41: Guild Trophy Discord Role Auto-Sync ───────────────────────────

async def set_trophy_role_mapping(
    guild_id: str,
    trigger_type: str,
    trigger_value: str,
    role_id: int,
    created_by: str,
) -> dict[str, Any]:
    tt = str(trigger_type).lower().strip()
    if tt not in ("rpg_level", "achievement_badge"):
        raise ValueError("trigger_type must be 'rpg_level' or 'achievement_badge'.")
    tv = str(trigger_value).strip()
    if tt == "rpg_level":
        if not tv.isdigit() or int(tv) < 1:
            raise ValueError("rpg_level trigger_value must be a positive integer (e.g. 10).")
    row = await db.fetchone(
        """
        INSERT INTO guild_trophy_roles (guild_id, trigger_type, trigger_value, role_id, created_by)
        VALUES ($1, $2, $3, $4, $5)
        ON CONFLICT (guild_id, trigger_type, trigger_value) DO UPDATE SET
            role_id = EXCLUDED.role_id,
            created_by = EXCLUDED.created_by
        RETURNING *
        """,
        (str(guild_id), tt, tv, int(role_id), str(created_by)),
    )
    db.query_cache.invalidate_table("guild_trophy_roles")
    return dict(row)


async def list_trophy_role_mappings(guild_id: str) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT * FROM guild_trophy_roles WHERE guild_id = $1 ORDER BY trigger_type, trigger_value",
        (str(guild_id),),
    )
    return [dict(r) for r in (rows or [])]


async def remove_trophy_role_mapping(guild_id: str, mapping_id: int) -> bool:
    res = await db.aexecute(
        "DELETE FROM guild_trophy_roles WHERE guild_id = $1 AND mapping_id = $2",
        (str(guild_id), int(mapping_id)),
    )
    db.query_cache.invalidate_table("guild_trophy_roles")
    return not str(res).endswith(" 0")


_DANGEROUS_TROPHY_ROLE_PERMS = (
    "administrator",
    "manage_guild",
    "manage_roles",
    "ban_members",
    "kick_members",
    "manage_channels",
    "manage_webhooks",
    "mention_everyone",
)


def _is_safe_trophy_role(role: Optional[discord.Role]) -> bool:
    """Return False for @everyone, managed roles, or roles with privileged permissions."""
    if role is None:
        return False
    is_default = getattr(role, "is_default", None)
    if callable(is_default) and is_default():
        return False
    if getattr(role, "managed", False) is True:
        return False
    perms = getattr(role, "permissions", None)
    if perms is not None:
        for perm_name in _DANGEROUS_TROPHY_ROLE_PERMS:
            if getattr(perms, perm_name, False) is True:
                return False
    return True


def _role_at_or_above(role: Any, other_role: Any) -> bool:
    """Safely check whether `role` is positioned at or above `other_role`."""
    if role is None or other_role is None:
        return False
    try:
        return bool(role >= other_role)
    except TypeError:
        r_pos = getattr(role, "position", None)
        o_pos = getattr(other_role, "position", None)
        if isinstance(r_pos, int) and isinstance(o_pos, int):
            return r_pos >= o_pos
        return False


async def sync_member_trophy_roles(guild: discord.Guild, member: discord.Member) -> list[str]:
    """Automatically assign mapped Discord trophy roles earned by `member`. Returns granted role names."""
    mappings = await list_trophy_role_mappings(str(guild.id))
    if not mappings:
        return []
    uid = str(member.id)
    u_row = await db.fetchone("SELECT COALESCE(rpg_level, 1) AS lvl FROM users WHERE user_id = $1", (uid,))
    lvl = int((u_row or {}).get("lvl") or 1)
    ach_rows = await db.fetchall("SELECT type FROM user_achievements WHERE user_id = $1", (uid,))
    badges = {str(r["type"]).lower() for r in (ach_rows or [])}
    ms_row = await db.fetchone("SELECT unlocked_badges FROM user_focus_milestones WHERE user_id = $1", (uid,))
    if ms_row and ms_row.get("unlocked_badges"):
        raw_b = ms_row["unlocked_badges"]
        if isinstance(raw_b, str):
            try:
                raw_b = json.loads(raw_b)
            except ValueError:
                raw_b = []
        if isinstance(raw_b, list):
            badges.update(str(x).lower() for x in raw_b)

    bot_member = getattr(guild, "me", None)
    bot_top_role = getattr(bot_member, "top_role", None) if bot_member is not None else None
    granted: list[str] = []
    for m in mappings:
        tt = str(m["trigger_type"])
        tv = str(m["trigger_value"])
        qualified = (tt == "rpg_level" and tv.isdigit() and lvl >= int(tv)) or (
            tt == "achievement_badge" and tv.lower() in badges
        )
        if not qualified:
            continue
        role = guild.get_role(int(m["role_id"]))
        if role is None or role in member.roles:
            continue
        if not _is_safe_trophy_role(role) or _role_at_or_above(role, bot_top_role):
            log.warning("Skipping unsafe or unassignable trophy role %s in guild %s", role.id, guild.id)
            continue
        try:
            await member.add_roles(role, reason=f"Trophy Role Auto-Sync ({tt}={tv})")
            granted.append(role.name)
        except (discord.Forbidden, discord.HTTPException) as exc:
            log.debug("Could not grant trophy role %s to %s: %s", role.id, uid, exc)
    return granted


# ── Feature 43: Opt-In Productivity Duels & Glicko-2 Ratings ──────────────────

async def create_duel_challenge(
    guild_id: str,
    channel_id: str,
    challenger_id: str,
    opponent_id: str,
    duration_hours: int = 24,
) -> dict[str, Any]:
    if str(challenger_id) == str(opponent_id):
        raise ValueError("You cannot duel yourself!")
    from utils.helpers import ensure_user

    await ensure_user(str(challenger_id))
    await ensure_user(str(opponent_id))
    dur = 72 if int(duration_hours) == 72 else 24
    row = await db.fetchone(
        """
        INSERT INTO productivity_duels (guild_id, channel_id, challenger_id, opponent_id, duration_hours, status)
        VALUES ($1, $2, $3, $4, $5, 'pending')
        RETURNING *
        """,
        (str(guild_id), str(channel_id), str(challenger_id), str(opponent_id), dur),
    )
    db.query_cache.invalidate_table("productivity_duels")
    return dict(row)


async def accept_duel(duel_id: int, opponent_id: str) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    row = await db.fetchone(
        """
        UPDATE productivity_duels
           SET status = 'active',
               started_at = $3,
               ends_at = $3 + (duration_hours || ' hours')::interval
         WHERE duel_id = $1 AND opponent_id = $2 AND status = 'pending'
         RETURNING *
        """,
        (int(duel_id), str(opponent_id), now),
    )
    if not row:
        raise ValueError("This duel challenge is no longer pending or you are not the opponent.")
    db.query_cache.invalidate_table("productivity_duels")
    return dict(row)


async def decline_duel(duel_id: int, opponent_id: str) -> bool:
    res = await db.aexecute(
        "UPDATE productivity_duels SET status = 'declined' WHERE duel_id = $1 AND opponent_id = $2 AND status = 'pending'",
        (int(duel_id), str(opponent_id)),
    )
    db.query_cache.invalidate_table("productivity_duels")
    return not str(res).endswith(" 0")


async def compute_weighted_duel_score(user_id: str, since: datetime, until: datetime) -> float:
    """Weighted Productivity Score = sum(10 + 5*priority) + 0.5 * focus_minutes."""
    uid = str(user_id)
    t_row, f_row = await asyncio.gather(
        db.fetchone(
            """
            SELECT COALESCE(SUM(10 + 5 * COALESCE(priority, 0)), 0) AS task_pts
              FROM task_completion_events
             WHERE user_id = $1 AND completed_at >= $2 AND completed_at <= $3
            """,
            (uid, since, until),
        ),
        db.fetchone(
            """
            SELECT COALESCE(SUM(total_work_seconds), 0) AS secs
              FROM focus_sessions
             WHERE user_id = $1 AND updated_at >= $2 AND updated_at <= $3
            """,
            (uid, since, until),
        ),
    )
    task_pts = float((t_row or {}).get("task_pts") or 0.0)
    focus_mins = float((f_row or {}).get("secs") or 0.0) / 60.0
    return round(task_pts + 0.5 * focus_mins, 1)


async def get_duel_rating(user_id: str) -> Glicko2Rating:
    row = await db.fetchone("SELECT rating, rd, volatility FROM duel_ratings WHERE user_id = $1", (str(user_id),))
    if not row:
        return Glicko2Rating()
    return Glicko2Rating(
        rating=float(row["rating"]),
        rd=float(row["rd"]),
        volatility=float(row["volatility"]),
    )


async def settle_due_duels() -> list[dict[str, Any]]:
    """Settle completed duels, compute Glicko-2 rating updates, and reward winner Focus Coins."""
    now = datetime.now(timezone.utc)
    due = await db.fetchall(
        "SELECT * FROM productivity_duels WHERE status = 'active' AND ends_at <= $1 LIMIT 20",
        (now,),
    )
    if not due:
        return []

    all_uids = list({str(d["challenger_id"]) for d in due} | {str(d["opponent_id"]) for d in due})
    rating_rows = await db.fetchall(
        "SELECT user_id, rating, rd, volatility FROM duel_ratings WHERE user_id = ANY($1::text[])",
        (all_uids,),
    )
    ratings_by_uid: dict[str, Glicko2Rating] = {
        str(r["user_id"]): Glicko2Rating(
            rating=float(r["rating"]),
            rd=float(r["rd"]),
            volatility=float(r["volatility"]),
        )
        for r in (rating_rows or [])
    }

    duel_sem = asyncio.Semaphore(5)

    async def _settle_one(d: Any) -> Optional[dict[str, Any]]:
        async with duel_sem:
            did = int(d["duel_id"])
            c_uid = str(d["challenger_id"])
            o_uid = str(d["opponent_id"])
            s_at = d["started_at"] or now - timedelta(hours=int(d["duration_hours"]))
            e_at = d["ends_at"] or now

            c_score, o_score = await asyncio.gather(
                compute_weighted_duel_score(c_uid, s_at, e_at),
                compute_weighted_duel_score(o_uid, s_at, e_at),
            )

            if c_score > o_score:
                winner_id = c_uid
                c_res, o_res = 1.0, 0.0
            elif o_score > c_score:
                winner_id = o_uid
                c_res, o_res = 0.0, 1.0
            else:
                winner_id = None
                c_res, o_res = 0.5, 0.5

            claimed = await db.fetchone(
                """
                UPDATE productivity_duels
                   SET status = 'completed',
                       challenger_score = $2,
                       opponent_score = $3,
                       winner_id = $4
                 WHERE duel_id = $1 AND status = 'active'
                 RETURNING duel_id
                """,
                (did, c_score, o_score, winner_id),
            )
            if not claimed:
                return None

            rc_old = ratings_by_uid.get(c_uid, Glicko2Rating())
            ro_old = ratings_by_uid.get(o_uid, Glicko2Rating())
            rc_new = update_glicko2_single_match(rc_old, ro_old, c_res)
            ro_new = update_glicko2_single_match(ro_old, rc_old, o_res)

            for uid, r_new, outcome in ((c_uid, rc_new, c_res), (o_uid, ro_new, o_res)):
                w_inc = 1 if outcome == 1.0 else 0
                l_inc = 1 if outcome == 0.0 else 0
                dr_inc = 1 if outcome == 0.5 else 0
                await db.aexecute(
                    """
                    INSERT INTO duel_ratings (user_id, rating, rd, volatility, wins, losses, draws, updated_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, NOW())
                    ON CONFLICT (user_id) DO UPDATE SET
                        rating = EXCLUDED.rating,
                        rd = EXCLUDED.rd,
                        volatility = EXCLUDED.volatility,
                        wins = duel_ratings.wins + $5,
                        losses = duel_ratings.losses + $6,
                        draws = duel_ratings.draws + $7,
                        updated_at = NOW()
                    """,
                    (uid, r_new.rating, r_new.rd, r_new.volatility, w_inc, l_inc, dr_inc),
                )

            if winner_id:
                await award_focus_coins(winner_id, 80, f"Productivity Duel #{did} Victory")
                await rpg.award_exp(winner_id, 60, reason=f"Productivity Duel #{did} Victory")

            return {
                "duel_id": did,
                "channel_id": str(d["channel_id"]),
                "challenger_id": c_uid,
                "opponent_id": o_uid,
                "challenger_score": c_score,
                "opponent_score": o_score,
                "winner_id": winner_id,
                "c_rating": rc_new.rating,
                "o_rating": ro_new.rating,
            }

    results = await asyncio.gather(*(_settle_one(d) for d in due), return_exceptions=True)
    settled: list[dict[str, Any]] = []
    for res in results:
        if isinstance(res, Exception):
            log.warning("Error settling due duel: %s", res)
        elif res is not None:
            settled.append(res)

    if settled:
        db.query_cache.invalidate_tables(["productivity_duels", "duel_ratings"])
    return settled


async def get_duel_leaderboard(limit: int = 10) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        """
        SELECT user_id, rating, rd, wins, losses, draws
          FROM duel_ratings
         ORDER BY rating DESC, wins DESC
         LIMIT $1
        """,
        (limit,),
    )
    return [dict(r) for r in (rows or [])]
