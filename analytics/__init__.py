"""
analytics — Pure Local Self-Contained Analytics Package (Gen 6.0 Pillar 1)

Zero external Edge Functions or QuickChart dependencies:
  - models: WeeklyMetrics, SnapshotConfig, PeakHoursAnalysis, FlowControlAnalysis
  - math_stats: Cosinor Harmonic Regression (F116), Streaming P² Quantiles (F117), MAD Outliers (F105)
  - renderer: Pure Python Pillow High-DPI PNG renderers
  - service: Pure Async PostgreSQL queries & DM Weekly Digest delivery
  - cog: /analytics slash commands & per-user timezone Weekly Digest scheduler
"""
from analytics.models import (
    CosinorFit,
    FlowControlAnalysis,
    FlowMetricStats,
    FlowSample,
    GoldenWindow,
    PeakHoursAnalysis,
    SnapshotConfig,
    WeeklyMetrics,
)
from analytics.math_stats import (
    MadOutlierResult,
    P2QuantileEstimator,
    compute_p2_quantiles,
    detect_mad_outliers,
    fit_cosinor_24h,
)
from analytics.renderer import (
    render_flow_control_chart,
    render_peak_hours_polar_chart,
    render_weekly_snapshot_card,
)

__all__ = [
    "WeeklyMetrics",
    "SnapshotConfig",
    "GoldenWindow",
    "CosinorFit",
    "PeakHoursAnalysis",
    "FlowSample",
    "FlowMetricStats",
    "FlowControlAnalysis",
    "MadOutlierResult",
    "P2QuantileEstimator",
    "fit_cosinor_24h",
    "compute_p2_quantiles",
    "detect_mad_outliers",
    "render_weekly_snapshot_card",
    "render_peak_hours_polar_chart",
    "render_flow_control_chart",
]
