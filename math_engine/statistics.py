"""
math_engine/statistics.py — Pure-Python Statistical Survival, Probability, Entropy & Drift Engines
(Gen 6.0 Pillar 14: Features 101, 106, 114, 115, 122, 129 & Bonus Feature 134).

100% Python stdlib (`math`, `statistics`) — ZERO numpy/scipy dependencies:
  - Feature 101: PERT 3-Point Probabilistic Critical Path (math.erf)
  - Feature 106: Normalized Shannon Entropy Context-Switching Fragmentation Index
  - Feature 114: Classical Elo Rating + Logistic Sigmoid Anti-Inflation Reward Curve
  - Feature 115: Ebbinghaus Forgetting Curve & Wiki Staleness Radar
  - Feature 122: Kaplan–Meier Survival Analysis & Weibull Hazard Function (48h Risk)
  - Feature 129: Spearman Rank Correlation + Exact t-Statistic Significance Screener
  - Feature 134: Distribution-Free 2-Sample Kolmogorov–Smirnov & 1D Wasserstein Drift
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Mapping, Optional, Sequence


# ── Feature 101: PERT 3-Point Probabilistic Critical Path (math.erf) ──────────

@dataclass(frozen=True)
class PertCriticalPathReport:
    mean_hours: float
    std_hours: float
    deadline_hours: float
    z_score: float
    on_time_probability: float    # P(T <= D) in [0, 1]


def pert_critical_path_probability(
    tasks_omp: Sequence[tuple[float, float, float]],
    deadline_hours: float,
) -> PertCriticalPathReport:
    """
    Feature 101 exact formula:
      mu_i = (O_i + 4*M_i + P_i) / 6,   sigma_i = (P_i - O_i) / 6
      Z = (D - sum(mu_i)) / sqrt(sum(sigma_i^2))
      P(T <= D) = 0.5 * (1 + erf(Z / sqrt(2)))
    """
    if not tasks_omp:
        return PertCriticalPathReport(0.0, 0.0, float(deadline_hours), 0.0, 1.0)

    total_mu = 0.0
    total_var = 0.0
    for o, m, p in tasks_omp:
        o_v, m_v, p_v = float(o), float(m), float(p)
        lo, hi = min(o_v, m_v, p_v), max(o_v, m_v, p_v)
        mu = (lo + 4.0 * m_v + hi) / 6.0
        sigma = (hi - lo) / 6.0
        total_mu += mu
        total_var += sigma * sigma

    total_std = math.sqrt(total_var)
    d_val = float(deadline_hours)
    if total_std <= 1e-9:
        prob = 1.0 if d_val >= total_mu else 0.0
        z = 0.0 if abs(d_val - total_mu) <= 1e-9 else (9.0 if d_val > total_mu else -9.0)
    else:
        z = (d_val - total_mu) / total_std
        prob = 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))

    return PertCriticalPathReport(
        mean_hours=round(total_mu, 3),
        std_hours=round(total_std, 3),
        deadline_hours=round(d_val, 3),
        z_score=round(z, 4),
        on_time_probability=round(max(0.0, min(1.0, prob)), 4),
    )


# ── Feature 106: Normalized Shannon Entropy Context-Switching Index ───────────

@dataclass(frozen=True)
class ContextEntropyReport:
    entropy_bits: float
    normalized_entropy: float     # H_norm in [0, 1]
    distinct_contexts: int
    total_events: int
    top_context: Optional[str]
    grade: str                    # DEEP_FOCUS | BALANCED | FRAGMENTED


def shannon_context_entropy(counts_by_context: Mapping[str, float]) -> ContextEntropyReport:
    """
    Feature 106:
      H = -sum(p_k * log2(p_k)),   H_norm = H / log2(K) in [0, 1]
    """
    clean = {str(k): float(v) for k, v in counts_by_context.items() if float(v) > 0.0}
    total = sum(clean.values())
    k_cnt = len(clean)
    if total <= 0.0 or k_cnt == 0:
        return ContextEntropyReport(0.0, 0.0, 0, 0, None, "DEEP_FOCUS")

    top_ctx = max(clean.items(), key=lambda kv: kv[1])[0]
    if k_cnt == 1:
        return ContextEntropyReport(0.0, 0.0, 1, int(round(total)), top_ctx, "DEEP_FOCUS")

    h_bits = -sum((v / total) * math.log2(v / total) for v in clean.values())
    h_norm = h_bits / math.log2(k_cnt)
    h_norm = max(0.0, min(1.0, h_norm))

    grade = "DEEP_FOCUS" if h_norm < 0.45 else ("BALANCED" if h_norm < 0.75 else "FRAGMENTED")
    return ContextEntropyReport(
        entropy_bits=round(h_bits, 4),
        normalized_entropy=round(h_norm, 4),
        distinct_contexts=k_cnt,
        total_events=int(round(total)),
        top_context=top_ctx,
        grade=grade,
    )


# ── Feature 114: Classical Elo Rating & Logistic Anti-Inflation Reward ────────

def elo_update(
    rating_a: float,
    rating_b: float,
    score_a: float,
    *,
    k_factor: float = 32.0,
) -> tuple[float, float, float]:
    """
    Classical Elo update:
      E_A = 1 / (1 + 10^((R_B - R_A)/400)),   R'_A = R_A + K*(S_A - E_A)
    Returns ``(new_rating_a, new_rating_b, expected_a)``.
    """
    ra, rb = float(rating_a), float(rating_b)
    sa = max(0.0, min(1.0, float(score_a)))
    ea = 1.0 / (1.0 + 10.0 ** ((rb - ra) / 400.0))
    new_a = ra + k_factor * (sa - ea)
    new_b = rb + k_factor * ((1.0 - sa) - (1.0 - ea))
    return round(new_a, 2), round(new_b, 2), round(ea, 4)


def sigmoid_anti_inflation_reward(
    base: float,
    *,
    priority: int,
    hours: float,
    completed_today: int,
    gamma: float = 0.35,
    kappa: float = 0.25,
    n0: float = 8.0,
) -> float:
    """
    Feature 114 full anti-inflation reward curve:
      Reward = base * [2 / (1 + exp(-gamma*(p + 0.5*h)))] * [1 / (1 + exp(kappa*(n_today - N0)))]
    """
    effort_term = 2.0 / (1.0 + math.exp(-gamma * (max(0, priority) + 0.5 * max(0.0, hours))))
    decay_term = 1.0 / (1.0 + math.exp(kappa * (max(0, completed_today) - n0)))
    return round(max(1.0, float(base) * effort_term * decay_term), 2)


# ── Feature 115: Ebbinghaus Retention & Wiki Staleness Radar ──────────────────

def ebbinghaus_retention(elapsed_days: float, stability_days: float = 30.0) -> float:
    """R(t) = exp(-t / S) in (0, 1]."""
    t_d = max(0.0, float(elapsed_days))
    s_d = max(0.5, float(stability_days))
    return round(math.exp(-t_d / s_d), 4)


def detect_stale_wiki_docs(
    docs: Sequence[dict[str, Any]],
    *,
    threshold: float = 0.50,
    default_stability_days: float = 45.0,
) -> list[dict[str, Any]]:
    """Return Wiki documents whose Ebbinghaus freshness R(t) < threshold, sorted stalest first."""
    stale: list[dict[str, Any]] = []
    for d in docs:
        age_d = max(0.0, float(d.get("age_days") or 0.0))
        stab = max(1.0, float(d.get("stability_days") or default_stability_days))
        ret = ebbinghaus_retention(age_d, stab)
        if ret < threshold:
            stale.append({**d, "freshness": ret, "age_days": round(age_d, 1)})
    stale.sort(key=lambda x: x["freshness"])
    return stale


# ── Feature 122: Kaplan–Meier Survival Analysis & Weibull Hazard Function ─────

@dataclass(frozen=True)
class SurvivalPoint:
    time_hours: float
    at_risk: int
    events: int
    survival_prob: float


@dataclass
class SurvivalHazardReport:
    curve: list[SurvivalPoint] = field(default_factory=list)
    median_survival_hours: Optional[float] = None
    weibull_shape_beta: float = 1.2
    weibull_scale_eta: float = 120.0


def kaplan_meier_survival(
    observations: Sequence[tuple[float, bool]],
) -> SurvivalHazardReport:
    """
    Feature 122: Right-Censored Kaplan–Meier Product-Limit Estimator:
      S_hat(t) = prod_{t_i <= t} (1 - d_i / n_i)
    Each observation is ``(duration_hours, event_occurred)`` where ``event_occurred=True``
    means completed/breached and ``False`` means right-censored (still open).
    Also fits method-of-moments Weibull parameters (beta, eta) for instantaneous hazard h(t).
    """
    clean = [(max(0.01, float(t_h)), bool(ev)) for t_h, ev in observations]
    if not clean:
        return SurvivalHazardReport()

    clean.sort(key=lambda x: x[0])

    s_prob = 1.0
    curve: list[SurvivalPoint] = []
    median_t: Optional[float] = None
    total = len(clean)
    at_risk = total
    idx = 0

    while idx < total:
        t_i = clean[idx][0]
        group_count = 0
        d_i = 0
        while idx < total and abs(clean[idx][0] - t_i) < 1e-9:
            group_count += 1
            if clean[idx][1]:
                d_i += 1
            idx += 1
        if d_i > 0 and at_risk > 0:
            s_prob *= (1.0 - d_i / at_risk)
            s_prob = max(0.0, min(1.0, s_prob))
            curve.append(SurvivalPoint(round(t_i, 2), at_risk, d_i, round(s_prob, 4)))
            if median_t is None and s_prob <= 0.5:
                median_t = round(t_i, 2)
        at_risk -= group_count

    # Fit Weibull (beta, eta) from observed event times (fallback to all durations)
    sample = [t_h for t_h, ev in clean if ev] or [t_h for t_h, _ in clean]
    mean_t = sum(sample) / len(sample)
    if len(sample) >= 2:
        var_t = sum((x - mean_t) ** 2 for x in sample) / (len(sample) - 1)
        cv = math.sqrt(var_t) / max(1e-6, mean_t)
        # Reliable approximation: beta ~= (1 / cv)^1.086 (Justus 1978)
        beta = max(0.5, min(5.0, (1.0 / max(0.15, cv)) ** 1.086))
    else:
        beta = 1.25
    eta = max(1.0, mean_t / max(0.1, math.gamma(1.0 + 1.0 / beta)))

    return SurvivalHazardReport(
        curve=curve,
        median_survival_hours=median_t,
        weibull_shape_beta=round(beta, 4),
        weibull_scale_eta=round(eta, 2),
    )


def weibull_hazard_risk(
    current_age_hours: float,
    *,
    horizon_hours: float = 48.0,
    beta: float = 1.35,
    eta: float = 120.0,
) -> tuple[float, float]:
    """
    Feature 122:
      h_Weibull(t) = (beta / eta) * (t / eta)^(beta - 1)
      Conditional risk over next `horizon_hours`:
      P(T <= t + H | T > t) = 1 - exp( -(((t+H)/eta)^beta - (t/eta)^beta) )
    Returns ``(instant_hazard_per_hour, conditional_horizon_risk)``.
    """
    t = max(0.01, float(current_age_hours))
    h = max(0.1, float(horizon_hours))
    b = max(0.3, float(beta))
    e = max(1.0, float(eta))

    h_inst = (b / e) * ((t / e) ** (b - 1.0))
    cum_now = (t / e) ** b
    cum_future = ((t + h) / e) ** b
    cond_risk = 1.0 - math.exp(-max(0.0, cum_future - cum_now))
    return round(h_inst, 6), round(max(0.0, min(1.0, cond_risk)), 4)


# ── Feature 129: Spearman Rank Correlation + t-Statistic Screener ─────────────

@dataclass(frozen=True)
class SpearmanSignificanceResult:
    rho: float
    t_stat: float
    n: int
    is_significant: bool          # |t| >= 2.0 (approx p < 0.05 for df >= 8)
    direction: str                # POSITIVE | NEGATIVE | NEUTRAL


def spearman_rank_significance(xs: Sequence[float], ys: Sequence[float]) -> SpearmanSignificanceResult:
    """
    Feature 129:
      rho = 1 - [6 * sum(d_i^2)] / [n * (n^2 - 1)]  (uses average ranks for ties)
      t = rho * sqrt((n - 2) / (1 - rho^2))
    """
    from goals_habits.math_stats import compute_spearman_rho

    n = min(len(xs), len(ys))
    if n < 3:
        return SpearmanSignificanceResult(0.0, 0.0, n, False, "NEUTRAL")
    rho = float(compute_spearman_rho(xs[:n], ys[:n]))
    if abs(rho) >= 0.999999:
        t_stat = 99.0 if rho > 0 else -99.0
    else:
        t_stat = rho * math.sqrt((n - 2) / max(1e-9, 1.0 - rho * rho))
    sig = n >= 6 and abs(t_stat) >= 2.0
    direction = "POSITIVE" if rho >= 0.2 else ("NEGATIVE" if rho <= -0.2 else "NEUTRAL")
    return SpearmanSignificanceResult(
        rho=round(rho, 4),
        t_stat=round(t_stat, 3),
        n=n,
        is_significant=sig,
        direction=direction,
    )


# ── Bonus Feature 134: 2-Sample Kolmogorov–Smirnov & 1D Wasserstein Drift ─────

@dataclass(frozen=True)
class DistributionDriftReport:
    ks_statistic: float           # D_{n,m} in [0, 1]
    wasserstein_1d: float         # Earth Mover's Distance (same units as samples)
    drift_detected: bool


def ks_and_wasserstein_drift(
    baseline: Sequence[float],
    current: Sequence[float],
    *,
    alpha_c: float = 1.358,       # approx p = 0.05 KS critical constant
) -> DistributionDriftReport:
    """
    Distribution-free 2-sample drift test:
      - Kolmogorov–Smirnov D = sup_x |F_n(x) - G_m(x)|
      - Exact 1D Wasserstein-1 (Earth Mover's) Distance = integral |F_n(x) - G_m(x)| dx
    """
    a = sorted(float(x) for x in baseline)
    b = sorted(float(x) for x in current)
    n, m = len(a), len(b)
    if n == 0 or m == 0:
        return DistributionDriftReport(0.0, 0.0, False)

    all_pts = sorted(set(a) | set(b))
    i = j = 0
    max_diff = 0.0
    w1 = 0.0
    prev_x = all_pts[0]
    prev_diff = 0.0

    for x in all_pts:
        dx = x - prev_x
        w1 += prev_diff * dx
        while i < n and a[i] <= x:
            i += 1
        while j < m and b[j] <= x:
            j += 1
        diff = abs(i / n - j / m)
        if diff > max_diff:
            max_diff = diff
        prev_x = x
        prev_diff = diff

    crit = alpha_c * math.sqrt((n + m) / (n * m))
    return DistributionDriftReport(
        ks_statistic=round(max_diff, 4),
        wasserstein_1d=round(w1, 4),
        drift_detected=(max_diff > crit and min(n, m) >= 5),
    )


# ── Feature 119: General Absorbing Markov Chain Solver N = (I - Q)^(-1) ───────

@dataclass(frozen=True)
class GeneralMarkovResult:
    fundamental_matrix: list[list[float]]
    expected_steps: list[float]
    completion_probs: list[float]
    absorption_matrix: list[list[float]] = field(default_factory=list)
    singular: bool = False


def solve_general_absorbing_markov(
    q_mat: Sequence[Sequence[float]],
    r_mat: Sequence[Sequence[float]],
) -> GeneralMarkovResult:
    """
    Pure-Python Gauss–Jordan solver for general absorbing Markov chains:
      N = (I - Q)^(-1)
      t = N * 1       (expected steps to absorption from each transient state)
      B = N * R       (absorption probabilities into each absorbing state)
    """
    k = len(q_mat)
    if k == 0:
        return GeneralMarkovResult([], [], [], [], singular=False)

    m_abs = len(r_mat[0]) if (r_mat and len(r_mat) == k) else 0

    # Build augmented matrix [I - Q | I]
    aug: list[list[float]] = []
    for i in range(k):
        row = [(1.0 if i == j else 0.0) - float(q_mat[i][j]) for j in range(k)]
        ident = [1.0 if i == j else 0.0 for j in range(k)]
        aug.append(row + ident)

    # Gauss–Jordan elimination with partial pivoting
    for col in range(k):
        pivot_row = max(range(col, k), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot_row][col]) < 1e-12:
            return GeneralMarkovResult(
                fundamental_matrix=[],
                expected_steps=[0.0] * k,
                completion_probs=[0.0] * k,
                absorption_matrix=[],
                singular=True,
            )
        if pivot_row != col:
            aug[col], aug[pivot_row] = aug[pivot_row], aug[col]

        piv = aug[col][col]
        aug[col] = [v / piv for v in aug[col]]

        for r in range(k):
            if r == col:
                continue
            factor = aug[r][col]
            if abs(factor) > 1e-15:
                aug[r] = [aug[r][c] - factor * aug[col][c] for c in range(2 * k)]

    n_mat = [[round(aug[i][k + j], 6) for j in range(k)] for i in range(k)]
    expected_steps = [round(max(0.0, sum(n_mat[i])), 4) for i in range(k)]

    b_mat: list[list[float]] = []
    completion_probs: list[float] = []
    for i in range(k):
        b_row: list[float] = []
        for j in range(m_abs):
            val = sum(n_mat[i][c] * float(r_mat[c][j]) for c in range(k))
            b_row.append(round(max(0.0, min(1.0, val)), 4))
        b_mat.append(b_row)
        completion_probs.append(b_row[0] if b_row else 0.0)

    return GeneralMarkovResult(
        fundamental_matrix=n_mat,
        expected_steps=expected_steps,
        completion_probs=completion_probs,
        absorption_matrix=b_mat,
        singular=False,
    )
