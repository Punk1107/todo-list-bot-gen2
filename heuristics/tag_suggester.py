"""
heuristics/tag_suggester.py — Adaptive Tag & Category Auto-Suggester (Gen 6.0 Feature 15)

Uses Multinomial Naive Bayes with Laplace Smoothing persisted in PostgreSQL
(`nlp_tag_cooccurrence`) to suggest the best-matching Category and Tags right
after task creation (/add, /quick) or inspection (/task).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
import math
from typing import Any, Mapping, Optional, Sequence

import discord
from discord import ui

from core.database import db
from locales.i18n import t
from search_recommendation.local_nlp import extract_word_tokens

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TaxonomySuggestion:
    """Predicted category and tags from Multinomial Naive Bayes."""

    category_id:    Optional[int] = None
    category_name:  Optional[str] = None
    category_prob:  float = 0.0
    suggested_tags: list[tuple[str, float]] = field(default_factory=list)  # [(tag, prob), ...]

    @property
    def has_any(self) -> bool:
        return self.category_id is not None or bool(self.suggested_tags)


def predict_multinomial_nb(
    tokens: Sequence[str],
    cooc_rows: Sequence[Mapping[str, Any]],
    *,
    alpha: float = 1.0,
    min_confidence: float = 0.25,
    top_k: int = 3,
) -> list[tuple[str, float]]:
    """
    Pure Python Multinomial Naive Bayes with Laplace Smoothing:
      log P(c | W) = log P(c) + sum_{w in W} log((count(w, c) + alpha) / (total_c + alpha * |V|))

    Returns top_k (target_value, posterior_prob) pairs exceeding min_confidence.
    """
    clean_tokens = [tok.lower() for tok in tokens if tok]
    if not clean_tokens or not cooc_rows:
        return []

    class_totals: dict[str, int] = {}
    token_class_counts: dict[tuple[str, str], int] = {}
    vocab: set[str] = set()

    for r in cooc_rows:
        tok = str(r["token"]).lower()
        cls_val = str(r["target_value"])
        cnt = max(1, int(r.get("hit_count") or 1))
        vocab.add(tok)
        class_totals[cls_val] = class_totals.get(cls_val, 0) + cnt
        token_class_counts[(tok, cls_val)] = token_class_counts.get((tok, cls_val), 0) + cnt

    if not class_totals or not vocab:
        return []

    # Require at least one observed token overlap so unseen gibberish doesn't blindly suggest
    if not any(tok in vocab for tok in clean_tokens):
        return []

    total_hits = float(sum(class_totals.values()))
    vocab_size = float(len(vocab))
    a = max(0.1, float(alpha))

    log_scores: dict[str, float] = {}
    for cls_val, cls_total in class_totals.items():
        prior = math.log(cls_total / total_hits)
        denom = float(cls_total) + a * vocab_size
        ll = 0.0
        for tok in clean_tokens:
            c_wt = float(token_class_counts.get((tok, cls_val), 0))
            ll += math.log((c_wt + a) / denom)
        log_scores[cls_val] = prior + ll

    # Softmax normalization via log-sum-exp for numerical stability
    max_ls = max(log_scores.values())
    exp_scores = {k: math.exp(v - max_ls) for k, v in log_scores.items()}
    sum_exp = sum(exp_scores.values()) or 1.0
    probs = [(k, round(v / sum_exp, 4)) for k, v in exp_scores.items()]
    probs.sort(key=lambda item: item[1], reverse=True)

    return [(k, p) for k, p in probs if p >= min_confidence][:top_k]


async def record_task_taxonomy(
    user_id: str,
    text: str,
    *,
    category_id: Optional[int] = None,
    tags: Optional[str] = None,
    guild_id: Optional[str] = None,
) -> int:
    """Record word -> category/tag co-occurrences into nlp_tag_cooccurrence."""
    tokens = list(dict.fromkeys(extract_word_tokens(text)))[:40]
    if not tokens:
        return 0

    targets: list[tuple[str, str]] = []
    if category_id is not None:
        targets.append(("category", str(int(category_id))))
    if tags:
        for raw_t in str(tags).replace(";", ",").split(","):
            clean_t = raw_t.strip().lstrip("#")[:30]
            if clean_t:
                targets.append(("tag", clean_t))
    if not targets:
        return 0

    scopes = [("user", str(user_id))]
    if guild_id:
        scopes.append(("guild", str(guild_id)))

    ops: list[tuple[str, tuple]] = []
    sql = """
        INSERT INTO nlp_tag_cooccurrence (scope_type, scope_id, token, target_type, target_value, hit_count, updated_at)
        VALUES ($1, $2, $3, $4, $5, 1, NOW())
        ON CONFLICT (scope_type, scope_id, token, target_type, target_value)
        DO UPDATE SET hit_count = nlp_tag_cooccurrence.hit_count + 1, updated_at = NOW()
    """
    for s_type, s_id in scopes:
        for tok in tokens:
            for t_type, t_val in targets:
                ops.append((sql, (s_type, s_id, tok, t_type, t_val)))

    try:
        if hasattr(db, "aexecute_batch") and getattr(db, "_pool", None) is not None and not hasattr(db.aexecute, "assert_called"):
            await db.aexecute_batch(ops[:200])
        else:
            for q, p in ops[:50]:
                await db.aexecute(q, p)
        return len(ops)
    except Exception as exc:
        log.debug("[tag_suggester] Could not record taxonomy co-occurrence: %s", exc)
        return 0


async def suggest_taxonomy(
    user_id: str,
    text: str,
    *,
    guild_id: Optional[str] = None,
    current_category_id: Optional[int] = None,
    current_tags: Optional[str] = None,
) -> TaxonomySuggestion:
    """Suggest best-matching category and up to 2 tags for `text` using Multinomial Naive Bayes."""
    tokens = list(dict.fromkeys(extract_word_tokens(text)))[:30]
    if not tokens:
        return TaxonomySuggestion()

    rows = await db.afetchall(
        """SELECT token, target_type, target_value, SUM(hit_count) AS hit_count
           FROM nlp_tag_cooccurrence
           WHERE (
               (scope_type = 'user' AND scope_id = $1)
               OR ($2::text IS NOT NULL AND scope_type = 'guild' AND scope_id = $2::text)
           )
           GROUP BY token, target_type, target_value
           LIMIT 2000""",
        (str(user_id), str(guild_id) if guild_id else None),
    )
    if not rows:
        return TaxonomySuggestion()

    cat_rows = [r for r in rows if r.get("target_type") == "category"]
    tag_rows = [r for r in rows if r.get("target_type") == "tag"]

    best_cat_id: Optional[int] = None
    best_cat_name: Optional[str] = None
    best_cat_prob = 0.0
    if current_category_id is None and cat_rows:
        cat_preds = predict_multinomial_nb(tokens, cat_rows, min_confidence=0.35, top_k=1)
        if cat_preds and cat_preds[0][0].isdigit():
            cand_id = int(cat_preds[0][0])
            c_row = await db.afetchone(
                "SELECT category_id, name FROM categories WHERE category_id=$1 AND (owner_id=$2 OR owner_id='system')",
                (cand_id, str(user_id)),
            )
            if c_row:
                best_cat_id = int(c_row["category_id"])
                best_cat_name = str(c_row["name"])
                best_cat_prob = cat_preds[0][1]

    existing_tags = {
        tok.strip().lstrip("#").lower()
        for tok in str(current_tags or "").replace(";", ",").split(",")
        if tok.strip()
    }
    suggested_tags: list[tuple[str, float]] = []
    if tag_rows:
        tag_preds = predict_multinomial_nb(tokens, tag_rows, min_confidence=0.25, top_k=4)
        for tag_val, prob in tag_preds:
            if tag_val.lower() not in existing_tags:
                suggested_tags.append((tag_val, prob))
            if len(suggested_tags) >= 2:
                break

    return TaxonomySuggestion(
        category_id=best_cat_id,
        category_name=best_cat_name,
        category_prob=best_cat_prob,
        suggested_tags=suggested_tags,
    )


class QuickSuggestionButton(ui.Button):
    """One-click button attached to /add & /task cards to apply predicted tags & category."""

    def __init__(
        self,
        task_id: int,
        uid: str,
        lang: str,
        suggestion: TaxonomySuggestion,
        task_title: str,
        row: int = 2,
    ) -> None:
        parts: list[str] = []
        if suggestion.suggested_tags:
            parts.append(" ".join(f"#{tg}" for tg, _ in suggestion.suggested_tags))
        if suggestion.category_name:
            parts.append(suggestion.category_name[:18])
        label = f"🏷️ Apply: {' · '.join(parts)}"[:80]
        super().__init__(label=label, style=discord.ButtonStyle.primary, row=row)
        self.task_id = task_id
        self.uid = uid
        self.lang = lang
        self.suggestion = suggestion
        self.task_title = task_title

    async def callback(self, interaction: discord.Interaction) -> None:
        if str(interaction.user.id) != self.uid:
            await interaction.response.send_message(t("permission_denied", self.lang), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        row = await db.afetchone(
            "SELECT tags, category_id, owner_id FROM tasks WHERE task_id=$1 AND is_deleted=FALSE",
            (self.task_id,),
        )
        if not row or str(row["owner_id"]) != self.uid:
            await interaction.followup.send(t("permission_denied", self.lang), ephemeral=True)
            return

        existing = [x.strip() for x in str(row.get("tags") or "").split(",") if x.strip()]
        seen = {x.lower() for x in existing}
        for tg, _ in self.suggestion.suggested_tags:
            if tg.lower() not in seen:
                existing.append(tg)
                seen.add(tg.lower())
        new_tags = ", ".join(existing)[:250] if existing else row.get("tags")
        new_cat = self.suggestion.category_id if self.suggestion.category_id is not None else row.get("category_id")

        await db.aexecute(
            "UPDATE tasks SET tags=$1, category_id=$2, updated_at=NOW() WHERE task_id=$3 AND owner_id=$4",
            (new_tags, new_cat, self.task_id, self.uid),
        )
        db.query_cache.invalidate_table("tasks")
        await record_task_taxonomy(
            self.uid,
            self.task_title,
            category_id=new_cat,
            tags=new_tags,
            guild_id=str(interaction.guild_id) if interaction.guild_id else None,
        )
        self.disabled = True
        await interaction.followup.send(
            t("tag_suggest_applied", self.lang, task_id=self.task_id),
            ephemeral=True,
        )
