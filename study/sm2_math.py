"""
study/sm2_math.py — Pure Python SuperMemo-2+ & Ebbinghaus Forgetting Curve Engine
(Gen 6.0 Feature 53 + Mathematical Feature 115).

Equations:
  - Ebbinghaus Retrievability:  R(t) = exp(-t / S)
  - SM-2 Ease Factor Update:    EF' = max(1.3, EF + (0.1 - (5 - q) * (0.08 + (5 - q) * 0.02)))
  - Desirable-Difficulty Boost: interval *= (1 + 0.15 * (1 - R(t))) on successful recall (rep >= 2)
  - Stability Calibration:      S' = max(1.0, -interval / ln(0.90))  (targets 90% recall at due time)

100% Python stdlib — zero external dependencies.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
import re
from typing import Optional

_TARGET_RETENTION = 0.90
_NEG_LN_TARGET = -math.log(_TARGET_RETENTION)  # ~0.10536051565782628
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")


@dataclass(frozen=True)
class SM2ReviewResult:
    """Computed scheduling outcome of a single SM-2+ flashcard review."""
    repetitions: int
    interval_days: float
    ease_factor: float
    stability: float
    lapses: int
    retrievability: float
    next_review_at: datetime


def compute_retrievability(days_elapsed: float, stability: float) -> float:
    """Ebbinghaus forgetting curve: R(t) = exp(-t / S), bounded to (0, 1]."""
    t_days = max(0.0, float(days_elapsed))
    s_days = max(0.25, float(stability))
    return round(math.exp(-t_days / s_days), 4)


def compute_sm2_plus_review(
    *,
    repetitions: int,
    interval_days: float,
    ease_factor: float,
    stability: float,
    lapses: int,
    quality: int,
    days_elapsed: float = 0.0,
    now: Optional[datetime] = None,
) -> SM2ReviewResult:
    """
    Execute one SuperMemo-2+ & Ebbinghaus retention update for review quality `q in [0..5]`.
      q = 0..2 -> Lapse (reset repetitions, halve stability, review tomorrow)
      q = 3    -> Hard  (0.80x damper)
      q = 4    -> Good  (standard SM-2+ growth)
      q = 5    -> Easy  (1.25x bonus)
    """
    q = max(0, min(5, int(quality)))
    ef = max(1.3, float(ease_factor))
    stab = max(0.5, float(stability))
    prev_interval = max(0.0, float(interval_days))
    rep = max(0, int(repetitions))
    cur_lapses = max(0, int(lapses))
    ts = now or datetime.now(timezone.utc)

    ret = compute_retrievability(days_elapsed, stab)

    # Classic SM-2 ease-factor update with floor 1.3
    dq = 5 - q
    new_ef = max(1.3, ef + (0.1 - dq * (0.08 + dq * 0.02)))

    if q < 3:
        # Lapse: reset repetition chain and decay stability
        new_rep = 0
        new_lapses = cur_lapses + 1
        new_interval = 1.0
        new_stab = max(0.5, round(stab * 0.5, 3))
    else:
        new_rep = rep + 1
        new_lapses = cur_lapses
        if rep == 0:
            base_interval = 1.0
        elif rep == 1:
            base_interval = 6.0
        else:
            # Desirable-difficulty spacing boost when recalled near lower retrievability
            spacing_boost = 1.0 + 0.15 * (1.0 - ret)
            base_interval = max(1.0, prev_interval) * new_ef * spacing_boost

        if q == 3:
            new_interval = max(1.0, base_interval * 0.80)
        elif q == 5:
            new_interval = max(2.0, base_interval * 1.25)
        else:
            new_interval = max(1.0, base_interval)

        # Cap single-step interval at 365 days for practical study scheduling
        new_interval = min(365.0, new_interval)
        # Calibrate memory stability so R(new_interval) ~= 0.90
        new_stab = max(1.0, new_interval / _NEG_LN_TARGET)

    new_interval = round(new_interval, 2)
    new_ef = round(new_ef, 4)
    new_stab = round(new_stab, 3)
    next_due = ts + timedelta(days=new_interval)

    return SM2ReviewResult(
        repetitions=new_rep,
        interval_days=new_interval,
        ease_factor=new_ef,
        stability=new_stab,
        lapses=new_lapses,
        retrievability=ret,
        next_review_at=next_due,
    )


def extract_flashcards_from_markdown(
    content_markdown: str,
    *,
    doc_title: str = "",
    max_cards: int = 30,
) -> list[tuple[str, str]]:
    """
    Deterministically extract `(front_question, back_answer)` flashcards from Markdown
    headings (`#`, `##`, `###`). Skips empty sections and strips excessive whitespace.
    """
    lines = (content_markdown or "").splitlines()
    cards: list[tuple[str, str]] = []
    current_heading: Optional[str] = None
    buf: list[str] = []
    in_fence = False

    def _flush() -> None:
        nonlocal current_heading, buf
        if current_heading:
            body = "\n".join(buf).strip()
            if body:
                prefix = f"[{doc_title[:35]}] " if doc_title else ""
                front = f"{prefix}{current_heading}"[:300]
                back = body[:1500]
                cards.append((front, back))
        current_heading = None
        buf = []

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            buf.append(line)
            continue
        if not in_fence:
            m = _HEADING_RE.match(stripped)
            if m:
                _flush()
                if len(cards) >= max_cards:
                    break
                current_heading = m.group(2).strip()
                continue
        if current_heading is not None:
            buf.append(line)

    if len(cards) < max_cards:
        _flush()
    return cards[:max_cards]
