"""
heuristics/dedup.py — Pure Python Levenshtein & Trigram Task Deduplication Engine.
Detects potential duplicate tasks (>= 80% similarity) before or upon task creation.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional, Sequence
import zlib

from core.database import db

# ─────────────────────────────────────────────────────────────────────────────
# MinHash + LSH Banding Engine (Gen 6.0 Feature 111)
# ─────────────────────────────────────────────────────────────────────────────

_MERSENNE_PRIME = 2_147_483_647  # 2^31 - 1
_MINHASH_PERMS = 64
# Deterministic universal hash coefficients (a_i * x + b_i) mod P
_MH_COEFFS: tuple[tuple[int, int], ...] = tuple(
    (((i * 2654435761 + 1013904223) % (_MERSENNE_PRIME - 1)) + 1,
     (i * 1664525 + 374761393) % _MERSENNE_PRIME)
    for i in range(1, _MINHASH_PERMS + 1)
)


def compute_minhash_signature(text: str, *, num_perm: int = _MINHASH_PERMS) -> list[int]:
    """
    Compute a deterministic MinHash signature over padded character 3-grams
    using universal hashing modulo Mersenne prime 2^31 - 1 (Feature 111).
    """
    norm = re.sub(r"\s+", " ", (text or "").strip().lower())
    n = max(4, min(_MINHASH_PERMS, int(num_perm)))
    if not norm:
        return [0] * n

    shingles = _extract_trigrams(norm)
    shingle_hashes = [zlib.crc32(s.encode("utf-8")) & 0x7FFFFFFF for s in shingles]
    if not shingle_hashes:
        return [0] * n

    p = _MERSENNE_PRIME
    sig: list[int] = []
    for a, b in _MH_COEFFS[:n]:
        sig.append(min((a * x + b) % p for x in shingle_hashes))
    return sig


def minhash_jaccard(sig1: Sequence[int], sig2: Sequence[int]) -> float:
    """Estimate Jaccard similarity from two equal-length MinHash signatures."""
    if not sig1 or len(sig1) != len(sig2):
        return 0.0
    matches = sum(1 for a, b in zip(sig1, sig2) if a == b)
    return matches / float(len(sig1))


def lsh_candidate_ids(
    query_sig: Sequence[int],
    sig_map: Mapping[Any, Sequence[int]],
    *,
    bands: int = 16,
    rows_per_band: int = 4,
) -> set[Any]:
    """
    Locality-Sensitive Hashing (LSH) banding pre-filter (Feature 111).
    At 16 bands x 4 rows, P(candidate | s=0.80) = 1 - (1 - 0.8^4)^16 ~= 99.98%.
    """
    if not query_sig or not sig_map:
        return set()
    needed = bands * rows_per_band
    if len(query_sig) < needed:
        return set(sig_map.keys())

    q_bands = [tuple(query_sig[b * rows_per_band : (b + 1) * rows_per_band]) for b in range(bands)]
    candidates: set[Any] = set()
    for doc_id, sig in sig_map.items():
        if len(sig) < needed:
            candidates.add(doc_id)
            continue
        for b in range(bands):
            if tuple(sig[b * rows_per_band : (b + 1) * rows_per_band]) == q_bands[b]:
                candidates.add(doc_id)
                break
    return candidates


def levenshtein_distance(s1: str, s2: str) -> int:
    """
    Computes Levenshtein edit distance between two strings using dynamic programming.
    Time: O(m*n), Space: O(min(m, n)).
    """
    if len(s1) < len(s2):
        s1, s2 = s2, s1

    if not s2:
        return len(s1)

    previous_row = list(range(len(s2) + 1))
    for i, c1 in enumerate(s1):
        current_row = [i + 1] + [0] * len(s2)
        for j, c2 in enumerate(s2):
            insertions = previous_row[j + 1] + 1
            deletions = current_row[j] + 1
            substitutions = previous_row[j] + (0 if c1 == c2 else 1)
            current_row[j + 1] = min(insertions, deletions, substitutions)
        previous_row = current_row

    return previous_row[-1]


def levenshtein_ratio(s1: str, s2: str) -> float:
    """
    Computes normalized Levenshtein similarity ratio between 0.0 and 1.0.
    """
    if s1 == s2:
        return 1.0
    if not s1 or not s2:
        return 0.0

    max_len = max(len(s1), len(s2))
    dist = levenshtein_distance(s1, s2)
    return max(0.0, 1.0 - (dist / float(max_len)))


def _extract_trigrams(text: str) -> set[str]:
    """Generates padded character trigrams (3-grams) for a string."""
    padded = f"  {text} "
    return {padded[i : i + 3] for i in range(len(padded) - 2)}


def trigram_similarity(s1: str, s2: str) -> float:
    """
    Computes Trigram similarity (Sørensen–Dice coefficient) between two strings.
    """
    if s1 == s2:
        return 1.0
    if not s1 or not s2:
        return 0.0

    tri1 = _extract_trigrams(s1)
    tri2 = _extract_trigrams(s2)

    total = len(tri1) + len(tri2)
    if total == 0:
        return 0.0

    intersection = len(tri1.intersection(tri2))
    return (2.0 * intersection) / float(total)


def calculate_task_similarity(s1: str, s2: str) -> float:
    """
    Calculates combined similarity score between two task titles.
    Blends Levenshtein ratio and Trigram similarity for high accuracy across
    both short typos, word reordering, and prefix/suffix variations.
    """
    norm1 = re.sub(r"\s+", " ", s1.strip().lower())
    norm2 = re.sub(r"\s+", " ", s2.strip().lower())

    if norm1 == norm2:
        return 1.0
    if not norm1 or not norm2:
        return 0.0

    lev = levenshtein_ratio(norm1, norm2)
    tri = trigram_similarity(norm1, norm2)

    # Substring containment bonus (e.g. "fix login" in "fix login error")
    sub_ratio = 0.0
    if norm1 in norm2 or norm2 in norm1:
        sub_ratio = min(len(norm1), len(norm2)) / float(max(len(norm1), len(norm2)))

    return max(lev, tri, (0.5 * lev + 0.5 * tri), sub_ratio * 0.9)


async def find_potential_duplicate(
    task_name: str,
    owner_id: str,
    guild_id: Optional[str] = None,
    threshold: float = 0.80,
    exclude_task_id: Optional[int] = None,
    include_private: bool = False,
) -> Optional[dict[str, Any]]:
    """
    Finds existing open tasks that are >= threshold similar to task_name.
    Returns dict with task_id, task, similarity percentage if found, else None.
    """
    if not task_name or not task_name.strip():
        return None

    owner_filter = "t.owner_id = $1" if include_private else "(t.owner_id = $1 AND COALESCE(is_private, FALSE) = FALSE)"
    exclude_clause = "AND t.task_id != $3" if exclude_task_id is not None else ""

    # Query up to 100 recent open tasks the caller can legitimately see
    query = f"""
        SELECT t.task_id, t.task, t.status, t.priority, t.created_at
        FROM tasks t
        WHERE (
              {owner_filter}
              OR (
                  t.guild_id IS NOT NULL
                  AND t.guild_id = $2
                  AND COALESCE(is_private, FALSE) = FALSE
                  AND t.project_id IS NOT NULL
                  AND (
                      EXISTS (
                          SELECT 1 FROM projects p
                          WHERE p.project_id = t.project_id AND p.owner_id = $1
                      )
                      OR EXISTS (
                          SELECT 1 FROM project_members pm
                          WHERE pm.project_id = t.project_id AND pm.user_id = $1
                      )
                  )
              )
          )
          AND t.status NOT IN ('Completed', 'Cancelled')
          AND t.is_deleted = FALSE
          {exclude_clause}
        ORDER BY t.task_id DESC
        LIMIT 100
    """
    params: tuple[Any, ...] = (
        (str(owner_id), str(guild_id) if guild_id else "NONE", int(exclude_task_id))
        if exclude_task_id is not None
        else (str(owner_id), str(guild_id) if guild_id else "NONE")
    )
    rows = await db.fetchall(query, params)

    import asyncio

    def _scan_best_match() -> Optional[dict[str, Any]]:
        norm_query = re.sub(r"\s+", " ", task_name.strip().lower())
        if not norm_query:
            return None
        query_trigrams = _extract_trigrams(norm_query)
        q_len = len(norm_query)
        best: Optional[dict[str, Any]] = None
        best_s = 0.0

        # Use MinHash + LSH banding pre-filter for larger candidate pools (> 40 tasks)
        candidate_rows = rows
        if len(rows) > 40 and threshold >= 0.70:
            q_sig = compute_minhash_signature(norm_query)
            sig_map = {}
            for idx_r, r in enumerate(rows):
                raw_sig = r.get("minhash_sig") if hasattr(r, "get") else None
                if raw_sig and len(raw_sig) >= _MINHASH_PERMS:
                    sig_map[idx_r] = raw_sig
                else:
                    sig_map[idx_r] = compute_minhash_signature(str(r["task"] or ""))
            hit_indices = lsh_candidate_ids(q_sig, sig_map, bands=16, rows_per_band=4)
            # Also retain substring-containment candidates so short-title duplicates never miss
            for idx_r, r in enumerate(rows):
                if idx_r in hit_indices:
                    continue
                et = re.sub(r"\s+", " ", str(r["task"] or "").strip().lower())
                if et and (norm_query in et or et in norm_query):
                    hit_indices.add(idx_r)
            candidate_rows = [rows[i] for i in sorted(hit_indices)]

        for r in candidate_rows:
            tid = int(r["task_id"])
            if exclude_task_id is not None and tid == int(exclude_task_id):
                continue
            existing_title = str(r["task"] or "")
            norm_existing = re.sub(r"\s+", " ", existing_title.strip().lower())
            if not norm_existing:
                continue
            if norm_query == norm_existing:
                sim = 1.0
            else:
                e_len = len(norm_existing)
                max_len = max(q_len, e_len)
                min_len = min(q_len, e_len)
                # Fast upper-bound length check skips expensive O(N*M) Levenshtein DP when impossible
                len_ratio = min_len / float(max_len) if max_len else 0.0
                if len_ratio < threshold:
                    t2 = _extract_trigrams(norm_existing)
                    total_tri = len(query_trigrams) + len(t2)
                    tri = (2.0 * len(query_trigrams & t2) / float(total_tri)) if total_tri else 0.0
                    sub_ratio = (
                        len_ratio
                        if (norm_query in norm_existing or norm_existing in norm_query)
                        else 0.0
                    )
                    sim = max(tri, sub_ratio * 0.9)
                    if sim < threshold:
                        continue
                else:
                    sim = calculate_task_similarity(task_name, existing_title)
            if sim >= threshold and sim > best_s:
                best_s = sim
                best = {
                    "task_id": tid,
                    "task": existing_title,
                    "similarity": round(best_s, 2),
                    "similarity_pct": int(round(best_s * 100)),
                }
        return best

    return await asyncio.to_thread(_scan_best_match)

