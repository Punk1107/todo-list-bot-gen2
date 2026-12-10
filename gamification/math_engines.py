"""
gamification/math_engines.py — Pure Python Mathematical Engines for Gen 6.0 Pillar 7.

Implements:
  - Feature 114a: Logistic Sigmoid Anti-Inflation Curve for Focus Coins Economy
  - Feature 123:  Shapley Value Cooperative Reward Allocator (exact for n<=8, deterministic MC for n>8)
  - Feature 113:  Wilson Score Lower Bound (z=1.96) for Fair Seasonal League Ranking
  - Feature 114b: Mark Glickman's Glicko-2 Rating System for Opt-In Productivity Duels

100% Python stdlib — zero numpy/scipy external dependencies.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import random
from typing import Mapping


# ── Feature 114a: Logistic Sigmoid Anti-Inflation Curve ───────────────────────

def anti_inflation_multiplier(
    earned_today: float,
    *,
    soft_cap: float = 250.0,
    min_mult: float = 0.20,
    steepness: float = 0.015,
) -> float:
    """
    Smooth Logistic Sigmoid dampening curve:
      M(c) = min_mult + (1 - min_mult) / (1 + exp(steepness * (c - soft_cap)))
    Returns multiplier in [min_mult, 1.0].
    """
    c = max(0.0, float(earned_today))
    m_min = max(0.05, min(0.95, float(min_mult)))
    z = max(-40.0, min(40.0, float(steepness) * (c - float(soft_cap))))
    mult = m_min + (1.0 - m_min) / (1.0 + math.exp(z))
    return round(max(m_min, min(1.0, mult)), 4)


def apply_anti_inflation_coins(base_coins: int, earned_today: int) -> tuple[int, float]:
    """Apply Logistic Sigmoid dampening to base Focus Coins reward. Returns (final_coins, multiplier)."""
    base = max(0, int(base_coins))
    if base == 0:
        return 0, 1.0
    mult = anti_inflation_multiplier(earned_today)
    return max(1, int(round(base * mult))), mult


# ── Feature 123: Shapley Value Cooperative Reward Allocator ───────────────────

def compute_shapley_shares(
    contributions: Mapping[str, float],
    total_pool: float,
    *,
    synergy_gamma: float = 0.15,
    mc_samples: int = 400,
) -> dict[str, float]:
    """
    Allocate `total_pool` across cooperative participants using Shapley Value on a
    supermodular teamwork characteristic function:
      v(S) = sum_{i in S} w_i + synergy_gamma * (|S| - 1) * min_{i in S} w_i   (|S| >= 2)
      v({i}) = w_i,  v(empty) = 0

    - Uses exact subset marginal enumeration for n <= 8 (O(n * 2^n), < 1ms).
    - Uses deterministic seeded permutation sampling for n > 8.
    - Strictly satisfies Efficiency (sum of shares == total_pool) & Symmetry.
    """
    clean = {str(k): max(0.0, float(v)) for k, v in contributions.items() if float(v) > 0.0}
    if not clean or total_pool <= 0.0:
        return {}
    players = sorted(clean.keys())
    n = len(players)
    if n == 1:
        return {players[0]: round(float(total_pool), 2)}

    weights = [clean[p] for p in players]

    def _coalition_val(indices: list[int]) -> float:
        m = len(indices)
        if m == 0:
            return 0.0
        s = sum(weights[i] for i in indices)
        if m == 1:
            return s
        return s + synergy_gamma * (m - 1) * min(weights[i] for i in indices)

    phi = [0.0] * n
    if n <= 8:
        fact = [math.factorial(k) for k in range(n + 1)]
        denom = float(fact[n])
        for i in range(n):
            others = [j for j in range(n) if j != i]
            # Enumerate all 2^(n-1) subsets of others
            for mask in range(1 << (n - 1)):
                subset = [others[b] for b in range(n - 1) if (mask >> b) & 1]
                s_len = len(subset)
                weight_coeff = (fact[s_len] * fact[n - s_len - 1]) / denom
                marginal = _coalition_val(subset + [i]) - _coalition_val(subset)
                phi[i] += weight_coeff * marginal
    else:
        rng = random.Random(20261210)
        order = list(range(n))
        for _ in range(mc_samples):
            rng.shuffle(order)
            running: list[int] = []
            prev_v = 0.0
            for idx in order:
                running.append(idx)
                cur_v = _coalition_val(running)
                phi[idx] += (cur_v - prev_v) / mc_samples
                prev_v = cur_v

    phi_sum = sum(phi)
    if phi_sum <= 1e-12:
        eq = round(float(total_pool) / n, 2)
        return {p: eq for p in players}

    # Normalize exactly to total_pool
    raw_shares = {players[i]: (phi[i] / phi_sum) * float(total_pool) for i in range(n)}
    rounded = {p: round(val, 2) for p, val in raw_shares.items()}
    # Correct any 0.01 rounding drift on top contributor so sum == total_pool
    drift = round(float(total_pool) - sum(rounded.values()), 2)
    if abs(drift) > 0:
        top_p = max(players, key=lambda p: (raw_shares[p], p))
        rounded[top_p] = round(rounded[top_p] + drift, 2)
    return rounded


# ── Feature 113: Wilson Score Lower Bound ─────────────────────────────────────

def wilson_lower_bound(successes: float, total: float, *, z: float = 1.96) -> float:
    """
    Wilson Score Lower Bound (95% CI when z=1.96) in [0.0, 1.0].
    Fairly balances consistency ratio against sample volume so 1/1 never outranks 20/20.
    """
    n = float(total)
    if n <= 0.0:
        return 0.0
    p = max(0.0, min(1.0, float(successes) / n))
    z2 = z * z
    denom = 1.0 + z2 / n
    center = p + z2 / (2.0 * n)
    margin = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)
    return round(max(0.0, min(1.0, (center - margin) / denom)), 6)


# ── Feature 114b: Mark Glickman's Glicko-2 Rating System ──────────────────────

_GLICKO2_SCALE = 173.7178


@dataclass(frozen=True)
class Glicko2Rating:
    rating: float = 1500.0
    rd: float = 350.0
    volatility: float = 0.06


def _g(phi: float) -> float:
    return 1.0 / math.sqrt(1.0 + 3.0 * (phi * phi) / (math.pi * math.pi))


def _e(mu: float, mu_j: float, phi_j: float) -> float:
    z = max(-40.0, min(40.0, -_g(phi_j) * (mu - mu_j)))
    return 1.0 / (1.0 + math.exp(z))


def update_glicko2_single_match(
    player: Glicko2Rating,
    opponent: Glicko2Rating,
    score: float,  # 1.0 = win, 0.5 = draw, 0.0 = loss
    *,
    tau: float = 0.5,
) -> Glicko2Rating:
    """
    Full Mark Glickman Glicko-2 rating update for a single head-to-head match.
    """
    mu = (player.rating - 1500.0) / _GLICKO2_SCALE
    phi = max(0.05, player.rd / _GLICKO2_SCALE)
    sigma = max(0.01, min(0.5, player.volatility))

    mu_j = (opponent.rating - 1500.0) / _GLICKO2_SCALE
    phi_j = max(0.05, opponent.rd / _GLICKO2_SCALE)

    g_j = _g(phi_j)
    e_j = _e(mu, mu_j, phi_j)

    v = 1.0 / max(1e-9, (g_j * g_j) * e_j * (1.0 - e_j))
    delta = v * g_j * (float(score) - e_j)

    # Illinois root-finding for new volatility sigma'
    a = math.log(sigma * sigma)
    tau2 = tau * tau

    def _f(x: float) -> float:
        ex = math.exp(x)
        denom1 = 2.0 * ((phi * phi + v + ex) ** 2)
        return (ex * (delta * delta - phi * phi - v - ex)) / denom1 - (x - a) / tau2

    big_a = a
    if delta * delta > phi * phi + v:
        big_b = math.log(delta * delta - phi * phi - v)
    else:
        k = 1
        while _f(a - k * tau) < 0 and k < 20:
            k += 1
        big_b = a - k * tau

    fa = _f(big_a)
    fb = _f(big_b)
    for _ in range(40):
        if abs(big_b - big_a) <= 1e-6:
            break
        big_c = big_a + (big_a - big_b) * fa / (fb - fa) if abs(fb - fa) > 1e-12 else (big_a + big_b) / 2.0
        fc = _f(big_c)
        if fc * fb <= 0:
            big_a, fa = big_b, fb
        else:
            fa *= 0.5
        big_b, fb = big_c, fc

    new_sigma = math.exp(big_a / 2.0)
    phi_star = math.sqrt(phi * phi + new_sigma * new_sigma)
    new_phi = 1.0 / math.sqrt(1.0 / (phi_star * phi_star) + 1.0 / v)
    new_mu = mu + (new_phi * new_phi) * g_j * (float(score) - e_j)

    new_rating = round(1500.0 + _GLICKO2_SCALE * new_mu, 1)
    new_rd = round(max(30.0, min(350.0, _GLICKO2_SCALE * new_phi)), 1)
    return Glicko2Rating(
        rating=new_rating,
        rd=new_rd,
        volatility=round(max(0.01, min(0.5, new_sigma)), 5),
    )
