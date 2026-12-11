"""
math_engine — Unified Cross-Pillar Applied Mathematics, Statistics, Graph & Operations Research Engine
(Gen 6.0 Pillar 14: Features 99–136 — 100% Pure Python, ZERO third-party numerical libraries).

Single canonical namespace exposing all 38 Pure-Python mathematical engines across the bot.
"""
from __future__ import annotations

# Operations Research & Combinatorial Optimization (F99, F100, F102, F125, F131, F135)
from math_engine.optimization import (
    ErlangCWipReport,
    KnapsackScheduleResult,
    MooreHodgsonResult,
    ParetoCandidate,
    SchedulableJob,
    WeekPlanResult,
    WsjfScoredTask,
    erlang_c_wip_optimizer,
    fractional_capacity_allocate,
    knapsack_01_schedule,
    moore_hodgson_schedule,
    pareto_frontier_4d,
    simulated_annealing_weekplan,
    skill_affinity_cost_matrix,
    wsjf_exponential_decay_score,
)

# Statistics, Survival Analysis, Entropy & Drift (F101, F106, F114, F115, F122, F129, F134)
from math_engine.statistics import (
    ContextEntropyReport,
    DistributionDriftReport,
    GeneralMarkovResult,
    PertCriticalPathReport,
    SpearmanSignificanceResult,
    SurvivalHazardReport,
    SurvivalPoint,
    detect_stale_wiki_docs,
    ebbinghaus_retention,
    elo_update,
    kaplan_meier_survival,
    ks_and_wasserstein_drift,
    pert_critical_path_probability,
    shannon_context_entropy,
    sigmoid_anti_inflation_reward,
    solve_general_absorbing_markov,
    spearman_rank_significance,
    weibull_hazard_risk,
)

# Distributed Systems & Catalog (F132, F136)
from math_engine.distributed import (
    MATH_ENGINE_CATALOG,
    ConsistentHashRing,
    MathEngineEntry,
)

# Cross-Pillar Unified Re-Exports (F103–F132 already powering Pillars 1–13)
from analytics.math_stats import P2QuantileEstimator, detect_mad_outliers, fit_cosinor_24h
from discord_native.vote_engine import compute_bradley_terry, compute_irv, compute_schulze
from forecasting.math_engines import (
    bayesian_bias_calibrator,
    compute_brier_score,
    compute_ewma,
    compute_kl_js_divergence,
    holt_winters_smooth,
    kalman_track_velocity,
    page_cusum_detect,
    pert_beta_sample,
    pert_stats,
    poisson_interrupt_buffer,
    solve_absorbing_markov,
)
from gamification.math_engines import (
    anti_inflation_multiplier,
    compute_shapley_shares,
    update_glicko2_single_match,
    wilson_lower_bound,
)
from goals_habits.math_stats import compute_ols_trajectory, compute_spearman_rho
from monitoring.profiler import AIMDController, CountMinSketch
from native_flow.math_nodes import (
    BloomFilterDeduplicator,
    TokenBucketLimiter,
    hungarian_assign,
)
from portal.graph_math import (
    compute_brandes_betweenness,
    compute_louvain_communities,
    compute_pagerank,
)
from visualization.studio_math import compute_littles_law_wip, compute_workload_fairness

__all__ = [
    # New Pillar 14 Solvers & Models
    "WsjfScoredTask", "wsjf_exponential_decay_score",
    "SchedulableJob", "KnapsackScheduleResult", "knapsack_01_schedule",
    "MooreHodgsonResult", "moore_hodgson_schedule",
    "ErlangCWipReport", "erlang_c_wip_optimizer",
    "WeekPlanResult", "simulated_annealing_weekplan",
    "ParetoCandidate", "pareto_frontier_4d",
    "fractional_capacity_allocate", "skill_affinity_cost_matrix",
    "PertCriticalPathReport", "pert_critical_path_probability",
    "ContextEntropyReport", "shannon_context_entropy",
    "elo_update", "sigmoid_anti_inflation_reward",
    "ebbinghaus_retention", "detect_stale_wiki_docs",
    "SurvivalPoint", "SurvivalHazardReport", "kaplan_meier_survival", "weibull_hazard_risk",
    "SpearmanSignificanceResult", "spearman_rank_significance",
    "DistributionDriftReport", "ks_and_wasserstein_drift",
    "GeneralMarkovResult", "solve_general_absorbing_markov",
    "ConsistentHashRing", "MathEngineEntry", "MATH_ENGINE_CATALOG",
    # Unified Cross-Pillar Re-Exports
    "P2QuantileEstimator", "detect_mad_outliers", "fit_cosinor_24h",
    "compute_schulze", "compute_bradley_terry", "compute_irv",
    "bayesian_bias_calibrator", "compute_brier_score", "compute_ewma",
    "compute_kl_js_divergence", "holt_winters_smooth", "kalman_track_velocity",
    "page_cusum_detect", "pert_beta_sample", "pert_stats",
    "poisson_interrupt_buffer", "solve_absorbing_markov",
    "anti_inflation_multiplier", "compute_shapley_shares",
    "update_glicko2_single_match", "wilson_lower_bound",
    "compute_ols_trajectory", "compute_spearman_rho",
    "AIMDController", "CountMinSketch",
    "BloomFilterDeduplicator", "TokenBucketLimiter", "hungarian_assign",
    "compute_brandes_betweenness", "compute_louvain_communities", "compute_pagerank",
    "compute_littles_law_wip", "compute_workload_fairness",
]
