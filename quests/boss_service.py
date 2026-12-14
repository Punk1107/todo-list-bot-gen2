"""
quests/boss_service.py — Feature 36: Turn-Based Weekly Guild Boss Raids.

Features:
  - Weekly Boss with HP, Phase 1 (100-67%), Phase 2 Enraged (66-34%), Phase 3 Desperation (33-1%)
  - Weakness Tags + Priority P5-P7 trigger 2x Critical Hits!
  - Guild Paladin Talent bonus (+8%/lvl damage)
  - Feature 123 Shapley Value cooperative Focus Coins + EXP payout on Boss Defeat!
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
from typing import Any, Optional

from core.database import db
from gamification import rpg
from gamification.math_engines import compute_shapley_shares

log = logging.getLogger(__name__)

BOSS_ARCHETYPES: dict[str, tuple[str, str]] = {
    "dragon": ("🐉", "Procrastination Dragon"),
    "golem": ("🗿", "Tech-Debt Golem"),
    "hydra": ("🐍", "Scope-Creep Hydra"),
    "leviathan": ("🦑", "Deadline Leviathan"),
}


@dataclass(frozen=True)
class BossHitLog:
    user_id: str
    damage: int
    is_crit: bool
    reason: str
    created_at: datetime


@dataclass(frozen=True)
class GuildBossState:
    boss_id: int
    guild_id: str
    name: str
    archetype: str
    max_hp: int
    current_hp: int
    weakness_tags: tuple[str, ...]
    reward_coins: int
    reward_exp: int
    status: str  # active | defeated | expired
    ends_at: datetime
    top_raiders: tuple[tuple[str, int, int], ...] = ()  # (user_id, total_dmg, crits)
    recent_hits: tuple[BossHitLog, ...] = ()

    @property
    def hp_pct(self) -> float:
        return round((self.current_hp / max(1, self.max_hp)) * 100.0, 1)

    @property
    def phase(self) -> int:
        if self.current_hp <= 0:
            return 0
        pct = self.hp_pct
        if pct > 66.6:
            return 1
        if pct > 33.3:
            return 2
        return 3

    @property
    def phase_label(self) -> str:
        return {
            0: "DEFEATED",
            1: "Phase 1 · Awakening",
            2: "Phase 2 · Enraged",
            3: "Phase 3 · Desperation",
        }.get(self.phase, "Phase 1")


def compute_boss_attack_damage(
    priority: int,
    task_tags: str,
    weakness_tags: tuple[str, ...],
    *,
    paladin_level: int = 0,
) -> tuple[int, bool]:
    """
    Pure damage formula:
      base = 25 + 15 * clamp(priority, 0, 7)
      crit (2x) if priority >= 5 OR any task tag matches weakness_tags
      paladin_bonus = 1 + 0.08 * paladin_level
    Returns (final_damage, is_crit).
    """
    prio = max(0, min(7, int(priority)))
    base = 25 + 15 * prio
    weak_set = {w.strip().lower().lstrip("#") for w in weakness_tags if w.strip()}
    tag_tokens = {
        tok.strip().lower().lstrip("#")
        for tok in (task_tags or "").replace(";", ",").replace(" ", ",").split(",")
        if tok.strip()
    }
    is_crit = (prio >= 5) or bool(weak_set & tag_tokens)
    dmg = base * (2 if is_crit else 1)
    pal_mult = 1.0 + 0.08 * max(0, min(5, int(paladin_level)))
    return max(1, int(round(dmg * pal_mult))), is_crit


def _parse_tags_json(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, (list, tuple)):
        return tuple(str(x).strip().lstrip("#") for x in raw if str(x).strip())
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return tuple(str(x).strip().lstrip("#") for x in parsed if str(x).strip())
        except ValueError:
            pass
    return ()


async def spawn_boss(
    guild_id: str,
    spawned_by: str,
    *,
    name: Optional[str] = None,
    archetype: str = "dragon",
    max_hp: int = 2500,
    weakness_tags_csv: str = "urgent,backend,bugfix",
    days: int = 7,
    reward_coins: int = 600,
    reward_exp: int = 600,
) -> GuildBossState:
    arch = archetype if archetype in BOSS_ARCHETYPES else "dragon"
    boss_name = (name or BOSS_ARCHETYPES[arch][1]).strip()[:100]
    hp = max(200, min(50000, int(max_hp)))
    weak = [
        tok.strip().lower().lstrip("#")
        for tok in (weakness_tags_csv or "").split(",")
        if tok.strip()
    ][:6]
    ends_at = datetime.now(timezone.utc) + timedelta(days=max(1, min(30, int(days))))

    await db.aexecute(
        "UPDATE guild_boss_raids SET status = 'expired' WHERE guild_id = $1 AND status = 'active'",
        (str(guild_id),),
    )
    row = await db.fetchone(
        """
        INSERT INTO guild_boss_raids
            (guild_id, name, archetype, max_hp, current_hp, weakness_tags,
             reward_coins, reward_exp, status, spawned_by, ends_at)
        VALUES ($1, $2, $3, $4, $4, $5::jsonb, $6, $7, 'active', $8, $9)
        RETURNING *
        """,
        (
            str(guild_id),
            boss_name,
            arch,
            hp,
            json.dumps(weak),
            max(50, min(10000, int(reward_coins))),
            max(50, min(5000, int(reward_exp))),
            str(spawned_by),
            ends_at,
        ),
    )
    db.query_cache.invalidate_table("guild_boss_raids")
    return GuildBossState(
        boss_id=int(row["boss_id"]),
        guild_id=str(row["guild_id"]),
        name=str(row["name"]),
        archetype=arch,
        max_hp=hp,
        current_hp=hp,
        weakness_tags=tuple(weak),
        reward_coins=int(row["reward_coins"]),
        reward_exp=int(row["reward_exp"]),
        status="active",
        ends_at=ends_at,
    )


async def get_active_boss(guild_id: str) -> Optional[GuildBossState]:
    row = await db.fetchone(
        """
        SELECT * FROM guild_boss_raids
         WHERE guild_id = $1 AND status = 'active' AND ends_at > NOW()
         ORDER BY boss_id DESC
         LIMIT 1
        """,
        (str(guild_id),),
    )
    if not row:
        return None
    bid = int(row["boss_id"])
    raiders_rows = await db.fetchall(
        """
        SELECT user_id, SUM(damage) AS total_dmg, COUNT(*) FILTER (WHERE is_crit) AS crits
          FROM guild_boss_damage_log
         WHERE boss_id = $1
         GROUP BY user_id
         ORDER BY total_dmg DESC
         LIMIT 8
        """,
        (bid,),
    )
    hits_rows = await db.fetchall(
        """
        SELECT user_id, damage, is_crit, reason, created_at
          FROM guild_boss_damage_log
         WHERE boss_id = $1
         ORDER BY created_at DESC, hit_id DESC
         LIMIT 6
        """,
        (bid,),
    )
    top_raiders = tuple(
        (str(r["user_id"]), int(r["total_dmg"]), int(r["crits"] or 0))
        for r in (raiders_rows or [])
    )
    recent_hits = tuple(
        BossHitLog(
            user_id=str(h["user_id"]),
            damage=int(h["damage"]),
            is_crit=bool(h.get("is_crit", False)),
            reason=str(h.get("reason") or ""),
            created_at=h.get("created_at") or datetime.now(timezone.utc),
        )
        for h in (hits_rows or [])
    )
    ends = row["ends_at"]
    if isinstance(ends, str):
        ends = datetime.fromisoformat(ends.replace("Z", "+00:00"))
    if ends.tzinfo is None:
        ends = ends.replace(tzinfo=timezone.utc)
    return GuildBossState(
        boss_id=bid,
        guild_id=str(row["guild_id"]),
        name=str(row["name"]),
        archetype=str(row.get("archetype") or "dragon"),
        max_hp=int(row["max_hp"]),
        current_hp=int(row["current_hp"]),
        weakness_tags=_parse_tags_json(row.get("weakness_tags")),
        reward_coins=int(row.get("reward_coins") or 500),
        reward_exp=int(row.get("reward_exp") or 600),
        status=str(row["status"]),
        ends_at=ends,
        top_raiders=top_raiders,
        recent_hits=recent_hits,
    )


async def strike_active_boss(
    guild_id: str,
    user_id: str,
    *,
    priority: int = 3,
    task_tags: str = "",
    reason: str = "Task Completed",
) -> Optional[dict[str, Any]]:
    """Deal turn-based damage to the guild's active boss; distributes Shapley rewards on defeat."""
    boss = await get_active_boss(guild_id)
    if not boss:
        return None

    uid = str(user_id)
    pal_row = await db.fetchone(
        "SELECT guild_paladin FROM user_rpg_talents WHERE user_id = $1",
        (uid,),
    )
    pal_lvl = int((pal_row or {}).get("guild_paladin") or 0)
    dmg, is_crit = compute_boss_attack_damage(priority, task_tags, boss.weakness_tags, paladin_level=pal_lvl)

    clean_reason = (reason or "Strike")[:120]
    if getattr(db, "_pool", None) is not None:
        async with db.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO users (user_id) VALUES ($1) ON CONFLICT DO NOTHING",
                    uid,
                )
                updated_row = await conn.fetchrow(
                    """
                    UPDATE guild_boss_raids
                       SET current_hp = GREATEST(0, current_hp - $2),
                           status = CASE WHEN current_hp - $2 <= 0 THEN 'defeated' ELSE status END
                     WHERE boss_id = $1 AND status = 'active' AND ends_at > NOW()
                     RETURNING current_hp, status
                    """,
                    boss.boss_id,
                    dmg,
                )
                if not updated_row:
                    return None
                updated = dict(updated_row)
                await conn.execute(
                    """
                    INSERT INTO guild_boss_damage_log (boss_id, user_id, damage, is_crit, reason)
                    VALUES ($1, $2, $3, $4, $5)
                    """,
                    boss.boss_id,
                    uid,
                    dmg,
                    is_crit,
                    clean_reason,
                )
    else:
        updated = await db.fetchone(
            """
            UPDATE guild_boss_raids
               SET current_hp = GREATEST(0, current_hp - $2),
                   status = CASE WHEN current_hp - $2 <= 0 THEN 'defeated' ELSE status END
             WHERE boss_id = $1 AND status = 'active' AND ends_at > NOW()
             RETURNING current_hp, status
            """,
            (boss.boss_id, dmg),
        )
        if not updated:
            return None

        await db.aexecute(
            """
            INSERT INTO guild_boss_damage_log (boss_id, user_id, damage, is_crit, reason)
            VALUES ($1, $2, $3, $4, $5)
            """,
            (boss.boss_id, uid, dmg, is_crit, clean_reason),
        )
    db.query_cache.invalidate_tables(["guild_boss_raids", "guild_boss_damage_log"])

    new_hp = int(updated["current_hp"])
    defeated = str(updated["status"]) == "defeated"
    payouts: dict[str, int] = {}

    if defeated:
        # Feature 123: Shapley Value Cooperative Boss Bounty Distribution
        raider_rows = await db.fetchall(
            """
            SELECT user_id, SUM(damage) AS total_dmg
              FROM guild_boss_damage_log
             WHERE boss_id = $1
             GROUP BY user_id
            """,
            (boss.boss_id,),
        )
        contrib = {str(r["user_id"]): float(r["total_dmg"]) for r in (raider_rows or [])}
        coin_shares = compute_shapley_shares(contrib, float(boss.reward_coins))
        exp_shares = compute_shapley_shares(contrib, float(boss.reward_exp))
        exp_map: dict[str, int] = {}
        for r_uid, c_share in coin_shares.items():
            coins_int = max(1, int(round(c_share)))
            exp_int = max(1, int(round(exp_shares.get(r_uid, 0.0))))
            payouts[r_uid] = coins_int
            exp_map[r_uid] = exp_int

        if payouts and getattr(db, "_pool", None) is not None:
            payout_uids = list(payouts.keys())
            payout_coins = [payouts[u] for u in payout_uids]
            tx_reason = f"Boss Defeated (Shapley): {boss.name}"
            try:
                async with db.acquire() as conn:
                    async with conn.transaction():
                        await conn.execute(
                            """
                            UPDATE users
                               SET focus_coins = COALESCE(focus_coins, 0) + v.coins
                              FROM UNNEST($1::text[], $2::int[]) AS v(user_id, coins)
                             WHERE users.user_id = v.user_id
                            """,
                            payout_uids,
                            payout_coins,
                        )
                        await conn.execute(
                            """
                            INSERT INTO coin_transactions (user_id, amount, reason)
                            SELECT v.user_id, v.coins, $3
                              FROM UNNEST($1::text[], $2::int[]) AS v(user_id, coins)
                            """,
                            payout_uids,
                            payout_coins,
                            tx_reason,
                        )
                db.query_cache.invalidate_tables(["users", "coin_transactions"])
            except Exception as exc:
                log.warning("Could not batch pay out boss coin rewards: %s", exc)
        else:
            for r_uid, coins_int in payouts.items():
                try:
                    await db.aexecute(
                        "UPDATE users SET focus_coins = COALESCE(focus_coins, 0) + $1 WHERE user_id = $2",
                        (coins_int, r_uid),
                    )
                    await db.aexecute(
                        "INSERT INTO coin_transactions (user_id, amount, reason) VALUES ($1, $2, $3)",
                        (r_uid, coins_int, f"Boss Defeated (Shapley): {boss.name}"),
                    )
                except Exception as exc:
                    log.warning("Could not pay out boss coin reward to %s: %s", r_uid, exc)
            if payouts:
                db.query_cache.invalidate_tables(["users", "coin_transactions"])

        if exp_map:
            exp_sem = asyncio.Semaphore(5)

            async def _grant_raider_exp(r_uid: str, exp_int: int) -> None:
                async with exp_sem:
                    try:
                        await rpg.award_exp(r_uid, exp_int, reason=f"Guild Boss Defeated: {boss.name}")
                    except Exception as exc:
                        log.warning("Could not pay out boss EXP to %s: %s", r_uid, exc)

            await asyncio.gather(
                *(_grant_raider_exp(r_uid, exp_int) for r_uid, exp_int in exp_map.items()),
                return_exceptions=True,
            )

    return {
        "boss_id": boss.boss_id,
        "boss_name": boss.name,
        "damage": dmg,
        "is_crit": is_crit,
        "remaining_hp": new_hp,
        "max_hp": boss.max_hp,
        "defeated": defeated,
        "payouts": payouts,
    }
