"""
goals_habits/models.py — Typed data structures for OKRs, Math Trajectories & Habit Tracker 2.0.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Optional


# ── OKR & Key Result Models (Features 29 & 30) ───────────────────────────────

@dataclass(frozen=True)
class OlsTrajectory:
    """Feature 112: Ordinary Least Squares progress trajectory & target forecast."""
    slope_per_day: float        # % progress gained per day
    intercept: float
    r_squared: float            # 0.0 .. 1.0
    projected_end_pct: float    # predicted % at end_date (clamped 0..150)
    expected_now_pct: float     # linear expected % at today
    status: str                 # Ahead | On Track | At Risk | Off Track
    estimated_hit_date: Optional[date] = None
    sample_count: int = 0


@dataclass(frozen=True)
class HabitImpactCorrelation:
    """Feature 129: Spearman Rank Correlation between a habit and goal/task output."""
    habit_id: int
    habit_name: str
    habit_emoji: str
    spearman_rho: float         # -1.0 .. +1.0
    sample_days: int
    strength: str               # Strong Positive | Moderate Positive | Neutral | Negative


@dataclass(frozen=True)
class KeyResultItem:
    kr_id: int
    objective_id: int
    title: str
    kr_type: str                # numeric | percentage | binary | time_budget
    start_value: float
    target_value: float
    current_value: float
    unit: str
    weight: float
    progress_pct: float         # 0.0 .. 100.0
    link_type: Optional[str] = None
    link_config: dict[str, Any] = field(default_factory=dict)
    last_synced_at: Optional[datetime] = None


@dataclass(frozen=True)
class GoalObjectiveItem:
    objective_id: int
    owner_id: str
    scope_type: str             # personal | project | guild
    guild_id: Optional[str]
    project_id: Optional[int]
    title: str
    description: str
    cycle_type: str             # monthly | quarterly | yearly | custom
    start_date: date
    end_date: date
    status: str                 # active | completed | archived
    key_results: tuple[KeyResultItem, ...] = ()
    overall_progress_pct: float = 0.0
    trajectory: Optional[OlsTrajectory] = None
    top_habit_impacts: tuple[HabitImpactCorrelation, ...] = ()


# ── Habit Tracker 2.0 Models (Features 31, 32, 33, 34) ───────────────────────

@dataclass(frozen=True)
class UserHabit:
    habit_id: int
    user_id: str
    name: str
    emoji: str
    habit_type: str             # positive | quit
    freq_type: str              # daily | weekdays | weekly_quota
    target_weekdays: tuple[int, ...]
    weekly_quota: int
    rest_weekdays: tuple[int, ...]
    grace_tokens_per_month: int
    stack_next_habit_id: Optional[int] = None
    is_active: bool = True
    current_streak: int = 0
    longest_streak: int = 0
    grace_used_this_month: int = 0
    today_status: Optional[str] = None  # done | skipped | relapsed | None

    @property
    def grace_remaining(self) -> int:
        return max(0, self.grace_tokens_per_month - self.grace_used_this_month)


@dataclass(frozen=True)
class HabitCheckResult:
    habit: UserHabit
    log_date: date
    status: str                 # done | skipped | relapsed
    via_stack: bool
    next_in_stack: Optional[UserHabit] = None


@dataclass(frozen=True)
class HabitCalendarRow:
    habit_id: int
    name: str
    emoji: str
    habit_type: str
    current_streak: int
    grace_remaining: int
    consistency_pct: float
    # One entry per day 1..days_in_month: "done" | "stacked" | "skip" | "rest" | "missed" | "future"
    day_states: tuple[str, ...]


@dataclass(frozen=True)
class HabitCalendarMatrix:
    user_id: str
    year: int
    month: int
    month_label: str
    days_in_month: int
    today_day: Optional[int]    # 1..31 if rendering current month, else None
    rows: tuple[HabitCalendarRow, ...]
    overall_consistency_pct: float
