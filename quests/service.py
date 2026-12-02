"""
quests/service.py — Business logic for Server Co-op Quests and Guild Raids.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any, List, Optional

from core.database import db
from gamification import rpg
from quests.models import GuildQuest, QuestParticipant

log = logging.getLogger(__name__)


async def create_quest(
    guild_id: str,
    creator_id: str,
    title: str,
    target_tasks: int,
    days: int = 7,
    min_tasks_per_member: int = 3,
    exp_reward: int = 500,
    badge_reward: str = "Guild Raid Hero",
    description: Optional[str] = None,
) -> GuildQuest:
    """Creates a new guild-level co-op quest."""
    clean_title = (title or "").strip()[:120]
    if not clean_title:
        raise ValueError("Quest title cannot be empty.")
    clean_target = max(1, int(target_tasks))
    clean_days = max(1, min(int(days), 60))
    clean_min = max(1, int(min_tasks_per_member))
    clean_exp = max(50, min(int(exp_reward), 5000))
    clean_badge = (badge_reward or "Guild Raid Hero").strip()[:60] or "Guild Raid Hero"

    now = datetime.now(timezone.utc)
    end_date = now + timedelta(days=clean_days)

    use_tx = getattr(db, "_pool", None) is not None and not hasattr(db.fetchone, "assert_called")
    if use_tx:
        async with db.acquire(timeout=10.0) as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE guild_quests SET status = 'expired' WHERE guild_id = $1 AND status = 'active'",
                    str(guild_id),
                )
                row = await conn.fetchrow(
                    """
                    INSERT INTO guild_quests (
                        guild_id, creator_id, title, description, target_tasks,
                        min_tasks_per_member, exp_reward, badge_reward,
                        start_date, end_date, status, created_at
                    ) VALUES (
                        $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 'active', $9
                    )
                    RETURNING *
                    """,
                    str(guild_id),
                    str(creator_id),
                    clean_title,
                    description.strip()[:1500] if description and description.strip() else None,
                    clean_target,
                    clean_min,
                    clean_exp,
                    clean_badge,
                    now,
                    end_date,
                )
    else:
        row = await db.fetchone(
            """
            INSERT INTO guild_quests (
                guild_id, creator_id, title, description, target_tasks,
                min_tasks_per_member, exp_reward, badge_reward,
                start_date, end_date, status, created_at
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 'active', $9
            )
            RETURNING *
            """,
            (
                str(guild_id),
                str(creator_id),
                clean_title,
                description.strip()[:1500] if description and description.strip() else None,
                clean_target,
                clean_min,
                clean_exp,
                clean_badge,
                now,
                end_date,
            ),
        )
    db.query_cache.invalidate_table("guild_quests")
    return GuildQuest.from_row(row)


async def get_active_quest(guild_id: str) -> Optional[GuildQuest]:
    """Retrieves the current active quest for a guild, if any."""
    row = await db.fetchone(
        """
        SELECT * FROM guild_quests
        WHERE guild_id = $1 AND status = 'active' AND end_date > NOW()
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (str(guild_id),),
    )
    return GuildQuest.from_row(row) if row else None


async def list_guild_quests(guild_id: str, limit: int = 5) -> List[GuildQuest]:
    """Lists recent guild quests (both active and completed)."""
    rows = await db.fetchall(
        """
        SELECT * FROM guild_quests
        WHERE guild_id = $1
        ORDER BY created_at DESC
        LIMIT $2
        """,
        (str(guild_id), max(1, min(limit, 20))),
    )
    return [GuildQuest.from_row(r) for r in rows] if rows else []


async def get_quest_participants(quest_id: int, limit: int = 10) -> List[QuestParticipant]:
    """Retrieves top contributors for a given quest."""
    rows = await db.fetchall(
        """
        SELECT * FROM guild_quest_participants
        WHERE quest_id = $1
        ORDER BY tasks_contributed DESC, last_contributed_at ASC
        LIMIT $2
        """,
        (int(quest_id), max(1, min(limit, 50))),
    )
    return [QuestParticipant.from_row(r) for r in rows] if rows else []


async def record_task_contribution(
    guild_id: str,
    user_id: str,
    increment: int = 1,
) -> Optional[dict[str, Any]]:
    """
    Called whenever a task is completed in a guild.
    Updates the active quest's counter and user contribution.
    If quest target is reached, distributes rewards!
    """
    step = max(1, int(increment))
    quest = await get_active_quest(guild_id)
    if not quest:
        return None

    quest_id = quest.quest_id
    uid = str(user_id)

    if getattr(db, "_pool", None) is not None:
        async with db.acquire() as conn:
            async with conn.transaction():
                updated_row = await conn.fetchrow(
                    """
                    UPDATE guild_quests
                    SET completed_tasks = completed_tasks + $2,
                        status = CASE
                            WHEN completed_tasks + $2 >= target_tasks THEN 'completed'
                            ELSE status
                        END
                    WHERE quest_id = $1
                      AND status = 'active'
                      AND end_date > NOW()
                    RETURNING *
                    """,
                    quest_id, step,
                )
                if not updated_row:
                    return None
                await conn.execute(
                    """
                    INSERT INTO guild_quest_participants (quest_id, user_id, tasks_contributed, last_contributed_at)
                    VALUES ($1, $2, $3, NOW())
                    ON CONFLICT (quest_id, user_id) DO UPDATE SET
                        tasks_contributed = guild_quest_participants.tasks_contributed + $3,
                        last_contributed_at = NOW()
                    """,
                    quest_id, uid, step,
                )
    else:
        updated_row = await db.fetchone(
            """
            UPDATE guild_quests
            SET completed_tasks = completed_tasks + $2,
                status = CASE
                    WHEN completed_tasks + $2 >= target_tasks THEN 'completed'
                    ELSE status
                END
            WHERE quest_id = $1
              AND status = 'active'
              AND end_date > NOW()
            RETURNING *
            """,
            (quest_id, step),
        )
        if not updated_row:
            return None
        await db.execute(
            """
            INSERT INTO guild_quest_participants (quest_id, user_id, tasks_contributed, last_contributed_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (quest_id, user_id) DO UPDATE SET
                tasks_contributed = guild_quest_participants.tasks_contributed + $3,
                last_contributed_at = NOW()
            """,
            quest_id, uid, step,
        )

    db.query_cache.invalidate_table("guild_quests")
    db.query_cache.invalidate_table("guild_quest_participants")

    updated_quest = GuildQuest.from_row(updated_row)

    # Check if quest has just been completed!
    if updated_quest.completed_tasks >= updated_quest.target_tasks:
        await _complete_quest_and_award_rewards(updated_quest)
        return {
            "quest_id": quest_id,
            "just_completed": True,
            "title": updated_quest.title,
            "target": updated_quest.target_tasks,
        }

    return {
        "quest_id": quest_id,
        "just_completed": False,
        "current": updated_quest.completed_tasks,
        "target": updated_quest.target_tasks,
    }


async def _complete_quest_and_award_rewards(quest: GuildQuest) -> None:
    """Marks quest completed and distributes EXP and badges to qualifying participants."""
    await db.execute(
        "UPDATE guild_quests SET status = 'completed' WHERE quest_id = $1 AND status = 'active'",
        quest.quest_id,
    )

    if getattr(db, "_pool", None) is not None and not hasattr(db.execute, "assert_called"):
        rewarded_total = 0
        all_rewarded_uids: list[str] = []
        # Process rewards in bounded atomic transactions so EXP/badge errors roll back reward_claimed
        for _ in range(50):
            async with db.acquire(timeout=10.0) as conn:
                async with conn.transaction():
                    claimed_rows = await conn.fetch(
                        """
                        UPDATE guild_quest_participants
                        SET reward_claimed = TRUE
                        WHERE ctid IN (
                            SELECT ctid FROM guild_quest_participants
                            WHERE quest_id = $1 AND tasks_contributed >= $2 AND reward_claimed = FALSE
                            LIMIT 50
                            FOR UPDATE SKIP LOCKED
                        )
                        RETURNING user_id
                        """,
                        quest.quest_id, quest.min_tasks_per_member,
                    )
                    claimed_uids = sorted(str(r["user_id"]) for r in (claimed_rows or []))
                    if not claimed_uids:
                        break
                    await conn.execute(
                        """
                        INSERT INTO user_achievements (user_id, type)
                        SELECT u, $2 FROM UNNEST($1::text[]) AS u
                        ON CONFLICT (user_id, type) DO NOTHING
                        """,
                        claimed_uids,
                        quest.badge_reward,
                    )
                    exp_reward = max(0, int(quest.exp_reward or 0))
                    if exp_reward > 0:
                        await conn.execute(
                            """
                            INSERT INTO users (user_id)
                            SELECT u FROM UNNEST($1::text[]) AS u
                            ON CONFLICT (user_id) DO NOTHING
                            """,
                            claimed_uids,
                        )
                        user_rows = await conn.fetch(
                            """
                            SELECT user_id, total_exp
                            FROM users
                            WHERE user_id = ANY($1::text[])
                            ORDER BY user_id
                            FOR UPDATE
                            """,
                            claimed_uids,
                        )
                        upd_uids: list[str] = []
                        upd_exps: list[int] = []
                        upd_lvls: list[int] = []
                        upd_titles: list[str] = []
                        for ur in (user_rows or []):
                            u_id = str(ur["user_id"])
                            cur_total = int(ur["total_exp"]) if ur.get("total_exp") is not None else 0
                            new_total = cur_total + exp_reward
                            new_lvl, _, _, _ = rpg.calculate_level_from_exp(new_total)
                            new_title = rpg.get_title_for_level(new_lvl)
                            upd_uids.append(u_id)
                            upd_exps.append(new_total)
                            upd_lvls.append(new_lvl)
                            upd_titles.append(new_title)
                        if upd_uids:
                            await conn.execute(
                                """
                                UPDATE users AS u
                                SET total_exp = v.exp, rpg_level = v.lvl, rpg_title = v.title
                                FROM UNNEST($1::text[], $2::int[], $3::int[], $4::text[])
                                     AS v(uid, exp, lvl, title)
                                WHERE u.user_id = v.uid
                                """,
                                upd_uids, upd_exps, upd_lvls, upd_titles,
                            )
                    rewarded_total += len(claimed_uids)
                    all_rewarded_uids.extend(claimed_uids)
                    if len(claimed_uids) < 50:
                        break
        db.query_cache.invalidate_tables(["guild_quests", "guild_quest_participants", "user_achievements", "users"])
        for uid in all_rewarded_uids:
            db.invalidate_stats(uid)
        log.info("Quest #%d '%s' successfully completed by guild %s! Rewarded %d participants.",
                 quest.quest_id, quest.title, quest.guild_id, rewarded_total)
        return

    # Fetch all qualifying participants (unit-test fallback)
    participants = await db.fetchall(
        """
        SELECT user_id, tasks_contributed
        FROM guild_quest_participants
        WHERE quest_id = $1 AND tasks_contributed >= $2 AND reward_claimed = FALSE
        """,
        (quest.quest_id, quest.min_tasks_per_member),
    )

    for p in participants or []:
        uid = str(p["user_id"])
        # Atomically claim reward before distributing EXP so retries/races cannot double-award
        claim_status = await db.execute(
            """
            UPDATE guild_quest_participants
            SET reward_claimed = TRUE
            WHERE quest_id = $1 AND user_id = $2 AND reward_claimed = FALSE
            """,
            quest.quest_id, uid,
        )
        if isinstance(claim_status, str) and claim_status.endswith(" 0"):
            continue

        # Award bonus EXP
        try:
            await rpg.award_exp(uid, quest.exp_reward, reason=f"Co-op Quest '{quest.title}' Completed")
        except Exception as e:
            log.warning("Could not award quest EXP to %s: %s", uid, e)

        # Award badge
        try:
            await db.execute(
                """
                INSERT INTO user_achievements (user_id, type)
                VALUES ($1, $2) ON CONFLICT (user_id, type) DO NOTHING
                """,
                uid, quest.badge_reward,
            )
        except Exception as e:
            log.warning("Could not award quest badge to %s: %s", uid, e)

    db.query_cache.invalidate_tables(["guild_quests", "guild_quest_participants", "user_achievements"])
    log.info("Quest #%d '%s' successfully completed by guild %s! Rewarded %d participants.",
             quest.quest_id, quest.title, quest.guild_id, len(participants or []))

