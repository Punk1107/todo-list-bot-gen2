"""
native_flow/math_nodes.py — Pure-Python Math, Flow-Control & Code-Free Data-Wrangling Suite
(Gen 6.0 Features 84, 88, 90, 92, 94 + Features 117/118/Hungarian).

100% Pure Python stdlib + existing project primitives:
  - BloomFilterDeduplicator (Feature 117 / 88): O(1) fixed-memory event burst dedup
  - TokenBucketLimiter (Feature 118 / 84): per-key smooth rate-limiting
  - DebounceCoalescer (Feature 84): coalesces rapid duplicate events within T seconds
  - hungarian_assign (O(N^3) Kuhn–Munkres): optimal task-to-member assignment
  - WorkflowTelemetryTracker (Feature 90 / 117): Streaming P² P50/P95 node latency tracker
  - Code-Free Data-Wrangling Utility Suite (Feature 92):
      regex_extract, regex_replace, sort, top_k, deduplicate, paginate,
      serialize_markdown, serialize_csv, serialize_json, serialize_ics,
      unified_diff, sha256_hmac
"""
from __future__ import annotations

from collections import OrderedDict
import csv
from dataclasses import dataclass
import difflib
import hashlib
import hmac
import io
import json
import re
from threading import Lock
import time
from typing import Any, Optional

from analytics.math_stats import P2QuantileEstimator
from native_flow.sandbox import validate_safe_regex


# ── 1. Bloom Filter Event Deduplicator (Feature 88 / 117) ─────────────────────

class BloomFilterDeduplicator:
    """Fixed-memory k-hash Bloom filter with periodic rotation to bound false positives."""

    def __init__(self, num_bits: int = 4096, num_hashes: int = 5, reset_every: int = 2000) -> None:
        self.num_bits = max(256, int(num_bits))
        self.num_hashes = max(2, min(8, int(num_hashes)))
        self.reset_every = max(100, int(reset_every))
        self._bits = bytearray((self.num_bits + 7) // 8)
        self._count = 0
        self._lock = Lock()

    def _positions(self, key: str) -> list[int]:
        raw = key.encode("utf-8", errors="ignore")
        h1 = int.from_bytes(hashlib.blake2b(raw, digest_size=8, person=b"nfbf1").digest(), "big")
        h2 = int.from_bytes(hashlib.blake2b(raw, digest_size=8, person=b"nfbf2").digest(), "big") | 1
        return [(h1 + i * h2) % self.num_bits for i in range(self.num_hashes)]

    def seen_or_add(self, key: str) -> bool:
        """Return True if ``key`` was probably already seen; otherwise insert and return False."""
        positions = self._positions(key)
        with self._lock:
            if self._count >= self.reset_every:
                self._bits = bytearray((self.num_bits + 7) // 8)
                self._count = 0
            all_set = True
            for pos in positions:
                byte_i, bit_i = divmod(pos, 8)
                if not (self._bits[byte_i] & (1 << bit_i)):
                    all_set = False
                    break
            if all_set:
                return True
            for pos in positions:
                byte_i, bit_i = divmod(pos, 8)
                self._bits[byte_i] |= (1 << bit_i)
            self._count += 1
            return False

    def clear(self) -> None:
        with self._lock:
            self._bits = bytearray((self.num_bits + 7) // 8)
            self._count = 0


# ── 2. Token Bucket Rate Limiter & Debounce Coalescer (Feature 84 / 118) ─────

class TokenBucketLimiter:
    """In-memory per-key Token Bucket rate limiter."""

    def __init__(self) -> None:
        self._buckets: dict[str, tuple[float, float]] = {}  # key -> (tokens, last_mono)
        self._lock = Lock()

    def allow(
        self,
        key: str,
        *,
        capacity: float = 10.0,
        refill_per_sec: float = 1.0,
        cost: float = 1.0,
        now: Optional[float] = None,
    ) -> bool:
        cap = max(1.0, float(capacity))
        rate = max(0.01, float(refill_per_sec))
        t_now = time.monotonic() if now is None else float(now)
        with self._lock:
            tokens, last = self._buckets.get(key, (cap, t_now))
            elapsed = max(0.0, t_now - last)
            tokens = min(cap, tokens + elapsed * rate)
            if tokens < cost:
                self._buckets[key] = (tokens, t_now)
                if len(self._buckets) > 4096:
                    self._buckets.pop(next(iter(self._buckets)))
                return False
            self._buckets[key] = (tokens - cost, t_now)
            if len(self._buckets) > 4096:
                self._buckets.pop(next(iter(self._buckets)))
            return True


class DebounceCoalescer:
    """Suppresses rapid duplicate bursts within a sliding ``window_sec`` per key."""

    def __init__(self) -> None:
        self._last_seen: dict[str, tuple[float, int]] = {}  # key -> (mono_ts, suppressed_cnt)
        self._lock = Lock()

    def check(
        self,
        key: str,
        *,
        window_sec: float = 20.0,
        now: Optional[float] = None,
    ) -> tuple[bool, int]:
        """
        Return ``(should_pass, coalesced_count)``.
        First event in window passes; subsequent duplicates within ``window_sec`` are suppressed.
        """
        t_now = time.monotonic() if now is None else float(now)
        win = max(0.1, float(window_sec))
        with self._lock:
            entry = self._last_seen.get(key)
            if entry is not None and (t_now - entry[0]) < win:
                self._last_seen[key] = (entry[0], entry[1] + 1)
                return False, entry[1] + 1
            prev_sup = entry[1] if entry is not None else 0
            self._last_seen[key] = (t_now, 0)
            if len(self._last_seen) > 4096:
                self._last_seen.pop(next(iter(self._last_seen)))
            return True, prev_sup


# ── 3. Pure-Python Hungarian Algorithm (Kuhn–Munkres O(N^3)) ──────────────────

def hungarian_assign(cost_matrix: list[list[float]]) -> tuple[list[tuple[int, int]], float]:
    """
    Exact Kuhn–Munkres (Hungarian) algorithm for rectangular or square cost matrices.
    Returns ``([(row_idx, col_idx), ...], total_min_cost)``.
    100% Pure Python — zero scipy/numpy dependency.
    """
    if not cost_matrix or not cost_matrix[0]:
        return [], 0.0

    n_rows = len(cost_matrix)
    n_cols = max(len(r) for r in cost_matrix)
    transposed = False
    if n_rows > n_cols:
        # Transpose so rows <= cols for standard potentials formulation
        transposed = True
        mat = [[float(cost_matrix[r][c]) for r in range(n_rows)] for c in range(n_cols)]
        n, m = n_cols, n_rows
    else:
        mat = [[float(cost_matrix[r][c]) for c in range(n_cols)] for r in range(n_rows)]
        n, m = n_rows, n_cols

    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)
    way = [0] * (m + 1)

    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [float("inf")] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = float("inf")
            j1 = 0
            for j in range(1, m + 1):
                if not used[j]:
                    cur = mat[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    pairs: list[tuple[int, int]] = []
    total_cost = 0.0
    for j in range(1, m + 1):
        if p[j] > 0:
            r_idx = p[j] - 1
            c_idx = j - 1
            if transposed:
                pairs.append((c_idx, r_idx))
                total_cost += float(cost_matrix[c_idx][r_idx])
            else:
                pairs.append((r_idx, c_idx))
                total_cost += float(cost_matrix[r_idx][c_idx])

    pairs.sort(key=lambda pair: pair[0])
    return pairs, round(total_cost, 4)


# ── 4. Streaming P² Node Telemetry Tracker (Feature 90 / 117) ─────────────────

@dataclass
class NodeLatencySummary:
    node_id: str
    runs: int
    errors: int
    p50_ms: float
    p95_ms: float
    max_ms: float


class _NodeBucket:
    __slots__ = ("p50", "p95", "runs", "errors", "max_ms")

    def __init__(self) -> None:
        self.p50 = P2QuantileEstimator(0.50)
        self.p95 = P2QuantileEstimator(0.95)
        self.runs = 0
        self.errors = 0
        self.max_ms = 0.0


class WorkflowTelemetryTracker:
    """In-memory Streaming P² latency & success/error telemetry per (workflow_id, node_id)."""

    def __init__(self, *, max_workflows: int = 1024, max_nodes: int = 64) -> None:
        self._data: OrderedDict[int, OrderedDict[str, _NodeBucket]] = OrderedDict()
        self._max_workflows = max(1, int(max_workflows))
        self._max_nodes = max(1, int(max_nodes))
        self._lock = Lock()

    def record(self, workflow_id: int, node_id: str, duration_ms: float, *, is_error: bool = False) -> None:
        ms = max(0.0, float(duration_ms))
        wf_id = int(workflow_id)
        with self._lock:
            wf_map = self._data.get(wf_id)
            if wf_map is None:
                if len(self._data) >= self._max_workflows:
                    self._data.popitem(last=False)
                wf_map = OrderedDict()
                self._data[wf_id] = wf_map
            else:
                self._data.move_to_end(wf_id)

            bucket = wf_map.get(node_id)
            if bucket is None:
                if len(wf_map) >= self._max_nodes:
                    wf_map.popitem(last=False)
                bucket = _NodeBucket()
                wf_map[node_id] = bucket
            else:
                wf_map.move_to_end(node_id)

            bucket.runs += 1
            if is_error:
                bucket.errors += 1
            if ms > bucket.max_ms:
                bucket.max_ms = ms
            bucket.p50.update(ms)
            bucket.p95.update(ms)

    def purge(self, workflow_id: int) -> None:
        with self._lock:
            self._data.pop(int(workflow_id), None)

    def snapshot(self, workflow_id: int) -> dict[str, NodeLatencySummary]:
        with self._lock:
            wf_map = self._data.get(int(workflow_id))
            if not wf_map:
                return {}
            out: dict[str, NodeLatencySummary] = {}
            for nid, b in wf_map.items():
                out[nid] = NodeLatencySummary(
                    node_id=nid,
                    runs=b.runs,
                    errors=b.errors,
                    p50_ms=round(b.p50.value, 2),
                    p95_ms=round(b.p95.value, 2),
                    max_ms=round(b.max_ms, 2),
                )
            return out


# ── 5. Code-Free Data-Wrangling Utility Suite (Feature 92) ────────────────────

def run_utility_op(op: str, items: list[dict[str, Any]], config: dict[str, Any]) -> list[dict[str, Any]]:
    """Execute one Feature 92 code-free utility operation over an Item Stream."""
    kind = (op or "").strip().lower()

    if kind == "regex_extract":
        pattern = str(config.get("pattern") or "")
        field = str(config.get("field") or "text")
        out_field = str(config.get("out_field") or "extracted")
        pat, _ = validate_safe_regex(pattern, "")
        compiled = re.compile(pat)
        out = []
        for it in items:
            _, txt = validate_safe_regex(pat, str(it.get(field) or ""))
            m = compiled.search(txt)
            row = dict(it)
            if m:
                row[out_field] = m.groupdict() if m.groupdict() else (list(m.groups()) if m.groups() else m.group(0))
            else:
                row[out_field] = None
            out.append(row)
        return out

    if kind == "regex_replace":
        pattern = str(config.get("pattern") or "")
        repl = str(config.get("repl") or "")
        field = str(config.get("field") or "text")
        out_field = str(config.get("out_field") or field)
        pat, _ = validate_safe_regex(pattern, "")
        compiled = re.compile(pat)
        out = []
        for it in items:
            _, txt = validate_safe_regex(pat, str(it.get(field) or ""))
            out.append({**it, out_field: compiled.sub(repl, txt)})
        return out

    def _safe_sort_key(val: Any) -> tuple[int, Any]:
        if isinstance(val, bool):
            return (0, int(val))
        if isinstance(val, (int, float)):
            return (0, float(val))
        return (1, str(val))

    if kind == "sort":
        key_field = str(config.get("by") or "priority")
        reverse = bool(config.get("desc", True))
        present = [x for x in items if x.get(key_field) is not None]
        missing = [x for x in items if x.get(key_field) is None]
        present.sort(key=lambda x: _safe_sort_key(x.get(key_field)), reverse=reverse)
        return present + missing

    if kind == "top_k":
        k = max(1, min(200, int(config.get("k") or 5)))
        key_field = config.get("by")
        if key_field:
            kf = str(key_field)
            present = [x for x in items if x.get(kf) is not None]
            missing = [x for x in items if x.get(kf) is None]
            present.sort(
                key=lambda x: _safe_sort_key(x.get(kf)),
                reverse=bool(config.get("desc", True)),
            )
            return (present + missing)[:k]
        return items[:k]

    if kind == "deduplicate":
        key_field = str(config.get("by") or "task_id")
        seen: set[Any] = set()
        out = []
        for it in items:
            v = it.get(key_field)
            marker = json.dumps(v, sort_keys=True, default=str) if isinstance(v, (dict, list)) else v
            if marker not in seen:
                seen.add(marker)
                out.append(it)
        return out

    if kind == "paginate":
        page = max(1, int(config.get("page") or 1))
        page_size = max(1, min(100, int(config.get("page_size") or 10)))
        start = (page - 1) * page_size
        return items[start : start + page_size]

    if kind == "serialize_markdown":
        cols = config.get("columns") or (list(items[0].keys())[:6] if items else [])
        header = "| " + " | ".join(str(c) for c in cols) + " |"
        sep = "| " + " | ".join("---" for _ in cols) + " |"
        rows = [
            "| " + " | ".join(str(it.get(c, "")).replace("|", "\\|")[:60] for c in cols) + " |"
            for it in items[:100]
        ]
        return [{"markdown": "\n".join([header, sep, *rows]), "row_count": len(items)}]

    if kind == "serialize_csv":
        cols = config.get("columns") or (list(items[0].keys()) if items else [])
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        writer.writeheader()
        for it in items:
            writer.writerow({c: it.get(c, "") for c in cols})
        return [{"csv": buf.getvalue(), "row_count": len(items)}]

    if kind == "serialize_json":
        return [{"json_text": json.dumps(items, ensure_ascii=False, indent=2, default=str), "row_count": len(items)}]

    if kind == "serialize_ics":
        lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//TodoBot//NativeFlow//EN"]
        for i, it in enumerate(items[:100], start=1):
            summary = str(it.get("task") or it.get("title") or f"Item {i}").replace("\n", " ")[:120]
            due = str(it.get("deadline") or it.get("due") or "").replace("-", "").replace(":", "")[:15]
            lines.extend(["BEGIN:VTODO", f"UID:nf-{it.get('task_id', i)}@todobot", f"SUMMARY:{summary}"])
            if due:
                lines.append(f"DUE:{due}Z")
            lines.append("END:VTODO")
        lines.append("END:VCALENDAR")
        return [{"ics": "\r\n".join(lines) + "\r\n", "row_count": len(items)}]

    if kind == "unified_diff":
        field_a = str(config.get("field_a") or "before")
        field_b = str(config.get("field_b") or "after")
        out = []
        for it in items:
            a_lines = str(it.get(field_a) or "").splitlines(keepends=True)
            b_lines = str(it.get(field_b) or "").splitlines(keepends=True)
            diff_txt = "".join(difflib.unified_diff(a_lines, b_lines, fromfile=field_a, tofile=field_b))
            out.append({**it, "diff": diff_txt})
        return out

    if kind == "sha256_hmac":
        field = str(config.get("field") or "payload")
        secret = str(config.get("secret") or "")
        out = []
        for it in items:
            raw_val = it.get(field)
            raw_bytes = (
                json.dumps(raw_val, sort_keys=True, default=str).encode("utf-8")
                if isinstance(raw_val, (dict, list))
                else str(raw_val or "").encode("utf-8")
            )
            digest = (
                hmac.new(secret.encode("utf-8"), raw_bytes, hashlib.sha256).hexdigest()
                if secret
                else hashlib.sha256(raw_bytes).hexdigest()
            )
            out.append({**it, "digest": digest})
        return out

    raise ValueError(f"Unknown utility op '{op}'.")


# Module-level singletons shared across NativeFlow runtime
bloom_dedup = BloomFilterDeduplicator()
token_bucket = TokenBucketLimiter()
debounce_coalescer = DebounceCoalescer()
flow_telemetry = WorkflowTelemetryTracker()
