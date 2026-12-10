"""
forecasting/models.py — Pure Python Data Models for Gen 6.0 Pillar 2

Covers:
  - Feature 5: Monte Carlo Sprint & Milestone Simulator (+ PERT Beta, Markov, Brier Score)
  - Feature 6: What-If Dependency Slippage Analyzer (DAG Ripple & Milestone Breach)
  - Feature 7: EWMA / Holt-Winters / Kalman / CUSUM / KL-JS Velocity & Scope Creep Detector
  - Feature 8: Cross-Project & Federation Workload Contention Checker
  - Feature 9: Smart Deadline Negotiator (Top-3 Safe Due Dates)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional


# ─────────────────────────────────────────────────────────────────────────────
# Feature 5: Monte Carlo Simulation + PERT + Markov + Brier Calibration
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class PertEstimate:
    """PERT 3-Point Beta Distribution summary (Feature 101)."""

    optimistic:   float
    most_likely:  float
    pessimistic:  float
    mean:         float
    std_dev:      float
    alpha:        float
    beta:         float


@dataclass(frozen=True)
class MarkovSummary:
    """Absorbing Markov Chain workflow completion analysis (Feature 119)."""

    pending_completion_prob:     float   # Probability a Pending task absorbs into Completed (vs Cancelled)
    in_progress_completion_prob: float   # Probability an In_Progress task absorbs into Completed
    expected_steps_pending:      float   # Expected transitions from Pending to absorption
    expected_steps_in_progress:  float   # Expected transitions from In_Progress to absorption
    effective_scope_multiplier:  float   # Expected fraction of remaining tasks that will complete (not cancel)


@dataclass(frozen=True)
class BrierCalibration:
    """Retrospective forecast calibration via Brier Score (Feature 130)."""

    brier_score:       float             # 0.0 (perfect) .. 1.0 (worst); 0.25 = coin-flip baseline
    skill_score:       float             # Brier Skill Score vs climatology
    sample_size:       int
    rating:            str               # 'EXCELLENT' | 'GOOD' | 'FAIR' | 'NEEDS_CALIBRATION' | 'INSUFFICIENT'
    source:            str               # 'stored' | 'hindcast' | 'none'


@dataclass(frozen=True)
class MonteCarloResult:
    """Full output of the 10,000-trial Monte Carlo Sprint/Milestone Simulator."""

    scope_label:           str
    mode:                  str           # 'tasks' | 'story_points'
    trials:                int
    remaining_units:       float
    effective_units:       float         # Adjusted by Absorbing Markov completion probability
    avg_daily_throughput:  float
    p50_days:              int
    p80_days:              int
    p95_days:              int
    p50_date:              date
    p80_date:              date
    p95_date:              date
    target_date:           Optional[date]
    target_hit_prob:       Optional[float]   # 0.0 .. 1.0
    histogram_bins:        list[tuple[int, int]]  # [(day_bucket, trial_count), ...]
    cdf_points:            list[tuple[int, float]]  # [(day_bucket, cum_prob), ...]
    pert_summary:          PertEstimate
    markov:                MarkovSummary
    brier:                 BrierCalibration
    runtime_ms:            float
    project_id:            Optional[int] = None
    sprint_id:             Optional[int] = None
    milestone_id:          Optional[int] = None


# ─────────────────────────────────────────────────────────────────────────────
# Feature 6: What-If Dependency Slippage Analyzer
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ImpactedTask:
    """Downstream task shifted by simulated upstream slippage."""

    task_id:             int
    task_name:           str
    old_early_start_h:   float
    new_early_start_h:   float
    old_early_finish_h:  float
    new_early_finish_h:  float
    shift_days:          float
    became_critical:     bool
    is_critical_after:   bool


@dataclass(frozen=True)
class BreachedMilestone:
    """Strategic milestone whose projected finish breaches target_date under What-If."""

    milestone_id:         int
    title:                str
    target_date:          datetime
    projected_finish:     datetime
    days_over_target:     float
    already_late_before:  bool
    newly_breached:       bool


@dataclass(frozen=True)
class WhatIfSlippageResult:
    """Zero-mutation in-memory DAG slippage simulation result."""

    project_id:              int
    project_name:            str
    target_task_id:          int
    target_task_name:        str
    delay_days:              float
    baseline_duration_days:  float
    simulated_duration_days: float
    delta_project_days:      float
    target_task_slack_days:  float
    absorbed_by_slack:       bool
    critical_path_changed:   bool
    baseline_critical_path:  list[int]
    simulated_critical_path: list[int]
    impacted_tasks:          list[ImpactedTask]
    breached_milestones:     list[BreachedMilestone]
    has_cycle:               bool = False


# ─────────────────────────────────────────────────────────────────────────────
# Feature 7: EWMA / Holt-Winters / Kalman / CUSUM / KL-JS Drift Detector
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class VelocityDriftResult:
    """Multi-signal velocity drift & scope creep anomaly analysis."""

    scope_label:           str
    project_id:            Optional[int]
    weeks_analyzed:        int
    week_labels:           list[str]
    raw_throughput:        list[float]
    scope_additions:       list[float]
    ewma_values:           list[float]
    ewma_ucl:              list[float]
    ewma_lcl:              list[float]
    holt_winters_fitted:   list[float]
    holt_winters_forecast: float
    holt_winters_trend:    float
    kalman_velocity:       list[float]
    kalman_uncertainty:    list[float]
    cusum_pos:             list[float]
    cusum_neg:             list[float]
    cusum_threshold_h:     float
    cusum_drop_indices:    list[int]
    cusum_surge_indices:   list[int]
    kl_divergence:         float
    js_divergence:         float
    scope_creep_ratio:     float         # recent added / recent completed
    severity:              str           # 'NORMAL' | 'WATCH' | 'ALERT'
    alerts:                list[str]
    lead_user_ids:         list[str] = field(default_factory=list)


# ─────────────────────────────────────────────────────────────────────────────
# Feature 8 & 9: Bayesian Bias, Poisson Buffer, Contention & Smart Due Dates
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class BiasCalibration:
    """Personal estimation bias factor from Bayesian Empirical Bayes (Feature 103)."""

    multiplier:    float   # e.g. 1.28 means user typically takes 28% longer than estimated
    sample_count:  int
    raw_mean_ratio: float


@dataclass(frozen=True)
class InterruptBuffer:
    """Daily urgent interrupt time buffer from Poisson arrival model (Feature 126)."""

    daily_arrival_rate:   float   # lambda (urgent tasks / day)
    avg_interrupt_hours:  float
    expected_interrupts:  int     # Poisson q-quantile count
    buffer_hours_per_day: float


@dataclass(frozen=True)
class DayContentionSlot:
    """Single day in the cross-project workload contention horizon."""

    day:                  date
    day_label:            str
    capacity_hours:       float
    committed_raw_hours:  float
    committed_cal_hours:  float
    interrupt_buffer_h:   float
    total_load_hours:     float
    utilization_pct:      float
    due_task_count:       int
    project_names:        list[str]
    is_bottleneck:        bool    # utilization_pct > 100
    is_tight:             bool    # 80 <= utilization_pct <= 100


@dataclass(frozen=True)
class WorkloadContentionReport:
    """Cross-project + federation 7-14 day workload contention report (Feature 8)."""

    target_user_id:          str
    timezone:                str
    horizon_days:            int
    weekly_capacity_hours:   float
    daily_capacity_hours:    float
    bias:                    BiasCalibration
    interrupt_buffer:        InterruptBuffer
    slots:                   list[DayContentionSlot]
    bottleneck_days:         list[DayContentionSlot]
    projects_scanned:        int
    federated_projects_used: int
    total_active_tasks:      int
    cross_guild_scoped:      bool    # True when viewing self across all guilds/federation


@dataclass(frozen=True)
class DueDateOption:
    """One ranked safe due-date proposal from Smart Deadline Negotiator (Feature 9)."""

    rank:                 int
    label:                str      # 'Earliest Safe' | 'Balanced Optimal (Recommended)' | 'High-Confidence Buffer'
    suggested_date:       date
    projected_util_pct:   float
    existing_due_count:   int
    spare_hours_on_day:   float
    safety_score:         float    # 0..100
    rationale:            str


@dataclass(frozen=True)
class DueNegotiationResult:
    """Smart Deadline Negotiator output proposing 3 safest due dates."""

    user_id:               str
    timezone:              str
    raw_estimated_hours:   float
    calibrated_hours:      float
    ergonomic_total_hours: float   # calibrated_hours + ergonomic break buffer (25%)
    bias:                  BiasCalibration
    interrupt_buffer:      InterruptBuffer
    options:               list[DueDateOption]
