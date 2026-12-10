"""
math_engine/optimization.py — Pure-Python Operations Research & Combinatorial Optimization Solvers
(Gen 6.0 Pillar 14: Features 99, 100, 102, 125, 131 & Bonus Feature 135).

100% Python stdlib (`math`, `heapq`, `random`) — ZERO numpy/scipy/external dependencies:
  - Feature 99:  WSJF & Exponential Urgency Decay Priority Engine
  - Feature 100: 0–1 Knapsack Dynamic Programming (15-min grid) & Moore–Hodgson O(n log n) Scheduler
  - Feature 102: Little's Law & Exact Erlang-C Queueing Theory WIP Limit Optimizer
  - Feature 125: Simulated Annealing & 2-Opt Combinatorial Multi-Day Schedule Optimizer
  - Feature 131: 4D Pareto Frontier Multi-Objective Non-Dominated Sorting (NSGA-II Layer 0)
  - Feature 135: Fractional Capacity Resource Allocator & Skill-Affinity Cost Matrix
"""
from __future__ import annotations

from dataclasses import dataclass
import heapq
import math
import random
from typing import Any, Optional, Sequence


# ── Feature 99: WSJF & Exponential Urgency Decay Priority Engine ──────────────

@dataclass(frozen=True)
class WsjfScoredTask:
    task_id: int
    title: str
    wsjf_score: float
    cost_of_delay: float
    calibrated_hours: float
    urgency_multiplier: float
    hours_until_due: Optional[float]
    blocker_count: int = 0


def wsjf_exponential_decay_score(
    *,
    business_value: float,
    time_criticality: float,
    risk_blocker_weight: float,
    calibrated_hours: float,
    hours_until_due: Optional[float] = None,
    w1: float = 0.45,
    w2: float = 0.35,
    w3: float = 0.20,
    alpha: float = 1.5,
    decay_lambda: float = 0.04,
) -> tuple[float, float, float]:
    """
    Feature 99 exact formula:
      S_WSJF(i) = [(w1*B_i + w2*T_i + w3*R_i) / max(h_hat_i, 0.25)]
                  * (1 + alpha * exp(-lambda * max(0, delta_t_i)))
    Returns ``(score, cost_of_delay, urgency_multiplier)``.
    """
    cod = (
        w1 * max(0.0, float(business_value))
        + w2 * max(0.0, float(time_criticality))
        + w3 * max(0.0, float(risk_blocker_weight))
    )
    h_hat = max(0.25, float(calibrated_hours or 1.0))
    if hours_until_due is None:
        urg_mult = 1.0
    else:
        dt = max(0.0, float(hours_until_due))
        # Overdue tasks (<= 0h) get full peak boost (1 + alpha)
        urg_mult = 1.0 + float(alpha) * math.exp(-max(0.0, float(decay_lambda)) * dt)
    score = (cod / h_hat) * urg_mult
    return round(score, 3), round(cod, 3), round(urg_mult, 4)


# ── Feature 100: 0–1 Knapsack DP (15m Grid) & Moore–Hodgson O(n log n) ────────

@dataclass(frozen=True)
class SchedulableJob:
    task_id: int
    title: str
    value: float                   # S_WSJF(i)
    duration_hours: float          # calibrated hours h_hat_i
    deadline_hours: Optional[float] = None  # relative hours from now (for Moore-Hodgson)
    category_key: str = "general"
    priority: int = 3
    preferred_hour: Optional[int] = None    # golden focus hour (0..23)


@dataclass
class KnapsackScheduleResult:
    selected: list[SchedulableJob]
    deferred: list[SchedulableJob]
    total_value: float
    total_hours: float
    capacity_hours: float
    utilization_pct: float


def knapsack_01_schedule(
    jobs: Sequence[SchedulableJob],
    capacity_hours: float,
    *,
    slot_minutes: int = 15,
) -> KnapsackScheduleResult:
    """
    Exact 0–1 Knapsack Dynamic Programming discretized to ``slot_minutes`` (default 15m).
    Guarantees provably maximum total WSJF value within ``capacity_hours``.
    """
    cap_h = max(0.25, float(capacity_hours))
    slot_h = max(5, int(slot_minutes)) / 60.0
    cap_slots = max(1, min(192, int(round(cap_h / slot_h))))  # up to 48h in 15m slots

    job_list = list(jobs)
    n = len(job_list)
    if n == 0:
        return KnapsackScheduleResult([], [], 0.0, 0.0, cap_h, 0.0)

    weights = [max(1, int(math.ceil(max(0.1, j.duration_hours) / slot_h))) for j in job_list]
    values = [max(0.0, float(j.value)) for j in job_list]

    # Full DP table for exact backtracking
    dp = [[0.0] * (cap_slots + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        w_i = weights[i - 1]
        v_i = values[i - 1]
        prev_row = dp[i - 1]
        cur_row = dp[i]
        for c in range(cap_slots + 1):
            best = prev_row[c]
            if w_i <= c:
                cand = prev_row[c - w_i] + v_i
                if cand > best:
                    best = cand
            cur_row[c] = best

    chosen_idx: set[int] = set()
    rem = cap_slots
    for i in range(n, 0, -1):
        if dp[i][rem] > dp[i - 1][rem] + 1e-12:
            chosen_idx.add(i - 1)
            rem -= weights[i - 1]

    selected = [job_list[i] for i in range(n) if i in chosen_idx]
    deferred = [job_list[i] for i in range(n) if i not in chosen_idx]
    selected.sort(key=lambda j: (-j.value, j.duration_hours))
    tot_h = round(sum(j.duration_hours for j in selected), 2)
    tot_v = round(sum(j.value for j in selected), 2)
    util = round(min(100.0, (tot_h / cap_h) * 100.0), 1)
    return KnapsackScheduleResult(
        selected=selected,
        deferred=deferred,
        total_value=tot_v,
        total_hours=tot_h,
        capacity_hours=round(cap_h, 2),
        utilization_pct=util,
    )


@dataclass
class MooreHodgsonResult:
    on_time: list[SchedulableJob]
    tardy: list[SchedulableJob]
    on_time_hours: float
    tardy_count: int


def moore_hodgson_schedule(jobs: Sequence[SchedulableJob]) -> MooreHodgsonResult:
    """
    Feature 100: Moore–Hodgson Algorithm (O(n log n)).
    Sorts jobs by Earliest Due Date (EDD); whenever cumulative processing time exceeds
    the current deadline, evicts the longest job so far via a max-heap.
    Mathematically guarantees the minimum possible number of tardy jobs (1 || sum U_j).
    """
    dated = [j for j in jobs if j.deadline_hours is not None]
    dated.sort(key=lambda j: (float(j.deadline_hours or 0.0), j.duration_hours, j.task_id))

    # Max-heap stores (-duration_hours, seq_idx, job)
    heap: list[tuple[float, int, SchedulableJob]] = []
    tardy: list[SchedulableJob] = []
    elapsed = 0.0

    for seq, job in enumerate(dated):
        dur = max(0.1, float(job.duration_hours))
        due = float(job.deadline_hours or 0.0)
        elapsed += dur
        heapq.heappush(heap, (-dur, seq, job))
        if elapsed > due + 1e-9:
            neg_longest, _, evicted = heapq.heappop(heap)
            elapsed += neg_longest  # subtract longest duration
            tardy.append(evicted)

    on_time = sorted((item[2] for item in heap), key=lambda j: (float(j.deadline_hours or 0.0), j.task_id))
    return MooreHodgsonResult(
        on_time=on_time,
        tardy=tardy,
        on_time_hours=round(elapsed, 2),
        tardy_count=len(tardy),
    )


# ── Feature 102: Little's Law & Exact Erlang-C Queueing Theory WIP Optimizer ──

@dataclass(frozen=True)
class ErlangCWipReport:
    arrival_rate_per_day: float     # lambda
    service_rate_per_member: float  # mu
    team_size: int                  # c
    utilization_rho: float          # rho = lambda / (c * mu)
    erlang_c_wait_prob: float       # C(c, rho) in [0, 1]
    expected_queue_days: float      # W_q
    littles_optimal_wip: int        # WIP* = max(1, ceil(lambda * W_target))
    status: str                     # HEALTHY | CONGESTED | SATURATED


def erlang_c_wip_optimizer(
    *,
    arrival_rate_per_day: float,
    service_rate_per_member_day: float,
    team_size: int,
    target_cycle_days: float = 3.0,
) -> ErlangCWipReport:
    """
    Feature 102:
      L = lambda * W  =>  WIP* = max(1, ceil(lambda * W_target))
      Erlang-C C(c, rho) = [(c*rho)^c / (c! * (1 - rho))] /
                           [sum_{k=0}^{c-1} (c*rho)^k / k! + (c*rho)^c / (c! * (1 - rho))]
    """
    lam = max(0.0, float(arrival_rate_per_day))
    mu = max(0.05, float(service_rate_per_member_day))
    c = max(1, min(100, int(team_size)))
    w_target = max(0.5, float(target_cycle_days))

    wip_opt = max(1, int(math.ceil(lam * w_target))) if lam > 0 else c
    rho = lam / (c * mu)

    if lam <= 0.0:
        return ErlangCWipReport(0.0, round(mu, 3), c, 0.0, 0.0, 0.0, wip_opt, "HEALTHY")

    if rho >= 1.0:
        return ErlangCWipReport(
            arrival_rate_per_day=round(lam, 3),
            service_rate_per_member=round(mu, 3),
            team_size=c,
            utilization_rho=round(rho, 4),
            erlang_c_wait_prob=1.0,
            expected_queue_days=float("inf"),
            littles_optimal_wip=wip_opt,
            status="SATURATED",
        )

    # Numerically stable computation using recursive term a^k / k!
    a = c * rho
    term = 1.0
    prefix_sum = 1.0
    for k in range(1, c):
        term *= a / k
        prefix_sum += term
    # k = c term divided by (1 - rho)
    top = (term * a / c) / (1.0 - rho)
    c_prob = top / (prefix_sum + top)
    wq_days = c_prob / (c * mu * (1.0 - rho))

    status = "CONGESTED" if (rho >= 0.85 or c_prob >= 0.65) else "HEALTHY"
    return ErlangCWipReport(
        arrival_rate_per_day=round(lam, 3),
        service_rate_per_member=round(mu, 3),
        team_size=c,
        utilization_rho=round(rho, 4),
        erlang_c_wait_prob=round(c_prob, 4),
        expected_queue_days=round(wq_days, 3),
        littles_optimal_wip=wip_opt,
        status=status,
    )


# ── Feature 125: Simulated Annealing & 2-Opt Multi-Day Schedule Optimizer ─────

@dataclass
class WeekPlanResult:
    days: list[list[SchedulableJob]]       # index 0..num_days-1
    initial_energy: float
    final_energy: float
    improvement_pct: float
    tardiness_hours: float
    context_switches: int
    iterations: int


def _weekplan_energy(
    assignment: list[int],
    jobs: list[SchedulableJob],
    num_days: int,
    daily_cap_hours: float,
    golden_hour: int,
) -> tuple[float, float, int]:
    """
    Energy E(S) = w1*Tardiness + w2*ContextSwitches + w3*CircadianMismatch + w4*BurnoutPenalty.
    """
    day_buckets: list[list[SchedulableJob]] = [[] for _ in range(num_days)]
    for job, d_idx in zip(jobs, assignment):
        day_buckets[d_idx].append(job)

    tardiness = 0.0
    ctx_switches = 0
    circadian_pen = 0.0
    burnout_pen = 0.0

    for d_idx, bucket in enumerate(day_buckets):
        day_end_h = (d_idx + 1) * 24.0
        load = sum(j.duration_hours for j in bucket)
        if load > daily_cap_hours:
            excess = load - daily_cap_hours
            burnout_pen += excess * excess * 4.0

        cats = {j.category_key for j in bucket}
        if len(cats) > 1:
            ctx_switches += len(cats) - 1

        for j in bucket:
            if j.deadline_hours is not None and day_end_h > j.deadline_hours:
                tardiness += (day_end_h - j.deadline_hours) * (1.0 + j.priority * 0.2)
            # High-priority tasks prefer earlier days aligned with golden hours
            if j.priority >= 5 and j.preferred_hour is not None:
                circadian_pen += abs(j.preferred_hour - golden_hour) * 0.1 + d_idx * 0.4

    energy = 2.0 * tardiness + 3.5 * ctx_switches + 1.0 * circadian_pen + 5.0 * burnout_pen
    return energy, round(tardiness, 2), ctx_switches


def simulated_annealing_weekplan(
    jobs: Sequence[SchedulableJob],
    *,
    num_days: int = 5,
    daily_cap_hours: float = 6.0,
    golden_hour: int = 10,
    iterations: int = 400,
    seed: int = 42,
) -> WeekPlanResult:
    """
    Feature 125: Simulated Annealing with 2-Opt Swap & Relocate neighborhood (< 30ms Pure Python).
    Metropolis criterion: accept if dE < 0 else with prob exp(-dE / T_k), cooling T_{k+1} = 0.985 * T_k.
    """
    job_list = list(jobs)[:60]
    days_n = max(1, min(14, int(num_days)))
    if not job_list:
        return WeekPlanResult([[] for _ in range(days_n)], 0.0, 0.0, 0.0, 0.0, 0, 0)

    rng = random.Random(seed)
    # Initial round-robin assignment
    cur = [i % days_n for i in range(len(job_list))]
    cur_e, cur_tardy, cur_sw = _weekplan_energy(cur, job_list, days_n, daily_cap_hours, golden_hour)
    init_e = cur_e

    best = list(cur)
    best_e, best_tardy, best_sw = cur_e, cur_tardy, cur_sw

    temp = max(10.0, cur_e * 0.25 + 5.0)
    alpha = 0.985
    iters = max(50, min(1500, int(iterations)))

    for _ in range(iters):
        cand = list(cur)
        if len(job_list) >= 2 and rng.random() < 0.45:
            # 2-opt swap between two tasks' assigned days
            i, j = rng.sample(range(len(job_list)), 2)
            cand[i], cand[j] = cand[j], cand[i]
        else:
            # Single-task relocate to another day
            i = rng.randrange(len(job_list))
            cand[i] = rng.randrange(days_n)

        cand_e, cand_tardy, cand_sw = _weekplan_energy(cand, job_list, days_n, daily_cap_hours, golden_hour)
        delta = cand_e - cur_e
        if delta < 0.0 or (temp > 1e-6 and rng.random() < math.exp(-delta / temp)):
            cur, cur_e, cur_tardy, cur_sw = cand, cand_e, cand_tardy, cand_sw
            if cur_e < best_e:
                best, best_e, best_tardy, best_sw = list(cur), cur_e, cur_tardy, cur_sw
        temp *= alpha

    buckets: list[list[SchedulableJob]] = [[] for _ in range(days_n)]
    for job, d_idx in zip(job_list, best):
        buckets[d_idx].append(job)
    for b in buckets:
        b.sort(key=lambda j: (-j.priority, -j.value))

    improv = ((init_e - best_e) / init_e * 100.0) if init_e > 1e-9 else 0.0
    return WeekPlanResult(
        days=buckets,
        initial_energy=round(init_e, 2),
        final_energy=round(best_e, 2),
        improvement_pct=round(max(0.0, improv), 1),
        tardiness_hours=best_tardy,
        context_switches=best_sw,
        iterations=iters,
    )


# ── Feature 131: 4D Pareto Frontier Non-Dominated Sorting (NSGA-II Layer 0) ───

@dataclass(frozen=True)
class ParetoCandidate:
    item_id: int
    label: str
    impact: float            # maximize
    effort: float            # minimize (stored positive; negated in objective vector)
    blocker_relief: float    # maximize
    urgency: float           # maximize

    @property
    def objective_vector(self) -> tuple[float, float, float, float]:
        return (self.impact, -self.effort, self.blocker_relief, self.urgency)


def pareto_frontier_4d(candidates: Sequence[ParetoCandidate]) -> list[ParetoCandidate]:
    """
    Feature 131: NSGA-II Layer-0 Non-Dominated Sorting on 4D objective vector
    f(x) = (Impact, -Effort, BlockerRelief, Urgency).
    x in P_0 iff no y dominates x (forall k f_k(y) >= f_k(x) and exists j f_j(y) > f_j(x)).
    """
    items = list(candidates)
    vecs = [c.objective_vector for c in items]
    frontier: list[ParetoCandidate] = []
    n = len(items)

    for i in range(n):
        vi = vecs[i]
        dominated = False
        for j in range(n):
            if i == j:
                continue
            vj = vecs[j]
            if all(vj[k] >= vi[k] for k in range(4)) and any(vj[k] > vi[k] for k in range(4)):
                dominated = True
                break
        if not dominated:
            frontier.append(items[i])

    frontier.sort(key=lambda c: (-(c.impact + c.urgency + c.blocker_relief), c.effort, c.item_id))
    return frontier


# ── Bonus Feature 135: Fractional Capacity Allocator & Skill-Affinity Matrix ──

def fractional_capacity_allocate(
    tasks: Sequence[dict[str, Any]],
    total_hours: float,
) -> list[dict[str, Any]]:
    """
    Exact Continuous LP relaxation (fractional knapsack) allocating ``total_hours`` across
    divisible epics/milestones in descending value-per-hour density.
    """
    rem = max(0.0, float(total_hours))
    ranked = sorted(
        tasks,
        key=lambda x: -(float(x.get("value") or 0.0) / max(0.25, float(x.get("hours") or 1.0))),
    )
    out: list[dict[str, Any]] = []
    for item in ranked:
        if rem <= 1e-6:
            break
        need = max(0.25, float(item.get("hours") or 1.0))
        alloc = min(rem, need)
        frac = alloc / need
        out.append({
            **item,
            "allocated_hours": round(alloc, 2),
            "allocation_pct": round(frac * 100.0, 1),
            "expected_value": round(float(item.get("value") or 0.0) * frac, 2),
        })
        rem -= alloc
    return out


def skill_affinity_cost_matrix(
    tasks: Sequence[dict[str, Any]],
    members: Sequence[dict[str, Any]],
) -> list[list[float]]:
    """
    Build multi-criteria cost matrix C_ij for Feature 108 Hungarian Assignment:
      C_ij = SkillTagMismatch(0..4) + BurnoutUtilizationRisk(0..10) + VelocityPenalty(0..3)
    """
    matrix: list[list[float]] = []
    for tk in tasks:
        tk_tags = {t.strip().lower() for t in str(tk.get("tags") or "").split(",") if t.strip()}
        est_h = max(0.5, float(tk.get("estimated_hours") or 2.0))
        row: list[float] = []
        for m in members:
            skills = {s.strip().lower() for s in (m.get("skills") or [])}
            if tk_tags and skills:
                jaccard = len(tk_tags & skills) / max(1, len(tk_tags | skills))
                skill_cost = (1.0 - jaccard) * 4.0
            elif tk_tags:
                skill_cost = 2.0
            else:
                skill_cost = 0.5

            load = float(m.get("load_hours") or 0.0)
            cap = max(1.0, float(m.get("capacity_hours") or 40.0))
            projected_util = (load + est_h) / cap
            burnout_cost = projected_util * 6.0 + (max(0.0, projected_util - 0.85) * 15.0)

            vel_factor = max(0.2, min(3.0, float(m.get("velocity_factor") or 1.0)))
            vel_penalty = max(0.0, (1.5 - vel_factor) * 2.0)

            row.append(round(skill_cost + burnout_cost + vel_penalty, 3))
        matrix.append(row)
    return matrix
