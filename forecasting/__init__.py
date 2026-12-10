"""
forecasting — Monte Carlo Forecasting, Statistical Simulation & What-If Engine (Gen 6.0 Pillar 2)

100% Pure Python + PostgreSQL + Pillow (Zero External Dependencies):
  - models: Dataclasses for Monte Carlo, What-If, Drift, Contention & Smart Due Dates
  - math_engines: PERT Beta (F101), Bayesian Bias (F103), Holt-Winters (F104), Page CUSUM (F105),
                  Absorbing Markov (F119), Kalman Filter (F121), KL/JS Divergence (F124),
                  Poisson Buffer (F126), Brier Score (F130)
  - renderer: Pillow PNG Histogram, Drift Control Chart & Workload Contention Chart
  - service: Pure Async SQL simulation & contention orchestration
  - cog: /forecast slash command group (simulate, what-if, drift, suggest-due)
"""
from forecasting.models import (
    BiasCalibration,
    BreachedMilestone,
    BrierCalibration,
    DayContentionSlot,
    DueDateOption,
    DueNegotiationResult,
    ImpactedTask,
    InterruptBuffer,
    MarkovSummary,
    MonteCarloResult,
    PertEstimate,
    VelocityDriftResult,
    WhatIfSlippageResult,
    WorkloadContentionReport,
)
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
    run_monte_carlo_simulation,
    solve_absorbing_markov,
)
from forecasting.renderer import (
    render_contention_chart,
    render_drift_control_chart,
    render_monte_carlo_histogram,
)

__all__ = [
    "PertEstimate",
    "MarkovSummary",
    "BrierCalibration",
    "MonteCarloResult",
    "ImpactedTask",
    "BreachedMilestone",
    "WhatIfSlippageResult",
    "VelocityDriftResult",
    "BiasCalibration",
    "InterruptBuffer",
    "DayContentionSlot",
    "WorkloadContentionReport",
    "DueDateOption",
    "DueNegotiationResult",
    "pert_stats",
    "pert_beta_sample",
    "solve_absorbing_markov",
    "compute_brier_score",
    "run_monte_carlo_simulation",
    "compute_ewma",
    "holt_winters_smooth",
    "kalman_track_velocity",
    "page_cusum_detect",
    "compute_kl_js_divergence",
    "bayesian_bias_calibrator",
    "poisson_interrupt_buffer",
    "render_monte_carlo_histogram",
    "render_drift_control_chart",
    "render_contention_chart",
]
