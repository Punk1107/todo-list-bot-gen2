"""
discord_native/vote_engine.py — Weighted & Ranked-Choice Consensus Polls
(Gen 6.0 Feature 70 — /vote Group + Feature 127 Bradley–Terry & Schulze Math).

100% Pure Python voting mathematics backed by PostgreSQL (`consensus_polls`, `consensus_votes`):
  - Instant-Runoff Voting (IRV) with weighted ballots & round-by-round trace
  - Schulze Condorcet Beatpath Method (O(C^3) Floyd-Warshall strongest path)
  - Bradley–Terry Maximum-Likelihood Iterative Scaling (Hunter MM algorithm, Feature 127)
  - Impact-vs-Effort Scoring Matrix (1..10 weighted mean, ROI ratio & Quadrant labels)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from typing import Any, Optional

from core.database import db
from core.security import validator

log = logging.getLogger(__name__)

VALID_POLL_MODES: tuple[str, ...] = ("schulze", "irv", "impact_effort")
_ROLE_WEIGHT_RE = re.compile(r"(?:<@&(\d+)>|(\d{10,22}))\s*[:=]\s*(\d+(?:\.\d+)?)")


# ── Data Models ───────────────────────────────────────────────────────────────

@dataclass
class WeightedBallot:
    user_id: str
    weight: float = 1.0
    ranking: list[int] = field(default_factory=list)            # for irv / schulze (0-based option indices)
    scores: dict[int, tuple[float, float]] = field(default_factory=dict)  # opt_idx -> (impact, effort)


@dataclass
class IRVRound:
    round_num: int
    tallies: dict[int, float]
    eliminated: Optional[int] = None
    winner: Optional[int] = None


@dataclass
class IRVResult:
    winner_index: Optional[int]
    ranking: list[int]
    rounds: list[IRVRound]
    total_weight: float


@dataclass
class SchulzeResult:
    winner_index: Optional[int]
    ranking: list[int]
    pairwise_d: list[list[float]]
    strongest_p: list[list[float]]
    beatpath_wins: dict[int, int]
    condorcet_winner: Optional[int]


@dataclass
class BradleyTerryResult:
    strengths: dict[int, float]          # opt_idx -> normalized share (sum=1.0)
    ranking: list[int]
    iterations: int
    converged: bool
    top_win_prob_vs_second: float


@dataclass
class ImpactEffortOptionStats:
    option_index: int
    label: str
    avg_impact: float
    avg_effort: float
    roi_score: float
    quadrant: str                        # quick_win | major_project | fill_in | low_roi
    vote_weight: float


@dataclass
class ImpactEffortResult:
    items: list[ImpactEffortOptionStats]
    total_weight: float


@dataclass
class ConsensusPoll:
    poll_id: int
    guild_id: Optional[str]
    channel_id: Optional[str]
    message_id: Optional[str]
    creator_id: str
    title: str
    mode: str
    options: list[str]
    role_weights: dict[str, float]
    status: str
    closes_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


# ── Pure Python Mathematical Voting Engines ───────────────────────────────────

def compute_irv(options: list[str], ballots: list[WeightedBallot]) -> IRVResult:
    """
    Weighted Instant-Runoff Voting (Ranked-Choice).
    Eliminates lowest weighted first-choice candidate each round until a candidate
    exceeds 50% of active ballot weight (or 1 candidate remains).
    """
    n = len(options)
    if n == 0:
        return IRVResult(winner_index=None, ranking=[], rounds=[], total_weight=0.0)

    active: set[int] = set(range(n))
    eliminated_order: list[int] = []
    rounds: list[IRVRound] = []
    total_w = sum(max(0.0, b.weight) for b in ballots if b.ranking)

    if not ballots or total_w <= 0.0:
        return IRVResult(winner_index=None, ranking=list(range(n)), rounds=[], total_weight=0.0)

    # Precompute Borda tie-breaker scores across full ballots
    borda: dict[int, float] = {i: 0.0 for i in range(n)}
    for b in ballots:
        w = max(0.0, float(b.weight))
        seen: set[int] = set()
        for pos, idx in enumerate(b.ranking):
            if 0 <= idx < n and idx not in seen:
                borda[idx] += w * float(n - pos)
                seen.add(idx)

    round_num = 0
    winner: Optional[int] = None
    while len(active) > 1:
        round_num += 1
        tallies: dict[int, float] = {i: 0.0 for i in active}
        active_weight = 0.0
        for b in ballots:
            w = max(0.0, float(b.weight))
            for idx in b.ranking:
                if idx in active:
                    tallies[idx] += w
                    active_weight += w
                    break

        if active_weight <= 0.0:
            break

        top_idx = max(active, key=lambda i: (tallies[i], borda[i], -i))
        if tallies[top_idx] > active_weight / 2.0:
            winner = top_idx
            rounds.append(IRVRound(round_num=round_num, tallies=dict(tallies), winner=winner))
            break

        # Eliminate lowest first-choice candidate (tie-break: lowest Borda, then highest index)
        elim_idx = min(active, key=lambda i: (tallies[i], borda[i], -i))
        rounds.append(IRVRound(round_num=round_num, tallies=dict(tallies), eliminated=elim_idx))
        active.remove(elim_idx)
        eliminated_order.append(elim_idx)

    if winner is None and active:
        winner = max(active, key=lambda i: (borda[i], -i))
        if not rounds or rounds[-1].winner != winner:
            final_tallies = {i: 0.0 for i in active}
            for b in ballots:
                w = max(0.0, float(b.weight))
                for idx in b.ranking:
                    if idx in active:
                        final_tallies[idx] += w
                        break
            rounds.append(IRVRound(round_num=round_num + 1, tallies=final_tallies, winner=winner))

    remaining_sorted = sorted(
        (i for i in active if i != winner),
        key=lambda i: (-borda[i], i),
    )
    ranking: list[int] = []
    if winner is not None:
        ranking.append(winner)
    ranking.extend(remaining_sorted)
    ranking.extend(reversed(eliminated_order))
    return IRVResult(
        winner_index=winner,
        ranking=ranking,
        rounds=rounds,
        total_weight=round(total_w, 4),
    )


def build_pairwise_matrix(num_options: int, ballots: list[WeightedBallot]) -> list[list[float]]:
    """
    Build weighted pairwise preference matrix d[i][j] = total ballot weight where
    option i is strictly preferred to option j. Unranked options tie at the bottom.
    """
    d = [[0.0] * num_options for _ in range(num_options)]
    for b in ballots:
        w = max(0.0, float(b.weight))
        if w <= 0.0 or not b.ranking:
            continue
        rank_pos: dict[int, int] = {}
        for pos, idx in enumerate(b.ranking):
            if 0 <= idx < num_options and idx not in rank_pos:
                rank_pos[idx] = pos
        default_rank = num_options + 1
        for i in range(num_options):
            ri = rank_pos.get(i, default_rank)
            for j in range(num_options):
                if i == j:
                    continue
                rj = rank_pos.get(j, default_rank)
                if ri < rj:
                    d[i][j] += w
    return d


def compute_schulze(options: list[str], ballots: list[WeightedBallot]) -> SchulzeResult:
    """
    Schulze Condorcet Beatpath Method (O(C^3) Floyd-Warshall widest path).
    Resistant to clone spoilers and strategic burial.
    """
    n = len(options)
    d = build_pairwise_matrix(n, ballots)
    p = [[0.0] * n for _ in range(n)]

    for i in range(n):
        for j in range(n):
            if i != j and d[i][j] > d[j][i]:
                p[i][j] = d[i][j]

    for k in range(n):
        for i in range(n):
            if i == k:
                continue
            pik = p[i][k]
            if pik <= 0.0:
                continue
            for j in range(n):
                if j == i or j == k:
                    continue
                via = pik if pik < p[k][j] else p[k][j]
                if via > p[i][j]:
                    p[i][j] = via

    wins: dict[int, int] = {i: 0 for i in range(n)}
    net_margin: dict[int, float] = {i: 0.0 for i in range(n)}
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            if p[i][j] > p[j][i]:
                wins[i] += 1
            net_margin[i] += p[i][j] - p[j][i]

    # Check direct Condorcet winner (beats every other option head-to-head)
    condorcet: Optional[int] = None
    if n > 1 and any(d[i][j] > 0 for i in range(n) for j in range(n)):
        for i in range(n):
            if all(d[i][j] > d[j][i] for j in range(n) if j != i):
                condorcet = i
                break

    ranking = sorted(range(n), key=lambda i: (-wins[i], -net_margin[i], i))
    winner = ranking[0] if (ranking and ballots) else None
    return SchulzeResult(
        winner_index=winner,
        ranking=ranking,
        pairwise_d=d,
        strongest_p=p,
        beatpath_wins=wins,
        condorcet_winner=condorcet,
    )


def compute_bradley_terry(
    options: list[str],
    ballots: list[WeightedBallot],
    *,
    smoothing: float = 0.05,
    max_iter: int = 200,
    tol: float = 1e-7,
    pairwise_d: Optional[list[list[float]]] = None,
) -> BradleyTerryResult:
    """
    Feature 127: Bradley–Terry Maximum-Likelihood Iterative Scaling (Hunter 2004 MM).
    Estimates latent positive strength p_i such that P(i beats j) = p_i / (p_i + p_j).
    Small Laplace smoothing guarantees strong graph connectivity and monotonic convergence.
    """
    n = len(options)
    if n == 0:
        return BradleyTerryResult({}, [], 0, True, 0.5)
    if n == 1:
        return BradleyTerryResult({0: 1.0}, [0], 0, True, 1.0)

    d = pairwise_d if pairwise_d is not None else build_pairwise_matrix(n, ballots)
    eps = max(1e-6, float(smoothing))
    w = [[(d[i][j] + eps) if i != j else 0.0 for j in range(n)] for i in range(n)]
    total_wins = [sum(w[i]) for i in range(n)]

    p = [1.0 / n] * n
    converged = False
    iters = 0
    for it in range(1, max_iter + 1):
        iters = it
        p_new = [0.0] * n
        for i in range(n):
            denom = 0.0
            for j in range(n):
                if i == j:
                    continue
                nij = w[i][j] + w[j][i]
                denom += nij / (p[i] + p[j])
            p_new[i] = total_wins[i] / denom if denom > 0.0 else p[i]
        s = sum(p_new)
        if s > 0.0:
            p_new = [val / s for val in p_new]
        max_diff = max(abs(p_new[i] - p[i]) for i in range(n))
        p = p_new
        if max_diff < tol:
            converged = True
            break

    strengths = {i: round(p[i], 6) for i in range(n)}
    ranking = sorted(range(n), key=lambda i: (-p[i], i))
    p1 = p[ranking[0]]
    p2 = p[ranking[1]]
    top_prob = p1 / (p1 + p2) if (p1 + p2) > 0 else 0.5
    return BradleyTerryResult(
        strengths=strengths,
        ranking=ranking,
        iterations=iters,
        converged=converged,
        top_win_prob_vs_second=round(top_prob, 4),
    )


def compute_impact_effort(options: list[str], ballots: list[WeightedBallot]) -> ImpactEffortResult:
    """
    Aggregate weighted Impact (1..10) vs Effort (1..10) ratings into ROI score & quadrants:
      - Quick Win:     Impact >= 6, Effort <= 5
      - Major Project: Impact >= 6, Effort >  5
      - Fill-In:       Impact <  6, Effort <= 5
      - Low ROI:       Impact <  6, Effort >  5
    """
    n = len(options)
    imp_sum = [0.0] * n
    eff_sum = [0.0] * n
    w_sum = [0.0] * n
    total_w = 0.0

    for b in ballots:
        w = max(0.0, float(b.weight))
        if w <= 0.0 or not b.scores:
            continue
        total_w += w
        for idx, (imp, eff) in b.scores.items():
            if 0 <= idx < n:
                imp_clamped = max(1.0, min(10.0, float(imp)))
                eff_clamped = max(1.0, min(10.0, float(eff)))
                imp_sum[idx] += imp_clamped * w
                eff_sum[idx] += eff_clamped * w
                w_sum[idx] += w

    items: list[ImpactEffortOptionStats] = []
    for idx, label in enumerate(options):
        if w_sum[idx] > 0:
            avg_i = imp_sum[idx] / w_sum[idx]
            avg_e = eff_sum[idx] / w_sum[idx]
            roi = (avg_i / max(1.0, avg_e)) * 10.0
        else:
            avg_i, avg_e, roi = 0.0, 0.0, 0.0

        if avg_i >= 6.0 and avg_e <= 5.0:
            quad = "quick_win"
        elif avg_i >= 6.0 and avg_e > 5.0:
            quad = "major_project"
        elif avg_i > 0.0 and avg_e <= 5.0:
            quad = "fill_in"
        else:
            quad = "low_roi"

        items.append(
            ImpactEffortOptionStats(
                option_index=idx,
                label=label,
                avg_impact=round(avg_i, 2),
                avg_effort=round(avg_e, 2),
                roi_score=round(roi, 2),
                quadrant=quad,
                vote_weight=round(w_sum[idx], 2),
            )
        )

    items.sort(key=lambda x: (-x.roi_score, -x.avg_impact, x.option_index))
    return ImpactEffortResult(items=items, total_weight=round(total_w, 2))


# ── Helpers & PostgreSQL Persistence ──────────────────────────────────────────

def parse_poll_options(raw_options: str) -> list[str]:
    """Split poll options separated by `|` (preferred) or `,` (2..10 unique items)."""
    sep = "|" if "|" in (raw_options or "") else ","
    opts: list[str] = []
    seen: set[str] = set()
    for part in (raw_options or "").split(sep):
        cleaned = validator.sanitize(part.strip(), 80)
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            opts.append(cleaned)
    if len(opts) < 2:
        raise ValueError("Please provide at least 2 distinct options separated by '|' or ','.")
    if len(opts) > 10:
        raise ValueError("Consensus polls support up to 10 options.")
    return opts


def parse_role_weights(raw_weights: Optional[str]) -> dict[str, float]:
    """Parse role weight specs like `<@&123456>:2.0, 987654321012:1.5`."""
    if not raw_weights or not raw_weights.strip():
        return {}
    weights: dict[str, float] = {}
    for m in _ROLE_WEIGHT_RE.finditer(raw_weights):
        rid = m.group(1) or m.group(2)
        val = max(0.1, min(10.0, float(m.group(3))))
        weights[str(rid)] = round(val, 2)
    return weights


def compute_voter_weight(role_ids: list[int | str], role_weights: dict[str, float]) -> float:
    """Return max matching role weight for a voter, defaulting to 1.0."""
    if not role_weights or not role_ids:
        return 1.0
    matched = [float(role_weights[str(rid)]) for rid in role_ids if str(rid) in role_weights]
    return max(matched) if matched else 1.0


def _row_to_poll(row: Any) -> ConsensusPoll:
    raw_opts = row["options_json"]
    opts = json.loads(raw_opts) if isinstance(raw_opts, str) else list(raw_opts or [])
    raw_w = row.get("weights_json") if hasattr(row, "get") else row["weights_json"]
    weights = json.loads(raw_w) if isinstance(raw_w, str) else dict(raw_w or {})
    return ConsensusPoll(
        poll_id=int(row["poll_id"]),
        guild_id=str(row["guild_id"]) if row.get("guild_id") else None,
        channel_id=str(row["channel_id"]) if row.get("channel_id") else None,
        message_id=str(row["message_id"]) if row.get("message_id") else None,
        creator_id=str(row["creator_id"]),
        title=str(row["title"]),
        mode=str(row.get("mode") or "schulze"),
        options=[str(x) for x in opts],
        role_weights={str(k): float(v) for k, v in weights.items()},
        status=str(row.get("status") or "open"),
        closes_at=row.get("closes_at"),
        created_at=row.get("created_at"),
    )


async def create_poll(
    *,
    creator_id: str,
    title: str,
    options: list[str],
    mode: str = "schulze",
    guild_id: Optional[str] = None,
    channel_id: Optional[str] = None,
    role_weights: Optional[dict[str, float]] = None,
    duration_hours: Optional[int] = None,
) -> ConsensusPoll:
    clean_mode = (mode or "schulze").strip().lower()
    if clean_mode not in VALID_POLL_MODES:
        raise ValueError(f"Unsupported poll mode '{mode}'. Choose one of {VALID_POLL_MODES}.")
    safe_title = validator.sanitize(title, 200)
    if not safe_title:
        raise ValueError("Poll title cannot be empty.")
    if not (2 <= len(options) <= 10):
        raise ValueError("Poll must have between 2 and 10 options.")

    closes_at = None
    if duration_hours is not None and int(duration_hours) > 0:
        closes_at = datetime.now(timezone.utc) + timedelta(hours=min(720, int(duration_hours)))

    row = await db.afetchone(
        """INSERT INTO consensus_polls
           (guild_id, channel_id, creator_id, title, mode, options_json, weights_json, status, closes_at)
           VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, 'open', $8)
           RETURNING *""",
        (
            str(guild_id) if guild_id else None,
            str(channel_id) if channel_id else None,
            str(creator_id),
            safe_title,
            clean_mode,
            json.dumps(options),
            json.dumps(role_weights or {}),
            closes_at,
        ),
    )
    db.query_cache.invalidate_table("consensus_polls")
    if not row:
        raise RuntimeError("Failed to create consensus poll.")
    return _row_to_poll(row)


async def set_poll_message_id(poll_id: int, message_id: str) -> None:
    await db.aexecute(
        "UPDATE consensus_polls SET message_id=$2 WHERE poll_id=$1",
        (int(poll_id), str(message_id)),
    )
    db.query_cache.invalidate_table("consensus_polls")


async def get_poll(poll_id: int) -> Optional[ConsensusPoll]:
    row = await db.afetchone(
        "SELECT * FROM consensus_polls WHERE poll_id=$1",
        (int(poll_id),),
    )
    return _row_to_poll(row) if row else None


async def list_polls(
    guild_id: Optional[str],
    *,
    creator_id: Optional[str] = None,
    limit: int = 15,
) -> list[ConsensusPoll]:
    if guild_id:
        rows = await db.afetchall(
            """SELECT * FROM consensus_polls
               WHERE guild_id=$1
               ORDER BY (status = 'open') DESC, created_at DESC
               LIMIT $2""",
            (str(guild_id), int(limit)),
        )
    else:
        if not creator_id:
            return []
        rows = await db.afetchall(
            """SELECT * FROM consensus_polls
               WHERE guild_id IS NULL AND creator_id=$1
               ORDER BY (status = 'open') DESC, created_at DESC
               LIMIT $2""",
            (str(creator_id), int(limit)),
        )
    return [_row_to_poll(r) for r in (rows or [])]


async def cast_vote(
    *,
    poll_id: int,
    user_id: str,
    weight: float,
    ranking: Optional[list[int]] = None,
    scores: Optional[dict[int, tuple[float, float]]] = None,
) -> None:
    """Upsert a user's weighted ballot in PostgreSQL."""
    payload: dict[str, Any] = {}
    if ranking is not None:
        payload["ranking"] = [int(i) for i in ranking]
    if scores is not None:
        payload["scores"] = {
            str(int(k)): {"impact": round(float(v[0]), 2), "effort": round(float(v[1]), 2)}
            for k, v in scores.items()
        }

    await db.aexecute(
        """INSERT INTO consensus_votes (poll_id, user_id, weight, ballot_json, updated_at)
           VALUES ($1, $2, $3, $4::jsonb, NOW())
           ON CONFLICT (poll_id, user_id)
           DO UPDATE SET weight=$3, ballot_json=$4::jsonb, updated_at=NOW()""",
        (int(poll_id), str(user_id), max(0.1, float(weight)), json.dumps(payload)),
    )
    db.query_cache.invalidate_table("consensus_votes")


async def fetch_poll_ballots(poll_id: int) -> list[WeightedBallot]:
    rows = await db.afetchall(
        "SELECT user_id, weight, ballot_json FROM consensus_votes WHERE poll_id=$1 ORDER BY updated_at ASC LIMIT 5000",
        (int(poll_id),),
    )
    ballots: list[WeightedBallot] = []
    for r in rows or []:
        raw = r["ballot_json"]
        data = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
        ranking = [int(x) for x in data.get("ranking", [])] if isinstance(data.get("ranking"), list) else []
        scores: dict[int, tuple[float, float]] = {}
        raw_scores = data.get("scores")
        if isinstance(raw_scores, dict):
            for k, v in raw_scores.items():
                if str(k).isdigit() and isinstance(v, dict):
                    scores[int(k)] = (float(v.get("impact", 5)), float(v.get("effort", 5)))
        ballots.append(
            WeightedBallot(
                user_id=str(r["user_id"]),
                weight=float(r.get("weight") or 1.0),
                ranking=ranking,
                scores=scores,
            )
        )
    return ballots


async def close_poll(
    poll_id: int,
    actor_id: str,
    *,
    is_guild_admin: bool = False,
    guild_id: Optional[str] = None,
    enforce_guild_scope: bool = False,
) -> ConsensusPoll:
    poll = await get_poll(poll_id)
    if not poll:
        raise ValueError(f"Poll #{poll_id} not found.")
    if enforce_guild_scope:
        if poll.guild_id is not None:
            if guild_id != poll.guild_id:
                raise PermissionError("Poll belongs to a different server.")
        elif poll.creator_id != str(actor_id):
            raise PermissionError("Only the poll creator can close this DM poll.")
    elif poll.guild_id is not None and guild_id is not None and poll.guild_id != str(guild_id):
        raise PermissionError("Poll belongs to a different server.")
    if poll.creator_id != str(actor_id) and not is_guild_admin:
        raise PermissionError("Only the poll creator or a server administrator can close this poll.")
    row = await db.afetchone(
        "UPDATE consensus_polls SET status='closed' WHERE poll_id=$1 RETURNING *",
        (int(poll_id),),
    )
    db.query_cache.invalidate_table("consensus_polls")
    return _row_to_poll(row) if row else poll
