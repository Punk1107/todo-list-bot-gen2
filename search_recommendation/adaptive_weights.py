"""
search_recommendation/adaptive_weights.py — Adaptive Recommendation Re-Balancer (Gen 6.0 Feature 16)

Combines three Pure Python optimization engines:
  1. Multiplicative Weights Update (MWU): online weight re-balancing from Complete/Start/Skip feedback
  2. Thompson Sampling + UCB1 Multi-Armed Bandit (Feature 120): explores & exploits 4 strategy arms
     ('adaptive', 'wsjf', 'urgency', 'priority')
  3. WSJF Scoring (Feature 99): Weighted Shortest Job First (Cost of Delay / Job Size)
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import math
import random
from typing import Any, Mapping, Optional

from core.database import db
from search_recommendation.models import ScoreBreakdown, WeightConfig

log = logging.getLogger(__name__)

FACTOR_NAMES: tuple[str, ...] = ("priority", "urgency", "overdue", "age", "assignment", "status")
BANDIT_ARMS: tuple[str, ...] = ("adaptive", "wsjf", "urgency", "priority")

ACTION_REWARDS: dict[str, float] = {
    "complete": 1.0,
    "start":    0.6,
    "skip":    -0.5,
}


@dataclass(frozen=True)
class BanditArmStats:
    arm:           str
    alpha:         float   # Beta posterior successes + 1
    beta:          float   # Beta posterior failures + 1
    pulls:         int
    reward_sum:    float
    ucb1_score:    float
    thompson_mean: float


@dataclass(frozen=True)
class RebalanceProfile:
    user_id:        str
    weights:        WeightConfig
    wsjf_blend:     float
    feedback_count: int
    selected_arm:   str
    arms:           list[BanditArmStats] = field(default_factory=list)


# ─────────────────────────────────────────────────────────────────────────────
# 1. Feature 99: WSJF (Weighted Shortest Job First)
# ─────────────────────────────────────────────────────────────────────────────

def compute_wsjf_score(
    priority_raw: float,
    urgency_raw: float,
    overdue_raw: float,
    *,
    estimated_hours: Optional[float] = None,
    story_points: Optional[int] = None,
    half_saturation: float = 35.0,
) -> float:
    """
    Weighted Shortest Job First (Feature 99):
      Cost of Delay = 0.40 * priority + 0.35 * urgency + 0.25 * overdue  (0..100)
      Job Size      = max(0.5, estimated_hours or story_points or 2.0)
      WSJF_raw      = Cost of Delay / Job Size
      WSJF_norm     = 100 * WSJF_raw / (WSJF_raw + half_saturation)     (0..100)
    """
    cod = 0.40 * max(0.0, float(priority_raw)) + 0.35 * max(0.0, float(urgency_raw)) + 0.25 * max(0.0, float(overdue_raw))
    if estimated_hours is not None and float(estimated_hours) > 0:
        job_size = max(0.5, float(estimated_hours))
    elif story_points is not None and int(story_points) > 0:
        job_size = max(0.5, float(story_points))
    else:
        job_size = 2.0

    raw_wsjf = cod / job_size
    norm = 100.0 * raw_wsjf / (raw_wsjf + max(1.0, float(half_saturation)))
    return round(max(0.0, min(100.0, norm)), 2)


# ─────────────────────────────────────────────────────────────────────────────
# 2. Multiplicative Weights Update (MWU)
# ─────────────────────────────────────────────────────────────────────────────

def mwu_update_weights(
    current: WeightConfig,
    factor_scores: Mapping[str, float],
    reward: float,
    *,
    eta: float = 0.15,
    min_weight: float = 0.03,
) -> WeightConfig:
    """
    Multiplicative Weights Update (MWU) on the 6-dimensional probability simplex:
      w_k' = w_k * exp(eta * reward * (s_k / 100))
    Normalized with strict floor `min_weight` so no factor ever collapses to zero
    and sum(w_k) == 1.000000 (satisfies WeightConfig validation).
    """
    cur_map = {
        "priority":   current.priority,
        "urgency":    current.urgency,
        "overdue":    current.overdue,
        "age":        current.age,
        "assignment": current.assignment,
        "status":     current.status,
    }
    s_norms = {
        k: max(0.0, min(1.0, float(factor_scores.get(k, 50.0)) / 100.0))
        for k in FACTOR_NAMES
    }
    mean_s = sum(s_norms.values()) / float(len(FACTOR_NAMES))

    raw_updated: dict[str, float] = {}
    for k in FACTOR_NAMES:
        delta = eta * float(reward) * (s_norms[k] - mean_s)
        raw_updated[k] = cur_map[k] * math.exp(max(-1.0, min(1.0, delta)))

    # Project onto simplex with exact lower bound `min_weight` (no drift toward uniform)
    raw_sum = sum(raw_updated.values()) or 1.0
    proj = {k: raw_updated[k] / raw_sum for k in FACTOR_NAMES}
    for _ in range(len(FACTOR_NAMES)):
        pinned = {k for k, v in proj.items() if v <= min_weight}
        if not pinned:
            break
        free = [k for k in FACTOR_NAMES if k not in pinned]
        if not free:
            break
        remaining_mass = max(0.0, 1.0 - min_weight * len(pinned))
        free_sum = sum(proj[k] for k in free) or 1.0
        for k in pinned:
            proj[k] = min_weight
        for k in free:
            proj[k] = remaining_mass * (proj[k] / free_sum)

    final_map = {k: round(proj[k], 4) for k in FACTOR_NAMES}
    # Absorb tiny rounding residual into the largest weight so sum == 1.0 exactly
    residual = round(1.0 - sum(final_map.values()), 4)
    top_k = max(FACTOR_NAMES, key=lambda k: final_map[k])
    final_map[top_k] = round(final_map[top_k] + residual, 4)

    return WeightConfig(**final_map)


# ─────────────────────────────────────────────────────────────────────────────
# 3. Feature 120: Thompson Sampling + UCB1 Multi-Armed Bandit
# ─────────────────────────────────────────────────────────────────────────────

def _default_bandit_state() -> dict[str, dict[str, float]]:
    return {
        arm: {"alpha": 1.0, "beta": 1.0, "pulls": 0.0, "reward_sum": 0.0}
        for arm in BANDIT_ARMS
    }


def _parse_bandit_state(raw: Any) -> dict[str, dict[str, float]]:
    state = _default_bandit_state()
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    if isinstance(raw, dict):
        for arm in BANDIT_ARMS:
            entry = raw.get(arm)
            if isinstance(entry, dict):
                state[arm] = {
                    "alpha": max(1.0, float(entry.get("alpha", 1.0))),
                    "beta": max(1.0, float(entry.get("beta", 1.0))),
                    "pulls": max(0.0, float(entry.get("pulls", 0.0))),
                    "reward_sum": float(entry.get("reward_sum", 0.0)),
                }
    return state


def update_bandit_state(state: dict[str, dict[str, float]], arm: str, reward: float) -> dict[str, dict[str, float]]:
    """Update Beta posterior (Thompson Sampling) and empirical reward sum (UCB1)."""
    out = _parse_bandit_state(state)
    target = arm if arm in out else "adaptive"
    entry = out[target]
    # Map reward in [-0.5, 1.0] -> success probability increment in [0.0, 1.0]
    norm_r = max(0.0, min(1.0, (float(reward) + 0.5) / 1.5))
    entry["alpha"] = round(entry["alpha"] + norm_r, 4)
    entry["beta"] = round(entry["beta"] + (1.0 - norm_r), 4)
    entry["pulls"] = round(entry["pulls"] + 1.0, 1)
    entry["reward_sum"] = round(entry["reward_sum"] + norm_r, 4)
    return out


def select_bandit_arm(
    state: dict[str, dict[str, float]],
    *,
    seed: Optional[int] = None,
) -> tuple[str, list[BanditArmStats]]:
    """
    Evaluate all 4 arms using both Thompson Sampling (Beta posterior draw) and
    UCB1 upper confidence bound, returning the winning arm + full diagnostics.
    """
    parsed = _parse_bandit_state(state)
    total_pulls = max(1.0, sum(e["pulls"] for e in parsed.values()))
    rng = random.Random(seed)

    stats: list[BanditArmStats] = []
    best_arm = "adaptive"
    best_draw = -1.0

    for arm in BANDIT_ARMS:
        e = parsed[arm]
        pulls = int(e["pulls"])
        a, b = e["alpha"], e["beta"]
        t_mean = a / (a + b)
        if pulls == 0:
            ucb = 1.0 + math.sqrt(2.0 * math.log(total_pulls + 1.0))
        else:
            emp_mean = e["reward_sum"] / float(pulls)
            ucb = emp_mean + math.sqrt(2.0 * math.log(total_pulls + 1.0) / float(pulls))

        ts_sample = rng.betavariate(a, b)
        # Blended Thompson + UCB tie-breaker
        combined = 0.70 * ts_sample + 0.30 * min(1.5, ucb)
        if combined > best_draw:
            best_draw = combined
            best_arm = arm

        stats.append(
            BanditArmStats(
                arm=arm,
                alpha=round(a, 2),
                beta=round(b, 2),
                pulls=pulls,
                reward_sum=round(e["reward_sum"], 2),
                ucb1_score=round(ucb, 3),
                thompson_mean=round(t_mean, 3),
            )
        )

    return best_arm, stats


# ─────────────────────────────────────────────────────────────────────────────
# 4. PostgreSQL Persistence & Feedback Orchestration
# ─────────────────────────────────────────────────────────────────────────────

async def get_user_rebalance_profile(user_id: str, *, seed: Optional[int] = None) -> RebalanceProfile:
    """Fetch user's personalized MWU WeightConfig + Bandit state (falls back to defaults)."""
    uid = str(user_id)
    row = await db.afetchone(
        """SELECT priority, urgency, overdue, age, assignment, status,
                  wsjf_blend, bandit_state, feedback_count
           FROM user_recommendation_weights
           WHERE user_id = $1""",
        (uid,),
    )
    if not row:
        default_w = WeightConfig.default()
        arm, arm_stats = select_bandit_arm(_default_bandit_state(), seed=seed)
        return RebalanceProfile(
            user_id=uid,
            weights=default_w,
            wsjf_blend=0.15,
            feedback_count=0,
            selected_arm=arm,
            arms=arm_stats,
        )

    vals = {k: float(row.get(k) or 0.0) for k in FACTOR_NAMES}
    s = sum(vals.values()) or 1.0
    norm = {k: round(vals[k] / s, 4) for k in FACTOR_NAMES}
    res = round(1.0 - sum(norm.values()), 4)
    top_k = max(FACTOR_NAMES, key=lambda k: norm[k])
    norm[top_k] = round(norm[top_k] + res, 4)

    w = WeightConfig(**norm)
    b_state = _parse_bandit_state(row.get("bandit_state"))
    arm, arm_stats = select_bandit_arm(b_state, seed=seed)
    return RebalanceProfile(
        user_id=uid,
        weights=w,
        wsjf_blend=round(max(0.0, min(0.5, float(row.get("wsjf_blend") or 0.15))), 3),
        feedback_count=int(row.get("feedback_count") or 0),
        selected_arm=arm,
        arms=arm_stats,
    )


async def record_recommendation_feedback(
    user_id: str,
    task_id: Optional[int],
    action: str,
    factor_scores: Mapping[str, float],
    *,
    arm_name: str = "adaptive",
) -> RebalanceProfile:
    """
    Log explicit user feedback ('complete', 'start', 'skip') and update the user's
    WeightConfig via MWU + Multi-Armed Bandit posterior in PostgreSQL.
    """
    uid = str(user_id)
    act = action.lower().strip()
    if act not in ACTION_REWARDS:
        raise ValueError(f"Unsupported feedback action: {action}")
    reward = ACTION_REWARDS[act]

    row = await db.afetchone(
        """SELECT priority, urgency, overdue, age, assignment, status,
                  wsjf_blend, bandit_state, feedback_count
           FROM user_recommendation_weights
           WHERE user_id = $1""",
        (uid,),
    )
    if row:
        vals = {k: float(row.get(k) or 0.0) for k in FACTOR_NAMES}
        s = sum(vals.values()) or 1.0
        norm = {k: round(vals[k] / s, 4) for k in FACTOR_NAMES}
        res = round(1.0 - sum(norm.values()), 4)
        top_k = max(FACTOR_NAMES, key=lambda k: norm[k])
        norm[top_k] = round(norm[top_k] + res, 4)
        cur_w = WeightConfig(**norm)
        b_state = _parse_bandit_state(row.get("bandit_state"))
        wsjf_blend = float(row.get("wsjf_blend") or 0.15)
        fb_count = int(row.get("feedback_count") or 0)
    else:
        cur_w = WeightConfig.default()
        b_state = _default_bandit_state()
        wsjf_blend = 0.15
        fb_count = 0

    new_w = mwu_update_weights(cur_w, factor_scores, reward)
    new_b_state = update_bandit_state(b_state, arm_name, reward)
    new_fb_count = fb_count + 1

    # Gently nudge wsjf_blend when user responds strongly to WSJF-arm picks
    if arm_name == "wsjf":
        wsjf_blend = round(max(0.05, min(0.45, wsjf_blend + 0.03 * reward)), 3)

    await db.aexecute(
        """INSERT INTO recommendation_feedback (user_id, task_id, action, reward, factor_snapshot, arm_name)
           VALUES ($1, $2, $3, $4, $5::jsonb, $6)""",
        (uid, task_id, act, reward, json.dumps(dict(factor_scores)), arm_name),
    )
    await db.aexecute(
        """INSERT INTO user_recommendation_weights
               (user_id, priority, urgency, overdue, age, assignment, status,
                wsjf_blend, bandit_state, feedback_count, updated_at)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10, NOW())
           ON CONFLICT (user_id) DO UPDATE SET
               priority = EXCLUDED.priority,
               urgency = EXCLUDED.urgency,
               overdue = EXCLUDED.overdue,
               age = EXCLUDED.age,
               assignment = EXCLUDED.assignment,
               status = EXCLUDED.status,
               wsjf_blend = EXCLUDED.wsjf_blend,
               bandit_state = EXCLUDED.bandit_state,
               feedback_count = EXCLUDED.feedback_count,
               updated_at = NOW()""",
        (
            uid,
            new_w.priority, new_w.urgency, new_w.overdue,
            new_w.age, new_w.assignment, new_w.status,
            wsjf_blend, json.dumps(new_b_state), new_fb_count,
        ),
    )
    db.query_cache.invalidate_tables(["user_recommendation_weights", "recommendation_feedback"])

    arm, arm_stats = select_bandit_arm(new_b_state)
    return RebalanceProfile(
        user_id=uid,
        weights=new_w,
        wsjf_blend=wsjf_blend,
        feedback_count=new_fb_count,
        selected_arm=arm,
        arms=arm_stats,
    )


async def reset_user_weights(user_id: str) -> RebalanceProfile:
    """Reset user's personalized weights and bandit state back to balanced defaults."""
    uid = str(user_id)
    await db.aexecute("DELETE FROM user_recommendation_weights WHERE user_id = $1", (uid,))
    db.query_cache.invalidate_table("user_recommendation_weights")
    return await get_user_rebalance_profile(uid)


def extract_factor_snapshot(breakdown: ScoreBreakdown) -> dict[str, float]:
    """Serialize ScoreBreakdown raw scores into dict for MWU feedback updates."""
    return {
        "priority":   breakdown.priority.raw_score,
        "urgency":    breakdown.urgency.raw_score,
        "overdue":    breakdown.overdue.raw_score,
        "age":        breakdown.age.raw_score,
        "assignment": breakdown.assignment.raw_score,
        "status":     breakdown.status.raw_score,
        "wsjf":       breakdown.wsjf_score,
    }
