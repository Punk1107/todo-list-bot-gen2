"""
goals_habits/math_stats.py — Pure Python Statistical Engines for Gen 6.0 Pillar 6.

Implements:
  - Feature 112: OLS Linear Regression Trajectory & Target Hit Date Forecasting
  - Feature 129: Exact Spearman Rank Correlation (ρ) with Average-Rank Tie Handling

100% Python stdlib — zero numpy/scipy external dependencies.
"""
from __future__ import annotations

from datetime import date, timedelta
import math
from typing import Sequence

from goals_habits.models import OlsTrajectory


# ── Feature 112: OLS Linear Regression Trajectory ─────────────────────────────

def compute_ols_trajectory(
    points: Sequence[tuple[float, float]],
    *,
    start_date: date,
    end_date: date,
    today: date,
    current_pct: float,
) -> OlsTrajectory:
    """
    Fit Ordinary Least Squares (OLS) on progress history points (day_offset, progress_pct).
    Computes slope (%/day), intercept, R², projected % at end_date, estimated hit date,
    and pace classification (Ahead / On Track / At Risk / Off Track).
    """
    total_days = max(1, (end_date - start_date).days)
    elapsed_days = max(0, min(total_days, (today - start_date).days))
    expected_now = round((elapsed_days / total_days) * 100.0, 1)

    cur = max(0.0, min(100.0, float(current_pct)))
    pts = [(float(x), float(y)) for x, y in points]
    n = len(pts)

    if n >= 2:
        mean_x = sum(x for x, _ in pts) / n
        mean_y = sum(y for _, y in pts) / n
        sxx = sum((x - mean_x) ** 2 for x, _ in pts)
        sxy = sum((x - mean_x) * (y - mean_y) for x, y in pts)
        syy = sum((y - mean_y) ** 2 for _, y in pts)

        if sxx > 1e-12:
            slope = sxy / sxx
            intercept = mean_y - slope * mean_x
            if syy > 1e-12:
                ss_res = sum((y - (intercept + slope * x)) ** 2 for x, y in pts)
                r2 = max(0.0, min(1.0, 1.0 - (ss_res / syy)))
            else:
                r2 = 1.0
        else:
            slope = cur / max(1.0, float(elapsed_days))
            intercept = 0.0
            r2 = 0.0
    else:
        # Fallback to linear pace from Day 0 -> Today when < 2 history snapshots exist
        slope = cur / max(1.0, float(elapsed_days)) if elapsed_days > 0 else 0.0
        intercept = 0.0
        r2 = 0.0

    projected_end = max(0.0, min(150.0, intercept + slope * total_days))
    if n < 2 and elapsed_days == 0:
        projected_end = cur

    est_hit: date | None = None
    if cur >= 100.0:
        est_hit = today
    elif slope > 1e-6:
        days_to_100 = (100.0 - intercept) / slope
        if 0.0 <= days_to_100 <= 3650.0:
            est_hit = start_date + timedelta(days=int(math.ceil(days_to_100)))

    # Classify pace status
    if cur >= 100.0 or (projected_end >= 105.0 and cur >= expected_now):
        status = "Ahead"
    elif projected_end >= 90.0 or cur >= expected_now - 8.0:
        status = "On Track"
    elif projected_end >= 65.0 or cur >= expected_now - 22.0:
        status = "At Risk"
    else:
        status = "Off Track"

    return OlsTrajectory(
        slope_per_day=round(slope, 3),
        intercept=round(intercept, 2),
        r_squared=round(r2, 4),
        projected_end_pct=round(projected_end, 1),
        expected_now_pct=expected_now,
        status=status,
        estimated_hit_date=est_hit,
        sample_count=n,
    )


# ── Feature 129: Spearman Rank Correlation (ρ) ────────────────────────────────

def _average_ranks(values: Sequence[float]) -> list[float]:
    """Compute 1-based fractional ranks with exact average-rank handling for ties."""
    n = len(values)
    indexed = sorted(enumerate(values), key=lambda kv: kv[1])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        avg_rank = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[indexed[k][0]] = avg_rank
        i = j + 1
    return ranks


def compute_spearman_rho(xs: Sequence[float], ys: Sequence[float]) -> float:
    """
    Compute exact Spearman Rank Correlation ρ = Pearson(rank(X), rank(Y)) in [-1.0, +1.0].
    Returns 0.0 gracefully when fewer than 3 paired observations or either series is constant.
    """
    n = min(len(xs), len(ys))
    if n < 3:
        return 0.0

    rx = _average_ranks([float(v) for v in xs[:n]])
    ry = _average_ranks([float(v) for v in ys[:n]])

    mx = sum(rx) / n
    my = sum(ry) / n
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    vx = sum((a - mx) ** 2 for a in rx)
    vy = sum((b - my) ** 2 for b in ry)

    denom = math.sqrt(vx * vy)
    if denom <= 1e-12:
        return 0.0
    rho = cov / denom
    return round(max(-1.0, min(1.0, rho)), 4)


def classify_correlation_strength(rho: float) -> str:
    if rho >= 0.50:
        return "Strong Positive"
    if rho >= 0.25:
        return "Moderate Positive"
    if rho <= -0.25:
        return "Negative"
    return "Neutral"
