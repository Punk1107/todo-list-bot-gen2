"""
study/service.py — Persistence & SM-2+ scheduling service for /study Flashcards (Gen 6.0 Feature 53).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
from typing import Any, Mapping, Optional

from core.database import db
from core.security import validator
from study.sm2_math import (
    SM2ReviewResult,
    compute_retrievability,
    compute_sm2_plus_review,
    extract_flashcards_from_markdown,
)
from utils.helpers import ensure_user

log = logging.getLogger(__name__)


class StudyError(Exception):
    """Base error for study flashcard operations."""


class DeckNotFound(StudyError):
    """Raised when a study deck does not exist or is not owned by the caller."""


class CardNotFound(StudyError):
    """Raised when a flashcard cannot be found."""


@dataclass
class StudyDeck:
    deck_id: int
    owner_id: str
    guild_id: Optional[str]
    project_id: Optional[int]
    source_doc_id: Optional[int]
    name: str
    description: str = ""
    total_cards: int = 0
    due_cards: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "StudyDeck":
        created = row.get("created_at") or datetime.now(timezone.utc)
        if isinstance(created, str):
            created = datetime.fromisoformat(created)
        return cls(
            deck_id=int(row["deck_id"]),
            owner_id=str(row["owner_id"]),
            guild_id=str(row["guild_id"]) if row.get("guild_id") is not None else None,
            project_id=int(row["project_id"]) if row.get("project_id") is not None else None,
            source_doc_id=int(row["source_doc_id"]) if row.get("source_doc_id") is not None else None,
            name=str(row["name"]),
            description=str(row.get("description") or ""),
            total_cards=int(row.get("total_cards") or 0),
            due_cards=int(row.get("due_cards") or 0),
            created_at=created,
        )


@dataclass
class StudyCard:
    card_id: int
    deck_id: int
    front: str
    back: str
    repetitions: int = 0
    interval_days: float = 0.0
    ease_factor: float = 2.5
    stability: float = 1.0
    lapses: int = 0
    last_reviewed_at: Optional[datetime] = None
    next_review_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "StudyCard":
        def _dt(val: Any) -> Optional[datetime]:
            if val is None:
                return None
            if isinstance(val, datetime):
                return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
            try:
                parsed = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
                return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                return None

        return cls(
            card_id=int(row["card_id"]),
            deck_id=int(row["deck_id"]),
            front=str(row["front"]),
            back=str(row["back"]),
            repetitions=int(row.get("repetitions") or 0),
            interval_days=float(row.get("interval_days") or 0.0),
            ease_factor=float(row.get("ease_factor") or 2.5),
            stability=float(row.get("stability") or 1.0),
            lapses=int(row.get("lapses") or 0),
            last_reviewed_at=_dt(row.get("last_reviewed_at")),
            next_review_at=_dt(row.get("next_review_at")) or datetime.now(timezone.utc),
        )

    def current_retrievability(self, now: Optional[datetime] = None) -> float:
        if self.last_reviewed_at is None:
            return 1.0
        ts = now or datetime.now(timezone.utc)
        days = max(0.0, (ts - self.last_reviewed_at).total_seconds() / 86400.0)
        return compute_retrievability(days, self.stability)


async def create_deck(
    owner_id: str,
    name: str,
    *,
    description: str = "",
    guild_id: Optional[str] = None,
    project_id: Optional[int] = None,
    source_doc_id: Optional[int] = None,
) -> StudyDeck:
    clean_name = validator.sanitize(name, 100)
    clean_desc = validator.sanitize(description or "", 400)
    if not clean_name:
        raise ValueError("Deck name cannot be empty.")
    await ensure_user(owner_id)
    row = await db.afetchone(
        """INSERT INTO study_decks (owner_id, guild_id, project_id, source_doc_id, name, description)
           VALUES ($1, $2, $3, $4, $5, $6)
           RETURNING deck_id, owner_id, guild_id, project_id, source_doc_id, name, description, created_at""",
        (owner_id, guild_id, project_id, source_doc_id, clean_name, clean_desc),
    )
    db.query_cache.invalidate_table("study_decks")
    return StudyDeck.from_row(row)


async def get_owned_deck(deck_id: int, owner_id: str) -> StudyDeck:
    row = await db.afetchone(
        """SELECT d.deck_id, d.owner_id, d.guild_id, d.project_id, d.source_doc_id,
                  d.name, d.description, d.created_at,
                  (SELECT COUNT(*) FROM study_cards c WHERE c.deck_id = d.deck_id) AS total_cards,
                  (SELECT COUNT(*) FROM study_cards c WHERE c.deck_id = d.deck_id AND c.next_review_at <= NOW()) AS due_cards
           FROM study_decks d
           WHERE d.deck_id = $1 AND d.owner_id = $2""",
        (int(deck_id), str(owner_id)),
    )
    if not row:
        raise DeckNotFound("study_deck_not_found")
    return StudyDeck.from_row(row)


async def list_decks(owner_id: str, limit: int = 25) -> list[StudyDeck]:
    rows = await db.afetchall(
        """SELECT d.deck_id, d.owner_id, d.guild_id, d.project_id, d.source_doc_id,
                  d.name, d.description, d.created_at,
                  (SELECT COUNT(*) FROM study_cards c WHERE c.deck_id = d.deck_id) AS total_cards,
                  (SELECT COUNT(*) FROM study_cards c WHERE c.deck_id = d.deck_id AND c.next_review_at <= NOW()) AS due_cards
           FROM study_decks d
           WHERE d.owner_id = $1
           ORDER BY d.created_at DESC
           LIMIT $2""",
        (str(owner_id), max(1, min(50, int(limit)))),
    )
    return [StudyDeck.from_row(r) for r in (rows or [])]


async def add_card(deck_id: int, owner_id: str, front: str, back: str) -> StudyCard:
    await get_owned_deck(deck_id, owner_id)
    clean_front = validator.sanitize(front, 300)
    clean_back = validator.sanitize(back, 1500)
    if not clean_front or not clean_back:
        raise ValueError("Both front and back of the flashcard are required.")
    row = await db.afetchone(
        """INSERT INTO study_cards (deck_id, front, back)
           VALUES ($1, $2, $3)
           RETURNING card_id, deck_id, front, back, repetitions, interval_days,
                     ease_factor, stability, lapses, last_reviewed_at, next_review_at""",
        (int(deck_id), clean_front, clean_back),
    )
    db.query_cache.invalidate_table("study_cards")
    return StudyCard.from_row(row)


async def import_deck_from_doc(
    guild_id: str,
    owner_id: str,
    doc_ref: str,
    *,
    deck_name: Optional[str] = None,
    is_guild_admin: bool = False,
) -> tuple[StudyDeck, int]:
    """Extract flashcards from Markdown headings of an authorized `/doc` page into a new deck."""
    from knowledge_base import service as doc_service

    doc = await doc_service.get_document(guild_id, doc_ref, owner_id, is_guild_admin=is_guild_admin)
    pairs = extract_flashcards_from_markdown(doc.content_markdown, doc_title=doc.title, max_cards=30)
    if not pairs:
        raise ValueError("No Markdown headings (# / ## / ###) with content found in this document.")

    title = (deck_name or "").strip() or f"Wiki: {doc.title}"[:100]
    deck = await create_deck(
        owner_id=owner_id,
        name=title,
        description=f"Imported from /doc #{doc.doc_id} ({doc.slug or doc.doc_id})",
        guild_id=guild_id,
        project_id=doc.project_id,
        source_doc_id=doc.doc_id,
    )
    created = 0
    for front, back in pairs:
        await db.aexecute(
            "INSERT INTO study_cards (deck_id, front, back) VALUES ($1, $2, $3)",
            (deck.deck_id, front, back),
        )
        created += 1
    db.query_cache.invalidate_tables(["study_decks", "study_cards"])
    deck.total_cards = created
    deck.due_cards = created
    return deck, created


async def get_next_due_card(deck_id: int, owner_id: str) -> Optional[StudyCard]:
    """Fetch the most overdue card in `deck_id` owned by `owner_id`."""
    await get_owned_deck(deck_id, owner_id)
    row = await db.afetchone(
        """SELECT card_id, deck_id, front, back, repetitions, interval_days,
                  ease_factor, stability, lapses, last_reviewed_at, next_review_at
           FROM study_cards
           WHERE deck_id = $1 AND next_review_at <= NOW()
           ORDER BY next_review_at ASC, card_id ASC
           LIMIT 1""",
        (int(deck_id),),
    )
    return StudyCard.from_row(row) if row else None


async def record_card_review(
    card_id: int,
    user_id: str,
    quality: int,
    *,
    now: Optional[datetime] = None,
) -> tuple[StudyCard, SM2ReviewResult]:
    """Grade a card (quality 0..5), apply SM-2+ & Ebbinghaus update, and persist review log."""
    row = await db.afetchone(
        """SELECT c.card_id, c.deck_id, c.front, c.back, c.repetitions, c.interval_days,
                  c.ease_factor, c.stability, c.lapses, c.last_reviewed_at, c.next_review_at,
                  d.owner_id
           FROM study_cards c
           JOIN study_decks d ON d.deck_id = c.deck_id
           WHERE c.card_id = $1 AND d.owner_id = $2""",
        (int(card_id), str(user_id)),
    )
    if not row:
        raise CardNotFound("study_card_not_found")

    card = StudyCard.from_row(row)
    ts = now or datetime.now(timezone.utc)
    days_elapsed = (
        max(0.0, (ts - card.last_reviewed_at).total_seconds() / 86400.0)
        if card.last_reviewed_at
        else 0.0
    )
    res = compute_sm2_plus_review(
        repetitions=card.repetitions,
        interval_days=card.interval_days,
        ease_factor=card.ease_factor,
        stability=card.stability,
        lapses=card.lapses,
        quality=quality,
        days_elapsed=days_elapsed,
        now=ts,
    )

    await db.aexecute(
        """UPDATE study_cards
              SET repetitions = $1,
                  interval_days = $2,
                  ease_factor = $3,
                  stability = $4,
                  lapses = $5,
                  last_reviewed_at = $6,
                  next_review_at = $7
            WHERE card_id = $8""",
        (
            res.repetitions,
            res.interval_days,
            res.ease_factor,
            res.stability,
            res.lapses,
            ts,
            res.next_review_at,
            card.card_id,
        ),
    )
    await db.aexecute(
        """INSERT INTO study_review_logs
               (card_id, user_id, quality, prev_ease, new_ease, prev_stability,
                new_stability, interval_days, retrievability, reviewed_at)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)""",
        (
            card.card_id,
            str(user_id),
            int(quality),
            card.ease_factor,
            res.ease_factor,
            card.stability,
            res.stability,
            res.interval_days,
            res.retrievability,
            ts,
        ),
    )
    db.query_cache.invalidate_tables(["study_cards", "study_review_logs"])

    card.repetitions = res.repetitions
    card.interval_days = res.interval_days
    card.ease_factor = res.ease_factor
    card.stability = res.stability
    card.lapses = res.lapses
    card.last_reviewed_at = ts
    card.next_review_at = res.next_review_at
    return card, res


async def get_study_stats(owner_id: str, deck_id: Optional[int] = None) -> dict[str, Any]:
    """Compute overall or per-deck SM-2+ memory statistics (due cards, avg EF, stability, retention)."""
    if deck_id is not None:
        await get_owned_deck(deck_id, owner_id)
        card_agg = await db.afetchone(
            """SELECT COUNT(*) AS total_cards,
                      COUNT(*) FILTER (WHERE next_review_at <= NOW()) AS due_cards,
                      COUNT(*) FILTER (WHERE COALESCE(interval_days, 0.0) >= 21.0) AS mastered_cards,
                      COALESCE(AVG(COALESCE(ease_factor, 2.5)), 2.5) AS avg_ef,
                      COALESCE(AVG(COALESCE(stability, 1.0)), 0.0) AS avg_stab,
                      COALESCE(
                          AVG(
                              CASE
                                  WHEN last_reviewed_at IS NULL THEN 1.0
                                  ELSE EXP(
                                      -GREATEST(0.0, EXTRACT(EPOCH FROM (NOW() - last_reviewed_at)) / 86400.0)
                                      / GREATEST(0.25, COALESCE(stability, 1.0))
                                  )
                              END
                          ),
                          1.0
                      ) AS avg_ret
               FROM study_cards
               WHERE deck_id = $1""",
            (int(deck_id),),
        )
        log_row = await db.afetchone(
            """SELECT COUNT(*) AS total_reviews,
                      COUNT(*) FILTER (WHERE l.quality >= 3) AS passed_reviews
               FROM study_review_logs l
               JOIN study_cards c ON c.card_id = l.card_id
               WHERE l.user_id = $1 AND c.deck_id = $2""",
            (str(owner_id), int(deck_id)),
        )
    else:
        card_agg = await db.afetchone(
            """SELECT COUNT(*) AS total_cards,
                      COUNT(*) FILTER (WHERE c.next_review_at <= NOW()) AS due_cards,
                      COUNT(*) FILTER (WHERE COALESCE(c.interval_days, 0.0) >= 21.0) AS mastered_cards,
                      COALESCE(AVG(COALESCE(c.ease_factor, 2.5)), 2.5) AS avg_ef,
                      COALESCE(AVG(COALESCE(c.stability, 1.0)), 0.0) AS avg_stab,
                      COALESCE(
                          AVG(
                              CASE
                                  WHEN c.last_reviewed_at IS NULL THEN 1.0
                                  ELSE EXP(
                                      -GREATEST(0.0, EXTRACT(EPOCH FROM (NOW() - c.last_reviewed_at)) / 86400.0)
                                      / GREATEST(0.25, COALESCE(c.stability, 1.0))
                                  )
                              END
                          ),
                          1.0
                      ) AS avg_ret
               FROM study_cards c
               JOIN study_decks d ON d.deck_id = c.deck_id
               WHERE d.owner_id = $1""",
            (str(owner_id),),
        )
        log_row = await db.afetchone(
            """SELECT COUNT(*) AS total_reviews,
                      COUNT(*) FILTER (WHERE quality >= 3) AS passed_reviews
               FROM study_review_logs
               WHERE user_id = $1""",
            (str(owner_id),),
        )

    agg = card_agg or {}
    total_cards = int(agg.get("total_cards") or 0)
    due_cards = int(agg.get("due_cards") or 0)
    mastered = int(agg.get("mastered_cards") or 0)
    avg_ef = round(float(agg.get("avg_ef") or 2.5), 2) if total_cards else 2.5
    avg_stab = round(float(agg.get("avg_stab") or 0.0), 1) if total_cards else 0.0
    avg_ret = round(float(agg.get("avg_ret") or 1.0) * 100.0, 1) if total_cards else 100.0

    tot_rev = int((log_row or {}).get("total_reviews") or 0)
    pass_rev = int((log_row or {}).get("passed_reviews") or 0)
    retention_rate = round((pass_rev / tot_rev) * 100.0, 1) if tot_rev > 0 else 100.0

    return {
        "total_cards": total_cards,
        "due_cards": due_cards,
        "mastered_cards": mastered,
        "avg_ease_factor": avg_ef,
        "avg_stability_days": avg_stab,
        "avg_retrievability_pct": avg_ret,
        "total_reviews": tot_rev,
        "retention_rate_pct": retention_rate,
    }
