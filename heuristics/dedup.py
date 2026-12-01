"""
heuristics/dedup.py — Pure Python Levenshtein & Trigram Task Deduplication Engine.
Detects potential duplicate tasks (>= 80% similarity) before or upon task creation.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from core.database import db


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

        for r in rows:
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

