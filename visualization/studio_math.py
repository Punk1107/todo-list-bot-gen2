"""
visualization/studio_math.py — Pure Python Mathematical Engines for Gen 6.0 Pillar 8.

Implements:
  - Feature 99:  WSJF (Weighted Shortest Job First) Task Prioritization Score
  - Feature 131: 2D Pareto Frontier (Non-Dominated Optimal Task Set)
  - Feature 102: Little's Law Optimal WIP Limit (L = lambda * W)
  - Feature 107: Jain's Fairness Index & Gini Coefficient for Team Workload Balance

100% Python stdlib — zero numpy/scipy external dependencies.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping, Optional, Sequence


# ── Feature 99: WSJF (Weighted Shortest Job First) ────────────────────────────

def compute_wsjf_score(
    priority: int,
    *,
    hours_until_due: Optional[float] = None,
    estimated_hours: Optional[float] = None,
) -> float:
    """
    Compute WSJF = Cost_of_Delay / Job_Size:
      - Value + Risk base = 1 + clamp(priority, 0, 7)
      - Time Criticality multiplier:
          overdue (<= 0h): 2.5x
          <= 24h:          2.0x
          <= 72h:          1.5x
          <= 168h:         1.2x
          else:            1.0x
      - Job Size = max(0.5, estimated_hours or 2.0)
    """
    prio = max(0, min(7, int(priority)))
    if hours_until_due is None:
        urg_mult = 1.0
    elif hours_until_due <= 0.0:
        urg_mult = 2.5
    elif hours_until_due <= 24.0:
        urg_mult = 2.0
    elif hours_until_due <= 72.0:
        urg_mult = 1.5
    elif hours_until_due <= 168.0:
        urg_mult = 1.2
    else:
        urg_mult = 1.0

    cost_of_delay = (1.0 + prio) * urg_mult
    job_size = max(0.5, float(estimated_hours) if (estimated_hours is not None and float(estimated_hours) > 0) else 2.0)
    return round(cost_of_delay / job_size, 3)


def urgency_score_from_deadline(
    deadline: Optional[datetime],
    *,
    now: Optional[datetime] = None,
) -> tuple[float, Optional[float]]:
    """Return (urgency_score in [0, 100], hours_until_due)."""
    if deadline is None:
        return 20.0, None
    ts = now or datetime.now(timezone.utc)
    dl = deadline if deadline.tzinfo is not None else deadline.replace(tzinfo=timezone.utc)
    hours_left = (dl - ts).total_seconds() / 3600.0
    if hours_left <= 0.0:
        return 100.0, hours_left
    if hours_left <= 24.0:
        return round(95.0 - (hours_left / 24.0) * 15.0, 2), hours_left
    if hours_left <= 168.0:
        return round(80.0 - ((hours_left - 24.0) / 144.0) * 40.0, 2), hours_left
    return max(10.0, round(40.0 - min(30.0, (hours_left - 168.0) / 24.0), 2)), hours_left


# ── Feature 131: 2D Pareto Frontier (Non-Dominated Optimal Set) ───────────────

def compute_pareto_frontier(
    points: Mapping[int, tuple[float, float]],
) -> set[int]:
    """
    Identify the 2D Pareto Frontier (maximization on both axes x=Importance/WSJF, y=Urgency).
    Point A dominates B iff A.x >= B.x and A.y >= B.y with at least one strict inequality.
    Returns set of item IDs lying on the non-dominated Pareto Frontier.
    """
    items = [(k, float(x), float(y)) for k, (x, y) in points.items()]
    if not items:
        return set()

    frontier: set[int] = set()
    for kid, x, y in items:
        dominated = False
        for oid, ox, oy in items:
            if oid == kid:
                continue
            if ox >= x and oy >= y and (ox > x or oy > y):
                dominated = True
                break
        if not dominated:
            frontier.add(kid)
    return frontier


# ── Feature 102: Little's Law Optimal WIP Limit ───────────────────────────────

@dataclass(frozen=True)
class LittlesLawWip:
    throughput_per_day: float   # lambda (tasks/day)
    avg_cycle_days: float       # W (days)
    raw_wip: float              # L = lambda * W
    recommended_wip: int        # clamped integer [2, 20]


def compute_littles_law_wip(
    completed_last_30d: int,
    avg_cycle_hours: float,
    *,
    window_days: int = 30,
    min_wip: int = 2,
    max_wip: int = 20,
) -> LittlesLawWip:
    """
    Little's Law: L = lambda * W
      lambda = completed_last_30d / window_days
      W      = avg_cycle_hours / 24.0
    Provides a sensible team WIP floor (`min_wip=2`) when history is sparse.
    """
    lam = max(0.0, float(completed_last_30d) / max(1, int(window_days)))
    w_days = max(0.1, float(avg_cycle_hours) / 24.0) if avg_cycle_hours > 0 else 1.5
    raw_l = lam * w_days
    rec = max(min_wip, min(max_wip, int(round(raw_l)) if raw_l >= 1.0 else min_wip))
    return LittlesLawWip(
        throughput_per_day=round(lam, 3),
        avg_cycle_days=round(w_days, 2),
        raw_wip=round(raw_l, 2),
        recommended_wip=rec,
    )


# ── Feature 107: Jain's Fairness Index & Gini Coefficient ─────────────────────

@dataclass(frozen=True)
class WorkloadFairnessStats:
    jain_index: float       # [1/n, 1.0] (1.0 = perfectly balanced)
    gini_coeff: float       # [0.0, 1.0] (0.0 = perfectly equal)
    balance_label: str      # Balanced | Moderate Skew | Over-Concentrated


def compute_workload_fairness(loads: Sequence[float]) -> WorkloadFairnessStats:
    """
    Compute Jain's Fairness Index J and Gini Coefficient G over team member load ratios.
    """
    vals = [max(0.0, float(x)) for x in loads]
    n = len(vals)
    if n == 0:
        return WorkloadFairnessStats(jain_index=1.0, gini_coeff=0.0, balance_label="Balanced")
    if n == 1:
        return WorkloadFairnessStats(jain_index=1.0, gini_coeff=0.0, balance_label="Balanced")

    total = sum(vals)
    sum_sq = sum(v * v for v in vals)
    if total <= 1e-12 or sum_sq <= 1e-12:
        return WorkloadFairnessStats(jain_index=1.0, gini_coeff=0.0, balance_label="Balanced")

    jain = (total * total) / (n * sum_sq)
    jain = max(0.0, min(1.0, jain))

    # Exact Gini: sum_i sum_j |x_i - x_j| / (2 * n^2 * mean) = sum_i sum_j |x_i - x_j| / (2 * n * total)
    abs_diff_sum = 0.0
    for i in range(n):
        xi = vals[i]
        for j in range(n):
            abs_diff_sum += abs(xi - vals[j])
    gini = abs_diff_sum / (2.0 * n * total)
    gini = max(0.0, min(1.0, gini))

    if jain >= 0.85 and gini <= 0.20:
        label = "Balanced"
    elif jain >= 0.65 and gini <= 0.35:
        label = "Moderate Skew"
    else:
        label = "Over-Concentrated"

    return WorkloadFairnessStats(
        jain_index=round(jain, 4),
        gini_coeff=round(gini, 4),
        balance_label=label,
    )
