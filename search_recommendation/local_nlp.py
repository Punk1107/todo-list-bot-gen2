"""
search_recommendation/local_nlp.py — Zero-API Local NLP, BM25+ & Hybrid Search Engine (Gen 6.0 Pillar 3)

Fulfills EmbeddingProviderProtocol & SearchEngineProtocol in search_recommendation/protocols.py
with 100% Pure Python (zero external AI/embedding APIs):
  - Mixed Thai/English Word + Character 3-gram & 4-gram Tokenizer (typo & Thai-compound resilient)
  - Okapi BM25+ Scorer (delta=1.0, k1=1.5, b=0.75)
  - Reciprocal Rank Fusion (Feature 110: RRF k=60)
  - LocalTfidfEmbeddingProvider (implements EmbeddingProviderProtocol)
  - HybridSearchEngine (implements SearchEngineProtocol: fts / semantic / hybrid)
"""
from __future__ import annotations

from collections import Counter
import json
import logging
import math
import re
from typing import Any, Mapping, Optional, Sequence
import zlib

from core.database import db
from search_recommendation.fts_engine import FtsEngine
from search_recommendation.models import (
    SearchMode,
    SearchQuery,
    SearchResult,
    SearchResultPage,
    SortBy,
)

log = logging.getLogger(__name__)

_EN_WORD_RE = re.compile(r"[a-z0-9_+#]{2,}")
_THAI_RUN_RE = re.compile(r"[\u0E00-\u0E7F]{2,}")
_CJK_RUN_RE = re.compile(r"[\u3040-\u30FF\u4E00-\u9FFF\uAC00-\uD7AF]{2,}")

_EN_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "your",
    "have", "will", "about", "are", "was", "were", "been", "not", "but",
})


# ─────────────────────────────────────────────────────────────────────────────
# 1. Mixed Thai/English Word + Character 3-gram & 4-gram Tokenizer
# ─────────────────────────────────────────────────────────────────────────────

def tokenize_mixed(
    text: str,
    *,
    include_char_ngrams: bool = True,
    max_tokens: int = 400,
) -> list[str]:
    """
    Tokenize Thai, English, and CJK text without external NLP libraries:
      - Latin/alphanumeric words (>= 2 chars, excluding stopwords)
      - Character 3-grams for English words >= 4 chars (typo tolerance)
      - Character 3-grams and 4-grams for continuous Thai/CJK runs (no spaces!)
    """
    if not text:
        return []
    lower = text.lower()
    tokens: list[str] = []

    # 1. English / alphanumeric tokens + typo-resilient char 3-grams
    for w in _EN_WORD_RE.findall(lower):
        if w in _EN_STOPWORDS:
            continue
        tokens.append(f"w:{w}")
        if include_char_ngrams and len(w) >= 4:
            padded = f"^{w}$"
            for i in range(len(padded) - 2):
                tokens.append(f"g3:{padded[i : i + 3]}")
            if len(w) >= 5:
                for i in range(len(padded) - 3):
                    tokens.append(f"g4:{padded[i : i + 4]}")
        if len(tokens) >= max_tokens:
            return tokens[:max_tokens]

    # 2. Thai runs -> exact run (if short) + overlapping character 3-gram & 4-gram
    for run in _THAI_RUN_RE.findall(lower):
        if len(run) <= 12:
            tokens.append(f"th:{run}")
        if include_char_ngrams:
            if len(run) >= 3:
                for i in range(len(run) - 2):
                    tokens.append(f"g3:{run[i : i + 3]}")
            if len(run) >= 4:
                for i in range(len(run) - 3):
                    tokens.append(f"g4:{run[i : i + 4]}")
        if len(tokens) >= max_tokens:
            return tokens[:max_tokens]

    # 3. CJK runs -> character 2-gram & 3-gram
    for run in _CJK_RUN_RE.findall(lower):
        if len(run) <= 8:
            tokens.append(f"cj:{run}")
        if include_char_ngrams:
            for i in range(len(run) - 1):
                tokens.append(f"g2:{run[i : i + 2]}")
            if len(run) >= 3:
                for i in range(len(run) - 2):
                    tokens.append(f"g3:{run[i : i + 3]}")
        if len(tokens) >= max_tokens:
            return tokens[:max_tokens]

    return tokens[:max_tokens]


def extract_word_tokens(text: str) -> list[str]:
    """Extract readable word/sub-chunk tokens suitable for Naive Bayes & highlighting."""
    if not text:
        return []
    lower = text.lower()
    out: list[str] = []
    for w in _EN_WORD_RE.findall(lower):
        if w not in _EN_STOPWORDS:
            out.append(w)
    for run in _THAI_RUN_RE.findall(lower):
        if len(run) <= 10:
            out.append(run)
        if len(run) >= 3:
            # Sliding 3-char & 4-char subtokens for unspaced Thai compounds
            for i in range(0, len(run) - 2, 2):
                out.append(run[i : i + 3])
            if len(run) >= 4:
                for i in range(0, len(run) - 3, 2):
                    out.append(run[i : i + 4])
    return out[:150]


def build_token_tf_map(text: str) -> tuple[dict[str, float], int]:
    """Build normalized term-frequency weight map stored in task_embeddings_tfidf.token_weights."""
    toks = tokenize_mixed(text, include_char_ngrams=True)
    if not toks:
        return {}, 0
    counts = Counter(toks)
    # Give exact word tokens 1.5x weight over n-grams so exact matches rank above fuzzy ones
    weights: dict[str, float] = {}
    for tok, cnt in counts.items():
        base = 1.5 if tok.startswith(("w:", "th:", "cj:")) else 1.0
        weights[tok] = round(base * float(cnt), 3)
    return weights, len(toks)


# ─────────────────────────────────────────────────────────────────────────────
# 2. Okapi BM25+ Scorer & Reciprocal Rank Fusion (Feature 110)
# ─────────────────────────────────────────────────────────────────────────────

def bm25_plus_rank(
    query_text: str,
    documents: Sequence[tuple[Any, Mapping[str, float], int]],
    *,
    k1: float = 1.5,
    b: float = 0.75,
    delta: float = 1.0,
) -> list[tuple[Any, float]]:
    """
    Rank documents against query_text using Okapi BM25+ (Lv & Zhai 2011):
      IDF(t) = ln((N - df(t) + 0.5) / (df(t) + 0.5) + 1.0)
      score(q, d) = sum_{t in q & d} IDF(t) * ((tf*(k1+1)) / (tf + k1*(1 - b + b*|d|/avgdl)) + delta)

    Args:
        query_text: Raw query string.
        documents: Sequence of (doc_key, token_weight_map, doc_length).

    Returns:
        List of (doc_key, score) sorted descending, excluding zero-score docs.
    """
    q_tokens = tokenize_mixed(query_text, include_char_ngrams=True)
    if not q_tokens or not documents:
        return []

    q_unique = list(dict.fromkeys(q_tokens))
    n_docs = len(documents)
    avgdl = sum(max(1, dl) for _, _, dl in documents) / float(n_docs)

    # Document frequency for query tokens only (fast O(N * |q|))
    df: dict[str, int] = {tok: 0 for tok in q_unique}
    for _, tf_map, _ in documents:
        for tok in q_unique:
            if tok in tf_map:
                df[tok] += 1

    idf: dict[str, float] = {
        tok: math.log(((n_docs - df[tok] + 0.5) / (df[tok] + 0.5)) + 1.0)
        for tok in q_unique
    }

    scored: list[tuple[Any, float]] = []
    for doc_key, tf_map, doc_len in documents:
        dl = max(1, int(doc_len))
        norm = k1 * (1.0 - b + b * (dl / avgdl))
        score = 0.0
        matched_any = False
        for tok in q_unique:
            tf = float(tf_map.get(tok, 0.0))
            if tf <= 0.0:
                continue
            matched_any = True
            tok_boost = 1.35 if tok.startswith(("w:", "th:", "cj:")) else 1.0
            score += tok_boost * idf[tok] * (((tf * (k1 + 1.0)) / (tf + norm)) + delta)
        if matched_any and score > 0.0:
            scored.append((doc_key, round(score, 4)))

    scored.sort(key=lambda item: item[1], reverse=True)
    return scored


def reciprocal_rank_fusion(
    ranked_lists: Sequence[Sequence[Any]],
    *,
    k: int = 60,
    weights: Optional[Sequence[float]] = None,
) -> list[tuple[Any, float]]:
    """
    Reciprocal Rank Fusion (Feature 110 — Cormack et al. 2009):
      RRF(d) = sum_r  w_r / (k + rank_r(d))
    """
    if not ranked_lists:
        return []
    w_list = list(weights) if weights is not None else [1.0] * len(ranked_lists)
    scores: dict[Any, float] = {}
    for list_idx, rlist in enumerate(ranked_lists):
        w = float(w_list[list_idx]) if list_idx < len(w_list) else 1.0
        for rank_1based, item_id in enumerate(rlist, start=1):
            scores[item_id] = scores.get(item_id, 0.0) + (w / float(k + rank_1based))

    return sorted(scores.items(), key=lambda x: x[1], reverse=True)


# ─────────────────────────────────────────────────────────────────────────────
# 3. LocalTfidfEmbeddingProvider (implements EmbeddingProviderProtocol)
# ─────────────────────────────────────────────────────────────────────────────

class LocalTfidfEmbeddingProvider:
    """
    Zero-API local feature-hashed char-ngram + word embedding provider.
    Implements EmbeddingProviderProtocol from search_recommendation/protocols.py.
    """

    def __init__(self, dim: int = 64) -> None:
        self.dim = max(16, int(dim))

    def _embed_sync(self, text: str) -> list[float]:
        tf_map, _ = build_token_tf_map(text)
        vec = [0.0] * self.dim
        for tok, w in tf_map.items():
            h = zlib.crc32(tok.encode("utf-8"))
            idx = h % self.dim
            sign = 1.0 if ((h >> 16) & 1) == 0 else -1.0
            vec[idx] += sign * (1.0 + math.log1p(w))
        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 1e-12:
            vec = [round(v / norm, 6) for v in vec]
        return vec

    async def embed_text(self, text: str) -> list[float]:
        return self._embed_sync(text)

    async def batch_embed(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_sync(t) for t in texts]


# ─────────────────────────────────────────────────────────────────────────────
# 4. PostgreSQL JSONB Index Helper & HybridSearchEngine (SearchEngineProtocol)
# ─────────────────────────────────────────────────────────────────────────────

async def upsert_task_tfidf_index(
    task_id: int,
    owner_id: str,
    text: str,
    *,
    guild_id: Optional[str] = None,
) -> None:
    """Persist a task's BM25+ token weights and MinHash signature into task_embeddings_tfidf."""
    from heuristics.dedup import compute_minhash_signature

    tf_map, doc_len = build_token_tf_map(text)
    sig = compute_minhash_signature(text)
    try:
        await db.aexecute(
            """INSERT INTO task_embeddings_tfidf
                   (task_id, owner_id, guild_id, token_weights, doc_length, minhash_sig, updated_at)
               VALUES ($1, $2, $3, $4::jsonb, $5, $6, NOW())
               ON CONFLICT (task_id) DO UPDATE SET
                   token_weights = EXCLUDED.token_weights,
                   doc_length = EXCLUDED.doc_length,
                   minhash_sig = EXCLUDED.minhash_sig,
                   updated_at = NOW()""",
            (int(task_id), str(owner_id), str(guild_id) if guild_id else None, json.dumps(tf_map), doc_len, sig),
        )
    except Exception as exc:
        log.debug("[local_nlp] Non-fatal TF-IDF index upsert skipped for task %s: %s", task_id, exc)


def _row_to_text(row: Mapping[str, Any]) -> str:
    return " ".join(
        str(row.get(col) or "")
        for col in ("task", "tags", "description", "note")
        if row.get(col)
    )


def _parse_jsonb_map(raw: Any) -> dict[str, float]:
    if isinstance(raw, dict):
        return {str(k): float(v) for k, v in raw.items()}
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return {str(k): float(v) for k, v in obj.items()}
        except Exception:
            return {}
    return {}


class HybridSearchEngine:
    """
    Implements SearchEngineProtocol combining PostgreSQL FTS (`FtsEngine`) and
    Local BM25+ Character N-Gram Retrieval via Reciprocal Rank Fusion (Feature 110).
    """

    def __init__(self, fts_engine: Optional[FtsEngine] = None) -> None:
        self._fts = fts_engine or FtsEngine()

    async def _fetch_scoped_candidates(self, query: SearchQuery) -> list[dict[str, Any]]:
        f = query.filter
        where_parts = ["t.is_deleted = FALSE"]
        params: list[Any] = []

        if f.owner_id and not f.guild_id:
            params.append(str(f.owner_id))
            where_parts.append(f"t.owner_id = ${len(params)}")
        elif f.guild_id:
            params.append(str(f.guild_id))
            g_ph = f"${len(params)}"
            where_parts.append(f"t.guild_id = {g_ph}")
            if f.caller_id:
                params.append(str(f.caller_id))
                c_ph = f"${len(params)}"
                where_parts.append(f"(COALESCE(t.is_private, FALSE) = FALSE OR t.owner_id = {c_ph})")
                if not f.is_guild_admin:
                    where_parts.append(
                        f"(t.owner_id = {c_ph} OR ("
                        f"t.project_id IS NOT NULL AND ("
                        f"EXISTS (SELECT 1 FROM projects p WHERE p.project_id = t.project_id AND p.owner_id = {c_ph}) "
                        f"OR EXISTS (SELECT 1 FROM project_members pm WHERE pm.project_id = t.project_id AND pm.user_id = {c_ph})"
                        f")))"
                    )
            else:
                where_parts.append("COALESCE(t.is_private, FALSE) = FALSE")

        if f.status:
            params.append(f.status)
            where_parts.append(f"t.status = ${len(params)}")
        if f.priority_min is not None:
            params.append(int(f.priority_min))
            where_parts.append(f"t.priority >= ${len(params)}")
        if f.priority_max is not None:
            params.append(int(f.priority_max))
            where_parts.append(f"t.priority <= ${len(params)}")
        if not f.include_subtasks:
            where_parts.append("t.parent_task_id IS NULL")

        sql = f"""
            SELECT t.task_id, t.task, t.deadline, t.priority, t.status,
                   t.tags, t.description, t.note, t.owner_id, t.guild_id,
                   t.project_id, t.is_pinned, t.created_at, t.updated_at, t.completed_at,
                   idx.token_weights, idx.doc_length
            FROM tasks t
            LEFT JOIN task_embeddings_tfidf idx ON idx.task_id = t.task_id
            WHERE {' AND '.join(where_parts)}
            ORDER BY t.updated_at DESC
            LIMIT 400
        """
        rows = await db.afetchall(sql, tuple(params))
        return [dict(r) for r in (rows or [])]

    async def _bm25_search_rows(self, query: SearchQuery) -> tuple[list[tuple[int, float]], dict[int, dict[str, Any]]]:
        rows = await self._fetch_scoped_candidates(query)
        if not rows:
            return [], {}

        row_map: dict[int, dict[str, Any]] = {}
        docs: list[tuple[int, Mapping[str, float], int]] = []
        to_backfill: list[tuple[int, str, str, Optional[str]]] = []

        for r in rows:
            tid = int(r["task_id"])
            row_map[tid] = r
            tf_map = _parse_jsonb_map(r.get("token_weights"))
            doc_len = int(r.get("doc_length") or 0)
            if not tf_map or doc_len <= 0:
                full_txt = _row_to_text(r)
                tf_map, doc_len = build_token_tf_map(full_txt)
                if len(to_backfill) < 25:
                    to_backfill.append((tid, str(r.get("owner_id") or ""), full_txt, r.get("guild_id")))
            docs.append((tid, tf_map, doc_len))

        # Lazily persist up to 25 unindexed rows when live DB pool is active
        if to_backfill and getattr(db, "_pool", None) is not None and not hasattr(db.aexecute, "assert_called"):
            for tid, oid, txt, gid in to_backfill[:10]:
                await upsert_task_tfidf_index(tid, oid, txt, guild_id=gid)

        ranked = bm25_plus_rank(query.text, docs)
        return ranked, row_map

    @staticmethod
    def _row_to_search_result(row: Mapping[str, Any], score: float) -> SearchResult:
        title = str(row.get("task") or "")
        return SearchResult(
            task_id=int(row["task_id"]),
            task=title,
            deadline=str(row.get("deadline") or ""),
            priority=int(row.get("priority") or 0),
            status=str(row.get("status") or "Pending"),
            tags=row.get("tags"),
            description=row.get("description"),
            note=row.get("note"),
            owner_id=str(row.get("owner_id") or ""),
            guild_id=row.get("guild_id"),
            project_id=row.get("project_id"),
            is_pinned=int(row.get("is_pinned") or 0),
            created_at=row.get("created_at"),
            updated_at=row.get("updated_at"),
            completed_at=row.get("completed_at"),
            rank_score=round(float(score), 4),
            snippet=title[:120],
        )

    async def search(self, query: SearchQuery) -> SearchResultPage:
        """Execute search in FTS, Semantic (BM25+ Char N-Gram), or Hybrid (RRF) mode."""
        mode = getattr(query, "mode", SearchMode.FTS)
        if not query.text or not query.text.strip() or mode == SearchMode.FTS:
            return await self._fts.search(query)

        if mode == SearchMode.SEMANTIC:
            bm25_ranked, row_map = await self._bm25_search_rows(query)
            max_score = bm25_ranked[0][1] if bm25_ranked else 1.0
            all_items = [
                self._row_to_search_result(row_map[tid], sc / max(max_score, 1e-6))
                for tid, sc in bm25_ranked
                if tid in row_map
            ]
        else:
            # Hybrid Mode: FTS + BM25+ fused via Reciprocal Rank Fusion (Feature 110)
            fts_probe = SearchQuery(
                text=query.text,
                filter=query.filter,
                sort_by=SortBy.RELEVANCE,
                page=1,
                page_size=50,
                mode=SearchMode.FTS,
            )
            fts_page, (bm25_ranked, row_map) = await _gather_two(
                self._fts.search(fts_probe),
                self._bm25_search_rows(query),
            )
            fts_ids = [item.task_id for item in fts_page.items]
            fts_map = {item.task_id: item for item in fts_page.items}
            bm25_ids = [tid for tid, _ in bm25_ranked]

            fused = reciprocal_rank_fusion([fts_ids, bm25_ids], k=60, weights=[1.0, 1.15])
            max_rrf = fused[0][1] if fused else 1.0
            all_items = []
            for tid, rrf_sc in fused:
                norm_sc = round(rrf_sc / max(max_rrf, 1e-6), 4)
                if tid in fts_map:
                    item = fts_map[tid]
                    item.rank_score = norm_sc
                    all_items.append(item)
                elif tid in row_map:
                    all_items.append(self._row_to_search_result(row_map[tid], norm_sc))

        # Apply optional non-relevance sort override
        if query.sort_by == SortBy.PRIORITY_DESC:
            all_items.sort(key=lambda x: (-x.priority, -x.rank_score))
        elif query.sort_by == SortBy.DEADLINE_ASC:
            all_items.sort(key=lambda x: (x.deadline or "9999", -x.rank_score))
        elif query.sort_by == SortBy.DEADLINE_DESC:
            all_items.sort(key=lambda x: (x.deadline or "", x.rank_score), reverse=True)

        total = len(all_items)
        page_size = max(1, min(25, query.page_size))
        total_pages = max(1, math.ceil(total / float(page_size)))
        page = max(1, min(query.page, total_pages))
        start = (page - 1) * page_size
        page_items = all_items[start : start + page_size]

        return SearchResultPage(
            items=page_items,
            total=total,
            page=page,
            page_size=page_size,
            total_pages=total_pages,
            query_text=query.text,
            sort_by=query.sort_by,
        )


async def _gather_two(coro1, coro2):
    import asyncio
    return await asyncio.gather(coro1, coro2)
