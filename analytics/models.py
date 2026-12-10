"""
analytics/models.py — Pure Local Data Models for Gen 6.0 Self-Contained Analytics

Covers:
  - WeeklyMetrics & SnapshotConfig (Weekly Snapshot v2 & Weekly Digest Scheduler)
  - GoldenWindow, CosinorFit & PeakHoursAnalysis (24h Peak Productivity Clock)
  - FlowSample, FlowMetricStats & FlowControlAnalysis (Cycle & Lead Time Control Chart)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class WeeklyMetrics:
    """Local 7-day productivity snapshot metrics computed directly from PostgreSQL."""

    user_id:                   str
    start_date:                str          # ISO date string YYYY-MM-DD (user local TZ)
    end_date:                  str          # ISO date string YYYY-MM-DD (user local TZ)
    total_tasks:               int
    completed_count:           int
    completed_on_time_count:   int
    completed_overdue_count:   int
    pending_count:             int
    cancelled_count:           int
    on_time_rate_percent:      float        # 0.0 – 100.0
    completion_rate_percent:   float        # 0.0 – 100.0
    productivity_score:        int          # 0 – 100
    daily_completions:         list[int]    # 7 elements (oldest -> newest local day)
    priority_breakdown:        dict[int, int]
    top_categories:            list[dict]   # [{"name": str, "count": int}]
    # Gen 6.0 extended local telemetry
    daily_labels:              tuple[str, ...] = field(default_factory=tuple)
    focus_minutes_7d:          int = 0
    focus_sessions_7d:         int = 0
    time_logged_hours_7d:      float = 0.0
    streak_days:               int = 0
    longest_streak:            int = 0
    timezone:                  str = "UTC"
    # Gen 6.0 Pillar 5 (Feature 27 & Feature 106 — Shannon Entropy Fragmentation)
    distraction_count_7d:      int = 0
    fragmentation_entropy:     float = 0.0
    fragmentation_level:       str = "Laser Focused"
    top_distraction_category:  Optional[str] = None

    @classmethod
    def from_dict(cls, data: dict) -> "WeeklyMetrics":
        """Parse a camelCase or snake_case dictionary into WeeklyMetrics."""
        return cls(
            user_id=str(data.get("userId", data.get("user_id", ""))),
            start_date=str(data.get("startDate", data.get("start_date", ""))),
            end_date=str(data.get("endDate", data.get("end_date", ""))),
            total_tasks=int(data.get("totalTasks", data.get("total_tasks", 0))),
            completed_count=int(data.get("completedCount", data.get("completed_count", 0))),
            completed_on_time_count=int(data.get("completedOnTimeCount", data.get("completed_on_time_count", 0))),
            completed_overdue_count=int(data.get("completedOverdueCount", data.get("completed_overdue_count", 0))),
            pending_count=int(data.get("pendingCount", data.get("pending_count", 0))),
            cancelled_count=int(data.get("cancelledCount", data.get("cancelled_count", 0))),
            on_time_rate_percent=float(data.get("onTimeRatePercent", data.get("on_time_rate_percent", 0.0))),
            completion_rate_percent=float(data.get("completionRatePercent", data.get("completion_rate_percent", 0.0))),
            productivity_score=int(data.get("productivityScore", data.get("productivity_score", 0))),
            daily_completions=list(data.get("dailyCompletions", data.get("daily_completions", [0] * 7))),
            priority_breakdown={
                int(k): int(v)
                for k, v in (data.get("priorityBreakdown") or data.get("priority_breakdown") or {}).items()
            },
            top_categories=list(data.get("topCategories") or data.get("top_categories") or []),
            daily_labels=tuple(data.get("dailyLabels") or data.get("daily_labels") or ()),
            focus_minutes_7d=int(data.get("focusMinutes7d", data.get("focus_minutes_7d", 0))),
            focus_sessions_7d=int(data.get("focusSessions7d", data.get("focus_sessions_7d", 0))),
            time_logged_hours_7d=float(data.get("timeLoggedHours7d", data.get("time_logged_hours_7d", 0.0))),
            streak_days=int(data.get("streakDays", data.get("streak_days", 0))),
            longest_streak=int(data.get("longestStreak", data.get("longest_streak", 0))),
            timezone=str(data.get("timezone", "UTC")),
            distraction_count_7d=int(data.get("distractionCount7d", data.get("distraction_count_7d", 0))),
            fragmentation_entropy=float(data.get("fragmentationEntropy", data.get("fragmentation_entropy", 0.0))),
            fragmentation_level=str(data.get("fragmentationLevel", data.get("fragmentation_level", "Laser Focused"))),
            top_distraction_category=data.get("topDistractionCategory", data.get("top_distraction_category")),
        )

    @property
    def productivity_emoji(self) -> str:
        """Returns an emoji based on productivity score."""
        if self.productivity_score >= 80:
            return "🏆"
        if self.productivity_score >= 60:
            return "⭐"
        if self.productivity_score >= 40:
            return "📈"
        return "💪"


@dataclass(frozen=True)
class SnapshotConfig:
    """Per-user configuration for automated weekly snapshot delivery."""

    user_id:    str
    enabled:    bool = True
    lang:       str  = "en"       # one of SUPPORTED_LANGS (th/en/zh/ja/ko/es/ru/fr/de)
    send_dm:    bool = True
    digest_day: str  = "monday"   # 'sunday' or 'monday'


@dataclass(frozen=True)
class GoldenWindow:
    """A high-productivity contiguous time block extracted from Cosinor regression."""

    start_hour:    int     # 0..23 inclusive
    end_hour:      int     # 0..23 exclusive (mod 24)
    avg_score:     float
    share_percent: float

    @property
    def label(self) -> str:
        return f"{self.start_hour:02d}:00–{self.end_hour:02d}:00"


@dataclass(frozen=True)
class CosinorFit:
    """Result of 2-Harmonic Cosinor Circadian Regression on a 24-hour grid."""

    mesor:            float
    amplitude_1:      float
    acrophase_1_rad:  float
    amplitude_2:      float
    acrophase_2_rad:  float
    fitted_curve:     list[float]         # 24 elements (hours 0..23)
    r_squared:        float               # 0.0 .. 1.0
    peak_hour:        int                 # 0..23
    trough_hour:      int                 # 0..23
    golden_windows:   list[GoldenWindow]
    shrinkage_weight: float = 1.0


@dataclass(frozen=True)
class PeakHoursAnalysis:
    """Personal Energy & 24-Hour Peak Productivity Clock analysis."""

    user_id:                str
    timezone:               str
    window_days:            int
    task_hourly_counts:     list[int]      # 24 elements
    focus_hourly_counts:    list[int]      # 24 elements
    weighted_hourly_scores: list[float]    # 24 elements
    total_task_events:      int
    total_focus_events:     int
    cosinor:                CosinorFit

    @property
    def total_events(self) -> int:
        return self.total_task_events + self.total_focus_events


@dataclass(frozen=True)
class FlowSample:
    """Single completed task observation for Lead Time & Cycle Time Control Chart."""

    task_id:          int
    task_title:       str
    completed_at_iso: str
    lead_time_hours:  float
    cycle_time_hours: Optional[float]
    lead_modified_z:  float = 0.0
    cycle_modified_z: float = 0.0
    is_lead_outlier:  bool  = False
    is_cycle_outlier: bool  = False
    cycle_source:     str   = "none"      # 'started_at' | 'audit_log' | 'project_activity' | 'focus' | 'time_log' | 'none'


@dataclass(frozen=True)
class FlowMetricStats:
    """Streaming P² percentiles and MAD robust statistics for Lead or Cycle Time."""

    sample_size:   int
    p50:           float
    p85:           float
    p95:           float
    median:        float
    mad:           float
    mean:          float
    outlier_count: int


@dataclass(frozen=True)
class FlowControlAnalysis:
    """Complete Cycle Time & Lead Time Control Chart analysis."""

    user_id:              str
    window_days:          int
    project_id:           Optional[int]
    project_name:         Optional[str]
    lead_stats:           FlowMetricStats
    cycle_stats:          FlowMetricStats
    samples:              list[FlowSample]
    measured_cycle_count: int


@dataclass(frozen=True)
class WrappedReport:
    """Feature 35: Quarterly / Yearly 'Productivity Wrapped' summary metrics."""

    user_id:                str
    period_type:            str             # 'quarterly' | 'yearly'
    period_label:           str             # e.g. 'Q4 2026' or '2026'
    start_date:             str
    end_date:               str
    timezone:               str
    total_completed:        int
    top_month_label:        str
    top_month_count:        int
    golden_hour:            int             # 0..23
    longest_streak:         int
    total_focus_hours:      float
    most_used_tag:          str
    rpg_level:              int
    rpg_title:              str
    rpg_exp:                int
    top_collaborator_id:    Optional[str]
    top_collaborator_count: int
    habit_checkins:         int
    monthly_counts:         tuple[tuple[str, int], ...] = field(default_factory=tuple)
